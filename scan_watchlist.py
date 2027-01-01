"""Scan the top-liquid COIN perpetuals and build a validated 4h trend watchlist.

Selection uses two independent rolling walk-forwards (30-day and 15-day windows)
and only keeps symbols that are tradable at our $6 notional cap and hold up on both.
This is still in-sample selection across symbols; treat it as a shortlist, not proof.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from chaladesk.agents import STABLE_BASES
from chaladesk.backtest import _simulate, walk_forward_symbol
from chaladesk.config import load_config
from chaladesk.exchange import BinanceFutures

EXTRA_STABLE = {"FRAX", "USDE", "USDS", "PYUSD", "GUSD", "USDD", "USDT", "USDC"}


def top_coin_perps(ex: BinanceFutures, top: int, min_volume_m: float = 0.0, min_age_days: float = 0.0) -> list[tuple[str, float]]:
    info = ex.exchange_info()
    tickers = {t["symbol"]: t for t in ex.all_24h_tickers()}
    now = __import__("time").time() * 1000
    rows = []
    for s in info.get("symbols", []):
        sym, base = s.get("symbol", ""), s.get("baseAsset", "")
        if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
            continue
        if s.get("underlyingType") != "COIN" or s.get("contractType") != "PERPETUAL":
            continue
        if base in STABLE_BASES or base in EXTRA_STABLE:
            continue
        qv = float((tickers.get(sym) or {}).get("quoteVolume") or 0)
        age_days = (now - int(s.get("onboardDate") or 0)) / 86_400_000
        if qv < min_volume_m * 1e6 or age_days < min_age_days:
            continue
        rows.append((sym, qv))
    rows.sort(key=lambda x: x[1], reverse=True)
    return rows[:top] if top else rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=35, help="0 = all matching symbols")
    ap.add_argument("--min-volume-m", type=float, default=0.0, help="minimum 24h quote volume in millions")
    ap.add_argument("--min-age-days", type=float, default=0.0, help="minimum listing age")
    ap.add_argument("--days", type=int, default=200)
    ap.add_argument("--min-trades", type=int, default=20)
    ap.add_argument("--min-pf", type=float, default=1.05)
    ap.add_argument("--min-positive", type=float, default=0.58)
    ap.add_argument("--max-notional", type=float, default=6.0)
    ap.add_argument("--holdout-bars", type=int, default=240, help="oldest bars reserved from selection")
    ap.add_argument("--out", default="runtime/watchlist_scan.json")
    args = ap.parse_args()

    cfg = load_config()
    ex = BinanceFutures()
    bot = {"name": "rule_trend", "style": "trend", "interval": "4h", "risk_pct": 1.0, "max_leverage": 3}
    rows = top_coin_perps(ex, args.top, min_volume_m=args.min_volume_m, min_age_days=args.min_age_days)
    print(f"scanning {len(rows)} COIN perpetuals, {args.days}d of 4h data...", flush=True)
    results = []
    for idx, (sym, qv) in enumerate(rows, 1):
        try:
            spec = ex.symbol_spec(sym)
            if spec.min_notional > args.max_notional:
                print(f"{idx:2}/{len(rows)} {sym:<14} skip: min_notional ${spec.min_notional:.0f} > ${args.max_notional:.0f}", flush=True)
                continue
            cs_all = ex.klines(sym, "4h", 1500)
            bars_sel = min(len(cs_all), max(120, int(args.days * 6)))
            cs_sel = cs_all[-bars_sel:]
            w30 = walk_forward_symbol(cfg, bot, sym, days=args.days, window_days=30, step_days=30, candles=cs_sel, spec=spec)
            w15 = walk_forward_symbol(cfg, bot, sym, days=args.days, window_days=15, step_days=15, candles=cs_sel, spec=spec)
            holdout_end = min(len(cs_all), 60 + args.holdout_bars)
            hold = _simulate(cfg, bot, sym, cs_all, spec, 60, holdout_end, 15.0) if holdout_end > 70 else {"n": 0, "pnl": 0.0, "pf": None}
        except Exception as exc:
            print(f"{idx:2}/{len(rows)} {sym:<14} ERROR {str(exc)[:80]}", flush=True)
            continue
        n30, n15 = len(w30.get("windows", [])), len(w15.get("windows", []))
        pos30 = w30.get("positive_windows", 0)
        pos15 = w15.get("positive_windows", 0)
        p30 = pos30 / n30 if n30 else 0.0
        p15 = pos15 / n15 if n15 else 0.0
        ok = (
            n30 > 0 and n15 > 0
            and w30.get("n", 0) >= args.min_trades
            and w15.get("n", 0) >= args.min_trades
            and p30 >= args.min_positive and p15 >= args.min_positive
            and (w30.get("pf") or 0) >= args.min_pf and (w15.get("pf") or 0) >= args.min_pf
            and w30.get("pnl", 0) > 0 and w15.get("pnl", 0) > 0
            and hold.get("n", 0) >= 5 and hold.get("pnl", 0) > 0 and (hold.get("pf") or 0) >= 1.0
        )
        rec = {
            "symbol": sym, "quote_volume_m": round(qv / 1e6, 1), "min_notional": spec.min_notional,
            "eligible": ok, "bars": w30.get("bars"),
            "n30": w30.get("n"), "n15": w15.get("n"),
            "pf30": w30.get("pf"), "pf15": w15.get("pf"),
            "pnl30": w30.get("pnl"), "pnl15": w15.get("pnl"),
            "win30": w30.get("win_rate"), "win15": w15.get("win_rate"),
            "pos30": f"{pos30}/{n30}", "pos15": f"{pos15}/{n15}",
            "holdout_n": hold.get("n"), "holdout_pnl": hold.get("pnl"), "holdout_pf": hold.get("pf"),
        }
        results.append(rec)
        flag = "PASS" if ok else "    "
        print(
            f"{idx:2}/{len(rows)} {sym:<14} {flag} pf30={rec['pf30']} pf15={rec['pf15']} "
            f"pos30={rec['pos30']} pos15={rec['pos15']} holdPF={rec['holdout_pf']} "
            f"n={rec['n30']}/{rec['n15']} pnl={rec['pnl30']}/{rec['pnl15']}",
            flush=True,
        )

    eligible = sorted(
        [r for r in results if r["eligible"]],
        key=lambda r: ((int(r["pos30"].split("/")[0]) + int(r["pos15"].split("/")[0])), (r["pf30"] or 0) + (r["pf15"] or 0), r["pnl30"]),
        reverse=True,
    )
    print("\n=== ELIGIBLE (both walk-forwards >= 58% positive, PF >= 1.05, and holdout PF >= 1.0) ===")
    for r in eligible:
        print(f"{r['symbol']:<14} pf30={r['pf30']} pf15={r['pf15']} pos30={r['pos30']} pos15={r['pos15']} holdoutPF={r['holdout_pf']} pnl30={r['pnl30']} holdoutPnL={r['holdout_pnl']}")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"eligible": eligible, "all": results}, indent=2), encoding="utf-8")
    print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
