"""Cross-sectional momentum study on the 2-year 8h panel (30 liquid coins).

At each rebalance, rank coins by trailing return (lookback), go long the top K
and short the bottom K, hold for the rebalance interval, then rotate. Funding is
credited/debited while held; 5 bps fee + 2 bps slip each side.

No stop for the raw factor test; the live sleeve (if added) would carry a stop.
"""

from __future__ import annotations

import argparse
import datetime
import json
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
        d["by_close"] = {b[1]: b for b in d["bars"]}
        d["ft"] = [x[0] for x in d["funding"]]
        d["fr"] = [x[1] for x in d["funding"]]
        docs.append(d)
    return docs


def funding_return(doc, side, entry_ms, exit_ms):
    import bisect

    ft, fr = doc["ft"], doc["fr"]
    i = bisect.bisect_right(ft, entry_ms)
    total = 0.0
    while i < len(ft) and ft[i] <= exit_ms:
        total += (-fr[i] if side == "long" else fr[i])
        i += 1
    return total


def run(docs, lookback, rebalance, topk, stop_pct=0.0, allow_long=True, allow_short=True):
    # use a common 8h clock: every bar close from the most complete symbol
    ref = max(docs, key=lambda d: len(d["bars"]))
    closes = [b[1] for b in ref["bars"]]
    events = []
    for bi in range(lookback, len(closes) - rebalance, rebalance):
        tms = closes[bi]
        exit_ms = closes[min(bi + rebalance, len(closes) - 1)]
        scored = []
        for d in docs:
            if tms not in d["by_close"]:
                continue
            b = d["by_close"][tms]
            hist = None
            # find close lookback bars earlier on the ref clock
            prev_ms = closes[bi - lookback]
            if prev_ms not in d["by_close"]:
                continue
            p0 = d["by_close"][prev_ms][5]
            p1 = b[5]
            if p0 <= 0:
                continue
            scored.append((p1 / p0 - 1.0, d, b))
        if len(scored) < topk * 2:
            continue
        scored.sort(key=lambda x: x[0], reverse=True)
        longs = scored[:topk] if allow_long else []
        shorts = scored[-topk:] if allow_short else []
        for leg, picks in (("long", longs), ("short", shorts)):
            for _score, d, b in picks:
                entry = b[5]
                exit_p = None
                exit_used = exit_ms
                reason = "rebalance"
                if stop_pct:
                    stop = entry * (1 - stop_pct) if leg == "long" else entry * (1 + stop_pct)
                    # walk bars after entry until rebalance
                    for bb in d["bars"]:
                        if bb[1] <= tms:
                            continue
                        if bb[1] > exit_ms:
                            break
                        if (leg == "long" and bb[4] <= stop) or (leg == "short" and bb[3] >= stop):
                            exit_p, exit_used, reason = stop, bb[1], "stop"
                            break
                if exit_p is None:
                    # close at/before exit_ms (fast path: exact 8h close)
                    best = d["by_close"].get(exit_ms)
                    if best is None:
                        for bb in d["bars"]:
                            if bb[1] <= exit_ms:
                                best = bb
                            else:
                                break
                    if best is None:
                        continue
                    exit_p = best[5]
                    exit_used = best[1]
                ret = (exit_p / entry - 1.0) if leg == "long" else (entry - exit_p) / entry
                fund = funding_return(d, leg, tms, exit_used)
                cost = (FEE + SLIP) + (exit_p / entry) * (FEE + SLIP)
                net = ret + fund - cost
                events.append(
                    {
                        "symbol": d["symbol"],
                        "leg": leg,
                        "entry_ms": tms,
                        "exit_ms": exit_used,
                        "score": _score,
                        "ret": ret,
                        "funding": fund,
                        "net": net,
                        "reason": reason,
                    }
                )
    return events


def summarize(events, label):
    if not events:
        return {"label": label, "n": 0}
    nets = [e["net"] for e in events]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_month = {}
    for e in events:
        m = datetime.datetime.fromtimestamp(e["exit_ms"] / 1000, tz=UTC).strftime("%Y-%m")
        by_month.setdefault(m, []).append(e["net"])
    ordered = sorted(events, key=lambda e: e["exit_ms"])
    mid = len(ordered) // 2
    h1 = sum(e["net"] for e in ordered[:mid]) / max(1, mid)
    h2 = sum(e["net"] for e in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "label": label,
        "n": len(events),
        "win_rate": round(len(wins) / len(nets) * 100, 1),
        "avg_net_pct": round(sum(nets) / len(nets) * 100, 3),
        "total_net_pct": round(sum(nets) * 100, 1),
        "pf": round(gw / gl, 3) if gl else None,
        "avg_funding_pct": round(sum(e["funding"] for e in events) / len(events) * 100, 3),
        "positive_months": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "first_half_avg_pct": round(h1 * 100, 3),
        "second_half_avg_pct": round(h2 * 100, 3),
        "monthly_total_pct": {m: round(sum(v) * 100, 2) for m, v in sorted(by_month.items())},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", default="runtime/funding_cache")
    ap.add_argument("--out", default="runtime/xsmom_results.json")
    ap.add_argument("--stop", type=float, default=0.0)
    args = ap.parse_args()
    docs = load_docs(Path(args.cache))
    print(f"docs: {len(docs)} symbols, bars {min(len(d['bars']) for d in docs)}..{max(len(d['bars']) for d in docs)}", flush=True)
    results = []
    for lookback in (9, 21, 42, 90):  # 3d, 7d, 14d, 30d
        for rebalance in (3, 6, 21):  # 1d, 2d, 7d
            for topk in (1, 2):
                for leg in ("long", "short", "both"):
                    ev = run(
                        docs, lookback, rebalance, topk, stop_pct=args.stop,
                        allow_long=leg in ("long", "both"), allow_short=leg in ("short", "both"),
                    )
                    if len(ev) < 20:
                        continue
                    s = summarize(ev, f"lookback={lookback*8}h rebal={rebalance*8}h K={topk} {leg}")
                    s["params"] = {"lookback": lookback, "rebalance": rebalance, "topk": topk, "leg": leg, "stop": args.stop}
                    results.append(s)
                    print(
                        f"{s['label']:<48} n={s['n']:<5} win={s['win_rate']:<5} avg={s['avg_net_pct']:+.3f}% pf={s['pf']} "
                        f"halves={s['first_half_avg_pct']:+.2f}/{s['second_half_avg_pct']:+.2f} months+={s['positive_months']}/{s['months']}",
                        flush=True,
                    )
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
