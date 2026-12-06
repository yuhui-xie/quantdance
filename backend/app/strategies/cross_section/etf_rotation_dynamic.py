"""ETF 全市场动态轮动：自动选池 + 动量斜率轮动。

与 ``etf_rotation`` 的固定 config 池 / 按 9 大类发现不同，本策略**不预设行业
分类**：每个决策日从全市场 ETF 面板出发，按「流动性 → 资产分类 → 跟踪指数身份
去重 → 收益相关性暴露组聚类」得到动态候选池（通常上百只），再用归一化收盘价
回归斜率（×R²）的横截面 z 值选 top-N 等权持有。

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
5. 对池内成员做动量斜率打分，取得分最高的 ``top_n`` 只，月度调仓。

选池接口返回 ``(eligible_scope, representative_pool)``：前者是尚未身份去重/聚类的
合格范围，后者是最终代表池。每个自然月第一次调用时以**月初第一个交易日**为 asof
计算一次，写入 ``ctx.cache`` 后整月锁定，月度检查日复用同一份池；进入下月才重算。

数据窗口一律只读 ``date <= asof``，无前视。``default_universe="etf_market"``
会一次性载入全市场 ETF 全历史面板，由策略在每个决策日按 asof 自然纳入新上市标的。

注意：全市场 ETF 数量可能超过请求的 ``max_universe``（默认 80/200），批量回测
请显式给足 ``--max-universe``（如 3000），否则面板会先被截断，选池只在该子集内进行。
"""

from __future__ import annotations

import bisect
import sys
from typing import Any

import numpy as np
from pydantic import Field

from app.data_sources.exchange_etf_metadata import load_exchange_etf_metadata
from app.factors.cross_section import zscore
from app.factors.momentum import price_history, slope_momentum
from app.strategies.base import CrossSectionContext, CrossSectionStrategySpec
from app.strategies.cross_section.common import (
    apply_score_threshold_rotation,
    asof_tradeable_row,
    record_decision_pool,
)
from app.strategies.cross_section.decision import (
    DecisionFrequencyParams,
    periodic_decision_dates,
)
from app.strategies.cross_section.etf_dynamic_pool import (
    INDEX_CACHE_KEY,
    EtfPoolSelection,
    build_etf_dynamic_pool_index,
    discover_dynamic_etf_pool,
    load_etf_registry,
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


class EtfDynamicRotationParams(DecisionFrequencyParams):
    top_n: int = Field(
        5, ge=1, le=100, description="等权持有的 ETF 数量（按动量斜率 z 值排序）"
    )
    slope_days: int = Field(
        60, ge=2, le=504, description="归一化收盘价线性回归窗口（交易日数）"
    )
    rotate_threshold: float = Field(
        1.0,
        ge=0.0,
        le=1.0,
        description=(
            "轮动惰性阈值：当前持仓得分不低于新入选标的得分×该阈值时保持不动；"
            "1.0=关闭惰性（默认），越接近 0 惰性越强。"
        ),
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
    if (
        isinstance(cached, dict)
        and cached.get("month") == month
        and isinstance(cached.get("selection"), EtfPoolSelection)
    ):
        return cached["selection"]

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
    ctx.cache[MONTHLY_POOL_CACHE_KEY] = {
        "month": month,
        "asof": pool_asof,
        "selection": selection,
    }
    return selection


def select_etf_dynamic_rotation(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> tuple[list[str], list[dict[str, Any]]]:
    """决策日：取本月锁定的动态池，再在池内做动量斜率横截面排序。"""
    selection = monthly_pool_selection(asof, ctx, params)
    pool = selection.representative_pool
    # 空池也登记：这正是调参时最需要看到的"该日为何无标的可买"。
    record_decision_pool(ctx, asof, pool, source="dynamic_pool")
    if not pool:
        ctx.cache[HOLDINGS_CACHE_KEY] = []
        return [], []

    candidates: list[dict[str, Any]] = []
    for symbol in pool:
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
        history = price_history(value_df, asof)
        if len(history) < params.slope_days:
            continue
        closes = history["close"].astype(float).to_numpy()
        slope = slope_momentum(closes, params.slope_days)
        if slope is None or not np.isfinite(slope):
            continue
        candidates.append(
            {
                "symbol": symbol,
                "name": ctx.names.get(symbol, ""),
                "asof": str(asof)[:10],
                "close": float(row.get("close")),
                "score": float(slope),
                "slope_raw": float(slope),
            }
        )

    if not candidates:
        ctx.cache[HOLDINGS_CACHE_KEY] = []
        return [], []

    z_values = zscore([c["score"] for c in candidates])
    for idx, cand in enumerate(candidates):
        cand["score"] = float(z_values[idx])
    candidates.sort(key=lambda item: (-item["score"], item["symbol"]))
    for idx, cand in enumerate(candidates):
        cand["rank"] = idx + 1

    selected = apply_score_threshold_rotation(
        ctx,
        candidates,
        params.top_n,
        params.rotate_threshold,
        cache_key=HOLDINGS_CACHE_KEY,
    )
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


def _decision_dates(calendar, ctx, params):
    # 首次生成决策日时提示一次面板规模；不改变决策日结果。
    _warn_small_panel(ctx)
    # 决策日历是现成的全市场交易日序列，存下来供"月初交易日"定位，避免再扫面板。
    if CALENDAR_CACHE_KEY not in ctx.cache:
        ctx.cache[CALENDAR_CACHE_KEY] = sorted(
            {str(day)[:10] for day in calendar}
        )
    return periodic_decision_dates(calendar, ctx, params)


STRATEGY = CrossSectionStrategySpec(
    id="etf_rotation_dynamic",
    name="ETF 全市场动态轮动",
    description=(
        "每个决策日从全市场 ETF 自动发现候选池：上市满 182 天、近 120 日有 ≥60 个"
        "正成交额日且日均成交额 ≥500 万；优先用上交所 subClass / 深交所投资类别"
        "排除跨境/固收/期货商品/REITs，保留境内权益与黄金；按跟踪指数身份去重"
        "（官方指数代码优先，其次清洗名称；增强型按代码单独处理、不互相合并）；再用近 120"
        "日日收益的完整连接聚类（相关 ≥0.9、共同观测 ≥60）形成暴露组，每组最多 2 只、"
        "按近 120 日成交均额取代表。池内按归一化收盘价回归斜率（×R²）横截面 z 值月度轮动。"
    ),
    params_model=EtfDynamicRotationParams,
    select=select_etf_dynamic_rotation,
    decision_dates=_decision_dates,
    default_universe="etf_market",
    requires_symbols=False,
    needs_fundamentals=False,
    default_top_n=5,
    warnings=(
        "全市场选池需要足够的 max_universe；默认 80/200 会先截断 ETF 面板。",
    ),
)
