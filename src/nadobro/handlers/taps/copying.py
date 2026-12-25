"""Copy trading: whom to copy, the limits, and the copies that run.

``screens/bots.py`` lists the buttons. The setup is one draft in the chat until the green button;
everything after that is ``trading/copy_service``. Results are the ones its stop loss is judged by,
as of its last check. The admin's list of traders is still in ``handlers/copy_handler.py``.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from typing import Optional

from telegram.error import TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.handlers.account import epoch
from src.nadobro.handlers.taps.bots import amount, ask_nado, exit_bounds, free_usd, typed_number
from src.nadobro.handlers.taps.endings import Chat, _sync, deliver, message_of, picture_wanted, redraw, seq_of
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.i18n import get_user_language, language_context
from src.nadobro.screens import bots as screens
from src.nadobro.screens import daily, kit, results, start
from src.nadobro.screens.bots import CopyLine, CopySetup, TopTrader
from src.nadobro.strategy.strategy_registry import SL_LIMITS, TP_LIMITS
from src.nadobro.trading import copy_discovery, copy_service
from src.nadobro.users.admin_service import is_admin
from src.nadobro.users.onboarding_service import is_new_onboarding_complete
from src.nadobro.users.user_service import ensure_active_wallet_ready, get_user, get_user_readonly_client

logger = logging.getLogger(__name__)

DRAFT = "copy_setup"         # user_data: a CopySetup. Leaving for Home or another network drops it
LOWEST_TOTAL, HIGHEST_TOTAL = 100, 1_000_000
HIGHEST_LEVERAGE = 40
CHECK_SECONDS = 300.0        # an open copy that was valued longer ago has an unknown result
FIELDS = {"total": "total", "trade": "per_trade", "lev": "leverage", "sl": "stop_loss", "tp": "take_profit"}
LIMITS = {"sl": SL_LIMITS, "tp": TP_LIMITS}
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")

_starting: set[int] = set()
_stopping: set[int] = set()
_paused_here: set[int] = set()      # paused by their user since this process started


def _draft(t: Tap) -> Optional[CopySetup]:
    found = t.context.user_data.get(DRAFT)
    return found if isinstance(found, CopySetup) else None


async def _network(t: Tap) -> Optional[str]:
    """None: not readable, and the user was told."""
    network = await t.network()
    if network is None:
        await t.show(screens.not_read(screens.COPY))
    return network


async def _copies(t: Tap) -> Optional[list[dict]]:
    """All copies of the user, on both networks. None: not readable, and the user was told."""
    try:
        return list(await run_blocking_db(copy_service.get_user_copies, t.telegram_id) or ())
    except Exception:  # noqa: BLE001 - nobody may say "you copy nobody" now
        logger.warning("copies of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read(screens.COPY))
        return None


# ── the list, and whom to copy ──────────────────────────────────

async def hub(t: Tap) -> None:
    """The copies of the user on this network, or the question whom to copy."""
    network = await _network(t)
    copies = await _copies(t) if network else None
    if network is None or copies is None:
        return
    here = [CopyLine(c["wallet"], c["mirror_id"], _result(c)[0], c["open_positions"],
                     "stopping" if c["stop_requested"] or c["mirror_id"] in _stopping
                     else "paused" if c["paused"] else "running")
            for c in copies if c["network"] == network]
    if here:
        await t.show(screens.copy_list(here, most=copy_service.MAX_MIRRORS_PER_USER, network=network))
    else:
        await who(t)


async def who(t: Tap) -> None:
    network = await _network(t)
    if network is not None:
        await t.show(screens.copy_who(network=network, admin=is_admin(t.telegram_id)))
        t.wait_for("who", network)


async def top_traders(t: Tap, page: int) -> None:
    network = await _network(t)
    if network is None:
        return
    page = max(0, page)
    found = await ask_nado(None, copy_discovery.leaderboard_page, page)
    rows = found.rows if found is not None and found.available else None
    await t.show(screens.top_traders(
        None if rows is None else [TopTrader(r["wallet_address"], None if r.get("roi") is None else r["roi"] * 100,
                                             r.get("active_days")) for r in rows],
        page=page, has_more=bool(found and found.has_more), first_number=rows[0]["rank"] if rows else 1,
        network=network))
    t.wait_for("who", network)


async def choose(t: Tap, wallet: str) -> None:
    """Open the setup for this trader, or the copy of this trader that is there already."""
    network = await _network(t)
    if network is None:
        return
    user = await run_blocking_db(get_user, t.telegram_id)
    own = bool(user and str(user.main_address or "").lower() == wallet.lower())
    if own or not ADDRESS.fullmatch(wallet):
        await t.show(screens.copy_bad_address(wallet, network=network, own=own))
        t.wait_for("who", network)
        return
    copies = await _copies(t)
    if copies is None:
        return
    there = _copy_of(copies, wallet, network)
    if there is not None:
        await run(t, there["mirror_id"])
        return
    t.context.user_data[DRAFT] = CopySetup(wallet, 500, copy_service.MIN_MARGIN_PER_TRADE, 10, 100, 0)
    await setup(t)


def _copy_of(copies: list[dict], wallet: str, network: str) -> Optional[dict]:
    return next((c for c in copies if c["network"] == network and c["wallet"].lower() == wallet.lower()), None)


# ── the setup ───────────────────────────────────────────────────

async def setup(t: Tap, *, changed: bool = False) -> None:
    draft = _draft(t)
    if draft is None:      # a restart or the way Home has dropped it
        await hub(t)
        return
    network = await _network(t)
    if network is not None:
        await t.show(screens.copy_setup(draft, network=network, changed=changed))


def _range(draft: CopySetup, what: str) -> tuple:
    if what == "total":
        # Its stop loss and take profit are a percent of it, so they must still fit.
        return max(LOWEST_TOTAL, draft.stop_loss / SL_LIMITS[1] * 100, draft.take_profit / TP_LIMITS[1] * 100), \
            HIGHEST_TOTAL
    if what == "trade":
        return copy_service.MIN_MARGIN_PER_TRADE, copy_service.MAX_MARGIN_PER_TRADE
    if what == "lev":
        return 1, HIGHEST_LEVERAGE
    return exit_bounds(draft.total, LIMITS[what])


async def ask(t: Tap, what: str) -> None:
    draft, network = _draft(t), await _network(t)
    if network is None:
        return
    if draft is None:
        await hub(t)
        return
    low, high = _range(draft, what)
    if what == "total":
        await _ask_total(t, draft, low, high, network)
    elif what == "lev":
        await t.show(screens.copy_leverage(draft, highest=high, network=network))
    else:
        page = {"trade": screens.copy_per_trade, "sl": screens.copy_stop_loss, "tp": screens.copy_take_profit}[what]
        await t.show(page(draft, low=low, high=high, network=network))
    t.wait_for(what, network)


async def _ask_total(t: Tap, draft: CopySetup, low, high, network: str) -> None:
    def read(live: bool) -> Optional[float]:
        client = get_user_readonly_client(t.telegram_id, network=network)
        return free_usd(client, live) if client else None

    def page(free) -> screens.Screen:
        return screens.copy_total(draft, free=free, low=low, high=high, network=network)

    known = await run_blocking(read, False)
    message = message_of(t, await t.show(page(known)))

    async def again(seq: int) -> None:
        free = await run_blocking_sdk(read, True)
        if free is not None and free != known:
            await redraw(message, page(free), seq)

    if message is not None:
        fire_and_forget(again(seq_of(message)), name=f"copy-total-{t.telegram_id}")


async def set_value(t: Tap, what: str, value: Optional[float]) -> None:
    draft = _draft(t)
    if draft is None:
        await hub(t)
        return
    low, high = _range(draft, what)
    off = value == 0 and what in LIMITS
    if value is None or not (off or low <= value <= high):
        await ask(t, what)
        return
    # What is shown is what runs: dollars to the cent, 7.5x.
    t.context.user_data[DRAFT] = replace(draft, **{FIELDS[what]: round(value, 1 if what == "lev" else 2)})
    await setup(t)


async def go(t: Tap, args: list[str]) -> None:
    """Start exactly what the green button showed, once."""
    if t.telegram_id in _starting:      # a double tap: the first one answers
        return
    _starting.add(t.telegram_id)
    try:
        await _go(t, args)
    finally:
        _starting.discard(t.telegram_id)


async def _go(t: Tap, args: list[str]) -> None:
    draft = _draft(t)
    if draft is None:
        await hub(t)
        return
    if not args or not await t.still_on(args[0]) or screens.copy_start_action(
            draft, NETWORK[args[0]]) != ":".join(("x:copy:go", *args)):
        await setup(t, changed=True)
        return
    network, user_id = NETWORK[args[0]], t.telegram_id
    if not await run_blocking_db(is_new_onboarding_complete, user_id):
        await t.show(start.home_unfinished(network=network))
        return
    copies = await _copies(t)
    if copies is None:
        return
    there = _copy_of(copies, draft.trader, network)
    if there is not None:
        await run(t, there["mirror_id"])
        return

    async def refused(reason: str, detail: str = "") -> None:
        line = daily.Run(bot=kit.word("Copy trading"), coin=kit.address(draft.trader))
        await t.show(daily.start_refused(line, reason, network=network, setup="x:copy:setup", detail=detail))

    ready, said = await ask_nado((False, None), ensure_active_wallet_ready, user_id)
    if not ready:
        await refused(daily.NADO_SILENT if said is None else "", said or "")
        return

    def begin() -> tuple[bool, str]:
        ok, message, trader_id = copy_service.add_trader(draft.trader, label=draft.trader[:10], owner_user_id=user_id)
        if not ok or not trader_id:
            return False, message
        return copy_service.start_copy(
            user_id, trader_id, network=network, margin_per_trade=float(draft.per_trade),
            max_leverage=float(draft.leverage), total_allocated_usd=float(draft.total),
            cumulative_stop_loss_pct=draft.stop_loss / draft.total * 100,
            cumulative_take_profit_pct=draft.take_profit / draft.total * 100)

    try:
        ok, said = await run_blocking_db(begin)
    except Exception:  # noqa: BLE001 - the user must hear that it did not start
        logger.exception("start of a copy failed user=%s", user_id)
        ok, said = False, ""
    logger.info("start of a copy user=%s ok=%s: %s", user_id, ok, said)
    if not ok:
        await refused("", said)
        return
    t.context.user_data.pop(DRAFT, None)
    new = _copy_of(await _copies(t) or [], draft.trader, network)
    await (run(t, new["mirror_id"]) if new else hub(t))


# ── one copy ────────────────────────────────────────────────────

def _limits_of(copy: dict) -> CopySetup:
    total = copy["total_allocated_usd"]
    return CopySetup(copy["wallet"], total, copy["margin_per_trade"], copy["max_leverage"],
                     *(kit.cents(float(total) * float(copy[f"cumulative_{kind}_pct"] or 0) / 100)
                       for kind in ("stop_loss", "take_profit")))


def _result(copy: dict) -> tuple[Optional[float], Optional[float]]:
    """``(after the fees so far, when it was read)``. None is unknown: nobody values what is open in a
    paused copy, or in a new one before its first check."""
    at = epoch(copy["checked_at"])
    if copy["open_positions"] and time.time() - (at or 0) > CHECK_SECONDS:
        return None, None
    return copy["net_pnl"], at


async def _one(t: Tap, copy_id, tag: Optional[str] = None) -> Optional[dict]:
    """The copy. None: something else is on the screen now. ``tag``: the button is for its network."""
    copies = await _copies(t)
    if copies is None:
        return None
    copy = next((c for c in copies if str(c["mirror_id"]) == str(copy_id)), None)
    if copy is None or (tag is not None and NETWORK.get(tag) != copy["network"]):
        await hub(t)
        return None
    if copy["stop_requested"] or copy["mirror_id"] in _stopping:
        await t.show(screens.copy_stopping(trader=copy["wallet"], open_positions=copy["open_positions"],
                                           copy_id=copy["mirror_id"], network=copy["network"]))
        return None
    return copy


async def run(t: Tap, copy_id) -> None:
    copy = await _one(t, copy_id)
    if copy is None:
        return
    shown = {"trader": copy["wallet"], "open_positions": copy["open_positions"], "copy_id": copy["mirror_id"],
             "network": copy["network"]}
    limits, since, (result, at) = _limits_of(copy), epoch(copy["created_at"]), _result(copy)
    if copy["paused"]:
        await t.show(screens.copy_paused(stop_loss=limits.stop_loss, take_profit=limits.take_profit,
                                         exits_work=copy["exits_work_paused"],
                                         restarted=copy["mirror_id"] not in _paused_here, **shown))
        return
    await t.show(screens.copy_running(
        result=result, stop_loss=limits.stop_loss, take_profit=limits.take_profit,
        seconds=None if since is None else max(0.0, time.time() - since), updated_at=at,
        **shown))


async def settings(t: Tap, copy_id) -> None:
    copy = await _one(t, copy_id)
    if copy is not None:
        await t.show(screens.copy_settings(_limits_of(copy), copy_id=copy["mirror_id"], network=copy["network"],
                                           paused=copy["paused"],
                                           exits_work=not copy["paused"] or copy["exits_work_paused"]))


async def exit_of(t: Tap, tag: str, copy_id, what: str, value: Optional[float] = None, *,
                  percent: bool = False) -> None:
    """The page for the stop loss or take profit of a copy that runs, or its new value."""
    copy = await _one(t, copy_id, tag)
    if copy is None or what not in LIMITS:
        return
    limits = _limits_of(copy)
    if value is not None:
        share = value if percent else value / float(limits.total) * 100
        low, high = LIMITS[what]
        if share == 0 or low <= round(share, 6) <= high:
            ok, said = await run_blocking_db(
                copy_service.set_copy_exit, t.telegram_id, copy["mirror_id"], what, min(share, high))
            logger.info("%s of copy %s user=%s ok=%s: %s", what, copy_id, t.telegram_id, ok, said)
            await settings(t, copy_id)
            return
    low, high = exit_bounds(limits.total, LIMITS[what])
    page = screens.copy_stop_loss if what == "sl" else screens.copy_take_profit
    await t.show(page(limits, low=low, high=high, network=copy["network"], copy_id=copy["mirror_id"]))
    network = await t.network()
    if network is not None:
        t.wait_for(f"exit:{tag}:{copy['mirror_id']}:{what}", network)


async def pause(t: Tap, tag: str, copy_id) -> None:
    copy = await _one(t, copy_id, tag)
    if copy is None:
        return
    if not copy["paused"]:
        ok, said = await run_blocking_db(copy_service.pause_copy, t.telegram_id, copy["mirror_id"])
        logger.info("pause of copy %s user=%s ok=%s: %s", copy_id, t.telegram_id, ok, said)
        if ok:
            _paused_here.add(copy["mirror_id"])
    await run(t, copy_id)


async def resume(t: Tap, tag: str, copy_id) -> None:
    copy = await _one(t, copy_id, tag)
    if copy is None:
        return
    if copy["paused"]:
        if await t.still_on(tag):        # it opens trades: with real money, or without
            ok, said = await run_blocking_db(copy_service.resume_copy, t.telegram_id, copy["mirror_id"])
        else:
            ok, said = False, kit.word("You are on another network now, so copying was not resumed.")
        logger.info("resume of copy %s user=%s ok=%s: %s", copy_id, t.telegram_id, ok, said)
        if not ok:
            line = daily.Run(bot=kit.word("Copy trading"), coin=kit.address(copy["wallet"]))
            await t.show(daily.start_refused(line, "", network=copy["network"], detail=said,
                                             setup=f"x:copy:run:{copy['mirror_id']}"))
            return
        _paused_here.discard(copy["mirror_id"])
    await run(t, copy_id)


# ── the stop ────────────────────────────────────────────────────

async def stop_review(t: Tap, copy_id) -> None:
    copy = await _one(t, copy_id)
    if copy is not None:
        await t.show(_stop_page(copy))


def _stop_page(copy: dict) -> screens.Screen:
    result, at = _result(copy)
    return screens.copy_stop(trader=copy["wallet"], open_positions=copy["open_positions"],
                             result=None if result is None else result - copy["close_fee_usd"],
                             copy_id=copy["mirror_id"], network=copy["network"], updated_at=at)


async def stop_now(t: Tap, tag: str, copy_id) -> None:
    """Stops this copy, however many positions it has by now."""
    copy = await _one(t, copy_id, tag)
    if copy is None:
        return
    mirror = copy["mirror_id"]
    _stopping.add(mirror)
    try:
        message = message_of(t, await t.show(screens.copy_stopping(
            trader=copy["wallet"], open_positions=copy["open_positions"], copy_id=mirror, network=copy["network"])))
    except TelegramError:      # the stop does not depend on Telegram
        logger.warning("progress of a stop not drawn user=%s", t.telegram_id, exc_info=True)
        message = t.query.message if t.query is not None else t.message
    fire_and_forget(_stop(t.telegram_id, copy, message, seq_of(message)), name=f"copy-stop-{mirror}")


async def _stop(user_id: int, copy: dict, message, seq: int) -> None:
    mirror = copy["mirror_id"]
    try:
        ok, said = await run_blocking_sdk(copy_service.stop_copy, user_id, mirror)
        logger.info("stop of copy %s user=%s ok=%s: %s", mirror, user_id, ok, said)
    except Exception:  # noqa: BLE001 - the service keeps its stop request and goes on trying
        logger.exception("stop of copy %s failed user=%s", mirror, user_id)
        ok = False
    finally:
        _stopping.discard(mirror)
    if not ok:
        # "Stopping" says that Nadobro tries again. Without the kept request nothing would: ask again.
        try:
            kept = await run_blocking_db(copy_service.get_user_copies, user_id)
        except Exception:  # noqa: BLE001 - not known: the user can look again
            logger.warning("copies of user=%s not readable after a stop", user_id, exc_info=True)
            await deliver(message, screens.not_read(screens.COPY), seq=seq)
            return
        now = next((c for c in kept if c["mirror_id"] == mirror), None)
        if now is not None:
            if not now["stop_requested"]:
                await deliver(message, _stop_page(now), seq=seq)
            return
        # It is gone: its stop loss, or an earlier try, ended it before this one.
    _paused_here.discard(mirror)
    try:
        if wallet := await run_blocking_db(_other_wallet, user_id, mirror):
            await deliver(message, results.wallet_unlinked(
                strategy="copy", network=copy["network"], wallet=wallet), seq=seq)
            return
    except Exception:  # noqa: BLE001 - it has stopped, and that is what the user must hear
        logger.warning("wallet of copy %s not readable user=%s", mirror, user_id, exc_info=True)
    screen, png = await over(user_id, mirror, copy["network"], copy["wallet"], "user")
    await deliver(message, screen, png, seq=seq)


def _other_wallet(user_id: int, mirror: int) -> Optional[str]:
    """The wallet of a copy when it is not the linked one any more: then its stop closed nothing."""
    from src.nadobro.models.database import get_copy_mirror

    wallet = (get_copy_mirror(mirror) or {}).get("follower_address")
    return wallet if copy_service.on_other_wallet(user_id, wallet) else None


def _totals(user_id: int, mirror_id: int, network: str) -> tuple[float, Optional[dict]]:
    """What the copy made after fees and funding, and the figures of its PnL card when it has traded."""
    from src.nadobro.models.database import get_copy_mirror, get_mirror_funding_paid
    from src.nadobro.portfolio.pnl_card_builder import build_type_b_card_data

    mirror = get_copy_mirror(mirror_id) or {}
    result = (float(mirror["cumulative_pnl"] or 0) - float(mirror.get("cumulative_fees_usd") or 0)
              - float(get_mirror_funding_paid(mirror_id, network)))
    if not mirror.get("strategy_session_id"):
        return result, None
    card = build_type_b_card_data(user_id, network, int(mirror["strategy_session_id"]))
    return result, card if card["volume"] else None


async def over(user_id: int, mirror_id: int, network: str, trader: str,
               ended: str) -> tuple[screens.Screen, Optional[bytes]]:
    """The result of a copy that has ended, with its PnL card or the button for it."""
    from src.nadobro.portfolio.pnl_card_type_b import generate_type_b_card

    await _sync(user_id, network)      # in the account as it was read before, the closed copies look like the user's own
    result = card = None
    try:
        result, card = await run_blocking_db(_totals, user_id, mirror_id, network)
    except Exception:  # noqa: BLE001 - it has stopped, and that is what the user must hear
        logger.warning("result of copy %s not readable user=%s", mirror_id, user_id, exc_info=True)
    screen = screens.copy_stopped(trader=trader, result=result, network=network, ended=ended)
    return await _with_card(user_id, screen, generate_type_b_card, card, run=card and card["run"])


async def _with_card(user_id: int, screen: screens.Screen, draw, card: Optional[dict],
                     **of) -> tuple[screens.Screen, Optional[bytes]]:
    if not card:
        return screen, None
    if not await picture_wanted(user_id):
        return results.card_on_tap(screen, **of), None
    try:
        return screen, await run_blocking(draw, card)
    except Exception:  # noqa: BLE001 - the words carry the same figures
        logger.warning("PnL card could not be drawn user=%s", user_id, exc_info=True)
        return screen, None


async def report(bot, ending: copy_service.CopyEnding) -> bool:
    """Registered with ``copy_service.set_ending_sender``: what the copying itself has ended. Raises or
    returns False when nothing was sent; the service then sends its short text."""
    from src.nadobro.portfolio.pnl_card_builder import build_copy_trade_card_data
    from src.nadobro.portfolio.pnl_card_type_a import generate_type_a_card

    user_id, network, position = ending.user_id, ending.network, ending.position_id
    with language_context(await run_blocking_db(get_user_language, user_id)):
        if position is None:
            screen, png = await over(user_id, ending.mirror_id, network, ending.trader, ending.closed_by)
        else:
            await _sync(user_id, network)      # as in over()
            card = await run_blocking_db(build_copy_trade_card_data, user_id, network, position)
            if card.get("unsupported"):
                return False
            # The fees are recorded per copy, not per position.
            screen = results.copy_result(
                coin=card["base_symbol"], trader=ending.trader, network=network, before_fees=card["pnl"],
                fees=card["fees"], closed_by=ending.closed_by, copying=ending.copying)
            screen, png = await _with_card(user_id, screen, generate_type_a_card, card, copied=position)
        await deliver(Chat(bot, user_id), screen, png)
    return True


# ── typed text and buttons ──────────────────────────────────────

async def typed(t: Tap, what: str, text: str) -> bool:
    if what == "who":
        sent = text.strip()
        # Anything else is a question or a trade typed while the page is open.
        if not (sent.lower().startswith("0x") or kit.maybe_secret(sent) or (len(sent) >= 25 and " " not in sent)):
            return False
        t.context.user_data.pop(WAIT_KEY, None)
        await choose(t, sent)
        return True
    found = typed_number(text)
    page, *of_copy = what.split(":")
    kind = of_copy[-1] if of_copy else page
    if found is None or found[1] == "h" or (found[1] == "%" and kind not in LIMITS):
        return False
    number, unit = found
    t.context.user_data.pop(WAIT_KEY, None)      # answered; a page that asks again waits again
    if of_copy:
        await exit_of(t, *of_copy, number, percent=unit == "%")
    else:
        draft = _draft(t)
        await set_value(t, page, number / 100 * float(draft.total) if unit == "%" and draft else number)
    return True


async def tap(t: Tap) -> None:
    """x:copy:..."""
    what, *args = t.args or ("",)
    if what in FIELDS:
        await (set_value(t, what, amount(args[0])) if args else ask(t, what))
    elif what == "setup":
        await setup(t)
    elif what == "who":
        await who(t)
    elif what == "go":
        await go(t, args)
    elif what in ("run", "set") and args:
        await (run if what == "run" else settings)(t, args[0])
    elif what == "exit" and len(args) >= 3:
        await exit_of(t, *args[:3], *(amount(a) for a in args[3:4]))
    elif what == "stop" and len(args) >= 2:
        await stop_review(t, args[1])
    elif what in ("pause", "resume", "stopok") and len(args) >= 2:
        await {"pause": pause, "resume": resume, "stopok": stop_now}[what](t, *args[:2])
    else:
        await hub(t)


async def old_button(query, data: str, context, telegram_id: int) -> None:
    """copy:... in old and new messages. None of them starts, resumes or stops anything."""
    action, *args = data.split(":")[1:]
    t = Tap(telegram_id, context, "copy", (), query, query.message)
    if action == "lb":
        page = args[0] if args else "0"
        if page in ("follow", "view") and len(args) > 1:
            await choose(t, args[1])
        else:
            await top_traders(t, int(page) if page.isdigit() else 0)
    elif action in ("trader", "start") and args:
        found = await run_blocking_db(copy_service.get_available_traders, telegram_id)
        wallet = next((x["wallet"] for x in found if str(x["id"]) == args[0]), None)
        await (choose(t, wallet) if wallet else who(t))
    elif action in ("pause", "resume") and args:
        await run(t, args[0])
    elif action == "stop" and args:
        await stop_review(t, args[0])
    elif action == "exits" and args:
        await settings(t, args[0])
    elif action == "add_custom":
        await who(t)
    elif action == "confirm":
        await setup(t, changed=True)
    else:      # copy:hub, copy:dashboard, copy:clear and the pages of the old setup
        await hub(t)
