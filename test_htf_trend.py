"""Higher-timeframe swing trend study: trend rule on 8h and 1d bars, 60 coins, 2 years.

Two stop variants:
- trend      : fixed 3% stop / 6% target, ATR guard 0.9x
- trend_atr  : stop 1.6xATR (0.6-12%), 2R target, ATR guard 0.9x (for 1d volatility)
Reports per-trade stats and a greedy one-open portfolio.
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
from pathlib import Path

from paperdesk.backtest import _simulate
from paperdesk.config import load_config
from paperdesk.exchange import BinanceFutures, Candle
from paperdesk.exchange import SymbolSpec
from paperdesk.util import interval_ms
from train_signal_model import fetch_klines_history

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

UTC = datetime.timezone.utc


def load_8h():
    docs = []
    for f in sorted(Path("runtime/funding_cache").glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        d["symbol"] = f.stem
        docs.append(d)
    return docs


def candles_8h(doc):
    step = interval_ms("8h")
    out = []
    for i, b in enumerate(doc["bars"]):
        out.append(Candle(open_ms=int(b[0]), close_ms=int(b[1]), open=float(b[2]), high=float(b[3]), low=float(b[4]), close=float(b[5]), volume=100.0, quote_volume=100.0 * float(b[5])))
    return out


def load_1d(ex, syms, cache_dir: Path):
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = []
    for k, sym in enumerate(syms, 1):
        path = cache_dir / f"{sym}.json"
        bars = None
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                bars = [Candle(open_ms=int(x[0]), close_ms=int(x[1]), open=float(x[2]), high=float(x[3]), low=float(x[4]), close=float(x[5]), volume=float(x[6]), quote_volume=float(x[7])) for x in raw]
            except Exception:
                bars = None
        if bars is None:
            try:
                bars = fetch_klines_history(ex, sym, "1d", 730)
            except Exception:
                continue
            path.write_text(json.dumps([[c.open_ms, c.close_ms, c.open, c.high, c.low, c.close, c.volume, c.quote_volume] for c in bars]), encoding="utf-8")
        if len(bars) >= 120:
            out.append((sym, bars))
        if k % 20 == 0:
            print(f"  daily {k}/{len(syms)}", flush=True)
    return out


def run_style(cfg, style, interval, syms_bars, start_i):
    bot = {"name": "rule", "style": style, "interval": interval, "risk_pct": 1.0, "max_leverage": 3}
    trades = []
    for sym, cs in syms_bars:
        spec = SymbolSpec(symbol=sym, min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)
        try:
            res = _simulate(cfg, bot, sym, cs, spec, start_i, len(cs), 15.0, min_stop_atr_ratio=0.9, snapshot_lookback=150)
        except Exception:
            continue
        for t in res.get("trades", []):
            risk = float(t["qty"]) * abs(float(t["entry"]) - float(t["stop"]))
            if risk <= 0:
                continue
            t2 = dict(t)
            t2["symbol"] = sym
            t2["r"] = float(t["pnl"]) / risk
            trades.append(t2)
    return trades


def summarize(trades):
    if not trades:
        return {"n": 0}
    rs = [t["r"] for t in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    by_month = {}
    for t in trades:
        m = datetime.datetime.fromtimestamp(t["closed_at"] / 1000, tz=UTC).strftime("%Y-%m")
        by_month.setdefault(m, []).append(t["r"])
    ordered = sorted(trades, key=lambda t: t["closed_at"])
    mid = len(ordered) // 2
    h1 = sum(t["r"] for t in ordered[:mid]) / max(1, mid)
    h2 = sum(t["r"] for t in ordered[mid:]) / max(1, len(ordered) - mid)
    return {
        "n": len(trades),
        "win_rate": round(len(wins) / len(rs) * 100, 1),
        "avg_r": round(sum(rs) / len(rs), 3),
        "total_r": round(sum(rs), 1),
        "pf": round(gw / gl, 3) if gl else None,
        "months_pos": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
        "first_half": round(h1, 3),
        "second_half": round(h2, 3),
        "monthly": {m: round(sum(v), 1) for m, v in sorted(by_month.items())},
    }


def one_open(trades):
    ordered = sorted(trades, key=lambda t: (t["opened_at"], t["symbol"]))
    selected = []
    free_at = 0
    for t in ordered:
        if t["opened_at"] >= free_at:
            selected.append(t)
            free_at = max(free_at, t["closed_at"])
    return selected


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="runtime/htf_trend_results.json")
    args = ap.parse_args()
    ex = BinanceFutures()
    syms = [s for s in (f.stem for f in sorted(Path("runtime/funding_cache").glob("*.json")))]
    docs = load_8h()
    syms8 = [(d["symbol"], candles_8h(d)) for d in docs]
    syms1 = load_1d(ex, syms, Path("runtime/daily_cache"))
    print(f"8h symbols: {len(syms8)} · 1d symbols: {len(syms1)}", flush=True)
    cfg = load_config()
    cfg["risk"]["max_notional_usd"] = 6.0
    cfg["risk"]["max_stop_pct"] = 12.0
    cfg["risk"]["max_atr_pct"] = 12.0
    cfg["risk"]["min_equity"] = 0.0
    cfg.setdefault("fees", {})["taker_bps"] = 5.0
    results = {}
    for label, interval, syms_bars, start_i in (("8h", "8h", syms8, 60), ("1d", "1d", syms1, 60)):
        for style in ("trend", "trend_atr"):
            t0 = time.time()
            tr = run_style(cfg, style, interval, syms_bars, start_i)
            port = one_open(tr)
            a = summarize(tr)
            q = summarize(port)
            results[f"{interval}_{style}"] = {"all": a, "one_open": q}
            print(
                f"{interval}_{style:<9} n={a['n']:<5} win={a['win_rate']:<5} avgR={a['avg_r']:+.3f} pf={a['pf']} "
                f"halves={a['first_half']:+.2f}/{a['second_half']:+.2f} months+={a['months_pos']}/{a['months']} | "
                f"oneopen n={q['n']:<4} avgR={q['avg_r']:+.3f} pf={q['pf']} months+={q['months_pos']}/{q['months']} ({time.time()-t0:.0f}s)",
                flush=True,
            )
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
