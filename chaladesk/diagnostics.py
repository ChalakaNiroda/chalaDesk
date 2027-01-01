"""`doctor`: prove the environment works before risking any attention on it."""

from __future__ import annotations

import os
import platform
import sqlite3
import sys
import time

from .config import bot_risk_budget, validate_config
from .exchange import BinanceFutures
from .llm import NvidiaLLM
from .util import RUNTIME, mask, now_ms


class Result:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []
        self.failed = 0

    def ok(self, name: str, detail: str = "") -> None:
        self.rows.append(("OK", name, detail))

    def warn(self, name: str, detail: str = "") -> None:
        self.rows.append(("WARN", name, detail))

    def fail(self, name: str, detail: str = "") -> None:
        self.rows.append(("FAIL", name, detail))
        self.failed += 1

    def info(self, name: str, detail: str = "") -> None:
        self.rows.append(("INFO", name, detail))

    def render(self) -> str:
        width = max((len(n) for _, n, _ in self.rows), default=10)
        out = []
        for status, name, detail in self.rows:
            out.append(f" [{status:<4}] {name:<{width}}  {detail}")
        return "\n".join(out)


def run_doctor(cfg: dict, *, check_llm: bool = True, probe_models: bool = False) -> tuple[int, str]:
    r = Result()

    # 1. runtime
    r.info("python", f"{platform.python_version()} on {platform.system()} {platform.release()}")
    if sys.version_info < (3, 11):
        r.fail("python version", "need 3.11+ (dict/list typing and tomllib-free config)")
    else:
        r.ok("python version", "3.11+")

    try:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        probe = RUNTIME / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        r.ok("runtime dir writable", str(RUNTIME))
    except OSError as exc:
        r.fail("runtime dir writable", str(exc))

    conn = None
    try:
        conn = sqlite3.connect(RUNTIME / "doctor.db")
        conn.execute("CREATE TABLE IF NOT EXISTS t(x)")
        conn.commit()
        r.ok("sqlite available", sqlite3.sqlite_version)
    except sqlite3.Error as exc:
        r.fail("sqlite available", str(exc))
    finally:
        if conn is not None:
            conn.close()
        try:
            (RUNTIME / "doctor.db").unlink(missing_ok=True)
        except OSError:
            pass

    # 2. config
    problems = validate_config(cfg)
    if problems:
        for p in problems:
            r.fail("config", p)
    else:
        r.ok("config", f"{len(cfg.get('bots', []))} bots")

    budget = bot_risk_budget(cfg)
    cap = float(cfg["risk"].get("max_total_risk_pct", 3))
    if budget > cap:
        r.warn("risk budget", f"bots sum {budget:.2f}% > portfolio cap {cap:.0f}% (later bots will be blocked)")
    else:
        r.ok("risk budget", f"bots sum {budget:.2f}% <= cap {cap:.0f}%")

    # 3. exchange
    ex = BinanceFutures()
    t0 = time.time()
    try:
        ok = ex.ping()
        latency = (time.time() - t0) * 1000
        if ok:
            r.ok("binance futures ping", f"{latency:.0f} ms")
        else:
            r.fail("binance futures ping", "no response")
    except Exception as exc:
        r.fail("binance futures ping", str(exc)[:120])

    try:
        drift = ex.server_time() - now_ms()
        if abs(drift) < 2000:
            r.ok("clock drift", f"{drift} ms")
        else:
            r.warn("clock drift", f"{drift} ms -- sync Windows time")
    except Exception as exc:
        r.warn("clock drift", str(exc)[:120])

    equity = float(cfg["account"]["start_balance"])
    max_lev = int(cfg["risk"].get("max_leverage", 3))
    max_notional = equity * max_lev * 0.95
    symbols = {s for b in cfg.get("bots", []) if b.get("enabled", True) for s in b.get("symbols", [])}
    for sym in sorted(symbols):
        try:
            spec = ex.symbol_spec(sym)
            if spec.min_notional > max_notional:
                r.warn(
                    f"symbol {sym}",
                    f"min notional {spec.min_notional:.0f}$ > max affordable {max_notional:.2f}$ "
                    f"({max_lev}x on {equity:.2f}$)",
                )
            else:
                r.ok(f"symbol {sym}", f"min {spec.min_notional:.0f}$ step {spec.step} tick {spec.tick}")
        except Exception as exc:
            r.fail(f"symbol {sym}", str(exc)[:120])

    # 4. LLM
    key = os.environ.get("NVIDIA_API_KEY", "").strip()
    if not check_llm:
        r.info("nvidia api", "skipped (--no-llm)")
    elif not key:
        r.warn("nvidia api", "NVIDIA_API_KEY not set -> desk runs on the offline rule brain")
    else:
        r.ok("nvidia api key", mask(key))
        llm = NvidiaLLM(cfg.get("llm", {}), api_key=key)
        if probe_models:
            results = llm.health()
            working = []
            for item in results:
                if item["ok"]:
                    working.append(item["model"])
                    r.ok(f"model {item['model']}", f"{item['latency_ms']} ms, '{item['detail']}'")
                else:
                    r.warn(f"model {item['model']}", item["detail"])
            if working:
                llm.save_working_models(working)
                r.ok("model pick", f"{len(working)} working -> runtime/llm_models.json")
            else:
                r.fail("model pick", "no model answered; desk will use rule fallback")
        else:
            ok, detail = llm.quick_check()
            if ok:
                r.ok("nvidia api reachable", detail)
            else:
                r.fail("nvidia api reachable", detail)
                r.info("hint", "run `chaladesk doctor --probe` to test every configured model")

    # 5. optional read-only Binance credentials (not required for paper trading)
    bkey = os.environ.get("BINANCE_API_KEY", "").strip()
    bsecret = os.environ.get("BINANCE_API_SECRET", "").strip()
    if bkey and bsecret:
        from .binance_account import BinanceAccount

        ok, detail = BinanceAccount(bkey, bsecret).health()
        if ok:
            r.ok("binance read-only key", detail)
        else:
            r.fail("binance read-only key", detail)
    else:
        r.info("binance key", "not set (optional; public market data needs none)")

    text = r.render()
    return (0 if r.failed == 0 else 1), text
