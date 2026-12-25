"""Trading by hand: ticket, review, progress, result, one position, its exits, closing it.

New callbacks. ``{n}`` is "m" or "t", the network the screen was drawn on: refuse the tap
when the user is on the other one. ``{id}`` is the draft order (one per ticket, tied to its
network, as today's trade card session): refuse the tap when that draft is gone.

    x:tr:side:{id}:long|short       set the side, clear both exits, redraw the ticket
    x:tr:open:{id}:{page}           page of the draft: ticket, market, spot (markets), price, margin, lev, sl, tp
    x:tr:coin:{id}:p|s:{coin}       set the market (p: long and short, s: spot), show the ticket
    x:tr:at:{id}:now|{price}        set the price, show the ticket
    x:tr:put:{id}:margin|amount|lev:{v}  set it on its page, show the ticket
    x:tr:set:{id}:margin|amount:{v} set it (dollars), then draw the review
    x:tr:pick:{id}:sl|tp:{choice}   redraw the exit page with that choice; saves nothing
    x:tr:save:{id}:sl|tp:{price}    put the exit in the draft ("off" removes it), show the ticket
    x:tr:refresh:{id}               read the figures again, redraw the ticket (shown while one is unknown)
    x:tr:review:{id}                read the price again, check size and balance, draw the review
    x:tr:go:{n}:{id}:{code}         MOVES MONEY. Send the draft once, only while order_code() of the
                                    stored draft and the position now is still {code}; else redraw
                                    the review. When reduces() is true, send no exits with it
    x:tr:check:{n}:{ref}            read whether order {ref} opened; never sends anything
    x:tr:pos:{n}:{coin}             show the position with fresh figures
    x:tr:exit:{n}:{coin}:sl|tp      open its stop loss or take profit page
    x:tr:epick:{n}:{coin}:sl|tp:{choice}        redraw that page with the choice; saves nothing
    x:tr:esave:{n}:{coin}:{L|S}:sl|tp:{price}   CHANGES PROTECTION. Save the exit ("off" removes
                                    it), only while the position is still long (L) or short (S)
    x:tr:close:{n}:{coin}:all|half  draw the close review; closes nothing
    x:tr:shut:{n}:{coin}:all|half:{code}        CLOSES. Only while close_code() of the live
                                    position is still {code}, else redraw the review. "any" means
                                    the size could not be read: close what is open

{choice} is p10 (10% of the margin), d10 ($10, when the margin is unknown), entry or off.

Existing callbacks used as they are: nav:main, portfolio:view, portfolio:history, strategy:status,
card:trade:start, card:trade:{id}:cancel, portfolio:cancel_order:d:{digest}:{network}.
"""
from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from typing import Optional, Sequence, Union

from src.nadobro.screens import kit
from src.nadobro.screens.kit import (
    BLUE, GREEN, HISTORY, HOME, OPEN_BOT, PORTFOLIO, RED, Html, Screen, block, button, close_action, exit_action, keyboard,
    level as _level, net as _net, open_nado, page, plain, position_action, price as _price, quote, say, word,
)

OFF = "off"  # no stop loss, no take profit. ``None`` is different: it could not be read.
ALL, HALF = "all", "half"
START = "card:trade:start"  # a new ticket


@dataclass(frozen=True)
class Exit:
    """A stop loss or take profit. ``result`` is what the trade ends at there, after fees."""

    price: object
    result: object = None
    chosen: object = None  # the percent of margin it was picked as (dollars if the margin is unknown)


ExitOrOff = Union[Exit, str, None]


@dataclass(frozen=True)
class Order:
    """An order being prepared. ``price`` is the market now, ``at`` a price the user chose,
    ``worst`` the limit sent with a market order."""

    network: str
    coin: str
    long: bool  # on spot: a buy
    size: object
    position: object  # its value in dollars
    price: object
    margin: object = None
    leverage: object = None
    stop: ExitOrOff = OFF
    take_profit: ExitOrOff = OFF
    at: object = None
    worst: object = None
    fee: object = None
    nadobro_fee: object = None  # 0 when none is charged, as on Testnet
    spot: bool = False


# ── callbacks ───────────────────────────────────────────────────

def _spelled(value) -> str:
    return str(value) if value is None or isinstance(value, (str, bool)) else plain(value)


def _code(*values) -> str:
    return hashlib.sha256("|".join(map(_spelled, values)).encode()).hexdigest()[:8]


def _against(order: Order, held) -> bool:
    return bool(held) and not order.spot and (kit._dec(held) > 0) != order.long


def reduces(order: Order, held) -> bool:
    """The order only makes the open position smaller. It must then be sent without a stop loss or
    take profit. ``held``: the position on that market now, negative for a short."""
    return _against(order, held) and order.size is not None and kit._dec(order.size) <= abs(kit._dec(held))


def order_code(order: Order, held=None) -> str:
    """Changes when anything the green button would send changes, and when an order that only made a
    position smaller would now open one."""
    exits = [getattr(e, "price", e) for e in (order.stop, order.take_profit)]
    return _code(_net(order.network), order.coin, order.long, order.spot, order.size, order.leverage,
                 order.worst, order.at, *exits, *(["reduces"] if reduces(order, held) else []))


def close_code(network: str, coin: str, long: bool, size, part: str) -> str:
    """``size`` is the amount this close would close."""
    return "any" if size is None and part == ALL else _code(_net(network), coin, long, size, part)


def draft_action(what: str, ticket_id: str, *more: str) -> str:
    return ":".join(("x:tr", what, ticket_id, *more))


def cancel_draft(ticket_id: str) -> str:
    return f"card:trade:{ticket_id}:cancel"


# ── words and figures ───────────────────────────────────────────

def _title(text: str, network: str) -> Html:
    return Html(f"{text} · {kit.network_name(network)}")


def _fee(value) -> str:
    return _price(value) if value is not None and 0 < kit._dec(value) < Decimal("0.01") else kit.usd(value)


def _market(coin: str, spot: bool) -> str:
    return word("{base} spot").format(base=coin) if spot else coin


def _named(name: str) -> Html:
    return Html(html.escape(name, quote=False))


def _off(level: ExitOrOff) -> bool:
    return isinstance(level, str)


def _label(level: ExitOrOff) -> str:
    """What an exit button shows: Off, the percent it was picked as, or its price."""
    if _off(level):
        return word("Off")
    if level is None:
        return kit.loading()
    return kit.percent(level.chosen) if level.chosen is not None else _level(level.price)


def _stop_fact(stop: ExitOrOff) -> Html:
    if stop is None or _off(stop):
        return say("Stop loss  **{price}**", price=kit.loading() if stop is None else word("off"))
    return say("Stop loss  **{price}**, about {result} after fees" if stop.result is not None
               else "Stop loss  **{price}**, result loading",
               price=_level(stop.price), result=kit.signed(stop.result))


def _profit_fact(level: ExitOrOff) -> Html:
    if level is None or _off(level):
        return say("Take profit  **{price}**", price=kit.loading() if level is None else word("off"))
    return say("Take profit  **{price}**, about {result} after fees" if level.result is not None
               else "Take profit  **{price}**, result loading",
               price=_level(level.price), result=kit.signed(level.result))


def _waits_at(order: Order) -> Html:
    return say("Buys at  **{price}** or lower" if order.long else "Sells at  **{price}** or higher",
               price=_price(order.at))


def _unprotected(margin, isolated: bool) -> Html:
    if margin is None:
        return say("**No stop loss.** The loss can grow until Nado closes the position.")
    return say("**No stop loss.** This trade can lose its whole {margin} margin." if isolated else
               "**No stop loss.** This trade can lose more than its {margin} margin, up to your whole account.",
               margin=kit.dollars(margin))


def _side_at(order: Order) -> Html:
    if order.spot:
        return _named(_market(order.coin, True))
    return say("{coin} long at {leverage}" if order.long else "{coin} short at {leverage}",
               coin=order.coin, leverage=kit.times(order.leverage))


# ── ticket and review ───────────────────────────────────────────

def ticket(order: Order, *, ticket_id: str, free, held=None, updated_at: float | None = None) -> Screen:
    """``held``: how much of the coin the account has, for a spot sale."""
    o = order
    if o.spot:
        about = say("Spot buys and sells the coin itself. It has no leverage, no short and no stop loss.")
        facts = quote(
            say("You pay  about **{amount}** ({size})" if o.long else "You get  about **{amount}** ({size})",
                amount=kit.dollars(o.position), size=kit.coins(o.size, o.coin)),
            _waits_at(o) if o.at is not None else None,
            say("Free to use  **{amount}**", amount=kit.usd(free)) if o.long
            else say("You have  **{size}**", size=kit.coins(held, o.coin)),
        )
    else:
        about = say("Long earns when {coin} rises. Short earns when it falls.", coin=o.coin)
        waits = o.at is not None
        facts = quote(
            say("Position  **{position}** ({size})", position=kit.dollars(o.position), size=kit.coins(o.size, o.coin)),
            _waits_at(o) if waits else None,
            say("Stop loss  **set it after the order fills**") if waits else _stop_fact(o.stop),
            None if waits else _profit_fact(o.take_profit),
            say("Free to use  **{amount}**", amount=kit.usd(free)),
        )

    unknown = None in (o.price, o.size, o.position, free if o.long or not o.spot else held)

    def opens(name: str) -> str:
        return draft_action("open", ticket_id, name)

    buy, sell = draft_action("side", ticket_id, "long"), draft_action("side", ticket_id, "short")
    return Screen(
        page(_title(f"<b>{html.escape(o.coin)} {_price(o.price)}</b>", o.network), about, facts, kit.updated(updated_at)),
        keyboard(
            [button("Buy" if o.spot else "Long", buy, chosen=o.long),
             button("Sell" if o.spot else "Short", sell, chosen=not o.long)],
            [button("Market: {value}", opens("market"), value=_market(o.coin, o.spot)),
             button("Price: now", opens("price")) if o.at is None
             else button("Price: {value}", opens("price"), value=_level(o.at))],
            [button("Amount: {value}", opens("margin"), value=kit.dollars(o.position))] if o.spot else
            [button("Margin: {value}", opens("margin"), value=kit.dollars(o.margin)),
             button("Leverage: {value}", opens("lev"), value=kit.times(o.leverage))],
            [] if o.spot or o.at is not None else
            [button("Stop loss: {value}", opens("sl"), value=_label(o.stop)),
             button("Take profit: {value}", opens("tp"), value=_label(o.take_profit))],
            [button("Review", draft_action("review", ticket_id), BLUE)],
            [button("Refresh", draft_action("refresh", ticket_id)) if unknown else None, button("Home", HOME)],
        ),
    )


def review(order: Order, *, ticket_id: str, isolated: bool = False, held=None, expires_in=None,
           updated_at: float | None = None) -> Screen:
    """``isolated``: only this trade's margin is at risk. ``held``: the position already open on
    this market, negative for a short; see ``reduces``. ``expires_in``: seconds until Nado drops a waiting order.

    The green button is left out while a figure it would confirm is unknown."""
    o = order
    waits = o.at is not None
    smaller = reduces(o, held)  # then it has no exits of its own
    title = say("**Buy {size}?**" if o.long else "**Sell {size}?**",
                size=o.coin if o.size is None else kit.coins(o.size, o.coin))
    kind = say("{money} · {market}", money=kit.money_kind(o.network), market=_named(o.coin) if smaller else _side_at(o))
    if smaller:
        amount = say("Your order  **{amount}**", amount=kit.dollars(o.position))
    elif o.spot:
        amount = say("You pay  about **{amount}**" if o.long else "You get  about **{amount}**",
                     amount=kit.dollars(o.position))
    else:
        amount = say("Position  **{position}**, margin {margin}", position=kit.dollars(o.position),
                     margin=kit.dollars(o.margin))
    if waits:
        prices = [_waits_at(o), say("{coin} now  **{price}**", coin=o.coin, price=_price(o.price))]
    else:
        prices = [say("Price  **{price}**" if o.price is None else "Price  about **{price}**", price=_price(o.price)),
                  _worst_fact(o.coin, o.long, o.worst)]
    exits = [] if o.spot or smaller else [say("Stop loss  **set it after the order fills**")] if waits else [
        _stop_fact(o.stop), None if _off(o.take_profit) else _profit_fact(o.take_profit)]

    notes = []
    if _against(o, held):
        notes.append(say("You already hold {size} long. This sale makes that position smaller first."
                         if kit._dec(held) > 0 else
                         "You already hold {size} short. This purchase makes that position smaller first.",
                         size=kit.coins(held, o.coin)))
    elif held and not o.spot:
        notes.append(say("You already hold {size} long. Nado joins both into one position." if kit._dec(held) > 0
                         else "You already hold {size} short. Nado joins both into one position.",
                         size=kit.coins(held, o.coin)))
    if waits:
        there = o.price is not None and (kit._dec(o.at) >= kit._dec(o.price) if o.long
                                         else kit._dec(o.at) <= kit._dec(o.price))
        notes.append(say("The price is already there, so this order can fill at once." if there
                         else "This order can fill at any time, also while you are away. You get a message then."))
        if not o.spot and not smaller and not held:     # a position that is there may have one
            notes.append(say("The position has **no stop loss** until you set one."))
        if expires_in is not None:
            notes.append(say("If it does not fill, Nado cancels it after {time}.", time=kit.lasted(expires_in)))
    elif smaller:
        pass
    elif o.spot:
        notes.append(say("Spot has no stop loss."))
    elif _off(o.stop):
        notes.append(_unprotected(o.margin, isolated))
    else:
        notes.append(say("Nadobro watches the stop loss, so it works only while Nadobro is online."))

    known = [o.size, o.position, o.price, o.fee, o.nadobro_fee, *([] if waits else [o.worst])]
    if not o.spot:
        known += [o.margin, o.leverage]
        if not waits and not smaller:
            known += [level and (level if _off(level) else level.result) for level in (o.stop, o.take_profit)]
    if any(x is None for x in known):
        go = button("Refresh", draft_action("review", ticket_id), BLUE)
    else:
        action = f"x:tr:go:{_net(o.network)}:{ticket_id}:{order_code(o, held)}"
        if waits:
            go = button("Place order", action, GREEN)
        elif o.spot or smaller:
            go = button("Buy {coin}" if o.long else "Sell {coin}", action, GREEN, coin=o.coin)
        else:
            go = button("Open {coin} long" if o.long else "Open {coin} short", action, GREEN, coin=o.coin)
    return Screen(
        page(block(_title(title, o.network), kind), quote(amount, *prices, *exits, _fee_fact(o)), *notes,
             kit.updated(updated_at)),
        keyboard([go], [button("Change", draft_action("open", ticket_id, "ticket")),
                        button("Cancel", cancel_draft(ticket_id))]),
    )


def _worst_fact(coin: str, long: bool, worst) -> Html:
    return say("You pay at most  **{price}** per {coin}" if long
               else "You sell at no less than  **{price}** per {coin}", price=_price(worst), coin=coin)


def _fee_fact(o: Order) -> Html:
    if o.fee is None or o.nadobro_fee is None:
        return say("Fee  **{fee}**", fee=kit.loading())
    return say("Fee  about **{fee}**, Nadobro's {part} included" if o.nadobro_fee else "Fee  about **{fee}**",
               fee=_fee(o.fee), part=_fee(o.nadobro_fee))


# ── the pages of a ticket ───────────────────────────────────────

def market_page(order: Order, *, ticket_id: str, spot: bool, coins: Sequence[str], missing: str | None = None) -> Screen:
    """``coins``: the ones worth a button; any other is typed. ``missing``: a typed name Nado does not have."""
    o, kind = order, "s" if spot else "p"
    cells = [kit.pick(c, draft_action("coin", ticket_id, kind, c), chosen=c == o.coin and spot == o.spot) for c in coins]
    return Screen(
        page(_title(say("**Which coin do you want to trade?**"), o.network),
             say("Spot buys and sells the coin itself. It has no leverage, no short and no stop loss.") if spot else None,
             None if missing is None else say("Nado has no market called {name}.", name=missing),
             say("Tap a coin, or type its name.")),
        keyboard(*kit.rows(cells, 3),
                 [button("Long and short", draft_action("open", ticket_id, "market")) if spot
                  else button("Spot markets", draft_action("open", ticket_id, "spot"))],
                 [_back(ticket_id)]),
    )


def price_page(order: Order, *, ticket_id: str, choices: Sequence = ()) -> Screen:
    o = order
    cells = [kit.pick(_level(c), draft_action("at", ticket_id, plain(c)), chosen=o.at is not None and
                      kit._dec(o.at) == kit._dec(c)) for c in choices]
    return Screen(
        page(block(_title(say("**At which price?**"), o.network), _side_at(o)),
             quote(say("{coin} now  **{price}**", coin=o.coin, price=_price(o.price)),
                   _waits_at(o) if o.at is not None else None),
             say("Now means at the market price. With a price of your own, the order waits on Nado until {coin} "
                 "gets there.", coin=o.coin),
             say("Tap one, or type a price like {example}.", example=plain(choices[0])) if choices
             else say("Tap one, or type a price.")),
        keyboard([button("Now", draft_action("at", ticket_id, "now"), chosen=o.at is None)], *kit.rows(cells, 3),
                 [_back(ticket_id)]),
    )


def margin_page(order: Order, *, ticket_id: str, free, smallest=None, largest=None,
                choices: Sequence = (50, 100, 250, 500)) -> Screen:
    """The margin, on spot the amount in dollars. ``smallest`` and ``largest`` are what goes through now."""
    o = order
    what, now = ("amount", o.position) if o.spot else ("margin", o.margin)
    known = smallest is not None and largest is not None and smallest <= largest
    shown = [c for c in choices if not known or smallest <= c <= largest]
    title = (say("**How much margin for this trade?**") if not o.spot else
             say("**How much {coin} do you want to buy?**" if o.long else "**How much {coin} do you want to sell?**",
                 coin=o.coin))
    return Screen(
        page(block(_title(title, o.network), _side_at(o)),
             quote(None if o.spot else say("Position  **{position}**, margin {margin}", position=kit.dollars(o.position),
                                           margin=kit.dollars(o.margin)),
                   say("Free to use  **{amount}**", amount=kit.usd(free)) if o.long or not o.spot else None),
             say("Tap an amount, or type one from {low} to {high}.", low=kit.dollars(kit.cents(smallest, ROUND_UP)),
                 high=kit.dollars(kit.cents(largest, ROUND_DOWN))) if known else say("Tap an amount, or type one.")),
        keyboard(*kit.rows([kit.pick(kit.dollars(c), draft_action("put", ticket_id, what, plain(c)),
                                     chosen=now is not None and kit._dec(now) == kit._dec(c)) for c in shown], 2),
                 [_back(ticket_id)]),
    )


def leverage_page(order: Order, *, ticket_id: str, highest, choices: Sequence = (1, 2, 3, 5, 10, 20, 50)) -> Screen:
    """``highest``: the most Nado allows on this market, None while it is loading."""
    o = order
    shown = sorted({c for c in choices if c <= highest} | {highest}) if highest is not None else []
    return Screen(
        page(block(_title(say("**How much leverage on {coin}?**", coin=o.coin), o.network), _side_at(o)),
             quote(say("At {leverage}, {margin} trades as **{size}**. Gains, losses and fees grow with it",
                       leverage=kit.times(o.leverage), margin=kit.dollars(o.margin), size=kit.dollars(o.position))),
             say("Tap one. The limit for {coin} is loading.", coin=o.coin) if highest is None
             else say("Tap one, or type a number from 1 to {high}.", high=plain(highest))),
        keyboard(*kit.rows([kit.pick(kit.times(c), draft_action("put", ticket_id, "lev", plain(c)),
                                     chosen=o.leverage is not None and kit._dec(o.leverage) == c) for c in shown], 4),
                 [_back(ticket_id)]),
    )


def outdated() -> Screen:
    """A button of a ticket that is gone: used, replaced, or from before a restart."""
    return Screen(page(say("**This ticket is out of date**"), say("Nothing was sent.")),
                  keyboard([button("Trade", START, BLUE)], [button("Home", HOME)]))


# ── refusals ────────────────────────────────────────────────────

def _back(ticket_id: str):
    return button("Back", draft_action("open", ticket_id, "ticket"))


def _use(order: Order, ticket_id: str, fits):
    action = draft_action("set", ticket_id, "amount" if order.spot else "margin", plain(fits))
    return button("Trade with {amount}" if order.spot else "Trade with {amount} margin", action, BLUE,
                  amount=kit.dollars(fits))


def _fits(order: Order, fits, position) -> Html:
    if order.spot:
        return say("It fits with {amount}.", amount=kit.dollars(fits))
    return say("It fits with {margin} margin: a {position} position.", margin=kit.dollars(fits),
               position=kit.dollars(position))


def not_enough(order: Order, *, ticket_id: str, need, free, fits=None, fits_position=None) -> Screen:
    """``fits``: the largest margin (spot: amount) that would go through, None if there is none."""
    fits = None if fits is None else kit.cents(fits, ROUND_DOWN)
    return Screen(
        page(block(_title(say("**Not enough free for this trade**"), order.network), _side_at(order)),
             quote(say("Needs  **{need}** free, fees included", need=kit.dollars(need)),
                   say("Free to use  **{amount}**", amount=kit.usd(free))),
             say("Nothing was sent. Add USDT0 to your Nado account first.") if fits is None
             else _fits(order, fits, fits_position)),
        keyboard([_use(order, ticket_id, fits)] if fits is not None else [],
                 [open_nado(order.network, BLUE if fits is None else None), _back(ticket_id)]),
    )


def not_enough_coins(order: Order, *, ticket_id: str, held, fits=None) -> Screen:
    """A spot sale of more than the account has. ``fits``: the dollar amount that sells all of it."""
    fits = None if fits is None else kit.cents(fits, ROUND_DOWN)
    return Screen(
        page(block(_title(say("**You have less {coin} than that**", coin=order.coin), order.network), _side_at(order)),
             quote(say("Your order  **{amount}**", amount=kit.coins(order.size, order.coin)),
                   say("You have  **{size}**", size=kit.coins(held, order.coin))),
             say("Nothing was sent.")),
        keyboard([_use(order, ticket_id, fits) if fits is not None else _another_amount(order, ticket_id)],
                 [_back(ticket_id)]),
    )


def _another_amount(order: Order, ticket_id: str):
    change = draft_action("open", ticket_id, "margin")
    return (button("Amount: {value}", change, BLUE, value=kit.dollars(order.position)) if order.spot
            else button("Margin: {value}", change, BLUE, value=kit.dollars(order.margin)))


def too_small(order: Order, *, ticket_id: str, smallest, fits=None, fits_position=None) -> Screen:
    """``fits``: the smallest margin (spot: amount) that reaches the market's smallest order."""
    fits = None if fits is None else kit.cents(fits, ROUND_UP)
    fix = _another_amount(order, ticket_id) if fits is None else _use(order, ticket_id, fits)
    return Screen(
        page(block(_title(say("**Too small for {coin}**", coin=order.coin), order.network), _side_at(order)),
             quote(say("Your order  **{amount}**", amount=kit.usd(order.position)),
                   say("Smallest order  **{amount}**", amount=kit.usd(smallest))),
             say("Nothing was sent.") if fits is None else _fits(order, fits, fits_position)),
        keyboard([fix], [_back(ticket_id)]),
    )


def price_moved(order: Order, *, ticket_id: str) -> Screen:
    """``order.worst`` is the limit the user confirmed, ``order.price`` the market now."""
    o = order
    return Screen(
        page(block(say("**{coin} moved, so nothing was bought**" if o.long else "**{coin} moved, so nothing was sold**",
                       coin=o.coin), kit.network_name(o.network)),
             quote(_worst_short(o), say("{coin} now  **{price}**", coin=o.coin, price=_price(o.price)))),
        keyboard([button("Review at the new price", draft_action("review", ticket_id), BLUE)],
                 [button("Cancel", cancel_draft(ticket_id))]),
    )


def _worst_short(o: Order) -> Html:
    return say("You pay at most  **{price}**" if o.long else "You sell at no less than  **{price}**",
               price=_price(o.worst))


def shared(*, network: str, coin: str, bot: str, ticket_id: str) -> Screen:
    """``bot``: the name of the bot on that market, as shown elsewhere."""
    return Screen(
        page(_title(say("**{bot} is trading {coin}**", bot=bot, coin=coin), network),
             say("Nado keeps one {coin} position per account. Your trade would change what the bot holds, "
                 "so it was not sent.", coin=coin)),
        keyboard([button("Choose another market", draft_action("open", ticket_id, "market"), BLUE)],
                 [button("Open bot", OPEN_BOT), _back(ticket_id)]),
    )


def not_sent(network: str, *, ticket_id: str | None = None, reason: str | None = None) -> Screen:
    """The order was refused, or a check before it could not be made. ``reason``: in the user's language."""
    return Screen(
        page(_title(say("**Your order did not go through**"), network),
             quote(_named(reason)) if reason else say("Nothing opened, so you can send it again.")),
        keyboard([button("Trade", START, BLUE)] if ticket_id is None
                 else [button("Review", draft_action("review", ticket_id), BLUE), _back(ticket_id)],
                 [button("Home", HOME)]),
    )


def not_checked(network: str, coin: str, *, ticket_id: str, bots: bool = False) -> Screen:
    """What must be known before an order could not be read: the account, or (``bots``) who trades there."""
    return not_sent(network, ticket_id=ticket_id, reason=html.unescape(
        say("Nadobro could not check if a bot is trading {coin}.", coin=coin) if bots
        else say("Nado did not answer, so your balance and positions could not be checked.")))


def too_soon(seconds: int) -> str:
    """The reason when two trades follow each other too fast."""
    return html.unescape(say("Your last trade was only a moment ago. Wait {seconds}s, then send this one again.",
                             seconds=max(1, seconds)))


# ── after the tap ───────────────────────────────────────────────

def _on_its_way() -> Html:
    return say("The result comes to this chat when Nado confirms. You can leave now.")


def opening(order: Order, *, held=None) -> Screen:
    """``held``: the position on that market before the order, as on the review."""
    o = order
    if o.spot or o.at is not None or reduces(o, held):
        status = say("🟡 Sending your order to Nado")
    else:
        status = say("🟡 {coin} long opening" if o.long else "🟡 {coin} short opening", coin=o.coin)
    return Screen(
        page(block(_title(say("**Buying {size}**" if o.long else "**Selling {size}**",
                              size=kit.coins(o.size, o.coin)), o.network), status), _on_its_way()),
        keyboard([button("Home", HOME)]),
    )


def closing(*, network: str, coin: str, long: bool, size) -> Screen:
    return Screen(
        page(block(_title(say("**Closing {size}**", size=coin if size is None else kit.coins(size, coin)), network),
                   say("🟡 {coin} long closing" if long else "🟡 {coin} short closing", coin=coin)), _on_its_way()),
        keyboard([button("Home", HOME)]),
    )


def order_placed(order: Order, *, digest: Optional[str], expires_in=None, updated_at: float | None = None) -> Screen:
    """An order at a chosen price that is now on Nado."""
    o = order
    short = kit.short_digest(digest)
    cancel = button("Cancel order", f"portfolio:cancel_order:d:{short}:{str(o.network).lower()}") if short else None
    size = kit.coins(o.size, o.coin)
    return Screen(
        page(block(_title(say("**Your order to buy {size} is placed**" if o.long
                              else "**Your order to sell {size} is placed**", size=size), o.network),
                   say("🟡 Waiting for the price")),
             quote(_waits_at(o), say("{coin} now  **{price}**", coin=o.coin, price=_price(o.price)),
                   None if o.spot else say("Stop loss  **set it after the order fills**")),
             say("You get a message when it fills."),
             None if expires_in is None
             else say("If it does not fill, Nado cancels it after {time}.", time=kit.lasted(expires_in)),
             kit.updated(updated_at)),
        keyboard([cancel, button("Portfolio", PORTFOLIO)], [button("Home", HOME)]),
    )


def filled(*, network: str, coin: str, long: bool, size, price, position=None, stop: ExitOrOff = None,
           take_profit: ExitOrOff = OFF, asked=None, rest_at=None, spot: bool = False,
           stays=None) -> Screen:
    """An order that opened. ``asked`` is set when only a part filled; the rest is cancelled, or
    still waits at ``rest_at``. ``stop=None``: one was asked for and is not confirmed.
    ``stays``: only for an order that made a position smaller: what is left of it, negative for a
    short, 0 when it is closed. The exits are not looked at then."""
    part = asked is not None and size is not None and kit._dec(asked) > kit._dec(size)
    shown = {"size": kit.coins(size, coin), "asked": kit.coins(asked, coin), "price": _price(price)}
    if part:
        title = say("**Bought {size} of {asked} at {price}**" if long else "**Sold {size} of {asked} at {price}**",
                    **shown)
        rest = kit.coins(kit._dec(asked) - kit._dec(size), coin)
        left = (say("The other {size} still waits at {price}.", size=rest, price=_price(rest_at)) if rest_at is not None
                else say("The other {size} did not fill and is cancelled.", size=rest))
    else:
        title = say("**Bought {size} at {price}**" if long else "**Sold {size} at {price}**", **shown)
        left = None

    if spot:
        return Screen(
            page(_title(title, network), left,
                 say("The {coin} is in your Nado account.", coin=coin) if long
                 else say("The USDT0 is in your Nado account.")),
            keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]))

    if stays is not None:
        now = (say("Position closed  **{state}**", state=word("yes")) if not stays else
               say("Stays open  **{size}** long" if kit._dec(stays) > 0 else "Stays open  **{size}** short",
                   size=kit.coins(stays, coin)))
        return Screen(
            page(_title(title, network), left, quote(now)),
            keyboard([button("View position", position_action(network, coin), BLUE) if stays else
                      button("Portfolio", PORTFOLIO), button("Home", HOME)]))

    status = None
    if stop is None:
        status = say("🔴 Needs you · {where}", where=kit.network_name(network))
        guard = say("Your {coin} long is **{position}**. Its stop loss is **not confirmed**." if long
                    else "Your {coin} short is **{position}**. Its stop loss is **not confirmed**.",
                    coin=coin, position=kit.dollars(position))
    elif _off(stop):
        guard = say("Your {coin} long is **{position}** and has **no stop loss**." if long
                    else "Your {coin} short is **{position}** and has **no stop loss**.",
                    coin=coin, position=kit.dollars(position))
    else:
        guard = say("Your stop loss is set at **{price}**, about {result} after fees." if stop.result is not None
                    else "Your stop loss is set at **{price}**.",
                    price=_level(stop.price), result=kit.signed(stop.result))
    if take_profit is None:
        profit = say("Your take profit is **not confirmed**.")
    elif _off(take_profit):
        profit = None
    else:
        profit = say("Your take profit is set at **{price}**.", price=_level(take_profit.price))

    view = position_action(network, coin)
    safe = isinstance(stop, Exit)
    return Screen(
        page(block(title, status) if status else _title(title, network), left, block(guard, profit)),
        keyboard([button("View position", view, BLUE)], [button("Home", HOME)]) if safe else
        keyboard([button("Set a stop loss", exit_action(network, coin, "sl"), BLUE)], [button("View position", view)]),
    )


def order_unknown(*, network: str, coin: str, long: bool, size, ref: str, stop_wanted: bool = True,
                  spot: bool = False) -> Screen:
    """``ref``: names the order for the read-only check: the ticket, or the order's digest.
    ``spot`` also fits an order that only makes a position smaller: nothing opens then."""
    if spot:
        asked = say("Asked to buy  **{size}**" if long else "Asked to sell  **{size}**", size=kit.coins(size, coin))
    else:
        asked = say("Asked for  **{size}** long" if long else "Asked for  **{size}** short", size=kit.coins(size, coin))
    return Screen(
        page(block(say("**Your {coin} order may have gone through**" if spot
                       else "**Your {coin} order may have opened**", coin=coin),
                   say("🔴 Needs you · {where}", where=kit.network_name(network))),
             quote(asked, None if spot else say("Stop loss  **not set yet**") if stop_wanted else _stop_fact(OFF)),
             say("Nado did not answer. Do not send it again before you check.")),
        keyboard([button("Check again", f"x:tr:check:{_net(network)}:{kit.short_digest(ref)}", BLUE)],
                 [button("Portfolio", PORTFOLIO), open_nado(network)]),
    )


def order_not_read(network: str, ref: str) -> Screen:
    """The check of ``order_unknown`` found nothing: that says nothing about the order."""
    return Screen(
        page(_title(say("**Your order could not be checked**"), network),
             say("Nado did not answer. Do not send it again before you check.")),
        keyboard([button("Check again", f"x:tr:check:{_net(network)}:{ref}", BLUE)],
                 [button("Portfolio", PORTFOLIO), open_nado(network)]))


# ── one position ────────────────────────────────────────────────

def position(*, network: str, coin: str, long: bool, size, entry, price, result, keep, stop: ExitOrOff,
             take_profit: ExitOrOff, liquidation=None, updated_at: float | None = None) -> Screen:
    """``result`` is before fees, ``keep`` what is left after them if it closes now.
    ``liquidation`` is shown only when Nado gives one."""
    title = say("**{coin} long, {result}**" if long else "**{coin} short, {result}**", coin=coin,
                result=kit.signed(result))
    if keep is None:
        after = say("After fees  **{result}**", result=kit.loading())
    elif kit.signed(keep).startswith(kit.MINUS):
        after = say("Close now and you lose about **{result}** after fees.", result=kit.usd(abs(kit._dec(keep))))
    else:
        after = say("Close now and you keep about **{result}** after fees.", result=kit.signed(keep))
    levels = [
        say("**{price}**  price now", price=_price(price)),
        say("**{price}**  you bought {size}" if long else "**{price}**  you sold {size}", price=_price(entry),
            size=kit.coins(size, coin)),
    ]
    if isinstance(stop, Exit):
        levels.append(say("**{price}**  stop loss, about {result}" if stop.result is not None
                          else "**{price}**  stop loss, result loading",
                          price=_price(stop.price), result=kit.signed(stop.result)))
    if isinstance(take_profit, Exit):
        levels.append(say("**{price}**  take profit, about {result}" if take_profit.result is not None
                          else "**{price}**  take profit, result loading",
                          price=_price(take_profit.price), result=kit.signed(take_profit.result)))
    if liquidation is not None:
        levels.append(say("**{price}**  Nado closes it here (liquidation)", price=_price(liquidation)))
    missing = [
        say("**No stop loss** set.") if _off(stop) else say("Stop loss not checked.") if stop is None else None,
        say("No take profit set.") if _off(take_profit)
        else say("Take profit not checked.") if take_profit is None else None,
    ]
    return Screen(
        page(block(_title(title, network), after), quote(*levels), block(*missing), kit.updated(updated_at)),
        keyboard(
            [button("Stop loss", exit_action(network, coin, "sl")),
             button("Take profit", exit_action(network, coin, "tp"))],
            [button("Close half", close_action(network, coin, HALF), RED),
             button("Close all", close_action(network, coin, ALL), RED)],
            [button("Refresh", position_action(network, coin)), button("Portfolio", PORTFOLIO), button("Home", HOME)],
        ),
    )


def _typing_hint(sl: bool, long: bool, price, margin) -> Html:
    if price is None:
        return say("Tap one, or type a price.")
    now = kit._dec(price)
    below = long == sl
    near = now * (Decimal("0.965") if below else Decimal("1.04"))
    for figures in (2, 3):  # a round example, as long as it lies on the right side
        example = near.quantize(Decimal(1).scaleb(near.adjusted() - figures + 1), rounding=ROUND_HALF_UP)
        if example != now and (example < now) == below:
            break
    values = {"example": plain(example), "margin": kit.dollars(margin)}
    if margin is None:
        return say("Tap one, or type a price like {example}.", **values)
    return say("Tap one, or type a price like {example} or a percent like 15%. Percent means how much of your "
               "{margin} margin you can lose, before fees." if sl else
               "Tap one, or type a price like {example} or a percent like 15%. Percent means how much you make "
               "on your {margin} margin, before fees.", **values)


def _exit_page(kind: str, *, network, coin, long, price, level, margin, choices, entry, ticket_id, wrong_side,
               isolated) -> Screen:
    sl = kind == "sl"
    if wrong_side:
        above = long != sl
        title = say(("**A stop loss here must be above {price}**" if above else "**A stop loss here must be below {price}**")
                    if sl else
                    ("**A take profit here must be above {price}**" if above
                     else "**A take profit here must be below {price}**"), price=_price(price))
    else:
        title = say("**Where should {coin} close?**" if sl else "**Where should {coin} take its profit?**", coin=coin)
    if sl:
        about = say("Stop loss · {coin} long, now {price}" if long else "Stop loss · {coin} short, now {price}",
                    coin=coin, price=_price(price))
    else:
        about = say("Take profit · {coin} long, now {price}" if long else "Take profit · {coin} short, now {price}",
                    coin=coin, price=_price(price))

    facts, warning, save = None, None, None
    if _off(level):
        facts = quote(_stop_fact(level) if sl else _profit_fact(level))
        warning = _unprotected(margin, isolated) if sl else None
    elif level is not None:
        if level.result is None:
            ends = say("After fees  **{result}**", result=kit.loading())
        elif kit.signed(level.result).startswith(kit.MINUS):
            ends = say("You lose  about **{amount}** after fees", amount=kit.usd(abs(kit._dec(level.result))))
        else:
            ends = say("You make  about **{amount}** after fees", amount=kit.usd(level.result))
        facts = quote(say("At  **{price}**", price=_level(level.price)), ends)

    if ticket_id is not None:
        def picks(choice): return draft_action("pick", ticket_id, kind, choice)
        def saves(value): return draft_action("save", ticket_id, kind, value)
        back = draft_action("open", ticket_id, "ticket")
    else:
        n, side = _net(network), "L" if long else "S"
        def picks(choice): return f"x:tr:epick:{n}:{coin}:{kind}:{choice}"
        def saves(value): return f"x:tr:esave:{n}:{coin}:{side}:{kind}:{value}"
        back = position_action(network, coin)
    if _off(level):
        save = button("Save without stop loss" if sl else "Save without take profit", saves(OFF), BLUE)
    elif level is not None:
        # The button carries the price as it is shown, so the number shown is the number that runs.
        save = button("Save {value}", saves(plain(kit.tick(level.price))), BLUE, value=_level(level.price))

    chosen = getattr(level, "chosen", None)
    cells = []
    for value in choices:
        amount = kit._dec(value)
        label = (kit.percent(value) if margin is not None
                 else kit.dollars(-amount) if sl else f"+{kit.dollars(amount)}")
        picked = chosen is not None and kit._dec(chosen) == amount
        cells.append(kit.pick(label, picks(f"{'d' if margin is None else 'p'}{plain(value)}"), chosen=picked))
    at_entry = None
    if sl and entry is not None and price is not None and (kit._dec(price) > kit._dec(entry)) == long \
            and kit._dec(price) != kit._dec(entry):
        at_entry = button("At entry price", picks("entry"), chosen=isinstance(level, Exit) and chosen is None
                          and kit._dec(level.price) == kit._dec(entry))
    none = button("No stop loss" if sl else "No take profit", picks(OFF), chosen=_off(level))
    return Screen(
        page(block(_title(title, network), about), facts, warning, _typing_hint(sl, long, price, margin)),
        keyboard(*kit.rows(cells, 3), [at_entry, none], [save],
                 [button("Back", back)]),
    )


def stop_loss(*, network: str, coin: str, long: bool, price, level: ExitOrOff, margin, choices: Sequence,
              entry=None, ticket_id: str | None = None, wrong_side: bool = False, isolated: bool = False) -> Screen:
    """The stop loss page, of an open position or (with ``ticket_id``) of a draft.

    ``level=None``: nothing chosen yet. ``choices`` are percents of the margin, or dollars when
    ``margin`` is None because it is unknown. ``entry`` is offered only while in profit.
    ``wrong_side``: the typed price would close at once and was not taken."""
    return _exit_page("sl", network=network, coin=coin, long=long, price=price, level=level, margin=margin,
                      choices=choices, entry=entry, ticket_id=ticket_id, wrong_side=wrong_side, isolated=isolated)


def take_profit(*, network: str, coin: str, long: bool, price, level: ExitOrOff, margin, choices: Sequence,
                ticket_id: str | None = None, wrong_side: bool = False) -> Screen:
    """The take profit page. The arguments mean the same as for the stop loss."""
    return _exit_page("tp", network=network, coin=coin, long=long, price=price, level=level, margin=margin,
                      choices=choices, entry=None, ticket_id=ticket_id, wrong_side=wrong_side, isolated=False)


def no_position(network: str, coin: str) -> Screen:
    return Screen(page(_title(say("**No {coin} position is open**", coin=coin), network)),
                  keyboard([button("History", HISTORY), button("Trade", START)], [button("Home", HOME)]))


def not_read(network: str, coin: str) -> Screen:
    """The position could not be read: that says nothing about whether it is open."""
    return Screen(
        page(_title(say("**Your {coin} position could not be read**", coin=coin), network),
             say("Nado did not answer in time. Checking again is safe: it only reads.")),
        keyboard([button("Check again", position_action(network, coin), BLUE)],
                 [open_nado(network), button("Home", HOME)]))


def exit_not_saved(kind: str, *, network: str, coin: str, reason: str | None = None, unsure: bool = False) -> Screen:
    """``kind``: "sl" or "tp". ``unsure``: Nado may have taken the change."""
    sl = kind == "sl"
    if unsure:
        title = say("**Your {coin} stop loss is not confirmed**" if sl else "**Your {coin} take profit is not confirmed**", coin=coin)
        then = say("Look at the position before you change it again.")
    else:
        title = say("**Your {coin} stop loss did not change**" if sl else "**Your {coin} take profit did not change**", coin=coin)
        then = None
    again = button("Try again", exit_action(network, coin, kind), None if unsure else BLUE)
    view = button("View position", position_action(network, coin), BLUE if unsure else None)
    return Screen(page(_title(title, network), quote(_named(reason)) if reason else None, then),
                  keyboard([view, again] if unsure else [again, view], [button("Home", HOME)]))


# ── closing ─────────────────────────────────────────────────────

def close_all(*, network: str, coin: str, long: bool, size, value, result, stop: ExitOrOff,
              take_profit: ExitOrOff = OFF, bot: str | None = None, bot_unread: bool = False,
              updated_at: float | None = None) -> Screen:
    """``result`` is after fees. ``bot``: the bot that trades this market now. ``bot_unread``: that is not known."""
    sl, tp = not _off(stop), not _off(take_profit)  # not checked counts as there: both go either way
    also = say("Also cancels  its stop loss, its take profit and all {coin} orders" if sl and tp else
               "Also cancels  its stop loss and all {coin} orders" if sl else
               "Also cancels  its take profit and all {coin} orders" if tp else
               "Also cancels  all {coin} orders", coin=coin)
    return _close(network, coin, long, size, value, ALL, updated_at,
                  title=say("**Close your {coin} long?**" if long else "**Close your {coin} short?**", coin=coin),
                  facts=[say("You end at  **{result}**" if result is None else
                             "You end at  about **{result}** after fees", result=kit.signed(result)), also],
                  end=block(say("It closes at the market price."), _bots_part(bot, coin, bot_unread)))


def close_half(*, network: str, coin: str, long: bool, size, left, value, result, stop: ExitOrOff,
               take_profit: ExitOrOff = OFF, bot: str | None = None, bot_unread: bool = False,
               updated_at: float | None = None) -> Screen:
    """``size``, ``value`` and ``result`` are of the part that closes, ``left`` is what stays."""
    if isinstance(stop, Exit):
        guard = say("Stop loss  **{price}** stays for the rest", price=_level(stop.price))
    else:
        guard = say("Stop loss  **not checked**") if stop is None else say("Stop loss  **none** for the rest")
    profit = say("Take profit  **{price}** stays for the rest", price=_level(take_profit.price)) \
        if isinstance(take_profit, Exit) else say("Take profit  **not checked**") if take_profit is None else None
    return _close(network, coin, long, size, value, HALF, updated_at,
                  title=say("**Close half of your {coin} long?**" if long else "**Close half of your {coin} short?**",
                            coin=coin),
                  facts=[say("This half ends at  **{result}**" if result is None else
                             "This half ends at  about **{result}** after fees", result=kit.signed(result)),
                         say("Stays open  **{size}** long" if long else "Stays open  **{size}** short",
                             size=kit.coins(left, coin)), guard, profit],
                  end=block(say("It closes at the market price. Your other {coin} orders stay.", coin=coin),
                            _bots_part(bot, coin, bot_unread)))


def _bots_part(bot: str | None, coin: str, unread: bool) -> Html | None:
    if unread:
        return say("Nadobro could not check if a bot is trading {coin}.", coin=coin)
    return None if bot is None else say("{bot} is trading {coin}. This also closes what the bot holds.", bot=bot, coin=coin)


def _close(network, coin, long, size, value, part, updated_at, *, title, facts, end) -> Screen:
    closes = say("Closes  **{size}**" if value is None else "Closes  **{size}**, about {worth}",
                 size=kit.coins(size, coin), worth=kit.worth(value))
    if size is None and part == HALF:
        go = button("Refresh", close_action(network, coin, HALF), BLUE)
    else:
        code = close_code(network, coin, long, size, part)
        go = button("Close now" if part == ALL else "Close half now", f"x:tr:shut:{_net(network)}:{coin}:{part}:{code}", RED)
    return Screen(
        page(_title(title, network), quote(closes, *facts), end, kit.updated(updated_at)),
        keyboard([go], [button("Keep it", position_action(network, coin))]),
    )


def half_too_small(*, network: str, coin: str, long: bool, value, smallest) -> Screen:
    """Half of the position is less than the market takes."""
    return Screen(
        page(_title(say("**Half of your {coin} long is too small to close**" if long
                        else "**Half of your {coin} short is too small to close**", coin=coin), network),
             quote(say("Half  **{amount}**", amount=kit.usd(value)),
                   say("Smallest order  **{amount}**", amount=kit.usd(smallest))),
             say("Nothing was closed. You can close all of it.")),
        keyboard([button("Close all", close_action(network, coin, ALL), RED)],
                 [button("Keep it", position_action(network, coin))]),
    )


def closed(*, network: str, coin: str, long: bool, reported: bool = True, orders_unsure: bool = False) -> Screen:
    """The whole position is closed. Its figures follow as a card, once Nado reports them.
    ``reported=False``: they did not come in time. ``orders_unsure``: its orders may still wait on Nado."""
    title = Html(f"<b>{say('{coin} long closed' if long else '{coin} short closed', coin=coin)}</b>")
    return Screen(
        page(_title(title, network),
             say("The result comes to this chat when Nado reports it.") if reported
             else say("Nado has not reported the result yet. You find it in History."),
             say("Some {coin} orders may still be open. Check them in Portfolio.", coin=coin) if orders_unsure else None),
        keyboard([button("Portfolio", PORTFOLIO, BLUE)] if orders_unsure else [],
                 [button("History", HISTORY), button("Trade", START)], [button("Home", HOME)]),
    )


def half_closed(*, network: str, coin: str, long: bool, left, stop: ExitOrOff) -> Screen:
    guard = (say("Stop loss  **{price}** stays for the rest", price=_level(stop.price)) if isinstance(stop, Exit)
             else say("Stop loss  **not checked**") if stop is None else say("Stop loss  **none** for the rest"))
    return Screen(
        page(_title(say("**Half of your {coin} long is closed**" if long else "**Half of your {coin} short is closed**",
                        coin=coin), network),
             quote(say("Stays open  **{size}** long" if long else "Stays open  **{size}** short",
                       size=kit.coins(left, coin)), guard)),
        keyboard([button("View position", position_action(network, coin), BLUE)], [button("Home", HOME)]),
    )


def not_closed(*, network: str, coin: str, long: bool, part: str, reason: str) -> Screen:
    """The close was refused. ``reason``: in the user's language."""
    return Screen(
        page(_title(say("**Your {coin} long is still open**" if long else "**Your {coin} short is still open**",
                        coin=coin), network), quote(_named(reason))),
        keyboard([button("Close position", close_action(network, coin, part), RED)],
                 [button("View position", position_action(network, coin)), open_nado(network)]),
    )


def close_unknown(*, network: str, coin: str, size) -> Screen:
    """Nado did not confirm the close. ``size``: what was asked to close."""
    where = kit.network_name(network)
    return Screen(
        page(say("**Your {coin} position may still be open** · {network}", coin=coin, network=where) if size is None
             else say("**{size} may still be open** · {network}", size=kit.coins(size, coin), network=where),
             quote(say("Position closed  **{state}**", state=word("not confirmed"))),
             say("Nado did not answer in time. Checking again is safe: it only reads.")),
        keyboard([button("Check again", position_action(network, coin), BLUE)],
                 [button("Close position", close_action(network, coin, ALL), RED), open_nado(network)],
                 [button("Home", HOME)]),
    )
