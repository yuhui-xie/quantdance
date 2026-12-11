"""全市场 ETF 动态候选池：资产分类 + 跟踪指数身份去重 + 收益相关性暴露组聚类。

本模块回答一个问题：在某个决策日 ``asof``，从全市场 ETF 里**自动**挑出一批
可轮动的候选，而不是依赖固定的行业/主题清单。流程严格分四层：

1. **存在性 + 流动性**（只读 ``date <= asof`` 的 K 线，无前视）：
   - 上市满 ``min_listing_days`` 个自然日（默认 182）；
   - 近 ``amount_window_days``（120）个交易日中，有正成交额的天数 ≥
     ``min_positive_days``（60）；
   - 上述窗口内正成交额的日均值 ≥ ``min_avg_amount``（默认 500 万元）。
2. **资产分类**：排除跨境 / 固收（债券、货币、现金管理）/ 期货商品 / REITs，
   保留境内权益（宽基、行业、主题）、黄金，以及明确放行的纳指100 / 标普500。分类优先级：
   可选登记表（``config/etf_asset_registry.json``）→ 交易所官方目录
   （SSE ``subClass`` / SZSE ``投资类别``，见
   :mod:`app.data_sources.exchange_etf_metadata`）→ 名称关键词。
3. **跟踪指数身份去重**：每个决策日按 ETF 的跟踪指数身份只保留一只（近 120 个
   交易日成交均额最高的代表）。身份来源优先级：登记表 ``tracking_index`` →
   交易所官方跟踪指数代码 → 清洗后的名称。
   增强型 ETF 默认用 ``增强|<symbol>`` 作为身份：不与同指数的普通 ETF 合并，
   也不再把同指数的多只增强 ETF 互相合并。
4. **暴露组聚类**：对去重后的候选，用近 ``corr_window_days``（120）个交易日日收益
   计算两两 Pearson 相关；只有共同观测 ≥ ``min_common_obs``（60）的配对才参与计算。
   以 ``corr_threshold``（0.9）做**完整连接**（complete-linkage）层次聚类：只有
   两组之间所有交叉配对都 ≥ 阈值才允许合并。每个暴露组最多保留
   ``max_per_group``（2）只，按近 ``amount_window_days`` 成交均额取代表。

最终代表池按流动性封顶 80 只——同一跟踪指数的多只 ETF 先收敛成一只，再由相关性
把"名字不同但涨跌几乎同步"的品种聚成组，组内只留流动性最好的两只，最后按近
120 日成交均额取前 80。这样既避免同一暴露重复押注，也不会像固定行业池那样把
新上市/新主题的 ETF 漏掉。

本模块只依赖 stdlib 与 numpy/pandas，不依赖 ``app.strategies.base``，避免循环导入。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, NamedTuple

import numpy as np
import pandas as pd

from app.data_sources.exchange_etf_metadata import ExchangeEtfRecord

# ---------------------------------------------------------------------------
# 资产分类
# ---------------------------------------------------------------------------

ASSET_EQUITY = "equity"
ASSET_GOLD = "gold"
# 明确放行的两只美股宽基：纳指100、标普500（其余跨境仍排除）。
ASSET_US_NASDAQ100 = "us_nasdaq100"
ASSET_US_SP500 = "us_sp500"
ASSET_EXCLUDED_CROSS_BORDER = "excluded_cross_border"
ASSET_EXCLUDED_FIXED_INCOME = "excluded_fixed_income"
ASSET_EXCLUDED_FUTURES = "excluded_futures"
ASSET_EXCLUDED_REIT = "excluded_reit"
ASSET_EXCLUDED_OTHER = "excluded_other"

KEEP_ASSET_CLASSES = frozenset(
    {ASSET_EQUITY, ASSET_GOLD, ASSET_US_NASDAQ100, ASSET_US_SP500}
)
ALL_ASSET_CLASSES = frozenset(
    {
        ASSET_EQUITY,
        ASSET_GOLD,
        ASSET_US_NASDAQ100,
        ASSET_US_SP500,
        ASSET_EXCLUDED_CROSS_BORDER,
        ASSET_EXCLUDED_FIXED_INCOME,
        ASSET_EXCLUDED_FUTURES,
        ASSET_EXCLUDED_REIT,
        ASSET_EXCLUDED_OTHER,
    }
)

# 纳指100/标普500的官方指数代码（含不同交易所的写法）。
_NASDAQ100_CODES = frozenset({"NDX", "NDX100"})
_SP500_CODES = frozenset({"SPX", "SP500", "SPX500"})
# 标普500 子行业词：名称兜底时排除，避免把"标普500消费"等当成宽基。
_SP500_SECTOR_TOKENS = (
    "消费", "信息", "医药", "能源", "金融", "工业", "科技", "红利",
    "油气", "生物", "材料", "通信", "公用", "地产", "可选", "主要",
)

# 交易所官方分类 -> 本模块资产类别。
# SSE subClass：01/03/09/31 为境内股票；02/05/32/37 固收与货币；
# 06 黄金；08（沪港深）/33（跨境/QDII）为跨境。
SSE_SUBCLASS_ASSETS: dict[str, str] = {
    "01": ASSET_EQUITY,
    "03": ASSET_EQUITY,
    "09": ASSET_EQUITY,
    "31": ASSET_EQUITY,
    "02": ASSET_EXCLUDED_FIXED_INCOME,
    "05": ASSET_EXCLUDED_FIXED_INCOME,
    "32": ASSET_EXCLUDED_FIXED_INCOME,
    "37": ASSET_EXCLUDED_FIXED_INCOME,
    "06": ASSET_GOLD,
    "08": ASSET_EXCLUDED_CROSS_BORDER,
    "33": ASSET_EXCLUDED_CROSS_BORDER,
}

# SZSE 投资类别。股票基金只保证"权益"，跨境仍由名称补充判断；
# 商品基金里黄金放行、其余按期货商品排除。
SZSE_FIXED_INCOME_CATEGORIES = frozenset({"债券基金", "货币市场基金"})
SZSE_OTHER_EXCLUDED_CATEGORIES = frozenset(
    {"其它基金", "其他基金", "混合基金", "ABS"}
)

# 跨境 / 境外：名称里出现这些词即视为非境内权益。注意不收录裸"跨境"之外的
# 泛化词，避免误伤"跨境支付"这类境内主题（见 _DOMESTIC_EXCEPTIONS）。
_CROSS_BORDER_TOKENS: tuple[str, ...] = (
    "QDII", "跨境", "境外", "海外", "全球", "亚太", "日经", "日本", "美国",
    "美股", "纳指", "纳斯达克", "标普", "道琼斯", "德国", "法国", "欧洲",
    "欧股", "越南", "印度", "韩国", "中韩", "新加坡", "泰国", "东南亚",
    "巴西", "沙特", "港股", "港股通", "恒生", "恒指", "中概", "香港",
    "沪港深", "沪深港", "深港", "H股", "MSCI",
    # 注意：不收录裸"国际"——"MSCI中国A股国际通"是境内 A 股通道，会被误杀。
    "新兴亚洲", "亚洲", "东盟", "台湾", "英国", "澳大利亚", "澳洲",
    "加拿大", "瑞士", "金砖",
)

# 名称含这些词的境内主题不应因"跨境"被误杀（如跨境支付是 A 股支付产业链）。
_DOMESTIC_EXCEPTIONS: tuple[str, ...] = ("跨境支付",)

# 名称含 "A股" 时，标普/恒生/MSCI 只是指数编制方或系列名，不构成跨境：
# 例如"标普中国A股红利""MSCI中国A股""恒生A股"都是境内 A 股标的。
_A_SHARE_IGNORED_CROSS_TOKENS: tuple[str, ...] = ("标普", "恒生", "MSCI")

# 固收 / 现金管理。刻意不收录裸"现金"：自由现金流 ETF 是权益质量因子，不是现金类。
# 场内货基的短名很少带"货币"，补充常见产品词（快线/块钱/天利/添益/日利…）。
_FIXED_INCOME_TOKENS: tuple[str, ...] = (
    "债", "国债", "政金", "国开", "信用债", "城投", "可转债", "转债",
    "金融债", "公司债", "企业债", "中短债", "短融", "货币", "存单",
    "同业存单", "理财", "逆回购", "日盈", "保证金", "利率债", "央票",
    "基准做市", "现金管理",
    # 场内货基常见短名（511670 华泰天天金、511880 银华日利、511990 华宝添益…）
    "快线", "快钱", "天利", "天天金", "天添金", "日日金", "日日鑫", "日利",
    "添益", "添利", "财富宝", "活期宝", "现金宝", "收益宝", "现金增利",
)

# 期货 / 商品。黄金单独放行（见 classify_etf_asset 的黄金分支）。
# 只认"商品期货"，不认裸"商品"：510170 大宗商品 ETF 是境内商品股权益。
_FUTURES_TOKENS: tuple[str, ...] = (
    "期货", "商品期货", "豆粕", "能源化工", "原油", "白银", "天然气",
    "农产品", "白糖", "棉花", "铜期货",
)

# 黄金类：名称含黄金/上海金即视为黄金资产；但"黄金股/黄金产业"是股票指数，
# 归权益，仍保留在池内。
_GOLD_TOKENS: tuple[str, ...] = ("黄金", "上海金", "金ETF")
_GOLD_EQUITY_TOKENS: tuple[str, ...] = ("黄金股", "黄金产业", "黄金股票", "黄金矿业")

_REIT_TOKENS: tuple[str, ...] = ("REIT",)


def _norm_text(name: str | None) -> str:
    """名称归一化：去空白、全角转半角、大写，便于关键词匹配。"""
    text = str(name or "")
    text = text.replace("　", " ")
    text = re.sub(r"\s+", "", text)
    # 全角字母/数字转半角（如 Ａ -> A）。
    text = "".join(
        chr(ord(ch) - 0xFEE0) if "！" <= ch <= "～" else ch for ch in text
    )
    return text.upper()


def _allowed_us_class(
    name: str | None,
    official: ExchangeEtfRecord | None,
) -> str | None:
    """纳指100 / 标普500 放行；其余纳指/标普系列仍按跨境排除。

    有官方指数代码时只认代码：NDX/NDX100 → 纳指100，SPX/SP500 → 标普500。
    这样"纳指科技(NDXTMC)""标普500消费(SP5CSSUP)"等子行业不会被误放行；
    只有官方缺代码时才退回名称匹配。
    """
    code = ""
    if official is not None:
        code = (official.tracking_index_code or "").upper()
        if code in _NASDAQ100_CODES:
            return ASSET_US_NASDAQ100
        if code in _SP500_CODES:
            return ASSET_US_SP500
        if code:
            return None

    texts = _norm_text(name)
    if official is not None:
        texts += "|" + _norm_text(official.tracking_index_name)
    if "纳斯达克100" in texts or "纳指100" in texts:
        return ASSET_US_NASDAQ100
    if "标准普尔500" in texts or "标普500" in texts:
        # 名称兜底时排除"标普500消费/科技/红利…"等子行业指数（官方有代码时
        # 已在上方按 SPX 精确判断，不受此影响）。
        if not any(token in texts for token in _SP500_SECTOR_TOKENS):
            return ASSET_US_SP500
    return None


def _is_a_share_text(n: str) -> bool:
    """是否为 A 股口径的文本（含 A股 / A50互联互通 / MSCI CHINA A 等写法）。"""
    return (
        "A股" in n
        or "A50互联互通" in n
        or "MSCICHINAA" in n
        or ("MSCI" in n and "A50" in n)
    )


def _is_cross_border(name: str | None) -> bool:
    """名称是否指向跨境品种；境内例外（如跨境支付）不算。

    若名称是 A 股口径，先剔除 标普/恒生/MSCI 再判：这些词此时只是指数系列名，
    例如 "标普中国A股红利" "MSCI中国A股" "MSCI中国A50互联互通" "恒生A股"
    都是境内 A 股标的。其余跨境词（港股/沪深港/亚洲…）仍照常生效。
    """
    n = _norm_text(name)
    if any(token in n for token in _DOMESTIC_EXCEPTIONS):
        return False
    if _is_a_share_text(n):
        for token in _A_SHARE_IGNORED_CROSS_TOKENS:
            n = n.replace(token.upper(), "")
    return any(token.upper() in n for token in _CROSS_BORDER_TOKENS)


def _is_gold_asset(name: str | None) -> bool:
    """名称是否指向黄金资产（黄金股/黄金产业是权益，不算黄金资产）。"""
    n = _norm_text(name)
    return any(token.upper() in n for token in _GOLD_TOKENS) and not any(
        token.upper() in n for token in _GOLD_EQUITY_TOKENS
    )


# 黄金指数的常见代码/名称片段：深交所 1000_LF 会把黄金 ETF 归入"其它基金"，
# 必须用跟踪指数把黄金捞回来（AU9999 / SHAU / 上海金 / 黄金9999）。
_GOLD_INDEX_CODES = frozenset({"AU9999", "SHAU"})


def _has_gold_signal(name: str | None, official: ExchangeEtfRecord | None) -> bool:
    """ETF 名称或跟踪指数是否指向黄金资产。"""
    if _is_gold_asset(name):
        return True
    if official is None:
        return False
    if (official.tracking_index_code or "").upper() in _GOLD_INDEX_CODES:
        return True
    index_name = _norm_text(official.tracking_index_name)
    return any(token in index_name for token in ("黄金", "上海金", "金9999"))


def _has_futures_signal(official: ExchangeEtfRecord | None) -> bool:
    """跟踪指数名称是否指向商品期货（用于官方目录的"其它基金"细分）。"""
    if official is None:
        return False
    index_name = _norm_text(official.tracking_index_name)
    return any(token.upper() in index_name for token in _FUTURES_TOKENS)


def _official_asset_class(
    name: str | None,
    official: ExchangeEtfRecord | None,
) -> str | None:
    """按交易所官方目录给出资产类别；无法判定返回 None（交给名称规则）。"""
    if official is None:
        return None
    if official.exchange == "SSE":
        return SSE_SUBCLASS_ASSETS.get(official.sub_class or "")
    if official.exchange == "SZSE":
        category = official.investment_category
        if category in SZSE_FIXED_INCOME_CATEGORIES:
            return ASSET_EXCLUDED_FIXED_INCOME
        if category in SZSE_OTHER_EXCLUDED_CATEGORIES:
            # 深交所 1000_LF 会把黄金 ETF 归入"其它基金"（6 只）。先用跟踪
            # 指数（AU9999/SHAU/黄金名）把黄金捞回来，其次识别商品期货；
            # 其余 ABS/混合/无法识别者才按其它排除。
            if _has_gold_signal(name, official):
                return ASSET_GOLD
            if _has_futures_signal(official):
                return ASSET_EXCLUDED_FUTURES
            return ASSET_EXCLUDED_OTHER
        if category == "商品基金":
            return (
                ASSET_GOLD
                if _has_gold_signal(name, official)
                else ASSET_EXCLUDED_FUTURES
            )
        if category == "跨境股票基金":
            # 东财 FTYPE=指数型-海外股票 的兜底分类。
            return ASSET_EXCLUDED_CROSS_BORDER
        if category == "股票基金":
            # 官方只保证"股票基金"；跨境由 ETF 名称或**跟踪指数名称**补判
            # （深市很多"中证沪港深…"产品的短名不含跨境词）。
            if _is_cross_border(name) or _is_cross_border(
                official.tracking_index_name
            ):
                return ASSET_EXCLUDED_CROSS_BORDER
            return ASSET_EQUITY
    return None


def classify_etf_asset(
    name: str | None,
    *,
    symbol: str | None = None,
    registry: "EtfAssetRegistry | None" = None,
    official: ExchangeEtfRecord | None = None,
) -> str:
    """返回 ETF 的资产类别（``ASSET_*`` 之一）。

    判定顺序：登记表显式覆盖 → **交易所官方分类** → 名称规则
    （跨境 → 固收 → 黄金放行 → 期货商品 → REITs → 默认境内权益）。
    官方目录优先于名称，因为子类码/投资类别是交易所口径；官方无法判定时才
    退回名称规则。先排跨境，保证"黄金QDII"不会因名称含黄金而被当成境内黄金。
    """
    if registry is not None and symbol is not None:
        override = registry.asset_classes.get(str(symbol))
        if override:
            return override

    # 明确放行的两只美股宽基；必须在跨境排除之前。
    allowed_us = _allowed_us_class(name, official)
    if allowed_us is not None:
        return allowed_us

    # 跟踪指数名称是跨境判定的重要旁证：深市不少"中证沪港深…"产品的
    # ETF 短名不含跨境词，只有指数名称能识别出来。
    if official is not None and _is_cross_border(official.tracking_index_name):
        return ASSET_EXCLUDED_CROSS_BORDER

    official_class = _official_asset_class(name, official)
    if official_class is not None:
        return official_class

    n = _norm_text(name)
    if _is_cross_border(name):
        return ASSET_EXCLUDED_CROSS_BORDER

    if any(token.upper() in n for token in _FIXED_INCOME_TOKENS):
        return ASSET_EXCLUDED_FIXED_INCOME

    if _is_gold_asset(name):
        return ASSET_GOLD

    if any(token.upper() in n for token in _FUTURES_TOKENS):
        return ASSET_EXCLUDED_FUTURES

    if any(token.upper() in n for token in _REIT_TOKENS):
        return ASSET_EXCLUDED_REIT

    return ASSET_EQUITY


# ---------------------------------------------------------------------------
# 跟踪指数身份
# ---------------------------------------------------------------------------

# 常见基金公司前缀。清洗名称时先剥掉，使"华夏沪深300ETF"与"易方达沪深300ETF"
# 落到同一个身份。只收录明确作为名称开头出现的公司名，避免误伤主题词。
_FUND_COMPANY_PREFIXES: tuple[str, ...] = (
    "华夏", "易方达", "华泰柏瑞", "南方", "嘉实", "广发", "富国", "汇添富",
    "招商", "国泰", "博时", "银华", "天弘", "工银瑞信", "建信", "鹏华",
    "平安", "中银", "兴全", "兴证全球", "华安", "大成", "景顺长城",
    "交银施罗德", "浦银安盛", "华宝", "国投瑞银", "万家", "中欧", "永赢",
    "国联安", "华富", "申万菱信", "海富通", "长盛", "宝盈", "前海开源",
    "创金合信", "西部利得", "方正富邦", "中加", "中融", "中信保诚",
    "国寿安保", "泰康", "新华", "红土创新", "华润元大", "中航", "国海富兰克林",
    "农银汇理", "民生加银", "诺安", "长城", "光大保德信", "摩根", "上投摩根",
    "东方", "东财", "财通", "浙商", "华商", "金鹰", "汇安", "恒生前海",
    "兴银", "西藏东财", "国金", "华泰紫金", "中金", "中信建投", "国信",
)

# 名称后缀（按长度降序匹配，先长后短）。
_NAME_SUFFIXES: tuple[str, ...] = (
    "交易型开放式指数证券投资基金",
    "交易型开放式指数基金",
    "交易型开放式指数",
    "指数型证券投资基金",
    "证券投资基金",
    "指数基金",
    "ETF联接基金",
    "ETF联接",
    "联接基金",
    "联接",
    "LOF基金",
    "LOF",
    "FOF",
    "ETF",
    "基金",
)

# 泛化指数写法归一：把同一指数的不同叫法收敛成同一个身份字符串。
_IDENTITY_SYNONYMS: dict[str, str] = {
    "中证A500": "A500",
    "中证A50": "A50",
    "创业板指": "创业板",
    "创业板指数": "创业板",
    "科创50指数": "科创50",
    "科创100指数": "科创100",
    "中证1000指数": "中证1000",
    "中证500指数": "中证500",
    "沪深300指数": "沪深300",
    "上证50指数": "上证50",
}

# 同一标的指数在不同交易所/数据源的代码写法归一（用于放宽后的美股宽基去重）。
_IDENTITY_CODE_ALIASES: dict[str, str] = {
    "NDX": "US_NDX100",
    "NDX100": "US_NDX100",
    "SPX": "US_SPX500",
    "SP500": "US_SPX500",
    "SPX500": "US_SPX500",
}

_PAREN_RE = re.compile(r"[（(].*?[）)]")


def _strip_trailing_share_class(text: str) -> str:
    """去掉名称末尾的份额类别字母（A/C/E/H/I/Y）。

    只在该字母前面是**非 ASCII** 字符时才去：否则 "AI" 会被误删成 "A"、
    "MSCI" 会被删成 "MSC"。中文名称后的 "红利A" / "创业板E" 才是份额类别。
    """
    if len(text) >= 2 and text[-1] in "ACEHIY" and not text[-2].isascii():
        return text[:-1]
    return text


def _is_enhanced(name: str | None) -> bool:
    """是否增强型 ETF。规避"增强现实"（AR 主题）这一同名不同义的写法。"""
    n = _norm_text(name)
    return "增强" in n and "增强现实" not in n


def clean_etf_name(name: str | None) -> str:
    """把 ETF 名称清洗成可比较的主题/指数代理标识。

    步骤：去括号内容 → 截掉 ``ETF`` 及其后的份额/联接等后缀 → 剥基金公司前缀 →
    去尾部份额类别字母 → 去空白与标点 → 常见指数写法归一。无法得到有效内容时
    回退为归一化后的原名（去空白）。
    """
    original = _norm_text(name)
    if not original:
        return ""

    text = _PAREN_RE.sub("", original)
    # 先按"ETF/基金"截断：ETF 之后通常只剩份额/联接说明，不是身份信息。
    for marker in ("ETF", "交易型开放式指数", "指数基金", "基金"):
        idx = text.find(marker)
        if idx > 0:
            text = text[:idx]
            break
    for suffix in _NAME_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    for prefix in _FUND_COMPANY_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
            break
    # 去掉残余的连接符与标点。
    text = re.sub(r"[\s\-—_·.,，、/\\()（）\[\]【】]+", "", text)
    text = _strip_trailing_share_class(text)
    # 统一的"XX指数"写法去掉尾部"指数"，与直接写"XX"的 ETF 合并。
    if text.endswith("指数") and len(text) > 2:
        text = text[:-2]
    text = _IDENTITY_SYNONYMS.get(text, text)
    return text or original


def tracking_identity(
    symbol: str,
    name: str | None,
    *,
    registry: "EtfAssetRegistry | None" = None,
    official: ExchangeEtfRecord | None = None,
    enhanced_separate: bool = True,
) -> str:
    """返回 ETF 的跟踪指数身份（去重键）。

    - 增强型 ETF 在 ``enhanced_separate=True`` 时固定用 ``增强|<symbol>`` 作为
      身份：同指数的多只增强 ETF **不再合并**，每只各自保留（它们不是同一只
      产品的不同份额，而是各自独立的增强组合）；
    - 其余 ETF：登记表 ``tracking_index[symbol]`` 优先；其次用交易所官方目录的
      跟踪指数代码/名称；最后才用 :func:`clean_etf_name` 的清洗名称作代理。
    """
    if enhanced_separate and _is_enhanced(name):
        return f"增强|{symbol}"
    base: str | None = None
    if registry is not None:
        mapped = registry.tracking_index.get(str(symbol))
        if mapped:
            base = clean_etf_name(mapped) or str(mapped).strip()
    if not base and official is not None:
        if official.tracking_index_code:
            code = official.tracking_index_code.strip()
            base = _IDENTITY_CODE_ALIASES.get(code.upper(), code)
        elif official.tracking_index_name:
            base = clean_etf_name(official.tracking_index_name)
    if not base:
        base = clean_etf_name(name) or _norm_text(name) or str(symbol)
    return f"指数|{base}"


# ---------------------------------------------------------------------------
# 可选登记表（"历史档案"）
# ---------------------------------------------------------------------------

DEFAULT_REGISTRY_PATH = (
    Path(__file__).resolve().parents[3] / "config" / "etf_asset_registry.json"
)


@dataclass(frozen=True)
class EtfAssetRegistry:
    """可选的人工/历史登记表。

    JSON 结构（所有字段可选）::

        {
          "tracking_index": {"510300": "沪深300"},
          "asset_class": {"513100": "excluded_cross_border"},
          "symbols": {
            "510300": {"tracking_index": "沪深300", "asset_class": "equity"}
          }
        }

    ``symbols`` 下的条目会并入另外两张扁平表；显式值优先于名称规则。
    """

    tracking_index: dict[str, str] = field(default_factory=dict)
    asset_classes: dict[str, str] = field(default_factory=dict)


def load_etf_registry(path: str | Path | None = None) -> EtfAssetRegistry:
    """读取可选登记表；文件不存在时返回空表（纯名称规则，不报错）。

    显式传入的路径不存在会报 ``ValueError``——那是用户明确指定的档案，
    静默忽略等于偷偷改口径。默认路径不存在则视为"没有档案"。
    """
    explicit = path is not None
    target = Path(path) if path is not None else DEFAULT_REGISTRY_PATH
    if not target.exists():
        if explicit:
            raise ValueError(f"ETF 登记表不存在: {target}")
        return EtfAssetRegistry()
    try:
        with target.open(encoding="utf-8") as fh:
            payload: Any = json.load(fh)
    except Exception as exc:
        raise ValueError(f"ETF 登记表解析失败: {target}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"ETF 登记表顶层必须是 JSON 对象: {target}")

    tracking = {
        str(k): str(v)
        for k, v in (payload.get("tracking_index") or {}).items()
        if str(v).strip()
    }
    asset_classes = {
        str(k): str(v)
        for k, v in (payload.get("asset_class") or {}).items()
        if str(v).strip()
    }
    for symbol, entry in (payload.get("symbols") or {}).items():
        if not isinstance(entry, dict):
            continue
        if entry.get("tracking_index"):
            tracking[str(symbol)] = str(entry["tracking_index"])
        if entry.get("asset_class"):
            asset_classes[str(symbol)] = str(entry["asset_class"])

    invalid = {
        symbol: value
        for symbol, value in asset_classes.items()
        if value not in ALL_ASSET_CLASSES
    }
    if invalid:
        allowed = "、".join(sorted(ALL_ASSET_CLASSES))
        detail = "；".join(f"{s}={v}" for s, v in sorted(invalid.items()))
        raise ValueError(
            f"ETF 登记表 asset_class 取值非法（{detail}）；可选值: {allowed}"
        )
    return EtfAssetRegistry(
        tracking_index=tracking, asset_classes=asset_classes
    )


# ---------------------------------------------------------------------------
# 面板索引
# ---------------------------------------------------------------------------

INDEX_CACHE_KEY = "etf_dynamic_pool_index"


class EtfPoolSelection(NamedTuple):
    """某决策日的动态池结果（可像元组一样解包）。

    - ``eligible_scope``：通过存在性、流动性、资产分类的**合格范围**，尚未做
      跟踪指数去重与相关性聚类；月度检查可在这个更宽的范围内观察。
    - ``representative_pool``：完成身份去重、暴露组聚类、组内限额后的最终代表池，
      供策略打分选股。
    """

    eligible_scope: list[str]
    representative_pool: list[str]


@dataclass
class EtfDynamicPoolIndex:
    """``panel`` 的一次性预计算索引；只存 ndarray，不持有 DataFrame。

    只收录**资产分类保留**（境内权益/黄金/纳指100/标普500）的标的——被排除的跨境/固收/期货/REIT
    不进入索引，省掉每个决策日的重复判定。各数组按 symbol 对齐：
    ``dates``/``amounts`` 同长且按交易日升序去重；``pct_dates``/``pct_values``
    只含 ``pct_change`` 非缺失的交易日（已 /100 转小数）。
    """

    identities: dict[str, str] = field(default_factory=dict)
    asset_classes: dict[str, str] = field(default_factory=dict)
    dates: dict[str, np.ndarray] = field(default_factory=dict)
    # 上市日：优先交易所官方 listingDate，缺失时回退首根 K 线日期。
    listing_dates: dict[str, np.datetime64] = field(default_factory=dict)
    amounts: dict[str, np.ndarray] = field(default_factory=dict)
    # 与 dates 对齐的收盘价；打分只读 date<=asof 的尾部。
    closes: dict[str, np.ndarray] = field(default_factory=dict)
    # 正成交额且 close>0 的日期/金额（与 amount_history 口径一致），供量能比二分。
    amount_pos_dates: dict[str, np.ndarray] = field(default_factory=dict)
    amount_pos: dict[str, np.ndarray] = field(default_factory=dict)
    pct_dates: dict[str, np.ndarray] = field(default_factory=dict)
    pct_values: dict[str, np.ndarray] = field(default_factory=dict)


def _asof_days(asof: str) -> np.datetime64:
    try:
        return np.datetime64(pd.Timestamp(str(asof)[:10]).date(), "D")
    except Exception as exc:
        raise ValueError(f"无效的 asof 日期: {asof!r}") from exc


def _listing_date(
    official: ExchangeEtfRecord | None,
    first_bar: np.datetime64,
) -> np.datetime64:
    """官方上市日优先；无官方记录或日期非法时回退首根 K 线日期。"""
    if official is not None and official.listing_date:
        try:
            return np.datetime64(pd.Timestamp(official.listing_date).date(), "D")
        except Exception:  # noqa: BLE001 - 非法日期回退 K 线
            pass
    return first_bar


def _aligned_column(
    value_df: pd.DataFrame,
    rows: np.ndarray,
    column: str | None,
) -> np.ndarray:
    """取 ``column`` 并按 ``rows``（已升序去重的原始行号）对齐；缺列返回全 NaN。"""
    if column is None or column not in value_df.columns:
        return np.full(len(rows), np.nan)
    return pd.to_numeric(value_df[column], errors="coerce").to_numpy()[rows]


def build_etf_dynamic_pool_index(
    panel: Mapping[str, Mapping[str, pd.DataFrame]],
    names: Mapping[str, str],
    *,
    registry: EtfAssetRegistry | None = None,
    official: Mapping[str, ExchangeEtfRecord] | None = None,
    enhanced_separate: bool = True,
) -> EtfDynamicPoolIndex:
    """把 ``panel`` 预计算成 :class:`EtfDynamicPoolIndex`。

    成交额只认 ``amount`` 列（口径是元）；缺列则该票无法通过流动性门槛，
    这里保留金额全 NaN，由发现阶段自然剔除。不拿 ``volume`` 冒充成交额——
    成交量与成交额单位不同，混用会把门槛变成不可解释的数字。

    ``official`` 为交易所官方目录（见
    :mod:`app.data_sources.exchange_etf_metadata`）：优先用于资产分类、跟踪
    指数身份与上市日；缺失的标的自动退回名称规则与 K 线首日。
    """
    index = EtfDynamicPoolIndex()
    for symbol, payload in panel.items():
        value_df = payload.get("value") if isinstance(payload, Mapping) else None
        if value_df is None or getattr(value_df, "empty", True):
            continue
        if "date" not in value_df.columns:
            continue

        name = names.get(symbol)
        record = official.get(symbol) if official else None
        asset_class = classify_etf_asset(
            name, symbol=symbol, registry=registry, official=record
        )
        if asset_class not in KEEP_ASSET_CLASSES:
            continue

        parsed = pd.to_datetime(value_df["date"], errors="coerce")
        valid = parsed.notna().to_numpy()
        if not valid.any():
            continue
        parsed = parsed[valid]
        order = np.argsort(parsed.to_numpy(), kind="stable")
        days = parsed.to_numpy()[order].astype("datetime64[D]")
        keep = np.ones(len(days), dtype=bool)
        if len(days) > 1:
            keep[:-1] = days[1:] != days[:-1]
        days = days[keep]
        if len(days) == 0:
            continue
        rows = np.flatnonzero(valid)[order][keep]

        amounts = _aligned_column(value_df, rows, "amount")
        closes = _aligned_column(value_df, rows, "close")
        pct = _aligned_column(value_df, rows, "pct_change")
        pos_amount = (
            np.isfinite(amounts)
            & (amounts > 0)
            & np.isfinite(closes)
            & (closes > 0)
        )

        index.identities[symbol] = tracking_identity(
            symbol,
            name,
            registry=registry,
            official=record,
            enhanced_separate=enhanced_separate,
        )
        index.asset_classes[symbol] = asset_class
        index.dates[symbol] = days
        index.listing_dates[symbol] = _listing_date(record, days[0])
        index.amounts[symbol] = amounts
        index.closes[symbol] = closes
        index.amount_pos_dates[symbol] = days[pos_amount]
        index.amount_pos[symbol] = amounts[pos_amount]
        pct_ok = np.isfinite(pct)
        index.pct_dates[symbol] = days[pct_ok]
        index.pct_values[symbol] = pct[pct_ok] / 100.0
    return index


def _correlation_matrix(
    index: EtfDynamicPoolIndex,
    symbols: list[str],
    asof_d: np.datetime64,
    window_days: int,
    min_obs: int,
) -> np.ndarray:
    """向量化计算候选两两 Pearson 相关（配对完整观测，少 ``min_obs`` 置 NaN）。

    收益矩阵只写一次（numpy 花式索引），再用矩阵乘法一次性得到每对标的的
    共同观测数、均值、协方差与方差，避免逐对 pandas corr。
    """
    n = len(symbols)
    corr = np.full((n, n), np.nan, dtype=float)
    if n == 0:
        return corr

    all_dates: set[np.datetime64] = set()
    for symbol in symbols:
        dates = index.pct_dates[symbol]
        cutoff = int(np.searchsorted(dates, asof_d, side="right"))
        if cutoff:
            all_dates.update(
                dates[max(0, cutoff - window_days):cutoff].tolist()
            )
    if not all_dates:
        return corr
    window = np.array(sorted(all_dates)[-window_days:], dtype="datetime64[D]")
    returns = np.full((n, len(window)), np.nan, dtype=float)
    for row, symbol in enumerate(symbols):
        dates = index.pct_dates[symbol]
        cutoff = int(np.searchsorted(dates, asof_d, side="right"))
        if cutoff == 0:
            continue
        start = max(0, cutoff - window_days)
        tail_dates = dates[start:cutoff]
        positions = np.searchsorted(window, tail_dates)
        valid = positions < len(window)
        returns[row, positions[valid]] = index.pct_values[symbol][start:cutoff][
            valid
        ]

    valid = np.isfinite(returns)
    mask = valid.astype(float)
    count = mask @ mask.T
    values = np.where(valid, returns, 0.0)
    sum_x = values @ mask.T
    sum_xy = values @ values.T
    sum_xx = (values * values) @ mask.T
    min_count = max(2, int(min_obs))
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_x = sum_x / count
        mean_y = sum_x.T / count
        cov = sum_xy / count - mean_x * mean_y
        var_x = sum_xx / count - mean_x * mean_x
        var_y = sum_xx.T / count - mean_y * mean_y
        corr = cov / np.sqrt(var_x * var_y)
    corr[count < min_count] = np.nan
    corr[~np.isfinite(corr)] = np.nan
    diagonal = np.diag(count) >= min_count
    np.fill_diagonal(corr, np.where(diagonal, 1.0, np.nan))
    return corr


def _complete_link_groups(
    corr: np.ndarray,
    symbols: list[str],
    *,
    threshold: float,
) -> list[list[str]]:
    """按完整连接（complete-linkage）把候选聚成暴露组。

    相似度 = 两票日收益 Pearson 相关；共同观测不足 ``min_common_obs`` 的配对视为
    **不可合并**（未知不猜测）。从高相关配对起贪心合并，只有两个簇之间**所有**
    交叉配对都 ≥ ``threshold`` 时才合并——这正是完整连接的定义。

    簇之间不是"有一条边就连通"（那是单连接，会把一条相关链的两端错误并成一组），
    所以不能简单用连通分量代替。
    """
    n = len(symbols)
    if n <= 1:
        return [list(symbols)] if symbols else []

    pos = {symbol: i for i, symbol in enumerate(symbols)}
    values = np.asarray(corr, dtype=float)
    finite = np.isfinite(values)

    # 向量化取上三角中相关 ≥ 阈值的配对，避免 n 较大时的 Python 双层循环。
    row_idx, col_idx = np.triu_indices(n, k=1)
    mask = finite[row_idx, col_idx] & (values[row_idx, col_idx] >= threshold)
    edges = sorted(
        (
            (-float(values[i, j]), int(i), int(j))
            for i, j in zip(row_idx[mask], col_idx[mask])
        )
    )

    cluster_of = list(range(n))
    members: dict[int, list[int]] = {i: [i] for i in range(n)}

    for _value, i, j in edges:
        ci, cj = cluster_of[i], cluster_of[j]
        if ci == cj:
            continue
        left, right = members[ci], members[cj]
        mergeable = True
        for a in left:
            for b in right:
                if not finite[a, b] or values[a, b] < threshold:
                    mergeable = False
                    break
            if not mergeable:
                break
        if not mergeable:
            continue
        # 小 id 吞并大 id，结果稳定。
        members[ci].extend(members.pop(cj))
        for member in right:
            cluster_of[member] = ci

    groups: list[list[str]] = []
    for cluster_members in members.values():
        groups.append([symbols[i] for i in cluster_members])
    groups.sort(key=lambda group: min(pos[s] for s in group))
    return groups


def _dedupe_by_identity(
    candidates: list[str],
    index: EtfDynamicPoolIndex,
    selection_amounts: Mapping[str, float],
) -> list[str]:
    """按跟踪指数身份去重，保留近 N 日成交均额最高的代表。"""
    best: dict[str, str] = {}
    for symbol in candidates:
        identity = index.identities.get(symbol, symbol)
        current = best.get(identity)
        if current is None:
            best[identity] = symbol
            continue
        # 成交均额高者优先；同额取代码更小者，保证可复现。
        current_key = (-selection_amounts.get(current, 0.0), current)
        new_key = (-selection_amounts.get(symbol, 0.0), symbol)
        if new_key < current_key:
            best[identity] = symbol
    return sorted(best.values())


def _cap_by_liquidity(
    symbols: list[str],
    amounts: Mapping[str, float],
    cap: int | None,
) -> list[str]:
    """按成交均额降序排序，并截断到 ``cap``；``None`` 表示不截断。"""
    ordered = sorted(symbols, key=lambda s: (-amounts.get(s, 0.0), s))
    if cap is None:
        return ordered
    return ordered[: max(1, int(cap))]


def discover_dynamic_etf_pool(
    panel: Mapping[str, Mapping[str, pd.DataFrame]],
    names: Mapping[str, str],
    asof: str,
    *,
    min_listing_days: int = 182,
    amount_window_days: int = 120,
    min_positive_days: int = 60,
    min_avg_amount: float = 5_000_000.0,
    corr_window_days: int = 120,
    min_common_obs: int = 60,
    corr_threshold: float = 0.9,
    max_per_group: int = 2,
    max_pool_size: int | None = 80,
    registry: EtfAssetRegistry | None = None,
    official: Mapping[str, ExchangeEtfRecord] | None = None,
    enhanced_separate: bool = True,
    index: EtfDynamicPoolIndex | None = None,
) -> EtfPoolSelection:
    """在 ``asof`` 时点发现全市场 ETF 动态池，返回合格范围与代表池。

    输入窗口一律只读 ``date <= asof`` 的行，无前视。``eligible_scope`` 与
    ``representative_pool`` 都按近 ``amount_window_days`` 成交均额降序
    （同额按代码升序），便于复核与稳定回放。

    ``max_pool_size``（默认 80）是**最终代表池**的流动性上限：按成交均额取前 N。
    ``eligible_scope`` 不截断，仍作为标准化全域/月度检查的合格范围。
    """
    pool_index = (
        index
        if index is not None
        else build_etf_dynamic_pool_index(
            panel,
            names,
            registry=registry,
            official=official,
            enhanced_separate=enhanced_separate,
        )
    )
    asof_d = _asof_days(asof)

    eligible: list[str] = []
    # 近 amount_window_days 个交易日的正成交额日均值：既作流动性门槛，也作后续
    # 身份去重/组内代表排序的度量（不引入第二套成交额口径）。
    selection_amounts: dict[str, float] = {}
    for symbol in pool_index.identities:
        dates = pool_index.dates[symbol]
        cutoff = int(np.searchsorted(dates, asof_d, side="right"))
        if cutoff == 0:
            continue
        listed = pool_index.listing_dates.get(symbol, dates[0])
        if int((asof_d - listed).astype("int64")) < min_listing_days:
            continue
        start = max(0, cutoff - amount_window_days)
        window = pool_index.amounts[symbol][start:cutoff]
        positive = window[np.isfinite(window) & (window > 0)]
        if positive.size < min_positive_days:
            continue
        avg_amount = float(positive.mean())
        if avg_amount < min_avg_amount:
            continue
        eligible.append(symbol)
        selection_amounts[symbol] = avg_amount

    eligible_scope = sorted(
        eligible,
        key=lambda symbol: (-selection_amounts.get(symbol, 0.0), symbol),
    )
    if not eligible_scope:
        return EtfPoolSelection([], [])

    # 3) 跟踪指数身份去重（增强型按 symbol 单独成组）。
    deduped = _dedupe_by_identity(eligible_scope, pool_index, selection_amounts)
    if len(deduped) <= 1:
        return EtfPoolSelection(eligible_scope, deduped)

    # 4) 相关性暴露组聚类。共同观测不足的配对不参与合并。
    corr = _correlation_matrix(
        pool_index,
        deduped,
        asof_d,
        corr_window_days,
        min_common_obs,
    )
    groups = _complete_link_groups(
        corr,
        deduped,
        threshold=corr_threshold,
    )

    # 5) 每个暴露组最多保留 max_per_group 只，按近 N 日成交均额取代表。
    selected: list[str] = []
    for group in groups:
        ranked = sorted(
            group,
            key=lambda symbol: (-selection_amounts.get(symbol, 0.0), symbol),
        )
        selected.extend(ranked[: max(1, int(max_per_group))])

    # 6) 最终代表池按流动性封顶（默认 80），eligible_scope 不截断。
    return EtfPoolSelection(
        eligible_scope,
        _cap_by_liquidity(selected, selection_amounts, max_pool_size),
    )


def discover_dynamic_etf_pool_details(
    panel: Mapping[str, Mapping[str, pd.DataFrame]],
    names: Mapping[str, str],
    asof: str,
    *,
    index: EtfDynamicPoolIndex | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """诊断版：返回候选池与身份/资产分类/暴露组明细（供脚本核对，不接入主流程）。"""
    pool_index = (
        index
        if index is not None
        else build_etf_dynamic_pool_index(
            panel,
            names,
            registry=kwargs.get("registry"),
            official=kwargs.get("official"),
            enhanced_separate=bool(kwargs.get("enhanced_separate", True)),
        )
    )
    selection = discover_dynamic_etf_pool(panel, names, asof, index=pool_index, **kwargs)
    asof_d = _asof_days(asof)
    window_days = int(kwargs.get("amount_window_days", 120))

    def _window_avg(symbol: str) -> float:
        dates = pool_index.dates[symbol]
        cutoff = int(np.searchsorted(dates, asof_d, side="right"))
        start = max(0, cutoff - window_days)
        window = pool_index.amounts[symbol][start:cutoff]
        positive = window[np.isfinite(window) & (window > 0)]
        return float(positive.mean()) if positive.size else 0.0

    def _rows(symbols: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "symbol": symbol,
                "name": names.get(symbol, ""),
                "identity": pool_index.identities.get(symbol, ""),
                "asset_class": pool_index.asset_classes.get(symbol, ""),
                "avg_amount": _window_avg(symbol),
            }
            for symbol in symbols
        ]

    return {
        "asof": str(asof)[:10],
        "eligible_count": len(selection.eligible_scope),
        "count": len(selection.representative_pool),
        "eligible_scope": _rows(selection.eligible_scope),
        "representative_pool": _rows(selection.representative_pool),
        "index_size": len(pool_index.identities),
    }


def etf_dynamic_pool_meta() -> dict[str, object]:
    """返回本模块的池语义元数据，供文档/诊断用。"""
    return {
        "mode": "dynamic-identity-corr-cluster",
        "listing_min_days": 182,
        "liquidity": ">=60 positive-amount days and avg amount >= 5,000,000 in last 120 sessions",
        "asset_classes_kept": sorted(KEEP_ASSET_CLASSES),
        "identity": "registry tracking_index > official index code > cleaned name; enhanced = 增强|<symbol>",
        "official_metadata": "app.data_sources.exchange_etf_metadata (SSE/FUND_LIST, SZSE fund_etf + 1000_lf)",
        "correlation": "120-day daily returns, pairwise complete obs >= 60, complete-linkage at 0.9",
        "group_cap": 2,
        "pool_cap": 80,
        "representative": "highest average amount in the last 120 trading sessions",
        "reused_by": ("etf_rotation_dynamic",),
    }
