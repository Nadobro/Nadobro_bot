"""Home, the running bot and stopping it. Figures in, a Screen out; nothing is read here.

Every figure may be ``None`` (not known yet). A stop loss of ``0`` means there is none.
``n`` is the network of the card, "m" or "t". A tap on another network than ``n`` must be refused
or shown again, never carried out on the network the user is on now.

Callbacks that are new, and what each must do:

  x:run:stop:<n>                    show ``stop_review``. Reads saved figures only, stops nothing.
  x:run:stopnow:<n>:<run>:<size>    show ``stopping`` at once, then stop run <run> on <n> as a background
                                    job. Another run or network: stop nothing, show the review again.
                                    <size> is what the review showed ("?" = not known). If only the size
                                    differs, stop anyway and log it: Stop is never refused for age.
  x:run:sl:<n>:<run>                the stop loss page of the running bot.
  x:home:issue:<n>                  the message behind the first red line of Home on <n>. Changes nothing.
  x:home:more                       the More page (shared with start.py and portfolio.py).

From kit.py: x:tr:pos and x:tr:exit (a position of the user's own and its stop loss page, trade.py) and
x:mm (the Market Maker start card).

Callbacks used as they are today: nav:main, nav:refresh, nav:trade, nav:strategy_hub, portfolio:view,
portfolio:orders, strategy:status (the bot card), mm:fills (its trades), copy:dashboard.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Iterable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.nadobro.screens import kit
from src.nadobro.screens.kit import (
    HOME, MARKET_MAKER, MORE, ORDERS, OTHER_BOTS, PORTFOLIO, Html, Screen, button, exit_action, position_action, say,
    sentences,
)

REFRESH_HOME, TRADE = "nav:refresh", "nav:trade"
BOT, BOT_TRADES, COPIES = kit.OPEN_BOT, "mm:fills", "copy:dashboard"

OLD_AFTER = 120  # seconds; older figures are shown with the time they are from
MOST_POSITIONS = 8

# Run.state
RUNNING, WAITING, STARTING, STOPPING = "running", "waiting", "starting", "stopping"
# Alert.kind
STOP_OPEN, UNWATCHED, COPY_PAUSED = "stop", "restart", "copy"


@dataclass(frozen=True)
class Run:
    """One bot run. ``size`` is what the bot itself holds: below zero for a short, 0 for nothing."""

    bot: str
    coin: str
    mode: str = ""
    run_id: int = 0
    state: str = RUNNING
    result: Optional[float] = None      # after fees
    stop_loss: Optional[float] = None   # dollars; 0 = no stop loss
    stop_pct: Optional[float] = None    # percent of margin, for the button
    size: Optional[float] = None
    value: Optional[float] = None       # dollars of ``size``
    orders: Optional[int] = None
    volume: Optional[float] = None
    fees: Optional[float] = None
    seconds: Optional[float] = None     # how long it has been in this state
    take_profit: Optional[float] = None  # dollars; None or 0: there is none, or it is not known
    time_limit: Optional[float] = None  # seconds; the same

    @property
    def setup(self) -> str:
        return f"{self.coin} {self.mode}".strip()


@dataclass(frozen=True)
class CopyRun:
    trader: str
    result: Optional[float] = None
    stop_loss: Optional[float] = None


@dataclass(frozen=True)
class Position:
    """A position of the user's own, without the part a bot holds."""

    coin: str
    long: bool
    result: Optional[float] = None      # before fees
    has_stop: Optional[bool] = None     # None = not checked, on Nadobro and on Nado


@dataclass(frozen=True)
class Alert:
    """Something only the user can settle."""

    kind: str
    bot: str = ""
    coin: str = ""
    size: Optional[float] = None        # 0 = the position is closed, orders may be left
    value: Optional[float] = None
    copies: Optional[int] = None
    has_stop: Optional[bool] = None     # of the paused copies; None = not known


# ── callbacks ───────────────────────────────────────────────────

def ask_stop(network: str) -> str:
    return f"x:run:stop:{kit.net(network)}"


def stop_now(network: str, run: Run) -> str:
    return f"x:run:stopnow:{kit.net(network)}:{run.run_id}:{kit.plain(run.size)}"


def bot_stop_loss(network: str, run: Run) -> str:
    return f"x:run:sl:{kit.net(network)}:{run.run_id}"


def issue(network: str) -> str:
    return f"x:home:issue:{kit.net(network)}"


# ── small parts ─────────────────────────────────────────────────

def _as_is(text: str) -> Html:
    return Html(html.escape(text, quote=False))


def _is_old(updated_at: Optional[float], now: float) -> bool:
    return updated_at is None or now - updated_at > OLD_AFTER


def _limit(stop_loss) -> str:
    return kit.usd(-abs(kit._dec(stop_loss)))


def _old_line(updated_at: Optional[float]) -> Html:
    if updated_at is None:
        return say("🟡 Waiting for Nado. The figures are not here yet.")
    return say("🟡 Waiting for Nado. These figures are from {time}.", time=kit.clock(updated_at))


def _stop_fact(result, stop_loss) -> Html:
    """The stop loss as one line of a block of facts."""
    if stop_loss is None:
        return say("Stop loss loading")
    if not stop_loss:
        return say("**No stop loss**")
    if result is None:
        return say("Stop loss {limit}, distance loading", limit=_limit(stop_loss))
    away = kit.left_to_stop(result, stop_loss)
    if not away:
        return say("Stop loss {limit} is reached.", limit=_limit(stop_loss))
    if away < 0:
        return say("Stop loss {limit} is reached, now **{over}** past it",
                   limit=_limit(stop_loss), over=kit.usd(-away))
    return say("Stop loss {limit}, about **{away}** away", limit=_limit(stop_loss), away=kit.usd(away))


def _stop_drawing(run: Run, *, old: bool = False) -> Html:
    """The distance to the stop loss, drawn and in words."""
    if run.stop_loss is None:
        words = say("Stop loss loading.")
    elif not run.stop_loss:
        words = say("No stop loss. A loss does not stop this bot.")
    elif old:
        words = say("Stop loss {limit}. The bot may not be able to close until Nado answers.",
                    limit=_limit(run.stop_loss))
    elif run.result is None:
        words = say("Stop loss {limit}, distance loading.", limit=_limit(run.stop_loss))
    else:
        away = kit.left_to_stop(run.result, run.stop_loss)
        words = (say("Stop loss {limit}, about **{away}** away.", limit=_limit(run.stop_loss), away=kit.usd(away))
                 if away > 0 else
                 say("Stop loss {limit} is reached.", limit=_limit(run.stop_loss)) if not away else
                 say("Stop loss {limit} is reached, now **{over}** past it.",
                     limit=_limit(run.stop_loss), over=kit.usd(-away)))
    return kit.block(kit.stop_line(run.result, run.stop_loss), words)


def _holding(run: Run) -> Html:
    if run.size is None:
        return say("Holding  **loading**")
    if not run.size:
        return say("Holding  **nothing**")
    size, value = kit.coins(run.size, run.coin), kit.worth(run.value)
    if run.size > 0:
        return say("Holding  **{size}** long, {value}", size=size, value=value)
    return say("Holding  **{size}** short, {value}", size=size, value=value)


def _open_orders(run: Run) -> Html:
    return say("Open orders  **{orders}**", orders=kit.loading() if run.orders is None else run.orders)


def _volume(run: Run) -> Html:
    volume = kit.usd(run.volume, 0 if run.volume is not None and run.volume >= 100 else 2)
    return say("Volume  **{volume}**, fees {fees}", volume=volume, fees=kit.usd(run.fees))


def _other_ends(run: Run) -> list[Html]:
    """What else ends the run, as far as the user set it."""
    return [line for line in (
        run.take_profit and say("Take profit  **{profit}**", profit=kit.signed(run.take_profit)),
        run.time_limit and say("Time limit  **{limit}**", limit=kit.lasted(run.time_limit)),
    ) if line]


def _result_line(run: Run) -> Html:
    if run.result is None:
        return say("**Result loading** · {setup}", setup=run.setup)
    return say("**{pnl} after fees** · {setup}", pnl=kit.signed(run.result), setup=run.setup)


def _run_buttons(run: Run, network: str, *first_rows) -> InlineKeyboardMarkup:
    to_stop_loss = bot_stop_loss(network, run)
    if run.stop_loss is not None and not run.stop_loss:
        stop_loss = button("Set a stop loss", to_stop_loss)
    else:
        value = (kit.loading() if run.stop_loss is None else kit.percent(run.stop_pct)
                 if run.stop_pct is not None else kit.dollars(abs(run.stop_loss)))
        stop_loss = button("Stop loss: {value}", to_stop_loss, value=value)
    return kit.keyboard(
        *first_rows,
        [stop_loss, button("Trades", BOT_TRADES)],
        [button("Stop bot", ask_stop(network), kit.RED)],
        [button("Refresh", BOT), button("Home", HOME)],
    )


# ── the bot ─────────────────────────────────────────────────────

def running(run: Run, *, network: str, updated_at: Optional[float], now: float) -> Screen:
    """The bot at work. With figures older than two minutes it says so and names their time."""
    net = kit.network_name(network)
    if _is_old(updated_at, now):
        return _nado_silent(run, network, updated_at)
    since = (say("🟢 Running · {network}", network=net) if run.seconds is None else
             say("🟢 Running for {time} · {network}", time=kit.lasted(run.seconds), network=net))
    return Screen(
        kit.page(
            kit.block(_result_line(run), since),
            _stop_drawing(run),
            kit.quote(*_other_ends(run), _holding(run), _open_orders(run), _volume(run)),
            kit.updated(updated_at),
        ),
        _run_buttons(run, network),
    )


def _nado_silent(run: Run, network: str, updated_at: Optional[float]) -> Screen:
    from_when = (say("{bot} is on. The figures are not here yet.", bot=run.bot) if updated_at is None else
                 say("{bot} is on. These figures are from {time}.", bot=run.bot, time=kit.clock(updated_at)))
    return Screen(
        kit.page(
            kit.block(_result_line(run),
                      say("🟡 Waiting for Nado · {network}", network=kit.network_name(network)),
                      from_when),
            _stop_drawing(run, old=True),
            kit.quote(*_other_ends(run), _holding(run), _open_orders(run)),
        ),
        _run_buttons(run, network),
    )


# Holds that do not end until the user does something.
_NEEDS_USER = {"venue_foreign_position", "venue_min_notional", "stop_budget_too_tight", "venue_position_changed"}


def _why_waiting(run: Run, reason: str) -> tuple[Html, Html]:
    """Headline and explanation for the engine's own ``mm_gate_reason``."""
    coin, mode = run.coin, run.mode or run.bot
    if reason == "revgrid_chop":
        head = say("**No trend, so no new orders**") if run.size else say("**No trend, so no orders yet**")
        if mode == "Reverse Grid":
            return head, say("{mode} places orders only when {coin} moves clearly in one direction. "
                             "Until then it waits, and nothing needs fixing.", mode=mode, coin=coin)
        return head, say("{mode} is set for a trend now, and {coin} does not move clearly in one direction. "
                         "Until it does, it waits, and nothing needs fixing.", mode=mode, coin=coin)
    if reason in ("trending_up", "trending_down", "breakout", "expansion"):
        head = {
            "trending_up": lambda: say("**{coin} is rising, so no new orders**", coin=coin),
            "trending_down": lambda: say("**{coin} is falling, so no new orders**", coin=coin),
            "breakout": lambda: say("**{coin} left its range, so no new orders**", coin=coin),
            "expansion": lambda: say("**{coin} swings too widely, so no new orders**", coin=coin),
        }[reason]()
        return head, say("{mode} places new orders only when the price moves sideways. "
                         "Until then it waits, and nothing needs fixing.", mode=mode)
    if reason == "venue_unreadable":
        return (say("**Nado is not answering, so no new orders**"),
                say("The bot goes on by itself when Nado answers."))
    if reason == "venue_residual":
        return (say("**Closing a leftover {coin} position first**", coin=coin),
                say("It is left from before {mode} changed direction. New orders follow when it is closed.", mode=mode))
    if reason == "venue_foreign_position":
        return (say("**Another {coin} position is open, so no orders**", coin=coin),
                say("Nado keeps one {coin} position per account, and this run did not open the one that is there. "
                    "Close it, or stop the bot and choose another market.", coin=coin))
    if reason == "venue_min_notional":
        return (say("**Its orders are too small for Nado**"),
                say("Stop the bot, then start it again with more margin, more leverage or fewer orders."))
    if reason == "stop_budget_too_tight":
        return (say("**The stop loss is too close, so no orders**"),
                say("Fees alone would reach it. Set a larger stop loss, or start again with more margin."))
    if reason == "venue_position_changed":
        return (say("**The {coin} position was changed outside the bot**", coin=coin),
                say("The bot now places only orders that make its own position smaller. "
                    "To trade both ways again, stop it and start it again."))
    if reason == "venue_rejected_triggers":
        return (say("**Nado is not accepting its {coin} orders**", coin=coin),
                say("The bot keeps trying. If this does not change, stop it and choose another market."))
    if reason == "venue_cancel_pending":
        return (say("**Old {coin} orders are not cancelled yet**", coin=coin),
                say("New orders follow when Nado confirms that the old ones are gone."))
    return say("**No new orders right now**"), say("The reason is not here yet. Refresh in a minute.")


def waiting(run: Run, reason: str, *, network: str, updated_at: Optional[float], now: float) -> Screen:
    """The bot is on but places no new orders. ``reason`` is the engine's ``mm_gate_reason``."""
    if _is_old(updated_at, now):
        return _nado_silent(run, network, updated_at)
    net, needs_user = kit.network_name(network), reason in _NEEDS_USER
    head, why = _why_waiting(run, reason)
    if run.seconds is None:
        status = (say("🔴 Needs you · Waiting · {network}", network=net) if needs_user else
                  say("🟡 Waiting · {network}", network=net))
    else:
        time = kit.lasted(run.seconds)
        status = (say("🔴 Needs you · Waiting for {time} · {network}", time=time, network=net) if needs_user else
                  say("🟡 Waiting for {time} · {network}", time=time, network=net))
    pnl = kit.signed(run.result)
    if run.stop_loss is None:
        facts = say("**{pnl}** after fees, stop loss loading", pnl=pnl)
    elif not run.stop_loss:
        facts = say("**{pnl}** after fees, no stop loss", pnl=pnl)
    else:
        facts = say("**{pnl}** after fees, stop loss {limit}", pnl=pnl, limit=_limit(run.stop_loss))
    exposed = bool(run.size) or bool(run.result)
    first = [button("View position", position_action(network, run.coin), kit.BLUE)] \
        if reason == "venue_foreign_position" else []
    return Screen(
        kit.page(
            kit.block(head, _as_is(run.setup), status),
            _stop_drawing(run) if exposed else None,
            kit.quote(facts, *_other_ends(run), _holding(run)),
            why,
            kit.updated(updated_at),
        ),
        _run_buttons(run, network, first),
    )


def starting(run: Run, *, network: str) -> Screen:
    """Right after the green button, until Nado confirms."""
    return Screen(
        kit.page(
            kit.block(say("**Placing the first orders** · {network}", network=kit.network_name(network)),
                      say("🟡 {bot} starting · {setup}", bot=run.bot, setup=run.setup)),
            say("This message shows the bot as soon as Nado confirms. You can leave now."),
        ),
        kit.keyboard([button("Home", HOME)]),
    )


# start_refused reasons
POSITION_OPEN, ORDERS_OPEN, BOT_RUNNING = "position_open", "orders_open", "bot_running"
START_IN_PROGRESS, RESTARTING, NADO_SILENT, PAUSED = "in_progress", "restarting", "nado_silent", "paused"


def start_refused(run: Run, reason: str, *, network: str, setup: str, detail: str = "",
                  running_bot: str = "") -> Screen:
    """Nothing was sent. ``setup`` is the callback of this bot's start card. An unlisted ``reason`` needs
    ``detail``: one or two sentences already in the user's language."""
    coin = run.coin
    retry = button("Try the start again", setup, kit.BLUE)
    if reason == POSITION_OPEN:
        why = say("A {coin} position is already open. Nado keeps one {coin} position per account, "
                  "so the bot would trade on top of it.", coin=coin)
        fix = button("View position", position_action(network, coin), kit.BLUE)
    elif reason == ORDERS_OPEN:
        why = say("There are open {coin} orders on your account. Cancel them first.", coin=coin)
        fix = button("See open orders", ORDERS, kit.BLUE)
    elif reason == BOT_RUNNING:
        why = say("{bot} is still running. One bot at a time.", bot=running_bot or run.bot)
        fix = button("Open bot", BOT, kit.BLUE)
    elif reason == START_IN_PROGRESS:
        why = say("Another start is still in progress.")
        fix = button("Open bot", BOT, kit.BLUE)
    elif reason == RESTARTING:
        why, fix = say("Nadobro is restarting. Try again in a minute."), retry
    elif reason == NADO_SILENT:
        why, fix = say("Nado did not answer, so your balance and positions could not be checked."), retry
    elif reason == PAUSED:
        why, fix = say("Nadobro has paused new trades for everyone."), retry
    else:
        why = _as_is(detail) if detail else say("The reason is not known. Check your setup and try again.")
        fix = None
    last = [button("Change", setup), button("Home", HOME)] if fix is not retry else [button("Home", HOME)]
    return Screen(
        kit.page(
            kit.block(say("**Nothing was started** · {network}", network=kit.network_name(network)),
                      _as_is(f"{run.bot} · {run.setup}")),
            why,
        ),
        kit.keyboard([fix], last),
    )


def not_read() -> Screen:
    """Nadobro could not read its own records, so nothing may be said about a bot."""
    return Screen(
        kit.page(
            say("**Your account could not be read**"),
            say("It is not known now whether a bot is running. Nothing was changed."),
        ),
        kit.keyboard([button("Refresh", REFRESH_HOME)]),
    )


def still_running(run: Run, *, network: str) -> Screen:
    """The stop function failed before it did anything."""
    return Screen(
        kit.page(
            kit.block(say("**{bot} is still running** · {network}", bot=run.bot, network=kit.network_name(network)),
                      _as_is(run.setup)),
            say("The stop did not go through. Nothing was cancelled or closed. Try again."),
        ),
        kit.keyboard([button("Stop bot", ask_stop(network), kit.RED)],
                     [button("Refresh", BOT), button("Home", HOME)]),
    )


def stop_all_unread() -> Screen:
    """/stop_all ran, but Nadobro could not read its records to say what it did."""
    return Screen(
        kit.page(
            kit.block(say("**It is not confirmed that your bots have stopped**"),
                      Html(f"{kit.NEEDS_YOU} {say('Needs you · Mainnet and Testnet')}")),
            say("Your account could not be read. Check your positions, or send /stop_all again."),
        ),
        kit.keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]),
    )


# ── stopping ────────────────────────────────────────────────────

def _others_stay(coins: tuple[str, ...]) -> Optional[Html]:
    if not coins:
        return None
    if len(coins) == 1:
        return say("Your {coin} position stays open.", coin=coins[0])
    if len(coins) == 2:
        return say("Your {first} and {second} positions stay open.", first=coins[0], second=coins[1])
    return say("Your other positions stay open: {coins}.", coins=", ".join(coins))


def stop_review(run: Run, *, network: str, end_result: Optional[float], others: Iterable[str] = (),
                own_size: Optional[float] = 0, own_orders: Optional[bool] = None,
                updated_at: Optional[float], now: float) -> Screen:
    """``end_result`` is the result after the closing fees. ``others`` are the user's own markets besides
    this one. ``own_size`` is what the user holds on this market. A stop cancels every order on the market
    (Volume only its own), so ``own_orders`` says whether some of them are the user's; when it is not
    given, a position of the user's own counts as yes."""
    coin = run.coin
    title = say("**Stop {bot}?** · {network}", bot=run.bot, network=kit.network_name(network))
    yours_too = bool(own_size) if own_orders is None else own_orders
    cancels = (say("Cancels  all {coin} orders, **yours too**", coin=coin) if yours_too else
               say("Cancels  all its {coin} orders", coin=coin))
    stays = None
    if own_size:
        size = kit.coins(own_size, coin)
        stays = (say("Stays open  your **{size}** long", size=size) if own_size > 0 else
                 say("Stays open  your **{size}** short", size=size))
    orders_again = say("If your {coin} position had a stop order on Nado, set it again afterwards.", coin=coin) \
        if own_size and yours_too else None
    others_stay = _others_stay(tuple(others))
    keyboard = kit.keyboard(
        [button("Stop and close", stop_now(network, run), kit.RED)],
        [button("Keep running", BOT)],
    )

    if updated_at is None or run.size is None:
        return Screen(
            kit.page(
                title,
                kit.quote(cancels, say("Closes  all the {coin} it holds", coin=coin), stays),
                sentences(
                    say("Nado is not answering, so the size and the result are not known. The bot stops at once. "
                        "If its position cannot be closed, you get a message here."),
                    orders_again, others_stay),
            ),
            keyboard,
        )

    if run.size:
        closes = say("Closes  **{held}**, about {value}", held=kit.coins(run.size, coin), value=kit.worth(run.value))
        ends = say("You end at  about **{pnl}** after fees", pnl=kit.signed(end_result))
        price = say("It closes at the market price, so the last cents can move.")
    else:
        closes, price = say("Closes  **nothing**, it holds no {coin}", coin=coin), None
        ends = say("You end at  **{pnl}** after fees", pnl=kit.signed(end_result))
    return Screen(
        kit.page(
            title,
            kit.quote(cancels, closes, stays, ends),
            sentences(price, orders_again, others_stay),
            _old_line(updated_at) if _is_old(updated_at, now) else kit.updated(updated_at),
        ),
        keyboard,
    )


def stopping(run: Run, *, network: str) -> Screen:
    """Right after the red button, until Nado confirms."""
    net = kit.network_name(network)
    if run.size is None:
        head = say("**Stopping {bot}** · {network}", bot=run.bot, network=net)
        what = say("Its orders are cancelled first, then any position it holds is closed. "
                   "Your result comes to this chat when Nado confirms. You can leave now.")
    elif run.size:
        head = say("**Closing {size}** · {network}", size=kit.coins(run.size, run.coin), network=net)
        what = say("Its orders are cancelled first, then the position is closed. "
                   "Your result comes to this chat when Nado confirms. You can leave now.")
    else:
        head = say("**Cancelling its {coin} orders** · {network}", coin=run.coin, network=net)
        what = say("It holds nothing, so there is nothing to close. "
                   "Your result comes to this chat when Nado confirms. You can leave now.")
    return Screen(
        kit.page(kit.block(head, say("🟡 {bot} stopping", bot=run.bot)), what),
        kit.keyboard([button("Home", HOME)]),
    )


# ── Home ────────────────────────────────────────────────────────

def _home_bot(run: Run) -> Html:
    if run.state == STARTING:
        return say("🟡 **{bot} starting** · {setup}", bot=run.bot, setup=run.setup)
    if run.state == STOPPING:
        return say("🟡 **{bot} stopping** · {setup}", bot=run.bot, setup=run.setup)
    head = (say("🟡 **{bot} waiting** · {setup}", bot=run.bot, setup=run.setup) if run.state == WAITING else
            say("🟢 **{bot} running** · {setup}", bot=run.bot, setup=run.setup))
    return kit.block(head, kit.quote(say("**{pnl}** after fees", pnl=kit.signed(run.result)),
                                     _stop_fact(run.result, run.stop_loss)))


def _home_copy(copy: CopyRun) -> Html:
    return kit.block(
        say("🟢 **Copy trading running** · {trader}", trader=kit.address(copy.trader)),
        kit.quote(say("**{pnl}** after fees", pnl=kit.signed(copy.result)), _stop_fact(copy.result, copy.stop_loss)),
    )


def _home_alert(alert: Alert) -> Html:
    if alert.kind == COPY_PAUSED:
        copies = kit.loading() if alert.copies is None else alert.copies
        return kit.block(
            say("🔴 **Needs you** · Copy trading is paused"),
            kit.quote(say("Open copies  **{copies}**, no stop loss", copies=copies) if alert.has_stop is False else
                      say("Open copies  **{copies}**, the trader's closes are not followed", copies=copies)))
    if alert.kind == UNWATCHED:
        head = say("🔴 **Needs you** · No bot is watching your {coin}", coin=alert.coin)
    else:
        head = say("🔴 **Needs you** · Stop of {bot} not confirmed", bot=alert.bot)
    if alert.size is not None and not alert.size:
        return kit.block(head, kit.quote(say("Some {coin} orders may still be open", coin=alert.coin)))
    if alert.size is None:
        return kit.block(head, kit.quote(say("A {coin} position may still be open", coin=alert.coin)))
    size, value = kit.coins(alert.size, alert.coin), kit.worth(alert.value)
    if alert.kind == UNWATCHED and alert.size > 0 and alert.value is None:
        fact = say("Still open  **{size}** bought", size=size)      # coins: the account names no price for them
    elif alert.kind == UNWATCHED:
        fact = (say("Still open  **{size}** long, {value}", size=size, value=value) if alert.size > 0 else
                say("Still open  **{size}** short, {value}", size=size, value=value))
    else:
        fact = say("**{size}** may still be open", size=size)
    return kit.block(head, kit.quote(fact))


def _position_line(p: Position) -> Html:
    slots = {"market": p.coin, "pnl": kit.signed(p.result)}
    if p.has_stop:
        return (say("{market} long  **{pnl}**", **slots) if p.long else
                say("{market} short  **{pnl}**", **slots))
    if p.has_stop is None:
        return (say("{market} long  **{pnl}**, stop loss not checked", **slots) if p.long else
                say("{market} short  **{pnl}**, stop loss not checked", **slots))
    return (say("{market} long  **{pnl}**, no stop loss", **slots) if p.long else
            say("{market} short  **{pnl}**, no stop loss", **slots))


def _position_button(p: Position, network: str) -> InlineKeyboardButton:
    if p.has_stop is False:
        return button("{market}: set stop loss", exit_action(network, p.coin, "sl"), market=p.coin)
    return button("{market} {pnl}", position_action(network, p.coin), market=p.coin, pnl=kit.signed(p.result))


def home(*, network: str, balance: Optional[float], bot: Optional[Run] = None, copies: Iterable[CopyRun] = (),
         positions: Optional[Iterable[Position]] = (), alerts: Iterable[Alert] = (),
         copy_on_other_network: bool = False, updated_at: Optional[float], now: float) -> Screen:
    """Home when something is running, open or wrong. ``positions=None`` means they were not read.
    ``updated_at`` is the time of the oldest figure shown."""
    net = kit.network_name(network)
    copies, alerts = tuple(copies), tuple(alerts)
    old = _is_old(updated_at, now)
    title = (say("**Your balance is loading** · {network}", network=net) if balance is None else
             say("**{balance}** in your account · {network}", balance=kit.usd(balance), network=net))

    own = None if positions is None else list(positions)
    shown: list[Position] = []
    if own is None:
        listed = say("**Your positions**  loading")
    elif not own:
        listed = say("You have no open positions of your own.")
    else:
        shown = own
        if len(own) > MOST_POSITIONS:
            # One without a stop loss must never be the one that is left out.
            shown = sorted(own, key=lambda p: p.has_stop is not False)[:MOST_POSITIONS]
        hidden = len(own) - len(shown)
        listed = kit.block(
            say("**Your positions**, before fees"),
            kit.quote(*map(_position_line, shown),
                      say("Not shown here  **{hidden}**, see Portfolio", hidden=hidden) if hidden else None))

    other = "testnet" if kit.is_real(network) else "mainnet"
    text = kit.page(
        kit.block(title, _old_line(updated_at) if old else None),
        *map(_home_alert, alerts),
        _home_bot(bot) if bot else None,
        *map(_home_copy, copies),
        None if bot or copies or alerts else say("No bot is running."),
        say("Copy trading is still running on {network}.", network=kit.network_name(other))
        if copy_on_other_network else None,
        listed,
        None if old else kit.updated(updated_at),
    )

    see = [button("See what is open", issue(network), kit.BLUE)] if alerts else []
    if bot:
        main = [button("Open bot", BOT, kit.BLUE),
                None if bot.state == STOPPING else button("Stop bot", ask_stop(network), kit.RED)]
    elif alerts or copies:
        main = []
    else:
        main = [button("Set up Market Maker", MARKET_MAKER, kit.BLUE)]
    copying = [button("See your copies", COPIES)] if copies or copy_on_other_network else []
    return Screen(text, kit.keyboard(
        see, main, copying,
        *kit.rows([_position_button(p, network) for p in shown], 2),
        [button("Trade", TRADE), button("Portfolio", PORTFOLIO)],
        [button("Other bots", OTHER_BOTS), button("More", MORE)],
        [button("Refresh", REFRESH_HOME)],
    ))
