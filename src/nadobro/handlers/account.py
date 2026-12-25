"""What Home, /status and the running card show: one summary per user and network.

A tap reads two things and never waits for Nado: the user's own records (``Facts``, from the
database) and what is already in memory, which is the portfolio snapshot that ``nado_sync``
keeps and the figures of the running bot. ``refresh`` brings both up to date behind the tap.

Every part keeps its own read time, and a part that was not read is ``None``: the screens say
"loading" for it, never zero and never "none".
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Optional

from src.nadobro.core.async_utils import fire_and_forget, run_blocking_db, run_blocking_sdk
from src.nadobro.screens.daily import (
    COPY_PAUSED, RUNNING, STARTING, STOP_OPEN, STOPPING, UNWATCHED, WAITING, Alert, CopyRun, Position, Run,
)
from src.nadobro.screens.kit import word
from src.nadobro.strategy import bot_runtime, pending_cleanup
from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, overlay_applies
from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, normalize_strategy_id
from src.nadobro.trading import copy_service, live_session, stop_loss_service
from src.nadobro.users import settings_service, user_service
from src.nadobro.venue import nado_sync

logger = logging.getLogger(__name__)

MODES = {"grid": "Grid", "mid": "Mid", "rgrid": "Reverse Grid", "dgrid": "Dynamic Grid"}
RESTARTED = "redeploy_stand_down"      # strategy_sessions.stop_reason of a run a restart ended
REFRESH_AFTER = 15.0                   # seconds; younger figures are not read again by a tap
_SAVED_READ_SECONDS = 1.5
_REFRESH_SECONDS = 25.0
_START_SECONDS = 180.0                 # a first cycle that takes longer is no longer "starting"
_DUST = 1e-9


@dataclass(frozen=True)
class Facts:
    """The user's own records, from the database."""

    user_id: int
    network: str
    address: str = ""
    connected: bool = False
    state: dict = field(default_factory=dict)      # of the run that is on, or was last on
    running: bool = False
    stopping: bool = False
    session: Optional[dict] = None                 # its strategy_sessions row
    copies: tuple[dict, ...] = ()                  # on both networks
    copied: dict = field(default_factory=dict)     # product id -> signed size held by copies here
    pending: tuple[tuple[str, dict], ...] = ()     # stops that are not confirmed (pending_cleanup)
    restarted: Optional[dict] = None               # the newest run, when a restart ended it and it held something
    left: dict = field(default_factory=dict)       # product id -> signed size that run still held
    watched: frozenset = frozenset()               # coins with a stop loss of the user's own on Nadobro
    ended: tuple[int, float] = (0, 0.0)            # product id of the newest run, and when it ended

    @property
    def strategy(self) -> str:
        return normalize_strategy_id(str(self.state.get("strategy") or ""))

    @property
    def coin(self) -> str:
        return coin_of(self.state.get("product"), self.strategy)

    @property
    def run_id(self) -> int:
        return int((self.session or {}).get("id") or self.state.get("strategy_session_id") or 0)


@dataclass(frozen=True)
class Figures:
    """One reading of a run. ``at`` is the time of the oldest figure in it."""

    run_id: int
    at: Optional[float] = None
    result: Optional[float] = None         # after the fees paid so far
    end_result: Optional[float] = None     # after the closing fees too
    size: Optional[float] = None
    value: Optional[float] = None
    orders: Optional[int] = None
    volume: Optional[float] = None
    fees: Optional[float] = None
    own_size: Optional[float] = 0          # what the user holds on the same market
    own_result: Optional[float] = None
    # Delta Neutral
    funding: Optional[float] = None
    bought: Optional[float] = None
    bought_value: Optional[float] = None
    shorted: Optional[float] = None
    shorted_value: Optional[float] = None
    closes_at: Optional[float] = None


@dataclass(frozen=True)
class Account:
    facts: Facts
    balance: Optional[float] = None
    positions: Optional[tuple[Position, ...]] = None       # the user's own, not a bot's or a copy's
    sizes: dict = field(default_factory=dict)              # coin -> signed size of those
    bot: Optional[Run] = None
    figures: Optional[Figures] = None
    copies: tuple[CopyRun, ...] = ()
    alerts: tuple[Alert, ...] = ()
    copy_on_other_network: bool = False
    account_at: Optional[float] = None                     # when balance and positions were read

    @property
    def network(self) -> str:
        return self.facts.network

    @property
    def updated_at(self) -> Optional[float]:
        """The time of the oldest figure on Home."""
        times = [self.account_at]
        if self.bot and self.bot.state in (RUNNING, WAITING):
            times.append(self.figures.at if self.figures else None)
        return None if None in times else min(times)


# ── small pieces ────────────────────────────────────────────────

def coin_of(product, strategy: str = "") -> str:
    """"BTC-PERP" -> "BTC". Volume trades the wrapped coin and is shown as the coin itself."""
    base = str(product or "").upper().replace(":PERP-USDC", "").replace("-PERP", "").split("-")[0]
    return {"KBTC": "BTC", "WETH": "ETH"}.get(base, base) if strategy == "vol" else base


def bot_name(strategy: str) -> str:
    if strategy in MODES:
        return "Market Maker"
    return {"dn": "Delta Neutral", "vol": word("Volume"), "copy": word("Copy trading")}.get(strategy, strategy)


def epoch(value) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value) or None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else value
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()
    except (AttributeError, ValueError):
        return None


def _number(value) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _closing_fee(value: float) -> float:
    """What the order that closes ``value`` dollars will cost, as the stop loss counts it."""
    from src.nadobro.quant.sltp_overshoot import close_fee_rate

    return value * close_fee_rate()


# ── the user's own records ──────────────────────────────────────

def read_facts(user_id: int) -> Facts:
    """RAISES when the database cannot be read: then nobody may say that no bot is running."""
    from src.nadobro.models import database as db

    user = user_service.get_user(user_id)
    if user is None:
        return Facts(int(user_id), "mainnet")
    network = user.network_mode.value
    state = bot_runtime.get_user_bot_state(user_id, network) or {}
    running = bool(state.get("running"))
    stopping = bot_runtime.is_stop_in_progress(user_id, network)
    strategy = normalize_strategy_id(str(state.get("strategy") or ""))

    session = restarted = None
    left: dict = {}
    ended = (0, 0.0)
    if running or stopping:
        from src.nadobro.trading.session_resolver import resolve_current_strategy_session

        session = resolve_current_strategy_session(user_id, network, strategy, state=state)
    else:
        newest = next((s for s in db.get_strategy_sessions_by_user(user_id, network=network, limit=5) or []
                       if s.get("strategy") != "copy"), None)
        if newest:
            ended = int(newest.get("product_id") or 0), epoch(newest.get("stopped_at")) or 0.0
        if newest and newest.get("stop_reason") == RESTARTED:
            left = run_holds(int(newest["id"]), network, user_id)
            restarted = newest if left else None

    copies = tuple(copy_service.get_user_copies(user_id) or ())

    if running and strategy in MODES:
        # The saved stop loss is what the next cycle uses (bot_runtime reads it every cycle).
        _network, saved = settings_service.get_strategy_settings(user_id, strategy)
        sl, tp = effective_sl_tp_pct(strategy, {**state, **(saved or {})})
        state = {**state, "sl_pct": sl, "tp_pct": tp, "rgrid_stop_loss_pct": sl, "rgrid_take_profit_pct": tp}
    return Facts(
        user_id=int(user_id), network=network, address=str(user.main_address or ""),
        connected=bool(user.main_address and user.linked_signer_address),
        state=state, running=running, stopping=stopping, session=session, copies=copies, copied=held_by_copies(copies, network),
        pending=tuple(pending_cleanup.list_entries(user_id, network)), restarted=restarted, left=left,
        watched=frozenset(coin_of(r.get("product"))
                          for r in stop_loss_service.list_active_stop_loss_rules(user_id, network)),
        ended=ended,
    )


def read_run(user_id: int) -> Facts:
    """Only the record of the bot: all that a stop needs."""
    user = user_service.get_user(user_id)
    if user is None:
        raise LookupError(f"user {user_id} is not known")
    network = user.network_mode.value
    state = bot_runtime.get_user_bot_state(user_id, network) or {}
    return Facts(int(user_id), network, state=state, running=bool(state.get("running")),
                 stopping=bot_runtime.is_stop_in_progress(user_id, network))


def held_by_copies(copies, network: str) -> dict[int, float]:
    from src.nadobro.models.database import get_open_copy_positions

    held: dict = defaultdict(float)
    for copy in copies:
        if copy.get("network") == network and copy.get("open_positions"):
            for p in get_open_copy_positions(copy["mirror_id"]) or []:
                sign = 1 if str(p.get("side")).lower() in ("long", "buy") else -1
                held[int(p["product_id"])] += sign * abs(float(p.get("size") or 0))
    return dict(held)


def run_holds(run_id: int, network: str, user_id: int) -> dict[int, float]:
    """``{product id: signed size}`` that a run holds by its own fills. What is left after a sale
    was rounded to the market's step, less than a dollar, is nothing."""
    from src.nadobro.models.database import get_session_open_legs

    return {pid: float(size) for pid, (size, entry) in get_session_open_legs(run_id, network, user_id).items()
            if abs(size * entry) >= 1}


def stop_percent(facts: Facts) -> float:
    """The loss, in percent of the run's margin, that ends the run. 0: nothing does."""
    if facts.strategy == "dn":
        return 0.0
    sl, _tp = effective_sl_tp_pct(facts.strategy, facts.state)
    if sl > 0:
        return sl
    # Without the user's own stop loss the runtime uses the one that is built in.
    return OVERLAY_DRAWDOWN_CAP_PCT if overlay_applies(facts.strategy) else 0.0


# ── the figures of the run ──────────────────────────────────────

_figures: dict[tuple[int, str], Figures] = {}


def mark_price(client, product_id) -> float:
    return float((client.get_market_price(int(product_id)) or {}).get("mid") or 0) if product_id else 0.0


def _maker_figures(facts: Facts, client) -> Figures:
    session = facts.session or {}
    snap = live_session.get_live_session_snapshot(
        facts.user_id, facts.network, session, state=facts.state, client=client)
    unknown = bool(snap.get("position_unknown")) or snap.get("position_known") is False
    size, value = float(snap.get("net_base") or 0), float(snap.get("position_value") or 0)
    # No position is stored. The run's own fills can be newer than that, and than the orders.
    behind = (client is None and not size and not _number(snap.get("position_synced_ts"))
              and bool(run_holds(facts.run_id, facts.network, facts.user_id)))
    unknown = unknown or behind
    no_fills = bool(snap.get("result_unknown"))
    result = None if unknown or no_fills else float(snap["session_pnl_net"])
    before, _entry = live_session._session_baseline(session)
    others = float(snap.get("foreign_size") or 0)
    own_result, mark = None, float(snap.get("mark") or 0)
    if others and not before and mark and not unknown:
        _net, entry, _own = live_session.foreign_ledger(facts.user_id, facts.network, session)
        own_result = others * (mark - entry) if entry else None
    return Figures(
        run_id=facts.run_id, at=_number(snap.get("position_synced_ts")) or None, result=result,
        end_result=None if result is None else result - _closing_fee(value),
        size=None if unknown else size, value=None if unknown or (size and not value) else value,
        orders=None if behind else int(snap.get("open_orders") or 0),
        volume=None if no_fills else snap.get("volume"), fees=None if no_fills else snap.get("fees"),
        own_size=None if unknown else others + before, own_result=own_result,
    )


def _volume_figures(facts: Facts, client) -> Figures:
    """From the numbers the bot saves every cycle, valued at the price now."""
    from src.nadobro.config import get_spot_product_id, normalize_volume_spot_symbol
    from src.nadobro.models.database import count_open_orders_for_product

    state = facts.state
    held = _number(state.get("vol_open_base", 0 if not state.get("volume_done_usd") else None))
    entry, booked = _number(state.get("vol_entry_price")) or 0.0, _number(state.get("session_realized_pnl_usd"))
    mark, orders = 0.0, None
    if client is not None:
        product = normalize_volume_spot_symbol(str(state.get("product") or ""))
        pid = get_spot_product_id(product, network=facts.network)
        if pid is not None:
            orders = int(count_open_orders_for_product(facts.user_id, facts.network, int(pid)) or 0)
            mark = mark_price(client, pid)
    result = end = value = None
    if booked is not None and held == 0:
        result = end = booked
        value = 0.0
    elif booked is not None and held and mark and entry:
        value = held * mark
        result = booked + held * (mark - entry) - _closing_fee(held * entry)
        end = result - _closing_fee(value)
    return Figures(run_id=facts.run_id, at=bot_runtime._safe_last_run_ts(state.get("last_run_ts")) or None,
                   result=result, end_result=end, size=held, value=value, orders=orders,
                   volume=_number(state.get("volume_done_usd")))


def _delta_neutral_figures(facts: Facts, client) -> Figures:
    """Both sides, each at the price now. The live snapshot knows only the short one."""
    from src.nadobro.config import get_dn_pair
    from src.nadobro.models.database import get_session_live_metrics, get_session_open_legs
    from src.nadobro.strategy.engine_runtime import deterministic_controller_id
    from src.nadobro.trading.engine_persistence import get_controller_progress

    now = time.time()
    pair = get_dn_pair(facts.coin, network=facts.network) or {}
    spot, perp = pair.get("spot_product_id"), pair.get("perp_product_id")
    legs = get_session_open_legs(facts.run_id, facts.network, facts.user_id)
    metrics = get_session_live_metrics(facts.run_id, facts.network, user_id=facts.user_id)
    progress = get_controller_progress(
        deterministic_controller_id("dn", facts.user_id, facts.network)) or {}
    funding = _number(progress.get("funding_earned_usd"))
    if spot is None or perp is None:
        return Figures(run_id=facts.run_id, funding=funding)
    (bought, paid), (short, sold) = (map(float, legs.get(int(pid), (0, 0))) for pid in (spot, perp))
    # A side that is closed needs no price.
    spot_mark, perp_mark = mark_price(client, spot) if bought else 1.0, mark_price(client, perp) if short else 1.0
    result = end = None
    values = (bought * spot_mark, abs(short) * perp_mark)
    if metrics and not metrics.get("unreadable") and funding is not None and spot_mark and perp_mark:
        result = (metrics["realized_pnl"] - metrics["fees"] + funding
                  + bought * (spot_mark - paid) + short * (perp_mark - sold))
        end = result - _closing_fee(sum(values))
    opened, hold = _number(metrics.get("last_fill_ts")), _number(facts.state.get("dn_hold_seconds"))
    return Figures(
        run_id=facts.run_id, at=now if spot_mark and perp_mark else None, result=result, end_result=end,
        funding=funding, bought=bought, bought_value=values[0] if spot_mark else None,
        shorted=abs(short), shorted_value=values[1] if perp_mark else None,
        size=short, closes_at=opened + hold if bought and short and opened and hold else None,
    )


def read_figures(facts: Facts, *, live: bool) -> Optional[Figures]:
    """Blocking. ``live`` False reads only saved records, for a tap that finds nothing in memory."""
    client = None
    if live:
        client = user_service.get_user_readonly_client(facts.user_id, network=facts.network)
        if client is None:
            raise RuntimeError("no Nado client for this user")
    if facts.strategy == "vol":
        return _volume_figures(facts, client)
    if facts.strategy == "dn":
        return _delta_neutral_figures(facts, client) if live else None
    if not facts.session:
        raise RuntimeError("the run has no readable session")
    return _maker_figures(facts, client)


# ── putting it together ─────────────────────────────────────────

def order_product(row: dict) -> Optional[int]:
    """The market of an open order. A trigger order carries it one level down."""
    order = row.get("order") if row.get("is_trigger") else row
    try:
        return int(order["product_id"])     # type: ignore[index]
    except (KeyError, TypeError, ValueError):
        return None


def stops_on_nado(snapshot: dict, product_id: int, long: bool) -> Optional[bool]:
    """Whether a stop order on Nado closes this position. None: that cannot be told."""
    if snapshot.get("trigger_orders_unknown", True):
        return None
    unread = False
    for row in snapshot.get("open_orders") or []:
        if not row.get("is_trigger") or order_product(row) not in (product_id, None):
            continue
        try:
            order = row["order"]
            amount = float(order["order"]["amount"])
            when = next(iter(order["trigger"]["price_trigger"]["price_requirement"]))
        except (KeyError, TypeError, ValueError, StopIteration):
            unread = True
            continue
        if when.endswith("_below") == long and (amount < 0) == long:
            return True
    return None if unread else False


def _own_positions(facts: Facts, figures: Optional[Figures], snapshot: dict) -> Optional[tuple[list, dict]]:
    """``(positions, sizes)`` of the user's own. None when they, or whose they are, are not known."""
    rows = snapshot.get("positions")
    if rows is None or snapshot.get("positions_unknown"):
        return None
    markets: dict = {}
    for row in rows:
        market = markets.setdefault(int(row["product_id"]), {"coin": coin_of(row.get("symbol")), "size": 0.0, "pnl": 0.0})
        market["size"] += float(row.get("amount") or 0)
        pnl = _number(row.get("est_pnl"))
        market["pnl"] = None if pnl is None or market["pnl"] is None else market["pnl"] + pnl

    market, at = facts.ended
    if market in markets and (epoch(snapshot.get("last_sync")) or 0) < at:
        return None      # read before that run ended: this can be what it has closed since

    bots_market = int((facts.session or {}).get("product_id") or 0) if facts.running or facts.stopping else 0
    positions, sizes = [], {}
    for pid, market in markets.items():
        own, pnl = market["size"], market["pnl"]
        copied = facts.copied.get(pid, 0.0)
        if pid == bots_market:
            if facts.strategy == "dn":
                # Nadobro refuses a trade of the user's own on this market, so its short is the bot's.
                own = 0.0
            elif figures is None or figures.own_size is None:
                return None
            else:
                own, pnl = figures.own_size, figures.own_result
        own -= copied
        if copied:
            pnl = None      # Nado shows one result for the whole position
        if abs(own) <= _DUST:
            continue
        sizes[market["coin"]] = own
        positions.append(Position(
            market["coin"], own > 0, pnl,
            True if market["coin"] in facts.watched else stops_on_nado(snapshot, pid, own > 0)))
    return positions, sizes


def gate_reason(state: dict) -> Optional[str]:
    """Why the engine holds new orders. None: it does not."""
    paused = str(state.get("mm_gate_verdict") or "").upper().startswith("PAUSE")
    return str(state.get("mm_gate_reason") or "") if paused else None


def _interval(strategy: str, state: dict) -> float:
    return bot_runtime.effective_interval_seconds(strategy, int(_number(state.get("interval_seconds")) or 60))


def _bot(facts: Facts, figures: Optional[Figures], now: float) -> Optional[Run]:
    if not (facts.running or facts.stopping):
        return None
    state, strategy = facts.state, facts.strategy
    started, last = epoch(state.get("started_at")), bot_runtime._safe_last_run_ts(state.get("last_run_ts"))
    beat = last or started
    since, at = started, RUNNING
    if facts.stopping:
        at = STOPPING
    elif not last and started and now - started < _START_SECONDS:
        at = STARTING
    elif strategy in MODES and gate_reason(state) is not None:
        at, since = WAITING, _number(state.get("mm_gate_since_ts")) or None
    elif strategy == "vol" and "market price" in str(state.get("last_error") or ""):
        at, since = WAITING, _number(state.get("last_run_ts"))
    elif strategy in MODES and beat and now - beat > max(90, 2 * _interval(strategy, state)):
        at, since = WAITING, beat      # its cycles fail or do not come, so it places nothing
    percent, margin = stop_percent(facts), _number(state.get(bot_runtime.RUN_MARGIN_KEY))
    f = figures or Figures(facts.run_id)
    return Run(
        bot=bot_name(strategy), coin=facts.coin, mode=MODES.get(strategy, ""), run_id=facts.run_id, state=at,
        result=f.result, stop_loss=0 if not percent else margin * percent / 100 if margin else None,
        stop_pct=percent or None, size=f.size, value=f.value, orders=f.orders, volume=f.volume, fees=f.fees,
        seconds=None if since is None else max(0.0, now - since),
    )


def still_held(strategy: str, left: dict, others: dict, snapshot: dict) -> Optional[dict]:
    """``{product id: (signed size, value)}`` of what a finished run still holds: no more than its
    own fills say, and no more than Nado shows without ``others`` (what was there before, copies).
    None: Nado was not read. The value of a bought coin is None: the snapshot has no price for it."""
    rows, coins_held = snapshot.get("positions"), snapshot.get("spot_balances")
    if rows is None or snapshot.get("positions_unknown") or (strategy in ("vol", "dn") and not coins_held):
        return None
    held = {}
    for pid, size in left.items():
        price = None
        if strategy == "vol" or (strategy == "dn" and size > 0):
            there = _number(coins_held.get(pid, coins_held.get(str(pid)))) or 0.0
        else:
            mine = [r for r in rows if int(r["product_id"]) == pid]
            there = sum(float(r.get("amount") or 0) for r in mine)
            total = sum(abs(float(r.get("amount") or 0)) for r in mine)
            price = sum(abs(float(r.get("notional_value") or 0)) for r in mine) / total if total else None
        there -= others.get(pid, 0.0)
        if there * size > 0 and abs(there) > _DUST:
            now = min(abs(there), abs(size))
            held[pid] = (now if size > 0 else -now, now * price if price else None)
    return held


def others_on_market(session: dict, copied: dict) -> dict[int, float]:
    """What is not the run's own: the position from before it started, and the copies."""
    others = dict(copied)
    before, _entry = live_session._session_baseline(session)
    if before and session.get("product_id"):
        others[int(session["product_id"])] = others.get(int(session["product_id"]), 0.0) + before
    return others


def _left_by_restart(facts: Facts, snapshot: dict) -> Optional[Alert]:
    """The position a restart left without its bot, as far as Nado still shows it."""
    run = facts.restarted
    if run is None:
        return None
    strategy = normalize_strategy_id(str(run.get("strategy") or ""))
    alert = Alert(UNWATCHED, bot_name(strategy), coin_of(run.get("product_name"), strategy))
    held = still_held(strategy, facts.left, others_on_market(run, facts.copied), snapshot)
    if held is None:
        return alert
    if not held:
        return None
    size, value = min(held.values(), key=lambda leg: leg[0])     # Delta Neutral: the short side has a price
    return replace(alert, size=size, value=value)


def _alerts(facts: Facts, snapshot: dict) -> tuple[Alert, ...]:
    out = []
    for _key, entry in facts.pending:
        strategy = str(entry.get("strategy") or "")
        working = entry.get("status") == pending_cleanup.IN_PROGRESS and facts.stopping
        if working or strategy not in (*MODES, "vol", "dn"):
            continue
        closed = entry.get("status") == pending_cleanup.FAILED and not entry.get("flatten_unconfirmed")
        out.append(Alert(STOP_OPEN, bot_name(strategy), coin_of(entry.get("product"), strategy), 0 if closed else None))
    restart = _left_by_restart(facts, snapshot)
    if restart:
        out.append(restart)
    out += [Alert(COPY_PAUSED, copies=c["open_positions"]) for c in facts.copies
            if c["network"] == facts.network and c["open_positions"] and (c.get("paused") or c.get("stop_requested"))]
    return tuple(out)


def _copy_run(copy: dict) -> CopyRun:
    limit = float(copy.get("total_allocated_usd") or 0) * float(copy.get("cumulative_stop_loss_pct") or 0) / 100
    return CopyRun(copy.get("wallet") or copy.get("trader_label") or "", copy.get("net_pnl"), limit)


def snapshot_of(facts: Facts) -> dict:
    return nado_sync.get_cached_snapshot(facts.user_id, facts.network) or {}


def _unread(figures: Figures) -> Figures:
    """Nobody has looked at the position on Nado yet, so the zeros are not a reading."""
    return replace(figures, result=None, end_result=None, size=None, value=None, orders=None,
                   own_size=None, own_result=None)


def summary(facts: Facts, figures: Optional[Figures], snapshot: dict, *, now: Optional[float] = None) -> Account:
    now = time.time() if now is None else now
    read_at = epoch(snapshot.get("last_sync"))
    if figures and figures.run_id != facts.run_id:
        figures = None
    if figures and figures.at is None and figures.size == 0 and read_at and not snapshot.get("positions_unknown"):
        # Nothing is stored for a market without a position: the account read is what says so.
        pid = (facts.session or {}).get("product_id")
        if not any(int(r["product_id"]) == pid for r in snapshot.get("positions") or []):
            figures = replace(figures, at=read_at)
        else:
            figures = _unread(figures)
    elif figures and figures.at is None and figures.size == 0 and facts.strategy in MODES:
        figures = _unread(figures)
    own = _own_positions(facts, figures, snapshot)
    # Without the account summary the total is a sum of nothing.
    no_total = snapshot.get("positions_unknown") and not snapshot.get("summary")
    active = [c for c in facts.copies if not c.get("paused") and not c.get("stop_requested")]
    return Account(
        facts=facts, balance=None if no_total else _number((snapshot.get("equity") or {}).get("total")),
        positions=None if own is None else tuple(own[0]), sizes={} if own is None else own[1],
        bot=_bot(facts, figures, now), figures=figures,
        copies=tuple(_copy_run(c) for c in active if c["network"] == facts.network),
        alerts=_alerts(facts, snapshot),
        copy_on_other_network=any(c["network"] != facts.network for c in active),
        account_at=read_at,
    )


async def load(user_id: int) -> Account:
    """The summary from what is saved. Never asks Nado. RAISES when the database cannot be read."""
    facts = await run_blocking_db(read_facts, user_id)
    figures = _figures.get((facts.user_id, facts.network))
    if facts.running and (figures is None or figures.run_id != facts.run_id):
        try:
            figures = await asyncio.wait_for(run_blocking_db(read_figures, facts, live=False), _SAVED_READ_SECONDS)
        except Exception:  # noqa: BLE001 - shown as "loading"; the refresh behind the tap reads them
            logger.info("saved figures of user=%s not readable now", user_id, exc_info=True)
            figures = None
    return summary(facts, figures, snapshot_of(facts))


async def load_to_stop(user_id: int) -> Account:
    """``load``, or the bot alone when any other record cannot be read: a stop never waits for those."""
    try:
        return await load(user_id)
    except Exception:  # noqa: BLE001 - the bot's own record decides
        logger.warning("only the bot of user=%s is read, for a stop", user_id, exc_info=True)
        return summary(await run_blocking_db(read_run, user_id), None, {})


# ── bringing it up to date ──────────────────────────────────────

_jobs: dict[tuple[int, str], asyncio.Task] = {}


def is_fresh(account: Account, within: float = REFRESH_AFTER) -> bool:
    """Nothing on the screen is older than ``within`` seconds or still unknown."""
    at = account.updated_at
    unknown = account.balance is None or account.positions is None or (account.bot and account.bot.result is None)
    return at is not None and time.time() - at < within and not unknown


async def refresh(user_id: int, network: str) -> None:
    """Read Nado once for everybody who waits for the same account. RAISES on a timeout."""
    key = (int(user_id), network)
    job = _jobs.get(key)
    if job is None or job.done():
        job = _jobs[key] = fire_and_forget(_refresh(*key), name=f"account-refresh-{key[0]}")
        job.add_done_callback(lambda done: _jobs.pop(key, None) if _jobs.get(key) is done else None)
    await asyncio.wait_for(asyncio.shield(job), _REFRESH_SECONDS)


async def _refresh(user_id: int, network: str) -> None:
    nado_sync.mark_user_active(user_id)
    await nado_sync.sync_user(user_id, network=network, reason="ui")
    facts = await run_blocking_db(read_facts, user_id)
    if facts.running and facts.network == network:
        figures = await run_blocking_sdk(read_figures, facts, live=True)
        if figures is not None:
            _figures[(user_id, network)] = figures
