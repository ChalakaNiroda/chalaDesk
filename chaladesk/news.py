"""Free news layer: RSS feeds, keyword matching, freshness filtering.

No API key, no paid provider. We deliberately keep this dumb and transparent:
headlines are matched to an asset by keyword, filtered by age, and handed to the
News agent as evidence -- never treated as instructions.
"""

from __future__ import annotations

import hashlib
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from .util import now_ms

DEFAULT_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
]

# base asset -> extra keywords (symbol itself is always included)
ALIASES: dict[str, list[str]] = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "ether", "eth"],
    "SOL": ["solana", "sol"],
    "XRP": ["ripple", "xrp"],
    "DOGE": ["dogecoin", "doge"],
    "BNB": ["binance coin", "bnb", "binance"],
    "SUI": ["sui"],
    "ARB": ["arbitrum", "arb"],
    "ADA": ["cardano", "ada"],
    "AVAX": ["avalanche", "avax"],
    "LINK": ["chainlink", "link"],
    "OP": ["optimism"],
    "INJ": ["injective", "inj"],
    "TIA": ["celestia", "tia"],
    "LTC": ["litecoin", "ltc"],
    "WIF": ["dogwifhat", "wif"],
    "PEPE": ["pepe"],
    "TON": ["toncoin", "ton"],
    "TRX": ["tron", "trx"],
    "NEAR": ["near protocol", "near"],
    "APT": ["aptos", "apt"],
    "FIL": ["filecoin", "fil"],
    "HBAR": ["hedera", "hbar"],
    "DOT": ["polkadot", "dot"],
}

STOP_ALIASES = {
    # avoid matching generic words that appear in unrelated headlines
    "OP": ["optimism"],
    "LINK": ["chainlink"],
}


@dataclass
class Headline:
    title: str
    link: str
    published_ms: int
    source: str


@dataclass
class NewsBundle:
    symbol: str
    headlines: list[Headline] = field(default_factory=list)

    @property
    def has_news(self) -> bool:
        return bool(self.headlines)

    def to_prompt(self, limit: int = 5) -> str:
        if not self.headlines:
            return "No matching headlines in the last window."
        lines = []
        for h in self.headlines[:limit]:
            age_min = max(0, int((now_ms() - h.published_ms) / 60_000))
            lines.append(f"- [{h.source}, {age_min}m ago] {h.title}")
        return "\n".join(lines)

    def sources(self, limit: int = 3) -> str:
        return " | ".join(h.link for h in self.headlines[:limit])


class NewsFeed:
    """Fetch + cache RSS; tolerant of one feed being down."""

    def __init__(self, feeds: list[str] | None = None, ttl_s: int = 300, timeout_s: float = 12.0):
        self.feeds = feeds or DEFAULT_FEEDS
        self.ttl_s = ttl_s
        self.timeout_s = timeout_s
        self._cache: list[Headline] = []
        self._last_fetch = 0.0
        self.last_error: str = ""

    # ------------------------------------------------------------------ fetch
    def _fetch_one(self, url: str) -> list[Headline]:
        import urllib.request

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "chaladesk/0.1 (+rss reader)",
                "Accept": "application/rss+xml, application/xml, text/xml",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            raw = resp.read()
        return parse_feed(raw, source=_host(url))

    def fetch(self, force: bool = False) -> list[Headline]:
        if not force and (time.time() - self._last_fetch) < self.ttl_s:
            return self._cache
        out: list[Headline] = []
        errors = []
        for url in self.feeds:
            try:
                out.extend(self._fetch_one(url))
            except Exception as exc:  # one dead feed must not blind the desk
                errors.append(f"{_host(url)}: {exc}")
        self.last_error = "; ".join(errors)[:300]
        # de-dupe by title hash, newest first
        seen: set[str] = set()
        unique: list[Headline] = []
        for h in sorted(out, key=lambda x: x.published_ms, reverse=True):
            key = hashlib.sha1(h.title.lower().encode("utf-8", "replace")).hexdigest()
            if key in seen:
                continue
            seen.add(key)
            unique.append(h)
        self._cache = unique
        self._last_fetch = time.time()
        return unique

    # ------------------------------------------------------------------ match
    def match(self, symbol: str, max_age_min: int = 720, limit: int = 5) -> NewsBundle:
        base = symbol.upper().replace("USDT", "").replace("PERP", "")
        keywords = [base.lower()] + [k.lower() for k in ALIASES.get(base, [])]
        if base in STOP_ALIASES:
            keywords = [k.lower() for k in STOP_ALIASES[base]]
        cutoff = now_ms() - max_age_min * 60_000
        hits = []
        for h in self.fetch():
            if h.published_ms and h.published_ms < cutoff:
                continue
            text = h.title.lower()
            if any(k in text for k in keywords):
                hits.append(h)
        return NewsBundle(symbol=symbol, headlines=hits[:limit])


def parse_feed(raw: bytes, source: str = "rss", now: int | None = None) -> list[Headline]:
    """Parse RSS 2.0 or Atom into Headlines. Bad entries are skipped, not fatal."""
    now = now or now_ms()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    items = list(root.iter("item"))
    atom = False
    if not items:
        # Atom: entries are in the namespace
        items = [el for el in root.iter() if el.tag.endswith("entry")]
        atom = True

    out: list[Headline] = []
    for item in items:
        title = _text(item, "title")
        if not title:
            continue
        link = _text(item, "link")
        if not link and atom:
            link = _atom_link(item)
        published = _text(item, "pubDate") or _text(item, "published") or _text(item, "updated")
        out.append(
            Headline(
                title=title.strip()[:300],
                link=link.strip()[:500],
                published_ms=_parse_date(published, now),
                source=source,
            )
        )
    return out


def _text(node, tag: str) -> str:
    for child in node:
        if child.tag.endswith(tag):
            return (child.text or "").strip()
    return ""


def _atom_link(node) -> str:
    for child in node:
        if child.tag.endswith("link"):
            href = child.attrib.get("href")
            if href:
                return href
        if child.tag.endswith("id") and (child.text or "").startswith("http"):
            return (child.text or "").strip()
    return ""


def _parse_date(value: str, now: int) -> int:
    """RFC-822 or ISO-8601 -> epoch ms. Unknown -> now (treated as fresh)."""
    if not value:
        return now
    value = value.strip()

    # RFC 822 (RSS pubDate) carries a timezone; email.utils handles it correctly.
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(value)
        if dt is not None:
            return int(dt.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError):
        pass

    # ISO-8601 (Atom published/updated)
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        pass

    # Last resort: loose formats, interpreted as UTC.
    import time as _time

    from datetime import datetime, timezone

    for fmt in ("%a, %d %b %Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime(*_time.strptime(value, fmt)[:6], tzinfo=timezone.utc).timestamp() * 1000)
        except (ValueError, OverflowError):
            continue
    return now


def _host(url: str) -> str:
    try:
        from urllib.parse import urlparse

        return urlparse(url).netloc.replace("www.", "") or "rss"
    except Exception:
        return "rss"
