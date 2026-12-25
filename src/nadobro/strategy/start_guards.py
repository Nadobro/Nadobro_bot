"""Pure pre-start verdicts for a strategy config.

No DB, no venue, no Telegram: each function takes the session state plus the
numbers it needs and returns ``(ok, reason)``. ``bot_runtime`` gathers the live
inputs (price, leverage) and calls in; keeping the rule here lets the SL/TP
invariant suite exercise it without a database driver.
"""
from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)


def first_order_notional_usd(configs: dict) -> float:
    """Notional of ONE order the mapped engine config will place: the
    per-order size for quote/trigger ladders, else the grid's total split over
    its levels (``grid_executor`` caps each level at total / levels). Delta Neutral opens
    its two legs together, so there it is both of them."""
    def _num(key: str) -> float:
        try:
            return float(configs.get(key) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    leg = _num("leg_amount_quote")
    if leg > 0:
        return leg * (1.0 + _num("hedge_ratio"))
    per_order = _num("order_amount_quote")
    if per_order > 0:
        # Mid and the fill-anchored grid carry the whole SIDE here and split it
        # over ``ladder_levels`` rungs; a one-shot taker ladder has no such key.
        rungs = _num("ladder_levels")
        return per_order / rungs if rungs >= 1 else per_order
    total, levels = _num("total_amount_quote"), _num("levels_count")
    return total / levels if total > 0 and levels >= 1 else total


def sl_fee_floor_verdict(
    strategy: str, state: dict, *, mid: float, product: str, leverage: float,
    network: str = "mainnet",
) -> tuple[bool, str]:
    """``(ok, reason)`` — is the session stop-loss larger than the fees of the
    first order alone? A disarmed stop (0) has nothing to trip and passes; an
    unknown size or price passes (the gate only refuses what it can show)."""
    from src.nadobro.quant.sltp_overshoot import min_sl_pct_for_fees
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, session_margin_usd

    sl_pct = float(effective_sl_tp_pct(strategy, state)[0] or 0.0)
    margin = float(session_margin_usd(state, strategy) or 0.0)
    if sl_pct <= 0 or margin <= 0 or float(mid or 0.0) <= 0:
        return True, ""
    try:
        from decimal import Decimal as _D
        from src.nadobro.strategy.engine_runtime import map_strategy_config

        configs = map_strategy_config(
            strategy, state, _D(str(mid)), product=product,
            leverage=max(1, int(round(float(leverage or 1.0)))), network=network,
        )
    except Exception:  # noqa: BLE001  # policy: degrade-ok(unmappable config is reported by the start path itself)
        logger.debug("fee-floor start guard skipped", exc_info=True)
        return True, ""
    order_usd = first_order_notional_usd(configs)
    floor_pct = min_sl_pct_for_fees(order_usd, margin)
    if order_usd <= 0 or floor_pct <= 0 or sl_pct > floor_pct:
        return True, ""
    need = math.ceil(floor_pct * 10.0 + 1e-9) / 10.0 + 0.1
    return False, (
        f"Your stop-loss of {sl_pct:g}% of margin is ${margin * sl_pct / 100:,.2f}, but the "
        f"fees on the first ${order_usd:,.0f} order alone (in and out) are about "
        f"${margin * floor_pct / 100:,.2f}. The bot would stop itself on fees before price "
        f"moved. Set the stop-loss above {need:.1f}%, or lower leverage or margin per order."
    )
