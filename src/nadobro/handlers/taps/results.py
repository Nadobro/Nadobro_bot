"""The buttons under a result: ``x:res:...``."""
from __future__ import annotations

import asyncio
import logging

from telegram.error import TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking_sdk
from src.nadobro.handlers import network_guard
from src.nadobro.handlers.taps.endings import conclude, deliver, open_sides, seq_of, settle
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.screens import results as screens
from src.nadobro.screens.kit import plain
from src.nadobro.strategy import bot_runtime

logger = logging.getLogger(__name__)

_closing: set[tuple] = set()      # (user, network, run) of a close of both sides at work


async def tap(t: Tap) -> None:
    what, *rest = t.args or ("",)
    message = t.query.message
    if what == "hide":
        try:
            await message.delete()
        except TelegramError:
            await t.query.edit_message_reply_markup(None)      # too old to delete
    elif what == "checkall":
        from src.nadobro.handlers.taps import stopping

        fire_and_forget(stopping.check_all(t.telegram_id, message), name=f"check-all-{t.telegram_id}")
    elif what in ("check", "cancel") and len(rest) == 2 and rest[0] in NETWORK and rest[1].isdigit():
        # Reading and cancelling belong to the network the run was on, whatever the user is on now.
        fire_and_forget(settle(t.telegram_id, NETWORK[rest[0]], int(rest[1]), message, cancel=what == "cancel"),
                        name=f"settle-{t.telegram_id}")
    elif ((what, len(rest)) in (("both", 2), ("bothok", 4))) and rest[0] in NETWORK and rest[1].isdigit():
        # Not awaited: it reads Nado, and the next tap does not wait for that.
        fire_and_forget(_close_both(t, rest[0], int(rest[1]), rest[2:]), name=f"sides-{t.telegram_id}")
    else:
        from src.nadobro.handlers.taps import portfolio

        await portfolio.portfolio(t)


async def _close_both(t: Tap, tag: str, run: int, agreed: list[str]) -> None:
    """The review of what a finished Delta Neutral run still holds, and the close the user agreed to
    there. ``agreed``: the two sizes the review showed, if any. With other sizes by now it is drawn again."""
    user_id, network, key = t.telegram_id, NETWORK[tag], (t.telegram_id, NETWORK[tag], run)
    now = await t.network()
    if not network_guard.same_network(network, now):
        await network_guard.refuse_query(t.query, kind="close_both", built=network, current=now, telegram_id=user_id)
        return
    if key in _closing:      # a second tap sends nothing
        return
    _closing.add(key)
    seq = seq_of(t.query.message)
    try:
        try:
            coin, sides = await open_sides(user_id, network, run)
        except Exception:  # noqa: BLE001 - nothing is known, so nothing may be sent
            logger.warning("sides of run %s user=%s not readable", run, user_id, exc_info=True)
            coin, sides = "", None
        if not sides:      # closed meanwhile, or not read: the message of the run says which
            fire_and_forget(settle(user_id, network, run, t.query.message, cancel=False), name=f"settle-{user_id}")
            return
        looking = seq_of(t.query.message) == seq      # else no page is drawn over the one they went to
        if len(sides) == 1 and looking:
            from src.nadobro.handlers.taps import bots

            (size, _value), = sides
            await bots.close_side(t, tag, coin, "short" if size < 0 else "long", plain(abs(size)))
        if len(sides) == 1:
            return
        (short, short_value), (bought, bought_value) = sides
        if agreed != [plain(bought), plain(abs(short))]:
            if looking:
                await t.show(screens.close_both(coin=coin, network=network, run=run, bought=bought,
                                                bought_value=bought_value, short=abs(short), short_value=short_value))
            return
        await _close_now(t, key, coin, seq if looking else None)
    finally:
        _closing.discard(key)


async def _close_now(t: Tap, key: tuple, coin: str, seq: int | None) -> None:
    """``seq``: the tap the message still belongs to, None when the user has left it."""
    user_id, network, run = key
    message = t.query.message
    # The close does not wait for Telegram.
    drawing = asyncio.ensure_future(_say_closing(t, coin, network) if seq is not None else asyncio.sleep(0))
    try:
        said = await run_blocking_sdk(bot_runtime.close_ended_dn_run, user_id, network, run)
        logger.info("close of both sides of run %s user=%s: %s", run, user_id, said)
    except Exception:  # noqa: BLE001 - what is still open is read below
        logger.exception("close of both sides of run %s failed user=%s", run, user_id)
    await asyncio.wait({drawing}, timeout=10)
    if drawing.done() and not drawing.exception() and hasattr(drawing.result(), "edit_text"):
        message = drawing.result()
    try:
        screen, png = await conclude(user_id, network, run)
    except Exception:  # noqa: BLE001 - the user must hear something, and nothing is known
        logger.exception("the end of run %s could not be read user=%s", run, user_id)
        screen, png = screens.stop_unconfirmed(strategy="dn", coin=coin, network=network, run=run, closed=None,
                                               cancelled=None), None
    await deliver(message, screen, png, seq=seq)


async def _say_closing(t: Tap, coin: str, network: str):
    try:
        return await t.show(screens.closing_both(coin=coin, network=network))
    except TelegramError:      # the close goes on without it
        logger.warning("progress of a close not drawn user=%s", t.telegram_id, exc_info=True)
        return None
