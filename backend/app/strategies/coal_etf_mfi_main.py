"""煤炭 ETF 日线 MFI(7) 主线版：超卖买入、超买卖出，T+1 开盘成交。

最简口径，不叠加任何趋势/价格过滤：

- 收盘后计算 MFI(7)；
- 空仓且 ``MFI ≤ mfi_oversold``（默认 30）→ 下一交易日**开盘**买入；
- 持仓且 ``MFI ≥ mfi_overbought``（默认 80）→ 下一交易日**开盘**卖出。

信号只使用当日及以前的数据；成交价取下一交易日开盘价，权益按当日收盘价估值，
不存在未来函数。

示例：

```bash
python -m app.script backtest --strategy coal_etf_mfi_main --symbol 515220 \\
    --start-date 2021-01-01 --end-date 2026-09-18
```
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from app.backtest_engine import BacktestResult, metrics_from_equity
from app.factors.money_flow import money_flow_index
from app.strategies.base import BaseBacktestParams, StrategySpec


class CoalEtfMfiMainParams(BaseModel):
    mfi_period: int = Field(7, ge=2, le=100, description="日线 MFI 窗口（交易日数）")
    mfi_oversold: float = Field(
        30.0, ge=0.0, le=100.0, description="超卖买入阈值：MFI ≤ 该值买入"
    )
    mfi_overbought: float = Field(
        80.0, ge=0.0, le=100.0, description="超买卖出阈值：MFI ≥ 该值卖出"
    )


def _compute_mfi(df: pd.DataFrame, params: CoalEtfMfiMainParams) -> np.ndarray:
    return money_flow_index(
        df["high"].astype(float).to_numpy(),
        df["low"].astype(float).to_numpy(),
        df["close"].astype(float).to_numpy(),
        df["volume"].astype(float).to_numpy(),
        period=params.mfi_period,
    )


def _compute_signals(
    df: pd.DataFrame,
    params: CoalEtfMfiMainParams,
) -> np.ndarray:
    """决策信号：收盘后生成，1=次日买入、-1=次日卖出、0=观望。"""
    mfi = _compute_mfi(df, params)
    signal = np.zeros(len(df), dtype=np.int8)
    holding = False
    for i in range(len(df)):
        if not np.isfinite(mfi[i]):
            continue
        if holding:
            if mfi[i] >= params.mfi_overbought:
                signal[i] = -1
                holding = False
        else:
            if mfi[i] <= params.mfi_oversold:
                signal[i] = 1
                holding = True
    return signal


def _run(
    df: pd.DataFrame,
    base: BaseBacktestParams,
    params: CoalEtfMfiMainParams,
) -> BacktestResult:
    """T+1 开盘成交的自定义执行器（信号在收盘生成，次日开盘下单）。"""
    if not {"open", "high", "low", "close", "volume"}.issubset(df.columns):
        raise ValueError("OHLCV 列不完整")

    mfi = _compute_mfi(df, params)
    close = df["close"].astype(float).to_numpy()
    open_a = df["open"].astype(float).to_numpy()
    high_a = df["high"].astype(float).to_numpy()
    low_a = df["low"].astype(float).to_numpy()
    dates = [d.isoformat() if hasattr(d, "isoformat") else str(d) for d in df.index]
    n = len(close)

    cash = float(base.initial_cash)
    shares = 0.0
    pending = 0  # 前一日收盘生成的决策，在今日开盘执行
    equity_curve: list[float] = []
    trades: list[dict[str, object]] = []
    executed = np.zeros(n, dtype=np.int8)

    for i in range(n):
        # 1) 今日开盘执行昨日收盘的决策。
        if pending == 1 and cash > 0:
            cost = cash * (1.0 - base.commission)
            new_shares = cost / open_a[i]
            trades.append(
                {
                    "date": dates[i],
                    "side": "buy",
                    "price": float(open_a[i]),
                    "shares": float(new_shares),
                    "cash_after": 0.0,
                }
            )
            shares = new_shares
            cash = 0.0
            executed[i] = 1
        elif pending == -1 and shares > 0:
            proceeds = shares * open_a[i] * (1.0 - base.commission)
            trades.append(
                {
                    "date": dates[i],
                    "side": "sell",
                    "price": float(open_a[i]),
                    "shares": float(shares),
                    "cash_after": float(proceeds),
                }
            )
            cash = proceeds
            shares = 0.0
            executed[i] = -1
        pending = 0

        # 2) 今日收盘生成明日决策。
        if np.isfinite(mfi[i]):
            if shares > 0:
                if mfi[i] >= params.mfi_overbought:
                    pending = -1
            elif mfi[i] <= params.mfi_oversold:
                pending = 1

        equity_curve.append(float(cash + shares * close[i]))

    eq_arr = np.array(equity_curve, dtype=float)
    metrics = metrics_from_equity(eq_arr, base.initial_cash, trades, dates)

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
            "mfi": float(mfi[i]) if np.isfinite(mfi[i]) else None,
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
    params: CoalEtfMfiMainParams,
) -> np.ndarray:
    """返回供批量/选股使用的 T+1 成交信号（已平移到执行日）。"""
    decisions = _compute_signals(df, params)
    executed = np.zeros(len(df), dtype=np.int8)
    executed[1:] = decisions[:-1]
    return executed


def _min_bars(params: CoalEtfMfiMainParams) -> int:
    return params.mfi_period + 2


STRATEGY = StrategySpec(
    id="coal_etf_mfi_main",
    name="煤炭ETF 日线MFI主线版",
    description=(
        "主线版：日线 MFI(7) ≤30 买入、≥80 卖出，信号收盘生成、"
        "下一交易日开盘成交（T+1）。默认标的 515220 煤炭ETF。"
    ),
    params_model=CoalEtfMfiMainParams,
    min_bars=_min_bars,
    run=_run,
    signals=_signals,
)
