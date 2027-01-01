"""Shared feature extraction for the trained signal model.

Training (train_signal_model.py) and the live model gate must compute the same
42 features from the same inputs; both import from here so they can't drift.
"""

from __future__ import annotations

import bisect
import datetime
import math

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


def context_map(candles) -> dict[int, tuple[float, float, float, float]]:
    closes = [float(c.close) for c in candles]
    out = {}
    for j in range(60, len(closes)):
        c = closes[j]
        r6 = (c / closes[j - 6] - 1.0) * 100.0 if closes[j - 6] else 0.0
        r24 = (c / closes[j - 24] - 1.0) * 100.0 if closes[j - 24] else 0.0
        sma50 = sum(closes[j - 49 : j + 1]) / 50.0
        rets = [closes[k] / closes[k - 1] - 1.0 for k in range(j - 23, j + 1)]
        mean = sum(rets) / len(rets)
        vol = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5 * 100.0
        out[candles[j].open_ms] = (r6, r24, 1.0 if c > sma50 else 0.0, vol)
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


def signal_extras(candles, i: int, signal_ms: int, eth, fund_times, fund_rates) -> dict:
    def taker_ratio(c):
        return (float(c.taker_buy_volume) / float(c.volume)) if c.volume else 0.0

    win24 = candles[max(0, i - 23) : i + 1]
    ratios = [taker_ratio(c) for c in win24]
    r1 = taker_ratio(candles[i])
    r6 = sum(ratios[-6:]) / max(1, len(ratios[-6:]))
    r24 = sum(ratios) / max(1, len(ratios))
    qvs = [float(c.quote_volume) for c in win24 if float(c.quote_volume) > 0]
    qv_mean = sum(qvs) / len(qvs) if qvs else 0.0
    quote_vol_ratio = (float(candles[i].quote_volume) / qv_mean) if qv_mean else 1.0
    f_bps = 0.0
    f_3d = 0.0
    if fund_times:
        fi = bisect.bisect_right(fund_times, signal_ms) - 1
        if fi >= 0:
            f_bps = fund_rates[fi] * 10000.0
            f_3d = sum(fund_rates[max(0, fi - 8) : fi + 1]) * 10000.0
    dt = datetime.datetime.fromtimestamp(signal_ms / 1000.0, tz=datetime.timezone.utc)
    ang = 2.0 * math.pi * (dt.hour + dt.minute / 60.0) / 24.0
    return {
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
