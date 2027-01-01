"""Profit-lock study on squeeze8h and swing1d signals.

Baseline = live behavior today: stop moves to breakeven at +1R; target ~2R.
Variants = additionally move stop to +lock_to R once favorable excursion reaches
+lock_after R.

Path is evaluated bar-by-bar; stop checked before target (conservative); a lock
update only applies to subsequent bars. Fees 5 bps + 2 bps slip each side.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from chaladesk.backtest import _simulate
from chaladesk.config import load_config
from chaladesk.exchange import BinanceFutures, SymbolSpec
from chaladesk.strategy import build_snapshot, rule_decision, validate
import test_squeeze as sq
import test_htf_trend as ht

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FEE = 5.0 / 10_000
SLIP = 2.0 / 10_000


def evaluate_path(entry, stop0, target, side, path, mode="baseline", lock_after=1.5, lock_to=0.5, be_at=1.0):
    risk = abs(entry - stop0)
    if risk <= 0 or not path:
        return None, "nopath", 0
    stop = stop0
    reason = "end"
    exit_p = path[-1]["close"]
    exit_idx = len(path) - 1
    for idx, b in enumerate(path):
        if side == "long":
            hs, ht = b["low"] <= stop, b["high"] >= target
            fav = b["high"]
        else:
            hs, ht = b["high"] >= stop, b["low"] <= target
            fav = b["low"]
        if hs:
            exit_p, reason, exit_idx = stop, "stop", idx
            break
        if ht:
            exit_p, reason, exit_idx = target, "target", idx
            break
        r_fav = ((fav - entry) if side == "long" else (entry - fav)) / risk
        if r_fav >= be_at:
            stop = max(stop, entry) if side == "long" else min(stop, entry)
        if mode == "lock" and r_fav >= lock_after:
            ns = entry + lock_to * risk if side == "long" else entry - lock_to * risk
            stop = max(stop, ns) if side == "long" else min(stop, ns)
        if mode == "trail" and r_fav >= lock_after:
            ns = fav * (1 - lock_to / 100.0) if side == "long" else fav * (1 + lock_to / 100.0)
            stop = max(stop, ns) if side == "long" else min(stop, ns)
    else:
        exit_p = path[-1]["close"]
        exit_idx = len(path) - 1
    ret = (exit_p / entry - 1.0) if side == "long" else (entry - exit_p) / entry
    cost = (FEE + SLIP) + (exit_p / entry) * (FEE + SLIP)
    r = (ret - cost) / (risk / entry)
    return r, reason, exit_idx


def stats(rows):
    if not rows:
        return {"n": 0}
    rs = [x["r"] for x in rows]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    reasons = {}
    for x in rows:
        reasons[x["reason"]] = reasons.get(x["reason"], 0) + 1
    return {
        "n": len(rows),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 1),
        "pf": round(gw / gl, 3) if gl else None,
        "reasons": reasons,
    }


def main() -> int:
    ex = BinanceFutures()
    # ---------- squeeze8h signals (reuse test_squeeze signal generation) ----------
    docs = sq.load_docs(Path("runtime/funding_cache"))
    prepped = [(d, sq.prep(d)) for d in docs]
    by_close = {d["symbol"]: {b[1]: idx for idx, b in enumerate(d["bars"])} for d in docs}
    sq_signals = []
    for d, p in prepped:
        raw = sq.simulate(d, p, 0.25, 0.35, 2.0, 36, both=True)
        for t in raw:
            i = by_close[d["symbol"]].get(t["entry_ms"])
            if i is None:
                continue
            bars = d["bars"][i + 1 : i + 37]
            path = [{"open": b[2], "high": b[3], "low": b[4], "close": b[5]} for b in bars]
            sq_signals.append({"symbol": d["symbol"], "side": t["side"], "entry": t["entry"], "stop": t["stop"], "target": t["target"], "path": path})
    # ---------- swing1d signals: sequential (one position per symbol at a time) ----------
    cfg = ht.load_config()
    cfg["risk"]["max_notional_usd"] = 6.0
    cfg["risk"]["max_stop_pct"] = 12.0
    cfg["risk"]["max_atr_pct"] = 12.0
    cfg["risk"]["min_equity"] = 0.0
    cfg.setdefault("fees", {})["taker_bps"] = 5.0
    syms = [(d["symbol"], ht.candles_8h(d)) for d in docs]
    daily = dict(ht.load_1d(ex, [s for s, _ in syms], Path("runtime/daily_cache")))
    guard = {**cfg["risk"], "min_confidence": 0.55}
    guard["max_stop_pct"] = 12.0
    guard["max_atr_pct"] = 12.0

    def sim_swing(mode, la, lt):
        rows = []
        for sym, cs in daily.items():
            i = 60
            while i < len(cs) - 2:
                snap = build_snapshot(cs[max(0, i - 149) : i + 1], symbol=sym, interval="1d", style="trend_atr", book=None)
                dec = rule_decision(snap, "trend_atr")
                atr = float(snap.get("atr_pct") or 0)
                ok = dec.action != "flat" and atr > 0 and dec.stop_pct >= 0.9 * atr
                if ok:
                    ok, _why = validate(dec, snap, guard)
                if not ok:
                    i += 1
                    continue
                entry = float(cs[i + 1].open)
                stop = entry * (1 - dec.stop_pct / 100) if dec.action == "long" else entry * (1 + dec.stop_pct / 100)
                target = entry * (1 + dec.take_pct / 100) if dec.action == "long" else entry * (1 - dec.take_pct / 100)
                path = [{"open": c.open, "high": c.high, "low": c.low, "close": c.close} for c in cs[i + 1 :]]
                r, reason, exit_idx = evaluate_path(entry, stop, target, dec.action, path, mode=mode, lock_after=la, lock_to=lt)
                if r is not None:
                    rows.append({"r": r, "reason": reason})
                if exit_idx >= len(path) - 1:
                    break
                i = i + 1 + exit_idx + 1
        return rows

    variants = [("baseline", "baseline", 1.5, 0.5)]
    for la in (1.25, 1.5, 1.75):
        for lt in (0.0, 0.25, 0.5, 0.75):
            variants.append((f"lock {la}->{lt}", "lock", la, lt))
    results = {}
    for label in ("squeeze8h", "swing1d"):
        print(f"\n=== {label} ===", flush=True)
        results[label] = {}
        for vname, mode, la, lt in variants:
            if label == "squeeze8h":
                rows = []
                for s in sq_signals:
                    r, reason, _ = evaluate_path(s["entry"], s["stop"], s["target"], s["side"], s["path"], mode=mode, lock_after=la, lock_to=lt)
                    if r is not None:
                        rows.append({"r": r, "reason": reason})
            else:
                rows = sim_swing(mode, la, lt)
            st = stats(rows)
            results[label][vname] = st
            print(f"{vname:<16} n={st['n']:<5} win={st['win_rate']:<5} avgR={st['avg_r']:+.3f} pf={st['pf']} reasons={st.get('reasons')}", flush=True)
    json.dump(results, open("runtime/profit_lock_results.json", "w"), indent=2)
    print("\nwrote runtime/profit_lock_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
