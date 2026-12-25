"""The Market Maker's start card, its pages, the review and the start (``x:mm``).

The callbacks are listed in ``screens/market_maker.py``. A page is drawn from the saved
record and from what is already known about the account. When that is missing or old, it is
read in the background and the page is drawn again, unless the user has moved on.
"""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN
from types import SimpleNamespace
from typing import Callable, Optional

from telegram.error import TelegramError

from src.nadobro.config import get_nado_builder_routing_config, get_perp_products, get_product_id
from src.nadobro.core.async_utils import fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.handlers.account import bot_name
from src.nadobro.handlers.network_guard import normalize_network
from src.nadobro.handlers.taps.router import WAIT_KEY, Tap
from src.nadobro.i18n import localize_text
from src.nadobro.screens import daily, kit
from src.nadobro.screens import market_maker as mm
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime
from src.nadobro.strategy.market_maker import LIMITS, MarketMaker, engine_settings
from src.nadobro.strategy.market_maker_plan import Market, Plan, largest_margin, most_orders, needed_balance, plan, read_market
from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, overlay_applies
from src.nadobro.strategy.start_guards import Refusal, StartFacts, account_refusal, settings_refusal
from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES
from src.nadobro.trading.trading_readiness import check_trading_readiness
from src.nadobro.users.settings_service import get_market_maker, update_market_maker
from src.nadobro.users.user_service import ensure_active_wallet_ready, get_user_readonly_client
from src.nadobro.utils.text_intent import plain_numbers
from src.nadobro.venue.product_catalog import get_product_maker_fee_rate, get_product_taker_fee_rate

logger = logging.getLogger(__name__)

CARD_AGE = 30        # seconds; a card with older account figures reads them again
CHECK_AGE = 10       # seconds; an older account read is not good enough for a review
REVIEW_AGE = 300     # seconds; the green button of an older review draws a new one
LARGEST_GAP, LARGEST_PERCENT, SMALLEST_PERCENT = 2, 100, 0.1
STARTED = "mm_started"      # user_data: the green button that was used last

# page -> field of the record
FIELDS = {"coin": "coin", "mode": "mode", "margin": "margin", "leverage": "leverage", "stop": "stop_pct",
          "orders": "orders", "gap": "gap_pct", "profit": "profit_pct", "time": "minutes"}
TYPED = {"market", "margin", "leverage", "stop", "orders", "gap", "profit", "time"}

_N = r"(\d+(?:\.\d+)?)"
_ANSWER = {
    "margin": re.compile(rf"\$?\s*{_N}\s*(?:\$|usd[tc]?0?|dollars?)?"),
    "leverage": re.compile(rf"x?\s*{_N}\s*x?"),
    "stop": re.compile(rf"[-−]?\s*{_N}\s*%?"),
    "orders": re.compile(rf"{_N}\s*(?:orders?)?"),
    "gap": re.compile(rf"{_N}\s*%?"),
    "profit": re.compile(rf"\+?\s*{_N}\s*%?"),
    "time": re.compile(rf"{_N}\s*(h|hrs?|hours?|m|mins?|minutes?)?"),
}


# ── what is known now ───────────────────────────────────────────

@dataclass(frozen=True)
class View:
    """The saved record and what is known about it, without asking Nado."""

    network: str
    record: MarketMaker
    conf: dict
    market: Optional[Market]        # None: Nado does not list the coin on this network
    plan: Optional[Plan]
    facts: Optional[StartFacts]     # the account as read last
    price: Optional[float]

    @property
    def setup(self) -> mm.Setup:
        r, p = self.record, self.plan
        own_stop = OVERLAY_DRAWDOWN_CAP_PCT if not r.stop_pct and overlay_applies(r.mode) else 0
        return mm.Setup(
            network=self.network, coin=r.coin, mode=r.mode, margin=r.margin,
            leverage=p.leverage if p else r.leverage, stop_pct=r.stop_pct, safety_pct=own_stop,
            orders=p.orders if p else None, stop_limits_orders=bool(p and p.stop_limits_orders),
            count=p.count if p else None, order_size=p.order_size if p else None, count_chosen=r.orders,
            gap_pct=r.gap_pct, profit_pct=r.profit_pct, minutes=r.minutes,
            trigger_orders=self.market.trigger_orders if self.market else True,
            trend_gap_pct=p.trend_gap_pct if p else 0, trend_waits=bool(p and p.trend_waits),
            trend_count=p.trend_count if p else 0, trend_order_size=p.trend_order_size if p else 0,
            smallest_order=self.market.min_order if self.market else None,
        )

    @property
    def free(self) -> Optional[float]:
        return self.facts.free if self.facts else None

    @property
    def read_at(self) -> Optional[float]:
        return self.facts.read_at if self.facts else None

    @property
    def needs(self) -> Optional[float]:
        limit = float(self.conf.get("inventory_soft_limit_usd") or 0)
        return needed_balance(self.record.margin, self.plan.leverage, limit) if self.plan else None

    @property
    def smallest_gap(self) -> Optional[float]:
        """The least this mode runs with: automatic, or chosen by the user."""
        if self.plan is None or self.market is None:
            return None
        if not self.record.gap_pct:
            return self.plan.smallest_gap_pct
        least = replace(self.record, gap_pct=LIMITS["gap_pct"][0])
        return plan(self.record.mode, engine_settings(least), self.market).gap_pct

    def range(self, what: str) -> tuple[Optional[float], Optional[float]]:
        """The smallest and largest value a page accepts. None = not known."""
        if what == "margin":
            most = None if self.free is None or self.plan is None else largest_margin(self.free, self.plan.leverage)
            return self.plan.smallest_margin if self.plan else None, most
        if what == "leverage":
            return LIMITS["leverage"][0], self.market.max_leverage if self.market else None
        if what == "orders":
            return LIMITS["orders"][0], most_orders(self.record, self.market) if self.market else None
        if what == "gap":
            return self.smallest_gap, LARGEST_GAP
        return LIMITS["minutes"] if what == "time" else (SMALLEST_PERCENT, LARGEST_PERCENT)


_prices: dict[tuple[int, str], tuple[str, float]] = {}      # the price read together with the account


def _load(telegram_id: int) -> View:
    """Raises when the record cannot be read."""
    network, record = get_market_maker(telegram_id)
    if normalize_network(network) is None:
        raise RuntimeError("the network could not be read")
    conf = engine_settings(record)
    listed = get_product_id(record.coin, network=network) is not None
    market = read_market(record.coin, network) if listed else None
    coin, price = _prices.get((telegram_id, network), ("", 0.0))
    return View(
        network=network, record=record, conf=conf, market=market,
        plan=plan(record.mode, conf, market) if market else None,
        facts=bot_runtime.last_start_facts(telegram_id, network, record.coin),
        price=price if coin == record.coin and price > 0 else None,
    )


def _look(telegram_id: int, network: str, coin: str) -> None:
    """Read the account and the price from Nado."""
    bot_runtime.read_start_facts(telegram_id, network, coin)
    client = get_user_readonly_client(telegram_id, network=network)
    product_id = get_product_id(coin, network=network)
    if client is not None and product_id is not None:
        _prices[(telegram_id, network)] = (coin, float(client.get_market_price(product_id).get("mid") or 0))


_looking: dict[tuple[int, str, str], object] = {}


async def _look_once(telegram_id: int, v: View) -> None:
    """Several taps in a row share one read."""
    key = (telegram_id, v.network, v.record.coin)
    task = _looking.get(key)
    if task is None:
        task = _looking[key] = fire_and_forget(run_blocking_sdk(_look, *key), name="mm-account")
    try:
        await task  # type: ignore[misc]
    finally:
        _looking.pop(key, None)


# ── pages ───────────────────────────────────────────────────────

def _page(v: View, page: str, at: int = 0, run_margin: Optional[float] = None) -> Screen:
    """``run_margin``: the margin of the Market Maker that runs now, when one does."""
    s = v.setup
    running = bool(run_margin)
    if run_margin:
        s = replace(s, margin=run_margin)
    if page == "market":
        return mm.markets(s, coins=get_perp_products(v.network), page_number=at)
    if page == "mode":
        return mm.modes(s)
    if page == "margin":
        low, high = v.range("margin")
        return mm.margin(s, free=v.free, smallest=low, largest=high)
    if page == "leverage":
        return mm.leverage(s, highest=v.range("leverage")[1], saved=v.record.leverage)
    if page == "stop":
        return mm.stop_loss(s, lowest=SMALLEST_PERCENT, highest=LARGEST_PERCENT, running=running)
    if page == "adv":
        return mm.advanced(s, smallest_gap=v.smallest_gap, stops_adding_at=v.plan.stops_adding_at if v.plan else None,
                           holds_at_most=v.plan.holds_at_most if v.plan else None)
    if page == "orders":
        return mm.order_count(s, most=v.range("orders")[1])
    if page == "gap":
        return mm.order_gap(s, smallest=v.smallest_gap, largest=LARGEST_GAP)
    if page == "profit":
        return mm.take_profit(s, lowest=SMALLEST_PERCENT, highest=LARGEST_PERCENT, running=running)
    if page == "time":
        return mm.time_limit(s, most_hours=LIMITS["minutes"][1] // 60)
    return mm.start_card(s, needs=v.needs, free=v.free, price=v.price, updated_at=v.read_at, moved=v.record.moved)


def _shown(what: str, value: float) -> str:
    if what == "margin":
        return kit.dollars(value)
    if what == "leverage":
        return kit.times(value)
    if what == "orders":
        return kit.plain(value)
    return kit.lasted(value * 60) if what == "time" else kit.percent(value)


def _checked(v: View, what: str, value, may_be_off: bool):
    """``value`` as it is saved. ``ValueError`` when the page does not offer it."""
    if what == "coin":
        if str(value).upper() not in {c.upper() for c in get_perp_products(v.network)}:
            raise ValueError("not listed")
        return value
    if what == "mode":
        return value        # the record knows its modes
    number = float(value)
    if what == "margin" and math.isfinite(number):
        number = float(kit.cents(number, ROUND_DOWN))       # what the screens show is what runs
    low, high = v.range(what)
    if number == 0 and may_be_off and what in ("stop", "orders", "gap", "profit", "time"):
        return number
    if not math.isfinite(number) or number < (low or 0) or (high is not None and number > high):
        raise ValueError("out of range")
    return number


def _save(telegram_id: int, what: str, value, may_be_off: bool = True) -> bool:
    """False when this value may not be set: nothing is saved then."""
    try:
        update_market_maker(telegram_id, **{FIELDS[what]: _checked(_load(telegram_id), what, value, may_be_off)})
    except ValueError:
        return False
    return True


def _run_margin(telegram_id: int, network: str) -> Optional[float]:
    """The margin of the run that follows the saved stop loss and take profit, or None without one.
    Their percent is of that margin, not of the margin saved for the next start."""
    run = bot_runtime.run_in_the_way(telegram_id, network)
    if run is None or run["stopping"] or run["strategy"] not in MARKET_MAKING_STRATEGIES:
        return None
    return run.get("margin")


def _build(telegram_id: int, page: str, at: int, note, moved: bool = False) -> tuple[Optional[View], Screen]:
    try:
        v = _load(telegram_id)
        if moved:       # announced a moment ago, and already marked as seen
            v = replace(v, record=replace(v.record, moved=True))
        screen = _page(v, page, at, _run_margin(telegram_id, v.network) if page in ("stop", "profit") else None)
    except Exception:  # noqa: BLE001 - unknown is said, never shown as the defaults
        logger.warning("market maker setup unreadable user=%s", telegram_id, exc_info=True)
        return None, mm.unread()
    return v, screen if note is None else mm.with_note(screen, note)


async def _show(t: Tap, screen: Screen) -> None:
    """Draw it, and keep hold of a new message, so that later figures go into that one."""
    sent = await t.show(screen)
    if sent is not None and (t.query is None or getattr(t.query.message, "photo", None)):
        t.query = SimpleNamespace(message=sent, edit_message_text=sent.edit_text, data="")


async def _draw(t: Tap, page: str, at: int = 0, note=None) -> None:
    v, screen = await run_blocking(_build, t.telegram_id, page, at, note)
    await _show(t, screen)
    if v is None:
        return
    if page in TYPED:
        t.wait_for(page, v.network)
    if page == "card" and v.record.moved:
        await run_blocking_db(update_market_maker, t.telegram_id, moved=False)
    if page in ("card", "margin") and v.market and not _fresh(v.facts, CARD_AGE, needs=("free",)):
        fire_and_forget(_draw_again(
            t, v, _moved_on(t), lambda: _build(t.telegram_id, page, at, note, v.record.moved)[1]), name="mm-figures")


def _fresh(facts: Optional[StartFacts], age: float, needs=("position", "orders", "desk_plans", "free")) -> bool:
    return (facts is not None and time.time() - facts.read_at <= age
            and all(getattr(facts, name) is not None for name in needs))


def _moved_on(t: Tap) -> Callable[[], bool]:
    """Whether the user has tapped any other button in this chat since now."""
    from src.nadobro.handlers.callbacks import interaction_seq

    chat = getattr(t.query.message, "chat_id", None) or t.telegram_id  # type: ignore[attr-defined]
    seq = interaction_seq(chat)
    return lambda: interaction_seq(chat) != seq


async def _draw_again(t: Tap, v: View, moved_on: Callable[[], bool], build: Callable[[], Screen]) -> None:
    try:
        await _look_once(t.telegram_id, v)
    except Exception:  # noqa: BLE001 - the page then says what is missing
        logger.warning("market maker account read failed user=%s", t.telegram_id, exc_info=True)
    if not moved_on():
        screen = await run_blocking(build)
        if not moved_on():
            await _show(t, screen)


# ── the review ──────────────────────────────────────────────────

def _not_started(v: View, reason: str, detail: str = "") -> Screen:
    run = daily.Run(bot="Market Maker", coin=v.record.coin, mode=mm.MODES[v.record.mode])
    return daily.start_refused(run, reason, network=v.network, setup=mm.CARD, detail=localize_text(detail))


def _cannot_trade(telegram_id: int, v: View) -> Optional[Screen]:
    """Setup not finished, no wallet, or new trades paused."""
    ready = check_trading_readiness(telegram_id, require_wallet=False)
    if not ready.ok:
        return _not_started(v, daily.PAUSED if ready.code == "trading_paused" else ready.code, ready.reason)
    ok, why = ensure_active_wallet_ready(telegram_id, verify_on_chain=False)
    return None if ok else _not_started(v, "wallet", why)


def _refused(v: View, refusal: Refusal) -> Screen:
    s, why, r = v.setup, refusal.reason, refusal.values
    if why == "no_trigger_orders":
        return mm.refuse_reverse_grid(s)
    if why == "small_margin":
        return mm.refuse_small_margin(s, smallest=r["smallest"], smallest_order=r["smallest_order"])
    if why == "leverage":
        return mm.refuse_leverage(s, safe_leverage=r["safe_leverage"], safe_stop_pct=r["safe_stop_pct"])
    if why == "tight_stop":
        works = r["works_from_pct"]
        return mm.refuse_tight_stop(s, first_fees=r["first_fees"],
                                    works_from_pct=works if works <= LARGEST_PERCENT else None)
    if why == "position":
        size = r["size"]
        return mm.refuse_position(s, is_long=size > 0, size=abs(size),
                                  value=None if v.price is None else abs(size) * v.price)
    if why == "orders":
        return mm.refuse_orders(s, count=r["count"])
    if why == "balance":
        return mm.refuse_balance(s, needs=r["needs"], free=r["free"], fits=_fit(v))
    if why == "desk_plan":
        return _not_started(v, why, bot_runtime.refusal_text(refusal, v.record.coin, v.record.mode))
    return mm.refuse_unread(s)


def _fit(v: View) -> Optional[mm.Fit]:
    """The largest margin that the free balance covers, in whole dollars where that is enough."""
    low, high = v.range("margin")
    if low is None or high is None or high < low or v.market is None:
        return None
    margin = float(math.floor(high)) if math.floor(high) >= low else high
    return mm.Fit(margin, plan(v.record.mode, engine_settings(replace(v.record, margin=margin)), v.market).orders)


def _in_the_way(telegram_id: int, v: View) -> Optional[Screen]:
    """What stops a start whatever the account holds."""
    if v.market is None:
        return mm.with_note(_page(v, "market"), mm.not_listed(v.setup))
    refusal = _cannot_trade(telegram_id, v)
    if refusal is not None:
        return refusal
    run = bot_runtime.run_in_the_way(telegram_id, v.network)
    if run is not None:
        return mm.refuse_running(network=v.network, bot=bot_name(run["strategy"]), coin=run["product"],
                                 stopping=run["stopping"])
    refused = settings_refusal(v.record.mode, v.conf, v.market)
    return _refused(v, refused) if refused else None


def _fees(coin: str, network: str) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """In percent of a trade: the cheapest, the dearest, and Nadobro's part of both. None = not known."""
    try:
        part = float(get_nado_builder_routing_config(network)[1]) / 1000     # 10 units = 0.01%
    except ValueError:      # not configured: the start refuses too
        return None, None, None
    maker, taker = get_product_maker_fee_rate(coin, network=network), get_product_taker_fee_rate(coin, network=network)
    if maker is None or taker is None:
        return None, None, None
    return min(maker, taker) * 100 + part, max(maker, taker) * 100 + part, part


def _judge(telegram_id: int, changed: bool, looked: bool) -> tuple[Optional[View], Screen, bool]:
    """The review, or why this setup cannot start. True at the end: the account must be read
    first, and the screen says so. ``looked``: that was just tried."""
    try:
        v = _load(telegram_id)
        screen = _in_the_way(telegram_id, v)
        if screen is not None:
            return v, screen, False
        waits = not looked and not _fresh(v.facts, CHECK_AGE)
        if not waits:
            facts = v.facts if _fresh(v.facts, CARD_AGE, needs=()) else StartFacts(read_at=time.time())
            refused = account_refusal(v.record.mode, v.conf, v.market, facts)  # type: ignore[arg-type]
            if refused:
                return v, _refused(v, refused), False
        low, high, part = _fees(v.record.coin, v.network)
        return v, mm.review(v.setup, fee_low=low, fee_high=high, nadobro_fee=part, smallest_gap=v.smallest_gap,
                            updated_at=None if waits else v.read_at, changed=changed), waits
    except Exception:  # noqa: BLE001 - unknown never gets a green button
        logger.warning("market maker review failed user=%s", telegram_id, exc_info=True)
        return None, mm.unread(), False


async def _review(t: Tap, changed: bool = False) -> None:
    from src.nadobro.handlers.taps.start import not_connected

    try:
        if await not_connected(replace(t, area="start")):
            return
    except TelegramError:
        raise
    except Exception:  # noqa: BLE001 - as in _judge
        logger.warning("market maker review: user=%s not readable", t.telegram_id, exc_info=True)
        await _show(t, mm.unread())
        return
    v, screen, waits = await run_blocking(_judge, t.telegram_id, changed, False)
    await _show(t, screen)
    if v is not None and v.market is None:
        t.wait_for("market", v.network)
    if v is not None and waits:
        fire_and_forget(_draw_again(
            t, v, _moved_on(t), lambda: _judge(t.telegram_id, changed, True)[1]), name="mm-review")


# ── the start ───────────────────────────────────────────────────

async def _go(t: Tap, tag: str = "", code: str = "", read_at: str = "") -> None:
    """The green button. It starts what its review showed, or draws the review again."""
    if t.context.user_data.get(STARTED) == t.args:  # type: ignore[attr-defined]
        return      # the second tap of a double tap: this start is under way or answered
    v, _ = await run_blocking(_build, t.telegram_id, "card", 0, None)
    recent = read_at.isdigit() and 0 <= time.time() - int(read_at) <= REVIEW_AGE
    # The code holds the network too, so a card of the other network never matches.
    if (v is None or v.market is None or not recent or code != mm.setup_code(v.setup)
            or not await t.still_on(tag)):
        await _review(t, changed=True)
        return
    t.context.user_data[STARTED] = t.args  # type: ignore[attr-defined]
    try:
        await _show(t, mm.starting(v.setup))
    except Exception:
        t.context.user_data.pop(STARTED, None)  # type: ignore[attr-defined]
        raise
    fire_and_forget(_start(t, v, _left_this_message(t)), name="mm-start")


async def _start(t: Tap, v: View, left: Callable[[], bool]) -> None:
    try:
        ok, why = await run_blocking(bot_runtime.start_market_maker, t.telegram_id, v.network, v.record)
    except Exception:  # noqa: BLE001 - it may have started before it failed: look
        logger.exception("market maker start failed user=%s", t.telegram_id)
        why = ""
        try:
            ok = await run_blocking_db(bot_runtime.run_in_the_way, t.telegram_id, v.network) is not None
        except Exception:  # noqa: BLE001
            ok = True       # the bot card reads the state itself and says what it finds
    if not ok:
        t.context.user_data.pop(STARTED, None)  # type: ignore[attr-defined]  # nothing runs: it may be tapped again
    if left():
        if ok:
            return
        t.query, t.message = None, t.query.message  # type: ignore[attr-defined]
    if ok:
        from src.nadobro.handlers.taps import daily as bot_card

        await bot_card.bot(t)
    elif why == bot_runtime.SETUP_CHANGED:
        await _review(t, changed=True)
    else:
        await _show(t, await run_blocking(_why_not, t.telegram_id, v, why))


def _why_not(telegram_id: int, v: View, why: str) -> Screen:
    """The reason of a refused start, from what the start itself has read."""
    try:
        now = replace(v, facts=bot_runtime.last_start_facts(telegram_id, v.network, v.record.coin))
        screen = _in_the_way(telegram_id, now)
        if screen is not None:
            return screen
        if now.market and now.facts and _fresh(now.facts, CARD_AGE, needs=()):
            refused = account_refusal(v.record.mode, v.conf, now.market, now.facts)
            if refused:
                return _refused(now, refused)
    except Exception:  # noqa: BLE001 - the start's own words are still there
        logger.warning("market maker refusal unreadable user=%s", telegram_id, exc_info=True)
    return _not_started(v, "refused", why)


def _left_this_message(t: Tap) -> Callable[[], bool]:
    """Whether the user has tapped another button of this very message since now."""
    from src.nadobro.handlers.callbacks import last_tap

    message = t.query.message  # type: ignore[attr-defined]
    chat, this = getattr(message, "chat_id", None) or t.telegram_id, getattr(message, "message_id", None)
    here = last_tap(chat)       # the green button; a double tap is not leaving

    def left() -> bool:
        at, data = last_tap(chat)
        return at == this and data != here[1]
    return left


# ── entry points ────────────────────────────────────────────────

async def tap(t: Tap) -> None:
    what, *rest = t.args or ("card",)
    if what == "go":
        await _go(t, *rest[:3])
    elif what == "review":
        await _review(t)
    elif what == "market":
        await _draw(t, "market", int(rest[0]) if rest and rest[0].isdigit() else 0)
    elif what == "use" and len(rest) == 2 and rest[0] in FIELDS:
        await _set(t, *rest, then="review")
    elif what in FIELDS and rest:
        await _set(t, what, rest[0], then="card" if what == "coin" else what)
    else:
        await _draw(t, what if what in FIELDS and what != "coin" or what == "adv" else "card")


async def _set(t: Tap, what: str, value, then: str, typed_as: str = "") -> None:
    """Save one value and show the page again. A typed zero is not a way to switch something off."""
    try:
        saved = await run_blocking(_save, t.telegram_id, what, value, not typed_as)
    except Exception:  # noqa: BLE001 - nothing was saved
        logger.warning("market maker setting not saved user=%s", t.telegram_id, exc_info=True)
        await _show(t, mm.unread())
        return
    if not saved:
        await _draw(t, "market" if what == "coin" else what, note=_outside(what, value, typed_as))
    elif then == "review":
        await _review(t)
    else:
        await _draw(t, then)


def _outside(what: str, value, typed_as: str):
    if what in ("coin", "mode"):
        return None         # the page shows what there is
    try:
        number = float(value)
    except ValueError:
        return None
    return mm.outside(typed_as or _shown(what, number)) if math.isfinite(number) else None


def typed_percent(text: str) -> Optional[float]:
    """"5" or "5%", as an answer on a stop loss page."""
    match = _ANSWER["stop"].fullmatch(plain_numbers(text).strip())
    return float(match.group(1)) if match else None


async def typed(t: Tap, what: str, text: str) -> bool:
    if what == "market":
        coin = text.strip().upper().removeprefix("$").removesuffix("-PERP")
        network = await t.network()
        if network is None or coin not in {c.upper() for c in await run_blocking(get_perp_products, network)}:
            return False
        t.context.user_data.pop(WAIT_KEY, None)  # type: ignore[attr-defined]
        await _set(t, "coin", coin, then="card")
        return True
    match = _ANSWER[what].fullmatch(plain_numbers(text).strip().lower()) if what in _ANSWER else None
    if match is None:
        return False
    value = float(match.group(1))
    if what == "time":
        value = value if (match.group(2) or "h").startswith("m") else round(value * 60)
    await _set(t, what, value, then=what, typed_as=text.strip()[:20])
    return True


async def old_button(t: Tap, action: str, mode: str, coin: str = "") -> None:
    """A button of the former Grid, Mid, Reverse Grid and Dynamic Grid screens. It chooses its
    mode, and its coin when it named one. It never starts anything, and the number it carried
    is not saved: the user sees the new card first."""
    try:
        await run_blocking(_save, t.telegram_id, "mode", mode)
        if coin:
            await run_blocking(_save, t.telegram_id, "coin", coin)
    except Exception:  # noqa: BLE001 - nothing was saved
        logger.warning("market maker setup not saved user=%s", t.telegram_id, exc_info=True)
        await _show(t, mm.unread())
        return
    if action in ("start", "startok"):
        await _review(t)
    else:
        await _draw(t, "card")
