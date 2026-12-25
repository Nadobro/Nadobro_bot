"""Trading by hand: the ticket and its pages, the order, one position, its exits, closing it.

``screens/trade.py`` lists the buttons. The ticket lives in memory only: after a restart its
buttons say that it is out of date and send nothing."""
from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING
from types import SimpleNamespace

from src.nadobro.core.async_utils import (
    fire_and_forget, run_blocking, run_blocking_db, run_blocking_exec, run_blocking_sdk_capped,
)
from src.nadobro.handlers import network_guard
from src.nadobro.handlers.pnl_cards import printed
from src.nadobro.handlers.render_utils import plain_text_fallback
from src.nadobro.handlers.taps import show as _show
from src.nadobro.handlers.taps.endings import picture_wanted
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.i18n import get_active_language, localize_text
from src.nadobro.screens import kit, results, trade as screens
from src.nadobro.screens.trade import ALL, HALF, OFF, Exit, Order
from src.nadobro.trading import manual_trade, trade_service
from src.nadobro.trading.trading_readiness import check_trading_readiness
from src.nadobro.users.settings_service import get_user_settings
from src.nadobro.utils.text_intent import plain_numbers

logger = logging.getLogger(__name__)

DRAFT = "trade_card_session"      # user_data: cleared by a network switch and a new wallet link
SENT = "trade_ticket_sent"        # user_data: the ticket whose order went out last
BUSY = "trade_busy"               # user_data: closes and exits that are at work now
GREEN_SECONDS = 300               # after this a review is drawn again before it sends
NADO_SECONDS = 4.0                # a page does not wait longer for one figure
RECORD_WAITS = (0, 2, 3, 5)       # seconds before each look for Nado's record of a close
FILL_WAITS = (1, 3)               # and of a spot order
POPULAR = ("BTC", "ETH", "SOL", "XRP", "HYPE", "BNB", "DOGE", "SUI", "ZEC")
SL_CHOICES, TP_CHOICES = (10, 20), (20, 50)
UNREAD = object()                 # None already means "nothing is open" or "no bot"


@dataclass
class Draft:
    """``by``: what the user chose the size as: ("margin" | "position", dollars) or ("size", coins).
    ``sl``/``tp``: OFF, ("percent", of the margin) or ("price", price)."""
    id: str
    network: str
    coin: str
    leverage: float
    spot: bool = False
    long: bool = True
    by: tuple = ("margin", 100)
    at: float | None = None
    sl: object = ("percent", 20)
    tp: object = OFF
    picked: tuple | None = None    # (kind, choice, the price on its Save button), not saved yet
    reviewed: tuple | None = None  # (Order, held, time) under the green button


@dataclass(frozen=True)
class Figures:
    rules: manual_trade.Rules | None
    price: float | None
    balance: dict | None
    slippage: float


def _new_id() -> str:
    return secrets.token_hex(4)


def _bot_name(strategy: str) -> str:
    return kit.word({"vol": "Volume", "dn": "Delta Neutral", "copy": "Copy trading"}.get(strategy, "Market Maker"))


# ── reading ─────────────────────────────────────────────────────

async def _ask(fn, *args, default=None, seconds: float = NADO_SECONDS, **kwargs):
    """The answer, or ``default`` when there was none in time."""
    try:
        return await run_blocking_sdk_capped(fn, *args, timeout_seconds=seconds, default=default, **kwargs)
    except Exception:  # noqa: BLE001 - every caller shows "unknown" or refuses
        logger.warning("trade: %s failed", getattr(fn, "__name__", fn), exc_info=True)
        return default


async def _price(uid: int, network: str, rules) -> float | None:
    book = await _ask(manual_trade.market_price, uid, network, rules.product_id) if rules else None
    return float(book["mid"]) if book else None


async def _nothing():
    return None


async def _settings(uid: int) -> dict:
    try:
        return (await run_blocking_db(get_user_settings, uid))[1] or {}
    except Exception:  # policy: degrade-ok(the defaults are shown on the ticket and its review)
        logger.warning("trade: settings of user %s not read", uid, exc_info=True)
        return {}


async def _figures(uid: int, d: Draft, *, account: bool = True) -> Figures:
    rules = await _ask(manual_trade.rules, d.coin, d.network, d.spot)
    price, balance, settings = await asyncio.gather(
        _price(uid, d.network, rules),
        _ask(manual_trade.balance, uid, d.network) if account else _nothing(),
        _settings(uid))
    return Figures(rules, price, balance, float(settings.get("slippage") or 1))


# ── from the draft to the order ─────────────────────────────────

def _level(choice, entry, order_size, long: bool, leverage, rules, rate, *, stop: bool):
    """An exit choice as a price and its result. None: it cannot be told yet."""
    if choice == OFF:
        return OFF
    kind, value = choice
    step = rules.price_step if rules else None
    if kind == "price":
        price, chosen = manual_trade.on_tick(value, step), None
    else:
        price = manual_trade.exit_price(entry, long, stop, price_step=step, size=order_size, leverage=leverage,
                                        **{kind: value})
        chosen = value
    if price is None:
        return None
    return Exit(price, manual_trade.result_at(price, entry, order_size, long, rate), chosen)


def _order(d: Draft, f: Figures) -> Order:
    rules, price = f.rules, None if f.price is None else manual_trade._d(f.price)
    entry = manual_trade._d(d.at) if d.at is not None else price
    leverage = None if d.spot else manual_trade._d(d.leverage)
    kind, value = d.by
    value = manual_trade._d(value)
    dollars = value * leverage if kind == "margin" and leverage else value
    size = value if kind == "size" else dollars / entry if entry else None
    asked, size = size, manual_trade.whole_steps(size, rules.size_step if rules else None)
    if kind != "size" and size is not None and rules.smallest and size * entry < rules.smallest <= asked * entry:
        size += manual_trade._d(rules.size_step)  # "$100" where $100 is the least: rounding down must not refuse it
    position = None if size is None or entry is None else size * entry
    margin = None
    if not d.spot:
        margin = value if kind == "margin" else None if position is None else kit.cents(position / leverage)
    waits = d.at is not None
    # A price the market has reached already fills at once, and pays what a market order pays.
    rests = waits and price is not None and (entry < price if d.long else entry > price)
    market = (rules.maker if rests else rules.taker) if rules else None
    rate = None if rules is None else market + rules.nadobro
    order = Order(
        network=d.network, coin=d.coin, long=d.long, size=size, position=None if position is None else kit.cents(position),
        price=price, margin=margin, leverage=leverage, at=d.at, spot=d.spot,
        worst=None if waits or rules is None else manual_trade.worst_price(price, d.long, f.slippage, rules.price_step),
        fee=None if position is None or rate is None else position * manual_trade._d(rate),
        nadobro_fee=None if position is None or rules is None else position * manual_trade._d(rules.nadobro),
    )
    if d.spot or waits:
        return order
    return replace(order, **{
        name: _level(choice, price, size, d.long, leverage, rules, rate, stop=name == "stop")
        for name, choice in (("stop", d.sl), ("take_profit", d.tp))})


def _limits(d: Draft, order: Order, f: Figures) -> tuple:
    """``(smallest, largest)`` margin, on spot the amount in dollars, that goes through now."""
    rules, entry = f.rules, order.at or order.price
    if rules is None or entry is None:
        return None, None
    D, leverage = manual_trade._d, order.leverage or 1
    smallest = None
    if rules.smallest and rules.size_step:
        step = D(rules.size_step)
        steps = (D(rules.smallest) / D(entry) / step).to_integral_value(rounding=ROUND_CEILING)
        smallest = steps * step * D(entry) * D("1.01") / leverage  # room for the price to move
    if f.balance is None:
        return smallest, None
    room = D("0.995")
    if not d.spot:
        rate = D(rules.taker + rules.nadobro)
        largest = D(f.balance.get(0, 0)) * min(manual_trade.USABLE, 1 / (1 + rate * leverage)) * room
    elif d.long:
        largest = D(f.balance.get(0, 0)) * D("0.98") * room
    else:
        largest = D(f.balance.get(rules.product_id, 0)) * D("0.999") * D(entry) * room
    return smallest, max(D(0), largest)


# ── the ticket ──────────────────────────────────────────────────

def _draft(t: Tap, ticket_id: str) -> Draft | None:
    d = t.context.user_data.get(DRAFT)
    return d if isinstance(d, Draft) and d.id == ticket_id else None


async def _no_network(t: Tap) -> None:
    how = dict(kind="trade", telegram_id=t.telegram_id, reply_markup=kit.keyboard([kit.button("Home", kit.HOME)]))
    if t.query is not None:
        await network_guard.network_unknown_query(t.query, **how)
    else:
        await network_guard.network_unknown_message(t.message, **how)


async def _other_network(t: Tap, built, current) -> None:
    await network_guard.refuse_query(
        t.query, kind="trade", built=built, current=current, telegram_id=t.telegram_id, notice="trade",
        reply_markup=kit.keyboard([kit.button("Trade", screens.START), kit.button("Home", kit.HOME)]))


async def _ready(t: Tap, *, paused: bool = False) -> bool:
    """Setup is done and the wallet can trade (``paused``: and trading is not paused), else says so."""
    readiness = await run_blocking(check_trading_readiness, t.telegram_id, block_when_paused=paused)
    if readiness.ok:
        return True
    from src.nadobro.handlers.callbacks import _show_trading_readiness_block
    from src.nadobro.handlers.taps import start

    if await start.not_connected(replace(t, area="start")):
        return False
    below = t.query or SimpleNamespace(message=t.message, edit_message_text=t.message.reply_text)
    await _show_trading_readiness_block(below, readiness)
    return False


async def open_ticket(t: Tap, *, coin: str | None = None, spot: bool = False, review: bool = False, **chosen) -> None:
    """A new ticket. ``chosen``: fields of the draft the user already gave; ``review`` skips to the check."""
    network = await t.network()
    if network is None:
        await _no_network(t)
        return
    if not await _ready(t):
        return
    typed_name = coin
    if coin is not None:
        coin = await _ask(manual_trade.find_market, coin, network, spot, default=coin)
    if chosen.get("leverage") is None:
        chosen["leverage"] = float((await _settings(t.telegram_id)).get("default_leverage") or 3)
    d = Draft(id=_new_id(), network=network, coin=coin or "ETH", spot=spot, **chosen)
    t.context.user_data[DRAFT] = d
    if typed_name is not None and coin is None:
        await _page(t, d, "spot" if spot else "market", missing=typed_name)
        return
    await (_review(t, d) if review else _ticket(t, d))


async def _ticket(t: Tap, d: Draft) -> None:
    t.context.user_data.pop(WAIT_KEY, None)  # what a page asked for is answered
    f = await _figures(t.telegram_id, d)
    if f.rules and d.leverage > f.rules.highest_leverage and not d.spot:
        d.leverage = f.rules.highest_leverage
    order = _order(d, f)
    free = held = None
    if f.balance is not None:
        free = f.balance.get(0, 0)
        held = f.balance.get(f.rules.product_id, 0) if f.rules and d.spot else None
    await t.show(screens.ticket(order, ticket_id=d.id, free=free, held=held, updated_at=time.time()))


async def _page(t: Tap, d: Draft, name: str, *, missing: str | None = None) -> None:
    if name in ("market", "spot"):
        spot = name == "spot"
        names = await _ask(manual_trade.markets, d.network, spot, default=[])
        coins = names[:9] if spot else [c for c in POPULAR if c in names] or names[:9]
        order = Order(d.network, d.coin, d.long, None, None, None, spot=d.spot)
        await t.show(screens.market_page(order, ticket_id=d.id, spot=spot, coins=coins, missing=missing))
    elif name in ("price", "margin", "lev"):
        f = await _figures(t.telegram_id, d, account=name == "margin")
        order = _order(d, f)
        if name == "price":
            step = f.rules.price_step if f.rules else None
            choices = [manual_trade.on_tick(f.price * (1 - away if d.long else 1 + away), step)
                       for away in (0.01, 0.02, 0.05)] if f.price else []
            await t.show(screens.price_page(order, ticket_id=d.id, choices=[c for c in choices if c]))
        elif name == "lev" and not d.spot:
            await t.show(screens.leverage_page(
                order, ticket_id=d.id, highest=f.rules.highest_leverage if f.rules else None))
        else:
            smallest, largest = _limits(d, order, f)
            free = None if f.balance is None else f.balance.get(0, 0)
            await t.show(screens.margin_page(order, ticket_id=d.id, free=free, smallest=smallest, largest=largest))
            name = "margin"
    elif name in ("sl", "tp") and not d.spot and d.at is None:
        await _draft_exit(t, d, name, d.sl if name == "sl" else d.tp)
        return
    else:
        await _ticket(t, d)
        return
    t.wait_for(f"{name}:{d.id}", d.network)


async def _draft_exit(t: Tap, d: Draft, kind: str, choice) -> None:
    f = await _figures(t.telegram_id, d, account=False)
    order = _order(replace(d, **{kind: choice}), f)
    level = order.stop if kind == "sl" else order.take_profit
    wrong = _wrong_side(level, f.price, d.long, kind)
    d.picked = None if wrong or level is None else (
        kind, choice, OFF if level == OFF else kit.plain(kit.tick(level.price)))
    page, choices = (screens.stop_loss, SL_CHOICES) if kind == "sl" else (screens.take_profit, TP_CHOICES)
    isolated = {"isolated": bool(f.rules and f.rules.isolated)} if kind == "sl" else {}
    await t.show(page(network=d.network, coin=d.coin, long=d.long, price=f.price, level=None if wrong else level,
                      margin=order.margin, choices=choices, ticket_id=d.id, wrong_side=wrong, **isolated))
    t.wait_for(f"{kind}:{d.id}", d.network)


def _wrong_side(level, price, long: bool, kind: str) -> bool:
    """An exit there would close at once."""
    if not isinstance(level, Exit) or price is None:
        return False
    above = manual_trade._d(level.price) > manual_trade._d(price)
    return manual_trade._d(level.price) == manual_trade._d(price) or above != (long == (kind == "tp"))


def _choice(spelled: str, entry=None):
    """The {choice} of an exit button: p10, d10, entry or off."""
    if spelled == OFF:
        return OFF
    if spelled == "entry":
        return ("price", entry) if entry else None
    kinds = {"p": "percent", "d": "dollars"}
    value = _number(spelled[1:])
    return (kinds[spelled[0]], value) if spelled[:1] in kinds and value else None


# ── the review ──────────────────────────────────────────────────

async def _position_now(uid: int, network: str, product_id: int, *, fresh: bool = False):
    return await _ask(manual_trade.position, uid, network, product_id, fresh=fresh, default=UNREAD)


async def _around(t: Tap, d: Draft, rules, *, fresh: bool = False) -> tuple:
    """``(position held, bot there)``; each is UNREAD when it could not be read."""
    async def held():
        if d.spot:
            return 0.0
        now = await _position_now(t.telegram_id, d.network, rules.product_id, fresh=fresh)
        return now if now is UNREAD else now.size if now else 0.0

    return await asyncio.gather(held(), _ask(manual_trade.bot_on_market, t.telegram_id, d.network, rules.product_id,
                                             default=UNREAD))


def _in_the_way(d: Draft, held, bot) -> kit.Screen | None:
    if bot is UNREAD:
        return screens.not_checked(d.network, d.coin, ticket_id=d.id, bots=True)
    if bot is not None:
        return screens.shared(network=d.network, coin=d.coin, bot=_bot_name(bot), ticket_id=d.id)
    if held is UNREAD:
        return screens.not_checked(d.network, d.coin, ticket_id=d.id)
    return None


async def _review(t: Tap, d: Draft) -> None:
    d.reviewed = None
    if not await _ready(t, paused=True):
        return
    f = await _figures(t.telegram_id, d)
    if f.rules is None or f.balance is None:
        await t.show(screens.not_checked(d.network, d.coin, ticket_id=d.id))
        return
    if not d.spot:
        d.leverage = max(1, min(d.leverage, f.rules.highest_leverage))
    held, bot = await _around(t, d, f.rules)
    order = _order(d, f)
    screen = _in_the_way(d, held, bot) or _too_much_or_little(d, order, f)
    if screen is None:
        for kind, level in (("sl", order.stop), ("tp", order.take_profit)):
            if _wrong_side(level, f.price, d.long, kind) and not screens.reduces(order, held):
                await _draft_exit(t, d, kind, d.sl if kind == "sl" else d.tp)
                return
        from src.nadobro.venue.nado_client import _limit_order_expiration_seconds

        d.reviewed = (order, held, time.time())
        screen = screens.review(order, ticket_id=d.id, isolated=f.rules.isolated, held=held,
                                expires_in=_limit_order_expiration_seconds() if d.at is not None else None,
                                updated_at=time.time())
    await t.show(screen)


def _too_much_or_little(d: Draft, order: Order, f: Figures) -> kit.Screen | None:
    """The same limits the order itself is held to, said before the green button."""
    if order.size is None or order.position is None:
        return None
    D, rules, leverage = manual_trade._d, f.rules, order.leverage or 1
    smallest, largest = _limits(d, order, f)
    possible = smallest is not None and largest is not None and smallest <= largest

    def fits(amount) -> dict:
        return {"fits": amount, "fits_position": amount * leverage} if possible else {}

    if order.size <= 0 or (rules.smallest and order.size * D(d.at or order.price) < D(rules.smallest)):
        return screens.too_small(order, ticket_id=d.id, smallest=rules.smallest, **fits(smallest))
    if d.spot and not d.long:
        held = D(f.balance.get(rules.product_id, 0))
        if order.size > held * D("0.999"):
            return screens.not_enough_coins(order, ticket_id=d.id, held=held, fits=largest if possible else None)
        return None
    free = D(f.balance.get(0, 0))
    if d.spot:
        need = order.position / D("0.98")
    else:
        # The order is checked at the market price, also when it waits at another one.
        margin = order.size * max(D(order.at or 0), order.price or D(0)) / leverage
        need = max(margin / manual_trade.USABLE, margin + order.fee)
    if need > free:
        return screens.not_enough(order, ticket_id=d.id, need=kit.cents(need), free=free, **fits(largest))
    return None


# ── sending ─────────────────────────────────────────────────────

async def _go(t: Tap, tag: str, ticket_id: str, code: str) -> None:
    if t.context.user_data.get(SENT) == ticket_id:
        return  # a second tap: the first one is at work
    d = _draft(t, ticket_id)
    if d is None:
        await t.show(screens.outdated())
        return
    # Taken before the first wait, so no other tap can use the same review.
    reviewed, d.reviewed = d.reviewed, None
    network = await t.network()
    if not (network_guard.same_network(d.network, network) and network_guard.same_network(NETWORK.get(tag), network)):
        await _other_network(t, NETWORK.get(tag), network)
        return
    if reviewed is None or time.time() - reviewed[2] > GREEN_SECONDS or screens.order_code(*reviewed[:2]) != code:
        await _review(t, d)
        return
    if not await _ready(t, paused=True):
        return
    order = reviewed[0]
    rules = await _ask(manual_trade.rules, d.coin, d.network, d.spot)
    if rules is None:
        await t.show(screens.not_checked(d.network, d.coin, ticket_id=d.id))
        return
    price, (held, bot) = await asyncio.gather(_price(t.telegram_id, d.network, rules), _around(t, d, rules, fresh=True))
    blocked = _in_the_way(d, held, bot)
    if blocked is not None:
        await t.show(blocked)
        return
    if price is None or screens.order_code(order, held) != code:
        await _review(t, d)
        return
    if order.worst is not None and (price > order.worst if order.long else price < order.worst):
        await t.show(screens.price_moved(replace(order, price=price), ticket_id=d.id))
        return
    await t.show(screens.opening(order, held=held))
    t.context.user_data[SENT] = d.id
    if t.context.user_data.get(DRAFT) is d:
        t.context.user_data.pop(DRAFT)
    fire_and_forget(_send(t, d, order, held, rules, _seq(t)), name="trade-order")


def _submit(uid: int, ticket_id: str, order: Order, held) -> dict:
    size, common = float(order.size), {"network": order.network}
    if order.spot:
        if order.at is not None:
            return trade_service.execute_spot_limit_order(uid, order.coin, size, float(order.at), order.long, **common)
        return trade_service.execute_spot_market_order(
            uid, order.coin, size, order.long, enforce_rate_limit=True, limit_price=float(order.worst), **common)
    common["order_nonce"] = f"ticket:{ticket_id}"
    if order.at is not None:
        return trade_service.execute_limit_order(
            uid, order.coin, size, float(order.at), order.long, float(order.leverage), **common)
    exits = {} if screens.reduces(order, held) else {
        name: float(level.price) for name, level in (("sl_price", order.stop), ("tp_price", order.take_profit))
        if isinstance(level, Exit)}
    return trade_service.execute_market_order(
        uid, order.coin, size, order.long, float(order.leverage), limit_price=float(order.worst), **exits, **common)


async def _send(t: Tap, d: Draft, order: Order, held, rules, seq: int) -> None:
    try:
        result = await run_blocking_exec(_submit, t.telegram_id, d.id, order, held)
    except Exception:  # noqa: BLE001 - it may have been sent: unknown, never "failed"
        logger.exception("trade: order of user %s ended without an answer", t.telegram_id)
        result = {"outcome_unknown": True, "trade_id": await _ask(
            manual_trade.last_order, t.telegram_id, order.network, rules.product_id, order.long, float(order.size))}
    result = result or {"outcome_unknown": True}
    if result.get("success") and result.get("duplicate"):
        result = {"outcome_unknown": True, "trade_id": result.get("trade_id")}
    if result.get("success"):
        screen = await _opened(t, order, held, rules, result)
    elif result.get("outcome_unknown") or result.get("pending") or result.get("duplicate"):
        screen = _unknown(order, held, result.get("trade_id"))
    else:
        d.id, ticket_id = _new_id(), None
        if DRAFT not in t.context.user_data:  # not when the user has started another one
            t.context.user_data[DRAFT], ticket_id = d, d.id
        screen = screens.not_sent(order.network, ticket_id=ticket_id, reason=_reason(result))
    await _finish(t, seq, screen)


def _reason(result: dict) -> str:
    """A refusal of the service as plain text in the user's language."""
    text = str(result.get("error") or "Nado gave no reason.")
    return plain_text_fallback(localize_text(text, get_active_language()))


def _unknown(order: Order, held, trade_id) -> kit.Screen:
    # s: spot, r: makes a position smaller, t: opens one. The check needs to know.
    kind = "s" if order.spot else "r" if screens.reduces(order, held) else "t"
    return screens.order_unknown(
        network=order.network, coin=order.coin, long=order.long, size=order.size, ref=f"{kind}{int(trade_id or 0)}",
        stop_wanted=isinstance(order.stop, Exit), spot=kind != "t")


async def _opened(t: Tap, order: Order, held, rules, result: dict) -> kit.Screen:
    if order.at is not None:
        from src.nadobro.venue.nado_client import _limit_order_expiration_seconds

        return screens.order_placed(order, digest=result.get("digest"), expires_in=_limit_order_expiration_seconds(),
                                    updated_at=time.time())
    size, price = result.get("filled_size"), result.get("price")
    signed = float(order.size) * (1 if order.long else -1)
    if not size and order.spot and result.get("trade_id"):
        # No position tells about a spot order, so its record is asked again.
        for wait in FILL_WAITS:
            await asyncio.sleep(wait)
            outcome, row = await _ask(manual_trade.order_outcome, t.telegram_id, order.network, int(result["trade_id"]),
                                      default=("unknown", {}), seconds=9.0)
            if outcome == "filled":
                size, price = row.get("fill_size"), row.get("fill_price") or price
                break
    if not size:
        # Nado took the order, but its fill is not on record yet. The position tells.
        now = UNREAD if order.spot else await _position_now(t.telegram_id, order.network, rules.product_id, fresh=True)
        if now is UNREAD or not manual_trade.bought(held, now, signed):
            return _unknown(order, held, result.get("trade_id"))
        size, price = float(order.size), now.entry if now and not held else price
    left = held + float(size) * (1 if order.long else -1)
    if abs(left) < float(rules.size_step or 1e-12) / 2:
        left = 0
    part = float(order.size) - float(size) > float(rules.size_step or 0) / 2
    done = dict(network=order.network, coin=order.coin, long=order.long, size=size, price=price,
                asked=order.size if part else None)
    if order.spot:
        return screens.filled(**done, spot=True)
    if screens.reduces(order, held):
        return screens.filled(**done, stays=left)
    rate = rules.taker + rules.nadobro

    def set_at(level, armed: bool):
        if not isinstance(level, Exit):
            return OFF
        # Joined with an older position, the result is not this order's alone.
        return Exit(level.price, None if held else manual_trade.result_at(level.price, price, size, order.long, rate)) \
            if armed else None

    return screens.filled(**done, position=abs(left) * float(price), stop=set_at(order.stop, bool(result.get("sl_armed"))),
                          take_profit=set_at(order.take_profit, bool(result.get("tp_set"))))


def _seq(t: Tap) -> int:
    from src.nadobro.handlers.callbacks import interaction_seq

    return interaction_seq(t.message.chat_id)


async def _finish(t: Tap, seq: int, screen: kit.Screen) -> None:
    """The result, over the progress screen while it is still what the user looks at, else below."""
    try:
        if _seq(t) == seq:
            await t.show(screen)
            return
    except Exception:  # noqa: BLE001 - the result must reach the user: try it as a new message
        logger.warning("trade: result not drawn over the progress screen", exc_info=True)
    await _show.send(t.message, screen)


async def _check(t: Tap, tag: str, ref: str) -> None:
    network = NETWORK[tag]
    kind, trade_id = ref[:1], ref[1:]
    spot = kind == "s"
    outcome, row = await _ask(manual_trade.order_outcome, t.telegram_id, network, int(trade_id or 0),
                              reduces=kind == "r", default=("unknown", {}), seconds=9.0)
    if not row:
        await t.show(screens.order_not_read(network, ref))
        return
    coin, long, size = str(row.get("product_name") or "").removesuffix("-PERP"), str(row.get("side")).lower() == "long", row.get("size")
    if outcome == "filled":
        price, filled = row.get("fill_price") or row.get("price"), row.get("fill_size")
        done = dict(network=network, coin=coin, long=long, size=filled, price=price, asked=size)
        rules = None if spot else await _ask(manual_trade.rules, coin, network)
        if spot:
            screen = screens.filled(**done, spot=True)
        elif kind == "r":
            now = await _position_now(t.telegram_id, network, int(row["product_id"]), fresh=True)
            if now is UNREAD:
                await t.show(screens.order_not_read(network, ref))
                return
            screen = screens.filled(**done, stays=now.size if now else 0)
        else:
            stop, profit = await _ask(manual_trade.exits, t.telegram_id, network, rules, long,
                                      default=(None, None)) if rules else (None, None)
            screen = screens.filled(**done, position=float(filled) * float(price), stop=_as_exit(stop),
                                    take_profit=_as_exit(profit))
    elif outcome == "waits":
        order = Order(network, coin, long, size, None, None, at=row.get("price"), spot=spot)
        screen = screens.order_placed(order, digest=row.get("order_digest"), updated_at=time.time())
    elif outcome == "failed":
        screen = screens.not_sent(network)
    else:
        screen = screens.order_unknown(network=network, coin=coin, long=long, size=size, ref=ref,
                                       spot=kind != "t")
    await t.show(screen)


def _as_exit(price):
    return price if price is None or price == OFF else Exit(price)


# ── one position ────────────────────────────────────────────────

@dataclass(frozen=True)
class Held:
    rules: manual_trade.Rules
    now: manual_trade.Position
    price: float | None
    margin: object                 # None: not known
    stop: object = None            # Exit, OFF or None (not read)
    profit: object = None

    @property
    def rate(self) -> float:
        return self.rules.taker + self.rules.nadobro

    @property
    def size(self) -> float:
        return abs(self.now.size)

    def ends(self, price, size=None):
        return manual_trade.result_at(price, self.now.entry, self.size if size is None else size, self.now.long, self.rate)


async def _held(t: Tap, network: str, name: str, *, exits: bool = True, fresh: bool = False) -> Held | None:
    """The user's position. When there is none, or it cannot be read, says so and returns None."""
    coin = await _ask(manual_trade.find_market, name, network, False)
    rules = await _ask(manual_trade.rules, coin or name, network)
    now = await _position_now(t.telegram_id, network, rules.product_id, fresh=fresh) if rules else UNREAD
    if now is None and not fresh:
        # The list of isolated accounts may be from before this position: look past it.
        now = await _position_now(t.telegram_id, network, rules.product_id, fresh=True)
    if now is UNREAD or now is None:
        await t.show(screens.not_read(network, name) if now is UNREAD else screens.no_position(network, coin or name))
        return None
    uid = t.telegram_id
    price, leverage, (stop, profit) = await asyncio.gather(
        _price(uid, network, rules),
        _ask(manual_trade.leverage_of, uid, network, rules.product_id, now.long),
        _ask(manual_trade.exits, uid, network, rules, now.long, default=(None, None)) if exits else _pair())
    margin = kit.cents(abs(now.size) * now.entry / leverage) if leverage and now.entry else None
    held = Held(rules, now, price, margin)
    return replace(held, **{
        name: Exit(level, held.ends(level)) if level is not None and level != OFF else level
        for name, level in (("stop", stop), ("profit", profit))})


async def _pair():
    return None, None


async def _show_position(t: Tap, network: str, name: str) -> None:
    p = await _held(t, network, name)
    if p is None:
        return
    entry, price = p.now.entry, p.price
    result = None if entry is None or price is None else (price - entry) * p.now.size
    await t.show(screens.position(
        network=network, coin=p.rules.coin, long=p.now.long, size=p.size, entry=entry, price=price, result=result,
        keep=p.ends(price), stop=p.stop, take_profit=p.profit, liquidation=p.now.liquidation, updated_at=time.time()))


async def _exit_page(t: Tap, network: str, name: str, kind: str, choice=None) -> None:
    """``choice``: what was tapped or typed; None shows what is set now."""
    if kind not in ("sl", "tp"):
        return
    p = await _held(t, network, name)
    if p is None:
        return
    sl, long = kind == "sl", p.now.long
    if choice == "entry":
        choice = ("price", p.now.entry) if p.now.entry else None
    if choice is None:
        level = p.stop if sl else p.profit
    else:
        leverage = p.size * p.now.entry / float(p.margin) if p.margin else None
        level = _level(choice, p.now.entry, p.size, long, leverage, p.rules, p.rate, stop=sl)
    wrong = choice is not None and _wrong_side(level, p.price, long, kind)
    choices = SL_CHOICES if sl else TP_CHOICES
    if p.margin is None:  # the leverage is not known: dollars, about these shares of the position
        value = p.size * (p.price or p.now.entry or 0)
        choices = [max(1, round(value * share)) for share in ((0.02, 0.05) if sl else (0.05, 0.1))]
    page = screens.stop_loss if sl else screens.take_profit
    more = {"entry": p.now.entry, "isolated": p.rules.isolated} if sl else {}
    await t.show(page(network=network, coin=p.rules.coin, long=long, price=p.price, level=None if wrong else level,
                      margin=p.margin, choices=choices, wrong_side=wrong, **more))
    t.wait_for(f"exit:{kit.net(network)}:{p.rules.coin}:{kind}", network)


def _once(t: Tap, key: str) -> bool:
    """False while the same thing is at work: a second tap changes nothing."""
    busy = t.context.user_data.setdefault(BUSY, set())
    if key in busy:
        return False
    busy.add(key)
    return True


async def _save_exit(t: Tap, network: str, name: str, side: str, kind: str, value: str) -> None:
    price = None if value == OFF else _number(value)
    if kind not in ("sl", "tp") or side not in ("L", "S") or (value != OFF and not price):
        return
    key = f"exit:{network}:{name}:{kind}"
    if not _once(t, key):
        return
    started = False
    try:
        p = await _held(t, network, name, exits=False, fresh=True)
        if p is None:
            return
        if p.now.long != (side == "L"):  # the position was turned around since the page was drawn
            await _show_position(t, network, name)
            return
        if price and _wrong_side(Exit(price), p.price, p.now.long, kind):
            await _exit_page(t, network, name, kind, ("price", price))
            return
        started = True
        # In the background: a slow Nado must not hold up a Stop the user taps next.
        fire_and_forget(_apply_exit(t, network, p.rules, kind, price, key, _seq(t)), name="trade-exit")
    finally:
        if not started:
            t.context.user_data[BUSY].discard(key)


async def _apply_exit(t: Tap, network: str, rules, kind: str, price, key: str, seq: int) -> None:
    coin, uid = rules.coin, t.telegram_id
    try:
        if price is None:
            sure = await run_blocking_exec(manual_trade.remove_exit, uid, network, rules, kind)
            result = {"success": sure, "outcome_unknown": not sure}
        else:
            result = await run_blocking_exec(trade_service.apply_tp_sl_to_open_position, uid, coin, network=network,
                                             **{f"{kind}_price": price})
    except Exception:  # noqa: BLE001 - it may have gone through
        logger.exception("trade: %s of user %s on %s not confirmed", kind, uid, coin)
        result = {"outcome_unknown": True}
    finally:
        t.context.user_data.get(BUSY, set()).discard(key)
    if result.get("success") and not result.get("warnings"):
        if _seq(t) == seq:
            await _show_position(t, network, coin)
        return
    reason = " ".join(result.get("warnings") or []) if result.get("success") else None
    if not result.get("success") and not result.get("outcome_unknown"):
        reason = _reason(result)
    await _finish(t, seq, screens.exit_not_saved(
        kind, network=network, coin=coin, reason=reason, unsure=bool(result.get("success") or result.get("outcome_unknown"))))


# ── closing ─────────────────────────────────────────────────────

def _half(p: Held):
    return manual_trade.whole_steps(p.size / 2, p.rules.size_step)


async def _close_review(t: Tap, network: str, name: str, part: str) -> None:
    p = await _held(t, network, name, fresh=True)
    if p is None:
        return
    bot = await _ask(manual_trade.bot_on_market, t.telegram_id, network, p.rules.product_id, default=UNREAD)
    where = dict(network=network, coin=p.rules.coin, long=p.now.long)
    what = dict(stop=p.stop, take_profit=p.profit, bot=_bot_name(bot) if bot and bot is not UNREAD else None,
                bot_unread=bot is UNREAD, updated_at=time.time())
    if part != HALF:
        await t.show(screens.close_all(**where, size=p.size, value=p.size * p.price if p.price else None,
                                       result=p.ends(p.price), **what))
        return
    half = _half(p)
    value = float(half) * p.price if half is not None and p.price else None
    if half is not None and (not half or (value is not None and p.rules.smallest and value < p.rules.smallest)):
        await t.show(screens.half_too_small(**where, value=value, smallest=p.rules.smallest))
        return
    await t.show(screens.close_half(
        **where, size=half, left=None if half is None else manual_trade._d(p.size) - half, value=value,
        result=p.ends(p.price, half) if half is not None else None, **what))


async def _shut(t: Tap, network: str, name: str, part: str, code: str) -> None:
    if part not in (ALL, HALF):
        return
    key = f"shut:{network}:{name}"
    if not _once(t, key):
        return
    started = False
    try:
        p = await _held(t, network, name, fresh=True)
        if p is None:
            return
        size = p.size if part == ALL else _half(p)
        where = dict(network=network, coin=p.rules.coin, long=p.now.long)
        if not (part == ALL and code == "any") and (not size or screens.close_code(size=size, part=part, **where) != code):
            await _close_review(t, network, name, part)
            return
        await t.show(screens.closing(**where, size=size))
        started = True
        fire_and_forget(_close(t, p, network, part, size, key, _seq(t)), name="trade-close")
    finally:
        if not started:
            t.context.user_data[BUSY].discard(key)


async def _close(t: Tap, p: Held, network: str, part: str, size, key: str, seq: int) -> None:
    coin, where = p.rules.coin, dict(network=network, coin=p.rules.coin, long=p.now.long)
    since = datetime.now(timezone.utc) - timedelta(seconds=10)  # the clocks may differ a little
    # Half: the user's other orders and the stop loss stay for what is left.
    half = {"size": float(size), "cancel_open_orders": False, "never_grow": True} if part == HALF else {}
    try:
        result = await run_blocking_exec(trade_service.close_position, t.telegram_id, coin, network=network, **half) or {}
    except Exception:  # noqa: BLE001 - it may have closed: unknown, never "failed"
        logger.exception("trade: close of user %s on %s ended without an answer", t.telegram_id, coin)
        result = {"outcome_unknown": True}
    finally:
        t.context.user_data.get(BUSY, set()).discard(key)
    if not result.get("success"):
        unsure = result.get("outcome_unknown") or result.get("pending") or result.get("unconfirmed")
        now = await _position_now(t.telegram_id, network, p.rules.product_id, fresh=True)
        if now is None and not (unsure or result.get("order_errors")):
            await _finish(t, seq, screens.no_position(network, coin))
        elif now is None:
            # Closed all the same: only its orders, or the answer, are in doubt.
            await _finish(t, seq, screens.closed(**where, orders_unsure=part != HALF))
            if not await _result_card(t, p, network, since):
                await _finish(t, seq, screens.closed(**where, reported=False, orders_unsure=part != HALF))
        elif unsure or now is UNREAD:
            await _finish(t, seq, screens.close_unknown(network=network, coin=coin, size=size))
        else:
            await _finish(t, seq, screens.not_closed(**where, part=part, reason=_reason(result)))
    elif not result.get("cancelled"):
        await _finish(t, seq, screens.no_position(network, coin))  # it was closed meanwhile, only orders were left
    elif part == HALF:
        left = manual_trade._d(p.size) - manual_trade._d(result["cancelled"])
        await _finish(t, seq, screens.half_closed(**where, left=left, stop=p.stop))
    else:
        await _finish(t, seq, screens.closed(**where))
        if not await _result_card(t, p, network, since):
            await _finish(t, seq, screens.closed(**where, reported=False))


async def _result_card(t: Tap, p: Held, network: str, since: datetime) -> bool:
    """The PnL card, with Nado's own figures of the closed position. False when they do not come."""
    from src.nadobro.portfolio.pnl_card_builder import build_venue_position_card_data, position_fees
    from src.nadobro.portfolio.pnl_card_type_a import generate_type_a_card

    uid, row = t.telegram_id, None
    try:
        for wait in RECORD_WAITS:
            await asyncio.sleep(wait)
            row = await _ask(manual_trade.closed_window, uid, network, p.rules.product_id, p.now.long, since, seconds=10.0)
            if row:
                break
        if not row:
            return False
        stop, profit = await _ask(manual_trade.exits, uid, network, p.rules, p.now.long, default=(None, None))
        words = results.trade_result(
            coin=p.rules.coin, side="long" if p.now.long else "short", network=network,
            before_fees=printed(float(row["realized_pnl"])), fees=position_fees(row), stop_loss_cancelled=isinstance(p.stop, Exit) and stop == OFF,
            take_profit_cancelled=isinstance(p.profit, Exit) and profit == OFF)
    except Exception:  # noqa: BLE001 - the close itself is done and said
        logger.warning("trade: result of user %s on %s not read", uid, p.rules.coin, exc_info=True)
        return False
    if not await picture_wanted(uid):
        await _show.send(t.message, results.card_on_tap(words, trade=int(row["id"])))
        return True
    try:
        data = await run_blocking(build_venue_position_card_data, uid, network, int(row["id"]))
        if data.get("unsupported"):
            raise ValueError(data["unsupported"])
        picture = await run_blocking(generate_type_a_card, data)
        # A picture takes longer to send than the few seconds a text gets.
        await t.message.reply_photo(photo=io.BytesIO(picture), caption=words.text, parse_mode=words.parse_mode,
                                    reply_markup=words.keyboard, read_timeout=60, write_timeout=120,
                                    connect_timeout=30, pool_timeout=30)
    except Exception:  # noqa: BLE001 - the figures matter more than the picture
        logger.warning("trade: PnL card of user %s not sent", uid, exc_info=True)
        await _show.send(t.message, words)
    return True


# ── taps ────────────────────────────────────────────────────────

async def tap(t: Tap) -> None:
    what, *args = t.args or ("",)
    if what == "go" and len(args) == 3:
        await _go(t, *args)
    elif what in ("check", "pos", "exit", "epick", "esave", "close", "shut") and len(args) >= 2:
        network = await t.network()
        if not network_guard.same_network(NETWORK.get(args[0]), network):
            await _other_network(t, NETWORK.get(args[0]), network)
            return
        await _on_position(t, what, network, args)
    elif args:
        await _on_draft(t, what, args[0], args[1:])


async def _on_position(t: Tap, what: str, network: str, args: list) -> None:
    tag, name, *more = args
    if what == "check":
        await _check(t, tag, name)
    elif what == "pos":
        await _show_position(t, network, name)
    elif what == "exit" and more:
        await _exit_page(t, network, name, more[0])
    elif what == "epick" and len(more) == 2:
        await _exit_page(t, network, name, more[0], "entry" if more[1] == "entry" else _choice(more[1]))
    elif what == "esave" and len(more) == 3:
        await _save_exit(t, network, name, *more)
    elif what == "close" and more:
        await _close_review(t, network, name, more[0])
    elif what == "shut" and len(more) == 2:
        await _shut(t, network, name, *more)


async def _on_draft(t: Tap, what: str, ticket_id: str, more: list) -> None:
    d = _draft(t, ticket_id)
    if d is None:
        await t.show(screens.outdated())
        return
    network = await t.network()
    if not network_guard.same_network(d.network, network):
        await _other_network(t, d.network, network)
        return
    d.reviewed = None  # whatever is changed, the green button of an older review is over
    value = more[-1] if more else ""
    if what == "side" and value in ("long", "short"):
        if d.long != (value == "long"):  # a share of the margin fits both sides, a price does not
            d.sl, d.tp = _shares(d.sl), _shares(d.tp)
        d.long = value == "long"
    elif what == "open":
        await _page(t, d, value)
        return
    elif what == "coin" and len(more) == 2:
        await _set_coin(t, d, value, spot=more[0] == "s")
    elif what == "at":
        d.at = None if value == "now" else _number(value) or d.at
    elif what in ("put", "set") and len(more) == 2:
        _put(d, more[0], _number(value))
        if what == "set":
            await _review(t, d)
            return
    elif what == "pick" and len(more) == 2 and more[0] in ("sl", "tp"):
        choice = _choice(value)
        if choice is not None:
            await _draft_exit(t, d, more[0], choice)
            return
    elif what == "save" and len(more) == 2 and more[0] in ("sl", "tp"):
        await _save_draft_exit(t, d, more[0], value)
        return
    elif what == "review":
        await _review(t, d)
        return
    await _ticket(t, d)


async def _save_draft_exit(t: Tap, d: Draft, kind: str, value: str) -> None:
    picked, d.picked = d.picked, None
    if value == OFF:
        setattr(d, kind, OFF)
    elif picked and (picked[0], picked[2]) == (kind, value):  # not the button of an older page
        # A share of the margin stays one: the review shows its price again at the price then.
        setattr(d, kind, picked[1])
    elif _number(value):
        setattr(d, kind, ("price", _number(value)))
    await _ticket(t, d)


async def _set_coin(t: Tap, d: Draft, name: str, *, spot: bool) -> bool:
    coin = await _ask(manual_trade.find_market, name, d.network, spot)
    if coin is None:
        return False
    if coin != d.coin or spot != d.spot:
        # A price, or an amount in coins, of another market means nothing here.
        d.at = None
        dollars = d.by[1] if d.by[0] != "size" else 100
        d.by = ("position" if spot else "margin", dollars) if spot != d.spot or d.by[0] == "size" else d.by
        d.sl, d.tp = _shares(d.sl), _shares(d.tp)
    d.coin, d.spot = coin, spot
    return True


def _shares(choice):
    return choice if choice != OFF and choice[0] == "percent" else OFF


def _put(d: Draft, what: str, value) -> None:
    if not value or value <= 0:
        return
    if what == "lev":
        d.leverage = max(1, value)
    else:
        d.by = ("position" if d.spot else "margin", value)


# ── typed text ──────────────────────────────────────────────────

_NUMBER = re.compile(r"\$?\s*(\d+(?:\.\d+)?|\.\d+)\s*(%|x|usd[ct]?0?|\$)?", re.I)


def _typed_number(text: str) -> tuple[float, str] | None:
    """``(number, "%" | "x" | "")``, None when the text is not just a number."""
    found = _NUMBER.fullmatch(plain_numbers(text.strip()))
    if not found or not float(found.group(1)):
        return None
    unit = (found.group(2) or "").lower()
    return float(found.group(1)), unit if unit in ("%", "x") else ""


def _number(text: str) -> float | None:
    found = _typed_number(str(text or ""))
    return found[0] if found and not found[1] else None


async def typed(t: Tap, what: str, text: str) -> bool:
    page, *where = what.split(":")
    if page == "exit":
        tag, coin, kind = where
        choice = _typed_exit(text)
        if choice is None:
            return False
        await _exit_page(t, NETWORK[tag], coin, kind, choice)
        return True
    d = _draft(t, where[0])
    if d is None:
        return False
    if page in ("market", "spot"):
        name = text.strip()
        # One word is a name. Anything longer is a trade or a question.
        if not re.fullmatch(r"[A-Za-z0-9.\-]{1,20}", name) or name.lower() in ("stop", "confirm", "cancel"):
            return False
        d.reviewed = None
        if await _set_coin(t, d, name, spot=page == "spot"):
            await _ticket(t, d)
        else:
            await _page(t, d, page, missing=name)
        return True
    if page in ("sl", "tp"):
        choice = _typed_exit(text)
        if choice is None:
            return False
        d.reviewed = None
        await _draft_exit(t, d, page, choice)
        return True
    if page == "price" and text.strip().lower() == "now":
        d.at, d.reviewed = None, None
        await _ticket(t, d)
        return True
    number = _typed_number(text)
    if number is None or number[1] == "%" or (number[1] == "x" and page != "lev"):
        return False
    d.reviewed = None
    if page == "price":
        rules = await _ask(manual_trade.rules, d.coin, d.network, d.spot)
        at = manual_trade.on_tick(number[0], rules.price_step if rules else None)
        d.at = float(at) if at else number[0]
    elif page == "lev":
        rules = await _ask(manual_trade.rules, d.coin, d.network)
        if number[0] < 1 or (rules and number[0] > rules.highest_leverage):
            await _page(t, d, "lev")  # it names the range
            return True
        _put(d, "lev", number[0])
    else:
        _put(d, "margin", number[0])
    await _ticket(t, d)
    return True


def _typed_exit(text: str):
    if text.strip().lower() == OFF:
        return OFF
    number = _typed_number(text)
    if number is None or number[1] == "x":
        return None
    return ("percent" if number[1] == "%" else "price", number[0])


# ── the ways in ─────────────────────────────────────────────────

def _below(update, context, telegram_id: int) -> Tap:
    return Tap(telegram_id, context, "tr", message=update.message)


async def open_from_message(update, context, telegram_id: int, label: str = "") -> None:
    """A button of the old keyboards ("nav:trade", "trade_flow:direction:short")."""
    side = {"long": True, "short": False}.get(label.rpartition(":")[2])
    await open_ticket(_below(update, context, telegram_id), **({} if side is None else {"long": side}))


async def review_typed(update, context, telegram_id: int, order: dict) -> None:
    """A typed trade as a review. ``order``: coin, spot, long, and usd or size (neither: the
    ticket opens instead), and when given leverage, at, sl, tp (a price, or ("percent", of the margin))."""
    amount = ("position", order["usd"]) if order.get("usd") else ("size", order["size"]) if order.get("size") else None
    exits = {}
    if amount:  # what was not typed is not added; the review says that there is no stop loss
        for kind in ("sl", "tp"):
            level = order.get(kind)
            exits[kind] = OFF if not level else level if isinstance(level, tuple) else ("price", level)
        exits["by"] = amount
    elif order["spot"]:
        exits["by"] = ("position", 100)
    await open_ticket(_below(update, context, telegram_id), coin=order["coin"], spot=order["spot"], long=order["long"],
                      leverage=order.get("leverage"), at=order.get("at"), review=bool(amount), **exits)


async def review_close(update, context, telegram_id: int, coin: str, *, half: bool = False) -> None:
    """"close eth", "close half my eth": the same check as the Close button."""
    t = _below(update, context, telegram_id)
    network = await t.network()
    if network is None:
        await _no_network(t)
    else:
        await _close_review(t, network, coin, HALF if half else ALL)


async def show_position(update, context, telegram_id: int, coin: str) -> bool:
    """The position after "set stop loss on eth at 3900", with the levels it has now. False: not shown."""
    t = _below(update, context, telegram_id)
    try:
        network = await t.network()
        if network is None:
            return False
        await _show_position(t, network, coin)
    except Exception:  # noqa: BLE001 - the caller says in words what was saved
        logger.warning("position after typed exits not shown user=%s", telegram_id, exc_info=True)
        return False
    return True


async def old_button(context, query, data: str, telegram_id: int) -> None:
    """Buttons of the cards before this one, still in the chats. None of them sends an order."""
    t = Tap(telegram_id, context, "tr", query=query, message=query.message)
    kind, *args = data.split(":")
    if kind in ("card", "exec_trade", "cancel_trade") and data != screens.START:
        if data == "cancel_trade" or args[-1:] in (["cancel"], ["home"]):
            context.user_data.pop(DRAFT, None)
            from src.nadobro.handlers.callbacks import _handle_nav

            await _handle_nav(query, kit.HOME, telegram_id, context)
        else:
            await t.show(screens.outdated())
        return
    chosen: dict = {}
    if args and args[0].rpartition("_")[2] in ("long", "short"):  # long, limit_short
        chosen["long"] = args[0].endswith("long")
        chosen["coin"] = args[1] if len(args) > 1 else None
        if kind == "leverage" and len(args) == 4 and _number(args[2]):  # leverage:long:ETH:0.5:5
            chosen["by"], chosen["leverage"] = ("size", _number(args[2])), _number(args[3])
    await open_ticket(t, **chosen)


async def old_close(context, query, product: str, built, telegram_id: int) -> None:
    """The one-tap close of the old position list. It asks first now."""
    t = Tap(telegram_id, context, "tr", query=query, message=query.message)
    network = await t.network()
    if not network_guard.same_network(built, network):
        await _other_network(t, built, network)
        return
    await _close_review(t, network, product, ALL)
