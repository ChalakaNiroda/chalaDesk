import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from paperdesk.binance_trade import TradeError
from paperdesk.exchange import SymbolSpec
from paperdesk.live_broker import LiveBroker, LiveGuard
from paperdesk.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
FEES = {"taker_bps": 5.0, "maker_bps": 2.0, "slippage_bps": 1.5}


class StubSpecSource:
    def symbol_spec(self, symbol):
        return SymbolSpec(symbol=symbol, min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)


class FakeTrader:
    def __init__(self, fill=100.0, executed=0.1):
        self.fill = fill
        self.executed = executed
        self.calls = []
        self._amt = 0.0
        self.fail_stop = False
        self.wallet_data = {"wallet": 15.0, "available": 12.0, "unrealized": 0.0}

    def set_leverage(self, symbol, leverage):
        self.calls.append(("leverage", symbol, leverage))

    def limit_order(self, symbol, side, qty, price, time_in_force="GTC"):
        self.calls.append(("limit", symbol, side, qty, price))
        return {"orderId": 77}

    def order_status(self, symbol, order_id):
        return {"status": "FILLED", "executedQty": str(self.executed), "avgPrice": str(self.fill)}

    def cancel_order(self, symbol, order_id):
        self.calls.append(("cancel_order", symbol, order_id))

    def market_order(self, symbol, side, qty):
        self.calls.append(("market", symbol, side, qty))
        self._amt = self.executed if side == "BUY" else -self.executed
        return {"orderId": 1, "executedQty": str(self.executed), "avgPrice": str(self.fill)}

    def protective_stop(self, symbol, close_side, qty, stop_price):
        if self.fail_stop:
            raise TradeError("stop rejected")
        self.calls.append(("stop", symbol, close_side, qty, stop_price))
        return {"algoId": 2}

    def protective_take(self, symbol, close_side, qty, take_price):
        self.calls.append(("take", symbol, close_side, qty, take_price))
        return {"algoId": 3}

    def position_entry_price(self, symbol):
        return self.fill

    def last_trade_price(self, symbol, side=None):
        return self.fill

    def cancel_all(self, symbol):
        self.calls.append(("cancel", symbol))

    def cancel_algo(self, symbol, algo_id):
        self.calls.append(("cancel_algo", symbol, algo_id))

    def close_market(self, symbol, side, qty):
        self.calls.append(("close", symbol, side, qty))
        self._amt = 0.0
        return {"orderId": 9}

    def position_amount(self, symbol):
        return self._amt

    def user_trades(self, symbol, limit=5):
        # newest first, like Binance: a recent close, an older close, an entry
        return [
            {"price": "99.0", "qty": "1", "realizedPnl": "-0.01"},
            {"price": "95.0", "qty": "1", "realizedPnl": "-0.02"},
            {"price": "97.0", "qty": "1", "realizedPnl": "0"},
        ]

    def wallet(self):
        return self.wallet_data


class LiveCase(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"live-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.dir / "desk.db")
        self.trader = FakeTrader()
        self.broker = LiveBroker(
            self.ledger, FEES, self.trader, max_notional_usd=20.0, environment="testnet",
            spec_source=StubSpecSource(),
        )

    def tearDown(self):
        self.ledger.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def open(self, **kw):
        args = dict(
            bot="pipeline", symbol="SOLUSDT", side="long", qty=0.1, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=3, ts=1_000, max_hold_min=60,
            strategy="pipeline", thesis="t",
        )
        args.update(kw)
        return self.broker.open_position(**args)


class TestOpen(LiveCase):
    def test_market_order_then_exchange_side_protection(self):
        pos = self.open()
        kinds = [c[0] for c in self.trader.calls]
        self.assertEqual(kinds, ["leverage", "market", "stop", "take"])
        self.assertAlmostEqual(pos.entry, 100.0)  # real fill, no simulated slippage
        self.assertAlmostEqual(pos.qty, 0.1)
        stop_call = next(c for c in self.trader.calls if c[0] == "stop")
        self.assertAlmostEqual(stop_call[4], round(pos.stop, 2))  # tick-rounded trigger
        self.assertIn(f"live:orders:{pos.id}", [r["key"] for r in self.ledger.conn.execute("SELECT key FROM meta")])

    def test_rejects_notional_above_cap_without_sending(self):
        with self.assertRaises(LiveGuard):
            self.open(qty=1.0)  # 100$ notional vs 20$ cap
        self.assertEqual([c for c in self.trader.calls if c[0] == "market"], [])

    def test_limit_entry_uses_passive_price_and_fills(self):
        broker = LiveBroker(
            self.ledger, FEES, self.trader, max_notional_usd=20.0, environment="testnet",
            spec_source=StubSpecSource(), entry_order_type="limit",
        )
        pos = broker.open_position(
            bot="pipeline", symbol="SOLUSDT", side="long", qty=0.1, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=3, ts=1_000,
            book={"bid": 99.9, "ask": 100.1, "mid": 100.0, "spread_bps": 2.0},
        )
        limit_call = next(c for c in self.trader.calls if c[0] == "limit")
        self.assertAlmostEqual(limit_call[4], 99.9)  # buys at the bid (maker)
        self.assertAlmostEqual(pos.qty, 0.1)

    def test_protection_failure_flattens_and_refuses(self):
        self.trader.fail_stop = True
        with self.assertRaises(TradeError):
            self.open()
        self.assertIn("close", [c[0] for c in self.trader.calls])
        self.assertEqual(self.ledger.open_trades(), [])

    def test_lost_order_response_adopts_exchange_position(self):
        from paperdesk.binance_trade import TradeError

        self.trader.market_order = lambda *a, **k: (_ for _ in ()).throw(TradeError("no response: timed out"))
        self.trader._amt = 0.1  # the venue did fill it
        pos = self.open()
        self.assertAlmostEqual(pos.qty, 0.1)
        self.assertEqual(len(self.ledger.open_trades()), 1)

    def test_uses_executed_quantity(self):
        self.trader.executed = 0.05
        pos = self.open(qty=0.1)
        self.assertAlmostEqual(pos.qty, 0.05)


class TestManage(LiveCase):
    def test_uses_newest_closing_fill_not_oldest(self):
        pos = self.open()
        self.trader._amt = 0.0  # closed on the exchange
        closed = self.broker.manage({"SOLUSDT": 98.0}, ts=2_000)
        self.assertEqual(len(closed), 1)
        # newest close is 99.0; the oldest (95.0) must not be used
        self.assertAlmostEqual(closed[0]["exit"], 99.0 * (1 - 0.00015), places=6)

    def test_exchange_income_replaces_synthetic_pnl(self):
        pos = self.open()
        self.trader._amt = 0.0
        self.trader.income = lambda **kw: [
            {"symbol": "SOLUSDT", "incomeType": "REALIZED_PNL", "income": "1.0", "time": "2000"},
            {"symbol": "SOLUSDT", "incomeType": "COMMISSION", "income": "-0.1", "time": "2000"},
        ]
        closed = self.broker.manage({"SOLUSDT": 99.5}, ts=2_000)
        self.assertEqual(len(closed), 1)
        self.assertAlmostEqual(closed[0]["pnl"], 0.9, places=6)
        self.assertAlmostEqual(self.ledger.closed_trades(1)[0]["pnl"], 0.9, places=6)

    def test_exchange_flat_is_reconciled_as_closed(self):
        pos = self.open()
        self.trader._amt = 0.0  # protective order fired on the exchange
        closed = self.broker.manage({"SOLUSDT": 99.5}, ts=2_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "exchange_close")
        self.assertEqual(self.ledger.open_trades(), [])

    def test_time_stop_closes_on_exchange(self):
        self.open(ts=1_000, max_hold_min=60)
        closed = self.broker.manage({"SOLUSDT": 100.0}, ts=1_000 + 61 * 60_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "time_stop")
        self.assertIn("close", [c[0] for c in self.trader.calls])

    def test_profit_lock_moves_stop_above_entry_near_target(self):
        self.broker.profit_lock_after_r = 1.5
        self.broker.profit_lock_to_r = 0.25
        pos = self.open()
        self.broker.manage({"SOLUSDT": 101.1}, ts=2_000)  # above +1R -> breakeven
        self.assertAlmostEqual(pos.stop, 100.0, places=6)
        self.broker.manage({"SOLUSDT": 101.6}, ts=3_000)  # +1.6R -> lock +0.25R
        self.assertAlmostEqual(pos.stop, 100.25, places=6)

    def test_equity_comes_from_exchange_wallet(self):
        self.assertAlmostEqual(self.broker.equity({}), 15.0)


class TestPreflight(unittest.TestCase):
    def test_missing_keys_fails(self):
        from paperdesk.live import preflight

        with patch.dict(
            os.environ,
            {"BINANCE_TESTNET_API_KEY": "", "BINANCE_TESTNET_API_SECRET": "", "BINANCE_API_KEY": "", "BINANCE_API_SECRET": ""},
        ):
            ok, checks = preflight({"live": {"max_notional_usd": 20}}, "testnet")
        self.assertFalse(ok)
        self.assertIn("credentials", [c.name for c in checks])

    def test_bad_environment_fails(self):
        from paperdesk.live import preflight

        ok, checks = preflight({"live": {}}, "mainnet")
        self.assertFalse(ok)
        self.assertEqual(checks[0].name, "environment")


class TestHostClassification(unittest.TestCase):
    def test_demo_host_is_not_live(self):
        from paperdesk.binance_trade import BinanceTrader

        # demo-fapi.binance.com ends with fapi.binance.com; must not count as live
        self.assertEqual(BinanceTrader("k", "s", base_url="https://demo-fapi.binance.com").environment, "testnet")
        self.assertEqual(BinanceTrader("k", "s", base_url="https://fapi.binance.com").environment, "live")

    def test_default_testnet_host_is_demo_fapi(self):
        from paperdesk.live import _env

        self.assertEqual(_env({}, "testnet"), "https://demo-fapi.binance.com")


class TestConfirmGate(unittest.TestCase):
    def test_wrong_phrase_refuses_before_any_network(self):
        from paperdesk.live import LiveRefused, build_live_desk

        cfg = {"live": {"confirm_phrase": "I ACCEPT THE RISK"}}
        with self.assertRaises(LiveRefused):
            build_live_desk(cfg, "testnet", "yes")

    def test_empty_phrase_refuses(self):
        from paperdesk.live import LiveRefused, build_live_desk

        with self.assertRaises(LiveRefused):
            build_live_desk({"live": {"confirm_phrase": ""}}, "testnet", "")


if __name__ == "__main__":
    unittest.main()
