"""Focused sensitivity for the two promising repo strategies."""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import test_repo_strategies as S


def main() -> int:
    daily = {p.stem: S.load_bars(p) for p in sorted(Path("runtime/daily_cache").glob("*.json"))}
    h4 = {p.stem: S.load_bars(p) for p in sorted(Path("runtime/4h_cache").glob("*.json"))}
    out = {"hammer": {}, "rsi": {}}

    print("=== hammer sensitivity (1d) ===", flush=True)
    for undercut in (False, True):
        for wick in (1.2, 1.5, 2.0):
            for pb in (15.0, 20.0, 25.0):
                for cl in (0.5, 0.6):
                    name = f"und={int(undercut)} w={wick} pb={pb:.0f} cl={cl}"
                    tr = []
                    for bars in daily.values():
                        tr.extend(S.exhaustion_hammer(bars, wick_mult=wick, max_pullback=pb, min_pullback=4.0, close_loc_min=cl, max_hold=10, require_undercut=undercut))
                    ev = S.eval_strategy(tr, name, min_n=50)
                    o = ev["one_open"]
                    out["hammer"][name] = ev
                    if ev["robust"]:
                        print(f"ROBUST {name:<28} n={o['n']:<4} avgR={o['avg_r']:+.3f} pf={o['pf']} halves={o['first_half']:+.2f}/{o['second_half']:+.2f} months+={o['months_pos']}/{o['months']} all_n={ev['all']['n']} all_avgR={ev['all']['avg_r']:+.3f}", flush=True)
    # top by one-open avgR with n>=50
    ranked = sorted(((k, v) for k, v in out["hammer"].items() if v["one_open"]["n"] >= 50), key=lambda kv: -kv[1]["one_open"]["avg_r"])
    print("-- top hammer (n>=50 by one-open avgR) --")
    for k, v in ranked[:8]:
        o = v["one_open"]
        print(f"{k:<28} n={o['n']:<4} avgR={o['avg_r']:+.3f} pf={o['pf']} halves={o['first_half']:+.2f}/{o['second_half']:+.2f} months+={o['months_pos']}/{o['months']} all_avgR={v['all']['avg_r']:+.3f} robust={v['robust']}")

    print("\n=== RSI sensitivity (4h) ===", flush=True)
    for th in (20.0, 22.0, 25.0, 27.0, 30.0):
        for stop in (1.5, 2.0, 2.5):
            for take in (1.5, 2.0):
                name = f"rsi<{th:.0f} stop{stop} take{take}"
                tr = []
                for bars in h4.values():
                    tr.extend(S.rsi_bottom(bars, rsi_thresh=th, stop_atr=stop, take_r=take, max_hold=24, trend_filter=False, macd_needed=True))
                ev = S.eval_strategy(tr, name, min_n=40)
                o = ev["one_open"]
                out["rsi"][name] = ev
                if ev["robust"]:
                    print(f"ROBUST {name:<24} n={o['n']:<4} avgR={o['avg_r']:+.3f} pf={o['pf']} halves={o['first_half']:+.2f}/{o['second_half']:+.2f} months+={o['months_pos']}/{o['months']} all_n={ev['all']['n']}", flush=True)
    ranked = sorted(((k, v) for k, v in out["rsi"].items() if v["one_open"]["n"] >= 40), key=lambda kv: -kv[1]["one_open"]["avg_r"])
    print("-- top RSI (n>=40 by one-open avgR) --")
    for k, v in ranked[:10]:
        o = v["one_open"]
        print(f"{k:<24} n={o['n']:<4} avgR={o['avg_r']:+.3f} pf={o['pf']} halves={o['first_half']:+.2f}/{o['second_half']:+.2f} months+={o['months_pos']}/{o['months']} all_avgR={v['all']['avg_r']:+.3f} robust={v['robust']}")

    json.dump(out, open("runtime/repo_sensitivity.json", "w"), indent=2)
    print("wrote runtime/repo_sensitivity.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
