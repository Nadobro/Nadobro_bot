"""Desk runner — drives DeskController sessions from the scheduler.

Every tick (a few seconds): read which users have active desk plans (the DB
is the single source of truth), make sure each has a running engine session,
tick it, relay its events to Telegram, and tear down sessions whose users
have no active plans left.

REDEPLOY CONTRACT (user rule, 2026-07-05): trades and strategies are strictly
user-initiated — a redeploy must NEVER resume, re-fire, or re-arm anything on
its own. On the first tick after boot, every still-active desk plan is stood
down (guarded transition to ``cancelled``; fills kept) and its owner is told
exactly what was NOT resumed, what is open, and that a resting entry order is
being cancelled, so they can re-initiate deliberately. This
matches the engine strategies, which already skip auto-restore on startup
(``restore_running_bots(enabled=False)``). Operators can restore the legacy
resume-across-deploys behavior with ``NADO_DESK_RESUME_ON_RESTART=1``.

LEFTOVER ORDERS: a plan that ends (cancel, failure, redeploy) before the venue
confirmed that its order is gone keeps that order in its checkpoint. The sweep
here cancels it by digest until that is confirmed, and says what it had filled.
It only ever cancels.

Runs in the scheduler process only (like alerts), so multiprocess
strategy workers never race it. All DB and SDK calls go through
``run_blocking`` — nothing here may block the event loop.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Optional

from src.nadobro.trading import desk_store
from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.engine.adapter.nado import OrderRegistry, _OrderRef
from src.nadobro.engine.controllers.desk import DESK_EXIT, settle_order, unidentified_entry
from src.nadobro.utils.env import env_bool

logger = logging.getLogger(__name__)

_bot_app = None
_RUNNING: set[tuple[int, str]] = set()
# (main address, signer) each session trades with.
_SESSION_WALLET: Dict[tuple[int, str], tuple[str, str]] = {}
_NETWORKS = ("mainnet", "testnet")

# Boot stand-down: flips to True once the first post-boot tick has parked (or
# been told to keep) every plan left active by the previous process.
_boot_standdown_done = False

_STANDDOWN_NOTE = (
    "stood down on redeploy — strategies are strictly user-initiated and are "
    "never auto-resumed"
)

# spot market-hours cache: product -> (expires_ts, is_open)
_SPOT_OPEN_TTL_SECONDS = 60.0
_spot_open_cache: Dict[tuple[str, str], tuple[float, bool]] = {}


def set_bot_app(app) -> None:
    global _bot_app
    _bot_app = app


def desk_enabled() -> bool:
    return env_bool("NADO_DESK_ENABLE", True)


def desk_resume_on_restart() -> bool:
    """Legacy escape hatch: resume active plans across a redeploy. Default OFF
    — the redeploy contract is that nothing trades without the user starting it.

    Deliberately FAIL-CLOSED: the value must be a bare truthy token. Unlike
    env_bool, no inline-comment stripping — a value like "true # migration"
    has been inert (False) historically, and silently honoring it after an
    upgrade would auto-resume live trading with no user action. Guarded by
    tests/trading/test_desk_resume_fail_closed.py.
    """
    import os

    return os.environ.get("NADO_DESK_RESUME_ON_RESTART", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ---------------------------------------------------------------------------
# spot market hours (tokenized stocks)
# ---------------------------------------------------------------------------

def _spot_market_open_sync(product: str, network: str) -> bool:
    """True when the spot product is live AND inside market hours. Perp-less
    feed errors fail OPEN — a broken hours feed must not halt crypto spot."""
    key = (str(product or "").upper(), network)
    now = time.time()
    cached = _spot_open_cache.get(key)
    if cached and cached[0] > now:
        return cached[1]
    is_open = True
    try:
        from src.nadobro.venue import product_catalog as pc

        spots = (pc.get_spot_catalog(network=network) or {}).get("spots") or {}
        row = spots.get(key[0]) if isinstance(spots, dict) else None
        if isinstance(row, dict):
            status = str(row.get("trading_status") or "live").lower()
            if status and status not in ("live", "active", "trading", "open"):
                is_open = False
            hours = row.get("market_hours")
            if is_open and isinstance(hours, dict) and hours:
                is_open = bool(hours.get("is_open", True))
    except Exception:  # noqa: BLE001 - fail open by design
        logger.warning("desk: spot hours lookup failed for %s", product, exc_info=True)
        is_open = True
    _spot_open_cache[key] = (now + _SPOT_OPEN_TTL_SECONDS, is_open)
    return is_open


# ---------------------------------------------------------------------------
# controller wiring
# ---------------------------------------------------------------------------

class _KnownOrders(OrderRegistry):
    """Orders placed before this adapter existed, from the plans' checkpoints.
    Without it the adapter would search every product's book for the digest."""

    def __init__(self, products: Dict[str, Any]) -> None:
        self.products = products
        self._refs: Dict[str, _OrderRef] = {}

    def learn(self, state: Optional[dict]) -> None:
        for rec in (state or {}).get("open_orders") or []:
            digest, meta = rec.get("digest"), self.products.get(rec.get("trading_pair"))
            if digest and meta is not None and digest not in self._refs:
                self._refs[digest] = _OrderRef.from_record({**rec, "product_id": meta.product_id})

    def lookup(self, order_id: str) -> Optional[_OrderRef]:
        return self._refs.get(order_id)


def _desk_configs(
    telegram_id: int, network: str, wallet: str = "", known: Optional[_KnownOrders] = None,
) -> Dict[str, Any]:
    uid = int(telegram_id)

    async def plans_provider():
        records = await run_blocking(desk_store.list_active_plans, uid, network)
        if known is not None:
            for rec in records or []:
                known.learn(rec.get("state"))
        return records

    async def claim_trigger(plan_id: str) -> bool:
        from src.nadobro.users.admin_service import is_trading_paused

        # Admin pause: start no new entry. The plan keeps waiting and is tried
        # again on the next tick. Plans already running keep their exits.
        if await run_blocking(is_trading_paused):
            return False
        return bool(await run_blocking(desk_store.claim_trigger_fire, plan_id, network))

    async def finish(plan_id: str, status: str, error: Optional[str]) -> None:
        if status == "failed":
            await run_blocking(desk_store.fail_plan, plan_id, network, error or "failed")
        else:
            await run_blocking(desk_store.finish_plan, plan_id, network, status, error=error)

    async def checkpoint(plan_id: str, state: dict) -> None:
        await run_blocking(desk_store.update_state, plan_id, network, state)

    async def spot_open(product: str) -> bool:
        return await run_blocking(_spot_market_open_sync, product, network)

    async def others_base(pair: str) -> Decimal:
        from src.nadobro.trading.live_session import others_base as read

        assert known is not None
        return Decimal(str(await run_blocking_db(read, uid, network, known.products[pair].product_id)))

    return {
        "trading_pair": "DESK",
        "plans_provider": plans_provider,
        "claim_trigger": claim_trigger,
        "finish": finish,
        "checkpoint": checkpoint,
        "spot_open": spot_open,
        "wallet": wallet,
        "others_base": others_base if known is not None else None,
    }


async def _linked_wallet(telegram_id: int) -> Optional[tuple[str, str]]:
    """(main address, signer) the user has linked now, both empty when nothing
    is. ``None`` = could not be read, which is not "unlinked"."""
    from src.nadobro.users.user_service import get_user

    try:
        user = await run_blocking(get_user, int(telegram_id))
    except Exception:  # noqa: BLE001 - unknown
        logger.warning("desk: wallet read failed user=%s", telegram_id, exc_info=True)
        return None
    if user is None:
        return None
    return (str(getattr(user, "main_address", "") or "").lower(),
            str(getattr(user, "linked_signer_address", "") or "").lower())


async def _ensure_session(telegram_id: int, network: str) -> bool:
    from src.nadobro.trading.engine_persistence import DbInventoryRepository
    from src.nadobro.trading.order_intents import link_digest_intent
    from src.nadobro.strategy.engine_runtime import (
        RUNTIME,
        build_adapter,
        build_product_meta_from_catalog,
    )
    from src.nadobro.users.user_service import get_user_nado_client

    key = (int(telegram_id), network)
    existing = RUNTIME._controllers.get((key[0], network, "desk"))  # noqa: SLF001
    # A FAILED controller is not None but will never tick again — fall through
    # to RUNTIME.start (which tears it down first) instead of ticking a dead
    # session forever. Mirrors the grid-path needs_recovery guard.
    linked = await _linked_wallet(telegram_id)
    if key in _RUNNING and existing is not None and existing.is_active:
        used = _SESSION_WALLET.get(key)
        if linked is None or used is None or linked == used:
            return True
        if linked[0] != used[0]:
            await _stand_down_other_wallet(key, existing)
            return False
        # Same wallet, new signing key: the old key can no longer place an exit.
        # Swap it in place, a rebuilt session would fail a resting limit entry.
        fresh = await run_blocking(get_user_nado_client, int(telegram_id), network)
        if fresh is not None:
            existing.adapter._client = fresh  # noqa: SLF001
            _SESSION_WALLET[key] = linked
            logger.info("desk: signer replaced user=%s network=%s", telegram_id, network)
        return True
    client = await run_blocking(get_user_nado_client, int(telegram_id), network)
    if client is None:
        logger.warning("desk: no trading client for user=%s network=%s — plans stay queued",
                       telegram_id, network)
        return False
    meta = await run_blocking(build_product_meta_from_catalog, client)
    known = _KnownOrders(meta)

    def tag_order(digest: str) -> None:
        # Before any fill: the venue sync gives an untagged one to the running strategy.
        ref = adapter._orders.get(digest)  # noqa: SLF001
        link_digest_intent(digest, network, source="desk", reduce_only=DESK_EXIT.get(),
                           product_id=ref.product_id if ref else None)

    adapter: Any = build_adapter(client, meta, on_place=tag_order, registry=known)
    await RUNTIME.start(
        int(telegram_id), network, "desk",
        _desk_configs(telegram_id, network, linked[0] if linked else "", known),
        adapter, DbInventoryRepository(),
    )
    _RUNNING.add(key)
    if linked:
        _SESSION_WALLET[key] = linked
    else:
        _SESSION_WALLET.pop(key, None)
    logger.info("desk: session started user=%s network=%s", telegram_id, network)
    return True


async def _stop_session(telegram_id: int, network: str) -> None:
    """End a session whose user has no active plan left. The plans that just went
    are dropped by one more tick, so their orders are pulled and the user is told
    whether that is confirmed. A plan that could not be dropped yet (its state
    could not be written) keeps the session."""
    from src.nadobro.strategy.engine_runtime import RUNTIME

    key = (int(telegram_id), network)
    controller = RUNTIME._controllers.get((*key, "desk"))  # noqa: SLF001
    if controller is not None and controller.is_active:
        try:
            await RUNTIME.tick(*key, "desk")
        except Exception:  # noqa: BLE001 - the next pass tries again
            logger.warning("desk: closing tick failed user=%s network=%s",
                           telegram_id, network, exc_info=True)
            return
        await _relay_events(telegram_id, network, controller)
        if controller.is_active and controller.has_runs:
            return
    await _shut_session(key)


async def _shut_session(key: tuple[int, str]) -> None:
    from src.nadobro.strategy.engine_runtime import RUNTIME

    try:
        await RUNTIME.stop(*key, "desk")
    except Exception:  # noqa: BLE001
        logger.warning("desk: session stop failed user=%s network=%s", *key, exc_info=True)
    _RUNNING.discard(key)
    _SESSION_WALLET.pop(key, None)


async def _stand_down_other_wallet(key: tuple[int, str], controller) -> None:
    """The user linked another wallet (or none) under a running session. Its plans
    belong to the old one: stop them there, and never carry them over."""
    uid, network = key
    await _relay_events(uid, network, controller)
    for rec in await run_blocking(desk_store.list_active_plans, uid, network) or []:
        plan = rec["plan"]
        if await run_blocking(desk_store.finish_plan, plan.plan_id, network, "cancelled",
                              error="the linked wallet changed"):
            await _notify_event(uid, {"type": "plan_wallet_changed", "summary": plan.describe()})
    await _shut_session(key)             # pulls the orders with the old signer


async def _relay_events(telegram_id: int, network: str, controller) -> None:
    for evt in controller.consume_desk_events() if controller is not None else []:
        if evt.get("type") == "plan_cancelled" and evt.get("plan_id"):
            # Same status, other cause: a close of the position ended it.
            try:
                rec = await run_blocking(desk_store.get_plan, evt["plan_id"], network)
                if rec and rec.get("error") == desk_store.POSITION_CLOSED_NOTE:
                    evt = {**evt, "type": "position_closed"}
            except Exception:  # noqa: BLE001 - only the wording depends on it
                logger.debug("desk: end reason unreadable for %s", evt["plan_id"], exc_info=True)
        await _notify_event(telegram_id, evt)


# ---------------------------------------------------------------------------
# event -> user notification
# ---------------------------------------------------------------------------

_EVENT_TEXT = {
    "trigger_fired": "🎯 Desk: trigger hit — starting {summary}",
    "entry_progress": "⏳ Desk: {product} entry {pct}% filled",
    "entry_filled": "✅ Desk: {product} entry filled — {filled_base} at ~{vwap}. Exit watch armed.",
    "entry_suspended": "⏸ Desk: {product} market is closed — TWAP paused, fills kept. Resumes at open.",
    "entry_resumed": "▶️ Desk: {product} market reopened — TWAP resuming the remainder.",
    "entry_halted": "⏸ Desk: a loss limit was reached — {product} entry paused, fills kept. Exits keep working.",
    "entry_unhalted": "▶️ Desk: the loss limit no longer applies — {product} entry resuming the remainder.",
    "exit_triggered": "🎯 Desk: {reason} hit on {product} — closing now.",
    "exit_partial": "⚠️ Desk: partial close on {product} ({closed_base}) — retrying the remainder.",
    "exit_retry": (
        "⚠️ Desk: {reason} is hit on {product} but the close has not gone through yet "
        "({error}). Still trying. You can also close it yourself from Portfolio."
    ),
    "exit_netted": (
        "⚠️ Desk: {reason} is hit on {product}, but a strategy or copy of yours holds the opposite side there, "
        "so your account has no position left to reduce. The plan stays on and closes its part as soon as "
        "there is one. Cancel it from the Desk if you do not want that."
    ),
    "entry_cut": (
        "⚠️ Desk: {summary} stops buying or selling early: {error}. "
        "What it filled is kept and its exits stay on."
    ),
    "entry_unread": (
        "⚠️ Desk: Nado did not report what every order of {summary} filled. "
        "The plan goes on with the {filled_base} {product} it knows of, and any take profit or stop loss "
        "covers only that. Check Portfolio for the rest."
    ),
    "order_unsettled": (
        "⚠️ Desk: Nado has not confirmed yet that an order of {summary} is over. "
        "Still checking. The plan goes on once that is known."
    ),
    "position_closed": (
        "ℹ️ Desk plan ended: {summary}\n"
        "There is no {product} position left for it to close, so its take profit and stop loss are off."
    ),
    "cancel_unconfirmed": (
        "⚠️ Desk plan cancelled: {summary}\n"
        "Nado has not confirmed yet that its order is off the book, so it can still fill. "
        "Still cancelling it. You get a message when it is gone."
    ),
    "plan_wallet_changed": (
        "🛑 Desk: {summary} was stopped because the linked wallet changed. "
        "Any position it opened is on the previous wallet, with no take profit or stop loss."
    ),
    # A plan that ended with an order not confirmed gone (see _sweep_leftovers).
    "leftover_gone": "✅ Desk: the order left by {summary} is off the book.",
    "leftover_filled": (
        "⚠️ Desk: the order left by {summary} is off the book, but it had filled "
        "{filled_base} {product} first. That position is open, with no take profit or stop loss."
    ),
    "leftover_closed": "✅ Desk: the close left by {summary} is settled. It closed {filled_base} {product}.",
    "leftover_unknown": (
        "⚠️ Desk: it could not be confirmed what became of the order left by {summary}. "
        "Check your open orders and Portfolio."
    ),
    "leftover_other_wallet": (
        "⚠️ Desk: an order of {summary} may still rest on the wallet it was placed from. "
        "That wallet is not linked any more, so cancel the order there."
    ),
    "plan_completed": "✅ Desk plan complete: {summary}\nFilled {filled_base} at avg {vwap} (fees {fees}).",
    "plan_failed": "❌ Desk plan failed: {summary}\nReason: {error}",
    "plan_cancelled": "🛑 Desk plan cancelled — resting orders pulled, fills kept.",
    "plan_recovered": "♻️ Desk: plan resumed after a restart ({detail}).",
    "plan_ambiguous": (
        "⚠️ Desk: a restart interrupted an order on {product} and the outcome is unknown. "
        "The plan was stopped for safety — check Portfolio before re-running it."
    ),
    # Redeploy stand-down (strictly user-initiated trading): worded per prior
    # status so the user knows exactly what was NOT resumed.
    "plan_parked_waiting": (
        "🛑 Desk: a redeploy stopped the waiting trigger for {summary}. "
        "Nothing was re-armed — strategies only start when you start them. "
        "Re-run it from the Desk if you still want it."
    ),
    "plan_parked_running": (
        "⚠️ Desk: a redeploy stopped {summary} — it was NOT resumed and its "
        "exit watch is OFF (strategies only run when you start them). "
        "Check Portfolio for any open position and close or re-arm it yourself."
    ),
    # Added to plan_parked_running, as far as the checkpoint tells.
    "parked_position": "Open from this plan: {filled_base} {product} at ~{vwap}, with no take profit or stop loss.",
    "parked_closed": "It had already closed {closed_base} {product}.",
    "parked_no_fill": "It had filled nothing when it was last checked.",
    "parked_order": "Its resting order is being cancelled. You get a message when Nado confirms it.",
    "parked_fills": "What its last orders filled is still being read. You get a message when it is known.",
    "parked_slice": "One of its orders may still rest on the book. Check your open orders.",
    "parked_closing": "Its close had already been sent and may have gone through.",
}


async def _notify_event(telegram_id: int, evt: Dict[str, Any]) -> None:
    if _bot_app is None:
        return
    template = _EVENT_TEXT.get(str(evt.get("type")))
    if not template:
        return
    try:
        from src.nadobro.i18n import (
            get_active_language,
            get_user_language,
            language_context,
            localize_text,
        )

        defaults = {k: "" for k in ("summary", "product", "pct", "filled_base",
                                    "vwap", "fees", "error", "reason",
                                    "closed_base", "detail")}
        defaults.update({k: v for k, v in evt.items() if v is not None})
        with language_context(get_user_language(telegram_id)):
            parts = [template, *(_EVENT_TEXT[key] for key in evt.get("also") or ())]
            text = "\n".join(
                localize_text(part, get_active_language()).format(**defaults) for part in parts)
        await _bot_app.bot.send_message(chat_id=int(telegram_id), text=text)
    except Exception:  # noqa: BLE001 - notification failure must not stall the runner
        logger.warning("desk: notify failed user=%s type=%s",
                       telegram_id, evt.get("type"), exc_info=True)


# ---------------------------------------------------------------------------
# orders left behind by ended plans
# ---------------------------------------------------------------------------

_SWEEP_SECONDS = 30.0
_SWEEP_MAX_WAIT = 900.0
_FILL_READS = 5              # then stop waiting for the fills of an order that is gone
_sweep_due = 0.0


@dataclass
class _Leftover:
    """One plan being swept. The adapter is kept: it knows since when an order is
    off the book, which decides when its fills are final."""
    linked: tuple[str, str]
    client: Any
    adapter: Any
    known: _KnownOrders
    next_ts: float = 0.0
    wait: float = _SWEEP_SECONDS


_leftovers: Dict[str, _Leftover] = {}


async def _sweep_leftovers() -> None:
    global _sweep_due
    now = time.time()
    if now < _sweep_due:
        return
    _sweep_due = now + _SWEEP_SECONDS
    from src.nadobro.strategy.engine_runtime import RUNTIME

    for network in _NETWORKS:
        try:
            records = await run_blocking(desk_store.list_plans_with_open_orders, network)
        except Exception:  # noqa: BLE001 - DB blip: the next pass reads again
            logger.warning("desk: leftover scan failed for %s", network, exc_info=True)
            continue
        for rec in records:
            plan_id, uid = str(rec["plan_id"]), int(rec["user_id"])
            controller = RUNTIME._controllers.get((uid, network, "desk"))  # noqa: SLF001
            if controller is not None and controller.owns(plan_id):
                continue                 # its session is still settling it
            job = _leftovers.get(plan_id)
            if job is not None and now < job.next_ts:
                continue
            try:
                done = await _sweep_plan(rec, uid, network)
            except Exception:  # noqa: BLE001 - one plan must not stall the rest
                logger.warning("desk: leftover sweep failed for plan %s", plan_id, exc_info=True)
                done = False
            job = _leftovers.get(plan_id)
            if done:
                _leftovers.pop(plan_id, None)
            elif job is not None:
                job.next_ts = time.time() + job.wait
                job.wait = min(job.wait * 2, _SWEEP_MAX_WAIT)


async def _sweep_plan(rec: Dict[str, Any], uid: int, network: str) -> bool:
    """True once none of the plan's orders can still rest or fill, or once there
    is nothing more to find out. The user hears how each one ended."""
    plan, state, plan_id = rec["plan"], dict(rec["state"]), str(rec["plan_id"])
    orders = [dict(o) for o in state.get("open_orders") or []]
    linked = await _linked_wallet(uid)
    if linked is None:
        return False
    ends: list[Dict[str, Any]] = []
    left: list[Dict[str, Any]] = []
    placed_on = str(state.get("wallet") or "").lower()
    if placed_on and placed_on != linked[0]:
        ends.append({"type": "leftover_other_wallet"})
    else:
        job = await _leftover_job(plan_id, uid, network, linked)
        if job is None:
            return False
        job.known.learn(state)
        for order in orders:
            end = await _settle_leftover(order, job, state)
            if end is None:
                left.append(order)
            else:
                ends.append(end)
    if left != orders:
        # Written first: a message without it would be sent again.
        state["open_orders"] = left
        await run_blocking(desk_store.update_state, plan_id, network, state)
    for end in ends:
        await _notify_event(uid, {**end, "summary": plan.describe(), "product": plan.product})
    return not left


async def _leftover_job(
    plan_id: str, uid: int, network: str, linked: tuple[str, str],
) -> Optional[_Leftover]:
    from src.nadobro.strategy.engine_runtime import build_adapter, build_product_meta_from_catalog
    from src.nadobro.users.user_service import get_user_nado_client

    job = _leftovers.get(plan_id)
    if job is None or job.linked != linked:
        client = await run_blocking(get_user_nado_client, uid, network)
        if client is None:
            return None
        meta = await run_blocking(build_product_meta_from_catalog, client)
        if not meta:
            return None                  # the catalog could not be read
        known = _KnownOrders(meta)
        job = _Leftover(linked, client, build_adapter(client, meta, registry=known), known)
        _leftovers[plan_id] = job
    begin = getattr(job.adapter, "begin_cycle", None)
    if callable(begin):
        begin()                          # a denied read of the last pass is retried
    return job


async def _settle_leftover(
    order: Dict[str, Any], job: _Leftover, state: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """How the order ended, or ``None`` while that is not confirmed."""
    if not order.get("digest"):
        digest = await _find_entry(order, job)
        if digest is None:
            return None
        if not digest:
            return {"type": "leftover_unknown"}
        order["digest"] = digest
        job.known.learn({"open_orders": [order]})
    res = await settle_order(job.adapter, order)
    if res is None:
        return None
    if not res.fills_known:
        order["fill_reads"] = int(order.get("fill_reads") or 0) + 1
        return {"type": "leftover_unknown"} if order["fill_reads"] >= _FILL_READS else None
    if order.get("leg") == "exit":
        return {"type": "leftover_closed", "filled_base": str(res.base)}
    if res.base <= 0:
        return {"type": "leftover_gone"}
    for field, more in (("filled_base", res.base), ("filled_quote", res.quote)):
        state[field] = str(Decimal(str(state.get(field) or 0)) + more)
    return {"type": "leftover_filled", "filled_base": str(res.base)}


async def _find_entry(order: Dict[str, Any], job: _Leftover) -> Optional[str]:
    """Digest of an entry that was never written down. ``None`` = the book could
    not be read; ``""`` = not there, or not to be told from another order of the
    user's, which is then left alone."""
    pair = order["trading_pair"]
    meta = job.known.products[pair]
    rows = await run_blocking_sdk(job.client.get_open_orders, meta.product_id, True)
    if rows is None:
        return None
    side = "LONG" if order["side"] == "BUY" else "SHORT"
    price, amount = Decimal(str(order["price"])), Decimal(str(order["amount_base"]))
    hits = [
        str(row.get("digest") or "") for row in rows
        if str(row.get("side") or "").upper() == side
        and abs(Decimal(str(row.get("price") or 0)) - price) <= meta.tick_size
        and abs(abs(Decimal(str(row.get("amount") or 0))) - amount) <= meta.lot_size
    ]
    return hits[0] if len(hits) == 1 else ""


# ---------------------------------------------------------------------------
# redeploy stand-down
# ---------------------------------------------------------------------------

def _parked_details(plan: Any, state: Dict[str, Any]) -> Dict[str, Any]:
    """What a parked plan leaves open, from its last checkpoint."""
    also: list[str] = []
    out: Dict[str, Any] = {"also": also, "product": getattr(plan, "product", None)}
    if not state.get("entry_started"):
        return out
    base = Decimal(str(state.get("filled_base") or 0))
    if base > 0:
        also.append("parked_position")
        out["filled_base"] = str(base)
        out["vwap"] = f"{Decimal(str(state.get('filled_quote') or 0)) / base:.6g}"
    closed = Decimal(str(state.get("closed_base") or 0))
    if closed > 0:
        also.append("parked_closed")
        out["closed_base"] = str(closed)
    elif base <= 0:
        also.append("parked_no_fill")
    orders = state.get("open_orders") or []
    legs = {o.get("leg") for o in orders}
    # A market order rests nothing: only what it filled is still to be read.
    kinds = {o.get("order_type") == "MARKET" for o in orders if o.get("leg") == "entry"}
    if False in kinds:
        also.append("parked_order")
    if True in kinds:
        also.append("parked_fills")
    if not kinds and (getattr(plan, "algo", "") == "twap" and getattr(plan, "exec_mode", "") == "maker"
          and not state.get("entry_done")):
        also.append("parked_slice")
    if state.get("exit_sent") or "exit" in legs:
        also.append("parked_closing")
    return out

async def _stand_down_on_boot() -> Optional[int]:
    """Park every plan the previous process left active and tell each owner.

    Returns the number of plans parked, or ``None`` when a DB error prevented
    a COMPLETE stand-down — the caller must then retry next tick and must NOT
    start ticking sessions, or an unparked plan would auto-resume after all.
    Idempotent: ``finish_plan`` is a guarded transition, and already-parked
    plans drop out of the active set."""
    from src.nadobro.trading.desk_plans import ST_RUNNING

    parked = 0
    for network in _NETWORKS:
        try:
            users = await run_blocking(desk_store.list_users_with_active_plans, network)
        except Exception:  # noqa: BLE001 - DB blip: retry the whole pass next tick
            logger.warning("desk: boot stand-down scan failed for %s — sessions stay "
                           "parked until the stand-down completes", network, exc_info=True)
            return None
        for uid in users:
            try:
                records = await run_blocking(
                    desk_store.list_active_plans, int(uid), network
                ) or []
            except Exception:  # noqa: BLE001
                logger.warning("desk: boot stand-down plan read failed user=%s %s",
                               uid, network, exc_info=True)
                return None
            for rec in records:
                plan = rec.get("plan")
                plan_id = getattr(plan, "plan_id", None) or rec.get("plan_id")
                prior_status = str(rec.get("status") or "")
                if not plan_id:
                    continue
                state = dict(rec.get("state") or {})
                # Over before the redeploy, only its status was not written. The user
                # already heard how it ended.
                final = state.get("final")
                status, note = final or ("cancelled", _STANDDOWN_NOTE)
                lost = (unidentified_entry(plan, state)
                        if prior_status == ST_RUNNING and not final else None)
                try:
                    if lost is not None:
                        # On record before the plan ends: the sweep reads ended plans.
                        state["open_orders"] = [lost]
                        await run_blocking(desk_store.update_state, str(plan_id), network, state)
                    won = await run_blocking(
                        desk_store.finish_plan, str(plan_id), network, status, error=note,
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("desk: boot stand-down failed for plan %s user=%s %s",
                                   plan_id, uid, network, exc_info=True)
                    return None
                if not won or final:
                    continue  # someone else already finished it, or it was over
                parked += 1
                logger.info(
                    "desk: plan %s (user=%s network=%s status=%s) stood down on "
                    "redeploy — not resumed, exit watch not re-armed",
                    plan_id, uid, network, prior_status,
                )
                etype = ("plan_parked_running" if prior_status == ST_RUNNING
                         else "plan_parked_waiting")
                summary = ""
                try:
                    summary = plan.describe() if plan is not None else ""
                except Exception:  # noqa: BLE001 - description is cosmetic
                    summary = str(plan_id)
                details = _parked_details(plan, state) if prior_status == ST_RUNNING else {}
                await _notify_event(int(uid), {"type": etype, "summary": summary, **details})
    return parked


# ---------------------------------------------------------------------------
# the scheduler job
# ---------------------------------------------------------------------------

async def tick_desk_runner() -> None:
    global _boot_standdown_done
    if not desk_enabled() or _bot_app is None:
        return
    # Redeploy contract: before ANY session is ensured or ticked, park what the
    # previous process left active. A plan must never trade, re-arm an exit
    # watch, or re-fire a trigger without the user starting it in THIS life of
    # the bot.
    if not _boot_standdown_done:
        if desk_resume_on_restart():
            logger.warning(
                "desk: NADO_DESK_RESUME_ON_RESTART=1 — resuming active plans "
                "across the redeploy (legacy behavior)"
            )
            _boot_standdown_done = True
        else:
            parked = await _stand_down_on_boot()
            if parked is None:
                return  # incomplete stand-down: retry next tick, tick nothing yet
            _boot_standdown_done = True
            if parked:
                await _sweep_leftovers()
                # Start sessions on the NEXT tick, from a provably clean slate.
                return
    from src.nadobro.strategy.engine_runtime import RUNTIME

    active: set[tuple[int, str]] = set()
    for network in _NETWORKS:
        try:
            users = await run_blocking(desk_store.list_users_with_active_plans, network)
        except Exception:  # noqa: BLE001 - DB blip: try again next tick
            logger.warning("desk: active-plan scan failed for %s", network, exc_info=True)
            continue
        for uid in users:
            active.add((int(uid), network))

    # Tear down sessions whose users have nothing active anymore.
    for key in list(_RUNNING):
        if key not in active:
            await _stop_session(*key)

    for uid, network in active:
        try:
            if not await _ensure_session(uid, network):
                continue
            await RUNTIME.tick(uid, network, "desk")
            controller = RUNTIME._controllers.get((uid, network, "desk"))  # noqa: SLF001
            await _relay_events(uid, network, controller)
        except Exception:  # noqa: BLE001 - one user's session must not stall the rest
            logger.exception("desk: tick failed user=%s network=%s", uid, network)

    await _sweep_leftovers()
