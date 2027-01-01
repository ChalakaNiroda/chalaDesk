"""Paper broker: realistic-ish fills, fees, funding and stop management.

Deliberately pessimistic. Slippage is always applied against you, stops are
checked before targets, and both legs pay the taker fee. A backtest or paper
result you can trust has to be a little worse than the ideal.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .ledger import Ledger
from .util import next_funding_boundary, now_ms

log = logging.getLogger("chaladesk")


@dataclass
class Position:
    id: int
    bot: str
    symbol: str
    side: str  # long | short
    qty: float
    entry: float
    stop: float
    take: float
    leverage: int
    notional: float
    entry_fee: float
    opened_at: int
    funding: float = 0.0
    last_funding_ts: int = 0
    max_hold_min: int = 0
    strategy: str = ""
    thesis: str = ""
    extended: bool = False
    initial_stop: float = 0.0
    breakeven_done: bool = False

    @property
    def direction(self) -> int:
        return 1 if self.side == "long" else -1

    @property
    def risk_usd(self) -> float:
        base = self.initial_stop or self.stop
        return abs(self.entry - base) * self.qty

    @property
    def margin(self) -> float:
        return self.notional / max(self.leverage, 1)

    def unrealized(self, mark: float) -> float:
        return (mark - self.entry) * self.qty * self.direction

    def unrealized_pct(self, mark: float) -> float:
        return (mark - self.entry) / self.entry * 100.0 * self.direction if self.entry else 0.0

    def is_expired(self, ts: int) -> bool:
        """A thesis that has not resolved within its horizon is no longer valid."""
        return bool(self.max_hold_min) and (ts - self.opened_at) >= self.max_hold_min * 60_000


class PaperBroker:
    def __init__(
        self,
        ledger: Ledger,
        fees: dict,
        start_balance: float,
        trailing_stop_pct: float = 0.0,
        trailing_after_r: float = 1.5,
    ):
        self.ledger = ledger
        self.taker = float(fees.get("taker_bps", 5.0)) / 10_000.0
        self.slippage = float(fees.get("slippage_bps", 1.5)) / 10_000.0
        self.trailing_stop_pct = float(trailing_stop_pct or 0.0)
        self.trailing_after_r = float(trailing_after_r or 1.5)

        stored = ledger.get_meta("balance")
        if stored is None:
            self.balance = float(start_balance)
            ledger.set_meta("balance", f"{self.balance:.8f}")
        else:
            self.balance = float(stored)

        self.positions: dict[int, Position] = {}
        for row in ledger.open_trades():
            self.positions[int(row["id"])] = Position(
                id=int(row["id"]),
                bot=row["bot"],
                symbol=row["symbol"],
                side=row["side"],
                qty=float(row["qty"]),
                entry=float(row["entry"]),
                stop=float(row["stop"]),
                take=float(row["take"]),
                leverage=int(row["leverage"]),
                notional=float(row["notional"]),
                entry_fee=float(row["entry_fee"]),
                opened_at=int(row["opened_at"]),
                funding=float(row["funding"] or 0.0),
                last_funding_ts=int(row["last_funding_ts"] or row["opened_at"]),
                max_hold_min=int(row["max_hold_min"] or 0),
                strategy=str(row["strategy"] or ""),
                thesis=str(row["thesis"] or ""),
                initial_stop=float(row["initial_stop"] or row["stop"]),
            )

    # ------------------------------------------------------------------ accounting
    def _persist_balance(self) -> None:
        self.ledger.set_meta("balance", f"{self.balance:.8f}")

    def unrealized(self, marks: dict[str, float]) -> float:
        total = 0.0
        for pos in self.positions.values():
            mark = marks.get(pos.symbol, pos.entry)
            total += pos.unrealized(mark)
        return total

    def equity(self, marks: dict[str, float]) -> float:
        return self.balance + self.unrealized(marks)

    def used_margin(self) -> float:
        return sum(p.margin for p in self.positions.values())

    def free_margin(self, marks: dict[str, float]) -> float:
        return max(0.0, self.equity(marks) - self.used_margin())

    def open_risk(self, marks: dict[str, float]) -> float:
        """Dollar risk still exposed if every stop is hit from here."""
        risk = 0.0
        for pos in self.positions.values():
            mark = marks.get(pos.symbol, pos.entry)
            adverse = max(0.0, (pos.entry - pos.stop) * pos.direction * pos.qty)
            if (mark - pos.stop) * pos.direction <= 0:
                adverse = pos.unrealized(mark) * -1
            risk += max(adverse, 0.0)
        return risk

    # ------------------------------------------------------------------ entries
    def is_symbol_tradable(self, symbol: str) -> bool:
        """Paper mode accepts anything; live overrides this with the venue listing."""
        return True

    def open_position(
        self,
        *,
        bot: str,
        symbol: str,
        side: str,
        qty: float,
        ref_price: float,
        stop_pct: float,
        take_pct: float,
        leverage: int,
        ts: int | None = None,
        book: dict[str, float] | None = None,
        max_hold_min: int = 0,
        strategy: str = "",
        thesis: str = "",
        news: str = "",
        apply_slippage: bool = True,
    ) -> Position:
        ts = ts or now_ms()
        if side == "long":
            base = (book or {}).get("ask") or ref_price
            fill = base * (1.0 + self.slippage) if apply_slippage else base
        else:
            base = (book or {}).get("bid") or ref_price
            fill = base * (1.0 - self.slippage) if apply_slippage else base

        stop = fill * (1.0 - stop_pct / 100.0) if side == "long" else fill * (1.0 + stop_pct / 100.0)
        take = fill * (1.0 + take_pct / 100.0) if side == "long" else fill * (1.0 - take_pct / 100.0)
        notional = qty * fill
        fee = notional * self.taker

        self.balance -= fee
        self._persist_balance()

        trade_id = self.ledger.open_trade(
            bot=bot,
            symbol=symbol,
            side=side,
            qty=qty,
            entry=fill,
            stop=stop,
            take=take,
            leverage=leverage,
            notional=notional,
            entry_fee=fee,
            opened_at=ts,
            strategy=strategy,
            max_hold_min=max_hold_min,
            thesis=thesis,
            news=news,
        )
        pos = Position(
            id=trade_id,
            bot=bot,
            symbol=symbol,
            side=side,
            qty=qty,
            entry=fill,
            stop=stop,
            take=take,
            leverage=leverage,
            notional=notional,
            entry_fee=fee,
            opened_at=ts,
            funding=0.0,
            last_funding_ts=ts,
            max_hold_min=int(max_hold_min or 0),
            strategy=strategy,
            thesis=thesis,
            initial_stop=stop,
        )
        self.positions[trade_id] = pos
        return pos

    # ------------------------------------------------------------------ exits
    def _exit_price(self, pos: Position, mark: float, reason: str, book: dict | None) -> float:
        if reason == "stop":
            px = pos.stop
            px = px * (1.0 - self.slippage) if pos.side == "long" else px * (1.0 + self.slippage)
            return px
        if reason == "take":
            return pos.take
        ref = (book or {}).get("bid" if pos.side == "long" else "ask") or mark
        return ref * (1.0 - self.slippage) if pos.side == "long" else ref * (1.0 + self.slippage)

    def close_position(
        self,
        pos: Position,
        *,
        mark: float,
        reason: str,
        ts: int | None = None,
        book: dict[str, float] | None = None,
    ) -> dict:
        ts = ts or now_ms()
        exit_price = self._exit_price(pos, mark, reason, book)
        gross = (exit_price - pos.entry) * pos.qty * pos.direction
        exit_fee = exit_price * pos.qty * self.taker
        pnl = gross - pos.entry_fee - exit_fee - pos.funding

        self.balance += gross - exit_fee
        self._persist_balance()

        self.ledger.close_trade(
            pos.id,
            exit_price=exit_price,
            exit_fee=exit_fee,
            funding=pos.funding,
            pnl=pnl,
            exit_reason=reason,
            closed_at=ts,
        )
        self.positions.pop(pos.id, None)
        return {
            "id": pos.id,
            "bot": pos.bot,
            "strategy": pos.strategy,
            "symbol": pos.symbol,
            "side": pos.side,
            "qty": pos.qty,
            "entry": pos.entry,
            "exit": exit_price,
            "pnl": pnl,
            "pnl_pct": (pnl / pos.margin * 100.0) if pos.margin else 0.0,
            "reason": reason,
            "ts": ts,
        }

    # ------------------------------------------------------------------ funding
    def _apply_funding(self, pos: Position, rate: float, ts: int) -> None:
        boundary = next_funding_boundary(pos.last_funding_ts)
        while boundary <= ts:
            amount = pos.notional * rate * (1 if pos.side == "long" else -1)
            pos.funding += amount
            self.balance -= amount
            pos.last_funding_ts = boundary
            self.ledger.add_funding(pos.id, amount, boundary)
            self._persist_balance()
            boundary = next_funding_boundary(boundary)

    # ------------------------------------------------------------------ main tick
    def manage(
        self,
        marks: dict[str, float],
        *,
        books: dict[str, dict[str, float]] | None = None,
        funding_rates: dict[str, float] | None = None,
        ts: int | None = None,
    ) -> list[dict]:
        """Apply funding, then stops/targets/liquidation. Returns closed trades."""
        ts = ts or now_ms()
        books = books or {}
        funding_rates = funding_rates or {}
        closed: list[dict] = []

        for pos in list(self.positions.values()):
            mark = marks.get(pos.symbol)
            if mark is None or mark <= 0:
                continue
            book = books.get(pos.symbol)

            rate = funding_rates.get(pos.symbol)
            if rate:
                self._apply_funding(pos, rate, ts)

            # At +1R the trade has paid for itself: move the stop to entry so a
            # winner cannot turn into a full loss (ALGO did exactly that: +0.3R
            # extended, then -2.4R when it reversed).
            r_multiple = pos.unrealized(mark) / max(pos.risk_usd, 1e-9)
            if r_multiple >= 1.0 and not pos.breakeven_done:
                pos.stop = pos.entry
                pos.breakeven_done = True
                self.ledger.update_stop(pos.id, pos.stop)
                log.info("BREAKEVEN %s %s at %+.2fR -> stop %.6f", pos.symbol, pos.side, r_multiple, pos.stop)

            if self.trailing_stop_pct > 0 and r_multiple >= self.trailing_after_r:
                if pos.side == "long":
                    new_stop = mark * (1 - self.trailing_stop_pct / 100.0)
                    if new_stop > pos.stop + pos.entry * 0.001:
                        pos.stop = new_stop
                        self.ledger.update_stop(pos.id, pos.stop)
                        log.info("TRAIL %s %s -> stop %.6f", pos.symbol, pos.side, pos.stop)
                else:
                    new_stop = mark * (1 + self.trailing_stop_pct / 100.0)
                    if new_stop < pos.stop - pos.entry * 0.001:
                        pos.stop = new_stop
                        self.ledger.update_stop(pos.id, pos.stop)
                        log.info("TRAIL %s %s -> stop %.6f", pos.symbol, pos.side, pos.stop)

            hit_stop = mark <= pos.stop if pos.side == "long" else mark >= pos.stop
            hit_take = mark >= pos.take if pos.side == "long" else mark <= pos.take
            liquidated = pos.unrealized(mark) <= -pos.margin * 0.8

            if liquidated:
                closed.append(self.close_position(pos, mark=mark, reason="liquidation_guard", ts=ts, book=book))
            elif hit_stop:
                closed.append(self.close_position(pos, mark=mark, reason="stop", ts=ts, book=book))
            elif hit_take:
                closed.append(self.close_position(pos, mark=mark, reason="take", ts=ts, book=book))
            elif pos.is_expired(ts):
                # A thesis that has not resolved within its horizon is normally stale.
                # But a trade already meaningfully in profit should not be cut at the
                # horizon: extend once instead of banking 0.2R (the audit showed all
                # three time-stops were profitable and their targets were far away).
                r_multiple = pos.unrealized(mark) / max(pos.risk_usd, 1e-9)
                if r_multiple >= 0.3 and not pos.extended:
                    pos.max_hold_min = min(max(pos.max_hold_min, 60) * 2, 1440)
                    pos.extended = True
                    self.ledger.update_horizon(pos.id, pos.max_hold_min)
                    log.info(
                        "EXTEND %s %s at %+.2fR -> horizon %dmin",
                        pos.symbol,
                        pos.side,
                        r_multiple,
                        pos.max_hold_min,
                    )
                else:
                    closed.append(self.close_position(pos, mark=mark, reason="time_stop", ts=ts, book=book))

        return closed

    def close_all(self, marks: dict[str, float], reason: str = "manual", ts: int | None = None) -> list[dict]:
        closed = []
        for pos in list(self.positions.values()):
            mark = marks.get(pos.symbol, pos.entry)
            closed.append(self.close_position(pos, mark=mark, reason=reason, ts=ts))
        return closed
