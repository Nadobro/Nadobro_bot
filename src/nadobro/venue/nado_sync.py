from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from src.nadobro.utils.env import env_float
# Blocking work goes to the purpose-built pools, never to the event loop's
# implicit default executor (only ``cpu_count + 4`` = 5 workers on the 1-CPU
# production VM, shared with the engine's gateway IO — that contention showed up
# as skipped APScheduler ticks and multi-second Telegram taps).
from src.nadobro.core.async_utils import run_blocking_db, run_blocking_sdk
from src.nadobro.db import execute, query_all, query_one
from src.nadobro.config import NADO_MAINNET_REST, NADO_TESTNET_REST
from src.nadobro.core.feature_flags import (
    fill_nudge_enabled,
    portfolio_heavy_sync_seconds,
    portfolio_poll_cache_seconds,
    portfolio_sync_interval_seconds,
    portfolio_sync_users_per_tick,
    portfolio_ws_enabled,
)
from src.nadobro.quant.portfolio_calculator import (
    aggregate_trading_stats,
    compute_total_equity,
    positions_from_account_summary,
)
from src.nadobro.users.user_service import get_user, get_user_nado_client
from src.nadobro.utils.x18 import from_x18

logger = logging.getLogger(__name__)

_snapshot_cache: dict[tuple[int, str], dict[str, Any]] = {}
_cleared: dict[int, int] = {}      # user -> how often the saved account was dropped
_inflight: dict[tuple[int, str], asyncio.Lock] = {}
# One writer of fills per user: a rail or a Stop also stores what it reads.
_fill_locks: dict[int, threading.Lock] = {}

# Backstop for the SDK-session timeouts in nado_client: even if a single SDK
# call slips past its socket timeout, no one user may pin the portfolio_sync
# tick (and its apscheduler max_instances=1 slot) indefinitely. A breach here
# means a worker thread is wedged on a dead connection — we log + skip the user
# rather than letting the whole tick hang for 40 minutes.
_SYNC_USER_TIMEOUT_SECONDS = env_float("NADO_SYNC_USER_TIMEOUT_SECONDS", 30.0)
# Don't start a new user with less than this much budget left in the tick:
# a sub-second slice would time out even a cache hit and get mislabelled as a
# "wedged" sync. Such users are simply deferred to the next tick (the cursor is
# not advanced past them). Clamped so a deliberately tiny per-user timeout still
# allows a user to be attempted.
_MIN_USER_SYNC_BUDGET_SECONDS = min(
    env_float("NADO_SYNC_MIN_USER_BUDGET_SECONDS", 2.0),
    _SYNC_USER_TIMEOUT_SECONDS,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _cache_key(user_id: int, network: str) -> tuple[int, str]:
    return int(user_id), _normalize_network(network)


def clear_cache(user_id: int | None = None, network: str | None = None) -> None:
    if user_id is None:
        _snapshot_cache.clear()
        return
    _cleared[int(user_id)] = _cleared.get(int(user_id), 0) + 1
    normalized_network = _normalize_network(network) if network is not None else None
    for key in list(_snapshot_cache.keys()):
        if key[0] == int(user_id) and (normalized_network is None or key[1] == normalized_network):
            _snapshot_cache.pop(key, None)


def get_cached_snapshot(user_id: int, network: str | None = None) -> dict[str, Any] | None:
    if network is None:
        user = get_user(user_id)
        network = user.network_mode.value if user else "mainnet"
    snapshot = _snapshot_cache.get(_cache_key(user_id, network))
    return deepcopy(snapshot) if snapshot else None


def set_cached_snapshot(user_id: int, network: str, snapshot: dict[str, Any]) -> None:
    cached = dict(snapshot)
    cached.setdefault("user_id", int(user_id))
    cached.setdefault("network", network)
    _snapshot_cache[_cache_key(user_id, network)] = deepcopy(cached)


def _user_has_isolated_artifacts(snapshot: dict[str, Any] | None) -> bool:
    """True if the prior snapshot shows any isolated-margin position or order.
    Used by the poller to decide whether to pay for the isolated-subaccount
    fan-out on this tick."""
    if not snapshot:
        return False
    for position in snapshot.get("positions") or []:
        if isinstance(position, dict) and (position.get("isolated") or position.get("subaccount")):
            return True
    for order in snapshot.get("open_orders") or []:
        if isinstance(order, dict) and (order.get("isolated") or order.get("subaccount")):
            return True
    return False


def _gateway_circuit_open(network: str) -> bool:
    try:
        from src.nadobro.core.http_session import is_circuit_open

        gateway = NADO_MAINNET_REST if _normalize_network(network) == "mainnet" else NADO_TESTNET_REST
        return bool(is_circuit_open(gateway))
    except Exception:
        return False


def _mark_user_active_write(user_id: int) -> None:
    execute("UPDATE users SET last_active = now() WHERE telegram_id = %s", (int(user_id),))


async def _mark_user_active_async(user_id: int) -> None:
    try:
        await run_blocking_db(_mark_user_active_write, int(user_id))
    except Exception:
        logger.debug("mark_user_active failed user=%s", user_id, exc_info=True)


def mark_user_active(user_id: int) -> None:
    """Touch last_active without blocking a Telegram tap.

    The click path used to ``execute()`` this UPDATE on the event loop. From
    Tokyo to a distant Postgres that wait is hundreds of ms on a good day and
    the full connect_timeout (10s) when the pool is tired — which is the
    3–8s ``callback.total`` the Portfolio button was logging.
    """
    uid = int(user_id)
    try:
        from src.nadobro.core.async_utils import fire_and_forget

        fire_and_forget(_mark_user_active_async(uid), name=f"mark-active-{uid}")
    except RuntimeError:
        try:
            _mark_user_active_write(uid)
        except Exception:
            logger.debug("mark_user_active failed user=%s", uid, exc_info=True)


_ACTIVE_USERS_PAGE_SIZE = portfolio_sync_users_per_tick()
# Module-level cursor for active_users pagination. Lives in the process so the
# scheduler walks all active users across ticks without re-syncing the same
# top-N every iteration. Reset to 0 when we reach the end (handled below).
_active_users_cursor: int = 0


def active_users(limit: int | None = None, after_user_id: int | None = None) -> list[dict[str, Any]]:
    """Return active users on this network, paginated.

    SCALE: previously hard-capped at LIMIT 200, which silently dropped every
    other user once we crossed that count. Now we paginate by ``telegram_id``
    (stable across calls) and the scheduler walks the full set across ticks.
    """
    page = int(limit if limit is not None else _ACTIVE_USERS_PAGE_SIZE)
    cursor = int(after_user_id or 0)
    return query_all(
        """
        SELECT u.telegram_id, u.network_mode AS network, u.last_active
        FROM users u
        WHERE u.main_address IS NOT NULL
          AND u.telegram_id > %s
          AND (
            u.last_active >= now() - interval '60 minutes'
            OR EXISTS (
              SELECT 1 FROM positions p
              WHERE p.user_id = u.telegram_id
                AND p.network = u.network_mode
                AND p.closed_at IS NULL
            )
            OR EXISTS (
              SELECT 1 FROM open_orders o
              WHERE o.user_id = u.telegram_id
                AND o.network = u.network_mode
                AND o.status IN ('open', 'pending', 'armed')
            )
            OR EXISTS (
              SELECT 1 FROM strategy_sessions s
              WHERE s.user_id = u.telegram_id
                AND s.network = u.network_mode
                AND s.status = 'running'
            )
          )
        ORDER BY u.telegram_id ASC
        LIMIT %s
        """,
        (cursor, page),
    )


async def sync_active_users(reason: str = "poll") -> None:
    """Walk active users in stable cursor order, one page per tick.

    Each scheduler invocation advances ``_active_users_cursor`` so we never
    re-sync the same top-N users every tick. Page size and poll interval are
    tunable via env (defaults: 8 users / 30s) to stay under Cloudflare limits.

    A Redis-backed lock guards the tick: APScheduler ``max_instances=1`` only
    protects *within* a process, but a slow tick (we saw 99s callbacks on
    2026-05-27) still made subsequent ticks pile up and skip. With the
    distributed lock + tick budget, only one tick runs at a time across the
    fleet, and ticks that would pile up are silently dropped (apscheduler
    ``coalesce=True`` already collapses missed runs).
    """
    global _active_users_cursor

    if reason == "poll":
        try:
            from src.nadobro.core.http_session import is_circuit_open

            if is_circuit_open(NADO_MAINNET_REST) and is_circuit_open(NADO_TESTNET_REST):
                logger.debug("portfolio sync skipped: Cloudflare circuit open on both gateways")
                return
        except Exception:  # policy: degrade-ok(circuit probe is best-effort; sync proceeds)
            pass

    tick_budget = max(5.0, portfolio_sync_interval_seconds() * 0.85)

    # No cross-process lock: a single machine runs this job, and APScheduler's
    # ``max_instances=1`` already prevents overlapping ticks in-process. (The
    # former Upstash RedisLock was removed with the rest of the Upstash layer;
    # its synchronous REST round-trips were a source of event-loop starvation.)
    try:
        rows = await run_blocking_db(active_users, _ACTIVE_USERS_PAGE_SIZE, _active_users_cursor)
    except Exception as exc:
        logger.warning("portfolio active user query failed: %s", exc)
        return
    if not rows:
        _active_users_cursor = 0
        return

    poll_cache_ms = portfolio_poll_cache_seconds() * 1000 if reason == "poll" else None
    deadline = time.monotonic() + tick_budget
    synced = 0

    for row in rows:
        remaining = deadline - time.monotonic()
        if remaining < _MIN_USER_SYNC_BUDGET_SECONDS:
            logger.debug(
                "portfolio sync tick budget exhausted after %d users (budget=%.0fs)",
                synced,
                tick_budget,
            )
            break
        user_id = int(row.get("telegram_id"))
        network = str(row.get("network") or "mainnet")
        # Cap the per-user timeout to the budget left in this tick. With a
        # bare 30s per-user timeout (>= the 30s sync interval and > the
        # ~25.5s tick budget), a single user wedged on a dead SDK connection
        # ran the whole tick past its interval and APScheduler skipped the
        # next sync_active_users run ("maximum number of running instances
        # reached"). Bounding by the remaining budget means the tick can
        # never overrun, so ticks stop piling up.
        user_timeout = min(_SYNC_USER_TIMEOUT_SECONDS, remaining)
        try:
            await asyncio.wait_for(
                sync_user(
                    user_id,
                    network=network,
                    reason=reason,
                    max_age_ms=poll_cache_ms,
                ),
                timeout=user_timeout,
            )
        except asyncio.TimeoutError:
            # Only the FULL per-user timeout signals a wedged connection.
            # A budget-truncated timeout (user_timeout < the configured
            # per-user timeout) just means the tick ran out of room — the
            # user is retried next tick, so don't cry "dead connection".
            if user_timeout >= _SYNC_USER_TIMEOUT_SECONDS:
                logger.warning(
                    "portfolio sync user=%s network=%s exceeded %.0fs budget — "
                    "likely a wedged SDK call on a dead connection; skipping user "
                    "so the tick does not stall",
                    user_id, network, _SYNC_USER_TIMEOUT_SECONDS,
                )
            else:
                logger.debug(
                    "portfolio sync user=%s network=%s truncated at %.1fs (tick "
                    "budget); will retry next tick",
                    user_id, network, user_timeout,
                )
        _active_users_cursor = max(_active_users_cursor, user_id)
        synced += 1


# ── match-ledger backfill (complete history for the realized-PnL replay) ──
# get_matches only returns the newest 200 fills; the account avg-cost realized
# replay needs the COMPLETE per-product history or it fabricates PnL from a
# phantom entry basis. Page backward a few pages per heavy sync, one-time per
# account, with a persisted bot_state cursor.
_BACKFILL_PAGES_PER_SYNC = 4
_BACKFILL_PAGE_LIMIT = 200
_BACKFILL_MAX_STALLS = 3       # empty pages (throttle/boundary) before concluding done


def _safe_idx(value: Any) -> Optional[int]:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _ledger_cursor_key(name: str, network: str, user_id: int, client: Any) -> str:
    """bot_state key of one ledger walk. Per WALLET: with a per-user key, linking
    another wallet inherited the first one's 'done' flag (or its cursor) and the
    new wallet's older history was never imported."""
    key = f"{name}:{network}:{int(user_id)}"
    wallet = str(getattr(client, "subaccount_hex", None) or "").strip().lower()
    return f"{key}:{wallet}" if wallet else key


async def _read_ledger_state(name: str, network: str, user_id: int, client: Any) -> tuple[str, dict[str, Any], bool]:
    """``(key, state, repairing)``. ``repairing``: this wallet has no walk yet but
    the old per-user walk ran, so the walk is a repair re-read and goes one page
    per pass: at a deploy every existing user starts one at the same time."""
    from src.nadobro.models.database import get_bot_state

    key = _ledger_cursor_key(name, network, user_id, client)
    state = dict(await run_blocking_db(get_bot_state, key) or {})
    legacy = f"{name}:{network}:{int(user_id)}"
    if not state and key != legacy and await run_blocking_db(get_bot_state, legacy):
        state["repairing"] = True
    return key, state, bool(state.get("repairing"))


async def _walk_ledger(
    state: dict[str, Any], *, seed: int | None, pages: int, limit: int, idx_field: str,
    read: Any, write: Any = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Page a venue ledger backwards (newest to oldest) within ``pages`` reads.

    Two kinds of stretch are walked: the ``gaps`` between two newest-page reads
    (see ``_note_ledger_page``), then the first full history from ``oldest_idx``
    (or ``seed``) to the start. ``state`` is updated in place. A page counts only
    once it has been read AND ``write`` stored it; a denied page (``None``) or a
    failure leaves the cursor where it was for the next pass. Returns the rows
    read and whether ``state`` changed.
    """
    stretches = [dict(g) for g in state.get("gaps") or []]
    if not state.get("done"):
        cursor = _safe_idx(state.get("oldest_idx"))
        if cursor is None:
            cursor = seed
        if cursor is not None:
            stretches.append({"hi": cursor, "lo": -1, "stalls": int(state.get("stalls") or 0), "history": True})
    collected: list[dict[str, Any]] = []
    changed = blocked = False
    for part in stretches:
        while not part.get("closed") and not blocked:
            hi, lo = int(part["hi"]), int(part["lo"])
            if hi - 1 <= lo:
                part["closed"] = changed = True
                break
            if pages <= 0:
                break
            pages -= 1
            try:
                page = await read(hi - 1)
                ids = [i for i in (_safe_idx(r.get(idx_field)) for r in (page or [])) if i is not None]
                if ids and write is not None:
                    await write(page)
            except Exception:  # policy: degrade-ok(one page failure; the cursor stays put and the next pass retries)
                logger.debug("ledger page idx=%s failed", hi - 1, exc_info=True)
                blocked = True
                break
            if page is None:
                # DENIED-vs-EMPTY: a throttle, not evidence of the true start.
                blocked = True
                break
            changed = True
            if not ids:
                # Empty page: a feed hiccup OR the true start. Conclude only
                # after a few in a row.
                part["stalls"] = int(part.get("stalls") or 0) + 1
                part["closed"] = part["stalls"] >= _BACKFILL_MAX_STALLS
                blocked = not part["closed"]
                break
            part["stalls"] = 0
            collected.extend(page)
            part["hi"] = min(hi, min(ids))
            part["closed"] = min(ids) >= hi or min(ids) <= lo or len(page) < limit
    state["gaps"] = [
        {k: v for k, v in p.items() if k != "closed"}
        for p in stretches if not p.get("history") and not p.get("closed")
    ]
    for p in stretches:
        if p.get("history"):
            state.update(oldest_idx=int(p["hi"]), done=bool(p.get("closed")), stalls=int(p.get("stalls") or 0))
    return collected, changed


async def _note_ledger_page(
    name: str, client: Any, user_id: int, network: str, rows: list[dict[str, Any]] | None, idx_field: str,
) -> None:
    """After the newest page was STORED: move this wallet's high-water mark, and
    when the page does not reach down to the previous mark, record the stretch in
    between. It fell out of the venue's newest page while the sync was not
    looking (bot down, circuit open, user inactive, a very fast strategy) and
    nothing would ever read it again."""
    from src.nadobro.models.database import set_bot_state

    ids = [i for i in (_safe_idx(r.get(idx_field)) for r in (rows or [])) if i is not None]
    if not ids:
        return
    key, state, _ = await _read_ledger_state(name, network, user_id, client)
    seen = _safe_idx(state.get("newest_idx"))
    if seen is not None and max(ids) <= seen:
        return
    if seen is not None and min(ids) > seen:
        state["gaps"] = [{"hi": min(ids), "lo": seen}, *(state.get("gaps") or [])]
        logger.info("%s: gap (%s, %s) to fill user=%s network=%s", name, seen, min(ids), user_id, network)
    state["newest_idx"] = max(ids)
    await run_blocking_db(set_bot_state, key, state)


async def _backfill_older_matches(
    client: Any, user_id: int, network: str, newest_matches: list[dict[str, Any]] | None, *, write: Any = None,
) -> list[dict[str, Any]]:
    """Bounded backward catch-up of the match history so the account realized-PnL
    replay has full basis. Returns the OLDER matches read (``write`` stores each
    page before the cursor moves past it); ``[]`` in steady state. Best-effort:
    never raises — a hiccup must not break the sync.
    """
    from src.nadobro.core.feature_flags import match_ledger_backfill_enabled
    from src.nadobro.models.database import set_bot_state

    if not match_ledger_backfill_enabled():
        return []
    try:
        key, state, repairing = await _read_ledger_state("match_backfill", network, user_id, client)
    except Exception:  # policy: degrade-ok(cursor unreadable; next heavy pass retries)
        return []
    ids = [i for i in (_safe_idx(m.get("submission_idx")) for m in (newest_matches or [])) if i is not None]

    async def _read(idx: int) -> list[dict[str, Any]] | None:
        return await client.get_matches(limit=_BACKFILL_PAGE_LIMIT, idx=str(idx))

    collected, changed = await _walk_ledger(
        state, seed=min(ids) if ids else None, pages=1 if repairing else _BACKFILL_PAGES_PER_SYNC,
        limit=_BACKFILL_PAGE_LIMIT, idx_field="submission_idx", read=_read, write=write,
    )
    if changed:
        if state.get("done"):
            state.pop("repairing", None)
        try:
            await run_blocking_db(set_bot_state, key, state)
        except Exception:  # policy: degrade-ok(cursor write best-effort)
            pass
    return collected


def _store_older_matches(
    user_id: int, network: str, page: list[dict[str, Any]], subaccount: str | None = None,
) -> None:
    """``_write_matches`` for a page of old history, minus the rows the ledger
    already holds in full: a re-read page is mostly those, and one query settles
    them instead of one per fill."""
    idxs = [str(m.get("submission_idx")) for m in page if _safe_idx(m.get("submission_idx")) is not None]
    rows = query_all(
        f"SELECT submission_idx, lower(COALESCE(order_digest, '')) AS digest FROM trades_{_network_table_suffix(network)} "
        f"WHERE user_id = %s AND submission_idx = ANY(%s::numeric[]) "
        f"AND COALESCE(product_id, 0) <> 0 AND builder_id IS NOT NULL",
        (int(user_id), idxs),
    )
    held = {(int(r["submission_idx"]), r["digest"]) for r in rows or []}
    fresh = [
        m for m in page
        if (_safe_idx(m.get("submission_idx")), str(m.get("digest") or "").strip().lower()) not in held
    ]
    if subaccount:
        _stamp_fill_wallet(int(user_id), network, page, subaccount)
    if fresh:
        _write_matches(int(user_id), network, fresh, subaccount=subaccount)


async def sync_user(
    user_id: int,
    *,
    network: str | None = None,
    reason: str = "manual",
    force: bool = False,
    max_age_ms: int | None = None,
) -> dict[str, Any]:
    user = await run_blocking_db(get_user, int(user_id))
    network = _normalize_network(network or (user.network_mode.value if user else "mainnet"))
    key = _cache_key(user_id, network)
    if key not in _inflight and len(_inflight) > 1000:
        _inflight.clear()
    lock = _inflight.setdefault(key, asyncio.Lock())
    async with lock:
        if max_age_ms is None:
            if reason == "poll":
                max_age_ms = portfolio_poll_cache_seconds() * 1000
            elif reason in ("cold_render", "refresh"):
                max_age_ms = 5000
            else:
                max_age_ms = 2000

        cache_ttl = max(0.0, float(max_age_ms) / 1000.0) if max_age_ms is not None else 0.0
        if not force and cache_ttl > 0:
            cached = _snapshot_cache.get(key)
            if cached and time.time() - float(cached.get("monotonic_ts", 0)) < cache_ttl:
                return deepcopy(cached)

        if reason == "poll" and not force:
            try:
                from src.nadobro.venue.gateway_budget import is_gateway_blocked
                from src.nadobro.venue.ws_health import is_healthy, reconcile_due

                gateway = NADO_MAINNET_REST if network == "mainnet" else NADO_TESTNET_REST
                if is_gateway_blocked(gateway):
                    cached = _snapshot_cache.get(key)
                    if cached:
                        stale = deepcopy(cached)
                        stale.update({"stale": True, "reason": reason})
                        return stale
                    logger.debug(
                        "portfolio sync skipped user=%s network=%s: gateway circuit open",
                        user_id,
                        network,
                    )
                    return {
                        "user_id": int(user_id),
                        "network": network,
                        "stale": True,
                        "reason": reason,
                        "monotonic_ts": time.time(),
                    }
                if portfolio_ws_enabled() and is_healthy(int(user_id), network):
                    prior = _snapshot_cache.get(key) or {}
                    last_reconcile = float(prior.get("last_reconcile_monotonic", 0))
                    if prior and not reconcile_due(int(user_id), network, last_reconcile):
                        stale = deepcopy(prior)
                        stale.update({"stale": False, "reason": "ws_cached", "ws_healthy": True})
                        return stale
            except Exception:  # policy: degrade-ok(ws-cache fast path; falls through to full sync)
                pass

        # Gateway circuit short-circuit for ALL sync reasons (not just poll):
        # when the Cloudflare circuit is open, hitting the gateway just adds
        # load and stalls behind the same dead host. Return the cached snapshot
        # marked stale (or a synthetic stale row if we have nothing cached)
        # rather than constructing an SDK client and issuing writes. ``force``
        # does not bypass this — a forced refresh against an open circuit is
        # exactly the traffic we must shed.
        if _gateway_circuit_open(network):
            cached = _snapshot_cache.get(key)
            if cached:
                stale = deepcopy(cached)
                stale.update({"stale": True, "reason": reason})
                return stale
            logger.debug(
                "portfolio sync skipped user=%s network=%s reason=%s: gateway circuit open",
                user_id, network, reason,
            )
            return {
                "user_id": int(user_id),
                "network": network,
                "stale": True,
                "reason": reason,
                "monotonic_ts": time.time(),
            }

        started, cleared = time.perf_counter(), _cleared.get(int(user_id))
        try:
            from src.nadobro.core.async_utils import run_blocking_sdk

            client = await run_blocking_sdk(get_user_nado_client, int(user_id), network)
            if not client:
                raise RuntimeError("Nado client unavailable")
            client.acting_user_id = int(user_id)
            # Fill-nudge is on by default, while the broader portfolio-WS
            # rollout remains independently gated. When only fill-nudge is
            # enabled, subscribe to the fill stream without activating WS
            # portfolio invalidation/cache semantics.
            portfolio_streams_on = portfolio_ws_enabled()
            fill_stream_on = False
            if fill_nudge_enabled():
                try:
                    from src.nadobro.venue.nado_ws import has_fill_listeners

                    fill_stream_on = has_fill_listeners()
                except Exception:
                    fill_stream_on = False
            if (portfolio_streams_on or fill_stream_on) and not str(reason).startswith("ws"):
                try:
                    from src.nadobro.venue.nado_ws import PortfolioWsSubscription, portfolio_ws

                    subaccount = getattr(client, "subaccount_hex", None)
                    if subaccount:
                        portfolio_ws.subscribe(
                            PortfolioWsSubscription(
                                int(user_id), network, str(subaccount),
                                sync_portfolio=portfolio_streams_on,
                            )
                        )
                except Exception:
                    logger.debug("portfolio ws subscribe failed user=%s network=%s", user_id, network, exc_info=True)

            prior = _snapshot_cache.get(key) or {}
            heavy_interval = float(portfolio_heavy_sync_seconds())
            last_heavy = float(prior.get("last_heavy_monotonic", 0))
            # Tap-path ``ui`` never waits on indexer matches/funding — that
            # pull is what left Portfolio stuck on Loading for minutes.
            # ``force`` still bypasses the in-memory age cache so Refresh
            # hits the engine for positions/orders/equity; the poller fills
            # the 24h/7d windows on its own cadence.
            if str(reason) == "ui":
                need_heavy = False
            else:
                need_heavy = force or str(reason) not in ("poll",) or (
                    time.time() - last_heavy >= heavy_interval
                )

            # The DB write below treats missing live orders as closed, so every
            # authoritative sync must include isolated subaccounts too.
            include_isolated = True

            # OPEN-ORDERS SCOPE (2026-09-16 storm): the venue charges 2 x products
            # for a multi-product read, so a whole-catalog sweep (~96 ids -> ~192
            # weight) on every sender cannot fit the 400/10s per-IP budget for a
            # user with isolated children (7 x 192 per poll). The regular poll
            # reads only the products that can hold one of OUR rows — DB
            # open-order rows, open positions, the last known snapshot — so the
            # stale sweep stays correct (every swept row's product is in scope);
            # the heavy pass (portfolio_heavy_sync_seconds) keeps the whole-
            # catalog discovery of orders placed outside the bot. Isolated
            # children always read exactly their own product.
            open_orders_scope: list[int] | None = None
            if not need_heavy:
                open_orders_scope = await run_blocking_db(
                    _open_orders_scope_for_user, int(user_id), network, prior
                )

            summary, orders, trigger_orders, balance = await asyncio.gather(
                client.calculate_account_summary(ts=int(time.time())),
                run_blocking_sdk(
                    client.get_all_open_orders, True,
                    include_isolated=include_isolated, product_ids=open_orders_scope,
                ),
                client.get_trigger_orders(limit=200),
                run_blocking_sdk(client.get_balance),
                return_exceptions=True,
            )
            # A summary OUR budget declined this round is a throttle, not a venue
            # error: keep the prior summary/positions and flag the round
            # "Cached · venue throttled" instead of failing the whole sync and
            # discarding the other three reads (review 2026-09-16). Any other
            # failure still takes the error path below. The prior summary is for
            # DISPLAY only: ``positions_unknown`` keeps the DB writer from closing
            # or re-stamping position rows off it (see _write_snapshot).
            summary_throttled = False
            if isinstance(summary, BaseException):
                if "venue throttled" in str(summary):
                    summary_throttled = True
                    summary = prior.get("summary") or {}
                else:
                    raise summary
            for _res in (orders, trigger_orders, balance):
                if isinstance(_res, BaseException):
                    raise _res
            # DENIED-vs-EMPTY (2026-09-02): ``None`` means this round could not
            # read the book (budget-denied / venue error) — NOT an empty book.
            # Keep the last known list for display and flag the snapshot so the
            # DB writer skips the stale-order sweep, which would otherwise mark
            # every live ladder row cancelled_or_filled on a throttled poll.
            open_orders_unknown = orders is None
            if open_orders_unknown:
                logger.warning(
                    "portfolio sync: open-orders read unavailable (denied/failed) user=%s "
                    "network=%s — keeping the last known list, skipping the stale sweep",
                    user_id, network,
                )
                orders = [o for o in prior.get("open_orders") or [] if not o.get("is_trigger")]
            # The trigger service is read on its own, and may refuse on its own.
            trigger_orders_unknown = trigger_orders is None
            if trigger_orders_unknown:
                trigger_orders = [o for o in prior.get("open_orders") or [] if o.get("is_trigger")]
            # Freshness (2026-09-02, F6): figures the venue would not serve this
            # round — a balance the client served from Redis (budget-denied /
            # failed) or an unknown open-orders book — must not be stamped
            # "synced now"; the deck says "Cached · venue throttled" instead.
            balance_cached = isinstance(balance, dict) and bool(balance.get("_cached"))
            venue_throttled = bool(
                balance_cached or open_orders_unknown or trigger_orders_unknown or summary_throttled)

            # Venue position windows (archive ``positions``): the venue's own
            # per-position ledger behind Realized PnL, History and per-session
            # Performance. Newest 25 every round (weight 4 on the archive lane),
            # 200 on the heavy pass; DENIED (None) keeps the rows we have.
            venue_windows = await run_blocking_sdk(
                _fetch_venue_positions, client, network, bool(need_heavy),
            )

            newest_matches: list[dict[str, Any]] | None = None
            if need_heavy:
                matches, funding = await asyncio.gather(
                    client.get_matches(limit=200),
                    client.get_interest_and_funding_payments(limit=200),
                )
                newest_matches = matches
                if matches is None:
                    # DENIED-vs-EMPTY: the fills feed could not be read this round
                    # (archive budget denied / feed down). Serve the LAST KNOWN
                    # ledger rather than an empty one — otherwise the user's
                    # stats/volume read as zero for the round and the ledger
                    # write sees nothing to add. The backfill pager below treats
                    # an unreadable page the same way (retry, never 'done').
                    matches = list(prior.get("matches") or [])
                last_heavy_monotonic = time.time()
                # Complete the fill ledger: page backward beyond the newest 200 so
                # the account realized-PnL replay has full per-product basis (a
                # truncated history fabricates PnL from a phantom entry). Written
                # straight to trades (not into the cached snapshot, which stays the
                # newest-200 view). Bounded per sync + best-effort.
                try:
                    wallet = getattr(client, "subaccount_hex", None)

                    async def _store(page: list[dict[str, Any]]) -> None:
                        await run_blocking_db(_store_older_matches, int(user_id), network, page, wallet)

                    await _backfill_older_matches(client, int(user_id), network, newest_matches, write=_store)
                except Exception:  # a backfill hiccup must never break the sync
                    logger.debug("match ledger backfill skipped user=%s network=%s",
                                 user_id, network, exc_info=True)
                # One-time walk over the fill history to stamp the venue fields
                # (product / builder id / fill time) the SDK model dropped, and
                # a backward page-in of older venue position windows.
                try:
                    await _stamp_older_fills(client, int(user_id), network)
                except Exception:  # policy: degrade-ok(best-effort; resumes next heavy pass)
                    logger.debug("venue fill stamp pass skipped user=%s", user_id, exc_info=True)
                try:
                    await _backfill_venue_positions(client, int(user_id), network, venue_windows)
                    await _refresh_open_windows(client, int(user_id), network, venue_windows)
                except Exception:  # policy: degrade-ok(best-effort; resumes next heavy pass)
                    logger.debug("venue positions backfill skipped user=%s", user_id, exc_info=True)
            else:
                matches = list(prior.get("matches") or [])
                funding = list(prior.get("funding_payments") or [])
                last_heavy_monotonic = last_heavy
            plain_orders = _normalize_order_rows(orders)
            trigger_rows = [_mark_trigger_order(o) for o in _normalize_order_rows(trigger_orders)]
            all_orders = _dedupe_orders_by_digest(plain_orders + trigger_rows)
            positions = [p.to_dict() for p in positions_from_account_summary(summary or {})]
            # The SDK's account summary labels rows "Product_{id}"; resolve
            # real catalog names (BTC-PERP, ...) once here so every render
            # and DB write downstream gets human symbols. Catalog lookups are
            # cached/static-fallback but may touch the network on a cold
            # cache, so keep them off the event loop.
            await run_blocking_sdk(_resolve_product_names, positions, all_orders, matches or [], network)
            stats = aggregate_trading_stats(matches or [], funding or [])
            spot_balances = ((balance or {}).get("balances") or {}) if isinstance(balance, dict) else {}
            equity = compute_total_equity(summary or {}, spot_balances)
            snapshot = {
                "user_id": int(user_id),
                "network": network,
                "subaccount": getattr(client, "subaccount_hex", None),
                "summary": summary or {},
                "positions": positions,
                "positions_unknown": summary_throttled,
                "open_orders": all_orders,
                "open_orders_unknown": open_orders_unknown,
                # A stop order is a trigger order: an unread list is not "no stop order".
                "trigger_orders_unknown": trigger_orders_unknown,
                "open_orders_scope": open_orders_scope,
                "venue_positions": venue_windows,
                "heavy_pass": bool(need_heavy),
                "matches": matches or [],
                "funding_payments": funding or [],
                "stats": stats,
                "equity": equity,
                "spot_balances": spot_balances,
                "last_sync": (prior.get("last_sync") or _now()) if venue_throttled else _now(),
                "venue_throttled": venue_throttled,
                "monotonic_ts": time.time(),
                "last_heavy_monotonic": last_heavy_monotonic,
                "last_reconcile_monotonic": time.monotonic() if str(reason).startswith("ws") or force else float(
                    (_snapshot_cache.get(key) or {}).get("last_reconcile_monotonic", time.monotonic())
                ),
                "stale": False,
                "reason": reason,
            }
            await run_blocking_db(_write_snapshot, snapshot, int((time.perf_counter() - started) * 1000))
            if need_heavy:
                try:
                    await _note_ledger_page(
                        "match_backfill", client, int(user_id), network, newest_matches, "submission_idx")
                    await _note_ledger_page(
                        "venue_positions_backfill", client, int(user_id), network, venue_windows, "open_id")
                except Exception:  # policy: degrade-ok(the mark stays behind; the next heavy pass moves it)
                    logger.debug("ledger high-water mark not saved user=%s", user_id, exc_info=True)
            if _cleared.get(int(user_id)) == cleared:  # else it may have been read before that trade
                _snapshot_cache[key] = deepcopy(snapshot)
            return deepcopy(snapshot)
        except Exception as exc:
            logger.warning("portfolio sync failed user=%s network=%s reason=%s: %s", user_id, network, reason, exc)
            stale = deepcopy(_snapshot_cache.get(key) or {"user_id": int(user_id), "network": network})
            stale.update({"stale": True, "error": str(exc), "last_error_at": _now(), "monotonic_ts": time.time()})
            _snapshot_cache[key] = deepcopy(stale)
            await run_blocking_db(_write_sync_log_error, int(user_id), network, int((time.perf_counter() - started) * 1000), str(exc))
            return stale


_VENUE_POSITIONS_LIGHT_LIMIT = 25
_VENUE_POSITIONS_HEAVY_LIMIT = 200
_VENUE_POSITIONS_BACKFILL_PAGE = 500
_VENUE_POSITIONS_BACKFILL_PAGES = 2
_VENUE_WINDOW_REREADS = 10      # still-open windows re-read per heavy pass (weight 3 each)
_FILL_STAMP_PAGE = 500
_FILL_STAMP_PAGES = 2


def _fetch_venue_positions(client: Any, network: str, heavy: bool) -> list[dict[str, Any]] | None:
    """Newest venue position windows for the client's parent subaccount (isolated
    children are folded in by the venue). ``None`` when the archive could not be
    read (DENIED-vs-EMPTY) so the writer keeps the rows it has."""
    sub = getattr(client, "subaccount_hex", None)
    if not sub:
        return None
    from src.nadobro.venue.nado_archive import ArchiveReadUnavailable, query_positions

    try:
        rows = query_positions(
            network, sub,
            limit=_VENUE_POSITIONS_HEAVY_LIMIT if heavy else _VENUE_POSITIONS_LIGHT_LIMIT,
        )
    except ArchiveReadUnavailable:
        return None
    except Exception:  # policy: degrade-ok(read failure = unknown this round)
        logger.debug("venue positions read failed", exc_info=True)
        return None
    return _name_windows(rows, network, sub)


def _name_windows(rows: list[dict[str, Any]], network: str, wallet: str) -> list[dict[str, Any]]:
    """Add the product name, and make sure each window carries the owner of the
    wallet it was read for: the ledger is filtered by it."""
    from src.nadobro.config import get_product_name

    for r in rows:
        if str(r.get("subaccount") or "").lower()[:42] != str(wallet).lower()[:42]:
            r["subaccount"] = wallet
        try:
            r["product_name"] = get_product_name(int(r.get("product_id") or 0), network=network)
        except Exception:  # policy: degrade-ok(name is display-only)
            r["product_name"] = None
    return rows


async def _backfill_venue_positions(
    client: Any, user_id: int, network: str, newest: list[dict[str, Any]] | None = None,
) -> None:
    """Page older venue position windows in (newest -> oldest), a few pages per
    heavy pass, with a persisted per-wallet cursor. Idempotent upserts."""
    from src.nadobro.models.database import set_bot_state, upsert_venue_positions
    from src.nadobro.venue.nado_archive import query_positions

    wallet = getattr(client, "subaccount_hex", None)
    if not wallet:
        return
    key, state, repairing = await _read_ledger_state("venue_positions_backfill", network, user_id, client)
    ids = [i for i in (_safe_idx(r.get("open_id")) for r in (newest or [])) if i]

    async def _read(idx: int) -> list[dict[str, Any]]:
        # ArchiveReadUnavailable (denied) propagates: the walk stops, never 'done'.
        return await run_blocking_sdk(
            query_positions, network, wallet, limit=_VENUE_POSITIONS_BACKFILL_PAGE, idx=idx,
        )

    async def _write(page: list[dict[str, Any]]) -> None:
        await run_blocking_db(upsert_venue_positions, int(user_id), network, _name_windows(page, network, wallet))

    _, changed = await _walk_ledger(
        state, seed=min(ids) if ids else None, pages=1 if repairing else _VENUE_POSITIONS_BACKFILL_PAGES,
        limit=_VENUE_POSITIONS_BACKFILL_PAGE, idx_field="open_id", read=_read, write=_write,
    )
    if changed:
        if state.get("done"):
            state.pop("repairing", None)
        await run_blocking_db(set_bot_state, key, state)


async def _refresh_open_windows(
    client: Any, user_id: int, network: str, newest: list[dict[str, Any]] | None,
) -> None:
    """Re-read the windows the ledger still holds as OPEN but the newest page no
    longer returns. A position held while a strategy opened 200 newer windows was
    never read again, so its close (and realized PnL) never arrived. A few per
    heavy pass, least recently read first; an unreadable window is left as is."""
    if newest is None or len(newest) < _VENUE_POSITIONS_HEAVY_LIMIT:
        return                                  # unknown, or the page held every window
    from src.nadobro.models.database import (
        get_stale_open_venue_windows,
        touch_venue_window,
        upsert_venue_positions,
    )
    from src.nadobro.venue.nado_archive import ArchiveReadUnavailable, query_positions

    wallet = getattr(client, "subaccount_hex", None)
    if not wallet:
        return
    returned = [int(r.get("open_id") or 0) for r in newest]
    stale = await run_blocking_db(
        get_stale_open_venue_windows, int(user_id), network, wallet, returned, _VENUE_WINDOW_REREADS,
    )
    for row in stale:
        open_id = int(row["open_id"])
        try:
            page = await run_blocking_sdk(
                query_positions, network, wallet, limit=1, idx=open_id, product_id=int(row["product_id"]),
            )
        except ArchiveReadUnavailable:
            return                              # denied: unknown, retry next pass
        found = [r for r in page if int(r.get("open_id") or 0) == open_id]
        if found:
            await run_blocking_db(upsert_venue_positions, int(user_id), network, _name_windows(found, network, wallet))
        else:
            await run_blocking_db(touch_venue_window, int(row["id"]))


async def _stamp_older_fills(client: Any, user_id: int, network: str) -> None:
    """One-time walk over the venue match history (newest -> oldest) so every
    fill row carries the venue product / builder id / fill time — the columns
    the SDK match model dropped. Runs through ``_write_matches`` (existing rows
    are stamped, missing ones inserted). A few pages per heavy pass.

    An account that finished it under the old per-user key does not repeat it:
    what is missing there is read by ``_backfill_older_matches``."""
    from src.nadobro.models.database import get_bot_state, set_bot_state

    key = _ledger_cursor_key("venue_fill_stamp", network, user_id, client)
    state = await run_blocking_db(get_bot_state, key) or {}
    if state.get("done"):
        return
    legacy = await run_blocking_db(get_bot_state, f"venue_fill_stamp:{network}:{int(user_id)}") or {}
    if legacy.get("done"):
        return
    cursor = _safe_idx(state.get("oldest_idx"))
    done = False
    for _ in range(_FILL_STAMP_PAGES):
        kwargs = {"limit": _FILL_STAMP_PAGE}
        if cursor is not None:
            if cursor - 1 < 0:
                done = True
                break
            kwargs["idx"] = str(cursor - 1)
        page = await client.get_matches(**kwargs)
        if page is None:
            break                               # denied: retry next pass
        if not page:
            done = True
            break
        await run_blocking_db(
            _write_matches, int(user_id), network, page, subaccount=getattr(client, "subaccount_hex", None))
        ids = [i for i in (_safe_idx(m.get("submission_idx")) for m in page) if i is not None]
        if not ids:
            done = True
            break
        new_cursor = min(ids)
        if cursor is not None and new_cursor >= cursor:
            done = True
            break
        cursor = new_cursor
        if len(page) < _FILL_STAMP_PAGE:
            done = True
            break
    await run_blocking_db(set_bot_state, key, {"oldest_idx": cursor, "done": done})


def _running_strategy_product_id(user_id: int, network: str) -> int | None:
    """The product of this user's running strategy (bot_state ``strategy_bot:``
    row), read directly so the venue layer does not import strategy/. A fresh
    grid's resting ladder has no DB order row until the sync writes one — the
    scope must still include its product or the deck shows 0 orders until the
    heavy pass."""
    try:
        row = query_one("SELECT value FROM bot_state WHERE key = %s", (f"strategy_bot:{int(user_id)}:{network}",))
        if not row:
            return None
        import json

        state = json.loads(row.get("value") or "{}")
        if not state.get("running"):
            return None
        product = str(state.get("product") or "").strip()
        if not product or product.upper() == "MULTI":
            return None
        from src.nadobro.config import get_product_id

        pid = get_product_id(product, network=network)
        return int(pid) if pid is not None else None
    except Exception:  # policy: degrade-ok(scope hint only)
        return None


def _open_orders_scope_for_user(user_id: int, network: str, prior: dict[str, Any] | None) -> list[int]:
    """Products that can hold one of this user's open-order rows: DB open-order
    rows, DB open positions, products traded in the last 24h, the running
    strategy's product, and the last known snapshot's orders/positions. The
    regular poll reads (and sweeps) exactly these; anything placed outside the
    bot on another product is discovered by the heavy whole-catalog pass."""
    scope: set[int] = set()
    try:
        from src.nadobro.models.database import (
            get_open_order_product_ids,
            get_open_position_product_ids,
            get_recent_trade_product_ids,
        )

        for fn in (get_open_order_product_ids, get_open_position_product_ids, get_recent_trade_product_ids):
            try:
                scope.update(int(p) for p in fn(int(user_id), network))
            except Exception:  # policy: degrade-ok(scope hint; the heavy pass still sweeps the whole catalog)
                continue
    except Exception:  # policy: degrade-ok(DB helpers unavailable; the snapshot-derived scope below still applies)
        pass
    strategy_pid = _running_strategy_product_id(int(user_id), network)
    if strategy_pid is not None:
        scope.add(strategy_pid)
    for key in ("open_orders", "positions"):
        for row in (prior or {}).get(key) or []:
            if not isinstance(row, dict):
                continue
            try:
                scope.add(int(row.get("product_id")))
            except (TypeError, ValueError):
                continue
    return sorted(scope)


def _write_snapshot(snapshot: dict[str, Any], duration_ms: int) -> None:
    user_id = int(snapshot["user_id"])
    network = _normalize_network(snapshot["network"])
    positions = list(snapshot.get("positions") or [])
    orders = list(snapshot.get("open_orders") or [])
    matches = list(snapshot.get("matches") or [])
    funding = list(snapshot.get("funding_payments") or [])
    wallet = str(snapshot.get("subaccount") or "").strip().lower() or None

    # DENIED-vs-EMPTY for positions: on a throttled account summary ``positions``
    # is the last known list (or empty when nothing is cached), NOT this round's
    # venue state. Writing it closed every open row, or stamped old PnL
    # ``synced_at = now()`` so the session SL/TP rail never re-read the venue.
    positions_unknown = bool(snapshot.get("positions_unknown"))
    if positions_unknown:
        logger.warning(
            "portfolio sync: account summary throttled this round — position rows left as they are "
            "user=%s network=%s", user_id, network,
        )
    else:
        _write_positions(user_id, network, positions, subaccount=wallet)
    if snapshot.get("open_orders_unknown"):
        # The venue book could not be read this round (see sync_user): ``orders``
        # is the last KNOWN list, so neither sweep nor re-upsert against it.
        logger.warning(
            "portfolio sync: open-orders unknown this round — stale-order sweep skipped user=%s network=%s",
            user_id, network,
        )
    else:
        _write_open_orders(user_id, network, orders, product_scope=snapshot.get("open_orders_scope"))
    fills_inserted = _write_matches(user_id, network, matches, subaccount=wallet)
    funding_inserted = _write_funding(user_id, network, funding)

    # Settle just-closed manual positions NOW, while their close fills are still in
    # the freshly-written match feed (they age out of the venue's ~200-fill window
    # later). This populates positions.close_price / close_realized_pnl so the
    # History tab and Share PnL cards read a real exit + PnL + correct leverage from
    # the authoritative positions table instead of FIFO-reconstructing from a holey
    # fill stream (the phantom-trade / 1x-leverage fix, 2026-08-29). Best-effort.
    try:
        from src.nadobro.models.database import settle_closed_manual_positions
        if not positions_unknown:
            settle_closed_manual_positions(user_id, network)
    except Exception:  # policy: degrade-ok(settlement is best-effort; a miss retries next sync)
        logger.warning("settle_closed_manual_positions failed user=%s", user_id, exc_info=True)

    # Venue position windows (archive ``positions``): persist, attribute to the
    # session that OPENED each window, and take realized PnL from them. The old
    # fill replay (average-cost pairing over a holey ledger) fabricated numbers:
    # on 2026-09-16 it showed -$161.36 for a day the venue booked +$10.50.
    venue_windows = snapshot.pop("venue_positions", None)
    try:
        from src.nadobro.models.database import (
            attribute_venue_positions,
            stamp_session_wallets,
            upsert_venue_positions,
        )

        if wallet and snapshot.get("heavy_pass"):
            stamp_session_wallets(user_id, network)
        if venue_windows:
            upsert_venue_positions(user_id, network, venue_windows)
        attribute_venue_positions(user_id, network)
    except Exception:  # policy: degrade-ok(ledger write is best-effort; next round retries)
        logger.warning("venue positions write failed user=%s network=%s", user_id, network, exc_info=True)
    if snapshot.get("heavy_pass"):
        try:
            from src.nadobro.models.database import backfill_via_nadobro
            backfill_via_nadobro(network, limit=2000)
        except Exception:  # policy: degrade-ok(stamping is best-effort)
            pass

    try:
        from src.nadobro.models.database import get_analytics_fills, get_venue_pnl_windows
        from src.nadobro.quant.user_analytics import aggregate_user_analytics, our_builder_id

        stats = snapshot.get("stats")
        venue_pnl = get_venue_pnl_windows(user_id, network)
        if isinstance(stats, dict):
            if venue_pnl:
                stats["pnl_windows"] = venue_pnl["pnl_windows"]
                stats["total_pnl"] = venue_pnl["pnl_windows"]["all"]
                stats["wins"] = venue_pnl["wins"]
                stats["losses"] = venue_pnl["losses"]
                decisive = venue_pnl["wins"] + venue_pnl["losses"]
                stats["win_rate"] = (Decimal(venue_pnl["wins"]) / Decimal(decisive) * Decimal(100)) if decisive else Decimal(0)
                stats["realized_source"] = "venue"
            else:
                # No venue windows yet (first sync after deploy, or the read was
                # denied every round): say so rather than show a replayed guess.
                stats["realized_source"] = "pending"

        # Volume / fees must come from the SAME complete ledger. They used to be
        # aggregated from the transient get_matches(limit=200) list, which
        # produced "Volume $0.00" next to "Realized +$16.73" and capped the
        # All-time window at 200 fills.
        if isinstance(stats, dict):
            ledger = get_analytics_fills(user_id, network)
            if ledger:
                analytics = aggregate_user_analytics(
                    ledger, funding, venue_pnl=venue_pnl or None, builder_id=our_builder_id(network),
                )
                stats["analytics"] = analytics
                stats["volume_windows"] = {
                    w: v["total_usd"] for w, v in analytics["nado_volume"].items()
                }
                stats["fees_windows"] = analytics["fees"]
                stats["funding_windows"] = analytics["funding"]
                stats["total_volume"] = analytics["nado_volume"]["all"]["total_usd"]
            else:
                # No ledger rows (fresh account, or the read failed): KEEP the
                # in-memory match aggregate rather than overwriting real volume
                # with $0.00 — zeroing it is the bug this replaced.
                logger.debug(
                    "analytics ledger empty user=%s network=%s — keeping match-derived stats",
                    user_id, network,
                )
    except Exception as exc:  # display-only; never fail the snapshot write
        logger.warning("analytics recompute failed user=%s network=%s: %s", user_id, network, exc)
    execute(
        """
        INSERT INTO sync_log (
          user_id, network, positions_seen, positions_closed, orders_seen,
          orders_cleared, fills_inserted, funding_inserted, duration_ms
        )
        VALUES (%s, %s, %s, 0, %s, 0, %s, %s, %s)
        """,
        (user_id, network, len(positions), len(orders), fills_inserted, funding_inserted, duration_ms),
    )


def _write_positions(
    user_id: int, network: str, positions: list[dict[str, Any]], *, subaccount: str | None = None,
) -> None:
    if subaccount:
        # The user linked another wallet: the old one's open row is not this
        # wallet's position, even when both hold the same product.
        execute(
            """
            UPDATE positions SET closed_at = now(), synced_at = now(), status = 'closed',
                metadata = metadata || '{"closed_by": "wallet_switch"}'::jsonb
            WHERE user_id = %s AND network = %s AND closed_at IS NULL
              AND subaccount IS NOT NULL AND left(lower(subaccount), 42) <> left(lower(%s), 42)
            """,
            (user_id, network, subaccount),
        )
    live_keys = [(int(p.get("product_id") or 0), bool(p.get("isolated"))) for p in positions]
    if live_keys:
        clauses = " OR ".join(["(product_id = %s AND isolated = %s)" for _ in live_keys])
        params: list[Any] = [user_id, network]
        for product_id, isolated in live_keys:
            params.extend([product_id, isolated])
        execute(
            f"""
            UPDATE positions
            SET closed_at = COALESCE(closed_at, now()), synced_at = now(), status = 'closed'
            WHERE user_id = %s
              AND network = %s
              AND closed_at IS NULL
              AND NOT ({clauses})
            """,
            tuple(params),
        )
    else:
        execute(
            """
            UPDATE positions
            SET closed_at = COALESCE(closed_at, now()), synced_at = now(), status = 'closed'
            WHERE user_id = %s AND network = %s AND closed_at IS NULL
            """,
            (user_id, network),
        )

    for pos in positions:
        product_id = int(pos.get("product_id") or 0)
        isolated = bool(pos.get("isolated"))
        pair = str(pos.get("symbol") or pos.get("product_name") or f"ID:{product_id}")
        side = "long" if bool(pos.get("is_long", True)) else "short"
        amount = abs(Decimal(str(pos.get("amount") or 0)))
        leverage = _resolve_leverage(pos)
        execute(
            """
            UPDATE positions
            SET pair = %s, side = %s, size = %s, notional_value = %s,
                avg_entry_price = %s, est_liq_price = %s, est_pnl = %s,
                margin_used = %s, leverage = %s, synced_at = now(), status = 'open'
            WHERE user_id = %s AND network = %s AND product_id = %s
              AND isolated = %s AND closed_at IS NULL
            """,
            (
                pair,
                side,
                str(amount),
                _decimal_or_none(pos.get("notional_value")),
                _decimal_or_none(pos.get("avg_entry_price")),
                _decimal_or_none(pos.get("est_liq_price")),
                _decimal_or_none(pos.get("est_pnl")),
                _decimal_or_none(pos.get("margin_used")),
                leverage,
                user_id,
                network,
                product_id,
                isolated,
            ),
        )
        execute(
            """
            INSERT INTO positions (
              user_id, network, product_id, isolated, pair, side, size,
              notional_value, avg_entry_price, est_liq_price, est_pnl,
              margin_used, leverage, status, opened_at, synced_at
            )
            SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'open', now(), now()
            WHERE NOT EXISTS (
              SELECT 1 FROM positions
              WHERE user_id = %s AND network = %s AND product_id = %s
                AND isolated = %s AND closed_at IS NULL
            )
            """,
            (
                user_id,
                network,
                product_id,
                isolated,
                pair,
                side,
                str(amount),
                _decimal_or_none(pos.get("notional_value")),
                _decimal_or_none(pos.get("avg_entry_price")),
                _decimal_or_none(pos.get("est_liq_price")),
                _decimal_or_none(pos.get("est_pnl")),
                _decimal_or_none(pos.get("margin_used")),
                leverage,
                user_id,
                network,
                product_id,
                isolated,
            ),
        )
    if subaccount and positions:
        execute(
            "UPDATE positions SET subaccount = %s "
            "WHERE user_id = %s AND network = %s AND closed_at IS NULL AND subaccount IS NULL",
            (subaccount, user_id, network),
        )


def _write_open_orders(
    user_id: int, network: str, orders: list[dict[str, Any]], *, product_scope: list[int] | None = None,
) -> None:
    """Upsert the venue's open orders and sweep DB rows the venue no longer
    lists. ``product_scope`` (a SCOPED read, see ``_open_orders_scope_for_user``)
    restricts the sweep to the products that were actually read — the scope
    plus every product a returned order sits on (an isolated child's own
    product). ``None`` is a whole-account read and sweeps every row."""
    sweep_sql = ""
    sweep_params: tuple = ()
    if product_scope is not None:
        swept: set[int] = {int(p) for p in product_scope}
        for o in orders:
            try:
                swept.add(int(o.get("product_id")))
            except (TypeError, ValueError):
                continue
        if not swept:
            # Nothing was read: no row can be swept and there is nothing to upsert.
            return
        sweep_sql = " AND product_id = ANY(%s)"
        sweep_params = (sorted(swept),)
    digests = [str(o.get("digest") or o.get("order_digest") or "") for o in orders if o.get("digest") or o.get("order_digest")]
    if digests:
        placeholders = ", ".join(["%s"] * len(digests))
        execute(
            f"""
            UPDATE open_orders
            SET status = 'cancelled_or_filled', synced_at = now()
            WHERE user_id = %s AND network = %s AND status IN ('open', 'pending', 'armed')
              AND order_digest NOT IN ({placeholders}){sweep_sql}
            """,
            (user_id, network, *digests, *sweep_params),
        )
    elif not orders:
        execute(
            f"""
            UPDATE open_orders
            SET status = 'cancelled_or_filled', synced_at = now()
            WHERE user_id = %s AND network = %s AND status IN ('open', 'pending', 'armed'){sweep_sql}
            """,
            (user_id, network, *sweep_params),
        )
    else:
        logger.warning(
            "portfolio sync saw %s orders without stable digests; skipping stale order sweep user=%s network=%s",
            len(orders),
            user_id,
            network,
        )
    for order in orders:
        digest = str(order.get("digest") or order.get("order_digest") or "")
        if not digest:
            continue
        product_id = order.get("product_id")
        pair = str(order.get("product_name") or order.get("product") or (f"ID:{product_id}" if product_id else ""))
        execute(
            """
            INSERT INTO open_orders (
              user_id, network, product_id, pair, side, order_type, size, price,
              order_digest, status, placed_at, updated_at, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'open', now(), now(), now())
            ON CONFLICT (user_id, network, order_digest)
            DO UPDATE SET product_id = EXCLUDED.product_id, pair = EXCLUDED.pair,
              side = EXCLUDED.side, order_type = EXCLUDED.order_type, size = EXCLUDED.size,
              price = EXCLUDED.price, status = 'open', updated_at = now(), synced_at = now()
            """,
            (
                user_id,
                network,
                product_id,
                pair,
                str(order.get("side") or "").lower() or "unknown",
                str(order.get("type") or order.get("order_type") or "limit").lower(),
                str(abs(Decimal(str(order.get("amount") or order.get("size") or 0)))),
                _decimal_or_none(order.get("price") or order.get("limit_price")),
                digest,
            ),
        )


def record_new_fills(client: Any, user_id: int, network: str, product_id: int) -> bool:
    """Read one market's newest fills and store them now: the sync reads them every few
    minutes, and until then nobody can tell whose a new part of the position is. False =
    they could not be read. Blocking, for a worker thread only."""
    try:
        matches = asyncio.run(client.get_matches(product_ids=[int(product_id)], limit=100))
        if matches is None:
            return False
        _write_matches(int(user_id), network, matches, subaccount=getattr(client, "subaccount_hex", None))
        return True
    except Exception:  # noqa: BLE001 - not read: the caller must not take it for "no new fills"
        logger.warning("newest fills unreadable user=%s network=%s pid=%s", user_id, network, product_id, exc_info=True)
        return False


def _write_matches(
    user_id: int, network: str, matches: list[dict[str, Any]], *, subaccount: str | None = None,
) -> int:
    with _fill_locks.setdefault(int(user_id), threading.Lock()):
        return _store_matches(user_id, network, matches, subaccount=subaccount)


def _store_matches(
    user_id: int, network: str, matches: list[dict[str, Any]], *, subaccount: str | None = None,
) -> int:
    inserted = 0
    table = f"trades_{_network_table_suffix(network)}"
    # Sessions that received a (late-syncing) fill this pass. The stored session
    # totals (Volume/Fees/PnL on the Performance + Share-PnL cards) are written by
    # the finalize rollup at STOP — but a session's CLOSE fills sync AFTER stop, so
    # without re-rolling up here the shareable card would miss the close turnover.
    touched_sessions: set[int] = set()
    # Oldest first (the venue pages newest first): a close is judged against what
    # the run held after everything that happened before it.
    for match in sorted(matches, key=lambda m: _safe_idx(m.get("submission_idx")) or 0):
        submission_idx = match.get("submission_idx")
        if submission_idx is None:
            continue
        order = match.get("order") or {}
        product_id = match.get("product_id") or order.get("product_id") or 0
        digest = str(
            match.get("digest")
            or match.get("order_digest")
            or order.get("digest")
            or order.get("order_digest")
            or ""
        ).strip()
        # One match_orders transaction settles BOTH sides under one submission_idx,
        # so it identifies a fill only together with the user and the order: when
        # two bot users traded with each other, the second one synced used to find
        # the first one's row and lose the fill. A row stored without a digest is
        # the same fill.
        row = query_one(
            f"SELECT id, product_id, builder_id FROM {table} WHERE submission_idx = %s "
            f"AND user_id = %s AND (%s = '' OR order_digest IS NULL OR lower(order_digest) = %s) LIMIT 1",
            (submission_idx, int(user_id), digest.lower(), digest.lower()),
        )
        if row:
            # Already in the ledger. Fill in what the SDK match model used to
            # drop — product (was 0 for every Nado-UI fill), builder id, venue
            # builder fee, venue fill time — so the stamp pass over old history
            # repairs the volume/attribution figures without re-inserting.
            if int(row.get("product_id") or 0) == 0 or row.get("builder_id") is None:
                _stamp_venue_fields_on_row(network, int(row["id"]), match, product_id)
            continue
        base_x18 = _x18_field(match, "base_filled", "base_filled_x18")
        quote_x18 = _x18_field(match, "quote_filled", "quote_filled_x18")
        fee_x18 = _x18_field(match, "fee", "fee_x18")
        # This venue's indexer match has NO per-fill realized PnL field (SDK
        # ``IndexerMatch`` carries only base/quote/fee), so this is ALWAYS "0".
        # It is persisted only for column-shape compatibility — realized PnL is
        # DERIVED downstream from signed cash flow (see get_session_live_metrics);
        # never treat ``realized_pnl_x18`` as authoritative PnL.
        # For the same reason there is no ``is_taker`` to write here: the SDK match
        # model has no maker/taker flag either, so a VENUE-ONLY fill (one with no
        # recorder row) leaves the column at its default. Engine fills get the flag
        # from the executor that placed them (Executor._fill_was_taker), which reads
        # the order type actually sent to the venue — the only place that knows.
        # Do NOT "fix" this by guessing from price-vs-mid at sync time; the book has
        # moved by then. The raw archive HTTP shape may carry is_taker (see
        # venue/nado_archive._parse_match); switching this writer onto that source
        # is the real fix if venue-only rows ever need the flag.
        pnl_x18 = _x18_field(match, "realized_pnl", "realized_pnl_x18")
        base_amount = from_x18(base_x18)
        # HUMAN columns. Rollups + PnL/History cards read fill_size * fill_price
        # (human), NOT the *_x18 columns. A venue-only fill (no recorder row) was
        # inserted with x18 amounts but NULL price, so it counted as $0 volume even
        # once attributed. Derive human size/price/fee from the authoritative venue
        # quote (the notional) so every synced fill contributes real volume.
        base_h = abs(base_amount)
        quote_h = abs(from_x18(quote_x18))
        fee_h = abs(from_x18(fee_x18))
        price_h = (quote_h / base_h) if base_h > 0 else Decimal(0)
        # IndexerMatch carries no product_id/name; recover BOTH from open_orders by
        # digest BEFORE the window fallback so (a) the product-scoped window resolve
        # can match the session's product (product_id=0 never matched → orphaned),
        # and (b) the inserted fill keeps a real product_id + name (not product_id=0,
        # which the per-trade card can't pair).
        recovered_pname = str(match.get("product_name") or "").strip()
        if int(product_id or 0) == 0 and digest:
            try:
                _oo = query_one(
                    "SELECT product_id, pair FROM open_orders "
                    "WHERE order_digest = %s AND COALESCE(product_id, 0) <> 0 LIMIT 1",
                    (digest,),
                )
                if _oo and _oo.get("product_id"):
                    product_id = int(_oo["product_id"])
                    if not recovered_pname and _oo.get("pair"):
                        recovered_pname = str(_oo["pair"])
            # policy: degrade-ok(open_orders product lookup best-effort; later trades/session fallbacks still run)
            except Exception:  # noqa: BLE001 - recovery is best-effort
                pass
        # A market/text-to-trade order fills instantly and leaves open_orders, so
        # its digest is often gone by sync time. Fall back to any prior trades row
        # for the same digest — execute_market_order and the engine recorder both
        # wrote one carrying the real product_id. This keeps text-to-trade fills OUT
        # of the product_id=0 bucket that History (get_paired_trades) excludes.
        inherited_session: int | None = None
        _prior_row_checked = False
        if int(product_id or 0) == 0 and digest:
            _prior_row_checked = True
            try:
                _tr = query_one(
                    f"SELECT product_id, product_name, strategy_session_id FROM {table} "
                    f"WHERE order_digest = %s AND COALESCE(product_id, 0) <> 0 "
                    f"ORDER BY id ASC LIMIT 1",
                    (digest,),
                )
                if _tr:
                    if _tr.get("product_id"):
                        product_id = int(_tr["product_id"])
                        if not recovered_pname and _tr.get("product_name"):
                            recovered_pname = str(_tr["product_name"])
                    if _tr.get("strategy_session_id"):
                        inherited_session = int(_tr["strategy_session_id"])
            # policy: degrade-ok(prior-trades product lookup best-effort; session-product fallback still runs)
            except Exception:  # noqa: BLE001 - recovery is best-effort
                pass
        session_id, source, intent_found, intent_pid, intent_pname = _back_link_intent(digest, network)
        if not intent_found and digest:
            # A limit close the user placed carries no digest tag; its own order
            # row says as much. Without this the time window below took it for an
            # engine fill whose link was lost.
            intent_found = bool(query_one(
                f"SELECT 1 AS hit FROM {table} WHERE order_digest = %s AND user_id = %s "
                f"AND order_type = 'LIMIT_CLOSE' AND source = 'manual' LIMIT 1",
                (digest, int(user_id)),
            ))
        routed, outside = _routed_by_the_bot(match, network), _placed_outside(match, network)
        if int(product_id or 0) == 0 and intent_pid:
            # Close tags carry the product (link_digest_intent): the only
            # product source for an instantly-filled close that never rested
            # in open_orders and has no product-carrying recorder row.
            product_id = int(intent_pid)
            if not recovered_pname and intent_pname:
                recovered_pname = intent_pname
        if session_id is None and not intent_found and digest and not _prior_row_checked:
            # Lazy variant of the prior-row lookup above for fills whose
            # product resolved earlier: only consulted when the intent row is
            # missing, so the common (tagged) path costs no extra query.
            try:
                _tr = query_one(
                    f"SELECT strategy_session_id FROM {table} "
                    f"WHERE order_digest = %s AND strategy_session_id IS NOT NULL "
                    f"ORDER BY id ASC LIMIT 1",
                    (digest,),
                )
                if _tr and _tr.get("strategy_session_id"):
                    inherited_session = int(_tr["strategy_session_id"])
            # policy: degrade-ok(session-inherit lookup best-effort; fill stays unattributed, window fallback still runs)
            except Exception:  # noqa: BLE001 - recovery is best-effort
                pass
        if session_id is None and not intent_found and inherited_session is not None and not outside:
            # No intent row at all (best-effort link lost), but the bot's own
            # recorder row for this digest knows the session. Inherit it and
            # label the fill 'strategy' so the session rollup counts it —
            # otherwise a session flatten orphans as manual/unattributed and
            # its close volume/fees/PnL silently vanish from Performance
            # (prod session #115, 2026-07-09).
            session_id = inherited_session
            source = "strategy"
            intent_found = True
        if session_id is None and not intent_found:
            # Digest back-link missed (NO order_intents row for this fill).
            # Recover attribution by product + time window so the match still
            # counts toward its session's rollup (see _resolve_session_by_window).
            # Gated on intent_found: a fill TAGGED manual (bot manual trade,
            # incl. closes) must never be swallowed into a concurrent session
            # on the same product — that hid it from History (session NOT NULL)
            # while the rollup still excluded it (source manual): invisible
            # everywhere.
            session_id = _resolve_session_by_window(
                user_id, network, product_id, _timestamp_or_now(match.get("timestamp")), subaccount=subaccount,
            )
            if session_id is not None and (outside or _no_trigger_of_the_runs(match, network, session_id)):
                session_id = _session_of_outside_order(
                    match, session_id, user_id, network, product_id, digest, base_amount,
                    _timestamp_or_now(match.get("timestamp")), subaccount=subaccount,
                )
            elif session_id is not None and not routed and _closes_what_others_hold(
                session_id, user_id, network, product_id, base_amount, _timestamp_or_now(match.get("timestamp")),
            ):
                # Tagged, or the ledger would still count what it closed as the user's.
                from src.nadobro.trading.order_intents import link_digest_intent

                link_digest_intent(digest, network, source="manual", product_id=int(product_id), outside=True)
                session_id = None
            if session_id is not None:
                # A window-recovered fill is an engine fill whose placement
                # link was lost (this fallback's documented purpose). Label it
                # source='strategy' so the session rollup — which excludes
                # 'manual' — actually counts it; leaving it 'manual' made the
                # recovery self-defeating (attributed but never totted up).
                source = "strategy"

        # Last-resort product_id: a session-attributed fill whose id is still 0
        # inherits its SESSION's product. This is the stop-close case — the flatten
        # market order fills instantly (digest gone from open_orders) with no prior
        # recorder row, so neither recovery above resolves it — yet it IS the
        # session's own close and must carry the session's product to count.
        if int(product_id or 0) == 0 and session_id:
            try:
                _sp = query_one(
                    "SELECT product_id, product_name FROM strategy_sessions "
                    "WHERE id = %s AND COALESCE(product_id, 0) <> 0 LIMIT 1",
                    (int(session_id),),
                )
                if _sp and _sp.get("product_id"):
                    product_id = int(_sp["product_id"])
                    if not recovered_pname and _sp.get("product_name"):
                        recovered_pname = str(_sp["product_name"])
            # policy: degrade-ok(session-product fallback best-effort; fill may stay product_id=0, excluded from per-trade card)
            except Exception:  # noqa: BLE001 - recovery is best-effort
                pass

        if session_id is not None:
            touched_sessions.add(int(session_id))

        # Every recorder row (``source`` = strategy / manual / copy / vol_stop)
        # is written at fill time carrying human columns and — crucially — a real
        # ``product_id`` (IndexerMatch has none). Enrich the earliest such row for
        # this digest with the authoritative venue x18 PnL/fee instead of inserting
        # a duplicate, so the row stays canonical, the match is counted once, and
        # it KEEPS ITS SOURCE (the UPDATE never rewrites ``source``).
        #
        # The source restriction is deliberately absent: it used to be
        # ``source IN ('strategy','manual')``, which skipped ``copy`` (and
        # ``vol_stop``) recorder rows — so a copied fill's venue match inserted a
        # NEW ``source='manual'`` duplicate that then LEAKED into the History tab
        # (which is manual-only) and double-counted. Matching any prior recorder
        # row by digest fixes the leak AND the duplicate.
        #
        # The bot's synthetic account-wide ``MARKET_CLOSE`` rows are still EXCLUDED
        # (``NOT ILIKE '%close%'``) so an oversized close never acquires a
        # submission_idx and pollutes the ledger.
        if digest:
            recorder_row = query_one(
                f"SELECT id, fill_size FROM {table} "
                f"WHERE order_digest = %s AND user_id = %s "
                f"AND submission_idx IS NULL AND COALESCE(order_type, '') NOT ILIKE '%%close%%' "
                f"ORDER BY id ASC LIMIT 1",
                (digest, int(user_id)),
            )
            if recorder_row:
                # FILL-PRICE-CONSISTENCY: the venue quote is authoritative. If the
                # recorder's own size/price disagree materially with it, that row
                # was priced off a requested/partial size — log it so the source
                # is visible instead of silently shipping a phantom price.
                _rec_size = abs(float(recorder_row.get("fill_size") or 0) or 0.0)
                if _rec_size > 0 and float(base_h) > 0:
                    _skew = abs(_rec_size - float(base_h)) / float(base_h)
                    if _skew > 0.02:
                        logger.warning(
                            "FILL-PRICE-CONSISTENCY user=%s pid=%s submission_idx=%s "
                            "recorder fill_size=%.8f vs venue base=%.8f (%.1f%% skew) "
                            "— human columns resynced to the venue quote "
                            "(price %.2f)",
                            user_id, product_id, submission_idx, _rec_size,
                            float(base_h), _skew * 100.0, float(price_h),
                        )
                if not _store_fill(
                    f"""
                    UPDATE {table} SET
                      submission_idx = %s,
                      -- This branch is reached ONLY when a bot recorder row
                      -- exists for the digest (submission_idx IS NULL, not a
                      -- close) — and ONLY bot paths (engine_persistence /
                      -- trade_service / copy_service) ever write recorder rows;
                      -- a Nado-UI trade only ever fresh-inserts. So reaching
                      -- here is itself proof the fill was routed through
                      -- Nadobro. The recorder rows omit via_nadobro (=> NULL),
                      -- so without this the enriched fill counts in Nado Vol but
                      -- NOT Nadobro Vol. COALESCE keeps it idempotent; TRUE is a
                      -- literal so the positional params below don't shift.
                      via_nadobro = COALESCE(via_nadobro, TRUE),
                      realized_pnl_x18 = %s,
                      fee_x18 = %s,
                      base_filled_x18 = %s,
                      quote_filled_x18 = %s,
                      isolated = %s,
                      strategy_session_id = COALESCE(strategy_session_id, %s),
                      -- Sync the HUMAN columns to the authoritative venue quote.
                      -- These MUST track the x18 columns being overwritten just
                      -- above: the old code only backfilled them when they were
                      -- ZERO, so a recorder row that already carried its
                      -- REQUESTED/partial size kept it while base/quote_x18
                      -- became the venue's real (larger) fill. The row then
                      -- disagreed with itself and fill_price stayed at
                      -- quote / requested_size — e.g. 250.18 / 0.00265 = 94,408
                      -- while BTC was 63.6k (~1.49x). That phantom price made a
                      -- grid session book a huge fake profit and the session
                      -- take-profit rail stopped the bot at a real $0.68
                      -- (sessions 164 + 159, 2026-07-28).
                      -- fill_fee follows for the SAME reason (audit follow-up):
                      -- fee_x18 above is overwritten unconditionally, so leaving
                      -- fill_fee at a submit-time estimate for the FULL requested
                      -- size left the row contradicting itself again, and every
                      -- later match inserted its own fee row on top — an
                      -- over-counted fee. Fees are netted into the session SL/TP
                      -- rail, so an inflated fee stops a run early: the same
                      -- failure mode as the phantom price.
                      fill_size = CASE WHEN %s > 0 THEN %s ELSE fill_size END,
                      fill_price = CASE WHEN %s > 0 THEN %s ELSE fill_price END,
                      price = CASE WHEN %s > 0 THEN %s ELSE price END,
                      fill_fee = CASE WHEN %s > 0 THEN %s ELSE fill_fee END,
                      -- A venue match proves the order filled. With nobody
                      -- polling the order any more the row stayed 'pending'
                      -- (or falsely 'cancelled'), which no total counts.
                      status = CASE WHEN COALESCE(status, 'pending') NOT IN ('pending', 'cancelled') THEN status
                                    WHEN %s >= ABS(size) * 0.999999 THEN 'filled' ELSE 'partially_filled' END,
                      filled_at = COALESCE(filled_at, %s)
                    WHERE id = %s
                    """,
                    (
                        submission_idx, pnl_x18, fee_x18, base_x18, quote_x18,
                        bool(match.get("isolated")), session_id,
                        float(base_h), float(base_h),
                        float(price_h), float(price_h),
                        float(price_h), float(price_h),
                        float(fee_h), float(fee_h),
                        float(base_h), _timestamp_or_now(match.get("timestamp")),
                        recorder_row["id"],
                    ),
                ):
                    continue
                inserted += 1
                _maybe_increment_session_win_loss(session_id, pnl_x18)
                continue

        # product_id + name were already recovered from open_orders above (used for
        # the window fallback too); reuse them here so the inserted fill is
        # attributable to a product instead of the product_id=0 bucket.
        insert_pid = int(product_id or 0)
        insert_pname = recovered_pname
        # Resolve the real catalog name when we have a product id but no name —
        # otherwise the row stores "ID:5" and every downstream surface (History,
        # HOWL top pairs, the Share PnL card) shows the raw id instead of the pair.
        if (not insert_pname) and insert_pid > 0:
            try:
                from src.nadobro.config import get_product_name as _gpn

                resolved = _gpn(insert_pid, network=network)
                if resolved and not str(resolved).startswith("ID:"):
                    insert_pname = resolved
            except Exception:  # policy: degrade-ok(name resolution best-effort)
                pass
        insert_pname = insert_pname or f"ID:{insert_pid}"

        # Venue-only fill (no bot recorder row to enrich): source the real
        # leverage from the positions table written earlier this pass, so the
        # History round-trip + Type A PnL card show the true "Nx" instead of the
        # ``leverage DEFAULT 1.0`` a bare INSERT would take. None => leave it
        # NULL (unknown) rather than a misleading 1x.
        fill_leverage = _fill_leverage_from_positions(
            int(user_id), network, insert_pid, bool(match.get("isolated"))
        )
        # Fill dedup by digest (prod 2026-09-03, session 312). A manual/strategy
        # CLOSE is recorded immediately by _record_close_in_db with the digest but
        # NO submission_idx (it carries our realized-PnL attribution, which the
        # venue omits per fill). The venue match for the SAME fill then arrives
        # with a submission_idx; keyed only on submission_idx it was inserted as a
        # SECOND row -> the close volume was double-counted (session 312: rows
        # 6576 manual + 6577 venue, same digest 0xc15a6c2f..., +0.0184 phantom
        # base). Reconcile the placeholder with the venue's authoritative amounts +
        # submission_idx (KEEPING its realized_pnl) instead of inserting a
        # duplicate. Single-fill closes (the common case) dedup exactly; a
        # partially-filled close reconciles its first match and inserts the rest.
        if digest:
            _placeholder = query_one(
                f"SELECT id, size, order_type FROM {table} WHERE user_id = %s "
                f"AND order_digest = %s AND submission_idx IS NULL ORDER BY id DESC LIMIT 1",
                (int(user_id), digest),
            )
            if _placeholder:
                # The placeholder says source='manual' whoever closed, and the
                # session rollup skips 'manual': absorbing the venue fill into it
                # hid the close from its own session.
                booked_session = _session_of_close(
                    user_id, network, insert_pid, digest,
                    order_base=(1 if base_amount >= 0 else -1) * abs(Decimal(str(_placeholder.get("size") or 0))),
                    # Only what filled counts for an order that rested: the run may
                    # have traded since it was placed, and reduce-only caps the fill.
                    filled_base=base_amount if _placeholder.get("order_type") == "LIMIT_CLOSE" else None,
                    tagged_session=session_id, source=source, intent_found=intent_found,
                    ts=_timestamp_or_now(match.get("timestamp")), subaccount=subaccount,
                )
                booked_source = None
                if booked_session is not None:
                    session_id = booked_session
                    booked_source = source = source if source != "manual" else "strategy"
                if not _store_fill(
                    f"""
                    UPDATE {table}
                    SET submission_idx = %s, fill_fee = %s, fee_x18 = %s,
                        base_filled_x18 = %s, quote_filled_x18 = %s,
                        -- The placeholder holds the REQUESTED size; the other
                        -- parts of the same close arrive as rows of their own.
                        fill_size = CASE WHEN %s > 0 THEN %s ELSE fill_size END,
                        fill_price = CASE WHEN %s > 0 THEN %s ELSE fill_price END,
                        source = COALESCE(%s, source),
                        -- As above: a limit close can still say 'pending' here.
                        status = CASE WHEN COALESCE(status, 'pending') NOT IN ('pending', 'cancelled') THEN status
                                      WHEN %s >= ABS(size) * 0.999999 THEN 'closed' ELSE 'partially_filled' END,
                        product_id = COALESCE(NULLIF(product_id, 0), %s),
                        product_name = COALESCE(NULLIF(product_name, ''), %s),
                        strategy_session_id = COALESCE(strategy_session_id, %s)
                    WHERE id = %s
                    """,
                    (submission_idx, f"{fee_h:f}", fee_x18, base_x18, quote_x18,
                     float(base_h), float(base_h), float(price_h), float(price_h), booked_source,
                     float(base_h), insert_pid, insert_pname, session_id, _placeholder["id"]),
                ):
                    continue
                _stamp_venue_fields_on_row(network, int(_placeholder["id"]), match, insert_pid)
                if session_id:
                    touched_sessions.add(int(session_id))
                continue

        if digest and source == "manual" and intent_found and _is_first_fill_of_reduce_only(table, user_id, digest):
            # A take profit rests without a row of its own, so its size is not known.
            booked_session = _session_of_close(
                user_id, network, insert_pid, digest, order_base=None, filled_base=base_amount,
                tagged_session=session_id, source=source, intent_found=intent_found,
                ts=_timestamp_or_now(match.get("timestamp")), subaccount=subaccount,
            )
            if booked_session is not None:
                session_id, source = booked_session, "strategy"
                touched_sessions.add(booked_session)

        if not _store_fill(
            f"""
            INSERT INTO {table} (
              user_id, product_id, product_name, order_type, side, size,
              fill_size, price, fill_price, fill_fee, status,
              submission_idx, isolated, realized_pnl_x18, fee_x18, base_filled_x18, quote_filled_x18,
              order_digest, strategy_session_id, source, via_nadobro,
              filled_at, created_at, builder_id, builder_fee_x18, leverage
            )
            VALUES (%s, %s, %s, 'match', %s, %s, %s, %s, %s, %s, 'filled', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s)
            """,
            (
                user_id,
                insert_pid,
                insert_pname,
                "long" if base_amount >= 0 else "short",
                str(abs(base_amount)),
                # Human columns so this venue-only fill contributes real volume/fees
                # (rollups read fill_size * fill_price, not the x18 columns). Use
                # fixed-point (:f) so a value like 100/1.25 is stored "80", not "8E+1".
                f"{base_h:f}",
                f"{price_h:f}",
                f"{price_h:f}",
                f"{fee_h:f}",
                submission_idx,
                bool(match.get("isolated")),
                pnl_x18,
                fee_x18,
                base_x18,
                quote_x18,
                digest or None,
                session_id,
                # A Desk trade is the user's own: History lists it with theirs.
                "manual" if source == "desk" else source,
                # Analytics attribution: Nadobro placed the order. Its builder id
                # says so when known, else its digest in order_intents (where an
                # order placed outside gets a tag too, saying whose it is).
                # `source` cannot carry this — unlinked venue fills default to
                # 'manual', conflating bot trades with Nado-UI trades.
                routed or (bool(intent_found) and not outside),
                _timestamp_or_now(match.get("timestamp")),
                # Venue routing signal (2026-09-16): the builder id from the
                # order appendix and the venue builder fee. NULL when the match
                # came without an order/appendix (legacy SDK shape).
                _builder_id_of(match),
                _x18_or_none(match, "builder_fee", "builder_fee_x18"),
                # Kept LAST so the existing positional params keep their indices
                # (nado_sync tests assert by position, leverage at [-1]). Real
                # venue leverage from the positions table, or NULL when unknown.
                fill_leverage,
            ),
        ):
            continue
        inserted += 1
        _maybe_increment_session_win_loss(session_id, pnl_x18)

    if subaccount:
        _stamp_fill_wallet(user_id, network, matches, subaccount)

    # Re-roll up any session that got a fill this pass so its STORED totals
    # (Volume/Fees/PnL/counts) reflect late-syncing fills — crucially the close
    # turnover, which lands after the finalize rollup ran at stop. Off the event
    # loop (this runs in a worker thread) and idempotent (recomputed from trades).
    for _sid in touched_sessions:
        try:
            from src.nadobro.models.database import (
                rollup_engine_session_pnl_funding,
                rollup_session_from_trades,
            )

            rollup_session_from_trades(_sid, network)
            # Realized PnL / funding are derived (venue reports no per-fill PnL);
            # must run AFTER rollup_session_from_trades. GATE to engine strategies
            # (this fn is not self-gating — the caller must, or a legacy session's
            # PnL gets overwritten).
            _srow = query_one("SELECT strategy FROM strategy_sessions WHERE id = %s", (_sid,))
            _strat = str((_srow or {}).get("strategy") or "").lower()
            from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES
            # A copy's fills carry no result of their own either: without this, the fill of
            # its last close set the result on its PnL card to zero.
            if _strat in (*ENGINE_MAPPED_STRATEGIES, "copy"):
                rollup_engine_session_pnl_funding(_sid, network)
        except Exception:  # noqa: BLE001 - re-rollup is best-effort, never break sync
            logger.debug("post-sync session re-rollup failed sid=%s", _sid, exc_info=True)
    return inserted


def _store_fill(sql: str, params: tuple) -> bool:
    """Write one fill; ``False`` when a unique index already holds it.

    One refused row must not abort the sync. It happens when the per-user dedupe
    index could not be built at boot (db.init_db) and the old one, which allows a
    ``submission_idx`` once across all users, still stands."""
    try:
        execute(sql, params)
        return True
    except Exception as exc:
        if getattr(exc, "pgcode", None) != "23505":  # unique_violation
            raise
        logger.warning("fill not stored, a unique index already holds it: %s", exc)
        return False


def _routed_by_the_bot(match: dict[str, Any], network: str) -> bool:
    """Whether the order itself carries our builder id: the bot placed it, tag or no tag."""
    from src.nadobro.quant.user_analytics import our_builder_id

    ours = our_builder_id(network)
    return ours is not None and _builder_id_of(match) == ours


def _appendix_of(match: dict[str, Any]) -> int | None:
    """The signed flags of the order behind a fill; None when missing or unreadable."""
    try:
        return int(str((match.get("order") or {})["appendix"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def _placed_outside(match: dict[str, Any], network: str) -> bool:
    """Whether an order is PROVEN not to be the bot's: it was signed without our builder id,
    which ``NadoClient`` puts in every order. A price trigger without one can be a rung or
    a stop of a version that left it out (or a stop placed while the setting was bad), so
    it proves nothing here (see ``_no_trigger_of_the_runs``); nor does a missing appendix,
    or a network where we have no builder id (testnet)."""
    from src.nadobro.quant.user_analytics import our_builder_id

    ours, appendix = our_builder_id(network), _appendix_of(match)
    if ours is None or appendix is None:
        return False
    builder, trigger = (appendix >> 48) & 0xFFFF, (appendix >> 12) & 3
    return builder != ours and not (builder == 0 and trigger == 1)


def _no_trigger_of_the_runs(match: dict[str, Any], network: str, session_id: int) -> bool:
    """Whether an untagged price trigger is to be judged by what it closed, like any order
    from the Nado site: it can only close (a take profit or stop the user set there for the
    whole position), or the run beside it has no trigger ladder that could have opened it,
    or none that opens without our builder id."""
    from src.nadobro.quant.user_analytics import our_builder_id

    appendix = _appendix_of(match)
    if appendix is None or (appendix >> 12) & 3 != 1 or _routed_by_the_bot(match, network):
        return False
    if (appendix >> 11) & 1:
        return True
    run = query_one(
        "SELECT strategy, config_snapshot->>'triggers_carry_builder' AS marked, "
        "EXTRACT(EPOCH FROM started_at) AS started FROM strategy_sessions WHERE id = %s", (int(session_id),)) or {}
    if str(run.get("strategy") or "rgrid").lower() not in ("rgrid", "dgrid"):
        return True
    # A rung an older version left behind can fill for up to 7 days, also beside a later
    # run: only an order signed after this run started is certain not to be one.
    signed = _signed_at(match)
    return bool(run.get("marked") == "true" and our_builder_id(network) is not None
                and signed is not None and signed >= float(run["started"]))


def _signed_at(match: dict[str, Any]) -> float | None:
    """When the bot would have signed this order: its nonce holds the time until which the
    venue takes it, 90 seconds later. None when missing or unreadable."""
    try:
        return (int(str(match["order"]["nonce"])) >> 20) / 1000 - 90
    except (KeyError, TypeError, ValueError):
        return None


def _session_of_outside_order(
    match: dict[str, Any], session_id: int, user_id: int, network: str, product_id: int, digest: str,
    base: Decimal, ts: Any, *, subaccount: str | None,
) -> int | None:
    """Whose an order not known to be the bot's is, while a run trades its market: the run's
    session when it closes what the run holds (that result is the run's), else None, the
    user's own position. Decided on its first fill and kept as a tag, so that the ledger,
    the result, Stop, every close and the later fills read one answer.

    The size of the ORDER decides: the first part of a 0.5 sale beside a run of 0.08 can
    be as small as a close of the run's."""
    from src.nadobro.models.database import get_run_and_other_base_at
    from src.nadobro.trading.order_intents import link_digest_intent

    try:
        run, other = get_run_and_other_base_at(int(session_id), int(user_id), network, int(product_id), at=ts)
    except Exception:  # policy: degrade-ok(unknown holding: counted in the run, and without a tag never sold)
        logger.warning("holdings beside session %s unreadable", session_id, exc_info=True)
        return session_id
    order = base
    try:
        amount = from_x18(match["order"]["amount"])
        order = amount if amount * base > 0 else base
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pass
    reduce_only, held = bool((_appendix_of(match) or 0) >> 11 & 1), run + other
    if reduce_only and held * order < 0:
        order = max(order, -held) if order < 0 else min(order, -held)      # it cannot do more
    # Exactly the whole position: the run's part ends too, however small it is beside theirs.
    ends_both = other * order < 0 and abs(order) > abs(other) and abs(order + held) <= abs(order) / 10 ** 6
    # One that adds to the account's position closes nothing, whatever its size.
    if not ends_both and held * order <= 0 and not (other * order < 0 and abs(order) <= abs(other) * Decimal("1.01")):
        closed = _session_of_close(
            user_id, network, product_id, digest, order_base=order, filled_base=base if reduce_only else None,
            tagged_session=None, source="manual", intent_found=True, ts=ts, subaccount=subaccount,
        )
        if closed is not None:
            return closed
        # Larger than what the user holds: either it closes the run's part as well, or it
        # turns the user's own position around.
        ends_both = other * order < 0 and (reduce_only or abs(order + held) <= abs(order) / 100)
    link_digest_intent(
        digest, network, source="manual", product_id=int(product_id), reduce_only=ends_both, outside=True)
    return None


def _closes_what_others_hold(
    session_id: int, user_id: int, network: str, product_id: int, base: Decimal, ts: Any,
) -> bool:
    """Whether a fill of an order the bot knows nothing about takes down the position the
    account holds beside a run: the user closing their own one on the Nado site. Booked to
    the run it was a profit or an opposite position the run never had, and its SL was blind."""
    from src.nadobro.models.database import get_run_and_other_base_at

    try:
        other = get_run_and_other_base_at(int(session_id), int(user_id), network, int(product_id), at=ts)[1]
    except Exception:  # policy: degrade-ok(unknown holding: attributed by its time, as before)
        logger.warning("holdings beside session %s unreadable", session_id, exc_info=True)
        return False
    return other * base < 0 and abs(base) <= abs(other) * Decimal("1.01")


def _is_first_fill_of_reduce_only(table: str, user_id: int, digest: str) -> bool:
    """Whether an order can only close and none of its fills is stored yet: the first
    one decides whose close it is, and the others follow it."""
    return bool(query_one(
        f"""
        SELECT 1 AS hit FROM order_intents oi
         WHERE oi.order_digest = %s AND oi.value->>'reduce_only' = 'true'
           AND NOT EXISTS (SELECT 1 FROM {table} t WHERE t.order_digest = oi.order_digest AND t.user_id = %s)
         LIMIT 1
        """,
        (digest, int(user_id)),
    ))


def _session_of_close(
    user_id: int, network: str, product_id: int, digest: str, *, order_base: Decimal | None,
    filled_base: Decimal | None = None, tagged_session: int | None, source: str, intent_found: bool,
    ts: Any, subaccount: str | None,
) -> int | None:
    """The session a close order must be booked to, or ``None`` to leave it manual.

    Either the run's own flatten (its digest is tagged with the session), or the
    user closing by hand what a live run holds: that loss is the run's, and
    without it the SL rail hands the run its whole loss budget back and prices
    every later fill against inventory that is gone.

    ``order_base``: the size of the whole order, ``None`` when it is not known. What
    the user holds of their own comes from the order tags, as in ``live_session``:
    were the two to disagree, the run's position would pass for the user's.
    """
    from src.nadobro.models.database import FILL_TIME_SKEW_SECONDS, get_run_and_other_base_at

    by_hand = tagged_session is None and source == "manual" and intent_found
    if by_hand:
        session_id = _resolve_session_by_window(user_id, network, product_id, ts, subaccount=subaccount)
    else:
        session_id = tagged_session if source != "manual" else None
    if session_id is None:
        return None
    # What the run held when the close filled. Venue fill times are whole seconds, and
    # the engine stamps its own fills when it sees them: one that filled just before
    # the close can carry a later time, so look again with that slack.
    moments = [ts + timedelta(seconds=s) for s in (1, FILL_TIME_SKEW_SECONDS)] if by_hand else [None]
    try:
        lot = Decimal(0)
        if by_hand:
            from src.nadobro.trading.live_session import foreign_base_before

            lot = Decimal(str(foreign_base_before(session_id, user_id, network, product_id, digest, at=ts)))
        theirs = any(
            _close_is_the_runs(
                *get_run_and_other_base_at(int(session_id), int(user_id), network, int(product_id), at=at),
                order_base, filled_base=filled_base, by_hand=by_hand, lot=lot,
            ) for at in moments
        )
    except Exception:  # policy: degrade-ok(unknown holding: the close stays manual, as recorded)
        logger.warning("session holding unreadable sid=%s: close %s left as manual", session_id, digest, exc_info=True)
        return None
    if not theirs:
        return None
    if by_hand:
        # Later parts of the same order must follow the first one.
        from src.nadobro.trading.order_intents import link_digest_intent

        link_digest_intent(
            digest, network, source="strategy", strategy_session_id=int(session_id), product_id=int(product_id),
        )
    return int(session_id)


def _close_is_the_runs(
    run: Decimal, other: Decimal, order_base: Decimal | None, *, filled_base: Decimal | None, by_hand: bool,
    lot: Decimal = Decimal(0),
) -> bool:
    """Whether a signed close reduces the ``run``'s own position (1% tolerance).

    Never when it is larger: a whole-account flatten must not land on a run that
    held a fraction of it. A close by hand is ambiguous while the account holds
    more on the same side (``other``), so there it must equal the run's position, and
    be more than the user's own orders opened there (``lot``): a close goes to those first.
    With nothing beside the run every reducing close is the run's, in parts too.
    ``other`` on the opposite side is closes that were left manual: the run's
    recorded position is already smaller by that much.
    """
    def share(close: Decimal, held: Decimal) -> Decimal:
        """Part of ``held`` the close takes down; 0 when it does not reduce it."""
        return -close / held if held and (held > 0) == (run > 0) and (close > 0) != (held > 0) else Decimal(0)

    most = Decimal("1.01")
    closed = order_base if filled_base is None else filled_base
    if closed is None:
        return False
    if not by_hand:
        return 0 < share(order_base or closed, run) <= most
    if order_base is not None and share(order_base, run) >= Decimal("0.99"):
        if abs(order_base) <= abs(lot) * most and (lot > 0) == (run > 0):
            return False
        if share(order_base, run) <= most:
            return True
    alone = all(abs(held) <= abs(run) / 100 or (held > 0) != (run > 0) for held in (other, lot))
    return alone and 0 < share(closed, run + other) <= most


def _stamp_fill_wallet(user_id: int, network: str, matches: list[dict[str, Any]], subaccount: str) -> None:
    """Record which wallet these fills belong to (rows that have none yet)."""
    idxs = [str(m["submission_idx"]) for m in matches if _safe_idx(m.get("submission_idx")) is not None]
    if idxs:
        execute(
            f"UPDATE trades_{_network_table_suffix(network)} SET subaccount = %s "
            f"WHERE user_id = %s AND subaccount IS NULL AND submission_idx = ANY(%s::numeric[])",
            (str(subaccount).lower(), int(user_id), idxs),
        )


def _builder_id_of(match: dict[str, Any]) -> int | None:
    raw = match.get("builder_id")
    if raw is None:
        order = match.get("order") or {}
        if isinstance(order, dict) and order.get("appendix") is not None:
            from src.nadobro.venue.nado_archive import builder_id_from_appendix
            return builder_id_from_appendix(order.get("appendix"))
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _x18_or_none(match: dict[str, Any], human_key: str, x18_key: str) -> str | None:
    if match.get(human_key) is None and match.get(x18_key) is None:
        return None
    try:
        return _x18_field(match, human_key, x18_key)
    except Exception:  # policy: degrade-ok(a malformed fee leaves the column NULL)
        return None


def _stamp_venue_fields_on_row(network: str, row_id: int, match: dict[str, Any], product_id: Any) -> None:
    """Best-effort write of the venue-authoritative fields onto an existing fill."""
    try:
        from src.nadobro.models.database import stamp_fill_venue_fields

        pid = int(product_id or 0) or None
        ts = match.get("timestamp")
        stamp_fill_venue_fields(
            network, int(row_id),
            product_id=pid,
            builder_id=_builder_id_of(match),
            builder_fee_x18=_x18_or_none(match, "builder_fee", "builder_fee_x18"),
            filled_at=_timestamp_or_now(ts) if ts is not None else None,
        )
    except Exception:  # policy: degrade-ok(stamping is best-effort; the next sync retries)
        logger.debug("venue field stamp failed row=%s", row_id, exc_info=True)


def _maybe_increment_session_win_loss(session_id: int | None, pnl_x18: str) -> None:
    """Bump ``strategy_sessions.win_count`` / ``loss_count`` on decisive closes.

    The performance cards read these counters directly. We increment here
    when a venue-sync fill arrives with a back-linked ``strategy_session_id``
    and a non-zero realized PnL — belt-and-suspenders alongside the
    session-end rollup in ``bot_runtime._finalize_session``.
    """
    if not session_id:
        return
    try:
        pnl = float(from_x18(pnl_x18))
    except Exception:
        return
    if abs(pnl) <= 1e-9:
        return
    column = "win_count" if pnl > 0 else "loss_count"
    try:
        execute(
            f"UPDATE strategy_sessions SET {column} = {column} + 1 WHERE id = %s",
            (int(session_id),),
        )
    except Exception:
        logger.debug("session win/loss increment failed session=%s", session_id, exc_info=True)


def _back_link_intent(
    digest: str, network: str
) -> tuple[int | None, str, bool, int | None, str | None]:
    """Resolve ``(strategy_session_id, source, intent_found, product_id,
    product_name)`` from order_intents.

    Strategies, the engine adapter, and the close paths write to
    ``order_intents`` with ``value`` JSONB carrying ``strategy_session_id``
    and ``source``. Venue-sync fills only arrive with an ``order_digest``;
    this lookup re-attaches the tags so per-session rollups and History
    (source=manual) filtering work. Returns ``(None, "manual", False)`` when
    no intent is found.

    ``intent_found`` distinguishes "this digest has no tag at all" (an engine
    fill whose placement link failed, or external venue activity — the window
    fallback may recover it) from "this digest is TAGGED manual with no
    session" (a genuine bot manual trade — the window fallback must NOT
    swallow it into a concurrent session on the same product, or the fill
    vanishes from History while staying excluded from the session rollup).

    Execution-mode safety: the resolved ``strategy_session_id`` is dropped
    if it doesn't belong to the same ``network`` as the incoming fill, so a
    testnet fill never links to a mainnet session (or vice-versa).
    """
    if not digest:
        return None, "manual", False, None, None
    try:
        intent = query_one(
            "SELECT value FROM order_intents WHERE order_digest = %s ORDER BY updated_at DESC NULLS LAST LIMIT 1",
            (digest,),
        )
    except Exception:
        logger.debug("intent back-link query failed digest=%s", digest, exc_info=True)
        return None, "manual", False, None, None
    if not intent:
        return None, "manual", False, None, None
    value = intent.get("value") or {}
    if isinstance(value, str):
        try:
            import json

            value = json.loads(value)
        except Exception:
            value = {}
    if not isinstance(value, dict):
        return None, "manual", True, None, None
    raw_session = value.get("strategy_session_id")
    session_id: int | None
    try:
        session_id = int(raw_session) if raw_session is not None else None
    except (TypeError, ValueError):
        session_id = None
    source = str(value.get("source") or "manual") or "manual"
    # Product identity stored by link_digest_intent (close paths pass it): the
    # only reliable product source for an instantly-filled close whose digest
    # never rested in open_orders.
    try:
        intent_pid = int(value.get("product_id") or 0) or None
    except (TypeError, ValueError):
        intent_pid = None
    intent_pname = str(value.get("product_name") or "").strip() or None
    if session_id is not None:
        try:
            session_row = query_one(
                "SELECT network FROM strategy_sessions WHERE id = %s",
                (int(session_id),),
            )
        except Exception:
            session_row = None
        if not session_row or _normalize_network(session_row.get("network")) != _normalize_network(network):
            logger.debug(
                "back-link dropped: session=%s network=%s != fill network=%s",
                session_id,
                session_row.get("network") if session_row else None,
                network,
            )
            return None, source, True, intent_pid, intent_pname
    return session_id, source, True, intent_pid, intent_pname


def _resolve_session_by_window(
    user_id: int, network: str, product_id: Any, ts: Any, *, subaccount: str | None = None,
) -> int | None:
    """Fallback session attribution when the digest back-link misses: find the
    user's strategy session on this product whose window contains the fill.

    The digest path (``_back_link_intent``) depends on the engine having written
    an ``order_intents`` row for the order; engine fills that never got one land
    untagged and silently vanish from per-session rollups. Attributing by
    product + time window recovers them. Scoped to the fill's own ``network`` and
    ``product_id`` so it can't cross-link, and to the fill's wallet
    (``subaccount``) when known: another wallet's past trades are not this run's.
    A session whose wallet is unknown only takes fills of the last day.
    """
    wallet_sql, wallet_params = "", ()
    if subaccount:
        wallet_sql = (
            "AND (left(lower(subaccount), 42) = left(lower(%s), 42) "
            "OR (subaccount IS NULL AND %s > now() - interval '1 day'))"
        )
        wallet_params = (str(subaccount), ts)
    try:
        pid = int(product_id)
    except (TypeError, ValueError):
        return None
    if ts is None:
        return None
    try:
        row = query_one(
            f"""
            SELECT id FROM strategy_sessions
            WHERE user_id = %s AND network = %s AND product_id = %s
              AND started_at <= %s
              AND (stopped_at IS NULL OR stopped_at >= %s)
              {wallet_sql}
            ORDER BY started_at DESC
            LIMIT 1
            """,
            (int(user_id), _normalize_network(network), pid, ts, ts, *wallet_params),
        )
    except Exception:
        logger.debug("window session resolve failed pid=%s", product_id, exc_info=True)
        return None
    if row and row.get("id") is not None:
        return int(row["id"])

    # DN sessions store the perp product id on strategy_sessions, but a missed
    # digest link can be a SPOT-leg fill. Recover those by matching the fill pid
    # against the session's resolved spot/perp pair.
    try:
        sessions = query_all(
            f"""
            SELECT id, product_name FROM strategy_sessions
            WHERE user_id = %s AND network = %s AND strategy = 'dn'
              AND started_at <= %s
              AND (stopped_at IS NULL OR stopped_at >= %s)
              {wallet_sql}
            ORDER BY started_at DESC
            LIMIT 20
            """,
            (int(user_id), _normalize_network(network), ts, ts, *wallet_params),
        )
    except Exception:
        logger.debug("dn window session resolve failed pid=%s", product_id, exc_info=True)
        return None
    if not sessions:
        return None
    try:
        from src.nadobro.venue.product_catalog import get_dn_pair

        for sess in sessions:
            product = str(sess.get("product_name") or "").strip()
            candidates = [product]
            if "-" in product:
                candidates.append(product.split("-", 1)[0])
            for candidate in candidates:
                if not candidate:
                    continue
                dn_pair = get_dn_pair(candidate, network=network) or {}
                pair_ids = {dn_pair.get("spot_product_id"), dn_pair.get("perp_product_id")}
                if pid in {int(v) for v in pair_ids if v is not None}:
                    return int(sess["id"])
    except Exception:
        logger.debug("dn product-pair session resolve failed pid=%s", product_id, exc_info=True)
    return None


def _write_funding(user_id: int, network: str, payments: list[dict[str, Any]]) -> int:
    inserted = 0
    paid: list[tuple[int, datetime]] = []
    table = f"funding_payments_{_network_table_suffix(network)}"
    for payment in payments:
        if str(payment.get("type") or "funding") != "funding":
            continue
        product_id = int(payment.get("product_id") or 0)
        paid_at = _timestamp_or_now(payment.get("timestamp"))
        amount_x18 = _x18_field(payment, "amount", "amount_x18")
        row = query_one(
            f"SELECT id FROM {table} WHERE user_id = %s AND product_id = %s AND paid_at = %s AND amount_x18 = %s LIMIT 1",
            (user_id, product_id, paid_at, amount_x18),
        )
        if row:
            continue
        execute(
            f"""
            INSERT INTO {table} (
              user_id, product_id, amount_x18, balance_amount_x18,
              rate_x18, oracle_price_x18, paid_at, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, now())
            """,
            (
                user_id,
                product_id,
                amount_x18,
                payment.get("balance_amount") or payment.get("balance_amount_x18"),
                payment.get("rate_x18"),
                payment.get("oracle_price_x18"),
                paid_at,
            ),
        )
        inserted += 1
        paid.append((product_id, paid_at))
    if paid:
        _count_funding_in_runs(user_id, network, paid)
    return inserted


def _count_funding_in_runs(user_id: int, network: str, paid: list[tuple[int, datetime]]) -> None:
    """Bring the runs that newly stored payments belong to up to date at once: their SL
    and TP are judged after funding, and one that just ended reports it."""
    from src.nadobro.models.database import rollup_engine_session_pnl_funding
    from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

    try:
        runs = query_all(
            """
            SELECT id, product_id, started_at, stopped_at FROM strategy_sessions
            WHERE user_id = %s AND network = %s AND strategy = ANY(%s) AND product_id = ANY(%s)
              AND (stopped_at IS NULL OR stopped_at >= now() - interval '1 hour')
            """,
            (user_id, network, list(ENGINE_MAPPED_STRATEGIES), sorted({pid for pid, _at in paid})),
        )
        for run in runs:
            if any(pid == run["product_id"] and run["started_at"] <= at <= (run["stopped_at"] or at)
                   for pid, at in paid):
                rollup_engine_session_pnl_funding(int(run["id"]), network)
    except Exception:  # policy: degrade-ok(the run's own refresh, every few cycles, counts it)
        logger.warning("funding not counted in the runs yet user=%s network=%s", user_id, network, exc_info=True)


def _write_sync_log_error(user_id: int, network: str, duration_ms: int, error: str) -> None:
    try:
        execute(
            "INSERT INTO sync_log (user_id, network, duration_ms, error) VALUES (%s, %s, %s, %s)",
            (user_id, network, duration_ms, error[:1000]),
        )
    except Exception:
        logger.debug("failed to write portfolio sync error log", exc_info=True)


def _decimal_or_none(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(Decimal(str(value)))


def _resolve_leverage(pos: dict[str, Any]) -> str:
    """Return a non-NULL leverage string.

    Nado's ``calculate_account_summary`` often omits ``leverage`` on cross/
    isolated rows; the ``positions`` table has a legacy ``NOT NULL DEFAULT 1``
    column from the original DDL. Derive leverage from
    ``notional / max(margin_used, eps)`` when available, otherwise fall back
    to ``1`` so the row insert never fails.
    """
    raw = pos.get("leverage")
    if raw is not None and str(raw) != "":
        try:
            value = Decimal(str(raw))
            if value > 0:
                return str(value)
        except Exception:  # policy: degrade-ok(malformed venue leverage; falls back to derived value)
            pass
    try:
        notional = Decimal(str(pos.get("notional_value") or 0))
        margin = Decimal(str(pos.get("margin_used") or 0))
        if margin > 0 and notional > 0:
            return str(notional / margin)
    except Exception:  # policy: degrade-ok(malformed venue fields; defaults to 1x)
        pass
    return "1"


def _fill_leverage_from_positions(
    user_id: int, network: str, product_id: int, isolated: bool
) -> Optional[float]:
    """Real venue leverage for a just-synced fill, read from the ``positions``
    table written EARLIER in this same snapshot pass (``_write_positions`` runs
    before ``_write_matches`` in ``_write_snapshot``).

    Used only for venue-only fills (no bot recorder row) so their trades row —
    and the History round-trip / Type A PnL card that read it — show the true
    leverage instead of the ``leverage DEFAULT 1.0`` a bare INSERT would take.
    Matches the position's ``isolated`` flag so an isolated child's leverage is
    not read off the cross row. Returns ``None`` when no open position exists
    (e.g. a fill that fully closed the position), so the caller leaves leverage
    unset rather than guessing 1x.
    """
    if not product_id:
        return None
    try:
        row = query_one(
            """
            SELECT leverage FROM positions
            WHERE user_id = %s AND network = %s AND product_id = %s
              AND isolated = %s AND status = 'open' AND closed_at IS NULL
              AND leverage IS NOT NULL AND leverage > 0
            ORDER BY synced_at DESC
            LIMIT 1
            """,
            (int(user_id), str(network), int(product_id), bool(isolated)),
        )
    except Exception:  # policy: degrade-ok(best-effort leverage backfill)
        return None
    if not row:
        return None
    try:
        lev = float(row.get("leverage"))
    except (TypeError, ValueError):
        return None
    return lev if lev > 0 else None


def _timestamp_or_now(value: Any) -> datetime:
    if value is None:
        return _now()
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value)
    if text.isdigit():
        return datetime.fromtimestamp(int(text), tz=timezone.utc)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return _now()


def _normalize_network(network: Any) -> str:
    text = str(network or "mainnet").lower()
    return "testnet" if text == "testnet" else "mainnet"


def _network_table_suffix(network: Any) -> str:
    normalized = _normalize_network(network)
    if normalized not in {"mainnet", "testnet"}:
        raise ValueError(f"unsupported network: {network}")
    return normalized


def _dedupe_orders_by_digest(orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop duplicate open orders when trigger + plain fetches overlap."""
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for order in orders:
        digest = str(order.get("digest") or order.get("order_digest") or "")
        if digest:
            if digest in seen:
                continue
            seen.add(digest)
        deduped.append(order)
    return deduped


_PLACEHOLDER_SYMBOL_RE = re.compile(r"^(?:Product[_\s-]?\d+|ID:\d+)?$", re.IGNORECASE)


def _resolve_product_names(
    positions: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    network: str,
) -> None:
    """Replace SDK placeholder symbols (``Product_2``) with catalog names.

    Mutates rows in place. Resolution is per-product-id and memoized for the
    snapshot, so a portfolio with N rows costs at most one catalog lookup per
    distinct product.
    """
    from src.nadobro.config import get_product_name

    resolved: dict[int, str] = {}

    def _name_for(pid: Any) -> str | None:
        try:
            product_id = int(pid)
        except (TypeError, ValueError):
            return None
        if product_id not in resolved:
            try:
                resolved[product_id] = str(get_product_name(product_id, network=network))
            except Exception:  # policy: degrade-ok(catalog miss; placeholder stays)
                resolved[product_id] = ""
        name = resolved[product_id]
        # A failed catalog lookup returns "ID:{pid}" — not an improvement.
        return name if name and not name.startswith("ID:") else None

    for row in positions:
        current = str(row.get("symbol") or row.get("product_name") or "")
        if _PLACEHOLDER_SYMBOL_RE.match(current):
            name = _name_for(row.get("product_id"))
            if name:
                row["symbol"] = name
                row["product_name"] = name
    for row in orders:
        current = str(row.get("product_name") or row.get("product") or "")
        if _PLACEHOLDER_SYMBOL_RE.match(current):
            name = _name_for(row.get("product_id"))
            if name:
                row["product_name"] = name
    for row in matches:
        current = str(row.get("product_name") or "")
        if _PLACEHOLDER_SYMBOL_RE.match(current):
            name = _name_for(row.get("product_id"))
            if name:
                row["product_name"] = name


def _normalize_order_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, dict)]
    if isinstance(value, dict):
        rows = value.get("orders") or value.get("data") or []
        if isinstance(rows, list):
            return [dict(row) for row in rows if isinstance(row, dict)]
    return []


def _x18_field(row: dict[str, Any], human_key: str, x18_key: str) -> str:
    if row.get(x18_key) is not None:
        return str(row.get(x18_key))
    value = row.get(human_key)
    if value is None or value == "":
        return "0"
    text = str(value)
    if any(ch in text for ch in ".eE"):
        return str(int(Decimal(text) * Decimal("1000000000000000000")))
    return text


def _mark_trigger_order(order: dict[str, Any]) -> dict[str, Any]:
    row = dict(order or {})
    row["type"] = str(row.get("type") or row.get("order_type") or "trigger").upper()
    row["is_trigger"] = True
    return row
