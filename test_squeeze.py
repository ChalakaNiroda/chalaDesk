"""Volatility-squeeze breakout study on 2y 8h data (60 liquid coins).

Squeeze: Bollinger bandwidth (4*std/mean over 20 bars) in the bottom X% of its
last 120 bars AND ATR% in the bottom Y%.
Trigger: close breaks the prior 20-bar high (long) or low (short).
Stop: entry -/+ stop_atr * ATR; target: 2R; max hold H bars.
Fees 5 bps + 2 bps slip each side; funding credited/debited while held.
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import json
import math
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UTC = datetime.timezone.utc
FEE = 5.0 / 10_000
SLIP = 2.0 / 10_000


def load_docs(cache_dir: Path):
    docs = []
    for f in sorted(cache_dir.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        d["symbol"] = f.stem
        d["ft"] = [x[0] for x in d["funding"]]
        d["fr"] = [x[1] for x in d["funding"]]
        docs.append(d)
    return docs


def prep(doc):
    bars = doc["bars"]
    closes = [b[5] for b in bars]
    highs = [b[3] for b in bars]
    lows = [b[4] for b in bars]
    n = len(bars)
    bw, atr = [0.0] * n, [0.0] * n
    for i in range(20, n):
        w = closes[i - 19 : i + 1]
        mean = sum(w) / 20.0
        var = sum((x - mean) ** 2 for x in w) / 20.0
        bw[i] = 4.0 * math.sqrt(var) / mean if mean > 0 else 0.0
        trs = []
        for j in range(max(1, i - 13), i + 1):
            tr = max(highs[j] - lows[j], abs(highs[j] - closes[j - 1]), abs(lows[j] - closes[j - 1]))
            trs.append(tr)
        atr[i] = sum(trs) / len(trs) / closes[i] if closes[i] > 0 else 0.0
    rank_bw = [1.0] * n
    rank_atr = [1.0] * n
    for i in range(120, n):
        win_bw = bw[i - 119 : i + 1]
        win_atr = atr[i - 119 : i + 1]
        rank_bw[i] = sum(1 for x in win_bw if x <= bw[i]) / len(win_bw)
        rank_atr[i] = sum(1 for x in win_atr if x <= atr[i]) / len(win_atr)
    return {"bw": bw, "atr": atr, "rank_bw": rank_bw, "rank_atr": rank_atr}


def simulate(doc, pre, bw_pct, atr_pct, stop_atr, hold_bars, both=True):
    bars = doc["bars"]
    ft, fr = doc["ft"], doc["fr"]
    n = len(bars)
    rank_bw, rank_atr, atr = pre["rank_bw"], pre["rank_atr"], pre["atr"]
    out = []
    for i in range(140, n - 2):
        if rank_bw[i] > bw_pct or rank_atr[i] > atr_pct:
            continue
        close = bars[i][5]
        hi20 = max(b[3] for b in bars[i - 20 : i])
        lo20 = min(b[4] for b in bars[i - 20 : i])
        sides = []
        if close > hi20:
            sides.append("long")
        if close < lo20:
            sides.append("short")
        if not sides:
            continue
        if not both:
            sides = [s for s in sides if s == "long"] or []
            if not sides:
                continue
        for side in sides:
            entry = close
            a = atr[i] * entry
            if a <= 0:
                continue
            stop = entry - stop_atr * a if side == "long" else entry + stop_atr * a
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            target = entry + 2.0 * risk if side == "long" else entry - 2.0 * risk
            exit_p = None
            exit_ms = None
            reason = None
            last = min(n - 2, i + hold_bars)
            for j in range(i + 1, last + 1):
                b = bars[j]
                if side == "long":
                    hs = b[4] <= stop
                    ht = b[3] >= target
                else:
                    hs = b[3] >= stop
                    ht = b[4] <= target
                if hs:
                    exit_p, exit_ms, reason = stop, b[1], "stop"
                    break
                if ht:
                    exit_p, exit_ms, reason = target, b[1], "target"
                    break
                if j == last:
                    exit_p, exit_ms, reason = b[5], b[1], "time"
            if exit_p is None:
                exit_p, exit_ms, reason = bars[last][5], bars[last][1], "time"
            entry_ms = bars[i][1]
            ret = (exit_p / entry - 1.0) if side == "long" else (entry - exit_p) / entry
            fund = 0.0
            k = bisect.bisect_right(ft, entry_ms)
            while k < len(ft) and ft[k] <= exit_ms:
                fund += -fr[k] if side == "long" else fr[k]
                k += 1
            cost = (FEE + SLIP) + (exit_p / entry) * (FEE + SLIP)
            net = ret + fund - cost
            out.append(
                {
                    "symbol": doc["symbol"], "side": side, "entry_ms": int(entry_ms), "exit_ms": int(exit_ms),
                    "entry": entry, "exit": exit_p, "stop": stop, "target": target, "reason": reason,
                    "funding": fund, "net": net, "r": net / (risk / entry),
                }
            )
    return out


def one_open(trades):
    ordered = sorted(trades, key=lambda t: (t["entry_ms"], t["symbol"]))
    selected = []
    free_at = 0
    for t in ordered:
        if t["entry_ms"] >= free_at:
            selected.append(t)
            free_at = max(free_at, t["exit_ms"])
    return selected


def summarize(trades):
    if not trades:
        return {"n": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_month = {}
    for t in trades:
        m = datetime.datetime.fromtimestamp(t["exit_ms"] / 1000, tz=UTC).strftime("%Y-%m")
        by_month.setdefault(m, []).append(t["r"])
    ordered = sorted(trades, key=lambda t: t["exit_ms"])
    mid = len(ordered) // 2
    h1 = sum(t["r"] for t in ordered[:mid]) / max(1, mid)
    h2 = sum(t["r"] for t in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "n": len(trades),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "pf": round(gw / gl, 3) if gl else None,
        "first_half": round(h1, 3),
        "second_half": round(h2, 3),
        "months_pos": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "monthly": {m: round(sum(v), 2) for m, v in sorted(by_month.items())},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default="runtime/funding_cache")
    ap.add_argument("--out", default="runtime/squeeze_results.json")
    args = ap.parse_args()
    docs = load_docs(Path(args.cache))
    prepped = [(d, prep(d)) for d in docs]
    print(f"docs: {len(docs)}", flush=True)
    results = []
    for bw_pct in (0.15, 0.25, 0.35):
        for atr_pct in (0.20, 0.35, 0.50):
            for stop_atr in (1.5, 2.0):
                for hold in (12, 24, 36):
                    tr = []
                    for d, p in prepped:
                        tr.extend(simulate(d, p, bw_pct, atr_pct, stop_atr, hold, both=True))
                    if len(tr) < 20:
                        continue
                    port = one_open(tr)
                    a = summarize(tr)
                    q = summarize(port)
                    label = f"bw<{bw_pct:.2f} atr<{atr_pct:.2f} stop{stop_atr}ATR hold{hold*8}h"
                    print(f"{label:<42} all n={a['n']:<5} win={a['win_rate']:<5} avgR={a['avg_r']:+.3f} pf={a['pf']} halves={a['first_half']:+.2f}/{a['second_half']:+.2f} | oneopen n={q['n']:<4} avgR={q['avg_r']:+.3f} pf={q['pf']} months+={q['months_pos']}/{q['months']}", flush=True)
                    results.append({"params": {"bw_pct": bw_pct, "atr_pct": atr_pct, "stop_atr": stop_atr, "hold": hold}, "all": a, "one_open": q})
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
