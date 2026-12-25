"""Buttons of the Volume and Delta Neutral cards. Here: stopping them and closing what is left."""
from __future__ import annotations

from src.nadobro.handlers.taps import daily, stopping
from src.nadobro.handlers.taps.router import Tap


async def tap(t: Tap) -> None:
    what, *rest = t.args or ("",)
    if what == "stop":
        await stopping.review(t)
    elif what == "stopok" and len(rest) >= 2:
        await stopping.stop_now(t, rest[0], rest[1])
    elif what == "close" and len(rest) == 4:
        await close_side(t, *rest)
    else:
        await daily.home(t)


async def close_side(t: Tap, tag: str, market: str, side: str, size: str) -> None:
    """The review for one open side: close the short, or sell the coins. Sends nothing itself."""
    from src.nadobro.handlers.taps import portfolio, trade

    try:
        amount = float(size)
    except ValueError:
        amount = 0.0
    there = Tap(t.telegram_id, t.context, "tr", ("close", tag, market, "all"), t.query, t.message)
    if side == "short":
        await trade.tap(there)
    elif side == "long" and amount > 0 and await t.still_on(tag):
        await trade.open_ticket(there, coin=market, spot=True, long=False, by=("size", amount), review=True)
    else:
        await portfolio.portfolio(t)
