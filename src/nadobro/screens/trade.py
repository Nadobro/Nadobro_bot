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
    level as _level, net as _net, open_nado, page, plain, position_action, price as _price, say, word,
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

def _head(title: str, network: str, *under: Optional[str]) -> Html:
    """The first line, the Testnet line directly under it, then what belongs to the title."""
    return block(title, kit.test_note(network), *under)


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


def _stop_fact(stop: ExitOrOff, *, result_due: bool = True) -> Html:
    """``result_due=False``: a missing result was never asked for, so it is not called loading."""
    if _off(stop):
        return say("No stop loss")
    if stop is None:
        return say("Stop loss  {price}", price=kit.loading())
    if stop.result is None:
        return say("Stop loss  {price}, result loading" if result_due else "Stop loss  {price}", price=_level(stop.price))
    return say("Stop loss  {price}, about {result}", price=_level(stop.price), result=kit.signed(stop.result))


def _profit_fact(level: ExitOrOff, *, result_due: bool = True) -> Html | None:
    """Nothing when there is no take profit: only a missing stop loss needs the user."""
    if _off(level):
        return None
    if level is None:
        return say("Take profit  {price}", price=kit.loading())
    if level.result is None:
        return say("Take profit  {price}, result loading" if result_due else "Take profit  {price}",
                   price=_level(level.price))
    return say("Take profit  {price}, about {result}", price=_level(level.price), result=kit.signed(level.result))


def _waits_at(order: Order) -> Html:
    return say("Buys at  {price} or lower" if order.long else "Sells at  {price} or higher", price=_level(order.at))


def _unprotected(margin, isolated: bool) -> Html:
    if margin is None:
        return say("No stop loss. The loss can grow until Nado closes the position.")
    return say("No stop loss. It can lose its whole {margin} margin." if isolated else
               "No stop loss. It can lose more than its {margin} margin.", margin=kit.dollars(margin))


# ── ticket and review ───────────────────────────────────────────

def ticket(order: Order, *, ticket_id: str, free, held=None, updated_at: float | None = None) -> Screen:
    """``held``: how much of the coin the account has, for a spot sale."""
    o = order
    if o.spot:
        facts = block(
            say("You pay  about {amount} for {size}" if o.long else "You get  about {amount} for {size}",
                amount=kit.dollars(o.position), size=kit.coins(o.size, o.coin)),
            _waits_at(o) if o.at is not None else None,
            say("Free  {amount}", amount=kit.usd(free)) if o.long
            else say("You have  {size}", size=kit.coins(held, o.coin)),
        )
    else:
        waits = o.at is not None
        facts = block(
            say("Position  {position}", position=kit.dollars(o.position)),
            _waits_at(o) if waits else None,
            say("Stop loss  set it after the order fills") if waits else _stop_fact(o.stop),
            None if waits else _profit_fact(o.take_profit),
            say("Free  {amount}", amount=kit.usd(free)),
        )

    unknown = None in (o.price, o.size, o.position, free if o.long or not o.spot else held)

    def opens(name: str) -> str:
        return draft_action("open", ticket_id, name)

    buy, sell = draft_action("side", ticket_id, "long"), draft_action("side", ticket_id, "short")
    return Screen(
        page(_head(Html(f"<b>{html.escape(o.coin)} {_price(o.price)}</b>"), o.network), facts),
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
    if smaller:
        kind = say("Your order  {amount}", amount=kit.dollars(o.position))
    elif o.spot:
        kind = say("Spot, you pay about {amount}" if o.long else "Spot, you get about {amount}",
                   amount=kit.dollars(o.position))
    else:
        kind = say("Long at {leverage}, {margin} margin" if o.long else "Short at {leverage}, {margin} margin",
                   leverage=kit.times(o.leverage), margin=kit.dollars(o.margin))
    # The size in the title says how large it is. Its value is a line only while it is unknown.
    unsized = say("Position  {position}", position=kit.loading()) if o.position is None and not (o.spot or smaller) else None
    if waits:
        prices = [_waits_at(o), say("{coin} now  {price}", coin=o.coin, price=_level(o.price))]
    else:
        prices = [_price_fact(o)]
    if o.spot or smaller:
        exits = []
    elif waits:
        exits = [say("Stop loss  set it after the order fills")]
    else:
        exits = [_unprotected(o.margin, isolated) if _off(o.stop) else _stop_fact(o.stop), _profit_fact(o.take_profit)]

    notes = []
    if _against(o, held):
        long_held = kit._dec(held) > 0
        notes.append(say(("This makes your {size} long smaller." if long_held else "This makes your {size} short smaller.")
                         if smaller else
                         ("This closes your {size} long first." if long_held else "This closes your {size} short first."),
                         size=kit.coins(held, o.coin)))
    elif held and not o.spot:
        notes.append(say("Adds to your {size} long." if kit._dec(held) > 0 else "Adds to your {size} short.",
                         size=kit.coins(held, o.coin)))
    if waits:
        if o.price is not None and (kit._dec(o.at) >= kit._dec(o.price) if o.long
                                    else kit._dec(o.at) <= kit._dec(o.price)):
            notes.append(say("The price is already there, so this order can fill at once."))
        if expires_in is not None:
            notes.append(say("If it does not fill, Nado cancels it after {time}.", time=kit.lasted(expires_in)))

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
        page(_head(title, o.network), block(kind, unsized, *prices, *exits, _fee_fact(o)), block(*notes)),
        keyboard([go], [button("Change", draft_action("open", ticket_id, "ticket")),
                        button("Cancel", cancel_draft(ticket_id))]),
    )


def _price_fact(o: Order) -> Html:
    """The market price and the limit sent with the order."""
    if o.price is None:
        return say("Price  {price}", price=kit.loading())
    if o.worst is None:
        return say("Price  about {price}, limit loading", price=_level(o.price))
    return say("Price  about {price}, at most {worst}" if o.long else "Price  about {price}, at least {worst}",
               price=_level(o.price), worst=_level(o.worst))


def _fee_fact(o: Order) -> Html:
    if o.fee is None or o.nadobro_fee is None:
        return say("Fee  {fee}", fee=kit.loading())
    return say("Fee  about {fee}", fee=_fee(o.fee))


# ── the pages of a ticket ───────────────────────────────────────

def market_page(order: Order, *, ticket_id: str, spot: bool, coins: Sequence[str], missing: str | None = None) -> Screen:
    """``coins``: the ones worth a button; any other is typed. ``missing``: a typed name Nado does not have."""
    o, kind = order, "s" if spot else "p"
    cells = [kit.pick(c, draft_action("coin", ticket_id, kind, c), chosen=c == o.coin and spot == o.spot) for c in coins]
    return Screen(
        page(_head(say("**Which coin do you want to trade?**"), o.network,
                   None if missing is None else say("Nado has no market called {name}.", name=missing)),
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
        page(_head(say("**At which price?**"), o.network),
             block(say("{coin} now  {price}", coin=o.coin, price=_price(o.price)),
                   _waits_at(o) if o.at is not None else None),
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
        page(_head(title, o.network),
             say("Free  {amount}", amount=kit.usd(free)) if o.long or not o.spot else None,
             say("Tap one, or type {low} to {high}.", low=kit.dollars(kit.cents(smallest, ROUND_UP)),
                 high=kit.dollars(kit.cents(largest, ROUND_DOWN))) if known else say("Tap one, or type an amount.")),
        keyboard(*kit.rows([kit.pick(kit.dollars(c), draft_action("put", ticket_id, what, plain(c)),
                                     chosen=now is not None and kit._dec(now) == kit._dec(c)) for c in shown], 2),
                 [_back(ticket_id)]),
    )


def leverage_page(order: Order, *, ticket_id: str, highest, choices: Sequence = (1, 2, 3, 5, 10, 20, 50)) -> Screen:
    """``highest``: the most Nado allows on this market, None while it is loading."""
    o = order
    shown = sorted({c for c in choices if c <= highest} | {highest}) if highest is not None else []
    return Screen(
        page(_head(say("**How much leverage on {coin}?**", coin=o.coin), o.network),
             say("Position  {position}", position=kit.dollars(o.position)),
             say("Tap one. The limit is loading.") if highest is None
             else say("Tap one, or type 1 to {high}.", high=plain(highest))),
        keyboard(*kit.rows([kit.pick(kit.times(c), draft_action("put", ticket_id, "lev", plain(c)),
                                     chosen=o.leverage is not None and kit._dec(o.leverage) == c) for c in shown], 4),
                 [_back(ticket_id)]),
    )


def outdated() -> Screen:
    """A button of a ticket that is gone: used, replaced, or from before a restart."""
    return Screen(block(say("**This ticket is out of date**"), say("Nothing was sent.")),
                  keyboard([button("Trade", START, BLUE)], [button("Home", HOME)]))


# ── refusals ────────────────────────────────────────────────────

def _back(ticket_id: str):
    return button("Back", draft_action("open", ticket_id, "ticket"))


def _use(order: Order, ticket_id: str, fits):
    action = draft_action("set", ticket_id, "amount" if order.spot else "margin", plain(fits))
    return button("Trade with {amount}" if order.spot else "Trade with {amount} margin", action, BLUE,
                  amount=kit.dollars(fits))


def not_enough(order: Order, *, ticket_id: str, need, free, fits=None, fits_position=None) -> Screen:
    """``fits``: the largest margin (spot: amount) that would go through, None if there is none.
    It is offered on the button; ``fits_position`` is no longer written out."""
    fits = None if fits is None else kit.cents(fits, ROUND_DOWN)
    return Screen(
        page(_head(say("**Not enough free for this trade**"), order.network, say("Nothing was sent.")),
             block(say("Needs  {need}, fees included", need=kit.dollars(need)),
                   say("Free  {amount}", amount=kit.usd(free))),
             say("Add USDT0 to your Nado account.") if fits is None else None),
        keyboard([_use(order, ticket_id, fits)] if fits is not None else [],
                 [open_nado(order.network, BLUE if fits is None else None), _back(ticket_id)]),
    )


def not_enough_coins(order: Order, *, ticket_id: str, held, fits=None) -> Screen:
    """A spot sale of more than the account has. ``fits``: the dollar amount that sells all of it."""
    fits = None if fits is None else kit.cents(fits, ROUND_DOWN)
    return Screen(
        page(_head(say("**You have less {coin} than that**", coin=order.coin), order.network, say("Nothing was sent.")),
             block(say("Your order  {amount}", amount=kit.coins(order.size, order.coin)),
                   say("You have  {size}", size=kit.coins(held, order.coin)))),
        keyboard([_use(order, ticket_id, fits) if fits is not None else _another_amount(order, ticket_id)],
                 [_back(ticket_id)]),
    )


def _another_amount(order: Order, ticket_id: str):
    change = draft_action("open", ticket_id, "margin")
    return (button("Amount: {value}", change, BLUE, value=kit.dollars(order.position)) if order.spot
            else button("Margin: {value}", change, BLUE, value=kit.dollars(order.margin)))


def too_small(order: Order, *, ticket_id: str, smallest, fits=None, fits_position=None) -> Screen:
    """``fits``: the smallest margin (spot: amount) that reaches the market's smallest order.
    It is offered on the button; ``fits_position`` is no longer written out."""
    fits = None if fits is None else kit.cents(fits, ROUND_UP)
    fix = _another_amount(order, ticket_id) if fits is None else _use(order, ticket_id, fits)
    return Screen(
        page(_head(say("**Too small for {coin}**", coin=order.coin), order.network, say("Nothing was sent.")),
             block(say("Your order  {amount}", amount=kit.usd(order.position)),
                   say("Smallest order  {amount}", amount=kit.usd(smallest)))),
        keyboard([fix], [_back(ticket_id)]),
    )


def price_moved(order: Order, *, ticket_id: str) -> Screen:
    """``order.worst`` is the limit the user confirmed, ``order.price`` the market now."""
    o = order
    return Screen(
        page(_head(say("**{coin} moved, so nothing was bought**" if o.long else "**{coin} moved, so nothing was sold**",
                       coin=o.coin), o.network),
             block(say("Your limit  {price}", price=_price(o.worst)),
                   say("{coin} now  {price}", coin=o.coin, price=_price(o.price)))),
        keyboard([button("Review at the new price", draft_action("review", ticket_id), BLUE)],
                 [button("Cancel", cancel_draft(ticket_id))]),
    )


def shared(*, network: str, coin: str, bot: str, ticket_id: str) -> Screen:
    """``bot``: the name of the bot on that market, as shown elsewhere."""
    return Screen(
        _head(say("**{bot} is trading {coin}**", bot=bot, coin=coin), network,
              say("Your trade would change what the bot holds, so it was not sent.")),
        keyboard([button("Choose another market", draft_action("open", ticket_id, "market"), BLUE)],
                 [button("Open bot", OPEN_BOT), _back(ticket_id)]),
    )


def not_sent(network: str, *, ticket_id: str | None = None, reason: str | None = None) -> Screen:
    """The order was refused, or a check before it could not be made. ``reason``: in the user's language."""
    return Screen(
        _head(say("**Your order did not go through**"), network,
              _named(reason) if reason else say("Nothing opened, so you can send it again.")),
        keyboard([button("Trade", START, BLUE)] if ticket_id is None
                 else [button("Review", draft_action("review", ticket_id), BLUE), _back(ticket_id)],
                 [button("Home", HOME)]),
    )


def not_checked(network: str, coin: str, *, ticket_id: str, bots: bool = False) -> Screen:
    """What must be known before an order could not be read: the account, or (``bots``) who trades there."""
    return not_sent(network, ticket_id=ticket_id, reason=html.unescape(
        say("Nadobro could not check if a bot is trading {coin}.", coin=coin) if bots
        else say("Nado did not answer, so your balance could not be checked.")))


def too_soon(seconds: int) -> str:
    """The reason when two trades follow each other too fast."""
    return html.unescape(say("Too soon after your last trade. Wait {seconds}s, then send it again.",
                             seconds=max(1, seconds)))


# ── after the tap ───────────────────────────────────────────────

def opening(order: Order, *, held=None) -> Screen:
    """``held``: the position on that market before the order, as on the review. Nothing here
    promises a position: an order can also only make one smaller."""
    o = order
    return Screen(
        _head(say("**Buying {size}**" if o.long else "**Selling {size}**", size=kit.coins(o.size, o.coin)), o.network,
              say("🟡 Sending your order to Nado")),
        keyboard([button("Home", HOME)]),
    )


def closing(*, network: str, coin: str, long: bool, size) -> Screen:
    return Screen(
        _head(say("**Closing {size} long**" if long else "**Closing {size} short**",
                  size=coin if size is None else kit.coins(size, coin)), network,
              say("🟡 Sending your order to Nado")),
        keyboard([button("Home", HOME)]),
    )


def order_placed(order: Order, *, digest: Optional[str], expires_in=None, updated_at: float | None = None) -> Screen:
    """An order at a chosen price that is now on Nado."""
    o = order
    short = kit.short_digest(digest)
    cancel = button("Cancel order", f"portfolio:cancel_order:d:{short}:{str(o.network).lower()}") if short else None
    size = kit.coins(o.size, o.coin)
    return Screen(
        page(_head(say("**Your order to buy {size} is placed**" if o.long
                       else "**Your order to sell {size} is placed**", size=size), o.network),
             block(_waits_at(o), say("{coin} now  {price}", coin=o.coin, price=_price(o.price)),
                   None if o.spot else say("Stop loss  set it after the order fills")),
             None if expires_in is None
             else say("If it does not fill, Nado cancels it after {time}.", time=kit.lasted(expires_in))),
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
                else say("The other {size} is cancelled.", size=rest))
    else:
        title = say("**Bought {size} at {price}**" if long else "**Sold {size} at {price}**", **shown)
        left = None

    if spot:
        return Screen(_head(title, network, left), keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]))

    if stays is not None:
        now = (say("Your {coin} position is closed.", coin=coin) if not stays else
               say("Stays open  {size} long" if kit._dec(stays) > 0 else "Stays open  {size} short",
                   size=kit.coins(stays, coin)))
        return Screen(
            _head(title, network, left, now),
            keyboard([button("View position", position_action(network, coin), BLUE) if stays else
                      button("Portfolio", PORTFOLIO), button("Home", HOME)]))

    held = {"coin": coin, "position": kit.dollars(position)}
    if stop is None:
        guard = say("🔴 {coin} long  {position}, stop loss not confirmed" if long
                    else "🔴 {coin} short  {position}, stop loss not confirmed", **held)
    elif _off(stop):
        guard = say("{coin} long  {position}, no stop loss" if long else "{coin} short  {position}, no stop loss", **held)
    else:
        guard = _stop_fact(stop, result_due=False)
    profit = say("Take profit not confirmed") if take_profit is None else _profit_fact(take_profit, result_due=False)

    view = position_action(network, coin)
    safe = isinstance(stop, Exit)
    return Screen(
        _head(title, network, left, guard, profit),
        keyboard([button("View position", view, BLUE)], [button("Home", HOME)]) if safe else
        keyboard([button("Set a stop loss", exit_action(network, coin, "sl"), BLUE)], [button("View position", view)]),
    )


def _check_first() -> Html:
    """The one line of a screen about something Nado did not confirm."""
    return say("🔴 Check before sending it again.")


def order_unknown(*, network: str, coin: str, long: bool, size, ref: str, stop_wanted: bool = True,
                  spot: bool = False) -> Screen:
    """``ref``: names the order for the read-only check: the ticket, or the order's digest.
    ``spot`` also fits an order that only makes a position smaller: nothing opens then."""
    if spot:
        asked = say("Asked to buy  {size}" if long else "Asked to sell  {size}", size=kit.coins(size, coin))
    else:
        asked = say("Asked for  {size} long" if long else "Asked for  {size} short", size=kit.coins(size, coin))
    return Screen(
        page(_head(say("**Your {coin} order may have gone through**" if spot
                       else "**Your {coin} order may have opened**", coin=coin), network, _check_first()),
             block(asked, None if spot else say("Stop loss  not set yet") if stop_wanted else say("No stop loss"))),
        keyboard([button("Check again", f"x:tr:check:{_net(network)}:{kit.short_digest(ref)}", BLUE)],
                 [button("Portfolio", PORTFOLIO), open_nado(network)]),
    )


def order_not_read(network: str, ref: str) -> Screen:
    """The check of ``order_unknown`` found nothing: that says nothing about the order."""
    return Screen(
        _head(say("**Your order could not be checked**"), network, _check_first()),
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
        after = say("After fees  {result}", result=kit.loading())
    elif kit.signed(keep).startswith(kit.MINUS):
        after = say("Closing now loses about {result} after fees", result=kit.usd(abs(kit._dec(keep))))
    else:
        after = say("Closing now keeps about {result} after fees", result=kit.signed(keep))
    if size is None or entry is None:
        opened = say("Bought  {size}" if long else "Sold  {size}", size=kit.loading())
    else:
        opened = say("Bought  {size} at {price}" if long else "Sold  {size} at {price}", size=kit.coins(size, coin),
                     price=_price(entry))
    return Screen(
        page(_head(title, network, after),
             block(say("Now  {price}", price=_price(price)), opened,
                   say("Stop loss  not checked") if stop is None else _stop_fact(stop),
                   say("Take profit  not checked") if take_profit is None else _profit_fact(take_profit),
                   None if liquidation is None else say("Liquidation  {price}", price=_price(liquidation)))),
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
    if margin is None:
        return say("Tap one, or type a price like {example}.", example=plain(example))
    return say("Tap one, or type a price like {example} or a percent like 15%.", example=plain(example))


def _exit_page(kind: str, *, network, coin, long, price, level, margin, choices, entry, ticket_id, wrong_side,
               isolated) -> Screen:
    sl = kind == "sl"
    if wrong_side:
        above = long != sl
        title = say(("**A stop loss here must be above {price}**" if above else "**A stop loss here must be below {price}**")
                    if sl else
                    ("**A take profit here must be above {price}**" if above
                     else "**A take profit here must be below {price}**"), price=_price(price))
    elif sl:
        title = say("**{coin} long stop loss**" if long else "**{coin} short stop loss**", coin=coin)
    else:
        title = say("**{coin} long take profit**" if long else "**{coin} short take profit**", coin=coin)

    save = None
    if _off(level):
        fact = _unprotected(margin, isolated) if sl else say("No take profit")
    elif level is None:
        fact = None
    else:
        fact = _stop_fact(level) if sl else _profit_fact(level)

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
        page(_head(title, network), block(say("Now  {price}", price=_price(price)), fact),
             _typing_hint(sl, long, price, margin)),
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
    return Screen(_head(say("**No {coin} position is open**", coin=coin), network),
                  keyboard([button("History", HISTORY), button("Trade", START)], [button("Home", HOME)]))


def not_read(network: str, coin: str) -> Screen:
    """The position could not be read: that says nothing about whether it is open."""
    return Screen(
        _head(say("**Your {coin} position could not be read**", coin=coin), network, say("Nado did not answer.")),
        keyboard([button("Check again", position_action(network, coin), BLUE)],
                 [open_nado(network), button("Home", HOME)]))


def exit_not_saved(kind: str, *, network: str, coin: str, reason: str | None = None, unsure: bool = False) -> Screen:
    """``kind``: "sl" or "tp". ``unsure``: Nado may have taken the change."""
    sl = kind == "sl"
    if unsure:
        title = say("**Your {coin} stop loss is not confirmed**" if sl else "**Your {coin} take profit is not confirmed**", coin=coin)
        then = say("🔴 Check the position before changing it again.")
    else:
        title = say("**Your {coin} stop loss did not change**" if sl else "**Your {coin} take profit did not change**", coin=coin)
        then = None
    again = button("Try again", exit_action(network, coin, kind), None if unsure else BLUE)
    view = button("View position", position_action(network, coin), BLUE if unsure else None)
    return Screen(_head(title, network, then, _named(reason) if reason else None),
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
    return _close(network, coin, long, size, value, ALL,
                  title=say("**Close your {coin} long?**" if long else "**Close your {coin} short?**", coin=coin),
                  facts=[say("You end at  {result}" if result is None else
                             "You end at  about {result} after fees", result=kit.signed(result)), also],
                  end=_bots_part(bot, coin, bot_unread))


def _rest_guard(stop: ExitOrOff) -> Html:
    if isinstance(stop, Exit):
        return say("Stop loss  {price} stays for the rest", price=_level(stop.price))
    return say("Stop loss  not checked") if stop is None else say("No stop loss for the rest")


def close_half(*, network: str, coin: str, long: bool, size, left, value, result, stop: ExitOrOff,
               take_profit: ExitOrOff = OFF, bot: str | None = None, bot_unread: bool = False,
               updated_at: float | None = None) -> Screen:
    """``size``, ``value`` and ``result`` are of the part that closes, ``left`` is what stays."""
    profit = say("Take profit  {price} stays for the rest", price=_level(take_profit.price)) \
        if isinstance(take_profit, Exit) else say("Take profit  not checked") if take_profit is None else None
    return _close(network, coin, long, size, value, HALF,
                  title=say("**Close half of your {coin} long?**" if long else "**Close half of your {coin} short?**",
                            coin=coin),
                  facts=[say("This half ends at  {result}" if result is None else
                             "This half ends at  about {result} after fees", result=kit.signed(result)),
                         say("Stays open  {size} long" if long else "Stays open  {size} short",
                             size=kit.coins(left, coin)), _rest_guard(stop), profit],
                  end=_bots_part(bot, coin, bot_unread))


def _bots_part(bot: str | None, coin: str, unread: bool) -> Html | None:
    if unread:
        return say("Nadobro could not check if a bot is trading {coin}.", coin=coin)
    return None if bot is None else say("{bot} is trading {coin}. This also closes what the bot holds.", bot=bot, coin=coin)


def _close(network, coin, long, size, value, part, *, title, facts, end) -> Screen:
    closes = say("Closes  {size}" if value is None else "Closes  {size}, about {worth}",
                 size=kit.coins(size, coin), worth=kit.worth(value))
    if size is None and part == HALF:
        go = button("Refresh", close_action(network, coin, HALF), BLUE)
    else:
        code = close_code(network, coin, long, size, part)
        go = button("Close now" if part == ALL else "Close half now", f"x:tr:shut:{_net(network)}:{coin}:{part}:{code}", RED)
    return Screen(
        page(_head(title, network), block(closes, *facts), end),
        keyboard([go], [button("Keep it", position_action(network, coin))]),
    )


def half_too_small(*, network: str, coin: str, long: bool, value, smallest) -> Screen:
    """Half of the position is less than the market takes."""
    return Screen(
        page(_head(say("**Half of your {coin} long is too small to close**" if long
                       else "**Half of your {coin} short is too small to close**", coin=coin), network),
             block(say("Half  {amount}", amount=kit.usd(value)),
                   say("Smallest order  {amount}", amount=kit.usd(smallest)))),
        keyboard([button("Close all", close_action(network, coin, ALL), RED)],
                 [button("Keep it", position_action(network, coin))]),
    )


def closed(*, network: str, coin: str, long: bool, reported: bool = True, orders_unsure: bool = False) -> Screen:
    """The whole position is closed. Its figures follow as a card, once Nado reports them.
    ``reported=False``: they did not come in time. ``orders_unsure``: its orders may still wait on Nado."""
    return Screen(
        _head(say("**{coin} long closed**" if long else "**{coin} short closed**", coin=coin), network,
              None if reported else say("Nado has not reported the result yet. See History."),
              say("🔴 Some {coin} orders may still be open. Check Portfolio.", coin=coin) if orders_unsure else None),
        keyboard([button("Portfolio", PORTFOLIO, BLUE)] if orders_unsure else [],
                 [button("History", HISTORY), button("Trade", START)], [button("Home", HOME)]),
    )


def half_closed(*, network: str, coin: str, long: bool, left, stop: ExitOrOff) -> Screen:
    return Screen(
        page(_head(say("**Half of your {coin} long is closed**" if long else "**Half of your {coin} short is closed**",
                       coin=coin), network),
             block(say("Stays open  {size} long" if long else "Stays open  {size} short", size=kit.coins(left, coin)),
                   _rest_guard(stop))),
        keyboard([button("View position", position_action(network, coin), BLUE)], [button("Home", HOME)]),
    )


def not_closed(*, network: str, coin: str, long: bool, part: str, reason: str) -> Screen:
    """The close was refused. ``reason``: in the user's language."""
    return Screen(
        _head(say("**Your {coin} long is still open**" if long else "**Your {coin} short is still open**",
                  coin=coin), network, _named(reason)),
        keyboard([button("Close position", close_action(network, coin, part), RED)],
                 [button("View position", position_action(network, coin)), open_nado(network)]),
    )


def close_unknown(*, network: str, coin: str, size) -> Screen:
    """Nado did not confirm the close. ``size``: what was asked to close."""
    return Screen(
        _head(say("**Your {coin} position may still be open**", coin=coin) if size is None
              else say("**{size} may still be open**", size=kit.coins(size, coin)), network, _check_first()),
        keyboard([button("Check again", position_action(network, coin), BLUE)],
                 [button("Close position", close_action(network, coin, ALL), RED), open_nado(network)],
                 [button("Home", HOME)]),
    )
