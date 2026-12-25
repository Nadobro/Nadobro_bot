"""Routes ``x:<area>:...`` buttons, and what is typed while one of those pages is open.

An area module has ``async def tap(t: Tap) -> None`` and, when a page of it takes typed
text, ``async def typed(t: Tap, what: str, text: str) -> bool``. False means "not an
answer to my question": the text goes on to the normal chat (a typed trade, a question).

A button that moves money carries the network it was drawn for (``m`` or ``t``) and the
values it showed. The module compares both with a fresh read before it acts, and draws the
review again when they differ (``handlers/network_guard.py`` has the reasons).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib import import_module

from src.nadobro.handlers.network_guard import active_network
from src.nadobro.handlers.taps import show as _show
from src.nadobro.screens.kit import Screen

logger = logging.getLogger(__name__)

# area in the callback -> module in this package
AREAS = {
    "start": "start",
    "home": "daily", "run": "daily",
    "mm": "market_maker",
    "tr": "trade",
    "vol": "bots", "dn": "bots", "copy": "copying",
    "pf": "portfolio",
    "res": "results",
    "alerts": "alerts",
}
# Pages behind More belong to one module, whatever area their button is in.
ACCOUNT = {
    ("home", "more"): "more",
    ("pf", "cards"): "cards",
    ("pf", "disconnect"): "disconnect",
    ("pf", "switch"): "switch", ("pf", "switchretry"): "switch",
}
NETWORK = {"m": "mainnet", "t": "testnet"}
WAIT_KEY = "x_wait"  # user_data: {"area", "what", "network"} of the open page that takes text


@dataclass
class Tap:
    """One tapped button, or one typed answer (``query`` is None)."""
    telegram_id: int
    context: object
    area: str
    args: tuple[str, ...] = ()
    query: object = None
    message: object = None

    async def network(self) -> str | None:
        """The user's network now. None: it could not be read, so do nothing that sends."""
        return await active_network(self.telegram_id)

    async def still_on(self, tag: str) -> bool:
        """The button was drawn for the network the user is on now."""
        return NETWORK.get(tag) is not None and NETWORK[tag] == await self.network()

    async def show(self, screen: Screen):
        """Over the tapped message; below a typed one."""
        if self.query is not None:
            return await _show.show(self.query, screen)
        return await _show.send(self.message, screen)

    def wait_for(self, what: str, network: str) -> None:
        """Until the next tap, typed text is first offered to this area's ``typed``."""
        self.context.user_data[WAIT_KEY] = {"area": self.area, "what": what, "network": network}


def _module(area: str):
    name = AREAS.get(area)
    return import_module(f"src.nadobro.handlers.taps.{name}") if name else None


async def route(update, context, query, data: str, telegram_id: int) -> bool:
    """False when no area owns this button."""
    _, area, *args = data.split(":")
    tap = Tap(telegram_id, context, area, tuple(args), query, query.message)
    page = ACCOUNT.get((area, args[0] if args else ""))
    if page:
        await getattr(import_module("src.nadobro.handlers.taps.account"), page)(tap)
        return True
    module = _module(area)
    if module is None:
        return False
    await module.tap(tap)
    return True


async def typed(update, context, telegram_id: int, text: str) -> bool:
    """Offer typed text to the open page. True when the page took it."""
    waiting = context.user_data.get(WAIT_KEY)
    if not isinstance(waiting, dict):
        return False
    module = _module(waiting["area"])
    if module is None or waiting["network"] != await active_network(telegram_id):
        context.user_data.pop(WAIT_KEY, None)
        return False
    return await module.typed(Tap(telegram_id, context, waiting["area"], message=update.message), waiting["what"], text)
