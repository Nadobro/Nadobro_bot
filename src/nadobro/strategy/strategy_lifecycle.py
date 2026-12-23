"""Strategy lifecycle helpers shared by runtime stop paths."""

from __future__ import annotations

import logging
from typing import Any

from src.nadobro.config import (
    get_product_id,
    get_spot_metadata,
    get_spot_product_id,
    normalize_volume_spot_symbol,
)
from src.nadobro.strategy.strategy_registry import normalize_strategy_id
from src.nadobro.trading.trade_service import (
    cancel_resting_orders_for_user,
    close_all_positions,
    close_delta_neutral_legs,
    close_position,
    stop_volume_spot_cleanup,
)

logger = logging.getLogger(__name__)

_OWN_CLOSE_ROUNDS = 3


def _volume_spot_managed_size(state: dict[str, Any]) -> float:
    phase = str(state.get("vol_phase") or "").strip().lower()
    try:
        entry_ts = float(state.get("vol_entry_fill_ts") or 0.0)
    except (TypeError, ValueError):
        entry_ts = 0.0
    # Any phase that can hold base must be able to size a sweep. ``entry_ts``
    # already covers most stops, but naming the holding phases explicitly means
    # a stop landing mid-cycle never resolves to "nothing to close" and leaves
    # the user exposed (hold_for_profit is the legacy v4 park state — reachable
    # on a session restarted across the v4.1 deploy).
    # VOL-SWEEP-OVERREACH (self-review 2026-07-31): prefer the controller's
    # authoritative "still held right now" figure. The legacy keys below fall
    # back to vol_entry_size — the last cycle's BUY size, which _finish_cycle
    # never resets — so a FLAT bot authorised a sweep capped at that size, and
    # stop_volume_spot_cleanup's min(wallet_balance, cap) would then sell the
    # user's OWN pre-existing spot holdings. Selling a user's unrelated assets
    # is irreversible; a 0 here correctly sweeps nothing.
    if "vol_open_base" in state:
        try:
            return max(0.0, float(state.get("vol_open_base") or 0.0))
        except (TypeError, ValueError):
            return 0.0
    if (
        phase not in ("filled_wait_close", "pending_close_fill", "hold_for_profit")
        and entry_ts <= 0
    ):
        return 0.0
    if phase == "pending_close_fill":
        for key in ("vol_close_size", "vol_entry_size"):
            try:
                managed = float(state.get(key) or 0.0)
            except (TypeError, ValueError):
                managed = 0.0
            if managed > 0:
                return managed
        return 0.0
    managed = 0.0
    for key in ("vol_close_size", "vol_entry_size"):
        try:
            managed = max(managed, float(state.get(key) or 0.0))
        except (TypeError, ValueError):
            continue
    return managed


def unresolved_close_product(network: str, state: dict[str, Any]) -> dict[str, Any] | None:
    """Failure result when the run's own product cannot be resolved, else None.

    ``close_all_positions`` treats a name it cannot resolve as "every market", so
    a strategy stop must never hand it one: that market-closes positions and
    cancels orders the strategy never opened."""
    product = str(state.get("product") or "").strip()
    if product and get_product_id(product, network=network) is not None:
        return None
    return {
        "success": False,
        "error": f"could not identify the strategy's market ({product or 'none recorded'}) - nothing was closed",
    }


def close_own_part_only(telegram_id: int, network: str, state: dict[str, Any]) -> dict[str, Any] | None:
    """Close only the run's own position when somebody else's is netted into the same
    product: one the user opened by hand, by copy or on the Desk
    (sameproductcontention-1). ``None`` when no such position can be told apart: the
    caller then closes the product as a whole.

    The product's resting orders are cancelled first, as on every stop. The result
    carries ``left_open`` (signed size) so the user is told what was not closed."""
    from src.nadobro.models.database import get_session_live_metrics, get_strategy_session_by_id
    from src.nadobro.trading import live_session
    from src.nadobro.trading.trade_service import get_user_nado_client

    product = str(state.get("product") or "").strip()
    session_id = int(state.get("strategy_session_id") or 0)
    product_id = get_product_id(product, network=network)
    if not session_id or product_id is None:
        return None
    try:
        session = get_strategy_session_by_id(session_id) or {}
        ledger = live_session.foreign_ledger(telegram_id, network, session)
        if not ledger[0]:
            return None
        own_fills = (get_session_live_metrics(session_id, network, user_id=int(telegram_id)) or {}).get("net_base")
    except Exception:  # noqa: BLE001 - whose position it is cannot be told: the whole product, as before
        logger.warning("close: ownership of %s unreadable user=%s session=%s", product, telegram_id, session_id,
                       exc_info=True)
        return None
    client = get_user_nado_client(telegram_id, network=network)
    if client is None:
        return {"success": False, "error": "Wallet not initialized or key migration required."}

    def _net() -> float:
        return sum(
            float(p.get("signed_amount") or 0.0) for p in client.get_all_positions() or []
            if int(p.get("product_id") or 0) == int(product_id)
        )

    # The cancel comes first: an order that fills during the close would change it.
    orders = cancel_resting_orders_for_user(telegram_id, network, only_pid=int(product_id))
    try:
        start = net = _net()
        foreign = live_session.foreign_part(net, ledger, own_fills)
        if not foreign:
            return None                       # closed by its owner meanwhile
        for _round in range(_OWN_CLOSE_ROUNDS):
            own = net - foreign
            # Netted against the foreign side, there is nothing left to reduce.
            if live_session._same_base(net, foreign) or own * net <= 0:
                break
            res = close_position(
                telegram_id, product, size=abs(own), network=network, source="strategy",
                strategy_session_id=session_id, cancel_open_orders=False,
            )
            if not res.get("success"):
                return res
            net, before = _net(), net
            if live_session._same_base(net, before):
                break
        own = net - foreign
        if own * net > 0 and not live_session._same_base(net, foreign):
            return {"success": False, "error": f"part of the strategy's {product} position is still open"}
    except Exception as exc:  # noqa: BLE001 - an unreadable position is not a closed one
        return {"success": False, "error": f"Venue positions unavailable - please retry in a moment ({exc})"}
    return {
        "success": bool(orders.get("success")), "error": orders.get("error"),
        "cancelled_orders": int(orders.get("cancelled_orders") or 0),
        "closed_base": abs(start - net), "left_open": net,
    }


def cleanup_strategy_positions(telegram_id: int, network: str, state: dict[str, Any]) -> dict[str, Any]:
    """Close or clean up positions according to the active strategy shape."""
    strategy = normalize_strategy_id(str(state.get("strategy") or ""))
    slippage_pct = float(state.get("slippage_pct") or 1.0)
    session_id = state.get("strategy_session_id")

    if strategy == "dn":
        return close_delta_neutral_legs(
            telegram_id,
            str(state.get("product") or ""),
            network=network,
            slippage_pct=slippage_pct,
            strategy_session_id=session_id,
        )

    if strategy == "vol":
        prod = normalize_volume_spot_symbol(str(state.get("product") or ""))
        spot_pid = get_spot_product_id(prod, network=network)
        if spot_pid is None:
            return {"success": True, "skipped": True}
        sym = str((get_spot_metadata(prod, network=network) or {}).get("symbol") or prod).upper()
        return stop_volume_spot_cleanup(
            telegram_id,
            int(spot_pid),
            sym,
            network=network,
            slippage_pct=slippage_pct,
            strategy_session_id=session_id,
            max_base_size=_volume_spot_managed_size(state),
        )

    # Grid / D-Grid / R-Grid / Mid are single-product strategies — scope the
    # flatten to the product they traded instead of sweeping every perp market
    # (the sweep is what made a stop take minutes under venue rate-limiting).
    unresolved = unresolved_close_product(network, state)
    if unresolved is not None:
        return unresolved
    own_only = close_own_part_only(telegram_id, network, state)
    if own_only is not None:
        return own_only
    return close_all_positions(
        telegram_id, network=network, only_product=str(state.get("product") or "").strip(),
        # Attribute the flatten's close fills to THIS session so its volume counts
        # the close turnover (opens + closes), not just the opens.
        strategy_session_id=session_id,
    )
