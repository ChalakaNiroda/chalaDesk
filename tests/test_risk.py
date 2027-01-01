import unittest

from chaladesk.exchange import SymbolSpec
from chaladesk.risk import RiskEngine, size_position

SPEC = SymbolSpec(symbol="SOLUSDT", min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)
SOL_SPEC = SymbolSpec(symbol="XRPUSDT", min_notional=5.0, step=0.1, tick=0.0001, min_qty=0.0, max_qty=1e6)
BTC = SymbolSpec(symbol="BTCUSDT", min_notional=50.0, step=0.001, tick=0.1, min_qty=0.0, max_qty=1e6)


class TestSizing(unittest.TestCase):
    def test_fifteen_dollar_account(self):
        s = size_position(
            equity=15.0,
            free_margin=15.0,
            price=150.0,
            spec=SPEC,
            stop_pct=1.5,
            risk_pct=0.75,
            max_leverage=3,
        )
        self.assertTrue(s.ok, s.reason)
        self.assertAlmostEqual(s.risk_usd, 0.1125, places=6)
        self.assertAlmostEqual(s.notional, 7.5, places=6)
        self.assertAlmostEqual(s.qty, 0.05, places=6)
        self.assertEqual(s.leverage, 1)

    def test_min_notional_blocks_btc(self):
        s = size_position(
            equity=15.0,
            free_margin=15.0,
            price=60000.0,
            spec=BTC,
            stop_pct=1.0,
            risk_pct=0.75,
            max_leverage=3,
        )
        self.assertFalse(s.ok)
        self.assertIn("below_min_notional", s.reason)

    def test_bumps_to_exchange_minimum_when_inside_cap(self):
        # $13.82 equity, 1% risk, 3% stop => $4.61 risk-based notional, below the
        # $5 minimum. With a $6 cap the desk should trade the $5 minimum instead
        # of silently skipping every signal (this is the "no trades" bug).
        s = size_position(
            equity=13.82,
            free_margin=13.82,
            price=0.7364,
            spec=SOL_SPEC,  # step 0.1 for XRP-like geometry
            stop_pct=3.0,
            risk_pct=1.0,
            max_leverage=3,
            max_notional_usd=6.0,
        )
        self.assertTrue(s.ok, s.reason)
        self.assertGreaterEqual(s.notional, 5.0 - 1e-9)
        self.assertLessEqual(s.notional, 6.0 + 1e-9)

    def test_min_notional_rounding_allowed_when_risk_fits(self):
        # PAXG-like geometry: one lot (~$3.54) is under the $5 minimum, two
        # lots (~$7.07) exceed the $6 cap, but the risk at a 1.08% stop is
        # only ~$0.076 -- inside the 0.75% budget. Allow the round-up.
        spec = SymbolSpec(symbol="PAXGUSDT", min_notional=5.0, step=0.001, tick=0.01, min_qty=0.0, max_qty=1e6)
        s = size_position(
            equity=13.13, free_margin=13.13, price=3535.0, spec=spec, stop_pct=1.08,
            risk_pct=0.75, max_leverage=3, max_notional_usd=6.0,
        )
        self.assertTrue(s.ok, s.reason)
        self.assertGreaterEqual(s.notional, 5.0 - 1e-9)
        self.assertLessEqual(s.notional, 7.5 + 1e-6)

    def test_min_notional_rounding_rejected_when_risk_too_high(self):
        # NEAR-like geometry: two lots ~$7.08, but a 7.2% stop risks ~$0.51,
        # far above the 0.75% budget (~$0.10). Still reject.
        spec = SymbolSpec(symbol="NEARUSDT", min_notional=5.0, step=2.0, tick=0.01, min_qty=0.0, max_qty=1e6)
        s = size_position(
            equity=13.13, free_margin=13.13, price=1.77, spec=spec, stop_pct=7.2,
            risk_pct=0.75, max_leverage=3, max_notional_usd=6.0,
        )
        self.assertFalse(s.ok)
        self.assertIn("min_notional_rounding_risk", s.reason)

    def test_never_exceeds_leverage_cap(self):
        s = size_position(
            equity=15.0,
            free_margin=15.0,
            price=150.0,
            spec=SPEC,
            stop_pct=0.2,
            risk_pct=1.0,
            max_leverage=2,
        )
        if s.ok:
            self.assertLessEqual(s.leverage, 2)
            self.assertLessEqual(s.notional, 15.0 * 2 * 0.95 + 1e-9)

    def test_no_free_margin(self):
        s = size_position(
            equity=15.0, free_margin=0.0, price=150.0, spec=SPEC, stop_pct=1.0, risk_pct=0.75, max_leverage=3
        )
        self.assertFalse(s.ok)
        self.assertEqual(s.reason, "no_free_margin")


class TestRiskEngine(unittest.TestCase):
    def setUp(self):
        self.engine = RiskEngine(
            {
                "max_positions": 2,
                "max_total_risk_pct": 3.0,
                "daily_loss_limit_pct": 5.0,
                "max_drawdown_pct": 15.0,
                "max_leverage": 3,
            }
        )

    def _eval(self, **kw):
        base = dict(
            equity=15.0,
            free_margin=15.0,
            price=150.0,
            spec=SPEC,
            stop_pct=1.5,
            risk_pct=0.75,
            leverage_cap=3,
            open_positions=0,
            open_risk_usd=0.0,
            today_pnl=0.0,
            day_start_equity=15.0,
            peak_equity=15.0,
        )
        base.update(kw)
        return self.engine.evaluate(**base)

    def test_allows_first_trade(self):
        self.assertTrue(self._eval().allowed)

    def test_equity_floor_pauses_entries(self):
        engine = RiskEngine({"max_positions": 2, "max_total_risk_pct": 3.0, "min_equity": 11.0})
        verdict = engine.evaluate(
            equity=10.0, free_margin=10.0, price=150.0, spec=SPEC, stop_pct=1.5, risk_pct=0.75,
            leverage_cap=3, open_positions=0, open_risk_usd=0.0, today_pnl=0.0,
            day_start_equity=10.0, peak_equity=10.0,
        )
        self.assertFalse(verdict.allowed)
        self.assertIn("equity_floor", verdict.reason)

    def test_daily_loss_limit(self):
        verdict = self._eval(today_pnl=-0.8)  # -5.33%
        self.assertFalse(verdict.allowed)
        self.assertIn("daily_loss_limit", verdict.reason)

    def test_max_positions(self):
        verdict = self._eval(open_positions=2)
        self.assertFalse(verdict.allowed)
        self.assertIn("max_positions", verdict.reason)

    def test_drawdown_limit(self):
        verdict = self._eval(equity=12.0, peak_equity=15.0, day_start_equity=12.0)
        self.assertFalse(verdict.allowed)
        self.assertIn("max_drawdown", verdict.reason)

    def test_portfolio_risk_cap(self):
        verdict = self._eval(open_risk_usd=0.44)
        self.assertFalse(verdict.allowed)
        self.assertIn("portfolio_risk", verdict.reason)

    def test_one_position_does_not_consume_three_slot_budget(self):
        # $13.3 account, VVV-like existing position ($0.511 actual risk = 3.85%),
        # 3 slots / 12% total budget, 4% per-position cap. A new 3.85% position
        # must still be allowed, so one bad trade cannot block other sleeves.
        spec = SymbolSpec(symbol="VVVUSDT", min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)
        engine = RiskEngine(
            {
                "max_positions": 3, "max_total_risk_pct": 12.0, "max_position_risk_pct": 4.0,
                "daily_loss_limit_pct": 5.0, "max_drawdown_pct": 30.0, "max_leverage": 3,
                "max_notional_usd": 6.0,
            }
        )
        verdict = engine.evaluate(
            equity=13.2982, free_margin=13.2982, price=36.5, spec=spec, stop_pct=10.0, risk_pct=0.75,
            leverage_cap=3, open_positions=1, open_risk_usd=0.5114, today_pnl=0.0,
            day_start_equity=13.2982, peak_equity=13.5,
        )
        self.assertTrue(verdict.allowed, verdict.reason)

    def test_position_risk_cap_rejects_oversized_single_trade(self):
        spec = SymbolSpec(symbol="HIGHUSDT", min_notional=5.0, step=1.0, tick=0.01, min_qty=0.0, max_qty=1e6)
        engine = RiskEngine(
            {
                "max_positions": 3, "max_total_risk_pct": 12.0, "max_position_risk_pct": 4.0,
                "max_notional_usd": 6.0, "max_leverage": 3,
            }
        )
        verdict = engine.evaluate(
            equity=13.3, free_margin=13.3, price=1.77, spec=spec, stop_pct=20.0, risk_pct=0.75,
            leverage_cap=3, open_positions=0, open_risk_usd=0.0, today_pnl=0.0,
            day_start_equity=13.3, peak_equity=13.3,
        )
        self.assertFalse(verdict.allowed)
        self.assertIn("position_risk", verdict.reason)

    def test_cooldown(self):
        verdict = self._eval(cooldown_until=10_000, now_ms=5_000)
        self.assertFalse(verdict.allowed)
        self.assertIn("cooldown", verdict.reason)


if __name__ == "__main__":
    unittest.main()
