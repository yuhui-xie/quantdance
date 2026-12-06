"""ETF 全市场动态轮动：自动选池 + 动量斜率轮动。

与 ``etf_rotation`` 的固定 config 池 / 按 9 大类发现不同，本策略**不预设行业
分类**：每个决策日从全市场 ETF 面板出发，按「流动性 → 资产分类 → 跟踪指数身份
去重 → 收益相关性暴露组聚类」得到动态候选池（通常上百只），再在
``eligible_scope`` 中**当天可交易**的标的里标准化，按综合分选 top-N 等权持有。

选池规则（详见 :mod:`app.strategies.cross_section.etf_dynamic_pool`）：

1. **流动性**：上市满 182 个自然日；近 120 个交易日有 ≥60 个正成交额日；该窗口
   正成交额日均值 ≥500 万元；
2. **资产分类**：优先用交易所官方目录（SSE `subClass` / SZSE `投资类别`），
   其次用名称/历史档案，排除跨境、固收、期货商品、REITs，只保留境内权益
   （宽基/行业/主题）与黄金类；
3. **跟踪指数去重**：每月按 ETF 的跟踪指数身份只留一只（近 120 日成交均额最高者）；
   身份未知时用清洗后的名称代理；增强型 ETF 固定用 ``增强|<symbol>``，同指数的
   多只增强 ETF **不再互相合并**；
4. **暴露组聚类**：近 120 个交易日日收益，共同观测 ≥60 才计算相关；以 0.9 为阈值
   做完整连接聚类，每组最多留 2 只（按近 120 日成交均额）。
5. **打分与过滤**：综合分 = ``Z(M40) − 0.1×Z(M20) −
   0.1×Z(LOG(5 日均额/10 日均额))``，其中 M40/M20 为 40/20 日归一化收盘价回归
   斜率×R²；z 的均值/标准差取自 ``eligible_scope`` 中当天可交易、因子可算、且通过
   3 道绝对过滤（40 日原始斜率>0、20 日年化波动≤40%、近 10 日涨幅≤10%）的标的。
   买入时同样要求这 3 道过滤通过，且综合分>0；
6. **RSRS 门控**：选出的 top-N 逐票要求 ``RSRS(18,120) > -0.5``，否则不买入、
   不顺位递补（top_n=1 时即空仓）；数据不足（None）放行；
7. **月初保持旧仓**：新目标非现金且与旧仓不同指数时，若旧仓 M40/M20>0、
   收盘≥MA40、未过滤公平分≥第一名-0.5、新旧 120 日收益相关≥0.9（重叠≥60 日），
   则保持旧仓，不轮动到新目标。
8. **月初调仓 + 完整 ISO 周末检查**：决策日 = 月初调仓日 ∪ 每个完整 ISO 周的
   最后一个交易日；周末为 check-only 日，持仓时**不动作**，只有空仓时才尝试补入场。
9. **空仓周度补入场**：空仓时，若某标的的跟踪指数在**最近两个完整 ISO 周**均综合分
   居首，且 RSRS(18,120)>-0.5、M40>0、er20≥0.35，则在周末检查日入场；入场时
   **冻结**与其 120 日收益相关≥0.8（重叠≥60 日）的邻居，持有期内不再买入这些邻居。

选池接口返回 ``(eligible_scope, representative_pool)``：前者是尚未身份去重/聚类的
合格范围，后者是最终代表池；前者同时作为标准化全域。每个自然月第一次调用时以
**月初第一个交易日**为 asof 计算一次，写入 ``ctx.cache`` 后整月锁定，月度检查日
与周度检查日复用同一份池；进入下月才重算（按月分别缓存，跨月比较不互相覆盖）。
全池均值/标准差保留在 ``ctx.cache``，用于给旧仓
（不在本月候选集内）计算公平分，供 ``rotate_threshold<1`` 的惰性轮动比较。

数据窗口一律只读 ``date <= asof``，无前视。``default_universe="etf_market"``
会一次性载入全市场 ETF 全历史面板，由策略在每个决策日按 asof 自然纳入新上市标的。

注意：全市场 ETF 数量可能超过请求的 ``max_universe``（默认 80/200），批量回测
请显式给足 ``--max-universe``（如 3000），否则面板会先被截断，选池只在该子集内进行。
"""

from __future__ import annotations

import bisect
import sys
from datetime import date
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import Field

from app.data_sources.exchange_etf_metadata import load_exchange_etf_metadata
from app.factors.momentum import price_history, slope_momentum
from app.factors.rsrs import rsrs
from app.strategies.base import CrossSectionContext, CrossSectionStrategySpec
from app.strategies.cross_section.common import (
    asof_tradeable_row,
    record_decision_pool,
)
from app.strategies.cross_section.decision import (
    DecisionFrequencyParams,
    decision_dates_by_frequency,
    periodic_decision_dates,
)
from app.strategies.cross_section.etf_dynamic_pool import (
    INDEX_CACHE_KEY,
    EtfPoolSelection,
    build_etf_dynamic_pool_index,
    discover_dynamic_etf_pool,
    load_etf_registry,
)
from app.strategies.cross_section.etf_rotation import (
    annualized_volatility,
    log_amount_spike,
    recent_gain,
)

# ctx.cache 中保存上一决策日持仓的键，用于得分比例惰性轮动。
HOLDINGS_CACHE_KEY = "etf_rotation_dynamic_holdings"
# ctx.cache 中保存可选登记表的键（一次回测只读一次文件）。
REGISTRY_CACHE_KEY = "etf_rotation_dynamic_registry"
# ctx.cache 中保存"本月已锁定的动态池"：月初算一次，整月复用（月度检查同样读它）。
MONTHLY_POOL_CACHE_KEY = "etf_rotation_dynamic_monthly_pool"
# ctx.cache 中保存全市场交易日历的键（用于定位月初第一个交易日）。
CALENDAR_CACHE_KEY = "etf_rotation_dynamic_calendar"
# ctx.cache 中保存交易所官方 ETF 目录（一次回测只加载一次）。
OFFICIAL_METADATA_CACHE_KEY = "etf_rotation_dynamic_official_metadata"
# ctx.cache 中保存本次全池标准化的均值/标准差，供月度检查或旧仓公平分复用。
POOL_STATS_CACHE_KEY = "etf_rotation_dynamic_pool_stats"
# ctx.cache 中保存旧仓（不在候选集内）用全池均值/标准差算出的公平分。
FAIR_SCORE_CACHE_KEY = "etf_rotation_dynamic_fair_scores"
# ctx.cache 中保存「调仓日 / 周检查日」的归属表，供 select 路由 check-only 日。
SCHEDULE_CACHE_KEY = "etf_rotation_dynamic_schedule"
# ctx.cache 中缓存每个完整 ISO 周末的综合分第一名（两连冠判断用）。
WEEKLY_TOP_CACHE_KEY = "etf_rotation_dynamic_weekly_tops"
# ctx.cache 中保存每个持仓入场时冻结的高相关邻居（持有期不再买入）。
FROZEN_NEIGHBORS_CACHE_KEY = "etf_rotation_dynamic_frozen_neighbors"


class EtfDynamicRotationParams(DecisionFrequencyParams):
    decision_anchor: Literal["start", "end"] = Field(
        "start",
        description="月度决策锚点：本策略默认月初首个交易日（与月初锁池一致）",
    )
    top_n: int = Field(
        1, ge=1, le=100, description="等权持有的 ETF 数量（按综合分排序）"
    )
    slope_days: int = Field(
        40, ge=2, le=504, description="长窗 M40：归一化收盘价线性回归窗口（交易日数）"
    )
    short_term_slope_days: int = Field(
        20, ge=2, le=252, description="短窗 M20：用于综合分扣减的斜率窗口"
    )
    short_term_damp_coef: float = Field(
        0.1,
        ge=0.0,
        le=1.0,
        description="综合分中 Z(M20) 的扣减系数（默认 0.1）",
    )
    amount_recent_days: int = Field(
        5, ge=1, le=60, description="量能比的近期窗口：近 N 日成交均额"
    )
    amount_baseline_days: int = Field(
        10, ge=1, le=120, description="量能比的基线窗口：紧邻其前的 N 日成交均额"
    )
    amount_surge_damp_coef: float = Field(
        0.1,
        ge=0.0,
        le=1.0,
        description="综合分中 Z(LOG(5日均额/10日均额)) 的扣减系数（默认 0.1）",
    )
    rotate_threshold: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description=(
            "轮动惰性阈值：当前持仓公平分不低于新入选标的得分×该阈值时保持不动；"
            "1.0=关闭惰性（默认），越接近 0 惰性越强。"
        ),
    )

    # ---- 绝对过滤（买入门槛）----
    require_raw_trend: bool = Field(
        True, description="要求标的自身近 raw_trend_days 日原始回归斜率>0"
    )
    raw_trend_days: int = Field(
        40, ge=2, le=504, description="原始趋势门槛的回归窗口"
    )
    max_annualized_vol: float | None = Field(
        0.40,
        ge=0,
        description="近 vol_lookback 日对数收益年化波动率上限（0.40=40%）；None 关闭",
    )
    vol_lookback: int = Field(20, ge=2, le=250, description="年化波动率回看窗口")
    max_recent_gain_pct: float | None = Field(
        10.0,
        ge=0,
        description="近 recent_gain_days 日简单涨幅上限（%）；None 关闭",
    )
    recent_gain_days: int = Field(10, ge=2, le=250, description="近期涨幅回看窗口")
    require_positive_score: bool = Field(
        True, description="只保留综合分>min_score 的候选；否则空仓"
    )
    min_score: float = Field(0.0, description="综合分下限（默认 0）")

    # ---- 选出后的 RSRS 门控 ----
    rsrs_gate: bool = Field(
        True,
        description=(
            "对选出的 top_n 逐票计算 RSRS(18,120)，rsrs>-0.5 才允许持有；"
            "不达标者本轮不买入、不顺位递补，仓位留现金。RSRS 数据不足时按放行处理。"
        ),
    )
    rsrs_regression_days: int = Field(
        18, ge=2, le=120, description="RSRS high~low 回归窗口"
    )
    rsrs_zscore_days: int = Field(
        120, ge=10, le=500, description="RSRS beta 的时序标准分窗口"
    )
    rsrs_threshold: float = Field(
        -0.5, description="RSRS 门控阈值：必须严格大于该值"
    )

    # ---- 月初新目标与旧仓高度相关时的"保持旧仓"规则 ----
    keep_old_enabled: bool = Field(
        True,
        description=(
            "月初新目标非现金且与旧仓不同指数时，若旧仓 M40/M20>0、收盘>=MA40、"
            "未过滤公平分>=第一名-0.5、且新旧 120 日收益相关>=0.9（重叠>=60 日），"
            "则保持旧仓，不轮动到新目标。"
        ),
    )
    keep_old_corr_window: int = Field(
        120, ge=20, le=504, description="新旧收益相关性的回看交易日数"
    )
    keep_old_min_overlap: int = Field(
        60, ge=2, le=504, description="新旧收益相关所需的最少重叠观测日数"
    )
    keep_old_corr_threshold: float = Field(
        0.9, ge=0.0, le=1.0, description="新旧收益相关性阈值"
    )
    keep_old_score_gap: float = Field(
        0.5, ge=0.0, description="旧仓公平分允许落后第一名的最大分差"
    )
    keep_old_ma_days: int = Field(
        40, ge=2, le=504, description="旧仓收盘价比较的均线窗口（MA40）"
    )

    # ---- 月初空仓后的周度补入场 ----
    weekly_entry_enabled: bool = Field(
        True,
        description=(
            "决策日为「月初调仓 + 完整 ISO 周末检查」；空仓时在周末检查日，若同一"
            "跟踪指数在此前两个完整 ISO 周均综合分居首，且 RSRS>-0.5、M40>0、"
            "er20>=weekly_entry_er_min，则入场。持仓时检查日不动作。"
        ),
    )
    weekly_entry_er_days: int = Field(
        20, ge=2, le=250, description="周度补入场所用的效率系数窗口（默认 er20）"
    )
    weekly_entry_er_min: float = Field(
        0.35, ge=0.0, le=1.0, description="周度补入场要求的最小效率系数（默认 0.35）"
    )
    frozen_neighbor_corr_window: int = Field(
        120, ge=20, le=504, description="入场冻结邻居的收益相关性回看交易日数"
    )
    frozen_neighbor_min_overlap: int = Field(
        60, ge=2, le=504, description="入场冻结邻居所需的最少重叠观测日数"
    )
    frozen_neighbor_corr_threshold: float = Field(
        0.8, ge=0.0, le=1.0, description="入场冻结邻居的收益相关性阈值（默认 0.8）"
    )

    # ---- 动态池 ----
    pool_min_listing_days: int = Field(
        182, ge=30, description="上市时长门槛（自然日，182≈满 6 个月）"
    )
    pool_amount_window_days: int = Field(
        120, ge=30, le=504, description="流动性判定的回看交易日数"
    )
    pool_min_positive_days: int = Field(
        60, ge=1, le=504, description="上述窗口内须有的正成交额交易日数"
    )
    pool_min_avg_amount: float = Field(
        5_000_000.0,
        ge=0,
        description="上述窗口内正成交额的日均值下限（元，500 万=5_000_000）",
    )
    pool_corr_window_days: int = Field(
        120, ge=20, le=504, description="暴露组相关性计算的日收益回看交易日数"
    )
    pool_min_common_obs: int = Field(
        60, ge=2, le=504, description="两两相关所需的最少共同观测交易日数"
    )
    pool_corr_threshold: float = Field(
        0.9, ge=0.0, le=1.0, description="完整连接聚类的相关性阈值"
    )
    pool_max_per_group: int = Field(
        2, ge=1, le=20, description="每个暴露组最多保留的 ETF 数量"
    )
    pool_enhanced_separate: bool = Field(
        True,
        description=(
            "增强型 ETF 是否按代码独立去重：True 时身份为 增强|<symbol>——不与同指数"
            "普通 ETF 合并，也不把同指数的多只增强 ETF 互相合并；False 时按普通"
            "跟踪指数身份合并。"
        ),
    )
    pool_registry_path: str | None = Field(
        None,
        description=(
            "可选 ETF 登记表（历史档案）JSON 路径。默认读取 config/etf_asset_registry.json；"
            "文件不存在时只用名称规则。显式传入不存在的路径会报错。"
        ),
    )
    pool_use_official_metadata: bool = Field(
        True,
        description=(
            "是否使用上交所/深交所官方 ETF 目录（子类码/投资类别/跟踪指数/上市日）"
            "辅助分类与身份去重。目录随项目提交、30 天内直接读本地快照，"
            "超过一个月才增量刷新；抓取失败时有缓存用缓存，无缓存退回名称规则。"
            "默认开启。"
        ),
    )
    pool_official_refresh: bool = Field(
        False,
        description="是否强制刷新交易所官方目录缓存（默认 30 天内直接复用本地快照）。",
    )
    pool_official_cache_dir: str | None = Field(
        None,
        description=(
            "官方目录缓存目录；默认 backend/config/"
            "（可用环境变量 QUANTDANCE_ETF_METADATA_CACHE_DIR 覆盖）。"
        ),
    )

    exclude_limit: bool = True
    exclude_suspended: bool = True
    limit_pct_threshold: float = Field(9.5, ge=1.0, le=30.0)


def _official_metadata(ctx: CrossSectionContext, params: EtfDynamicRotationParams):
    """取得（或首次加载）交易所官方 ETF 目录；关闭时返回空映射。"""
    official = ctx.cache.get(OFFICIAL_METADATA_CACHE_KEY)
    if official is None:
        if params.pool_use_official_metadata:
            official = load_exchange_etf_metadata(
                refresh=params.pool_official_refresh,
                cache_dir=params.pool_official_cache_dir,
            )
        else:
            official = {}
        ctx.cache[OFFICIAL_METADATA_CACHE_KEY] = official
    return official


def _pool_index(ctx: CrossSectionContext, params: EtfDynamicRotationParams):
    """取得（或首次构建）面板预计算索引，跨决策日复用。"""
    index = ctx.cache.get(INDEX_CACHE_KEY)
    if index is None:
        registry = ctx.cache.get(REGISTRY_CACHE_KEY)
        if registry is None:
            registry = load_etf_registry(params.pool_registry_path)
            ctx.cache[REGISTRY_CACHE_KEY] = registry
        index = build_etf_dynamic_pool_index(
            ctx.panel,
            ctx.names,
            registry=registry,
            official=_official_metadata(ctx, params),
            enhanced_separate=params.pool_enhanced_separate,
        )
        ctx.cache[INDEX_CACHE_KEY] = index
    return index


def _trading_calendar(ctx: CrossSectionContext) -> list[str]:
    """面板内全市场交易日历（升序、去重）；一次回测只构建一次。"""
    calendar = ctx.cache.get(CALENDAR_CACHE_KEY)
    if calendar is None:
        days: set[str] = set()
        for payload in ctx.panel.values():
            value = payload.get("value") if payload else None
            if value is None or "date" not in value.columns:
                continue
            days.update(value["date"].astype(str).str[:10].tolist())
        calendar = sorted(days)
        ctx.cache[CALENDAR_CACHE_KEY] = calendar
    return calendar


def _month_first_trading_day(ctx: CrossSectionContext, asof: str) -> str:
    """取 ``asof`` 所在自然月的第一个交易日（月初）；取不到时回退 asof。"""
    month = str(asof)[:7]
    calendar = _trading_calendar(ctx)
    idx = bisect.bisect_left(calendar, f"{month}-01")
    if idx < len(calendar) and calendar[idx][:7] == month:
        return calendar[idx]
    return str(asof)[:10]


def monthly_pool_selection(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> EtfPoolSelection:
    """取得本月锁定的动态池；首次调用时按**月初交易日**计算并写入 cache。

    动态池按自然月锁定：同一个月内无论被决策日还是检查日调用，都返回月初算出的
    同一份 ``(eligible_scope, representative_pool)``，池成员不随月内日期漂移。
    池的计算窗口只读 ``date <= 月初交易日``，因此后续检查日复用也不会引入前视。
    """
    month = str(asof)[:7]
    cached = ctx.cache.get(MONTHLY_POOL_CACHE_KEY)
    months: dict[str, EtfPoolSelection] = {}
    if isinstance(cached, dict) and isinstance(cached.get("months"), dict):
        months = cached["months"]
    if month in months:
        return months[month]

    pool_asof = _month_first_trading_day(ctx, asof)
    selection = discover_dynamic_etf_pool(
        ctx.panel,
        ctx.names,
        pool_asof,
        min_listing_days=params.pool_min_listing_days,
        amount_window_days=params.pool_amount_window_days,
        min_positive_days=params.pool_min_positive_days,
        min_avg_amount=params.pool_min_avg_amount,
        corr_window_days=params.pool_corr_window_days,
        min_common_obs=params.pool_min_common_obs,
        corr_threshold=params.pool_corr_threshold,
        max_per_group=params.pool_max_per_group,
        enhanced_separate=params.pool_enhanced_separate,
        index=_pool_index(ctx, params),
    )
    months[month] = selection
    ctx.cache[MONTHLY_POOL_CACHE_KEY] = {
        "month": month,
        "asof": pool_asof,
        "months": months,
        "selection": selection,
    }
    return selection


def _absolute_filter_failure(
    params: EtfDynamicRotationParams,
    closes: np.ndarray,
    n_bars: int,
) -> str | None:
    """买入前的绝对过滤：原始趋势 → 年化波动 → 近期涨幅。

    返回第一条未通过项的名字；全通过返回 None。只看 asof 之前的收盘价。
    """
    if params.require_raw_trend:
        if n_bars < params.raw_trend_days:
            return "require_raw_trend"
        raw_slope = slope_momentum(closes, params.raw_trend_days)
        if raw_slope is None or not np.isfinite(raw_slope) or raw_slope <= 0:
            return "require_raw_trend"
    if params.max_annualized_vol is not None:
        if n_bars < params.vol_lookback + 1:
            return "max_annualized_vol"
        vol = annualized_volatility(closes, params.vol_lookback)
        if vol is None or vol > params.max_annualized_vol:
            return "max_annualized_vol"
    if params.max_recent_gain_pct is not None:
        if n_bars < params.recent_gain_days + 1:
            return "max_recent_gain_pct"
        gain = recent_gain(closes, params.recent_gain_days)
        if gain is None or gain * 100.0 > params.max_recent_gain_pct:
            return "max_recent_gain_pct"
    return None


def _raw_factors(
    value_df: Any,
    asof: str,
    params: EtfDynamicRotationParams,
) -> dict[str, Any] | None:
    """计算综合分所需的三个原始因子；任一不可得返回 None。

    - ``m40``：近 slope_days 日归一化收盘价回归斜率×R²；
    - ``m20``：近 short_term_slope_days 日同口径斜率；
    - ``amount_log``：LOG(近 5 日成交均额 / 紧邻其前 10 日成交均额)。
    """
    if value_df is None or getattr(value_df, "empty", True):
        return None
    history = price_history(value_df, asof)
    closes = history["close"].astype(float).to_numpy() if len(history) else np.array([])
    if len(closes) < max(params.slope_days, params.short_term_slope_days):
        return None
    m40 = slope_momentum(closes, params.slope_days)
    m20 = slope_momentum(closes, params.short_term_slope_days)
    if (
        m40 is None
        or m20 is None
        or not np.isfinite(m40)
        or not np.isfinite(m20)
    ):
        return None
    amount_log = log_amount_spike(
        value_df,
        asof,
        params.amount_recent_days,
        params.amount_baseline_days,
    )
    if amount_log is None or not np.isfinite(amount_log):
        return None
    return {
        "closes": closes,
        "n_bars": len(closes),
        "m40": float(m40),
        "m20": float(m20),
        "amount_log": float(amount_log),
    }


def _pool_factor_stats(
    selection: EtfPoolSelection,
    ctx: CrossSectionContext,
    asof: str,
    params: EtfDynamicRotationParams,
) -> tuple[dict[str, tuple[float, float]], int, dict[str, dict[str, Any]]]:
    """在 ``eligible_scope`` 全池上计算三个因子的均值/标准差（ddof=0）。

    标准化域是**合格范围中当天可交易的部分**（非最终代表池）：先剔除停牌/
    涨跌停、因子不可算、且**未通过 3 道绝对过滤**（原始斜率>0、年化波动≤上限、
    近期涨幅≤上限）的标的，再算 z；这样不可交易或明显不合格的标的不会稀释均值/
    标准差。代表池成员再从中取分，旧仓公平分也复用同一组均值/标准差。返回同时
    保留每个成员的原始因子，避免候选阶段重复计算。
    """
    values: dict[str, list[float]] = {"m40": [], "m20": [], "amount_log": []}
    raw_by_symbol: dict[str, dict[str, Any]] = {}
    for symbol in selection.eligible_scope:
        payload = ctx.panel.get(symbol)
        value_df = payload.get("value") if payload else None
        if value_df is None or value_df.empty:
            continue
        if asof_tradeable_row(
            value_df,
            asof,
            exclude_suspended=params.exclude_suspended,
            exclude_limit=params.exclude_limit,
            limit_pct_threshold=params.limit_pct_threshold,
        ) is None:
            continue
        raw = _raw_factors(value_df, asof, params)
        if raw is None:
            continue
        # 3 道绝对过滤在标准化之前生效：z 的均值/标准差只取合格标的。
        if _absolute_filter_failure(params, raw["closes"], raw["n_bars"]):
            continue
        raw_by_symbol[symbol] = raw
        values["m40"].append(raw["m40"])
        values["m20"].append(raw["m20"])
        values["amount_log"].append(raw["amount_log"])

    stats: dict[str, tuple[float, float]] = {}
    for key, arr in values.items():
        if len(arr) < 2:
            stats[key] = (0.0, 0.0)
        else:
            stats[key] = (float(np.mean(arr)), float(np.std(arr)))
    return stats, len(values["m40"]), raw_by_symbol


def _composite_score(
    raw: dict[str, Any],
    stats: dict[str, tuple[float, float]],
    params: EtfDynamicRotationParams,
) -> tuple[float, float, float, float]:
    """Z(M40) − coef×Z(M20) − coef×Z(LOG 量能比)；返回总分与三个 z。"""
    def z(key: str, value: float) -> float:
        mean, std = stats.get(key, (0.0, 0.0))
        return 0.0 if std == 0 else (value - mean) / std

    z40 = z("m40", raw["m40"])
    z20 = z("m20", raw["m20"])
    z_amt = z("amount_log", raw["amount_log"])
    score = (
        z40
        - params.short_term_damp_coef * z20
        - params.amount_surge_damp_coef * z_amt
    )
    return float(score), z40, z20, z_amt


def _apply_rotation(
    ctx: CrossSectionContext,
    candidates: list[dict[str, Any]],
    fair_scores: dict[str, float],
    top_n: int,
    threshold: float,
    *,
    cache_key: str,
) -> list[str]:
    """得分比例惰性轮动；旧仓用 ``fair_scores``（全池均值/标准差）+ 当前持仓比较。"""
    selected = [c["symbol"] for c in candidates[:top_n]]
    score_by = {c["symbol"]: float(c["score"]) for c in candidates}
    score_by.update(fair_scores)
    held = list(ctx.cache.get(cache_key) or [])
    if threshold < 1.0 and held and selected:
        held_set = set(held)
        selected_set = set(selected)
        for symbol in held:
            if symbol in selected_set or symbol not in score_by:
                continue
            displaceable = [
                s for s in selected if s not in held_set and s != symbol
            ]
            if not displaceable:
                continue
            weakest = min(displaceable, key=lambda s: score_by[s])
            if score_by[symbol] >= threshold * score_by[weakest]:
                selected_set.discard(weakest)
                selected_set.add(symbol)
        selected = sorted(selected_set, key=lambda s: score_by[s], reverse=True)
    ctx.cache[cache_key] = list(selected)
    return selected


def _rsrs_gate(
    selected: list[str],
    ctx: CrossSectionContext,
    asof: str,
    params: EtfDynamicRotationParams,
    by_symbol: dict[str, dict[str, Any]],
) -> list[str]:
    """对选出的持仓逐票做 RSRS 门控；不达标者不买入、不顺位递补。

    ``RSRS(18,120) > -0.5`` 才持有；**数据不足（None）按放行处理**，不因 K 线
    不够把新上市 ETF 挡在池外（与 etf_rotation 的 ``rsrs_gate`` 约定一致）。
    """
    allowed: list[str] = []
    for symbol in selected:
        payload = ctx.panel.get(symbol)
        value_df = payload.get("value") if payload else None
        history = price_history(value_df, asof) if value_df is not None else None
        result = None
        if history is not None and len(history):
            result = rsrs(
                history,
                regression_days=params.rsrs_regression_days,
                zscore_days=params.rsrs_zscore_days,
            )
        # 数据不足（None）放行；只有算得出来且不达标才否决。
        passed = result is None or float(result.value) > params.rsrs_threshold
        cand = by_symbol.get(symbol)
        if cand is not None:
            cand["rsrs"] = result.value if result is not None else None
            cand["rsrs_beta"] = result.beta if result is not None else None
            cand["rsrs_r2"] = result.r_squared if result is not None else None
            cand["rsrs_z"] = result.zscore if result is not None else None
            cand["rsrs_pass"] = passed
        if passed:
            allowed.append(symbol)
    return allowed


def _daily_return_series(value_df: Any, asof: str) -> pd.Series:
    """取截至 asof 的日收益序列（小数，日期索引）；优先用面板的 pct_change。"""
    if value_df is None or getattr(value_df, "empty", True):
        return pd.Series(dtype=float)
    if "date" not in value_df.columns:
        return pd.Series(dtype=float)
    cols = ["date"] + [
        c for c in ("pct_change", "close") if c in value_df.columns
    ]
    frame = value_df.loc[
        value_df["date"].astype(str).str[:10] <= str(asof)[:10], cols
    ].copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = (
        frame.dropna(subset=["date"])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
    )
    if "pct_change" in frame.columns:
        values = pd.to_numeric(frame["pct_change"], errors="coerce") / 100.0
    else:
        values = pd.to_numeric(frame["close"], errors="coerce").pct_change()
    series = pd.Series(values.to_numpy(dtype=float), index=frame["date"])
    return series.dropna()


def _return_correlation(
    old_value: Any,
    new_value: Any,
    asof: str,
    window: int,
    min_obs: int,
) -> tuple[float | None, int]:
    """新旧标的近 ``window`` 日收益相关；重叠不足 ``min_obs`` 返回 (None, n)。"""
    old_ret = _daily_return_series(old_value, asof)
    new_ret = _daily_return_series(new_value, asof)
    if old_ret.empty or new_ret.empty:
        return None, 0
    joined = pd.concat(
        [old_ret.rename("old"), new_ret.rename("new")],
        axis=1,
        join="inner",
    ).dropna().tail(window)
    if len(joined) < min_obs:
        return None, len(joined)
    corr = float(joined["old"].corr(joined["new"]))
    if not np.isfinite(corr):
        return None, len(joined)
    return corr, len(joined)


def _keep_old_candidate(
    old_symbol: str,
    new_symbol: str,
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
    stats: dict[str, tuple[float, float]],
    fair_scores: dict[str, float],
) -> dict[str, Any] | None:
    """判断旧仓是否满足"月初保持"条件；满足则返回诊断信息，否则 None。"""
    payload = ctx.panel.get(old_symbol)
    old_value = payload.get("value") if payload else None
    # 当日必须有报价且可成交：停牌/涨跌停/无当日行时不保持旧仓（否则会保留一个
    # 实际上无法成交的"旧仓"）。
    if asof_tradeable_row(
        old_value,
        asof,
        exclude_suspended=params.exclude_suspended,
        exclude_limit=params.exclude_limit,
        limit_pct_threshold=params.limit_pct_threshold,
    ) is None:
        return None
    raw = _raw_factors(old_value, asof, params)
    if raw is None:
        return None
    if raw["m40"] <= 0 or raw["m20"] <= 0:
        return None
    closes = raw["closes"]
    if len(closes) < params.keep_old_ma_days:
        return None
    ma = float(closes[-params.keep_old_ma_days:].mean())
    if float(closes[-1]) < ma:
        return None

    index = _pool_index(ctx, params)
    old_identity = index.identities.get(old_symbol)
    new_identity = index.identities.get(new_symbol)
    if old_identity is not None and old_identity == new_identity:
        return None  # 同一指数不算"新旧不同指数"

    new_payload = ctx.panel.get(new_symbol)
    new_value = new_payload.get("value") if new_payload else None
    corr, overlap = _return_correlation(
        old_value,
        new_value,
        asof,
        params.keep_old_corr_window,
        params.keep_old_min_overlap,
    )
    if corr is None or corr < params.keep_old_corr_threshold:
        return None

    score = fair_scores.get(old_symbol)
    if score is None:
        score = _composite_score(raw, stats, params)[0]
    return {
        "symbol": old_symbol,
        "raw": raw,
        "ma": ma,
        "close": float(closes[-1]),
        "score": score,
        "corr": corr,
        "overlap": overlap,
        "new_symbol": new_symbol,
    }


def _efficiency_ratio(closes: np.ndarray, days: int) -> float | None:
    """Kaufman 效率系数：|净位移| / 总位移（对数收盘价，近 ``days`` 日）。"""
    closes = np.asarray(closes, dtype=float)
    if closes.size < days + 1:
        return None
    window = closes[-(days + 1):]
    if not np.all(np.isfinite(window)) or np.any(window <= 0):
        return None
    log_p = np.log(window)
    direction = float(abs(log_p[-1] - log_p[0]))
    volatility = float(np.abs(np.diff(log_p)).sum())
    return direction / volatility if volatility > 0 else 0.0


def _prev_iso_week_end(asof: str, ctx: CrossSectionContext) -> str | None:
    """``asof`` 所在 ISO 周之前、最近一个完整 ISO 周的最后交易日。"""
    calendar = _trading_calendar(ctx)
    key = str(asof)[:10]
    idx = bisect.bisect_right(calendar, key) - 1
    if idx < 0:
        return None
    current = date.fromisoformat(calendar[idx]).isocalendar()[:2]
    j = idx - 1
    while j >= 0:
        if date.fromisoformat(calendar[j]).isocalendar()[:2] != current:
            return calendar[j]
        j -= 1
    return None


def _rank_candidates(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
    selection: EtfPoolSelection,
    stats: dict[str, tuple[float, float]],
    raw_by_symbol: dict[str, dict[str, Any]],
    *,
    exclude: set[str] | None = None,
) -> list[dict[str, Any]]:
    """代表池内按综合分排序的候选（已含可交易与绝对过滤）。"""
    exclude = exclude or set()
    candidates: list[dict[str, Any]] = []
    for symbol in selection.representative_pool:
        if symbol in exclude:
            continue
        payload = ctx.panel.get(symbol)
        value_df = payload.get("value") if payload else None
        if value_df is None or value_df.empty:
            continue
        row = asof_tradeable_row(
            value_df,
            asof,
            exclude_suspended=params.exclude_suspended,
            exclude_limit=params.exclude_limit,
            limit_pct_threshold=params.limit_pct_threshold,
        )
        if row is None:
            continue
        raw = raw_by_symbol.get(symbol)
        if raw is None:
            raw = _raw_factors(value_df, asof, params)
        if raw is None:
            continue
        if _absolute_filter_failure(params, raw["closes"], raw["n_bars"]):
            continue
        score, z40, z20, z_amt = _composite_score(raw, stats, params)
        if params.require_positive_score and score <= params.min_score:
            continue
        candidates.append(
            {
                "symbol": symbol,
                "name": ctx.names.get(symbol, ""),
                "asof": str(asof)[:10],
                "close": float(row.get("close")),
                "score": score,
                "m40": raw["m40"],
                "m20": raw["m20"],
                "amount_log": raw["amount_log"],
                "z_m40": z40,
                "z_m20": z20,
                "z_amount_log": z_amt,
            }
        )
    candidates.sort(key=lambda item: (-item["score"], item["symbol"]))
    for idx, cand in enumerate(candidates):
        cand["rank"] = idx + 1
    return candidates


def _weekly_top_candidate(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> dict[str, Any] | None:
    """某个完整 ISO 周末的综合分第一名（按周末日期缓存，避免重复计算）。"""
    cache = ctx.cache.get(WEEKLY_TOP_CACHE_KEY)
    if not isinstance(cache, dict):
        cache = {}
        ctx.cache[WEEKLY_TOP_CACHE_KEY] = cache
    key = str(asof)[:10]
    if key in cache:
        return cache[key]

    selection = monthly_pool_selection(key, ctx, params)
    if not selection.representative_pool:
        cache[key] = None
        return None
    stats, _, raw_by = _pool_factor_stats(selection, ctx, key, params)
    candidates = _rank_candidates(key, ctx, params, selection, stats, raw_by)
    if not candidates:
        cache[key] = None
        return None
    top = candidates[0]
    index = _pool_index(ctx, params)
    info = {
        "symbol": top["symbol"],
        "identity": index.identities.get(top["symbol"]),
        "score": top["score"],
    }
    cache[key] = info
    return info


def _freeze_neighbors(
    symbol: str,
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
    selection: EtfPoolSelection,
) -> list[str]:
    """入场时冻结与持仓高相关的邻居；持有期内不再买入这些邻居。"""
    frozen_map = ctx.cache.get(FROZEN_NEIGHBORS_CACHE_KEY)
    if not isinstance(frozen_map, dict):
        frozen_map = {}
        ctx.cache[FROZEN_NEIGHBORS_CACHE_KEY] = frozen_map
    if symbol in frozen_map:
        return frozen_map[symbol]

    payload = ctx.panel.get(symbol)
    chosen_value = payload.get("value") if payload else None
    neighbors: list[str] = []
    if chosen_value is not None and not getattr(chosen_value, "empty", True):
        for other in selection.eligible_scope:
            if other == symbol:
                continue
            other_payload = ctx.panel.get(other)
            other_value = other_payload.get("value") if other_payload else None
            corr, _ = _return_correlation(
                chosen_value,
                other_value,
                asof,
                params.frozen_neighbor_corr_window,
                params.frozen_neighbor_min_overlap,
            )
            if corr is not None and corr >= params.frozen_neighbor_corr_threshold:
                neighbors.append(other)
    frozen_map[symbol] = sorted(neighbors)
    return frozen_map[symbol]


def _frozen_neighbors_for(ctx: CrossSectionContext, held: list[str]) -> set[str]:
    frozen_map = ctx.cache.get(FROZEN_NEIGHBORS_CACHE_KEY)
    if not isinstance(frozen_map, dict):
        return set()
    out: set[str] = set()
    for symbol in held:
        out.update(frozen_map.get(symbol, ()))
    return out - set(held)


def _weekly_check_selection(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> tuple[list[str], list[dict[str, Any]]]:
    """完整 ISO 周末检查日：持仓不动作；空仓时才尝试「两连冠」补入场。"""
    held = list(ctx.cache.get(HOLDINGS_CACHE_KEY) or [])
    if held:
        return held, []
    if not params.weekly_entry_enabled:
        return [], []

    selection = monthly_pool_selection(asof, ctx, params)
    record_decision_pool(
        ctx, asof, selection.representative_pool, source="weekly_check"
    )
    if not selection.representative_pool:
        return [], []
    stats, _, raw_by = _pool_factor_stats(selection, ctx, asof, params)
    candidates = _rank_candidates(asof, ctx, params, selection, stats, raw_by)
    if not candidates:
        return [], []
    top_now = candidates[0]

    prev_day = _prev_iso_week_end(asof, ctx)
    if prev_day is None:
        return [], []
    top_prev = _weekly_top_candidate(prev_day, ctx, params)
    if top_prev is None:
        return [], []

    index = _pool_index(ctx, params)
    ident_now = index.identities.get(top_now["symbol"])
    if ident_now is None or ident_now != top_prev.get("identity"):
        return [], []

    raw = raw_by.get(top_now["symbol"])
    if raw is None or raw["m40"] <= 0:
        return [], []
    er = _efficiency_ratio(raw["closes"], params.weekly_entry_er_days)
    if er is None or er < params.weekly_entry_er_min:
        return [], []

    if params.rsrs_gate:
        by_symbol = {top_now["symbol"]: top_now}
        if not _rsrs_gate([top_now["symbol"]], ctx, asof, params, by_symbol):
            return [], []

    _freeze_neighbors(top_now["symbol"], asof, ctx, params, selection)
    ctx.cache[HOLDINGS_CACHE_KEY] = [top_now["symbol"]]
    top_now.update(
        {
            "role": "weekly_entry",
            "prev_symbol": top_prev["symbol"],
            "er20": er,
        }
    )
    return [top_now["symbol"]], [top_now]


def select_etf_dynamic_rotation(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> tuple[list[str], list[dict[str, Any]]]:
    """决策日：取本月锁定的动态池，全池标准化后选第一名并做 RSRS 门控。"""
    # 完整 ISO 周末 = check-only 日：持仓不动作，空仓时才尝试周度补入场。
    schedule = ctx.cache.get(SCHEDULE_CACHE_KEY)
    if params.weekly_entry_enabled and isinstance(schedule, dict):
        asof_key = str(asof)[:10]
        pending = schedule.get("checks") or set()
        if asof_key in pending and asof_key not in (schedule.get("rebalance") or set()):
            # 消费掉：同一日期只路由一次（报告末尾的"当前推荐"会再调一次 select）。
            pending.discard(asof_key)
            schedule["checks"] = pending
            return _weekly_check_selection(asof_key, ctx, params)

    selection = monthly_pool_selection(asof, ctx, params)
    pool = selection.representative_pool
    # 空池也登记：这正是调参时最需要看到的"该日为何无标的可买"。
    record_decision_pool(ctx, asof, pool, source="dynamic_pool")
    if not pool:
        ctx.cache[HOLDINGS_CACHE_KEY] = []
        return [], []

    # 标准化域 = eligible_scope 中当天可交易、因子可算的标的；均值/标准差保留在
    # cache，供旧仓公平分复用。
    stats, stat_count, raw_by_symbol = _pool_factor_stats(
        selection, ctx, asof, params
    )
    ctx.cache[POOL_STATS_CACHE_KEY] = {
        "asof": str(asof)[:10],
        "count": stat_count,
        "stats": stats,
    }

    # 旧仓公平分：不施加任何买入过滤（用户口径：不过滤公平分），只要因子可算，
    # 就用同一组全池均值/标准差算分。放在候选为空早退之前，保证公平分始终可查。
    held = list(ctx.cache.get(HOLDINGS_CACHE_KEY) or [])
    fair_scores: dict[str, float] = {}
    for symbol in held:
        raw = raw_by_symbol.get(symbol)
        if raw is None:
            payload = ctx.panel.get(symbol)
            value_df = payload.get("value") if payload else None
            raw = _raw_factors(value_df, asof, params)
        if raw is None:
            continue
        fair_scores[symbol] = _composite_score(raw, stats, params)[0]
    ctx.cache[FAIR_SCORE_CACHE_KEY] = dict(fair_scores)

    # 持有期内不买入入场时冻结的高相关邻居，避免在冗余 ETF 之间来回换手。
    frozen = _frozen_neighbors_for(ctx, held)
    candidates = _rank_candidates(
        asof,
        ctx,
        params,
        selection,
        stats,
        raw_by_symbol,
        exclude=frozen,
    )

    if not candidates:
        if held and frozen:
            # 唯一可买的都是已冻结邻居：保持旧仓，不为了"不买邻居"而清仓。
            ctx.cache[HOLDINGS_CACHE_KEY] = list(held)
            return held, []
        ctx.cache[HOLDINGS_CACHE_KEY] = []
        return [], []

    selected = _apply_rotation(
        ctx,
        candidates,
        fair_scores,
        params.top_n,
        params.rotate_threshold,
        cache_key=HOLDINGS_CACHE_KEY,
    )

    # RSRS 门控：选出的第一名（或 top_n）逐票检查，不达标不顺位递补。
    if params.rsrs_gate:
        by_symbol = {c["symbol"]: c for c in candidates}
        selected = _rsrs_gate(selected, ctx, asof, params, by_symbol)
        ctx.cache[HOLDINGS_CACHE_KEY] = list(selected)

    # 月初保持旧仓：新目标非现金、与旧仓不同指数，但两者高度相关且旧仓仍健康时，
    # 不为了"换一个名字"而轮动。旧仓的公平分不做买入过滤，只要求不落后第一名太多。
    if (
        params.keep_old_enabled
        and selected
        and held
        and str(asof)[:10] == _month_first_trading_day(ctx, asof)
    ):
        score_by = {c["symbol"]: float(c["score"]) for c in candidates}
        score_by.update(fair_scores)
        first_new = selected[0]
        new_score = score_by.get(first_new)
        kept: dict[str, Any] | None = None
        if new_score is not None:
            for old_symbol in held:
                if old_symbol == first_new or old_symbol in selected:
                    continue
                info = _keep_old_candidate(
                    old_symbol,
                    first_new,
                    asof,
                    ctx,
                    params,
                    stats,
                    fair_scores,
                )
                if info is None:
                    continue
                if info["score"] < new_score - params.keep_old_score_gap:
                    continue
                if kept is None or info["score"] > kept["score"]:
                    kept = info
        if kept is not None:
            old_symbol = kept["symbol"]
            selected = [
                old_symbol
            ] + [s for s in selected if s != first_new and s != old_symbol]
            ctx.cache[HOLDINGS_CACHE_KEY] = list(selected)
            diagnostic = {
                "m40": kept["raw"]["m40"],
                "m20": kept["raw"]["m20"],
                "amount_log": kept["raw"]["amount_log"],
                "ma40": kept["ma"],
                "corr_new": kept["corr"],
                "overlap_days": kept["overlap"],
                "role": "keep_old",
                "replaced": first_new,
            }
            existing = next(
                (c for c in candidates if c["symbol"] == old_symbol), None
            )
            if existing is not None:
                existing.update(diagnostic)
            else:
                candidates.append(
                    {
                        "symbol": old_symbol,
                        "name": ctx.names.get(old_symbol, ""),
                        "asof": str(asof)[:10],
                        "close": kept["close"],
                        "score": kept["score"],
                        "rank": len(candidates) + 1,
                        **diagnostic,
                    }
                )

    # 新入场：冻结该标的高相关邻居，供持有期内"防重复"使用。
    for symbol in selected:
        if symbol not in held:
            _freeze_neighbors(symbol, asof, ctx, params, selection)

    selected_set = set(selected)
    for cand in candidates:
        cand["selected"] = cand["symbol"] in selected_set
    return selected, candidates


def _warn_small_panel(ctx: CrossSectionContext) -> None:
    """面板明显小于全市场 ETF 数量时提示 max_universe 可能截断了池。"""
    if len(ctx.panel) >= 300:
        return
    print(
        f"[etf_rotation_dynamic] 面板仅 {len(ctx.panel)} 只 ETF，可能被请求的 "
        "max_universe 截断；全市场动态选池请给足 --max-universe（如 3000）。",
        file=sys.stderr,
        flush=True,
    )


def _schedule(
    calendar, ctx, params
) -> tuple[list[str], list[str]]:
    """拆出 (月初调仓日, 完整 ISO 周末检查日)。"""
    rebalance = periodic_decision_dates(calendar, ctx, params)
    checks: list[str] = []
    if params.weekly_entry_enabled:
        checks = decision_dates_by_frequency(calendar, frequency="weekly")
        first = min(rebalance) if rebalance else ""
        # 首个调仓日之前还没有"月初空仓"，检查点无意义。
        if first:
            checks = [day for day in checks if day >= first]
    return rebalance, checks


def _decision_dates(calendar, ctx, params):
    # 首次生成决策日时提示一次面板规模；不改变决策日结果。
    _warn_small_panel(ctx)
    # 决策日历是现成的全市场交易日序列，存下来供"月初交易日"定位，避免再扫面板。
    if CALENDAR_CACHE_KEY not in ctx.cache:
        ctx.cache[CALENDAR_CACHE_KEY] = sorted(
            {str(day)[:10] for day in calendar}
        )
    rebalance, checks = _schedule(calendar, ctx, params)
    # 供 select 区分「完整 ISO 周末 check-only 日」。
    ctx.cache[SCHEDULE_CACHE_KEY] = {
        "rebalance": set(rebalance),
        "checks": set(checks),
    }
    return sorted(set(rebalance) | set(checks))


def _check_days(calendar, ctx, params) -> set[str]:
    rebalance, checks = _schedule(calendar, ctx, params)
    return set(checks) - set(rebalance)


STRATEGY = CrossSectionStrategySpec(
    id="etf_rotation_dynamic",
    name="ETF 全市场动态轮动",
    description=(
        "每个决策日从全市场 ETF 自动发现候选池：上市满 182 天、近 120 日有 ≥60 个"
        "正成交额日且日均成交额 ≥500 万；优先用上交所 subClass / 深交所投资类别"
        "排除跨境/固收/期货商品/REITs，保留境内权益与黄金；按跟踪指数身份去重"
        "（官方指数代码优先，其次清洗名称；增强型按代码单独处理、不互相合并）；再用近 120"
        "日日收益的完整连接聚类（相关 ≥0.9、共同观测 ≥60）形成暴露组，每组最多 2 只、"
        "按近 120 日成交均额取代表。先筛出 eligible_scope 中当天可交易且因子可算的标的"
        "做标准化，再按 "
        "Z(M40)−0.1Z(M20)−0.1Z(LOG 5/10 日成交均额比) 选 top-N；叠加 40 日原始斜率>0、"
        "20 日年化波动≤40%、近 10 日涨幅≤10%、综合分>0，选出后再过 RSRS(18,120)>-0.5 "
        "门控，不达标空仓（数据不足放行）；月初新目标与旧仓不同指数但高度相关、"
        "旧仓仍健康且公平分不落后时保持旧仓。决策日为月初调仓日 + 完整 ISO 周末"
        "检查日：持仓时周末不动作，空仓时若同一跟踪指数连续两个完整 ISO 周综合分"
        "居首且 RSRS>-0.5、M40>0、er20≥0.35 则补入场；入场冻结 120 日相关性≥0.8"
        "（重叠≥60 日）的邻居，持有期内不再买入。"
    ),
    params_model=EtfDynamicRotationParams,
    select=select_etf_dynamic_rotation,
    decision_dates=_decision_dates,
    check_days=_check_days,
    default_universe="etf_market",
    requires_symbols=False,
    needs_fundamentals=False,
    default_top_n=1,
    warnings=(
        "全市场选池需要足够的 max_universe；默认 80/200 会先截断 ETF 面板。",
    ),
)
