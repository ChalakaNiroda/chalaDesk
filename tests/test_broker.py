import shutil
import unittest
import uuid
from pathlib import Path

from chaladesk.broker import PaperBroker
from chaladesk.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
FEES = {"taker_bps": 5.0, "maker_bps": 2.0, "slippage_bps": 1.5}


class BrokerCase(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"test-{uuid.uuid4().hex[:10]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.dir / "test.db")
        self.broker = PaperBroker(self.ledger, FEES, 100.0)

    def tearDown(self):
        self.ledger.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class TestBroker(BrokerCase):
    def test_entry_slippage_and_fee(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        self.assertAlmostEqual(pos.entry, 100.0 * 1.00015, places=8)
        self.assertAlmostEqual(pos.stop, pos.entry * 0.99, places=8)
        self.assertAlmostEqual(pos.take, pos.entry * 1.02, places=8)
        expected_fee = pos.notional * 0.0005
        self.assertAlmostEqual(pos.entry_fee, expected_fee, places=8)
        self.assertAlmostEqual(self.broker.balance, 100.0 - expected_fee, places=8)

    def test_round_trip_pnl_matches_manual_math(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        trade = self.broker.close_position(pos, mark=102.0, reason="manual", ts=2_000)
        exit_px = 102.0 * (1 - 0.00015)
        gross = exit_px - pos.entry
        exit_fee = exit_px * 0.0005
        expected = gross - pos.entry_fee - exit_fee
        self.assertAlmostEqual(trade["pnl"], expected, places=8)
        self.assertAlmostEqual(self.broker.balance, 100.0 + expected, places=8)
        self.assertEqual(self.broker.positions, {})

    def test_short_pnl_is_inverted(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="short", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        self.assertAlmostEqual(pos.entry, 100.0 * (1 - 0.00015), places=8)
        trade = self.broker.close_position(pos, mark=98.0, reason="take", ts=2_000)
        self.assertGreater(trade["pnl"], 0)

    def test_stop_is_hit_before_target(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        closed = self.broker.manage({"SOLUSDT": 98.0}, ts=2_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "stop")
        self.assertLess(closed[0]["pnl"], 0)
        self.assertAlmostEqual(closed[0]["exit"], pos.stop * (1 - 0.00015), places=8)

    def test_unrealized_and_free_margin(self):
        self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=2.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        marks = {"SOLUSDT": 101.0}
        pos = list(self.broker.positions.values())[0]
        self.assertAlmostEqual(self.broker.unrealized(marks), (101.0 - pos.entry) * 2.0, places=8)
        self.assertAlmostEqual(self.broker.used_margin(), pos.notional / 2, places=8)
        self.assertGreater(self.broker.free_margin(marks), 0)

    def test_liquidation_guard(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=50.0, take_pct=100.0, leverage=10, ts=1_000,
        )
        closed = self.broker.manage({"SOLUSDT": 90.0}, ts=2_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "liquidation_guard")

    def test_time_stop_closes_stale_position(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000, max_hold_min=60,
        )
        self.assertEqual(pos.max_hold_min, 60)
        # 61 minutes later, price unchanged: the thesis is stale, close it
        closed = self.broker.manage({"SOLUSDT": 100.0}, ts=1_000 + 61 * 60_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "time_stop")

    def test_zero_horizon_never_time_stops(self):
        self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000, max_hold_min=0,
        )
        closed = self.broker.manage({"SOLUSDT": 100.0}, ts=1_000 + 10 * 86_400_000)
        self.assertEqual(closed, [])

    def test_trade_metadata_survives_restart(self):
        self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
            max_hold_min=30, strategy="pipeline", thesis="news + chart",
        )
        revived = PaperBroker(self.ledger, FEES, 100.0)
        pos = next(iter(revived.positions.values()))
        self.assertEqual(pos.max_hold_min, 30)
        self.assertEqual(pos.strategy, "pipeline")
        self.assertIn("chart", pos.thesis)

    def test_trailing_stop_locks_profit_after_1_5r(self):
        broker = PaperBroker(self.ledger, FEES, 100.0, trailing_stop_pct=1.0, trailing_after_r=1.5)
        pos = broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=10.0, leverage=2, ts=1_000,
        )
        broker.manage({"SOLUSDT": 103.0}, ts=2_000)  # ~3R -> trail to 101.97
        self.assertGreater(pos.stop, 101.0)
        self.assertAlmostEqual(pos.stop, 103.0 * 0.99, places=6)
        closed = broker.manage({"SOLUSDT": 101.9}, ts=3_000)
        self.assertEqual(len(closed), 1)
        self.assertGreater(closed[0]["pnl"], 0)

    def test_profitable_position_extends_at_horizon(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000, max_hold_min=60,
        )
        # +1.2R at the horizon: extend instead of banking a small win
        closed = self.broker.manage({"SOLUSDT": 101.2}, ts=1_000 + 61 * 60_000)
        self.assertEqual(closed, [])
        self.assertTrue(pos.extended)
        self.assertEqual(pos.max_hold_min, 120)
        # a second expiry is final
        closed = self.broker.manage({"SOLUSDT": 101.2}, ts=1_000 + 122 * 60_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "time_stop")

    def test_losing_position_time_stops_at_horizon(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000, max_hold_min=60,
        )
        closed = self.broker.manage({"SOLUSDT": 99.5}, ts=1_000 + 61 * 60_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "time_stop")
        self.assertFalse(pos.extended)

    def test_stop_moves_to_breakeven_at_one_r(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=5.0, leverage=2, ts=1_000, max_hold_min=0,
        )
        # +1.2R: stop should move to entry
        self.broker.manage({"SOLUSDT": 101.3}, ts=2_000)
        self.assertTrue(pos.breakeven_done)
        self.assertAlmostEqual(pos.stop, pos.entry, places=8)
        # price falls back to entry: exit near flat (fees only), not -1R
        closed = self.broker.manage({"SOLUSDT": 100.0}, ts=3_000)
        self.assertEqual(len(closed), 1)
        self.assertGreater(closed[0]["pnl"], -0.2)  # ~ -0.11 in fees vs ~ -1.1 at the old stop

    def test_no_breakeven_before_one_r(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=5.0, leverage=2, ts=1_000,
        )
        self.broker.manage({"SOLUSDT": 100.6}, ts=2_000)  # +0.6R
        self.assertFalse(pos.breakeven_done)

    def test_ledger_reports_after_close(self):
        pos = self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        self.broker.close_position(pos, mark=103.0, reason="manual", ts=2_000)
        stats = self.ledger.stats()
        self.assertEqual(stats["trades"], 1)
        self.assertEqual(stats["wins"], 1)
        self.assertEqual(len(self.ledger.open_trades()), 0)

    def test_state_survives_restart(self):
        self.broker.open_position(
            bot="b1", symbol="SOLUSDT", side="long", qty=1.0, ref_price=100.0,
            stop_pct=1.0, take_pct=2.0, leverage=2, ts=1_000,
        )
        balance = self.broker.balance
        revived = PaperBroker(self.ledger, FEES, 100.0)
        self.assertAlmostEqual(revived.balance, balance, places=8)
        self.assertEqual(len(revived.positions), 1)


if __name__ == "__main__":
    unittest.main()
