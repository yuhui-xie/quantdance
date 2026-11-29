"""煤炭 ETF 日线 MFI(7) 双入场策略：超卖反弹 + 趋势突破，共用一笔仓位。

策略有两种**独立**入场来源，同一时间只持有一笔仓位（共用资金，不拆两笔）：

- **超卖反弹入场**（``entry_source = oversold``）：
  1. MFI ≤ ``mfi_oversold``（默认 30，由原 20 上调）；
  2. MFI 下降速率过滤：``MA5(MFI)[t] − MA5(MFI)[t−2] ≥ -20``，避免 MFI 断崖下跌
     途中接飞刀；
  3. 信号日收盘价 ``close ≤ MA20 × 1.01``，避免价格已经反弹过多。
- **趋势突破入场**（``entry_source = trend``，空仓时判断）：
  1. MFI 处于 ``55 ~ 80``；
  2. 收盘价突破**此前 60 个交易日最高收盘价**（不含当日）；
  3. 收盘价 > MA60，且不高于 ``MA20 × 1.08``、不高于 ``MA60 × 1.15``（限制追高）。

离场按入场来源区分：

- **超卖反弹单**：MFI ≥ ``mfi_overbought``（默认 80）退出；
- **趋势突破单**：收盘跌破 MA20 退出，或收盘相对「持仓以来最高收盘价」回撤
  ``trend_drawdown_pct``（默认 8%）退出。

两类入场再叠加两条**共同**的持仓失效规则（任一满足即退出）：

- **A. 长时间未反弹**：持仓满 ``min_hold_days``（默认 30 个交易日）后，收盘价
  **同时**低于 MA60 与入场参考价（入场日收盘价）→ 退出；
- **B. 高位动量转弱**：``EMA3(MFI) ≥ mfi_ema_high``（默认 65），且其
  ``mfi_ema_diff_lookback``（默认 3）日差值 **为负**（< 0），同时收盘价跌破 MA20
  → 退出。

纯日线频率，**T+1 成交**：信号在当日收盘后生成，于下一个交易日收盘执行；
指标暖机期不足时不产生信号，不存在未来函数。

示例：

```bash
python -m app.script backtest --strategy coal_etf_mfi_trend --symbol 515220 \\
    --start-date 2021-01-01 --end-date 2026-09-18
```
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from app.backtest_engine import BacktestResult, run_from_signals
from app.factors.money_flow import money_flow_index
from app.strategies.base import BaseBacktestParams, StrategySpec


class CoalEtfMfiTrendParams(BaseModel):
    mfi_period: int = Field(7, ge=2, le=100, description="日线 MFI 窗口（交易日数）")
    mfi_oversold: float = Field(
        30.0, ge=0.0, le=100.0, description="超卖反弹入场的 MFI 上限（默认 30）"
    )
    mfi_overbought: float = Field(
        80.0, ge=0.0, le=100.0, description="超卖反弹单的 MFI 离场阈值（默认 80）"
    )
    mfi_decline_ma: int = Field(
        5, ge=2, le=60, description="MFI 下降速率过滤的平滑均线窗口（默认 MA5）"
    )
    mfi_decline_lookback: int = Field(
        2, ge=1, le=20, description="MFI 下降速率的比较间隔（默认 DAY-2）"
    )
    mfi_decline_floor: float = Field(
        -20.0,
        ge=-100.0,
        le=100.0,
        description="MFI 下降速率下限：MA5(MFI)−MA5(MFI)(DAY-N) 须 ≥ 该值",
    )
    entry_ma_period: int = Field(
        20, ge=2, le=200, description="超卖入场价格位置过滤的均线窗口（默认 MA20）"
    )
    entry_ma_buffer: float = Field(
        0.01,
        ge=0.0,
        le=1.0,
        description="超卖入场收盘价上限：close ≤ MA × (1+该值)，默认 1.01",
    )

    enable_trend_entry: bool = Field(True, description="是否启用趋势突破入场")
    trend_mfi_min: float = Field(
        55.0, ge=0.0, le=100.0, description="趋势突破入场的 MFI 下限（默认 55）"
    )
    trend_mfi_max: float = Field(
        80.0, ge=0.0, le=100.0, description="趋势突破入场的 MFI 上限（默认 80）"
    )
    trend_breakout_lookback: int = Field(
        60, ge=2, le=250, description="趋势突破回看的最高收盘价窗口（默认 60 日）"
    )
    trend_ma_period: int = Field(
        60, ge=2, le=250, description="趋势入场所需站上的均线窗口（默认 MA60）"
    )
    trend_max_ma_entry_mult: float = Field(
        1.08,
        ge=1.0,
        le=2.0,
        description="趋势入场追高上限：close ≤ MA20 × 该值（默认 1.08）",
    )
    trend_max_ma_trend_mult: float = Field(
        1.15,
        ge=1.0,
        le=2.0,
        description="趋势入场追高上限：close ≤ MA60 × 该值（默认 1.15）",
    )
    trend_exit_ma_period: int = Field(
        20, ge=2, le=250, description="趋势突破单跌破即离场的均线窗口（默认 MA20）"
    )
    trend_drawdown_pct: float = Field(
        0.08,
        ge=0.005,
        le=0.9,
        description="趋势突破单相对持仓以来最高收盘价的回撤离场阈值（默认 8%）",
    )

    min_hold_days: int = Field(
        30, ge=1, le=250, description="共同失效规则 A 的持仓天数门槛（默认 30）"
    )
    common_exit_ma_period: int = Field(
        60, ge=2, le=250, description="共同失效规则 A 的趋势均线窗口（默认 MA60）"
    )
    mfi_ema_period: int = Field(
        3, ge=2, le=60, description="共同失效规则 B 的 MFI EMA 窗口（默认 EMA3）"
    )
    mfi_ema_high: float = Field(
        65.0, ge=0.0, le=100.0, description="共同失效规则 B 的 EMA(MFI) 高位阈值（默认 65）"
    )
    mfi_ema_diff_lookback: int = Field(
        3, ge=1, le=20, description="共同失效规则 B 的 EMA(MFI) 差值间隔（默认 3 日）"
    )
    mfi_ema_diff_max: float = Field(
        0.0,
        ge=-100.0,
        le=100.0,
        description="共同失效规则 B 的 EMA(MFI) 差值上限（须小于该值，默认 0 即差值为负）",
    )


def _rolling_mean(values: np.ndarray, window: int) -> np.ndarray:
    return (
        pd.Series(values)
        .rolling(window, min_periods=window)
        .mean()
        .to_numpy()
    )


def _shifted(values: np.ndarray, periods: int) -> np.ndarray:
    """向后平移 periods 个位置（前面补 NaN），对应 DAY−periods。"""
    out = np.full_like(values, np.nan, dtype=float)
    if periods < len(values):
        out[periods:] = values[:-periods]
    return out


def _compute_signals(
    df: pd.DataFrame,
    params: CoalEtfMfiTrendParams,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """返回 (信号数组, 指标 overlay)；信号 1=买入、-1=卖出、0=观望。"""
    close = df["close"].astype(float).to_numpy()
    high = df["high"].astype(float).to_numpy()
    n = len(close)

    mfi = money_flow_index(
        high,
        df["low"].astype(float).to_numpy(),
        close,
        df["volume"].astype(float).to_numpy(),
        period=params.mfi_period,
    )
    mfi_ma = _rolling_mean(mfi, params.mfi_decline_ma)
    mfi_slope = mfi_ma - _shifted(mfi_ma, params.mfi_decline_lookback)

    entry_ma = _rolling_mean(close, params.entry_ma_period)
    trend_ma = _rolling_mean(close, params.trend_ma_period)
    trend_exit_ma = _rolling_mean(close, params.trend_exit_ma_period)
    common_exit_ma = _rolling_mean(close, params.common_exit_ma_period)

    # 突破基准 = 前 lookback 个交易日的最高收盘价（不含当日）。
    breakout_close = (
        pd.Series(close)
        .rolling(params.trend_breakout_lookback, min_periods=params.trend_breakout_lookback)
        .max()
        .shift(1)
        .to_numpy()
    )

    mfi_ema = (
        pd.Series(mfi)
        .ewm(span=params.mfi_ema_period, adjust=False, min_periods=params.mfi_ema_period)
        .mean()
        .to_numpy()
    )
    mfi_ema_diff = mfi_ema - _shifted(mfi_ema, params.mfi_ema_diff_lookback)

    oversold_entry = (
        np.isfinite(mfi)
        & (mfi <= params.mfi_oversold)
        & np.isfinite(mfi_slope)
        & (mfi_slope >= params.mfi_decline_floor)
        & np.isfinite(entry_ma)
        & (close <= entry_ma * (1.0 + params.entry_ma_buffer))
    )
    trend_entry = (
        params.enable_trend_entry
        & np.isfinite(mfi)
        & (mfi >= params.trend_mfi_min)
        & (mfi <= params.trend_mfi_max)
        & np.isfinite(breakout_close)
        & (close > breakout_close)
        & np.isfinite(trend_ma)
        & (close > trend_ma)
        & np.isfinite(entry_ma)
        & (close <= entry_ma * params.trend_max_ma_entry_mult)
        & (close <= trend_ma * params.trend_max_ma_trend_mult)
    )

    signal = np.zeros(n, dtype=np.int8)
    holding = False
    held_days = 0
    entry_price = np.nan
    entry_source = ""
    highest_close = np.nan
    # T+1：当日收盘生成决策，下一交易日收盘执行。
    pending_action = 0
    pending_source = ""

    for i in range(n):
        entered_today = False
        executed = False
        # 1) 在今日收盘执行昨日决策，并写入当日成交信号。
        if pending_action == 1 and not holding:
            holding = True
            held_days = 0
            entry_price = close[i]
            entry_source = pending_source
            highest_close = close[i]
            signal[i] = 1
            entered_today = True
            executed = True
        elif pending_action == -1 and holding:
            holding = False
            held_days = 0
            entry_price = np.nan
            entry_source = ""
            highest_close = np.nan
            signal[i] = -1
            executed = True
        pending_action = 0
        pending_source = ""

        # 成交当日不再用同一收盘价生成新决策，避免同价反向。
        if executed:
            continue

        # 2) 用今日收盘数据生成明日执行的决策。
        if holding:
            if not entered_today:
                held_days += 1
                if np.isfinite(close[i]):
                    highest_close = (
                        close[i] if not np.isfinite(highest_close)
                        else max(highest_close, close[i])
                    )

            if not entered_today:
                exitt = False
                # 按入场来源的基本退出规则。
                if entry_source == "oversold":
                    if np.isfinite(mfi[i]) and mfi[i] >= params.mfi_overbought:
                        exitt = True
                elif entry_source == "trend":
                    if np.isfinite(trend_exit_ma[i]) and close[i] < trend_exit_ma[i]:
                        exitt = True
                    elif (
                        np.isfinite(highest_close)
                        and highest_close > 0
                        and close[i] <= highest_close * (1.0 - params.trend_drawdown_pct)
                    ):
                        exitt = True

                # 共同失效规则 A：满 30 日后仍同时低于 MA60 与入场参考价。
                if (
                    not exitt
                    and held_days >= params.min_hold_days
                    and np.isfinite(common_exit_ma[i])
                    and close[i] < common_exit_ma[i]
                    and np.isfinite(entry_price)
                    and close[i] < entry_price
                ):
                    exitt = True

                # 共同失效规则 B：EMA3(MFI) 高位且 3 日差值为负，价格跌破 MA20。
                if (
                    not exitt
                    and np.isfinite(mfi_ema[i])
                    and mfi_ema[i] >= params.mfi_ema_high
                    and np.isfinite(mfi_ema_diff[i])
                    and mfi_ema_diff[i] < params.mfi_ema_diff_max
                    and np.isfinite(trend_exit_ma[i])
                    and close[i] < trend_exit_ma[i]
                ):
                    exitt = True

                if exitt:
                    pending_action = -1
        else:
            if oversold_entry[i]:
                pending_action = 1
                pending_source = "oversold"
            elif trend_entry[i]:
                pending_action = 1
                pending_source = "trend"

    overlays = {
        "mfi": mfi,
        "mfi_ma": mfi_ma,
        "mfi_slope": mfi_slope,
        "mfi_ema": mfi_ema,
        "ma_entry": entry_ma,
        "ma_trend": trend_ma,
        "breakout_close": breakout_close,
    }
    return signal, overlays


def _run(
    df: pd.DataFrame,
    base: BaseBacktestParams,
    params: CoalEtfMfiTrendParams,
) -> BacktestResult:
    signal, overlays = _compute_signals(df, params)
    return run_from_signals(
        df,
        signal,
        base.initial_cash,
        commission=base.commission,
        stop_loss_pct=base.stop_loss_pct,
        overlays=overlays,
    )


def _signals(
    df: pd.DataFrame,
    base: BaseBacktestParams,
    params: CoalEtfMfiTrendParams,
) -> np.ndarray:
    signal, _ = _compute_signals(df, params)
    return signal


def _min_bars(params: CoalEtfMfiTrendParams) -> int:
    return int(
        max(
            params.trend_breakout_lookback + 1,
            params.trend_ma_period,
            params.common_exit_ma_period,
            params.entry_ma_period,
            params.mfi_period + params.mfi_decline_ma + params.mfi_decline_lookback,
            params.mfi_period + params.mfi_ema_period + params.mfi_ema_diff_lookback,
        )
    )


STRATEGY = StrategySpec(
    id="coal_etf_mfi_trend",
    name="煤炭ETF 日线MFI超卖+趋势突破双入场",
    description=(
        "日线 MFI(7) 双入场：超卖反弹（MFI≤30 + 下降速率≥-20 + 收盘≤MA20×1.01）"
        "与趋势突破（MFI 55~80 + 突破前60日最高收盘 + 站上MA60 + 追高限制）；"
        "按入场来源分别以 MFI≥80、跌破MA20/回撤8%离场，并叠加持仓满30日"
        "双双跌破MA60与入场价、EMA3(MFI)高位且3日差为负转弱两条共同失效规则，"
        "共用一笔仓位，T+1 收盘成交。"
    ),
    params_model=CoalEtfMfiTrendParams,
    min_bars=_min_bars,
    run=_run,
    signals=_signals,
)
