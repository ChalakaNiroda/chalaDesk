"""Live/testnet execution on top of the paper accounting model.

The paper broker stays the source of truth for the ledger, PnL and reporting; this
class mirrors every entry and exit to the real exchange and reconciles what the
exchange reports. Protective stops are placed *on the exchange*, so a crash, a
closed terminal or a network outage cannot leave a position naked.
"""

from __future__ import annotations

import json
import logging
import time

from .binance_trade import BinanceTrader, TradeError
from .broker import PaperBroker, Position
from .exchange import BinanceFutures
from .ledger import Ledger
from .util import now_ms

log = logging.getLogger("paperdesk")


class LiveGuard(RuntimeError):
    """Pre-trade safety check failed; nothing was sent."""


class LiveBroker(PaperBroker):
    def __init__(
        self,
        ledger: Ledger,
        fees: dict,
        trader: BinanceTrader,
        *,
        max_notional_usd: float,
        environment: str,
        spec_source=None,
        trailing_stop_pct: float = 0.0,
        trailing_after_r: float = 1.5,
        profit_lock_after_r: float = 0.0,
        profit_lock_to_r: float = 0.0,
        entry_order_type: str = "market",
    ):
        super().__init__(
            ledger, fees, start_balance=0.0,
            trailing_stop_pct=trailing_stop_pct, trailing_after_r=trailing_after_r,
        )
        self.trader = trader
        self.public = spec_source or BinanceFutures()
        self.max_notional_usd = float(max_notional_usd)
        self.environment = environment
        self.entry_order_type = str(entry_order_type or "market").lower()
        self.profit_lock_after_r = float(profit_lock_after_r or 0.0)
        self.profit_lock_to_r = float(profit_lock_to_r or 0.0)

    @property
    def is_live(self) -> bool:
        return self.environment == "live"

    def is_symbol_tradable(self, symbol: str) -> bool:
        """Demo and live list different instruments; ask the venue, not mainnet."""
        return self.trader.is_tradable(symbol)

    # ------------------------------------------------------------------ account
    def equity(self, marks: dict[str, float]) -> float:
        try:
            w = self.trader.wallet()
            return w["wallet"] + w["unrealized"]
        except Exception as exc:
            log.warning("wallet read failed, falling back to ledger: %s", exc)
            return super().equity(marks)

    def free_margin(self, marks: dict[str, float]) -> float:
        try:
            return max(0.0, self.trader.wallet()["available"])
        except Exception:
            return super().free_margin(marks)

    def _limit_entry(self, symbol: str, side: str, qty: float, book: dict | None, ref_price: float) -> dict:
        price = None
        if book:
            price = book.get("bid") if side == "BUY" else book.get("ask")
        if not price:
            raise TradeError(f"{symbol}: no book price for limit entry")
        order = self.trader.limit_order(symbol, side, qty, price)
        order_id = order.get("orderId")
        deadline = time.time() + 4.0
        status = {}
        while time.time() < deadline:
            status = self.trader.order_status(symbol, order_id)
            if str(status.get("status", "")).upper() in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
                break
            time.sleep(0.5)
        status = self.trader.order_status(symbol, order_id)
        if str(status.get("status", "")).upper() != "FILLED":
            try:
                self.trader.cancel_order(symbol, order_id)
            except Exception:
                pass
        if float(status.get("executedQty") or 0) <= 0:
            raise TradeError(f"{symbol}: limit order not filled within 4s")
        return status

    # ------------------------------------------------------------------ entries
    def open_position(self, **kw) -> Position:
        symbol = kw["symbol"].upper()
        qty = float(kw["qty"])
        ref = float(kw["ref_price"])
        notional = qty * ref
        if notional > self.max_notional_usd + 1e-9:
            raise LiveGuard(
                f"{symbol}: notional {notional:.2f}$ exceeds max_notional_usd {self.max_notional_usd:.2f}$"
            )

        leverage = int(kw.get("leverage", 1))
        self.trader.set_leverage(symbol, leverage)

        side = "BUY" if kw["side"] == "long" else "SELL"
        if self.entry_order_type == "limit":
            result = self._limit_entry(symbol, side, qty, kw.get("book"), ref)
        else:
            try:
                result = self.trader.market_order(symbol, side, qty)
            except TradeError as exc:
                # A lost response does not mean the order failed. Reconcile against
                # the actual position before assuming anything.
                if "no response" not in str(exc) and "timed out" not in str(exc):
                    raise
                held = abs(self.trader.position_amount(symbol))
                if held <= 0:
                    raise
                log.warning("%s: order response lost, position shows %.8f -- adopting it", symbol, held)
                result = {"executedQty": held, "avgPrice": 0}
        executed = float(result.get("executedQty") or 0)
        avg = float(result.get("avgPrice") or 0)
        if executed <= 0:
            raise TradeError(f"{symbol}: order not filled: {json.dumps(result)[:200]}")
        if avg <= 0:
            # Some fills return avgPrice=0.0; read the truth from the position/trades.
            avg = self.trader.position_entry_price(symbol) or self.trader.last_trade_price(symbol, side)
        if avg <= 0:
            raise TradeError(f"{symbol}: could not determine fill price: {json.dumps(result)[:200]}")

        # Record exactly what the exchange did, no simulated slippage.
        kw.update(qty=executed, ref_price=avg, book=None, apply_slippage=False)
        pos = super().open_position(**kw)

        # Conditional orders must go to the algo endpoint, with tick-rounded triggers.
        spec = self.public.symbol_spec(symbol)
        stop_px = spec.round_price(pos.stop)
        take_px = spec.round_price(pos.take)
        close_side = "SELL" if pos.side == "long" else "BUY"
        try:
            stop = self.trader.protective_stop(symbol, close_side, pos.qty, stop_px)
            take = self.trader.protective_take(symbol, close_side, pos.qty, take_px)
            self.ledger.set_meta(
                f"live:orders:{pos.id}",
                json.dumps({"stop": stop.get("algoId"), "take": take.get("algoId")}),
            )
        except Exception as exc:
            # No protection means no position: flatten immediately.
            log.error("protective orders failed for %s, flattening: %s", symbol, exc)
            try:
                self.trader.close_market(symbol, pos.side, pos.qty)
            finally:
                super().close_position(pos, mark=avg, reason="protection_failed", ts=now_ms())
            raise TradeError(f"{symbol}: could not place protective orders ({exc}); position flattened") from None

        log.info(
            "LIVE OPEN %s %s qty=%.6f avg=%.6f stop=%.6f take=%.6f (%s)",
            symbol,
            pos.side,
            pos.qty,
            pos.entry,
            pos.stop,
            pos.take,
            self.environment,
        )
        return pos

    # ------------------------------------------------------------------ exits
    def close_position(self, pos: Position, *, mark: float, reason: str, ts: int | None = None, book=None, external: bool = False) -> dict:
        if not external:
            try:
                self.trader.close_market(pos.symbol, pos.side, pos.qty)
            finally:
                self.trader.cancel_all(pos.symbol)
        else:
            self.trader.cancel_all(pos.symbol)
        trade = super().close_position(pos, mark=mark, reason=reason, ts=ts)
        self._reconcile_closed_trade(pos, trade, ts or now_ms())
        log.info("LIVE CLOSE %s %s pnl=%+.4f (%s)", pos.symbol, pos.side, trade["pnl"], reason)
        return trade

    def _reconcile_closed_trade(self, pos: Position, trade: dict, close_ts: int) -> None:
        """Replace synthetic PnL with Binance's own income for this trade window."""
        try:
            start = max(0, pos.opened_at - 5000)
            rows = self.trader.income(start_ms=start, end_ms=close_ts + 5000, symbol=pos.symbol, limit=1000)
        except Exception as exc:
            log.warning("income reconciliation failed for %s: %s", pos.symbol, exc)
            return
        window = [
            r for r in rows
            if r.get("symbol") == pos.symbol and start <= int(r.get("time", 0) or 0) <= close_ts + 5000
        ]
        if not window:
            return
        actual = sum(float(r.get("income", 0) or 0) for r in window)
        self.ledger.update_trade_pnl(pos.id, actual)
        trade["pnl"] = actual
        try:
            self.balance = self.trader.wallet()["wallet"]
            self._persist_balance()
        except Exception:
            pass

    def _last_close_price(self, pos: Position) -> float | None:
        try:
            trades = self.trader.user_trades(pos.symbol, 10)
        except Exception:
            return None
        # Binance returns userTrades newest-first; take the most recent CLOSING
        # fill (realizedPnl != 0). Reversing this list returns the oldest close
        # and misprices every re-entry on the same symbol.
        for t in trades:
            if float(t.get("realizedPnl") or 0) != 0 and float(t.get("qty") or 0) > 0:
                price = float(t.get("price") or 0)
                if price > 0:
                    return price
        return None

    # ------------------------------------------------------------------ stops
    def _replace_stop(self, pos: Position, new_stop: float, label: str = "STOP") -> bool:
        """Place a new exchange stop, then cancel the old one (never reverse order)."""
        meta_key = f"live:orders:{pos.id}"
        try:
            spec = self.public.symbol_spec(pos.symbol)
            new_stop = spec.round_price(new_stop)
            close_side = "SELL" if pos.side == "long" else "BUY"
            replacement = self.trader.protective_stop(pos.symbol, close_side, pos.qty, new_stop)
            old = json.loads(self.ledger.get_meta(meta_key, "{}") or "{}")
            if old.get("stop"):
                self.trader.cancel_algo(pos.symbol, old["stop"])
            old["stop"] = replacement.get("algoId")
            self.ledger.set_meta(meta_key, json.dumps(old))
            pos.stop = new_stop
            if label == "BREAKEVEN":
                pos.breakeven_done = True
            self.ledger.update_stop(pos.id, new_stop)
            log.info("%s %s %s -> stop %.6f", label, pos.symbol, pos.side, new_stop)
            return True
        except Exception as exc:
            log.warning("%s move failed for %s (original stop kept): %s", label, pos.symbol, exc)
            return False

    def _move_stop_to_breakeven(self, pos: Position) -> None:
        self._replace_stop(pos, pos.entry, label="BREAKEVEN")

    # ------------------------------------------------------------------ tick
    def manage(self, marks: dict[str, float], *, books=None, funding_rates=None, ts: int | None = None) -> list[dict]:
        ts = ts or now_ms()
        closed: list[dict] = []
        for pos in list(self.positions.values()):
            try:
                amt = self.trader.position_amount(pos.symbol)
            except Exception as exc:
                log.warning("position check failed for %s: %s", pos.symbol, exc)
                continue

            if abs(amt) < 1e-12:
                # Exchange says flat: a protective order (or a manual close) fired.
                px = self._last_close_price(pos) or marks.get(pos.symbol, pos.entry)
                closed.append(self.close_position(pos, mark=px, reason="exchange_close", ts=ts, external=True))
                continue

            mk = marks.get(pos.symbol, pos.entry)
            r_multiple = pos.unrealized(mk) / max(pos.risk_usd, 1e-9)
            if r_multiple >= 1.0 and not pos.breakeven_done:
                self._move_stop_to_breakeven(pos)

            # Profit lock: once the trade reaches +1.5R (near the 2R target),
            # move the stop to +0.25R so a reversal still covers fees. This is
            # deliberately before trailing, which only starts at +2R (= target).
            if self.profit_lock_after_r > 0 and self.profit_lock_to_r > 0 and r_multiple >= self.profit_lock_after_r:
                risk_per_unit = pos.risk_usd / pos.qty if pos.qty else 0.0
                if risk_per_unit > 0:
                    lock_px = pos.entry + self.profit_lock_to_r * risk_per_unit if pos.side == "long" else pos.entry - self.profit_lock_to_r * risk_per_unit
                    if pos.side == "long" and lock_px > pos.stop + pos.entry * 0.001:
                        self._replace_stop(pos, lock_px, label="PROFIT_LOCK")
                    elif pos.side == "short" and lock_px < pos.stop - pos.entry * 0.001:
                        self._replace_stop(pos, lock_px, label="PROFIT_LOCK")

            if self.trailing_stop_pct > 0 and r_multiple >= self.trailing_after_r:
                if pos.side == "long":
                    new_stop = mk * (1 - self.trailing_stop_pct / 100.0)
                    if new_stop > pos.stop + pos.entry * 0.001:
                        self._replace_stop(pos, new_stop, label="TRAIL")
                else:
                    new_stop = mk * (1 + self.trailing_stop_pct / 100.0)
                    if new_stop < pos.stop - pos.entry * 0.001:
                        self._replace_stop(pos, new_stop, label="TRAIL")

            if pos.is_expired(ts):
                if r_multiple >= 0.3 and not pos.extended:
                    pos.max_hold_min = min(max(pos.max_hold_min, 60) * 2, 1440)
                    pos.extended = True
                    self.ledger.update_horizon(pos.id, pos.max_hold_min)
                    log.info("EXTEND %s %s at %+.2fR -> horizon %dmin", pos.symbol, pos.side, r_multiple, pos.max_hold_min)
                else:
                    closed.append(self.close_position(pos, mark=mk, reason="time_stop", ts=ts))
        return closed

    # ------------------------------------------------------------------ kill switch
    def flatten(self, marks: dict[str, float] | None = None) -> list[dict]:
        """Close everything now and cancel all protective orders."""
        marks = marks or {}
        out = []
        for pos in list(self.positions.values()):
            try:
                out.append(self.close_position(pos, mark=marks.get(pos.symbol, pos.entry), reason="flatten"))
            except Exception as exc:
                log.error("flatten failed for %s: %s", pos.symbol, exc)
        return out
