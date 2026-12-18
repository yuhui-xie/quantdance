"""煤炭 ETF 日线三因子策略：Wilder RSI(9) + BIAS(40) + MFI(7)，各占 1/3 仓位。

策略把账户均分为三份**独立子仓位**（各 ``initial_cash / 3``），三路因子各自
全仓进出自己那份，互不共享、互不递补；任一天的总仓位 = 当前处于多头状态的
因子路数 × 1/3（0 / 1/3 / 2/3 / 1）：

- **RSI 路**（Wilder RSI(9)）：``RSI ≤ 35`` 建仓，``RSI ≥ 70`` 清仓；
- **BIAS 路**（BIAS(40) = (close/MA40 − 1) × 100%）：``BIAS < -3%`` 建仓，
  ``BIAS ≥ +8%`` 清仓；
- **MFI 路**（MFI(7)）：``MFI ≤ 30`` 建仓，``MFI ≥ 80`` 清仓。

状态型语义：进入阈值与退出阈值之间保持当前持仓状态不变；指标暖机期为 NaN 时
不触发、维持原状态。

**T+1 开盘成交**：收盘后按当日指标更新三路目标状态，下一交易日**开盘价**执行
该路 sleeve 的全仓买入/卖出，当日权益按收盘价估值。不存在未来函数。

示例：

```bash
python -m app.script backtest --strategy coal_etf_3factor --symbol 515220 \\
    --start-date 2021-01-01 --end-date 2026-09-18
```
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

from app.backtest_engine import BacktestResult, metrics_from_equity
from app.factors.money_flow import money_flow_index
from app.factors.trend import wilder_rsi
from app.strategies.base import BaseBacktestParams, StrategySpec

# 三路因子，各占 1/3 仓位
LEG_COUNT = 3
LEG_NAMES = ("rsi", "bias", "mfi")


class CoalEtf3FactorParams(BaseModel):
    rsi_period: int = Field(9, ge=2, le=100, description="Wilder RSI 窗口（交易日数）")
    rsi_buy: float = Field(
        35.0, ge=0.0, le=100.0, description="RSI 建仓阈值：RSI ≤ 该值建仓"
    )
    rsi_sell: float = Field(
        70.0, ge=0.0, le=100.0, description="RSI 清仓阈值：RSI ≥ 该值清仓"
    )
    bias_period: int = Field(40, ge=2, le=250, description="BIAS 均线窗口（交易日数）")
    bias_buy: float = Field(
        -3.0, le=100.0, description="BIAS 建仓阈值（%）：BIAS < 该值建仓"
    )
    bias_sell: float = Field(
        8.0, le=100.0, description="BIAS 清仓阈值（%）：BIAS ≥ 该值清仓"
    )
    mfi_period: int = Field(7, ge=2, le=100, description="MFI 窗口（交易日数）")
    mfi_buy: float = Field(
        30.0, ge=0.0, le=100.0, description="MFI 建仓阈值：MFI ≤ 该值建仓"
    )
    mfi_sell: float = Field(
        80.0, ge=0.0, le=100.0, description="MFI 清仓阈值：MFI ≥ 该值清仓"
    )

    @model_validator(mode="after")
    def buy_below_sell(self) -> CoalEtf3FactorParams:
        if self.rsi_buy >= self.rsi_sell:
            raise ValueError("rsi_buy 必须小于 rsi_sell")
        if self.bias_buy >= self.bias_sell:
            raise ValueError("bias_buy 必须小于 bias_sell")
        if self.mfi_buy >= self.mfi_sell:
            raise ValueError("mfi_buy 必须小于 mfi_sell")
        return self


def _level_states(
    values: np.ndarray,
    buy_level: float,
    sell_level: float,
) -> np.ndarray:
    """状态型阈值：值≤buy_level 置多头，值≥sell_level 清仓，中间保持不变。

    NaN（暖机期）不触发、维持原状态。
    """
    states = np.zeros(len(values), dtype=bool)
    active = False
    for i, value in enumerate(values):
        if np.isfinite(value):
            if not active and value <= buy_level:
                active = True
            elif active and value >= sell_level:
                active = False
        states[i] = active
    return states


def _rolling_mean(values: np.ndarray, window: int) -> np.ndarray:
    return (
        pd.Series(values, dtype=float)
        .rolling(window, min_periods=window)
        .mean()
        .to_numpy()
    )


def _compute_indicators(
    df: pd.DataFrame,
    params: CoalEtf3FactorParams,
) -> dict[str, np.ndarray]:
    close = df["close"].astype(float).to_numpy()
    rsi = wilder_rsi(close, params.rsi_period)
    bias_ma = _rolling_mean(close, params.bias_period)
    with np.errstate(invalid="ignore", divide="ignore"):
        bias = np.where(bias_ma > 0, (close / bias_ma - 1.0) * 100.0, np.nan)
    mfi = money_flow_index(
        df["high"].astype(float).to_numpy(),
        df["low"].astype(float).to_numpy(),
        close,
        df["volume"].astype(float).to_numpy(),
        period=params.mfi_period,
    )
    return {
        "rsi": rsi,
        "bias_ma": bias_ma,
        "bias": bias,
        "mfi": mfi,
    }


def _leg_targets(
    indicators: dict[str, np.ndarray],
    params: CoalEtf3FactorParams,
) -> np.ndarray:
    """返回 shape=(n, 3) 的布尔矩阵：第 i 行收盘后三路因子的目标多头状态。"""
    return np.column_stack(
        [
            _level_states(indicators["rsi"], params.rsi_buy, params.rsi_sell),
            _level_states(indicators["bias"], params.bias_buy, params.bias_sell),
            _level_states(indicators["mfi"], params.mfi_buy, params.mfi_sell),
        ]
    )


def _compute_signals(
    df: pd.DataFrame,
    params: CoalEtf3FactorParams,
) -> tuple[np.ndarray, dict[str, np.ndarray], np.ndarray]:
    """返回 (执行日信号, 指标 overlay, 目标状态矩阵)。

    信号为 T+1 平移后、三路总仓位方向变化的净事件：仓位路数增加记 1、
    减少记 -1、不变记 0（1/3 仓位细节由 ``_run`` 的独立 sleeve 执行器承载）。
    """
    indicators = _compute_indicators(df, params)
    targets = _leg_targets(indicators, params)
    n = len(df)
    signal = np.zeros(n, dtype=np.int8)
    prev_count = 0
    for i in range(1, n):
        count = int(targets[i - 1].sum())
        if count > prev_count:
            signal[i] = 1
        elif count < prev_count:
            signal[i] = -1
        prev_count = count
    return signal, indicators, targets


def _run(
    df: pd.DataFrame,
    base: BaseBacktestParams,
    params: CoalEtf3FactorParams,
) -> BacktestResult:
    """T+1 开盘成交、三路独立 1/3 sleeve 的执行器。"""
    if not {"open", "high", "low", "close", "volume"}.issubset(df.columns):
        raise ValueError("OHLCV 列不完整")

    indicators = _compute_indicators(df, params)
    targets = _leg_targets(indicators, params)
    close = df["close"].astype(float).to_numpy()
    open_a = df["open"].astype(float).to_numpy()
    high_a = df["high"].astype(float).to_numpy()
    low_a = df["low"].astype(float).to_numpy()
    dates = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in df.index]
    n = len(close)

    sleeve_cash_init = float(base.initial_cash) / LEG_COUNT
    cash = [sleeve_cash_init] * LEG_COUNT
    shares = [0.0] * LEG_COUNT
    buy_cost = [0.0] * LEG_COUNT  # 当前持仓该 sleeve 投入的资金（含手续费）
    pnls: list[float] = []
    trades: list[dict[str, Any]] = []
    equity_curve: list[float] = []
    position_curve: list[float] = []
    executed = np.zeros(n, dtype=np.int8)

    for i in range(n):
        # 1) 今日开盘执行昨日收盘生成的三路目标状态。
        if i > 0:
            prev_total = sum(1 for k in range(LEG_COUNT) if shares[k] > 0)
            for k in range(LEG_COUNT):
                target_on = bool(targets[i - 1, k])
                if target_on and shares[k] <= 0 and cash[k] > 0:
                    spend = cash[k]
                    new_shares = spend * (1.0 - base.commission) / open_a[i]
                    trades.append(
                        {
                            "date": dates[i],
                            "leg": LEG_NAMES[k],
                            "side": "buy",
                            "price": float(open_a[i]),
                            "shares": float(new_shares),
                            "cash_after": 0.0,
                        }
                    )
                    shares[k] = new_shares
                    buy_cost[k] = spend
                    cash[k] = 0.0
                elif not target_on and shares[k] > 0:
                    proceeds = shares[k] * open_a[i] * (1.0 - base.commission)
                    trades.append(
                        {
                            "date": dates[i],
                            "leg": LEG_NAMES[k],
                            "side": "sell",
                            "price": float(open_a[i]),
                            "shares": float(shares[k]),
                            "cash_after": float(proceeds),
                        }
                    )
                    pnls.append(float(proceeds - buy_cost[k]))
                    cash[k] = proceeds
                    shares[k] = 0.0
                    buy_cost[k] = 0.0
            cur_total = sum(1 for k in range(LEG_COUNT) if shares[k] > 0)
            if cur_total > prev_total:
                executed[i] = 1
            elif cur_total < prev_total:
                executed[i] = -1

        # 2) 收盘按当前持仓估值。
        total_value = sum(cash) + sum(shares) * close[i]
        equity_curve.append(float(total_value))
        invested = sum(shares) * close[i]
        position_curve.append(float(invested / total_value) if total_value > 0 else 0.0)

    eq_arr = np.array(equity_curve, dtype=float)
    metrics = metrics_from_equity(eq_arr, base.initial_cash, trades, dates, pnls=pnls)

    def _col(value: Any) -> float | None:
        if value is None:
            return None
        v = float(value)
        return v if np.isfinite(v) else None

    equity_out = [
        {"date": dates[i], "equity": float(equity_curve[i])} for i in range(n)
    ]
    price_out = [
        {
            "date": dates[i],
            "open": float(open_a[i]),
            "high": float(high_a[i]),
            "low": float(low_a[i]),
            "close": float(close[i]),
            "rsi": _col(indicators["rsi"][i]),
            "bias": _col(indicators["bias"][i]),
            "bias_ma": _col(indicators["bias_ma"][i]),
            "mfi": _col(indicators["mfi"][i]),
            "rsi_on": float(targets[i, 0]),
            "bias_on": float(targets[i, 1]),
            "mfi_on": float(targets[i, 2]),
            "position": float(position_curve[i]),
        }
        for i in range(n)
    ]
    return BacktestResult(
        equity=equity_out,
        trades=trades,
        metrics=metrics,
        price=price_out,
        signal=executed.astype(int).tolist(),
    )


def _signals(
    df: pd.DataFrame,
    base: BaseBacktestParams,
    params: CoalEtf3FactorParams,
) -> np.ndarray:
    signal, _, _ = _compute_signals(df, params)
    return signal


def _min_bars(params: CoalEtf3FactorParams) -> int:
    return max(params.rsi_period, params.bias_period, params.mfi_period) + 2


STRATEGY = StrategySpec(
    id="coal_etf_3factor",
    name="煤炭ETF 三因子（RSI+BIAS+MFI）",
    description=(
        "Wilder RSI(9)（≤35 建仓 / ≥70 清仓）、BIAS(40)（<-3% 建仓 / ≥+8% 清仓）、"
        "MFI(7)（≤30 建仓 / ≥80 清仓）三路独立子仓位各占 1/3，状态型阈值，"
        "收盘生成信号、T+1 开盘成交；默认标的 515220 煤炭ETF。"
    ),
    params_model=CoalEtf3FactorParams,
    min_bars=_min_bars,
    run=_run,
    signals=_signals,
)
