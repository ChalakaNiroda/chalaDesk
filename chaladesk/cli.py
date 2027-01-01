"""Command line entry point: python -m chaladesk <command>."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__
from .backtest import run_backtest
from .config import load_config, validate_config
from .diagnostics import run_doctor
from .engine import Desk
from .exchange import BinanceFutures
from .ledger import Ledger
from .lockfile import DeskLock
from .report import report, status
from .util import RUNTIME, load_env, now_ms, setup_logging


def _cfg(args) -> dict:
    cfg = load_config(args.config)
    problems = validate_config(cfg)
    if problems:
        print("config problems:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        raise SystemExit(2)
    return cfg


def cmd_doctor(args) -> int:
    cfg = _cfg(args)
    code, text = run_doctor(cfg, check_llm=not args.no_llm, probe_models=args.probe)
    print(text)
    print()
    print("result:", "all critical checks passed" if code == 0 else "fix the FAIL lines above first")
    return code


def _engine_mode(cfg: dict, args) -> str:
    mode = getattr(args, "mode", "auto") or "auto"
    if mode != "auto":
        return mode
    return "pipeline" if cfg.get("pipeline", {}).get("enabled") else "bots"


def _pipeline_marks(desk) -> dict[str, float]:
    symbols = sorted({p.symbol for p in desk.broker.positions.values()})
    marks, _, _ = desk._marks(symbols) if symbols else ({}, {}, {})
    return marks


def cmd_hunt(args) -> int:
    """Run exactly one pipeline cycle: Scout -> News -> Chart -> Skeptic -> Sizer -> Executor."""
    cfg = _cfg(args)
    from .pipeline import PipelineDesk

    lock = DeskLock()
    if not lock.acquire():
        print("another chalaDesk engine is already running; stop it first (Ctrl+C there).", file=sys.stderr)
        return 1
    desk = None
    try:
        desk = PipelineDesk(cfg, llm_mode=args.llm)
        summary = desk.run_once()
        print()
        print(
            f"cycle: candidates={summary['candidates']} opened={len(summary['opened'])} "
            f"closed={len(summary['closed'])} llm_calls={summary['llm_calls']} "
            f"equity={summary['equity']:.4f}"
        )
        if summary["skipped"]:
            print("skipped:", summary["skipped"])
        print()
        print(status(desk.ledger, cfg, _pipeline_marks(desk)))
        return 0
    finally:
        if desk is not None:
            desk.ledger.close()
        lock.release()


def cmd_once(args) -> int:
    cfg = _cfg(args)
    mode = _engine_mode(cfg, args)
    lock = DeskLock()
    if not lock.acquire():
        print("another chalaDesk engine is already running; stop it first (Ctrl+C there).", file=sys.stderr)
        return 1
    desk = None
    try:
        if mode == "pipeline":
            from .pipeline import PipelineDesk

            desk = PipelineDesk(cfg, llm_mode=args.llm)
            summary = desk.run_once()
            print()
            print(
                f"cycle: candidates={summary['candidates']} opened={len(summary['opened'])} "
                f"closed={len(summary['closed'])} llm_calls={summary['llm_calls']} "
                f"equity={summary['equity']:.4f}"
            )
            if summary["skipped"]:
                print("skipped:", summary["skipped"])
            print()
            print(status(desk.ledger, cfg, _pipeline_marks(desk)))
            return 0

        desk = Desk(cfg, llm_mode=args.llm)
        summary = desk.run_once(force=args.force)
        print()
        print(
            f"pass done: equity {summary['equity']:.4f} balance {summary['balance']:.4f} "
            f"open {summary['open_positions']} decisions {summary['decisions']} "
            f"entries {summary['entries']} closed {len(summary['closed'])}"
        )
        if summary["errors"]:
            print("errors:", "; ".join(summary["errors"][:5]))
        marks, _, _ = desk.read_market(desk.watch_symbols())
        print()
        print(status(desk.ledger, cfg, marks))
    finally:
        if desk is not None:
            desk.ledger.close()
        lock.release()
    return 0


def cmd_run(args) -> int:
    cfg = _cfg(args)
    mode = _engine_mode(cfg, args)
    lock = DeskLock()
    if not lock.acquire():
        print("another chalaDesk engine is already running; stop it first (Ctrl+C there).", file=sys.stderr)
        return 1
    try:
        print(f"chalaDesk {__version__} | config {args.config or 'config.json'} | mode={mode} | Ctrl+C to stop")
        if mode == "pipeline":
            from .pipeline import PipelineDesk

            desk = PipelineDesk(cfg, llm_mode=args.llm)
            desk.run(scan_seconds=args.poll, max_minutes=args.minutes)
        else:
            desk = Desk(cfg, llm_mode=args.llm)
            desk.run(poll_seconds=args.poll, max_minutes=args.minutes)
    finally:
        lock.release()
    return 0


def cmd_status(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger(args.db) if getattr(args, "db", None) else Ledger()
    marks: dict[str, float] = {}
    ex = BinanceFutures()
    for trade in ledger.open_trades():
        try:
            marks[trade["symbol"]] = ex.mark_price(trade["symbol"])["mark"]
        except Exception:
            pass
    print(status(ledger, cfg, marks))
    ledger.close()
    return 0


def cmd_report(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger(args.db) if getattr(args, "db", None) else Ledger()
    print(report(ledger, cfg))
    ledger.close()
    return 0


def cmd_reset(args) -> int:
    cfg = _cfg(args)
    ledger = Ledger()
    if not args.yes:
        answer = input("Delete all paper trades, decisions and equity history? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("aborted")
            return 1
    ledger.reset(float(cfg["account"]["start_balance"]))
    ledger.close()
    print(f"ledger reset to {cfg['account']['start_balance']} USDT (runtime/desk.db)")
    return 0


def dashboard_db_path(cfg: dict, args) -> Path:
    """Pick the ledger the dashboard should read: live by default when live is on."""
    if getattr(args, "db", None):
        return Path(args.db)
    env = getattr(args, "environment", None)
    live = cfg.get("live", {})
    if not env:
        env = live.get("environment", "live") if live.get("enabled") else "paper"
    if env == "live":
        return RUNTIME / "trade_live.db"
    if env == "testnet":
        return RUNTIME / "trade_testnet.db"
    return RUNTIME / "desk.db"


def cmd_dashboard(args) -> int:
    cfg = _cfg(args)
    from .server import serve

    path = dashboard_db_path(cfg, args)
    print(f"dashboard ledger: {path}")
    serve(cfg, db_path=path, port=args.port, environment=getattr(args, "environment", None))
    return 0


def cmd_backtest(args) -> int:
    cfg = _cfg(args)
    print(f"replaying {args.days} days of candles with the rule brain (no LLM)...")
    results = run_backtest(cfg, bot_name=args.bot, days=args.days)
    print()
    head = f"{'BOT':<13}{'SYMBOL':<10}{'TRADES':>7}{'WIN%':>7}{'PNL$':>10}{'MAXDD':>8}{'PF':>6}"
    print(head)
    print("-" * len(head))
    for r in results:
        if r.get("error"):
            print(f"{r['bot']:<13}{r['symbol']:<10}  ERROR {r['error'][:60]}")
            continue
        pf = f"{r['pf']:.2f}" if r["pf"] is not None else "n/a"
        print(
            f"{r['bot']:<13}{r['symbol']:<10}{r['n']:>7}{r['win_rate']:>7}{r['pnl']:>+10.4f}"
            f"{r['max_dd']:>7.2f}%{pf:>6}"
        )
    print()
    print("rejection reasons (the risk gates doing their job):")
    agg: dict[str, int] = {}
    for r in results:
        for k, v in (r.get("rejections") or {}).items():
            agg[k] = agg.get(k, 0) + v
    for k, v in sorted(agg.items(), key=lambda kv: -kv[1])[:10]:
        print(f"  {k:<28}{v}")
    print()
    print("reminder: this is a structural sanity check on the rule brain, not a PnL forecast.")
    return 0


def cmd_models(args) -> int:
    cfg = _cfg(args)
    from .llm import NvidiaLLM
    from .util import mask
    import os

    key = os.environ.get("NVIDIA_API_KEY", "")
    llm = NvidiaLLM(cfg["llm"], api_key=key)
    print(f"key: {mask(key)}")
    print(f"endpoint: {llm.base_url}")
    print(f"configured models ({len(llm.models)}):")
    for m in llm.models:
        print("  -", m)
    if args.probe:
        if not key:
            print("no NVIDIA_API_KEY, cannot probe")
            return 1
        print("\nprobing (one tiny call per model)...")
        working = []
        for item in llm.health():
            if item["ok"]:
                working.append(item["model"])
                print(f"  OK    {item['model']:<42}{item['latency_ms']} ms  '{item['detail']}'")
            else:
                print(f"  FAIL  {item['model']:<42}{item['detail']}")
        if working:
            llm.save_working_models(working)
            print(f"\nsaved {len(working)} working model(s) -> runtime/llm_models.json")
            return 0
        return 1
    return 0


def cmd_account(args) -> int:
    """Read-only check of your own Binance key: balance, fees, leverage brackets."""
    cfg = _cfg(args)
    from .binance_account import AccountError, BinanceAccount

    key = os.environ.get("BINANCE_API_KEY", "").strip()
    secret = os.environ.get("BINANCE_API_SECRET", "").strip()
    if not key or not secret:
        print("No Binance key configured (and none is needed for paper trading).")
        print("If you add one, put BINANCE_API_KEY / BINANCE_API_SECRET in .env,")
        print("futures permission only, withdrawals disabled.")
        return 1

    acct = BinanceAccount(key, secret)
    print(acct.describe())
    ok, detail = acct.health()
    print((" [OK  ] " if ok else " [FAIL] ") + detail)
    if not ok:
        return 1

    try:
        s = acct.summary()
        print(f" wallet {s['wallet']:.4f} USDT | available {s['available']:.4f} | unrealized {s['unrealized']:+.4f}")
        for b in s["balances"]:
            print(f"   {b.get('asset')}: {b.get('balance')}")
        symbol = (args.symbol or "BTCUSDT").upper()
        print(f" taker fee {symbol}: {acct.taker_bps(symbol):.2f} bps (chalaDesk assumes 5.0)")
        brackets = acct.leverage_brackets()
        for row in brackets:
            if row.get("symbol") == symbol:
                for b in row.get("brackets", [])[:3]:
                    print(
                        f"   leverage bracket: max {b.get('initialLeverage')}x up to notional {float(b.get('notionalCap', 0)):,.0f}"
                    )
    except AccountError as exc:
        print(f" [FAIL] {exc}")
        return 1
    return 0


def cmd_trade(args) -> int:
    """Real or testnet execution: preflight, confirmation phrase, then the pipeline."""
    cfg = _cfg(args)
    from .live import LiveRefused, build_live_desk, preflight

    live_cfg = cfg.get("live", {})
    environment = args.environment or live_cfg.get("environment", "testnet")

    ok, checks = preflight(cfg, environment)
    for c in checks:
        print(f" [{'OK  ' if c.ok else 'FAIL'}] {c.name:<22} {c.detail}")
    if not ok:
        print("\npreflight failed -- no orders were sent.")
        if environment == "testnet":
            print(" keys: https://demo.binance.com -> Account -> API Management -> Create API")
            print(" api:  https://demo-fapi.binance.com (the web host only answers 'ok', not JSON)")
            print(" funds: if the wallet shows 0, start/reset Demo Trading on demo.binance.com first")
            print(" add to .env:  BINANCE_TESTNET_API_KEY=...  and  BINANCE_TESTNET_API_SECRET=...")
        else:
            print(" add to .env:  BINANCE_API_KEY=...  and  BINANCE_API_SECRET=...")
            print(" the key needs Futures TRADING enabled (a read-only key cannot place orders); withdrawals OFF.")
        print(" check what is loaded with:  python -m chaladesk keys")
        return 1
    if args.dry_run:
        print("\npreflight passed. --dry-run: no orders sent.")
        return 0

    phrase = str(live_cfg.get("confirm_phrase", ""))
    if not live_cfg.get("enabled"):
        print('\nrefusing to trade: set "live": {"enabled": true} in config.json first')
        return 2
    if args.confirm != phrase:
        print(f'\nrefusing to trade: pass --confirm "{phrase}" to arm {environment.upper()}')
        return 2

    lock = DeskLock()
    if not lock.acquire():
        print("another chalaDesk engine is already running; stop it first.", file=sys.stderr)
        return 1
    try:
        desk = build_live_desk(cfg, environment, args.confirm, llm_mode=args.llm)
        cap = float(live_cfg.get("max_notional_usd", 0))
        print(
            f"\n*** {environment.upper()} TRADING *** notional cap {cap:.0f}$ | "
            f"max {live_cfg.get('max_positions', 1)} position(s) | Ctrl+C stops new trades"
        )
        print("open positions stay protected by exchange-side stop orders after you exit.\n")
        if getattr(args, "once", False):
            summary = desk.run_once()
            print(
                f"cycle: candidates={summary['candidates']} opened={len(summary['opened'])} "
                f"closed={len(summary['closed'])} llm_calls={summary['llm_calls']} "
                f"equity={summary['equity']:.4f}"
            )
            if summary["skipped"]:
                print("skipped:", summary["skipped"])
            if summary["opened"]:
                print("opened:", summary["opened"])
            return 0
        desk.run(scan_seconds=args.poll, max_minutes=args.minutes)
    except LiveRefused as exc:
        print(f"refused: {exc}")
        return 2
    finally:
        lock.release()
    return 0


def cmd_flatten(args) -> int:
    """Kill switch: market-close every open position and cancel all orders."""
    cfg = _cfg(args)
    from .live import flatten_all

    environment = args.environment or cfg.get("live", {}).get("environment", "testnet")
    if not args.yes:
        print(f"Would close ALL open {environment} positions and cancel orders. Re-run with --yes.")
        return 1
    closed = flatten_all(cfg, environment)
    if not closed:
        print("no open positions.")
        return 0
    for line in closed:
        print("closed", line)
    return 0


def cmd_reconcile(args) -> int:
    """Rewrite ledger trade PnL from Binance's income statement."""
    cfg = _cfg(args)
    from .analysis import reconcile_ledger
    from .binance_trade import BinanceTrader
    from .live import _credentials, _env

    environment = args.environment or cfg.get("live", {}).get("environment", "testnet")
    key, secret = _credentials(environment)
    if not key or not secret:
        print("no credentials for this environment")
        return 1
    trader = BinanceTrader(key, secret, base_url=_env(cfg, environment))
    path = RUNTIME / f"trade_{environment}.db"
    ledger = Ledger(path)
    try:
        result = reconcile_ledger(trader, ledger)
        print(f"reconciled {result['updated']} of {result['total_trades']} closed trades from exchange income")
        if result.get("cleared_blocks"):
            print("cleared stale loss blocks for: " + ", ".join(sorted(set(result["cleared_blocks"]))))
    finally:
        ledger.close()
    return 0


def cmd_walkforward(args) -> int:
    cfg = _cfg(args)
    from .backtest import run_walk_forward

    if args.symbols:
        cfg["pipeline"]["rule_symbols"] = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if args.interval:
        cfg["pipeline"]["rule_interval"] = args.interval
    print(f"walk-forward: {args.days}d of {args.interval or cfg['pipeline'].get('rule_interval')} data, {args.window}d windows, step {args.step}d")
    results = run_walk_forward(cfg, bot_name=args.bot, days=args.days, window_days=args.window, step_days=args.step)
    for r in results:
        if r.get("error"):
            print(f"{r['symbol']}: ERROR {r['error'][:80]}")
            continue
        print(f"{r['symbol']:<10} windows={len(r['windows'])} trades={r['n']} win%={r['win_rate']} pnl={r['pnl']:+.4f} pf={r['pf']} positive_windows={r['positive_windows']}/{len(r['windows'])}")
    return 0


def cmd_calibration(args) -> int:
    cfg = _cfg(args)
    from .analysis import prediction_calibration

    path = args.db or (RUNTIME / f"trade_{args.environment or cfg.get('live', {}).get('environment', 'live')}.db")
    ledger = Ledger(path)
    try:
        result = prediction_calibration(ledger)
    finally:
        ledger.close()
    if not result["n"]:
        print("No stored prediction outcomes yet. Restart the engine and let it make predictions.")
        return 0
    print(f"prediction samples: {result['n']}  brier: {result['brier']}  mean_prob: {result['mean_prob']}  actual_win_rate: {result['win_rate']}")
    for bucket, v in result["buckets"].items():
        print(f"  {bucket}: n={v['n']} mean_prob={v['mean_prob']} actual={v['actual']}")
    return 0


def cmd_verify(args) -> int:
    """Reconcile the local ledger against Binance's own income statement."""
    cfg = _cfg(args)
    from collections import defaultdict

    from .binance_trade import BinanceTrader
    from .live import _credentials, _env

    environment = args.environment or cfg.get("live", {}).get("environment", "testnet")
    key, secret = _credentials(environment)
    if not key or not secret:
        print("no credentials for this environment")
        return 1
    trader = BinanceTrader(key, secret, base_url=_env(cfg, environment))

    path = RUNTIME / f"trade_{environment}.db"
    ledger = Ledger(path) if path.exists() else None
    since = None
    ledger_net = 0.0
    ledger_start = None
    ledger_balance = None
    if ledger is not None:
        row = ledger.conn.execute("SELECT MIN(opened_at) FROM trades").fetchone()
        since = row[0] if row else None
        ledger_net = ledger.conn.execute(
            "SELECT COALESCE(SUM(pnl),0) FROM trades WHERE closed_at IS NOT NULL"
        ).fetchone()[0]
        ledger_start = ledger.get_float("start_balance", 0.0)
        ledger_balance = ledger.get_float("balance", 0.0)

    since = since or (now_ms() - 7 * 86_400_000)
    rows = trader.income(start_ms=since - 3600_000, limit=1000)
    sums: dict[str, float] = defaultdict(float)
    for r in rows:
        try:
            sums[str(r.get("incomeType"))] += float(r.get("income", 0))
        except (TypeError, ValueError):
            continue
    net = sum(sums.values())
    wallet = trader.wallet()

    print(f"exchange income since {since}:")
    for kind, value in sorted(sums.items(), key=lambda kv: -abs(kv[1])):
        print(f"  {kind:<18} {value:+10.4f}")
    print(f"  {'NET':<18} {net:+10.4f}")
    print()
    implied_start = wallet["wallet"] - net
    print(f"wallet now            {wallet['wallet']:.4f}")
    print(f"implied start wallet  {implied_start:.4f}")
    print(f"exchange net          {net:+.4f}")
    print()
    print(f"ledger net (trades)   {ledger_net:+.4f}")
    print(f"ledger start          {ledger_start if ledger_start is None else f'{ledger_start:.4f}'}")
    print(f"ledger balance        {ledger_balance if ledger_balance is None else f'{ledger_balance:.4f}'}")
    if ledger_start:
        print(f"ledger drift vs start {ledger_balance - ledger_start:+.4f}")
    diff = ledger_net - net
    print()
    print(f"RECONCILIATION DIFF   {diff:+.4f} USDT", "-> OK" if abs(diff) < 0.05 else "-> MISMATCH")
    if ledger is not None:
        ledger.close()
    return 0 if abs(diff) < 0.05 else 2


def cmd_keys(args) -> int:
    """Show which credential sets are loaded — never prints a secret."""
    from .util import mask

    rows = [
        ("nvidia", "NVIDIA_API_KEY", None, "build.nvidia.com"),
        ("testnet", "BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET", "testnet.binancefuture.com"),
        ("live", "BINANCE_API_KEY", "BINANCE_API_SECRET", "binance.com -> API Management"),
    ]
    w = max(len(r[1]) for r in rows)
    for label, key_name, secret_name, where in rows:
        key = os.environ.get(key_name, "").strip()
        secret = os.environ.get(secret_name, "").strip() if secret_name else ""
        key_state = f"set {mask(key)}" if key else "missing"
        secret_state = ("set" if secret else "missing") if secret_name else "-"
        print(f" {label:<8} {key_name:<{w}}  key: {key_state:<24} secret: {secret_state}")
        if not key:
            print(f"          get it at {where}")
    print("\n .env is loaded automatically; edit it and re-run this command.")
    from .util import find_commented_env_keys

    commented = find_commented_env_keys()
    if commented:
        print("\n WARNING: these keys are present but still commented out in .env:")
        for name in commented:
            print(f"   # {name}=...   <- remove the leading '#'")
    return 0


def cmd_selftest(args) -> int:
    """Prove the real order path end-to-end with one minimum-size round trip."""
    cfg = _cfg(args)
    import time as _time

    from .binance_trade import BinanceTrader
    from .exchange import BinanceFutures
    from .live import LiveRefused, _credentials, _env, preflight

    environment = args.environment or cfg.get("live", {}).get("environment", "testnet")
    live_cfg = cfg.get("live", {})
    ok, checks = preflight(cfg, environment)
    for c in checks:
        print(f" [{'OK  ' if c.ok else 'FAIL'}] {c.name:<22} {c.detail}")
    if not ok:
        print("\npreflight failed -- nothing sent.")
        return 1
    if not live_cfg.get("enabled"):
        print('\nrefusing: set "live": {"enabled": true} in config.json')
        return 2
    phrase = str(live_cfg.get("confirm_phrase", ""))
    if args.confirm != phrase:
        print(f'\nrefusing: pass --confirm "{phrase}"')
        return 2

    key, secret = _credentials(environment)
    trader = BinanceTrader(key, secret, base_url=_env(cfg, environment))
    public = BinanceFutures()
    symbol = (args.symbol or "SOLUSDT").upper()
    spec = public.symbol_spec(symbol)
    mark = public.mark_price(symbol)["mark"]

    qty = spec.ceil_qty(max(spec.min_qty, spec.min_notional / mark * 1.02))
    if qty <= 0:
        print(f"{symbol}: could not build a minimum quantity at {mark}")
        return 1
    notional = qty * mark
    cap = float(live_cfg.get("max_notional_usd", 0))
    if notional > cap:
        print(f"{symbol}: minimum notional {notional:.2f}$ exceeds cap {cap:.2f}$")
        return 1

    print(f"\nselftest on {environment}: {symbol} qty={qty} (~{notional:.2f}$ at {mark:.6f})")
    result = trader.market_order(symbol, "BUY", qty)
    filled = float(result.get("executedQty") or 0)
    avg = float(result.get("avgPrice") or 0)
    if filled > 0 and avg <= 0:
        avg = trader.position_entry_price(symbol) or trader.last_trade_price(symbol, "BUY")
    print(f"  market BUY  -> filled {filled} @ {avg}")
    if filled <= 0 or avg <= 0:
        print("  order did not fill cleanly; aborting")
        return 1

    stop_px = spec.round_price(round(avg * 0.99, 6))
    take_px = spec.round_price(round(avg * 1.02, 6))
    try:
        stop = trader.protective_stop(symbol, "SELL", filled, stop_px)
        take = trader.protective_take(symbol, "SELL", filled, take_px)
        print(f"  protective   -> stop algoId {stop.get('algoId')} take algoId {take.get('algoId')}")
    except Exception as exc:
        print(f"  protective orders FAILED: {exc}")
    finally:
        trader.cancel_all(symbol)
        _time.sleep(1.0)
        trader.close_market(symbol, "long", filled)
        _time.sleep(1.0)
        remaining = trader.position_amount(symbol)
        print(f"  flattened    -> position now {remaining}")
    print(f"\nselftest complete: order + protection + cancel + close all exercised on {environment}.")
    return 0 if abs(remaining) < 1e-9 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="chalaDesk",
        description="chalaDesk: multi-bot paper-trading desk for Binance USD-M futures, NVIDIA NIM brain.",
    )
    p.add_argument("--version", action="version", version=f"chalaDesk {__version__}")
    p.add_argument("--config", default=None, help="path to config.json (default: ./config.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="check network, symbols, key and model before trading")
    d.add_argument("--no-llm", action="store_true", help="skip the NVIDIA checks")
    d.add_argument("--probe", action="store_true", help="test every configured model (costs a few free calls)")
    d.set_defaults(func=cmd_doctor)

    o = sub.add_parser("once", help="run exactly one pass over every bot, then exit")
    o.add_argument("--force", action="store_true", help="evaluate even if no new candle has closed")
    o.add_argument("--llm", choices=["auto", "nvidia", "mock"], default="auto")
    o.add_argument("--mode", choices=["auto", "pipeline", "bots"], default="auto")
    o.set_defaults(func=cmd_once)

    h = sub.add_parser("hunt", help="run one 6-role pipeline cycle (Scout -> ... -> Executor)")
    h.add_argument("--llm", choices=["auto", "nvidia", "mock"], default="auto")
    h.set_defaults(func=cmd_hunt)

    r = sub.add_parser("run", help="run the desk continuously")
    r.add_argument("--poll", type=float, default=None, help="seconds between passes/scans (default from config)")
    r.add_argument("--minutes", type=float, default=None, help="stop after N minutes (default: forever)")
    r.add_argument("--llm", choices=["auto", "nvidia", "mock"], default="auto")
    r.add_argument("--mode", choices=["auto", "pipeline", "bots"], default="auto")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("status", help="show equity, open positions and recent decisions")
    s.add_argument("--db", default=None, help="ledger path (demo: runtime/trade_testnet.db)")
    s.set_defaults(func=cmd_status)

    rp = sub.add_parser("report", help="performance report with equity sparkline")
    rp.add_argument("--db", default=None, help="ledger path (demo: runtime/trade_testnet.db)")
    rp.set_defaults(func=cmd_report)

    rs = sub.add_parser("reset", help="wipe the paper ledger and start from the configured balance")
    rs.add_argument("--yes", action="store_true", help="no confirmation prompt")
    rs.set_defaults(func=cmd_reset)

    db = sub.add_parser("dashboard", help="serve the local read-only dashboard")
    db.add_argument("--port", type=int, default=8787)
    db.add_argument("--environment", choices=["paper", "testnet", "live"], default=None,
                    help="ledger to show (default: live when live.enabled, else paper)")
    db.add_argument("--db", default=None, help="explicit ledger path")
    db.set_defaults(func=cmd_dashboard, no_log_file=True)

    b = sub.add_parser("backtest", help="replay recent candles with the rule brain")
    b.add_argument("--days", type=int, default=30)
    b.add_argument("--bot", default=None, help="limit to one bot name")
    b.set_defaults(func=cmd_backtest)

    m = sub.add_parser("models", help="list the NVIDIA models in use")
    m.add_argument("--probe", action="store_true", help="actually call each model")
    m.set_defaults(func=cmd_models)

    a = sub.add_parser("account", help="optional: read your own Binance balance/fees with a read-only key")
    a.add_argument("--symbol", default="BTCUSDT", help="symbol for the fee/leverage lookup")
    a.set_defaults(func=cmd_account)

    t = sub.add_parser("trade", help="preflight then trade on Binance testnet/live (real orders)")
    t.add_argument("--environment", choices=["testnet", "live"], default=None)
    t.add_argument("--confirm", default="", help="must equal live.confirm_phrase")
    t.add_argument("--dry-run", action="store_true", help="run preflight only, send nothing")
    t.add_argument("--once", action="store_true", help="run exactly one pipeline cycle, then exit")
    t.add_argument("--poll", type=float, default=None, help="scan interval seconds")
    t.add_argument("--minutes", type=float, default=None, help="stop after N minutes")
    t.add_argument("--llm", choices=["auto", "nvidia", "mock"], default="auto")
    t.set_defaults(func=cmd_trade)

    f = sub.add_parser("flatten", help="kill switch: close all positions, cancel orders")
    f.add_argument("--environment", choices=["testnet", "live"], default=None)
    f.add_argument("--yes", action="store_true")
    f.set_defaults(func=cmd_flatten)

    k = sub.add_parser("keys", help="show which API credentials are loaded (masked)")
    k.set_defaults(func=cmd_keys)

    v = sub.add_parser("verify", help="reconcile the ledger against Binance's income statement")
    v.add_argument("--environment", choices=["testnet", "live"], default=None)
    v.set_defaults(func=cmd_verify)

    rc = sub.add_parser("reconcile", help="rewrite closed-trade PnL from Binance income")
    rc.add_argument("--environment", choices=["testnet", "live"], default=None)
    rc.set_defaults(func=cmd_reconcile)

    cb = sub.add_parser("calibration", help="show prediction probability calibration")
    cb.add_argument("--environment", choices=["testnet", "live"], default=None)
    cb.add_argument("--db", default=None)
    cb.set_defaults(func=cmd_calibration)

    wf = sub.add_parser("walkforward", help="rolling out-of-sample backtest")
    wf.add_argument("--days", type=int, default=200)
    wf.add_argument("--window", type=int, default=30)
    wf.add_argument("--step", type=int, default=30)
    wf.add_argument("--bot", default=None)
    wf.add_argument("--symbols", default=None, help="comma-separated symbols, e.g. SOLUSDT,BNBUSDT")
    wf.add_argument("--interval", default=None, help="e.g. 1h or 4h")
    wf.set_defaults(func=cmd_walkforward)

    st = sub.add_parser("selftest", help="one minimum-size round trip to prove the order path")
    st.add_argument("--environment", choices=["testnet", "live"], default=None)
    st.add_argument("--symbol", default="SOLUSDT")
    st.add_argument("--confirm", default="", help="must equal live.confirm_phrase")
    st.set_defaults(func=cmd_selftest)

    return p


def main(argv: list[str] | None = None) -> int:
    # Model output can contain non-ASCII (em dashes, curly quotes); a cp1252
    # console would otherwise crash while printing a decision reason.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    load_env()
    args = build_parser().parse_args(argv)
    # Read-only/long-running commands (dashboard) must not hold desk.log open:
    # on Windows that blocks the engine's log rotation (WinError 32).
    setup_logging(verbose=False, file_log=not getattr(args, "no_log_file", False))
    try:
        return int(args.func(args) or 0)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
