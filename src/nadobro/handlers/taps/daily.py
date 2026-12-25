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

from src.nadobro.core.async_utils import fire_and_forget, run_blocking_db
from src.nadobro.handlers import account
from src.nadobro.handlers.account import Account
from src.nadobro.handlers.taps.endings import conclude, deliver, redraw, run_number, seq_of
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.i18n import get_user_language
from src.nadobro.notify.alert_service import get_user_alerts
from src.nadobro.screens import bots, kit, market_maker, portfolio, start
from src.nadobro.screens import daily as screens
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, overlay_applies
from src.nadobro.strategy.strategy_registry import SL_LIMITS, effective_sl_tp_pct, sl_tp_field
from src.nadobro.users.settings_service import get_user_settings, update_user_settings
from src.nadobro.users.user_service import get_user

logger = logging.getLogger(__name__)

_REFRESHED = 3.0        # seconds; Refresh and the bot card read again after this


async def tap(t: Tap) -> None:
    from src.nadobro.handlers.taps import stopping

    what, *rest = t.args or ("",)
    if t.area == "home":
        page = {"issue": issue, "more": more}.get(what, home)
        await page(t)
    elif what == "stop":
        await stopping.review(t)
    elif what == "stopnow" and len(rest) >= 2:
        await stopping.stop_now(t, rest[0], rest[1])
    elif what == "sl" and len(rest) >= 2:
        await stop_loss(t, *rest[:3])
    else:
        await bot(t)


async def typed(t: Tap, what: str, text: str) -> bool:
    """An answer on the stop loss page: "5" or "5%"."""
    page, _, run = what.partition(":")
    try:
        percent = float(text.strip().rstrip("%").replace(",", "."))
    except ValueError:
        return False
    if page != "sl":
        return False
    await stop_loss(t, kit.net(t.context.user_data[WAIT_KEY]["network"]), run, str(percent))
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
    message = shown if hasattr(shown, "edit_text") else t.query.message if t.query else None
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
    """Home of every user who has an account here. ``t`` may be a tap or a typed command."""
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
    if facts.strategy == "vol":
        shown = {"market": run.coin, "traded": run.volume, "target": facts.state.get("target_volume_usd"),
                 "result": run.result, "stop_loss": run.stop_loss, "held": run.size, "held_value": run.value,
                 "seconds": run.seconds, "run_id": run.run_id, "network": a.network, "updated_at": at}
        if run.state == screens.WAITING:
            return bots.volume_waiting(**shown)
        return bots.volume_running(open_orders=run.orders, **shown)
    if facts.strategy == "dn":
        f = f or account.Figures(run.run_id)
        return bots.dn_running(
            market=run.coin, result=f.result, funding=f.funding, bought=f.bought, bought_value=f.bought_value,
            shorted=f.shorted, shorted_value=f.shorted_value,
            closes_in=None if f.closes_at is None else max(0.0, f.closes_at - now),
            seconds=run.seconds, run_id=run.run_id, network=a.network, updated_at=at)
    if run.state == screens.WAITING:
        return screens.waiting(run, str(facts.state.get("mm_gate_reason") or ""), network=a.network,
                               updated_at=at, now=now)
    return screens.running(run, network=a.network, updated_at=at, now=now)


async def bot(t: Tap) -> None:
    await draw(t, bot_screen, within=_REFRESHED)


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
    percent, profit = effective_sl_tp_pct(strategy, facts.state)
    margin = facts.state.get(account.bot_runtime.RUN_MARGIN_KEY)
    # The bot's own limit counts only while the user has no stop loss (account.stop_percent).
    safety = OVERLAY_DRAWDOWN_CAP_PCT if not percent and profit > 0 and overlay_applies(strategy) else 0
    page = market_maker.stop_loss(market_maker.Setup(
        network=a.network, coin=facts.coin, mode=strategy, margin=margin, leverage=None, stop_pct=percent,
        safety_pct=safety, orders=None, stop_limits_orders=False, gap_pct=None, profit_pct=None, minutes=None,
        trigger_orders=True), lowest=SL_LIMITS[0])
    return Screen(page.text, kit.keyboard(
        [kit.pick(kit.percent(c), f"{action}:{c}", chosen=percent == c) for c in (2, 5, 10)],
        [kit.button("Turn stop loss off", f"{action}:0", chosen=not percent)] if can_be_off(strategy) else [],
        [kit.button("Back", kit.OPEN_BOT)],
    ))


def can_be_off(strategy: str) -> bool:
    from src.nadobro.handlers.strategy_handler import _zero_turns_it_off

    return _zero_turns_it_off(strategy, "sl_pct", 0)


async def stop_loss(t: Tap, tag: str, run: str, value: Optional[str] = None) -> None:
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
    low, high = SL_LIMITS
    if percent is not None and (low <= percent <= high or (percent == 0 and can_be_off(strategy))):
        def save(settings: dict) -> None:
            of_bot = settings.setdefault("strategies", {}).setdefault(strategy, {})
            of_bot[sl_tp_field(strategy, "sl_pct")] = percent

        await run_blocking_db(update_user_settings, t.telegram_id, save)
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
        copy = next(c for c in now.facts.copies if c["network"] == now.network and c["open_positions"]
                    and (c.get("paused") or c.get("stop_requested")))
        await t.show(bots.copy_paused(trader=copy.get("wallet") or "", open_positions=copy["open_positions"],
                                      copy_id=copy["mirror_id"], network=now.network, restarted=False))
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
    message = shown if hasattr(shown, "edit_text") else t.query.message if t.query else None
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


# ── More ────────────────────────────────────────────────────────

async def more(t: Tap) -> None:
    def read() -> dict:
        user = get_user(t.telegram_id)
        network, settings = get_user_settings(t.telegram_id)
        return {"network": network, "address": (user.main_address if user else None) or None,
                "price_limit": settings.get("slippage", 1.0), "alerts": len(get_user_alerts(t.telegram_id) or ()),
                "language": get_user_language(t.telegram_id)}

    await t.show(portfolio.more(**await run_blocking_db(read)))
