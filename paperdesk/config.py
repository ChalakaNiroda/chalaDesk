"""Configuration loading, defaults and validation (JSON, no extra dependency)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from .util import ROOT, interval_ms

DEFAULTS: dict = {
    "account": {"name": "paper-15", "start_balance": 15.0, "currency": "USDT"},
    "loop": {"poll_seconds": 20, "klines_limit": 250},
    "llm": {
        "provider": "nvidia",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "models": [
            "nvidia/nemotron-3.5-lightning-30b-a3b",
            "poolside/laguna-xs-2.1",
        ],
        "temperature": 0.2,
        "max_tokens": 300,
        "timeout_s": 45,
        "probe_timeout_s": 60,
        "model_cooldown_s": 180,
        "max_calls_per_hour": 120,
        "min_confidence": 0.55,
    },
    "risk": {
        "max_leverage": 3,
        "max_total_risk_pct": 3.0,
        "max_positions": 3,
        "daily_loss_limit_pct": 5.0,
        "max_drawdown_pct": 15.0,
        "min_equity": 11.0,
        "max_spread_bps": 10.0,
        "min_atr_pct": 0.25,
        "max_atr_pct": 8.0,
        "min_confidence": 0.55,
    },
    "fees": {"taker_bps": 5.0, "maker_bps": 2.0, "slippage_bps": 1.5},
    "live": {
        "enabled": False,
        "environment": "testnet",
        "confirm_phrase": "I ACCEPT THE RISK",
        "max_notional_usd": 20.0,
        "max_positions": 1,
        "leverage": 3,
        "testnet_base": "https://demo-fapi.binance.com",
        "live_base": "https://fapi.binance.com",
    },
    "pipeline": {
        "enabled": False,
        "mode": "agents",
        "rule_symbols": ["SOLUSDT"],
        "rule_interval": "4h",
        "rule_max_hold_min": 0,
        "rule_min_stop_atr_ratio": 0.9,
        "trailing_stop_pct": 1.0,
        "trailing_after_r": 1.5,
        "entry_order_type": "market",
        "scan_interval_s": 300,
        "shortlist": 24,
        "universe_top_volume": 16,
        "max_evaluations": 32,
        "min_quote_volume": 50_000_000,
        "min_move_pct": 1.0,
        "min_volume_z": 1.0,
        "max_change_24h": 20.0,
        "max_move_atr": 2.5,
        "max_candidates": 3,
        "max_llm_calls_per_cycle": 9,
        "candidate_cooldown_min": 45,
        "reentry_cooldown_min": 180,
        "max_symbol_losses": 2,
        "loss_block_min": 1440,
        "max_entry_drift_pct": 0.5,
        "max_correlation": 0.7,
        "correlation_bars": 48,
        "prediction_enabled": False,
        "prediction_mode": "veto",
        "prediction_min_probability": 0.4,
        "prediction_edge_margin": 0.05,
        "prediction_soft_floor": 0.35,
        "prediction_soft_opposite": 0.6,
        "prediction_model": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "prediction_debate": True,
        "prediction_thinking": False,
        "risk_pct": 0.75,
        "max_leverage": 3,
        "max_hold_min": 720,
        "min_chart_confidence": 0.5,
        "news_ttl_s": 300,
        "news_max_age_min": 720,
        "news_feeds": [],
    },
    "bots": [],
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | Path | None = None) -> dict:
    cfg_path = Path(path) if path else (ROOT / "config.json")
    if not cfg_path.exists():
        raise FileNotFoundError(f"config not found: {cfg_path}")
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    return _deep_merge(DEFAULTS, raw)


def validate_config(cfg: dict) -> list[str]:
    """Return a list of human-readable problems (empty means valid)."""
    problems: list[str] = []
    acct = cfg.get("account", {})
    if float(acct.get("start_balance", 0)) <= 0:
        problems.append("account.start_balance must be > 0")

    bots = cfg.get("bots") or []
    pipe = cfg.get("pipeline") or {}
    pipeline_on = bool(pipe.get("enabled"))
    if not bots and not pipeline_on:
        problems.append("no bots configured and pipeline disabled")

    if pipeline_on:
        prp = float(pipe.get("risk_pct", 0.75))
        if not (0.05 <= prp <= 2.0):
            problems.append(f"pipeline.risk_pct {prp} outside 0.05..2.0")
        if int(pipe.get("max_hold_min", 0)) < 15:
            problems.append("pipeline.max_hold_min must be >= 15 (a horizon is what stops stale theses)")
        if int(pipe.get("max_candidates", 0)) < 1:
            problems.append("pipeline.max_candidates must be >= 1")
        if int(pipe.get("max_llm_calls_per_cycle", 0)) < 2:
            problems.append("pipeline.max_llm_calls_per_cycle must be >= 2 (chart + skeptic)")

    seen: set[str] = set()
    for i, bot in enumerate(bots):
        name = bot.get("name") or f"bot{i}"
        if name in seen:
            problems.append(f"duplicate bot name: {name}")
        seen.add(name)
        if not bot.get("symbols"):
            problems.append(f"{name}: no symbols")
        try:
            interval_ms(bot.get("interval", "15m"))
        except ValueError as exc:
            problems.append(f"{name}: {exc}")
        if bot.get("style") not in ("trend", "meanrev", "breakout", "adaptive"):
            problems.append(f"{name}: unknown style {bot.get('style')!r}")
        rp = float(bot.get("risk_pct", 0.5))
        if not (0.05 <= rp <= 2.0):
            problems.append(f"{name}: risk_pct {rp} outside 0.05..2.0")

    risk = cfg.get("risk", {})
    lev = int(risk.get("max_leverage", 3))
    if not (1 <= lev <= 10):
        problems.append("risk.max_leverage must be 1..10 (this desk is intentionally low-leverage)")
    max_total = float(risk.get("max_total_risk_pct", 3))
    if max_total > 12:
        problems.append("risk.max_total_risk_pct above 12% is not appropriate for a $15 account")
    elif max_total > 6:
        # Above the legacy 6% small-account ceiling is only allowed when an
        # explicit per-position actual-risk cap keeps one min-notional trade
        # from consuming the whole budget (e.g. 3 slots x 4% = 12%).
        pos_cap = float(risk.get("max_position_risk_pct", 0.0) or 0.0)
        if not (0.0 < pos_cap <= 4.0):
            problems.append("risk.max_total_risk_pct above 6% requires 0 < max_position_risk_pct <= 4")
    conf = float(risk.get("min_confidence", 0.55))
    if not (0.0 <= conf <= 1.0):
        problems.append("risk.min_confidence must be 0..1")
    return problems


def bot_risk_budget(cfg: dict) -> float:
    return sum(float(b.get("risk_pct", 0)) for b in cfg.get("bots", []) if b.get("enabled", True))
