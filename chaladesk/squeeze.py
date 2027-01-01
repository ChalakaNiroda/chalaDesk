"""Volatility-squeeze breakout signal, shared by the research test and live sleeve.

Rules validated on 2 years of 8h data across 60 liquid coins:
- Bollinger bandwidth (4*std/mean, 20 bars) in the bottom 25% of its last 120 bars
- ATR% (14 bars) in the bottom 35% of its last 120 bars
- close breaks the prior 20-bar high (long) or low (short)
- stop = 2 × ATR, target = 2R, max hold 36 bars (12 days)
"""

from __future__ import annotations

import math

BW_PCT = 0.25
ATR_PCT = 0.35
BREAKOUT_BARS = 20
ATR_STOP_MULT = 2.0
HOLD_BARS = 36


def squeeze_setup(candles, bw_pct: float = BW_PCT, atr_pct: float = ATR_PCT, breakout_bars: int = BREAKOUT_BARS, stop_atr: float = ATR_STOP_MULT) -> dict | None:
    """Return {side, close, stop_pct, take_pct, score, ...} for the latest bar, or None.

    `candles` are closed 8h candles, oldest first. No lookahead: the breakout is
    measured against the prior 20 completed bars excluding the current one.
    """
    n = len(candles)
    if n < 140:
        return None
    closes = [float(c.close) for c in candles]
    highs = [float(c.high) for c in candles]
    lows = [float(c.low) for c in candles]
    bw = [0.0] * n
    atr = [0.0] * n
    for i in range(20, n):
        w = closes[i - 19 : i + 1]
        mean = sum(w) / 20.0
        var = sum((x - mean) ** 2 for x in w) / 20.0
        bw[i] = 4.0 * math.sqrt(var) / mean if mean > 0 else 0.0
        trs = []
        for j in range(max(1, i - 13), i + 1):
            trs.append(max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1])))
        atr[i] = sum(trs) / len(trs) / closes[i] if closes[i] > 0 else 0.0
    i = n - 1
    win_bw = bw[i - 119 : i + 1]
    win_atr = atr[i - 119 : i + 1]
    rank_bw = sum(1 for x in win_bw if x <= bw[i]) / len(win_bw)
    rank_atr = sum(1 for x in win_atr if x <= atr[i]) / len(win_atr)
    if rank_bw > bw_pct or rank_atr > atr_pct or atr[i] <= 0:
        return None
    close = closes[i]
    hi20 = max(highs[i - breakout_bars : i])
    lo20 = min(lows[i - breakout_bars : i])
    side = None
    level = None
    if close > hi20:
        side, level = "long", hi20
    elif close < lo20:
        side, level = "short", lo20
    if side is None:
        return None
    stop_pct = stop_atr * atr[i] * 100.0
    take_pct = stop_pct * 2.0
    if stop_pct <= 0.3 or stop_pct > 20.0:
        return None
    score = abs(close - level) / max(atr[i] * close, 1e-9)
    return {
        "side": side,
        "close": close,
        "stop_pct": round(stop_pct, 2),
        "take_pct": round(take_pct, 2),
        "atr_pct": round(atr[i] * 100.0, 2),
        "bw_rank": round(rank_bw, 3),
        "atr_rank": round(rank_atr, 3),
        "score": round(score, 3),
        "hi20": hi20,
        "lo20": lo20,
    }
