"""Strategy lifecycle helpers shared by runtime stop paths."""

from __future__ import annotations

import logging
import time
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
_FILL_CONFIRM_SECONDS = 8.0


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
    """Close only the run's own position when more than that is netted into the same
    product: something the user opened by hand (here or on the Nado site), by copy or on
    the Desk (sameproductcontention-1). ``None`` when all of it is the run's: the caller
    then closes the product as a whole. Never more than the run's recorded fills are
    closed; the newest are read first when they do not explain the position.

    The product's resting orders are cancelled first, as on every stop. The result
    carries ``left_open`` (signed size) so the user is told what was not closed, and
    ``left_unsure`` when it is not known whose that is."""
    from src.nadobro.models.database import get_strategy_session_by_id
    from src.nadobro.trading import live_session
    from src.nadobro.trading.trade_service import get_user_nado_client
    from src.nadobro.venue.nado_sync import record_new_fills

    product = str(state.get("product") or "").strip()
    session_id = int(state.get("strategy_session_id") or 0)
    product_id = get_product_id(product, network=network)
    if not session_id or product_id is None:
        return None

    def _ledger() -> tuple[float, float, float] | None:
        ledger = live_session.run_ledger(telegram_id, network, session)
        # What stood on the market before the run started is not the run's either.
        return ledger and (ledger[0] + live_session._session_baseline(session)[0], *ledger[1:])

    try:
        session = get_strategy_session_by_id(session_id) or {}
        ledger = _ledger()
        if ledger is None:
            return None
    except Exception:  # noqa: BLE001 - whose position it is cannot be told: nothing is closed, and it can be retried
        logger.warning("close: ownership of %s unreadable user=%s session=%s", product, telegram_id, session_id,
                       exc_info=True)
        cancel_resting_orders_for_user(telegram_id, network, only_pid=int(product_id))
        return {"success": False, "error": f"could not read what the strategy holds on {product}, so nothing was "
                                           "closed - please retry in a moment"}
    client = get_user_nado_client(telegram_id, network=network)
    if client is None:
        return {"success": False, "error": "Wallet not initialized or key migration required."}

    def _net() -> float:
        return sum(
            float(p.get("signed_amount") or 0.0) for p in client.get_all_positions() or []
            if int(p.get("product_id") or 0) == int(product_id)
        )

    def _unexplained(net: float) -> bool:
        return live_session._beyond(net - live_session.foreign_part(net, ledger), ledger[2])

    try:
        if not ledger[0] and not _unexplained(_net()):
            return None
    except Exception:  # noqa: BLE001 - read again below, once the orders are cancelled
        logger.warning("close: position of %s unreadable user=%s", product, telegram_id, exc_info=True)
    # The cancel comes first: an order that fills during the close would change it.
    orders = cancel_resting_orders_for_user(telegram_id, network, only_pid=int(product_id))
    from src.nadobro.strategy.engine_runtime import RUNTIME

    if RUNTIME.close_unsettled(telegram_id, network, normalize_strategy_id(str(state.get("strategy") or ""))):
        # ownership-P1: a ledger that lacks the run's own close would sell the same size a
        # second time, out of somebody else's position. Ask the venue by order first.
        try:
            confirmed = _record_unseen_fills(
                telegram_id, network, session_id, may_rest=True, off_book=bool(orders.get("success")))
            ledger = _ledger()
        except Exception:  # noqa: BLE001 - unknown: nothing more is closed, and the user is told
            logger.warning("close: last fills unreadable session=%s", session_id, exc_info=True)
            confirmed = False
        if not confirmed:
            return {
                "success": False,
                "error": f"could not confirm what the strategy's last {product} orders filled, and you hold "
                         "another position there, so nothing more was closed - check Portfolio",
            }
    try:
        start = net = _net()
        deadline = time.monotonic() + _FILL_CONFIRM_SECONDS
        while _unexplained(net):
            # A fill of the run's that is not recorded yet, or something the user just
            # opened? The archive says, a moment after the fill.
            record_new_fills(client, telegram_id, network, int(product_id))
            ledger = _ledger()
            start = net = _net()
            if time.monotonic() >= deadline:
                break
            time.sleep(2.0)
        unsure = _unexplained(net)
        foreign = net - live_session.proven_part(net, ledger)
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
        "closed_base": abs(start - net), "left_open": net, "left_unsure": unsure,
    }


def _record_unseen_fills(
    telegram_id: int, network: str, session_id: int, *, may_rest: bool, off_book: bool = False,
) -> bool:
    """Bring this run's recorded fills up to date, so that a close sized from them is
    neither too small (a leg that filled while Stop was running) nor a second one (a
    close whose fill is not recorded yet). Returns whether every order is accounted
    for. RAISES when the database cannot be read.

    An order the engine tagged but recorded no fill of must have filled for Delta Neutral,
    whose every order takes. A Volume order (``may_rest``) may have rested unfilled, or
    filled further than recorded: there the archive listing no more is an answer too, once
    it had time to list a fill and the order is ``off_book``."""
    from src.nadobro.db import execute, query_all
    from src.nadobro.models.database import insert_trade
    from src.nadobro.trading.trade_service import get_product_name
    from src.nadobro.venue.nado_archive import ArchiveReadUnavailable, query_orders_by_digests

    net = "testnet" if str(network).lower() == "testnet" else "mainnet"
    table = f"trades_{net}"
    # An older order has long been recorded by the venue sync.
    unseen = {r["order_digest"] for r in query_all(
        f"""
        SELECT order_digest FROM {table}
         WHERE strategy_session_id = %s AND order_digest IS NOT NULL AND status IN ('filled', 'pending')
           AND created_at > now() - interval '10 minutes'
         GROUP BY order_digest HAVING COALESCE(MAX(fill_size), 0) = 0
        """, (int(session_id),),
    ) or []}
    tagged = {r["order_digest"]: float(r["recorded"]) for r in query_all(
        f"""
        SELECT oi.order_digest, COALESCE(SUM(t.fill_size), 0) AS recorded
          FROM (SELECT DISTINCT order_digest FROM order_intents
                 WHERE status = 'filled' AND updated_at > now() - interval '10 minutes'
                   AND order_digest IS NOT NULL AND value->>'strategy_session_id' = %s) oi
          LEFT JOIN {table} t ON t.order_digest = oi.order_digest
         GROUP BY oi.order_digest
        """, (str(session_id),),
    ) or []}
    resting: dict[str, float] = {}                      # digest -> size on record
    if may_rest:
        resting = {digest: size for digest, size in tagged.items() if digest not in unseen}
    else:
        unseen |= {digest for digest, size in tagged.items() if size <= 0}
    deadline = time.monotonic() + _FILL_CONFIRM_SECONDS
    answered = True
    while unseen or resting:
        try:
            orders, answered = query_orders_by_digests(net, sorted({*unseen, *resting}), strict=True) or {}, True
        except ArchiveReadUnavailable:
            orders, answered = {}, False
        for digest, order in orders.items():
            size, price, pid = order.get("fill_size") or 0, order.get("fill_price"), order.get("product_id")
            amount = order.get("original_amount") or 0
            recorded = resting.get(digest, 0.0)
            if (digest not in unseen and digest not in resting) or size <= 0 or pid is None or not amount:
                continue
            new = size - recorded
            if new > size * 1e-6:
                fill = {"fill_size": new, "fill_price": price, "fill_fee": (order.get("fee") or 0) * new / size}
                execute(
                    f"UPDATE {table} SET fill_size = %s, fill_price = %s, fill_fee = %s "
                    "WHERE order_digest = %s AND strategy_session_id = %s AND COALESCE(fill_size, 0) = 0",
                    (*fill.values(), digest, int(session_id)),
                )
                if recorded or not query_all(f"SELECT 1 FROM {table} WHERE order_digest = %s LIMIT 1", (digest,)):
                    insert_trade({
                        "user_id": int(telegram_id), "product_id": int(pid),
                        "product_name": get_product_name(int(pid), network=net), "order_type": "match",
                        "side": "long" if amount > 0 else "short", "size": new, "price": price, "status": "filled",
                        "order_digest": digest, "strategy_session_id": int(session_id), "source": "strategy",
                        "via_nadobro": True, **fill,
                    }, network=net)
            unseen.discard(digest)
            if digest in resting:
                resting[digest] = max(recorded, size)
                if resting[digest] >= abs(amount) * (1 - 1e-6):
                    del resting[digest]                  # full: nothing more can come
        if not (unseen or resting) or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    return not unseen and (not resting or (answered and off_book))


def cleanup_after_late_cycle(telegram_id: int, network: str, state: dict[str, Any]) -> dict[str, Any]:
    """Close what a Delta Neutral or Volume run bought after its stop had already
    cleaned up. Sized from the recorded fills only: ``state`` is the copy a cycle loaded
    before that stop, and what it says is held may have been sold since."""
    return cleanup_strategy_positions(telegram_id, network, {**state, "vol_size_from_fills": True})


def _volume_size_still_held(
    telegram_id: int, network: str, state: dict[str, Any], spot_pid: int,
) -> float | None:
    """What a Volume stop sells: what the run's recorded fills say it still holds.
    ``state`` was loaded before the engine stopped, so the last fill is missing from it:
    after a buy the coins stayed unsold while the stop said that all was sold, and after a
    sell the same size again would take the user's own coins. ``state`` counts only for a run
    without any recorded fill. ``None`` = a recent order's fill could not be confirmed."""
    fills_only = bool(state.get("vol_size_from_fills"))
    size = _volume_spot_managed_size(state)
    session_id = int(state.get("strategy_session_id") or 0)
    if not session_id:
        return None if fills_only else size
    from src.nadobro.models.database import get_session_net_base_by_product

    try:
        # Off the book first: a sell that still rests could fill after ours.
        cleared = cancel_resting_orders_for_user(
            telegram_id, network, only_pid=spot_pid, only_session_id=session_id)
        if not _record_unseen_fills(
                telegram_id, network, session_id, may_rest=True, off_book=bool(cleared.get("success"))):
            return None
        held = get_session_net_base_by_product(session_id, network)
    except Exception:  # noqa: BLE001 - unknown: the caller sells nothing and says so
        logger.warning("volume stop: fills unreadable session=%s", session_id, exc_info=True)
        return None
    if spot_pid not in held:
        return 0.0 if fills_only else size       # nothing recorded for the run at all
    return max(0.0, float(held[spot_pid]))


def volume_run_so_far(
    telegram_id: int, network: str, state: dict[str, Any], spot_pid: int,
) -> dict[str, float] | None:
    """What a rebuilt Volume controller goes on from: the run's result, its volume, and
    the coins it still holds with their cost, all from its own recorded fills (never from
    the wallet, which also holds the user's own coins). The orders of the controller that
    is gone are taken off the book first. ``None`` = not known for certain now, ``{}`` = a
    run that starts now."""
    from src.nadobro.db import query_all
    from src.nadobro.models.database import get_session_live_metrics

    session_id = int(state["strategy_session_id"])
    try:
        if not int(state.get("runs") or 0):
            run = get_session_live_metrics(session_id, network, user_id=telegram_id)
            if not run:
                return None                   # unreadable is not "no fills"
            # An order that was sent is tagged before any fill of it is recorded.
            if not run["fills"] and not query_all(
                    "SELECT 1 FROM order_intents WHERE updated_at > now() - interval '10 minutes' "
                    "AND value->>'strategy_session_id' = %s LIMIT 1", (str(session_id),)):
                return {}
        cleared = cancel_resting_orders_for_user(
            telegram_id, network, only_pid=spot_pid, only_session_id=session_id)
        if not cleared.get("success") or not _record_unseen_fills(
                telegram_id, network, session_id, may_rest=True, off_book=True):
            return None
        run = get_session_live_metrics(session_id, network, user_id=telegram_id)
    except Exception:  # noqa: BLE001 - unknown: the caller places nothing and asks again
        logger.warning("volume rebuild: fills unreadable session=%s", session_id, exc_info=True)
        return None
    if not run or run["unreadable"] or (not run["fills"] and _volume_spot_managed_size(state) > 0):
        return None
    return {
        "restore_session_realized_pnl_usd": run["realized_pnl"] - run["fees"],
        "restore_session_volume_usd": run["volume"],
        "restore_open_base": max(0.0, run["net_base"]),
        "restore_open_cost": run["open_cost"],
    }


def cleanup_strategy_positions(telegram_id: int, network: str, state: dict[str, Any]) -> dict[str, Any]:
    """Close or clean up positions according to the active strategy shape."""
    strategy = normalize_strategy_id(str(state.get("strategy") or ""))
    slippage_pct = float(state.get("slippage_pct") or 1.0)
    session_id = state.get("strategy_session_id")

    if strategy == "dn":
        # The legs are closed from the recorded fills, so a leg placed moments ago has
        # to be among them.
        complete = not session_id or _record_unseen_fills(telegram_id, network, int(session_id), may_rest=False)
        res = close_delta_neutral_legs(
            telegram_id,
            str(state.get("product") or ""),
            network=network,
            slippage_pct=slippage_pct,
            strategy_session_id=session_id,
        )
        if res.get("success") and not complete:
            return {**res, "success": False, "error": "could not confirm whether the run's last order filled"}
        return res

    if strategy == "vol":
        prod = normalize_volume_spot_symbol(str(state.get("product") or ""))
        spot_pid = get_spot_product_id(prod, network=network)
        if spot_pid is None:
            return {"success": True, "skipped": True}
        sym = str((get_spot_metadata(prod, network=network) or {}).get("symbol") or prod).upper()
        held = _volume_size_still_held(telegram_id, network, state, int(spot_pid))
        res = stop_volume_spot_cleanup(
            telegram_id,
            int(spot_pid),
            sym,
            network=network,
            slippage_pct=slippage_pct,
            strategy_session_id=session_id,
            max_base_size=held or 0.0,
        )
        if held is None:
            return {
                **res, "success": False,
                "error": f"could not confirm how much {sym} the run still holds, so nothing was sold - "
                         "check Portfolio and sell it there",
            }
        return res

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
