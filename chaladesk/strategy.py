"""Strategy layer: market snapshots, LLM prompt, decision parsing and vetoes.

The contract is deliberately narrow. The LLM returns a direction plus a stop and
target *percentage*. It never returns a quantity, a leverage or an order type --
those are computed by risk.py from the account equity alone.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .indicators import atr_pct, ema, ema_series, range_position, roc, rsi, slope, zscore
from .exchange import Candle
from .util import interval_ms

VALID_ACTIONS = {"long", "short", "flat"}

_ACTION_ALIASES = {
    "long": "long",
    "buy": "long",
    "bull": "long",
    "short": "short",
    "sell": "short",
    "bear": "short",
    "flat": "flat",
    "none": "flat",
    "hold": "flat",
    "wait": "flat",
    "no_trade": "flat",
    "neutral": "flat",
}

SYSTEM_PROMPT = (
    "You are a disciplined crypto-futures risk analyst on a small paper account. "
    "You get one compact market snapshot for a Binance USD-M perpetual. "
    "Choose long, short or flat. Flat is the correct answer whenever the edge is unclear; "
    "you are judged on capital preservation, not on being in a trade. "
    "Never invent prices. Reply with ONE JSON object and nothing else, with exactly these keys:\n"
    '{"action":"long"|"short"|"flat","confidence":0.0-1.0,'
    '"stop_pct":0.3-3.0,"take_pct":0.5-6.0,"reason":"<=120 chars"}\n'
    "stop_pct/take_pct are % distances from entry. No markdown, no prose."
)

_STYLE_HINT = {
    "trend": "Strategy mandate: trend continuation. Favour entering with the prevailing EMA stack and momentum.",
    "meanrev": "Strategy mandate: mean reversion. Favour fading stretched RSI extremes inside a range; avoid strong trends.",
    "breakout": "Strategy mandate: volatility breakout. Favour a clean break of the recent range with volume expansion.",
    "adaptive": "Strategy mandate: adaptive. Trade only a clear, well-structured setup.",
}


@dataclass
class Decision:
    action: str = "flat"
    confidence: float = 0.0
    stop_pct: float = 1.5
    take_pct: float = 2.5
    reason: str = ""
    raw: str = ""
    model: str = ""
    latency_ms: int = 0
    source: str = "llm"

    @property
    def is_trade(self) -> bool:
        return self.action in ("long", "short")


# --------------------------------------------------------------------------- parsing
def _strip_fences(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json|JSON)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _balanced_objects(text: str) -> list[str]:
    """Every balanced {...} block in the text, respecting string literals."""
    out: list[str] = []
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    out.append(text[start : i + 1])
    return out


def extract_json(text: str) -> dict | None:
    """Best-effort extraction of a JSON object from noisy model output."""
    if not text:
        return None
    cleaned = _strip_fences(text)
    candidates = [cleaned, *_balanced_objects(cleaned)]
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _as_float(value, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):  # NaN / inf
        return default
    return out


def parse_decision(text: str) -> Decision:
    """Parse model text into a Decision. Raises ValueError when unusable."""
    obj = extract_json(text)
    if obj is None:
        raise ValueError("no JSON object found in model output")

    action_raw = str(obj.get("action", "")).strip().lower()
    action = _ACTION_ALIASES.get(action_raw)
    if action is None:
        raise ValueError(f"unknown action: {action_raw!r}")

    confidence = min(1.0, max(0.0, _as_float(obj.get("confidence"), 0.0)))
    stop_pct = min(6.0, max(0.05, _as_float(obj.get("stop_pct"), 1.5)))
    take_pct = min(12.0, max(0.1, _as_float(obj.get("take_pct"), 2.5)))
    reason = str(obj.get("reason", ""))[:160].replace("\n", " ")

    return Decision(
        action=action,
        confidence=confidence,
        stop_pct=stop_pct,
        take_pct=take_pct,
        reason=reason,
        raw=text[:2000],
    )


# --------------------------------------------------------------------------- snapshot
def _r(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(float(value), digits)


def build_snapshot(
    candles: list[Candle],
    *,
    symbol: str,
    interval: str,
    style: str,
    book: dict[str, float] | None = None,
    funding_bps: float = 0.0,
    change_24h_pct: float | None = None,
    position: str = "flat",
) -> dict:
    """Compact, token-efficient description of the market for the model."""
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    volumes = [c.volume for c in candles if c.volume > 0]
    price = closes[-1]

    last_vol = candles[-1].volume
    vol_z = zscore(last_vol, volumes[-30:]) if len(volumes) >= 10 else 0.0

    # 24h change from the candle series, so it matches the timeframe being traded.
    try:
        bars_per_day = max(1, round(86_400_000 / interval_ms(interval)))
    except ValueError:
        bars_per_day = 96
    chg_24h = change_24h_pct if change_24h_pct is not None else roc(closes, bars_per_day)

    e50 = ema_series(closes, 50)
    ema50_slope = slope(e50, 20) if len(e50) > 21 else None

    snap = {
        "symbol": symbol,
        "tf": interval,
        "style": style,
        "price": _r(price, 6),
        "chg24h_pct": _r(chg_24h, 2),
        "ema9": _r(ema(closes, 9), 6),
        "ema21": _r(ema(closes, 21), 6),
        "ema50": _r(ema(closes, 50), 6),
        "rsi14": _r(rsi(closes, 14), 1),
        "atr_pct": _r(atr_pct(candles, 14), 3),
        "ret1_pct": _r(roc(closes, 1), 3),
        "ret6_pct": _r(roc(closes, 6), 3),
        "ret24_pct": _r(roc(closes, 24), 3),
        "ema50_slope": _r(ema50_slope, 4),
        "range_pos": _r(range_position(candles, 48), 3),
        "vol_z": _r(vol_z, 2),
        "hi48": _r(max(highs[-48:]) if len(highs) >= 48 else max(highs), 6),
        "lo48": _r(min(lows[-48:]) if len(lows) >= 48 else min(lows), 6),
        "funding_bps": _r(funding_bps, 3),
        "spread_bps": _r((book or {}).get("spread_bps"), 2),
        "pos": position,
        "closes": [_r(c, 6) for c in closes[-8:]],
    }
    return snap


def build_messages(snapshot: dict, style: str) -> list[dict]:
    hint = _STYLE_HINT.get(style, _STYLE_HINT["adaptive"])
    user = (
        f"{hint}\n"
        f"Snapshot JSON:\n{json.dumps(snapshot, separators=(',', ':'))}\n"
        "Return the JSON object now."
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def repair_messages(snapshot: dict, style: str, bad_output: str) -> list[dict]:
    messages = build_messages(snapshot, style)
    messages.append({"role": "assistant", "content": bad_output[:1500]})
    messages.append(
        {
            "role": "user",
            "content": "That was not a single valid JSON object with the required keys. "
            "Return ONLY the corrected JSON object.",
        }
    )
    return messages


# --------------------------------------------------------------------------- vetoes
def validate(decision: Decision, snapshot: dict, risk_cfg: dict) -> tuple[bool, str]:
    """Deterministic guardrails applied after the model speaks."""
    if not decision.is_trade:
        return False, "model_flat"

    min_conf = float(risk_cfg.get("min_confidence", 0.55))
    if decision.confidence < min_conf:
        return False, f"low_confidence({decision.confidence:.2f}<{min_conf})"

    spread = snapshot.get("spread_bps")
    max_spread = float(risk_cfg.get("max_spread_bps", 8.0))
    if spread is not None and spread > max_spread:
        return False, f"spread_wide({spread:.1f}bps)"

    atr_p = snapshot.get("atr_pct")
    if atr_p is None:
        return False, "no_atr"
    if atr_p < float(risk_cfg.get("min_atr_pct", 0.2)):
        return False, f"dead_market(atr={atr_p:.2f}%)"
    if atr_p > float(risk_cfg.get("max_atr_pct", 5.0)):
        return False, f"too_volatile(atr={atr_p:.2f}%)"

    max_stop = float(risk_cfg.get("max_stop_pct", 4.0))
    if not (0.3 <= decision.stop_pct <= max_stop):
        return False, f"stop_out_of_range({decision.stop_pct:.2f}%)"
    if decision.take_pct / max(decision.stop_pct, 1e-9) < 1.0:
        return False, "reward_below_risk"

    # Do not fight a strong higher-timeframe trend with a mean-reversion entry.
    ema_f = snapshot.get("ema9")
    ema_s = snapshot.get("ema50")
    slope50 = snapshot.get("ema50_slope") or 0.0
    if ema_f and ema_s and abs(slope50) > 0.08:
        if decision.action == "long" and slope50 < 0:
            return False, "against_strong_downtrend"
        if decision.action == "short" and slope50 > 0:
            return False, "against_strong_uptrend"

    return True, "ok"


# --------------------------------------------------------------------------- fallback
def rule_decision(snapshot: dict, style: str) -> Decision:
    """Deterministic signal used for offline mode, backtests and LLM outages."""
    ema9, ema21, ema50 = snapshot.get("ema9"), snapshot.get("ema21"), snapshot.get("ema50")
    rsi_v = snapshot.get("rsi14")
    atr_p = snapshot.get("atr_pct") or 1.0
    price = snapshot.get("price") or 0.0
    range_pos = snapshot.get("range_pos")
    ret24 = snapshot.get("ret24_pct") or 0.0

    action = "flat"
    confidence = 0.0
    reason = "no edge"

    if style in ("trend", "trend_atr") and ema9 and ema21 and ema50 and rsi_v is not None:
        up = ema9 > ema21 > ema50
        down = ema9 < ema21 < ema50
        if up and 45 <= rsi_v <= 72 and ret24 > 0:
            action, confidence, reason = "long", 0.65, "ema stack up with momentum"
        elif down and 28 <= rsi_v <= 55 and ret24 < 0:
            action, confidence, reason = "short", 0.65, "ema stack down with momentum"

    elif style == "meanrev" and rsi_v is not None:
        if rsi_v <= 30 and (range_pos is None or range_pos < 0.35):
            action, confidence, reason = "long", 0.62, "oversold inside range"
        elif rsi_v >= 70 and (range_pos is None or range_pos > 0.65):
            action, confidence, reason = "short", 0.62, "overbought inside range"

    elif style == "breakout" and range_pos is not None:
        if range_pos >= 0.99 and ret24 > 0:
            action, confidence, reason = "long", 0.6, "range high breakout"
        elif range_pos <= 0.01 and ret24 < 0:
            action, confidence, reason = "short", 0.6, "range low breakdown"

    if style == "trend_atr":
        # ATR-adaptive variant: stop outside noise, target 2R. The old fixed
        # 3% stop sits inside a 4-5% ATR coin's normal range and gets whipsawed.
        stop = max(0.6, min(10.0, atr_p * 1.6))
        take = max(stop * 2.0, min(20.0, atr_p * 3.2))
    else:
        stop = max(0.6, min(3.0, atr_p * 1.6))
        take = max(stop * 1.8, min(6.0, atr_p * 3.2))
    return Decision(
        action=action,
        confidence=confidence,
        stop_pct=round(stop, 2),
        take_pct=round(take, 2),
        reason=reason,
        model="rule",
        source="rule",
    )
