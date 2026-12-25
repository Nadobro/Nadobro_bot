"""Stopping bots: the check screen, the stop itself, /stop_all, and the result of each.

The stop is ``strategy/bot_runtime``'s own. It runs behind the tap, so the message says at once
that the bot is stopping, and the result follows when Nado has confirmed it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import Optional

from telegram.error import TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking_db, run_blocking_sdk
from src.nadobro.handlers import account
from src.nadobro.handlers.account import Account
from src.nadobro.handlers.taps import daily
from src.nadobro.handlers.taps.endings import End, conclude, deliver, read_end, run_number, seq_of, _sync
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.screens import bots, results
from src.nadobro.screens import daily as screens
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime, pending_cleanup
from src.nadobro.strategy.strategy_registry import normalize_strategy_id
from src.nadobro.trading import copy_service

logger = logging.getLogger(__name__)

# (user, network, run), or (user, "all") for /stop_all -> the tap its progress message belongs to.
# The result replaces that message only while no other button was tapped after it.
_stopping: dict[tuple, Optional[int]] = {}


# ── before the stop ─────────────────────────────────────────────

def _is_stopping(a: Account) -> bool:
    user_id = a.facts.user_id
    return a.facts.stopping or (user_id, a.network, a.facts.run_id) in _stopping or (user_id, "all") in _stopping


def review_screen(a: Account, now: float) -> Screen:
    """What Stop does to the running bot, with the figures at hand. Home when none is running."""
    run, facts, f = a.bot, a.facts, a.figures or account.Figures(0)
    if run is None or _is_stopping(a):
        return daily.bot_screen(_marked(a), now)
    if facts.strategy == "vol":
        return bots.volume_stop(market=run.coin, held=run.size, held_value=run.value, traded=run.volume,
                                target=facts.state.get("target_volume_usd"), result=f.end_result,
                                run_id=run.run_id, network=a.network, updated_at=f.at)
    if facts.strategy == "dn":
        return bots.dn_stop(market=run.coin, bought=f.bought, bought_value=f.bought_value, shorted=f.shorted,
                            shorted_value=f.shorted_value, funding=f.funding, result=f.end_result,
                            run_id=run.run_id, network=a.network, updated_at=f.at)
    return screens.stop_review(
        run, network=a.network, end_result=f.end_result, others=[c for c in a.sizes if c != run.coin],
        own_size=f.own_size, own_orders=True if f.own_size is None else None, updated_at=f.at, now=now)


def _marked(a: Account) -> Account:
    return replace(a, bot=replace(a.bot, state=screens.STOPPING)) if a.bot and _is_stopping(a) else a


async def review(t: Tap) -> None:
    """Shows, stops nothing. Without a bot it opens the stop that is not confirmed yet, if there is one."""
    try:
        now = await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - see daily.draw()
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    unsettled = next((a for a in now.alerts if a.kind == screens.STOP_OPEN), None)
    if now.bot is None and unsettled:
        await daily.show_unsettled(t, now, unsettled)
        return
    await daily.draw(t, review_screen, now=now)


# ── the stop ────────────────────────────────────────────────────

async def stop_now(t: Tap, tag: str, run: str) -> None:
    """Stop the run the button was drawn for, whatever its size is by now: a stop is never refused
    for old figures. For another run or network the check is drawn again and nothing is stopped."""
    try:
        now = await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - the stop needs the same records
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    if now.bot is None or NETWORK.get(tag) != now.network or str(now.bot.run_id) != run:
        await daily.draw(t, review_screen, now=now)
        return
    mark = (t.telegram_id, now.network, now.bot.run_id)
    if _is_stopping(now):      # a second tap sends nothing
        if mark in _stopping:
            _stopping[mark] = seq_of(t.query.message)
        await t.show(screens.stopping(now.bot, network=now.network))
        return
    _stopping[mark] = seq_of(t.query.message)
    # The stop does not wait for Telegram, nor Telegram for the stop.
    drawing = asyncio.ensure_future(t.show(screens.stopping(now.bot, network=now.network)))
    fire_and_forget(_stop(t, now, mark, drawing), name=f"stop-{t.telegram_id}")
    await drawing


async def _stop(t: Tap, before: Account, mark: tuple, drawing: asyncio.Future) -> None:
    user_id, network, bot = t.telegram_id, before.network, before.bot
    assert bot is not None
    message = t.query.message
    try:
        ok, said = await run_blocking_sdk(bot_runtime.stop_user_bot, user_id, True)
        logger.info("stop of run %s user=%s ok=%s: %s", bot.run_id, user_id, ok, said)
    except Exception:  # noqa: BLE001 - its record in pending_cleanup says what is not confirmed
        logger.exception("stop of run %s failed user=%s", bot.run_id, user_id)
        ok = False
    await asyncio.wait({drawing}, timeout=10)
    if drawing.done() and not drawing.exception() and hasattr(drawing.result(), "edit_text"):
        message = drawing.result()
    try:
        if bot.run_id:
            screen, png = await conclude(user_id, network, bot.run_id, done=ok, held=bot.size != 0)
        else:
            screen, png = _without_session(before, ok), None
    except Exception:  # noqa: BLE001 - the user must hear something, and nothing is known
        logger.exception("the end of run %s could not be read user=%s", bot.run_id, user_id)
        screen, png = _unknown(before), None
    await deliver(message, screen, png, seq=_stopping.pop(mark, None))


def _unknown(before: Account) -> Screen:
    return results.stop_unconfirmed(strategy=before.facts.strategy, coin=before.facts.coin, network=before.network,
                                    run=before.facts.run_id, size=before.bot.size if before.bot else None,
                                    closed=None, cancelled=None)


def _without_session(before: Account, ok: bool) -> Screen:
    """A run whose session record is missing has no result to show."""
    if not ok:
        return _unknown(before)
    return results.stop_all_result(bots=[results.StoppedBot(
        before.facts.strategy, before.network, before.facts.coin, held=before.bot is None or before.bot.size != 0)],
        network=before.network, own_positions=None)


# ── /stop_all ───────────────────────────────────────────────────

_last_all: dict[int, list[tuple[str, End]]] = {}    # what the last /stop_all stopped, for "Check again"


def _running_everywhere(user_id: int) -> list[tuple[str, End, bool]]:
    """``(network, run, held a position)`` of every bot that is on, and of every stop still open."""
    found = []
    for network in NETWORK.values():
        known = set()
        state = bot_runtime.get_user_bot_state(user_id, network) or {}
        if state.get("running"):
            strategy, run = normalize_strategy_id(str(state.get("strategy"))), int(state.get("strategy_session_id") or 0)
            held = bool(account.run_holds(run, network, user_id)) if run else True
            found.append((network, End(run, strategy, account.coin_of(state.get("product"), strategy), "user",
                                       None, None), held))
            known.add(run)
        for _row, entry in pending_cleanup.list_entries(user_id, network):
            strategy, run = str(entry.get("strategy") or ""), run_number(entry)
            if run not in known and strategy in (*account.MODES, "vol", "dn"):
                found.append((network, End(run, strategy, account.coin_of(entry.get("product"), strategy), "user",
                                           None, None), True))
    return found


async def stop_all(user_id: int, message) -> None:
    """At once, on both networks, without a check screen."""
    shown = await _say_stopping_all(message)
    if (user_id, "all") in _stopping:
        return
    _stopping[(user_id, "all")] = None
    fire_and_forget(_stop_all(user_id, shown or message, seq_of(message) if shown else None),
                    name=f"stop-all-{user_id}")


async def _say_stopping_all(message):
    from src.nadobro.handlers.taps import show

    try:
        return await show.send(message, results.stopping_all())
    except TelegramError:      # the stop goes on without it
        logger.warning("progress of /stop_all not sent", exc_info=True)
        return None


async def _stop_all(user_id: int, message, seq: Optional[int]) -> None:
    before: Optional[list] = None
    copies: tuple = ()
    try:
        try:
            before = await run_blocking_db(_running_everywhere, user_id)
            copies = tuple(await run_blocking_db(copy_service.get_user_copies, user_id) or ())
        except Exception:  # noqa: BLE001 - only the wording of the answer needs them
            logger.warning("what runs for user=%s is not readable before /stop_all", user_id, exc_info=True)
        ok, said = await run_blocking_sdk(bot_runtime.stop_all_automation_for_user, user_id)
        logger.info("/stop_all user=%s ok=%s: %s", user_id, ok, said)
        finished = True
    except Exception:  # noqa: BLE001 - what is not confirmed is said below
        logger.exception("/stop_all failed user=%s", user_id)
        finished = False
    finally:
        _stopping.pop((user_id, "all"), None)
    if before is None:
        await deliver(message, screens.not_read(), seq=seq)
        return
    since = time.time()
    screen, ends = await _all_screen(user_id, before, copies, since, done=finished)
    _last_all[user_id] = [(network, end) for network, end in ends]
    await deliver(message, screen, seq=seq)
    for network, end in ends:
        # Every finished run comes with its PnL card.
        if end.confirmed and end.run:
            try:
                result, png = await conclude(user_id, network, end.run, done=True)
                await deliver(message, result, png)
            except Exception:  # noqa: BLE001 - the line above says that it has stopped
                logger.warning("result of run %s not sent user=%s", end.run, user_id, exc_info=True)


async def _all_screen(user_id: int, runs, copies, since: float, *, done: bool) -> tuple[Screen, list[tuple[str, End]]]:
    """One line per bot, each as far as it is confirmed."""
    for network in {network for network, _end, _held in runs}:
        await _sync(user_id, network)
    ends, lines = [], []
    for network, end, held in runs:
        try:
            now = await run_blocking_db(read_end, user_id, network, end.run, since=since, done=done)
        except Exception:  # noqa: BLE001 - an unread stop is an unconfirmed one
            logger.warning("end of run %s not readable user=%s", end.run, user_id, exc_info=True)
            now = end
        ends.append((network, now))
        lines.append(results.StoppedBot(end.strategy, network, end.coin or None, held, now.closed, now.cancelled))
    if copies:
        try:
            left = {c["mirror_id"] for c in await run_blocking_db(copy_service.get_user_copies, user_id) or ()}
        except Exception:  # noqa: BLE001 - as above
            logger.warning("copies not readable after /stop_all user=%s", user_id, exc_info=True)
            left = None
        for network in NETWORK.values():
            here = [c for c in copies if c["network"] == network]
            if here:
                closed = None if left is None else True if not left & {c["mirror_id"] for c in here} else None
                lines.append(results.StoppedBot("copy", network, held=any(c["open_positions"] for c in here),
                                                closed=closed))
    network, own = "mainnet", None
    try:
        mine = await account.load(user_id)
        network = mine.network
        if mine.positions is not None and (mine.account_at or 0) >= since:
            own = [(p.coin, "long" if p.long else "short") for p in mine.positions]
    except Exception:  # noqa: BLE001 - said as "Positions you opened yourself stay open"
        logger.warning("own positions not readable user=%s", user_id, exc_info=True)
    return results.stop_all_result(bots=lines, network=network, own_positions=own), ends


async def check_all(user_id: int, message) -> None:
    """"Check again" under the answer of /stop_all. Only reads."""
    seq = seq_of(message)
    try:
        runs = [(network, end, True) for network, end in _last_all.get(user_id, ())]
        if not runs:
            runs = await run_blocking_db(_running_everywhere, user_id)
        copies = tuple(c for c in await run_blocking_db(copy_service.get_user_copies, user_id) or ()
                       if c.get("stop_requested"))
        screen, _ends = await _all_screen(user_id, runs, copies, time.time(), done=False)
    except Exception:  # noqa: BLE001 - nothing new is known, so the message stays
        logger.warning("checking /stop_all again failed user=%s", user_id, exc_info=True)
        return
    await deliver(message, screen, seq=seq)
