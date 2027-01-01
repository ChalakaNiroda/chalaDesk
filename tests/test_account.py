import unittest
from urllib.parse import parse_qs, urlparse

from paperdesk.binance_account import AccountError, BinanceAccount
from paperdesk.util import ApiError


def fake_fetch_factory(responses):
    calls = []

    def fetch(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": headers})
        if not responses:
            raise ApiError(500, "exhausted")
        return responses.pop(0)

    fetch.calls = calls
    return fetch


class TestSigning(unittest.TestCase):
    def setUp(self):
        self.acct = BinanceAccount("test-key", "test-secret")

    def test_url_contains_timestamp_window_and_signature(self):
        url = self.acct.signed_url("/fapi/v2/balance")
        q = parse_qs(urlparse(url).query)
        self.assertIn("timestamp", q)
        self.assertEqual(q["recvWindow"], ["60000"])
        self.assertIn("signature", q)
        self.assertEqual(len(q["signature"][0]), 64)  # sha256 hex

    def test_signature_is_hmac_of_sent_payload(self):
        url = self.acct.signed_url("/fapi/v1/commissionRate", {"symbol": "BTCUSDT"})
        parsed = urlparse(url)
        qs = parsed.query
        sent_sig = parse_qs(qs)["signature"][0]
        unsigned = qs.rsplit("&signature=", 1)[0]
        expected = self.acct.sign(dict(item.split("=", 1) for item in unsigned.split("&")))
        # recomputing from the raw string is the real check
        import hashlib
        import hmac

        raw = hmac.new(b"test-secret", unsigned.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(sent_sig, raw)


class TestEndpoints(unittest.TestCase):
    def test_health_ok(self):
        fetch = fake_fetch_factory([[{"asset": "USDT", "balance": "15.0", "availableBalance": "15.0"}]])
        acct = BinanceAccount("k", "s", fetch=fetch, clock_sync=False)
        ok, detail = acct.health()
        self.assertTrue(ok)
        self.assertIn("15.0", detail)
        self.assertEqual(fetch.calls[0]["headers"]["X-MBX-APIKEY"], "k")

    def test_key_rejected(self):
        def reject(url, headers=None, timeout=None):
            raise ApiError(401, '{"code":-2015}')

        acct = BinanceAccount("k", "s", fetch=reject, clock_sync=False)
        ok, detail = acct.health()
        self.assertFalse(ok)
        self.assertIn("rejected", detail)

    def test_missing_credentials(self):
        acct = BinanceAccount("", "")
        self.assertFalse(acct.configured)
        with self.assertRaises(AccountError):
            acct.balances()

    def test_summary_and_fee(self):
        fetch = fake_fetch_factory(
            [
                {"totalWalletBalance": "15.0", "availableBalance": "12.5", "totalUnrealizedProfit": "0.2", "openPositions": 1},
                [{"asset": "USDT", "balance": "15.0"}, {"asset": "BNB", "balance": "0"}],
                {"takerCommissionRate": "0.0004", "makerCommissionRate": "0.0002"},
            ]
        )
        acct = BinanceAccount("k", "s", fetch=fetch, clock_sync=False)
        s = acct.summary()
        self.assertAlmostEqual(s["wallet"], 15.0)
        self.assertEqual(len(s["balances"]), 1)  # zero balances filtered
        self.assertAlmostEqual(acct.taker_bps("BTCUSDT"), 4.0)


class TestClockRecovery(unittest.TestCase):
    def test_default_recv_window_survives_slow_links(self):
        # 5,000 ms was too small once the demo RTT rose to ~13 s
        self.assertEqual(BinanceAccount("k", "s", clock_sync=False).recv_window, 60000)

    def test_recovers_from_stale_timestamp(self):
        from paperdesk.util import now_ms

        calls = {"n": 0}

        def fetch(url, headers=None, timeout=None, method="GET"):
            if "/fapi/v1/time" in url:
                return {"serverTime": now_ms() + 900}
            calls["n"] += 1
            if calls["n"] == 1:
                raise ApiError(400, '{"code":-1021,"msg":"Timestamp for this request is outside of the recvWindow."}')
            return [{"asset": "USDT", "balance": "15.0"}]

        acct = BinanceAccount("k", "s", fetch=fetch)
        bal = acct.balances()
        self.assertEqual(bal[0]["asset"], "USDT")
        self.assertEqual(calls["n"], 2)  # rejected once, retried after resync

    def test_offset_refreshes_periodically(self):
        acct = BinanceAccount("k", "s", fetch=lambda *a, **k: {"serverTime": 1})
        acct._last_sync = 0.0  # pretend the last sync was long ago
        acct.ensure_time(max_age_s=120)
        self.assertGreater(acct._last_sync, 0)


if __name__ == "__main__":
    unittest.main()
