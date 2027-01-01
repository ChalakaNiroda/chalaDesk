"""Build a trained probability model from historical 4h trend signals.

Pipeline:
  1. Scan the liquid COIN-perp universe (same filter as scan_watchlist.py).
  2. Replay the 4h trend rule; collect every executed signal (ATR-guard eligible).
  3. Label each signal: 1 if take-profit hit before stop-loss, else 0.
  4. Walk-forward train a logistic model (expanding window) on features known at
     the signal bar, then compare it with the raw rule on held-out periods.
  5. Save the final model (weights + scaler) and metrics under runtime/.

No network calls are made during training; inference is pure stdlib/numpy.
"""

from __future__ import annotations

import argparse
import bisect
import datetime
import json
import math
import time
from pathlib import Path

import numpy as np

from paperdesk.backtest import _simulate
from paperdesk.config import load_config
from paperdesk.exchange import BinanceFutures, Candle
from paperdesk.strategy import build_snapshot, rule_decision
from paperdesk.util import interval_ms, now_ms
from scan_watchlist import top_coin_perps

FEATURES = [
    "side",
    "chg24h_pct",
    "ret1_pct",
    "ret6_pct",
    "ret24_pct",
    "dist_ema9",
    "dist_ema21",
    "dist_ema50",
    "ema9_21",
    "ema21_50",
    "ema50_slope",
    "rsi14",
    "rsi_sq",
    "atr_pct",
    "range_pos",
    "vol_z",
    "stop_pct",
    "take_pct",
    "stop_atr_ratio",
    "btc_ret6",
    "btc_ret24",
    "btc_above_sma50",
    "btc_vol24",
    "side_x_ret24",
    "side_x_rsi",
    "side_x_dist_ema50",
    # v2: taker flow (from Binance kline fields), funding, ETH regime, time
    "taker_buy_ratio_1",
    "taker_buy_ratio_6",
    "taker_buy_ratio_24",
    "taker_imbalance_24",
    "quote_vol_ratio",
    "taker_trend",
    "funding_bps",
    "funding_3d_bps",
    "eth_ret6",
    "eth_ret24",
    "eth_above_sma50",
    "eth_vol24",
    "hour_sin",
    "hour_cos",
    "dow",
    "is_weekend",
]


def btc_context_map(btc_candles) -> dict[int, tuple[float, float, float, float]]:
    closes = [float(c.close) for c in btc_candles]
    out = {}
    for j in range(60, len(closes)):
        c = closes[j]
        r6 = (c / closes[j - 6] - 1.0) * 100.0 if closes[j - 6] else 0.0
        r24 = (c / closes[j - 24] - 1.0) * 100.0 if closes[j - 24] else 0.0
        sma50 = sum(closes[j - 49 : j + 1]) / 50.0
        rets = [closes[k] / closes[k - 1] - 1.0 for k in range(j - 23, j + 1)]
        mean = sum(rets) / len(rets)
        vol = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5 * 100.0
        out[btc_candles[j].open_ms] = (r6, r24, 1.0 if c > sma50 else 0.0, vol)
    return out


def make_features(snap: dict, side: str, stop_pct: float, take_pct: float, btc, extra: dict) -> list[float]:
    price = float(snap.get("price") or 0.0)
    ema9 = float(snap.get("ema9") or price)
    ema21 = float(snap.get("ema21") or price)
    ema50 = float(snap.get("ema50") or price)
    rsi = float(snap.get("rsi14") or 50.0)
    atr = float(snap.get("atr_pct") or 0.0)
    s = 1.0 if side == "long" else -1.0
    dist9 = price / ema9 - 1.0 if ema9 else 0.0
    dist21 = price / ema21 - 1.0 if ema21 else 0.0
    dist50 = price / ema50 - 1.0 if ema50 else 0.0
    e9_21 = ema9 / ema21 - 1.0 if ema21 else 0.0
    e21_50 = ema21 / ema50 - 1.0 if ema50 else 0.0
    ret24 = float(snap.get("ret24_pct") or 0.0)
    btc_r6, btc_r24, btc_above, btc_vol = btc
    return [
        s,
        float(snap.get("chg24h_pct") or 0.0),
        float(snap.get("ret1_pct") or 0.0),
        float(snap.get("ret6_pct") or 0.0),
        ret24,
        dist9 * 100.0,
        dist21 * 100.0,
        dist50 * 100.0,
        e9_21 * 100.0,
        e21_50 * 100.0,
        float(snap.get("ema50_slope") or 0.0),
        rsi,
        ((rsi - 50.0) / 25.0) ** 2,
        atr,
        float(snap.get("range_pos") or 0.5),
        float(snap.get("vol_z") or 0.0),
        stop_pct,
        take_pct,
        stop_pct / atr if atr else 0.0,
        btc_r6,
        btc_r24,
        btc_above,
        btc_vol,
        s * ret24,
        s * rsi,
        s * dist50 * 100.0,
        extra["taker_buy_ratio_1"],
        extra["taker_buy_ratio_6"],
        extra["taker_buy_ratio_24"],
        extra["taker_imbalance_24"],
        extra["quote_vol_ratio"],
        extra["taker_trend"],
        extra["funding_bps"],
        extra["funding_3d_bps"],
        extra["eth_ret6"],
        extra["eth_ret24"],
        extra["eth_above_sma50"],
        extra["eth_vol24"],
        extra["hour_sin"],
        extra["hour_cos"],
        extra["dow"],
        extra["is_weekend"],
    ]


def fetch_klines_history(ex: BinanceFutures, symbol: str, interval: str, days: float, end_ms: int | None = None) -> list[Candle]:
    """Paginate /fapi/v1/klines back `days` days (limit 1500 per call)."""
    end = int(end_ms or now_ms())
    start = end - int(days * 86_400_000)
    step = interval_ms(interval)
    out: list[Candle] = []
    cursor = start
    while cursor < end:
        rows = ex._get(
            "/fapi/v1/klines",
            {"symbol": symbol.upper(), "interval": interval, "startTime": cursor, "endTime": end, "limit": 1500},
        )
        if not rows:
            break
        for r in rows:
            c = Candle(
                open_ms=int(r[0]), close_ms=int(r[6]), open=float(r[1]), high=float(r[2]), low=float(r[3]),
                close=float(r[4]), volume=float(r[5]), quote_volume=float(r[7]), trades=int(r[8]),
                taker_buy_volume=float(r[9]), taker_buy_quote_volume=float(r[10]),
            )
            if c.close_ms <= end:
                out.append(c)
        nxt = int(rows[-1][0]) + step
        if nxt <= cursor:
            break
        cursor = nxt
        if len(rows) < 1500:
            break
    seen: set[int] = set()
    uniq = []
    for c in sorted(out, key=lambda x: x.open_ms):
        if c.open_ms in seen:
            continue
        seen.add(c.open_ms)
        uniq.append(c)
    return uniq


def fetch_funding_history(ex: BinanceFutures, symbol: str, start_ms: int, end_ms: int | None = None) -> tuple[list[int], list[float]]:
    """Paginate funding-rate history for the same window as the candles."""
    end = int(end_ms or now_ms())
    pairs: list[tuple[int, float]] = []
    cursor = int(start_ms)
    while cursor < end:
        rows = ex._get(
            "/fapi/v1/fundingRate",
            {"symbol": symbol.upper(), "startTime": cursor, "endTime": end, "limit": 1000},
        )
        if not rows:
            break
        for x in rows:
            pairs.append((int(x["fundingTime"]), float(x["fundingRate"])))
        nxt = pairs[-1][0] + 1
        if nxt <= cursor:
            break
        cursor = nxt
        if len(rows) < 1000:
            break
    pairs.sort()
    return [p[0] for p in pairs], [p[1] for p in pairs]


def build_dataset(cfg: dict, min_volume_m: float, min_age_days: float, limit_symbols: int, days: float = 730.0) -> tuple[np.ndarray, np.ndarray, np.ndarray, list[str], list[int], list[str]]:
    ex = BinanceFutures()
    t0 = time.time()
    bot = {"name": "rule_trend", "style": "trend", "interval": "4h", "risk_pct": 1.0, "max_leverage": 3}
    cfg = json.loads(json.dumps(cfg))
    cfg.setdefault("risk", {})["max_notional_usd"] = 6.0
    syms = top_coin_perps(ex, limit_symbols, min_volume_m=min_volume_m, min_age_days=min_age_days)
    btc_candles = fetch_klines_history(ex, "BTCUSDT", "4h", days)
    btc_map = btc_context_map(btc_candles)
    eth_map = btc_context_map(fetch_klines_history(ex, "ETHUSDT", "4h", days))
    print(f"universe: {len(syms)} symbols · history: {days:.0f}d · BTC bars: {len(btc_candles)}", flush=True)
    rows, ys, rs, names, times, sides = [], [], [], [], [], []
    skipped_atr = 0
    for k, (sym, qv) in enumerate(syms, 1):
        try:
            spec = ex.symbol_spec(sym)
            if spec.min_notional > 6.0:
                continue
            cs = fetch_klines_history(ex, sym, "4h", days)
            res = _simulate(cfg, bot, sym, cs, spec, 60, len(cs), 15.0, snapshot_lookback=150)
            try:
                fund_times, fund_rates = fetch_funding_history(ex, sym, int(cs[0].open_ms), int(cs[-1].close_ms))
            except Exception:
                fund_times, fund_rates = [], []
            if k % 20 == 0:
                print(f"  {k}/{len(syms)} {sym} bars={len(cs)} signals={len(rows)} ({time.time()-t0:.0f}s)", flush=True)
        except Exception as exc:
            print(f"  {k}/{len(syms)} {sym} error {str(exc)[:60]}", flush=True)
            continue
        by_open = {c.open_ms: idx for idx, c in enumerate(cs)}
        for tr in res.get("trades", []):
            reason = tr.get("reason")
            if reason not in ("take", "stop"):
                continue
            j = by_open.get(int(tr["opened_at"]))
            if j is None or j < 61:
                continue
            i = j - 1
            snap = build_snapshot(cs[max(0, i - 149) : i + 1], symbol=sym, interval="4h", style="trend", book={"spread_bps": 2.0})
            dec = rule_decision(snap, "trend")
            if dec.action != tr["side"]:
                continue
            if dec.stop_pct < 0.9 * float(snap.get("atr_pct") or 0.0):
                skipped_atr += 1
                continue
            sig_ms = int(cs[i].open_ms)
            btc = btc_map.get(sig_ms)
            if btc is None:
                btc = (0.0, 0.0, 0.0, 0.0)
            eth = eth_map.get(sig_ms)
            if eth is None:
                eth = (0.0, 0.0, 0.0, 0.0)

            def tr_ratio(c):
                return (float(c.taker_buy_volume) / float(c.volume)) if c.volume else 0.0

            win24 = cs[max(0, i - 23) : i + 1]
            ratios = [tr_ratio(c) for c in win24]
            r1 = tr_ratio(cs[i])
            r6 = sum(ratios[-6:]) / max(1, len(ratios[-6:]))
            r24 = sum(ratios) / max(1, len(ratios))
            qvs = [float(c.quote_volume) for c in win24 if float(c.quote_volume) > 0]
            qv_mean = sum(qvs) / len(qvs) if qvs else 0.0
            quote_vol_ratio = (float(cs[i].quote_volume) / qv_mean) if qv_mean else 1.0
            f_bps = 0.0
            f_3d = 0.0
            if fund_times:
                fi = bisect.bisect_right(fund_times, sig_ms) - 1
                if fi >= 0:
                    f_bps = fund_rates[fi] * 10000.0
                    f_3d = sum(fund_rates[max(0, fi - 8) : fi + 1]) * 10000.0
            dt = datetime.datetime.fromtimestamp(sig_ms / 1000.0, tz=datetime.timezone.utc)
            ang = 2.0 * math.pi * (dt.hour + dt.minute / 60.0) / 24.0
            extra = {
                "taker_buy_ratio_1": r1,
                "taker_buy_ratio_6": r6,
                "taker_buy_ratio_24": r24,
                "taker_imbalance_24": 2.0 * r24 - 1.0,
                "quote_vol_ratio": quote_vol_ratio,
                "taker_trend": r6 - r24,
                "funding_bps": f_bps,
                "funding_3d_bps": f_3d,
                "eth_ret6": eth[0],
                "eth_ret24": eth[1],
                "eth_above_sma50": eth[2],
                "eth_vol24": eth[3],
                "hour_sin": math.sin(ang),
                "hour_cos": math.cos(ang),
                "dow": float(dt.weekday()),
                "is_weekend": 1.0 if dt.weekday() >= 5 else 0.0,
            }
            rows.append(make_features(snap, tr["side"], dec.stop_pct, dec.take_pct, btc, extra))
            ys.append(1.0 if reason == "take" else 0.0)
            risk = float(tr["qty"]) * float(tr["entry"]) * dec.stop_pct / 100.0
            rs.append(float(tr["pnl"]) / max(risk, 1e-9))
            names.append(sym)
            times.append(sig_ms)
            sides.append(tr["side"])
        if k % 25 == 0:
            print(f"  scanned {k}/{len(syms)} symbols, samples={len(rows)}", flush=True)
    print(f"dataset: {len(rows)} signals, {len({s for s in names})} symbols, skipped by ATR guard={skipped_atr}", flush=True)
    X = np.asarray(rows, dtype=np.float64)
    y = np.asarray(ys, dtype=np.float64)
    r = np.asarray(rs, dtype=np.float64)
    order = np.argsort(np.asarray(times, dtype=np.int64))
    X, y, r = X[order], y[order], r[order]
    times = [times[i] for i in order]
    names = [names[i] for i in order]
    sides = [sides[i] for i in order]
    return X, y, r, names, times, sides


def fit_logistic(X: np.ndarray, y: np.ndarray, l2: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-9] = 1.0
    Z = (X - mean) / std
    Z = np.nan_to_num(Z, nan=0.0, posinf=0.0, neginf=0.0)
    n, d = Z.shape
    Xb = np.column_stack([np.ones(n), Z])
    w = np.zeros(d + 1)
    reg = np.ones(d + 1) * l2
    reg[0] = 0.0
    for _ in range(30):
        z = Xb @ w
        p = 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))
        W = np.maximum(p * (1.0 - p), 1e-8)
        grad = Xb.T @ (p - y) + reg * w
        H = Xb.T @ (Xb * W[:, None]) + np.diag(reg + 1e-6)
        try:
            step = np.linalg.solve(H, grad)
        except np.linalg.LinAlgError:
            break
        w -= step
        if float(np.linalg.norm(step)) < 1e-8:
            break
    return mean, std, w


def predict(X: np.ndarray, mean: np.ndarray, std: np.ndarray, w: np.ndarray) -> np.ndarray:
    Z = np.nan_to_num((X - mean) / std, nan=0.0, posinf=0.0, neginf=0.0)
    z = w[0] + Z @ w[1:]
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def auc_score(y: np.ndarray, p: np.ndarray) -> float:
    pos = p[y > 0.5]
    neg = p[y <= 0.5]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    # rank-based AUC
    order = np.argsort(p)
    ranks = np.empty_like(order, dtype=float)
    ranks[order] = np.arange(1, len(p) + 1)
    # average ranks for ties
    for val in np.unique(p):
        idx = np.where(p == val)[0]
        if len(idx) > 1:
            ranks[idx] = ranks[idx].mean()
    rank_sum = ranks[y > 0.5].sum()
    return float((rank_sum - len(pos) * (len(pos) + 1) / 2.0) / (len(pos) * len(neg)))


def metrics(y: np.ndarray, p: np.ndarray, r: np.ndarray, threshold: float) -> dict:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    brier = float(np.mean((p - y) ** 2))
    logloss = float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))
    sel = p >= threshold
    return {
        "n": int(len(y)),
        "win_rate": round(float(y.mean()), 3) if len(y) else None,
        "avg_r": round(float(r.mean()), 3) if len(r) else None,
        "total_r": round(float(r.sum()), 3) if len(r) else None,
        "brier": round(brier, 4),
        "logloss": round(logloss, 4),
        "auc": round(auc_score(y, p), 3),
        "coverage": round(float(sel.mean()), 3) if len(y) else None,
        "gated_n": int(sel.sum()),
        "gated_win_rate": round(float(y[sel].mean()), 3) if sel.any() else None,
        "gated_avg_r": round(float(r[sel].mean()), 3) if sel.any() else None,
        "gated_total_r": round(float(r[sel].sum()), 3) if sel.any() else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-volume-m", type=float, default=3.0)
    ap.add_argument("--min-age-days", type=float, default=180.0)
    ap.add_argument("--limit-symbols", type=int, default=0)
    ap.add_argument("--l2", type=float, default=1.0)
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--days", type=float, default=730.0, help="history depth in days (paginated)")
    ap.add_argument("--out", default="runtime/signal_model_v2")
    args = ap.parse_args()
    cfg = load_config()
    t0 = time.time()
    X, y, r, names, times, sides = build_dataset(cfg, args.min_volume_m, args.min_age_days, args.limit_symbols, days=args.days)
    print(f"dataset built in {time.time()-t0:.0f}s shape={X.shape} win_rate={y.mean():.3f}", flush=True)
    print(f"time range: {datetime.datetime.fromtimestamp(min(times)/1000, tz=datetime.timezone.utc)} -> {datetime.datetime.fromtimestamp(max(times)/1000, tz=datetime.timezone.utc)}", flush=True)
    if len(y) < 200:
        print("not enough samples")
        return 1
    n = len(y)
    bounds = np.linspace(0, n, args.folds + 1).astype(int)
    all_p, all_y, all_r = [], [], []
    fold_rows = []
    for k in range(1, args.folds):
        tr = slice(0, bounds[k])
        te = slice(bounds[k], bounds[k + 1])
        mean, std, w = fit_logistic(X[tr], y[tr], l2=args.l2)
        p = predict(X[te], mean, std, w)
        m = metrics(y[te], p, r[te], 0.40)
        m["fold"] = k
        m["test_from"] = int(times[bounds[k]])
        m["test_to"] = int(times[bounds[k + 1] - 1])
        fold_rows.append(m)
        all_p.extend(p.tolist())
        all_y.extend(y[te].tolist())
        all_r.extend(r[te].tolist())
        print(f"fold {k}: n={m['n']} win={m['win_rate']} avgR={m['avg_r']} auc={m['auc']} brier={m['brier']} gate40 n={m['gated_n']} win={m['gated_win_rate']} avgR={m['gated_avg_r']}", flush=True)
    all_p = np.asarray(all_p); all_y = np.asarray(all_y); all_r = np.asarray(all_r)
    print("\n=== pooled out-of-sample ===")
    for th in (0.35, 0.40, 0.45, 0.50, 0.55, 0.60):
        m = metrics(all_y, all_p, all_r, th)
        print(f"threshold {th:.2f}: coverage={m['coverage']} win={m['gated_win_rate']} avgR={m['gated_avg_r']} totalR={m['gated_total_r']} n={m['gated_n']}")
    pooled = metrics(all_y, all_p, all_r, 0.40)
    pooled["folds"] = fold_rows
    print("baseline all:", {k: pooled[k] for k in ("n", "win_rate", "avg_r", "total_r", "brier", "logloss", "auc")})

    # final model on everything, saved for possible live use
    mean, std, w = fit_logistic(X, y, l2=args.l2)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    model = {
        "features": FEATURES,
        "mean": mean.tolist(),
        "std": std.tolist(),
        "weights": w.tolist(),
        "threshold": 0.40,
        "trained_samples": int(n),
        "trained_symbols": len(set(names)),
        "label": "take-profit before stop-loss (ATR-guard eligible rule signals)",
        "time_range": [int(min(times)), int(max(times))],
        # Auto-activation criteria used by the live model gate.
        "accuracy": pooled.get("gated_win_rate"),
        "accuracy_samples": pooled.get("gated_n"),
        "eligible": bool((pooled.get("gated_n") or 0) >= 300 and (pooled.get("gated_win_rate") or 0) > 0.5),
    }
    Path(str(out) + ".json").write_text(json.dumps(model, indent=2), encoding="utf-8")
    Path(str(out) + "_metrics.json").write_text(json.dumps(pooled, indent=2), encoding="utf-8")
    np.savez_compressed(str(out) + "_dataset.npz", X=X, y=y, r=r, times=np.asarray(times, dtype=np.int64), names=np.asarray(names), sides=np.asarray(sides))
    print(f"\nwrote {out}.json, {out}_metrics.json, {out}_dataset.npz")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
