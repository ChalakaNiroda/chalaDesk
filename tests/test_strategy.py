import unittest

from paperdesk.strategy import (
    Decision,
    build_snapshot,
    extract_json,
    parse_decision,
    rule_decision,
    validate,
)
from tests.test_indicators import make_candles

RISK = {
    "min_confidence": 0.55,
    "max_spread_bps": 6.0,
    "min_atr_pct": 0.25,
    "max_atr_pct": 5.0,
}


def snap(**kw):
    base = {
        "price": 100.0,
        "ema9": 101.0,
        "ema50": 99.0,
        "ema50_slope": 0.02,
        "atr_pct": 1.0,
        "spread_bps": 1.5,
        "rsi14": 55.0,
        "range_pos": 0.6,
        "ret24_pct": 1.0,
    }
    base.update(kw)
    return base


class TestParsing(unittest.TestCase):
    def test_plain_json(self):
        d = parse_decision('{"action":"long","confidence":0.7,"stop_pct":1.2,"take_pct":2.4,"reason":"ok"}')
        self.assertEqual(d.action, "long")
        self.assertAlmostEqual(d.confidence, 0.7)
        self.assertTrue(d.is_trade)

    def test_fenced_json(self):
        text = '```json\n{"action":"short","confidence":0.8,"stop_pct":1.0,"take_pct":2.0,"reason":"x"}\n```'
        self.assertEqual(parse_decision(text).action, "short")

    def test_prose_around_json(self):
        text = 'Sure! Here is my decision:\n{"action":"flat","confidence":0.1,"reason":"unclear"}\nHope that helps.'
        self.assertEqual(parse_decision(text).action, "flat")

    def test_aliases(self):
        self.assertEqual(parse_decision('{"action":"BUY","confidence":0.9}').action, "long")
        self.assertEqual(parse_decision('{"action":"hold","confidence":0.9}').action, "flat")

    def test_clamps_absurd_numbers(self):
        d = parse_decision('{"action":"long","confidence":5,"stop_pct":99,"take_pct":-3}')
        self.assertEqual(d.confidence, 1.0)
        self.assertLessEqual(d.stop_pct, 6.0)
        self.assertGreaterEqual(d.take_pct, 0.1)

    def test_garbage_raises(self):
        for bad in ["", "no json here", '{"action":"moon"}', "[1,2,3]"]:
            with self.assertRaises(ValueError):
                parse_decision(bad)

    def test_extract_json_respects_strings(self):
        obj = extract_json('{"reason":"a } b","action":"flat"}')
        self.assertEqual(obj["action"], "flat")


class TestValidate(unittest.TestCase):
    def test_accepts_reasonable_long(self):
        ok, why = validate(Decision("long", 0.7, 1.2, 2.4, "x"), snap(), RISK)
        self.assertTrue(ok, why)

    def test_rejects_low_confidence(self):
        ok, why = validate(Decision("long", 0.4, 1.2, 2.4, "x"), snap(), RISK)
        self.assertFalse(ok)
        self.assertIn("low_confidence", why)

    def test_rejects_wide_spread(self):
        ok, why = validate(Decision("long", 0.9, 1.2, 2.4, "x"), snap(spread_bps=20.0), RISK)
        self.assertFalse(ok)
        self.assertIn("spread", why)

    def test_rejects_dead_market(self):
        ok, why = validate(Decision("long", 0.9, 1.2, 2.4, "x"), snap(atr_pct=0.05), RISK)
        self.assertFalse(ok)
        self.assertIn("dead_market", why)

    def test_rejects_bad_reward_risk(self):
        ok, why = validate(Decision("long", 0.9, 2.0, 1.0, "x"), snap(), RISK)
        self.assertFalse(ok)
        self.assertIn("reward_below_risk", why)

    def test_rejects_fighting_strong_trend(self):
        ok, why = validate(Decision("short", 0.9, 1.0, 2.0, "x"), snap(ema50_slope=0.5), RISK)
        self.assertFalse(ok)
        self.assertIn("against_strong_uptrend", why)

    def test_flat_never_trades(self):
        ok, why = validate(Decision("flat", 0.99, 1.0, 2.0, "x"), snap(), RISK)
        self.assertFalse(ok)
        self.assertEqual(why, "model_flat")


class TestSnapshotAndRules(unittest.TestCase):
    def test_snapshot_has_expected_fields(self):
        candles = make_candles([100 + i for i in range(120)], spread=1.0)
        s = build_snapshot(candles, symbol="SOLUSDT", interval="15m", style="trend", book={"spread_bps": 2.0})
        for key in ("price", "ema9", "ema21", "ema50", "rsi14", "atr_pct", "range_pos", "closes"):
            self.assertIn(key, s)
        self.assertEqual(len(s["closes"]), 8)
        self.assertEqual(s["spread_bps"], 2.0)

    def test_trend_rule_goes_long_in_uptrend(self):
        import math

        closes = [100 + 0.4 * i + 3.0 * math.sin(i / 2.5) for i in range(120)]
        candles = make_candles(closes, spread=0.4)
        s = build_snapshot(candles, symbol="SOLUSDT", interval="15m", style="trend")
        d = rule_decision(s, "trend")
        self.assertEqual(d.action, "long")
        self.assertGreater(d.take_pct, d.stop_pct)

    def test_trend_rule_avoids_vertical_overbought(self):
        closes = [100 + i for i in range(120)]  # RSI pins at 100: no pullbacks
        candles = make_candles(closes, spread=0.4)
        s = build_snapshot(candles, symbol="SOLUSDT", interval="15m", style="trend")
        self.assertEqual(rule_decision(s, "trend").action, "flat")

    def test_meanrev_rule_fades_oversold(self):
        closes = [100 - i * 0.6 for i in range(60)] + [60, 60, 60]
        candles = make_candles(closes, spread=0.3)
        s = build_snapshot(candles, symbol="XRPUSDT", interval="5m", style="meanrev")
        d = rule_decision(s, "meanrev")
        self.assertIn(d.action, ("long", "flat"))


if __name__ == "__main__":
    unittest.main()
