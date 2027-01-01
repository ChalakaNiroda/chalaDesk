"""Post-hoc analysis: exchange reconciliation and prediction calibration."""

from __future__ import annotations

import json
from collections import defaultdict

from .ledger import Ledger


def reconcile_ledger(trader, ledger: Ledger) -> dict:
    """Rewrite closed-trade PnL from Binance's income statement.

    For each closed trade, sum all income for that symbol between open and close
    (a few seconds of slack) and store it. Returns a summary dict.
    """
    rows = ledger.conn.execute(
        "SELECT id, symbol, opened_at, closed_at FROM trades WHERE closed_at IS NOT NULL ORDER BY id"
    ).fetchall()
    updated = 0
    cleared = []
    for r in rows:
        if not r["closed_at"] or r["closed_at"] <= r["opened_at"]:
            continue
        start = max(0, int(r["opened_at"]) - 5000)
        end = int(r["closed_at"]) + 5000
        try:
            income = trader.income(start_ms=start, end_ms=end, symbol=r["symbol"], limit=1000)
        except Exception:
            continue
        window = [
            x for x in income
            if x.get("symbol") == r["symbol"] and start <= int(x.get("time", 0) or 0) <= end
        ]
        if not window:
            continue
        actual = sum(float(x.get("income", 0) or 0) for x in window)
        old = ledger.conn.execute("SELECT pnl FROM trades WHERE id=?", (r["id"],)).fetchone()[0]
        old = float(old or 0.0)
        ledger.update_trade_pnl(int(r["id"]), actual)
        updated += 1
        # A trade the old synthetic accounting called a loss may actually be a
        # win. If so, the loss-streak/loss-block it caused is stale: clear it.
        if old <= 0 < actual:
            ledger.delete_meta(f"pipe_losses:{r['symbol']}")
            ledger.delete_meta(f"pipe_cd:{r['symbol']}")
            cleared.append(r["symbol"])
    try:
        wallet = trader.wallet()["wallet"]
        ledger.set_meta("balance", f"{wallet:.8f}")
    except Exception:
        pass
    return {"updated": updated, "total_trades": len(rows), "cleared_blocks": cleared}


def prediction_calibration(ledger: Ledger) -> dict:
    """Compare stored prediction probabilities with actual trade outcomes."""
    decisions = ledger.conn.execute(
        "SELECT ts, symbol, action, accepted, raw FROM decisions WHERE raw LIKE '%\"prediction\"%'"
    ).fetchall()
    trades = ledger.conn.execute(
        "SELECT id, symbol, side, opened_at, closed_at, exit_reason, pnl FROM trades WHERE closed_at IS NOT NULL"
    ).fetchall()
    samples = []
    for d in decisions:
        import json
        try:
            raw = json.loads(d["raw"] or "{}")
        except Exception:
            continue
        pred = raw.get("prediction")
        if not isinstance(pred, dict) or not d["accepted"]:
            continue
        # find the trade opened right after this decision on the same symbol
        match = None
        for t in trades:
            if t["symbol"] == d["symbol"] and abs(int(t["opened_at"]) - int(d["ts"])) <= 600_000:
                match = t
                break
        if match is None:
            continue
        try:
            p = float(pred.get("probability", 0))
        except (TypeError, ValueError):
            continue
        outcome = 1 if float(match["pnl"]) > 0 else 0
        samples.append((p, outcome, pred.get("direction", ""), d["action"], d["symbol"], match["exit_reason"]))

    if not samples:
        return {"n": 0, "samples": []}
    brier = sum((p - y) ** 2 for p, y, *_ in samples) / len(samples)
    buckets = defaultdict(lambda: [0, 0.0, 0.0])  # n, sum_prob, sum_outcome
    for p, y, *_ in samples:
        b = min(9, int(p * 10))
        buckets[b][0] += 1
        buckets[b][1] += p
        buckets[b][2] += y
    return {
        "n": len(samples),
        "brier": round(brier, 4),
        "mean_prob": round(sum(p for p, *_ in samples) / len(samples), 3),
        "win_rate": round(sum(y for _, y, *_ in samples) / len(samples), 3),
        "buckets": {f"{b/10:.1f}-{(b+1)/10:.1f}": {"n": v[0], "mean_prob": round(v[1] / v[0], 3), "actual": round(v[2] / v[0], 3)} for b, v in sorted(buckets.items())},
        "samples": samples,
    }
