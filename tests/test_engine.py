import math
import shutil
import unittest
import uuid
from pathlib import Path

from paperdesk.config import load_config
from paperdesk.engine import Desk
from paperdesk.exchange import SymbolSpec
from tests.test_indicators import make_candles


class FakeExchange:
    """Same surface as BinanceFutures but deterministic and offline."""

    def __init__(self, prices: dict[str, float]):
        self.prices = prices

    def closed_klines(self, symbol, interval, limit):
        base = self.prices[symbol]
        closes = [base * (1 + 0.0008 * i + 0.005 * math.sin(i / 2.5)) for i in range(120)]
        return make_candles(closes, spread=base * 0.002)

    def mark_price(self, symbol):
        return {"mark": self.prices[symbol], "index": self.prices[symbol], "funding_rate": 0.0, "next_funding": 0}

    def book_ticker(self, symbol):
        p = self.prices[symbol]
        return {"bid": p * 0.9999, "ask": p * 1.0001, "mid": p, "spread_bps": 2.0}

    def symbol_spec(self, symbol):
        return SymbolSpec(symbol=symbol, min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)


def make_cfg(risk_pct=0.75, max_positions=1, symbols=("SOLUSDT", "BNBUSDT")):
    cfg = load_config()
    cfg["account"]["start_balance"] = 15.0
    cfg["risk"]["max_leverage"] = 3
    cfg["bots"] = [
        {
            "name": "bot_a",
            "enabled": True,
            "style": "trend",
            "interval": "15m",
            "symbols": list(symbols),
            "risk_pct": risk_pct,
            "max_leverage": 3,
            "max_positions": max_positions,
            "cooldown_min": 45,
            "use_llm": True,
        }
    ]
    return cfg


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(__file__).resolve().parent.parent / "runtime" / f"eng-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.desks = []

    def tearDown(self):
        for d in self.desks:
            try:
                d.ledger.close()
            except Exception:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def desk(self, cfg, prices):
        d = Desk(cfg, llm_mode="mock", ledger_path=self.dir / "desk.db")
        d.ex = FakeExchange(prices)
        self.desks.append(d)
        return d


class TestEngine(EngineCase):
    def test_respects_bot_max_positions(self):
        cfg = make_cfg(max_positions=1)
        desk = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        summary = desk.run_once(force=True)
        self.assertEqual(len(desk.broker.positions), 1)
        self.assertEqual(summary["entries"], 1)
        self.assertEqual(summary["decisions"], 1)  # second symbol is never evaluated

    def test_allows_two_when_configured(self):
        cfg = make_cfg(max_positions=2)
        desk = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk.run_once(force=True)
        self.assertEqual(len(desk.broker.positions), 2)
        self.assertTrue(all(p.bot == "bot_a" for p in desk.broker.positions.values()))

    def test_one_position_per_symbol_even_across_bots(self):
        cfg = make_cfg(max_positions=2)
        cfg["bots"].append(
            {
                "name": "bot_b",
                "enabled": True,
                "style": "trend",
                "interval": "15m",
                "symbols": ["SOLUSDT"],
                "risk_pct": 0.5,
                "max_leverage": 2,
                "max_positions": 1,
                "cooldown_min": 10,
                "use_llm": True,
            }
        )
        desk = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk.run_once(force=True)
        sol = [p for p in desk.broker.positions.values() if p.symbol == "SOLUSDT"]
        self.assertEqual(len(sol), 1)

    def test_equity_snapshot_and_decisions_logged(self):
        cfg = make_cfg()
        desk = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk.run_once(force=True)
        self.assertGreaterEqual(len(desk.ledger.equity_curve()), 1)
        decisions = desk.ledger.recent_decisions(5)
        self.assertTrue(decisions)
        self.assertTrue(any(d["accepted"] for d in decisions))

    def test_no_new_bar_means_no_new_decision(self):
        cfg = make_cfg()
        desk = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk.run_once(force=True)
        n_before = len(desk.ledger.recent_decisions(50))
        desk.run_once()  # same closed candle, not forced
        n_after = len(desk.ledger.recent_decisions(50))
        self.assertEqual(n_before, n_after)

    def test_restart_does_not_duplicate_position(self):
        cfg = make_cfg()
        desk1 = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk1.run_once(force=True)
        desk1.ledger.close()
        desk2 = self.desk(cfg, {"SOLUSDT": 100.0, "BNBUSDT": 500.0})
        desk2.run_once(force=True)
        self.assertEqual(len(desk2.broker.positions), 1)


if __name__ == "__main__":
    unittest.main()
