import json
import shutil
import unittest
import uuid
from collections import deque
from pathlib import Path

from paperdesk.config import load_config
from paperdesk.exchange import SymbolSpec
from paperdesk.llm import LLMError
from paperdesk.news import Headline, NewsBundle
from paperdesk.pipeline import PipelineDesk
from tests.test_indicators import make_candles

ROOT = Path(__file__).resolve().parent.parent


class ScriptedLLM:
    """Returns canned JSON per role and records which roles were asked."""

    available = True
    models = ["test/model"]

    def __init__(self, responses):
        self.responses = responses
        self.calls = deque()
        self.roles = []

    def ask_json(self, messages, max_tokens=None, model=None, thinking=None):
        self.calls.append(1)
        system = messages[0]["content"]
        if "NEWS desk" in system:
            role = "news"
        elif "CHART desk" in system:
            role = "chart"
        elif "SKEPTIC desk" in system:
            role = "skeptic"
        elif "PREDICTION desk" in system:
            role = "prediction"
        elif "BULL researcher" in system:
            role = "bull"
        elif "BEAR researcher" in system:
            role = "bear"
        else:
            role = "unknown"
        self.roles.append(role)
        out = self.responses.get(role, {})
        if isinstance(out, Exception):
            raise out
        return out

    def describe(self):
        return "scripted"


class StubFeed:
    def __init__(self, has_news=True):
        self.has_news = has_news
        self.queries = []

    def match(self, symbol, max_age_min=720):
        self.queries.append(symbol)
        if not self.has_news:
            return NewsBundle(symbol=symbol)
        return NewsBundle(
            symbol=symbol,
            headlines=[Headline("Bitcoin pumps on ETF news", "https://ex.com/a", 1795600000000, "stub")],
        )


class FakeExchange:
    def __init__(self, symbols=("SOLUSDT", "XRPUSDT"), move=1.8):
        self.prices = {s: 100.0 + 50 * i for i, s in enumerate(symbols)}
        self.symbols = list(symbols)
        self.move = move

    def all_24h_tickers(self):
        return [
            {"symbol": s, "quoteVolume": "50000000", "priceChangePercent": str(self.move)}
            for s in self.symbols
        ]

    def closed_klines(self, symbol, interval, limit):
        base = self.prices[symbol]
        closes = [base] * 40 + [base * (1 + self.move / 100.0)]
        return make_candles(closes, spread=base * 0.004)

    def book_ticker(self, symbol):
        p = self.prices[symbol]
        return {"bid": p * 0.9998, "ask": p * 1.0002, "mid": p, "spread_bps": 2.0}

    def mark_price(self, symbol):
        return {"mark": self.prices[symbol], "index": self.prices[symbol], "funding_rate": 0.0001, "next_funding": 0}

    def symbol_spec(self, symbol):
        return SymbolSpec(symbol=symbol, min_notional=5.0, step=0.01, tick=0.01, min_qty=0.0, max_qty=1e6)


def pipeline_cfg(**overrides):
    cfg = load_config()
    cfg["account"]["start_balance"] = 15.0
    cfg["pipeline"].update(
        {
            "enabled": True,
            "mode": "agents",
            "max_candidates": 1,
            "max_llm_calls_per_cycle": 9,
            "max_entry_drift_pct": 1000.0,
            "prediction_enabled": False,
            "prediction_mode": "soft",
            "model_gate": {"enabled": False},
            "max_correlation": 2.0,
            "candidate_cooldown_min": 90,
            "risk_pct": 0.75,
            "max_hold_min": 240,
            "min_chart_confidence": 0.5,
            "news_feeds": [],
        }
    )
    cfg["pipeline"].update(overrides)
    return cfg


GOOD = {
    "news": {"catalyst": "yes", "direction": "bullish", "summary": "ETF inflows"},
    "chart": {"side": "long", "stop_pct": 1.0, "take_pct": 2.2, "confidence": 0.7, "reason": "breakout"},
    "skeptic": {"verdict": "BUY", "argument": "move is fresh, RR ok", "confidence": 0.8},
    "prediction": {"direction": "long", "probability": 0.8, "reason": "trend and news align"},
    "bull": {"case": "trend and momentum support the entry", "confidence": 0.7, "key_risks": ["late move"]},
    "bear": {"case": "price may be exhausted after the move", "confidence": 0.4, "key_risks": ["reversal"]},
}


class PipelineCase(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"pipe-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.desks = []

    def tearDown(self):
        for d in self.desks:
            try:
                d.ledger.close()
            except Exception:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, responses=None, news=True, **cfg_overrides):
        cfg = pipeline_cfg(**cfg_overrides)
        llm = ScriptedLLM(responses or GOOD)
        feed = StubFeed(news)
        desk = PipelineDesk(
            cfg,
            llm=llm,
            ex=FakeExchange(),
            news_feed=feed,
            ledger_path=self.dir / "desk.db",
        )
        self.desks.append(desk)
        return desk, llm, feed


class TestPipelineHappyPath(PipelineCase):
    def test_full_chain_opens_a_position(self):
        desk, llm, feed = self.make()
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)
        pos = next(iter(desk.broker.positions.values()))
        self.assertEqual(pos.side, "long")
        self.assertEqual(pos.strategy, "pipeline")
        self.assertEqual(pos.max_hold_min, 240)
        self.assertIn("ETF inflows", pos.thesis)
        # all three model roles were consulted
        self.assertEqual(llm.roles, ["news", "chart", "skeptic"])
        decision = desk.ledger.recent_decisions(3)[0]
        self.assertEqual(decision["bot"], "pipeline")
        self.assertEqual(decision["accepted"], 1)

    def test_news_without_headlines_skips_news_call(self):
        desk, llm, feed = self.make(news=False)
        desk.run_once(now=1795600000000)
        self.assertNotIn("news", llm.roles)
        self.assertEqual(llm.roles, ["chart", "skeptic"])

    def test_skeptic_veto_blocks_entry(self):
        responses = dict(GOOD, skeptic={"verdict": "SKIP", "argument": "move already gone", "confidence": 0.9})
        desk, _, _ = self.make(responses)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("skeptic_skip", summary["skipped"])
        decision = desk.ledger.recent_decisions(3)[0]
        self.assertEqual(decision["accepted"], 0)
        self.assertIn("skeptic", decision["reject_reason"])

    def test_chart_reward_risk_is_repaired_not_rejected(self):
        responses = dict(GOOD, chart={"side": "long", "stop_pct": 2.0, "take_pct": 2.2, "confidence": 0.9, "reason": "x"})
        desk, llm, _ = self.make(responses)
        desk.run_once(now=1795600000000)
        # take is lifted to 1.8x stop in code, so the idea is tradable instead of dying
        self.assertIn("skeptic", llm.roles)
        decision = desk.ledger.recent_decisions(3)[0]
        self.assertGreaterEqual(decision["take_pct"], 1.8 * decision["stop_pct"] - 1e-9)

    def test_chart_flat_is_skipped(self):
        responses = dict(GOOD, chart={"side": "flat", "stop_pct": 1.0, "take_pct": 2.0, "confidence": 0.9, "reason": "x"})
        desk, _, _ = self.make(responses)
        summary = desk.run_once(now=1795600000000)
        self.assertIn("chart_flat", summary["skipped"])

    def test_chart_llm_failure_is_contained(self):
        responses = dict(GOOD, chart=LLMError("all models failed"))
        desk, _, _ = self.make(responses)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("chart_failed", summary["skipped"])


class TestPipelineGuards(PipelineCase):
    def test_cooldown_blocks_rescan(self):
        desk, _, feed = self.make()
        now = 1795600000000
        desk.run_once(now=now)
        processed = feed.queries[-1]
        feed.queries.clear()
        summary = desk.run_once(now=now + 60_000)
        # the symbol we just traded is cooling down and must not be rescanned
        self.assertNotIn(processed, summary["candidates"])
        self.assertNotIn(processed, feed.queries)

    def test_existing_position_symbol_is_excluded(self):
        desk, _, _ = self.make()
        now = 1795600000000
        desk.run_once(now=now)
        # a second cycle right after cooldown expiry must still skip the held symbol
        desk.ledger.set_meta("pipe_cd:SOLUSDT", "0")
        desk.ledger.set_meta("pipe_cd:XRPUSDT", "0")
        summary = desk.run_once(now=now + 3_600_000)
        self.assertNotIn("SOLUSDT", summary["candidates"])

    def test_manage_positions_closes_stop_between_scans(self):
        desk, _, _ = self.make()
        now = 1795600000000
        desk.run_once(now=now)
        pos = next(iter(desk.broker.positions.values()))
        desk.ex.prices[pos.symbol] = pos.stop * 0.99  # breach the stop
        closed = desk.manage_positions(now + 30_000)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["reason"], "stop")

    def test_two_losses_block_symbol_for_a_day(self):
        desk, _, _ = self.make()
        now = 1795600000000
        sym = "SOLUSDT"
        desk.ledger.set_meta(f"pipe_losses:{sym}", "1")  # one prior loss
        # simulate a losing close through the risk path
        desk.broker.manage = lambda *a, **k: [
            {"bot": "pipeline", "symbol": sym, "side": "long", "pnl": -0.5, "reason": "stop"}
        ]
        desk._apply_risk({}, {}, {}, now)
        until = desk.ledger.get_float(f"pipe_cd:{sym}")
        self.assertGreaterEqual(until, now + 1440 * 60_000)

    def test_close_sets_reentry_cooldown(self):
        desk, _, _ = self.make()
        now = 1795600000000
        desk.run_once(now=now)
        pos = next(iter(desk.broker.positions.values()))
        desk.ex.prices[pos.symbol] = pos.stop * 0.99  # stop it out
        desk.manage_positions(now + 60_000)
        until = desk.ledger.get_float(f"pipe_cd:{pos.symbol}")
        self.assertGreaterEqual(until, now + 180 * 60_000)

    def test_manage_positions_is_noop_without_positions(self):
        desk, _, _ = self.make()
        self.assertEqual(desk.manage_positions(1795600000000), [])

    def test_against_trend_entry_is_blocked(self):
        from paperdesk.agents import Candidate, Proposal

        desk, _, _ = self.make()
        cand = Candidate(
            symbol="XUSDT", price=105.0, move_pct=0.5, change_24h=2.0, vol_z=2.0, atr_pct=1.5,
            snapshot={"spread_bps": 2.0, "ema50": 100.0, "ema50_slope": 0.05},
        )
        ok, why = desk._validate_proposal(
            Proposal(symbol="XUSDT", side="short", stop_pct=1.5, take_pct=3.0, confidence=0.8), cand
        )
        self.assertFalse(ok)
        self.assertEqual(why, "against_trend")

    def test_aligned_short_is_allowed(self):
        from paperdesk.agents import Candidate, Proposal

        desk, _, _ = self.make()
        cand = Candidate(
            symbol="XUSDT", price=90.0, move_pct=-1.0, change_24h=-1.0, vol_z=2.0, atr_pct=1.5,
            snapshot={"spread_bps": 2.0, "ema50": 95.0, "ema50_slope": -0.05},
        )
        ok, why = desk._validate_proposal(
            Proposal(symbol="XUSDT", side="short", stop_pct=1.5, take_pct=3.0, confidence=0.8), cand
        )
        self.assertTrue(ok, why)

    def test_counter_move_is_blocked(self):
        from paperdesk.agents import Candidate, Proposal

        desk, _, _ = self.make()
        cand = Candidate(
            symbol="XUSDT", price=100.0, move_pct=-5.0, change_24h=2.0, vol_z=3.0,
            atr_pct=2.0, snapshot={"spread_bps": 2.0},
        )
        ok, why = desk._validate_proposal(Proposal(symbol="XUSDT", side="long", stop_pct=1.8, take_pct=3.2, confidence=0.8), cand)
        self.assertFalse(ok)
        self.assertEqual(why, "counter_move")

    def test_with_move_entry_is_allowed(self):
        from paperdesk.agents import Candidate, Proposal

        desk, _, _ = self.make()
        cand = Candidate(
            symbol="XUSDT", price=100.0, move_pct=-5.0, change_24h=2.0, vol_z=3.0,
            atr_pct=2.0, snapshot={"spread_bps": 2.0},
        )
        ok, why = desk._validate_proposal(Proposal(symbol="XUSDT", side="short", stop_pct=1.8, take_pct=3.2, confidence=0.8), cand)
        self.assertTrue(ok, why)

    def test_untradable_symbol_is_skipped(self):
        desk, llm, _ = self.make()
        desk.broker.is_symbol_tradable = lambda symbol: False  # venue does not list it
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("symbol_not_on_venue", summary["skipped"])
        self.assertEqual(llm.roles, [])  # never spent a model call on it

    def test_order_rejection_does_not_abort_cycle(self):
        from paperdesk.binance_trade import TradeError

        desk, llm, _ = self.make()
        original = desk.broker.open_position

        def boom(**kw):
            raise TradeError('HTTP 400: {"code":-1121,"msg":"Invalid symbol."}')

        desk.broker.open_position = boom
        summary = desk.run_once(now=1795600000000)  # must not raise
        self.assertIn("order_rejected", summary["skipped"])
        self.assertEqual(len(desk.broker.positions), 0)
        desk.broker.open_position = original

    def test_entry_drift_blocks_stale_execution(self):
        desk, _, _ = self.make(max_entry_drift_pct=0.5)
        desk.ex.mark_price = lambda symbol: {"mark": desk.ex.prices[symbol] * 1.05, "index": 0, "funding_rate": 0, "next_funding": 0}
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("entry_drift", summary["skipped"])

    def test_correlation_filter_blocks_same_direction_stack(self):
        from paperdesk.agents import Candidate
        from tests.test_indicators import make_candles

        desk, _, _ = self.make(max_correlation=0.7)
        closes = [100.0] * 40 + [100.0 * 1.018]  # same return pattern as FakeExchange's SOLUSDT
        candles = make_candles(closes, spread=1.0)
        cand = Candidate(symbol="XRPUSDT", price=closes[-1], move_pct=1.0, change_24h=1.0, vol_z=1.0, atr_pct=1.5, candles=candles)
        desk.broker.open_position(bot="pipeline", symbol="SOLUSDT", side="long", qty=0.05, ref_price=100.0, stop_pct=1.0, take_pct=2.0, leverage=1, ts=1_000)
        blocked = desk._correlation_block(cand, "long")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked[0], "SOLUSDT")
        self.assertIsNone(desk._correlation_block(cand, "short"))  # opposite = hedged

    def test_correlation_filter_blocks_second_candidate(self):
        desk, _, _ = self.make(max_candidates=2, max_correlation=0.7)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)
        self.assertTrue(any(k.startswith("correlated_position") for k in summary["skipped"]))

    def test_rule_trend_mode_opens_from_rule(self):
        import math

        from paperdesk.exchange import Candle
        from paperdesk.util import interval_ms

        desk, llm, _ = self.make(mode="rule_trend", rule_symbols=["SOLUSDT"], rule_interval="4h", max_correlation=2.0)
        im = interval_ms("4h")
        candles = [
            Candle(i * im, (i + 1) * im - 1, c, c + 0.4, c - 0.4, c, 100.0 + i)
            for i, c in enumerate([100 + 0.4 * k + 3.0 * math.sin(k / 2.5) for k in range(120)])
        ]
        desk.ex.closed_klines = lambda symbol, interval, limit: candles
        summary = desk.run_once(now=120 * im)
        self.assertEqual(len(desk.broker.positions), 1)
        self.assertEqual(llm.roles, [])  # rule mode makes no model calls
        self.assertTrue(any(d["source"] == "rule" for d in desk.ledger.recent_decisions(3)))

    def test_prediction_gate_allows_confident_agreeing_trade(self):
        desk, llm, _ = self.make(prediction_enabled=True)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)
        self.assertIn("prediction", llm.roles)

    def test_prediction_gate_vetoes_low_probability(self):
        responses = dict(GOOD, prediction={"direction": "long", "probability": 0.2, "reason": "weak"})
        desk, _, _ = self.make(responses, prediction_enabled=True)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("prediction_veto", summary["skipped"])

    def test_prediction_gate_vetoes_disagreement(self):
        responses = dict(GOOD, prediction={"direction": "short", "probability": 0.9, "reason": "downside"})
        desk, _, _ = self.make(responses, prediction_enabled=True)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("prediction_veto", summary["skipped"])

    def test_rule_trend_skips_stop_inside_noise(self):
        import math

        from paperdesk.exchange import Candle
        from paperdesk.util import interval_ms

        desk, _, _ = self.make(mode="rule_trend", rule_symbols=["SOLUSDT"], rule_interval="4h", max_correlation=2.0)
        im = interval_ms("4h")
        candles = [
            Candle(i * im, (i + 1) * im - 1, c, c + 5.0, c - 5.0, c, 100.0 + i)
            for i, c in enumerate([100 + 0.4 * k + 3.0 * math.sin(k / 2.5) for k in range(120)])
        ]
        desk.ex.closed_klines = lambda symbol, interval, limit: candles
        summary = desk.run_once(now=120 * im)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("stop_inside_noise", summary["skipped"])

    def test_rule_trend_prediction_veto_blocks(self):
        import math

        from paperdesk.exchange import Candle
        from paperdesk.util import interval_ms

        responses = dict(GOOD, prediction={"direction": "short", "probability": 0.9, "reason": "bearish"})
        desk, llm, _ = self.make(responses, mode="rule_trend", rule_symbols=["SOLUSDT"], rule_interval="4h", max_correlation=2.0, prediction_enabled=True)
        im = interval_ms("4h")
        candles = [
            Candle(i * im, (i + 1) * im - 1, c, c + 0.4, c - 0.4, c, 100.0 + i)
            for i, c in enumerate([100 + 0.4 * k + 3.0 * math.sin(k / 2.5) for k in range(120)])
        ]
        desk.ex.closed_klines = lambda symbol, interval, limit: candles
        summary = desk.run_once(now=120 * im)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("prediction_veto", summary["skipped"])

    def test_prediction_threshold_is_payoff_aware(self):
        # 1.0% stop / 2.2% take => breakeven ~31%; 0.05 margin => floor 0.40.
        # A 0.42 forecast beats the bar even though it is far below 0.60.
        responses = dict(GOOD, prediction={"direction": "long", "probability": 0.42, "reason": "slight edge"})
        desk, _, _ = self.make(responses, prediction_enabled=True)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)

    def test_soft_prediction_allows_flat_signal_with_ok_probability(self):
        responses = dict(GOOD, prediction={"direction": "flat", "probability": 0.42, "reason": "mixed"})
        desk, _, _ = self.make(responses, prediction_enabled=True)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)

    def test_soft_prediction_vetoes_strong_opposite(self):
        responses = dict(GOOD, prediction={"direction": "short", "probability": 0.68, "reason": "bearish"})
        desk, _, _ = self.make(responses, prediction_enabled=True)
        summary = desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 0)
        self.assertIn("prediction_veto", summary["skipped"])

    def test_tournament_one_open_per_strategy_no_llm(self):
        import math

        from paperdesk.exchange import Candle
        from paperdesk.util import interval_ms

        sleeves = [
            {"name": "trend", "style": "trend", "interval": "4h", "symbols": ["SOLUSDT"], "max_positions": 1, "risk_pct": 1.0},
            {"name": "breakout", "style": "breakout", "interval": "4h", "symbols": ["LDOUSDT"], "max_positions": 1, "risk_pct": 1.0},
        ]
        desk, llm, _ = self.make(
            mode="tournament", rule_sleeves=sleeves, max_correlation=2.0,
            max_entry_drift_pct=1000.0, risk_pct=1.0, prediction_enabled=False,
        )
        im = interval_ms("4h")
        c1 = [Candle(i * im, (i + 1) * im - 1, c, c + 0.4, c - 0.4, c, 100.0 + i) for i, c in enumerate([100 + 0.4 * k + 3.0 * math.sin(k / 2.5) for k in range(120)])]
        c2 = [Candle(i * im, (i + 1) * im - 1, c, c + 0.4, c - 0.4, c, 150.0 + i) for i, c in enumerate([150 + 0.5 * k for k in range(120)])]
        desk.ex.closed_klines = lambda symbol, interval, limit: c1 if symbol == "SOLUSDT" else c2
        desk.ex.book_ticker = lambda symbol: {"bid": 0.0, "ask": 0.0, "mid": 0.0, "spread_bps": 2.0}
        desk.ex.mark_price = lambda symbol: {"mark": (c1[-1].close if symbol == "SOLUSDT" else c2[-1].close), "index": 0, "funding_rate": 0.0, "next_funding": 0}
        summary = desk.run_once(now=120 * im)
        counts = {}
        for pos in desk.broker.positions.values():
            counts[pos.strategy] = counts.get(pos.strategy, 0) + 1
        self.assertTrue(counts)
        self.assertTrue(all(v <= 1 for v in counts.values()))
        self.assertEqual(llm.roles, [])
        self.assertTrue(all(item.get("strategy") for item in summary["opened"]))

    def test_tournament_flat_signal_does_not_set_cooldown(self):
        from paperdesk.util import interval_ms

        sleeves = [
            {"name": "trend", "style": "trend", "interval": "4h", "symbols": ["SOLUSDT"], "max_positions": 1},
        ]
        desk, _, _ = self.make(mode="tournament", rule_sleeves=sleeves, max_entry_drift_pct=1000.0, prediction_enabled=False)
        im = interval_ms("4h")
        desk.ex.closed_klines = lambda symbol, interval, limit: make_candles([100.0] * 120, spread=0.4)
        summary = desk.run_once(now=120 * im)
        self.assertEqual(summary["opened"], [])
        # A flat/no-signal bar must not cool the symbol down for the next bar.
        self.assertEqual(desk.sleeve_cooldown_until("trend", "SOLUSDT"), 0)

    def test_llm_sleeve_opens_one_position_and_runs_once_per_hour(self):
        sleeves = [
            {"name": "llm6role1h", "style": "llm6", "interval": "1h", "symbols": ["SOLUSDT", "XRPUSDT"],
             "max_positions": 1, "risk_pct": 0.75, "max_hold_min": 720, "max_candidates": 1},
        ]
        desk, llm, _ = self.make(
            mode="tournament", rule_sleeves=sleeves, prediction_enabled=True,
            max_correlation=2.0, max_entry_drift_pct=1000.0, max_candidates=1,
            max_llm_calls_per_cycle=12,
        )
        now = 1795600000000
        summary = desk.run_once(now=now)
        llm_positions = [p for p in desk.broker.positions.values() if p.strategy == "llm6role1h"]
        self.assertEqual(len(llm_positions), 1)
        self.assertEqual(llm_positions[0].max_hold_min, 720)
        self.assertIn("news", llm.roles)
        self.assertIn("skeptic", llm.roles)
        self.assertEqual(summary["opened"][0]["strategy"], "llm6role1h")
        # same 1h bar: no second LLM run, still exactly one LLM position
        before_calls = len(llm.calls)
        desk.run_once(now=now + 60_000)
        self.assertEqual(len(llm.calls), before_calls)
        self.assertEqual(len([p for p in desk.broker.positions.values() if p.strategy == "llm6role1h"]), 1)

    def test_disabled_sleeves_are_skipped(self):
        sleeves = [
            {"name": "breakout4h", "style": "breakout", "interval": "4h", "symbols": ["SOLUSDT"], "enabled": False},
            {"name": "trend4h", "style": "trend", "interval": "4h", "symbols": ["SOLUSDT"]},
        ]
        desk, _, _ = self.make(mode="tournament", rule_sleeves=sleeves)
        self.assertEqual([s["name"] for s in desk.rule_sleeves], ["trend4h"])

    def test_three_llm_sleeves_each_hold_one_position(self):
        sleeves = [
            {"name": "llm6role1h", "style": "llm6", "interval": "1h", "symbols": [], "max_positions": 1, "risk_pct": 0.75, "max_hold_min": 720, "max_candidates": 1},
            {"name": "llm6role30m", "style": "llm6", "interval": "30m", "symbols": [], "max_positions": 1, "risk_pct": 0.75, "max_hold_min": 720, "max_candidates": 1},
            {"name": "llm6role15m", "style": "llm6", "interval": "15m", "symbols": [], "max_positions": 1, "risk_pct": 0.75, "max_hold_min": 720, "max_candidates": 1},
        ]
        desk, llm, _ = self.make(
            mode="tournament", rule_sleeves=sleeves, prediction_enabled=True,
            max_correlation=2.0, max_entry_drift_pct=1000.0, max_candidates=1,
            max_llm_calls_per_cycle=16,
        )
        desk.ex.symbols.append("DOGEUSDT")
        desk.ex.prices["DOGEUSDT"] = 200.0
        # Live caps notional at $6; mirror that (lot rounding needs a little headroom).
        desk.risk.cfg["max_notional_usd"] = 6.0
        now = 1795600000000
        summary = desk.run_once(now=now)
        by_strategy = {}
        for p in desk.broker.positions.values():
            by_strategy[p.strategy] = by_strategy.get(p.strategy, 0) + 1
        self.assertEqual(by_strategy.get("llm6role1h"), 1)
        self.assertEqual(by_strategy.get("llm6role30m"), 1)
        self.assertEqual(by_strategy.get("llm6role15m"), 1)
        self.assertEqual({x["strategy"] for x in summary["opened"]}, {"llm6role1h", "llm6role30m", "llm6role15m"})
        # same window: none of the sleeves should re-run on the next poll
        calls_before = len(llm.calls)
        desk.run_once(now=now + 60_000)
        self.assertEqual(len(llm.calls), calls_before)
        self.assertEqual(len(desk.broker.positions), 3)

    def test_sleeve_kill_switch_disables_after_streak(self):
        sleeves = [
            {"name": "trend", "style": "trend", "interval": "4h", "symbols": ["SOLUSDT"], "max_positions": 1},
        ]
        desk, _, _ = self.make(mode="tournament", rule_sleeves=sleeves, sleeve_kill_streak=2, sleeve_kill_loss_usd=5.0)
        desk._record_sleeve_result("trend", -0.10)
        desk._record_sleeve_result("trend", -0.10)
        self.assertIn("trend", desk.sleeve_disabled)
        self.assertEqual(desk.ledger.get_meta("sleeve_off:trend"), "1")

    def test_llm_budget_caps_candidates(self):
        desk, llm, _ = self.make(max_candidates=2, max_llm_calls_per_cycle=3)
        desk.run_once(now=1795600000000)
        # 3 calls allowed: the first candidate consumes 3, the second is cut off
        self.assertLessEqual(len(llm.calls), 3)
        self.assertEqual(len(desk.broker.positions), 1)

    def test_two_positions_when_configured(self):
        cfg = pipeline_cfg(max_candidates=2)
        cfg["risk"]["max_positions"] = 2
        desk = PipelineDesk(
            cfg, llm=ScriptedLLM(dict(GOOD)), ex=FakeExchange(), news_feed=StubFeed(True),
            ledger_path=self.dir / "two.db",
        )
        self.desks.append(desk)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 2)
        self.assertEqual({p.symbol for p in desk.broker.positions.values()}, {"SOLUSDT", "XRPUSDT"})

    def test_three_positions_when_configured(self):
        cfg = pipeline_cfg(max_candidates=3)
        cfg["risk"]["max_positions"] = 3
        cfg["risk"]["max_notional_usd"] = 6.0  # live cap; without it margin blocks the 3rd $15-size trade
        desk = PipelineDesk(
            cfg, llm=ScriptedLLM(dict(GOOD)), ex=FakeExchange(symbols=("SOLUSDT", "XRPUSDT", "DOGEUSDT")),
            news_feed=StubFeed(True), ledger_path=self.dir / "three.db",
        )
        self.desks.append(desk)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 3)

    def test_second_position_respects_portfolio_cap(self):
        cfg = pipeline_cfg(max_candidates=2)
        cfg["risk"]["max_positions"] = 1
        llm = ScriptedLLM(dict(GOOD))
        desk = PipelineDesk(
            cfg, llm=llm, ex=FakeExchange(), news_feed=StubFeed(True), ledger_path=self.dir / "cap.db"
        )
        self.desks.append(desk)
        desk.run_once(now=1795600000000)
        self.assertEqual(len(desk.broker.positions), 1)


class TestPredictionPayload(unittest.TestCase):
    def test_prediction_includes_history_bars_and_headlines(self):
        from paperdesk.agents import Candidate, PredictionAgent, Proposal

        captured = {}

        class L:
            def ask_json(self, messages, max_tokens=None, model=None, thinking=None):
                captured["payload"] = json.loads(messages[1]["content"].split("\n")[0])
                return {"direction": "short", "probability": 0.7, "reason": "ok"}

        closes = [100.0 + i * 0.2 for i in range(60)]
        cand = Candidate(
            symbol="SOLUSDT", price=closes[-1], move_pct=0.0, change_24h=0.0, vol_z=1.0,
            atr_pct=2.0, snapshot={"tf": "4h"}, candles=make_candles(closes, spread=0.5),
        )
        news = {"catalyst": "no", "summary": "none", "headline_titles": ["ETF flows"]}
        out = PredictionAgent(L()).run(cand, Proposal(symbol="SOLUSDT", side="short", stop_pct=2.0, take_pct=4.0), news)
        self.assertEqual(out["direction"], "short")
        self.assertIn("history", captured["payload"])
        self.assertEqual(len(captured["payload"]["history"]["recent_bars"]), 12)
        self.assertIn("returns_pct", captured["payload"]["history"])
        self.assertEqual(captured["payload"]["news"]["headline_titles"], ["ETF flows"])


if __name__ == "__main__":
    unittest.main()
