"""NVIDIA NIM (build.nvidia.com) client -- free, OpenAI-compatible.

Endpoint: https://integrate.api.nvidia.com/v1/chat/completions
Auth:     Authorization: Bearer nvapi-...

Robustness matters more than speed here: the desk must keep running when the
free tier rate-limits, a model is retired, or the model emits broken JSON. So we
keep a model fallback chain, one JSON-repair attempt, an hourly call budget, and
a deterministic rule-based fallback so a trade decision is still possible.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque

from .strategy import (
    Decision,
    build_messages,
    extract_json,
    parse_decision,
    repair_messages,
    rule_decision,
)
from .util import ApiError, RUNTIME, http_json, mask, now_ms

log = logging.getLogger("paperdesk")

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com/v1"

# Free-tier catalog as of 2026-11. Ordered cheapest/fastest first; doctor.py
# rewrites runtime/llm_models.json with whichever of these actually answer.
DEFAULT_MODELS = [
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "poolside/laguna-xs-2.1",
]

MODELS_FILE = RUNTIME / "llm_models.json"


def _is_reasoning_model(name: str) -> bool:
    low = (name or "").lower()
    return "nemotron" in low or "reasoning" in low


def _effective_thinking(model: str, thinking: bool | None) -> bool | None:
    """Disable chain-of-thought by default for reasoning models on JSON roles.

    Lightning/Ultra otherwise spend most of the token budget thinking and can
    return no JSON before hitting max_tokens. Non-reasoning models never get the
    chat_template_kwargs field.
    """
    if thinking is not None:
        return thinking
    return False if _is_reasoning_model(model) else None


class LLMError(RuntimeError):
    """Recoverable LLM failure (retry another model)."""


class AuthError(LLMError):
    """Bad or missing API key -- do not retry other models."""


class RateLimited(LLMError):
    """Local hourly budget exhausted."""


class NvidiaLLM:
    def __init__(self, cfg: dict, api_key: str | None = None):
        self.base_url = str(cfg.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
        self.temperature = float(cfg.get("temperature", 0.2))
        self.max_tokens = int(cfg.get("max_tokens", 300))
        self.timeout_s = float(cfg.get("timeout_s", 45))
        self.probe_timeout_s = float(cfg.get("probe_timeout_s", 90))
        self.max_calls_per_hour = int(cfg.get("max_calls_per_hour", 60))
        self.min_confidence = float(cfg.get("min_confidence", 0.55))
        self.api_key = (api_key or "").strip()
        self.models = self._load_models(cfg.get("models") or DEFAULT_MODELS)
        # Tunable pacing (tests set these to 0; production keeps polite defaults).
        self.min_call_gap = float(cfg.get("min_call_gap_s", 1.2))
        self.retry_sleep = float(cfg.get("retry_sleep_s", 4.0))
        self.error_sleep = float(cfg.get("error_sleep_s", 1.0))
        self.model_cooldown_s = float(cfg.get("model_cooldown_s", 180.0))
        self.calls: deque[float] = deque()
        self.dead_models: set[str] = set()
        self.model_cooldowns: dict[str, float] = {}
        self._last_call = 0.0

    # ------------------------------------------------------------------ setup
    @staticmethod
    def _load_models(configured: list[str]) -> list[str]:
        """Prefer the list that doctor verified, if it exists."""
        if MODELS_FILE.exists():
            try:
                data = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
                working = [m for m in data.get("working", []) if isinstance(m, str)]
                if working:
                    return working
            except (OSError, ValueError):
                pass
        return list(configured)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    # ------------------------------------------------------------------ budget
    def _check_budget(self) -> None:
        now = time.time()
        while self.calls and now - self.calls[0] > 3600:
            self.calls.popleft()
        if len(self.calls) >= self.max_calls_per_hour:
            raise RateLimited(
                f"local budget {len(self.calls)}/{self.max_calls_per_hour} calls in the last hour"
            )
        gap = now - self._last_call
        if gap < self.min_call_gap:
            time.sleep(self.min_call_gap - gap)

    def _record_call(self) -> None:
        self.calls.append(time.time())
        self._last_call = time.time()

    # ------------------------------------------------------------------ transport
    def _complete(
        self,
        messages: list[dict],
        model: str,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
        thinking: bool | None = None,
    ) -> str:
        self._check_budget()
        payload = {
            "model": model,
            "messages": messages,
            "temperature": self.temperature,
            "top_p": 0.9,
            "max_tokens": max_tokens or self.max_tokens,
            "stream": False,
        }
        if thinking is not None:
            # NVIDIA reasoning models accept this; keep it opt-in so non-reasoning
            # models in the fallback chain are never sent an unknown field.
            payload["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
        try:
            resp = http_json(
                f"{self.base_url}/chat/completions",
                method="POST",
                payload=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=timeout_s or self.timeout_s,
            )
        except ApiError as exc:
            if exc.status == 401:
                raise AuthError("401 from NVIDIA NIM: API key rejected. Check NVIDIA_API_KEY.") from None
            if exc.status in (402, 403):
                raise LLMError(
                    f"{model}: {exc.status} (key invalid, or model not available on your free tier)"
                ) from None
            if exc.status == 404:
                raise LLMError(f"{model}: 404 model not found/retired") from None
            if exc.status == 400:
                # NVIDIA can return 400 for a temporarily DEGRADED function, not
                # just for a bad payload. Preserve the body so we can tell them apart.
                raise LLMError(f"{model}: HTTP 400 {(exc.body or '')[:180]}") from None
            if exc.status == 429:
                raise RateLimited(f"{model}: 429 upstream rate limit") from None
            if exc.status >= 500:
                raise LLMError(f"{model}: server error {exc.status}") from None
            raise LLMError(f"{model}: HTTP {exc.status}") from None
        except ConnectionError as exc:
            # Timeout / DNS / TLS: a model-level failure, never a crash.
            raise LLMError(f"{model}: no response ({exc})") from None
        finally:
            self._record_call()

        try:
            choice = resp["choices"][0]
            message = choice.get("message", {})
            content = message.get("content")
            if not content:
                content = message.get("reasoning_content") or message.get("reasoning")
        except (KeyError, IndexError, TypeError):
            raise LLMError(f"{model}: malformed response envelope") from None
        if not content:
            raise LLMError(f"{model}: empty completion")
        return content

    # ------------------------------------------------------------------ decisions
    def decide(self, snapshot: dict, style: str) -> Decision:
        if not self.available:
            raise AuthError("NVIDIA_API_KEY is not set")

        errors: list[str] = []

        for model in self._model_chain():
            messages = build_messages(snapshot, style)
            for attempt in range(2):  # 1 generation + 1 JSON repair
                started = time.time()
                try:
                    text = self._complete(messages, model, thinking=_effective_thinking(model, None))
                except AuthError:
                    raise
                except RateLimited as exc:
                    if str(exc).startswith("local budget"):
                        raise
                    errors.append(str(exc))
                    log.warning("LLM rate limited on %s: %s", model, exc)
                    self._note_failure(model, exc)
                    time.sleep(self.retry_sleep)
                    break
                except LLMError as exc:
                    errors.append(str(exc))
                    log.warning("LLM model %s failed: %s", model, exc)
                    self._note_failure(model, exc)
                    # Never retry a model that timed out or errored: a slow free-tier
                    # model would double the decision latency. Move down the chain;
                    # the second attempt is reserved for JSON repair.
                    break
                try:
                    decision = parse_decision(text)
                except ValueError as exc:
                    errors.append(f"{model}: {exc}")
                    if attempt == 0:
                        messages = repair_messages(snapshot, style, text)
                        continue
                    break
                decision.model = model
                decision.latency_ms = int((time.time() - started) * 1000)
                decision.source = "llm"
                return decision

        raise LLMError("all models failed: " + " | ".join(errors[-4:]))

    # ------------------------------------------------------------------ generic JSON
    def _note_failure(self, model: str, exc: Exception) -> None:
        """Short circuit-breaker: don't retry a hanging/503 model on every call."""
        text = str(exc).lower()
        if "404" in text or "not found" in text or "retired" in text:
            self.dead_models.add(model)
            return
        if any(
            k in text
            for k in (
                "503", "502", "504", "500", "server error", "timed out", "no response",
                "429", "rate limit", "degraded", "cannot be invoked",
            )
        ):
            self.model_cooldowns[model] = time.time() + self.model_cooldown_s
            log.warning("cooling down %s for %.0fs after failure: %s", model, self.model_cooldown_s, str(exc)[:100])

    def _model_chain(self, model: str | None = None) -> list[str]:
        if model:
            preferred = [model] + [m for m in self.models if m != model]
        else:
            preferred = [m for m in self.models if m not in self.dead_models]
        now = time.time()
        ready = [
            m for m in preferred
            if m not in self.dead_models and now >= self.model_cooldowns.get(m, 0.0)
        ]
        # If everything is cooling down, still try the preferred order rather than
        # silently doing nothing; the next failure simply extends the cooldown.
        return ready or [m for m in preferred if m not in self.dead_models] or preferred

    def ask_json(
        self,
        messages: list[dict],
        max_tokens: int | None = None,
        model: str | None = None,
        thinking: bool | None = None,
    ) -> dict:
        """Send an arbitrary role prompt and return a parsed JSON object.

        Same fallback chain and budget as decide(), but no trading schema: used by
        the News/Chart/Skeptic/Prediction agents. Pass `model` to prefer a specific
        specific model (e.g. lightning for prediction) for this call only.
        """
        if not self.available:
            raise AuthError("NVIDIA_API_KEY is not set")

        errors: list[str] = []
        for model_name in self._model_chain(model):
            if model_name in self.dead_models:
                continue
            convo = messages
            for attempt in range(2):
                try:
                    text = self._complete(convo, model_name, max_tokens=max_tokens, thinking=_effective_thinking(model_name, thinking))
                except AuthError:
                    raise
                except RateLimited as exc:
                    if str(exc).startswith("local budget"):
                        raise
                    errors.append(str(exc))
                    log.warning("LLM rate limited on %s: %s", model_name, exc)
                    self._note_failure(model_name, exc)
                    time.sleep(self.retry_sleep)
                    break
                except LLMError as exc:
                    errors.append(str(exc))
                    log.warning("LLM model %s failed: %s", model_name, exc)
                    self._note_failure(model_name, exc)
                    break

                obj = extract_json(text)
                if obj is not None:
                    return obj
                errors.append(f"{model_name}: no JSON in response")
                if attempt == 0:
                    convo = messages + [
                        {"role": "assistant", "content": text[:1200]},
                        {"role": "user", "content": "Return ONLY the corrected JSON object, nothing else."},
                    ]
                    continue
                break

        raise LLMError("all models failed: " + " | ".join(errors[-4:]))

    # ------------------------------------------------------------------ health
    def quick_check(self) -> tuple[bool, str]:
        """Cheapest possible proof that the key and endpoint work (one small call)."""
        if not self.available:
            return False, "NVIDIA_API_KEY is not set"
        errors: list[str] = []
        for model in self.models:
            try:
                text = self._complete(
                    [{"role": "user", "content": "Reply with the single word OK."}],
                    model,
                    max_tokens=6,
                )
                return True, f"{model} -> '{text.strip()[:30]}'"
            except AuthError as exc:
                errors.append(str(exc))
                break
            except LLMError as exc:
                errors.append(str(exc))
        return False, " | ".join(errors[-3:])

    def health(self) -> list[dict]:
        """Probe every configured model with a tiny completion.

        A cold free-tier model can take far longer than a normal request, so the
        probe allows up to 90s and treats any failure as data rather than an error.
        """
        results = []
        probe_timeout = max(self.timeout_s, self.probe_timeout_s)
        for model in self.models:
            started = time.time()
            try:
                text = self._complete(
                    [{"role": "user", "content": "Reply with the single word OK."}],
                    model,
                    max_tokens=8,
                    timeout_s=probe_timeout,
                )
                results.append(
                    {
                        "model": model,
                        "ok": True,
                        "detail": text.strip()[:40],
                        "latency_ms": int((time.time() - started) * 1000),
                    }
                )
            except Exception as exc:  # diagnostics must never crash on one model
                results.append({"model": model, "ok": False, "detail": str(exc)[:160], "latency_ms": None})
        return results

    def save_working_models(self, working: list[str]) -> None:
        try:
            RUNTIME.mkdir(parents=True, exist_ok=True)
            MODELS_FILE.write_text(
                json.dumps({"working": working, "checked_at": now_ms()}, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            log.warning("could not write %s: %s", MODELS_FILE, exc)

    def describe(self) -> str:
        return f"NVIDIA NIM key={mask(self.api_key)} models={len(self.models)}"


class MockLLM:
    """Offline deterministic stand-in: no network, no key, same interface."""

    available = True

    def __init__(self, cfg: dict | None = None):
        self.models = ["mock-rule"]
        self.max_calls_per_hour = 10_000
        self.calls: deque[float] = deque()

    def decide(self, snapshot: dict, style: str) -> Decision:
        decision = rule_decision(snapshot, style)
        decision.source = "mock"
        decision.model = "mock-rule"
        return decision

    def ask_json(self, messages: list[dict], max_tokens: int | None = None, model: str | None = None, thinking: bool | None = None) -> dict:
        """Offline role responses so `--llm mock` works for the pipeline too."""
        system = messages[0]["content"] if messages else ""
        if "NEWS desk" in system:
            return {"catalyst": "unclear", "direction": "neutral", "summary": "offline mock: no news lookup"}
        if "CHART desk" in system:
            return {"side": "flat", "stop_pct": 1.2, "take_pct": 2.4, "confidence": 0.0, "reason": "offline mock"}
        if "BULL researcher" in system:
            return {"case": "offline mock bull case", "confidence": 0.5, "key_risks": ["mock"]}
        if "BEAR researcher" in system:
            return {"case": "offline mock bear case", "confidence": 0.5, "key_risks": ["mock"]}
        if "PREDICTION desk" in system:
            return {"direction": "flat", "probability": 0.0, "reason": "offline mock: no forecast"}
        return {"verdict": "SKIP", "argument": "offline mock never approves trades", "confidence": 0.0}

    def health(self) -> list[dict]:
        return [{"model": "mock-rule", "ok": True, "detail": "offline", "latency_ms": 0}]

    def describe(self) -> str:
        return "offline mock (deterministic rules)"


def make_llm(cfg: dict, mode: str = "auto", api_key: str | None = None):
    """mode: auto (NV if key present, else mock), nvidia, mock.

    The key resolves in this order: explicit argument, then NVIDIA_API_KEY from the
    environment (loaded from .env by the CLI). Doing this here -- rather than only in
    the caller -- keeps every entry point (run, once, tests) consistent.
    """
    mode = (mode or "auto").lower()
    if api_key is None:
        api_key = os.environ.get("NVIDIA_API_KEY", "")
    if mode == "mock":
        return MockLLM(cfg)
    client = NvidiaLLM(cfg, api_key=api_key)
    if mode == "nvidia":
        return client
    if not client.available:
        log.warning("No NVIDIA_API_KEY found -> running with the offline mock brain.")
        return MockLLM(cfg)
    return client
