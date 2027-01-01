"""Position sizing and portfolio-level risk gates.

Every number here is derived from account equity, never from the model's output.
The model may only express direction, a stop distance and a target distance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .exchange import SymbolSpec


@dataclass
class Sizing:
    ok: bool
    reason: str = "ok"
    qty: float = 0.0
    notional: float = 0.0
    margin: float = 0.0
    leverage: int = 1
    risk_usd: float = 0.0


@dataclass
class RiskVerdict:
    allowed: bool
    reason: str
    sizing: Sizing | None = None


def size_position(
    *,
    equity: float,
    free_margin: float,
    price: float,
    spec: SymbolSpec,
    stop_pct: float,
    risk_pct: float,
    max_leverage: int,
    fee_bps: float = 5.0,
    max_notional_usd: float = 0.0,
) -> Sizing:
    """Risk-based sizing: lose roughly `risk_pct` of equity if the stop is hit."""
    if equity <= 0:
        return Sizing(False, "no_equity")
    if free_margin <= 0:
        return Sizing(False, "no_free_margin")
    if price <= 0 or stop_pct <= 0:
        return Sizing(False, "bad_inputs")

    risk_usd = equity * risk_pct / 100.0
    if risk_usd < 0.01:
        return Sizing(False, f"risk_too_small({risk_usd:.4f}$)")

    stop_frac = stop_pct / 100.0
    notional = risk_usd / stop_frac

    lev_cap = max(1, int(max_leverage))
    notional = min(notional, equity * lev_cap * 0.95)
    if max_notional_usd:
        notional = min(notional, float(max_notional_usd))

    # Pick the smallest integer leverage that keeps margin inside free cash.
    leverage = max(1, math.ceil(notional / max(free_margin, 1e-9)))
    leverage = min(leverage, lev_cap)
    notional = min(notional, free_margin * leverage * 0.95)

    # Work out the hard caps first: equity x leverage, free margin x leverage,
    # and the operator's per-order notional cap.
    hard_cap = min(equity * lev_cap * 0.95, free_margin * lev_cap * 0.95)
    if max_notional_usd:
        hard_cap = min(hard_cap, float(max_notional_usd))

    # If risk-based sizing lands under the exchange minimum, use the minimum
    # instead -- provided that is still inside every cap. This is what makes a
    # small account able to trade at all (e.g. $14 equity, 1% risk, 3% stop =
    # $4.61 < $5 min -> trade $5).
    if notional < spec.min_notional:
        if spec.min_notional <= hard_cap + 1e-9:
            notional = spec.min_notional
        else:
            need = spec.min_notional * stop_frac / max(risk_pct / 100.0, 1e-9)
            return Sizing(
                False,
                f"below_min_notional({notional:.2f}<{spec.min_notional:.0f}$ needs ~{need:.0f}$ equity)",
                leverage=leverage,
            )

    qty = spec.round_qty(notional / price)
    if qty <= 0:
        return Sizing(False, "qty_below_step", leverage=leverage)
    filled = qty * price

    # If flooring to the lot step drops us under the exchange minimum, round UP
    # to the minimum instead -- provided that stays inside the hard caps.
    min_round_allowed = False
    if filled < spec.min_notional:
        qty = spec.ceil_qty(max(spec.min_notional / price, qty))
        filled = qty * price
        if qty <= 0:
            return Sizing(False, "qty_below_step", leverage=leverage)
        if filled > hard_cap + 1e-9:
            # Small accounts: one lot can be worth less than the $5 exchange
            # minimum while two lots exceed the per-order cap. Allow that
            # minimum-notional round-up only when the actual risk at the stop
            # stays within the risk budget (plus 10% for lot granularity).
            actual_risk = filled * stop_frac
            if actual_risk <= risk_usd * 1.10 + 1e-9 and filled <= hard_cap * 1.25 + 1e-9:
                min_round_allowed = True
            else:
                return Sizing(
                    False,
                    f"min_notional_rounding_risk({filled:.2f}$ risk {actual_risk:.2f}$>{risk_usd*1.10:.2f}$, cap {hard_cap:.2f})",
                    leverage=leverage,
                )
    if filled > hard_cap + 1e-9 and not min_round_allowed:
        return Sizing(False, f"above_notional_cap({filled:.2f}>{hard_cap:.2f})", leverage=leverage)
    notional = filled
    leverage = min(max(1, math.ceil(notional / max(free_margin, 1e-9))), lev_cap)

    margin = notional / leverage
    if margin > free_margin:
        return Sizing(False, f"insufficient_margin({margin:.2f}>{free_margin:.2f})", leverage=leverage)

    fees = notional * fee_bps / 10_000.0 * 2
    if fees > risk_usd * 0.5:
        return Sizing(False, f"fees_eat_risk({fees:.3f}$ vs risk {risk_usd:.3f}$)")

    return Sizing(
        ok=True,
        qty=qty,
        notional=notional,
        margin=margin,
        leverage=leverage,
        risk_usd=risk_usd,
    )


class RiskEngine:
    """Portfolio gates shared by every bot on the desk."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.max_positions = int(cfg.get("max_positions", 3))
        self.max_total_risk_pct = float(cfg.get("max_total_risk_pct", 3.0))
        self.daily_loss_limit_pct = float(cfg.get("daily_loss_limit_pct", 5.0))
        self.max_drawdown_pct = float(cfg.get("max_drawdown_pct", 15.0))
        self.max_leverage = int(cfg.get("max_leverage", 3))
        self.min_notional_buffer = float(cfg.get("min_notional_buffer", 1.0))
        self.min_equity = float(cfg.get("min_equity", 0.0) or 0.0)

    def evaluate(
        self,
        *,
        equity: float,
        free_margin: float,
        price: float,
        spec: SymbolSpec,
        stop_pct: float,
        risk_pct: float,
        leverage_cap: int,
        open_positions: int,
        open_risk_usd: float,
        today_pnl: float,
        day_start_equity: float,
        peak_equity: float,
        cooldown_until: int = 0,
        now_ms: int = 0,
    ) -> RiskVerdict:
        if equity <= 0:
            return RiskVerdict(False, "account_depleted")
        if self.min_equity and equity < self.min_equity:
            return RiskVerdict(False, f"equity_floor({equity:.2f}<{self.min_equity:.2f})")

        if open_positions >= self.max_positions:
            return RiskVerdict(False, f"max_positions({self.max_positions})")

        if cooldown_until and now_ms and now_ms < cooldown_until:
            mins = (cooldown_until - now_ms) / 60_000
            return RiskVerdict(False, f"cooldown({mins:.0f}m)")

        if day_start_equity > 0:
            loss_pct = -today_pnl / day_start_equity * 100.0
            if loss_pct >= self.daily_loss_limit_pct:
                return RiskVerdict(False, f"daily_loss_limit({loss_pct:.2f}%>={self.daily_loss_limit_pct}%)")

        if peak_equity > 0:
            dd = (peak_equity - equity) / peak_equity * 100.0
            if dd >= self.max_drawdown_pct:
                return RiskVerdict(False, f"max_drawdown({dd:.2f}%>={self.max_drawdown_pct}%)")

        new_risk = equity * risk_pct / 100.0
        if (open_risk_usd + new_risk) > equity * self.max_total_risk_pct / 100.0:
            return RiskVerdict(
                False,
                f"portfolio_risk({(open_risk_usd + new_risk):.2f}$>{(equity * self.max_total_risk_pct / 100.0):.2f}$)",
            )

        sizing = size_position(
            equity=equity,
            free_margin=free_margin,
            price=price,
            spec=spec,
            stop_pct=stop_pct,
            risk_pct=risk_pct,
            max_leverage=min(leverage_cap, self.max_leverage),
            max_notional_usd=float(self.cfg.get("max_notional_usd", 0) or 0),
        )
        if not sizing.ok:
            return RiskVerdict(False, sizing.reason, sizing)
        if sizing.notional < spec.min_notional * self.min_notional_buffer:
            return RiskVerdict(False, "notional_buffer", sizing)
        # Enforce actual dollars at risk after lot rounding / minimum-notional
        # fallback, not just the intended 0.75%. On a $13 account the $5
        # exchange minimum makes one position risk 3-4% of equity; a per-position
        # cap and an actual-risk total cap stop one trade from consuming the
        # whole portfolio budget and blocking every other sleeve.
        actual_risk = sizing.notional * stop_pct / 100.0
        max_pos_risk_pct = float(self.cfg.get("max_position_risk_pct", 0.0) or 0.0)
        if max_pos_risk_pct > 0:
            max_pos_risk = equity * max_pos_risk_pct / 100.0
            if actual_risk > max_pos_risk + 1e-9:
                return RiskVerdict(False, f"position_risk({actual_risk:.2f}$>{max_pos_risk:.2f}$)", sizing)
        total_risk = open_risk_usd + actual_risk
        total_cap = equity * self.max_total_risk_pct / 100.0
        if total_risk > total_cap + 1e-9:
            return RiskVerdict(False, f"portfolio_risk_actual({total_risk:.2f}$>{total_cap:.2f}$)", sizing)
        return RiskVerdict(True, "ok", sizing)
