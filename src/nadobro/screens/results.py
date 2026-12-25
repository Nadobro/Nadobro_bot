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
    BLUE, HISTORY, HOME, NEEDS_YOU, PORTFOLIO, RED, Html, Screen, address, block, button, cents, clock, close_action,
    close_sides_action, coins, exit_action, keyboard, loading, net, network_name, open_nado, page, plain,
    position_action, price, quote, say, signed, test_note, usd, word, worth,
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


def _red(line: Optional[str]) -> Optional[Html]:
    return _dot(NEEDS_YOU, line) if line else None


def _bold(line: Html) -> Html:
    return Html(f"<b>{line}</b>")


@dataclass(frozen=True)
class _Caption(Screen):
    """``bare``: the first line where no card is shown, with the fees the card would print."""

    bare: Optional[str] = None


def _after_fees(before_fees, fees) -> Optional[Decimal]:
    """From rounded cents, so the figure adds up with the ones printed on the card."""
    return None if before_fees is None or fees is None else cents(before_fees) - abs(cents(fees))


def _headline(before_fees, fees) -> tuple[Html, Html]:
    """The first line under a card, and the same line where there is no card."""
    if before_fees is None:
        return (say("**Result loading**"),) * 2
    if fees is None:
        return (say("**{result}** before fees", result=signed(before_fees)),) * 2
    result = signed(_after_fees(before_fees, fees))
    return (say("**{result}** after fees", result=result),
            say("**{result}** after {fees} in fees", result=result, fees=worth(fees)))


def _ended(ended: str, bot: str, stop_loss=None, take_profit=None) -> Html:
    """What ended and why, in one line. ``bot`` is the name of the run: "BTC Grid"."""
    if ended == "stop_loss" and stop_loss is not None:
        return say("{bot} stopped at your stop loss of {limit}", bot=bot, limit=usd(-abs(cents(stop_loss))))
    if ended == "take_profit" and take_profit is not None:
        return say("{bot} stopped at your take profit of {amount}", bot=bot, amount=signed(abs(cents(take_profit))))
    return {
        "user": say("{bot} stopped by you", bot=bot),
        "stop_loss": say("{bot} stopped at your stop loss", bot=bot),
        "take_profit": say("{bot} stopped at your take profit", bot=bot),
        "time_limit": say("{bot} reached its time limit", bot=bot),
        "target": say("{bot} reached its target", bot=bot),
        "liquidated": say("{bot} was liquidated by Nado", bot=bot),
        "near_liquidation": say("{bot} stopped close to liquidation", bot=bot),
        "safety_limit": say("{bot} stopped at its safety limit", bot=bot),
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
    }[ended]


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
    copied position. Without the picture the first line carries the fees."""
    rows = list(screen.keyboard.inline_keyboard) if screen.keyboard else []
    card = (_card(trade) if trade is not None else f"portfolio:share_pnl:copy:{int(copied)}" if copied is not None
            else f"portfolio:share_pnl:{int(run or 0)}")
    text, bare = screen.text, getattr(screen, "bare", None)
    if bare:
        _, gap, rest = text.partition("\n")
        text = f"{bare}{gap}{rest}"
    return replace(screen, text=text, keyboard=keyboard([button("See the card", card)], *rows))


# ── finished bots ───────────────────────────────────────────────

def bot_result(*, strategy: str, coin: str, network: str, run: int, before_fees, fees, ended: str,
               stop_loss=None, take_profit=None, held: bool = True, others: Sequence[str] = (),
               yours=None, unsure: bool = False) -> Screen:
    """A Market Maker run whose orders are cancelled and whose position is closed, both confirmed.
    ``before_fees`` is the PnL printed on the card. ``held``: it had a position when it stopped.
    ``others``: coins of the user's other open positions. ``yours``: the user's own part in this coin.
    ``unsure``: that part was left open because nobody could tell whether the bot opened it."""
    result = _after_fees(before_fees, fees)
    head, bare = _headline(before_fees, fees)
    buttons = _run_buttons(strategy, run, ended == "stop_loss" or (result is not None and result < 0))
    own = None
    if yours and unsure:
        own = block(_red(say("{size} is still open, Nadobro could not confirm that the bot opened it",
                             size=coins(yours, coin))),
                    say("All {coin} orders were cancelled, yours too.", coin=coin))
        buttons = keyboard([button("Portfolio", PORTFOLIO)], *buttons.inline_keyboard)
    elif yours:
        own = _red(say("Your own {size} position is still open. All {coin} orders were cancelled, yours too.",
                       size=coins(yours, coin), coin=coin))
    return _Caption(
        page(block(head, test_note(network), _ended(ended, _run(strategy, coin), stop_loss, take_profit),
                   _still_open(others)), own),
        buttons, bare=bare,
    )


def volume_result(*, coin: str, network: str, run: int, traded, before_fees, fees, ended: str = "target",
                  stop_loss=None, take_profit=None, own_orders: bool = False) -> Screen:
    """A Volume run that has sold everything it bought. The headline is what the volume cost.
    ``own_orders``: the user has orders of their own on this market, which were left alone."""
    result = _after_fees(before_fees, fees)
    volume = usd(traded, 0)
    bare = None
    if traded is None:
        head, bare = _headline(before_fees, fees)
    elif result is None:
        head = say("**{volume} traded, cost loading**", volume=volume)
    elif result > 0:
        head = say("**{volume} traded, {result} after fees**", volume=volume, result=signed(result))
    else:
        head = say("**{volume} traded for {cost}**", volume=volume, cost=usd(-result))
    return _Caption(
        block(head, test_note(network), _ended(ended, _run("vol", coin), stop_loss, take_profit),
              say("Your own {coin} orders stay on Nado.", coin=coin) if own_orders else None),
        _run_buttons("vol", run, ended == "stop_loss"), bare=bare,
    )


def delta_neutral_result(*, coin: str, network: str, run: int, before_fees, fees, funding,
                         ended: str = "time_limit", stop_loss=None, take_profit=None) -> Screen:
    """Both sides are closed. ``before_fees`` is price PnL plus ``funding``; the card of this bot
    prints the result after fees."""
    result = _after_fees(before_fees, fees)
    head, bare = _headline(before_fees, fees)
    return _Caption(
        block(head, test_note(network),
              say("{ended}, funding {amount}", ended=_ended(ended, _run("dn", coin), stop_loss, take_profit),
                  amount=signed(funding))),
        _run_buttons("dn", run, result is not None and result < 0), bare=bare,
    )


def nothing_traded(*, strategy: str, coin: str, network: str, ended: str) -> Screen:
    """A run that ended before any order filled. No card: there is no result to show."""
    return Screen(
        block(say("**Nothing was traded**"), test_note(network), _ended(ended, _run(strategy, coin))),
        keyboard([button("Set up again", _setup(strategy)), button("Home", HOME)]),
    )


def wallet_unlinked(*, strategy: str, network: str, wallet: str, coin_names: Sequence[str] = ()) -> Screen:
    """The bot ended because its wallet is not the linked one any more: nothing could be closed."""
    short = address(wallet)
    names = ", ".join(dict.fromkeys(coin_names))
    check = (say("Open Nado with {wallet} and check {coins}", wallet=short, coins=names) if names else
             say("Open Nado with {wallet} and check what is open", wallet=short))
    return Screen(
        block(_bold(_ended("wallet", _bot(strategy))), test_note(network),
              _red(say("Nothing was closed or cancelled")), check),
        keyboard([open_nado(network, BLUE)], [button("Home", HOME)]),
    )


# ── finished trades ─────────────────────────────────────────────

def _is_long(side: str) -> bool:
    return {"long": True, "short": False}[str(side).lower()]


def _position(coin: str, side: str) -> Html:
    return say("{ticker} long", ticker=coin) if _is_long(side) else say("{ticker} short", ticker=coin)


def trade_result(*, coin: str, side: str, network: str, before_fees, fees, closed_by: str = "you",
                 stop_loss_cancelled: bool = False, take_profit_cancelled: bool = False) -> Screen:
    """A trade of the user's own that is closed. The caption does not list the exits that were cancelled."""
    position = _position(coin, side)
    what = {"you": say("{coin} long closed", coin=coin) if _is_long(side) else say("{coin} short closed", coin=coin),
            "stop_loss": say("{position} closed at your stop loss", position=position),
            "take_profit": say("{position} closed at your take profit", position=position),
            "liquidated": say("{position} liquidated by Nado", position=position)}[closed_by]
    head, bare = _headline(before_fees, fees)
    return _Caption(
        block(head, test_note(network), what),
        keyboard([button("History", HISTORY), button("Trade", TRADE)], [button("Home", HOME)]), bare=bare,
    )


def copy_result(*, coin: str, trader: str, network: str, before_fees, fees, closed_by: str = "trader",
                copying: bool = True) -> Screen:
    """A copied position that is closed. ``closed_by``: trader, trader_mostly (the rest was too small to
    keep), trade_stop_loss or trade_take_profit (of this position), nado."""
    who = address(trader)
    why = {"trader": say("{trader} closed {coin}, so yours closed too.", trader=who, coin=coin),
           "trader_mostly": say("{trader} closed almost all of their {coin}, so yours closed too.", trader=who, coin=coin),
           "trade_stop_loss": say("{coin} copy of {trader} closed at its stop loss", coin=coin, trader=who),
           "trade_take_profit": say("{coin} copy of {trader} closed at its take profit", coin=coin, trader=who),
           "nado": say("{coin} copy of {trader} closed on Nado", coin=coin, trader=who)}[closed_by]
    head, bare = _headline(before_fees, fees)
    return _Caption(
        block(head, test_note(network), why),
        keyboard([button("Copy trading", COPY), button("History", HISTORY)], [button("Home", HOME)]), bare=bare,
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
    first = closed_at if opened_at is None else opened_at
    when = clock if first is not None and now - first < _DAY else _dated
    head, bare = _headline(before_fees, fees)
    return _Caption(
        block(head, test_note(network),
              say("{what}, {opened} to {closed}", what=_position(coin, side), opened=when(opened_at),
                  closed=when(closed_at))),
        keyboard([button("Newer", _card(newer)) if newer is not None else None,
                  button("Older", _card(older)) if older is not None else None],
                 [button("Close this card", HIDE)]), bare=bare,
    )


def run_card(*, strategy: str, coin: str, network: str, run: int, before_fees, fees, started_at, stopped_at, now,
             ended: Optional[str] = None) -> Screen:
    """A bot run opened from History. ``ended`` None: it still runs, or its ending has no wording."""
    when = clock if started_at is not None and now - started_at < _DAY else _dated
    title = run_title(strategy, coin)
    what = _ended(ended, title) if ended else title
    head, bare = _headline(before_fees, fees)
    return _Caption(
        block(head, test_note(network),
              say("{what}, started {opened}", what=what, opened=when(started_at)) if stopped_at is None else
              say("{what}, {opened} to {closed}", what=what, opened=when(started_at), closed=when(stopped_at))),
        keyboard([button("Trades", _trades(run))], [button("Close this card", HIDE)]), bare=bare,
    )


# ── endings that need the user ──────────────────────────────────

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
    both = bool(bought and short)
    amounts = f"{plain(bought)}:{plain(short)}"
    return Screen(
        page(block(say("**Close both sides of your {coin} Delta Neutral?**", coin=coin) if both else
                   say("**Close the open side of your {coin} Delta Neutral?**", coin=coin), test_note(network)),
             quote(say("Sells  {size}, about {value}", size=coins(bought, coin), value=worth(bought_value))
                   if bought else None,
                   say("Closes the short of  {size}, about {value}", size=coins(short, coin), value=worth(short_value))
                   if short else None),
             say("Both close at the market price.") if both else say("It closes at the market price.")),
        keyboard([button("Close both now" if both else "Close now", f"x:res:bothok:{net(network)}:{int(run)}:{amounts}", RED)],
                 [_check(network, run, None)], [button("Home", HOME)]),
    )


def closing_both(*, coin: str, network: str, both: bool = True) -> Screen:
    return Screen(
        block(say("**Closing both sides of your {coin} Delta Neutral**", coin=coin) if both else
              say("**Closing the open side of your {coin} Delta Neutral**", coin=coin), test_note(network)),
        keyboard([button("Home", HOME)]),
    )


def _check(network: str, run: int, color: str | None = BLUE):
    return button("Check again", f"x:res:check:{net(network)}:{int(run)}", color)


def _cancel(network: str, run: int):
    return button("Cancel its orders", f"x:res:cancel:{net(network)}:{int(run)}", RED)


def _orders_left(coin: str, cancelled: Optional[bool]) -> Optional[Html]:
    """Without a dot: the caller makes it the headline or a red line."""
    if cancelled:
        return None
    return (say("{coin} orders may still be open", coin=coin) if cancelled is None
            else say("{coin} orders are still open", coin=coin))


def _open_first(network: str, ended: Html, *open_now: Optional[Html]) -> Html:
    """The worst thing that is open or not confirmed is the news, in bold. Then what stopped, in plain
    words, then every other open thing in red. A bot that stopped is never the headline over one."""
    first, *rest = [line for line in open_now if line]
    return block(_bold(first), test_note(network), ended, *map(_red, rest))


def stop_unconfirmed(*, strategy: str, coin: str, network: str, run: int, size=None, closed: Optional[bool],
                     cancelled: Optional[bool], ended: str = "user", result=None) -> Screen:
    """A stop that is not finished. ``closed`` and ``cancelled``: True, False or None (Nado did not say).
    ``result`` is the estimate after fees and is shown only when the bot stopped by itself."""
    if closed and cancelled:
        raise ValueError("everything is confirmed: show the result instead")
    name = run_title(strategy, coin)
    try:
        head = _ended(ended, name)
    except KeyError:
        head = say("{bot} has stopped", bot=name)
    amount = coins(size, coin) if size else None
    if closed:
        left = None
    elif closed is None:
        left = (say("{size} may still be open", size=amount) if amount
                else say("Your {coin} position may still be open", coin=coin))
    else:
        left = (say("{size} is still open", size=amount) if amount
                else say("Your {coin} position is still open", coin=coin))
    estimate = None
    if ended in ("stop_loss", "take_profit", "time_limit", "near_liquidation", "target"):
        estimate = (say("Result  {state}", state=loading()) if result is None
                    else say("Result  about {result} after fees", result=signed(result)))
    unread = closed is None or cancelled is None
    # Closing goes through a review that also cancels. Volume has no such button here.
    only_orders = closed or (strategy == "vol" and cancelled is False)
    act = _cancel(network, run) if only_orders else _close(strategy, coin, network, run)
    return Screen(
        page(_open_first(network, head, left, _orders_left(coin, cancelled)), estimate),
        keyboard([_check(network, run) if unread else None], [act, open_nado(network)], [button("Home", HOME)]),
    )


def restart_notice(*, strategy: str, coin: str, network: str, run: int, position: str, cancelled: bool,
                   side: Optional[str] = None, size=None, value=None, stop_kept: Optional[bool] = False, stop_price=None,
                   sides: str = "both") -> Screen:
    """A bot that a restart stopped. ``position``: open, flat or unknown (Nado did not answer).
    ``cancelled``: its orders are confirmed cancelled. ``side`` is needed when the position is open.
    ``stop_kept``: its stop order is still on Nado. None: that could not be read.
    ``sides`` (Delta Neutral only): both, bought or short, the ones still open. ``value`` is per side."""
    ended = _ended("restart", run_title(strategy, coin))
    orders = _orders_left(coin, None if not cancelled else True)
    home = button("Home", HOME)
    check = _check(network, run)
    look = button("View position", position_action(network, coin))
    no_stop = _red(say("No stop loss"))

    if position == "flat" and cancelled:
        return Screen(block(_bold(ended), test_note(network), say("No {coin} position is open", coin=coin)),
                      keyboard([button("Set up again", _setup(strategy), BLUE), home]))
    if position == "flat":
        return Screen(_open_first(network, ended, orders),
                      keyboard([check], [_cancel(network, run), open_nado(network)], [home]))
    if position == "unknown":
        return Screen(
            block(_open_first(network, ended, say("Your {coin} position may still be open", coin=coin), orders),
                  say("Stop loss  still on Nado") if stop_kept else None),
            keyboard([check], [_close(strategy, coin, network, run), open_nado(network)], [home]))
    if position != "open":
        raise ValueError(f"unknown position state {position!r}")

    again = None if cancelled else _check(network, run, None)
    if strategy == "vol":
        return Screen(
            _open_first(network, ended,
                        say("You still hold {size}, worth {value}", size=coins(size, coin), value=worth(value)), orders),
            keyboard([open_nado(network, BLUE)], [again], [button("Portfolio", PORTFOLIO), home]))
    if strategy == "dn":
        lone = sides != "both"
        held = {
            "both": say("{coin} bought and {coin} short are still open, about {value} each", coin=coin,
                        value=worth(value)),
            "bought": say("{coin} bought is still open, about {value}", coin=coin, value=worth(value)),
            "short": say("{coin} short is still open, about {value}", coin=coin, value=worth(value)),
        }[sides]
        close = button("Close position" if lone else "Close both sides", close_sides_action(network, run), RED)
        return Screen(
            block(_open_first(network, ended, held, orders), say("The other side is closed.") if lone else None,
                  no_stop),
            keyboard([close], [again], [button("Portfolio", PORTFOLIO), home]))

    held_now = {"size": coins(size, coin), "value": worth(value)}
    held = (say("{size} long is still open, about {value}", **held_now) if _is_long(side)
            else say("{size} short is still open, about {value}", **held_now))
    if stop_kept is None:
        stop = _red(say("Stop loss  not confirmed"))
    elif not stop_kept:
        stop = no_stop
    elif stop_price is None:
        stop = say("Stop loss  still on Nado")
    else:
        stop = say("Stop loss  {price}, still on Nado", price=price(stop_price))
    close = _close(strategy, coin, network, run)
    rows = ([[close], [again], [look, home]] if stop_kept else
            [[button("Set a stop loss", exit_action(network, coin, "sl"), BLUE), close], [again], [look, home]])
    return Screen(block(_open_first(network, ended, held, orders), stop), keyboard(*rows))


# ── /stop_all ───────────────────────────────────────────────────
# The one place that names both networks: it stops the bots of both at once.

def stopping_all() -> Screen:
    return Screen(say("**Stopping all bots on Mainnet and Testnet**"), keyboard([button("Home", HOME)]))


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
        return _red(say("{bot}, {network}  stopped, {coin} still open", coin=b.coin, **who) if b.coin
                    else say("{bot}, {network}  stopped, a position is still open", **who))
    if b.closed is None:
        return _red(say("{bot}, {network}  not confirmed, {coin} may still be open", coin=b.coin, **who) if b.coin
                    else say("{bot}, {network}  not confirmed, a position may still be open", **who))
    if not b.cancelled:
        return _red(say("{bot}, {network}  not confirmed, orders may still be open", **who))
    if not b.held:
        return say("{bot}, {network}  stopped, no position open", **who)
    if b.strategy == "copy":
        return say("{bot}, {network}  stopped, its copies are closed", **who)
    return say("{bot}, {network}  stopped, position closed", **who)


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
    lines = [_bot_line(b) for b in bots]
    if plans is not None:
        lines.append({"none": say("Typed plans  none"), "cancelled": say("Typed plans  cancelled"),
                      "unconfirmed": _red(say("Typed plans  not confirmed"))}[plans])
    if own_positions is None:
        own = say("Positions you opened yourself stay open.")
    elif own_positions:
        own = say("Your own positions stay open on {network}: {positions}.", network=network_name(network),
                  positions=Html(", ".join(_position(c, s) for c, s in own_positions)))
    else:
        own = None
    return Screen(
        block(head, *lines, own),
        keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]) if ok else _all_buttons(unsure, network),
    )
