"""Portfolio, orders, history and close all. The buttons ``x:pf:...``, and the ``portfolio:...``
ones that ``portfolio_handler`` sends here.

A tap is answered from the last snapshot; a background read then edits the same message, unless
the user has tapped something else since. A cancel or a close acts on a fresh read, and only on
what its button showed. ``DENIED`` is not ``EMPTY``: what could not be read is drawn as unknown."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Awaitable, Callable, Optional

from src.nadobro.core.async_utils import fire_and_forget, run_blocking_db
from src.nadobro.handlers.network_guard import network_unknown_message, network_unknown_query, refuse_query
from src.nadobro.handlers.taps import show, start
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.screens import kit
from src.nadobro.screens import portfolio as screens
from src.nadobro.screens.kit import Screen
from src.nadobro.utils.env import env_float

logger = logging.getLogger(__name__)

WINDOWS = ("24h", "7d", "30d", "all")
_FRESH_SECONDS = 3.0
_OLD_SECONDS = 120.0  # older than this, a figure is shown as waiting for Nado
_REFRESH_TIMEOUT_SECONDS = env_float("NADO_PORTFOLIO_BG_SYNC_TIMEOUT_SECONDS", 25.0)

Draw = Callable[[dict], Awaitable[Screen]]


def way_out():
    return kit.keyboard([kit.button("Portfolio", kit.PORTFOLIO), kit.button("Home", kit.HOME)])


# ── from facts to screens ───────────────────────────────────────

def _epoch(value) -> Optional[float]:
    return value.timestamp() if isinstance(value, datetime) else None


def _times(snap: dict) -> dict:
    """``updated``, or ``stale_since`` for figures that are old."""
    at = _epoch(snap.get("last_sync"))
    old = at is not None and time.time() - at > _OLD_SECONDS
    return {"updated": None if old else at, "stale_since": at if old else None}


def _positions(now):
    if now.positions is None:
        return None
    return [screens.Position(h.market, h.side, h.result,
                             None if h.result is None or h.fees is None else h.result - h.fees,
                             h.stop, h.stop_known, h.size) for h in now.positions]


def _bots(now):
    return None if now.runners is None else [screens.Bot(r.name, r.result, run=r.run) for r in now.runners]


def _order_list(orders) -> list:
    return [screens.Order(o.market, o.buy, o.size, o.price, o.digest, o.kind) for o in orders]


def _own_orders(now) -> Optional[list]:
    return None if now.orders is None else [o for o in now.orders if not o.owner]


def _others(now) -> list[tuple[str, int]]:
    names = [o.owner for o in now.orders or () if o.owner]
    return [(name, names.count(name)) for name in dict.fromkeys(names)]


async def _open_now(telegram_id: int, network: str, snap: dict):
    from src.nadobro.portfolio import open_now

    return await run_blocking_db(open_now.read, telegram_id, network, snap)


def _orders_screen(now, snap: dict, page: int = 0, unconfirmed: bool = False) -> Screen:
    own = _own_orders(now)
    return screens.orders(network=now.network, orders=None if own is None else _order_list(own), page=page,
                          others=_others(now), cancel_unconfirmed=unconfirmed, updated=_epoch(snap.get("last_sync")))


def _cancel_all_screen(now, snap: dict) -> Screen:
    own = _own_orders(now)
    if own is None:  # whose orders these are is not known, so none is offered
        return _orders_screen(now, snap)
    return screens.cancel_all(network=now.network, orders=_order_list(own), others=[n for n, _c in _others(now)],
                              updated=_epoch(snap.get("last_sync")))


def _all_open(now) -> dict:
    """What close all is about. Unread plans count as a list that is not complete, never as none.

    The size of a position on a market that a bot trades moves with every fill of the bot. It
    is left out, or the button would be out of date each time it is tapped."""
    listed = _positions(now)
    return {"positions": None if listed is None else [
                replace(p, size=None) if p.result is None else p for p in listed],
            "bots": None if now.plans is None else _bots(now), "plans": len(now.plans or ())}


def _close_all_screen(now, snap: dict) -> Screen:
    from src.nadobro.portfolio.clearing import positions_read

    return screens.close_all(network=now.network, **_all_open(now), complete=positions_read(snap), **_times(snap))


def _parts(progress) -> list:
    return [screens.Part(p.state, p.market, p.side, p.bot) for p in progress.parts]


# ── a page: at once from the cache, then fresh ──────────────────

# One refresh per chat, network and page: the last tap that wants its result, and its message.
_refreshing: dict[tuple[int, str, str], tuple[int, object]] = {}


def _tap_number(chat: int) -> int:
    from src.nadobro.handlers.callbacks import interaction_seq

    return interaction_seq(chat)


def _chat(target, telegram_id: int) -> int:
    return int(getattr(getattr(target, "message", None), "chat_id", None) or telegram_id)


def _refresh(target, telegram_id: int, network: str, page: str, draw: Draw, force: bool) -> None:
    chat = _chat(target, telegram_id)
    key = (chat, network, page)
    running = key in _refreshing
    _refreshing[key] = (_tap_number(chat), target)
    if running:
        return

    async def job() -> None:
        from src.nadobro.venue.nado_sync import get_cached_snapshot, sync_user

        try:
            try:
                snap = await asyncio.wait_for(
                    sync_user(telegram_id, network=network, force=force, reason="ui"), _REFRESH_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001 - the last known figures, with their own time
                logger.warning("portfolio refresh failed user=%s page=%s: %s", telegram_id, page, exc)
                snap = get_cached_snapshot(telegram_id, network) or {}
            screen = await draw(snap)
            number, latest = _refreshing[key]
            if _tap_number(chat) == number:  # else the user is on another page by now
                await show.show(latest, screen)
        finally:
            _refreshing.pop(key, None)

    fire_and_forget(job(), name=f"portfolio-refresh-{page}")


def _has_account(telegram_id: int) -> bool:
    from src.nadobro.users.user_service import get_user

    user = get_user(telegram_id)
    return user is None or bool(user.main_address)


async def _page(tap: Tap, network: str, page: str, draw: Draw, force: bool = False) -> None:
    from src.nadobro.venue.nado_sync import get_cached_snapshot, mark_user_active

    # Without an account nothing would ever finish loading: the way to connect one.
    if not await run_blocking_db(_has_account, tap.telegram_id) and await start.not_connected(replace(tap, area="start")):
        return
    mark_user_active(tap.telegram_id)
    snap = get_cached_snapshot(tap.telegram_id, network) or {}
    sent = await tap.show(await draw(snap))
    target = tap.query
    if hasattr(sent, "edit_text") and (target is None or sent.message_id != target.message.message_id):
        target = SimpleNamespace(message=sent, edit_message_text=sent.edit_text)  # it is a new message
    if force or time.time() - float(snap.get("monotonic_ts") or 0) > _FRESH_SECONDS:
        _refresh(target, tap.telegram_id, network, page, draw, force)


async def _network(tap: Tap) -> Optional[str]:
    """The user's network, or None after saying that it could not be read."""
    network = await tap.network()
    if network is None:
        say = network_unknown_query if tap.query is not None else network_unknown_message
        await say(tap.query or tap.message, kind="portfolio", telegram_id=tap.telegram_id, reply_markup=way_out())
    return network


async def _same_network(tap: Tap, built: Optional[str], kind: str) -> bool:
    current = await tap.network()
    if built is not None and built == current:
        return True
    await refuse_query(tap.query, kind=kind, built=built, current=current, telegram_id=tap.telegram_id,
                       reply_markup=way_out())
    return False


# ── the pages ───────────────────────────────────────────────────

async def portfolio(tap: Tap, window: str = "24h", page: int = 0, force: bool = False) -> None:
    from src.nadobro.portfolio import ledger

    network = await _network(tap)
    if network is None:
        return
    window = window if window in WINDOWS else "24h"

    async def draw(snap: dict) -> Screen:
        now = await _open_now(tap.telegram_id, network, snap)
        try:
            closed = await run_blocking_db(ledger.closed_total, tap.telegram_id, network, window)
        except Exception:  # noqa: BLE001 - drawn as loading
            logger.warning("closed total not read user=%s", tap.telegram_id, exc_info=True)
            closed = {"result": None, "fees": None, "count": None}
        summary = snap.get("summary") or {}
        own = _own_orders(now)
        return screens.portfolio(
            network=network, window=window, page=page,
            total=(snap.get("equity") or {}).get("total") if summary else None, free=summary.get("funds_available"),
            positions=_positions(now), bots=_bots(now),
            closed_result=closed["result"], closed_fees=closed["fees"], closed_count=closed["count"],
            open_orders=None if own is None else len(own), **_times(snap))

    await _page(tap, network, f"portfolio:{window}:{page}", draw, force)


async def orders(tap: Tap, page: int = 0) -> None:
    network = await _network(tap)
    if network is None:
        return

    async def draw(snap: dict) -> Screen:
        return _orders_screen(await _open_now(tap.telegram_id, network, snap), snap, page)

    await _page(tap, network, f"orders:{page}", draw)


async def cancel_all_review(tap: Tap, built: Optional[str]) -> None:
    if not await _same_network(tap, built, "portfolio_cancel_all"):
        return

    async def draw(snap: dict) -> Screen:
        return _cancel_all_screen(await _open_now(tap.telegram_id, built, snap), snap)

    await _page(tap, built, "cancelall", draw)


async def close_all_review(tap: Tap, built: Optional[str]) -> None:
    if not await _same_network(tap, built, "portfolio_close_all"):
        return
    await _close_all_page(tap, built)


async def _close_all_page(tap: Tap, network: str) -> None:
    async def draw(snap: dict) -> Screen:
        return _close_all_screen(await _open_now(tap.telegram_id, network, snap), snap)

    await _page(tap, network, "closeall", draw)


# ── the same pages for typed text, the menu keyboard and commands ─

def _typed(update, context, telegram_id: int) -> Tap:
    return Tap(int(telegram_id), context, "pf", message=update.message)


async def open_portfolio(update, context, telegram_id: int) -> None:
    await portfolio(_typed(update, context, telegram_id))


async def open_close_all(update, context, telegram_id: int) -> None:
    tap = _typed(update, context, telegram_id)
    network = await _network(tap)
    if network is not None:
        await _close_all_page(tap, network)


def _side(is_long) -> str:
    return "" if is_long is None else "long" if is_long else "short"


def _lasted(start, end) -> Optional[float]:
    return None if start is None or end is None else max(0.0, (end - start).total_seconds())


def _closed_trade(row: dict) -> screens.Closed:
    from src.nadobro.portfolio.open_now import coin_of

    name = str(row.get("product_name") or "")
    return screens.Closed(coin_of(name) or f"ID:{row['product_id']}", row["net"], _lasted(row["open_ts"], row["update_ts"]),
                          _side(row["is_long"]), int(row["id"]) if "PERP" in name.upper() else None,
                          bool(row["liquidated_amount"]))


def _finished_run(row: dict) -> screens.Closed:
    from src.nadobro.handlers.pnl_cards import run_title

    known = row["net"] is not None     # there is no card for a result that is not known
    traded = known and any(row.get(k) for k in ("total_volume_usd", "net", "fees"))
    return screens.Closed(run_title(row["strategy"], row["product_name"]), row["net"],
                          _lasted(row["started_at"], row["ended_at"]), card=int(row["id"]) if traded else None)


async def history(tap: Tap, page: int = 0, bots: bool = False) -> None:
    """Database only, so there is nothing to refresh behind it."""
    from src.nadobro.portfolio import ledger

    network = await _network(tap)
    if network is None:
        return
    items = result = None
    older = False
    try:
        found = await run_blocking_db(ledger.finished_runs if bots else ledger.closed_trades,
                                      tap.telegram_id, network, page)
        items = [(_finished_run if bots else _closed_trade)(r) for r in found["rows"]]
        result, older = found["result"], found["older"]
    except Exception:  # noqa: BLE001 - drawn as loading, never as "nothing closed"
        logger.warning("history not read user=%s", tap.telegram_id, exc_info=True)
        items = None
    await tap.show(screens.history(network=network, items=items, result=result, page=page, has_older=older, bots=bots))


# ── cancel ──────────────────────────────────────────────────────

_cancelling: set[tuple[int, str]] = set()  # a second tap while one works sends nothing


async def _cancel(tap: Tap, network: str, pick: Callable, mismatch: Callable) -> None:
    """``pick(own)``: the orders to cancel, None when they are not the ones the button showed."""
    key = (tap.telegram_id, network)
    if key in _cancelling:
        return
    _cancelling.add(key)
    try:
        await tap.show(screens.cancelling(network=network))
    except Exception:  # noqa: BLE001 - a lost edit must not stop a cancel
        logger.warning("cancel: progress not shown user=%s", tap.telegram_id, exc_info=True)
    # Not awaited: the next tap does not wait for Nado.
    fire_and_forget(_send_cancel(tap, network, pick, mismatch, _tap_number(_chat(tap.query, tap.telegram_id))),
                    name="portfolio-cancel")


async def _send_cancel(tap: Tap, network: str, pick: Callable, mismatch: Callable, tap_number: int) -> None:
    from src.nadobro.portfolio import clearing

    confirmed = False
    try:
        now, snap = await clearing.fresh(tap.telegram_id, network)
        chosen = None if now.orders is None else pick(_own_orders(now))
        if not chosen:
            screen = mismatch(now, snap)
        else:
            confirmed, now, snap = await clearing.cancel_and_check(tap.telegram_id, network, chosen)
            screen = _orders_screen(now, snap, unconfirmed=not confirmed)
    except Exception:  # noqa: BLE001 - never leave "in progress" on the screen
        logger.exception("cancel failed user=%s", tap.telegram_id)
        screen = screens.orders(network=network, orders=None, cancel_unconfirmed=not confirmed)
    finally:
        _cancelling.discard((tap.telegram_id, network))
    await _deliver(tap, tap_number, screen)


async def cancel_all(tap: Tap, network: str, code: str) -> None:
    await _cancel(tap, network, lambda own: own if screens.order_code(_order_list(own)) == code else None,
                  _cancel_all_screen)


async def cancel_order(tap: Tap, built: Optional[str], digest: str) -> None:
    """``digest``: its first 16 digits. An untagged button is good too: a digest belongs to one network."""
    network = built or await _network(tap)
    if network is None or (built is not None and not await _same_network(tap, built, "portfolio_cancel_order")):
        return
    wanted = kit.short_digest(digest)
    # Not in the list any more: it filled, or it is cancelled. The list says so.
    await _cancel(tap, network, lambda own: [o for o in own if wanted and kit.short_digest(o.digest) == wanted],
                  lambda now, snap: _orders_screen(now, snap, unconfirmed=now.orders is None))


# ── close all ───────────────────────────────────────────────────

_closing: dict[tuple[int, str], object] = {}  # what one tap is closing now
_closed: dict[tuple[int, str], object] = {}  # what the last one left, for "Check again"


async def _deliver(tap: Tap, tap_number: int, screen: Screen, final: bool = True) -> None:
    """Over the progress screen, or as a new message when the user has gone elsewhere."""
    if _tap_number(_chat(tap.query, tap.telegram_id)) == tap_number:
        try:
            await show.show(tap.query, screen)
            return
        except Exception:  # noqa: BLE001 - the result must still arrive
            logger.warning("close all: edit failed user=%s", tap.telegram_id, exc_info=True)
    if final:
        await show.send(tap.query.message, screen)


async def close_all(tap: Tap, network: str, code: str) -> None:
    from src.nadobro.portfolio import clearing

    key = (tap.telegram_id, network)
    running = _closing.get(key)
    if running is not None:
        await tap.show(screens.close_all_working(network=network, parts=_parts(running)))
        return
    progress = _closing[key] = clearing.Progress(network)
    try:
        await tap.show(screens.close_all_working(network=network, parts=()))
    except Exception:  # noqa: BLE001 - a lost edit must not stop a close
        logger.warning("close all: progress not shown user=%s", tap.telegram_id, exc_info=True)
    # Not awaited: the user can leave the page, and the next tap does not wait for Nado.
    fire_and_forget(_close(tap, network, code, progress, _tap_number(_chat(tap.query, tap.telegram_id))),
                    name="close-all")


async def _close(tap: Tap, network: str, code: str, progress, tap_number: int) -> None:
    from src.nadobro.portfolio import clearing

    key = (tap.telegram_id, network)
    try:
        now, snap = await clearing.fresh(tap.telegram_id, network)
        # "unknown" was a review that said it closes everything, also what it could not list.
        # A kept list is no fresh read: then that review is what is asked.
        if code != "unknown" and not (clearing.positions_read(snap) and code == screens.open_code(**_all_open(now))):
            await _deliver(tap, tap_number, _close_all_screen(now, snap))
            return
        progress.parts = ([clearing.Part("working", bot=r.name) for r in now.runners or ()]
                          + [clearing.Part("working", h.market, h.side) for h in now.positions or ()])

        async def report() -> None:
            await _deliver(tap, tap_number, screens.close_all_working(network=network, parts=_parts(progress)), final=False)

        await report()
        try:
            await clearing.close_everything(tap.telegram_id, progress, report)
        except Exception:  # noqa: BLE001 - whatever is not confirmed is shown so
            logger.exception("close all failed user=%s", tap.telegram_id)
        _closed[key] = progress
        now, snap = await _known(tap.telegram_id, network, progress)
        await _deliver(tap, tap_number, _outcome(progress, now, snap))
    finally:
        _closing.pop(key, None)


async def _known(telegram_id: int, network: str, progress):
    from src.nadobro.venue.nado_sync import get_cached_snapshot

    if progress.parts or progress.read:
        return None, {}
    snap = get_cached_snapshot(telegram_id, network) or {}
    return await _open_now(telegram_id, network, snap), snap


def _outcome(progress, now, snap: dict) -> Screen:
    if not progress.parts and not progress.read:
        return _close_all_screen(now, snap)  # nothing was read, so nothing may be called closed
    return screens.close_all_result(network=progress.network, parts=_parts(progress),
                                    orders_cancelled=progress.orders_cancelled)


async def close_check(tap: Tap, network: str) -> None:
    """Reads what the last close all left. Sends no order."""
    key = (tap.telegram_id, network)
    if key in _closing:
        await tap.show(screens.close_all_working(network=network, parts=_parts(_closing[key])))
        return
    # Not awaited: the next tap does not wait for Nado.
    fire_and_forget(_check(tap, network, _tap_number(_chat(tap.query, tap.telegram_id))), name="portfolio-check")


async def _check(tap: Tap, network: str, tap_number: int) -> None:
    from src.nadobro.portfolio import clearing

    progress = _closed.get((tap.telegram_id, network)) or clearing.Progress(network)  # empty after a restart
    now, snap = await clearing.fresh(tap.telegram_id, network)
    clearing.check(progress, now, snap)
    await _deliver(tap, tap_number, _outcome(progress, now, snap), final=False)


# ── x:pf:... ────────────────────────────────────────────────────

def number(text) -> int:
    return int(text) if str(text).isdigit() else 0


async def tap(t: Tap) -> None:
    action, *rest = t.args or ("",)
    if action == "page" and len(rest) == 2:
        await portfolio(t, rest[0], number(rest[1]))
    elif action in ("closeall", "cancelall", "closecheck") and rest:
        if not await _same_network(t, NETWORK.get(rest[0]), f"portfolio_{action}"):
            return
        network = NETWORK[rest[0]]
        if action == "closecheck":
            await close_check(t, network)
        elif action == "closeall":
            await close_all(t, network, rest[1] if len(rest) > 1 else "")
        else:
            await cancel_all(t, network, rest[1] if len(rest) > 1 else "")
    else:
        await portfolio(t)
