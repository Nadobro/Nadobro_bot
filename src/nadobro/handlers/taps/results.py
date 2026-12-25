"""The buttons under a result: ``x:res:...``."""
from __future__ import annotations

from telegram.error import TelegramError

from src.nadobro.core.async_utils import fire_and_forget
from src.nadobro.handlers.taps.endings import settle
from src.nadobro.handlers.taps.router import NETWORK, Tap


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
    else:
        from src.nadobro.handlers.portfolio_handler import _handle_portfolio

        await _handle_portfolio(t.query, "portfolio:view", t.telegram_id)
