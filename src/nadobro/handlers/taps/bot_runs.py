"""The running Volume or Delta Neutral bot: its card, its stop and its result.

The figures are the ones its stop loss and take profit are judged by (``trading/live_session``).
A tap shows the last ones and reads new ones behind it.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from telegram.error import BadRequest, TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.handlers.taps import show as _show
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.screens import bots as screens
from src.nadobro.screens import daily, kit, results
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime, pending_cleanup
from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, normalize_strategy_id
from src.nadobro.trading import live_session
from src.nadobro.trading.session_resolver import resolve_current_strategy_session
from src.nadobro.users.settings_service import get_user_settings
from src.nadobro.users.user_service import get_user_readonly_client
from src.nadobro.venue import nado_sync

logger = logging.getLogger(__name__)

KEEP_SECONDS = 120.0                # older figures are not shown
FILLS_WAIT = (0, 3, 8, 15, 30)      # seconds between looks for the closing fills of a stopped run
SYNC_SECONDS = 25.0


def coin_of(product: str) -> str:
    """Volume trades the wrapped coin and is shown as the coin itself."""
    base = str(product or "").upper().removesuffix("-PERP").split("-")[0]
    return {"KBTC": "BTC", "WETH": "ETH"}.get(base, base)


def name_of(strategy: str) -> str:
    return {"vol": kit.word("Volume"), "dn": "Delta Neutral"}.get(strategy, "Market Maker")


# ── the message on the screen ───────────────────────────────────

def seq_of(message) -> int:
    """Grows with every tap in this chat: a later number means its reader has gone on."""
    from src.nadobro.handlers.callbacks import interaction_seq

    return interaction_seq(getattr(message, "chat_id", None) or 0)


async def redraw(message, screen: Screen, seq: int) -> bool:
    """Draw over ``message`` unless its reader has gone on to another screen. False: not drawn."""
    if message is None or seq_of(message) != seq or getattr(message, "photo", None):
        return False
    try:
        await _show._deliver(message.edit_text, screen)
    except BadRequest as exc:
        return "not modified" in str(exc).lower()
    except TelegramError:
        logger.info("screen not drawn again", exc_info=True)
        return False
    return True


def message_of(t: Tap, shown):
    """The message that ``t.show`` has drawn on."""
    return shown if hasattr(shown, "edit_text") else t.query.message if t.query is not None else None


# ── the run and its figures ─────────────────────────────────────

@dataclass(frozen=True)
class Run:
    user_id: int
    network: str
    strategy: str
    run_id: int
    state: dict
    conf: dict = field(default_factory=dict)      # the settings: the live run follows its exits
    session: Optional[dict] = None
    on: bool = True
    stopping: bool = False
    unfinished: bool = False      # it has stopped, but Nado has not confirmed all of the stop

    @property
    def coin(self) -> str:
        return coin_of(self.state.get("product") or "")

    @property
    def exits(self) -> tuple[Optional[float], Optional[float]]:
        """Stop loss and take profit in dollars. 0 is off."""
        margin = bot_runtime.run_margin(self.state) or 0.0
        sl, tp = (margin * x / 100 if margin or not x else None
                  for x in effective_sl_tp_pct(self.strategy, self.conf))
        return sl, tp

    @property
    def seconds(self) -> Optional[float]:
        started = epoch(self.state.get("started_at"))
        return None if started is None else max(0.0, time.time() - started)

    @property
    def waiting(self) -> bool:
        return self.strategy == "vol" and "market price" in str(self.state.get("last_error") or "")


@dataclass(frozen=True)
class Figures:
    """None is unknown, never zero."""
    at: Optional[float] = None
    result: Optional[float] = None         # after the fees and the funding so far
    end_result: Optional[float] = None     # after the closing fees too
    size: Optional[float] = None           # Volume: what it holds. Delta Neutral: what it bought
    value: Optional[float] = None
    traded: Optional[float] = None
    orders: Optional[int] = None
    shorted: Optional[float] = None
    shorted_value: Optional[float] = None
    funding: Optional[float] = None
    closes_at: Optional[float] = None


_figures: dict[tuple[int, str, int], Figures] = {}


def epoch(value) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value) or None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, ValueError):
        return None


def read_run(user_id: int) -> Optional[Run]:
    """The last Volume or Delta Neutral run on the network the user is on. RAISES when unreadable."""
    network, settings = get_user_settings(user_id)
    state = bot_runtime.get_user_bot_state(user_id, network) or {}
    strategy = normalize_strategy_id(str(state.get("strategy") or ""))
    if strategy not in ("vol", "dn"):
        return None
    session = resolve_current_strategy_session(user_id, network, strategy, state=state)
    run_id = int(state.get("strategy_session_id") or (session or {}).get("id") or 0)
    on = bool(state.get("running"))
    return Run(user_id, network, strategy, run_id, state, (settings.get("strategies") or {}).get(strategy) or {},
               session, on, bot_runtime.is_stop_in_progress(user_id, network),
               not on and _is_unfinished(user_id, network, run_id))


def _is_unfinished(user_id: int, network: str, run_id: int) -> bool:
    return any(str(entry.get("run_id") or "") == str(run_id)
               for _key, entry in pending_cleanup.list_entries(user_id, network))


def read_figures(r: Run) -> Figures:
    """Blocking: asks Nado, through the budgeted reads."""
    if not r.session:
        return Figures()
    from src.nadobro.quant.sltp_overshoot import close_fee_rate

    client = get_user_readonly_client(r.user_id, network=r.network)
    now = time.time()
    if r.strategy == "vol":
        snap = live_session.get_live_session_snapshot(r.user_id, r.network, r.session, state=r.state, client=client)
        booked = not snap.get("result_unknown")
        held = float(snap.get("net_base") or 0) if booked and not snap.get("position_unknown") else None
        value = None if held is None else float(snap.get("position_value") or 0)
        result = None if held is None else float(snap["session_pnl_net"])
        found = Figures(now, result, None if result is None else result - value * close_fee_rate(), held, value,
                        float(snap["volume"]) if booked else None, int(snap.get("open_orders") or 0))
    else:
        both = live_session.get_dn_run_result(r.user_id, r.network, r.session, state=r.state, client=client)
        if both is None:
            return Figures()
        (bought, bought_value), (short, short_value) = both["legs"]
        opened, hold = epoch(both["last_fill_at"]), float(r.state.get("dn_hold_seconds") or 0)
        result = both["session_pnl_net"]
        found = Figures(
            now, result, result - both["position_value"] * close_fee_rate(), bought, bought_value,
            both["volume"], None, abs(short), abs(short_value),
            -float(r.session.get("total_funding_paid") or 0),
            opened + hold if bought and short and opened and hold else None)
    _figures[(r.user_id, r.network, r.run_id)] = found
    return found


def _known(r: Run) -> Figures:
    found = _figures.get((r.user_id, r.network, r.run_id)) or Figures()
    return found if time.time() - (found.at or 0) < KEEP_SECONDS else Figures()


# ── the card and the check before a stop ────────────────────────

def _as_line(r: Run, f: Figures) -> daily.Run:
    size = f.size if r.strategy == "vol" else 0 if f.size == 0 and f.shorted == 0 else None
    return daily.Run(bot=name_of(r.strategy), coin=r.coin, run_id=r.run_id, state=daily.STOPPING, size=size)


def card(r: Run, f: Figures) -> Screen:
    if r.stopping:
        return daily.stopping(_as_line(r, f), network=r.network)
    sl, tp = r.exits
    shown = {"market": r.coin, "result": f.result, "stop_loss": sl, "take_profit": tp, "seconds": r.seconds,
             "run_id": r.run_id, "network": r.network, "updated_at": f.at}
    if r.strategy == "dn":
        closes_in = None if f.closes_at is None else max(0.0, f.closes_at - time.time())
        return screens.dn_running(funding=f.funding, bought=f.size, bought_value=f.value, shorted=f.shorted,
                                  shorted_value=f.shorted_value, closes_in=closes_in, **shown)
    shown |= {"traded": f.traded, "target": r.state.get("target_volume_usd"), "held": f.size, "held_value": f.value}
    if r.waiting:
        return screens.volume_waiting(**{**shown, "seconds": None})
    return screens.volume_running(open_orders=f.orders, **shown)


def _stop_page(r: Run, f: Figures) -> Screen:
    if r.stopping:
        return card(r, f)
    if r.strategy == "dn":
        return screens.dn_stop(market=r.coin, bought=f.size, bought_value=f.value, shorted=f.shorted,
                               shorted_value=f.shorted_value, funding=f.funding, result=f.end_result,
                               run_id=r.run_id, network=r.network, updated_at=f.at)
    return screens.volume_stop(market=r.coin, held=f.size, held_value=f.value, traded=f.traded,
                               target=r.state.get("target_volume_usd"), result=f.end_result, run_id=r.run_id,
                               network=r.network, updated_at=f.at)


async def _load(t: Tap) -> tuple[bool, Optional[Run]]:
    """False: not readable, and the user was told."""
    try:
        return True, await run_blocking_db(read_run, t.telegram_id)
    except Exception:  # noqa: BLE001 - nobody may say "no bot is running" now
        logger.warning("bot of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read(kit.OPEN_BOT))
        return False, None


async def _draw(t: Tap, r: Optional[Run], build: Callable[[Run, Figures], Screen]) -> None:
    if r is None or not (r.on or r.stopping):
        network = await t.network()
        await t.show(screens.other_bots(network=network) if network else screens.not_read(kit.OTHER_BOTS))
        return
    screen = build(r, _known(r))
    message = message_of(t, await t.show(screen))
    if message is not None and not r.stopping:
        fire_and_forget(_again(r, build, message, seq_of(message)), name=f"bot-card-{t.telegram_id}")


async def _again(r: Run, build, message, seq: int) -> None:
    try:
        fresh = await run_blocking_sdk(read_figures, r)
    except Exception:  # noqa: BLE001 - what is on the screen stays, with its time
        logger.info("figures of run %s not readable", r.run_id, exc_info=True)
        return
    if fresh.at is not None:
        await redraw(message, build(r, fresh), seq)


async def running(t: Tap) -> None:
    """The running Volume or Delta Neutral bot. The list of bots when neither runs."""
    readable, r = await _load(t)
    if readable:
        await _draw(t, r, card)


async def draw_over(user_id: int, message, seq: int) -> None:
    """The bot that has just started, over its "Starting" message."""
    try:
        r = await run_blocking_db(read_run, user_id)
    except Exception:  # noqa: BLE001 - "Starting" stays; its button opens the bot
        logger.warning("bot of user=%s not readable after its start", user_id, exc_info=True)
        return
    if r is not None and r.on and await redraw(message, card(r, _known(r)), seq):
        await _again(r, card, message, seq)


RUNS = object()


async def after_failed_start(user_id: int, before) -> object:
    """What a start that failed has left: RUNS, a Screen for what Nado has not confirmed, or None for
    nothing. ``before`` is the run that was the last one until then."""
    try:
        r = await run_blocking_db(read_run, user_id)
    except Exception:  # noqa: BLE001 - the reason of the failure is said all the same
        logger.warning("bot of user=%s not readable after a failed start", user_id, exc_info=True)
        return None
    if r is None or r.run_id == int(before or 0):
        return None
    return RUNS if r.on else _unknown(r) if r.unfinished else None


# ── the stop ────────────────────────────────────────────────────

_stopping: set[tuple[int, str, int]] = set()


async def stop_review(t: Tap, tag: str, run: str) -> None:
    readable, r = await _load(t)
    if readable:
        await _draw(t, r, _stop_page)


async def stop_now(t: Tap, tag: str, run: str) -> None:
    """Stop the run this button was drawn for. A stop is never refused for old figures; for another
    run or network the check is drawn again and nothing is stopped."""
    readable, r = await _load(t)
    if not readable:
        return
    if r is None or NETWORK.get(tag) != r.network or str(r.run_id) != run \
            or not (r.on or r.stopping or r.unfinished):
        await _draw(t, r, _stop_page)
        return
    key = (r.user_id, r.network, r.run_id)
    again = key in _stopping or r.stopping
    f = _known(r)
    if not again:
        _stopping.add(key)
    try:
        message = message_of(t, await t.show(daily.stopping(_as_line(r, f), network=r.network)))
    except TelegramError:      # the stop does not depend on Telegram
        logger.warning("progress of a stop not drawn user=%s", t.telegram_id, exc_info=True)
        message = t.query.message if t.query is not None else t.message
    if not again:
        fire_and_forget(_stop(r, key, message, seq_of(message)), name=f"bot-stop-{t.telegram_id}")


async def _stop(r: Run, key: tuple, message, seq: int) -> None:
    try:
        ok, said = await run_blocking_sdk(bot_runtime.stop_user_bot, r.user_id, True)
        # Trying the rest of an earlier stop again answers False when nothing is left to do.
        ok = ok or r.unfinished
        logger.info("stop of run %s user=%s ok=%s: %s", r.run_id, r.user_id, ok, said)
    except Exception:  # noqa: BLE001 - said as "not confirmed" below
        logger.exception("stop of run %s failed user=%s", r.run_id, r.user_id)
        ok = False
    finally:
        _stopping.discard(key)
    try:
        screen, png = await _finished(r) if ok else (await _not_confirmed(r), None)
    except Exception:  # noqa: BLE001 - the user must hear something, and nothing is known
        logger.exception("the end of run %s could not be read user=%s", r.run_id, r.user_id)
        screen, png = _unknown(r), None
    await deliver(message, screen, png, seq)


async def _sync(r: Run) -> bool:
    """Read the account from Nado, fills included."""
    try:
        await asyncio.wait_for(
            nado_sync.sync_user(r.user_id, network=r.network, reason="refresh", force=True), SYNC_SECONDS)
        return True
    except Exception:  # noqa: BLE001 - what was not read is unknown
        logger.warning("account of user=%s not readable after a stop", r.user_id, exc_info=True)
        return False


def _unknown(r: Run) -> Screen:
    return results.stop_unconfirmed(strategy=r.strategy, coin=r.coin, network=r.network, run=r.run_id,
                                    closed=None, cancelled=None)


async def _not_confirmed(r: Run) -> Screen:
    """What is left of a stop that Nado did not confirm."""
    since = time.time()
    if r.strategy != "dn" or not await _sync(r):
        return _unknown(r)
    f = await run_blocking_sdk(read_figures, r)
    if (f.at or 0) < since or bool(f.size) == bool(f.shorted):
        return _unknown(r)
    side, size, value = ("long", f.size, f.value) if f.size else ("short", f.shorted, f.shorted_value)
    return screens.dn_one_side(market=r.coin, side=side, size=size, value=value, network=r.network)


def _totals(r: Run) -> Optional[dict]:
    """The figures of the PnL card and the number of fills. None while closing fills are missing."""
    from src.nadobro.models import database as db
    from src.nadobro.portfolio.pnl_card_builder import _net_funding_usd, build_type_b_card_data

    # The stop saved its totals before it closed what was open.
    db.rollup_session_from_trades(r.run_id, r.network)
    db.rollup_engine_session_pnl_funding(r.run_id, r.network)
    metrics = db.get_session_live_metrics(r.run_id, r.network, user_id=r.user_id)
    f = read_figures(r)
    # What is left after a sale was rounded to the market's step, below a dollar, is nothing.
    if not metrics or metrics.get("unreadable") or f.at is None or f.value is None \
            or max(f.value, f.shorted_value or 0) >= 1:
        return None
    session = db.get_strategy_session_by_id(r.run_id, user_id=r.user_id, network=r.network) or {}
    return {"card": build_type_b_card_data(r.user_id, r.network, r.run_id), "fills": int(metrics.get("fills") or 0),
            "funding": float(_net_funding_usd(session, r.network)) if r.strategy == "dn" else 0.0}


async def _finished(r: Run) -> tuple[Screen, Optional[bytes]]:
    """The result with its PnL card."""
    from src.nadobro.portfolio.pnl_card_type_b import generate_type_b_card

    if await run_blocking_db(_is_unfinished, r.user_id, r.network, r.run_id):
        return await _not_confirmed(r), None
    totals = None
    for wait in FILLS_WAIT:
        await asyncio.sleep(wait)
        if await _sync(r):
            totals = await run_blocking_sdk(_totals, r)
        if totals:
            break
    if totals is None and r.unfinished:      # the second try only cancels: a position may be left
        return await _not_confirmed(r), None
    if totals and not totals["fills"]:
        return results.nothing_traded(strategy=r.strategy, coin=r.coin, network=r.network, ended="user"), None
    facts: dict = {"coin": r.coin, "network": r.network, "run": r.run_id, "before_fees": None, "fees": None,
                   "ended": "user"}
    png = None
    if totals:
        shown = totals["card"]
        # The card of Delta Neutral prints the result after fees, the one of Volume before them.
        facts |= {"fees": shown["net_fees"],
                  "before_fees": shown["pnl"] + (shown["net_fees"] if r.strategy == "dn" else 0)}
        try:
            png = await run_blocking(generate_type_b_card, shown)
        except Exception:  # noqa: BLE001 - the words carry the same figures
            logger.warning("PnL card of run %s could not be drawn", r.run_id, exc_info=True)
    if r.strategy == "dn":
        return results.delta_neutral_result(funding=totals and totals["funding"], **facts), png
    return results.volume_result(traded=totals and totals["card"]["volume"], **facts), png


async def deliver(message, screen: Screen, png: Optional[bytes], seq: int) -> None:
    if message is None:
        return
    if png is not None:
        try:
            await message.reply_photo(photo=io.BytesIO(png), caption=screen.text, parse_mode=screen.parse_mode,
                                      reply_markup=screen.keyboard)
            return
        except TelegramError:
            logger.warning("PnL card not sent, sending its words", exc_info=True)
    if not await redraw(message, screen, seq):
        await _show.send(message, screen)


# ── the side that is left ───────────────────────────────────────

async def close_side(t: Tap, tag: str, market: str, side: str) -> None:
    """The review that sells the coins or closes the short. Sends nothing itself."""
    from src.nadobro.handlers.taps import router

    try:
        trade = router._module("tr")
        size = float(t.args[-1])
    except (ModuleNotFoundError, ValueError):
        trade = None
    there = Tap(t.telegram_id, t.context, "tr", ("close", tag, market, "all"), t.query, t.message)
    if trade is not None and side == "short":
        await trade.tap(there)
    elif trade is not None and side == "long" and await t.still_on(tag):
        await trade.open_ticket(there, coin=market, spot=True, long=False, by=("size", size), review=True)
    else:
        from src.nadobro.handlers.callbacks import _handle_portfolio

        await _handle_portfolio(t.query, "portfolio:view", t.telegram_id)
