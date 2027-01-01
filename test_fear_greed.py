"""Fear & Greed contrarian study (crypto-claude-desk news-sentiment idea).

- Long top-60 coins when the daily Crypto Fear & Greed index is at/below an
  extreme-fear threshold; exit on stop, target, max hold, or when the index
  recovers to the exit threshold.
- Also tests F&G as a filter on the RSI4h bottom-hunter trades.
"""

from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import test_repo_strategies as S
from chaladesk.patterns import _atr, _ema

UTC = datetime.timezone.utc


def load_fg():
    raw = json.loads(Path("runtime/fear_greed.json").read_text(encoding="utf-8"))
    out = {}
    for x in raw:
        d = datetime.datetime.fromtimestamp(int(x["timestamp"]), tz=UTC).strftime("%Y-%m-%d")
        out[d] = int(x["value"])
    return out


def date_of(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def fg_strategy(bars, fg, entry=25, exit_level=55, stop_atr=2.0, take_r=2.0, max_hold=10, trend_ema=200, stop_pct_cap=12.0):
    closes = [b["close"] for b in bars]
    ema = _ema(closes, trend_ema) if trend_ema else None
    atrs = _atr_bars = None
    # local ATR for dict bars
    atrs = [None] * len(bars)
    n = 14
    if len(bars) > n:
        trs = []
        for j in range(1, len(bars)):
            b, p = bars[j], bars[j - 1]
            trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"])))
        a = sum(trs[:n]) / n
        atrs[n] = a
        for j in range(n + 1, len(bars)):
            a = (a * (n - 1) + trs[j - 1]) / n
            atrs[j] = a
    trades = []
    i = max(210, 0)
    while i < len(bars) - 2:
        val = fg.get(date_of(bars[i]["open_ms"]))
        ok = val is not None and val <= entry
        if ok and ema is not None and (ema[i] is None or bars[i]["close"] < ema[i]):
            ok = False
        if not ok or not atrs[i] or atrs[i] <= 0:
            i += 1
            continue
        entry_px = bars[i + 1]["open"]
        stop = entry_px - stop_atr * atrs[i]
        risk = entry_px - stop
        if risk <= 0 or risk / entry_px * 100 > stop_pct_cap or risk / entry_px * 100 < 0.4:
            i += 1
            continue
        target = entry_px + take_r * risk
        j_end = min(len(bars) - 1, i + 1 + max_hold)
        exit_px = reason = exit_ms = None
        for j in range(i + 1, j_end + 1):
            b = bars[j]
            if b["low"] <= stop:
                exit_px, reason, exit_ms = stop, "stop", b["close_ms"]
                break
            if b["high"] >= target:
                exit_px, reason, exit_ms = target, "target", b["close_ms"]
                break
            fv = fg.get(date_of(b["open_ms"]))
            if fv is not None and fv >= exit_level:
                exit_px, reason, exit_ms = b["close"], "fg_exit", b["close_ms"]
                break
        if exit_px is None:
            exit_px, reason, exit_ms = bars[j_end]["close"], "time", bars[j_end]["close_ms"]
        ret = exit_px / entry_px - 1.0
        cost = (S.FEE + S.SLIP) + (exit_px / entry_px) * (S.FEE + S.SLIP)
        r = (ret - cost) / (risk / entry_px)
        trades.append({"entry_ms": bars[i + 1]["open_ms"], "exit_ms": exit_ms, "r": r, "reason": reason, "side": "long"})
        i = j_end + 1 if exit_px is None else i + 1
    return trades


def main() -> int:
    fg = load_fg()
    daily = {p.stem: S.load_bars(p) for p in sorted(Path("runtime/daily_cache").glob("*.json"))}
    print(f"symbols {len(daily)} · fg days {len(fg)} · current {fg.get('2026-12-31')}", flush=True)
    results = {}
    for entry in (20, 25, 30):
        for exit_level in (50, 60):
            for trend in (0, 200):
                for max_hold in (5, 10):
                    name = f"fg<={entry} exit{exit_level} trend{trend} hold{max_hold}"
                    tr = []
                    for bars in daily.values():
                        tr.extend(fg_strategy(bars, fg, entry=entry, exit_level=exit_level, stop_atr=2.0, take_r=2.0, max_hold=max_hold, trend_ema=trend))
                    ev = S.eval_strategy(tr, name, min_n=40)
                    o = ev["one_open"]
                    results[name] = ev
                    print(f"{name:<34} all n={ev['all']['n']:<5} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)

    # F&G filter on RSI4h bottom-hunter trades
    print("\n=== F&G filter on RSI4h bottom hunter ===", flush=True)
    h4 = {p.stem: S.load_bars(p) for p in sorted(Path("runtime/4h_cache").glob("*.json"))}
    base = []
    for bars in h4.values():
        base.extend(S.rsi_bottom(bars, rsi_thresh=25.0, stop_atr=2.0, take_r=1.5, max_hold=24, trend_filter=False, macd_needed=True))
    for lo, hi in ((0, 100), (0, 25), (0, 40), (0, 50), (25, 75), (40, 100), (50, 100)):
        tr = [t for t in base if (v := fg.get(date_of(t["entry_ms"]))) is not None and lo <= v <= hi]
        ev = S.eval_strategy(tr, f"fg {lo}-{hi}", min_n=30)
        o = ev["one_open"]
        results[f"rsi_fg_{lo}_{hi}"] = ev
        print(f"fg {lo:>3}-{hi:<3} all n={ev['all']['n']:<4} avgR={ev['all']['avg_r']:+.3f} | oneopen n={o['n']:<4} avgR={o.get('avg_r')} pf={o.get('pf')} halves={o.get('first_half')}/{o.get('second_half')} months+={o.get('months_pos')}/{o.get('months')} robust={ev['robust']}", flush=True)
    json.dump(results, open("runtime/fear_greed_results.json", "w"), indent=2)
    print("wrote runtime/fear_greed_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
