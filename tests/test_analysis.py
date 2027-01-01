import json
import shutil
import unittest
import uuid
from pathlib import Path

from paperdesk.analysis import prediction_calibration, reconcile_ledger
from paperdesk.cli import dashboard_db_path
from paperdesk.ledger import Ledger
from paperdesk.model_gate import TrainedGate
from paperdesk.server import _state

ROOT = Path(__file__).resolve().parent.parent


class TestCalibration(unittest.TestCase):
    def setUp(self):
        self.dir = ROOT / "runtime" / f"cal-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(self.dir / "desk.db")

    def tearDown(self):
        self.ledger.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_dashboard_uses_live_ledger_and_its_start_balance(self):
        class Args:
            db = None
            environment = None

        cfg = {"live": {"enabled": True, "environment": "live"}, "account": {"start_balance": 15.0}, "pipeline": {}, "bots": []}
        self.assertEqual(dashboard_db_path(cfg, Args()).name, "trade_live.db")
        Args.environment = "testnet"
        self.assertEqual(dashboard_db_path(cfg, Args()).name, "trade_testnet.db")
        Args.environment = "paper"
        self.assertEqual(dashboard_db_path(cfg, Args()).name, "desk.db")
        Args.environment = "live"
        Args.db = str(self.dir / "custom.db")
        self.assertEqual(dashboard_db_path(cfg, Args()).name, "custom.db")

        self.ledger.set_meta("start_balance", "12.5")
        st = _state(cfg, self.ledger, {}, "test", "live")
        self.assertEqual(st["environment"], "live")
        self.assertAlmostEqual(st["start"], 12.5)
        self.assertAlmostEqual(st["equity"], 12.5)

    def test_match_prediction_to_outcome(self):
        raw = json.dumps({"prediction": {"direction": "long", "probability": 0.7, "reason": "x"}})
        self.ledger.log_decision(
            ts=1_000_000, bot="pipeline", symbol="SOLUSDT", interval="4h", action="long",
            confidence=0.7, stop_pct=1.0, take_pct=2.0, reason="x", model="m", source="llm",
            latency_ms=1, accepted=1, reject_reason=None, raw=raw,
        )
        tid = self.ledger.open_trade(
            bot="pipeline", symbol="SOLUSDT", side="long", qty=0.1, entry=100.0, stop=99.0,
            take=102.0, leverage=1, notional=10.0, entry_fee=0.0, opened_at=1_000_005,
        )
        self.ledger.close_trade(
            tid, exit_price=102.0, exit_fee=0.0, funding=0.0, pnl=0.5,
            exit_reason="take", closed_at=1_000_100,
        )
        result = prediction_calibration(self.ledger)
        self.assertEqual(result["n"], 1)
        self.assertAlmostEqual(result["brier"], (0.7 - 1) ** 2, places=6)

    def test_trained_gate_activates_only_when_eligible(self):
        import json

        p = self.dir / "model.json"
        model = {
            "features": ["a", "b"], "mean": [0.0, 0.0], "std": [1.0, 1.0],
            "weights": [0.0, 0.5, 0.0], "threshold": 0.4,
            "accuracy": 0.6, "accuracy_samples": 400, "eligible": True,
        }
        p.write_text(json.dumps(model), encoding="utf-8")
        gate = TrainedGate(str(p), min_probability=0.4, min_accuracy=0.5, min_samples=300)
        self.assertTrue(gate.eligible)
        self.assertAlmostEqual(gate.predict([2.0, 0.0]), 1.0 / (1.0 + 2.718281828459045 ** -1.0), places=4)
        model["eligible"] = False
        p.write_text(json.dumps(model), encoding="utf-8")
        gate2 = TrainedGate(str(p), min_probability=0.4, min_accuracy=0.5, min_samples=300)
        self.assertFalse(gate2.eligible)

    def test_gate_reads_metrics_sidecar_for_old_artifacts(self):
        import json

        p = self.dir / "old_model.json"
        model = {"features": ["a"], "mean": [0.0], "std": [1.0], "weights": [0.0, 1.0], "threshold": 0.4}
        p.write_text(json.dumps(model), encoding="utf-8")
        (self.dir / "old_model_metrics.json").write_text(
            json.dumps({"gated_win_rate": 0.6, "gated_n": 400}), encoding="utf-8"
        )
        gate = TrainedGate(str(p), min_probability=0.4, min_accuracy=0.5, min_samples=300)
        self.assertTrue(gate.eligible)
        self.assertAlmostEqual(gate.accuracy, 0.6)
        self.assertEqual(gate.samples, 400)

    def test_no_prediction_samples_returns_empty(self):
        self.assertEqual(prediction_calibration(self.ledger)["n"], 0)

    def test_reconcile_clears_stale_loss_block_after_actual_win(self):
        class T:
            def income(self, **kw):
                return [{"symbol": "SOLUSDT", "income": "0.5", "time": "2000"}]

            def wallet(self):
                return {"wallet": 15.5}

        tid = self.ledger.open_trade(
            bot="pipeline", symbol="SOLUSDT", side="short", qty=0.1, entry=50.0, stop=51.0,
            take=48.0, leverage=1, notional=5.0, entry_fee=0.0, opened_at=1_000,
        )
        self.ledger.close_trade(
            tid, exit_price=50.5, exit_fee=0.0, funding=0.0, pnl=-0.3,
            exit_reason="exchange_close", closed_at=2_000,
        )
        self.ledger.set_meta("pipe_losses:SOLUSDT", "2")
        self.ledger.set_meta("pipe_cd:SOLUSDT", "9999999")
        result = reconcile_ledger(T(), self.ledger)
        self.assertEqual(result["updated"], 1)
        self.assertIn("SOLUSDT", result["cleared_blocks"])
        self.assertIsNone(self.ledger.get_meta("pipe_losses:SOLUSDT"))
        self.assertIsNone(self.ledger.get_meta("pipe_cd:SOLUSDT"))
        self.assertAlmostEqual(self.ledger.closed_trades(1)[0]["pnl"], 0.5, places=6)


if __name__ == "__main__":
    unittest.main()
