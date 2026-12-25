"""The rules a Market Maker start has to pass.

Pure: ``bot_runtime`` reads the account into ``StartFacts``, the rules only judge. The
review shows them for the last facts read, and the start repeats them for new ones.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping, Optional

from src.nadobro.strategy.market_maker_plan import Market, Plan, deployed_margin, needed_balance, plan


@dataclass(frozen=True)
class StartFacts:
    """The account on one market at ``read_at``. None = could not be read, never "nothing there"."""

    read_at: float
    position: Optional[float] = None      # coins, below zero = short
    orders: Optional[int] = None          # resting on the market
    desk_plans: Optional[int] = None      # active plans on the market
    free: Optional[float] = None          # dollars


@dataclass(frozen=True)
class Refusal:
    """Why a run may not start. ``reason`` is one of no_trigger_orders, small_margin,
    leverage, tight_stop, unread, position, desk_plan, orders, balance."""

    reason: str
    values: dict = field(default_factory=dict)


def settings_refusal(mode: str, conf: Mapping, market: Market) -> Optional[Refusal]:
    """The first rule the settings themselves break, whatever the account holds."""
    if mode == "rgrid" and not market.trigger_orders:
        return Refusal("no_trigger_orders")
    what = plan(mode, conf, market)
    margin, stop = deployed_margin(conf), _stop_pct(mode, conf)
    if margin < what.smallest_margin:
        return Refusal("small_margin", {"margin": margin, "smallest": what.smallest_margin,
                                        "smallest_order": market.min_order, "leverage": what.leverage})
    return _leverage_refusal(what, stop, market) or _tight_stop_refusal(what, stop, margin)


def account_refusal(mode: str, conf: Mapping, market: Market, facts: StartFacts) -> Optional[Refusal]:
    """The first reason in the account not to start."""
    if facts.position is None:
        return Refusal("unread", {"what": "positions"})
    if facts.position:
        return Refusal("position", {"size": facts.position})
    if facts.orders is None or facts.desk_plans is None:
        return Refusal("unread", {"what": "orders"})
    if facts.desk_plans:
        return Refusal("desk_plan")
    if facts.orders:
        return Refusal("orders", {"count": facts.orders})
    if facts.free is None:
        return Refusal("unread", {"what": "balance"})
    margin, leverage = deployed_margin(conf), plan(mode, conf, market).leverage
    needs = needed_balance(margin, leverage, _number(conf.get("inventory_soft_limit_usd")))
    if facts.free + 1e-9 < needs:
        return Refusal("balance", {"margin": margin, "needs": needs, "free": facts.free})
    return None


def _leverage_refusal(what: Plan, stop: float, market: Market) -> Optional[Refusal]:
    """Nado must not liquidate before the stop loss closes the position."""
    from src.nadobro.quant.liquidation import liquidation_safety

    if what.leverage <= 1 or market.maintenance <= 0:
        return None
    verdict = liquidation_safety(leverage=what.leverage, mmf=market.maintenance, sl_pct=stop, sl_armed=stop > 0)
    if verdict.ok:
        return None
    # Without a stop loss the limit is the leverage above which one is required.
    safe = verdict.max_safe_leverage if stop > 0 else min(verdict.max_safe_leverage, verdict.l_arm)
    return Refusal("leverage", {
        "why": verdict.reason, "leverage": what.leverage, "stop_pct": stop, "safe_leverage": max(1, math.floor(safe)),
        "safe_stop_pct": max(0.0, math.floor(verdict.safe_max_sl_pct * 10) / 10),
        "move_pct": verdict.liq_move_frac * 100, "loss_pct": verdict.liq_loss_pct,
    })


def _tight_stop_refusal(what: Plan, stop: float, margin: float) -> Optional[Refusal]:
    """The fees of the first order alone, in and out, must not reach the stop loss."""
    from src.nadobro.quant.sltp_overshoot import min_sl_pct_for_fees

    if stop <= 0 or margin <= 0:
        return None
    # Reverse Grid leaves with everything it holds at once, and holds itself back when
    # those fees reach the stop loss.
    order = what.orders if what.stop_too_tight else what.order_size
    fees_pct = min_sl_pct_for_fees(order, margin)
    if stop > fees_pct and not what.stop_too_tight:
        return None
    return Refusal("tight_stop", {
        "stop_pct": stop, "margin": margin, "order": order, "first_fees": margin * fees_pct / 100,
        "works_from_pct": round(math.ceil(max(fees_pct, stop) * 10 + 1e-9) / 10 + 0.1, 1),
    })


def hedge_stop_refusal(state: Mapping, product: str, network: str) -> Optional[Refusal]:
    """The same rule for Delta Neutral: its first order is both sides at once. They are sized
    in dollars, so no price is needed."""
    from src.nadobro.quant.sltp_overshoot import min_sl_pct_for_fees
    from src.nadobro.strategy.engine_runtime import map_strategy_config
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    stop, margin = _stop_pct("dn", state), float(session_margin_usd(state, "dn") or 0)
    if stop <= 0 or margin <= 0:
        return None
    cfg = map_strategy_config("dn", dict(state), Decimal(1), product=product, leverage=1, network=network)
    fees_pct = min_sl_pct_for_fees(_number(cfg["leg_amount_quote"]) * (1 + _number(cfg["hedge_ratio"])), margin)
    if stop > fees_pct:
        return None
    return Refusal("tight_stop", {
        "stop": margin * stop / 100, "first_fees": margin * fees_pct / 100,
        "works_from": margin * (math.ceil(fees_pct * 10 + 1e-9) / 10 + 0.1) / 100,
    })


def _stop_pct(mode: str, conf: Mapping) -> float:
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

    return max(0.0, float(effective_sl_tp_pct(mode, conf)[0] or 0.0))


def _number(value: object) -> float:
    try:
        return max(0.0, float(value or 0))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
