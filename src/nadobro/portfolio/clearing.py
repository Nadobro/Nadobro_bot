"""Close everything on one network, or cancel the user's own orders, and say what is confirmed.

Close all works in this order: the bot, the copies and the typed plans stop first (they would
open again what is closed under them), then every position is closed, then the orders that wait
at Nado's trigger service are cancelled. A stop loss goes last, so a position that could not be
closed keeps it. What counts as done is a fresh read, never the answer of a send."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Optional, Sequence

from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_exec, run_blocking_sdk
from src.nadobro.portfolio import open_now
from src.nadobro.portfolio.open_now import COPY, OpenNow, OpenOrder, coin_of

logger = logging.getLogger(__name__)

# A read that hangs would leave a close "in progress" for ever, and refuse the next one.
READ_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class Part:
    """One bot or one position. ``state``: "working", "done" or "unconfirmed"."""
    state: str
    market: str = ""
    side: str = ""
    bot: str = ""


@dataclass
class Progress:
    network: str
    parts: list[Part] = field(default_factory=list)
    orders_cancelled: bool = False
    read: bool = False  # the positions were read after the close

    def mark(self, wanted: Callable[[Part], bool], state: str) -> None:
        self.parts = [replace(p, state=state) if wanted(p) else p for p in self.parts]


async def snapshot(user_id: int, network: str) -> Optional[dict]:
    """A fresh venue read (positions, orders, triggers). None when it failed."""
    from src.nadobro.venue.nado_sync import sync_user

    try:
        return await asyncio.wait_for(
            sync_user(int(user_id), network=network, force=True, reason="ui"), READ_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - unread is unknown
        logger.warning("portfolio read failed user=%s", user_id, exc_info=True)
        return None


async def fresh(user_id: int, network: str) -> tuple[OpenNow, dict]:
    snap = await snapshot(user_id, network) or {}
    return await run_blocking_db(open_now.read, int(user_id), network, snap), snap


def positions_read(snap: dict) -> bool:
    """This snapshot holds what Nado answered just now, not a kept list."""
    return bool(snap) and snap.get("positions") is not None and not snap.get("stale") and not snap.get("positions_unknown")


def _still_on(user_id: int, network: str) -> bool:
    from src.nadobro.users.user_service import get_user

    user = get_user(int(user_id))
    return bool(user) and user.network_mode.value == network


def _stop_bot(user_id: int, network: str) -> bool:
    from src.nadobro.strategy import bot_runtime

    if not _still_on(user_id, network):  # stop_user_bot works on the active network
        return False
    if bot_runtime.stop_user_bot(user_id, True)[0]:
        return True
    if bot_runtime.get_user_bot_state(user_id, network).get("running"):
        return False
    return all(r.get("ok") for r in bot_runtime.retry_pending_cleanups(user_id, network))


def _stop_copies(user_id: int, network: str) -> bool:
    from src.nadobro.trading.copy_service import get_user_copies, stop_copy

    done = True
    for copy in get_user_copies(user_id, network):
        try:
            done = stop_copy(user_id, int(copy["mirror_id"]))[0] and done
        except Exception:  # noqa: BLE001 - the other copies must stop all the same
            logger.warning("close all: copy not stopped user=%s", user_id, exc_info=True)
            done = False
    return done


def _stop_plans(user_id: int, network: str) -> bool:
    from src.nadobro.strategy import network_switch
    from src.nadobro.trading.desk_store import list_active_plans

    done = network_switch._cancel_desk_plans(user_id, network, list(list_active_plans(user_id, network)))
    return all(item.outcome == network_switch.STOPPED for item in done)


def _close_positions(user_id: int, network: str) -> dict:
    from src.nadobro.trading.trade_service import close_all_positions

    return close_all_positions(user_id, network=network) or {}


async def _step(what: str, user_id: int, run, *args) -> bool:
    try:
        return bool(await run_blocking_sdk(run, user_id, *args))
    except Exception:  # noqa: BLE001 - not confirmed, and the next step still runs
        logger.warning("close all: %s not confirmed user=%s", what, user_id, exc_info=True)
        return False


async def close_everything(user_id: int, progress: Progress, report: Callable[[], Awaitable[None]]) -> None:
    """Works through ``progress.parts`` and leaves the outcome in ``progress``."""
    network = progress.network
    bot = await _step("bot", user_id, _stop_bot, network)
    progress.mark(lambda p: bool(p.bot) and p.bot != COPY, "done" if bot else "unconfirmed")
    copies = await _step("copies", user_id, _stop_copies, network)
    progress.mark(lambda p: p.bot == COPY, "done" if copies else "unconfirmed")
    plans = await _step("plans", user_id, _stop_plans, network)
    await report()

    closed: dict = {}
    try:
        closed = await run_blocking_sdk(_close_positions, user_id, network)
    except Exception:  # noqa: BLE001 - the read below says what is still open
        logger.warning("close all: positions not confirmed user=%s", user_id, exc_info=True)
    if closed.get("success"):  # it reads the positions again before it says so
        progress.mark(lambda p: bool(p.market), "done")
    else:
        logger.warning("close all: user=%s %s: %s", user_id, network, closed.get("error"))
    known = {p.market for p in progress.parts}
    progress.parts += [Part("done" if closed.get("success") else "working", coin_of(name))
                       for name in closed.get("products") or () if coin_of(name) not in known]

    now, snap = await fresh(user_id, network)
    if now.orders and positions_read(snap):
        held = {int(p["product_id"]) for p in snap["positions"]}
        if await cancel(user_id, network, [o for o in now.orders if o.product_id not in held]):
            now, snap = await fresh(user_id, network)
    check(progress, now, snap, runners_known=False)
    progress.read = progress.read or bool(closed.get("success"))
    progress.orders_cancelled = progress.orders_cancelled and bot and plans


def check(progress: Progress, now: OpenNow, snap: dict, *, runners_known: bool = True) -> None:
    """Bring ``progress`` up to date with a fresh read. Sends nothing. ``runners_known`` False
    keeps what the stop itself said about the bot and the copies."""
    progress.read = positions_read(snap)
    if runners_known and now.runners is not None:
        runs = {r.name for r in now.runners}
        progress.mark(lambda p: bool(p.bot), "done")
        progress.mark(lambda p: p.bot in runs, "unconfirmed")
        progress.parts += [Part("unconfirmed", bot=name) for name in runs - {p.bot for p in progress.parts}]
    if progress.read:
        held = {(coin_of(p.get("symbol")), "long" if p["is_long"] else "short") for p in snap["positions"]
                if p["amount"]}
        markets = {m for m, _side in held}
        progress.mark(lambda p: bool(p.market), "done")
        progress.mark(lambda p: p.market in markets, "unconfirmed")
        progress.parts += [Part("unconfirmed", m, side) for m, side in sorted(held)
                           if m not in {p.market for p in progress.parts}]
    else:
        progress.mark(lambda p: p.state == "working", "unconfirmed")
    progress.orders_cancelled = now.orders_complete and not now.orders


async def cancel(user_id: int, network: str, orders: Sequence[OpenOrder]) -> bool:
    """Cancel exactly these orders. True when Nado accepted every cancel."""
    from src.nadobro.users.user_service import get_user_nado_client

    client = await run_blocking(get_user_nado_client, int(user_id), network)
    if not client:
        return False
    parent = str(getattr(client, "subaccount_hex", "") or "").lower()
    groups: dict[tuple[int, bool], list[str]] = {}
    calls = []
    for order in orders:
        if order.sender and order.sender.lower() != parent:  # the batch call signs for the parent only
            calls.append(run_blocking_exec(client.cancel_order, order.product_id, order.digest, order.sender))
        else:
            groups.setdefault((order.product_id, order.is_trigger), []).append(order.digest)
    for (pid, is_trigger), digests in groups.items():
        send = client.cancel_trigger_orders if is_trigger else client.cancel_orders
        calls.append(send(product_id=pid, digests=digests))
    done = True
    for call in calls:  # one after the other: they share one signing budget
        try:
            done = bool((await call or {}).get("success")) and done
        except Exception:  # noqa: BLE001 - not confirmed
            logger.warning("cancel not confirmed user=%s", user_id, exc_info=True)
            done = False
    return done


async def cancel_and_check(user_id: int, network: str, orders: Sequence[OpenOrder]) -> tuple[bool, OpenNow, dict]:
    """(confirmed, what is open now, the snapshot it was read from)."""
    accepted = await cancel(user_id, network, orders)
    now, snap = await fresh(user_id, network)
    if not now.orders_complete:
        return accepted, now, snap
    left = {o.digest for o in now.orders or ()}
    return not any(o.digest in left for o in orders), now, snap
