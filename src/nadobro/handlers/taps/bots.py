"""The list of the other bots, and Volume and Delta Neutral up to their start.

``screens/bots.py`` lists the buttons. What is chosen is saved at once, like every bot setting.
A page is drawn from what is saved and in memory; prices, funding and the free balance are read
behind the tap and the same message is drawn again. The running bot is in ``daily.py``, its stop
in ``stopping.py`` and ``endings.py``, copy trading in ``copying.py``.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Callable, Optional

from src.nadobro.config import (
    get_dn_pair, get_dn_products, get_spot_product_id, list_volume_spot_product_names,
)
from src.nadobro.core.async_utils import (
    fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk, run_blocking_sdk_capped,
)
from src.nadobro.handlers import account
from src.nadobro.handlers.account import bot_name, coin_of
from src.nadobro.handlers.taps import daily as bot_card
from src.nadobro.handlers.taps import stopping
from src.nadobro.handlers.taps.endings import deliver, message_of, redraw, run_number, seq_of
from src.nadobro.handlers.taps.router import NETWORK, WAIT_KEY, Tap
from src.nadobro.i18n import localize_text
from src.nadobro.screens import bots as screens
from src.nadobro.screens import daily, kit, results, start
from src.nadobro.screens.bots import DnSetup, VolumeSetup
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime, engine_runtime
from src.nadobro.strategy.strategy_registry import (
    SL_LIMITS, TP_LIMITS, effective_sl_tp_pct, normalize_strategy_id, session_margin_usd,
)
from src.nadobro.users.onboarding_service import is_new_onboarding_complete
from src.nadobro.users.settings_service import get_user_settings, update_user_settings
from src.nadobro.users.user_service import ensure_active_wallet_ready, get_user, get_user_readonly_client
from src.nadobro.utils.text_intent import plain_numbers

logger = logging.getLogger(__name__)

SETUP = {"vol": screens.VOLUME, "dn": screens.DN}
FRESH_SECONDS = 10.0        # younger prices are not read again behind a tap
KEEP_SECONDS = 60.0         # older ones are not shown
READ_SECONDS = 6.0          # how long a start waits for each of its last checks
# field -> (lowest, highest) of what is saved. Volume's order size: docs/volume_bot_taker_v4.md.
LIMITS = {
    ("vol", "session_margin_usd"): (100, 500), ("vol", "target_volume_usd"): (100, 100_000_000),
    ("dn", "fixed_margin_usd"): (1, 1_000_000), ("dn", "dn_hold_seconds"): (60, 86400), ("dn", "dn_cycles"): (1, 100),
}
WHOLE = {"dn_hold_seconds", "dn_cycles"}
EXITS = {"sl": ("sl_pct", SL_LIMITS), "tp": ("tp_pct", TP_LIMITS)}

_starting: dict[int, tuple[str, str, str]] = {}     # user -> (strategy, product, network) of a start at work


@dataclass(frozen=True)
class Saved:
    """The user's own records, for one of the two bots."""
    user_id: int
    network: str
    strategy: str
    product: str                   # "" when Nado lists none
    products: tuple[str, ...]
    conf: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    state: dict = field(default_factory=dict)
    linked: bool = True

    @property
    def running(self) -> str:
        return normalize_strategy_id(str(self.state.get("strategy") or "")) if self.state.get("running") else ""

    @property
    def live(self) -> bool:
        return self.running == self.strategy

    @property
    def coin(self) -> str:
        return coin_of(self.product, self.strategy)

    @property
    def margin(self) -> float:
        """What the stop loss and the take profit are a percent of: of the run while it is live."""
        if self.live:
            return bot_runtime.run_margin(self.state) or 0.0
        if self.strategy == "dn":
            return session_margin_usd(self.conf, "dn") or 100.0
        return bot_runtime.run_margin({**self.conf, "strategy": "vol"}) or 100.0

    def dollars(self, percent: float) -> Optional[Decimal]:
        return kit.cents(Decimal(str(self.margin)) * Decimal(str(percent)) / 100) if self.margin or not percent else None

    @property
    def exits(self) -> tuple[Optional[Decimal], Optional[Decimal]]:
        sl, tp = effective_sl_tp_pct(self.strategy, self.conf)
        return self.dollars(sl), self.dollars(tp)


@dataclass(frozen=True)
class Quotes:
    """What Nado says. None is unknown, never zero."""
    at: Optional[float] = None       # when the prices were read
    free: Optional[float] = None     # USDT0 in the account
    spot: Optional[dict] = None
    perp: Optional[dict] = None
    funding: Optional[float] = None  # a day, as a fraction, signed: plus is paid to a short


# ── reading ─────────────────────────────────────────────────────

def _read_saved(user_id: int, strategy: str, wanted: str) -> Saved:
    """RAISES when the records cannot be read: then no page may show a default as the user's choice."""
    user = get_user(user_id)
    network, settings = get_user_settings(user_id)
    products = tuple((get_dn_products if strategy == "dn" else list_volume_spot_product_names)(network=network) or ())
    state = bot_runtime.get_user_bot_state(user_id, network) or {}
    live = state.get("running") and normalize_strategy_id(str(state.get("strategy") or "")) == strategy
    product = str((state.get("product") if live else "") or wanted).upper().removesuffix("-PERP")
    if not live and product not in products:
        product = products[0] if products else ""
    return Saved(user_id, network, strategy, product, products, (settings.get("strategies") or {}).get(strategy) or {},
                 settings, state, bool(user and user.main_address))


async def _saved(t: Tap, strategy: str) -> Optional[Saved]:
    """None: not readable, and the user was told."""
    key = f"strategy_pair:{strategy}"
    try:
        saved = await run_blocking(_read_saved, t.telegram_id, strategy, str(t.context.user_data.get(key) or ""))
    except Exception:  # noqa: BLE001 - said on the screen
        logger.warning("settings of user=%s not readable", t.telegram_id, exc_info=True)
        await t.show(screens.not_read(SETUP[strategy]))
        return None
    if saved.product and not saved.live:
        t.context.user_data[key] = saved.product
    return saved


_quotes: dict[tuple, Quotes] = {}


def _cash(balance: dict) -> Optional[float]:
    if balance.get("pending") or not balance.get("exists"):
        return None
    held = balance.get("balances") or {}
    return float(held.get(0, held.get("0", 0)) or 0)


def free_usd(client, live: bool) -> Optional[float]:
    """USDT0 that is free in the account. None while it is not known."""
    try:
        return _cash(client.get_balance(cache_only=not live) or {})
    except Exception:  # noqa: BLE001 - shown as "loading"
        logger.info("balance not readable", exc_info=True)
        return None


def _price(client, product_id, cache_only: bool) -> Optional[dict]:
    if product_id is None:
        return None
    quote = client.get_market_price(int(product_id), cache_only=cache_only) or {}
    return quote if float(quote.get("bid") or 0) > 0 else None


def read_quotes(s: Saved, live: bool) -> Quotes:
    """Blocking. ``live`` False takes only what is in memory. Every live read is a budgeted one."""
    key = (s.user_id, s.network, s.strategy, s.product)
    known = _quotes.get(key)
    if not live and known and time.time() - (known.at or 0) < KEEP_SECONDS:
        return known
    client = get_user_readonly_client(s.user_id, network=s.network)
    if client is None or not s.product:
        return Quotes()
    free, funding, perp = free_usd(client, live), None, None
    if s.strategy == "dn":
        pair = get_dn_pair(s.product, network=s.network) or {}
        spot = _price(client, pair.get("spot_product_id"), not live)
        perp_id = pair.get("perp_product_id")
        perp = _price(client, perp_id, not live)
        rate = (client.get_funding_rate(int(perp_id), cache_only=not live) or {}) if perp_id is not None else {}
        funding = None if rate.get("funding_rate") is None else float(rate["funding_rate"])
    else:
        spot = _price(client, get_spot_product_id(s.product, network=s.network), not live)
    if not live:
        return Quotes(None, free, spot, perp, funding)
    quotes = _quotes[key] = Quotes(time.time() if spot else None, free, spot, perp, funding)
    return quotes


async def ask_nado(unknown, read: Callable, *args):
    """``read(*args)``, or ``unknown`` when it fails or takes too long."""
    try:
        return await run_blocking_sdk_capped(read, *args, timeout_seconds=READ_SECONDS, default=unknown)
    except Exception:  # noqa: BLE001 - the caller says that Nado did not answer
        logger.warning("%s failed", read.__name__, exc_info=True)
        return unknown


# ── from the records to the screens ─────────────────────────────

def _number(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def volume_setup(s: Saved, q: Quotes):
    """``(setup, costs)``. ``costs`` is None while there is no live price."""
    _minimum, smallest = engine_runtime.smallest_side_usd(s.product, s.network, "vol") if s.product else (0, 0)
    target = _number(s.conf.get("target_volume_usd"), 0)
    costs = engine_runtime.volume_run_costs(s.product, s.network, target, q.spot)
    sl, tp = s.exits
    return VolumeSetup(
        market=s.coin, product=s.product, per_order=s.margin, target=target, stop_loss=sl, take_profit=tp,
        fast=str(s.conf.get("vol_execution_algo") or "").lower() == "taker",
        cost_waiting=costs and costs.waiting, cost_at_once=costs and costs.at_once, smallest=smallest or None), costs


def dn_setup(s: Saved, q: Quotes) -> DnSetup:
    minimum, smallest = engine_runtime.smallest_side_usd(s.product, s.network, "dn") if s.product else (0, 0)
    hold = int(min(max(_number(s.conf.get("dn_hold_seconds"), 3600), 60), 86400))
    runs_with = max(s.margin, smallest) if s.margin >= minimum else s.margin
    sl, tp = s.exits
    return DnSetup(
        market=s.product, per_side=s.margin, hold_seconds=hold, rounds=int(max(1, _number(s.conf.get("dn_cycles"), 1))),
        funding=None if q.funding is None else kit.cents(q.funding * hold / 86400 * runs_with),
        costs=engine_runtime.dn_round_costs(s.product, s.network, runs_with, q.spot, q.perp) if s.product else None,
        stop_loss=sl, take_profit=tp, smallest=smallest or None, minimum=minimum or None)


def _setup_page(s: Saved, q: Quotes) -> Screen:
    if s.strategy == "vol":
        return screens.volume(volume_setup(s, q)[0], free=q.free, network=s.network)
    return screens.dn(dn_setup(s, q), network=s.network)


def _review_page(s: Saved, q: Quotes, changed: bool = False) -> Screen:
    if s.strategy == "vol":
        setup, costs = volume_setup(s, q)
        return screens.volume_consent(setup, nadobro_part=costs and costs.nadobro, network=s.network,
                                      updated_at=q.at, changed=changed)
    return screens.dn_review(dn_setup(s, q), free=q.free, network=s.network, updated_at=q.at, changed=changed)


def exit_bounds(margin: float, limits: tuple[float, float]) -> tuple[Decimal, Decimal]:
    """The lowest and highest dollars that a stop loss or take profit of ``margin`` can be."""
    low, high = (Decimal(str(margin)) * Decimal(str(x)) / 100 for x in limits)
    return max(Decimal("0.01"), kit.cents(low, ROUND_CEILING)), kit.cents(high)


def _value_page(s: Saved, q: Quotes, what: str) -> Screen:
    """The page that asks for one value."""
    if what in EXITS:
        low, high = exit_bounds(s.margin, EXITS[what][1])
        setup = volume_setup(s, q)[0] if s.strategy == "vol" else dn_setup(s, q)
        page = {("vol", "sl"): screens.volume_stop_loss, ("vol", "tp"): screens.volume_take_profit,
                ("dn", "sl"): screens.dn_stop_loss, ("dn", "tp"): screens.dn_take_profit}[s.strategy, what]
        return page(setup, low=low, high=high, network=s.network, live=s.live)
    if s.strategy == "vol":
        setup = volume_setup(s, q)[0]
        low, high = LIMITS["vol", what]
        if what == "target_volume_usd":
            return screens.volume_target(setup, low=low, high=high, network=s.network)
        return screens.volume_per_order(setup, low=max(low, setup.smallest or 0), high=high, network=s.network)
    hedge = dn_setup(s, q)
    if what == "dn_hold_seconds":
        return screens.dn_time_limit(hedge, network=s.network)
    if what == "dn_cycles":
        return screens.dn_repeat(hedge, network=s.network)
    return screens.dn_per_side(hedge, free=q.free, low=hedge.smallest or 1, high=LIMITS["dn", what][1],
                               network=s.network)


# ── drawing ─────────────────────────────────────────────────────

async def _page(t: Tap, s: Saved, build: Callable[[Saved, Quotes], Screen]) -> None:
    """Draw from memory, and again when Nado has answered."""
    if not s.linked:
        await t.show(start.home_unfinished(network=s.network))
        return
    quotes = await run_blocking(read_quotes, s, False)
    screen = await run_blocking(build, s, quotes)
    message = message_of(t, await t.show(screen))
    if message is None or time.time() - (quotes.at or 0) < FRESH_SECONDS or not s.product:
        return

    async def again(seq: int) -> None:
        try:
            fresh = await run_blocking(build, s, await run_blocking_sdk(read_quotes, s, True))
        except Exception:  # noqa: BLE001 - the page stays, "loading" and its Refresh with it
            logger.info("prices for user=%s not readable", s.user_id, exc_info=True)
            return
        if fresh != screen:
            await redraw(message, fresh, seq)

    fire_and_forget(again(seq_of(message)), name=f"bot-setup-{t.telegram_id}")


async def other_bots(t: Tap) -> None:
    network = await t.network()
    await t.show(screens.other_bots(network=network) if network else screens.not_read(kit.OTHER_BOTS))


async def open_setup(t: Tap, strategy: str) -> None:
    """The setup, or the bot itself while it runs."""
    s = await _open(t, strategy)
    if s is not None:
        await _page(t, s, _setup_page)


async def _open(t: Tap, strategy: str, *, live: bool = False) -> Optional[Saved]:
    """The records. None: something else is on the screen now. The size and the rest of a running
    bot are fixed, so its setup leads to the bot. ``live``: this page is good for it too."""
    if t.telegram_id in _starting:
        await _show_starting(t)
        return None
    s = await _saved(t, strategy)
    if s is not None and s.live and not live:
        await bot_card.bot(t)
        return None
    return s


async def ask(t: Tap, strategy: str, what: str) -> None:
    """Show the page of one value and take a typed one until the next tap."""
    s = await _open(t, strategy, live=what in EXITS)
    if s is None:
        return
    await _page(t, s, lambda s, q: _value_page(s, q, what))
    if s.linked:
        Tap(t.telegram_id, t.context, strategy).wait_for(what, s.network)


async def markets(t: Tap, strategy: str) -> None:
    s = await _open(t, strategy)
    if s is None:
        return
    if strategy == "vol":
        setup, _costs = await run_blocking(volume_setup, s, Quotes())
        await t.show(screens.volume_market(setup, [(coin_of(p, strategy), p) for p in s.products], network=s.network))
        return

    def read(live: bool) -> tuple[screens.DnMarket, ...]:
        client = get_user_readonly_client(s.user_id, network=s.network)
        rates = (client.get_all_funding_rates(cache_only=not live) or {}) if client else {}
        found = []
        for product in s.products:
            pair = get_dn_pair(product, network=s.network) or {}
            if not pair or not pair.get("entry_allowed", True):
                continue
            rate = (rates.get(int(pair["perp_product_id"])) or {}).get("funding_rate")
            found.append(screens.DnMarket(product, None if rate is None else float(rate) * 100))
        return tuple(sorted(found, key=lambda m: (m.funding is None, -(m.funding or 0))))

    async def draw(live: bool) -> Screen:
        rows = await (run_blocking_sdk if live else run_blocking)(read, live)
        return screens.dn_market(DnSetup(s.product, None, None, None, None), rows, network=s.network)

    screen = await draw(False)
    message = message_of(t, await t.show(screen))

    async def again(seq: int) -> None:
        try:
            fresh = await draw(True)
        except Exception:  # noqa: BLE001 - "loading" stays
            logger.info("funding rates not readable", exc_info=True)
            return
        if fresh != screen:
            await redraw(message, fresh, seq)

    if message is not None:
        fire_and_forget(again(seq_of(message)), name=f"dn-markets-{t.telegram_id}")


# ── saving one value ────────────────────────────────────────────

async def _save(t: Tap, s: Saved, **values) -> None:
    def put(settings: dict) -> None:
        settings.setdefault("strategies", {}).setdefault(s.strategy, {}).update(values)

    network, _ = await run_blocking_db(update_user_settings, t.telegram_id, put)
    logger.info("user=%s set %s of %s on %s", t.telegram_id, sorted(values), s.strategy, network)


async def set_value(t: Tap, strategy: str, what: str, value: Optional[float]) -> None:
    """Save it and show the setup, or ask again when it does not fit."""
    s = await _open(t, strategy)
    if s is None:
        return
    low, high = LIMITS[strategy, what]
    if value is None or not low <= value <= high:
        await ask(t, strategy, what)
        return
    await _save(t, s, **{what: int(value) if what in WHOLE else round(value, 2)})
    await open_setup(t, strategy)


async def set_exit(t: Tap, strategy: str, what: str, value: Optional[float], *, percent: bool = False) -> None:
    """The stop loss or take profit in dollars of the margin, or as a ``percent`` of it. The
    percent is what is saved, and a running bot follows it from its next look at the result."""
    s = await _open(t, strategy, live=True)
    if s is None:
        return
    key, limits = EXITS[what]
    if value and not percent:
        value = value / s.margin * 100 if s.margin else None
    # Dollars are shown to the cent, so the lowest and highest of the page may lie a hair outside.
    if value and limits[0] <= round(value, 6) <= limits[1] or value == 0 and (strategy, what) != ("vol", "sl"):
        await _save(t, s, **{key: value})
        await open_setup(t, strategy)       # of a running bot: the bot
        return
    await ask(t, strategy, what)


async def set_market(t: Tap, strategy: str, product: str) -> None:
    s = await _open(t, strategy)
    if s is None:
        return
    if product.upper() in s.products:
        t.context.user_data[f"strategy_pair:{strategy}"] = product.upper()
        await open_setup(t, strategy)
    else:
        await markets(t, strategy)


# ── typed values ────────────────────────────────────────────────

_TYPED = re.compile(r"\$?\s*(\d+(?:\.\d+)?|\.\d+)\s*(%|h|hours?|\$|usd[ct]?0?)?", re.I)


def typed_number(text: str) -> Optional[tuple[float, str]]:
    """``(number, "%" | "h" | "")``, None when the text is not just a number."""
    found = _TYPED.fullmatch(plain_numbers(text.strip()))
    if not found:
        return None
    unit = (found.group(2) or "").lower()
    return float(found.group(1)), "%" if unit == "%" else "h" if unit.startswith("h") else ""


async def typed(t: Tap, what: str, text: str) -> bool:
    found = typed_number(text)
    if found is None:
        return False
    number, unit = found
    if (unit == "%" and what not in EXITS) or (unit == "h" and what != "dn_hold_seconds"):
        return False
    t.context.user_data.pop(WAIT_KEY, None)      # answered; a page that asks again waits again
    if what in EXITS:
        await set_exit(t, t.area, what, number, percent=unit == "%")
    elif what == "dn_cycles" and number != int(number):
        await ask(t, t.area, what)
    else:
        await set_value(t, t.area, what, number * 3600 if what == "dn_hold_seconds" else number)
    return True


# ── the review and the start ────────────────────────────────────

async def review(t: Tap, strategy: str, *, changed: bool = False) -> None:
    s = await _open(t, strategy)
    if s is not None:
        await _page(t, s, lambda s, q: _review_page(s, q, changed))


def _run_of(strategy: str, product: str) -> daily.Run:
    return daily.Run(bot=bot_name(strategy), coin=coin_of(product, strategy), state=daily.STARTING)


async def _show_starting(t: Tap) -> None:
    strategy, product, network = _starting[t.telegram_id]
    await t.show(daily.starting(_run_of(strategy, product), network=network))


def _still_good(tapped: list[str], now: str, strategy: str) -> bool:
    """Everything the card showed is what is saved. The last value is the quoted cost (Volume) or
    result (Delta Neutral): it moves with the market, and may not have become clearly worse."""
    *values, quoted = tapped
    *current, live = now.split(":")[3:]
    if values != current:
        return False
    try:
        shown, real = Decimal(quoted), Decimal(live)
    except InvalidOperation:      # "?" was not known
        return False
    worse = real - shown if strategy == "vol" else shown - real
    return worse <= max(Decimal("0.05"), abs(shown) / 10)


async def go(t: Tap, strategy: str, args: list[str]) -> None:
    """Start exactly what the green button showed, once."""
    if t.telegram_id in _starting:      # a double tap
        await _show_starting(t)
        return
    network = NETWORK.get(args[0]) if len(args) > 2 else None
    if network is None:
        await review(t, strategy, changed=True)
        return
    _starting[t.telegram_id] = (strategy, args[1], network)     # before anything is awaited
    answer: object = None
    try:
        answer = await _begin(t, strategy, args)
    finally:
        if answer is not STARTED:
            _starting.pop(t.telegram_id, None)
    if answer is CHANGED:
        await review(t, strategy, changed=True)
    elif answer is RUNNING:
        await bot_card.bot(t)
    elif isinstance(answer, Screen):
        await t.show(answer)


STARTED, CHANGED, RUNNING = object(), object(), object()


async def _begin(t: Tap, strategy: str, args: list[str]):
    """Every check before the start. A Screen, or one of the answers above; None: already told."""
    if not await t.still_on(args[0]):
        return CHANGED
    s = await _saved(t, strategy)
    if s is None:
        return None
    if s.live:
        return RUNNING
    if not s.linked or not await run_blocking_db(is_new_onboarding_complete, t.telegram_id):
        return start.home_unfinished(network=s.network)
    if not s.product:
        return CHANGED
    refused = _Refused(s)
    if s.running:
        return refused(daily.BOT_RUNNING, running_bot=bot_name(s.running))
    quotes = await ask_nado(Quotes(), read_quotes, s, True)
    costs = None
    if strategy == "vol":
        setup, costs = await run_blocking(volume_setup, s, quotes)
        now, known = screens.volume_start_action(setup, s.network), costs is not None
    else:
        hedge = await run_blocking(dn_setup, s, quotes)
        now, known = screens.dn_start_action(hedge, s.network), None not in (hedge.costs, hedge.funding)
    if not known:
        return refused(daily.NADO_SILENT)
    if not _still_good(args, now, strategy):
        return CHANGED
    ready, said = await ask_nado((False, None), ensure_active_wallet_ready, t.telegram_id)
    if not ready:
        return refused(daily.NADO_SILENT) if said is None else refused("", detail=localize_text(said))
    shown = dict(s.conf)
    if costs is not None:
        agreed = _agreed(setup, costs, Decimal(args[-1]))
        await _save(t, s, **agreed)
        shown.update(agreed)
    message = message_of(t, await t.show(daily.starting(_run_of(strategy, s.product), network=s.network)))
    fire_and_forget(_start(t.telegram_id, s, shown, message, seq_of(message)), name=f"bot-start-{t.telegram_id}")
    return STARTED


class _Refused:
    def __init__(self, s: Saved):
        self.s = s

    def __call__(self, reason: str, **more) -> Screen:
        return daily.start_refused(_run_of(self.s.strategy, self.s.product), reason, network=self.s.network,
                                   setup=SETUP[self.s.strategy], **more)


def _agreed(setup: VolumeSetup, costs, shown: Decimal) -> dict:
    """What the user has agreed to pay. Kept with the settings of the run. ``shown``: the cost on the
    tapped card. It moves with the price gap, so the one of this moment can be another."""
    target = Decimal(str(setup.target))
    return {
        "vol_fee_ack_ts": time.time(), "vol_fee_ack_margin_usd": float(setup.per_order),
        "vol_fee_ack_volume_usd": float(target), "vol_fee_ack_estimate_usd": float(shown),
        "vol_fee_ack_waiting_usd": float(costs.waiting), "vol_fee_ack_nadobro_usd": float(costs.nadobro),
        "vol_fee_ack_rate_bp": float(shown / target * 10000) if target else 0.0,
    }


async def _start(user_id: int, s: Saved, shown: dict, message, seq: int) -> None:
    """Behind the tap: it can take as long as Nado needs for the first orders. ``shown``: the settings of
    the tapped card. The start compares them with the saved ones, which another tap can change meanwhile."""
    try:
        ok, said = await run_blocking_sdk(
            bot_runtime.start_user_bot, user_id, strategy=s.strategy, product=s.product, leverage=1.0,
            slippage_pct=_number(s.settings.get("slippage"), 1), network=s.network, settings=shown, direction="long",
            vol_market="spot")
    except Exception:  # noqa: BLE001 - the user must hear that it did not start
        logger.exception("start of %s failed user=%s", s.strategy, user_id)
        ok, said = False, ""
    finally:
        _starting.pop(user_id, None)
    logger.info("start of %s user=%s ok=%s: %s", s.strategy, user_id, ok, said)
    # A start that failed half way can have left a bot that runs, or orders on Nado.
    left = None if ok else await _left_by_failed_start(user_id, s)
    if ok or left is RUNNING:
        await bot_card.draw_over(user_id, message, seq)
    elif message is not None:
        await deliver(message, left or _Refused(s)("", detail=localize_text(str(said or ""))), seq=seq)


async def _left_by_failed_start(user_id: int, s: Saved) -> object:
    """RUNNING, a Screen for the part that Nado has not confirmed, or None for nothing."""
    try:
        now = await run_blocking_db(account.read_facts, user_id)
    except Exception:  # noqa: BLE001 - the reason of the failure is said all the same
        logger.warning("bot of user=%s not readable after a failed start", user_id, exc_info=True)
        return None
    if now.network != s.network or now.strategy != s.strategy \
            or now.run_id == int(s.state.get("strategy_session_id") or 0):
        return None
    if now.running:
        return RUNNING
    if any(run_number(entry) == now.run_id for _row, entry in now.pending):
        return results.stop_unconfirmed(strategy=s.strategy, coin=now.coin, network=s.network, run=now.run_id,
                                        closed=None, cancelled=None)
    return None


# ── the buttons ─────────────────────────────────────────────────

async def tap(t: Tap) -> None:
    """x:vol:... and x:dn:..."""
    strategy, (what, *args) = t.area, t.args or ("",)
    if what in EXITS:
        if args:
            await set_exit(t, strategy, what, amount(args[0]))
        else:
            await ask(t, strategy, what)
    elif what == "go":
        await go(t, strategy, args)
    elif what == "review":
        await review(t, strategy, changed=bool(args) and not await t.still_on(args[0]))
    elif what == "time":
        await ask(t, strategy, "dn_hold_seconds" if strategy == "dn" else "target_volume_usd")
    elif what == "stop":
        await stopping.review(t)
    elif what == "stopok" and len(args) >= 2:
        await stopping.stop_now(t, *args[:2])
    else:
        await open_setup(t, strategy)


def amount(text: str) -> Optional[float]:
    """The value a button carries."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if 0 <= value < 1e12 else None


# What the buttons of older messages change -> the page for it now. The rest leads to the setup.
_OLD_VALUES = {"notional_usd": {"vol": "session_margin_usd", "dn": "fixed_margin_usd"}}


async def strategy_button(query, data: str, context, telegram_id: int) -> None:
    """strategy:<action>:<vol|dn>:... in old and new messages. None of them starts or stops anything."""
    action, strategy, *args = data.split(":")[1:]
    t = Tap(telegram_id, context, strategy, (), query, query.message)
    what = args[0] if args else ""
    what = _OLD_VALUES.get(what, {}).get(strategy, what)
    exit_of = {"sl_pct": "sl", "tp_pct": "tp"}.get(what)
    if action in ("custom", "funding"):
        await markets(t, strategy)
    elif action == "pair" and what:
        await set_market(t, strategy, args[0])
    elif action in ("start", "startok"):
        # The review of today's numbers. A button for another network or coin shows them as changed.
        await _old_start(t, strategy, args, agreed=action == "startok")
    elif action == "input" and (exit_of or (strategy, what) in LIMITS):
        await ask(t, strategy, exit_of or what)
    elif action == "set" and len(args) > 1 and exit_of:
        await set_exit(t, strategy, exit_of, amount(args[1]), percent=True)
    elif action == "set" and len(args) > 1 and (strategy, what) in LIMITS:
        await set_value(t, strategy, what, amount(args[1]))
    elif action == "set_text" and strategy == "vol" and args[:1] == ["vol_execution_algo"] and args[1:2] in (
            ["taker"], ["twap"], ["chase"]):
        s = await _open(t, strategy)
        if s is not None:
            await _save(t, s, vol_execution_algo=args[1])
            await open_setup(t, strategy)
    else:
        await open_setup(t, strategy)


async def _old_start(t: Tap, strategy: str, args: list[str], *, agreed: bool) -> None:
    s = await _open(t, strategy)
    if s is None:
        return
    product = args[0].upper() if args else ""
    if product in s.products and product != s.product:
        t.context.user_data[f"strategy_pair:{strategy}"] = product
    other = args[-1:] != [s.network] and args[-1:] in (["mainnet"], ["testnet"])
    await review(t, strategy, changed=agreed or other or product not in s.products)
