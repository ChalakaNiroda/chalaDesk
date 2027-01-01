"""SQLite ledger: every decision, fill and equity snapshot, on disk.

One file (runtime/desk.db) so the dashboard and the CLI can read the same truth.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .util import RUNTIME

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bot         TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    side        TEXT NOT NULL,
    qty         REAL NOT NULL,
    entry       REAL NOT NULL,
    stop        REAL NOT NULL,
    take        REAL NOT NULL,
    leverage    INTEGER NOT NULL,
    notional    REAL NOT NULL,
    entry_fee   REAL NOT NULL DEFAULT 0,
    exit_price  REAL,
    exit_fee    REAL,
    funding     REAL NOT NULL DEFAULT 0,
    pnl         REAL,
    exit_reason TEXT,
    opened_at   INTEGER NOT NULL,
    closed_at   INTEGER,
    last_funding_ts INTEGER
);
CREATE INDEX IF NOT EXISTS idx_trades_open ON trades(closed_at);
CREATE INDEX IF NOT EXISTS idx_trades_bot  ON trades(bot);
CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    bot           TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    interval      TEXT NOT NULL,
    action        TEXT,
    confidence    REAL,
    stop_pct      REAL,
    take_pct      REAL,
    reason        TEXT,
    model         TEXT,
    source        TEXT,
    latency_ms    INTEGER,
    accepted      INTEGER NOT NULL DEFAULT 0,
    reject_reason TEXT,
    raw           TEXT
);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(ts);
CREATE TABLE IF NOT EXISTS equity (
    ts         INTEGER PRIMARY KEY,
    balance    REAL NOT NULL,
    unrealized REAL NOT NULL,
    equity     REAL NOT NULL,
    open_pos   INTEGER NOT NULL DEFAULT 0
);
"""


class Ledger:
    def __init__(self, path: Path | None = None):
        RUNTIME.mkdir(parents=True, exist_ok=True)
        self.path = Path(path or (RUNTIME / "desk.db"))
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self._migrate()
            self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first schema, in place."""
        existing = {row["name"] for row in self.conn.execute("PRAGMA table_info(trades)")}
        for name, ddl in (
            ("strategy", "TEXT"),
            ("max_hold_min", "INTEGER"),
            ("thesis", "TEXT"),
            ("news", "TEXT"),
            ("initial_stop", "REAL"),
        ):
            if name not in existing:
                self.conn.execute(f"ALTER TABLE trades ADD COLUMN {name} {ddl}")

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self.conn.commit()

    def get_float(self, key: str, default: float = 0.0) -> float:
        raw = self.get_meta(key)
        try:
            return float(raw) if raw is not None else default
        except (TypeError, ValueError):
            return default

    def delete_meta(self, key: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM meta WHERE key=?", (key,))
            self.conn.commit()

    # ------------------------------------------------------------------ trades
    def open_trade(
        self,
        *,
        bot: str,
        symbol: str,
        side: str,
        qty: float,
        entry: float,
        stop: float,
        take: float,
        leverage: int,
        notional: float,
        entry_fee: float,
        opened_at: int,
        strategy: str | None = None,
        max_hold_min: int = 0,
        thesis: str | None = None,
        news: str | None = None,
        initial_stop: float | None = None,
    ) -> int:
        with self._lock:
            cur = self.conn.execute(
                """INSERT INTO trades
                   (bot,symbol,side,qty,entry,stop,take,leverage,notional,entry_fee,opened_at,
                    last_funding_ts,strategy,max_hold_min,thesis,news,initial_stop)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    bot,
                    symbol,
                    side,
                    qty,
                    entry,
                    stop,
                    take,
                    leverage,
                    notional,
                    entry_fee,
                    opened_at,
                    opened_at,
                    strategy,
                    int(max_hold_min or 0),
                    thesis,
                    news,
                    initial_stop if initial_stop is not None else stop,
                ),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def close_trade(
        self,
        trade_id: int,
        *,
        exit_price: float,
        exit_fee: float,
        funding: float,
        pnl: float,
        exit_reason: str,
        closed_at: int,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """UPDATE trades SET exit_price=?, exit_fee=?, funding=?, pnl=?, exit_reason=?, closed_at=?
                   WHERE id=?""",
                (exit_price, exit_fee, funding, pnl, exit_reason, closed_at, trade_id),
            )
            self.conn.commit()

    def update_trade_pnl(self, trade_id: int, pnl: float) -> None:
        """Reconcile a closed trade against the exchange's actual income."""
        with self._lock:
            self.conn.execute("UPDATE trades SET pnl=? WHERE id=?", (float(pnl), trade_id))
            self.conn.commit()

    def add_funding(self, trade_id: int, amount: float, ts: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE trades SET funding=funding+?, last_funding_ts=? WHERE id=?",
                (amount, ts, trade_id),
            )
            self.conn.commit()

    def update_horizon(self, trade_id: int, minutes: int) -> None:
        with self._lock:
            self.conn.execute("UPDATE trades SET max_hold_min=? WHERE id=?", (int(minutes), trade_id))
            self.conn.commit()

    def update_stop(self, trade_id: int, price: float) -> None:
        with self._lock:
            self.conn.execute("UPDATE trades SET stop=? WHERE id=?", (float(price), trade_id))
            self.conn.commit()

    def open_trades(self) -> list[dict]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM trades WHERE closed_at IS NULL").fetchall()
        return [dict(r) for r in rows]

    def closed_trades(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM trades WHERE closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def realized_pnl_between(self, start_ms: int, end_ms: int) -> float:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(pnl),0) AS s FROM trades WHERE closed_at >= ? AND closed_at < ?",
                (start_ms, end_ms),
            ).fetchone()
        return float(row["s"] or 0.0)

    # ------------------------------------------------------------------ decisions
    def log_decision(self, **kw) -> None:
        cols = (
            "ts bot symbol interval action confidence stop_pct take_pct reason model "
            "source latency_ms accepted reject_reason raw"
        ).split()
        values = [kw.get(c) for c in cols]
        with self._lock:
            self.conn.execute(
                f"INSERT INTO decisions ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                values,
            )
            self.conn.commit()

    def recent_decisions(self, limit: int = 12) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM decisions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ equity
    def snapshot_equity(self, ts: int, balance: float, unrealized: float, open_pos: int) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT INTO equity(ts,balance,unrealized,equity,open_pos) VALUES(?,?,?,?,?)
                   ON CONFLICT(ts) DO UPDATE SET balance=excluded.balance,
                     unrealized=excluded.unrealized, equity=excluded.equity, open_pos=excluded.open_pos""",
                (ts, balance, unrealized, balance + unrealized, open_pos),
            )
            self.conn.commit()

    def equity_curve(self, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM equity ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def peak_equity(self) -> float:
        with self._lock:
            row = self.conn.execute("SELECT MAX(equity) AS m FROM equity").fetchone()
        return float(row["m"] or 0.0)

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict:
        with self._lock:
            row = self.conn.execute(
                """SELECT COUNT(*) n, COALESCE(SUM(pnl),0) pnl,
                          COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0) wins,
                          COALESCE(SUM(CASE WHEN pnl<=0 THEN 1 ELSE 0 END),0) losses,
                          COALESCE(AVG(CASE WHEN pnl>0 THEN pnl END),0) avg_win,
                          COALESCE(AVG(CASE WHEN pnl<=0 THEN pnl END),0) avg_loss
                   FROM trades WHERE closed_at IS NOT NULL"""
            ).fetchone()
            per_bot = self.conn.execute(
                """SELECT bot, COUNT(*) n, COALESCE(SUM(pnl),0) pnl,
                          COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0) wins
                   FROM trades WHERE closed_at IS NOT NULL GROUP BY bot ORDER BY bot"""
            ).fetchall()
        n = int(row["n"] or 0)
        wins, losses = int(row["wins"] or 0), int(row["losses"] or 0)
        avg_win, avg_loss = float(row["avg_win"] or 0), float(row["avg_loss"] or 0)
        gross_win = avg_win * wins
        gross_loss = abs(avg_loss * losses)
        return {
            "trades": n,
            "pnl": round(float(row["pnl"] or 0), 4),
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / n * 100, 1) if n else 0.0,
            "avg_win": round(avg_win, 4),
            "avg_loss": round(avg_loss, 4),
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
            "expectancy": round(float(row["pnl"] or 0) / n, 4) if n else 0.0,
            "per_bot": [dict(r) for r in per_bot],
        }

    # ------------------------------------------------------------------ lifecycle
    def reset(self, start_balance: float) -> None:
        with self._lock:
            self.conn.executescript(
                "DELETE FROM trades; DELETE FROM decisions; DELETE FROM equity; DELETE FROM meta;"
            )
            self.conn.execute(
                "INSERT INTO meta(key,value) VALUES('balance',?)", (str(start_balance),)
            )
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()
