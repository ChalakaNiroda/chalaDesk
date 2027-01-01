"""Optional signed (read-only) Binance USD-M endpoints.

The trading loop never needs these: market data is public, so paper trading works
with no key at all. This module exists for account truth before going live --
your real fee tier, leverage brackets and balances.

Safety:
  * only read endpoints are called (account, balance, commission, leverage);
  * secrets are read from the environment and never logged or persisted;
  * a key with futures enabled but withdrawals disabled is the only kind to create.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from urllib.parse import urlencode
from .exchange import FAPI
from .util import ApiError, http_json, mask, now_ms


class AccountError(RuntimeError):
    """Key rejected or endpoint unavailable."""


class BinanceAccount:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = FAPI,
        timeout: float = 30.0,
        recv_window: int = 60000,
        fetch=None,
        clock_sync: bool = True,
    ):
        self.api_key = (api_key or "").strip()
        self.api_secret = (api_secret or "").strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.recv_window = recv_window
        self._fetch = fetch or http_json
        self._clock_sync = clock_sync
        self.time_offset_ms = 0
        self._time_synced = False
        self._last_sync = 0.0

    # ------------------------------------------------------------------ clock
    def sync_time(self) -> int:
        """Measure local-vs-server clock drift and apply it to signed requests.

        On a slow link a single sample is noisy (a 13 s RTT makes the midpoint
        estimate wrong by seconds), so take a few samples and keep the one with
        the smallest round trip. recvWindow (60 s) absorbs the rest.
        """
        best_rtt = None
        best_offset = 0
        for _ in range(3):
            try:
                started = now_ms()
                data = self._fetch(f"{self.base_url}/fapi/v1/time", timeout=self.timeout)
                finished = now_ms()
                rtt = finished - started
                offset = int(data["serverTime"]) - (started + finished) // 2
            except Exception:
                break
            if best_rtt is None or rtt < best_rtt:
                best_rtt, best_offset = rtt, offset
            if rtt < 300:  # good enough; no need to hammer a healthy link
                break
        self.time_offset_ms = best_offset
        self._time_synced = best_rtt is not None
        self._last_sync = time.time()
        return self.time_offset_ms

    def ensure_time(self, max_age_s: float = 120.0) -> None:
        if not self._clock_sync:
            return
        if not self._time_synced or (time.time() - self._last_sync) > max_age_s:
            self.sync_time()

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def describe(self) -> str:
        return f"binance key={mask(self.api_key)}"

    # ------------------------------------------------------------------ signing
    def sign(self, params: dict) -> str:
        query = urlencode(params)
        return hmac.new(self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()

    def signed_url(self, path: str, params: dict | None = None) -> str:
        payload = {k: v for k, v in (params or {}).items() if v is not None}
        payload["timestamp"] = now_ms() + self.time_offset_ms
        payload["recvWindow"] = self.recv_window
        query = urlencode(payload)
        signature = hmac.new(
            self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return f"{self.base_url}{path}?{query}&signature={signature}"

    def _get(self, path: str, params: dict | None = None) -> dict | list:
        if not self.configured:
            raise AccountError("BINANCE_API_KEY / BINANCE_API_SECRET are not set")
        self.ensure_time()
        for attempt in range(2):
            try:
                return self._fetch(
                    self.signed_url(path, params),
                    headers={"X-MBX-APIKEY": self.api_key},
                    timeout=self.timeout,
                )
            except ApiError as exc:
                if exc.status == 400 and "-1021" in exc.body and attempt == 0:
                    self.sync_time()  # stale offset: resync and retry once
                    continue
                if exc.status in (401, 403):
                    raise AccountError(
                        "key rejected (401/403): check the key, its Futures permission, and the IP whitelist"
                    ) from None
                if exc.status == 429:
                    raise AccountError("rate limited by Binance, try again shortly") from None
                raise AccountError(f"HTTP {exc.status}: {exc.body[:160]}") from None
            except ConnectionError as exc:
                raise AccountError(f"no response from Binance: {exc}") from None
        raise AccountError("timestamp rejected twice (-1021)")

    # ------------------------------------------------------------------ endpoints
    def account(self) -> dict:
        return self._get("/fapi/v2/account")  # type: ignore[return-value]

    def balances(self) -> list[dict]:
        return self._get("/fapi/v2/balance")  # type: ignore[return-value]

    def commission(self, symbol: str) -> dict:
        return self._get("/fapi/v1/commissionRate", {"symbol": symbol.upper()})  # type: ignore[return-value]

    def leverage_brackets(self) -> list[dict]:
        return self._get("/fapi/v1/leverageBracket")  # type: ignore[return-value]

    # ------------------------------------------------------------------ summary
    def summary(self) -> dict:
        acct = self.account()
        balances = [b for b in self.balances() if float(b.get("balance", 0)) > 0]
        return {
            "wallet": float(acct.get("totalWalletBalance", 0.0)),
            "available": float(acct.get("availableBalance", 0.0)),
            "unrealized": float(acct.get("totalUnrealizedProfit", 0.0)),
            "positions": int(acct.get("openPositions") or 0),
            "balances": balances,
        }

    def taker_bps(self, symbol: str) -> float:
        data = self.commission(symbol)
        rate = float(data.get("takerCommissionRate", 0.0))
        return round(rate * 10_000, 3)

    def health(self) -> tuple[bool, str]:
        try:
            bal = self.balances()
        except AccountError as exc:
            return False, str(exc)
        usdt = next((float(b.get("balance", 0)) for b in bal if b.get("asset") == "USDT"), 0.0)
        return True, f"read-only OK, {len(bal)} asset(s), USDT {usdt:.4f}"
