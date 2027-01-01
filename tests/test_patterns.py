import unittest

from chaladesk.exchange import Candle
from chaladesk.patterns import hammer_setup, rsi_bottom_setup


def C(o, h, l, c, v=100.0):
    return Candle(open_ms=0, close_ms=0, open=o, high=h, low=l, close=c, volume=v)


def rising(n, step=0.3, start=100.0):
    out = []
    for i in range(n):
        c = start + i * step
        out.append(C(c - 0.1, c + 0.2, c - 0.2, c))
    return out


class TestHammer(unittest.TestCase):
    def test_detects_pullback_hammer_in_uptrend(self):
        bars = rising(60)
        bars += [C(117.2, 117.8, 116.4, 117.4), C(116.8, 117.4, 116.0, 117.0)]
        bars.append(C(116.8, 117.4, 112.0, 117.1, 200.0))
        s = hammer_setup(bars)
        self.assertIsNotNone(s)
        self.assertEqual(s["side"], "long")
        self.assertGreater(s["wick_ratio"], 1.5)
        self.assertGreater(s["stop_pct"], 0.5)
        self.assertAlmostEqual(s["take_pct"], 2.0 * s["stop_pct"], places=3)

    def test_rejects_hammer_without_prior_uptrend(self):
        bars = rising(60)
        bars += [C(100.2, 100.8, 99.4, 100.4), C(99.8, 100.4, 99.0, 100.0)]
        bars.append(C(99.8, 100.4, 96.0, 100.1, 200.0))
        self.assertIsNone(hammer_setup(bars))


class TestRsiBottom(unittest.TestCase):
    def test_detects_oversold_reversal(self):
        bars = [C(100.0, 100.5, 99.5, 100.0) for _ in range(20)]
        for i in range(38):
            c = 100.0 - 0.9 * (i + 1)
            bars.append(C(c + 0.3, c + 0.5, c - 0.2, c))
        c = bars[-1].close
        bars.append(C(c, c + 0.3, c - 0.4, c - 0.2))
        c = bars[-1].close
        bars.append(C(c - 0.2, c + 0.5, c - 0.3, c + 0.4))
        s = rsi_bottom_setup(bars)
        self.assertIsNotNone(s)
        self.assertEqual(s["side"], "long")
        self.assertLess(s["rsi"], 25.0)
        self.assertAlmostEqual(s["take_pct"], 1.5 * s["stop_pct"], places=3)

    def test_rejects_when_not_oversold(self):
        bars = rising(60)
        self.assertIsNone(rsi_bottom_setup(bars))


if __name__ == "__main__":
    unittest.main()
