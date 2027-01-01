import unittest

from paperdesk.news import Headline, NewsBundle, NewsFeed, parse_feed

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>test</title>
<item><title>Bitcoin breaks 70k as ETF inflows surge</title><link>https://ex.com/a</link>
<pubDate>Wed, 25 Nov 2026 10:00:00 +0000</pubDate></item>
<item><title>Solana outage resolved after validators restart</title><link>https://ex.com/b</link>
<pubDate>Wed, 25 Nov 2026 09:30:00 +0000</pubDate></item>
<item><title>Apple announces new laptop</title><link>https://ex.com/c</link>
<pubDate>Wed, 25 Nov 2026 09:00:00 +0000</pubDate></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
<entry><title>XRP secures new exchange listing</title>
<link href="https://ex.com/d"/><updated>2026-11-25T08:00:00Z</updated></entry>
</feed>"""

NOW = 1795601100000  # 2026-11-25 10:05:00 UTC


class TestParsing(unittest.TestCase):
    def test_rss_items(self):
        items = parse_feed(RSS, source="test", now=NOW)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].link, "https://ex.com/a")
        self.assertEqual(items[0].source, "test")
        self.assertLess(items[0].published_ms, NOW)

    def test_atom_entry(self):
        items = parse_feed(ATOM, source="atom", now=NOW)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "XRP secures new exchange listing")
        self.assertEqual(items[0].link, "https://ex.com/d")

    def test_garbage_returns_empty(self):
        self.assertEqual(parse_feed(b"not xml", now=NOW), [])


class TestMatching(unittest.TestCase):
    def setUp(self):
        self.feed = NewsFeed(feeds=[], ttl_s=0)
        self.feed._cache = parse_feed(RSS, source="test", now=NOW)
        self.feed._last_fetch = 1e18  # never refetch

    def test_matches_bitcoin_alias(self):
        bundle = self.feed.match("BTCUSDT", max_age_min=100_000)
        self.assertTrue(bundle.has_news)
        self.assertIn("Bitcoin", bundle.headlines[0].title)

    def test_no_match_for_unrelated(self):
        self.assertFalse(self.feed.match("DOGEUSDT", max_age_min=100_000).has_news)

    def test_age_filter_excludes_old(self):
        # 1-minute window vs headlines from yesterday: everything is too old
        self.assertFalse(self.feed.match("BTCUSDT", max_age_min=1).has_news)

    def test_prompt_and_sources(self):
        bundle = self.feed.match("BTCUSDT", max_age_min=100_000)
        text = bundle.to_prompt()
        self.assertIn("Bitcoin", text)
        self.assertIn("https://ex.com/a", bundle.sources())

    def test_empty_bundle_prompt(self):
        bundle = NewsBundle(symbol="X")
        self.assertIn("No matching headlines", bundle.to_prompt())


if __name__ == "__main__":
    unittest.main()
