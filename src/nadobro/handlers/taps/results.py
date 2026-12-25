"""The buttons under a result: ``x:res:...``."""
from __future__ import annotations

from telegram.error import BadRequest

from src.nadobro.handlers.taps.router import Tap


async def hide(tap: Tap) -> None:
    """Take a card that was opened from History out of the chat."""
    try:
        await tap.query.message.delete()
    except BadRequest:  # Telegram deletes nothing older than 48 hours
        await tap.query.edit_message_reply_markup(reply_markup=None)


async def tap(t: Tap) -> None:
    if t.args[:1] == ("hide",):
        await hide(t)
