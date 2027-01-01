"""Signed Binance USD-M trading endpoints (order placement, positions, fills).

Everything here changes real state, so it is deliberately small and explicit:
market entry, exchange-side protective stops, cancel-all, position lookup.

Base URL decides the venue:
  testnet -> https://testnet.binancefuture.com  (free, fake money)
  live    -> https://fapi.binance.com           (real money)
"""

from __future__ import annotations

import json
import time
from urllib.parse import urlencode, urlparse, parse_qs

from .binance_account import AccountError, BinanceAccount
from .util import ApiError, now_ms

TESTNET_URL = "https://testnet.binancefuture.com"
DEMO_URL = "https://demo-fapi.binance.com"
LIVE_URL = "https://fapi.binance.com"


class TradeError(RuntimeError):
    """Order rejected or not filled."""


class BinanceTrader(BinanceAccount):
    def __init__(self, api_key: str, api_secret: str, base_url: str = TESTNET_URL, **kw):
        super().__init__(api_key, api_secret, base_url=base_url, **kw)
        # demo-fapi.binance.com ends with "fapi.binance.com", so compare exactly.
        self.environment = "live" if base_url.rstrip("/") == LIVE_URL else "testnet"
        self._info = None
        self._info_ts = 0.0

    # ------------------------------------------------------------------ transport
    def _request(self, method: str, path: str, params: dict | None = None):
        if not self.configured:
            raise AccountError("Binance API key/secret are not configured")
        self.ensure_time()
        for attempt in range(2):
            payload = {k: v for k, v in (params or {}).items() if v is not None}
            payload["timestamp"] = now_ms() + self.time_offset_ms
            payload["recvWindow"] = self.recv_window
            query = urlencode(payload)
            import hashlib
            import hmac

            signature = hmac.new(
                self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
            ).hexdigest()
            url = f"{self.base_url}{path}?{query}&signature={signature}"
            try:
                return self._fetch(
                    url, method=method, headers={"X-MBX-APIKEY": self.api_key}, timeout=self.timeout
                )
            except ApiError as exc:
                if exc.status == 400 and "-1021" in exc.body and attempt == 0:
                    self.sync_time()  # stale offset: resync and retry once
                    continue
                if exc.status in (401, 403):
                    raise AccountError("key rejected (401/403): futures permission or IP whitelist") from None
                raise TradeError(f"HTTP {exc.status}: {exc.body[:200]}") from None
            except ConnectionError as exc:
                raise TradeError(f"no response: {exc}") from None
        raise TradeError("timestamp rejected twice (-1021)")

    # ------------------------------------------------------------------ account
    def position_amount(self, symbol: str) -> float:
        rows = self._request("GET", "/fapi/v2/positionRisk", {"symbol": symbol.upper()})
        return float(rows[0].get("positionAmt", 0.0)) if rows else 0.0

    def wallet(self) -> dict:
        acct = self.account()
        return {
            "wallet": float(acct.get("totalWalletBalance", 0.0)),
            "available": float(acct.get("availableBalance", 0.0)),
            "unrealized": float(acct.get("totalUnrealizedProfit", 0.0)),
        }

    # ------------------------------------------------------------------ orders
    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._request("POST", "/fapi/v1/leverage", {"symbol": symbol.upper(), "leverage": int(leverage)})

    def market_order(self, symbol: str, side: str, qty: float) -> dict:
        """side: 'BUY' or 'SELL'. Returns the RESULT payload (avgPrice, executedQty)."""
        return self._request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": symbol.upper(),
                "side": side,
                "type": "MARKET",
                "quantity": qty,
                "newOrderRespType": "RESULT",
            },
        )

    # ------------------------------------------------------------------ listings
    def exchange_info(self) -> dict:
        """Instrument list for THIS venue (demo and live differ). Cached 1h."""
        if self._info is None or (time.time() - self._info_ts) > 3600:
            self._info = self._fetch(f"{self.base_url}/fapi/v1/exchangeInfo", timeout=self.timeout)
            self._info_ts = time.time()
        return self._info

    def is_tradable(self, symbol: str) -> bool:
        """False when the symbol is not a TRADING perpetual on this venue."""
        try:
            info = self.exchange_info()
            for s in info.get("symbols", []):
                if s.get("symbol") == symbol.upper():
                    if s.get("status") != "TRADING":
                        return False
                    return s.get("contractType", "PERPETUAL") == "PERPETUAL"
            return False
        except Exception:
            return True  # never block trading because listings could not be read

    # ------------------------------------------------------------------ positions
    def position_entry_price(self, symbol: str) -> float:
        rows = self._request("GET", "/fapi/v2/positionRisk", {"symbol": symbol.upper()})
        for r in rows:
            if abs(float(r.get("positionAmt", 0) or 0)) > 0:
                return float(r.get("entryPrice", 0) or 0)
        return 0.0

    def last_trade_price(self, symbol: str, side: str | None = None) -> float:
        side = (side or "").upper()
        for t in reversed(self.user_trades(symbol, 10)):
            if side and t.get("side") and t["side"].upper() != side:
                continue
            price = float(t.get("price") or 0)
            if price > 0:
                return price
        return 0.0

    # ------------------------------------------------------------------ algo orders
    # Since 2025-12-09 conditional orders (STOP_MARKET / TAKE_PROFIT_MARKET) are
    # rejected on /fapi/v1/order with -4120. They live on /fapi/v1/algoOrder:
    #   * algoType=CONDITIONAL
    #   * triggerPrice (NOT stopPrice -- the old name is accepted but never fires)
    #   * closePosition is unsupported -> quantity + reduceOnly=true
    #   * response uses algoId, cancel is DELETE with symbol+algoId
    def algo_protective(self, symbol: str, close_side: str, order_type: str, trigger: float, qty: float) -> dict:
        return self._request(
            "POST",
            "/fapi/v1/algoOrder",
            {
                "symbol": symbol.upper(),
                "side": close_side,
                "type": order_type,
                "algoType": "CONDITIONAL",
                "triggerPrice": str(trigger),
                "quantity": str(qty),
                "reduceOnly": "true",
                "workingType": "MARK_PRICE",
            },
        )

    def limit_order(self, symbol: str, side: str, qty: float, price: float, time_in_force: str = "GTC") -> dict:
        return self._request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": symbol.upper(),
                "side": side,
                "type": "LIMIT",
                "quantity": qty,
                "price": price,
                "timeInForce": time_in_force,
                "newOrderRespType": "RESULT",
            },
        )

    def order_status(self, symbol: str, order_id) -> dict:
        return self._request("GET", "/fapi/v1/order", {"symbol": symbol.upper(), "orderId": order_id})

    def cancel_order(self, symbol: str, order_id) -> dict:
        return self._request("DELETE", "/fapi/v1/order", {"symbol": symbol.upper(), "orderId": order_id})

    def protective_stop(self, symbol: str, close_side: str, qty: float, stop_price: float) -> dict:
        return self.algo_protective(symbol, close_side, "STOP_MARKET", stop_price, qty)

    def protective_take(self, symbol: str, close_side: str, qty: float, take_price: float) -> dict:
        return self.algo_protective(symbol, close_side, "TAKE_PROFIT_MARKET", take_price, qty)

    def open_algo_orders(self, symbol: str) -> list[dict]:
        res = self._request("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol.upper()})
        if isinstance(res, dict):
            return res.get("orders", []) or []
        return res or []

    def cancel_algo(self, symbol: str, algo_id) -> None:
        try:
            self._request("DELETE", "/fapi/v1/algoOrder", {"symbol": symbol.upper(), "algoId": algo_id})
        except (AccountError, TradeError):
            pass

    def cancel_all(self, symbol: str) -> None:
        # normal orders
        try:
            self._request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol.upper()})
        except (AccountError, TradeError):
            pass
        # conditional orders live on a separate list
        for order in self.open_algo_orders(symbol):
            self.cancel_algo(symbol, order.get("algoId"))

    def close_market(self, symbol: str, current_side: str, qty: float) -> dict:
        side = "SELL" if current_side == "long" else "BUY"
        return self._request(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": symbol.upper(),
                "side": side,
                "type": "MARKET",
                "quantity": qty,
                "reduceOnly": "true",
                "newOrderRespType": "RESULT",
            },
        )

    def income(
        self,
        income_type: str | None = None,
        start_ms: int | None = None,
        limit: int = 1000,
        symbol: str | None = None,
        end_ms: int | None = None,
    ) -> list[dict]:
        """Exchange-truth cash movements: REALIZED_PNL, COMMISSION, FUNDING_FEE, ..."""
        params: dict = {"limit": limit}
        if income_type:
            params["incomeType"] = income_type
        if start_ms:
            params["startTime"] = int(start_ms)
        if end_ms:
            params["endTime"] = int(end_ms)
        if symbol:
            params["symbol"] = symbol.upper()
        return self._request("GET", "/fapi/v1/income", params)

    def user_trades(self, symbol: str, limit: int = 5) -> list[dict]:
        return self._request("GET", "/fapi/v1/userTrades", {"symbol": symbol.upper(), "limit": limit})

    def open_orders(self, symbol: str) -> list[dict]:
        return self._request("GET", "/fapi/v1/openOrders", {"symbol": symbol.upper()})
