"""Tests for the NVIDIA NIM client against a local stub of the OpenAI-compatible API.

This is the one network path that cannot be tested with real credentials here, so
a stub server exercises the real HTTP client, JSON repair, fallback chain, budget
and auth handling without spending a single API call.
"""

import json
import shutil
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import chaladesk.llm as llm_mod
from chaladesk.engine import Desk
from chaladesk.llm import AuthError, LLMError, NvidiaLLM, RateLimited
from tests.test_engine import FakeExchange, make_cfg

GOOD = json.dumps(
    {"action": "long", "confidence": 0.8, "stop_pct": 0.6, "take_pct": 1.4, "reason": "ema stack up"}
)


class StubNIM:
    """Tiny HTTP server whose replies are scripted: [(status, content), ...]."""

    def __init__(self):
        self.script: list[tuple[int, str]] = []
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {"raw": raw.decode("utf-8", "replace")}
                outer.requests.append(
                    {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
                )
                status, content = outer.script.pop(0) if outer.script else (200, "{}")
                if status == 200:
                    payload = {"choices": [{"message": {"content": content}}], "model": "stub"}
                else:
                    payload = {"error": {"message": content}}
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class LLMCase(unittest.TestCase):
    def setUp(self):
        self.stub = StubNIM()
        self.dir = Path(__file__).resolve().parent.parent / "runtime" / f"llm-{uuid.uuid4().hex[:8]}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._orig_models_file = llm_mod.MODELS_FILE
        llm_mod.MODELS_FILE = self.dir / "no-models-here.json"

    def tearDown(self):
        llm_mod.MODELS_FILE = self._orig_models_file
        self.stub.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def client(self, models=("test/model-a",), **overrides) -> NvidiaLLM:
        cfg = {
            "base_url": self.stub.base_url,
            "models": list(models),
            "temperature": 0.0,
            "max_tokens": 60,
            "timeout_s": 5,
            "max_calls_per_hour": 100,
            "min_call_gap_s": 0,
            "retry_sleep_s": 0,
            "error_sleep_s": 0,
        }
        cfg.update(overrides)
        return NvidiaLLM(cfg, api_key="test-key")

    def snapshot(self):
        import math

        from chaladesk.strategy import build_snapshot
        from tests.test_indicators import make_candles

        closes = [100 * (1 + 0.0008 * i + 0.005 * math.sin(i / 2.5)) for i in range(120)]
        return build_snapshot(make_candles(closes, spread=0.2), symbol="SOLUSDT", interval="15m", style="trend")


class TestTransport(LLMCase):
    def test_happy_path(self):
        self.stub.script = [(200, GOOD)]
        d = self.client().decide(self.snapshot(), "trend")
        self.assertEqual(d.action, "long")
        self.assertEqual(d.model, "test/model-a")
        self.assertEqual(d.source, "llm")
        req = self.stub.requests[0]
        self.assertEqual(req["path"], "/v1/chat/completions")
        self.assertEqual(req["auth"], "Bearer test-key")
        self.assertEqual(req["body"]["model"], "test/model-a")

    def test_reasoning_model_gets_thinking_disabled_for_json_roles(self):
        self.stub.script = [(200, json.dumps({"ok": True}))]
        client = self.client(models=("nvidia/nemotron-3.5-lightning-30b-a3b",))
        obj = client.ask_json([{"role": "user", "content": "return json"}])
        self.assertEqual(obj, {"ok": True})
        body = self.stub.requests[0]["body"]
        self.assertEqual(body.get("chat_template_kwargs", {}).get("enable_thinking"), False)
        # A non-reasoning model must not receive the unknown reasoning field.
        self.stub.requests.clear()
        self.stub.script = [(200, json.dumps({"ok": True}))]
        self.client(models=("poolside/laguna-xs-2.1",)).ask_json([{"role": "user", "content": "return json"}])
        self.assertNotIn("chat_template_kwargs", self.stub.requests[0]["body"])

    def test_fenced_json_is_accepted(self):
        self.stub.script = [(200, f"```json\n{GOOD}\n```")]
        self.assertEqual(self.client().decide(self.snapshot(), "trend").action, "long")

    def test_malformed_then_repair(self):
        self.stub.script = [(200, "I would probably go long here"), (200, GOOD)]
        d = self.client().decide(self.snapshot(), "trend")
        self.assertEqual(d.action, "long")
        self.assertEqual(len(self.stub.requests), 2)
        second = self.stub.requests[1]["body"]["messages"]
        self.assertEqual(second[-2]["content"], "I would probably go long here")
        self.assertIn("corrected", second[-1]["content"].lower())

    def test_429_falls_over_to_next_model(self):
        self.stub.script = [(429, "rate limited"), (200, GOOD)]
        d = self.client(models=("test/model-a", "test/model-b")).decide(self.snapshot(), "trend")
        self.assertEqual(d.model, "test/model-b")
        self.assertEqual(len(self.stub.requests), 2)

    def test_503_cools_down_model_and_next_call_skips_it(self):
        client = self.client(models=("test/a", "test/b"), model_cooldown_s=60)
        self.stub.script = [(503, "unavailable"), (200, GOOD)]
        d = client.decide(self.snapshot(), "trend")
        self.assertEqual(d.model, "test/b")
        self.assertIn("test/a", client.model_cooldowns)
        self.stub.requests.clear()
        self.stub.script = [(200, GOOD)]
        d2 = client.decide(self.snapshot(), "trend")
        self.assertEqual(d2.model, "test/b")
        self.assertEqual(len(self.stub.requests), 1)

    def test_400_degraded_cools_model_and_falls_back(self):
        client = self.client(models=("test/a", "test/b"), model_cooldown_s=60)
        self.stub.script = [(400, "DEGRADED function cannot be invoked"), (200, GOOD)]
        d = client.decide(self.snapshot(), "trend")
        self.assertEqual(d.model, "test/b")
        self.assertIn("test/a", client.model_cooldowns)

    def test_404_marks_model_dead(self):
        self.stub.script = [(404, "no such model"), (200, GOOD)]
        client = self.client(models=("test/dead", "test/alive"))
        d = client.decide(self.snapshot(), "trend")
        self.assertEqual(d.model, "test/alive")
        self.assertIn("test/dead", client.dead_models)

    def test_401_raises_auth_error_without_trying_other_models(self):
        self.stub.script = [(401, "bad key"), (200, GOOD)]
        with self.assertRaises(AuthError):
            self.client(models=("a", "b")).decide(self.snapshot(), "trend")
        self.assertEqual(len(self.stub.requests), 1)

    def test_all_models_fail_raises(self):
        self.stub.script = [(404, "gone"), (404, "gone")]
        with self.assertRaises(LLMError):
            self.client(models=("only",)).decide(self.snapshot(), "trend")

    def test_local_budget_blocks_calls(self):
        self.stub.script = [(200, GOOD), (200, GOOD)]
        client = self.client(max_calls_per_hour=1)
        client.decide(self.snapshot(), "trend")
        with self.assertRaises(RateLimited):
            client.decide(self.snapshot(), "trend")
        self.assertEqual(len(self.stub.requests), 1)

    def test_quick_check(self):
        self.stub.script = [(200, "OK")]
        ok, detail = self.client().quick_check()
        self.assertTrue(ok)
        self.assertIn("test/model-a", detail)


class TestMockLLM(unittest.TestCase):
    def test_mock_answers_every_role(self):
        from chaladesk.llm import MockLLM

        mock = MockLLM({})
        self.assertEqual(mock.ask_json([{"role": "system", "content": "You are the NEWS desk."}])["catalyst"], "unclear")
        self.assertEqual(mock.ask_json([{"role": "system", "content": "You are the CHART desk."}])["side"], "flat")
        self.assertEqual(mock.ask_json([{"role": "system", "content": "You are the SKEPTIC desk."}])["verdict"], "SKIP")


class TestEngineWithLLM(LLMCase):
    def test_engine_logs_llm_decisions_and_opens(self):
        cfg = make_cfg(max_positions=1)
        cfg["llm"].update(
            {
                "base_url": self.stub.base_url,
                "models": ["test/model-a"],
                "min_call_gap_s": 0,
                "retry_sleep_s": 0,
                "error_sleep_s": 0,
                "max_calls_per_hour": 100,
            }
        )
        self.stub.script = [(200, GOOD), (200, GOOD)]
        desk = Desk(cfg, llm_mode="nvidia", api_key="test-key", ledger_path=self.dir / "desk.db")
        try:
            desk.ex = FakeExchange({"SOLUSDT": 100.0, "BNBUSDT": 500.0})
            desk.run_once(force=True)
            self.assertEqual(len(desk.broker.positions), 1)
            decision = desk.ledger.recent_decisions(5)[0]
            self.assertEqual(decision["source"], "llm")
            self.assertEqual(decision["model"], "test/model-a")
            self.assertEqual(decision["accepted"], 1)
        finally:
            desk.ledger.close()


if __name__ == "__main__":
    unittest.main()
