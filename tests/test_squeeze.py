import math
import unittest

from paperdesk.exchange import Candle
from paperdesk.squeeze import squeeze_setup
from paperdesk.util import interval_ms


def _series():
    im = interval_ms("8h")
    closes = []
    for i in range(120):
        closes.append(100 + 3.0 * math.sin(i / 2.0))
    for i in range(19):
        closes.append(100 + 0.05 * math.sin(i / 2.0))
    closes.append(104.0)  # breakout above the tight 20-bar range
    candles = []
    prev = closes[0]
    for i, c in enumerate(closes):
        volatile = i < 120
        spread = 0.5 if volatile else 0.1
        hi = max(prev, c) + spread
        lo = min(prev, c) - spread
        if i == len(closes) - 1:
            hi = 104.2
            lo = 100.0
        candles.append(Candle(open_ms=i * im, close_ms=(i + 1) * im - 1, open=prev, high=hi, low=lo, close=c, volume=100.0))
        prev = c
    return candles


class TestSqueeze(unittest.TestCase):
    def test_squeeze_breakout_long(self):
        setup = squeeze_setup(_series())
        self.assertIsNotNone(setup)
        self.assertEqual(setup["side"], "long")
        self.assertLessEqual(setup["bw_rank"], 0.25)
        self.assertLessEqual(setup["atr_rank"], 0.35)
        self.assertGreater(setup["stop_pct"], 0.3)
        self.assertAlmostEqual(setup["take_pct"], setup["stop_pct"] * 2.0, places=1)

    def test_no_breakout_returns_none(self):
        cs = _series()
        last = cs[-1]
        cs[-1] = Candle(open_ms=last.open_ms, close_ms=last.close_ms, open=last.open, high=100.1, low=99.9, close=100.0, volume=100.0)
        self.assertIsNone(squeeze_setup(cs))

    def test_insufficient_history_returns_none(self):
        self.assertIsNone(squeeze_setup(_series()[:100]))


if __name__ == "__main__":
    unittest.main()
