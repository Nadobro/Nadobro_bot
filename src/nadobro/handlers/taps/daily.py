"""Home and the running bot: what a user opens every day.

A tap is answered from ``handlers/account.py``: saved records and what is in memory. When the
figures are older than a few seconds, Nado is read behind the tap and the same message is drawn
again, unless its reader has gone on to another screen.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from telegram.error import TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking
from src.nadobro.handlers import account
from src.nadobro.handlers.account import Account
from src.nadobro.handlers.taps.endings import conclude, deliver, message_of, redraw, run_number, seq_of
from src.nadobro.handlers.taps.market_maker import LARGEST_PERCENT, SMALLEST_PERCENT, typed_percent
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.screens import bots, kit, market_maker, start
from src.nadobro.screens import daily as screens
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, overlay_applies
from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct
from src.nadobro.users.settings_service import update_market_maker

logger = logging.getLogger(__name__)

_REFRESHED = 3.0        # seconds; Refresh and the bot card read again after this


async def tap(t: Tap) -> None:
    from src.nadobro.handlers.taps import stopping

    what, *rest = t.args or ("",)
    if t.area == "home":
        await (issue if what == "issue" else home)(t)
    elif what == "stop":
        await stopping.review(t)
    elif what == "stopnow" and len(rest) >= 2:
        await stopping.stop_now(t, *rest[:3])
    elif what == "sl" and len(rest) >= 2:
        await stop_loss(t, *rest[:3])
    else:
        await bot(t)


async def typed(t: Tap, what: str, text: str) -> bool:
    """An answer on the stop loss page: "5" or "5%"."""
    page, _, run = what.partition(":")
    percent = typed_percent(text)
    if page != "sl" or percent is None:
        return False
    # A typed zero is no way to switch the stop loss off: the page has a button for that.
    await stop_loss(t, kit.net(t.context.user_data[WAIT_KEY]["network"]), run, percent or None)
    return True


# ── one screen from the summary, drawn again when Nado has answered ──

async def draw(t: Tap, build: Callable[[Account, float], Screen], *, within: float = account.REFRESH_AFTER,
               now: Optional[Account] = None) -> None:
    try:
        now = now or await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - nobody may say "no bot is running" now
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    screen = build(now, time.time())
    shown = await t.show(screen)
    if not now.facts.connected or account.is_fresh(now, within):
        return
    message = message_of(t, shown)
    if message is not None:
        fire_and_forget(_draw_again(t.telegram_id, now.network, build, screen, message, seq_of(message)),
                        name=f"redraw-{t.telegram_id}")


async def _draw_again(user_id: int, network: str, build, before: Screen, message, seq: int) -> None:
    try:
        await account.refresh(user_id, network)
    except Exception:  # noqa: BLE001 - the saved figures stay, with the time they are from
        logger.info("account refresh failed user=%s", user_id, exc_info=True)
    try:
        now = await account.load(user_id)
        screen = build(now, time.time())
        if now.network == network and screen != before:
            await redraw(message, screen, seq)
    except TelegramError:
        logger.info("redraw failed user=%s", user_id, exc_info=True)


# ── Home ────────────────────────────────────────────────────────

def home_screen(a: Account, now: float) -> Screen:
    facts, watched = a.facts, a.bot or a.alerts or a.copies or a.copy_on_other_network
    if not facts.connected and not watched:
        return start.home_unfinished(network=a.network, address=facts.address or None)
    if not watched and not a.positions:
        return start.home_idle(network=a.network, balance=a.balance,
                               positions=None if a.positions is None else 0, updated_at=a.account_at)
    return screens.home(network=a.network, balance=a.balance, bot=a.bot, copies=a.copies, positions=a.positions,
                        alerts=a.alerts, copy_on_other_network=a.copy_on_other_network,
                        updated_at=a.updated_at, now=now)


async def home(t: Tap) -> None:
    """``t`` may be a tap or a typed command. Without a connected account: the way to connect one."""
    from src.nadobro.handlers.taps.start import not_connected

    try:
        if await not_connected(t):
            return
    except TelegramError:
        raise
    except Exception:  # noqa: BLE001 - as in draw()
        logger.warning("user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    refresh = t.query is not None and getattr(t.query, "data", "") == "nav:refresh"
    await draw(t, home_screen, within=_REFRESHED if refresh else account.REFRESH_AFTER)


# ── the bot ─────────────────────────────────────────────────────

def bot_screen(a: Account, now: float) -> Screen:
    """The card of the running bot; Home when none is running."""
    run, facts, f = a.bot, a.facts, a.figures
    if run is None:
        return home_screen(a, now)
    if run.state == screens.STOPPING:
        return screens.stopping(run, network=a.network)
    if run.state == screens.STARTING:
        return screens.starting(run, network=a.network)
    at = f.at if f else None
    if facts.strategy in ("vol", "dn"):
        shown = {"market": run.coin, "result": run.result, "stop_loss": run.stop_loss,
                 "take_profit": account.limits(facts)[1], "seconds": run.seconds, "run_id": run.run_id,
                 "network": a.network, "updated_at": at}
    if facts.strategy == "vol":
        shown |= {"traded": run.volume, "target": facts.state.get("target_volume_usd"), "held": run.size,
                  "held_value": run.value}
        if run.state == screens.WAITING:
            return bots.volume_waiting(**shown)
        return bots.volume_running(open_orders=run.orders, **shown)
    if facts.strategy == "dn":
        f = f or account.Figures(run.run_id)
        return bots.dn_running(
            funding=f.funding, bought=f.bought, bought_value=f.bought_value, shorted=f.shorted,
            shorted_value=f.shorted_value,
            closes_in=None if f.closes_at is None else max(0.0, f.closes_at - now), **shown)
    if run.state == screens.WAITING:
        return screens.waiting(run, account.gate_reason(facts.state) or "", network=a.network,
                               updated_at=at, now=now)
    return screens.running(run, network=a.network, updated_at=at, now=now)


async def bot(t: Tap) -> None:
    await draw(t, bot_screen, within=_REFRESHED)


async def draw_over(user_id: int, message, seq: int) -> None:
    """The bot that has just started, over its "Starting" message."""
    try:
        now = await account.load(user_id)
    except Exception:  # noqa: BLE001 - "Starting" stays; its button opens the bot
        logger.warning("bot of user=%s not readable after its start", user_id, exc_info=True)
        return
    screen = bot_screen(now, time.time())
    if now.bot and await redraw(message, screen, seq):
        await _draw_again(user_id, now.network, bot_screen, screen, message, seq)


async def trades(t: Tap) -> None:
    """The fills of the running bot, on the page that lists the trades of a run."""
    try:
        now = await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - see draw()
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    if now.bot is None or not now.bot.run_id or t.query is None:
        await draw(t, bot_screen, now=now)
        return
    from src.nadobro.handlers.portfolio_handler import _handle_portfolio

    await _handle_portfolio(t.query, f"portfolio:session_trades:{now.bot.run_id}:0", t.telegram_id)


# ── the stop loss of the running bot ────────────────────────────

def _stop_loss_page(a: Account, action: str) -> Screen:
    facts, strategy = a.facts, a.facts.strategy
    percent, _profit = effective_sl_tp_pct(strategy, facts.state)
    # The bot's own limit counts only while the user has no stop loss (account.stop_percent).
    safety = OVERLAY_DRAWDOWN_CAP_PCT if not percent and overlay_applies(strategy) else 0
    page = market_maker.stop_loss(market_maker.Setup(
        network=a.network, coin=facts.coin, mode=strategy, margin=account.bot_runtime.run_margin(facts.state),
        leverage=None, stop_pct=percent, safety_pct=safety, orders=None, stop_limits_orders=False, count=None,
        order_size=None, count_chosen=None, gap_pct=None, profit_pct=None, minutes=None, trigger_orders=True),
        lowest=SMALLEST_PERCENT, highest=LARGEST_PERCENT, running=True)   # this page is only ever of the bot that runs
    return Screen(page.text, kit.keyboard(
        [kit.pick(kit.percent(c), f"{action}:{c}", chosen=percent == c) for c in (2, 5, 10)],
        [kit.button("No stop loss", f"{action}:0", chosen=not percent)],
        [kit.button("Back", kit.OPEN_BOT)],
    ))


async def stop_loss(t: Tap, tag: str, run: str, value: str | float | None = None) -> None:
    """The page, or the new stop loss of the run that the page was drawn for."""
    try:
        now = await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - see draw()
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    strategy = now.facts.strategy
    same = now.bot is not None and NETWORK.get(tag) == now.network and str(now.bot.run_id) == run
    if not same or strategy not in account.MODES or now.bot.state == screens.STOPPING:
        await draw(t, bot_screen, now=now)
        return
    try:
        percent = None if value is None else float(value)
    except ValueError:
        percent = None
    if percent is not None and (percent == 0 or SMALLEST_PERCENT <= percent <= LARGEST_PERCENT):
        # All four modes share one saved record, and the run reads it every cycle.
        await run_blocking(update_market_maker, t.telegram_id, stop_pct=percent)
        t.context.user_data.pop(WAIT_KEY, None)
        await draw(t, bot_screen)
        return
    await t.show(_stop_loss_page(now, screens.bot_stop_loss(now.network, now.bot)))
    t.wait_for(f"sl:{run}", now.network)


# ── what needs the user ─────────────────────────────────────────

async def issue(t: Tap) -> None:
    """The first thing on Home that only the user can settle."""
    try:
        now = await account.load(t.telegram_id)
    except Exception:  # noqa: BLE001 - see draw()
        logger.warning("account of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read())
        return
    here = len(t.args) > 1 and NETWORK.get(t.args[1]) == now.network
    first = now.alerts[0] if now.alerts and here else None
    if first is None:
        await draw(t, home_screen, now=now)
    elif first.kind == screens.COPY_PAUSED:
        from src.nadobro.handlers.taps import copying

        copy = next(c for c in now.facts.copies if c["network"] == now.network and c["open_positions"]
                    and (c.get("paused") or c.get("stop_requested")))
        await copying.run(t, copy["mirror_id"])
    else:
        await show_unsettled(t, now, first)


async def show_unsettled(t: Tap, now: Account, alert: screens.Alert) -> None:
    """The details of a run that ended without everything being confirmed: as saved, then as read."""
    from src.nadobro.screens import results

    stopped = [e for _row, e in now.facts.pending if e.get("strategy") in (*account.MODES, "vol", "dn")]
    if alert.kind == screens.STOP_OPEN and stopped:
        entry = stopped[0]
        run, strategy = run_number(entry), str(entry["strategy"])
        saved = results.stop_unconfirmed(
            strategy=strategy, coin=account.coin_of(entry.get("product"), strategy), network=now.network, run=run,
            closed=True if alert.size == 0 else None, cancelled=None)
    else:
        session = now.facts.restarted or {}
        run, strategy = int(session["id"]), account.normalize_strategy_id(str(session.get("strategy")))
        saved = results.restart_notice(
            strategy=strategy, coin=alert.coin, network=now.network, run=run, cancelled=True,
            position="unknown" if alert.size is None else "open",
            side="long" if (alert.size or 0) > 0 else "short", size=alert.size, value=alert.value)
    shown = await t.show(saved)
    message = message_of(t, shown)
    if message is not None:
        fire_and_forget(_settle_again(t.telegram_id, now.network, run, message, seq_of(message)),
                        name=f"issue-{t.telegram_id}")


async def _settle_again(user_id: int, network: str, run: int, message, seq: int) -> None:
    try:
        screen, png = await conclude(user_id, network, run)
    except Exception:  # noqa: BLE001 - what is saved stays on the screen
        logger.warning("run %s of user %s could not be checked", run, user_id, exc_info=True)
        return
    if seq_of(message) == seq:
        await deliver(message, screen, png, seq=seq)
