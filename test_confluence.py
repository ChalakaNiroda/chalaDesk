"""Crypto-claude-desk inspired strategies: 4h multi-indicator confluence trend.

Indicators: EMA20/50/200, ADX(14), RSI(14), MACD histogram, OBV, ATR.
Long when trend stack aligns, ADX > threshold, RSI in a healthy pullback band,
MACD histogram > 0, OBV rising over 10 bars, and price is near/above EMA20.
Stop = 1.5-2.5 ATR or recent swing low; target 2R; max hold 24-36 bars.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import test_repo_strategies as S
from paperdesk.patterns import _atr, _ema, _macd, _rsi


def adx(bars, n=14):
    out = [None] * len(bars)
    if len(bars) <= n + 2:
        return out
    plus = [0.0] * len(bars)
    minus = [0.0] * len(bars)
    trs = [0.0] * len(bars)
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        up = b["high"] - p["high"]
        dn = p["low"] - b["low"]
        plus[i] = up if (up > dn and up > 0) else 0.0
        minus[i] = dn if (dn > up and dn > 0) else 0.0
        trs[i] = max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"]))
    sp, sm, st = sum(plus[1:n + 1]), sum(minus[1:n + 1]), sum(trs[1:n + 1])
    dxs = []
    for i in range(n + 1, len(bars)):
        sp = sp - sp / n + plus[i]
        sm = sm - sm / n + minus[i]
        st = st - st / n + trs[i]
        pdi = 100.0 * sp / st if st else 0.0
        mdi = 100.0 * sm / st if st else 0.0
        dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0
        dxs.append((i, dx))
        if len(dxs) >= n:
            window = dxs[-n:]
            out[i] = sum(x[1] for x in window) / n
    return out


def atr_bars(bars, n=14):
    out = [None] * len(bars)
    if len(bars) <= n:
        return out
    trs = []
    for i in range(1, len(bars)):
        b, p = bars[i], bars[i - 1]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"])))
    a = sum(trs[:n]) / n
    out[n] = a
    for i in range(n + 1, len(bars)):
        a = (a * (n - 1) + trs[i - 1]) / n
        out[i] = a
    return out


def obv(bars):
    out = [0.0] * len(bars)
    for i in range(1, len(bars)):
        if bars[i]["close"] > bars[i - 1]["close"]:
            out[i] = out[i - 1] + bars[i]["volume"]
        elif bars[i]["close"] < bars[i - 1]["close"]:
            out[i] = out[i - 1] - bars[i]["volume"]
        else:
            out[i] = out[i - 1]
    return out


def prep(bars):
    closes = [b["close"] for b in bars]
    return {
        "ema20": _ema(closes, 20), "ema50": _ema(closes, 50), "ema200": _ema(closes, 200),
        "rsi": _rsi(closes, 14), "atr": atr_bars(bars, 14), "hist": _macd(closes),
        "adx": adx(bars, 14), "obv": obv(bars),
    }


def confluence(bars, ind, adx_min=25.0, rsi_lo=45.0, rsi_hi=65.0, pullback_hi=0.03, max_hold=30, stop_atr=2.0, rsi_pullback=True):
    trades = []
    for i in range(210, len(bars) - 2):
        b = bars[i]
        if any(ind[k][i] is None for k in ("ema20", "ema50", "ema200", "rsi", "atr", "hist", "adx")):
            continue
        if not (ind["ema20"][i] > ind["ema50"][i] > ind["ema200"][i]):
            continue
        if b["close"] < ind["ema200"][i]:
            continue
        if ind["adx"][i] < adx_min:
            continue
        if not (rsi_lo <= ind["rsi"][i] <= rsi_hi):
            continue
        if not (ind["hist"][i] > 0):
            continue
        if not (ind["obv"][i] > ind["obv"][i - 10]):
            continue
        if rsi_pullback:
            # buy a pullback near EMA20, not an extended candle
            if b["close"] > ind["ema20"][i] * (1.0 + pullback_hi) or b["close"] < ind["ema20"][i] * 0.99:
                continue
        else:
            if b["close"] < ind["ema20"][i]:
                continue
        entry = bars[i + 1]["open"]
        stop = entry - stop_atr * ind["atr"][i]
        risk = entry - stop
        if risk <= 0 or risk / entry * 100 < 0.4 or risk / entry * 100 > 10.0:
            continue
        target = entry + 2.0 * risk
        tr = S.simulate(bars, i, "long", entry, stop, target, max_hold)
        if tr:
            trades.append(tr)
    return trades


def main() -> int:
    h4 = {p.stem: S.load_bars(p) for p in sorted(Path("runtime/4h_cache").glob("*.json"))}
    print(f"symbols {len(h4)}", flush=True)
    prepped = {sym: prep(bars) for sym, bars in h4.items()}
    cfgs = []
    for adx_min in (20.0, 25.0):
        for rsi_hi in (65.0, 70.0):
            for pullback in (True, False):
                cfgs.append((f"adx{adx_min:.0f}_rsi{rsi_hi:.0f}_{'pb' if pullback else 'trend'}", dict(adx_min=adx_min, rsi_lo=45.0, rsi_hi=rsi_hi, pullback_hi=0.03, max_hold=30, stop_atr=2.0, rsi_pullback=pullback)))
    results = {}
    for name, kw in cfgs:
        tr = []
        for sym, bars in h4.items():
            tr.extend(confluence(bars, prepped[sym], **kw))
        ev = S.eval_strategy(tr, name, min_n=40)
        results[name] = ev
        o = ev["one_open"]
        print(f"{name:<20} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)
    json.dump(results, open("runtime/confluence_results.json", "w"), indent=2)
    print("wrote runtime/confluence_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
