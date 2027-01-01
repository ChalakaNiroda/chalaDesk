"""Shared helpers: time, HTTP, tick/step rounding, logging, .env loading."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
USER_AGENT = "paperdesk/0.1 (+local research; python-urllib)"


# --------------------------------------------------------------------------- time
def now_ms() -> int:
    """Current UTC time as integer milliseconds."""
    return int(time.time() * 1000)


def iso(ms: int | None) -> str:
    """Milliseconds since epoch -> 'YYYY-MM-DD HH:MM:SSZ'."""
    if not ms:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(ms / 1000))


def utc_day(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def next_funding_boundary(ms: int) -> int:
    """Next 8-hour funding timestamp (00/08/16:00 UTC) at or after ms."""
    step = 8 * 3600 * 1000
    return (ms // step + 1) * step


def interval_ms(interval: str) -> int:
    """'1m' / '15m' / '1h' / '4h' / '1d' -> milliseconds."""
    units = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
    try:
        n = int(interval[:-1])
        unit = interval[-1]
        return n * units[unit]
    except (ValueError, KeyError, IndexError) as exc:
        raise ValueError(f"unsupported interval: {interval!r}") from exc


# --------------------------------------------------------------------------- numeric
class ApiError(RuntimeError):
    """Non-2xx HTTP response with the status code preserved."""

    def __init__(self, status: int, body: str, headers: dict | None = None):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status
        self.body = body
        self.headers = headers or {}


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict | None = None,
    timeout: float = 25.0,
) -> object:
    """Minimal JSON HTTP client built on urllib. Raises ApiError on non-2xx."""
    data = None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)

    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
            headers = dict(exc.headers or {})
        finally:
            exc.close()
        raise ApiError(exc.code, body, headers) from None
    except urllib.error.URLError as exc:
        raise ConnectionError(f"{url}: {exc.reason}") from None
    except TimeoutError:
        raise ConnectionError(f"{url}: timed out after {timeout}s") from None


def _dec(value: float | str) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)


def round_step(value: float, step: float) -> float:
    """Floor value to an exchange lot step (e.g. 0.01)."""
    if not step or step <= 0:
        return value
    d_step = _dec(step)
    q = (_dec(value) / d_step).to_integral_value(rounding=ROUND_DOWN)
    return float(q * d_step)


def ceil_step(value: float, step: float) -> float:
    """Round value UP to an exchange lot step (needed to clear a min-notional floor)."""
    if not step or step <= 0:
        return value
    d_step = _dec(step)
    q = (_dec(value) / d_step).to_integral_value(rounding=ROUND_CEILING)
    return float(q * d_step)


def round_tick(price: float, tick: float) -> float:
    """Round a price to the nearest exchange tick."""
    if not tick or tick <= 0:
        return price
    d_tick = _dec(tick)
    q = (_dec(price) / d_tick).to_integral_value(rounding=ROUND_HALF_UP)
    return float(q * d_tick)


def pct(a: float, b: float) -> float:
    """Percentage change from b to a, safe when b == 0."""
    return (a - b) / b * 100.0 if b else 0.0


# --------------------------------------------------------------------------- logging
class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates Windows 'file in use' rollover errors.

    The engine, dashboard and tests can all have desk.log open. Windows refuses
    to rename an open file, so rotation can fail with WinError 32. Instead of
    raising / printing a traceback on every log line, skip rotation, keep
    appending, and retry after a cooldown.
    """

    def __init__(self, *args, retry_seconds: float = 300.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.retry_seconds = float(retry_seconds)
        self._rollover_retry_at = 0.0

    def shouldRollover(self, record):
        if time.time() < self._rollover_retry_at:
            if self.stream is None:
                self.stream = self._open()
            return False
        return super().shouldRollover(record)

    def doRollover(self):
        try:
            super().doRollover()
            self._rollover_retry_at = 0.0
        except (PermissionError, OSError) as exc:
            self._rollover_retry_at = time.time() + self.retry_seconds
            if self.stream is not None:
                try:
                    self.stream.close()
                except OSError:
                    pass
                self.stream = None
            try:
                import sys

                sys.stderr.write(f"paperdesk: log rotation skipped (file in use: {exc}); appending instead\n")
            except Exception:
                pass


def setup_logging(verbose: bool = False, log_name: str = "desk", file_log: bool = True) -> logging.Logger:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("paperdesk")
    if logger.handlers:
        logger.setLevel(logging.DEBUG if verbose else logging.INFO)
        return logger

    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.addHandler(console)

    if file_log:
        file_handler = SafeRotatingFileHandler(
            RUNTIME / f"{log_name}.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        file_handler.setLevel(logging.DEBUG)
        logger.addHandler(file_handler)
    return logger


# --------------------------------------------------------------------------- .env
def load_env(path: Path | None = None) -> dict[str, str]:
    """Load KEY=VALUE lines from .env into os.environ (existing vars win)."""
    env_path = path or (ROOT / ".env")
    loaded: dict[str, str] = {}
    if not env_path.exists():
        return loaded
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val
            loaded[key] = val
    return loaded


def mask(secret: str | None) -> str:
    if not secret:
        return "<missing>"
    if len(secret) <= 10:
        return secret[:2] + "***"
    return f"{secret[:6]}...{secret[-4:]}"


def find_commented_env_keys(path: Path | None = None) -> list[str]:
    """Keys pasted but left commented out (`# BINANCE_API_KEY=...`).

    A very common copy/paste mistake: the line looks filled in but the loader
    correctly ignores it, so the value silently never loads.
    """
    env_path = path or (ROOT / ".env")
    found: list[str] = []
    if not env_path.exists():
        return found
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        body = stripped.lstrip("#").strip()
        name, sep, value = body.partition("=")
        if sep and value.strip() and name.strip().replace(" ", "_").isupper():
            found.append(name.strip())
    return found
