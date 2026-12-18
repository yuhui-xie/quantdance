"""趋势/均线辅助：末尾 N 根均线等。"""

from __future__ import annotations

import numpy as np


def wilder_rsi(close: np.ndarray, period: int) -> np.ndarray:
    """Wilder RSI，与常见交易软件一致（首个有效值在下标 ``period`` 处）。

    涨幅/跌幅在平滑前先取前 ``period`` 个变化的简单均值作为初值，之后按
    ``avg = (avg×(period−1) + 当日值) / period`` 递推；窗口不足返回全 NaN。
    """
    close = np.asarray(close, dtype=float)
    n = len(close)
    rsi = np.full(n, np.nan, dtype=float)
    if period < 2 or n <= period:
        return rsi
    delta = np.diff(close, prepend=close[0])
    gains = np.where(delta > 0, delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    avg_gain = float(np.mean(gains[1 : period + 1]))
    avg_loss = float(np.mean(losses[1 : period + 1]))

    def _value(gain: float, loss: float) -> float:
        if loss == 0:
            return 100.0 if gain > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + gain / loss)

    rsi[period] = _value(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rsi[i] = _value(avg_gain, avg_loss)
    return rsi


def sma_last(closes: np.ndarray, window: int) -> float | None:
    """末尾 window 根 K 线的均值；不足或含 NaN 返回 None。"""
    closes = np.asarray(closes, dtype=float)
    if len(closes) < window:
        return None
    chunk = closes[-window:]
    if not np.all(np.isfinite(chunk)):
        return None
    return float(chunk.mean())


def trend_ma(closes: np.ndarray, window: int) -> float | None:
    """趋势均线：末尾 window 根收盘均值，语义化别名（= sma_last）。"""
    return sma_last(closes, window)
