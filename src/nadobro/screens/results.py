"""Results: what arrives when a bot or a trade ends, and when an ending is not confirmed.

The first group are captions under the PnL card and also stand alone when there is no
picture. A sent card stays in the chat, so every button except "Close this card" answers
in a new message.

New callbacks. {n} is the network, "m" or "t": refuse when it is not the user's network now.
  x:res:both:{n}:{run}     open the close review for what is open of that Delta Neutral run.
  x:res:bothok:{n}:{run}:{bought}:{short}   close it, once, when these are still its sizes. 0 = closed already.
  x:res:check:{n}:{run}    read Nado again and redraw this message from what it says. Only reads.
  x:res:checkall           the same for every bot in the /stop_all result, both networks.
  x:res:cancel:{n}:{run}   cancel what that finished run left resting. Never closes, never sells.
  x:res:hide               delete this card message.
{run} is the strategy_sessions id.

From trade.py, by the helpers in kit.py: the position, its stop loss page, and the close review,
which closes nothing.

Existing: nav:main, portfolio:view, portfolio:history, portfolio:session_trades:{run}:0,
portfolio:share_pnl:vp:{id}, card:trade:start, copy:hub, strategy:preview:{strategy}: set up
that bot again. For grid, mid, rgrid and dgrid that is the Market Maker card with that mode chosen;
the plain Market Maker button elsewhere is x:mm and leaves the mode alone.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional, Sequence

from src.nadobro.screens.kit import (
    BLUE, HISTORY, HOME, NEEDS_YOU, PORTFOLIO, RED, STOPPED, WAITING, Html, Screen, address, block, button, cents,
    clock, close_action, close_sides_action, coins, exit_action, is_real, keyboard, net, network_name, open_nado, page,
    plain, position_action,
    price, quote, say, sentences, signed, usd, word, worth,
)

TRADE = "card:trade:start"
COPY = "copy:hub"
CHECK_ALL = "x:res:checkall"
HIDE = "x:res:hide"

_MODES = {"grid": "Grid", "mid": "Mid", "rgrid": "Reverse Grid", "dgrid": "Dynamic Grid"}
_RUNS = {**_MODES, "dn": "Delta Neutral"}
_DAY = 86400


@dataclass(frozen=True)
class StoppedBot:
    """One line of the /stop_all result. True and False are read from Nado, None is not confirmed."""

    strategy: str                       # grid, rgrid, dgrid, mid, vol, dn or copy
    network: str
    coin: Optional[str] = None          # None when it traded more than one
    held: bool = True                   # it had a position when it was stopped
    closed: Optional[bool] = True
    cancelled: Optional[bool] = True


# ── small pieces ────────────────────────────────────────────────

def _trades(run: int) -> str:
    return f"portfolio:session_trades:{int(run)}:0"


def _card(trade: Optional[int]) -> str:
    return f"portfolio:share_pnl:vp:{int(trade or 0)}"


def _setup(strategy: str) -> str:
    return f"strategy:preview:{strategy}"


def _bot(strategy: str) -> str:
    if strategy in _MODES:
        return "Market Maker"
    return {"dn": "Delta Neutral", "vol": word("Volume"), "copy": word("Copy trading")}[strategy]


def _run(strategy: str, coin: str) -> str:
    """"BTC Grid", "BTC spot", "SOL Delta Neutral"."""
    return say("{asset} spot", asset=coin) if strategy == "vol" else f"{coin} {_RUNS[strategy]}"


def run_title(strategy: str, coin: str) -> str:
    """The name of a finished run, also of a kind that Nadobro no longer has."""
    if strategy in _RUNS or strategy == "vol":
        return _run(strategy, coin)
    return f"{coin} {word('Copy trading') if strategy == 'copy' else strategy.replace('_', ' ').title()}"


def _dot(dot: str, line: str) -> Html:
    return Html(f"{dot} {line}")


def _after_fees(before_fees, fees) -> Optional[Decimal]:
    """From rounded cents, so the figure adds up with the ones printed on the card."""
    return None if before_fees is None or fees is None else cents(before_fees) - abs(cents(fees))


def _headline(before_fees, fees, what: str) -> Html:
    if before_fees is None:
        return say("**Result loading** · {what}", what=what)
    if fees is None:
        return say("**{result} before fees** · {what}", result=signed(before_fees), what=what)
    return say("**{result} after {fees} in fees** · {what}",
               result=signed(_after_fees(before_fees, fees)), fees=worth(fees), what=what)


def _testnet(network: str) -> Optional[Html]:
    return None if is_real(network) else say("Testnet, not real money")


def _ended(ended: str, strategy: str) -> Html:
    bot = _bot(strategy)
    return _dot(STOPPED, {
        "user": say("{bot} stopped by you", bot=bot),
        "stop_loss": say("{bot} stopped, stop loss reached", bot=bot),
        "take_profit": say("{bot} stopped, take profit reached", bot=bot),
        "time_limit": say("{bot} finished, time limit reached", bot=bot),
        "target": say("{bot} finished, target reached", bot=bot),
        "liquidated": say("{bot} stopped, liquidated by Nado", bot=bot),
        "near_liquidation": say("{bot} stopped, too close to liquidation", bot=bot),
        "safety_limit": say("{bot} stopped, safety limit reached", bot=bot),
        "order_failed": say("{bot} stopped, it could not place its next order", bot=bot),
        "funding": say("{bot} stopped, funding turned against you", bot=bot),
        "uneven": say("{bot} stopped, its two sides no longer matched", bot=bot),
        "early": say("{bot} stopped early", bot=bot),
        "network": say("{bot} stopped for the network switch", bot=bot),
        "restart": say("{bot} stopped by a restart", bot=bot),
        "rounds": say("{bot} finished, all its rounds are done", bot=bot),
        "no_fill": say("{bot} stopped, its order did not fill", bot=bot),
        "nothing_to_sell": say("{bot} stopped, it held nothing to sell", bot=bot),
        "no_price": say("{bot} stopped, there was no usable price", bot=bot),
        "paused": say("{bot} stopped, trading on Nadobro is paused", bot=bot),
        "record_closed": say("{bot} stopped, its run had already ended", bot=bot),
        "wallet": say("{bot} stopped, its wallet is no longer linked", bot=bot),
        "replaced": say("{bot} stopped, a new bot took its place", bot=bot),
        "not_started": say("{bot} could not start", bot=bot),
    }[ended])


def _why(ended: str, result=None, stop_loss=None, take_profit=None, held: bool = True) -> Optional[Html]:
    """The sentence that explains an ending the user did not choose."""
    if ended == "stop_loss" and stop_loss is not None:
        limit = -abs(cents(stop_loss))
        if not held:
            return say("Your stop loss was {limit}.", limit=usd(limit))
        if result is not None and result < limit:
            return say("Your stop loss was {limit}. The position closed at the market price, {more} further down.",
                       limit=usd(limit), more=usd(limit - result))
        return say("Your stop loss was {limit}. The position closed at the market price.", limit=usd(limit))
    if ended == "take_profit" and take_profit is not None:
        amount = signed(abs(cents(take_profit)))
        return (say("Your take profit was {amount}. The position closed at the market price.", amount=amount) if held
                else say("Your take profit was {amount}.", amount=amount))
    if ended == "liquidated":
        return say("The margin no longer covered the position, so Nado closed it.")
    if ended == "near_liquidation":
        return say("The position was close to liquidation, so the bot closed it first.")
    if ended == "restart":
        return say("Nadobro restarted, and a restart never starts a bot for you.")
    return None


def _still_open(names: Sequence[str]) -> Optional[Html]:
    names = list(dict.fromkeys(names))
    if not names:
        return None
    if len(names) == 1:
        return say("Your {coin} position is still open.", coin=names[0])
    if len(names) > 4:
        return say("Your other positions are still open.")
    return say("Your {coins} positions are still open.",
               coins=say("{most} and {last}", most=", ".join(names[:-1]), last=names[-1]))


def _run_buttons(strategy: str, run: int, lost: bool):
    again = button("Set up again", _setup(strategy))
    if lost:
        return keyboard([button("See the trades", _trades(run))], [again, button("Home", HOME)])
    return keyboard([button("Trades", _trades(run)), again], [button("Home", HOME)])


def card_on_tap(screen: Screen, *, run: Optional[int] = None, trade: Optional[int] = None,
                copied: Optional[int] = None) -> Screen:
    """A result without its picture, and the button that sends the PnL card of the run, the trade or the
    copied position."""
    rows = list(screen.keyboard.inline_keyboard) if screen.keyboard else []
    card = (_card(trade) if trade is not None else f"portfolio:share_pnl:copy:{int(copied)}" if copied is not None
            else f"portfolio:share_pnl:{int(run or 0)}")
    return replace(screen, keyboard=keyboard([button("See the card", card)], *rows))


# ── finished bots ───────────────────────────────────────────────

def bot_result(*, strategy: str, coin: str, network: str, run: int, before_fees, fees, ended: str,
               stop_loss=None, take_profit=None, held: bool = True, others: Sequence[str] = (),
               yours=None, unsure: bool = False) -> Screen:
    """A Market Maker run whose orders are cancelled and whose position is closed, both confirmed.
    ``before_fees`` is the PnL printed on the card. ``held``: it had a position when it stopped.
    ``others``: coins of the user's other open positions. ``yours``: the user's own part in this coin.
    ``unsure``: that part was left open because nobody could tell whether the bot opened it."""
    result = _after_fees(before_fees, fees)
    why = _why(ended, result, stop_loss, take_profit, held)
    if why and held:
        done = sentences(say("Its orders are cancelled."),
                     None if ended == "restart" else say("It stays off until you start it."))
    elif held:
        done = say("Its orders are cancelled and its position is closed.")
    else:
        done = sentences(say("Its orders are cancelled.") if unsure else
                         say("Its orders are cancelled. It held no position when it stopped."),
                         say("It stays off until you start it.") if why and ended != "restart" else None)
    own = say("Your own {size} position is still open. All {coin} orders were cancelled, yours too.",
              size=coins(yours, coin), coin=coin) if yours else None
    buttons = _run_buttons(strategy, run, ended == "stop_loss" or (result is not None and result < 0))
    if yours and unsure:
        own = say("**{size} is still open.** Nadobro could not confirm that the bot opened it, so it was not closed. "
                  "Check it in Portfolio and close it there if you do not want it. All {coin} orders were cancelled, "
                  "yours too.", size=coins(yours, coin), coin=coin)
        buttons = keyboard([button("Portfolio", PORTFOLIO)], *buttons.inline_keyboard)
    return Screen(
        page(block(_headline(before_fees, fees, _run(strategy, coin)), _ended(ended, strategy), _testnet(network)),
             why, sentences(done, _still_open(others)), own),
        buttons,
    )


def volume_result(*, coin: str, network: str, run: int, traded, before_fees, fees, ended: str = "target",
                  stop_loss=None, take_profit=None, own_orders: bool = False) -> Screen:
    """A Volume run that has sold everything it bought. The headline is what the volume cost.
    ``own_orders``: the user has orders of their own on this market, which were left alone."""
    result = _after_fees(before_fees, fees)
    what = _run("vol", coin)
    volume = usd(traded, 0)
    if traded is None:
        head = _headline(before_fees, fees, what)
    elif result is None:
        head = say("**{volume} traded, cost loading** · {what}", volume=volume, what=what)
    elif result > 0:
        head = say("**{volume} traded, {result} after fees** · {what}", volume=volume, result=signed(result), what=what)
    else:
        head = say("**{volume} traded for {cost}** · {what}", volume=volume, cost=usd(-result), what=what)
    return Screen(
        page(block(head, _ended(ended, "vol"), _testnet(network)),
             _why(ended, result, stop_loss, take_profit), say("Everything it bought is sold."),
             say("Your own {coin} orders stay on Nado.", coin=coin) if own_orders else None),
        _run_buttons("vol", run, ended == "stop_loss"),
    )


def delta_neutral_result(*, coin: str, network: str, run: int, before_fees, fees, funding,
                         ended: str = "time_limit", stop_loss=None, take_profit=None) -> Screen:
    """Both sides are closed. ``before_fees`` is price PnL plus ``funding``; the card of this bot
    prints the result after fees."""
    result = _after_fees(before_fees, fees)
    return Screen(
        page(block(_headline(before_fees, fees, _run("dn", coin)), _ended(ended, "dn"), _testnet(network)),
             quote(say("Funding included  **{amount}**", amount=signed(funding))),
             _why(ended, result, stop_loss, take_profit, held=False), say("Both sides are closed.")),
        _run_buttons("dn", run, result is not None and result < 0),
    )


def nothing_traded(*, strategy: str, coin: str, network: str, ended: str) -> Screen:
    """A run that ended before any order filled. No card: there is no result to show."""
    return Screen(
        page(block(say("**Nothing was traded** · {what}", what=_run(strategy, coin)),
                   Html(f"{_ended(ended, strategy)} · {network_name(network)}")),
             sentences(say("No order filled, so there are no fees."), say("Its orders are cancelled."))),
        keyboard([button("Set up again", _setup(strategy)), button("Home", HOME)]),
    )


def wallet_unlinked(*, strategy: str, network: str, wallet: str, coin_names: Sequence[str] = ()) -> Screen:
    """The bot ended because its wallet is not the linked one any more: nothing could be closed."""
    short = address(wallet)
    names = ", ".join(dict.fromkeys(coin_names))
    check = (say("Open Nado with {wallet} and check {coins}: positions and orders may still be open.",
                 wallet=short, coins=names) if names else
             say("Open Nado with {wallet}: positions and orders may still be open.", wallet=short))
    return Screen(
        page(block(say("**{bot} ended, its wallet is no longer linked** · {network}",
                       bot=_bot(strategy), network=network_name(network)),
                   _dot(NEEDS_YOU, say("Needs you · it ran on {wallet}", wallet=short))),
             sentences(say("Nothing was closed or cancelled."), check)),
        keyboard([open_nado(network, BLUE)], [button("Home", HOME)]),
    )


# ── finished trades ─────────────────────────────────────────────

def _is_long(side: str) -> bool:
    return {"long": True, "short": False}[str(side).lower()]


def trade_result(*, coin: str, side: str, network: str, before_fees, fees, closed_by: str = "you",
                 stop_loss_cancelled: bool = False, take_profit_cancelled: bool = False) -> Screen:
    """A trade of the user's own that is closed. ``*_cancelled`` only when that is confirmed."""
    what = say("{coin} long closed", coin=coin) if _is_long(side) else say("{coin} short closed", coin=coin)
    reason = {"you": "", "stop_loss": word("Stop loss reached"), "take_profit": word("Take profit reached"),
              "liquidated": word("Liquidated by Nado")}[closed_by]
    stop_loss_cancelled = stop_loss_cancelled and closed_by != "stop_loss"
    take_profit_cancelled = take_profit_cancelled and closed_by != "take_profit"
    also = None
    if stop_loss_cancelled and take_profit_cancelled:
        also = say("Your {coin} stop loss and take profit are cancelled too.", coin=coin)
    elif stop_loss_cancelled:
        also = say("Your {coin} stop loss is cancelled too.", coin=coin)
    elif take_profit_cancelled:
        also = say("Your {coin} take profit is cancelled too.", coin=coin)
    return Screen(
        page(block(_headline(before_fees, fees, what), reason, _testnet(network)),
             _why(closed_by), also),
        keyboard([button("History", HISTORY), button("Trade", TRADE)], [button("Home", HOME)]),
    )


def copy_result(*, coin: str, trader: str, network: str, before_fees, fees, closed_by: str = "trader",
                copying: bool = True) -> Screen:
    """A copied position that is closed. ``closed_by``: trader, trader_mostly (the rest was too small to
    keep), trade_stop_loss or trade_take_profit (of this position), nado."""
    who = address(trader)
    if closed_by == "trader":
        body = (say("{trader} closed {coin}, so yours closed too. Still copying.", trader=who, coin=coin) if copying
                else say("{trader} closed {coin}, so yours closed too.", trader=who, coin=coin))
    else:
        body = sentences(
            {"trader_mostly": say("{trader} closed almost all of their {coin}, so yours closed too.", trader=who, coin=coin),
             "trade_stop_loss": say("The stop loss of this position was reached."),
             "trade_take_profit": say("The take profit of this position was reached."),
             "nado": say("This position was closed on Nado.")}[closed_by],
            say("{coin} is not copied again until {trader} has closed it.", coin=coin, trader=who) if copying else None)
    return Screen(
        page(block(_headline(before_fees, fees, say("{coin} copy closed", coin=coin)), _testnet(network)), body),
        keyboard([button("Copy trading", COPY), button("History", HISTORY)], [button("Home", HOME)]),
    )


def _dated(ts) -> Html:
    """Date and time, in the reader's own zone."""
    if ts is None:
        return clock(None)
    utc = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")
    return Html(f'<tg-time unix="{int(ts)}" format="dt">{utc} UTC</tg-time>')


def history_card(*, coin: str, side: str, network: str, before_fees, fees, opened_at, closed_at, now,
                 newer: Optional[int] = None, older: Optional[int] = None) -> Screen:
    """A finished trade opened from History. ``newer`` and ``older`` are venue position ids, None at an end.
    The times carry their date unless the whole trade is from the last 24 hours."""
    what = say("{ticker} long", ticker=coin) if _is_long(side) else say("{ticker} short", ticker=coin)
    first = closed_at if opened_at is None else opened_at
    when = clock if first is not None and now - first < _DAY else _dated
    return Screen(
        block(_headline(before_fees, fees, what),
              say("Opened {opened}, closed {closed}", opened=when(opened_at), closed=when(closed_at)),
              _testnet(network)),
        keyboard([button("Newer", _card(newer)) if newer is not None else None,
                  button("Older", _card(older)) if older is not None else None],
                 [button("Close this card", HIDE)]),
    )


def run_card(*, strategy: str, coin: str, network: str, run: int, before_fees, fees, started_at, stopped_at, now,
             ended: Optional[str] = None) -> Screen:
    """A bot run opened from History. ``ended`` None: it still runs, or its ending has no wording."""
    when = clock if started_at is not None and now - started_at < _DAY else _dated
    return Screen(
        block(_headline(before_fees, fees, run_title(strategy, coin)), _ended(ended, strategy) if ended else None,
              say("Started {opened}", opened=when(started_at)) if stopped_at is None else
              say("Started {opened}, stopped {closed}", opened=when(started_at), closed=when(stopped_at)),
              _testnet(network)),
        keyboard([button("Trades", _trades(run))], [button("Close this card", HIDE)]),
    )


# ── endings that need the user ──────────────────────────────────

def _state(fact: Optional[bool]) -> str:
    return word("not confirmed") if fact is None else word("yes") if fact else word("no")


def _needs_you(strategy: str) -> Html:
    return _dot(NEEDS_YOU, say("Needs you · {bot} has stopped", bot=_bot(strategy)))


def _close(strategy: str, coin: str, network: str, run: int):
    """Opens a review. Volume holds coins, which Nadobro cannot sell once the run is over."""
    if strategy == "vol":
        return None
    if strategy == "dn":
        return button("Close both sides", close_sides_action(network, run), RED)
    return button("Close position", close_action(network, coin, "all"), RED)


def close_both(*, coin: str, network: str, run: int, bought, bought_value, short, short_value) -> Screen:
    """The review for the open sides of a finished Delta Neutral run. A side of size 0 is closed
    already. Closes nothing by itself."""
    where, both = {"coin": coin, "network": network_name(network)}, bool(bought and short)
    amounts = f"{plain(bought)}:{plain(short)}"
    return Screen(
        page(say("**Close both sides of your {coin} Delta Neutral?** · {network}", **where) if both else
             say("**Close the open side of your {coin} Delta Neutral?** · {network}", **where),
             quote(say("Sells  **{size}**, about {value}", size=coins(bought, coin), value=worth(bought_value))
                   if bought else None,
                   say("Closes the short of  **{size}**, about {value}", size=coins(short, coin), value=worth(short_value))
                   if short else None),
             _at_market(both)),
        keyboard([button("Close both now" if both else "Close now", f"x:res:bothok:{net(network)}:{int(run)}:{amounts}", RED)],
                 [_check(network, run, None)], [button("Home", HOME)]),
    )


def _at_market(both: bool) -> Html:
    return (say("Both close at the market price. The result comes to this chat.") if both else
            say("It closes at the market price. The result comes to this chat."))


def closing_both(*, coin: str, network: str, both: bool = True) -> Screen:
    where = {"coin": coin, "network": network_name(network)}
    return Screen(
        page(block(say("**Closing both sides of your {coin} Delta Neutral** · {network}", **where) if both else
                   say("**Closing the open side of your {coin} Delta Neutral** · {network}", **where),
                   _dot(WAITING, say("In progress"))), _at_market(both)),
        keyboard([button("Home", HOME)]),
    )


def _check(network: str, run: int, color: str | None = BLUE):
    return button("Check again", f"x:res:check:{net(network)}:{int(run)}", color)


def _cancel(network: str, run: int):
    return button("Cancel its orders", f"x:res:cancel:{net(network)}:{int(run)}", RED)


def stop_unconfirmed(*, strategy: str, coin: str, network: str, run: int, size=None, closed: Optional[bool],
                     cancelled: Optional[bool], ended: str = "user", result=None) -> Screen:
    """A stop that is not finished. ``closed`` and ``cancelled``: True, False or None (Nado did not say).
    ``result`` is the estimate after fees and is shown only when the bot stopped by itself."""
    if closed and cancelled:
        raise ValueError("everything is confirmed: show the result instead")
    name = network_name(network)
    amount = coins(size, coin) if size else None
    why = {"stop_loss": word("Stop loss reached"), "take_profit": word("Take profit reached"),
           "time_limit": word("Time limit reached"), "near_liquidation": word("Liquidation near"),
           "target": word("Target reached")}.get(ended)
    if closed:
        head = (say("**{coin} orders may still be open** · {network}", coin=coin, network=name) if cancelled is None
                else say("**{coin} orders are still open** · {network}", coin=coin, network=name))
    elif why:
        head = (say("**{why}, close not confirmed** · {network}", why=why, network=name) if closed is None
                else say("**{why}, not closed yet** · {network}", why=why, network=name))
    elif closed is None:
        head = (say("**{size} may still be open** · {network}", size=amount, network=name) if amount
                else say("**Your {coin} position may still be open** · {network}", coin=coin, network=name))
    else:
        head = (say("**{size} is still open** · {network}", size=amount, network=name) if amount
                else say("**Your {coin} position is still open** · {network}", coin=coin, network=name))
    state = _state(closed)
    facts = quote(
        say("Result after fees  about **{result}**", result=signed(result)) if why else None,
        say("Position  **{size}**", size=amount or coin) if why and not closed else None,
        say("Coins sold  **{state}**", state=state) if strategy == "vol" else
        say("Both sides closed  **{state}**", state=state) if strategy == "dn" else
        say("Position closed  **{state}**", state=state),
        say("Orders cancelled  **{state}**", state=_state(cancelled)),
    )
    unread = closed is None or cancelled is None
    if unread:
        body = say("Nado did not answer in time. Checking again is safe: it only reads.")
    elif closed:
        body = say("If one of them fills, it opens a position that no bot is watching.")
    else:
        body = say("No bot is watching this position.")
    # Closing goes through a review that also cancels. Volume has no such button here.
    only_orders = closed or (strategy == "vol" and cancelled is False)
    act = _cancel(network, run) if only_orders else _close(strategy, coin, network, run)
    return Screen(
        page(block(head, _needs_you(strategy)), facts, body),
        keyboard([_check(network, run) if unread else None], [act, open_nado(network)], [button("Home", HOME)]),
    )


def restart_notice(*, strategy: str, coin: str, network: str, run: int, position: str, cancelled: bool,
                   side: Optional[str] = None, size=None, value=None, stop_kept: Optional[bool] = False, stop_price=None,
                   sides: str = "both") -> Screen:
    """A bot that a restart stopped. ``position``: open, flat or unknown (Nado did not answer).
    ``cancelled``: its orders are confirmed cancelled. ``side`` is needed when the position is open.
    ``stop_kept``: its stop order is still on Nado. None: that could not be read.
    ``sides`` (Delta Neutral only): both, bought or short, the ones still open. ``value`` is per side."""
    name = network_name(network)
    orders = say("Bot orders  cancelled") if cancelled else say("Bot orders  **not confirmed**")
    restarted = say("Nadobro restarted, and a restart never starts a bot for you.")
    first = say("Nadobro restarted, and a restart never starts a bot for you. "
                "To run a bot on {coin} again, close this first.", coin=coin)
    home = button("Home", HOME)
    check = _check(network, run)
    look = button("View position", position_action(network, coin))
    status = _needs_you(strategy)
    watch = say("**No bot is watching your {coin}** · {network}", coin=coin, network=name)

    if position == "flat" and cancelled:
        return Screen(
            page(block(say("**No {coin} position is open** · {network}", coin=coin, network=name),
                       _ended("restart", strategy)), sentences(restarted, say("Its orders are cancelled."))),
            keyboard([button("Set up again", _setup(strategy), BLUE), home]))
    if position == "flat":
        return Screen(
            page(block(say("**{coin} orders may still be open** · {network}", coin=coin, network=name), status),
                 quote(orders), sentences(say("If one of them fills, it opens a position that no bot is watching."), restarted)),
            keyboard([check], [_cancel(network, run), open_nado(network)], [home]))
    if position == "unknown":
        return Screen(
            page(block(say("**Your {coin} position may still be open** · {network}", coin=coin, network=name), status),
                 quote(say("Position  **not checked**"),
                       say("Stop loss  **still on Nado**") if stop_kept else None, orders),
                 sentences(restarted, say("Nado did not answer in time. Checking again is safe: it only reads."))),
            keyboard([check], [_close(strategy, coin, network, run), open_nado(network)], [home]))
    if position != "open":
        raise ValueError(f"unknown position state {position!r}")

    again = None if cancelled else _check(network, run, None)
    if strategy == "vol":
        return Screen(
            page(block(say("**You still hold {size} from this bot** · {network}", size=coins(size, coin), network=name),
                       status),
                 quote(say("Worth  **{value}**", value=worth(value)), orders),
                 sentences(restarted, say("You can sell the coins on Nado."))),
            keyboard([open_nado(network, BLUE)], [again], [button("Portfolio", PORTFOLIO), home]))
    if strategy == "dn":
        lone = sides != "both"
        held = {
            "both": say("Still open  **{coin} bought and {coin} short**, about {value} each", coin=coin, value=worth(value)),
            "bought": say("Still open  **{coin} bought**, about {value}", coin=coin, value=worth(value)),
            "short": say("Still open  **{coin} short**, about {value}", coin=coin, value=worth(value)),
        }[sides]
        close = button("Close position" if lone else "Close both sides", close_sides_action(network, run), RED)
        return Screen(
            page(block(watch, status), quote(held, say("Stop loss  **none**"), orders),
                 say("The other side is closed, so a price move now counts in full.") if lone else None, first),
            keyboard([close], [again], [button("Portfolio", PORTFOLIO), home]))

    held_now = {"size": coins(size, coin), "worth": worth(value)}
    held = (say("Still open  **{size}** long, {worth}", **held_now) if _is_long(side)
            else say("Still open  **{size}** short, {worth}", **held_now))
    if stop_kept is None:
        stop = say("Stop loss  **not confirmed**")
    elif not stop_kept:
        stop = say("Stop loss  **none**")
    elif stop_price is None:
        stop = say("Stop loss  **still on Nado**")
    else:
        stop = say("Stop loss  **{price}**, still on Nado", price=price(stop_price))
    close = _close(strategy, coin, network, run)
    rows = ([[close], [again], [look, home]] if stop_kept else
            [[button("Set a stop loss", exit_action(network, coin, "sl"), BLUE), close], [again], [look, home]])
    return Screen(page(block(watch, status), quote(held, stop, orders), first), keyboard(*rows))


# ── /stop_all ───────────────────────────────────────────────────

def stopping_all() -> Screen:
    return Screen(
        page(block(say("**Stopping all bots**"), _dot(WAITING, say("In progress · Mainnet and Testnet"))),
             say("Their positions close at the market price. The result comes to this chat.")),
        keyboard([button("Home", HOME)]),
    )


def _all_buttons(unsure: Sequence[StoppedBot], network: str):
    """One open position gets its own close button. With more, Portfolio is the way to each."""
    open_ = [b for b in unsure if not b.closed]
    close = None
    if len(open_) == 1 and open_[0].coin and open_[0].strategy not in ("vol", "dn"):
        close = button("Close position", close_action(open_[0].network, open_[0].coin, "all"), RED)
    nado = open_nado(unsure[0].network if unsure else network)
    return keyboard([button("Check again", CHECK_ALL, BLUE)], [close, nado],
                    [button("Portfolio", PORTFOLIO), button("Home", HOME)])


def _unsure(bot: StoppedBot) -> bool:
    return not (bot.closed and bot.cancelled)


def _bot_line(b: StoppedBot) -> Html:
    who = {"bot": _bot(b.strategy), "network": network_name(b.network)}
    if b.closed is False:
        return (say("{bot}, {network}  **stopped**, {coin} still open", coin=b.coin, **who) if b.coin
                else say("{bot}, {network}  **stopped**, a position is still open", **who))
    if b.closed is None:
        return (say("{bot}, {network}  **not confirmed**, {coin} may still be open", coin=b.coin, **who) if b.coin
                else say("{bot}, {network}  **not confirmed**, a position may still be open", **who))
    if not b.cancelled:
        return say("{bot}, {network}  **not confirmed**, orders may still be open", **who)
    if not b.held:
        return say("{bot}, {network}  **stopped**, no position open", **who)
    if b.strategy == "copy":
        return say("{bot}, {network}  **stopped**, its copies are closed", **who)
    return say("{bot}, {network}  **stopped**, position closed", **who)


def stop_all_result(*, bots: Sequence[StoppedBot], network: str, plans: Optional[str] = None,
                    own_positions: Optional[Sequence[tuple[str, str]]] = ()) -> Screen:
    """What /stop_all did, one line per bot. ``plans`` (typed plans): none, cancelled, unconfirmed, or None
    when they were not touched. ``own_positions``: (coin, side) on ``network``; None when not read."""
    unsure = [b for b in bots if _unsure(b)]
    ok = not unsure and plans != "unconfirmed"
    if not ok:
        head = say("**Not everything is confirmed stopped**")
    elif bots:
        head = say("**All bots stopped**")
    else:
        head = say("**No bot was running**")
    status = (_dot(STOPPED, say("Stopped · Mainnet and Testnet")) if ok
              else _dot(NEEDS_YOU, say("Needs you · Mainnet and Testnet")))
    lines = [_bot_line(b) for b in bots]
    if plans is not None:
        lines.append({"none": say("Typed plans  **none**"), "cancelled": say("Typed plans  **cancelled**"),
                      "unconfirmed": say("Typed plans  **not confirmed**")}[plans])
    if own_positions is None:
        own = say("Positions you opened yourself stay open.")
    elif own_positions:
        names = ", ".join(say("{ticker} long", ticker=c) if _is_long(s) else say("{ticker} short", ticker=c)
                          for c, s in own_positions)
        own = say("Your own positions stay open on {network}: **{positions}**.",
                  network=network_name(network), positions=Html(names))
    else:
        own = None
    return Screen(
        page(block(head, status), quote(*lines) if lines else None, own),
        keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]) if ok else _all_buttons(unsure, network),
    )
