"""Crypto-claude-desk inspired microstructure / order-flow study.

Uses taker-buy volume / total volume as the available historical proxy for
aggressive order flow (the repo's orderbook-imbalance/order-flow concept).

Tests:
1. order-flow momentum: aggressive buyers + trend + RSI healthy + MACD/volume.
2. order-flow confirmation on RSI4h bottom-hunter.
3. order-flow confirmation on hammer1d.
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


def load_flow(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for x in raw:
        v = float(x[6]) if len(x) > 6 else 0.0
        tb = float(x[9]) if len(x) > 9 else 0.0
        out.append({
            "open_ms": int(x[0]), "close_ms": int(x[1]), "open": float(x[2]), "high": float(x[3]),
            "low": float(x[4]), "close": float(x[5]), "volume": v, "taker_buy": tb,
            "buy_ratio": (tb / v) if v > 0 else 0.0,
        })
    return out


def flow_momentum(bars, ratio_min=0.55, max_hold=24, stop_atr=2.0, take_r=2.0, rsi_min=50.0, rsi_max=70.0):
    closes = [b["close"] for b in bars]
    ema20, ema50 = _ema(closes, 20), _ema(closes, 50)
    rsis = _rsi(closes, 14)
    atrs = [None] * len(bars)
    n = 14
    trs = []
    for j in range(1, len(bars)):
        b, p = bars[j], bars[j - 1]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"])))
    a = sum(trs[:n]) / n
    atrs[n] = a
    for j in range(n + 1, len(bars)):
        a = (a * (n - 1) + trs[j - 1]) / n
        atrs[j] = a
    hist = _macd(closes)
    trades = []
    for i in range(60, len(bars) - 2):
        b = bars[i]
        if any(v is None for v in (ema20[i], ema50[i], rsis[i], atrs[i], hist[i])):
            continue
        if not (b["close"] > ema20[i] > ema50[i]):
            continue
        if not (rsi_min <= rsis[i] <= rsi_max):
            continue
        if not (hist[i] > 0 and b["buy_ratio"] >= ratio_min):
            continue
        avgv = sum(x["volume"] for x in bars[i - 20:i]) / 20
        if avgv <= 0 or b["volume"] < 1.2 * avgv:
            continue
        entry = bars[i + 1]["open"]
        stop = entry - stop_atr * atrs[i]
        risk = entry - stop
        if risk <= 0 or risk / entry * 100 < 0.4 or risk / entry * 100 > 10.0:
            continue
        target = entry + take_r * risk
        tr = S.simulate(bars, i, "long", entry, stop, target, max_hold)
        if tr:
            tr["side"] = "long"
            trades.append(tr)
    return trades


def main() -> int:
    h4 = {p.stem: load_flow(p) for p in sorted(Path("runtime/4h_cache").glob("*.json"))}
    daily = {p.stem: load_flow(p) for p in sorted(Path("runtime/daily_cache").glob("*.json"))}
    print(f"4h symbols {len(h4)} · daily {len(daily)}", flush=True)
    results = {}

    print("=== order-flow momentum (4h) ===", flush=True)
    for ratio in (0.52, 0.55, 0.58, 0.60):
        for rmax in (65.0, 70.0):
            name = f"flow>={ratio} rsi<={rmax:.0f}"
            tr = []
            for bars in h4.values():
                tr.extend(flow_momentum(bars, ratio_min=ratio, rsi_max=rmax))
            ev = S.eval_strategy(tr, name, min_n=40)
            results[name] = ev
            o = ev["one_open"]
            print(f"{name:<22} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    # flow confirmation on RSI4h
    print("\n=== taker-buy ratio on RSI4h bottom hunter ===", flush=True)
    base = []
    for sym, bars in h4.items():
        for t in S.rsi_bottom(bars, rsi_thresh=25.0, stop_atr=2.0, take_r=1.5, max_hold=24, trend_filter=False, macd_needed=True):
            t["side"] = "long"
            t["symbol"] = sym
            # approximate signal bar = entry bar - 1
            idx = next((k for k, b in enumerate(bars) if b["open_ms"] == t["entry_ms"]), None)
            t["buy_ratio"] = bars[idx - 1]["buy_ratio"] if idx and idx > 0 else 0.0
            base.append(t)
    for rmin in (0.0, 0.45, 0.50, 0.55):
        tr = [t for t in base if t["buy_ratio"] >= rmin]
        ev = S.eval_strategy(tr, f"rsi flow>={rmin}", min_n=30)
        results[f"rsi_flow_{rmin}"] = ev
        o = ev["one_open"]
        print(f"flow>={rmin:<4} all n={ev['all']['n']:<4} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    # flow confirmation on hammer1d
    print("\n=== taker-buy ratio on hammer1d ===", flush=True)
    hbase = []
    for sym, bars in daily.items():
        for t in S.exhaustion_hammer(bars, wick_mult=1.5, max_pullback=20.0, min_pullback=4.0, close_loc_min=0.6, max_hold=10, require_undercut=False):
            t["side"] = "long"
            t["symbol"] = sym
            idx = next((k for k, b in enumerate(bars) if b["open_ms"] == t["entry_ms"]), None)
            t["buy_ratio"] = bars[idx - 1]["buy_ratio"] if idx and idx > 0 else 0.0
            hbase.append(t)
    for rmin in (0.0, 0.45, 0.50, 0.55):
        tr = [t for t in hbase if t["buy_ratio"] >= rmin]
        ev = S.eval_strategy(tr, f"hammer flow>={rmin}", min_n=30)
        results[f"hammer_flow_{rmin}"] = ev
        o = ev["one_open"]
        print(f"flow>={rmin:<4} all n={ev['all']['n']:<4} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    json.dump(results, open("runtime/flow_results.json", "w"), indent=2)
    print("wrote runtime/flow_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
