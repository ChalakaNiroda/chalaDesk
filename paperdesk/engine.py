"""The desk: schedules every bot, calls the brain, enforces risk, records everything."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .broker import PaperBroker
from .config import validate_config
from .exchange import BinanceFutures, SymbolSpec
from .ledger import Ledger
from .llm import AuthError, LLMError, make_llm
from .risk import RiskEngine
from .strategy import build_snapshot, rule_decision, validate
from .util import interval_ms, now_ms, setup_logging, utc_day

log = logging.getLogger("paperdesk")


@dataclass
class Bot:
    name: str
    symbols: list[str]
    interval: str
    style: str
    risk_pct: float
    max_leverage: int
    max_positions: int
    cooldown_min: int
    use_llm: bool = True
    enabled: bool = True
    max_hold_min: int = 0
    cooldown_until: int = 0
    last_bar: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> "Bot":
        return cls(
            name=str(d["name"]),
            symbols=[s.upper() for s in d.get("symbols", [])],
            interval=str(d.get("interval", "15m")),
            style=str(d.get("style", "adaptive")),
            risk_pct=float(d.get("risk_pct", 0.5)),
            max_leverage=int(d.get("max_leverage", 3)),
            max_positions=int(d.get("max_positions", 1)),
            cooldown_min=int(d.get("cooldown_min", 30)),
            use_llm=bool(d.get("use_llm", True)),
            enabled=bool(d.get("enabled", True)),
            max_hold_min=int(d.get("max_hold_min", 0)),
        )


class Desk:
    def __init__(
        self,
        cfg: dict,
        *,
        llm_mode: str = "auto",
        api_key: str | None = None,
        ledger_path=None,
    ):
        problems = validate_config(cfg)
        if problems:
            raise ValueError("invalid config: " + "; ".join(problems))

        self.cfg = cfg
        self.log = setup_logging()
        self.ex = BinanceFutures()
        self.ledger = Ledger(ledger_path)
        self.broker = PaperBroker(self.ledger, cfg.get("fees", {}), float(cfg["account"]["start_balance"]))
        self.risk = RiskEngine(cfg.get("risk", {}))
        self.llm = make_llm(cfg.get("llm", {}), llm_mode, api_key)
        self.guard_cfg = {**cfg.get("risk", {}), "min_confidence": float(cfg.get("llm", {}).get("min_confidence", 0.55))}
        self.bots = [Bot.from_dict(b) for b in cfg.get("bots", []) if b.get("enabled", True)]
        self.poll_seconds = float(cfg.get("loop", {}).get("poll_seconds", 20))
        self.klines_limit = int(cfg.get("loop", {}).get("klines_limit", 250))

        self._specs: dict[str, SymbolSpec] = {}
        self._day_key = ""
        self._day_start_equity = 0.0
        self._last_marks: dict[str, float] = {}

        log.info(
            "Desk ready: %d bots, balance %.2f %s, brain=%s",
            len(self.bots),
            self.broker.balance,
            cfg["account"].get("currency", "USDT"),
            self.llm.describe(),
        )

    # ------------------------------------------------------------------ helpers
    def spec(self, symbol: str) -> SymbolSpec:
        if symbol not in self._specs:
            self._specs[symbol] = self.ex.symbol_spec(symbol)
        return self._specs[symbol]

    def watch_symbols(self) -> list[str]:
        syms = {s for bot in self.bots for s in bot.symbols}
        syms |= {p.symbol for p in self.broker.positions.values()}
        return sorted(syms)

    def read_market(self, symbols: list[str]) -> tuple[dict, dict, dict]:
        marks: dict[str, float] = {}
        books: dict[str, dict] = {}
        funding: dict[str, float] = {}
        for sym in symbols:
            try:
                m = self.ex.mark_price(sym)
                marks[sym] = m["mark"]
                funding[sym] = m["funding_rate"]
                try:
                    books[sym] = self.ex.book_ticker(sym)
                except Exception:  # a missing book should not block a mark
                    pass
            except Exception as exc:
                log.warning("market read failed for %s: %s", sym, exc)
        if marks:
            self._last_marks.update(marks)
        return marks, books, funding

    def _ensure_day(self, now: int, equity: float) -> None:
        day = utc_day(now)
        if day != self._day_key:
            self._day_key = day
            stored = self.ledger.get_float(f"day_start_equity:{day}")
            if stored <= 0:
                stored = equity
                self.ledger.set_meta(f"day_start_equity:{day}", f"{equity:.8f}")
            self._day_start_equity = stored
            log.info("new UTC day %s, day-start equity %.4f", day, stored)

    def open_positions_for(self, bot_name: str) -> int:
        return sum(1 for p in self.broker.positions.values() if p.bot == bot_name)

    def symbol_has_position(self, symbol: str) -> bool:
        return any(p.symbol == symbol for p in self.broker.positions.values())

    # ------------------------------------------------------------------ decisions
    def decide(self, bot: Bot, snapshot: dict) -> tuple[object, str]:
        """Return (decision, source). Never raises: falls back to rules."""
        if bot.use_llm and getattr(self.llm, "available", False):
            try:
                decision = self.llm.decide(snapshot, bot.style)
                return decision, decision.source
            except AuthError as exc:
                log.error("LLM auth problem, falling back to rules for this pass: %s", exc)
            except LLMError as exc:
                log.warning("LLM unavailable (%s); using rule fallback", str(exc)[:180])
        decision = rule_decision(snapshot, bot.style)
        return decision, "rule" if not bot.use_llm else "fallback"

    # ------------------------------------------------------------------ one pass
    def run_once(self, now: int | None = None, force: bool = False) -> dict:
        now = now or now_ms()
        summary = {
            "ts": now,
            "decisions": 0,
            "entries": 0,
            "closed": [],
            "rejected": {},
            "equity": 0.0,
            "balance": 0.0,
            "unrealized": 0.0,
            "open_positions": 0,
            "errors": [],
        }

        marks, books, funding = self.read_market(self.watch_symbols())
        if not marks:
            summary["errors"].append("no market data")
            return summary

        # 1. manage existing risk first, always
        closed = self.broker.manage(marks, books=books, funding_rates=funding, ts=now)
        summary["closed"] = closed
        for trade in closed:
            log.info(
                "CLOSE %s %s %s pnl=%.4f (%s)",
                trade["bot"],
                trade["symbol"],
                trade["side"],
                trade["pnl"],
                trade["reason"],
            )
            if trade["pnl"] < 0:
                for bot in self.bots:
                    if bot.name == trade["bot"]:
                        bot.cooldown_until = now + bot.cooldown_min * 60_000

        equity = self.broker.equity(marks)
        self._ensure_day(now, equity)
        today_pnl = self.ledger.realized_pnl_between(_day_start_ms(now), now)
        peak = max(self.ledger.peak_equity(), equity)

        # 2. new entries, one bar at a time
        for bot in self.bots:
            if self.open_positions_for(bot.name) >= bot.max_positions:
                continue
            equity = self.broker.equity(marks)  # refresh after any earlier entry
            im = interval_ms(bot.interval)
            expected_open = (now // im - 1) * im

            for symbol in bot.symbols:
                if self.open_positions_for(bot.name) >= bot.max_positions:
                    break  # a previous symbol in this same pass filled the slot
                if not force and bot.last_bar.get(symbol) == expected_open:
                    continue
                if self.symbol_has_position(symbol):
                    bot.last_bar[symbol] = expected_open
                    continue

                try:
                    spec = self.spec(symbol)
                    candles = self.ex.closed_klines(symbol, bot.interval, self.klines_limit)
                except Exception as exc:
                    summary["errors"].append(f"{symbol}: {exc}")
                    log.warning("data error %s %s: %s", bot.name, symbol, exc)
                    continue

                if len(candles) < 60:
                    log.warning("%s: only %d candles, need 60", symbol, len(candles))
                    continue
                last = candles[-1]
                if last.open_ms != expected_open and not force:
                    continue  # bar not published yet; retry next poll
                bot.last_bar[symbol] = last.open_ms

                book = books.get(symbol)
                snapshot = build_snapshot(
                    candles,
                    symbol=symbol,
                    interval=bot.interval,
                    style=bot.style,
                    book=book,
                    funding_bps=(funding.get(symbol, 0.0) * 10_000),
                    position="flat",
                )
                decision, source = self.decide(bot, snapshot)
                summary["decisions"] += 1

                accepted, reason = validate(decision, snapshot, self.guard_cfg)
                sizing = None
                if accepted:
                    equity = self.broker.equity(marks)  # refresh after any earlier entry
                    verdict = self.risk.evaluate(
                        equity=equity,
                        free_margin=self.broker.free_margin(marks),
                        price=marks[symbol],
                        spec=spec,
                        stop_pct=decision.stop_pct,
                        risk_pct=bot.risk_pct,
                        leverage_cap=bot.max_leverage,
                        open_positions=len(self.broker.positions),
                        open_risk_usd=self.broker.open_risk(marks),
                        today_pnl=today_pnl,
                        day_start_equity=self._day_start_equity,
                        peak_equity=peak,
                        cooldown_until=bot.cooldown_until,
                        now_ms=now,
                    )
                    accepted, reason = verdict.allowed, verdict.reason
                    sizing = verdict.sizing

                if not accepted:
                    key = reason.split("(")[0]
                    summary["rejected"][key] = summary["rejected"].get(key, 0) + 1

                self.ledger.log_decision(
                    ts=now,
                    bot=bot.name,
                    symbol=symbol,
                    interval=bot.interval,
                    action=decision.action,
                    confidence=decision.confidence,
                    stop_pct=decision.stop_pct,
                    take_pct=decision.take_pct,
                    reason=decision.reason,
                    model=decision.model,
                    source=source,
                    latency_ms=decision.latency_ms,
                    accepted=1 if accepted else 0,
                    reject_reason=None if accepted else reason,
                    raw=decision.raw[:1500],
                )

                if not accepted or sizing is None:
                    log.info(
                        "SKIP  %-10s %-8s %s conf=%.2f src=%s -> %s",
                        bot.name,
                        symbol,
                        decision.action,
                        decision.confidence,
                        source,
                        reason,
                    )
                    continue

                pos = self.broker.open_position(
                    bot=bot.name,
                    symbol=symbol,
                    side=decision.action,
                    qty=sizing.qty,
                    ref_price=marks[symbol],
                    stop_pct=decision.stop_pct,
                    take_pct=decision.take_pct,
                    leverage=sizing.leverage,
                    ts=now,
                    book=book,
                    max_hold_min=bot.max_hold_min,
                    strategy=bot.name,
                    thesis=decision.reason,
                )
                summary["entries"] += 1
                log.info(
                    "OPEN  %-10s %-8s %s qty=%.6f @%.6f lev=%dx notional=%.2f stop=%.6f take=%.6f risk=%.3f$",
                    bot.name,
                    symbol,
                    pos.side,
                    pos.qty,
                    pos.entry,
                    pos.leverage,
                    pos.notional,
                    pos.stop,
                    pos.take,
                    sizing.risk_usd,
                )

        # 3. snapshot equity
        equity = self.broker.equity(marks)
        unrealized = self.broker.unrealized(marks)
        self.ledger.snapshot_equity(now, self.broker.balance, unrealized, len(self.broker.positions))
        summary.update(
            equity=equity,
            balance=self.broker.balance,
            unrealized=unrealized,
            open_positions=len(self.broker.positions),
        )
        return summary

    # ------------------------------------------------------------------ loop
    def run(self, poll_seconds: float | None = None, max_minutes: float | None = None) -> None:
        poll = poll_seconds or self.poll_seconds
        started = time.time()
        log.info("Desk running. poll=%.0fs, Ctrl+C to stop.", poll)
        try:
            while True:
                try:
                    s = self.run_once()
                    log.info(
                        "tick equity=%.4f balance=%.4f open=%d decisions=%d new=%d closed=%d",
                        s["equity"],
                        s["balance"],
                        s["open_positions"],
                        s["decisions"],
                        s["entries"],
                        len(s["closed"]),
                    )
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # keep the desk alive through API hiccups
                    log.exception("tick failed: %s", exc)
                if max_minutes and (time.time() - started) / 60.0 >= max_minutes:
                    log.info("max_minutes reached, stopping.")
                    break
                time.sleep(poll)
        except KeyboardInterrupt:
            log.info("stopped by user.")
        finally:
            self.ledger.close()


def _day_start_ms(now: int) -> int:
    return now - (now % 86_400_000)
