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


def _name(run: Run) -> str:
    """ "BTC Grid", and "SOL Volume" for a bot without modes."""
    return f"{run.coin} {run.mode or run.bot}"


def _old_line(updated_at: Optional[float]) -> Html:
    if updated_at is None:
        return say("🟡 Waiting for Nado, no figures yet")
    return say("🟡 Waiting for Nado, figures from {time}", time=kit.clock(updated_at))


def _reached(result, stop_loss) -> bool:
    return bool(stop_loss) and result is not None and kit.left_to_stop(result, stop_loss) <= 0


def _stop_part(run: Run, *, drawn: bool = True) -> Html:
    """The distance to the stop loss as a drawing. In words only what the drawing cannot say."""
    if run.stop_loss is None:
        return say("Stop loss  loading")
    if not run.stop_loss:
        return say("No stop loss")
    if run.result is None or not drawn:
        return say("Stop loss  {limit}", limit=_limit(run.stop_loss))
    return kit.block(kit.stop_line(run.result, run.stop_loss),
                     say("Stop loss reached") if _reached(run.result, run.stop_loss) else None)


def _holding(run: Run) -> Html:
    if run.size is None:
        return say("Holding  loading")
    if not run.size:
        return say("Holding  nothing")
    size = kit.coins(run.size, run.coin)
    return say("Holding  {size} long", size=size) if run.size > 0 else say("Holding  {size} short", size=size)


def _open_orders(run: Run) -> Html:
    return say("Open orders  {orders}", orders=kit.loading() if run.orders is None else run.orders)


def _other_ends(run: Run) -> list[Html]:
    """What else ends the run, as far as the user set it."""
    return [line for line in (
        run.take_profit and say("Take profit  {profit}", profit=kit.signed(run.take_profit)),
        run.time_limit and say("Time limit  {limit}", limit=kit.lasted(run.time_limit)),
    ) if line]


def _result_line(run: Run) -> Html:
    if run.result is None:
        return say("**Result loading**")
    return say("**{pnl}** after fees", pnl=kit.signed(run.result))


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
    if _is_old(updated_at, now):
        return _nado_silent(run, network, updated_at)
    since = (say("{name}, running", name=_name(run)) if run.seconds is None else
             say("{name}, running {time}", name=_name(run), time=kit.lasted(run.seconds)))
    return Screen(
        kit.page(
            kit.block(_result_line(run), kit.test_note(network), since),
            _stop_part(run),
            kit.quote(*_other_ends(run), _holding(run), _open_orders(run)),
        ),
        _run_buttons(run, network),
    )


def _nado_silent(run: Run, network: str, updated_at: Optional[float]) -> Screen:
    """The figures are old, so the distance to the stop loss is not drawn from them: only its amount."""
    return Screen(
        kit.page(
            kit.block(_result_line(run), kit.test_note(network), _as_is(_name(run)), _old_line(updated_at)),
            kit.quote(_stop_part(run, drawn=False), *_other_ends(run), _holding(run), _open_orders(run)),
        ),
        _run_buttons(run, network),
    )


# Holds that do not end until the user does something.
_NEEDS_USER = {"venue_foreign_position", "venue_min_notional", "stop_budget_too_tight", "venue_position_changed"}


def _why_waiting(run: Run, reason: str) -> Html:
    """One line for the engine's own ``mm_gate_reason``: 🔴 when only the user can end the wait."""
    coin = run.coin
    if reason == "revgrid_chop":
        return say("🟡 No trend, so no new orders") if run.size else say("🟡 No trend, so no orders yet")
    if reason == "trending_up":
        return say("🟡 {coin} is rising, so no new orders", coin=coin)
    if reason == "trending_down":
        return say("🟡 {coin} is falling, so no new orders", coin=coin)
    if reason == "breakout":
        return say("🟡 {coin} left its range, so no new orders", coin=coin)
    if reason == "expansion":
        return say("🟡 {coin} swings too widely, so no new orders", coin=coin)
    if reason == "venue_unreadable":
        return say("🟡 Nado is not answering, so no new orders")
    if reason == "venue_residual":
        return say("🟡 Closing a leftover {coin} position first", coin=coin)
    if reason == "venue_foreign_position":
        return say("🔴 Another {coin} position is open. Close it, or stop the bot.", coin=coin)
    if reason == "venue_min_notional":
        return say("🔴 Its orders are too small for Nado. Start again with more margin or fewer orders.")
    if reason == "stop_budget_too_tight":
        return say("🔴 Fees alone would reach the stop loss. Set a larger one.")
    if reason == "venue_position_changed":
        return say("🔴 The {coin} position was changed outside the bot, so it only reduces now. "
                   "Start again to trade both ways.", coin=coin)
    if reason == "venue_rejected_triggers":
        return say("🟡 Nado is not accepting its {coin} orders. The bot keeps trying.", coin=coin)
    if reason == "venue_cancel_pending":
        return say("🟡 Old {coin} orders are not cancelled yet", coin=coin)
    return say("🟡 No new orders right now. Refresh in a minute.")


def waiting(run: Run, reason: str, *, network: str, updated_at: Optional[float], now: float) -> Screen:
    """The bot is on but places no new orders. ``reason`` is the engine's ``mm_gate_reason``."""
    if _is_old(updated_at, now):
        return _nado_silent(run, network, updated_at)
    since = (say("{name}, waiting", name=_name(run)) if run.seconds is None else
             say("{name}, waiting {time}", name=_name(run), time=kit.lasted(run.seconds)))
    exposed = bool(run.size) or bool(run.result)
    first = [button("View position", position_action(network, run.coin), kit.BLUE)] \
        if reason == "venue_foreign_position" else []
    return Screen(
        kit.page(
            kit.block(_result_line(run), kit.test_note(network), since, _why_waiting(run, reason)),
            _stop_part(run) if exposed else None,
            kit.quote(None if exposed else _stop_part(run, drawn=False), *_other_ends(run), _holding(run)),
        ),
        _run_buttons(run, network, first),
    )


def starting(run: Run, *, network: str) -> Screen:
    """Right after the green button, until Nado confirms."""
    return Screen(
        kit.block(say("**Placing the first orders**"), kit.test_note(network),
                  say("🟡 {name} is starting", name=_name(run))),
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
        why = say("A {coin} position is already open. Close it first.", coin=coin)
        fix = button("View position", position_action(network, coin), kit.BLUE)
    elif reason == ORDERS_OPEN:
        why = say("You have open {coin} orders. Cancel them first.", coin=coin)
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
        why, fix = say("Nado did not answer, so your account could not be checked."), retry
    elif reason == PAUSED:
        why, fix = say("Nadobro has paused new trades for everyone."), retry
    else:
        why = _as_is(detail) if detail else say("The reason is not known. Check your setup and try again.")
        fix = None
    last = [button("Change", setup), button("Home", HOME)] if fix is not retry else [button("Home", HOME)]
    return Screen(
        kit.block(say("**Nothing was started**"), kit.test_note(network), why),
        kit.keyboard([fix], last),
    )


def not_read() -> Screen:
    """Nadobro could not read its own records, so nothing may be said about a bot."""
    return Screen(
        kit.block(say("**Your account could not be read**"),
                  say("Nothing was changed. A bot may still be running.")),
        kit.keyboard([button("Refresh", REFRESH_HOME)]),
    )


def still_running(run: Run, *, network: str) -> Screen:
    """The stop function failed before it did anything."""
    return Screen(
        kit.block(say("**{bot} is still running**", bot=run.bot), kit.test_note(network),
                  say("The stop failed. Nothing was cancelled or closed.")),
        kit.keyboard([button("Stop bot", ask_stop(network), kit.RED)],
                     [button("Refresh", BOT), button("Home", HOME)]),
    )


def stop_all_unread() -> Screen:
    """/stop_all ran, but Nadobro could not read its records to say what it did."""
    return Screen(
        kit.block(say("**It is not confirmed that your bots have stopped**"),
                  say("🔴 Check your positions on Mainnet and Testnet, or send /stop_all again.")),
        kit.keyboard([button("Portfolio", PORTFOLIO), button("Home", HOME)]),
    )


# ── stopping ────────────────────────────────────────────────────

def stop_review(run: Run, *, network: str, end_result: Optional[float], others: Iterable[str] = (),
                own_size: Optional[float] = 0, own_orders: Optional[bool] = None,
                updated_at: Optional[float], now: float) -> Screen:
    """``end_result`` is the result after the closing fees. ``others`` are the user's own markets besides
    this one; the review says only what the stop touches, so they are not written. ``own_size`` is what the
    user holds on this market. A stop cancels every order on the market (Volume only its own), so
    ``own_orders`` says whether some of them are the user's; when it is not given, a position of the user's
    own counts as yes."""
    coin = run.coin
    title = kit.block(say("**Stop {bot}?**", bot=run.bot), kit.test_note(network))
    yours_too = bool(own_size) if own_orders is None else own_orders
    cancels = (say("Cancels  all {coin} orders, yours too", coin=coin) if yours_too else
               say("Cancels  all its {coin} orders", coin=coin))
    stays = None
    if own_size:
        size = kit.coins(own_size, coin)
        if yours_too:  # its stop order is one of the orders that go
            stays = (say("Stays open  your {size} long, without its stop order", size=size) if own_size > 0 else
                     say("Stays open  your {size} short, without its stop order", size=size))
        else:
            stays = (say("Stays open  your {size} long", size=size) if own_size > 0 else
                     say("Stays open  your {size} short", size=size))
    keyboard = kit.keyboard(
        [button("Stop and close", stop_now(network, run), kit.RED)],
        [button("Keep running", BOT)],
    )

    if updated_at is None or run.size is None:
        return Screen(
            kit.page(
                title,
                kit.quote(cancels, say("Closes  all the {coin} it holds", coin=coin), stays),
                say("🟡 Nado is not answering. The size and the result are not known."),
            ),
            keyboard,
        )

    if run.size:
        closes = say("Closes  {held}, about {value}", held=kit.coins(run.size, coin), value=kit.worth(run.value))
        ends = say("You end at  about **{pnl}** after fees", pnl=kit.signed(end_result))
    else:
        closes = say("Closes  nothing")
        ends = say("You end at  **{pnl}** after fees", pnl=kit.signed(end_result))
    return Screen(
        kit.page(
            title,
            kit.quote(cancels, closes, stays, ends),
            _old_line(updated_at) if _is_old(updated_at, now) else None,
        ),
        keyboard,
    )


def stopping(run: Run, *, network: str) -> Screen:
    """Right after the red button, until Nado confirms."""
    if run.size is None:
        head = say("**Stopping {bot}**", bot=run.bot)
        what = say("🟡 Cancelling its orders, then closing any position it holds")
    elif run.size:
        head = say("**Closing {size}**", size=kit.coins(run.size, run.coin))
        what = say("🟡 {name} is stopping", name=_name(run))
    else:
        head = say("**Cancelling its {coin} orders**", coin=run.coin)
        what = say("🟡 {name} is stopping", name=_name(run))
    return Screen(
        kit.block(head, kit.test_note(network), what),
        kit.keyboard([button("Home", HOME)]),
    )


# ── Home ────────────────────────────────────────────────────────

def _home_bot(run: Run) -> Html:
    slots = {"bot": run.bot, "setup": run.setup}
    if run.state == STARTING:
        return say("🟡 {bot}, {setup}, starting", **slots)
    if run.state == STOPPING:
        return say("🟡 {bot}, {setup}, stopping", **slots)
    slots["pnl"] = kit.signed(run.result)
    no_stop = run.stop_loss is not None and not run.stop_loss
    reached = _reached(run.result, run.stop_loss)
    if run.state == WAITING:
        return (say("🟡 {bot}, {setup}, waiting  **{pnl}** after fees, no stop loss", **slots) if no_stop else
                say("🟡 {bot}, {setup}, waiting  **{pnl}** after fees, stop loss reached", **slots) if reached else
                say("🟡 {bot}, {setup}, waiting  **{pnl}** after fees", **slots))
    return (say("{bot}, {setup}  **{pnl}** after fees, no stop loss", **slots) if no_stop else
            say("{bot}, {setup}  **{pnl}** after fees, stop loss reached", **slots) if reached else
            say("{bot}, {setup}  **{pnl}** after fees", **slots))


def _home_copy(copy: CopyRun) -> Html:
    slots = {"trader": kit.address(copy.trader), "pnl": kit.signed(copy.result)}
    if copy.stop_loss is not None and not copy.stop_loss:
        return say("Copy trading, {trader}  **{pnl}** after fees, no stop loss", **slots)
    if _reached(copy.result, copy.stop_loss):
        return say("Copy trading, {trader}  **{pnl}** after fees, stop loss reached", **slots)
    return say("Copy trading, {trader}  **{pnl}** after fees", **slots)


def _home_alert(alert: Alert) -> Html:
    if alert.kind == COPY_PAUSED:
        copies = kit.loading() if alert.copies is None else alert.copies
        return kit.block(
            say("🔴 Copy trading is paused"),
            say("Open copies  {copies}, no stop loss, not following the trader's closes", copies=copies)
            if alert.has_stop is False else
            say("Open copies  {copies}, not following the trader's closes", copies=copies))
    if alert.kind == UNWATCHED:
        head = say("🔴 No bot is watching your {coin}", coin=alert.coin)
    else:
        head = say("🔴 Stop of {bot} not confirmed", bot=alert.bot)
    if alert.size is not None and not alert.size:
        return kit.block(head, say("Some {coin} orders may still be open", coin=alert.coin))
    if alert.size is None:
        return kit.block(head, say("A {coin} position may still be open", coin=alert.coin))
    size, value = kit.coins(alert.size, alert.coin), kit.worth(alert.value)
    if alert.kind == UNWATCHED and alert.size > 0 and alert.value is None:
        fact = say("Still open  {size} bought", size=size)      # coins: the account names no price for them
    elif alert.kind == UNWATCHED:
        fact = (say("Still open  {size} long, {value}", size=size, value=value) if alert.size > 0 else
                say("Still open  {size} short, {value}", size=size, value=value))
    else:
        fact = say("{size} may still be open", size=size)
    return kit.block(head, fact)


def _position_line(p: Position) -> Html:
    slots = {"market": p.coin, "pnl": kit.signed(p.result)}
    if p.has_stop:
        return (say("{market} long  {pnl}", **slots) if p.long else
                say("{market} short  {pnl}", **slots))
    if p.has_stop is None:
        return (say("{market} long  {pnl}, stop loss not checked", **slots) if p.long else
                say("{market} short  {pnl}, stop loss not checked", **slots))
    return (say("{market} long  {pnl}, no stop loss", **slots) if p.long else
            say("{market} short  {pnl}, no stop loss", **slots))


def _position_button(p: Position, network: str) -> InlineKeyboardButton:
    if p.has_stop is False:
        return button("{market}: set stop loss", exit_action(network, p.coin, "sl"), market=p.coin)
    return button("{market} {pnl}", position_action(network, p.coin), market=p.coin, pnl=kit.signed(p.result))


def home(*, network: str, balance: Optional[float], bot: Optional[Run] = None, copies: Iterable[CopyRun] = (),
         positions: Optional[Iterable[Position]] = (), alerts: Iterable[Alert] = (),
         copy_on_other_network: bool = False, updated_at: Optional[float], now: float) -> Screen:
    """Home when something is running, open or wrong. ``positions=None`` means they were not read.
    ``updated_at`` is the time of the oldest figure shown."""
    copies, alerts = tuple(copies), tuple(alerts)
    title = say("**Balance loading**") if balance is None else say("**{balance}**", balance=kit.usd(balance))
    idle = None if bot or copies or alerts else say("No bot running.")

    own = None if positions is None else list(positions)
    shown: list[Position] = []
    if own is None:
        listed = say("Positions  loading")
    elif not own:
        listed, idle = sentences(say("No positions."), idle), None
    else:
        shown = own
        if len(own) > MOST_POSITIONS:
            # One without a stop loss must never be the one that is left out.
            shown = sorted(own, key=lambda p: p.has_stop is not False)[:MOST_POSITIONS]
        hidden = len(own) - len(shown)
        listed = kit.block(*map(_position_line, shown),
                           say("{hidden} more in Portfolio", hidden=hidden) if hidden else None)

    elsewhere = None
    if copy_on_other_network:
        # Real money is never named by its network: only Testnet is.
        elsewhere = (say("Copy trading is still running on Testnet.") if kit.is_real(network) else
                     say("Copy trading is still running with real money."))
    text = kit.page(
        kit.block(title, kit.test_note(network), _old_line(updated_at) if _is_old(updated_at, now) else None),
        *map(_home_alert, alerts),
        kit.block(_home_bot(bot) if bot else None, *map(_home_copy, copies), idle, elsewhere),
        listed,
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
