"""Put a ``screens.kit.Screen`` into the chat."""
from __future__ import annotations

import logging

from telegram.error import BadRequest

from src.nadobro.screens.kit import Screen

logger = logging.getLogger(__name__)

_NOT_EDITABLE = ("no text in the message", "can't be edited", "to edit not found")


async def _deliver(call, screen: Screen):
    """HTML first; the same words without formatting when Telegram cannot read it."""
    kwargs = {"reply_markup": screen.keyboard, "disable_web_page_preview": True}
    try:
        return await call(screen.text, parse_mode=screen.parse_mode, **kwargs)
    except BadRequest as exc:
        if "can't parse entities" not in str(exc).lower():
            raise
        logger.error("Telegram could not read a screen: %s", exc)
        return await call(screen.plain, **kwargs)


async def send(message, screen: Screen):
    """A new message in the chat of ``message``."""
    return await _deliver(message.reply_text, screen)


async def show(query, screen: Screen):
    """Draw ``screen`` over the message whose button was tapped. A PnL card stays where it
    is: the answer to its buttons is a new message."""
    message = query.message
    if getattr(message, "photo", None):
        return await send(message, screen)
    try:
        return await _deliver(query.edit_message_text, screen)
    except BadRequest as exc:
        reason = str(exc).lower()
        if "not modified" in reason:
            return None
        if any(x in reason for x in _NOT_EDITABLE):
            return await send(message, screen)
        raise


async def redraw(message, screen: Screen):
    """Draw ``screen`` over a message the bot sent earlier. Returns the message that shows it."""
    try:
        return await _deliver(message.edit_text, screen)
    except BadRequest as exc:
        reason = str(exc).lower()
        if "not modified" in reason:
            return message
        if any(x in reason for x in _NOT_EDITABLE):
            return await send(message, screen)
        raise
