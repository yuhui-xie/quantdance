"""ETF 全市场动态轮动：自动选池 + 动量斜率轮动。

与 ``etf_rotation`` 的固定 config 池 / 按 9 大类发现不同，本策略**不预设行业
分类**：每个决策日从全市场 ETF 面板出发，按「流动性 → 资产分类 → 跟踪指数身份
去重 → 收益相关性暴露组聚类」得到动态候选池（通常上百只），再用归一化收盘价
回归斜率（×R²）的横截面 z 值选 top-N 等权持有。

选池规则（详见 :mod:`app.strategies.cross_section.etf_dynamic_pool`）：

1. **流动性**：上市满 182 个自然日；近 120 个交易日有 ≥60 个正成交额日；该窗口
   正成交额日均值 ≥500 万元；
2. **资产分类**：排除名称/历史档案明确属于跨境、固收、期货商品、REITs 的品种，
   只保留境内权益（宽基/行业/主题）与黄金类；
3. **跟踪指数去重**：每月按 ETF 的跟踪指数身份只留一只（历史成交额最高者）；
   身份未知时用清洗后的名称代理；增强型 ETF 加 ``增强|`` 前缀单独成组；
4. **暴露组聚类**：近 120 个交易日日收益，共同观测 ≥60 才计算相关；以 0.9 为阈值
   做完整连接聚类，每组最多留 2 只（按历史成交额）。
5. 对池内成员做动量斜率打分，取得分最高的 ``top_n`` 只，月度调仓。

数据窗口一律只读 ``date <= asof``，无前视。``default_universe="etf_market"``
会一次性载入全市场 ETF 全历史面板，由策略在每个决策日按 asof 自然纳入新上市标的。

注意：全市场 ETF 数量可能超过请求的 ``max_universe``（默认 80/200），批量回测
请显式给足 ``--max-universe``（如 3000），否则面板会先被截断，选池只在该子集内进行。
"""

from __future__ import annotations

import sys
from typing import Any

import numpy as np
from pydantic import Field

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
    build_etf_dynamic_pool_index,
    discover_dynamic_etf_pool,
    load_etf_registry,
)

# ctx.cache 中保存上一决策日持仓的键，用于得分比例惰性轮动。
HOLDINGS_CACHE_KEY = "etf_rotation_dynamic_holdings"
# ctx.cache 中保存可选登记表的键（一次回测只读一次文件）。
REGISTRY_CACHE_KEY = "etf_rotation_dynamic_registry"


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
            "增强型 ETF 是否单独成组去重：True 时不与同指数普通 ETF 合并；"
            "False 时按同一跟踪指数合并。"
        ),
    )
    pool_registry_path: str | None = Field(
        None,
        description=(
            "可选 ETF 登记表（历史档案）JSON 路径。默认读取 config/etf_asset_registry.json；"
            "文件不存在时只用名称规则。显式传入不存在的路径会报错。"
        ),
    )

    exclude_limit: bool = True
    exclude_suspended: bool = True
    limit_pct_threshold: float = Field(9.5, ge=1.0, le=30.0)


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
            enhanced_separate=params.pool_enhanced_separate,
        )
        ctx.cache[INDEX_CACHE_KEY] = index
    return index


def select_etf_dynamic_rotation(
    asof: str,
    ctx: CrossSectionContext,
    params: EtfDynamicRotationParams,
) -> tuple[list[str], list[dict[str, Any]]]:
    """决策日：先发现动态池，再在池内做动量斜率横截面排序。"""
    index = _pool_index(ctx, params)
    pool = discover_dynamic_etf_pool(
        ctx.panel,
        ctx.names,
        asof,
        min_listing_days=params.pool_min_listing_days,
        amount_window_days=params.pool_amount_window_days,
        min_positive_days=params.pool_min_positive_days,
        min_avg_amount=params.pool_min_avg_amount,
        corr_window_days=params.pool_corr_window_days,
        min_common_obs=params.pool_min_common_obs,
        corr_threshold=params.pool_corr_threshold,
        max_per_group=params.pool_max_per_group,
        enhanced_separate=params.pool_enhanced_separate,
        index=index,
    )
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
    return periodic_decision_dates(calendar, ctx, params)


STRATEGY = CrossSectionStrategySpec(
    id="etf_rotation_dynamic",
    name="ETF 全市场动态轮动",
    description=(
        "每个决策日从全市场 ETF 自动发现候选池：上市满 182 天、近 120 日有 ≥60 个"
        "正成交额日且日均成交额 ≥500 万；排除跨境/固收/期货商品/REITs，保留境内权益"
        "与黄金；按跟踪指数身份去重（未知用清洗名称代理，增强型单独处理）；再用近 120"
        "日日收益的完整连接聚类（相关 ≥0.9、共同观测 ≥60）形成暴露组，每组最多 2 只、"
        "按历史成交额取代表。池内按归一化收盘价回归斜率（×R²）横截面 z 值月度轮动。"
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
