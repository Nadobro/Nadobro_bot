"""Buttons of the Volume and Delta Neutral cards. Here: stopping them."""
from __future__ import annotations

from src.nadobro.handlers.taps import daily, stopping
from src.nadobro.handlers.taps.router import Tap


async def tap(t: Tap) -> None:
    what, *rest = t.args or ("",)
    if what == "stop":
        await stopping.review(t)
    elif what == "stopok" and len(rest) >= 2:
        await stopping.stop_now(t, rest[0], rest[1])
    else:
        await daily.home(t)
