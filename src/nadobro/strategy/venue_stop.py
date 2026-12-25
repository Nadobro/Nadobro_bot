"""Venue-side protective stop lifecycle — an exchange-enforced backstop to the
software session SL rail.

The software rail (``bot_runtime._evaluate_session_pnl_rail``) polls live PnL and
flattens when the %-of-margin SL is breached. A **venue-side reduce-only trigger order** adds a second line of
defence that fires even if the bot is disconnected or lagging — placed at the
mark price equivalent of the user's SL (``quant/stop_geometry``), refreshed as
the position/entry/size change, and cancelled when the run goes flat OR ends.

Design decisions that make it safe + consistent:
  * **Same result as the rail.** The stop price is where the RUN's result (realized +
    unrealized PnL - fees - funding) reaches ``sl_pct`` of the run's own margin. So
    when the venue stop fires, the rail also sees a ``-sl_pct`` loss on its next look
    and stands the session down — no surprise re-entry (``VENUE-STOP-REENTRY``).
  * **reduce_only always** — the venue guarantees the order can only shrink the
    position, never grow or flip it, so even a wrong price/side is bounded.
  * **Churn-bounded.** A steady position writes nothing (idempotent), and small
    refreshes are deferred by a min-reprice interval — EXCEPT a side flip or a
    position *increase*, which always re-cover immediately (never under-cover a
    growing position).
  * **Orphan-swept.** Cancelled on every session-end path via the tracked digest,
    plus a reconcile-by-product sweep on start for stops a prior run left behind
    (``VENUE-STOP-ORPHAN``).
  * feature-gated OFF (``NADO_VENUE_STOP_ENABLED``) until validated on testnet;
    every call is wrapped so it can never raise into the rail.

This module owns only the *decision* logic; the SDK placement + reduce-only
encoding live in ``NadoClient.place_reduce_only_stop`` /
``get_trigger_orders`` / ``cancel_trigger_orders``.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Optional

from src.nadobro.quant.sltp_overshoot import close_cost_pct, sl_trigger_pct
from src.nadobro.quant.stop_geometry import stop_loss_price
from src.nadobro.utils.env import env_bool, env_float

logger = logging.getLogger(__name__)

_STATE_KEY = "_venue_stop"          # per-session tracking of the placed stop


def venue_stop_enabled() -> bool:
    """Master kill-switch. Default OFF — the venue stop is only armed once the
    integration has been validated against the live trigger service on testnet."""
    return env_bool("NADO_VENUE_STOP_ENABLED", False)


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rel_close(a: Any, b: float, tol: float) -> bool:
    """True when ``a`` is within a relative ``tol`` of ``b`` (both positive)."""
    fa = _f(a)
    if fa <= 0 or b <= 0:
        return False
    return abs(fa - b) / b <= tol


def _stop_price(snap: dict, sl_pct: float) -> Optional[float]:
    """The price at which the RUN's result reaches its stop loss, or None when there is
    none to place.

    The run's stop covers realized + unrealized PnL - fees - funding, so what the open
    position may still lose is the stop plus everything the run has already banked or
    paid. Priced on the bare percentage, it closed a run that was up $18
    (GM-8, 2026-12-24)."""
    margin, size, entry = _f(snap.get("margin")), abs(_f(snap.get("position_size"))), _f(snap.get("entry_price"))
    if margin <= 0 or size <= 0 or entry <= 0:
        return None
    settled = _f(snap.get("session_pnl_net")) - _f(snap.get("unrealized_pnl"))
    left_pct = (sl_trigger_pct(sl_pct, close_cost_pct(snap.get("position_value"), margin))
                + settled / margin * 100.0)
    # Nothing left to lose: the run's own check is about to end it.
    return stop_loss_price(str(snap.get("position_side") or "") == "long", entry, size * entry / margin, left_pct)


def _extract_digest(place_result: dict) -> Optional[str]:
    """Best-effort pull of the trigger order's digest from a place response so a
    later replace/cancel can target exactly our stop. Trigger-service payload
    shapes vary; try the common locations. ``None`` when not found (the caller
    then reconciles by product, or leaves the prior stop in place)."""
    resp = place_result.get("response")
    for container in (place_result, resp if isinstance(resp, dict) else {}):
        if not isinstance(container, dict):
            continue
        for key in ("digest", "order_digest"):
            v = container.get(key)
            if v:
                return str(v)
        data = container.get("data")
        if isinstance(data, dict):
            for key in ("digest", "order_digest"):
                v = data.get(key)
                if v:
                    return str(v)
    # The order's own digest, computed before it was sent.
    return str(place_result.get("local_digest") or "") or None


def _load_rail_stops(network: str, digests: list[str]) -> set[str]:
    """Which of ``digests`` (lower case) the rail placed: tagged reduce-only for a
    strategy session by :func:`tag_stop`. An engine trigger carries another kind of
    tag and a user's own TP/SL none. RAISES when unreadable."""
    from src.nadobro.db import query_all

    rows = query_all(
        """
        SELECT lower(order_digest) AS digest
          FROM order_intents
         WHERE lower(order_digest) = ANY(%s)
           AND intent_id LIKE %s
           AND value->>'source' = 'strategy'
           AND value->>'reduce_only' = 'true'
        """,
        (digests, f"close:{network}:%"),
    )
    return {str(r["digest"]) for r in rows or []}


async def tag_stop(network: str, stop: dict, session_id: Any) -> None:
    """Tag a tracked stop's digests as this session's. The venue does not say that a
    trigger is reduce-only, or whose it is, so the tag is what lets a later run find a
    stop left behind. It also books the stop's fill to the session. Best-effort."""
    from src.nadobro.core.async_utils import run_blocking_db
    from src.nadobro.trading.order_intents import link_digest_intent

    for digest in (stop or {}).get("digests") or []:
        try:
            await run_blocking_db(
                link_digest_intent, str(digest), network, source="strategy",
                strategy_session_id=int(session_id) if session_id else None,
                product_id=int(stop.get("product_id") or 0) or None, reduce_only=True,
            )
        except Exception:  # noqa: BLE001 - the stop itself is armed and tracked
            logger.warning("venue stop: tag failed digest=%s network=%s", digest, network, exc_info=True)


async def _list_triggers(client, product_id: int) -> Optional[list]:
    """The product's pending triggers, or ``None`` when they could not be read."""
    try:
        return await client.get_trigger_orders(product_ids=[int(product_id)])
    except Exception:  # noqa: BLE001 - unreadable is unknown, never empty
        logger.debug("venue stop: trigger list failed pid=%s", product_id, exc_info=True)
        return None


async def _cancel_digests(client, product_id: int, digests: Iterable[str]) -> bool:
    """Cancel our stops. True only when they are confirmed gone: the cancel was
    accepted, or a readable list no longer holds them (a stop that already fired
    cannot be cancelled). A denied cancel leaves them armed."""
    ds = [str(d) for d in (digests or []) if str(d).strip()]
    if product_id <= 0 or not ds:
        return True
    try:
        res = await client.cancel_trigger_orders(product_id=int(product_id), digests=ds)
        if isinstance(res, dict) and res.get("success"):
            return True
    except Exception:  # noqa: BLE001 - confirmed (or not) by the list below
        logger.debug("venue stop cancel failed pid=%s", product_id, exc_info=True)
    rows = await _list_triggers(client, product_id)
    if rows is None:
        return False
    pending = str(rows).lower()
    return not any(d.strip().lower() in pending for d in ds)


async def reconcile_venue_stops(
    client, product_id: int, *, keep_digests: Iterable[str] = ()
) -> Optional[int]:
    """Orphan sweep: cancel the rail's resting stops for ``product_id`` (except
    ``keep_digests``). Call on session start to clear stops a prior run left behind
    (the in-``state`` tracker is wiped on start). A trigger's row does not show that it
    is reduce-only, or whose it is: only the tag written at placement says so
    (:func:`tag_stop`), and one without it is left alone.
    Returns the count cancelled, or ``None`` when that is not confirmed (the list
    or the registry could not be read, or the cancel was denied). No-op when
    disabled."""
    if not venue_stop_enabled() or int(product_id or 0) <= 0:
        return 0
    rows = await _list_triggers(client, int(product_id))
    if rows is None:
        return None
    from src.nadobro.engine.adapter.nado import _pending_trigger_digest

    keep = {str(d).lower() for d in (keep_digests or [])}
    pending = [d.lower() for d in map(_pending_trigger_digest, rows) if d]
    candidates = [d for d in pending if d not in keep]
    net = str(getattr(client, "network", "") or "")
    if not candidates or not net:
        return 0
    try:
        from src.nadobro.core.async_utils import run_blocking_db

        ours = await run_blocking_db(_load_rail_stops, net, candidates)
    except Exception:  # noqa: BLE001 - registry unreadable: sweep nothing we cannot vouch for
        logger.debug("venue stop reconcile: intent lookup failed pid=%s", product_id, exc_info=True)
        return None
    orphans = [d for d in candidates if d in ours]
    if not await _cancel_digests(client, int(product_id), orphans):
        return None
    return len(orphans)


async def cancel_session_venue_stop(
    client, state: dict, *, product_id: Optional[int] = None, reconcile: bool = True
) -> bool:
    """Cancel this session's tracked venue stop — call on EVERY session-end path
    (SL/TP fired, duration cap, manual stop, stale-session) so no reduce-only
    trigger lingers and clips the user's next position. Cancels the tracked digest
    and, when ``reconcile``, also sweeps any of our reduce-only stops still resting
    on the product (covers a lost/mis-extracted digest).

    Returns ``True`` when the stop is confirmed gone (or there was none) and forgets
    it. ``False``: the venue did not confirm; the tracker is KEPT so the caller can
    retry by digest."""
    tracked = state.get(_STATE_KEY) or {}
    if not venue_stop_enabled() and not tracked:
        return True
    pid = int(tracked.get("product_id") or (product_id or 0))
    if not await _cancel_digests(client, pid, tracked.get("digests") or []):
        return False
    if reconcile and pid > 0:
        # Sweep anything we couldn't target by digest. Only a stop whose digest was
        # never learned depends on it; otherwise it is a best-effort extra.
        swept = await reconcile_venue_stops(client, pid, keep_digests=())
        if swept is None and tracked and not tracked.get("digests"):
            return False
    state.pop(_STATE_KEY, None)
    return True


async def sync_session_venue_stop(
    client, snap: dict, sl_pct: float, state: dict, *, now: Optional[float] = None
) -> bool:
    """Place / refresh / cancel the venue-side reduce-only stop to match the live
    position. Called from the session rail's no-stop path (per cycle + fast poll).
    Best-effort — never raises; the software rail is the primary stop.

    Idempotent (no venue write) when the tracked stop already sits at ~the same
    price+size+side. A refresh is deferred by ``NADO_VENUE_STOP_MIN_REPRICE_SECONDS``
    to bound churn on high-fill sessions — EXCEPT a side flip or a position
    *increase*, which always re-cover immediately so the stop never under-covers.

    Returns ``True`` when it changed the tracked state (placed / replaced /
    cancelled), so the caller persists ``state``.
    """
    if not venue_stop_enabled():
        return False
    # An unread position is unknown, not flat: leave whatever is armed armed
    # (unknownoutcomesiblings-13).
    if snap.get("position_unknown") or snap.get("position_known") is False:
        return False
    changed = False
    try:
        _now = time.time() if now is None else float(now)
        pid = int(snap.get("product_id") or 0)
        has_pos = bool(snap.get("has_position")) and abs(_f(snap.get("position_size"))) > 1e-12
        tracked = state.get(_STATE_KEY) or {}

        # Flat / disarmed / no product -> cancel any tracked stop and forget it.
        if pid <= 0 or sl_pct <= 0 or not has_pos:
            if tracked and await _cancel_digests(
                client, int(tracked.get("product_id") or pid), tracked.get("digests") or []
            ):
                state.pop(_STATE_KEY, None)
                return True
            return False  # nothing armed, or not confirmed cancelled: next poll retries

        # One-time per-session orphan sweep: clear reduce-only stops a PRIOR run
        # left resting on this product (the in-state tracker is wiped on start, so
        # a stop left by a manual stop / duration cap / crash can't be cancelled by
        # digest later). Runs once, the first time we manage a stop this session.
        if not state.get("_venue_stop_reconciled"):
            swept = await reconcile_venue_stops(
                client, pid, keep_digests=[str(d) for d in (tracked.get("digests") or [])]
            )
            if swept is not None:       # an unread list proves nothing: sweep again
                state["_venue_stop_reconciled"] = True
                changed = True

        is_long = str(snap.get("position_side") or "") == "long"
        stop_price = _stop_price(snap, float(sl_pct))
        if stop_price is None:
            return changed
        size = abs(_f(snap.get("position_size")))

        # At a high leverage the whole stop is a small price move: never leave a stop
        # more than a twentieth of that move away from where it belongs.
        entry = _f(snap.get("entry_price"))
        price_tol = min(env_float("NADO_VENUE_STOP_PRICE_TOL", 0.001), 0.05 * abs(entry - stop_price) / entry)
        size_tol = env_float("NADO_VENUE_STOP_SIZE_TOL", 0.01)
        same = (
            tracked
            and bool(tracked.get("is_long")) == is_long
            and _rel_close(tracked.get("stop_price"), stop_price, price_tol)
            and _rel_close(tracked.get("size"), size, size_tol)
        )
        if same:
            return changed  # idempotent — nothing to do

        # A refresh is warranted. Bound churn: defer non-urgent refreshes within
        # the min-reprice interval. Urgent = side flip or a position INCREASE
        # (must re-cover the grown size); those always reprice now.
        side_flipped = bool(tracked) and bool(tracked.get("is_long")) != is_long
        size_increased = bool(tracked) and size > _f(tracked.get("size")) * (1.0 + size_tol)
        urgent = side_flipped or size_increased or not tracked
        min_reprice = env_float("NADO_VENUE_STOP_MIN_REPRICE_SECONDS", 20.0)
        if (not urgent) and (_now - _f(tracked.get("placed_ts")) < min_reprice):
            return changed  # defer: over-coverage is safe (reduce_only clamps to live size)

        # Replace: cancel the prior tracked stop, then place a fresh one.
        # A denied cancel leaves the old one armed: keep tracking it and retry on the
        # next poll, instead of arming a second stop nobody would cancel.
        if tracked and not await _cancel_digests(
            client, int(tracked.get("product_id") or pid), tracked.get("digests") or []
        ):
            return changed

        res = await client.place_reduce_only_stop(
            product_id=pid,
            close_size=size,
            stop_price=float(stop_price),
            position_is_long=is_long,
            slippage_pct=env_float("NADO_VENUE_STOP_SLIPPAGE_PCT", 0.5),
        )
        if res.get("success"):
            digest = _extract_digest(res)
            state[_STATE_KEY] = {
                "product_id": pid,
                "is_long": is_long,
                "stop_price": float(stop_price),
                "size": size,
                "placed_ts": _now,
                "digests": [digest] if digest else [],
            }
            await tag_stop(str(getattr(client, "network", "") or ""), state[_STATE_KEY],
                           state.get("strategy_session_id"))
            return True
        if res.get("outcome_unknown") and res.get("digest"):
            # The reply was lost, so this stop may be live. Keep its digest so the
            # next poll (or a stop) cancels it; size 0 makes that poll arm afresh.
            state[_STATE_KEY] = {
                "product_id": pid, "is_long": is_long, "stop_price": float(stop_price),
                "size": 0.0, "placed_ts": _now, "digests": [str(res["digest"])],
            }
            await tag_stop(str(getattr(client, "network", "") or ""), state[_STATE_KEY],
                           state.get("strategy_session_id"))
            return True
        # Placement failed — drop the tracker so the next poll retries rather than
        # assuming a stop is resting on the venue.
        if tracked:
            state.pop(_STATE_KEY, None)
            return True
        return changed
    except Exception:  # noqa: BLE001 - venue stop is a backstop; never break the rail
        logger.debug("venue stop sync skipped", exc_info=True)
        return changed
