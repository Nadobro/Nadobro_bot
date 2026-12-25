"""The ``portfolio:...`` buttons, today's and those in older messages.

The pages are in ``taps/portfolio.py``, the PnL cards in ``pnl_cards.py``. A button that opens
a review carries the network of the page it was on (``network_guard.bind_cb``)."""
from __future__ import annotations

import logging

from telegram.constants import ParseMode

from src.nadobro.core.async_utils import run_blocking_db
from src.nadobro.handlers import pnl_cards
from src.nadobro.handlers.callbacks import _edit_loc
from src.nadobro.handlers.network_guard import network_unknown_query, unbind_cb
from src.nadobro.handlers.taps import portfolio as pages
from src.nadobro.handlers.taps.router import Tap

logger = logging.getLogger(__name__)


async def _handle_portfolio(query, data, telegram_id):
    data, built = unbind_cb(data)
    action, *rest = data.split(":")[1:] or ["view"]
    tap = Tap(int(telegram_id), None, "pf", tuple(rest), query, query.message)
    page = pages.number(rest[0]) if rest else 0

    if action in ("close_all_confirm", "close_all_yes"):
        # "close_all_yes" was the red button of the old question, which listed nothing.
        await pages.close_all_review(tap, built)
    elif action in ("cancel_all_confirm", "cancel_all_yes"):
        await pages.cancel_all_review(tap, built)
    elif action == "cancel_order" and len(rest) > 1 and rest[0] == "d":
        await pages.cancel_order(tap, built, rest[1])
    elif action in ("orders", "cancel_order"):
        # An older cancel button that carries only a place in a list cancels nothing.
        await pages.orders(tap, page if action == "orders" else 0)
    elif action == "positions" and rest[:1] == ["ord"]:
        await pages.orders(tap, pages.number(rest[1]) if len(rest) > 1 else 0)
    elif action == "history":
        await pages.history(tap, page)
    elif action in ("performance", "analytics"):
        await pages.history(tap, page, bots=True)
    elif action in ("session_trades", "hours", "share_pnl"):
        network = await tap.network()
        if network is None:
            await network_unknown_query(query, kind=action, telegram_id=telegram_id, reply_markup=pages.way_out())
        elif action == "share_pnl":
            await pnl_cards.send(query, tap.telegram_id, network, tap.args)
        elif action == "hours":
            await _run_analysis(query, tap, network)
        else:
            await _run_trades(query, tap, network)
    else:  # view, refresh, and the old positions list
        await pages.portfolio(tap, rest[0] if rest and action in ("view", "refresh") else "24h",
                              force=action == "refresh")


async def _run_trades(query, tap: Tap, network: str) -> None:
    from src.nadobro.handlers.performance_view import render_session_trades_view

    run, page = (tap.args + ("", ""))[:2]
    if not run.isdigit():
        await pages.history(tap, bots=True)
        return
    text, kb = await run_blocking_db(render_session_trades_view, tap.telegram_id, network, int(run), pages.number(page))
    await _edit_loc(query, text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def _run_analysis(query, tap: Tap, network: str) -> None:
    from src.nadobro.handlers.performance_view import render_hours_view

    text, kb = await run_blocking_db(render_hours_view, tap.telegram_id, network)
    await _edit_loc(query, text, reply_markup=kb, parse_mode=ParseMode.HTML)

