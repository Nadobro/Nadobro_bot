"""The bots beside Market Maker: Volume, Delta Neutral and Copy trading.

New callbacks (n = "m" or "t", the network the card was drawn for). A button that moves
money or stops something carries what its card showed. Before a start, build the string
again from the current values with the function named here. If it differs, start nothing
and draw the review again. The last value of x:vol:go and x:dn:go is the quoted cost or
result, which moves with the market: compare that one with a margin, the rest exactly.

  x:vol:<sl|tp>                ask for Volume's stop loss or take profit: its page + a typed dollar amount
  x:vol:<sl|tp>:<usd>          save it (percent = usd / per order * 100), then volume. tp:0 = none
  x:vol:go:<n>:<values>        volume_start_action  record the fee consent, start Volume
  x:vol:stop:<n>:<run>         volume_stop (a review, stops nothing)
  x:vol:stopok:<n>:<run>       stop that run: cancel its orders, sell what it bought
  x:dn:time                    ask for the time limit: dn_time_limit + typed hours
  x:dn:<sl|tp>[:<usd>]         the same for Delta Neutral, a percent of one side. 0 = none
  x:dn:review:<n>              read fresh figures, then dn_review
  x:dn:go:<n>:<values>         dn_start_action      start Delta Neutral
  x:dn:stop:<n>:<run>          dn_stop (a review, stops nothing)
  x:dn:stopok:<n>:<run>        stop that run: close both sides
  x:copy:setup                 draw copy_setup again and drop a waiting typed value
  x:copy:who                   copy_who, also beside running copies
  x:copy:<total|trade|lev|sl|tp>  ask for one value: its page + a typed number
  x:copy:<field>:<value>       save it in the open setup, then copy_setup. sl:0 and tp:0 = none
  x:copy:go:<n>:<values>       copy_start_action    start copying with these limits
  x:copy:run:<id>              copy_running or copy_paused for that copy
  x:copy:set:<id>              copy_settings
  x:copy:exit:<n>:<id>:<sl|tp>[:<usd>]  the stop loss or take profit of that running copy. 0 = none
  x:copy:pause:<n>:<id>        pause that copy
  x:copy:resume:<n>:<id>       resume that copy: it opens and closes trades again
  x:copy:stop:<n>:<id>         copy_stop (a review, stops nothing)
  x:copy:stopok:<n>:<id>       stop that copy and close its positions, however many there are by now
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional, Sequence

from src.nadobro.screens import kit
from src.nadobro.screens.kit import (
    BLUE, GREEN, HOME, OPEN_BOT, OTHER_BOTS, PORTFOLIO, RED, Html, Screen, button, keyboard, net, network_name, pick,
    plain, rows, say, times, worth,
)

# Callbacks that exist today.
VOLUME = "strategy:preview:vol"
VOLUME_MARKET = "strategy:custom:vol:0"
VOLUME_SPEED = "strategy:set_text:vol:vol_execution_algo:"  # taker = Fast, twap = Slow
VOLUME_PER_ORDER = "strategy:input:vol:session_margin_usd"
VOLUME_TARGET = "strategy:input:vol:target_volume_usd"
DN = "strategy:preview:dn"
DN_MARKET = "strategy:custom:dn:0"
DN_PER_SIDE = "strategy:input:dn:fixed_margin_usd"
DN_REPEAT = "strategy:input:dn:dn_cycles"
COPY = "copy:hub"
TOP_TRADERS = "copy:lb:0"
TRADES = kit.HISTORY

ORDER_SIZES = (120, 200, 300, 500)
TARGETS = (5000, 10000, 25000, 50000)
VOLUME_STOPS = (5, 10, 20, 50)
SIDE_SIZES = (200, 500, 1000, 2000)
HOLD_HOURS = (1, 4, 8, 24)
ROUNDS = (1, 2, 3, 5)
COPY_TOTALS = (250, 500, 1000, 2500)
COPY_TRADES = (100, 250, 500, 1000)
COPY_STOPS = (50, 100, 250)
COPY_PROFITS = (100, 250, 500, 1000)
DN_EXIT_PERCENTS = (2, 5, 10, 20)  # of one side
COPY_LEVERAGES = (3, 5, 10, 20)


@dataclass(frozen=True)
class VolumeSetup:
    market: str                # as shown: "BTC"
    product: str               # as traded: "KBTC"
    per_order: object
    target: object
    stop_loss: object          # dollars, positive
    fast: bool
    cost_waiting: object       # dollars for the whole target
    cost_at_once: object
    take_profit: object = 0    # dollars, positive. 0 = none, None = unknown
    smallest: object = None    # the smallest order that Nado takes and that can be sold again


@dataclass(frozen=True)
class DnSetup:
    market: str
    per_side: object
    hold_seconds: Optional[int]
    funding: object            # one round, signed: negative when the short pays
    costs: object              # one round, positive
    rounds: int = 1
    stop_loss: object = 0      # dollars, positive. 0 = none, None = unknown
    take_profit: object = 0
    smallest: object = None    # the smallest side that Nado takes and that can be closed again
    minimum: object = None     # Nado's own minimum: below it nothing starts


@dataclass(frozen=True)
class CopySetup:
    trader: str                # full wallet address
    total: object
    per_trade: object
    leverage: object
    stop_loss: object          # dollars, positive. 0 = no stop loss, None = unknown
    take_profit: object = 0    # the same


@dataclass(frozen=True)
class CopyLine:
    """One copy in the list of all of them."""
    trader: str
    copy_id: int
    result: object
    open_positions: Optional[int]
    state: str = "running"     # running, paused or stopping


@dataclass(frozen=True)
class DnMarket:
    market: str
    funding: object            # percent a day, signed. None = unknown


@dataclass(frozen=True)
class TopTrader:
    address: str
    roi_percent: object
    active_days: Optional[int]


# ── shared pieces ───────────────────────────────────────────────

def _cents(value) -> str:
    return plain(None if value is None else kit.cents(value))


def _loss(value) -> str:
    return kit.usd(None if value is None else -abs(Decimal(str(value))))


def _stop_button(limit, action: str):
    if limit is not None and not limit:
        return button("Stop loss: Off", action)
    return button("Stop loss: {value}", action, value=kit.dollars(limit))


def _profit_button(limit, action: str):
    if limit is not None and not limit:
        return button("Take profit: Off", action)
    return button("Take profit: {value}", action, value=kit.dollars(limit))


def _profit_fact(limit) -> Optional[Html]:
    """Nothing when there is none: a take profit is an extra, and its button says Off."""
    if limit is not None and not limit:
        return None
    return say("Take profit  **{profit}**", profit=kit.signed(limit))


def _raised(size, smallest) -> bool:
    return None not in (size, smallest) and Decimal(str(size)) < Decimal(str(smallest))


def _count(value) -> str:
    return kit.loading() if value is None else f"{int(value):,}"


def _hours(seconds) -> str:
    """"24h", not "1d": a time limit is chosen in hours."""
    if seconds and int(seconds) % 3600 == 0:
        return f"{int(seconds) // 3600}h"
    return kit.lasted(seconds)


def _sum(*values):
    return None if any(v is None for v in values) else sum((Decimal(str(v)) for v in values), Decimal(0))


def not_read(retry: str) -> Screen:
    """Nadobro could not read its own records or the network of the user."""
    return Screen(kit.page(
        say("**Your data could not be read**"),
        say("Nothing was changed. Try again in a moment."),
    ), keyboard([button("Try again", retry, BLUE)], [button("Home", HOME)]))


def _short_of(free, need) -> Optional[Html]:
    if None in (free, need) or Decimal(str(free)) >= Decimal(str(need)):
        return None
    return say("This needs {need} and you have {free} free. Add USDT0 or choose a smaller size.",
               need=kit.dollars(need), free=kit.usd(free))


def _changed(changed: bool) -> Optional[Html]:
    return say("The numbers changed, so nothing was started. Check them again.") if changed else None


def _start(network: str, action: str):
    if kit.is_real(network):
        return button("Start with real money", action, GREEN)
    return button("Start on Testnet", action, GREEN)


def _stop_status(result, limit) -> Html:
    """How far a run is from its stop loss, drawn and in words."""
    if limit is None:
        return say("Stop loss: {value}", value=kit.loading())
    if not limit:
        return say("**No stop loss.** Losses do not stop it.")
    if result is None:
        return say("Stop loss {limit}.", limit=_loss(limit))
    left = kit.left_to_stop(result, limit)
    if left <= 0:
        words = say("Stop loss {limit} is reached.", limit=_loss(limit))
    else:
        words = say("Stop loss {limit}, about **{left}** away.", limit=_loss(limit), left=kit.usd(left))
    return kit.block(kit.stop_line(result, limit), words)


def _stop_fact(limit) -> Html:
    if limit is not None and not limit:
        return say("Stop loss  **not set**")
    return say("Stop loss  **{limit}**", limit=_loss(limit))


def _running_for(dot: str, seconds, network: str) -> Html:
    return say("{dot} Running for {duration} · {net}", dot=dot, duration=kit.lasted(seconds),
               net=network_name(network))


def _holding(size, value, market: str) -> Html:
    if size is None:
        return say("Holds  **{size}**", size=kit.loading())
    if not size:
        return say("Holds  **nothing**")
    return say("Holds  **{size}**, {value}", size=kit.coins(size, market), value=worth(value))


def _choices(options: Sequence, chosen, low, high, show: Callable[[object], str], action: str,
             off: str | None = None, off_label: str = "Without stop loss") -> list[list]:
    """Two amounts to a row, only the ones that can be used now."""
    cells = [pick(show(o), f"{action}{plain(o)}", chosen=chosen is not None and Decimal(str(chosen)) == o)
             for o in options if (low is None or o >= low) and (high is None or o <= high)]
    if off:
        cells.append(button(off_label, off, chosen=chosen is not None and not chosen))
    return rows(cells, 2)


def _type_amount(low, high, show: Callable[[object], str] = kit.dollars) -> Html:
    if low is not None and high is not None and high < low:
        return say("The smallest amount here is {low}, and you can use {high} now.", low=show(low), high=show(high))
    return say("Tap an amount or type one, from {low} to {high}.", low=show(low), high=show(high))


def _at_once(live: bool) -> Optional[Html]:
    return say("The bot is running, so a change counts at once.") if live else None


def _profit_page(head: Html, name: Html, facts: list, back: str, *, limit, options: Sequence, low, high,
                 action: str, live: bool = False) -> Screen:
    """The take profit of Volume, Delta Neutral or a copy."""
    now = _profit_fact(limit) or say("Take profit  **not set**")
    return Screen(kit.page(kit.block(head, name), kit.quote(now, *facts), _at_once(live), _type_amount(low, high)), keyboard(
        *_choices(options, limit, low, high, kit.dollars, f"{action}:", off=f"{action}:0",
                  off_label="Without take profit"),
        [button("Back", back)],
    ))


# ── the list ────────────────────────────────────────────────────

def other_bots(*, network: str) -> Screen:
    return Screen(kit.page(
        say("**What do you want it to do?** · {net}", net=network_name(network)),
        kit.quote(
            say("**Volume**  trades back and forth to build volume. You pay for it in fees"),
            say("**Delta Neutral**  buys a coin and shorts the same amount, to earn funding"),
            say("**Copy trading**  repeats another trader's moves"),
        ),
        say("One bot at a time. Copy trading can run beside it."),
    ), keyboard(
        [button("Volume", VOLUME), button("Delta Neutral", DN)],
        [button("Copy trading", COPY)],
        [button("Home", HOME)],
    ))


# ── Volume ──────────────────────────────────────────────────────

def volume_start_action(setup: VolumeSetup, network: str) -> str:
    speed = "f" if setup.fast else "s"
    values = (setup.product[:10], speed, _cents(setup.per_order), _cents(setup.target), _cents(setup.stop_loss),
              _cents(setup.take_profit), _cents(setup.cost_at_once))
    return f"x:vol:go:{net(network)}:" + ":".join(values)


def _volume_cost(s: VolumeSetup) -> str:
    """Slow can still trade at once when an order waits too long, so it is a range."""
    costs = (s.cost_at_once,) if s.fast else (s.cost_waiting, s.cost_at_once)
    if None in costs:
        return kit.loading()
    low, high = kit.usd(costs[0]), kit.usd(costs[-1])
    return low if low == high else say("{low} to {high}", low=low, high=high)


def _volume_cost_known(s: VolumeSetup) -> bool:
    return s.cost_at_once is not None and (s.fast or s.cost_waiting is not None)


def _stop_comes_first(s: VolumeSetup) -> Optional[Html]:
    """The costs alone can use up the stop loss before the target is reached."""
    if not s.stop_loss or not s.cost_at_once or not s.target:
        return None
    stop, cost = Decimal(str(s.stop_loss)), Decimal(str(s.cost_at_once))
    if cost < stop:
        return None
    reach = Decimal(str(s.target)) * stop / cost
    return say("The costs can reach your stop loss first, after about **{volume}** of volume.",
               volume=kit.usd(reach, 0))


def _volume_raised(s: VolumeSetup) -> Optional[Html]:
    if not _raised(s.per_order, s.smallest):
        return None
    return say("The smallest order here is {low}, so every order will be {low_again}, not {amount}.",
               low=kit.dollars(s.smallest), low_again=kit.dollars(s.smallest), amount=kit.dollars(s.per_order))


def _volume_size(s: VolumeSetup):
    """What each order is when it runs."""
    return s.smallest if _raised(s.per_order, s.smallest) else s.per_order


def _volume_price(s: VolumeSetup) -> Html:
    return say("**{target}** of volume costs  about **{cost}**", target=kit.dollars(s.target), cost=_volume_cost(s))


def volume(setup: VolumeSetup, *, free, network: str) -> Screen:
    s = setup
    ready = _volume_cost_known(s)
    return Screen(kit.page(
        kit.block(
            say("**{target} of volume for {cost}**", target=kit.dollars(s.target), cost=_volume_cost(s)),
            say("Volume · {market} spot · {net}", market=s.market, net=network_name(network)),
        ),
        say("Slow waits for a better price and costs less. Fast trades at once."),
        kit.quote(
            _stop_fact(s.stop_loss),
            _profit_fact(s.take_profit),
            say("Free to use  **{amount}**", amount=kit.usd(free)),
        ),
        _volume_raised(s),
        _short_of(free, _volume_size(s)),
        _stop_comes_first(s),
    ), keyboard(
        [button("Market: {value}", VOLUME_MARKET, value=s.market),
         button("Speed: Fast", VOLUME_SPEED + "twap") if s.fast else button("Speed: Slow", VOLUME_SPEED + "taker")],
        [button("Per order: {amount}", VOLUME_PER_ORDER, amount=kit.dollars(s.per_order)),
         button("Target: {amount}", VOLUME_TARGET, amount=kit.dollars(s.target))],
        [_stop_button(s.stop_loss, "x:vol:sl"), _profit_button(s.take_profit, "x:vol:tp")],
        # Without a price for it there is nothing to agree to yet.
        [button("Review", f"strategy:start:vol:{s.product}:{network.lower()}", BLUE) if ready
         else button("Refresh", VOLUME, BLUE)],
        [button("Home", HOME)],
    ))


def volume_consent(setup: VolumeSetup, *, nadobro_part, network: str, updated_at: float | None,
                   changed: bool = False) -> Screen:
    """The review of Volume. ``nadobro_part`` is 0 where Nadobro charges nothing (Testnet).
    ``changed``: the tapped start button showed other numbers."""
    s = setup
    ready = _volume_cost_known(s) and None not in (s.per_order, s.target, s.stop_loss, s.take_profit, nadobro_part)
    if s.fast:
        costs = [say("Every order trades at once  about **{cost}**", cost=kit.usd(s.cost_at_once))]
    else:
        costs = [say("If orders wait to fill  about **{cost}**", cost=kit.usd(s.cost_waiting)),
                 say("If they trade at once  about **{cost}**", cost=kit.usd(s.cost_at_once))]
    return Screen(kit.page(
        kit.block(
            say("**Pay about {cost} for this?**", cost=_volume_cost(s)),
            say("{money} · {net}", money=kit.money_kind(network), net=network_name(network)),
        ),
        _changed(changed),
        kit.quote(
            say("Volume  **{target}** on {market} spot", target=kit.dollars(s.target), market=s.market),
            *costs,
            None if nadobro_part == 0 else
            say("Nadobro's part  **{amount}**, already included", amount=kit.usd(nadobro_part)),
            _stop_fact(s.stop_loss),
            _profit_fact(s.take_profit),
        ),
        _volume_raised(s),
        say("These costs include fees and the price gap. The gap moves, so the real cost can be higher."),
        _stop_comes_first(s),
        kit.updated(updated_at),
    ), keyboard(
        [_agree(network, volume_start_action(s, network)) if ready
         else button("Refresh", f"strategy:start:vol:{s.product}:{network.lower()}", BLUE)],
        [button("Change", VOLUME)],
    ))


def _agree(network: str, action: str):
    if kit.is_real(network):
        return button("Agree and start", action, GREEN)
    return button("Start on Testnet", action, GREEN)


def volume_per_order(setup: VolumeSetup, *, low, high, network: str) -> Screen:
    s = setup
    size = _volume_size(s)
    rounds = math.ceil(Decimal(str(s.target)) / (2 * Decimal(str(size)))) if s.target and size else None
    return Screen(kit.page(
        kit.block(
            say("**How big should each order be?**"),
            say("Per order · Volume · {net}", net=network_name(network)),
        ),
        kit.quote(
            say("Each order  **{amount}**", amount=kit.dollars(s.per_order)),
            say("Rounds of buying and selling  about **{rounds}**", rounds=_count(rounds)),
            _volume_price(s),
            _stop_fact(s.stop_loss),
            _profit_fact(s.take_profit),
        ),
        _volume_raised(s),
        say("The stop loss and the take profit are a percent of this amount, so they change with it."),
        _type_amount(low, high),
    ), keyboard(
        *_choices(ORDER_SIZES, s.per_order, low, high, kit.dollars, "strategy:set:vol:session_margin_usd:"),
        [button("Back", VOLUME)],
    ))


def volume_target(setup: VolumeSetup, *, low, high, network: str) -> Screen:
    return Screen(kit.page(
        kit.block(
            say("**How much volume do you want?**"),
            say("Target · Volume · {net}", net=network_name(network)),
        ),
        kit.quote(_volume_price(setup), _stop_fact(setup.stop_loss)),
        _stop_comes_first(setup),
        _type_amount(low, high),
    ), keyboard(
        *_choices(TARGETS, setup.target, low, high, kit.dollars, "strategy:set:vol:target_volume_usd:"),
        [button("Back", VOLUME)],
    ))


def volume_stop_loss(setup: VolumeSetup, *, low, high, network: str, live: bool = False) -> Screen:
    """``live``: Volume runs now, and the dollars are of the margin it runs with."""
    return Screen(kit.page(
        kit.block(
            say("**How much may Volume lose before it stops?**"),
            say("Stop loss · Volume · {net}", net=network_name(network)),
        ),
        kit.quote(
            say("Stops at  **{limit}**, fees counted", limit=_loss(setup.stop_loss)),
            None if live else _volume_price(setup),
        ),
        _at_once(live) or _stop_comes_first(setup),
        _type_amount(low, high),
    ), keyboard(
        *_choices(VOLUME_STOPS, setup.stop_loss, low, high, kit.dollars, "x:vol:sl:"),
        [button("Back", OPEN_BOT if live else VOLUME)],
    ))


def volume_take_profit(setup: VolumeSetup, *, low, high, network: str, live: bool = False) -> Screen:
    return _profit_page(
        say("**At what profit should Volume stop?**"),
        say("Take profit · Volume · {net}", net=network_name(network)),
        [] if live else [_volume_price(setup)], OPEN_BOT if live else VOLUME, limit=setup.take_profit,
        options=VOLUME_STOPS, low=low, high=high, action="x:vol:tp", live=live)


def volume_market(setup: VolumeSetup, markets: Sequence[tuple[str, str]], *, network: str) -> Screen:
    """``markets``: (as shown, as traded)."""
    return Screen(kit.page(
        kit.block(
            say("**Which coin should Volume trade?**"),
            say("Market · Volume · {net}", net=network_name(network)),
        ),
        None if markets else say("Nado lists no markets right now."),
    ), keyboard(
        *rows([pick(shown, f"strategy:pair:vol:{product}", chosen=product == setup.product)
               for shown, product in markets], 3),
        [button("Back", VOLUME)],
    ))


def volume_running(*, market: str, traded, target, result, stop_loss, take_profit, held, held_value, open_orders,
                   seconds, run_id: int, network: str, updated_at: float | None) -> Screen:
    if result is not None and Decimal(str(result)) < 0:
        head = say("**{traded} traded for {cost}** · {market} spot", traded=kit.usd(traded, 0),
                   cost=kit.usd(abs(Decimal(str(result)))), market=market)
    else:
        head = say("**{traded} traded, {result} after fees** · {market} spot", traded=kit.usd(traded, 0),
                   result=kit.signed(result), market=market)
    return Screen(kit.page(
        kit.block(head, _running_for(kit.RUNNING, seconds, network)),
        _stop_status(result, stop_loss),
        kit.quote(
            say("Target  **{target}**", target=kit.dollars(target)),
            _profit_fact(take_profit),
            _holding(held, held_value, market),
            say("Orders waiting  **{count}**", count=_count(open_orders)),
        ),
        kit.updated(updated_at),
    ), _run_buttons("vol", run_id, network, stop_loss, take_profit))


def volume_waiting(*, market: str, traded, target, result, stop_loss, take_profit, held, held_value,
                   seconds, run_id: int, network: str, updated_at: float | None) -> Screen:
    """No live prices on Nado for this market."""
    return Screen(kit.page(
        kit.block(
            say("**No live {market} price, so no orders now**", market=market),
            say("Volume · {market} spot", market=market),
            say("{dot} Waiting for {duration} · {net}", dot=kit.WAITING, duration=kit.lasted(seconds),
                net=network_name(network)),
        ),
        kit.quote(
            say("Traded  **{traded}** of {target}", traded=kit.usd(traded, 0), target=kit.dollars(target)),
            say("**{pnl}** after fees, no stop loss", pnl=kit.signed(result))
            if stop_loss is not None and not stop_loss else
            say("Result  **{result}** after fees, stop loss {limit}", result=kit.signed(result),
                limit=_loss(stop_loss)),
            _profit_fact(take_profit),
            _holding(held, held_value, market),
        ),
        say("Nado shows no buy and sell prices for {market} spot. Volume goes on by itself when they are back.",
            market=market),
        # Unknown counts as holding: a stop loss that cannot act must not be a surprise.
        None if held is not None and not held else
        say("Until then it cannot sell what it holds, not even at the stop loss.") if stop_loss is None or stop_loss else
        say("Until then it cannot sell what it holds."),
        kit.updated(updated_at),
    ), _run_buttons("vol", run_id, network, stop_loss, take_profit))


def _run_buttons(area: str, run_id: int, network: str, stop_loss, take_profit):
    return keyboard(
        [_stop_button(stop_loss, f"x:{area}:sl"), _profit_button(take_profit, f"x:{area}:tp")],
        [button("Trades", TRADES)],
        [button("Stop bot", f"x:{area}:stop:{net(network)}:{run_id}", RED)],
        [button("Refresh", OPEN_BOT), button("Home", HOME)],
    )


def volume_stop(*, market: str, held, held_value, traded, target, result, run_id: int, network: str,
                updated_at: float | None) -> Screen:
    sells = (say("Sells  **{size}**", size=kit.loading()) if held is None else
             say("Sells  **nothing**") if not held else
             say("Sells  **{size}**, about {value}", size=kit.coins(held, market), value=worth(held_value)))
    return Screen(kit.page(
        say("**Stop Volume?** · {net}", net=network_name(network)),
        kit.quote(
            say("Cancels  its {market} orders", market=market),
            sells,
            say("Traded  **{traded}** of {target}", traded=kit.usd(traded, 0), target=kit.dollars(target)),
            say("Ends at  about **{result}** after fees", result=kit.signed(result)),
        ),
        None if held is not None and not held else say("It sells at the market price, so the last cents can move."),
        kit.updated(updated_at),
    ), keyboard(
        [button("Stop Volume", f"x:vol:stopok:{net(network)}:{run_id}", RED)],
        [button("Let it run", OPEN_BOT)],
    ))


# ── Delta Neutral ───────────────────────────────────────────────

def dn_start_action(setup: DnSetup, network: str) -> str:
    def percent(limit) -> str:
        """Shorter than dollars, which the size beside it gives."""
        return plain(None if limit is None else kit.cents(
            Decimal(str(limit)) * 100 / Decimal(str(setup.per_side)) if limit else 0))

    values = (setup.market[:8], _cents(setup.per_side), plain(setup.hold_seconds), plain(setup.rounds),
              percent(setup.stop_loss), percent(setup.take_profit), _cents(_dn_result(setup)))
    return f"x:dn:go:{net(network)}:" + ":".join(values)


def _dn_result(s: DnSetup):
    """One round: the funding it earns less what it costs to open and close."""
    return None if s.funding is None or s.costs is None else _sum(s.funding, -abs(Decimal(str(s.costs))))


def _dn_warnings(s: DnSetup) -> list[Optional[Html]]:
    result = _dn_result(s)
    against = s.funding is not None and Decimal(str(s.funding)) < 0
    return [
        say("At today's rate this is expected to lose money.") if result is not None and result < 0 else None,
        say("Funding is against you now. The bot can close soon after it opens, and the fees are still paid.")
        if against else None,
    ]


def _dn_figures(s: DnSetup) -> list[Optional[Html]]:
    return [
        say("Funding in {time}  about **{funding}** at today's rate", time=_hours(s.hold_seconds),
            funding=kit.signed(s.funding)),
        say("Fees and price gap  about **{costs}**", costs=_loss(s.costs)),
    ]


def _dn_rounds(s: DnSetup) -> Optional[Html]:
    if s.rounds <= 1:
        return None
    result = _dn_result(s)
    return say("Rounds  **{rounds}**, about **{result}** in all", rounds=_count(s.rounds),
               result=kit.signed(None if result is None else result * s.rounds))


def _too_small(s: DnSetup) -> bool:
    return _raised(s.per_side, s.minimum)


def _dn_raised(s: DnSetup) -> Optional[Html]:
    if _too_small(s):
        return say("Nado takes {low} or more per side here, so {amount} cannot start. Choose a larger size.",
                   low=kit.dollars(s.minimum), amount=kit.dollars(s.per_side))
    if not _raised(s.per_side, s.smallest):
        return None
    return say("The smallest size here is {low}, so each side will be {low_again}, not {amount}.",
               low=kit.dollars(s.smallest), low_again=kit.dollars(s.smallest), amount=kit.dollars(s.per_side))


def _dn_size(s: DnSetup):
    """What each side is when it runs."""
    return s.smallest if _raised(s.per_side, s.smallest) and not _too_small(s) else s.per_side


def dn(setup: DnSetup, *, network: str) -> Screen:
    s = setup
    time = _hours(s.hold_seconds)
    return Screen(kit.page(
        kit.block(
            say("**About {result} after {time}, if funding stays the same**",
                result=kit.signed(_dn_result(s)), time=time),
            say("Delta Neutral · {market} · {net}", market=s.market, net=network_name(network)),
        ),
        say("Buys {market} and shorts the same amount, so a price move mostly cancels out. "
            "What is left is funding, a payment between traders.", market=s.market),
        kit.quote(*_dn_figures(s), _dn_rounds(s), None if s.stop_loss == 0 else _stop_fact(s.stop_loss),
                  _profit_fact(s.take_profit)),
        _dn_raised(s),
        kit.block(*_dn_warnings(s)),
        say("No stop loss. It closes both sides after {time}, or earlier if funding turns against you. "
            "If Nadobro restarts, both sides stay open.", time=time) if s.stop_loss == 0 else
        say("It closes both sides after {time}, or earlier if funding turns against you. "
            "If Nadobro restarts, both sides stay open.", time=time),
    ), keyboard(
        [button("Market: {value}", DN_MARKET, value=s.market),
         button("Per side: {amount}", DN_PER_SIDE, amount=kit.dollars(s.per_side))],
        [button("Time limit: {time}", "x:dn:time", time=time), _repeat_button(s.rounds)],
        [_stop_button(s.stop_loss, "x:dn:sl"), _profit_button(s.take_profit, "x:dn:tp")],
        [button("Choose a larger size", DN_PER_SIDE, BLUE) if _too_small(s)
         else button("Review", f"x:dn:review:{net(network)}", BLUE)],
        [button("Home", HOME)],
    ))


def _repeat_button(rounds: int):
    if rounds > 1:
        return button("Rounds: {rounds}", DN_REPEAT, rounds=rounds)
    return button("Repeat: Off", DN_REPEAT)


def dn_review(setup: DnSetup, *, free, network: str, updated_at: float | None, changed: bool = False) -> Screen:
    s = setup
    size = _dn_size(s)
    ready = (None not in (s.per_side, s.hold_seconds, s.funding, s.costs, s.stop_loss, s.take_profit)
             and not _too_small(s))
    return Screen(kit.page(
        kit.block(
            say("**Start Delta Neutral on {market}?** · {net}", market=s.market, net=network_name(network)),
            kit.money_kind(network),
        ),
        _changed(changed),
        kit.quote(
            say("Buys  **{amount}** of {market}", amount=kit.dollars(size), market=s.market),
            say("Shorts  **{amount}** of {market}, at 1x", amount=kit.dollars(size), market=s.market),
            _stop_fact(s.stop_loss),
            _profit_fact(s.take_profit),
            *_dn_figures(s),
            say("Expected  about **{result}** after {time}", result=kit.signed(_dn_result(s)),
                time=_hours(s.hold_seconds)),
            _dn_rounds(s),
            say("Free to use  **{amount}**", amount=kit.usd(free)),
        ),
        _dn_raised(s),
        _short_of(free, None if size is None else 2 * Decimal(str(size))),
        kit.block(*_dn_warnings(s)),
        say("After {time}, or earlier if funding turns against you or the two sides stop matching, "
            "it closes both sides at the market price.", time=_hours(s.hold_seconds)),
        say("If Nadobro restarts, the bot stops and both sides stay open. You get a message."),
        kit.updated(updated_at),
    ), keyboard(
        [_start(network, dn_start_action(s, network)) if ready
         else button("Refresh", f"x:dn:review:{net(network)}", BLUE)],
        [button("Change", DN)],
    ))


def dn_per_side(setup: DnSetup, *, free, low, high, network: str) -> Screen:
    s = setup
    size = _dn_size(s)
    both = None if size is None else 2 * Decimal(str(size))
    return Screen(kit.page(
        kit.block(
            say("**How much for each side?**"),
            say("Per side · Delta Neutral · {net}", net=network_name(network)),
        ),
        kit.quote(
            say("Needs  about **{both}** free: {side} to buy {market}, {side_again} behind the short",
                both=kit.dollars(both), side=kit.dollars(size), market=s.market,
                side_again=kit.dollars(size)),
            say("Free to use  **{amount}**", amount=kit.usd(free)),
            None if s.stop_loss == 0 else _stop_fact(s.stop_loss),
            _profit_fact(s.take_profit),
        ),
        _dn_raised(s),
        None if s.stop_loss == 0 and s.take_profit == 0 else
        say("The stop loss and the take profit are a percent of this amount, so they change with it."),
        _type_amount(low, high),
    ), keyboard(
        *_choices(SIDE_SIZES, s.per_side, low, high, kit.dollars, "strategy:set:dn:fixed_margin_usd:"),
        [button("Back", DN)],
    ))


def dn_time_limit(setup: DnSetup, *, network: str) -> Screen:
    s = setup
    hours = [pick(f"{h}h", f"strategy:set:dn:dn_hold_seconds:{h * 3600}", chosen=s.hold_seconds == h * 3600)
             for h in HOLD_HOURS]
    return Screen(kit.page(
        kit.block(
            say("**After how long should it close both sides?**"),
            say("Time limit · Delta Neutral · {net}", net=network_name(network)),
        ),
        kit.quote(*_dn_figures(s), _dn_rounds(s)),
        kit.block(*_dn_warnings(s)),
        say("The fees are the same for 1h and 24h. Only funding grows with time."),
        say("Tap one, or type the hours, from 1 to 24."),
    ), keyboard(hours[:2], hours[2:], [button("Back", DN)]))


def dn_repeat(setup: DnSetup, *, network: str) -> Screen:
    rounds = [button("Once", "strategy:set:dn:dn_cycles:1", chosen=setup.rounds == 1)]
    rounds += [button("Rounds: {rounds}", f"strategy:set:dn:dn_cycles:{n}", chosen=setup.rounds == n, rounds=n)
               for n in ROUNDS[1:]]
    return Screen(kit.page(
        kit.block(
            say("**Open it again after it closes?**"),
            say("Repeat · Delta Neutral · {net}", net=network_name(network)),
        ),
        kit.quote(*_dn_figures(setup), _dn_rounds(setup)),
        say("Every round pays the fees and the price gap again."),
        say("Tap one, or type the number of rounds, from 1 to 100."),
    ), keyboard(rounds[:2], rounds[2:], [button("Back", DN)]))


def _dn_exits(s: DnSetup) -> tuple:
    """2, 5, 10 and 20 percent of one side, in dollars."""
    return () if s.per_side is None else tuple(
        kit.cents(Decimal(str(s.per_side)) * p / 100) for p in DN_EXIT_PERCENTS)


def dn_stop_loss(setup: DnSetup, *, low, high, network: str, live: bool = False) -> Screen:
    s = setup
    return Screen(kit.page(
        kit.block(
            say("**How much may Delta Neutral lose before it stops?**"),
            say("Stop loss · Delta Neutral · {net}", net=network_name(network)),
        ),
        kit.quote(
            say("Stop loss  **not set**") if s.stop_loss == 0 else
            say("Stops at  **{limit}**, fees counted", limit=_loss(s.stop_loss)),
            say("Per side  **{amount}**", amount=kit.dollars(s.per_side)),
        ),
        say("It closes both sides at the market price, so the loss can end a little higher."),
        _at_once(live),
        _type_amount(low, high),
    ), keyboard(
        *_choices(_dn_exits(s), s.stop_loss, low, high, kit.dollars, "x:dn:sl:", off="x:dn:sl:0"),
        [button("Back", OPEN_BOT if live else DN)],
    ))


def dn_take_profit(setup: DnSetup, *, low, high, network: str, live: bool = False) -> Screen:
    s = setup
    return _profit_page(
        say("**At what profit should Delta Neutral stop?**"),
        say("Take profit · Delta Neutral · {net}", net=network_name(network)),
        [say("Per side  **{amount}**", amount=kit.dollars(s.per_side))], OPEN_BOT if live else DN,
        limit=s.take_profit, options=_dn_exits(s), low=low, high=high, action="x:dn:tp", live=live)


def dn_market(setup: DnSetup, markets: Sequence[DnMarket], *, network: str) -> Screen:
    """Only markets that can be opened now, the best funding first."""
    def rate(m: DnMarket) -> str:
        if m.funding is None:
            return kit.loading()
        value = round(Decimal(str(m.funding)), 4)
        return f"{kit.MINUS if value < 0 else '+' if value else ''}{kit.percent(abs(value))}"

    return Screen(kit.page(
        kit.block(
            say("**Which coin should Delta Neutral use?**"),
            say("Market · Delta Neutral · {net}", net=network_name(network)),
        ),
        kit.quote(*(say("{market}  **{rate}** a day", market=m.market, rate=rate(m)) for m in markets)) if markets else
        say("Nado lists no markets right now."),
        say("This is the funding now, as a percent of one side. Plus is paid to you, minus is paid by you.")
        if markets else None,
    ), keyboard(
        *rows([pick(m.market, f"strategy:pair:dn:{m.market}", chosen=m.market == setup.market) for m in markets], 3),
        [button("Back", DN)],
    ))


def dn_running(*, market: str, result, stop_loss, take_profit, funding, bought, bought_value, shorted, shorted_value,
               closes_in,
               seconds, run_id: int, network: str, updated_at: float | None) -> Screen:
    between = bought is not None and shorted is not None and not bought and not shorted
    sides = [_holding(0, 0, market)] if between else [
        say("Bought  **{size}**, {value}", size=kit.coins(bought, market), value=worth(bought_value)),
        say("Shorted  **{size}**, {value}", size=kit.coins(shorted, market), value=worth(shorted_value)),
    ]
    return Screen(kit.page(
        kit.block(
            say("**{result} after fees** · Delta Neutral {market}", result=kit.signed(result), market=market),
            _running_for(kit.RUNNING, seconds, network),
        ),
        None if stop_loss == 0 else _stop_status(result, stop_loss),
        kit.quote(
            *sides,
            say("Funding so far  **{funding}**", funding=kit.signed(funding)),
            _profit_fact(take_profit),
            None if between else say("Closes in  **{time}**", time=kit.lasted(closes_in)),
        ),
        say("No stop loss. It closes earlier if funding turns against you or the two sides stop matching.")
        if stop_loss == 0 else
        say("It closes earlier if funding turns against you or the two sides stop matching."),
        kit.updated(updated_at),
    ), _run_buttons("dn", run_id, network, stop_loss, take_profit))


def dn_one_side(*, market: str, side: str, size, value, run_id: int, network: str) -> Screen:
    """One side is gone and the other is still open. ``side`` is the open one: "long" or "short"."""
    if side not in ("long", "short"):
        raise ValueError(f"unknown side {side!r}")
    if side == "long":
        gone = say("{market} short  **not open**", market=market)
        risk = say("The two sides no longer cancel out. If {market} falls, you lose money.", market=market)
    else:
        gone = say("{market} bought  **not open**", market=market)
        risk = say("The two sides no longer cancel out. If {market} rises, you lose money.", market=market)
    return Screen(kit.page(
        kit.block(
            say("**Only one side is open** · {net}", net=network_name(network)),
            say("{dot} Needs you · Delta Neutral {market}", dot=kit.NEEDS_YOU, market=market),
        ),
        kit.quote(
            gone,
            say("Still open  **{size}** bought, about {value}", size=kit.coins(size, market), value=worth(value))
            if side == "long" else
            say("Still open  **{size}** short, about {value}", size=kit.coins(size, market), value=worth(value)),
        ),
        risk,
    ), keyboard(
        [button("Close the other side", kit.close_sides_action(network, run_id), RED)],
        # The bought side is a coin, not a position.
        [button("Portfolio", PORTFOLIO) if side == "long" else
         button("View position", kit.position_action(network, market)), button("Home", HOME)],
    ))


def dn_stop(*, market: str, bought, bought_value, shorted, shorted_value, funding, result, run_id: int,
            network: str, updated_at: float | None) -> Screen:
    nothing_open = bought is not None and shorted is not None and not bought and not shorted
    one_side = not nothing_open and (bought == 0 or shorted == 0)
    if nothing_open:
        closes: list[Optional[Html]] = [say("Closes  **nothing**, nothing is open")]
    else:
        closes = [
            None if bought == 0 else
            say("Sells  **{size}**, about {value}", size=kit.coins(bought, market), value=worth(bought_value)),
            None if shorted == 0 else
            say("Buys back  **{size}**, about {value}", size=kit.coins(shorted, market),
                value=worth(shorted_value)),
        ]
    return Screen(kit.page(
        say("**Stop Delta Neutral?** · {net}", net=network_name(network)),
        kit.quote(
            *closes,
            say("Funding so far  **{funding}**", funding=kit.signed(funding)),
            say("Ends at  about **{result}** after fees", result=kit.signed(result)),
        ),
        None if nothing_open else
        say("It closes at the market price, so the last cents can move.") if one_side else
        say("Both sides close at the market price, so the last cents can move."),
        kit.updated(updated_at),
    ), keyboard(
        [button("Stop Delta Neutral", f"x:dn:stopok:{net(network)}:{run_id}", RED)],
        [button("Let it run", OPEN_BOT)],
    ))


# ── Copy trading ────────────────────────────────────────────────

def copy_start_action(setup: CopySetup, network: str) -> str:
    who = setup.trader[2:6] + setup.trader[-4:]
    values = (who, _cents(setup.total), _cents(setup.per_trade), plain(setup.leverage), _cents(setup.stop_loss),
              _cents(setup.take_profit))
    return f"x:copy:go:{net(network)}:" + ":".join(values)


def copy_who(*, network: str, admin: bool = False) -> Screen:
    return Screen(kit.page(
        kit.block(say("**Whose trades do you want to copy?**"), _copy_title(network)),
        say("Pick one from the list, or send a trader's Nado wallet address. It starts with 0x. "
            "You set your limits next."),
    ), keyboard([button("Top traders", TOP_TRADERS, BLUE)],
                [button("Manage traders", "copy:admin:menu") if admin else None],
                [button("Back", OTHER_BOTS)]))


def copy_list(copies: Sequence[CopyLine], *, most: int, network: str) -> Screen:
    """All copies of the user on this network. ``most``: how many can run at once."""
    def line(c: CopyLine) -> Html:
        values = dict(trader=kit.address(c.trader), result=kit.signed(c.result), count=_count(c.open_positions))
        if c.state == "running":
            return say("{dot} {trader}  **{result}**, open positions {count}", dot=kit.RUNNING, **values)
        if c.state == "stopping":
            return say("{dot} {trader}  **{result}**, stopping, open positions {count}", dot=kit.WAITING, **values)
        dot = kit.STOPPED if c.open_positions == 0 else kit.NEEDS_YOU
        return say("{dot} {trader}  **{result}**, paused, open positions {count}", dot=dot, **values)

    return Screen(kit.page(
        kit.block(
            say("**{result} after fees**, all copies together", result=kit.signed(_sum(*(c.result for c in copies)))),
            _copy_title(network),
        ),
        kit.quote(*map(line, copies)),
        say("Tap a trader to see that copy, change its limits or stop it."),
        say("You can copy {most} traders at once. Stop one to start another.", most=most)
        if len(copies) >= most else None,
    ), keyboard(
        *rows([pick(kit.address(c.trader), f"x:copy:run:{c.copy_id}") for c in copies], 2),
        [button("Copy another trader", "x:copy:who", BLUE)] if len(copies) < most else [],
        [button("Refresh", COPY), button("Home", HOME)],
    ))


def _copy_title(network: str) -> Html:
    return say("Copy trading · {net}", net=network_name(network))


def copy_bad_address(sent: str, *, network: str, own: bool = False) -> Screen:
    """What was typed is never repeated: it can be a secret. ``own``: it is the user's wallet."""
    text = sent.strip()
    to_traders = keyboard([button("Top traders", TOP_TRADERS, BLUE)], [button("Back", COPY)])
    if kit.maybe_secret(text):
        return Screen(kit.page(
            say("**That may be a private key or a recovery phrase**\n🔴 Needs you · {network}",
                network=network_name(network)),
            say("Delete your message from this chat now. If it was one of these, move your money to a new wallet: "
                "whoever has it can take everything."),
        ), to_traders)
    if own:
        why = say("This is your own wallet. Pick a trader to copy.")
    elif not text.lower().startswith("0x"):
        why = say("An address starts with 0x. What you sent does not.")
    elif len(text) != 42:
        why = say("An address has 42 characters. Yours has {count}.", count=len(text))
    else:
        why = say("After 0x an address has only digits and the letters a to f.")
    return Screen(kit.page(
        kit.block(say("**You cannot copy this wallet**") if own else say("**That is not a wallet address**"),
                  _copy_title(network)),
        why,
        None if own else say("Send the address again, or pick a trader from the list."),
    ), to_traders)


def top_traders(traders: Optional[Sequence[TopTrader]], *, page: int, has_more: bool, first_number: int = 1,
                network: str) -> Screen:
    """``None`` = the list could not be read. An empty list = nobody qualifies."""
    title = say("Top traders · {net}", net=network_name(network))
    if not traders:
        if traders is None:
            head, why = say("**The trader list did not load**"), say("You can still send a trader's wallet address.")
        else:
            head = say("**No trader qualifies right now**")
            why = say("The list shows only traders who traded often in the last 30 days and made money.")
        return Screen(kit.page(kit.block(head, title), why),
                      keyboard([button("Check again", TOP_TRADERS, BLUE)], [button("Back", COPY)]))

    def roi(t: TopTrader) -> str:
        if t.roi_percent is None:
            return kit.loading()
        value = round(Decimal(str(t.roi_percent)), 1)
        return f"{kit.MINUS if value < 0 else '+' if value else ''}{kit.percent(abs(value))}"

    numbered = list(enumerate(traders, first_number))
    names = [button("{number}  {trader}", f"copy:lb:follow:{t.address}", number=n, trader=kit.address(t.address))
             for n, t in numbered]
    return Screen(kit.page(
        kit.block(say("**{roi} in 30 days** · {trader}", roi=roi(traders[0]), trader=kit.address(traders[0].address)),
                  title),
        kit.quote(*(say("{number}  {trader}  **{roi}**, active days {active} of 30", number=n,
                        trader=kit.address(t.address), roi=roi(t), active=_count(t.active_days)) for n, t in numbered)),
        say("This is what they made on their own money. Your copy trades after them and with your limits, "
            "so your result differs."),
        None if kit.is_real(network) else say("These results are from Mainnet."),
    ), keyboard(
        *rows(names, 2),
        [button("Higher ranks", f"copy:lb:{page - 1}:quality") if page > 0 else None,
         button("Lower ranks", f"copy:lb:{page + 1}:quality") if has_more else None],
        [button("Back", COPY)],
    ))


def _copy_limits(s: CopySetup) -> list[Optional[Html]]:
    return [
        say("Total  up to **{total}**", total=kit.dollars(s.total)),
        say("Per trade  up to **{amount}** margin, {leverage} at most", amount=kit.dollars(s.per_trade),
            leverage=times(s.leverage)),
        _stop_fact(s.stop_loss),
        _profit_fact(s.take_profit),
    ]


def _no_copy_stop(s: CopySetup) -> Optional[Html]:
    if s.stop_loss != 0:
        return None
    return say("Without a stop loss it can lose more than the {total}, up to your whole account.",
               total=kit.dollars(s.total))


def copy_setup(setup: CopySetup, *, network: str, changed: bool = False) -> Screen:
    """Setup and review in one."""
    s = setup
    known = None not in (s.total, s.per_trade, s.leverage, s.stop_loss, s.take_profit)
    return Screen(kit.page(
        kit.block(
            say("**Copy {trader}?** · {net}", trader=kit.address(s.trader), net=network_name(network)),
            kit.money_kind(network),
        ),
        _changed(changed),
        kit.quote(*_copy_limits(s)),
        say("It opens and closes trades without asking you."),
        _no_copy_stop(s),
        say("If Nadobro restarts, copying pauses. Open copies stay open, and only your stop loss or take profit "
            "closes them until you resume. You get a message."),
    ), keyboard(
        [button("Total: {amount}", "x:copy:total", amount=kit.dollars(s.total)),
         button("Per trade: {amount}", "x:copy:trade", amount=kit.dollars(s.per_trade))],
        [button("Leverage: {value}", "x:copy:lev", value=times(s.leverage)),
         _stop_button(s.stop_loss, "x:copy:sl")],
        [_profit_button(s.take_profit, "x:copy:tp")],
        [_start(network, copy_start_action(s, network)) if known else button("Refresh", "x:copy:setup", BLUE)],
        [button("Back", COPY)],
    ))


def _copy_value(head: Html, name: Html, facts: list, note: Html, choices: list, back: str = "x:copy:setup") -> Screen:
    return Screen(kit.page(kit.block(head, name), kit.quote(*facts), note),
                  keyboard(*choices, [button("Back", back)]))


def _copy_exit(kind: str, copy_id: Optional[int], network: str) -> tuple[str, str]:
    """Where the choices and Back lead: the open setup, or the copy that runs."""
    if copy_id is None:
        return f"x:copy:{kind}", "x:copy:setup"
    return f"x:copy:exit:{net(network)}:{copy_id}:{kind}", f"x:copy:set:{copy_id}"


def copy_total(setup: CopySetup, *, free, low, high, network: str) -> Screen:
    s = setup
    at_once = int(Decimal(str(s.total)) // Decimal(str(s.per_trade))) if s.total and s.per_trade else None
    return _copy_value(
        say("**How much may copying use in all?**"),
        say("Total · Copy trading · {net}", net=network_name(network)),
        [say("All open copies together  up to **{amount}** margin", amount=kit.dollars(s.total)),
         # A total below one trade's size leaves room for a single smaller trade.
         say("Copies open at once  up to **{count}**", count=_count(at_once if at_once is None else max(1, at_once))),
         say("Free to use  **{amount}**", amount=kit.usd(free))],
        _type_amount(low, high),
        _choices(COPY_TOTALS, s.total, low, high, kit.dollars, "x:copy:total:"),
    )


def copy_per_trade(setup: CopySetup, *, low, high, network: str) -> Screen:
    s = setup
    position = None if None in (s.per_trade, s.leverage) else Decimal(str(s.per_trade)) * Decimal(str(s.leverage))
    return _copy_value(
        say("**How much may one copied trade use?**"),
        say("Per trade · Copy trading · {net}", net=network_name(network)),
        [say("{amount} at {leverage}  up to a **{position}** position", amount=kit.dollars(s.per_trade),
             leverage=times(s.leverage), position=kit.dollars(position)),
         say("Total  up to **{total}**", total=kit.dollars(s.total))],
        _type_amount(low, high),
        _choices(COPY_TRADES, s.per_trade, low, high, kit.dollars, "x:copy:trade:"),
    )


def copy_leverage(setup: CopySetup, *, highest: int, network: str) -> Screen:
    s = setup
    position = None if None in (s.per_trade, s.leverage) else Decimal(str(s.per_trade)) * Decimal(str(s.leverage))
    return _copy_value(
        say("**What is the most leverage a copy may use?**"),
        say("Leverage · Copy trading · {net}", net=network_name(network)),
        [say("{amount} at {leverage}  up to a **{position}** position", amount=kit.dollars(s.per_trade),
             leverage=times(s.leverage), position=kit.dollars(position))],
        say("If the trader uses more, your copy stays at your limit. Tap one, or type a number from 1 to {highest}.",
            highest=highest),
        _choices(COPY_LEVERAGES, s.leverage, 1, highest, times, "x:copy:lev:"),
    )


def copy_stop_loss(setup: CopySetup, *, low, high, network: str, copy_id: int | None = None) -> Screen:
    """``copy_id``: of a copy that runs already."""
    s = setup
    action, back = _copy_exit("sl", copy_id, network)
    stops = (say("Stop loss  **not set**") if s.stop_loss == 0 else
             say("Closes all copies at  **{limit}**, fees counted", limit=_loss(s.stop_loss)))
    note = kit.page(_no_copy_stop(s), _type_amount(low, high))
    return _copy_value(
        say("**How much may copying lose before it stops?**"),
        say("Stop loss · Copy trading · {net}", net=network_name(network)),
        [stops, say("Total  up to **{total}**", total=kit.dollars(s.total))],
        Html(note),
        _choices(COPY_STOPS, s.stop_loss, low, high, kit.dollars, f"{action}:", off=f"{action}:0"), back,
    )


def copy_take_profit(setup: CopySetup, *, low, high, network: str, copy_id: int | None = None) -> Screen:
    s = setup
    action, back = _copy_exit("tp", copy_id, network)
    return _profit_page(
        say("**At what profit should copying stop?**"),
        say("Take profit · Copy trading · {net}", net=network_name(network)),
        [say("Total  up to **{total}**", total=kit.dollars(s.total))], back, limit=s.take_profit,
        options=COPY_PROFITS, low=low, high=high, action=action)


def copy_running(*, trader: str, result, stop_loss, take_profit, open_positions, seconds, copy_id: int, network: str,
                 updated_at: float | None) -> Screen:
    """``stop_loss`` 0 = none was set."""
    return Screen(kit.page(
        kit.block(
            say("**{result} after fees** · Copy trading", result=kit.signed(result)),
            _running_for(kit.RUNNING, seconds, network),
        ),
        _stop_status(result, stop_loss),
        kit.quote(
            say("Trader  {trader}", trader=kit.address(trader)),
            _profit_fact(take_profit),
            say("Open positions  **{count}**", count=_count(open_positions)),
        ),
        kit.updated(updated_at),
    ), keyboard(
        [button("Trades", TRADES), button("Settings", f"x:copy:set:{copy_id}")],
        [button("Stop copying", f"x:copy:stop:{net(network)}:{copy_id}", RED)],
        [button("Refresh", f"x:copy:run:{copy_id}"), button("Home", HOME)],
    ))


def _limits_wait() -> Html:
    return say("This copy was paused before Nadobro noted its wallet, so its stop loss and take profit work again "
               "only after you resume.")


def copy_settings(setup: CopySetup, *, copy_id: int, network: str, paused: bool = False,
                  exits_work: bool = True) -> Screen:
    """The limits of a copy that runs. Its stop loss and take profit can change now, the rest cannot.
    ``exits_work`` False = they do nothing until the copy is resumed."""
    exit_of = f"x:copy:exit:{net(network)}:{copy_id}"
    return Screen(kit.page(
        kit.block(
            say("**Your limits for {trader}** · {net}", trader=kit.address(setup.trader),
                net=network_name(network)),
        ),
        kit.quote(*_copy_limits(setup)),
        None if exits_work or not (setup.stop_loss or setup.take_profit) else _limits_wait(),
        say("You can change the stop loss and the take profit at any time. The rest stays the same while it runs. "
            "To change that, stop copying and start again. Stopping closes the open copies."),
    ), keyboard(
        [_stop_button(setup.stop_loss, f"{exit_of}:sl"), _profit_button(setup.take_profit, f"{exit_of}:tp")],
        [None if paused else button("Pause copying", f"x:copy:pause:{net(network)}:{copy_id}")],
        [button("Back", f"x:copy:run:{copy_id}")],
    ))


def copy_paused(*, trader: str, open_positions, stop_loss, take_profit, copy_id: int, network: str,
                restarted: bool = True, exits_work: bool = True) -> Screen:
    """0 = no stop loss or take profit; ``exits_work`` False = they do nothing until the copy is resumed.
    ``restarted`` False = the user paused it."""
    no_stop = stop_loss == 0 or not exits_work
    bare = stop_loss == 0 == take_profit
    nothing_open = open_positions is not None and not open_positions
    if nothing_open:
        head = say("**Copying is paused, nothing is open** · {net}", net=network_name(network))
        state = say("{dot} Stopped until you resume · Copy trading", dot=kit.STOPPED)
        facts = [say("Trader  {trader}", trader=kit.address(trader))]
    else:
        net_name = network_name(network)
        if open_positions is None:
            head = (say("**Copies may be open without a stop loss** · {net}", net=net_name) if no_stop else
                    say("**Copying is paused, copies may be open** · {net}", net=net_name))
        else:
            head = (say("**Your open copies have no stop loss now** · {net}", net=net_name) if no_stop else
                    say("**Copying is paused, your copies stay open** · {net}", net=net_name))
        state = say("{dot} Needs you · Copy trading is paused", dot=kit.NEEDS_YOU)
        facts = [say("Trader  {trader}", trader=kit.address(trader)),
                 say("Open positions  **{count}**", count=_count(open_positions)),
                 _stop_fact(stop_loss), _profit_fact(take_profit)]
    why = (say("Nadobro restarted, and a restart never resumes copying for you.") if restarted
           else say("You paused copying."))
    return Screen(kit.page(
        kit.block(head, state),
        kit.quote(*facts),
        kit.block(why, *(() if nothing_open else (
            say("If the trader closes a position now, your copy of it stays open."),
            say("Nothing closes these copies for you while copying is paused.") if bare or not exits_work else
            say("What you set here still closes your copies while copying is paused."),
            None if bare or exits_work else _limits_wait()))),
    ), keyboard(
        [button("Resume copying", f"x:copy:resume:{net(network)}:{copy_id}", GREEN),
         button("Stop copying", f"x:copy:stop:{net(network)}:{copy_id}", RED)],
        [button("Settings", f"x:copy:set:{copy_id}")],
        [button("Portfolio", PORTFOLIO), button("Home", HOME)],
    ))


def copy_stopping(*, trader: str, open_positions, copy_id: int, network: str) -> Screen:
    """From the red button until every copied position is closed. Nadobro keeps trying by itself."""
    return Screen(kit.page(
        kit.block(
            say("**Closing your copies of {trader}** · {net}", trader=kit.address(trader), net=network_name(network)),
            say("{dot} Copy trading is stopping", dot=kit.WAITING),
        ),
        None if open_positions == 0 else
        kit.quote(say("Open copies to close  **{count}**", count=_count(open_positions))),
        say("New trades are no longer copied. If a close does not go through, Nadobro tries it again by itself."),
    ), keyboard(
        [button("Refresh", f"x:copy:run:{copy_id}"), button("Home", HOME)],
    ))


def copy_stopped(*, trader: str, result, network: str, ended: str = "user") -> Screen:
    """``ended``: user, stop_loss or take_profit (of the whole copy)."""
    who, name, on = kit.address(trader), kit.word("Copy trading"), network_name(network)
    if ended == "stop_loss":
        status = Html(f"{kit.STOPPED} {say('{bot} stopped, stop loss reached', bot=name)} · {on}")
        why = say("Your stop loss for copying {trader} was reached. Copying has stopped.", trader=who)
    elif ended == "take_profit":
        status = Html(f"{kit.STOPPED} {say('{bot} stopped, take profit reached', bot=name)} · {on}")
        why = say("Your take profit for copying {trader} was reached. Copying has stopped.", trader=who)
    else:
        status = say("{dot} You stopped copying {trader} · {net}", dot=kit.STOPPED, trader=who, net=on)
        why = None
    return Screen(kit.page(
        kit.block(say("**{result} after fees** · Copy trading", result=kit.signed(result)), status),
        why, say("Its copies are closed. Your other positions stay open."),
    ), keyboard(
        [button("Copy trading", COPY), button("Trades", TRADES)],
        [button("Home", HOME)],
    ))


def copy_stop(*, trader: str, open_positions, result, copy_id: int, network: str,
              updated_at: float | None) -> Screen:
    nothing_open = open_positions is not None and not open_positions
    return Screen(kit.page(
        say("**Stop copying {trader}?** · {net}", trader=kit.address(trader), net=network_name(network)),
        kit.quote(
            say("Closes  **nothing**, nothing is open") if nothing_open else
            say("Open copies to close  **{count}**", count=_count(open_positions)),
            say("Ends at  about **{result}** after fees", result=kit.signed(result)),
        ),
        say("Your other positions stay open.") if nothing_open else
        say("The copies close at the market price. Your other positions stay open."),
        kit.updated(updated_at),
    ), keyboard(
        [button("Stop copying", f"x:copy:stopok:{net(network)}:{copy_id}", RED)],
        [button("Keep copying", f"x:copy:run:{copy_id}")],
    ))
