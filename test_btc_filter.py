"""BTC regime overlay study.

BTC 1d regime (computed from the cached BTCUSDT daily bars):
- above_ema50: BTC close > EMA50
- ret20: 20-day return
- vol20: 20-day realized volatility (annualized)

Tested as an overlay on 1d/8h swing trend and 8h squeeze trades:
- baseline
- align: long only when BTC > EMA50, short only when BTC < EMA50
- align_ret: long only when BTC > EMA50 and ret20 > 0, short only when below and ret20 < 0
- vol_block: skip when BTC vol20 is in the top 20% of its trailing year
"""

from __future__ import annotations

import bisect
import datetime
import json
import math
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import test_htf_trend as ht
import test_squeeze as sq
from paperdesk.exchange import BinanceFutures

UTC = datetime.timezone.utc


def load_btc_1d():
    path = Path("runtime/daily_cache/BTCUSDT.json")
    if not path.exists():
        ex = BinanceFutures()
        ht.load_1d(ex, ["BTCUSDT"], Path("runtime/daily_cache"))
    raw = json.loads(path.read_text(encoding="utf-8"))
    closes = [float(x[5]) for x in raw]
    close_ms = [int(x[1]) for x in raw]
    ema50 = []
    k = 2.0 / 51.0
    e = closes[0]
    for c in closes:
        e = c * k + e * (1 - k)
        ema50.append(e)
    rows = []
    for i in range(60, len(raw)):
        ret20 = closes[i] / closes[i - 20] - 1.0 if closes[i - 20] else 0.0
        rets = [closes[j] / closes[j - 1] - 1.0 for j in range(i - 19, i + 1)]
        mean = sum(rets) / len(rets)
        vol = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5 * math.sqrt(365) * 100.0
        rows.append({"ms": close_ms[i], "close": closes[i], "ema50": ema50[i], "above": closes[i] > ema50[i], "ret20": ret20, "vol20": vol})
    return rows


def regime_at(rows, ms):
    keys = [r["ms"] for r in rows]
    i = bisect.bisect_right(keys, ms) - 1
    return rows[i] if i >= 0 else None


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
        "pf": round(gw / gl, 3) if gl else None,
        "first_half": round(h1, 3),
        "second_half": round(h2, 3),
        "months_pos": sum(1 for v in by_month.values() if sum(v) > 0),
        "months": len(by_month),
    }


def one_open(trades):
    ordered = sorted(trades, key=lambda t: (t["opened_at"], t["symbol"]))
    sel = []
    free = 0
    for t in ordered:
        if t["opened_at"] >= free:
            sel.append(t)
            free = max(free, t["closed_at"])
    return sel


def apply_filter(trades, rows, mode, vol_cut):
    out = []
    for t in trades:
        reg = regime_at(rows, t["opened_at"])
        if reg is None:
            continue
        side = t.get("side") or ("long" if t.get("qty", 0) > 0 else "short")
        if mode == "align":
            if side == "long" and not reg["above"]:
                continue
            if side == "short" and reg["above"]:
                continue
        elif mode == "align_ret":
            if side == "long" and not (reg["above"] and reg["ret20"] > 0):
                continue
            if side == "short" and not (reg["above"] is False and reg["ret20"] < 0):
                continue
        elif mode == "vol_block":
            if reg["vol20"] > vol_cut:
                continue
        elif mode == "align_vol":
            if reg["vol20"] > vol_cut:
                continue
            if side == "long" and not reg["above"]:
                continue
            if side == "short" and reg["above"]:
                continue
        out.append(t)
    return out


def main() -> int:
    rows = load_btc_1d()
    vols = sorted(r["vol20"] for r in rows)
    vol_cut = vols[int(len(vols) * 0.8)] if vols else 0.0
    ex = BinanceFutures()
    docs = ht.load_8h()
    syms8 = [(d["symbol"], ht.candles_8h(d)) for d in docs]
    syms1 = ht.load_1d(ex, [s for s, _ in syms8], Path("runtime/daily_cache"))
    cfg = ht.load_config()
    cfg["risk"]["max_notional_usd"] = 6.0
    cfg["risk"]["max_stop_pct"] = 12.0
    cfg["risk"]["max_atr_pct"] = 12.0
    cfg["risk"]["min_equity"] = 0.0
    cfg.setdefault("fees", {})["taker_bps"] = 5.0
    families = {}
    families["8h_trend_atr"] = ht.run_style(cfg, "trend_atr", "8h", syms8, 60)
    families["1d_trend_atr"] = ht.run_style(cfg, "trend_atr", "1d", syms1, 60)
    # squeeze chosen config
    prepped = [(d, sq.prep(d)) for d in sq.load_docs(Path("runtime/funding_cache"))]
    sq_trades = []
    for d, p in prepped:
        sq_trades.extend(sq.simulate(d, p, 0.25, 0.35, 2.0, 36, both=True))
    for t in sq_trades:
        t["opened_at"] = t["entry_ms"]
        t["closed_at"] = t["exit_ms"]
        t.setdefault("side", t.get("side"))
    families["squeeze8h"] = sq_trades
    print(f"BTC vol cut (top 20%): {vol_cut:.1f}% annualized", flush=True)
    results = {}
    for name, trades in families.items():
        # ensure side present
        for t in trades:
            t.setdefault("side", "long")
        print(f"\n=== {name} (baseline n={len(trades)}) ===", flush=True)
        results[name] = {}
        for mode in ("baseline", "align", "align_ret", "vol_block", "align_vol"):
            filtered = trades if mode == "baseline" else apply_filter(trades, rows, mode, vol_cut)
            port = one_open(filtered)
            a = summarize(filtered)
            q = summarize(port)
            results[name][mode] = {"all": a, "one_open": q}
            print(f"{mode:<10} all n={a['n']:<5} win={a['win_rate']:<5} avgR={a['avg_r']:+.3f} pf={a['pf']} halves={a['first_half']:+.2f}/{a['second_half']:+.2f} months+={a['months_pos']}/{a['months']} | oneopen n={q['n']:<4} avgR={q['avg_r']:+.3f} pf={q['pf']} months+={q['months_pos']}/{q['months']}", flush=True)
    json.dump(results, open("runtime/btc_filter_results.json", "w"), indent=2)
    print("\nwrote runtime/btc_filter_results.json", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
