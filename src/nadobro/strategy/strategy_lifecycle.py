"""Strategy lifecycle helpers shared by runtime stop paths."""

from __future__ import annotations

from typing import Any

from src.nadobro.config import (
    get_product_id,
    get_spot_metadata,
    get_spot_product_id,
    normalize_volume_spot_symbol,
)
from src.nadobro.strategy.strategy_registry import normalize_strategy_id
from src.nadobro.trading.trade_service import close_all_positions, close_delta_neutral_legs, stop_volume_spot_cleanup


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
    return close_all_positions(
        telegram_id, network=network, only_product=str(state.get("product") or "").strip(),
        # Attribute the flatten's close fills to THIS session so its volume counts
        # the close turnover (opens + closes), not just the opens.
        strategy_session_id=session_id,
    )
