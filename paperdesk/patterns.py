"""Repo-derived setup detectors: Stockbee exhaustion hammer and BingX RSI bottom hunter.

Adapted from:
- tradermonty/claude-trading-skills (MIT) — stockbee-exhaustion-hammer-screener
- BingX-API/api-ai-skills — bingx-rsi-bottom-hunter

These are self-contained implementations using OHLCV only (no external libraries).
"""

from __future__ import annotations

from .exchange import Candle


def _ema(vals: list[float], n: int) -> list[float]:
    k = 2.0 / (n + 1)
    e = vals[0]
    out = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def _rsi(closes: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [0.0] * len(closes)
    losses = [0.0] * len(closes)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains[i] = max(d, 0.0)
        losses[i] = max(-d, 0.0)
    ag = sum(gains[1:n + 1]) / n
    al = sum(losses[1:n + 1]) / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1 + ag / al)
    return out


def _atr(candles: list[Candle], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(candles)
    if len(candles) <= n:
        return out
    trs = []
    for i in range(1, len(candles)):
        b, pc = candles[i], candles[i - 1].close
        trs.append(max(b.high - b.low, abs(b.high - pc), abs(b.low - pc)))
    a = sum(trs[:n]) / n
    out[n] = a
    for i in range(n + 1, len(candles)):
        a = (a * (n - 1) + trs[i - 1]) / n
        out[i] = a
    return out


def _macd(closes: list[float], fast: int = 12, slow: int = 26, sig: int = 9) -> list[float | None]:
    ef, es = _ema(closes, fast), _ema(closes, slow)
    line = [ef[i] - es[i] for i in range(len(closes))]
    sl = _ema(line, sig)
    return [line[i] - sl[i] for i in range(len(closes))]


def hammer_setup(candles: list[Candle]) -> dict | None:
    """Stockbee-style exhaustion hammer in a prior uptrend.

    Prior momentum (close > EMA50 and 20-bar return > 3%), pullback 4-20% from
    the 20-bar high, long lower wick (>=1.5x body), close in the top 40% of the
    bar's range, volume >= 0.8x its 20-bar average. Undercut/reclaim is not
    required (it reduced the sample below usability in the crypto study).
    Stop = bar low - 0.1 ATR; target 2R.
    """
    if len(candles) < 60:
        return None
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    vols = [c.volume for c in candles]
    ema50 = _ema(closes, 50)
    atrs = _atr(candles, 14)
    i = len(candles) - 1
    b = candles[i]
    atr = atrs[i]
    if atr is None or atr <= 0:
        return None
    high20 = max(highs[i - 20:i])
    prior_ret = (closes[i - 1] / closes[i - 21] - 1.0) * 100.0
    if not (closes[i - 1] > ema50[i - 1] and prior_ret > 3.0):
        return None
    pullback = (high20 - b.low) / high20 * 100.0
    if not (4.0 <= pullback <= 20.0):
        return None
    rng = b.high - b.low
    if rng <= 0:
        return None
    body = abs(b.close - b.open)
    lower_wick = min(b.open, b.close) - b.low
    close_loc = (b.close - b.low) / rng
    if body <= 0 or lower_wick < 1.5 * body or close_loc < 0.6:
        return None
    avgv = sum(vols[i - 20:i]) / 20.0
    if avgv <= 0 or b.volume < 0.8 * avgv:
        return None
    stop = b.low - 0.1 * atr
    risk = b.close - stop
    if risk <= 0:
        return None
    stop_pct = risk / b.close * 100.0
    if not (0.5 <= stop_pct <= 10.0):
        return None
    take_pct = 2.0 * stop_pct
    return {
        "side": "long", "price": b.close, "stop_pct": round(stop_pct, 4),
        "take_pct": round(take_pct, 4), "atr_pct": round(atr / b.close * 100.0, 3),
        "pullback_pct": round(pullback, 2), "wick_ratio": round(lower_wick / body, 2),
        "close_loc": round(close_loc, 2),
        "score": round(min(5.0, lower_wick / body) + close_loc + pullback / 20.0, 3),
        "reason": f"hammer: pullback {pullback:.1f}%, wick {lower_wick/body:.1f}x body, close loc {close_loc:.2f}, vol {b.volume/max(avgv,1e-9):.1f}x, prior 20b {prior_ret:+.1f}%",
    }


def rsi_bottom_setup(candles: list[Candle]) -> dict | None:
    """BingX RSI bottom hunter: RSI<25 for two bars + reversal + MACD turning up.

    Entry at close; stop 2x ATR; target 1.5R; max hold is handled by the sleeve.
    """
    if len(candles) < 60:
        return None
    closes = [c.close for c in candles]
    rsis = _rsi(closes, 14)
    atrs = _atr(candles, 14)
    hist = _macd(closes)
    i = len(candles) - 1
    b = candles[i]
    if rsis[i] is None or rsis[i - 1] is None or atrs[i] is None or atrs[i] <= 0:
        return None
    if not (rsis[i] < 25.0 and rsis[i - 1] < 25.0):
        return None
    if b.close <= b.open:
        return None
    if not (hist[i] > 0 or hist[i] > hist[i - 1]):
        return None
    stop = b.close - 2.0 * atrs[i]
    risk = b.close - stop
    if risk <= 0:
        return None
    stop_pct = risk / b.close * 100.0
    if not (0.5 <= stop_pct <= 10.0):
        return None
    take_pct = 1.5 * stop_pct
    return {
        "side": "long", "price": b.close, "stop_pct": round(stop_pct, 4),
        "take_pct": round(take_pct, 4), "atr_pct": round(atrs[i] / b.close * 100.0, 3),
        "rsi": round(rsis[i], 1), "rsi_prev": round(rsis[i - 1], 1),
        "score": round((25.0 - rsis[i]) + (5.0 if hist[i] > 0 else 2.0), 3),
        "reason": f"rsi bottom: RSI {rsis[i-1]:.1f}->{rsis[i]:.1f} <25, reversal close {b.close:.6g} > open, MACD hist {'positive' if hist[i] > 0 else 'rising'}",
    }
