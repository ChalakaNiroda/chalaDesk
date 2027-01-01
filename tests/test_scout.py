import unittest

from paperdesk.agents import Scout
from paperdesk.exchange import BinanceFutures, SymbolSpec
from tests.test_indicators import make_candles


class FakeScanExchange:
    """Two symbols: one big mover, one big-volume major with a tiny move."""

    def __init__(self):
        self.specs = {
            "MOVERUSDT": (10_000_000.0, 2.0),
            "BIGVOLUSDT": (90_000_000.0, 0.1),
        }
        self.books: list[str] = []

    def all_24h_tickers(self):
        return [
            {"symbol": sym, "quoteVolume": str(qv), "priceChangePercent": str(chg)}
            for sym, (qv, chg) in self.specs.items()
        ]

    def closed_klines(self, symbol, interval, limit):
        move = self.specs[symbol][1]
        closes = [100.0] * 40 + [100.0 * (1 + move / 100.0)]
        return make_candles(closes, spread=0.5)

    def book_ticker(self, symbol):
        self.books.append(symbol)
        return {"bid": 99.9, "ask": 100.1, "mid": 100.0, "spread_bps": 2.0}

    def symbol_spec(self, symbol):
        return SymbolSpec(symbol=symbol, min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)


CFG = {
    "min_quote_volume": 5_000_000,
    "min_move_pct": 1.5,
    "min_volume_z": 99.0,  # isolate the move filter
    "shortlist": 1,
    "universe_top_volume": 1,
    "max_evaluations": 2,
    "max_candidates": 2,
    "klines_limit": 60,
}


class TestScoutCoverage(unittest.TestCase):
    def test_scans_both_movers_and_top_volume(self):
        ex = FakeScanExchange()
        scout = Scout(ex, CFG)
        cands = scout.scan(now=10**15)
        # both symbols were inspected, not only the biggest mover
        self.assertEqual(sorted(ex.books), ["BIGVOLUSDT", "MOVERUSDT"])
        # only the mover clears the move threshold
        self.assertEqual([c.symbol for c in cands], ["MOVERUSDT"])

    def test_cooldown_skips_symbol(self):
        ex = FakeScanExchange()
        scout = Scout(ex, CFG)
        cands = scout.scan(now=1_000, cooldown={"MOVERUSDT": 5_000})
        self.assertEqual(cands, [])

    def test_excluded_symbol_is_never_fetched(self):
        ex = FakeScanExchange()
        scout = Scout(ex, CFG)
        scout.scan(exclude={"MOVERUSDT"}, now=10**15)
        self.assertNotIn("MOVERUSDT", ex.books)


class TestWeightAccounting(unittest.TestCase):
    def test_costs_match_binance_schedule(self):
        ex = BinanceFutures()
        self.assertEqual(ex._cost("/fapi/v1/ticker/24hr", None), 40)
        self.assertEqual(ex._cost("/fapi/v1/ticker/24hr", {"symbol": "BTCUSDT"}), 1)
        self.assertEqual(ex._cost("/fapi/v1/klines", {"limit": 60}), 1)
        self.assertEqual(ex._cost("/fapi/v1/klines", {"limit": 300}), 2)
        self.assertEqual(ex._cost("/fapi/v1/klines", {"limit": 1500}), 5)
        self.assertEqual(ex._cost("/fapi/v1/bookTicker", {"symbol": "X"}), 2)

    def test_weight_accumulates(self):
        ex = BinanceFutures()
        ex._add_weight(40)
        ex._add_weight(2)
        self.assertEqual(ex.used_weight, 42)


if __name__ == "__main__":
    unittest.main()
