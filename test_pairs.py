"""Pairs / ratio mean-reversion study: ETH/BTC and SOL/BTC.

Ratio = close(A)/close(B). z = (log ratio - rolling mean) / rolling std.
Entry when |z| >= entry_z (short the rich leg, long the cheap leg); exit when
|z| <= exit_z, after max_hold bars, or on a z blow-out stop.
Equal notional legs; pair return = average of the two leg returns; funding is
credited/debited on both legs; 5 bps fee + 2 bps slip each side per leg.
"""

from __future__ import annotations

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


def load_bars(path: Path, daily: bool = False):
    if daily:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [{"open_ms": int(x[0]), "close_ms": int(x[1]), "open": float(x[2]), "high": float(x[3]), "low": float(x[4]), "close": float(x[5])} for x in raw]
    d = json.loads(path.read_text(encoding="utf-8"))
    return [{"open_ms": int(b[0]), "close_ms": int(b[1]), "open": float(b[2]), "high": float(b[3]), "low": float(b[4]), "close": float(b[5])} for b in d["bars"]]


def load_funding(sym: str):
    d = json.loads((Path("runtime/funding_cache") / f"{sym}.json").read_text(encoding="utf-8"))
    pairs = sorted((int(x[0]), float(x[1])) for x in d["funding"])
    return [p[0] for p in pairs], [p[1] for p in pairs]


def funding_ret(ft, fr, side, entry_ms, exit_ms):
    i = bisect.bisect_right(ft, entry_ms)
    total = 0.0
    while i < len(ft) and ft[i] <= exit_ms:
        total += (-fr[i] if side == "long" else fr[i])
        i += 1
    return total


def run_pair(a, b, fa, fb, lookback, entry_z, exit_z, stop_z, max_hold):
    by_a = {x["close_ms"]: x for x in a}
    by_b = {x["close_ms"]: x for x in b}
    times = sorted(set(by_a) & set(by_b))
    if len(times) < lookback + 10:
        return []
    ratios = []
    for t in times:
        ratios.append(math.log(by_a[t]["close"] / by_b[t]["close"]))
    trades = []
    i = lookback
    while i < len(times) - 2:
        win = ratios[i - lookback : i + 1]
        mean = sum(win) / len(win)
        var = sum((x - mean) ** 2 for x in win) / len(win)
        std = var ** 0.5
        if std <= 0:
            i += 1
            continue
        z = (ratios[i] - mean) / std
        if abs(z) < entry_z:
            i += 1
            continue
        # rich leg short, cheap leg long
        if z > 0:
            side_a, side_b = "short", "long"
        else:
            side_a, side_b = "long", "short"
        entry_ms = times[i]
        ea = by_a[entry_ms]["close"]
        eb = by_b[entry_ms]["close"]
        exit_idx = None
        reason = None
        for j in range(i + 1, min(len(times) - 1, i + max_hold) + 1):
            win_j = ratios[j - lookback : j + 1]
            mj = sum(win_j) / len(win_j)
            sj = (sum((x - mj) ** 2 for x in win_j) / len(win_j)) ** 0.5
            zj = (ratios[j] - mj) / sj if sj > 0 else 0.0
            if abs(zj) >= stop_z:
                exit_idx, reason = j, "stop"
                break
            if abs(zj) <= exit_z:
                exit_idx, reason = j, "revert"
                break
            if j == min(len(times) - 1, i + max_hold):
                exit_idx, reason = j, "time"
                break
        if exit_idx is None:
            i += 1
            continue
        xms = times[exit_idx]
        xa = by_a[xms]["close"]
        xb = by_b[xms]["close"]
        ra = (xa / ea - 1.0) if side_a == "long" else (ea - xa) / ea
        rb = (xb / eb - 1.0) if side_b == "long" else (eb - xb) / eb
        fa_ret = funding_ret(fa[0], fa[1], side_a, entry_ms, xms)
        fb_ret = funding_ret(fb[0], fb[1], side_b, entry_ms, xms)
        cost_a = (FEE + SLIP) + (xa / ea) * (FEE + SLIP)
        cost_b = (FEE + SLIP) + (xb / eb) * (FEE + SLIP)
        net = 0.5 * (ra + rb + fa_ret + fb_ret - cost_a - cost_b)
        trades.append(
            {
                "entry_ms": entry_ms,
                "exit_ms": xms,
                "z_entry": round(z, 2),
                "z_exit": round(zj, 2),
                "side_a": side_a,
                "side_b": side_b,
                "net": net,
                "reason": reason,
                "bars": exit_idx - i,
            }
        )
        i = exit_idx + 1
    return trades


def summarize(trades):
    if not trades:
        return {"n": 0}
    rs = [t["net"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_month = {}
    for t in trades:
        m = datetime.datetime.fromtimestamp(t["exit_ms"] / 1000, tz=UTC).strftime("%Y-%m")
        by_month.setdefault(m, []).append(t["net"])
    ordered = sorted(trades, key=lambda t: t["exit_ms"])
    mid = len(ordered) // 2
    h1 = sum(t["net"] for t in ordered[:mid]) / max(1, mid)
    h2 = sum(t["net"] for t in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "n": len(trades),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_pct": round(sum(rs) / len(rs) * 100, 3),
        "total_pct": round(sum(rs) * 100, 1),
        "pf": round(gw / gl, 3) if gl else None,
        "first_half_pct": round(h1 * 100, 3),
        "second_half_pct": round(h2 * 100, 3),
        "months_pos": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "monthly": {m: round(sum(v) * 100, 2) for m, v in sorted(by_month.items())},
    }


def main() -> int:
    pairs = [("ETHUSDT", "BTCUSDT"), ("SOLUSDT", "BTCUSDT")]
    funding = {}
    for s in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        funding[s] = load_funding(s)
    results = {}
    for tf, daily in (("8h", False), ("1d", True)):
        print(f"\n=== {tf} ===", flush=True)
        for a, b in pairs:
            if daily:
                bars_a = load_bars(Path(f"runtime/daily_cache/{a}.json"), daily=True)
                bars_b = load_bars(Path(f"runtime/daily_cache/{b}.json"), daily=True)
            else:
                bars_a = load_bars(Path(f"runtime/funding_cache/{a}.json"))
                bars_b = load_bars(Path(f"runtime/funding_cache/{b}.json"))
            for lookback in (20, 40, 80):
                for entry_z in (1.5, 2.0, 2.5):
                    for stop_z in (3.5, 5.0):
                        tr = run_pair(bars_a, bars_b, funding[a], funding[b], lookback, entry_z, 0.25, stop_z, 40)
                        if len(tr) < 10:
                            continue
                        s = summarize(tr)
                        key = f"{tf} {a[:-4]}/{b[:-4]} lb={lookback} z={entry_z} stop={stop_z}"
                        results[key] = s
                        print(f"{key:<40} n={s['n']:<4} win={s['win_rate']:<5} avg={s['avg_pct']:+.3f}% pf={s['pf']} halves={s['first_half_pct']:+.2f}/{s['second_half_pct']:+.2f} months+={s['months_pos']}/{s['months']}", flush=True)
    json.dump(results, open("runtime/pairs_results.json", "w"), indent=2)
    print("wrote runtime/pairs_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
