"""Candle-replay backtest for the rule brain, single-window and walk-forward.

Uses the same sizing code as live trading, applies fees and slippage, and never
calls an LLM. It validates structure and out-of-sample stability, not future PnL.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import load_config
from .exchange import BinanceFutures
from .risk import RiskEngine
from .strategy import build_snapshot, rule_decision, validate
from .util import interval_ms


@dataclass
class SimPosition:
    side: str
    qty: float
    entry: float
    stop: float
    take: float
    leverage: int
    notional: float
    entry_fee: float
    opened_at: int


def _simulate(cfg: dict, bot: dict, symbol: str, candles, spec, start_i: int, end_i: int, start_balance: float, min_stop_atr_ratio: float = 0.0, snapshot_lookback: int | None = None) -> dict:
    start = float(start_balance)
    balance = start
    fee_rate = float(cfg["fees"].get("taker_bps", 5)) / 10_000
    slip = float(cfg["fees"].get("slippage_bps", 1.5)) / 10_000
    guard_cfg = {**cfg["risk"], "min_confidence": cfg["llm"]["min_confidence"]}
    engine = RiskEngine(cfg["risk"])

    trades: list[dict] = []
    rejections: dict[str, int] = {}
    open_pos: SimPosition | None = None
    equity_curve: list[float] = [balance]

    def close_position(pos: SimPosition, exit_price: float, reason: str, ts: int) -> None:
        nonlocal balance
        gross = (exit_price - pos.entry) * pos.qty * (1 if pos.side == "long" else -1)
        exit_fee = exit_price * pos.qty * fee_rate
        balance += gross - exit_fee
        trades.append(
            {
                "symbol": symbol,
                "side": pos.side,
                "entry": pos.entry,
                "exit": exit_price,
                "qty": pos.qty,
                "pnl": gross - pos.entry_fee - exit_fee,
                "stop": pos.stop,
                "take": pos.take,
                "leverage": pos.leverage,
                "notional": pos.notional,
                "reason": reason,
                "opened_at": pos.opened_at,
                "closed_at": ts,
            }
        )

    for i in range(start_i, end_i - 1):
        bar = candles[i]

        # 1. manage the open position against this bar's range (stop before target)
        if open_pos:
            hit_stop = bar.low <= open_pos.stop if open_pos.side == "long" else bar.high >= open_pos.stop
            hit_take = bar.high >= open_pos.take if open_pos.side == "long" else bar.low <= open_pos.take
            if hit_stop:
                px = open_pos.stop
                if open_pos.side == "long" and bar.open < px:
                    px = bar.open
                elif open_pos.side == "short" and bar.open > px:
                    px = bar.open
                px *= 1 - slip if open_pos.side == "long" else 1 + slip
                close_position(open_pos, px, "stop", bar.open_ms)
                open_pos = None
            elif hit_take:
                close_position(open_pos, open_pos.take, "take", bar.open_ms)
                open_pos = None

        unreal = 0.0
        if open_pos:
            unreal = (bar.close - open_pos.entry) * open_pos.qty * (1 if open_pos.side == "long" else -1)
        equity = balance + unreal
        equity_curve.append(equity)

        if open_pos is not None:
            continue

        # 2. signal on the closed bar, fill at the next bar's open
        # Indicators only need ~70 bars; a bounded window keeps multi-year
        # replays linear instead of O(n^2) on the full history.
        window = candles[max(0, i - snapshot_lookback + 1) : i + 1] if snapshot_lookback else candles[: i + 1]
        snapshot = build_snapshot(window, symbol=symbol, interval=bot["interval"], style=bot["style"], book={"spread_bps": 2.0})
        decision = rule_decision(snapshot, bot["style"])
        if min_stop_atr_ratio and decision.is_trade:
            atr_now = float(snapshot.get("atr_pct") or 0.0)
            if decision.stop_pct < min_stop_atr_ratio * atr_now:
                key = "stop_inside_noise"
                rejections[key] = rejections.get(key, 0) + 1
                continue
        accepted, why = validate(decision, snapshot, guard_cfg)
        if not accepted:
            key = why.split("(")[0]
            rejections[key] = rejections.get(key, 0) + 1
            continue

        verdict = engine.evaluate(
            equity=equity,
            free_margin=equity,
            price=candles[i + 1].open,
            spec=spec,
            stop_pct=decision.stop_pct,
            risk_pct=float(bot["risk_pct"]),
            leverage_cap=int(bot.get("max_leverage", 3)),
            open_positions=0,
            open_risk_usd=0.0,
            today_pnl=0.0,
            day_start_equity=equity,
            peak_equity=equity,
        )
        if not verdict.allowed or verdict.sizing is None:
            key = verdict.reason.split("(")[0]
            rejections[key] = rejections.get(key, 0) + 1
            continue

        fill = candles[i + 1].open * (1 + slip if decision.action == "long" else 1 - slip)
        stop = fill * (1 - decision.stop_pct / 100) if decision.action == "long" else fill * (1 + decision.stop_pct / 100)
        take = fill * (1 + decision.take_pct / 100) if decision.action == "long" else fill * (1 - decision.take_pct / 100)
        s = verdict.sizing
        notional = s.qty * fill
        open_pos = SimPosition(
            side=decision.action, qty=s.qty, entry=fill, stop=stop, take=take,
            leverage=s.leverage, notional=notional, entry_fee=notional * fee_rate,
            opened_at=candles[i + 1].open_ms,
        )
        balance -= open_pos.entry_fee

    if open_pos:
        close_position(open_pos, candles[end_i - 1].close, "eod", candles[end_i - 1].open_ms)
        equity_curve.append(balance)

    wins = [t for t in trades if t["pnl"] > 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] <= 0))
    peak, max_dd = equity_curve[0], 0.0
    for eq in equity_curve:
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100 if peak else 0)
    return {
        "trades": trades,
        "n": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "pnl": round(balance - start, 4),
        "final_equity": round(balance, 4),
        "max_dd": round(max_dd, 2),
        "pf": round(gross_win / gross_loss, 2) if gross_loss else None,
        "rejections": rejections,
    }


def backtest_symbol(cfg: dict, bot: dict, symbol: str, days: int = 30, start_balance: float | None = None) -> dict:
    ex = BinanceFutures()
    start = float(start_balance or cfg["account"]["start_balance"])
    im = interval_ms(bot["interval"])
    limit = min(1500, max(120, int(days * 86_400_000 / im)))
    try:
        candles = ex.klines(symbol, bot["interval"], limit)
        spec = ex.symbol_spec(symbol)
    except Exception as exc:
        return {"bot": bot["name"], "symbol": symbol, "error": str(exc), "trades": [], "rejections": {}}
    out = _simulate(cfg, bot, symbol, candles, spec, 60, len(candles), start)
    out.update(bot=bot["name"], symbol=symbol, bars=len(candles))
    return out


def walk_forward_symbol(cfg: dict, bot: dict, symbol: str, days: int = 200, window_days: int = 30, step_days: int = 30, start_balance: float | None = None, candles=None, spec=None, min_stop_atr_ratio: float = 0.0) -> dict:
    """Rolling out-of-sample windows: each window is simulated independently,
    with 60 bars of warm-up before its start, never using future bars.

    Pass pre-fetched `candles`/`spec` to reuse one kline download across scans.
    """
    ex = BinanceFutures()
    start = float(start_balance or cfg["account"]["start_balance"])
    im = interval_ms(bot["interval"])
    limit = min(1500, max(120, int(days * 86_400_000 / im)))
    try:
        if candles is None:
            candles = ex.klines(symbol, bot["interval"], limit)
        if spec is None:
            spec = ex.symbol_spec(symbol)
    except Exception as exc:
        return {"bot": bot["name"], "symbol": symbol, "error": str(exc), "windows": []}
    win_bars = max(70, int(window_days * 86_400_000 / im))
    step_bars = max(1, int(step_days * 86_400_000 / im))
    windows = []
    i = 60
    while i + win_bars <= len(candles):
        end = i + win_bars
        res = _simulate(cfg, bot, symbol, candles, spec, i, end, start, min_stop_atr_ratio=min_stop_atr_ratio)
        res.update(start_bar=i, end_bar=end, start_ms=candles[i].open_ms, end_ms=candles[end - 1].open_ms)
        windows.append(res)
        i += step_bars
    if not windows:
        return {"bot": bot["name"], "symbol": symbol, "bars": len(candles), "windows": [], "n": 0, "pnl": 0.0}
    trades = sum(w["n"] for w in windows)
    wins = sum(1 for w in windows for t in w["trades"] if t["pnl"] > 0)
    pnl = sum(w["pnl"] for w in windows)
    gw = sum(t["pnl"] for w in windows for t in w["trades"] if t["pnl"] > 0)
    gl = abs(sum(t["pnl"] for w in windows for t in w["trades"] if t["pnl"] <= 0))
    return {
        "bot": bot["name"], "symbol": symbol, "bars": len(candles),
        "windows": windows, "n": trades,
        "win_rate": round(wins / trades * 100, 1) if trades else 0.0,
        "pnl": round(pnl, 4),
        "pf": round(gw / gl, 2) if gl else None,
        "positive_windows": sum(1 for w in windows if w["pnl"] > 0),
    }


def run_backtest(cfg: dict, bot_name: str | None = None, days: int = 30) -> list[dict]:
    bots = [b for b in cfg.get("bots", []) if b.get("enabled", True)]
    if bot_name:
        bots = [b for b in bots if b["name"] == bot_name]
    out = []
    for bot in bots:
        for symbol in bot.get("symbols", []):
            out.append(backtest_symbol(cfg, bot, symbol, days=days))
    return out


def run_walk_forward(cfg: dict, bot_name: str | None = None, days: int = 200, window_days: int = 30, step_days: int = 30) -> list[dict]:
    bots = [b for b in cfg.get("bots", []) if b.get("enabled", True)]
    if not bots:
        p = cfg.get("pipeline", {})
        bots = [{
            "name": "rule_trend", "style": "trend",
            "interval": p.get("rule_interval", "4h"),
            "symbols": p.get("rule_symbols", ["SOLUSDT", "XRPUSDT"]),
            "risk_pct": p.get("risk_pct", 1.0),
            "max_leverage": p.get("max_leverage", 3),
        }]
    if bot_name:
        bots = [b for b in bots if b["name"] == bot_name]
    out = []
    for bot in bots:
        for symbol in bot.get("symbols", []):
            out.append(walk_forward_symbol(cfg, bot, symbol, days=days, window_days=window_days, step_days=step_days))
    return out


if __name__ == "__main__":  # pragma: no cover
    cfg = load_config()
    for result in run_backtest(cfg):
        print(result["bot"], result["symbol"], result.get("pnl"), result.get("n"))
