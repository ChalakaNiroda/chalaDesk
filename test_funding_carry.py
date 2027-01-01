"""Funding-rate carry / extreme-funding fade study on 8h Binance data.

Signal: rolling z-score of the last ~30 days of 8h funding rates.
  z >= +threshold and funding > 0  -> short perp (collect positive funding)
  z <= -threshold and funding < 0  -> long perp  (collect negative funding)
Entry at the 8h bar close after the funding timestamp; hold fixed hours or stop.
Funding events inside the hold are credited/debited; 5 bps fee + 2 bps slip
each side.

No lookahead: signal uses funding rates available at entry; exit uses bars after
entry; one-open portfolio is greedy by entry time.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

from chaladesk.exchange import BinanceFutures
from scan_watchlist import top_coin_perps
from train_signal_model import fetch_funding_history, fetch_klines_history

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UTC = datetime.timezone.utc
FEE = 5.0 / 10_000
SLIP = 2.0 / 10_000


def load_or_fetch(ex, sym, days, cache_dir):
    safe = "".join(ch if ch.isalnum() else "_" for ch in sym)
    path = cache_dir / f"{safe}.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    bars = fetch_klines_history(ex, sym, "8h", days)
    if len(bars) < 100:
        return None
    ft, fr = fetch_funding_history(ex, sym, int(bars[0].open_ms), int(bars[-1].close_ms))
    doc = {
        "bars": [[c.open_ms, c.close_ms, c.open, c.high, c.low, c.close] for c in bars],
        "funding": [[t, r] for t, r in zip(ft, fr)],
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return doc


def simulate(doc, z_threshold, hold_bars, stop_pct):
    bars = doc["bars"]
    funding = doc["funding"]
    # funding arrays
    ft = [f[0] for f in funding]
    fr = [f[1] for f in funding]
    if not ft:
        return []
    import bisect

    out = []
    for i in range(90, len(bars) - 2):
        entry_ms = bars[i][1]  # bar close
        fi = bisect.bisect_right(ft, entry_ms) - 1
        if fi < 90:
            continue
        history = fr[fi - 89 : fi + 1]
        mean = sum(history) / len(history)
        var = sum((x - mean) ** 2 for x in history) / len(history)
        std = var ** 0.5
        if std <= 0:
            continue
        z = (fr[fi] - mean) / std
        f = fr[fi]
        side = None
        if z >= z_threshold and f > 0:
            side = "short"
        elif z <= -z_threshold and f < 0:
            side = "long"
        if side is None:
            continue
        entry = bars[i][5]
        stop = entry * (1 + stop_pct) if side == "short" else entry * (1 - stop_pct)
        exit_price = None
        exit_ms = None
        reason = None
        last_j = min(len(bars) - 2, i + hold_bars)
        for j in range(i + 1, last_j + 1):
            _, cms, _o, high, low, close = bars[j]
            if side == "long":
                if low <= stop:
                    exit_price, exit_ms, reason = stop, cms, "stop"
                    break
            else:
                if high >= stop:
                    exit_price, exit_ms, reason = stop, cms, "stop"
                    break
            if j == last_j:
                exit_price, exit_ms, reason = close, cms, "hold"
        if exit_price is None:
            exit_price, exit_ms, reason = bars[last_j][5], bars[last_j][1], "hold"
        price_ret = (exit_price / entry - 1.0) if side == "long" else (entry - exit_price) / entry
        funding_ret = 0.0
        for k in range(fi + 1, len(ft)):
            if ft[k] > exit_ms:
                break
            if ft[k] <= entry_ms:
                continue
            funding_ret += (-fr[k] if side == "long" else fr[k])
        cost = (FEE + SLIP) + (exit_price / entry) * (FEE + SLIP)
        net = price_ret + funding_ret - cost
        out.append(
            {
                "symbol": doc.get("symbol"),
                "side": side,
                "entry_ms": int(entry_ms),
                "exit_ms": int(exit_ms),
                "entry": entry,
                "exit": exit_price,
                "reason": reason,
                "price_ret": price_ret,
                "funding_ret": funding_ret,
                "net": net,
                "r": net / stop_pct,
                "funding_rate": f,
                "z": z,
            }
        )
    return out


def summarize(trades, label, stop_pct):
    if not trades:
        return {"label": label, "n": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_month = {}
    for t in trades:
        m = datetime.datetime.fromtimestamp(t["exit_ms"] / 1000, tz=UTC).strftime("%Y-%m")
        by_month.setdefault(m, []).append(t["r"])
    # first/second half by exit time
    ordered = sorted(trades, key=lambda t: t["exit_ms"])
    mid = len(ordered) // 2
    h1 = sum(t["r"] for t in ordered[:mid]) / max(1, mid)
    h2 = sum(t["r"] for t in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "label": label,
        "n": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 1),
        "pf": round(gw / gl, 3) if gl else None,
        "avg_funding_ret": round(sum(t["funding_ret"] for t in trades) / len(trades), 5),
        "avg_price_ret": round(sum(t["price_ret"] for t in trades) / len(trades), 5),
        "positive_months": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "first_half_avg_r": round(h1, 3),
        "second_half_avg_r": round(h2, 3),
        "monthly_total_r": {m: round(sum(v), 2) for m, v in sorted(by_month.items())},
    }


def one_open(trades):
    ordered = sorted(trades, key=lambda t: (t["entry_ms"], t["symbol"] or ""))
    selected = []
    free_at = 0
    for t in ordered:
        if t["entry_ms"] >= free_at:
            selected.append(t)
            free_at = max(free_at, t["exit_ms"])
    return selected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=730.0)
    ap.add_argument("--limit-symbols", type=int, default=30)
    ap.add_argument("--min-volume-m", type=float, default=10.0)
    ap.add_argument("--out", default="runtime/funding_carry_results.json")
    args = ap.parse_args()
    ex = BinanceFutures()
    syms = top_coin_perps(ex, args.limit_symbols, min_volume_m=args.min_volume_m, min_age_days=180.0)
    cache_dir = Path("runtime/funding_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    docs = []
    t0 = time.time()
    for k, (sym, qv) in enumerate(syms, 1):
        doc = load_or_fetch(ex, sym, args.days, cache_dir)
        if doc:
            doc["symbol"] = sym
            docs.append(doc)
        if k % 10 == 0:
            print(f"  loaded {k}/{len(syms)} ({time.time()-t0:.0f}s)", flush=True)
    print(f"symbols with data: {len(docs)}", flush=True)
    results = []
    for stop_pct in (0.04, 0.06):
        for hold_bars in (3, 6, 9):  # 24h, 48h, 72h
            for z_thr in (1.5, 2.0, 2.5):
                all_trades = []
                for doc in docs:
                    all_trades.extend(simulate(doc, z_thr, hold_bars, stop_pct))
                if len(all_trades) < 20:
                    continue
                port = one_open(all_trades)
                label = f"z>={z_thr} hold={hold_bars*8}h stop={stop_pct*100:.0f}%"
                res = {
                    "params": {"z": z_thr, "hold_bars": hold_bars, "stop_pct": stop_pct},
                    "all": summarize(all_trades, label + " all", stop_pct),
                    "portfolio": summarize(port, label + " one-open", stop_pct),
                }
                results.append(res)
                a = res["all"]
                p = res["portfolio"]
                print(f"{label:<32} all n={a['n']:<4} win={a['win_rate']:<4} avgR={a['avg_r']:+.3f} pf={a['pf']} | oneopen n={p['n']:<4} avgR={p['avg_r']:+.3f} pf={p['pf']} | halves {a['first_half_avg_r']:+.2f}/{a['second_half_avg_r']:+.2f}", flush=True)
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
