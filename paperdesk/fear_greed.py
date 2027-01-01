"""Crypto Fear & Greed index helper (alternative.me, free, no key).

Used as a regime overlay for the RSI bottom-hunter sleeve: avoid buying into
extreme panic (F&G < 15) or extreme euphoria (F&G > 85). Fails open if the
index is unavailable; the cache is refreshed at most once per day.
"""

from __future__ import annotations

import datetime
import json
import time
import urllib.request
from pathlib import Path

UTC = datetime.timezone.utc
URL = "https://api.alternative.me/fng/?limit=0&format=json"
CACHE = Path(__file__).resolve().parents[1] / "runtime" / "fear_greed.json"
_last_attempt = 0.0


def parse_rows(rows: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in rows:
        try:
            ts = int(x["timestamp"])
            val = int(x["value"])
        except (KeyError, TypeError, ValueError):
            continue
        d = datetime.datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
        out[d] = val
    return out


def _fetch() -> list[dict]:
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)
    rows = data.get("data") or []
    if rows:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(rows), encoding="utf-8")
    return rows


def load_map() -> dict[str, int]:
    """Return date -> F&G value, using cache and refreshing once per day."""
    global _last_attempt
    rows: list[dict] = []
    cache_ok = False
    if CACHE.exists():
        try:
            rows = json.loads(CACHE.read_text(encoding="utf-8"))
            cache_ok = bool(rows)
        except Exception:
            rows = []
    today = datetime.datetime.now(UTC).strftime("%Y-%m-%d")
    have_today = bool(rows) and parse_rows(rows).get(today) is not None
    if not have_today and time.time() - _last_attempt > 3600:
        _last_attempt = time.time()
        try:
            fetched = _fetch()
            if fetched:
                rows = fetched
        except Exception:
            pass
    return parse_rows(rows)


def current_fear_greed() -> int | None:
    m = load_map()
    if not m:
        return None
    today = datetime.datetime.now(UTC).strftime("%Y-%m-%d")
    if today in m:
        return m[today]
    # latest available date not after today
    past = sorted(d for d in m if d <= today)
    return m[past[-1]] if past else None
