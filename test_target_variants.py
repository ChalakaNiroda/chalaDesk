"""Target-variant study: same signals/features, different labels.

For the top-60 4h trend signals over 2 years, compare:
- TP-before-SL labels at 1R, 1.5R, 1.8R, 2R
- forward direction: next 24h (6 bars) and next 4d (24 bars) return > 0

Features are the same 42 v2 features (with take_pct reflecting each target).
Walk-forward logistic models; report base rate, AUC, best gated accuracy, avg R.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

from chaladesk.exchange import BinanceFutures
from chaladesk.signal_features import context_map, make_features, signal_extras
from chaladesk.strategy import build_snapshot, rule_decision
from scan_watchlist import top_coin_perps
from train_signal_model import fetch_funding_history, fetch_klines_history, fit_logistic, predict, auc_score

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def build(ex, syms, days, cache_dir):
    cache_dir.mkdir(parents=True, exist_ok=True)
    btc = fetch_klines_history(ex, "BTCUSDT", "4h", days)
    eth = fetch_klines_history(ex, "ETHUSDT", "4h", days)
    btc_map, eth_map = context_map(btc), context_map(eth)
    rows = {r: [] for r in ("1.0", "1.5", "1.8", "2.0", "dir24", "dir96")}
    ys = {r: [] for r in rows}
    rs = {r: [] for r in rows}
    times = {r: [] for r in rows}
    names = {r: [] for r in rows}
    for k, (sym, _qv) in enumerate(syms, 1):
        path = cache_dir / f"{sym}.json"
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            from chaladesk.exchange import Candle
            cs = [Candle(open_ms=int(x[0]), close_ms=int(x[1]), open=float(x[2]), high=float(x[3]), low=float(x[4]), close=float(x[5]), volume=float(x[6]), quote_volume=float(x[7]), trades=int(x[8]), taker_buy_volume=float(x[9]), taker_buy_quote_volume=float(x[10])) for x in raw]
        else:
            cs = fetch_klines_history(ex, sym, "4h", days)
            path.write_text(json.dumps([[c.open_ms, c.close_ms, c.open, c.high, c.low, c.close, c.volume, c.quote_volume, c.trades, c.taker_buy_volume, c.taker_buy_quote_volume] for c in cs]), encoding="utf-8")
        if len(cs) < 200:
            continue
        try:
            ft, fr = fetch_funding_history(ex, sym, int(cs[0].open_ms), int(cs[-1].close_ms))
        except Exception:
            ft, fr = [], []
        for i in range(150, len(cs) - 32):
            snap = build_snapshot(cs[max(0, i - 149): i + 1], symbol=sym, interval="4h", style="trend", book={"spread_bps": 2.0})
            dec = rule_decision(snap, "trend")
            if dec.action == "flat":
                continue
            atr = float(snap.get("atr_pct") or 0.0)
            if atr <= 0 or dec.stop_pct < 0.9 * atr:
                continue
            j = i + 1
            entry = float(cs[j].open)
            stop_pct = float(dec.stop_pct)
            if dec.action == "long":
                stop = entry * (1 - stop_pct / 100.0)
            else:
                stop = entry * (1 + stop_pct / 100.0)
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            btc_v = btc_map.get(int(cs[i].open_ms)) or (0.0, 0.0, 0.0, 0.0)
            eth_v = eth_map.get(int(cs[i].open_ms)) or (0.0, 0.0, 0.0, 0.0)
            extra = signal_extras(cs, i, int(cs[i].open_ms), eth_v, ft, fr)
            for R in (1.0, 1.5, 1.8, 2.0):
                take_pct = stop_pct * R
                target = entry * (1 + take_pct / 100.0) if dec.action == "long" else entry * (1 - take_pct / 100.0)
                y = None
                rr = 0.0
                for b in cs[j + 1:]:
                    if dec.action == "long":
                        hs, ht = b.low <= stop, b.high >= target
                    else:
                        hs, ht = b.high >= stop, b.low <= target
                    if hs:
                        y = 0.0
                        rr = -1.0
                        break
                    if ht:
                        y = 1.0
                        rr = R
                        break
                if y is not None:
                    f = make_features(snap, dec.action, stop_pct, take_pct, btc_v, extra)
                    key = f"{R:.1f}"
                    rows[key].append(f)
                    ys[key].append(y)
                    rs[key].append(rr)
                    times[key].append(int(cs[i].open_ms))
                    names[key].append(sym)
            # forward direction labels
            for key, horizon in (("dir24", 6), ("dir96", 24)):
                if j + horizon - 1 < len(cs):
                    fut = float(cs[j + horizon - 1].close)
                    y = 1.0 if fut > entry else 0.0
                    take_pct = stop_pct * 1.8
                    f = make_features(snap, dec.action, stop_pct, take_pct, btc_v, extra)
                    rows[key].append(f)
                    ys[key].append(y)
                    rs[key].append(0.0)
                    times[key].append(int(cs[i].open_ms))
                    names[key].append(sym)
        if k % 10 == 0:
            print(f"  {k}/{len(syms)} {sym}", flush=True)
    return rows, ys, rs, times, names


def evaluate(X, y, r, times, label):
    X = np.asarray(X); y = np.asarray(y); r = np.asarray(r); t = np.asarray(times)
    order = np.argsort(t, kind="stable")
    X, y, r, t = X[order], y[order], r[order], t[order]
    n = len(y)
    bounds = np.linspace(0, n, 6).astype(int)
    ps, ys, rs = [], [], []
    for k in range(1, 5):
        tr, te = slice(0, bounds[k]), slice(bounds[k], bounds[k + 1])
        mean, std, w = fit_logistic(X[tr], y[tr], l2=1.0)
        p = predict(X[te], mean, std, w)
        ps.extend(p); ys.extend(y[te]); rs.extend(r[te])
    p = np.asarray(ps); yy = np.asarray(ys); rr = np.asarray(rs)
    base = float(yy.mean())
    out = {"label": label, "n": int(len(yy)), "base_rate": round(base, 3), "auc": round(auc_score(yy, p), 3)}
    for th in (0.4, 0.5, 0.55, 0.6, 0.65):
        sel = p >= th
        if sel.sum():
            out[f"p{th:.2f}"] = {"n": int(sel.sum()), "acc": round(float(yy[sel].mean()), 3), "avg_r": round(float(rr[sel].mean()), 3)}
    best = max(((float(yy[p >= th].mean()), th, int((p >= th).sum())) for th in np.arange(0.3, 0.8, 0.05) if (p >= th).sum() >= 20), default=(0, 0, 0))
    out["best_accuracy"] = {"acc": round(best[0], 3), "threshold": round(float(best[1]), 2), "n": best[2]}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit-symbols", type=int, default=60)
    ap.add_argument("--days", type=float, default=730.0)
    ap.add_argument("--out", default="runtime/target_variants.json")
    args = ap.parse_args()
    ex = BinanceFutures()
    syms = top_coin_perps(ex, args.limit_symbols, min_volume_m=10.0, min_age_days=180.0)
    print(f"symbols {len(syms)}", flush=True)
    t0 = time.time()
    rows, ys, rs, times, names = build(ex, syms, args.days, Path("runtime/4h_cache"))
    print(f"built in {time.time()-t0:.0f}s", flush=True)
    results = []
    for key in ("1.0", "1.5", "1.8", "2.0", "dir24", "dir96"):
        X = rows[key]
        if len(X) < 300:
            print(key, "too few", len(X), flush=True)
            continue
        label = f"target {key}R" if not key.startswith("dir") else ("direction next 24h" if key == "dir24" else "direction next 4d")
        res = evaluate(X, ys[key], rs[key], times[key], label)
        results.append(res)
        print(f"{label:<24} n={res['n']:<6} base={res['base_rate']} auc={res['auc']} best={res['best_accuracy']} gate0.5={res.get('p0.50')}", flush=True)
    json.dump(results, open(args.out, "w"), indent=2)
    print(f"wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
