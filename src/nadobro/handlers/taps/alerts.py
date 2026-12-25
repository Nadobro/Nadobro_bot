"""Alerts: the list, setting one from buttons or from a sentence, removing one.

An alert moves no money, so it is set without a review. What it is judged on (price, funding,
position) is read from Nado off the event loop and for a few seconds at most; what is not known
then refuses nothing, and the scan judges the alert later.

Every button carries the network it was drawn for. The alerts of Mainnet and Testnet are
numbered apart: a button of the other network sets and removes nothing.
"""
from __future__ import annotations

import functools
import logging
import re

from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_sdk_capped
from src.nadobro.handlers.intent_parser import parse_interaction_intent, parse_position_management_intent
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.handlers.taps.trade import POPULAR
from src.nadobro.notify import alert_service, alert_text
from src.nadobro.notify.alert_service import Now
from src.nadobro.notify.alert_text import ABOVE, BELOW, KINDS, PNL, PRICE, kind_of, metric_of
from src.nadobro.screens import alerts as screens
from src.nadobro.screens.alerts import PriceAlert
from src.nadobro.trading import manual_trade

logger = logging.getLogger(__name__)

READ_SECONDS = 4.0      # a page does not wait longer for Nado


def _forget(t: Tap) -> None:
    """No page of this chat waits for typed text any more."""
    if t.context is not None:
        t.context.user_data.pop(WAIT_KEY, None)


def _wait(t: Tap, what: str, network: str) -> None:
    if t.context is not None:
        t.wait_for(what, network)


async def tap(t: Tap) -> None:
    what, *rest = t.args or ("list",)
    # Another network than the button's, or one that cannot be read: nothing is set or removed.
    if what == "list" or not rest or not await t.still_on(rest[0]):
        await show_list(t)
        return
    network, values = NETWORK[rest[0]], rest[1:]
    if what == "new":
        await coin_page(t, network)
    elif what == "coin" and values:
        await kind_page(t, network, values[0])
    elif what == "kind" and len(values) >= 2:
        await value_page(t, network, values[0], values[1])
    elif what == "del" and values:
        await remove(t, network, values[0])
    else:
        await show_list(t, network)


async def typed(t: Tap, what: str, text: str) -> bool:
    """A coin name on the coin page, the level on the page that asks for it."""
    page, *where = what.split(":")
    network = t.context.user_data[WAIT_KEY]["network"]
    if page == "coin":
        name = text.strip()
        # One word is a name. Anything longer is a sentence for the chat.
        if not re.fullmatch(r"[A-Za-z0-9.\-]{1,20}", name) or name.lower() in ("stop", "confirm", "cancel"):
            return False
        if alert_text.parse(name, ()) is not None:      # "alerts"
            return False
        await kind_page(t, network, name)
        return True
    if page == "value" and len(where) == 2:
        coin, kind = where
        value = alert_text.typed_value(text, kind)
        if value is not None:
            await create(t, network, coin, kind, value)
        elif await run_blocking(_is_chat_command, text, network):
            return False
        else:
            # Asked again, and the page keeps waiting: one typo used to end it, and the
            # corrected price then set nothing.
            await value_page(t, network, coin, kind, not_a_number=True)
        return True
    return False


def _is_chat_command(text: str, network: str) -> bool:
    """Is this a request to the bot, not a failed try at the number asked for?

    Deliberately narrow: whatever is not recognised is asked for again. Nothing that starts
    like a number passes, and neither does "sl 1.5", which the chat would apply to a live
    position without a confirmation. A desk order counts when it names a product and a size;
    the desk shows its own confirm card. Blocking: it may load the product catalog."""
    if alert_text.parse(text, ()) is not None:
        return True
    words = text.split()
    if not words or not words[0][0].isalpha():
        return False
    if not any(ch.isdigit() for ch in text):
        return len(words) >= 2 or text.lower() == "stop"
    managed = parse_position_management_intent(text, network=network)
    if managed:
        return managed.get("action") in ("close_all", "limit_close", "close_market", "close_unclear")
    if parse_interaction_intent(text, network=network):
        return True
    from src.nadobro.trading import desk_parser, desk_plans

    if not desk_parser.looks_like_desk_text(text):
        return False
    perps, spots = desk_plans.resolve_catalogs(network)
    order = desk_parser.parse_desk_intent(text, perp_symbols=perps, spot_symbols=spots, allow_llm=False)
    return order.plan is not None and not order.clarify


# ── reading ─────────────────────────────────────────────────────

async def _markets(network: str) -> list[str]:
    try:
        return await run_blocking_sdk_capped(manual_trade.markets, network, False,
                                             timeout_seconds=READ_SECONDS, default=[]) or []
    except Exception:  # noqa: BLE001 - the page says that Nado has no such market
        logger.warning("alerts: markets of %s unread", network, exc_info=True)
        return []


async def _market(name: str, network: str) -> str | None:
    wanted = str(name or "").strip().upper().removesuffix("-PERP")
    return next((n for n in await _markets(network) if n.upper() == wanted), None)


async def _read(t: Tap, network: str, coin: str, *what: str) -> Now:
    """What Nado says now. Unknown after ``READ_SECONDS``: the page is shown without it."""
    try:
        return await run_blocking_sdk_capped(alert_service.read_now, t.telegram_id, network, coin, what,
                                             timeout_seconds=READ_SECONDS, default=Now())
    except Exception:  # noqa: BLE001 - read_now does not raise; the pool may
        logger.warning("alerts: %s not read for user=%s", coin, t.telegram_id, exc_info=True)
        return Now()


# ── the list ────────────────────────────────────────────────────

async def show_list(t: Tap, network: str | None = None) -> None:
    """``t`` may be a tap, a typed sentence or a command."""
    from src.nadobro.handlers.taps.account import no_network

    _forget(t)
    network = network or await t.network()
    if network is None:
        await no_network(t)
        return
    try:
        rows = await run_blocking_db(alert_service.get_user_alerts, t.telegram_id, network)
    except Exception:  # noqa: BLE001 - never "No alerts" for alerts that could not be read
        logger.warning("alerts of user=%s unread", t.telegram_id, exc_info=True)
        await t.show(screens.not_read(network=network))
        return
    items = [PriceAlert(_coin(r.get("product")), r["condition"], float(r.get("target") or 0), int(r["id"]))
             for r in rows if r.get("kind") != "vault_deposit" and r.get("condition") in KINDS]
    watch = any(r.get("kind") == "vault_deposit" for r in rows)
    await t.show(screens.alerts(items, network=network, vault_watch=watch))


def _coin(name) -> str:
    return str(name or "").upper().removesuffix("-PERP")


async def remove(t: Tap, network: str, alert_id: str) -> None:
    try:
        await run_blocking_db(functools.partial(alert_service.delete_alert, t.telegram_id, int(alert_id), network))
    except ValueError:
        pass                                # not a number: no alert of this page
    except Exception:  # noqa: BLE001 - the list that follows still shows it
        logger.warning("alert %s of user=%s not removed", alert_id, t.telegram_id, exc_info=True)
    await show_list(t, network)


# ── setting one ─────────────────────────────────────────────────

async def coin_page(t: Tap, network: str, missing: str | None = None) -> None:
    names = await _markets(network)
    coins = [c for c in POPULAR if c in names] or names[:9]
    await t.show(screens.coin_page(network=network, coins=coins, missing=missing))
    _wait(t, "coin", network)


async def kind_page(t: Tap, network: str, name: str) -> None:
    coin = await _market(name, network)
    if coin is None:
        await coin_page(t, network, missing=name)
        return
    _forget(t)
    now = await _read(t, network, coin, PRICE)
    await t.show(screens.kind_page(coin, network=network, price=now.price))


async def value_page(t: Tap, network: str, name: str, kind: str, *, not_a_number: bool = False) -> None:
    coin = await _market(name, network)
    if coin is None:
        await coin_page(t, network, missing=name)
        return
    if kind not in KINDS:
        await kind_page(t, network, coin)
        return
    now = await _read(t, network, coin, metric_of(kind))
    if metric_of(kind) == PNL and now.position is False:
        _forget(t)
        await t.show(screens.refused(screens.NO_POSITION, PriceAlert(coin, kind, 0), network=network))
        return
    await t.show(screens.value_page(coin, kind, network=network, now=now.of(kind), not_a_number=not_a_number))
    _wait(t, f"value:{coin}:{kind}", network)


async def create(t: Tap, network: str, coin: str, kind: str, value: float, now: Now | None = None) -> None:
    """Set the alert and say so, or say why nothing was set."""
    if now is None:
        now = await _read(t, network, coin, metric_of(kind))
    try:
        result = await run_blocking_db(functools.partial(
            alert_service.create_alert, t.telegram_id, coin, kind, value, network=network, now=now))
    except Exception:  # noqa: BLE001 - the user typed a number and hears what became of it
        logger.exception("alert not set user=%s coin=%s kind=%s", t.telegram_id, coin, kind)
        result = {"success": False, "refused": alert_service.NOT_SAVED}
    alert = PriceAlert(coin, kind, value, int(result.get("alert_id") or 0))
    if result.get("success"):
        _forget(t)
        await t.show(screens.alert_set(alert, network=network, now=now.of(kind)))
        return
    reason = result.get("refused") or alert_service.NOT_SAVED
    if reason == alert_service.UNKNOWN_COIN:
        await coin_page(t, network, missing=coin)
        return
    await t.show(screens.refused(reason, alert, network=network, now=now.of(kind), most=alert_service.MOST))
    if reason in (alert_service.PASSED, alert_service.DUPLICATE, alert_service.NOT_SAVED):
        _wait(t, f"value:{coin}:{kind}", network)     # the next number typed is another try
    else:
        _forget(t)


# ── a sentence ──────────────────────────────────────────────────

async def said(t: Tap, text: str) -> bool:
    """"alert me when BTC hits 70k", "my alerts", "remove my BTC alert". False: not an order
    about alerts, so the text goes on to the trade parsers and the chat."""
    from src.nadobro.handlers.taps.account import no_network

    if not alert_text.mentions(text):
        return False
    network = await t.network()
    asked = alert_text.parse(text, await _markets(network) if network else ())
    if asked is None:
        return False
    _forget(t)
    if network is None:
        await no_network(t)
    elif asked.action == alert_text.LIST:
        await show_list(t, network)
    elif asked.coin is None:
        await coin_page(t, network, missing=asked.unknown)
    elif asked.value is None:
        if asked.kind:
            await value_page(t, network, asked.coin, asked.kind)
        else:
            await kind_page(t, network, asked.coin)
    else:
        now = await _read(t, network, asked.coin, asked.metric)
        kind = asked.kind
        if kind is None:
            # "hits 70k" names no direction: it is the side the level lies on from here.
            current = now.of(kind_of(asked.metric, ABOVE))
            if current is None:
                await kind_page(t, network, asked.coin)
                return True
            kind = kind_of(asked.metric, BELOW if asked.value < current else ABOVE)
        await create(t, network, asked.coin, kind, asked.value, now)
    return True


# ── buttons and menu words of older messages ────────────────────

async def old_button(t: Tap, data: str) -> None:
    """``alert:*``. None of them removes anything: an old "delete" button names no network."""
    _, action, *values = data.split(":")
    network = await t.network()
    if network is None or action not in ("set", "product", "cond"):
        await show_list(t, network)
    elif action == "product" and values:
        await kind_page(t, network, values[0])
    elif action == "cond" and len(values) >= 2:
        await value_page(t, network, values[0], values[1])
    else:
        await coin_page(t, network)
