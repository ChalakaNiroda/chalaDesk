"""Walk-forward scan of rule styles (trend / meanrev / breakout) across liquid COIN perps."""

from __future__ import annotations

import json
import time

from paperdesk.backtest import walk_forward_symbol
from paperdesk.config import load_config
from paperdesk.exchange import BinanceFutures
from scan_watchlist import top_coin_perps


def main() -> int:
    cfg = load_config()
    ex = BinanceFutures()
    syms = top_coin_perps(ex, 0, min_volume_m=3.0, min_age_days=180.0)
    styles = ["trend", "breakout", "meanrev"]
    agg = {s: {"trades": [], "windows": [], "symbols": 0} for s in styles}
    t0 = time.time()
    for idx, (sym, qv) in enumerate(syms, 1):
        try:
            spec = ex.symbol_spec(sym)
            if spec.min_notional > 6.0:
                continue
            cs = ex.klines(sym, "4h", 1500)[-1200:]
        except Exception:
            continue
        for style in styles:
            bot = {"name": "rule", "style": style, "interval": "4h", "risk_pct": 1.0, "max_leverage": 3}
            try:
                w = walk_forward_symbol(cfg, bot, sym, days=200, window_days=30, step_days=30, candles=cs, spec=spec, min_stop_atr_ratio=0.9)
            except Exception:
                continue
            if w.get("windows"):
                agg[style]["symbols"] += 1
                agg[style]["windows"].extend(w["windows"])
                for win in w["windows"]:
                    agg[style]["trades"].extend(win["trades"])
        if idx % 25 == 0:
            print(f"scanned {idx}/{len(syms)} in {time.time()-t0:.0f}s", flush=True)
    out = {}
    for style, a in agg.items():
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
        out[style] = {
            "symbols": a["symbols"], "windows": len(a["windows"]), "pos_windows": pos_windows,
            "trades": n, "win_rate": round(len(wins) / n * 100, 1) if n else 0,
            "avg_r": round(sum(rs) / len(rs), 4) if rs else 0,
            "total_r": round(sum(rs), 1), "pf": round(gw / gl, 3) if gl else None,
            "total_pnl": round(sum(t["pnl"] for t in tr), 2),
        }
        print(style, out[style], flush=True)
    json.dump(out, open("runtime/style_scan.json", "w"), indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
