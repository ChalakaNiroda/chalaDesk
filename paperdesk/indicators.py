"""Indicators, implemented in plain Python (no numpy/pandas required)."""

from __future__ import annotations

import math

from .exchange import Candle


def sma(values: list[float], period: int) -> float | None:
    if len(values) < period or period <= 0:
        return None
    window = values[-period:]
    return sum(window) / period


def ema(values: list[float], period: int) -> float | None:
    """Exponential moving average seeded with an SMA of the first window."""
    if len(values) < period or period <= 0:
        return None
    k = 2.0 / (period + 1.0)
    seed = sum(values[:period]) / period
    out = seed
    for v in values[period:]:
        out = v * k + out * (1.0 - k)
    return out


def ema_series(values: list[float], period: int) -> list[float]:
    if len(values) < period or period <= 0:
        return []
    k = 2.0 / (period + 1.0)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def rsi(closes: list[float], period: int = 14) -> float | None:
    """Wilder's RSI."""
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for prev, cur in zip(closes[:-1], closes[1:]):
        diff = cur - prev
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def true_ranges(candles: list[Candle]) -> list[float]:
    out: list[float] = []
    for i, c in enumerate(candles):
        if i == 0:
            out.append(c.high - c.low)
        else:
            prev_close = candles[i - 1].close
            out.append(max(c.high - c.low, abs(c.high - prev_close), abs(c.low - prev_close)))
    return out


def atr(candles: list[Candle], period: int = 14) -> float | None:
    """Wilder's Average True Range."""
    trs = true_ranges(candles)
    if len(trs) < period:
        return None
    out = sum(trs[:period]) / period
    for tr in trs[period:]:
        out = (out * (period - 1) + tr) / period
    return out


def atr_pct(candles: list[Candle], period: int = 14) -> float | None:
    a = atr(candles, period)
    if a is None or not candles:
        return None
    close = candles[-1].close
    return a / close * 100.0 if close else None


def stdev(values: list[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / n)


def zscore(value: float, series: list[float]) -> float:
    sd = stdev(series)
    if sd == 0:
        return 0.0
    return (value - sum(series) / len(series)) / sd


def roc(closes: list[float], bars: int) -> float | None:
    if len(closes) <= bars or closes[-1 - bars] == 0:
        return None
    return (closes[-1] / closes[-1 - bars] - 1.0) * 100.0


def donchian(candles: list[Candle], period: int) -> tuple[float | None, float | None]:
    """High/low of the *prior* `period` bars, excluding the newest bar."""
    if len(candles) < period + 1:
        return None, None
    window = candles[-period - 1 : -1]
    return max(c.high for c in window), min(c.low for c in window)


def range_position(candles: list[Candle], period: int) -> float | None:
    """Where price sits inside its recent range: 0 = low, 1 = high."""
    hi, lo = donchian(candles, period)
    if hi is None or lo is None or hi == lo:
        return None
    return (candles[-1].close - lo) / (hi - lo)


def slope(values: list[float], period: int) -> float | None:
    """Normalised slope of a series over the last `period` points, in %/bar."""
    if len(values) < period + 1 or period <= 0:
        return None
    a, b = values[-period - 1], values[-1]
    return (b - a) / a * 100.0 / period if a else None
