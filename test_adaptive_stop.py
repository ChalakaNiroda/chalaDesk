"""Walk-forward comparison: fixed 3% stop (current) vs ATR-adaptive stop.

Run on the liquid COIN-perp universe with rolling 30-day windows. This is a
research script only; it never touches the live broker.
"""

from __future__ import annotations

import json
import time

from paperdesk.backtest import walk_forward_symbol
from paperdesk.config import load_config
from paperdesk.exchange import BinanceFutures
from scan_watchlist import top_coin_perps


def main() -> int:
    cfg = load_config()
    cfg["risk"]["max_notional_usd"] = 6.0
    cfg["risk"]["max_stop_pct"] = 10.0
    cfg["risk"]["max_atr_pct"] = 10.0
    cfg["risk"]["min_equity"] = 0.0
    ex = BinanceFutures()
    syms = top_coin_perps(ex, 0, min_volume_m=3.0, min_age_days=180.0)
    variants = {
        "baseline": {"name": "rule_trend", "style": "trend", "interval": "4h", "risk_pct": 1.0, "max_leverage": 3},
        "adaptive": {"name": "rule_trend", "style": "trend_atr", "interval": "4h", "risk_pct": 1.0, "max_leverage": 3},
    }
    agg = {k: {"trades": [], "windows": [], "symbols": 0} for k in variants}
    t0 = time.time()
    for idx, (sym, qv) in enumerate(syms, 1):
        try:
            spec = ex.symbol_spec(sym)
            if spec.min_notional > 6.0:
                continue
            cs = ex.klines(sym, "4h", 1500)
            cs_sel = cs[-1200:]
        except Exception:
            continue
        for name, bot in variants.items():
            try:
                w = walk_forward_symbol(
                    cfg, bot, sym, days=200, window_days=30, step_days=30,
                    candles=cs_sel, spec=spec, min_stop_atr_ratio=0.9,
                )
            except Exception:
                continue
            if w.get("windows"):
                agg[name]["symbols"] += 1
                agg[name]["windows"].extend(w["windows"])
                for win in w["windows"]:
                    agg[name]["trades"].extend(win["trades"])
        if idx % 25 == 0:
            print(f"scanned {idx}/{len(syms)} in {time.time()-t0:.0f}s", flush=True)

    for name, a in agg.items():
        tr = a["trades"]
        n = len(tr)
        wins = [t for t in tr if t["pnl"] > 0]
        gw = sum(t["pnl"] for t in wins)
        gl = abs(sum(t["pnl"] for t in tr if t["pnl"] <= 0))
        rs = []
        for t in tr:
            risk = float(t["qty"]) * abs(float(t["entry"]) - float(t["stop"]))
            if risk > 0:
                rs.append(float(t["pnl"]) / risk)
        pos_windows = sum(1 for w in a["windows"] if w["pnl"] > 0)
        print(
            f"{name:<9} symbols={a['symbols']} windows={len(a['windows'])} pos_windows={pos_windows} "
            f"trades={n} win={len(wins)/n*100 if n else 0:.1f}% avgR={sum(rs)/len(rs) if rs else 0:.3f} "
            f"totalR={sum(rs):.1f} pf={gw/gl if gl else None} totalPnL={sum(t['pnl'] for t in tr):+.2f}"
        )
    out = {"variants": {k: {"trades": len(v["trades"]), "windows": len(v["windows"]), "symbols": v["symbols"]} for k, v in agg.items()}}
    json.dump(out, open("runtime/adaptive_stop_scan.json", "w"), indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
