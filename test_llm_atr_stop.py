"""Replay logged LLM chart candidates with wider ATR-based stops.

Baseline: the chart's logged stop/take (stop capped at 3%).
Variant: stop = clamp(mult * ATR, 0.4, max_stop), target = R_mult * stop.
Entry at the chart's logged entry price/time; outcome from subsequent 5m bars;
12h timeout; fees 5bps + 2bps each side.
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import json
import sqlite3
import sys
from pathlib import Path

from paperdesk.exchange import BinanceFutures

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UTC = datetime.timezone.utc
FEE = 5.0 / 10_000
SLIP = 2.0 / 10_000


def load_candidates(days=5):
    cut = int((datetime.datetime.now().timestamp() - days * 86400) * 1000)
    c = sqlite3.connect("runtime/trade_live.db")
    c.row_factory = sqlite3.Row
    out = []
    for r in c.execute("SELECT ts,symbol,accepted,reject_reason,raw FROM decisions WHERE ts>? AND raw LIKE '%\"chart\"%' ORDER BY ts", (cut,)):
        try:
            st = json.loads(r["raw"] or "{}")
        except Exception:
            continue
        ch = st.get("chart")
        cand = st.get("candidate") or {}
        if not isinstance(ch, dict) or ch.get("side") not in ("long", "short"):
            continue
        try:
            entry = float(ch.get("entry") or cand.get("price") or 0)
            stop = float(ch.get("stop_pct") or 0)
            take = float(ch.get("take_pct") or 0)
            atr = float(cand.get("atr_pct") or 0)
        except (TypeError, ValueError):
            continue
        if entry <= 0 or stop <= 0 or atr <= 0:
            continue
        out.append({
            "ts": int(r["ts"]), "symbol": r["symbol"], "side": ch["side"], "entry": entry,
            "stop_pct": stop, "take_pct": take, "atr_pct": atr, "sleeve": st.get("sleeve"),
            "skeptic": (st.get("skeptic") or {}).get("verdict"), "reason": r["reject_reason"],
            "prediction": (st.get("prediction") or {}).get("probability"),
        })
    return out


def simulate(trade, bars, stop_pct, take_pct, hold_min=720):
    entry = trade["entry"]
    side = trade["side"]
    stop = entry * (1 - stop_pct / 100.0) if side == "long" else entry * (1 + stop_pct / 100.0)
    target = entry * (1 + take_pct / 100.0) if side == "long" else entry * (1 - take_pct / 100.0)
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    start = trade["ts"]
    end = start + hold_min * 60_000
    for b in bars:
        if b.open_ms < start:
            continue
        if b.open_ms > end:
            break
        if side == "long":
            hs, ht = b.low <= stop, b.high >= target
        else:
            hs, ht = b.high >= stop, b.low <= target
        if hs:
            exit_p, reason = stop, "stop"
            break
        if ht:
            exit_p, reason = target, "target"
            break
        if b.close_ms >= end:
            exit_p, reason = b.close, "timeout"
            break
    else:
        return None
    ret = (exit_p / entry - 1.0) if side == "long" else (entry - exit_p) / entry
    cost = (FEE + SLIP) + (exit_p / entry) * (FEE + SLIP)
    r = (ret - cost) / (risk / entry)
    return {"r": r, "reason": reason}


def stats(rows, label):
    if not rows:
        return {"label": label, "n": 0}
    rs = [x["r"] for x in rows]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    return {
        "label": label, "n": len(rs),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 1),
        "pf": round(gw / gl, 3) if gl else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=5.0)
    args = ap.parse_args()
    cands = load_candidates(args.days)
    print(f"chart candidates: {len(cands)} · symbols: {len(set(c['symbol'] for c in cands))}", flush=True)
    ex = BinanceFutures()
    bars_by = {}
    for i, sym in enumerate(sorted(set(c["symbol"] for c in cands)), 1):
        try:
            bars_by[sym] = ex.closed_klines(sym, "5m", 1500)
        except Exception:
            bars_by[sym] = []
        if i % 20 == 0:
            print(f"  fetched {i} symbols", flush=True)
    results = []
    configs = [("chart_original", None, None)]
    for mult in (1.2, 1.5, 2.0):
        for rmult in (1.5, 1.8, 2.0):
            configs.append((f"atr{mult}R{rmult}", mult, rmult))
    for name, mult, rmult in configs:
        rows = []
        tagged = []
        for c in cands:
            bars = bars_by.get(c["symbol"]) or []
            if not bars:
                continue
            if name == "chart_original":
                stop, take = c["stop_pct"], c["take_pct"]
            else:
                stop = min(8.0, max(0.4, mult * c["atr_pct"]))
                take = stop * rmult
            res = simulate(c, bars, stop, take)
            if res:
                rows.append(res)
                res2 = dict(res)
                res2["skeptic"] = c.get("skeptic")
                res2["sleeve"] = c.get("sleeve")
                tagged.append(res2)
        results.append(stats(rows, name))
        s = results[-1]
        print(f"{name:<16} n={s['n']:<4} win={s.get('win_rate')} avgR={s.get('avg_r')} pf={s.get('pf')}", flush=True)
        if name in ("chart_original", "atr1.2R2.0", "atr1.5R2.0"):
            for group, key in (("BUY", lambda r: r["skeptic"] == "BUY"), ("nonBUY", lambda r: r["skeptic"] != "BUY")):
                sub = [r for r in tagged if key(r)]
                g = stats(sub, group)
                print(f"    {group:<8} n={g['n']:<4} win={g.get('win_rate')} avgR={g.get('avg_r')} pf={g.get('pf')}", flush=True)
            for sl in sorted(set(r["sleeve"] or "?" for r in tagged)):
                sub = [r for r in tagged if (r["sleeve"] or "?") == sl]
                g = stats(sub, sl)
                print(f"    {sl:<12} n={g['n']:<4} win={g.get('win_rate')} avgR={g.get('avg_r')} pf={g.get('pf')}", flush=True)
    json.dump(results, open("runtime/llm_atr_stop_results.json", "w"), indent=2)
    print("wrote runtime/llm_atr_stop_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
