"""Crypto opening-range breakout (ORB) study, adapted from day-trader-skill.

Repo rules ported:
- opening range = first 15 minutes (three 5m bars)
- long trigger = first completed 5m bar closing above the range high
- stop = opening-range midpoint
- target = 2R
- flat by session end (no overnight)
- long-only (v2 of the repo is long-only)

Two session definitions are tested:
- US: 09:30-15:55 America/New_York (matches the stock ORB)
- UTC: 00:00-23:55 UTC (24/7 crypto day)
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

from chaladesk.exchange import BinanceFutures
from chaladesk.util import interval_ms
from scan_watchlist import top_coin_perps
from train_signal_model import fetch_klines_history

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UTC = datetime.timezone.utc


def _nth_sunday(year: int, month: int, n: int) -> datetime.date:
    d = datetime.date(year, month, 1)
    offset = (6 - d.weekday()) % 7
    return d + datetime.timedelta(days=offset + 7 * (n - 1))


def _eastern(dt_utc: datetime.datetime) -> datetime.datetime:
    """US Eastern with the 2007+ DST rule (2nd Sunday Mar 07:00 UTC -> 1st Sunday Nov 06:00 UTC)."""
    y = dt_utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0), tzinfo=UTC)
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0), tzinfo=UTC)
    offset = -4 if start <= dt_utc < end else -5
    return dt_utc.astimezone(datetime.timezone(datetime.timedelta(hours=offset)))


def local_dt(ms: int, tz: str) -> datetime.datetime:
    dt = datetime.datetime.fromtimestamp(ms / 1000.0, tz=UTC)
    return _eastern(dt) if tz == "US" else dt


def _session_bars(bars, tz, date):
    out = []
    for c in bars:
        t = local_dt(c.open_ms, tz)
        if t.date() != date:
            continue
        out.append((t, c))
    return out


def simulate_session(bars, tz, open_hm, cutoff_hm, flat_hm, range_minutes=15, fee_bps=5.0, slip_bps=2.0, both_sides=False):
    """Return long (and optionally short) candidate trades for one symbol/day."""
    trades = []
    by_date = {}
    for c in bars:
        d = local_dt(c.open_ms, tz).date()
        by_date.setdefault(d, []).append(c)
    for date, day_bars in sorted(by_date.items()):
        day_bars.sort(key=lambda c: c.open_ms)
        or_bars = []
        for t, c in [(local_dt(c.open_ms, tz), c) for c in day_bars]:
            hm = t.hour * 60 + t.minute
            if open_hm <= hm < open_hm + range_minutes:
                or_bars.append(c)
        if len(or_bars) < max(1, range_minutes // 5):
            continue
        or_high = max(c.high for c in or_bars)
        or_low = min(c.low for c in or_bars)
        or_mid = (or_high + or_low) / 2.0
        if or_high <= or_low:
            continue
        # entry bars: completed inside [open+range, cutoff]
        candidates = []
        for idx, c in enumerate(day_bars):
            t_open = local_dt(c.open_ms, tz)
            hm_open = t_open.hour * 60 + t_open.minute
            t_close = local_dt(c.close_ms, tz)
            hm_close = t_close.hour * 60 + t_close.minute
            if hm_open < open_hm + range_minutes or hm_close > cutoff_hm:
                continue
            candidates.append((idx, c))
        for side in (["long", "short"] if both_sides else ["long"]):
            trig = None
            for idx, c in candidates:
                if side == "long" and c.close > or_high:
                    trig = (idx, c)
                    break
                if side == "short" and c.close < or_low:
                    trig = (idx, c)
                    break
            if trig is None:
                continue
            idx, bar = trig
            entry = float(bar.close)
            if side == "long":
                stop = or_mid
                risk = entry - stop
                if risk <= 0:
                    continue
                target = entry + 2.0 * risk
            else:
                stop = or_mid
                risk = stop - entry
                if risk <= 0:
                    continue
                target = entry - 2.0 * risk
            # simulate from the next bar
            exit_price = None
            exit_reason = None
            exit_ms = None
            for c2 in day_bars[idx + 1 :]:
                if side == "long":
                    hit_stop = c2.low <= stop
                    hit_target = c2.high >= target
                else:
                    hit_stop = c2.high >= stop
                    hit_target = c2.low <= target
                if hit_stop and hit_target:
                    exit_price, exit_reason = stop, "stop"  # conservative: stop first
                    exit_ms = c2.open_ms
                    break
                if hit_stop:
                    exit_price, exit_reason = stop, "stop"
                    exit_ms = c2.open_ms
                    break
                if hit_target:
                    exit_price, exit_reason = target, "target"
                    exit_ms = c2.open_ms
                    break
                t_close2 = local_dt(c2.close_ms, tz)
                if t_close2.hour * 60 + t_close2.minute >= flat_hm:
                    exit_price, exit_reason = float(c2.close), "flat"
                    exit_ms = c2.close_ms
                    break
            if exit_price is None:
                c_last = day_bars[-1]
                exit_price, exit_reason, exit_ms = float(c_last.close), "eod", c_last.close_ms
            cost = (entry + exit_price) * (fee_bps + slip_bps) / 10_000.0
            r = ((exit_price - entry) if side == "long" else (entry - exit_price))
            r_mult = (r - cost) / risk
            trades.append(
                {
                    "symbol": None,  # filled by caller
                    "date": date.isoformat(),
                    "side": side,
                    "entry_ms": int(bar.close_ms),
                    "exit_ms": int(exit_ms),
                    "entry": entry,
                    "stop": stop,
                    "target": target,
                    "exit": exit_price,
                    "reason": exit_reason,
                    "r": r_mult,
                }
            )
    return trades


def summarize(trades, label):
    if not trades:
        return {"label": label, "n": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
    by_month = {}
    for t in trades:
        m = t["date"][:7]
        by_month.setdefault(m, []).append(t["r"])
    months = {m: round(sum(v) / len(v), 3) for m, v in sorted(by_month.items())}
    return {
        "label": label,
        "n": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 2),
        "pf": round(gw / gl, 3) if gl else None,
        "avg_win_r": round(sum(wins) / len(wins), 3) if wins else 0,
        "avg_loss_r": round(sum(losses) / len(losses), 3) if losses else 0,
        "reasons": by_reason,
        "positive_months": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "monthly_avg_r": months,
    }


def portfolio_one_at_a_time(trades):
    """Greedy non-overlapping selection by entry time: max one open at a time."""
    ordered = sorted(trades, key=lambda t: (t["entry_ms"], t["symbol"], t["side"]))
    selected = []
    free_at = 0
    for t in ordered:
        if t["entry_ms"] >= free_at:
            selected.append(t)
            free_at = max(free_at, t["exit_ms"])
    return selected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=90.0)
    ap.add_argument("--limit-symbols", type=int, default=30)
    ap.add_argument("--min-volume-m", type=float, default=10.0)
    ap.add_argument("--out", default="runtime/orb_backtest.json")
    args = ap.parse_args()
    ex = BinanceFutures()
    syms = top_coin_perps(ex, args.limit_symbols, min_volume_m=args.min_volume_m, min_age_days=180.0)
    print(f"universe: {len(syms)} symbols · {args.days:.0f}d 5m data", flush=True)
    t0 = time.time()
    all_us, all_utc = [], []
    cache_dir = Path("runtime/orb_5m_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    for k, (sym, _qv) in enumerate(syms, 1):
        safe = "".join(ch if ch.isalnum() else "_" for ch in sym)
        cache = cache_dir / f"{safe}.json"
        if cache.exists():
            try:
                d = json.loads(cache.read_text(encoding="utf-8"))
                all_us.extend(d.get("us", []))
                all_utc.extend(d.get("utc", []))
                print(f"  {k}/{len(syms)} {safe} cached us={len(d.get('us', []))} utc={len(d.get('utc', []))}", flush=True)
                continue
            except Exception:
                pass
        try:
            bars = fetch_klines_history(ex, sym, "5m", args.days)
        except Exception as exc:
            print(f"  {sym} fetch error {str(exc)[:60]}", flush=True)
            continue
        if len(bars) < 500:
            continue
        us = simulate_session(bars, "US", 9 * 60 + 30, 15 * 60 + 30, 15 * 60 + 55)
        utc = simulate_session(bars, "UTC", 0, 23 * 60 + 30, 23 * 60 + 55)
        for t in us:
            t["symbol"] = sym
        for t in utc:
            t["symbol"] = sym
        all_us.extend(us)
        all_utc.extend(utc)
        cache.write_text(json.dumps({"us": us, "utc": utc}), encoding="utf-8")
        if k % 5 == 0:
            print(f"  {k}/{len(syms)} {safe} bars={len(bars)} us={len(us)} utc={len(utc)} ({time.time()-t0:.0f}s)", flush=True)
    results = {}
    for label, trades in (("us_open", all_us), ("utc_day", all_utc)):
        port = portfolio_one_at_a_time(trades)
        results[label] = {
            "all_signals": summarize(trades, label + " all signals"),
            "one_open_portfolio": summarize(port, label + " one-open portfolio"),
        }
        print(f"\n=== {label} ===", flush=True)
        for k2, v in results[label].items():
            print(k2, {kk: v[kk] for kk in ("n", "win_rate", "avg_r", "total_r", "pf", "positive_months", "months")}, flush=True)
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"\nwrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
