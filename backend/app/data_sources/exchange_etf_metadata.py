"""上交所 / 深交所官方 ETF 目录元数据。

用途：为全市场 ETF 动态池提供**交易所官方**的资产类别与跟踪指数身份，替代
纯名称关键词判断。两家交易所的口径不同，本模块只负责抓取与规范化，不做策略
归类：

- **SSE**：``query.sse.com.cn/commonSoaQuery.do?sqlId=FUND_LIST&fundType=00``
  返回 ``subClass``（官方子类码）、``INDEX_CODE`` / ``INDEX_NAME``（跟踪指数）、
  ``listingDate``。``subClass`` 的已知取值见 :data:`SSE_SUBCLASS_LABELS`。
- **SZSE**：官方 ETF 目录与全基金分类目录。优先取 xlsx（一次请求拿全量）：
  ``www.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx&CATALOGID=fund_etf``
  （含 ``拟合指数``）与 ``CATALOGID=1000_lf``（含 ``投资类别`` / ``上市日期``）。
  xlsx 失败时退回同一官方站点的 JSON 分页接口（``fund.szse.cn`` 的
  ``ShowReport/data``），两条路径都只使用交易所自身数据。
  注意：深交所对高频抓取会直接断连，故必须走本地缓存、低频刷新。
  若官方路径均不可用，再用"新浪 ETF 名单 + 东方财富基础信息"兜底，记录标
  ``source="eastmoney"``；官方恢复后的下次月度刷新（或 force refresh）会优先
  覆盖回官方口径。

缓存：默认写到 ``backend/config/exchange_etf_metadata.json``（随项目提交），
30 天内直接复用本地快照；超过才在运行时**增量更新**一次——用新快照覆盖同代码
记录，保留新快照里没有的旧成员（已退市/更名的历史 ETF）。单次抓取失败时：有
缓存则告警后继续用缓存；无缓存则告警后返回空映射（调用方退回名称规则，不静默
换用第三方数据源）。

本模块只依赖 stdlib + requests/pandas；不依赖策略层，避免循环导入。官方目录是
**当前快照**，回溯历史时类别/指数身份的漂移极小，但“当前目录”本身不构成时点
数据——调用方应知悉这一点。
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

import pandas as pd
import requests

SSE_URL = "https://query.sse.com.cn/commonSoaQuery.do"
SSE_REFERER = "https://www.sse.com.cn/assortment/fund/etf/list/"
SZSE_XLSX_URL = "https://www.szse.cn/api/report/ShowReport"
SZSE_JSON_URL = "https://fund.szse.cn/api/report/ShowReport/data"
SZSE_ETF_REFERER = "https://fund.szse.cn/marketdata/etf/"
SZSE_FUNDS_REFERER = "https://fund.szse.cn/marketdata/fundslist/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
TIMEOUT = 40
ATTEMPTS = 3
# 官方目录变动很慢（新 ETF 上市/更名），默认一个月才增量刷新一次。
# 缓存文件随项目提交在 backend/config/ 下，回测/选股只读本地快照。
CACHE_TTL = timedelta(days=30)
# 抓取失败后的冷却期：避免每次回测都重试正在限流的交易所（深交所尤其明显）。
FAILURE_COOLDOWN = timedelta(hours=1)

# SSE subClass 官方子类码 -> 中文标签（用于诊断；具体归类由策略层决定）。
SSE_SUBCLASS_LABELS: dict[str, str] = {
    "01": "单市场股票（沪）",
    "02": "单市场债券（沪）",
    "03": "跨市场股票（沪深京）",
    "05": "交易型货币基金",
    "06": "黄金",
    "08": "跨市场股票（沪港深京）",
    "09": "科创板股票",
    "31": "跨市场股票（含科创板/创业板）",
    "32": "科创债",
    "33": "跨境",
    "37": "可转债",
}

# 默认放在 config/ 而不是 gitignore 的 data/：快照随项目一起版本化，
# 回测直接读仓库内文件；超过 CACHE_TTL 才在运行时增量刷新。
_CACHE_DIR = Path(__file__).resolve().parents[2] / "config"
_CACHE_FILE = "exchange_etf_metadata.json"
# 失败冷却状态单独放 gitignore 的 data/：避免运行时把 failed_at 写进
# 随项目提交的官方目录快照，污染 git diff。
_STATE_DIR = Path(__file__).resolve().parents[2] / "data" / "exchange_etf_metadata"


@dataclass(frozen=True)
class ExchangeEtfRecord:
    """一条 ETF 目录记录（已规范化，单位/格式统一）。

    ``source`` 标明数据来源：``official``＝交易所官方目录；``eastmoney``＝官方
    接口不可用时由东方财富基础信息兜底（深交所限流时使用）。
    """

    symbol: str
    exchange: str  # "SSE" | "SZSE"
    name: str
    listing_date: str | None  # YYYY-MM-DD
    tracking_index_code: str | None
    tracking_index_name: str | None
    sub_class: str | None  # SSE subClass
    investment_category: str | None  # SZSE 投资类别（股票基金/债券基金/…）
    source: str = "official"


def _warn(message: str) -> None:
    print(f"[exchange_etf_metadata] {message}", file=sys.stderr, flush=True)


def _cache_dir(cache_dir: str | Path | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir)
    env = os.environ.get("QUANTDANCE_ETF_METADATA_CACHE_DIR")
    return Path(env) if env else _CACHE_DIR


def _cache_path(cache_dir: str | Path | None) -> Path:
    return _cache_dir(cache_dir) / _CACHE_FILE


def _text(value: Any) -> str:
    """把 Excel/JSON 里的 None、NaN、空串统一成空字符串。"""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _strip_html(value: Any) -> str:
    text = re.sub(r"<[^>]+>", "", _text(value))
    return html.unescape(text).replace("\xa0", " ").strip()


def _code(value: Any) -> str | None:
    match = re.search(r"(\d{6})", str(value or ""))
    return match.group(1) if match else None


def _date(value: Any) -> str | None:
    text = re.sub(r"\D", "", str(value or ""))
    if len(text) != 8:
        return None
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}"


def _http_get(
    url: str,
    params: Mapping[str, Any],
    *,
    referer: str,
    expect: str = "json",
    user_agent: str | None = None,
) -> requests.Response:
    """带重试的官方 GET；连续失败最后一次异常向上抛。"""
    last: Exception | None = None
    headers = {
        "Referer": referer,
        "User-Agent": user_agent or USER_AGENT,
        "Accept": "*/*",
    }
    for attempt in range(ATTEMPTS):
        try:
            resp = requests.get(url, params=dict(params), headers=headers, timeout=TIMEOUT)
            if resp.status_code != 200 or not resp.content:
                raise RuntimeError(f"HTTP {resp.status_code}, {len(resp.content)} bytes")
            if expect == "json":
                resp.json()  # 提前校验，避免把 HTML 错误页当数据
            return resp
        except Exception as exc:  # noqa: BLE001 - 网络/解析统一重试
            last = exc
            if attempt + 1 < ATTEMPTS:
                time.sleep(1.0 + attempt)
    raise RuntimeError(f"{url} 抓取失败: {last}") from last


# ---------------------------------------------------------------------------
# SSE
# ---------------------------------------------------------------------------


def fetch_sse_etf_records() -> dict[str, ExchangeEtfRecord]:
    """抓取上交所官方 ETF 目录（FUND_LIST，一次请求取全量）。"""
    params = {
        "sqlId": "FUND_LIST",
        "fundType": "00",
        "isPagination": "true",
        "pageHelp.pageSize": "2000",
        "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": "1",
    }
    resp = _http_get(SSE_URL, params, referer=SSE_REFERER)
    payload = resp.json()
    rows = payload.get("result")
    total = int((payload.get("pageHelp") or {}).get("total") or 0)
    if not isinstance(rows, list) or not rows or (total and len(rows) != total):
        raise RuntimeError(f"上交所 ETF 目录不完整: result={len(rows or [])}, total={total}")

    out: dict[str, ExchangeEtfRecord] = {}
    for item in rows:
        if _text(item.get("fundType")) != "00":
            continue
        symbol = _code(item.get("fundCode"))
        name = _text(item.get("secNameFull")) or _text(item.get("fundAbbr"))
        if symbol is None or not name:
            continue
        out[symbol] = ExchangeEtfRecord(
            symbol=symbol,
            exchange="SSE",
            name=name,
            listing_date=_date(item.get("listingDate")),
            tracking_index_code=_text(item.get("INDEX_CODE")) or None,
            tracking_index_name=_text(item.get("INDEX_NAME")) or None,
            sub_class=_text(item.get("subClass")) or None,
            investment_category=None,
            source="official",
        )
    if not out:
        raise RuntimeError("上交所 ETF 目录无有效记录")
    return out


# ---------------------------------------------------------------------------
# SZSE
# ---------------------------------------------------------------------------


def _parse_tracked_index(value: Any) -> tuple[str | None, str | None]:
    """解析深交所 ``拟合指数``（常见为 "399006 创业板指" 或纯代码）。"""
    text = _strip_html(value)
    if not text:
        return None, None
    match = re.match(r"^([A-Za-z0-9.]+)(?:\s+(.+))?$", text)
    if not match:
        return None, text
    code, name = match.group(1), (match.group(2) or "").strip() or None
    return code, name


def _read_szse_xlsx(catalog: str, referer: str) -> pd.DataFrame:
    resp = _http_get(
        SZSE_XLSX_URL,
        {"SHOWTYPE": "xlsx", "CATALOGID": catalog, "TABKEY": "tab1"},
        referer=referer,
        expect="raw",
    )
    if not resp.content.startswith(b"PK"):
        raise RuntimeError("深交所 xlsx 返回的不是 Excel 文件")
    frame = pd.read_excel(io.BytesIO(resp.content), dtype=str)
    if frame.empty:
        raise RuntimeError(f"深交所 {catalog} xlsx 为空")
    return frame


def _fetch_szse_json(catalog: str, *, referer: str, extra: Mapping[str, Any] | None = None):
    """深交所 JSON 分页目录（xlsx 不可用时的同源备用路径）。"""
    rows: list[dict[str, Any]] = []
    page = 1
    pages = 1
    while page <= pages:
        params: dict[str, Any] = {
            "SHOWTYPE": "JSON",
            "CATALOGID": catalog,
            "TABKEY": "tab1",
            "PAGENO": page,
        }
        if extra:
            params.update(extra)
        resp = _http_get(SZSE_JSON_URL, params, referer=referer)
        payload = resp.json()
        item = payload[0] if isinstance(payload, list) and payload else payload
        meta = item.get("metadata") or {}
        pages = max(1, int(meta.get("pagecount") or 1))
        rows.extend(item.get("data") or [])
        page += 1
        # 深交所对高频请求会断连；分页之间留出间隔。
        time.sleep(0.15)
    return rows


def fetch_szse_etf_records() -> dict[str, ExchangeEtfRecord]:
    """抓取深交所官方 ETF 目录 + 全基金分类目录。

    优先 xlsx（每个目录一次请求）；失败时退回 JSON 分页。两条路径都只读交易所
    官方数据。返回按代码合并后的记录。
    """
    etf_rows: list[dict[str, Any]] = []
    class_rows: list[dict[str, Any]] = []
    source = "xlsx"
    try:
        etf = _read_szse_xlsx("fund_etf", SZSE_ETF_REFERER)
        classes = _read_szse_xlsx("1000_lf", SZSE_FUNDS_REFERER)
        etf_rows = etf.to_dict("records")
        class_rows = classes.to_dict("records")
    except Exception as exc:  # noqa: BLE001 - 换同源 JSON 路径
        _warn(f"深交所 xlsx 目录不可用（{exc}），改用 JSON 分页接口")
        source = "json"
        etf_rows = _fetch_szse_json("1945", referer=SZSE_ETF_REFERER)
        class_rows = _fetch_szse_json(
            "1000_lf", referer=SZSE_FUNDS_REFERER, extra={"selectJjlb": "ETF"}
        )

    categories: dict[str, dict[str, str | None]] = {}
    for row in class_rows:
        if source == "xlsx":
            if _text(row.get("基金类别")) != "ETF":
                continue
            symbol = _code(row.get("基金代码"))
            category = _text(row.get("投资类别")) or None
            listing = _date(row.get("上市日期"))
        else:
            symbol = _code(row.get("sys_key"))
            category = _strip_html(row.get("tzlb")) or None
            listing = _date(row.get("ssrq"))
        if symbol:
            categories[symbol] = {"category": category, "listing": listing}

    out: dict[str, ExchangeEtfRecord] = {}
    for row in etf_rows:
        if source == "xlsx":
            symbol = _code(row.get("证券代码"))
            name = _text(row.get("证券简称"))
            index_raw = row.get("拟合指数")
        else:
            symbol = _code(row.get("sys_key"))
            name = _strip_html(row.get("kzjcurl"))
            index_raw = row.get("nhzs")
        if symbol is None or not name:
            continue
        index_code, index_name = _parse_tracked_index(index_raw)
        extra = categories.get(symbol) or {}
        out[symbol] = ExchangeEtfRecord(
            symbol=symbol,
            exchange="SZSE",
            name=name,
            listing_date=extra.get("listing") if isinstance(extra.get("listing"), str) else None,
            tracking_index_code=index_code,
            tracking_index_name=index_name,
            sub_class=None,
            investment_category=extra.get("category") if isinstance(extra.get("category"), str) else None,
            source="official",
        )
    if not out:
        raise RuntimeError("深交所 ETF 目录无有效记录")
    return out


# ---------------------------------------------------------------------------
# 深交所官方接口不可用时的元数据兜底（东方财富基础信息）
#
# 官方 fund.szse.cn / www.szse.cn 对高频抓取会直接断连；此时用项目已有的
# 新浪 ETF 名单确定深市代码，再逐只取东财基础信息（FTYPE/INDEXCODE/INDEXNAME）。
# 记录显式标 source="eastmoney"，官方恢复后月度刷新会优先覆盖回官方口径。
# ---------------------------------------------------------------------------

_EASTMONEY_BASIC_URL = "https://fundmobapi.eastmoney.com/FundMNewApi/FundMNNBasicInformation"
_EASTMONEY_REFERER = "https://fund.eastmoney.com/"


def _eastmoney_category(fund_type: Any, fund_type_code: Any = None) -> str:
    """把东财 FTYPE/FUNDTYPE 映射到与深交所目录一致的粗分类。

    FUNDTYPE 口径：001 股票 / 002 商品 / 003 固收 / 007 QDII。商品与债券的
    FTYPE 常写成"指数型-其他""指数型-固收"，单靠文字会漏，故优先看代码。
    """
    code = _text(fund_type_code)
    if code == "002":
        return "商品基金"
    if code == "003":
        return "债券基金"
    if code == "007":
        return "跨境股票基金"
    text = _text(fund_type)
    if "海外" in text or "QDII" in text.upper():
        return "跨境股票基金"
    if "债券" in text or "固收" in text:
        return "债券基金"
    if "货币" in text:
        return "货币市场基金"
    if "商品" in text:
        return "商品基金"
    if "股票" in text:
        return "股票基金"
    return "其它基金"


def _eastmoney_basic(code: str) -> dict[str, Any]:
    params = {
        "FCODE": code,
        "deviceid": "1",
        "plat": "Android",
        "product": "EFund",
        "version": "6.2.8",
    }
    # 注意：东财对完整 Chrome UA 会返回"网络繁忙"（ErrCode 61136403），
    # 简洁的 "Mozilla/5.0" 才能正常返回数据。
    last: Exception | None = None
    for attempt in range(ATTEMPTS):
        try:
            resp = _http_get(
                _EASTMONEY_BASIC_URL,
                params,
                referer=_EASTMONEY_REFERER,
                user_agent="Mozilla/5.0",
            )
            payload = resp.json()
            if payload.get("Datas"):
                return payload["Datas"]
            last = RuntimeError(
                f"东财返回无数据: ErrCode={payload.get('ErrCode')} "
                f"{payload.get('ErrMsg')}"
            )
        except Exception as exc:  # noqa: BLE001 - 重试
            last = exc
        if attempt + 1 < ATTEMPTS:
            time.sleep(1.0 + attempt)
    raise RuntimeError(f"{code} 东财基础信息抓取失败: {last}")


def fetch_szse_etf_records_via_eastmoney() -> dict[str, ExchangeEtfRecord]:
    """深交所官方接口不可用时，用新浪名单 + 东财基础信息兜底深市 ETF。

    只取深市 ETF 代码段（``15xxxx``）；上市日留空，由选池回退首根 K 线。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from app.data_sources.market_data import fetch_etf_universe

    rows, _note = fetch_etf_universe(10_000)
    codes = sorted({r["symbol"] for r in rows if str(r["symbol"]).startswith("15")})
    if not codes:
        raise RuntimeError("新浪 ETF 名单中没有深市 ETF")

    out: dict[str, ExchangeEtfRecord] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_eastmoney_basic, code): code for code in codes}
        for future in as_completed(futures):
            code = futures[future]
            try:
                data = future.result()
            except Exception:  # noqa: BLE001 - 单只失败跳过
                continue
            name = _text(data.get("SHORTNAME"))
            if not name:
                continue
            out[code] = ExchangeEtfRecord(
                symbol=code,
                exchange="SZSE",
                name=name,
                listing_date=None,
                tracking_index_code=_text(data.get("INDEXCODE")) or None,
                tracking_index_name=_text(data.get("INDEXNAME")) or None,
                sub_class=None,
                investment_category=_eastmoney_category(
                    data.get("FTYPE"), data.get("FUNDTYPE") or data.get("BFUNDTYPE")
                ),
                source="eastmoney",
            )
    if len(out) < 100:
        raise RuntimeError(f"东方财富深市 ETF 兜底记录过少: {len(out)}/{len(codes)}")
    _warn(
        f"深交所官方目录不可用，已用东方财富兜底 {len(out)}/{len(codes)} 只"
        "（source=eastmoney）"
    )
    return out


# ---------------------------------------------------------------------------
# 缓存与统一入口
# ---------------------------------------------------------------------------


def _read_cache(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exchanges": {}}
    try:
        with path.open(encoding="utf-8") as fh:
            payload = json.load(fh)
        if isinstance(payload, dict) and isinstance(payload.get("exchanges"), dict):
            return payload
    except Exception as exc:  # noqa: BLE001
        _warn(f"缓存读取失败，忽略: {path}: {exc}")
    return {"exchanges": {}}


def _entry_is_fresh(entry: Mapping[str, Any]) -> bool:
    try:
        fetched = datetime.fromisoformat(str(entry.get("fetched_at")))
    except Exception:
        return False
    # 官方与东财兜底都按一个月刷新；需要立刻切回官方口径时用 refresh=True。
    return datetime.now() - fetched < CACHE_TTL


def _in_failure_cooldown(entry: Mapping[str, Any]) -> bool:
    try:
        failed = datetime.fromisoformat(str(entry.get("failed_at")))
    except Exception:
        return False
    return datetime.now() - failed < FAILURE_COOLDOWN


def _state_path() -> Path:
    env = os.environ.get("QUANTDANCE_ETF_METADATA_STATE_DIR")
    return Path(env) / "state.json" if env else _STATE_DIR / "state.json"


def _read_state() -> dict[str, str]:
    path = _state_path()
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as fh:
            payload = json.load(fh)
        if isinstance(payload, dict):
            return {str(k): str(v) for k, v in payload.items() if v}
    except Exception:  # noqa: BLE001 - 状态文件损坏不影响主流程
        pass
    return {}


def _write_state(state: Mapping[str, str]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(dict(state), fh, ensure_ascii=False)


def _serialize(records: Mapping[str, ExchangeEtfRecord]) -> dict[str, dict[str, Any]]:
    return {symbol: asdict(record) for symbol, record in records.items()}


def _deserialize(raw: Mapping[str, Any] | None) -> dict[str, ExchangeEtfRecord]:
    out: dict[str, ExchangeEtfRecord] = {}
    for symbol, item in (raw or {}).items():
        if not isinstance(item, dict):
            continue
        try:
            out[str(symbol)] = ExchangeEtfRecord(**item)
        except TypeError:
            continue
    return out


def _write_cache(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    tmp.replace(path)


def load_exchange_etf_metadata(
    *,
    refresh: bool = False,
    cache_dir: str | Path | None = None,
) -> dict[str, ExchangeEtfRecord]:
    """返回 ``{symbol: ExchangeEtfRecord}``；按交易所分别做 30 天缓存。

    - 某所缓存新鲜（< 30 天）：直接复用，不再发请求；
    - 缓存过期/刷新：只重抓该所，并把新快照**增量合并**进旧记录
      （新记录覆盖同代码，旧成员保留）；
    - 某所抓取失败：保留该所旧缓存（若有）继续用，另一所不受影响；
    - 全部失败且无任何缓存：告警并返回空映射，调用方退回名称规则。
    """
    path = _cache_path(cache_dir)
    payload = _read_cache(path)
    exchanges: dict[str, Any] = payload.setdefault("exchanges", {})
    failure_state = _read_state()

    merged: dict[str, ExchangeEtfRecord] = {}
    errors: list[str] = []
    dirty = False
    fetchers_by_exchange = {
        "SSE": (fetch_sse_etf_records,),
        # 深交所官方接口限流时，用东财基础信息兜底（记录标 source=eastmoney）。
        "SZSE": (fetch_szse_etf_records, fetch_szse_etf_records_via_eastmoney),
    }
    for exchange, fetchers in fetchers_by_exchange.items():
        entry = exchanges.get(exchange) or {}
        cached = _deserialize(entry.get("records"))
        if not refresh and _entry_is_fresh(entry):
            merged.update(cached)
            continue
        if not refresh and _in_failure_cooldown(
            {"failed_at": failure_state.get(exchange)}
        ):
            # 刚失败过：本次跳过，避免每次回测都卡在超时/重试上。
            merged.update(cached)
            continue
        fetched: dict[str, ExchangeEtfRecord] | None = None
        last_exc: Exception | None = None
        for fetcher in fetchers:
            try:
                fetched = fetcher()
                break
            except Exception as exc:  # noqa: BLE001 - 试下一个同源/兜底路径
                last_exc = exc
        if fetched is None:
            errors.append(f"{exchange}: {last_exc}")
            merged.update(cached)
            failure_state[exchange] = datetime.now().isoformat(timespec="seconds")
            _write_state(failure_state)
            continue
        # 增量更新：以新快照覆盖同代码记录，保留新快照里没有的旧成员
        # （已退市/更名的历史 ETF 仍可用于早期回测）。
        value = {**cached, **fetched}
        added = len(fetched.keys() - cached.keys())
        changed = sum(
            1 for symbol, record in fetched.items()
            if symbol in cached and cached[symbol] != record
        )
        if cached:
            _warn(
                f"{exchange} 官方目录增量更新：新增 {added}、变更 {changed}、"
                f"保留旧成员 {len(cached.keys() - fetched.keys())}"
            )
        merged.update(value)
        record_source = (
            next(iter(fetched.values())).source if fetched else "official"
        )
        exchanges[exchange] = {
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "source": record_source,
            "records": _serialize(value),
        }
        dirty = True
        if failure_state.pop(exchange, None) is not None:
            _write_state(failure_state)

    if errors:
        _warn("官方 ETF 目录部分抓取失败：" + "；".join(errors))
    if not merged:
        _warn("无可用官方目录且无缓存，退回名称规则")
        return {}

    if dirty:
        _write_cache(path, payload)
    return merged


def exchange_etf_metadata_meta() -> dict[str, object]:
    """返回本模块的元数据说明，供文档/诊断用。"""
    return {
        "sse_endpoint": f"{SSE_URL}?sqlId=FUND_LIST&fundType=00",
        "szse_endpoints": {
            "xlsx": f"{SZSE_XLSX_URL}?SHOWTYPE=xlsx&CATALOGID=fund_etf",
            "json": f"{SZSE_JSON_URL}?SHOWTYPE=JSON&CATALOGID=1945",
        },
        "cache_ttl_hours": CACHE_TTL.total_seconds() / 3600,
        "sse_subclass_labels": dict(SSE_SUBCLASS_LABELS),
    }
