"""Binance USD-M futures: public market-data client and symbol metadata.

Only public endpoints are used, so paper trading needs no API key, no signature
and carries no account risk. All methods are read-only GETs.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .util import ApiError, RUNTIME, http_json, now_ms

FAPI = "https://fapi.binance.com"
MAX_WEIGHT_PER_MIN = 2400
WEIGHT_SOFT_CAP = 1800  # stay well below the ban threshold


@dataclass(frozen=True)
class Candle:
    open_ms: int
    close_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float = 0.0
    trades: int = 0
    taker_buy_volume: float = 0.0
    taker_buy_quote_volume: float = 0.0

    @property
    def is_closed(self) -> bool:
        return now_ms() >= self.close_ms


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    min_notional: float
    step: float
    tick: float
    min_qty: float
    max_qty: float

    def round_qty(self, qty: float) -> float:
        from .util import round_step

        if qty < self.min_qty:
            return 0.0
        q = round_step(qty, self.step)
        return q if q <= self.max_qty else 0.0

    def ceil_qty(self, qty: float) -> float:
        """Round up to the lot step, respecting minQty (min-notional orders need this)."""
        from .util import ceil_step

        q = ceil_step(max(qty, self.min_qty), self.step)
        return q if q <= self.max_qty else 0.0

    def round_price(self, price: float) -> float:
        from .util import round_tick

        return round_tick(price, self.tick)


class BinanceFutures:
    """Read-only client for Binance USD-M perpetual futures."""

    def __init__(self, base_url: str = FAPI, timeout: float = 20.0, cache_ttl_s: int = 3600):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.cache_ttl_s = cache_ttl_s
        self.used_weight = 0
        self._weight_window = time.time()
        self._info_cache: dict[str, Any] | None = None
        self._info_ts = 0.0
        self._tickers_cache: list[dict] | None = None
        self._tickers_ts = 0.0
        self._cache_file = RUNTIME / "exchange_info.json"

    # ------------------------------------------------------------------ transport
    def _get(self, path: str, params: dict[str, Any] | None = None, attempts: int = 3) -> Any:
        url = f"{self.base_url}{path}"
        if params:
            from urllib.parse import urlencode

            cleaned = {k: v for k, v in params.items() if v is not None}
            url = f"{url}?{urlencode(cleaned)}"

        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                self._respect_weight()
                result = http_json(url, timeout=self.timeout)
                self._add_weight(self._cost(path, params))
                return result
            except ApiError as exc:
                last_exc = exc
                if exc.status in (418, 429):
                    retry_after = _retry_after(exc.headers, default=5.0 * (attempt + 1))
                    time.sleep(min(retry_after, 30.0))
                    continue
                if exc.status >= 500:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            except ConnectionError as exc:
                last_exc = exc
                time.sleep(1.5 * (attempt + 1))
        raise ConnectionError(f"GET {path} failed after {attempts} attempts: {last_exc}")

    @staticmethod
    def _cost(path: str, params: dict[str, Any] | None) -> int:
        """Approximate Binance request weight so a wide scan stays inside the limit."""
        params = params or {}
        if path == "/fapi/v1/ticker/24hr":
            return 40 if "symbol" not in params else 1
        if path == "/fapi/v1/klines":
            try:
                limit = int(params.get("limit", 500))
            except (TypeError, ValueError):
                limit = 500
            if limit <= 100:
                return 1
            return 2 if limit <= 500 else 5
        if path == "/fapi/v1/bookTicker":
            return 2
        if path == "/fapi/v1/depth":
            return 5 if int(params.get("limit", 100)) <= 100 else 10
        return 1

    def _add_weight(self, cost: int) -> None:
        now = time.time()
        if now - self._weight_window >= 60:
            self._weight_window = now
            self.used_weight = 0
        self.used_weight += cost

    def _respect_weight(self) -> None:
        if self.used_weight >= WEIGHT_SOFT_CAP:
            sleep_s = 60 - (time.time() % 60) + 0.5
            time.sleep(max(0.5, sleep_s))
            self.used_weight = 0
            self._weight_window = time.time()

    # ------------------------------------------------------------------ endpoints
    def ping(self) -> bool:
        try:
            self._get("/fapi/v1/ping")
            return True
        except Exception:
            return False

    def server_time(self) -> int:
        data = self._get("/fapi/v1/time")
        return int(data["serverTime"])

    def klines(self, symbol: str, interval: str, limit: int = 300) -> list[Candle]:
        """Closed + possibly-forming candles, oldest first. limit is capped at 1500."""
        limit = max(10, min(int(limit), 1500))
        rows = self._get(
            "/fapi/v1/klines",
            {"symbol": symbol.upper(), "interval": interval, "limit": limit},
        )
        out: list[Candle] = []
        for r in rows:
            out.append(
                Candle(
                    open_ms=int(r[0]),
                    close_ms=int(r[6]),
                    open=float(r[1]),
                    high=float(r[2]),
                    low=float(r[3]),
                    close=float(r[4]),
                    volume=float(r[5]),
                    quote_volume=float(r[7]),
                    trades=int(r[8]),
                    taker_buy_volume=float(r[9]),
                    taker_buy_quote_volume=float(r[10]),
                )
            )
        return out

    def closed_klines(self, symbol: str, interval: str, limit: int = 300) -> list[Candle]:
        """Candles excluding the currently-forming one."""
        candles = self.klines(symbol, interval, limit)
        return [c for c in candles if c.is_closed]

    def mark_price(self, symbol: str) -> dict[str, float]:
        d = self._get("/fapi/v1/premiumIndex", {"symbol": symbol.upper()})
        return {
            "mark": float(d["markPrice"]),
            "index": float(d["indexPrice"]),
            "funding_rate": float(d["lastFundingRate"]),
            "next_funding": int(d["nextFundingTime"]),
        }

    def book_ticker(self, symbol: str) -> dict[str, float]:
        d = self._get("/fapi/v1/ticker/bookTicker", {"symbol": symbol.upper()})
        bid, ask = float(d["bidPrice"]), float(d["askPrice"])
        mid = (bid + ask) / 2 if bid and ask else 0.0
        spread_bps = ((ask - bid) / mid * 10_000) if mid else 0.0
        return {"bid": bid, "ask": ask, "mid": mid, "spread_bps": spread_bps}

    def ticker_24h(self, symbol: str) -> dict[str, float]:
        d = self._get("/fapi/v1/ticker/24hr", {"symbol": symbol.upper()})
        return {
            "last": float(d["lastPrice"]),
            "change_pct": float(d["priceChangePercent"]),
            "quote_volume": float(d["quoteVolume"]),
        }

    def all_24h_tickers(self, ttl_s: int = 60) -> list[dict]:
        """Every symbol's 24h stats in one call (weight 40). Cached briefly."""
        if self._tickers_cache is not None and (time.time() - self._tickers_ts) < ttl_s:
            return self._tickers_cache
        data = self._get("/fapi/v1/ticker/24hr")
        self._tickers_cache = data
        self._tickers_ts = time.time()
        return data

    # ------------------------------------------------------------------ metadata
    def exchange_info(self) -> dict[str, Any]:
        if self._info_cache and (time.time() - self._info_ts) < self.cache_ttl_s:
            return self._info_cache
        if self._cache_file.exists():
            try:
                cached = json.loads(self._cache_file.read_text(encoding="utf-8"))
                if time.time() - cached.get("_ts", 0) < self.cache_ttl_s:
                    self._info_cache = cached["data"]
                    self._info_ts = cached["_ts"]
                    return self._info_cache
            except (OSError, ValueError, KeyError):
                pass

        data = self._get("/fapi/v1/exchangeInfo")
        self._info_cache = data
        self._info_ts = time.time()
        try:
            RUNTIME.mkdir(parents=True, exist_ok=True)
            self._cache_file.write_text(
                json.dumps({"ts": self._info_ts, "_ts": self._info_ts, "data": data}),
                encoding="utf-8",
            )
        except OSError:
            pass
        return data

    def usdt_perpetuals(self) -> dict[str, dict[str, Any]]:
        info = self.exchange_info()
        out = {}
        for s in info["symbols"]:
            if (
                s.get("contractType") == "PERPETUAL"
                and s.get("quoteAsset") == "USDT"
                and s.get("status") == "TRADING"
            ):
                out[s["symbol"]] = s
        return out

    def symbol_spec(self, symbol: str) -> SymbolSpec:
        syms = self.usdt_perpetuals()
        s = syms.get(symbol.upper())
        if not s:
            raise KeyError(f"{symbol} is not a TRADING USDT perpetual on Binance Futures")
        f = {x["filterType"]: x for x in s["filters"]}
        lot = f.get("LOT_SIZE", {})
        price = f.get("PRICE_FILTER", {})
        notional = f.get("MIN_NOTIONAL", {})
        return SymbolSpec(
            symbol=s["symbol"],
            min_notional=float(notional.get("notional", 5.0)),
            step=float(lot.get("stepSize", 0.001)),
            tick=float(price.get("tickSize", 0.01)),
            min_qty=float(lot.get("minQty", 0.0)),
            max_qty=float(lot.get("maxQty", 1e12)),
        )


def _retry_after(headers: dict, default: float = 5.0) -> float:
    for key in ("Retry-After", "retry-after"):
        if key in headers:
            try:
                return float(headers[key])
            except (TypeError, ValueError):
                pass
    return default


def fetch_symbol_specs(base_url: str = FAPI) -> dict[str, SymbolSpec]:
    """Convenience helper used by doctor/CLI."""
    client = BinanceFutures(base_url=base_url)
    specs: dict[str, SymbolSpec] = {}
    for sym in client.usdt_perpetuals():
        try:
            specs[sym] = client.symbol_spec(sym)
        except KeyError:
            continue
    return specs
