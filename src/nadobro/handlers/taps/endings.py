"""What a finished run left behind: its result with the PnL card, or what is not confirmed.

``conclude`` reads Nado again, decides which of the two it is and gives the screen for it. It is
used after Stop and /stop_all (``taps/stopping.py``), by the buttons on the message of a stop that
was not confirmed (``taps/results.py``), and by ``report`` when the bot ends a run by itself.
Nothing here closes a position.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass, replace
from typing import Optional

from telegram.error import BadRequest, TelegramError

from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.handlers import account
from src.nadobro.handlers.pnl_cards import run_figures
from src.nadobro.handlers.taps import show
from src.nadobro.handlers.taps.router import Tap
from src.nadobro.i18n import get_user_language, language_context
from src.nadobro.screens import bots
from src.nadobro.screens import results as screens
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime, pending_cleanup
from src.nadobro.strategy.run_endings import QUIET, RunEnding, ending_of
from src.nadobro.strategy.strategy_registry import normalize_strategy_id
from src.nadobro.trading import copy_service, live_session
from src.nadobro.users.settings_service import every_result_card
from src.nadobro.venue import nado_sync

logger = logging.getLogger(__name__)

_FILLS_WAIT = (3, 8, 15, 30)      # seconds between looks for closing fills that are not in yet
_CLOCK_SLACK = 5.0            # seconds between our clock and the times of the fills
_SYNC_SECONDS = 25.0


@dataclass(frozen=True)
class End:
    """How a run ended, as far as it is confirmed. True and False are read, None is unknown."""

    run: int
    strategy: str
    coin: str
    ended: str
    closed: Optional[bool]
    cancelled: Optional[bool]
    size: Optional[float] = None       # still held, when that is known
    value: Optional[float] = None
    sides: str = "both"                # Delta Neutral: which ones are still open
    wallet: str = ""                   # it ran on this wallet, which is not the linked one now
    record: str = ""                   # its pending_cleanup row
    stop_kept: Optional[bool] = None   # a stop order on Nado still closes what is held

    @property
    def confirmed(self) -> bool:
        return bool(self.closed and self.cancelled)


def run_number(entry: dict) -> int:
    """0 for a stop that was recorded without a session."""
    text = str(entry.get("run_id") or "")
    return int(text) if text.isdigit() else 0


def _record_of(user_id: int, network: str, run: int) -> tuple[str, dict]:
    return next(((row, entry) for row, entry in pending_cleanup.list_entries(user_id, network)
                 if run_number(entry) == run), ("", {}))


def _held(user_id: int, network: str, run: int, strategy: str, session: dict, snapshot: dict) -> tuple:
    """What the run holds by its own fills, what others hold, and what of it Nado still shows."""
    left = account.run_holds(run, network, user_id)
    copied = account.held_by_copies(copy_service.get_user_copies(user_id, network) or (), network)
    others = account.others_on_market(session, copied)
    return left, others, account.still_held(strategy, left, others, snapshot)


async def open_sides(user_id: int, network: str, run: int) -> tuple[str, Optional[list]]:
    """``(coin, [(signed size, value), ...])`` of what a finished Delta Neutral run still holds, the
    short first, from a fresh read. The list is None when Nado did not answer. RAISES for a run
    that is not a Delta Neutral of this user on ``network``."""
    since = time.time()
    await _sync(user_id, network)

    def read() -> tuple[str, Optional[list]]:
        from src.nadobro.models.database import get_strategy_session_by_id

        session = get_strategy_session_by_id(run, user_id=user_id, network=network) or {}
        if normalize_strategy_id(str(session.get("strategy") or "")) != "dn":
            raise LookupError(f"run {run} is no Delta Neutral")
        coin = account.coin_of(session.get("product_name"), "dn")
        snapshot = nado_sync.get_cached_snapshot(user_id, network) or {}
        if (account.epoch(snapshot.get("last_sync")) or 0) < since:
            return coin, None
        held = _held(user_id, network, run, "dn", session, snapshot)[2]
        return coin, None if held is None else sorted(held.values(), key=lambda leg: leg[0])

    return await run_blocking_db(read)


def read_end(user_id: int, network: str, run: int, *, since: float, done: bool = False,
             reason: str = "") -> End:
    """Only reads. ``since``: an account read older than this proves nothing. ``done``: the stop
    function has just stopped this run, so without an open record of it everything is confirmed.
    That holds only for a run the user's stop ended: when something else ended it first, the stop
    function has at most cancelled leftover orders. ``reason``: the runtime itself ended the run
    for this just now, and ``done`` is its word."""
    from src.nadobro.models.database import get_strategy_session_by_id

    record, entry = _record_of(user_id, network, run)
    session = (get_strategy_session_by_id(run, user_id=user_id, network=network) if run else None) or {}
    if not entry and not session:
        raise LookupError(f"run {run} is not known")
    strategy = normalize_strategy_id(str(entry.get("strategy") or session.get("strategy") or ""))
    # A cycle that worked on through the stop wrote this one; the session has the real reason.
    recorded = "" if entry.get("reason") == "stopped_during_cycle" else entry.get("reason")
    end = End(
        run=run, strategy=strategy, record=record, closed=None, cancelled=None,
        coin=account.coin_of(entry.get("product") or session.get("product_name"), strategy),
        ended=ending_of(reason or recorded or session.get("stop_reason")) or "early",
    )
    if bot_runtime._is_other_wallet(user_id, entry.get("wallet_address")):
        return replace(end, wallet=str(entry["wallet_address"]))
    failed = entry.get("status") == pending_cleanup.FAILED
    if entry and not failed and bot_runtime.is_stop_in_progress(user_id, network):
        return end
    # A failed stop can have seen the position closed; then only its orders are open.
    closed: Optional[bool] = pending_cleanup.position_seen_closed(entry) or (
        done and not entry and (bool(reason) or end.ended == "user")) or None
    cancelled: Optional[bool] = None if entry else True

    snapshot = nado_sync.get_cached_snapshot(user_id, network) or {}
    if (account.epoch(snapshot.get("last_sync")) or 0) < since:
        return replace(end, closed=closed, cancelled=cancelled)
    if closed is None and run:
        left, others, held = _held(user_id, network, run, strategy, session, snapshot)
        if held:
            size, value = min(held.values(), key=lambda leg: leg[0])
            end = replace(end, size=size, value=value,
                          sides="both" if len(held) == 2 else "bought" if size > 0 else "short",
                          stop_kept=account.stops_on_nado(snapshot, int(session.get("product_id") or 0), size > 0))
            closed = False
        elif held is not None:
            market = session.get("product_id")
            there = sum(float(r.get("amount") or 0) for r in snapshot["positions"] if r["product_id"] == market)
            # A position that no fill explains may be the run's all the same: a fill can be missing.
            closed = bool(left) or strategy in ("vol", "dn") or abs(there - others.get(market, 0.0)) < 1e-9 or None
    if entry and not snapshot.get("open_orders_unknown") and not snapshot.get("trigger_orders_unknown", True):
        markets = entry.get("product_ids") or pending_cleanup.product_ids_for(
            strategy, str(entry.get("product") or ""), network)
        rows = [account.order_product(row) for row in snapshot.get("open_orders") or []]
        if markets and None not in rows:
            cancelled = not set(map(int, markets)) & set(rows)
    return replace(end, closed=closed, cancelled=cancelled)


# ── the result of a run that is over ────────────────────────────

def _totals(user_id: int, network: str, run: int) -> Optional[dict]:
    """The figures on the PnL card, with the count of fills. None while closing fills are missing."""
    from src.nadobro.models import database as db
    from src.nadobro.portfolio.pnl_card_builder import _net_funding_usd, build_type_b_card_data

    # The stop saved its totals before it closed the position.
    db.rollup_session_from_trades(run, network)
    db.rollup_engine_session_pnl_funding(run, network)
    metrics = db.get_session_live_metrics(run, network, user_id=user_id)
    if not metrics or metrics.get("unreadable") or account.run_holds(run, network, user_id):
        return None
    session = db.get_strategy_session_by_id(run, user_id=user_id, network=network) or {}
    card = build_type_b_card_data(user_id, network, run)
    funding = float(_net_funding_usd(session, network)) if card["strategy"] == "dn" else 0.0
    last, stopped = metrics.get("last_fill_ts"), account.epoch(session.get("stopped_at"))
    return {"card": card, "fills": int(metrics.get("fills") or 0), "funding": funding,
            # A run is marked stopped before its position is closed. Nado's times are whole seconds.
            "closed_at_the_end": last >= stopped - _CLOCK_SLACK if last and stopped else None}


async def _sync(user_id: int, network: str) -> None:
    try:
        await asyncio.wait_for(
            nado_sync.sync_user(user_id, network=network, reason="refresh", force=True), _SYNC_SECONDS)
    except Exception:  # noqa: BLE001 - an account that was not read shows as "not confirmed"
        logger.warning("reading the account after a stop failed user=%s network=%s", user_id, network, exc_info=True)


async def _user_part(user_id: int, network: str, coin: str, since: float) -> tuple[Optional[float], tuple[str, ...]]:
    """The user's own position in ``coin``, and the coins of the others. Nothing from an account
    read before ``since``: it can still show what the bot has closed."""
    try:
        now = await account.load(user_id)
    except Exception:  # noqa: BLE001 - only an extra sentence of the result
        logger.warning("own positions not readable user=%s", user_id, exc_info=True)
        return None, ()
    if now.network != network or (now.account_at or 0) < since:
        return None, ()
    return now.sizes.get(coin), tuple(c for c in now.sizes if c != coin)


def _is_users(user_id: int, network: str, run: int) -> bool:
    """Whether what is open on the market of a finished run is known to be the user's own. The
    stop leaves a position that no recorded fill explains, and that is not said to be theirs."""
    from src.nadobro.models.database import get_strategy_session_by_id

    try:
        session = get_strategy_session_by_id(run, user_id=user_id, network=network) or {}
        rows = (nado_sync.get_cached_snapshot(user_id, network) or {})["positions"]
        net = sum(float(r.get("amount") or 0) for r in rows if r["product_id"] == session.get("product_id"))
        return not live_session.holds_unexplained(user_id, network, session, net)
    except Exception:  # noqa: BLE001 - not known
        logger.warning("whose position is left by run %s is not readable", run, exc_info=True)
        return False


async def picture_wanted(user_id: int, ended: str = "") -> bool:
    """Whether a result comes with its PnL card, or with a button for it."""
    if ended in QUIET:
        return False
    try:
        return await run_blocking_db(every_result_card, user_id)
    except Exception:  # noqa: BLE001 - every result has its card unless the user chose otherwise
        logger.warning("card choice of user=%s not readable", user_id, exc_info=True)
        return True


async def _result(user_id: int, network: str, end: End, held: bool, since: float,
                  ending: Optional[RunEnding]) -> tuple[Screen, Optional[bytes]]:
    from src.nadobro.portfolio.pnl_card_type_b import generate_type_b_card

    totals = None
    for wait in (0, *_FILLS_WAIT) if end.run else ():
        if wait:
            await asyncio.sleep(wait)
            await _sync(user_id, network)
        totals = await run_blocking_db(_totals, user_id, network, end.run)
        if totals:
            break
    yours, others, unsure = None, (), False
    if end.strategy not in ("vol", "dn"):
        yours, others = await _user_part(user_id, network, end.coin, since)
        if ending and ending.left_open:      # the close itself has seen it
            yours = ending.left_open
        unsure = bool(yours) and not await run_blocking_db(_is_users, user_id, network, end.run)
    if totals and not totals["fills"] and unsure:
        totals = None      # the open position may be a fill that is not recorded
    if ending is None and totals and totals["closed_at_the_end"] is not None:
        held = totals["closed_at_the_end"]      # ``held`` is from the check, which can be old
    if totals and not totals["fills"]:
        return screens.nothing_traded(
            strategy=end.strategy, coin=end.coin, network=network, ended=end.ended), None
    card = totals["card"] if totals else None
    before = fees = png = None
    wanted = await picture_wanted(user_id, end.ended)
    if card:
        before, fees = run_figures(card)
    if card and wanted:
        try:
            png = await run_blocking(generate_type_b_card, card)
        except Exception:  # noqa: BLE001 - the words carry the same figures
            logger.warning("PnL card of run %s could not be drawn", end.run, exc_info=True)
    facts = {"coin": end.coin, "network": network, "run": end.run, "before_fees": before, "fees": fees,
             "ended": end.ended}
    if ending:
        facts |= {"stop_loss": ending.stop_loss, "take_profit": ending.take_profit}
    if end.strategy == "vol":
        screen = screens.volume_result(
            traded=card and card["volume"], own_orders=bool(ending and ending.orders_left), **facts)
    elif end.strategy == "dn":
        screen = screens.delta_neutral_result(funding=totals and totals["funding"], **facts)
    else:
        screen = screens.bot_result(
            strategy=end.strategy, held=held, yours=yours, unsure=unsure, others=others, **facts)
    return screen if wanted or not card else screens.card_on_tap(screen, run=end.run), png


async def _value_of_coins(user_id: int, network: str, end: End) -> Optional[float]:
    """What the coins that Volume or Delta Neutral left are worth now."""
    def read() -> Optional[float]:
        from src.nadobro.models.database import get_strategy_session_by_id
        from src.nadobro.users.user_service import get_user_readonly_client

        session = get_strategy_session_by_id(end.run, user_id=user_id, network=network) or {}
        markets = pending_cleanup.product_ids_for(end.strategy, str(session.get("product_name") or ""), network)
        client = get_user_readonly_client(user_id, network=network)
        mark = account.mark_price(client, markets[0]) if client and markets else 0.0      # the spot market
        return end.size * mark if mark and end.size else None

    try:
        return await run_blocking_sdk(read)
    except Exception:  # noqa: BLE001 - shown as "loading"
        logger.info("no price for the coins of run %s", end.run, exc_info=True)
        return None


async def _open_screen(user_id: int, network: str, end: End, ending: Optional[RunEnding]) -> Screen:
    """What is not settled, and what the user can do about it."""
    if end.wallet:
        return screens.wallet_unlinked(strategy=end.strategy, network=network, wallet=end.wallet,
                                       coin_names=(end.coin,))
    facts = {"strategy": end.strategy, "coin": end.coin, "network": network, "run": end.run, "size": end.size}
    holds_coins = end.strategy == "vol" or (end.strategy == "dn" and (end.size or 0) > 0)
    value = await _value_of_coins(user_id, network, end) if holds_coins and end.size else end.value
    if end.strategy == "dn" and end.closed is False and end.sides != "both" and end.cancelled and end.ended != "restart":
        return bots.dn_one_side(market=end.coin, side="long" if (end.size or 0) > 0 else "short",
                                size=abs(end.size or 0), value=value, run_id=end.run, network=network)
    if end.ended != "restart":
        return screens.stop_unconfirmed(closed=end.closed, cancelled=end.cancelled, ended=end.ended,
                                        result=ending.result if ending else None, **facts)
    return screens.restart_notice(
        position={True: "flat", False: "open", None: "unknown"}[end.closed], cancelled=bool(end.cancelled),
        side="long" if (end.size or 0) > 0 else "short", value=value, sides=end.sides,
        stop_kept=end.stop_kept if end.stop_kept is not None else ending.stop_kept if ending else None, **facts)


async def conclude(user_id: int, network: str, run: int, *, done: bool = False,
                   held: bool = True, ending: Optional[RunEnding] = None) -> tuple[Screen, Optional[bytes]]:
    """The screen that says how ``run`` ended, and its PnL card when everything is confirmed.
    ``held``: it had a position when it was stopped, as far as was known before. ``ending``: what the runtime knows of a run
    that it has just ended itself."""
    since = time.time()
    await _sync(user_id, network)
    end = await run_blocking_db(read_end, user_id, network, run, since=since, done=done, reason=ending.reason if ending else "")
    if end.confirmed and end.record:
        await run_blocking_db(pending_cleanup.delete, end.record)
    if not end.confirmed or end.ended == "restart":
        return await _open_screen(user_id, network, end, ending), None
    return await _result(user_id, network, end, held, since, ending)


# ── into the chat ───────────────────────────────────────────────

def seq_of(message) -> int:
    from src.nadobro.handlers.callbacks import interaction_seq

    return interaction_seq(getattr(message, "chat_id", None) or 0)


def message_of(t: Tap, shown):
    """The message that ``t.show`` has drawn on."""
    return shown if hasattr(shown, "edit_text") else t.query.message if t.query is not None else None  # type: ignore[attr-defined]


async def redraw(message, screen: Screen, seq: Optional[int]) -> bool:
    """Draw over ``message`` unless its reader has gone on to another screen. False: not drawn."""
    if seq is None or seq_of(message) != seq or getattr(message, "photo", None):
        return False
    try:
        await show._deliver(message.edit_text, screen)
    except BadRequest as exc:
        return "not modified" in str(exc).lower()
    except TelegramError:      # a result shown twice is better than one that is lost
        logger.warning("result not drawn", exc_info=True)
        return False
    return True


async def deliver(message, screen: Screen, png: Optional[bytes] = None, *, seq: Optional[int] = None) -> None:
    """Send a result. It takes the place of ``message`` while the user still looks at it (``seq``);
    a PnL card is always a message of its own."""
    if png is None:
        if not await redraw(message, screen, seq):
            await show.send(message, screen)
        return
    try:
        await message.reply_photo(
            photo=io.BytesIO(png), caption=screen.text, parse_mode=screen.parse_mode, reply_markup=screen.keyboard,
            read_timeout=60, write_timeout=120, connect_timeout=30, pool_timeout=30)
    except TelegramError:
        logger.warning("PnL card not sent, sending its words", exc_info=True)
        await deliver(message, screen, seq=seq)
        return
    if seq is not None and seq_of(message) == seq and not getattr(message, "photo", None):
        try:
            await message.delete()      # "Stopping" above its own result
        except TelegramError:
            logger.debug("progress message stays", exc_info=True)


# ── a run that the bot ended ────────────────────────────────────

@dataclass(frozen=True)
class Chat:
    """The parts of a message that ``deliver`` uses, for a result that answers no message."""

    bot: object
    chat_id: int
    photo: tuple = ()

    async def reply_text(self, text: str, **kwargs):
        return await self.bot.send_message(chat_id=self.chat_id, text=text, **kwargs)      # type: ignore[attr-defined]

    async def reply_photo(self, photo, **kwargs):
        return await self.bot.send_photo(chat_id=self.chat_id, photo=photo, **kwargs)      # type: ignore[attr-defined]


async def report(bot, ending: RunEnding) -> bool:
    """Registered with ``run_endings.set_sender``: tell the user how a run ended that they did not
    stop. Raises or returns False when nothing was sent; the runtime then sends its short notice."""
    lang = await run_blocking_db(get_user_language, ending.user_id)
    with language_context(lang):
        screen, png = await conclude(
            ending.user_id, ending.network, ending.run, done=ending.closed, held=ending.held is not False,
            ending=ending)
        await deliver(Chat(bot, ending.user_id), screen, png)
    return True


_settling: dict[tuple, int] = {}      # a check at work -> the newest tap on its button


async def settle(user_id: int, network: str, run: int, message, *, cancel: bool) -> None:
    """Check a stop again, after cancelling its leftover orders when ``cancel``."""
    key = (user_id, network, run, cancel)
    again = key in _settling
    _settling[key] = seq_of(message)
    if again:      # one check, one answer
        return
    try:
        if cancel:
            record, _entry = await run_blocking_db(_record_of, user_id, network, run)
            if record:
                await run_blocking_sdk(bot_runtime.retry_pending_cleanups, user_id, network, record)
        screen, png = await conclude(user_id, network, run)
    except Exception:  # noqa: BLE001 - nothing new is known, so the message stays as it is
        logger.warning("checking run %s of user %s again failed", run, user_id, exc_info=True)
        return
    finally:
        seq = _settling.pop(key)
    await deliver(message, screen, png, seq=seq)
