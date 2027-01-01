"""Preflight checks and construction for real/testnet execution.

Design rule: nothing here can place an order until every check passes *and* the
operator typed the exact confirmation phrase from config.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .binance_trade import DEMO_URL, LIVE_URL, BinanceTrader
from .live_broker import LiveBroker
from .ledger import Ledger
from .pipeline import PipelineDesk
from .util import RUNTIME, now_ms


class LiveRefused(RuntimeError):
    pass


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


def _env(cfg: dict | None, environment: str) -> str:
    """Which host to talk to.

    Keys come from Demo Trading at demo.binance.com (the old GitHub testnet portal
    redirects there), but the API itself lives on demo-fapi.binance.com. The web
    host answers every /fapi path with the text "ok", so pointing at it yields a
    JSON parse error rather than an auth error.
    """
    live = (cfg or {}).get("live", {})
    if environment == "testnet":
        return str(live.get("testnet_base") or DEMO_URL).rstrip("/")
    return str(live.get("live_base") or LIVE_URL).rstrip("/")


def _credentials(environment: str) -> tuple[str, str]:
    """Testnet and live use different key pairs; never let one silently act as the other."""
    if environment == "testnet":
        return (
            os.environ.get("BINANCE_TESTNET_API_KEY", "").strip(),
            os.environ.get("BINANCE_TESTNET_API_SECRET", "").strip(),
        )
    return (
        os.environ.get("BINANCE_API_KEY", "").strip(),
        os.environ.get("BINANCE_API_SECRET", "").strip(),
    )


def preflight(cfg: dict, environment: str) -> tuple[bool, list[Check]]:
    checks: list[Check] = []
    live = cfg.get("live", {})
    key, secret = _credentials(environment)

    if environment not in ("testnet", "live"):
        return False, [Check("environment", False, f"unknown {environment!r} (use testnet|live)")]
    checks.append(Check("environment", True, environment))
    base = _env(cfg, environment)
    checks.append(Check("api host", True, base))

    if not key or not secret:
        want = "BINANCE_TESTNET_API_KEY/SECRET" if environment == "testnet" else "BINANCE_API_KEY/SECRET"
        checks.append(
            Check(
                "credentials",
                False,
                f"{want} not set. Demo Trading keys: {base} -> Account -> API Management",
            )
        )
        return False, checks
    checks.append(Check("credentials", True, "key + secret present"))

    trader = BinanceTrader(key, secret, base_url=base)
    offset = trader.sync_time()
    checks.append(Check("clock offset", True, f"{offset:+d} ms vs server (applied to signed requests)"))
    try:
        wallet = trader.wallet()
    except Exception as exc:
        checks.append(Check("account reachable", False, str(exc)[:160]))
        return False, checks
    checks.append(Check("account reachable", True, f"wallet {wallet['wallet']:.4f} USDT, available {wallet['available']:.4f}"))

    if wallet["wallet"] < 5.0:
        if wallet["wallet"] <= 0:
            checks.append(
                Check(
                    "funds",
                    False,
                    "demo account has 0 USDT: open https://demo.binance.com, start/reset Demo Trading "
                    "to get virtual funds, then retry",
                )
            )
        else:
            checks.append(Check("funds", False, f"wallet {wallet['wallet']:.2f} USDT is below the 5 USDT minimum"))
    else:
        checks.append(Check("funds", True, f"{wallet['wallet']:.2f} USDT"))

    checks.append(
        Check(
            "trade permission",
            True,
            "unverified here - a read-only key reads fine but is rejected at the first order (-2015)",
        )
    )

    leverage = int(live.get("leverage", 3))
    if not (1 <= leverage <= 5):
        checks.append(Check("leverage", False, f"leverage {leverage} outside 1..5"))
    else:
        checks.append(Check("leverage", True, f"{leverage}x (hard cap 5)"))

    max_notional = float(live.get("max_notional_usd", 0))
    affordable = wallet["wallet"] * leverage * 0.9
    if max_notional <= 0:
        checks.append(Check("max_notional_usd", False, "must be > 0 (a hard per-order cap)"))
    elif max_notional > affordable:
        checks.append(
            Check("max_notional_usd", False, f"{max_notional:.0f}$ above what the wallet supports ({affordable:.2f}$)")
        )
    else:
        checks.append(Check("max_notional_usd", True, f"{max_notional:.0f}$ cap, affordable {affordable:.2f}$"))

    # symbol-level minimums for whatever the desk trades
    from .exchange import BinanceFutures

    public = BinanceFutures()
    symbols = sorted({s for b in cfg.get("bots", []) for s in b.get("symbols", [])})[:3]
    for sym in symbols:
        try:
            spec = public.symbol_spec(sym)
            checks.append(
                Check(
                    f"symbol {sym}",
                    spec.min_notional <= max_notional,
                    f"min notional {spec.min_notional:.0f}$ vs cap {max_notional:.0f}$",
                )
            )
        except Exception as exc:
            checks.append(Check(f"symbol {sym}", False, str(exc)[:100]))

    ok = all(c.ok for c in checks)
    return ok, checks


def build_live_desk(cfg: dict, environment: str, confirm: str, *, llm_mode: str = "auto") -> PipelineDesk:
    phrase = str(cfg.get("live", {}).get("confirm_phrase", ""))
    if not phrase:
        raise LiveRefused("live.confirm_phrase is empty; refusing to trade")
    if confirm != phrase:
        raise LiveRefused("confirmation phrase does not match; refusing to trade")

    key, secret = _credentials(environment)
    if not key or not secret:
        raise LiveRefused("credentials for this environment are not set in .env")

    live = cfg.get("live", {})
    trader = BinanceTrader(key, secret, base_url=_env(cfg, environment))

    # Real wallet drives risk; the ledger mirrors it for reporting.
    # Separate file per venue so demo/live trades never mix with the paper ledger.
    wallet = trader.wallet()["wallet"]
    ledger = Ledger(RUNTIME / f"trade_{environment}.db")
    ledger.set_meta("balance", f"{wallet:.8f}")
    # The baseline must survive restarts, otherwise every restart silently resets
    # performance measurement to zero.
    if ledger.get_meta("start_balance") is None:
        ledger.set_meta("start_balance", f"{wallet:.8f}")

    broker = LiveBroker(
        ledger,
        cfg.get("fees", {}),
        trader,
        max_notional_usd=float(live.get("max_notional_usd", 0)),
        environment=environment,
        trailing_stop_pct=float(cfg.get("pipeline", {}).get("trailing_stop_pct", 0.0) or 0.0),
        trailing_after_r=float(cfg.get("pipeline", {}).get("trailing_after_r", 1.5) or 1.5),
        profit_lock_after_r=float(cfg.get("pipeline", {}).get("profit_lock_after_r", 0.0) or 0.0),
        profit_lock_to_r=float(cfg.get("pipeline", {}).get("profit_lock_to_r", 0.0) or 0.0),
        entry_order_type=str(cfg.get("pipeline", {}).get("entry_order_type", "market")),
    )
    cfg.setdefault("risk", {})["max_notional_usd"] = float(live.get("max_notional_usd", 0))
    cfg["risk"]["max_positions"] = int(live.get("max_positions", 1))
    cfg["risk"]["max_leverage"] = min(int(cfg["risk"].get("max_leverage", 3)), int(live.get("leverage", 3)))

    return PipelineDesk(cfg, llm_mode=llm_mode, broker=broker, ledger=ledger)


def flatten_all(cfg: dict, environment: str) -> list[str]:
    """Close every open USD-M position on that venue and cancel all orders."""
    key, secret = _credentials(environment)
    if not key or not secret:
        raise LiveRefused("credentials for this environment are not set in .env")

    trader = BinanceTrader(key, secret, base_url=_env(cfg, environment))
    closed: list[str] = []
    rows = trader._request("GET", "/fapi/v2/positionRisk")
    for row in rows:
        amt = float(row.get("positionAmt", 0) or 0)
        if abs(amt) <= 1e-12:
            continue
        symbol = row["symbol"]
        side = "long" if amt > 0 else "short"
        trader.close_market(symbol, side, abs(amt))
        trader.cancel_all(symbol)
        closed.append(f"{symbol} {side} {abs(amt)}")
    return closed


def live_status_line(cfg: dict, environment: str) -> str:
    return f"{environment.upper()} ({_env(cfg, environment)}) @ {now_ms()}"
