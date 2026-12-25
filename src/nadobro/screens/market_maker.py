"""Market Maker: the start card, its five choices, Advanced, the review and the refusals.

New callbacks. ``<n>`` is a plain number, ``0`` means off.

x:mm                      show the start card
x:mm:market:<page>        show the coins, pages count from 0; a typed coin name counts as a tap
x:mm:coin:<name>          save the market, show the start card
x:mm:mode                 show the modes
x:mm:mode:<id>            save the mode (grid, mid, rgrid, dgrid), show the modes again
x:mm:margin               show Margin; a typed amount counts as a tap
x:mm:margin:<n>           save the margin in dollars, show Margin again
x:mm:leverage             show Leverage; a typed number counts as a tap
x:mm:leverage:<n>         save the leverage, show Leverage again
x:mm:stop                 show Stop loss; a typed percent counts as a tap
x:mm:stop:<n>             save the stop loss in percent of margin, show Stop loss again
x:mm:adv                  show Advanced
x:mm:orders               show Orders; a typed number counts as a tap
x:mm:orders:<n>           save the number of orders (0 = automatic), show it again
x:mm:gap                  show Order gap; a typed percent counts as a tap
x:mm:gap:<n>              save the order gap in percent of price (0 = automatic), show it again
x:mm:profit               show Take profit; a typed percent counts as a tap
x:mm:profit:<n>           save the take profit in percent of margin, show it again
x:mm:time                 show Time limit; typed hours count as a tap
x:mm:time:<minutes>       save the time limit in minutes, show it again
x:mm:use:<what>:<n>       from a refusal: save margin, leverage, stop or mode, then show the review
x:mm:review               read the account again, then show the review or a refusal
x:mm:go:<m|t>:<code>:<ts> start. Only when the network is still m (Mainnet) or t (Testnet),
                          ``code`` equals ``setup_code`` of the settings saved now, and ``ts``
                          (when the figures were read) is recent. Otherwise nothing is sent and
                          the review is shown again with ``changed=True``.

Used as they are today: nav:main (Home), strategy:status (Open bot), portfolio:orders (open orders).
View position is x:tr:pos of trade.py.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal
from typing import Optional, Sequence

from telegram import InlineKeyboardButton

from src.nadobro.screens import kit
from src.nadobro.screens.kit import (
    BLUE, GREEN, HOME, OPEN_BOT, ORDERS, Html, Screen, block, button, keyboard, page, pick, plain, quote, rows, say,
    times, word,
)

GRID, MID, REVERSE, DYNAMIC = "grid", "mid", "rgrid", "dgrid"
MODES = {GRID: "Grid", MID: "Mid", REVERSE: "Reverse Grid", DYNAMIC: "Dynamic Grid"}
COINS_PER_PAGE = 12

CARD, ADVANCED, REVIEW = kit.MARKET_MAKER, "x:mm:adv", "x:mm:review"
MARKET, MODE, MARGIN, LEVERAGE, STOP = "x:mm:market:0", "x:mm:mode", "x:mm:margin", "x:mm:leverage", "x:mm:stop"
COUNT, GAP, PROFIT, TIME = "x:mm:orders", "x:mm:gap", "x:mm:profit", "x:mm:time"


@dataclass(frozen=True, kw_only=True)
class Setup:
    """What the user chose and what the engine makes of it. ``None`` = not known yet."""

    network: str
    coin: str
    mode: str
    margin: Optional[float]
    leverage: Optional[float]
    stop_pct: Optional[float]  # of margin, 0 = off
    safety_pct: Optional[float]  # the bot's own stop while ``stop_pct`` is off, of margin, 0 = none
    orders: Optional[float]  # the engine's plan; each way in Mid and Reverse Grid
    stop_limits_orders: bool  # the stop loss made the orders smaller than margin x leverage
    count: Optional[int]  # how many orders that is, and the size of one
    order_size: Optional[float]
    count_chosen: Optional[int]  # 0 = automatic
    gap_pct: Optional[float]  # 0 = automatic
    profit_pct: Optional[float]  # of margin, 0 = off
    minutes: Optional[float]  # 0 = no time limit
    trigger_orders: bool  # False: Nado takes no trigger orders on this market
    trend_gap_pct: float = 0  # Dynamic Grid while the price runs one way, 0 = the same gap
    trend_waits: bool = False  # Dynamic Grid: this margin is too small for its Reverse Grid orders
    trend_count: int = 0  # Dynamic Grid: its orders each way then, and the size of one
    trend_order_size: float = 0
    smallest_order: Optional[float] = None  # the least Nado takes on this market


@dataclass(frozen=True)
class Fit:
    """A smaller setup that the free balance covers."""

    margin: float
    orders: Optional[float]


# ── small pieces ────────────────────────────────────────────────

def _same(a, b) -> bool:
    return a is not None and b is not None and kit._dec(a) == kit._dec(b)


def _percent_or_off(value) -> str:
    return word("Off") if _same(value, 0) else kit.percent(value)


def _of_margin(s: Setup, pct) -> Optional[Decimal]:
    return None if s.margin is None or pct is None else kit._dec(s.margin) * kit._dec(pct) / 100


def _each_way(s: Setup) -> bool:
    return s.mode in (MID, REVERSE)


def _stops_by(s: Setup) -> Optional[str]:
    """What really ends a losing run: "stop", "safety", "nothing", or None while unknown."""
    if s.margin is None or s.stop_pct is None or s.safety_pct is None:
        return None
    if s.stop_pct > 0:
        return "stop"
    return "safety" if s.safety_pct > 0 else "nothing"


def _loss(s: Setup) -> Optional[Decimal]:
    """The loss at which the run really ends, as a positive amount."""
    by = _stops_by(s)
    return _of_margin(s, s.stop_pct if by == "stop" else s.safety_pct) if by in ("stop", "safety") else None


def _minus(amount) -> str:
    return kit.usd(None if amount is None else -amount)


def _safety_line(s: Setup) -> Optional[Html]:
    """The stop loss line when the stop loss is not what ends the run."""
    by = _stops_by(s)
    if by == "nothing":
        return say("Stop loss  **off**. Nothing stops the bot at a loss")
    if by != "safety":
        return None
    return say("Stop loss  **off**. The safety limit stops the bot at about {limit}", limit=_minus(_loss(s)))


def _profit_line(s: Setup) -> Html:
    if s.profit_pct:
        return say("Take profit  **{profit}** after fees", profit=kit.signed(_of_margin(s, s.profit_pct)))
    return say("Take profit  **{profit}**", profit=kit.loading() if s.profit_pct is None else word("off"))


def _duration(minutes) -> str:
    """Exact: kit.lasted drops the minutes of anything longer than a day."""
    if minutes and minutes > 1440 and minutes % 60:
        return f"{int(minutes) // 60}h {int(minutes) % 60}m"
    return kit.lasted(None if minutes is None else minutes * 60)


def _time_line(s: Setup) -> Html:
    if not s.minutes:
        return say("Time limit  **{limit}**", limit=kit.loading() if s.minutes is None else word("off"))
    return say("Time limit  **{limit}**, then it closes its position", limit=_duration(s.minutes))


def _count_line(s: Setup) -> Html:
    if s.count is None or s.order_size is None or s.count_chosen is None:
        return say("Orders  **{count}**", count=kit.loading())
    values = dict(count=s.count, size=kit.dollars(s.order_size))
    if s.smallest_order and s.order_size < s.smallest_order * (1 - 1e-9):
        values["least"] = kit.dollars(s.smallest_order)
        return (say("Orders  **{count}** of {size} each way, too small. Nado takes {least} or more", **values)
                if _each_way(s) else say("Orders  **{count}** of {size}, too small. Nado takes {least} or more", **values))
    if not s.count_chosen:
        return (say("Orders  **automatic**, {count} of {size} each way", **values) if _each_way(s)
                else say("Orders  **automatic**, {count} of {size}", **values))
    if s.count < s.count_chosen:
        values["chosen"] = s.count_chosen
        return (say("Orders  **{count}** of {size} each way, the most here. You set {chosen}", **values)
                if _each_way(s) else say("Orders  **{count}** of {size}, the most here. You set {chosen}", **values))
    return (say("Orders  **{count}** of {size} each way, set by you", **values) if _each_way(s)
            else say("Orders  **{count}** of {size}, set by you", **values))


def _trend_orders_line(s: Setup) -> Optional[Html]:
    """What Dynamic Grid does with this number while it runs as Reverse Grid."""
    if s.mode != DYNAMIC or not s.trend_count:
        return None
    if s.trend_waits:
        return say("While the price runs one way  **none**. They would be too small")
    return say("While the price runs one way  **{count}** of {size} each way", count=s.trend_count,
               size=kit.dollars(s.trend_order_size))


def _holds_lines(s: Setup, stops_adding_at, holds_at_most) -> list[Html]:
    """Above ``stops_adding_at`` (0 = no such limit) no order is added, but those already on Nado can still fill."""
    if stops_adding_at is None or holds_at_most is None:
        return [say("Holds at most  **{amount}**", amount=kit.loading())]
    if not stops_adding_at or holds_at_most <= stops_adding_at * 1.1:
        return [say("Holds at most  about **{amount}**", amount=kit.dollars(holds_at_most))]
    adding = kit.dollars(stops_adding_at)
    return [say("Stops adding at  about **{amount}**, except while the price runs one way", amount=adding)
            if s.mode == DYNAMIC and s.trend_count and not s.trend_waits
            else say("Stops adding at  about **{amount}**", amount=adding),
            say("If every order fills first  up to **{amount}**", amount=kit.dollars(holds_at_most))]


def _gap_line(s: Setup, smallest) -> Html:
    if s.gap_pct is None or smallest is None:
        return say("Order gap  **{gap}**", gap=kit.loading())
    if not s.gap_pct:
        return say("Order gap  **automatic**, {gap} or wider", gap=kit.percent(smallest))
    if s.gap_pct < smallest:
        return say("Order gap  **{gap}**, the smallest here. You set {chosen}",
                   gap=kit.percent(smallest), chosen=kit.percent(s.gap_pct))
    if s.trend_gap_pct > s.gap_pct and not s.trend_waits:
        return say("Order gap  **{gap}**, set by you. {wider} while the price runs one way",
                   gap=kit.percent(s.gap_pct), wider=kit.percent(s.trend_gap_pct))
    return say("Order gap  **{gap}**, set by you", gap=kit.percent(s.gap_pct))


def _about(s: Setup) -> Html:
    """How the mode trades, when it earns and when it loses."""
    if s.mode == MID:
        return say("Buys just below the price and sells just above it, over and over. Mid earns a small gap while "
                   "the price hardly moves. It loses when the price runs one way, or when the gap does not cover "
                   "the fees.")
    if s.mode == REVERSE:
        return say("Buys when the price breaks up, sells when it breaks down, and adds while the move goes on. "
                   "Reverse Grid earns on a long move one way. It loses when the price turns back.")
    if s.mode == DYNAMIC and not s.trigger_orders:
        return say("On {coin} Dynamic Grid runs only as Grid, because Nado takes no trigger orders there. "
                   "It loses when the price runs one way.", coin=s.coin)
    if s.mode == DYNAMIC and s.trend_waits:
        return say("Runs Grid while the price moves sideways. When the price runs one way, Dynamic Grid closes the "
                   "position and waits, because this margin is too small for Reverse Grid. It loses when the price "
                   "keeps changing.")
    if s.mode == DYNAMIC:
        return say("Runs Grid while the price moves sideways and Reverse Grid while it runs one way. Dynamic Grid "
                   "earns when it switches in time. It loses when the price keeps changing, because each switch "
                   "closes the position and costs fees.")
    return say("Buys below the price and sells above it. Grid suits a price that moves sideways. "
               "It loses when the price runs one way.")


def _needs_line(s: Setup, needs) -> Html:
    if needs is None or s.margin is None:
        return say("Needs  **{needs}**", needs=kit.loading())
    return say("Needs  **{needs}** free: {margin} margin, {aside} kept aside", needs=kit.dollars(needs),
               margin=kit.dollars(s.margin), aside=kit.dollars(kit._dec(needs) - kit._dec(s.margin)))


def _what(s: Setup) -> Html:
    return say("Market Maker · {coin} {mode}", coin=s.coin, mode=MODES[s.mode])


def _add_funds(s: Setup, color: Optional[str] = None) -> InlineKeyboardButton:
    return button("Add funds on Nado", color=color, url=kit.NADO[s.network.lower()])


def _percent_range(low, high) -> Html:
    return say("Tap one, or type a percent from {low} to {high}.", low=kit.percent(low), high=kit.percent(high))


# ── the start card and its choices ──────────────────────────────

def _headline(s: Setup) -> Html:
    by = _stops_by(s)
    if by is None or s.orders is None:
        return say("**The figures for {coin} are loading**", coin=s.coin)
    orders, loss = kit.dollars(s.orders), _minus(_loss(s))
    if _each_way(s):
        if by == "stop":
            return say("**{orders} in orders each way, stop loss {loss}**", orders=orders, loss=loss)
        if by == "safety":
            return say("**{orders} in orders each way, stops at about {loss}**", orders=orders, loss=loss)
        return say("**{orders} in orders each way, no stop loss**", orders=orders)
    if by == "stop":
        return say("**{orders} in orders, stop loss {loss}**", orders=orders, loss=loss)
    if by == "safety":
        return say("**{orders} in orders, stops at about {loss}**", orders=orders, loss=loss)
    return say("**{orders} in orders, no stop loss**", orders=orders)


def _price_footer(coin: str, price, updated_at) -> Optional[Html]:
    if price is None or updated_at is None:
        return kit.updated(updated_at)
    line = say("{coin} {price} · updated {time}", coin=coin, price=kit.level(price), time=kit.clock(updated_at))
    return Html(f"<i>{line}</i>")


def start_card(s: Setup, *, needs, free, price, updated_at, moved: bool = False) -> Screen:
    """``moved``: the numbers were taken over from the old settings and not shown yet."""
    limited = _each_way(s) and s.stop_limits_orders
    return Screen(
        page(
            block(_headline(s),
                  say("Market Maker · {mode} · {network}", mode=MODES[s.mode], network=kit.network_name(s.network))),
            say("All modes now use one set of numbers. We kept your last ones. Please check them.") if moved else None,
            _about(s),
            quote(_needs_line(s, needs),
                  say("Free to use  **{amount}**", amount=kit.usd(free)),
                  say("Your stop loss limits the order size. More leverage does not raise it") if limited else None,
                  _safety_line(s)),
            _price_footer(s.coin, price, updated_at),
        ),
        keyboard(
            [button("Market: {value}", MARKET, value=s.coin), button("Mode: {value}", MODE, value=MODES[s.mode])],
            [button("Margin: {value}", MARGIN, value=kit.dollars(s.margin)),
             button("Leverage: {value}", LEVERAGE, value=times(s.leverage))],
            [button("Stop loss: {value}", STOP, value=_percent_or_off(s.stop_pct)), button("Advanced", ADVANCED)],
            [button("Review", REVIEW, BLUE)],
            [button("Home", HOME)],
        ),
    )


def markets(s: Setup, *, coins: Optional[Sequence[str]], page_number: int = 0) -> Screen:
    """``coins``: None while the list is loading, empty when Nado lists nothing."""
    title = block(say("**Which coin should the bot trade?**"),
                  say("Market · Market Maker · {network}", network=kit.network_name(s.network)))
    if not coins:
        why = say("The list of coins is loading.") if coins is None else say("Nado lists no markets right now.")
        return Screen(page(title, why), keyboard([button("Refresh", MARKET)], [button("Back", CARD)]))
    pages = (len(coins) - 1) // COINS_PER_PAGE + 1
    at = max(0, min(page_number, pages - 1))
    shown = coins[at * COINS_PER_PAGE:(at + 1) * COINS_PER_PAGE]
    return Screen(
        page(
            title,
            quote(say("Chosen now  **{coin}**", coin=s.coin),
                  say("Page {page} of {pages}", page=at + 1, pages=pages) if pages > 1 else None),
            say("Tap a coin, or type its name. If your leverage is above its limit, the limit is used."),
        ),
        keyboard(
            *rows([pick(c, f"x:mm:coin:{c}", chosen=c == s.coin) for c in shown], 3),
            [button("Previous coins", f"x:mm:market:{at - 1}") if at else None,
             button("More coins", f"x:mm:market:{at + 1}") if at + 1 < pages else None],
            [button("Back", CARD)],
        ),
    )


def modes(s: Setup) -> Screen:
    def choice(mode):
        return pick(MODES[mode], f"x:mm:mode:{mode}", chosen=s.mode == mode)

    if s.trigger_orders:
        trend = [say("**Reverse Grid**  running one way. Sets its first orders at once"),
                 say("**Dynamic Grid**  not sure. Switches between the two grids")]
    else:
        trend = [say("**Reverse Grid**  cannot run on {coin}. Nado takes no trigger orders there", coin=s.coin),
                 say("**Dynamic Grid**  runs only as Grid on {coin}", coin=s.coin)]
    return Screen(
        page(
            block(say("**What is {coin} doing?**", coin=s.coin),
                  say("Mode · Market Maker · {network}", network=kit.network_name(s.network))),
            quote(say("**Grid**  moving sideways"), say("**Mid**  hardly moving. Trades the most"), *trend),
            say("Margin, leverage and stop loss stay as you set them."),
        ),
        keyboard([choice(GRID), choice(MID)], [choice(REVERSE) if s.trigger_orders else None, choice(DYNAMIC)],
                 [button("Back", CARD)]),
    )


def _orders_line(s: Setup) -> Html:
    values = dict(margin=kit.dollars(s.margin), leverage=times(s.leverage), orders=kit.dollars(s.orders))
    if _each_way(s) and s.stop_limits_orders:
        return say("{margin} at {leverage}  up to **{orders}** each way, limited by your stop loss", **values)
    if _each_way(s):
        return say("{margin} at {leverage}  up to **{orders}** in orders each way", **values)
    return say("{margin} at {leverage}  up to **{orders}** in orders", **values)


def margin(s: Setup, *, free, smallest, largest, choices: Sequence[float] = (50, 100, 250, 500)) -> Screen:
    """``smallest`` and ``largest`` are what the start rule accepts for this market, mode and leverage."""
    known = smallest is not None and largest is not None
    too_little = known and largest < smallest
    if too_little:
        ask = say("The smallest margin on {coin} is {low}. You have too little free for it.",
                  coin=s.coin, low=kit.dollars(smallest))
    elif known:
        whole = kit._dec(largest).to_integral_value(ROUND_DOWN)
        ask = say("Tap an amount, or type one from {low} to {high}.", low=kit.dollars(smallest),
                  high=kit.dollars(whole if whole >= smallest else kit.cents(largest, ROUND_DOWN)))
    else:
        ask = say("Tap an amount, or type one.")
    shown = [] if too_little else [c for c in choices if not known or smallest <= c <= largest]
    return Screen(
        page(
            block(say("**How much may the bot use?**") if free is None
                  else say("**How much of your {free} may the bot use?**", free=kit.usd(free)),
                  say("Margin · Market Maker · {network}", network=kit.network_name(s.network))),
            quote(_orders_line(s),
                  _safety_line(s) or say("Stop loss at {percent}  **{loss}**", percent=kit.percent(s.stop_pct),
                                         loss=_minus(_loss(s)))),
            ask,
        ),
        keyboard(
            *rows([pick(kit.dollars(c), f"{MARGIN}:{plain(c)}", chosen=_same(c, s.margin)) for c in shown], 2),
            [_add_funds(s, BLUE)] if too_little else [],
            [button("Back", CARD)],
        ),
    )


def leverage(s: Setup, *, highest, choices: Sequence[int] = (1, 2, 3, 5, 10, 20, 50)) -> Screen:
    """``highest``: the most Nado allows on this market."""
    size = None if s.margin is None or s.leverage is None else kit._dec(s.margin) * kit._dec(s.leverage)
    if _each_way(s) and s.stop_limits_orders:
        effect = say("Your stop loss limits the orders to **{orders}** each way. More leverage does not raise that",
                     orders=kit.dollars(s.orders))
    else:
        effect = say("At {leverage}, {margin} trades as **{size}**. Gains, losses and fees grow with it",
                     leverage=times(s.leverage), margin=kit.dollars(s.margin), size=kit.dollars(size))
    room = highest if highest is not None else (s.leverage or 1)
    shown = sorted({c for c in choices if c <= room} | ({highest} if highest is not None else set()))
    return Screen(
        page(
            block(say("**How much leverage on {coin}?**", coin=s.coin),
                  say("Leverage · Market Maker · {network}", network=kit.network_name(s.network))),
            quote(effect,
                  say("Stop loss  **{loss}**, the same at any leverage", loss=_minus(_loss(s)))
                  if _stops_by(s) == "stop" else _safety_line(s)),
            say("Tap one. The limit for {coin} is loading.", coin=s.coin) if highest is None
            else say("Tap one, or type a number from 1 to {high}.", high=plain(highest)),
        ),
        keyboard(*rows([pick(times(c), f"{LEVERAGE}:{plain(c)}", chosen=_same(c, s.leverage)) for c in shown], 4),
                 [button("Back", CARD)]),
    )


def _also_running() -> Html:
    return say("A change here also applies to your running Market Maker at once, as a percent of the margin it "
               "started with.")


def stop_loss(s: Setup, *, lowest=0.1, highest=100, choices: Sequence[float] = (2, 5, 10),
              running: bool = False) -> Screen:
    """``running``: a Market Maker runs now, and it follows this setting."""
    by, amount = _stops_by(s), kit.dollars(s.margin)
    if by == "stop":
        facts = [say("At {percent} of your {margin} margin  **{loss}** after fees", percent=kit.percent(s.stop_pct),
                     margin=amount, loss=_minus(_loss(s)))]
        then = say("At the stop loss it cancels its orders and closes at the market price. "
                   "In a fast market you can lose more.")
    elif by is None:
        facts, then = [say("Stop loss  **{loss}** now", loss=kit.loading())], None
    else:
        facts = [_safety_line(s)]
        then = (say("The safety limit applies while your stop loss is off. At a loss of {percent} of your margin it cancels the "
                    "orders and closes the position. In a fast market you can lose more.",
                    percent=kit.percent(s.safety_pct)) if by == "safety"
                else say("Without a stop loss you can lose more than your {margin} margin.", margin=amount))
    return Screen(
        page(
            block(say("**At what loss should the bot stop?**"),
                  say("Stop loss · Market Maker · {network}", network=kit.network_name(s.network))),
            quote(*facts), then, _also_running() if running else None, _percent_range(lowest, highest),
        ),
        keyboard(
            [pick(kit.percent(c), f"{STOP}:{plain(c)}", chosen=_same(c, s.stop_pct)) for c in choices],
            [button("Turn stop loss off", f"{STOP}:0", chosen=_same(s.stop_pct, 0))],
            [button("Back", CARD)],
        ),
    )


def with_note(screen: Screen, note: Html) -> Screen:
    """``screen`` with one sentence above it."""
    return replace(screen, text=page(note, screen.text))


def outside(value: str) -> Html:
    """What was typed or tapped is not in the range the page names."""
    return say("**{value}** is outside the range, so nothing was changed.", value=value)


def not_listed(s: Setup) -> Html:
    return say("Nado does not list {coin} on {network}. Pick another coin.", coin=s.coin,
               network=kit.network_name(s.network))


def unread() -> Screen:
    """The saved setup or the network could not be read."""
    return Screen(page(say("**Your setup could not be read**"), say("Nothing was changed or started. Try again.")),
                  keyboard([button("Refresh", CARD)], [button("Home", HOME)]))


# ── Advanced ────────────────────────────────────────────────────

def advanced(s: Setup, *, smallest_gap, stops_adding_at, holds_at_most) -> Screen:
    return Screen(
        page(
            block(say("**You can skip this page** · {network}", network=kit.network_name(s.network)),
                  say("Advanced · Market Maker, {mode}", mode=MODES[s.mode])),
            quote(_count_line(s), _gap_line(s, smallest_gap), _profit_line(s), _time_line(s),
                  *_holds_lines(s, stops_adding_at, holds_at_most)),
        ),
        keyboard(
            [button("Orders: {value}", COUNT, value=word("Auto") if _same(s.count_chosen, 0)
                    else kit.loading() if s.count_chosen is None else s.count_chosen),
             button("Order gap: {value}", GAP, value=word("Auto") if _same(s.gap_pct, 0) else kit.percent(s.gap_pct))],
            [button("Take profit: {value}", PROFIT, value=_percent_or_off(s.profit_pct)),
             button("Time limit: {limit}", TIME, limit=word("Off") if _same(s.minutes, 0) else _duration(s.minutes))],
            [button("Back", CARD)],
        ),
    )


def _part_of_advanced(question: Html, where: Html, facts: Html, *rest) -> str:
    return page(block(question, where), quote(facts), *rest)


def order_count(s: Setup, *, most: Optional[int], choices: Sequence[int] = (2, 4, 6, 8, 10, 12, 16, 20)) -> Screen:
    """``most``: the largest number whose orders are still large enough for Nado. 0 = not even one."""
    values = dict(mode=MODES[s.mode], network=kit.network_name(s.network))
    shown = [1] if most == 1 else [c for c in choices if most is None or c <= most]
    if most is None:
        ask = say("Tap one, or type a number.")
    elif not most:
        ask = say("Your margin is too small for one order. Raise the margin or the leverage first.")
    elif most == 1:
        ask = say("Your margin is enough for one order only.")
    else:
        ask = say("Tap one, or type a number from 1 to {high}.", high=most)
    return Screen(
        _part_of_advanced(
            say("**How many orders should the bot place?**"),
            say("Orders · Market Maker, {mode} · {network}", **values),
            block(_count_line(s), _trend_orders_line(s), _orders_line(s)),
            say("The money is split over the orders, so more orders means smaller ones."),
            ask,
        ),
        keyboard(
            [pick(word("Auto"), f"{COUNT}:0", chosen=_same(s.count_chosen, 0))],
            *rows([pick(plain(c), f"{COUNT}:{c}", chosen=_same(c, s.count_chosen)) for c in shown], 4),
            [button("Back", ADVANCED)],
        ),
    )


def order_gap(s: Setup, *, smallest, largest=2, choices: Sequence[float] = (0.1, 0.2, 0.5, 1)) -> Screen:
    values = dict(mode=MODES[s.mode], network=kit.network_name(s.network))
    shown = [c for c in choices if smallest is None or smallest <= c <= largest]
    return Screen(
        _part_of_advanced(
            say("**How far apart should the orders be?**"),
            say("Order gap · Market Maker, {mode} · {network}", **values),
            _gap_line(s, smallest),
            say("A wider gap needs a bigger price move for each trade, so the bot trades less often. "
                "A gap smaller than the fees cannot earn."),
            say("Tap one, or type a percent.") if smallest is None else _percent_range(smallest, largest),
        ),
        keyboard(
            [pick(word("Auto"), f"{GAP}:0", chosen=_same(s.gap_pct, 0))],
            *rows([pick(kit.percent(c), f"{GAP}:{plain(c)}", chosen=_same(c, s.gap_pct)) for c in shown], 4),
            [button("Back", ADVANCED)],
        ),
    )


def take_profit(s: Setup, *, lowest=0.1, highest=100, choices: Sequence[float] = (5, 10, 20, 50),
                running: bool = False) -> Screen:
    """``running``: a Market Maker runs now, and it follows this setting."""
    values = dict(mode=MODES[s.mode], network=kit.network_name(s.network))
    return Screen(
        _part_of_advanced(
            say("**At what profit should the bot stop?**"),
            say("Take profit · Market Maker, {mode} · {network}", **values),
            _profit_line(s),
            say("At the take profit it cancels its orders, closes its position and stays off. "
                "The percent is of your margin."),
            _also_running() if running else None,
            _percent_range(lowest, highest),
        ),
        keyboard(
            [pick(word("Off"), f"{PROFIT}:0", chosen=_same(s.profit_pct, 0))],
            *rows([pick(kit.percent(c), f"{PROFIT}:{plain(c)}", chosen=_same(c, s.profit_pct)) for c in choices], 4),
            [button("Back", ADVANCED)],
        ),
    )


def time_limit(s: Setup, *, most_hours=240, choices: Sequence[int] = (60, 240, 720, 1440)) -> Screen:
    values = dict(mode=MODES[s.mode], network=kit.network_name(s.network))
    return Screen(
        _part_of_advanced(
            say("**How long may the bot run?**"),
            say("Time limit · Market Maker, {mode} · {network}", **values),
            _time_line(s),
            say("At the time limit it cancels its orders, closes its position at the market price and stays off."),
            say("Tap one, or type the hours, up to {hours}.", hours=plain(most_hours)),
        ),
        keyboard(
            [pick(word("Off"), f"{TIME}:0", chosen=_same(s.minutes, 0))],
            *rows([pick(_duration(c), f"{TIME}:{c}", chosen=_same(c, s.minutes)) for c in choices], 4),
            [button("Back", ADVANCED)],
        ),
    )


# ── review and start ────────────────────────────────────────────

def setup_code(s: Setup) -> str:
    """A short code of everything the user chose, to notice a card that is no longer true."""
    chosen = (s.margin, s.leverage, s.stop_pct, s.count_chosen, s.gap_pct, s.profit_pct, s.minutes)
    text = "|".join([s.network.lower(), s.coin, s.mode, *("?" if v is None else plain(v) for v in chosen)])
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def start_action(s: Setup, updated_at) -> str:
    return f"x:mm:go:{kit.net(s.network)}:{setup_code(s)}:{int(updated_at)}"


def _fees_line(low, high, nadobro) -> Html:
    if low is None or high is None or nadobro is None:
        return say("Fees  **{cost}**", cost=kit.loading())
    if not nadobro:
        return say("Fees  **{low} to {high}** of each trade", low=kit.percent(low), high=kit.percent(high))
    return say("Fees  **{low} to {high}** of each trade, Nadobro's {part} included",
               low=kit.percent(low), high=kit.percent(high), part=kit.percent(nadobro))


def _margin_line(s: Setup) -> Html:
    values = dict(margin=kit.dollars(s.margin), leverage=times(s.leverage), orders=kit.dollars(s.orders))
    if _each_way(s) and s.stop_limits_orders:
        return say("Margin  **{margin}** at {leverage}, up to {orders} each way, limited by your stop loss", **values)
    if _each_way(s):
        return say("Margin  **{margin}** at {leverage}, up to {orders} in orders each way", **values)
    return say("Margin  **{margin}** at {leverage}, up to {orders} in orders", **values)


def review(s: Setup, *, fee_low, fee_high, nadobro_fee, smallest_gap, updated_at, changed: bool = False) -> Screen:
    """Fees in percent of a trade; ``nadobro_fee`` is 0 where Nadobro takes none (Testnet).
    ``changed``: this replaces a card whose green button was no longer true."""
    by, loss = _stops_by(s), kit.usd(_loss(s))
    if by == "stop":
        ends = say("At the stop loss it cancels its orders and closes at the market price. "
                   "In a fast market you can lose more than {loss}.", loss=loss)
    elif by == "safety":
        ends = say("At the safety limit it cancels its orders and closes at the market price. "
                   "In a fast market you can lose more than {loss}.", loss=loss)
    elif by == "nothing":
        ends = say("Without a stop loss you can lose more than your {margin} margin.", margin=kit.dollars(s.margin))
    else:
        ends = None
    # A green button only under figures that are all there.
    known = None not in (by, s.leverage, s.orders, s.count, s.order_size, s.count_chosen, s.gap_pct, s.profit_pct, s.minutes,
                         fee_low, fee_high, nadobro_fee, updated_at,
                         smallest_gap if s.gap_pct else 0)
    if not known:
        go = button("Refresh", REVIEW)
    elif kit.is_real(s.network):
        go = button("Start with real money", start_action(s, updated_at), GREEN)
    else:
        go = button("Start on Testnet", start_action(s, updated_at), GREEN)
    return Screen(
        page(
            block(say("**Start a {mode} on {coin}?** · {network}", mode=MODES[s.mode], coin=s.coin,
                      network=kit.network_name(s.network)),
                  Html(kit.money_kind(s.network))),
            say("The numbers changed, so nothing was started. Check them again.") if changed else None,
            None if s.mode == GRID else _about(s),
            quote(_margin_line(s),
                  _safety_line(s) or say("Stop loss  **{loss}** after fees", loss=_minus(_loss(s))),
                  _profit_line(s),
                  _time_line(s) if s.minutes else None,
                  *((_count_line(s), _trend_orders_line(s)) if s.count_chosen else ()),
                  _gap_line(s, smallest_gap) if s.gap_pct else None,
                  _fees_line(fee_low, fee_high, nadobro_fee)),
            ends,
            say("If Nadobro restarts, the bot stops and its position stays open. You get a message."),
            kit.updated(updated_at),
        ),
        keyboard([go], [button("Change", CARD)]),
    )


def starting(s: Setup) -> Screen:
    """Right after the green button, in the same message."""
    return Screen(
        page(block(say("**Starting a {mode} on {coin}** · {network}", mode=MODES[s.mode], coin=s.coin,
                       network=kit.network_name(s.network)),
                   say("🟡 Market Maker starting")),
             say("This message changes when the bot runs, or says why it did not start. You can leave now.")),
        keyboard([button("Home", HOME)]),
    )


# ── refusals: nothing was started, and the button that fixes it ─

def _refusal(headline: Html, s: Setup, *blocks) -> str:
    return page(block(headline, _what(s)), *blocks)


def refuse_balance(s: Setup, *, needs, free, fits: Optional[Fit]) -> Screen:
    """``fits``: None when even the smallest margin does not fit."""
    advice = None
    if fits is not None:
        smaller = replace(s, margin=fits.margin, orders=fits.orders)
        values = dict(margin=kit.dollars(fits.margin), orders=kit.dollars(fits.orders))
        loss = _minus(_loss(smaller))
        if _stops_by(smaller) == "stop":
            advice = (say("It fits with {margin} margin: up to {orders} in orders each way, stop loss {loss}.",
                          loss=loss, **values) if _each_way(s)
                      else say("It fits with {margin} margin: up to {orders} in orders, stop loss {loss}.",
                               loss=loss, **values))
        else:
            advice = (say("It fits with {margin} margin: up to {orders} in orders each way.", **values)
                      if _each_way(s) else say("It fits with {margin} margin: up to {orders} in orders.", **values))
    return Screen(
        _refusal(
            say("**Not enough free for this setup** · {network}", network=kit.network_name(s.network)), s,
            quote(_needs_line(s, needs), say("Free to use  **{amount}**", amount=kit.usd(free))),
            advice or say("The smallest setup on {coin} does not fit either.", coin=s.coin),
        ),
        keyboard(
            [button("Use {margin} margin", f"x:mm:use:margin:{plain(fits.margin)}", BLUE,
                    margin=kit.dollars(fits.margin))] if fits is not None else [],
            [_add_funds(s, None if fits else BLUE)],
            [button("Back", CARD)],
        ),
    )


def refuse_small_margin(s: Setup, *, smallest, smallest_order=None) -> Screen:
    """``smallest``: the lowest margin for this market, mode and leverage."""
    leverage, back = button("Leverage: {value}", LEVERAGE, value=times(s.leverage)), button("Back", CARD)
    # A number of orders that the user chose can be what makes each one too small.
    orders = button("Orders: {value}", COUNT, value=s.count_chosen) if s.count_chosen else None
    return Screen(
        _refusal(
            say("**{margin} is too little for {coin}** · {network}", margin=kit.dollars(s.margin), coin=s.coin,
                network=kit.network_name(s.network)), s,
            quote(say("Smallest margin at {leverage}  **{low}**", leverage=times(s.leverage), low=kit.dollars(smallest)),
                  None if smallest_order is None
                  else say("Smallest order on Nado  **{order}**", order=kit.dollars(smallest_order))),
            say("The margin is split over several orders, and each one must be large enough for Nado."),
        ),
        keyboard(
            [button("Use {margin} margin", f"x:mm:use:margin:{plain(smallest)}", BLUE, margin=kit.dollars(smallest))
             if smallest is not None else button("Margin: {value}", MARGIN, BLUE, value=kit.dollars(s.margin))],
            *([[leverage, orders], [back]] if orders else [[leverage, back]]),
        ),
    )


def refuse_running(*, network: str, bot: str, coin: str, stopping: bool = False) -> Screen:
    """``bot``: the product name of what runs now, such as "Market Maker" or "Volume"."""
    values = dict(bot=bot, coin=coin, network=kit.network_name(network))
    if stopping:
        return Screen(
            page(say("**{bot} on {coin} is still stopping** · {network}", **values),
                 say("It is cancelling its orders and closing its position. A new bot can start when that is done.")),
            keyboard([button("Check again", REVIEW, BLUE)], [button("Open bot", OPEN_BOT), button("Back", CARD)]),
        )
    return Screen(
        page(say("**{bot} is already running on {coin}** · {network}", **values),
             say("Only one bot can run at a time, so nothing was started. Open it to stop it, then start this one.")),
        keyboard([button("Open bot", OPEN_BOT, BLUE)], [button("Back", CARD)]),
    )


def refuse_position(s: Setup, *, is_long: bool, size, value) -> Screen:
    """``size`` in coins, ``value`` in dollars."""
    held = dict(size=kit.coins(size, s.coin), value=kit.worth(value))
    return Screen(
        _refusal(
            say("**You already have a {coin} position** · {network}", coin=s.coin,
                network=kit.network_name(s.network)), s,
            quote(say("Open now  **{size}** long, {value}", **held) if is_long
                  else say("Open now  **{size}** short, {value}", **held)),
            say("Nado keeps one {coin} position per account, so the bot would trade with yours. "
                "Nothing was started. Close it first, or pick another market.", coin=s.coin),
        ),
        keyboard([button("Pick another market", MARKET, BLUE)],
                 [button("View position", kit.position_action(s.network, s.coin)), button("Back", CARD)]),
    )


def refuse_orders(s: Setup, *, count=None) -> Screen:
    return Screen(
        _refusal(
            say("**You have open {coin} orders** · {network}", coin=s.coin, network=kit.network_name(s.network)), s,
            None if count is None else quote(say("Orders on Nado  **{count}**", count=count)),
            say("If one of them fills, it changes what the bot holds. Nothing was started. "
                "Cancel them first, or pick another market."),
        ),
        keyboard([button("Pick another market", MARKET, BLUE)],
                 [button("See my orders", ORDERS), button("Back", CARD)]),
    )


def refuse_leverage(s: Setup, *, safe_leverage, safe_stop_pct=None) -> Screen:
    """Nado would liquidate before the bot closes. ``safe_stop_pct``: the widest stop that still works."""
    return Screen(
        _refusal(
            say("**{leverage} is too much for this stop loss** · {network}", leverage=times(s.leverage),
                network=kit.network_name(s.network)) if s.stop_pct
            else say("**{leverage} needs a stop loss** · {network}", leverage=times(s.leverage),
                     network=kit.network_name(s.network)), s,
            quote(say("Works at  **{leverage}** or less", leverage=times(safe_leverage)),
                  say("Or with a stop loss of  **{percent}** or less", percent=kit.percent(safe_stop_pct))
                  if safe_stop_pct else None),
            say("At {leverage}, Nado could liquidate the position before the bot closes it. Nothing was started.",
                leverage=times(s.leverage)),
        ),
        keyboard(
            [button("Use {leverage}", f"x:mm:use:leverage:{plain(safe_leverage)}", BLUE, leverage=times(safe_leverage))
             if safe_leverage is not None else button("Leverage: {value}", LEVERAGE, BLUE, value=times(s.leverage))],
            [button("Stop loss: {value}", STOP, value=_percent_or_off(s.stop_pct)), button("Back", CARD)],
        ),
    )


def refuse_tight_stop(s: Setup, *, first_fees, works_from_pct) -> Screen:
    """The fees of the first order alone would reach the stop loss."""
    return Screen(
        _refusal(
            say("**Fees alone would reach this stop loss** · {network}", network=kit.network_name(s.network)), s,
            quote(say("Your stop loss  **{loss}**", loss=_minus(_of_margin(s, s.stop_pct))),
                  say("Fees of the first order, in and out  about **{cost}**", cost=kit.usd(first_fees))),
            say("The bot would stop before the price moved. Nothing was started."),
        ),
        keyboard(
            [button("Use a {percent} stop loss", f"x:mm:use:stop:{plain(works_from_pct)}", BLUE,
                    percent=kit.percent(works_from_pct))
             if works_from_pct is not None
             else button("Stop loss: {value}", STOP, BLUE, value=_percent_or_off(s.stop_pct))],
            [button("Back", CARD)],
        ),
    )


def refuse_reverse_grid(s: Setup) -> Screen:
    """Reverse Grid on a market where Nado takes no trigger orders."""
    return Screen(
        _refusal(
            say("**Reverse Grid cannot run on {coin}** · {network}", coin=s.coin,
                network=kit.network_name(s.network)), s,
            say("It is built from trigger orders, and Nado takes none on this market. Nothing was started."),
        ),
        keyboard([button("Pick another market", MARKET, BLUE)],
                 [button("Use Grid", f"x:mm:use:mode:{GRID}"), button("Back", CARD)]),
    )


def refuse_unread(s: Setup) -> Screen:
    """A figure the start rule needs could not be read. Unknown is not "nothing there"."""
    return Screen(
        _refusal(
            say("**Your account could not be read** · {network}", network=kit.network_name(s.network)), s,
            say("Without your balance, positions and orders the bot cannot start safely. Nothing was started."),
        ),
        keyboard([button("Check again", REVIEW, BLUE)], [button("Back", CARD)]),
    )
