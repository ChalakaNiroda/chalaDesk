"""Human-readable desk status and performance report."""

from __future__ import annotations

import time

from .ledger import Ledger
from .util import iso

BLOCKS = "▁▂▃▄▅▆▇█"


def money(x: float) -> str:
    return f"{x:+,.4f}"


def _sparkline(values: list[float], width: int = 48) -> str:
    if len(values) < 2:
        return ""
    step = max(1, len(values) // width)
    sampled = values[::step][-width:]
    lo, hi = min(sampled), max(sampled)
    if hi == lo:
        return BLOCKS[0] * len(sampled)
    try:
        return "".join(BLOCKS[min(len(BLOCKS) - 1, int((v - lo) / (hi - lo) * (len(BLOCKS) - 1)))] for v in sampled)
    except UnicodeEncodeError:
        ramp = " .:-=+*#@"
        return "".join(ramp[min(len(ramp) - 1, int((v - lo) / (hi - lo) * (len(ramp) - 1)))] for v in sampled)


def status(ledger: Ledger, cfg: dict, marks: dict[str, float] | None = None) -> str:
    marks = marks or {}
    balance = ledger.get_float("balance", float(cfg["account"]["start_balance"]))
    open_trades = ledger.open_trades()

    unrealized = 0.0
    rows = []
    for t in open_trades:
        mark = marks.get(t["symbol"]) or float(t["entry"])
        direction = 1 if t["side"] == "long" else -1
        upnl = (mark - float(t["entry"])) * float(t["qty"]) * direction
        unrealized += upnl
        rows.append(
            (
                t["bot"],
                t["symbol"],
                t["side"],
                float(t["qty"]),
                float(t["entry"]),
                mark,
                upnl,
                int(t["leverage"]),
                float(t["stop"]),
                float(t["take"]),
                int(t.get("max_hold_min") or 0),
            )
        )

    equity = balance + unrealized
    start = ledger.get_float("start_balance", float(cfg["account"]["start_balance"]))
    stats = ledger.stats()
    peak = max(ledger.peak_equity(), equity)
    dd = (peak - equity) / peak * 100 if peak else 0.0

    lines = []
    lines.append("=" * 78)
    lines.append(f" PAPER DESK  {cfg['account'].get('name','desk')}   equity {equity:.4f} USDT   ({equity/start*100-100:+.2f}% vs start)")
    lines.append("=" * 78)
    lines.append(f" balance {balance:.4f}   unrealized {unrealized:+.4f}   peak {peak:.4f}   drawdown {dd:.2f}%")
    lines.append(
        f" closed trades {stats['trades']}   win rate {stats['win_rate']}%   pnl {money(stats['pnl'])}"
        f"   profit factor {stats['profit_factor'] if stats['profit_factor'] is not None else 'n/a'}"
    )

    if rows:
        lines.append("")
        lines.append(f" {'BOT':<12}{'SYMBOL':<9}{'SIDE':<6}{'QTY':>12}{'ENTRY':>12}{'MARK':>12}{'UPNL':>9}{'LEV':>4}")
        for bot, sym, side, qty, entry, mark, upnl, lev, stop, take, hold in rows:
            lines.append(f" {bot:<12}{sym:<9}{side:<6}{qty:>12.4f}{entry:>12.6f}{mark:>12.6f}{upnl:>+9.4f}{lev:>3}x")
            horizon = f"   horizon {hold}m" if hold else "   horizon none"
            lines.append(f" {'':<12}stop {stop:.6f}   take {take:.6f}{horizon}")
    else:
        lines.append("")
        lines.append(" no open positions")

    lines.append("")
    lines.append(" bots:")
    for b in cfg.get("bots", []):
        if not b.get("enabled", True):
            continue
        bot_stats = next((s for s in stats["per_bot"] if s["bot"] == b["name"]), None)
        n = bot_stats["n"] if bot_stats else 0
        pnl = bot_stats["pnl"] if bot_stats else 0.0
        lines.append(
            f"   {b['name']:<12} {b['style']:<9} {b['interval']:<4} {','.join(b['symbols']):<20}"
            f" risk {b['risk_pct']}%  trades {n:<3} pnl {money(pnl)}"
        )

    pipe = cfg.get("pipeline", {})
    if pipe.get("enabled"):
        pipe_stats = next((s for s in stats["per_bot"] if s["bot"] == "pipeline"), None)
        n = pipe_stats["n"] if pipe_stats else 0
        pnl = pipe_stats["pnl"] if pipe_stats else 0.0
        lines.append(
            f"   {'pipeline':<12} {'6-role':<9} {'1h':<4} {'auto-scan':<20}"
            f" risk {pipe.get('risk_pct', 0.75)}%  trades {n:<3} pnl {money(pnl)}"
        )

    decisions = ledger.recent_decisions(6)
    if decisions:
        lines.append("")
        lines.append(" last decisions:")
        for d in decisions:
            flag = "TAKE" if d["accepted"] else "skip"
            lines.append(
                f"   {iso(d['ts'])} {d['bot']:<11} {d['symbol']:<8} {str(d['action']):<5}"
                f" conf={d['confidence'] or 0:.2f} {flag:<4} {d['source'] or '':<8} {(d['reject_reason'] or d['reason'] or '')[:46]}"
            )
    return "\n".join(lines)


def report(ledger: Ledger, cfg: dict) -> str:
    stats = ledger.stats()
    curve = ledger.equity_curve(2000)
    lines = ["=" * 78, " PERFORMANCE REPORT", "=" * 78]

    start = ledger.get_float("start_balance", float(cfg["account"]["start_balance"]))
    equity = curve[-1]["equity"] if curve else ledger.get_float("balance", start)
    lines.append(f" start {start:.4f} -> now {equity:.4f}   pnl {money(equity - start)}   ({(equity/start-1)*100:+.2f}%)")
    lines.append(
        f" trades {stats['trades']}   wins {stats['wins']}   losses {stats['losses']}"
        f"   win rate {stats['win_rate']}%"
    )
    lines.append(
        f" avg win {stats['avg_win']:+.4f}   avg loss {stats['avg_loss']:+.4f}"
        f"   expectancy {stats['expectancy']:+.4f}   PF {stats['profit_factor'] if stats['profit_factor'] is not None else 'n/a'}"
    )

    if curve:
        peak, max_dd = 0.0, 0.0
        for point in curve:
            peak = max(peak, point["equity"])
            if peak > 0:
                max_dd = max(max_dd, (peak - point["equity"]) / peak * 100)
        lines.append(f" max drawdown {max_dd:.2f}%   snapshots {len(curve)}")
        lines.append("")
        lines.append(" equity: " + _sparkline([p["equity"] for p in curve]))

    if stats["per_bot"]:
        lines.append("")
        lines.append(f" {'BOT':<14}{'TRADES':>7}{'WINS':>6}{'PNL':>12}")
        for b in stats["per_bot"]:
            lines.append(f" {b['bot']:<14}{b['n']:>7}{b['wins']:>6}{b['pnl']:>+12.4f}")

    trades = ledger.closed_trades(15)
    if trades:
        lines.append("")
        lines.append(f" last {len(trades)} closed trades:")
        lines.append(f" {'CLOSED':<20}{'BOT':<12}{'SYMBOL':<9}{'SIDE':<6}{'PNL':>10}{'R':>8}  REASON")
        for t in trades:
            risk = abs(float(t["entry"]) - float(t["stop"])) * float(t["qty"]) or 1e-9
            lines.append(
                f" {iso(t['closed_at']):<20}{t['bot']:<12}{t['symbol']:<9}{t['side']:<6}"
                f"{float(t['pnl']):>+10.4f}{float(t['pnl'])/risk:>+8.2f}  {t['exit_reason']}"
            )
    else:
        lines.append("")
        lines.append(" no closed trades yet -- let it run, then `paperdesk report` again.")

    today_start = int(time.time() // 86400 * 86400 * 1000)
    today = ledger.realized_pnl_between(today_start, today_start + 86_400_000)
    lines.append("")
    lines.append(f" realized pnl today (UTC): {money(today)}")
    return "\n".join(lines)
