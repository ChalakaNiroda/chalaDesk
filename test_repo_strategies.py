"""Repo-derived strategy study on 60 coins, 2 years.

Strategies adapted from:
- Stockbee Momentum Burst (tradermonty/claude-trading-skills): 4% breakout /
  range expansion, volume expansion, close near high, base contraction; stop at
  trigger-day low; hold 3-5 days.
- Stockbee Exhaustion Hammer (same repo): prior momentum, pullback, undercut /
  reclaim, long lower wick, close near high; stop below hammer low.
- BingX RSI Bottom Hunter (BingX-API/api-ai-skills): RSI < 30 for two candles,
  reversal candle, MACD bullish; ATR stop and 2R target.

Entry at next bar open; stop checked before target; fees 5 bps + 2 bps slippage
each side; no funding; one-open greedy portfolio; first/second half and monthly
consistency.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FEE = 5.0 / 10_000
SLIP = 2.0 / 10_000


def load_bars(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for x in raw:
        out.append({
            "open_ms": int(x[0]), "close_ms": int(x[1]),
            "open": float(x[2]), "high": float(x[3]), "low": float(x[4]), "close": float(x[5]),
            "volume": float(x[6]) if len(x) > 6 else 0.0,
        })
    return out


def ema(vals, n):
    out = [None] * len(vals)
    if not vals:
        return out
    k = 2.0 / (n + 1)
    e = vals[0]
    out[0] = e
    for i in range(1, len(vals)):
        e = vals[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(closes, n=14):
    out = [None] * len(closes)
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


def atr(bars, n=14):
    out = [None] * len(bars)
    if len(bars) <= n:
        return out
    trs = []
    for i in range(1, len(bars)):
        b = bars[i]
        pc = bars[i - 1]["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    a = sum(trs[:n]) / n
    out[n] = a
    for i in range(n + 1, len(bars)):
        a = (a * (n - 1) + trs[i - 1]) / n
        out[i] = a
    return out


def macd(closes, fast=12, slow=26, sig=9):
    ef, es = ema(closes, fast), ema(closes, slow)
    line = [None if (ef[i] is None or es[i] is None) else ef[i] - es[i] for i in range(len(closes))]
    valid = [x for x in line if x is not None]
    sm = ema(valid, sig)
    sigline = [None] * len(closes)
    j = 0
    for i, x in enumerate(line):
        if x is not None and j < len(sm):
            sigline[i] = sm[j]
            j += 1
    hist = [None if (line[i] is None or sigline[i] is None) else line[i] - sigline[i] for i in range(len(closes))]
    return line, sigline, hist


def simulate(bars, i, side, entry, stop, target, max_hold):
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    last = min(len(bars) - 1, i + max_hold)
    for j in range(i + 1, last + 1):
        b = bars[j]
        if side == "long":
            hs, ht = b["low"] <= stop, b["high"] >= target
        else:
            hs, ht = b["high"] >= stop, b["low"] <= target
        if hs:
            exit_p, reason, exit_ms = stop, "stop", b["close_ms"]
            break
        if ht:
            exit_p, reason, exit_ms = target, "target", b["close_ms"]
            break
    else:
        exit_p, reason, exit_ms = bars[last]["close"], "time", bars[last]["close_ms"]
    if side == "long":
        ret = exit_p / entry - 1.0
    else:
        ret = (entry - exit_p) / entry
    cost = (FEE + SLIP) + (exit_p / entry) * (FEE + SLIP)
    r = (ret - cost) / (risk / entry)
    return {"entry_ms": bars[i + 1]["open_ms"], "exit_ms": exit_ms, "r": r, "reason": reason, "side": side}


def one_open(trades):
    sel = []
    free = 0
    for t in sorted(trades, key=lambda x: (x["entry_ms"], x["side"])):
        if t["entry_ms"] >= free:
            sel.append(t)
            free = max(free, t["exit_ms"])
    return sel


def stats(trades, label):
    if not trades:
        return {"label": label, "n": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    by_month = {}
    for t in trades:
        m = t["exit_ms"] // 2_592_000_000
        by_month.setdefault(m, []).append(t["r"])
    ordered = sorted(trades, key=lambda t: t["exit_ms"])
    mid = len(ordered) // 2
    h1 = sum(t["r"] for t in ordered[:mid]) / max(1, mid)
    h2 = sum(t["r"] for t in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "label": label, "n": len(rs),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 1),
        "pf": round(gw / gl, 3) if gl else None,
        "first_half": round(h1, 3), "second_half": round(h2, 3),
        "months_pos": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
    }


def eval_strategy(trades, label, min_n=30):
    allst = stats(trades, label + " all")
    port = one_open(trades)
    post = stats(port, label + " one-open")
    robust = post["n"] >= min_n and post["first_half"] > 0 and post["second_half"] > 0 and post["months_pos"] >= post["months"] / 2
    return {"all": allst, "one_open": post, "robust": robust, "trades": len(trades)}


# ---------------------------------------------------------------- strategies

def momentum_burst(bars, ret_min=4.0, vol_mult=1.2, close_loc_min=0.65, max_hold=5, max_runup3=8.0):
    closes = [b["close"] for b in bars]
    vols = [b["volume"] for b in bars]
    atrs = atr(bars, 14)
    trades = []
    for i in range(25, len(bars) - 2):
        b, p = bars[i], bars[i - 1]
        if p["close"] <= 0 or not atrs[i]:
            continue
        ret1 = (b["close"] / p["close"] - 1.0) * 100
        rng = b["high"] - b["low"]
        prior = bars[i - 3:i]
        range_exp = rng > max(x["high"] - x["low"] for x in prior)
        avgv = sum(vols[i - 20:i]) / 20
        vol_ok = avgv > 0 and b["volume"] >= vol_mult * avgv
        close_loc = (b["close"] - b["low"]) / rng if rng > 0 else 0
        runup3 = (p["close"] / bars[i - 4]["close"] - 1.0) * 100 if i >= 4 else 0
        trigger = (ret1 >= ret_min) or (range_exp and ret1 > 0)
        if not (trigger and vol_ok and close_loc >= close_loc_min):
            continue
        if runup3 > max_runup3:
            continue
        entry = bars[i + 1]["open"]
        stop = b["low"]
        risk = entry - stop
        if risk <= 0 or risk / entry * 100 < 0.5 or risk / entry * 100 > 8.0:
            continue
        target = entry + 2.0 * risk
        tr = simulate(bars, i, "long", entry, stop, target, max_hold)
        if tr:
            trades.append(tr)
    return trades


def exhaustion_hammer(bars, wick_mult=1.5, max_pullback=20.0, min_pullback=4.0, close_loc_min=0.6, max_hold=10, require_undercut=True):
    closes = [b["close"] for b in bars]
    ema50 = ema(closes, 50)
    atrs = atr(bars, 14)
    vols = [b["volume"] for b in bars]
    trades = []
    for i in range(55, len(bars) - 2):
        b = bars[i]
        if not ema50[i - 1] or not atrs[i]:
            continue
        high20 = max(x["high"] for x in bars[i - 20:i])
        low20 = min(x["low"] for x in bars[i - 20:i])
        pullback = (high20 - b["low"]) / high20 * 100 if high20 else 0
        prior_ret = (bars[i - 1]["close"] / bars[i - 21]["close"] - 1.0) * 100 if i >= 21 else 0
        # prior momentum / constructive trend
        if not (bars[i - 1]["close"] > ema50[i - 1] and prior_ret > 3.0):
            continue
        if not (min_pullback <= pullback <= max_pullback):
            continue
        body = abs(b["close"] - b["open"])
        rng = b["high"] - b["low"]
        lower_wick = min(b["open"], b["close"]) - b["low"]
        close_loc = (b["close"] - b["low"]) / rng if rng > 0 else 0
        if body <= 0 or lower_wick < wick_mult * body or close_loc < close_loc_min:
            continue
        prior_low = min(x["low"] for x in bars[i - 3:i])
        undercut = b["low"] < prior_low and b["close"] > prior_low
        if require_undercut and not undercut:
            continue
        avgv = sum(vols[i - 20:i]) / 20
        if avgv <= 0 or b["volume"] < 0.8 * avgv:
            continue
        entry = bars[i + 1]["open"]
        stop = b["low"] - 0.1 * atrs[i]
        risk = entry - stop
        if risk <= 0 or risk / entry * 100 < 0.5 or risk / entry * 100 > 10.0:
            continue
        target = entry + 2.0 * risk
        tr = simulate(bars, i, "long", entry, stop, target, max_hold)
        if tr:
            trades.append(tr)
    return trades


def rsi_bottom(bars, rsi_thresh=30.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=True):
    closes = [b["close"] for b in bars]
    r = rsi(closes, 14)
    atrs = atr(bars, 14)
    ema200 = ema(closes, 200)
    line, sigline, hist = macd(closes)
    trades = []
    for i in range(205 if trend_filter else 30, len(bars) - 2):
        if r[i] is None or r[i - 1] is None or not atrs[i]:
            continue
        if not (r[i] < rsi_thresh and r[i - 1] < rsi_thresh):
            continue
        b = bars[i]
        if b["close"] <= b["open"]:
            continue
        if macd_needed:
            ok_macd = hist[i] is not None and hist[i - 1] is not None and (hist[i] > 0 or hist[i] > hist[i - 1])
            if not ok_macd:
                continue
        if trend_filter and (ema200[i] is None or b["close"] < ema200[i]):
            continue
        entry = bars[i + 1]["open"]
        stop = entry - stop_atr * atrs[i]
        risk = entry - stop
        if risk <= 0 or risk / entry * 100 < 0.5 or risk / entry * 100 > 10.0:
            continue
        target = entry + take_r * risk
        tr = simulate(bars, i, "long", entry, stop, target, max_hold)
        if tr:
            trades.append(tr)
    return trades


def main() -> int:
    daily = {p.stem: load_bars(p) for p in sorted(Path("runtime/daily_cache").glob("*.json"))}
    h4 = {p.stem: load_bars(p) for p in sorted(Path("runtime/4h_cache").glob("*.json"))}
    print(f"daily symbols {len(daily)} · 4h symbols {len(h4)}", flush=True)
    results = {}

    mb_cfgs = [
        ("mb_base", dict(ret_min=4.0, vol_mult=1.2, close_loc_min=0.65, max_hold=5, max_runup3=8.0)),
        ("mb_r5", dict(ret_min=5.0, vol_mult=1.2, close_loc_min=0.65, max_hold=5, max_runup3=8.0)),
        ("mb_v15", dict(ret_min=4.0, vol_mult=1.5, close_loc_min=0.65, max_hold=5, max_runup3=8.0)),
        ("mb_cl75", dict(ret_min=4.0, vol_mult=1.2, close_loc_min=0.75, max_hold=5, max_runup3=8.0)),
        ("mb_h8", dict(ret_min=4.0, vol_mult=1.2, close_loc_min=0.65, max_hold=8, max_runup3=8.0)),
        ("mb_tight", dict(ret_min=4.0, vol_mult=1.5, close_loc_min=0.75, max_hold=5, max_runup3=5.0)),
    ]
    results["momentum_burst"] = {}
    for name, kw in mb_cfgs:
        tr = []
        for bars in daily.values():
            tr.extend(momentum_burst(bars, **kw))
        ev = eval_strategy(tr, name)
        results["momentum_burst"][name] = ev
        o = ev["one_open"]
        print(f"{name:<12} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    eh_cfgs = [
        ("eh_base", dict(wick_mult=1.5, max_pullback=20.0, close_loc_min=0.6, max_hold=10, require_undercut=True)),
        ("eh_wick2", dict(wick_mult=2.0, max_pullback=20.0, close_loc_min=0.6, max_hold=10, require_undercut=True)),
        ("eh_pb15", dict(wick_mult=1.5, max_pullback=15.0, close_loc_min=0.6, max_hold=10, require_undercut=True)),
        ("eh_noundercut", dict(wick_mult=1.5, max_pullback=20.0, close_loc_min=0.6, max_hold=10, require_undercut=False)),
        ("eh_cl7", dict(wick_mult=1.5, max_pullback=20.0, close_loc_min=0.7, max_hold=10, require_undercut=True)),
    ]
    results["exhaustion_hammer"] = {}
    for name, kw in eh_cfgs:
        tr = []
        for bars in daily.values():
            tr.extend(exhaustion_hammer(bars, **kw))
        ev = eval_strategy(tr, name)
        results["exhaustion_hammer"][name] = ev
        o = ev["one_open"]
        print(f"{name:<14} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    rsi_cfgs = [
        ("rsi30_s2", dict(rsi_thresh=30.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=True)),
        ("rsi30_s15", dict(rsi_thresh=30.0, stop_atr=1.5, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=True)),
        ("rsi30_s2_nomacd", dict(rsi_thresh=30.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=False)),
        ("rsi30_s2_trend", dict(rsi_thresh=30.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=True, macd_needed=True)),
        ("rsi25_s2", dict(rsi_thresh=25.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=True)),
        ("rsi35_s2", dict(rsi_thresh=35.0, stop_atr=2.0, take_r=2.0, max_hold=24, trend_filter=False, macd_needed=True)),
        ("rsi30_h36", dict(rsi_thresh=30.0, stop_atr=2.0, take_r=2.0, max_hold=36, trend_filter=False, macd_needed=True)),
        ("rsi30_t15", dict(rsi_thresh=30.0, stop_atr=2.0, take_r=1.5, max_hold=24, trend_filter=False, macd_needed=True)),
    ]
    results["rsi_bottom"] = {}
    for name, kw in rsi_cfgs:
        tr = []
        for bars in h4.values():
            tr.extend(rsi_bottom(bars, **kw))
        ev = eval_strategy(tr, name)
        results["rsi_bottom"][name] = ev
        o = ev["one_open"]
        print(f"{name:<18} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    json.dump(results, open("runtime/repo_strategies_results.json", "w"), indent=2)
    print("wrote runtime/repo_strategies_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
