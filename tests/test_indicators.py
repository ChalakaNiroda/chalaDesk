import unittest

from chaladesk.exchange import Candle
from chaladesk.indicators import atr, atr_pct, donchian, ema, rsi, sma, zscore


def make_candles(closes, spread=1.0):
    out = []
    for i, c in enumerate(closes):
        out.append(
            Candle(
                open_ms=i * 60_000,
                close_ms=(i + 1) * 60_000 - 1,
                open=c,
                high=c + spread,
                low=c - spread,
                close=c,
                volume=100 + i,
            )
        )
    return out


class TestIndicators(unittest.TestCase):
    def test_sma(self):
        self.assertAlmostEqual(sma([1, 2, 3, 4, 5], 5), 3.0)
        self.assertIsNone(sma([1, 2], 5))

    def test_ema_trends_toward_last_price(self):
        values = [float(i) for i in range(1, 60)]
        e = ema(values, 10)
        self.assertIsNotNone(e)
        self.assertGreater(e, 40)
        self.assertLess(e, 59)

    def test_ema_flat_series_equals_value(self):
        self.assertAlmostEqual(ema([7.0] * 50, 12), 7.0)

    def test_rsi_extremes(self):
        up = [float(i) for i in range(1, 40)]
        down = [float(40 - i) for i in range(1, 40)]
        self.assertGreater(rsi(up), 95)
        self.assertLess(rsi(down), 5)
        self.assertIsNone(rsi([1, 2, 3]))

    def test_atr_positive_and_scales(self):
        candles = make_candles([100 + i for i in range(40)], spread=2.0)
        a = atr(candles, 14)
        self.assertIsNotNone(a)
        self.assertGreater(a, 0)
        self.assertAlmostEqual(a, 4.0, places=6)  # high-low = 4, no gaps
        self.assertIsNotNone(atr_pct(candles, 14))

    def test_donchian_excludes_last_bar(self):
        candles = make_candles([10, 11, 12, 100], spread=0.5)
        hi, lo = donchian(candles, 2)
        self.assertAlmostEqual(hi, 12.5)
        self.assertAlmostEqual(lo, 10.5)

    def test_zscore(self):
        self.assertAlmostEqual(zscore(3, [1, 2, 3]), 1.2247, places=3)
        self.assertEqual(zscore(5, [5, 5, 5]), 0.0)


if __name__ == "__main__":
    unittest.main()
