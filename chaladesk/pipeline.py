"""The 6-role pipeline desk: Scout -> News -> Chart -> Skeptic -> Sizer -> Executor.

One cycle:
  1. Manage open risk first (stop, target, time-stop, funding).
  2. Scout (code) flags up to N liquid movers, skipping symbols already held or cooling down.
  3. For each candidate: News (headlines -> catalyst), Chart (levels), Skeptic (kill it).
  4. A surviving idea goes to Sizer (code: risk %, leverage, position caps) and, if it
     passes, Executor (code) fills it on the paper broker with a horizon and a thesis.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from .agents import STABLE_BASES, ChartAgent, Candidate, NewsAgent, PredictionAgent, Proposal, Scout, SkepticAgent
from .broker import PaperBroker
from .config import validate_config
from .exchange import BinanceFutures
from .ledger import Ledger
from .llm import AuthError, LLMError, make_llm
from .model_gate import TrainedGate
from .news import DEFAULT_FEEDS, NewsFeed
from .risk import RiskEngine
from .signal_features import context_map, make_features, signal_extras
from .fear_greed import current_fear_greed
from .patterns import hammer_setup, rsi_bottom_setup
from .squeeze import squeeze_setup
from .strategy import build_snapshot, rule_decision, validate
from .util import interval_ms, now_ms, setup_logging, utc_day

log = logging.getLogger("chaladesk")

PIPELINE_BOT = "pipeline"


class PipelineDesk:
    def __init__(
        self,
        cfg: dict,
        *,
        llm_mode: str = "auto",
        api_key: str | None = None,
        ledger_path=None,
        news_feed: NewsFeed | None = None,
        llm=None,
        ex=None,
        broker=None,
        ledger=None,
    ):
        problems = validate_config(cfg)
        if problems:
            raise ValueError("invalid config: " + "; ".join(problems))

        self.cfg = cfg
        self.log = setup_logging()
        self.pcfg = cfg.get("pipeline", {})
        self.ex = ex or BinanceFutures()
        self.ledger = ledger or Ledger(ledger_path)
        self.broker = broker or PaperBroker(
            self.ledger, cfg.get("fees", {}), float(cfg["account"]["start_balance"]),
            trailing_stop_pct=float(self.pcfg.get("trailing_stop_pct", 0.0) or 0.0),
            trailing_after_r=float(self.pcfg.get("trailing_after_r", 1.5) or 1.5),
        )
        self.risk = RiskEngine(cfg.get("risk", {}))
        self.llm = llm or make_llm(cfg.get("llm", {}), llm_mode, api_key)
        self.news_feed = news_feed or NewsFeed(
            self.pcfg.get("news_feeds") or DEFAULT_FEEDS,
            ttl_s=int(self.pcfg.get("news_ttl_s", 300)),
        )
        self.scout = Scout(self.ex, self.pcfg)
        self.news_agent = NewsAgent(self.llm)
        self.chart_agent = ChartAgent(self.llm)
        self.skeptic_agent = SkepticAgent(self.llm)
        self.prediction_agent = PredictionAgent(
            self.llm,
            model=self.pcfg.get("prediction_model") or None,
            debate=bool(self.pcfg.get("prediction_debate", True)),
            thinking=self.pcfg.get("prediction_thinking"),
        )

        self.max_candidates = int(self.pcfg.get("max_candidates", 2))
        self.cycle_llm_budget = int(self.pcfg.get("max_llm_calls_per_cycle", 6))
        self.cooldown_min = int(self.pcfg.get("candidate_cooldown_min", 90))
        self.reentry_cooldown_min = int(self.pcfg.get("reentry_cooldown_min", 180))
        self.max_symbol_losses = int(self.pcfg.get("max_symbol_losses", 2))
        self.loss_block_min = int(self.pcfg.get("loss_block_min", 1440))
        self.max_entry_drift_pct = float(self.pcfg.get("max_entry_drift_pct", 0.5))
        self.max_correlation = float(self.pcfg.get("max_correlation", 0.7))
        self.correlation_bars = int(self.pcfg.get("correlation_bars", 48))
        self.max_hold_min = int(self.pcfg.get("max_hold_min", 240))
        self.mode = str(self.pcfg.get("mode", "agents"))
        self.rule_symbols = [str(s).upper() for s in self.pcfg.get("rule_symbols", ["SOLUSDT", "XRPUSDT"])]
        self.rule_interval = str(self.pcfg.get("rule_interval", "4h"))
        self.rule_max_hold_min = int(self.pcfg.get("rule_max_hold_min", 0))
        self.rule_min_stop_atr_ratio = float(self.pcfg.get("rule_min_stop_atr_ratio", 0.9))
        self._rule_last_bar: dict[str, int] = {}
        self.rule_sleeves = []
        for s in self.pcfg.get("rule_sleeves") or []:
            if not s.get("enabled", True):
                continue
            self.rule_sleeves.append(
                {
                    "name": str(s.get("name", "sleeve")),
                    "style": str(s.get("style", "trend")),
                    "interval": str(s.get("interval", "4h")),
                    "symbols": [str(x).upper() for x in s.get("symbols", self.rule_symbols)],
                    "max_positions": int(s.get("max_positions", 1)),
                    "risk_pct": float(s.get("risk_pct", float(self.pcfg.get("risk_pct", 0.75)))),
                    "max_hold_min": int(s.get("max_hold_min", self.rule_max_hold_min)),
                    "min_stop_atr_ratio": float(s.get("min_stop_atr_ratio", self.rule_min_stop_atr_ratio)),
                    "universe": int(s.get("universe", 60)),
                    "max_entry_drift_pct": float(s.get("max_entry_drift_pct", self.max_entry_drift_pct)),
                    "btc_vol_block": float(s.get("btc_vol_block", 0.0) or 0.0),
                    "fg_min": float(s.get("fg_min", 0.0) or 0.0),
                    "fg_max": float(s.get("fg_max", 100.0) or 100.0),
                }
            )
        self.risk_pct = float(self.pcfg.get("risk_pct", 0.75))
        self.max_leverage = int(self.pcfg.get("max_leverage", 3))
        self.sleeve_kill_streak = int(self.pcfg.get("sleeve_kill_streak", 3))
        self.sleeve_kill_loss_usd = float(self.pcfg.get("sleeve_kill_loss_usd", 1.0))
        self.sleeve_disabled: set[str] = set()
        for s in self.rule_sleeves:
            if self.ledger.get_meta(f"sleeve_off:{s['name']}") == "1":
                self.sleeve_disabled.add(s["name"])
        mg = self.pcfg.get("model_gate") or {}
        self.model_gate = None
        self._model_maps_cache = None
        self._model_funding_cache: dict[str, tuple[list[int], list[float]]] = {}
        self._btc_vol_cache: tuple[float, float | None] = (0.0, None)
        if mg.get("enabled"):
            self.model_gate = TrainedGate(
                str(mg.get("path", "runtime/signal_model_v2.json")),
                min_probability=float(mg.get("min_probability", 0.4)),
                min_accuracy=float(mg.get("min_accuracy", 0.5)),
                min_samples=int(mg.get("min_samples", 300)),
            )
        self.min_chart_confidence = float(self.pcfg.get("min_chart_confidence", 0.5))
        self.scan_interval = int(self.pcfg.get("scan_interval_s", 300))
        self.prediction_enabled = bool(self.pcfg.get("prediction_enabled", False))
        self.prediction_mode = str(self.pcfg.get("prediction_mode", "veto")).lower()
        self.prediction_min_probability = float(self.pcfg.get("prediction_min_probability", 0.4))
        self.prediction_edge_margin = float(self.pcfg.get("prediction_edge_margin", 0.05))
        self.prediction_soft_floor = float(self.pcfg.get("prediction_soft_floor", 0.35))
        self.prediction_soft_opposite = float(self.pcfg.get("prediction_soft_opposite", 0.6))
        self.poll_seconds = float(cfg.get("loop", {}).get("poll_seconds", 20))

        self._day_key = ""
        self._day_start_equity = 0.0

        log.info(
            "Pipeline ready: scout<=%d/cycle, risk %.2f%%, horizon %dmin, brain=%s",
            self.max_candidates,
            self.risk_pct,
            self.max_hold_min,
            self.llm.describe(),
        )

    # ------------------------------------------------------------------ helpers
    def cooldowns(self, now: int) -> dict[str, int]:
        out: dict[str, int] = {}
        rows = self.ledger.conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'pipe_cd:%'"
        ).fetchall()
        for r in rows:
            try:
                out[r["key"].split(":", 1)[1]] = int(float(r["value"]))
            except (TypeError, ValueError):
                continue
        return out

    def mark_cooldown(self, symbol: str, now: int) -> None:
        self.ledger.set_meta(f"pipe_cd:{symbol}", str(now + self.cooldown_min * 60_000))

    def _sleeve_cd_key(self, name: str, symbol: str) -> str:
        return f"pipe_cd:{name}:{symbol}"

    def sleeve_cooldown_until(self, name: str, symbol: str) -> int:
        return int(self.ledger.get_float(self._sleeve_cd_key(name, symbol), 0.0))

    def mark_sleeve_cooldown(self, name: str, symbol: str, now: int) -> None:
        self.ledger.set_meta(self._sleeve_cd_key(name, symbol), str(now + self.cooldown_min * 60_000))

    def _returns(self, closes: list[float], bars: int) -> list[float]:
        out: list[float] = []
        start = max(1, len(closes) - bars)
        for i in range(start, len(closes)):
            if closes[i - 1]:
                out.append(closes[i] / closes[i - 1] - 1.0)
        return out

    def _correlation_block(self, cand: Candidate, side: str) -> tuple[str, float] | None:
        """Block only a same-direction concentrated bet.

        Returns (open_symbol, directional_corr) when the candidate's returns are
        strongly correlated with an open position AND the two sides amount to the
        same bet. A long+short pair on correlated coins is hedged, not concentrated.
        """
        if self.max_correlation >= 1.0 or not self.broker.positions:
            return None
        a = self._returns([c.close for c in cand.candles], self.correlation_bars)
        if len(a) < 10:
            return None
        cand_sign = 1 if side == "long" else -1
        for pos in self.broker.positions.values():
            if pos.symbol == cand.symbol:
                continue
            try:
                closes_b = [c.close for c in self.ex.closed_klines(pos.symbol, "1h", self.correlation_bars + 1)]
            except Exception:
                continue
            b = self._returns(closes_b, self.correlation_bars)
            n = min(len(a), len(b))
            if n < 10:
                continue
            x, y = a[-n:], b[-n:]
            mean_x, mean_y = sum(x) / n, sum(y) / n
            cov = sum((xi - mean_x) * (yi - mean_y) for xi, yi in zip(x, y))
            vx = sum((xi - mean_x) ** 2 for xi in x)
            vy = sum((yi - mean_y) ** 2 for yi in y)
            if vx <= 0 or vy <= 0:
                continue
            corr = cov / ((vx * vy) ** 0.5)
            pos_sign = 1 if pos.side == "long" else -1
            directional = corr * cand_sign * pos_sign
            if directional >= self.max_correlation:
                return pos.symbol, directional
        return None

    def _ensure_day(self, now: int, equity: float) -> None:
        day = utc_day(now)
        if day != self._day_key:
            self._day_key = day
            stored = self.ledger.get_float(f"day_start_equity:{day}")
            if stored <= 0:
                stored = equity
                self.ledger.set_meta(f"day_start_equity:{day}", f"{equity:.8f}")
            self._day_start_equity = stored

    def _marks(self, symbols: list[str]) -> tuple[dict, dict, dict]:
        marks, books, funding = {}, {}, {}
        for sym in symbols:
            try:
                m = self.ex.mark_price(sym)
                marks[sym] = m["mark"]
                funding[sym] = m["funding_rate"]
                books[sym] = self.ex.book_ticker(sym)
            except Exception as exc:
                log.warning("mark failed for %s: %s", sym, exc)
        return marks, books, funding

    # ------------------------------------------------------------------ risk tick
    def _apply_risk(self, marks: dict, books: dict, funding: dict, now: int) -> list[dict]:
        closed = self.broker.manage(marks, books=books, funding_rates=funding, ts=now)
        for trade in closed:
            log.info(
                "CLOSE %s %s %s pnl=%+.4f (%s)",
                trade["bot"],
                trade["symbol"],
                trade["side"],
                trade["pnl"],
                trade["reason"],
            )
            # Re-entry churn was real: every repeated symbol traded twice within hours.
            self.ledger.set_meta(
                f"pipe_cd:{trade['symbol']}", str(now + self.reentry_cooldown_min * 60_000)
            )
            # A symbol that keeps losing is not "due"; stand it down for a day.
            key = f"pipe_losses:{trade['symbol']}"
            if trade["pnl"] < 0:
                streak = int(self.ledger.get_float(key, 0)) + 1
                self.ledger.set_meta(key, str(streak))
                if streak >= self.max_symbol_losses:
                    self.ledger.set_meta(
                        f"pipe_cd:{trade['symbol']}", str(now + self.loss_block_min * 60_000)
                    )
                    log.info("SYMBOL BLOCK %s after %d consecutive losses (%dmin)", trade["symbol"], streak, self.loss_block_min)
            else:
                self.ledger.set_meta(key, "0")
        for trade in closed:
            self._record_sleeve_result(trade.get("strategy") or trade.get("bot") or PIPELINE_BOT, float(trade.get("pnl") or 0))
        return closed

    def _record_sleeve_result(self, strat: str, pnl: float) -> None:
        """Tournament kill switch: disable a sleeve after N straight losses or -$X."""
        if strat not in {s["name"] for s in self.rule_sleeves}:
            return
        streak_key = f"sleeve_streak:{strat}"
        cum_key = f"sleeve_pnl:{strat}"
        streak = int(self.ledger.get_float(streak_key, 0.0))
        cum = self.ledger.get_float(cum_key, 0.0) + pnl
        streak = streak + 1 if pnl < 0 else 0
        self.ledger.set_meta(streak_key, str(streak))
        self.ledger.set_meta(cum_key, f"{cum:.8f}")
        if streak >= self.sleeve_kill_streak or cum <= -self.sleeve_kill_loss_usd:
            self.sleeve_disabled.add(strat)
            self.ledger.set_meta(f"sleeve_off:{strat}", "1")
            log.info("SLEEVE OFF %s streak=%d cum=%.4f", strat, streak, cum)

    def _model_context_maps(self):
        if self._model_maps_cache is None:
            try:
                btc = context_map(self.ex.closed_klines("BTCUSDT", "4h", 1500))
                eth = context_map(self.ex.closed_klines("ETHUSDT", "4h", 1500))
                self._model_maps_cache = (btc, eth)
            except Exception as exc:
                log.warning("model context maps failed: %s", exc)
                return {}, {}
        return self._model_maps_cache

    def _model_funding(self, symbol: str) -> tuple[list[int], list[float]]:
        if symbol not in self._model_funding_cache:
            try:
                rows = self.ex._get("/fapi/v1/fundingRate", {"symbol": symbol, "limit": 1000})
                pairs = sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in rows)
                self._model_funding_cache[symbol] = ([p[0] for p in pairs], [p[1] for p in pairs])
            except Exception as exc:
                log.warning("model funding fetch failed %s: %s", symbol, exc)
                self._model_funding_cache[symbol] = ([], [])
        return self._model_funding_cache[symbol]

    def _model_gate_pass(self, name: str, sym: str, candles, bar_open_ms: int, snap: dict, decision, cand_obj, proposal, stages: dict, summary: dict, now: int) -> bool:
        """Score the trained model. Shadow until eligible; veto only when eligible."""
        if self.model_gate is None or self.model_gate.model is None:
            return True
        idx = None
        for k, c in enumerate(candles):
            if c.open_ms == bar_open_ms:
                idx = k
                break
        if idx is None or idx < 61:
            return True
        try:
            btc_map, eth_map = self._model_context_maps()
            btc = btc_map.get(int(candles[idx].open_ms)) or (0.0, 0.0, 0.0, 0.0)
            eth = eth_map.get(int(candles[idx].open_ms)) or (0.0, 0.0, 0.0, 0.0)
            f_t, f_r = self._model_funding(sym)
            extra = signal_extras(candles, idx, int(candles[idx].open_ms), eth, f_t, f_r)
            feats = make_features(snap, decision.action, decision.stop_pct, decision.take_pct, btc, extra)
            p = self.model_gate.predict(feats)
        except Exception as exc:
            log.warning("model gate feature error %s/%s: %s", name, sym, exc)
            return True
        stages["model"] = {"probability": round(p, 3), "eligible": self.model_gate.eligible}
        if not self.model_gate.eligible:
            log.info("model shadow %s/%s %s p=%.2f (not eligible)", name, sym, decision.action, p)
            return True
        if p < self.model_gate.threshold:
            self._log_decision(
                cand_obj, decision.action, decision.confidence, proposal, {},
                f"model p={p:.2f} < {self.model_gate.threshold:.2f}", "model", "model_veto", stages, now,
            )
            summary["skipped"]["model_veto"] = summary["skipped"].get("model_veto", 0) + 1
            self.mark_sleeve_cooldown(name, sym, now)
            return False
        return True

    def manage_positions(self, now: int | None = None, snapshot: bool = True) -> list[dict]:
        """Fast path: stops, targets, time-stops and funding between scans.

        Kept separate from scanning on purpose: a 5-minute scan interval must not
        mean 5-minute stop latency.
        """
        now = now or now_ms()
        symbols = sorted({p.symbol for p in self.broker.positions.values()})
        if not symbols:
            return []
        marks, books, funding = self._marks(symbols)
        closed = self._apply_risk(marks, books, funding, now)
        if snapshot:
            self.ledger.snapshot_equity(
                now, self.broker.balance, self.broker.unrealized(marks), len(self.broker.positions)
            )
        return closed

    def _prediction_memory(self, symbol: str) -> dict:
        """What the desk remembers: symbol results and prediction calibration."""
        try:
            closed = self.ledger.closed_trades(200)
        except Exception:
            closed = []
        sym = [t for t in closed if t.get("symbol") == symbol]
        wins = sum(1 for t in sym if (t.get("pnl") or 0) > 0)
        net = sum(float(t.get("pnl") or 0) for t in sym)
        recent = [
            {
                "side": t.get("side"),
                "pnl": round(float(t.get("pnl") or 0), 4),
                "exit": t.get("exit_reason"),
                "closed_at": t.get("closed_at"),
            }
            for t in sym[:6]
        ]
        cal = None
        try:
            from .analysis import prediction_calibration
            c = prediction_calibration(self.ledger)
            if c.get("n"):
                cal = {k: c[k] for k in ("n", "brier", "mean_prob", "win_rate")}
        except Exception:
            cal = None
        return {
            "symbol_closed_trades": len(sym),
            "symbol_win_rate": round(wins / len(sym), 3) if sym else None,
            "symbol_net": round(net, 4),
            "recent_symbol_trades": recent,
            "recent_closed_all_symbols": [
                {"symbol": t.get("symbol"), "side": t.get("side"), "pnl": round(float(t.get("pnl") or 0), 4), "exit": t.get("exit_reason")}
                for t in closed[:6]
            ],
            "prediction_calibration": cal,
            "open_positions": [
                {"symbol": p.symbol, "side": p.side, "qty": p.qty} for p in self.broker.positions.values()
            ],
        }

    def _market_context(self) -> dict | None:
        """Macro/regime context: BTC trend, momentum and realized volatility."""
        interval = self.rule_interval if self.mode == "rule_trend" else "4h"
        try:
            cs = self.ex.closed_klines("BTCUSDT", interval, 60)
        except Exception:
            return None
        if len(cs) < 25:
            return None
        closes = [float(c.close) for c in cs]
        r6 = (closes[-1] / closes[-7] - 1.0) * 100.0 if len(closes) > 7 else None
        r24 = (closes[-1] / closes[-25] - 1.0) * 100.0 if len(closes) > 25 else None
        sma50 = sum(closes[-50:]) / min(50, len(closes))
        rets = [closes[i] / closes[i - 1] - 1.0 for i in range(max(1, len(closes) - 24), len(closes))]
        mean = sum(rets) / max(1, len(rets))
        vol = (sum((r - mean) ** 2 for r in rets) / max(1, len(rets))) ** 0.5 * 100.0
        return {
            "btc_interval": interval,
            "btc_price": round(closes[-1], 2),
            "btc_return_6_bars_pct": round(r6, 3) if r6 is not None else None,
            "btc_return_24_bars_pct": round(r24, 3) if r24 is not None else None,
            "btc_above_sma50": closes[-1] > sma50,
            "btc_realized_vol_24_pct": round(vol, 3),
        }

    def _prediction_gate(self, cand: Candidate, proposal: Proposal, news: dict, stages: dict, summary: dict, now: int) -> bool:
        """Run the prediction desk; return False when it vetoes the trade."""
        if not self.prediction_enabled:
            return True
        memory = self._prediction_memory(cand.symbol)
        market = self._market_context()
        try:
            verdict = self.prediction_agent.run(cand, proposal, news, memory=memory, market=market)
        except (AuthError, LLMError) as exc:
            log.warning("prediction agent failed: %s", str(exc)[:160])
            reason = "prediction_failed"
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, "prediction unavailable", "llm_error", reason, stages, now)
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return False
        stages["prediction"] = verdict
        log.info("prediction: %s p=%.2f | %s", verdict["direction"], verdict["probability"], verdict["reason"])
        total = proposal.stop_pct + proposal.take_pct
        breakeven = proposal.stop_pct / total if total > 0 else 0.5
        required = max(self.prediction_min_probability, breakeven + self.prediction_edge_margin)
        stages["prediction_gate"] = {
            "mode": self.prediction_mode,
            "required_probability": round(required, 3),
            "breakeven_probability": round(breakeven, 3),
            "edge_margin": self.prediction_edge_margin,
            "reward_risk": round(proposal.take_pct / max(proposal.stop_pct, 1e-9), 2),
        }

        if self.prediction_mode == "soft":
            # The predictor has no calibration yet and reads strong trends as
            # "overbought", so it blocks almost every continuation entry. In soft
            # mode it only vetoes strong opposite conviction or very low probability.
            opposite_strong = (
                verdict["direction"] in ("long", "short")
                and verdict["direction"] != proposal.side
                and verdict["probability"] >= self.prediction_soft_opposite
            )
            too_low = verdict["probability"] < self.prediction_soft_floor
            stages["prediction_gate"].update(
                {"soft_floor": self.prediction_soft_floor, "soft_opposite": self.prediction_soft_opposite}
            )
            if opposite_strong or too_low:
                why = (
                    f"strong opposite {verdict['direction']} p={verdict['probability']:.2f}"
                    if opposite_strong
                    else f"probability {verdict['probability']:.2f} < floor {self.prediction_soft_floor:.2f}"
                )
                self._log_decision(cand, proposal.side, proposal.confidence, proposal, news,
                                   f"prediction veto: {why}: {verdict['reason']}", "llm", "prediction_veto", stages, now)
                summary["skipped"]["prediction_veto"] = summary["skipped"].get("prediction_veto", 0) + 1
                self.mark_cooldown(cand.symbol, now)
                return False
            log.info("prediction soft-pass for %s (proposal=%s, p=%.2f)", cand.symbol, proposal.side, verdict["probability"])
            return True

        if verdict["direction"] != proposal.side or verdict["probability"] < required:
            reason = "prediction_veto"
            self._log_decision(
                cand, proposal.side, proposal.confidence, proposal, news,
                f"prediction {verdict['direction']} p={verdict['probability']:.2f} "
                f"(need >= {required:.2f} for {proposal.take_pct/max(proposal.stop_pct,1e-9):.1f}R): {verdict['reason']}",
                "llm", reason, stages, now,
            )
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return False
        return True

    # ------------------------------------------------------------------ rule trend mode
    def _run_rule_trend(self, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> None:
        """Deterministic 4h trend strategy (the mode that backtested best).

        No LLM calls: entry rules are EMA stack + momentum + RSI band from
        strategy.rule_decision, sizing and exit rules are the same risk engine and
        paper/live broker as every other mode.
        """
        im = interval_ms(self.rule_interval)
        expected_open = (now // im - 1) * im
        cooldowns = self.cooldowns(now)
        for sym in self.rule_symbols:
            if any(p.symbol == sym for p in self.broker.positions.values()):
                continue
            if self._rule_last_bar.get(sym) == expected_open or cooldowns.get(sym, 0) > now:
                continue
            if len(self.broker.positions) >= self.risk.max_positions:
                continue
            try:
                candles = self.ex.closed_klines(sym, self.rule_interval, int(self.cfg.get("loop", {}).get("klines_limit", 250)))
            except Exception as exc:
                log.warning("rule_trend data error %s: %s", sym, exc)
                continue
            if len(candles) < 60:
                continue
            if candles[-1].open_ms != expected_open:
                continue  # bar not published yet; try next tick
            self._rule_last_bar[sym] = expected_open
            try:
                book = self.ex.book_ticker(sym)
            except Exception:
                book = None
            snap = build_snapshot(
                candles, symbol=sym, interval=self.rule_interval, style="trend", book=book,
                funding_bps=0.0, position="flat",
            )
            decision = rule_decision(snap, "trend")
            summary["candidates"].append(sym)
            proposal = Proposal(
                symbol=sym, side=decision.action, entry=snap["price"],
                stop_pct=decision.stop_pct, take_pct=decision.take_pct,
                confidence=decision.confidence, reason=decision.reason, model=decision.model,
            )
            stages = {"candidate": {"symbol": sym, "price": snap["price"], "move_1h_pct": None, "atr_pct": snap.get("atr_pct"), "score": None}}
            cand_obj = Candidate(symbol=sym, price=snap["price"], move_pct=0, change_24h=0, vol_z=0, atr_pct=snap.get("atr_pct") or 0, snapshot=snap, candles=candles)
            atr_pct = float(snap.get("atr_pct") or 0.0)
            if decision.action != "flat" and decision.stop_pct < self.rule_min_stop_atr_ratio * atr_pct:
                why = f"stop_inside_noise({decision.stop_pct:.2f}<{self.rule_min_stop_atr_ratio:.2f}*{atr_pct:.2f})"
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", why, stages, now)
                summary["skipped"]["stop_inside_noise"] = summary["skipped"].get("stop_inside_noise", 0) + 1
                self.mark_cooldown(sym, now)
                continue
            guard = {**self.cfg.get("risk", {}), "min_confidence": float(self.cfg.get("llm", {}).get("min_confidence", 0.55))}
            accepted, why = validate(decision, snap, guard)
            if not accepted:
                cand_obj = Candidate(symbol=sym, price=snap["price"], move_pct=0, change_24h=0, vol_z=0, atr_pct=snap.get("atr_pct") or 0, snapshot=snap, candles=candles)
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", why, stages, now)
                summary["skipped"][why.split("(")[0]] = summary["skipped"].get(why.split("(")[0], 0) + 1
                # Flat/no-signal should not block the next bar for this symbol.
                if why != "model_flat":
                    self.mark_cooldown(sym, now)
                continue

            cand_obj = Candidate(symbol=sym, price=snap["price"], move_pct=0, change_24h=0, vol_z=0, atr_pct=snap.get("atr_pct") or 0, snapshot=snap, candles=candles)
            if self.prediction_enabled:
                try:
                    bundle = self.news_feed.match(sym, max_age_min=int(self.pcfg.get("news_max_age_min", 720)))
                    news = {
                        "catalyst": "yes" if bundle.has_news else "no",
                        "summary": bundle.to_prompt(),
                        "headlines": len(bundle.headlines),
                        "sources": bundle.sources(),
                    }
                except Exception as exc:
                    log.warning("prediction news failed %s: %s", sym, exc)
                    news = {"catalyst": "unclear", "summary": "news unavailable", "headlines": 0, "sources": ""}
                if not self._prediction_gate(cand_obj, proposal, news, stages, summary, now):
                    continue

            try:
                fresh_mark = self.ex.mark_price(sym)["mark"]
                spec = self.ex.symbol_spec(sym)
            except Exception as exc:
                log.warning("rule_trend quote error %s: %s", sym, exc)
                continue
            drift = (fresh_mark - snap["price"]) / snap["price"] * 100.0 if snap["price"] else 0.0
            if abs(drift) > self.max_entry_drift_pct:
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, f"price moved {drift:+.2f}% since scan", "rule", "entry_drift", stages, now)
                summary["skipped"]["entry_drift"] = summary["skipped"].get("entry_drift", 0) + 1
                self.mark_cooldown(sym, now)
                continue
            fresh_spread = (book or {}).get("spread_bps")
            if fresh_spread is not None and fresh_spread > float(self.cfg.get("risk", {}).get("max_spread_bps", 10.0)):
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, "spread widened before execution", "rule", "spread_wide", stages, now)
                summary["skipped"]["spread_wide"] = summary["skipped"].get("spread_wide", 0) + 1
                self.mark_cooldown(sym, now)
                continue
            verdict = self.risk.evaluate(
                equity=equity,
                free_margin=self.broker.free_margin(marks),
                price=fresh_mark,
                spec=spec,
                stop_pct=decision.stop_pct,
                risk_pct=self.risk_pct,
                leverage_cap=self.max_leverage,
                open_positions=len(self.broker.positions),
                open_risk_usd=self.broker.open_risk(marks),
                today_pnl=today_pnl,
                day_start_equity=self._day_start_equity,
                peak_equity=peak,
            )
            stages["sizer"] = {"ok": verdict.allowed, "reason": verdict.reason}
            if not verdict.allowed or verdict.sizing is None:
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, verdict.reason, "rule", verdict.reason.split("(")[0], stages, now)
                summary["skipped"][verdict.reason.split("(")[0]] = summary["skipped"].get(verdict.reason.split("(")[0], 0) + 1
                self.mark_cooldown(sym, now)
                continue

            try:
                pos = self.broker.open_position(
                    bot=PIPELINE_BOT, symbol=sym, side=decision.action, qty=verdict.sizing.qty,
                    ref_price=fresh_mark, stop_pct=decision.stop_pct, take_pct=decision.take_pct,
                    leverage=verdict.sizing.leverage, ts=now, book=book,
                    max_hold_min=self.rule_max_hold_min, strategy="rule_trend", thesis=decision.reason,
                )
            except Exception as exc:
                log.error("rule_trend execution rejected %s: %s", sym, exc)
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, str(exc)[:160], "rule", "order_rejected", stages, now)
                summary["skipped"]["order_rejected"] = summary["skipped"].get("order_rejected", 0) + 1
                self.mark_cooldown(sym, now)
                continue
            self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", None, stages, now)
            self.mark_cooldown(sym, now)
            marks[sym] = fresh_mark
            equity = self.broker.equity(marks)
            summary["opened"].append({"symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
            log.info("EXECUTE %s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx", pos.symbol, pos.side, pos.qty, pos.entry, pos.stop, pos.take, pos.notional, pos.leverage)

        equity = self.broker.equity(marks)
        self.ledger.snapshot_equity(now, self.broker.balance, self.broker.unrealized(marks), len(self.broker.positions))
        summary["equity"] = equity
        summary["balance"] = self.broker.balance

    # ------------------------------------------------------------------ tournament mode
    def _run_tournament(self, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> None:
        """Multiple rule strategies, each with its own 1-position cap.

        No LLM veto here: strategies are compared fairly against the same ATR/risk
        rules. The trained/LLM model stays shadow-only until it earns a live gate.
        """
        for sleeve in self.rule_sleeves:
            if sleeve["style"] == "llm6":
                equity = self._run_llm_sleeve(sleeve, now, summary, marks, equity, today_pnl, peak)
        for sleeve in self.rule_sleeves:
            name = sleeve["name"]
            if sleeve["style"] == "llm6" or name in self.sleeve_disabled:
                continue
            if sleeve["style"] == "squeeze":
                equity = self._run_squeeze_sleeve(sleeve, now, summary, marks, equity, today_pnl, peak)
                continue
            if sleeve["style"] == "swing":
                equity = self._run_swing_sleeve(sleeve, now, summary, marks, equity, today_pnl, peak)
                continue
            if sleeve["style"] in ("hammer", "rsi_bottom"):
                equity = self._run_pattern_sleeve(sleeve, now, summary, marks, equity, today_pnl, peak)
                continue
            im = interval_ms(sleeve["interval"])
            expected_open = (now // im - 1) * im
            sleeve_open = sum(1 for p in self.broker.positions.values() if p.strategy == name)
            if sleeve_open >= sleeve["max_positions"]:
                continue
            for sym in sleeve["symbols"]:
                if len(self.broker.positions) >= self.risk.max_positions:
                    break
                if any(p.symbol == sym for p in self.broker.positions.values()):
                    continue
                key = f"{name}:{sym}"
                if self._rule_last_bar.get(key) == expected_open or self.sleeve_cooldown_until(name, sym) > now:
                    continue
                try:
                    candles = self.ex.closed_klines(sym, sleeve["interval"], int(self.cfg.get("loop", {}).get("klines_limit", 250)))
                except Exception as exc:
                    log.warning("tournament data error %s/%s: %s", name, sym, exc)
                    continue
                if len(candles) < 60:
                    continue
                if candles[-1].open_ms != expected_open:
                    continue
                self._rule_last_bar[key] = expected_open
                try:
                    book = self.ex.book_ticker(sym)
                except Exception:
                    book = None
                snap = build_snapshot(candles, symbol=sym, interval=sleeve["interval"], style=sleeve["style"], book=book, funding_bps=0.0, position="flat")
                decision = rule_decision(snap, sleeve["style"])
                summary["candidates"].append(f"{name}:{sym}")
                proposal = Proposal(
                    symbol=sym, side=decision.action, entry=snap["price"],
                    stop_pct=decision.stop_pct, take_pct=decision.take_pct,
                    confidence=decision.confidence, reason=decision.reason, model=decision.model,
                )
                stages = {"sleeve": name, "candidate": {"symbol": sym, "price": snap["price"], "atr_pct": snap.get("atr_pct"), "score": None}}
                cand_obj = Candidate(symbol=sym, price=snap["price"], move_pct=0, change_24h=0, vol_z=0, atr_pct=snap.get("atr_pct") or 0, snapshot=snap, candles=candles)
                atr_pct = float(snap.get("atr_pct") or 0.0)
                if decision.action != "flat" and decision.stop_pct < sleeve["min_stop_atr_ratio"] * atr_pct:
                    why = f"stop_inside_noise({decision.stop_pct:.2f}<{sleeve['min_stop_atr_ratio']:.2f}*{atr_pct:.2f})"
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", why, stages, now)
                    summary["skipped"]["stop_inside_noise"] = summary["skipped"].get("stop_inside_noise", 0) + 1
                    self.mark_sleeve_cooldown(name, sym, now)
                    continue
                guard = {**self.cfg.get("risk", {}), "min_confidence": float(self.cfg.get("llm", {}).get("min_confidence", 0.55))}
                accepted, why = validate(decision, snap, guard)
                if not accepted:
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", why, stages, now)
                    summary["skipped"][why.split("(")[0]] = summary["skipped"].get(why.split("(")[0], 0) + 1
                    # Flat/no-signal is not a failed entry: do not cool the symbol
                    # down, or the next 4h bar could be skipped entirely.
                    if why != "model_flat":
                        self.mark_sleeve_cooldown(name, sym, now)
                    continue

                try:
                    fresh_mark = self.ex.mark_price(sym)["mark"]
                    spec = self.ex.symbol_spec(sym)
                except Exception as exc:
                    log.warning("tournament quote error %s/%s: %s", name, sym, exc)
                    continue
                drift = (fresh_mark - snap["price"]) / snap["price"] * 100.0 if snap["price"] else 0.0
                if abs(drift) > self.max_entry_drift_pct:
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, f"price moved {drift:+.2f}% since scan", "rule", "entry_drift", stages, now)
                    summary["skipped"]["entry_drift"] = summary["skipped"].get("entry_drift", 0) + 1
                    self.mark_sleeve_cooldown(name, sym, now)
                    continue
                fresh_spread = (book or {}).get("spread_bps")
                if fresh_spread is not None and fresh_spread > float(self.cfg.get("risk", {}).get("max_spread_bps", 10.0)):
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, "spread widened before execution", "rule", "spread_wide", stages, now)
                    summary["skipped"]["spread_wide"] = summary["skipped"].get("spread_wide", 0) + 1
                    self.mark_sleeve_cooldown(name, sym, now)
                    continue
                if not self._model_gate_pass(name, sym, candles, expected_open, snap, decision, cand_obj, proposal, stages, summary, now):
                    continue
                verdict = self.risk.evaluate(
                    equity=equity,
                    free_margin=self.broker.free_margin(marks),
                    price=fresh_mark,
                    spec=spec,
                    stop_pct=decision.stop_pct,
                    risk_pct=sleeve["risk_pct"],
                    leverage_cap=self.max_leverage,
                    open_positions=len(self.broker.positions),
                    open_risk_usd=self.broker.open_risk(marks),
                    today_pnl=today_pnl,
                    day_start_equity=self._day_start_equity,
                    peak_equity=peak,
                )
                stages["sizer"] = {"ok": verdict.allowed, "reason": verdict.reason}
                if not verdict.allowed or verdict.sizing is None:
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, verdict.reason, "rule", verdict.reason.split("(")[0], stages, now)
                    summary["skipped"][verdict.reason.split("(")[0]] = summary["skipped"].get(verdict.reason.split("(")[0], 0) + 1
                    self.mark_sleeve_cooldown(name, sym, now)
                    continue
                try:
                    pos = self.broker.open_position(
                        bot=PIPELINE_BOT, symbol=sym, side=decision.action, qty=verdict.sizing.qty,
                        ref_price=fresh_mark, stop_pct=decision.stop_pct, take_pct=decision.take_pct,
                        leverage=verdict.sizing.leverage, ts=now, book=book,
                        max_hold_min=sleeve["max_hold_min"], strategy=name, thesis=decision.reason,
                    )
                except Exception as exc:
                    log.error("tournament execution rejected %s/%s: %s", name, sym, exc)
                    self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, str(exc)[:160], "rule", "order_rejected", stages, now)
                    summary["skipped"]["order_rejected"] = summary["skipped"].get("order_rejected", 0) + 1
                    self.mark_sleeve_cooldown(name, sym, now)
                    continue
                self._log_decision(cand_obj, decision.action, decision.confidence, proposal, {}, decision.reason, "rule", None, stages, now)
                self.mark_sleeve_cooldown(name, sym, now)
                marks[sym] = fresh_mark
                equity = self.broker.equity(marks)
                summary["opened"].append({"strategy": name, "symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
                log.info("EXECUTE %s/%s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx", name, pos.symbol, pos.side, pos.qty, pos.entry, pos.stop, pos.take, pos.notional, pos.leverage)

        equity = self.broker.equity(marks)
        self.ledger.snapshot_equity(now, self.broker.balance, self.broker.unrealized(marks), len(self.broker.positions))
        summary["equity"] = equity
        summary["balance"] = self.broker.balance

    # ------------------------------------------------------------------ one cycle
    def run_once(self, now: int | None = None) -> dict:
        now = now or now_ms()
        summary = {
            "ts": now,
            "candidates": [],
            "opened": [],
            "closed": [],
            "skipped": {},
            "llm_calls": 0,
            "equity": 0.0,
            "balance": 0.0,
        }

        # 1. risk first
        position_symbols = sorted({p.symbol for p in self.broker.positions.values()})
        marks, books, funding = self._marks(position_symbols) if position_symbols else ({}, {}, {})
        summary["closed"] = self._apply_risk(marks, books, funding, now)

        equity = self.broker.equity(marks)
        self._ensure_day(now, equity)
        today_pnl = self.ledger.realized_pnl_between(now - (now % 86_400_000), now)
        peak = max(self.ledger.peak_equity(), equity)

        if self.mode == "rule_trend":
            self._run_rule_trend(now, summary, marks, equity, today_pnl, peak)
            return summary

        if self.mode == "tournament":
            self._run_tournament(now, summary, marks, equity, today_pnl, peak)
            return summary

        # 2. scout
        held = {p.symbol for p in self.broker.positions.values()}
        cooldowns = self.cooldowns(now)
        try:
            candidates = self.scout.scan(exclude=held, cooldown=cooldowns, now=now)
        except Exception as exc:
            log.warning("scout failed: %s", exc)
            candidates = []
        summary["candidates"] = [c.symbol for c in candidates]
        if not candidates:
            log.info("scout: no qualifying move this cycle")

        # 3. agents, one candidate at a time, under a hard call budget
        start_calls = len(getattr(self.llm, "calls", []))
        for cand in candidates[: self.max_candidates]:
            used = len(getattr(self.llm, "calls", [])) - start_calls
            if used >= self.cycle_llm_budget:
                log.info("cycle LLM budget reached (%d/%d), stopping", used, self.cycle_llm_budget)
                break
            self._process(cand, marks, equity, today_pnl, peak, now, summary)
            marks[cand.symbol] = cand.price
            equity = self.broker.equity(marks)

        # 4. equity snapshot
        equity = self.broker.equity(marks)
        self.ledger.snapshot_equity(now, self.broker.balance, self.broker.unrealized(marks), len(self.broker.positions))
        summary["equity"] = equity
        summary["balance"] = self.broker.balance
        summary["llm_calls"] = len(getattr(self.llm, "calls", [])) - start_calls
        return summary

    def _btc_vol20_pct(self) -> float | None:
        """BTC 20-day realized volatility, annualized percent (cached 6h)."""
        ts, val = self._btc_vol_cache
        if val is not None and time.time() - ts < 6 * 3600:
            return val
        try:
            cs = self.ex.closed_klines("BTCUSDT", "1d", 250)
            closes = [float(c.close) for c in cs]
            if len(closes) < 22:
                return None
            rets = [closes[j] / closes[j - 1] - 1.0 for j in range(len(closes) - 20, len(closes))]
            mean = sum(rets) / len(rets)
            std = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5
            val = std * (365 ** 0.5) * 100.0
            self._btc_vol_cache = (time.time(), val)
            return val
        except Exception as exc:
            log.warning("btc vol fetch failed: %s", exc)
            return None

    def _squeeze_universe(self, max_symbols: int = 60, min_quote_volume: float = 10_000_000.0) -> list[str]:
        universe = getattr(self.scout, "universe", None)
        try:
            tickers = self.ex.all_24h_tickers()
        except Exception:
            return []
        rows = []
        for t in tickers:
            sym = str(t.get("symbol", ""))
            if not sym.endswith("USDT") or sym[:-4] in STABLE_BASES:
                continue
            if universe is not None and sym not in universe:
                continue
            try:
                qv = float(t.get("quoteVolume", 0) or 0)
            except (TypeError, ValueError):
                continue
            if qv < min_quote_volume:
                continue
            rows.append((qv, sym))
        rows.sort(reverse=True)
        return [s for _, s in rows[:max_symbols]]

    def _run_pattern_sleeve(self, sleeve: dict, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> float:
        """Auto-scan the top-60 coins for a repo-derived pattern setup."""
        name = sleeve["name"]
        if name in self.sleeve_disabled:
            return equity
        if sum(1 for p in self.broker.positions.values() if p.strategy == name) >= sleeve["max_positions"]:
            return equity
        if len(self.broker.positions) >= self.risk.max_positions:
            return equity
        im = interval_ms(sleeve["interval"])
        expected_open = (now // im - 1) * im
        key = f"{name}:last_bar"
        if self._rule_last_bar.get(key) == expected_open:
            return equity
        self._rule_last_bar[key] = expected_open
        if sleeve["style"] == "rsi_bottom":
            fg_lo = float(sleeve.get("fg_min", 0.0) or 0.0)
            fg_hi = float(sleeve.get("fg_max", 100.0) or 100.0)
            if fg_lo > 0 or fg_hi < 100:
                fg = current_fear_greed()
                if fg is not None and not (fg_lo <= fg <= fg_hi):
                    summary["skipped"]["fg_filter"] = summary["skipped"].get("fg_filter", 0) + 1
                    log.info("%s skipped: Fear&Greed %s outside %.0f-%.0f", name, fg, fg_lo, fg_hi)
                    return equity
        held = {p.symbol for p in self.broker.positions.values()}
        symbols = [s for s in self._squeeze_universe(int(sleeve.get("universe", 60))) if s not in held]
        detect = hammer_setup if sleeve["style"] == "hammer" else rsi_bottom_setup
        max_drift = float(sleeve.get("max_entry_drift_pct", self.max_entry_drift_pct) or 1.5)

        def _scan_one(sym: str):
            try:
                candles = self.ex.closed_klines(sym, sleeve["interval"], 250)
            except Exception:
                return None
            if len(candles) < 60 or candles[-1].open_ms != expected_open:
                return None
            setup = detect(candles)
            if not setup:
                return None
            return (float(setup.get("score") or 0.0), sym, setup, candles)

        signals = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for res in pool.map(_scan_one, symbols):
                if res:
                    signals.append(res)
        if not signals:
            return equity
        signals.sort(key=lambda x: -x[0])
        _score, sym, setup, candles = signals[0]
        summary["candidates"].append(f"{name}:{sym}")
        side = setup["side"]
        price = setup["price"]
        reason = setup["reason"]
        proposal = Proposal(symbol=sym, side=side, entry=price, stop_pct=setup["stop_pct"], take_pct=setup["take_pct"], confidence=0.65, reason=reason, model="pattern")
        stages = {"sleeve": name, "candidate": {"symbol": sym, "price": price, "atr_pct": setup.get("atr_pct"), "score": _score}}
        cand_obj = Candidate(symbol=sym, price=price, move_pct=0, change_24h=0, vol_z=0, atr_pct=setup.get("atr_pct") or 0, snapshot={"atr_pct": setup.get("atr_pct")}, candles=candles)
        try:
            fresh_mark = self.ex.mark_price(sym)["mark"]
            spec = self.ex.symbol_spec(sym)
            book = self.ex.book_ticker(sym)
        except Exception as exc:
            log.warning("%s quote error %s: %s", name, sym, exc)
            return equity
        drift = (fresh_mark - price) / price * 100.0 if price else 0.0
        if abs(drift) > max_drift:
            self._log_decision(cand_obj, side, 0.65, proposal, {}, f"price moved {drift:+.2f}% since bar close", "rule", "entry_drift", stages, now)
            summary["skipped"]["entry_drift"] = summary["skipped"].get("entry_drift", 0) + 1
            return equity
        verdict = self.risk.evaluate(
            equity=equity, free_margin=self.broker.free_margin(marks), price=fresh_mark, spec=spec,
            stop_pct=setup["stop_pct"], risk_pct=sleeve["risk_pct"], leverage_cap=self.max_leverage,
            open_positions=len(self.broker.positions), open_risk_usd=self.broker.open_risk(marks),
            today_pnl=today_pnl, day_start_equity=self._day_start_equity, peak_equity=peak,
        )
        stages["sizer"] = {"ok": verdict.allowed, "reason": verdict.reason}
        if not verdict.allowed or verdict.sizing is None:
            why = verdict.reason.split("(")[0]
            self._log_decision(cand_obj, side, 0.65, proposal, {}, verdict.reason, "rule", why, stages, now)
            summary["skipped"][why] = summary["skipped"].get(why, 0) + 1
            return equity
        try:
            pos = self.broker.open_position(
                bot=PIPELINE_BOT, symbol=sym, side=side, qty=verdict.sizing.qty, ref_price=fresh_mark,
                stop_pct=setup["stop_pct"], take_pct=setup["take_pct"], leverage=verdict.sizing.leverage,
                ts=now, book=book, max_hold_min=sleeve["max_hold_min"], strategy=name, thesis=reason,
            )
        except Exception as exc:
            log.error("%s execution rejected %s: %s", name, sym, exc)
            self._log_decision(cand_obj, side, 0.65, proposal, {}, str(exc)[:160], "rule", "order_rejected", stages, now)
            summary["skipped"]["order_rejected"] = summary["skipped"].get("order_rejected", 0) + 1
            return equity
        self._log_decision(cand_obj, side, 0.65, proposal, {}, reason, "rule", None, stages, now)
        marks[sym] = fresh_mark
        equity = self.broker.equity(marks)
        summary["opened"].append({"strategy": name, "symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
        log.info("EXECUTE %s/%s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx", name, pos.symbol, pos.side, pos.qty, pos.entry, pos.stop, pos.take, pos.notional, pos.leverage)
        return equity

    def _run_swing_sleeve(self, sleeve: dict, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> float:
        """1d ATR-adaptive swing trend, auto-scanning the top-60 liquid coins."""
        name = sleeve["name"]
        if name in self.sleeve_disabled:
            return equity
        if sum(1 for p in self.broker.positions.values() if p.strategy == name) >= sleeve["max_positions"]:
            return equity
        if len(self.broker.positions) >= self.risk.max_positions:
            return equity
        im = interval_ms(sleeve["interval"])
        expected_open = (now // im - 1) * im
        key = f"{name}:last_bar"
        if self._rule_last_bar.get(key) == expected_open:
            return equity
        self._rule_last_bar[key] = expected_open
        if sleeve.get("btc_vol_block"):
            vol = self._btc_vol20_pct()
            if vol is not None and vol > sleeve["btc_vol_block"]:
                summary["skipped"]["btc_vol_block"] = summary["skipped"].get("btc_vol_block", 0) + 1
                log.info("swing skipped: BTC 20d vol %.1f%% > %.1f%%", vol, sleeve["btc_vol_block"])
                return equity
        held = {p.symbol for p in self.broker.positions.values()}
        symbols = [s for s in self._squeeze_universe(int(sleeve.get("universe", 60))) if s not in held]
        guard = {**self.cfg.get("risk", {}), "min_confidence": float(self.cfg.get("llm", {}).get("min_confidence", 0.55))}
        guard["max_stop_pct"] = max(12.0, float(guard.get("max_stop_pct", 4.0)))
        guard["max_atr_pct"] = max(12.0, float(guard.get("max_atr_pct", 8.0)))

        def _scan_one(sym: str):
            try:
                candles = self.ex.closed_klines(sym, sleeve["interval"], 250)
            except Exception:
                return None
            if len(candles) < 60 or candles[-1].open_ms != expected_open:
                return None
            snap = build_snapshot(candles, symbol=sym, interval=sleeve["interval"], style="trend_atr", book=None, funding_bps=0.0, position="flat")
            decision = rule_decision(snap, "trend_atr")
            if decision.action == "flat":
                return None
            accepted, _why = validate(decision, snap, guard)
            if not accepted:
                return None
            score = abs(float(snap.get("ret24_pct") or 0.0))
            return (score, sym, snap, decision, candles)

        signals = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for res in pool.map(_scan_one, symbols):
                if res:
                    signals.append(res)
        if not signals:
            return equity
        signals.sort(key=lambda x: -x[0])
        _score, sym, snap, decision, candles = signals[0]
        summary["candidates"].append(f"{name}:{sym}")
        side = decision.action
        reason = decision.reason
        proposal = Proposal(symbol=sym, side=side, entry=snap["price"], stop_pct=decision.stop_pct, take_pct=decision.take_pct, confidence=decision.confidence, reason=reason, model=decision.model)
        stages = {"sleeve": name, "candidate": {"symbol": sym, "price": snap["price"], "atr_pct": snap.get("atr_pct"), "score": round(_score, 2)}}
        cand_obj = Candidate(symbol=sym, price=snap["price"], move_pct=0, change_24h=0, vol_z=0, atr_pct=snap.get("atr_pct") or 0, snapshot=snap, candles=candles)
        try:
            fresh_mark = self.ex.mark_price(sym)["mark"]
            spec = self.ex.symbol_spec(sym)
            book = self.ex.book_ticker(sym)
        except Exception as exc:
            log.warning("swing quote error %s: %s", sym, exc)
            return equity
        drift = (fresh_mark - snap["price"]) / snap["price"] * 100.0 if snap["price"] else 0.0
        if abs(drift) > self.max_entry_drift_pct:
            self._log_decision(cand_obj, side, decision.confidence, proposal, {}, f"price moved {drift:+.2f}% since bar close", "rule", "entry_drift", stages, now)
            summary["skipped"]["entry_drift"] = summary["skipped"].get("entry_drift", 0) + 1
            return equity
        verdict = self.risk.evaluate(
            equity=equity, free_margin=self.broker.free_margin(marks), price=fresh_mark, spec=spec,
            stop_pct=decision.stop_pct, risk_pct=sleeve["risk_pct"], leverage_cap=self.max_leverage,
            open_positions=len(self.broker.positions), open_risk_usd=self.broker.open_risk(marks),
            today_pnl=today_pnl, day_start_equity=self._day_start_equity, peak_equity=peak,
        )
        stages["sizer"] = {"ok": verdict.allowed, "reason": verdict.reason}
        if not verdict.allowed or verdict.sizing is None:
            self._log_decision(cand_obj, side, decision.confidence, proposal, {}, verdict.reason, "rule", verdict.reason.split("(")[0], stages, now)
            summary["skipped"][verdict.reason.split("(")[0]] = summary["skipped"].get(verdict.reason.split("(")[0], 0) + 1
            return equity
        try:
            pos = self.broker.open_position(
                bot=PIPELINE_BOT, symbol=sym, side=side, qty=verdict.sizing.qty, ref_price=fresh_mark,
                stop_pct=decision.stop_pct, take_pct=decision.take_pct, leverage=verdict.sizing.leverage,
                ts=now, book=book, max_hold_min=sleeve["max_hold_min"], strategy=name, thesis=reason,
            )
        except Exception as exc:
            log.error("swing execution rejected %s: %s", sym, exc)
            self._log_decision(cand_obj, side, decision.confidence, proposal, {}, str(exc)[:160], "rule", "order_rejected", stages, now)
            summary["skipped"]["order_rejected"] = summary["skipped"].get("order_rejected", 0) + 1
            return equity
        self._log_decision(cand_obj, side, decision.confidence, proposal, {}, reason, "rule", None, stages, now)
        marks[sym] = fresh_mark
        equity = self.broker.equity(marks)
        summary["opened"].append({"strategy": name, "symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
        log.info("EXECUTE %s/%s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx", name, pos.symbol, pos.side, pos.qty, pos.entry, pos.stop, pos.take, pos.notional, pos.leverage)
        return equity

    def _run_squeeze_sleeve(self, sleeve: dict, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> float:
        """8h volatility-squeeze breakout sleeve (auto-scans the liquid universe)."""
        name = sleeve["name"]
        if name in self.sleeve_disabled:
            return equity
        if sum(1 for p in self.broker.positions.values() if p.strategy == name) >= sleeve["max_positions"]:
            return equity
        if len(self.broker.positions) >= self.risk.max_positions:
            return equity
        im = interval_ms(sleeve["interval"])
        expected_open = (now // im - 1) * im
        key = f"{name}:last_bar"
        if self._rule_last_bar.get(key) == expected_open:
            return equity
        self._rule_last_bar[key] = expected_open
        if sleeve.get("btc_vol_block"):
            vol = self._btc_vol20_pct()
            if vol is not None and vol > sleeve["btc_vol_block"]:
                summary["skipped"]["btc_vol_block"] = summary["skipped"].get("btc_vol_block", 0) + 1
                log.info("squeeze skipped: BTC 20d vol %.1f%% > %.1f%%", vol, sleeve["btc_vol_block"])
                return equity
        held = {p.symbol for p in self.broker.positions.values()}
        symbols = [s for s in self._squeeze_universe(int(sleeve.get("universe", 60))) if s not in held]

        def _scan_one(sym: str):
            try:
                candles = self.ex.closed_klines(sym, sleeve["interval"], 250)
            except Exception:
                return None
            if len(candles) < 140 or candles[-1].open_ms != expected_open:
                return None
            setup = squeeze_setup(candles)
            if not setup:
                return None
            return (setup["score"], sym, setup, candles)

        signals = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for res in pool.map(_scan_one, symbols):
                if res:
                    signals.append(res)
        if not signals:
            return equity
        signals.sort(key=lambda x: -x[0])
        _score, sym, setup, candles = signals[0]
        summary["candidates"].append(f"{name}:{sym}")
        side = setup["side"]
        reason = f"squeeze breakout {side} (bw rank {setup['bw_rank']:.2f}, atr rank {setup['atr_rank']:.2f})"
        proposal = Proposal(symbol=sym, side=side, entry=setup["close"], stop_pct=setup["stop_pct"], take_pct=setup["take_pct"], confidence=0.65, reason=reason, model="rule")
        snap = {"price": setup["close"], "atr_pct": setup["atr_pct"]}
        stages = {"sleeve": name, "candidate": {"symbol": sym, "price": setup["close"], "atr_pct": setup["atr_pct"], "score": setup["score"]}}
        cand_obj = Candidate(symbol=sym, price=setup["close"], move_pct=0, change_24h=0, vol_z=0, atr_pct=setup["atr_pct"], snapshot=snap, candles=candles)
        try:
            fresh_mark = self.ex.mark_price(sym)["mark"]
            spec = self.ex.symbol_spec(sym)
            book = self.ex.book_ticker(sym)
        except Exception as exc:
            log.warning("squeeze quote error %s: %s", sym, exc)
            return equity
        drift = (fresh_mark - setup["close"]) / setup["close"] * 100.0 if setup["close"] else 0.0
        if abs(drift) > sleeve["max_entry_drift_pct"]:
            self._log_decision(cand_obj, side, 0.65, proposal, {}, f"price moved {drift:+.2f}% since bar close", "rule", "entry_drift", stages, now)
            summary["skipped"]["entry_drift"] = summary["skipped"].get("entry_drift", 0) + 1
            return equity
        fresh_spread = (book or {}).get("spread_bps")
        if fresh_spread is not None and fresh_spread > float(self.cfg.get("risk", {}).get("max_spread_bps", 10.0)):
            self._log_decision(cand_obj, side, 0.65, proposal, {}, "spread widened before execution", "rule", "spread_wide", stages, now)
            summary["skipped"]["spread_wide"] = summary["skipped"].get("spread_wide", 0) + 1
            return equity
        verdict = self.risk.evaluate(
            equity=equity,
            free_margin=self.broker.free_margin(marks),
            price=fresh_mark,
            spec=spec,
            stop_pct=setup["stop_pct"],
            risk_pct=sleeve["risk_pct"],
            leverage_cap=self.max_leverage,
            open_positions=len(self.broker.positions),
            open_risk_usd=self.broker.open_risk(marks),
            today_pnl=today_pnl,
            day_start_equity=self._day_start_equity,
            peak_equity=peak,
        )
        stages["sizer"] = {"ok": verdict.allowed, "reason": verdict.reason}
        if not verdict.allowed or verdict.sizing is None:
            self._log_decision(cand_obj, side, 0.65, proposal, {}, verdict.reason, "rule", verdict.reason.split("(")[0], stages, now)
            summary["skipped"][verdict.reason.split("(")[0]] = summary["skipped"].get(verdict.reason.split("(")[0], 0) + 1
            return equity
        try:
            pos = self.broker.open_position(
                bot=PIPELINE_BOT, symbol=sym, side=side, qty=verdict.sizing.qty,
                ref_price=fresh_mark, stop_pct=setup["stop_pct"], take_pct=setup["take_pct"],
                leverage=verdict.sizing.leverage, ts=now, book=book,
                max_hold_min=sleeve["max_hold_min"], strategy=name, thesis=reason,
            )
        except Exception as exc:
            log.error("squeeze execution rejected %s: %s", sym, exc)
            self._log_decision(cand_obj, side, 0.65, proposal, {}, str(exc)[:160], "rule", "order_rejected", stages, now)
            summary["skipped"]["order_rejected"] = summary["skipped"].get("order_rejected", 0) + 1
            return equity
        self._log_decision(cand_obj, side, 0.65, proposal, {}, reason, "rule", None, stages, now)
        marks[sym] = fresh_mark
        equity = self.broker.equity(marks)
        summary["opened"].append({"strategy": name, "symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
        log.info("EXECUTE %s/%s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx", name, pos.symbol, pos.side, pos.qty, pos.entry, pos.stop, pos.take, pos.notional, pos.leverage)
        return equity

    def _run_llm_sleeve(self, sleeve: dict, now: int, summary: dict, marks: dict, equity: float, today_pnl: float, peak: float) -> float:
        """Run the original six-role LLM pipeline as one tournament sleeve.

        1h horizon, one open position max, own strategy tag/kill-switch state.
        Runs before the rule sleeves so it gets first use of a free global slot.
        """
        name = sleeve["name"]
        if name in self.sleeve_disabled:
            return equity
        if sum(1 for p in self.broker.positions.values() if p.strategy == name) >= sleeve["max_positions"]:
            return equity
        if len(self.broker.positions) >= self.risk.max_positions:
            return equity
        im = interval_ms(sleeve["interval"])
        expected_open = (now // im - 1) * im
        key = f"{name}:last_bar"
        if self._rule_last_bar.get(key) == expected_open:
            return equity
        # Mark the hour as handled before any slow LLM call, so a timeout cannot
        # cause the same 1h bar to be re-run on the next poll.
        self._rule_last_bar[key] = expected_open
        held = {p.symbol for p in self.broker.positions.values()}
        try:
            candidates = self.scout.scan(exclude=held, cooldown=self.cooldowns(now), now=now)
        except Exception as exc:
            log.warning("llm sleeve scout failed: %s", exc)
            candidates = []
        summary["candidates"].extend(f"{name}:{c.symbol}" for c in candidates[: int(sleeve.get("max_candidates", 1))])
        if not candidates:
            return equity
        start_calls = len(getattr(self.llm, "calls", []))
        for cand in candidates[: int(sleeve.get("max_candidates", 1))]:
            if len(self.broker.positions) >= self.risk.max_positions:
                break
            if sum(1 for p in self.broker.positions.values() if p.strategy == name) >= sleeve["max_positions"]:
                break
            if len(getattr(self.llm, "calls", [])) - start_calls >= self.cycle_llm_budget:
                break
            self._process(cand, marks, equity, today_pnl, peak, now, summary, sleeve=sleeve)
            marks[cand.symbol] = cand.price
            equity = self.broker.equity(marks)
        return equity

    def _process(self, cand: Candidate, marks: dict, equity: float, today_pnl: float, peak: float, now: int, summary: dict, sleeve: dict | None = None) -> None:
        strategy = sleeve["name"] if sleeve else "pipeline"
        risk_pct = float(sleeve["risk_pct"]) if sleeve else self.risk_pct
        max_hold_min = int(sleeve["max_hold_min"]) if sleeve else self.max_hold_min
        log.info("scout flag: %s", cand.flag())
        stages: dict[str, object] = {
            "candidate": {
                "symbol": cand.symbol,
                "price": cand.price,
                "move_1h_pct": cand.move_pct,
                "change_24h_pct": cand.change_24h,
                "vol_z": cand.vol_z,
                "atr_pct": cand.atr_pct,
                "score": cand.score,
            }
        }
        if sleeve:
            stages["sleeve"] = strategy

        # --- Venue listing: a symbol on mainnet tickers may not exist on demo/live
        if not self.broker.is_symbol_tradable(cand.symbol):
            reason = "symbol_not_on_venue"
            self._log_decision(cand, "flat", 0.0, None, None, "not listed as a TRADING perpetual", "code", reason, stages, now)
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return

        # --- News
        try:
            bundle = self.news_feed.match(cand.symbol, max_age_min=int(self.pcfg.get("news_max_age_min", 720)))
            news = self.news_agent.run(cand, bundle)
        except (AuthError, LLMError) as exc:
            log.warning("news agent failed: %s", str(exc)[:160])
            news = {"catalyst": "unclear", "direction": "neutral", "summary": "news agent failed", "sources": "", "model": "fallback", "headlines": 0}
        stages["news"] = news
        log.info("news: catalyst=%s | %s", news.get("catalyst"), news.get("summary"))

        # --- Chart
        try:
            proposal = self.chart_agent.run(cand)
        except (AuthError, LLMError) as exc:
            log.warning("chart agent failed: %s", str(exc)[:160])
            self._log_decision(cand, "flat", 0.0, None, None, str(exc)[:120], "llm_error", "chart_failed", stages, now)
            summary["skipped"]["chart_failed"] = summary["skipped"].get("chart_failed", 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return
        stages["chart"] = asdict(proposal)
        log.info(
            "chart: %s stop=%.2f%% take=%.2f%% conf=%.2f | %s",
            proposal.side,
            proposal.stop_pct,
            proposal.take_pct,
            proposal.confidence,
            proposal.reason,
        )

        ok, why = self._validate_proposal(proposal, cand)
        if not ok:
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, proposal.reason, "llm", why, stages, now)
            summary["skipped"][why] = summary["skipped"].get(why, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return

        # --- Correlation filter: don't stack a second same-direction bet on coins
        blocked = self._correlation_block(cand, proposal.side)
        if blocked:
            other, corr = blocked
            reason = f"correlated_position({corr:.2f})"
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, f"correlated with open {other}", "code", reason, stages, now)
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return

        # --- Skeptic
        try:
            review = self.skeptic_agent.run(proposal, cand, news)
        except (AuthError, LLMError) as exc:
            log.warning("skeptic agent failed: %s", str(exc)[:160])
            review = {"verdict": "SKIP", "argument": "skeptic unavailable", "confidence": 0.0}
        stages["skeptic"] = review
        log.info("skeptic: %s | %s", review["verdict"], review["argument"])

        if review["verdict"] != "BUY":
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, review["argument"], "llm", f"skeptic_{review['verdict'].lower()}", stages, now)
            summary["skipped"][f"skeptic_{review['verdict'].lower()}"] = (
                summary["skipped"].get(f"skeptic_{review['verdict'].lower()}", 0) + 1
            )
            self.mark_cooldown(cand.symbol, now)
            return

        # --- Prediction desk: probability the trade reaches target before stop
        if not self._prediction_gate(cand, proposal, news, stages, summary, now):
            return

        # --- Executor freshness: check the price we would actually trade
        try:
            book = self.ex.book_ticker(cand.symbol)
            fresh_mark = self.ex.mark_price(cand.symbol)["mark"]
        except Exception:
            book = None
            fresh_mark = cand.price
        drift = (fresh_mark - cand.price) / cand.price * 100.0 if cand.price else 0.0
        if abs(drift) > self.max_entry_drift_pct:
            reason = "entry_drift"
            self._log_decision(
                cand, proposal.side, proposal.confidence, proposal, news,
                f"price moved {drift:+.2f}% since scan", "code", reason, stages, now,
            )
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return
        fresh_spread = (book or {}).get("spread_bps")
        if fresh_spread is not None and fresh_spread > float(self.cfg.get("risk", {}).get("max_spread_bps", 10.0)):
            reason = f"spread_wide({fresh_spread:.1f}bps)"
            self._log_decision(
                cand, proposal.side, proposal.confidence, proposal, news,
                "spread widened before execution", "code", reason, stages, now,
            )
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return

        # --- Sizer (code)
        try:
            spec = self.ex.symbol_spec(cand.symbol)
        except Exception as exc:
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, str(exc), "code", "spec_failed", stages, now)
            return

        verdict = self.risk.evaluate(
            equity=equity,
            free_margin=self.broker.free_margin(marks),
            price=fresh_mark,
            spec=spec,
            stop_pct=proposal.stop_pct,
            risk_pct=risk_pct,
            leverage_cap=self.max_leverage,
            open_positions=len(self.broker.positions),
            open_risk_usd=self.broker.open_risk(marks),
            today_pnl=today_pnl,
            day_start_equity=self._day_start_equity,
            peak_equity=peak,
        )
        stages["sizer"] = {
            "ok": verdict.allowed,
            "reason": verdict.reason,
            "qty": verdict.sizing.qty if verdict.sizing else 0,
            "notional": verdict.sizing.notional if verdict.sizing else 0,
            "leverage": verdict.sizing.leverage if verdict.sizing else 0,
        }
        if not verdict.allowed or verdict.sizing is None:
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, verdict.reason, "code", verdict.reason.split("(")[0], stages, now)
            summary["skipped"][verdict.reason.split("(")[0]] = (
                summary["skipped"].get(verdict.reason.split("(")[0], 0) + 1
            )
            self.mark_cooldown(cand.symbol, now)
            return

        # --- Executor (code)
        thesis = f"{news.get('summary', '')} | {proposal.reason} | {review['argument']}"[:500]
        try:
            pos = self.broker.open_position(
                bot=PIPELINE_BOT,
                symbol=cand.symbol,
                side=proposal.side,
                qty=verdict.sizing.qty,
                ref_price=fresh_mark,
                stop_pct=proposal.stop_pct,
                take_pct=proposal.take_pct,
                leverage=verdict.sizing.leverage,
                ts=now,
                book=book,
                max_hold_min=max_hold_min,
                strategy=strategy,
                thesis=thesis,
                news=news.get("sources", ""),
            )
        except Exception as exc:
            # One rejected order must never abort the rest of the cycle.
            log.error("execution rejected for %s: %s", cand.symbol, exc)
            reason = "order_rejected"
            self._log_decision(cand, proposal.side, proposal.confidence, proposal, news, str(exc)[:160], "code", reason, stages, now)
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            self.mark_cooldown(cand.symbol, now)
            return
        self._log_decision(cand, proposal.side, review["confidence"], proposal, news, thesis, "llm", None, stages, now)
        self.mark_cooldown(cand.symbol, now)
        summary["opened"].append({"strategy": strategy, "symbol": pos.symbol, "side": pos.side, "qty": pos.qty, "entry": pos.entry})
        log.info(
            "EXECUTE %s/%s %s qty=%.6f @%.6f stop=%.6f take=%.6f notional=%.2f lev=%dx horizon=%dmin",
            strategy,
            pos.symbol,
            pos.side,
            pos.qty,
            pos.entry,
            pos.stop,
            pos.take,
            pos.notional,
            pos.leverage,
            pos.max_hold_min,
        )

    # ------------------------------------------------------------------ gates
    def _validate_proposal(self, p: Proposal, cand: Candidate) -> tuple[bool, str]:
        if p.side not in ("long", "short"):
            return False, "chart_flat"
        if p.confidence < self.min_chart_confidence:
            return False, f"chart_low_conf({p.confidence:.2f})"
        if not (0.4 <= p.stop_pct <= 3.0):
            return False, f"stop_out_of_range({p.stop_pct:.2f})"
        if p.take_pct / max(p.stop_pct, 1e-9) < 1.5:
            return False, "reward_risk_below_1.5"
        risk = self.cfg.get("risk", {})
        min_atr = float(risk.get("min_atr_pct", 0.25))
        max_atr = float(risk.get("max_atr_pct", 6.0))
        if not (min_atr <= cand.atr_pct <= max_atr):
            return False, f"atr_out_of_band({cand.atr_pct:.2f})"
        # Trend alignment: do not fight the EMA50. Shorts in an uptrend were the
        # worst slice of the live record (9 trades, 11% win, -0.28 net).
        ema50 = cand.snapshot.get("ema50")
        slope = cand.snapshot.get("ema50_slope") or 0.0
        if ema50:
            if p.side == "long" and cand.price < ema50 and slope < 0:
                return False, "against_trend"
            if p.side == "short" and cand.price > ema50 and slope > 0:
                return False, "against_trend"

        # A violent hour is a move in progress, not a fade: do not buy a crash
        # or short a squeeze just because "it looks oversold".
        if cand.atr_pct > 0 and abs(cand.move_pct) > 1.5 * cand.atr_pct:
            move_side = "long" if cand.move_pct > 0 else "short"
            if p.side != move_side:
                return False, "counter_move"
        spread = cand.snapshot.get("spread_bps")
        if spread is not None and spread > float(risk.get("max_spread_bps", 6.0)):
            return False, f"spread_wide({spread:.1f}bps)"
        return True, "ok"

    def _log_decision(self, cand, action, confidence, proposal, news, reason, source, reject, stages, now) -> None:
        self.ledger.log_decision(
            ts=now,
            bot=PIPELINE_BOT,
            symbol=cand.symbol,
            interval="1h",
            action=action,
            confidence=confidence,
            stop_pct=proposal.stop_pct if isinstance(proposal, Proposal) else None,
            take_pct=proposal.take_pct if isinstance(proposal, Proposal) else None,
            reason=str(reason)[:200],
            model=getattr(self.llm, "models", [""])[0] if getattr(self.llm, "available", False) else "rule",
            source=source,
            latency_ms=None,
            accepted=1 if reject is None else 0,
            reject_reason=reject,
            raw=json.dumps(stages, default=str)[:1500],
        )

    # ------------------------------------------------------------------ loop
    def run(
        self,
        scan_seconds: int | None = None,
        max_minutes: float | None = None,
        poll_seconds: float | None = None,
    ) -> None:
        """Two-speed loop: fast stop checks, slower event scans."""
        interval = float(scan_seconds or self.scan_interval)
        poll = float(poll_seconds or self.poll_seconds)
        started = time.time()
        next_scan = 0.0
        log.info("Pipeline running. scan=%.0fs, risk-tick=%.0fs, Ctrl+C to stop.", interval, poll)
        try:
            while True:
                now = now_ms()
                try:
                    if time.time() >= next_scan:
                        s = self.run_once(now)
                        next_scan = time.time() + interval
                        log.info(
                            "cycle: equity=%.4f open=%d candidates=%d opened=%d closed=%d llm=%d",
                            s["equity"],
                            len(self.broker.positions),
                            len(s["candidates"]),
                            len(s["opened"]),
                            len(s["closed"]),
                            s["llm_calls"],
                        )
                    else:
                        self.manage_positions(now)
                except KeyboardInterrupt:
                    raise
                except Exception as exc:
                    log.exception("cycle failed: %s", exc)
                if max_minutes and (time.time() - started) / 60.0 >= max_minutes:
                    break
                time.sleep(poll)
        except KeyboardInterrupt:
            log.info("stopped by user.")
        finally:
            self.ledger.close()
