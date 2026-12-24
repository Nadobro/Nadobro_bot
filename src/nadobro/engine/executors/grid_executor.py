"""Grid Executor — multi-level grid with a per-level state machine
(NOT_ACTIVE -> OPEN_ORDER_PLACED -> OPEN_ORDER_FILLED -> CLOSE_ORDER_PLACED ->
COMPLETE) and an aggregate Triple Barrier (limit_price hard stop / stop_loss).

Direction-generic: ``side=BUY`` is a long grid (buy a level, sell one step
up); ``side=SELL`` is a short grid (sell a level, buy one step down) — the
ReverseGridExecutor is the short configuration.

``activation_bounds`` keeps resting open orders within a fraction of mid. On a
limit_price / stop_loss breach the executor cancels every resting order and,
unless ``keep_position`` is set, flattens the net held inventory, terminating
with ``close_type=STOP_LOSS``.

Implemented in Phase 3.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

from src.nadobro.engine.adapter.base import (
    AdapterOutcomeUnknown,
    AdapterThrottled,
    Fill,
    NadoAdapterBase,
    NadoOrder,
    OrderState,
)
from src.nadobro.engine.executor_base import Executor, ExecutorFailed
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.types import (
    CloseType,
    OrderType,
    TradeType,
    TripleBarrierConfig,
    _dec,
)


# LIMIT ORDERS ONLY (2026-08-08, product ruling). This executor never sends a naked
# MARKET order. Entries and the ladder's paired per-level close legs REST post-only.
# Every risk exit — the stop-out flatten, the take-profit flatten, and D-Grid's
# profit-tier scale-out — is a MARKETABLE LIMIT: a bounded limit priced through the
# touch, so it crosses and fills like a taker but can never execute worse than its
# limit. An exit that may not fill is not an exit; an exit with no price bound is
# not one either.
#
# How far through the touch an exit prices. Wide enough to cross a normal book,
# bounded so a thin or gapped book cannot fill it at an arbitrary price.
_EXIT_CROSS_BP = Decimal("30")

# Rungs one pass may have refused (each after its own retries) before it gives up
# until the next tick: the rest would only drain the execute budget.
_MAX_REJECTED_RUNGS = 2

# A refused close is tried again on the next tick, then after 30s, 60s, ... up to this.
_CLOSE_RETRY_MAX_S = 300.0

# A position smaller than the book is believed once two reads this far apart say so.
_GONE_CONFIRM_S = 5.0


def _untracked(exc: ExecutorFailed) -> bool:
    """The order was sent, its reply was lost, and it has no digest to poll."""
    return isinstance(exc.__cause__, AdapterOutcomeUnknown)


class GridLevelState(Enum):
    NOT_ACTIVE = "NOT_ACTIVE"
    OPEN_ORDER_PLACED = "OPEN_ORDER_PLACED"
    OPEN_ORDER_FILLED = "OPEN_ORDER_FILLED"
    CLOSE_ORDER_PLACED = "CLOSE_ORDER_PLACED"
    COMPLETE = "COMPLETE"


@dataclass
class GridLevel:
    index: int
    open_price: Decimal
    close_price: Decimal
    amount_base: Decimal
    state: GridLevelState = GridLevelState.NOT_ACTIVE
    open_order_id: Optional[str] = None
    close_order_id: Optional[str] = None
    # Cumulative venue-side fills already recorded for this level. We track
    # base/quote/fee separately for both open and close legs so multi-price
    # fills (variable VWAP) can be ingested as exact deltas — BUG-GR-4 fix.
    _open_recorded: Decimal = Decimal(0)
    _open_quote_recorded: Decimal = Decimal(0)
    _open_fee_recorded: Decimal = Decimal(0)
    _close_recorded: Decimal = Decimal(0)
    _close_quote_recorded: Decimal = Decimal(0)
    _close_fee_recorded: Decimal = Decimal(0)
    # Base of this level's inventory closed by an order that is NOT its own close
    # leg — a profit-tier booking or the stop-out flatten. GRID-CLOSE-WATERMARK:
    # this used to be added into ``_close_recorded``, which ``_ingest`` assigns
    # ABSOLUTELY as the close ORDER's cumulative-fill watermark. Mixing a counter
    # into a watermark made ``_ingest`` subtract externally-closed base from the
    # close order's real fills: the fill was under-counted or dropped, its price
    # was divided by a shrunken delta, and the executor held phantom inventory
    # that permanently blocked D-Grid's next phase spawn.
    _close_booked_base: Decimal = Decimal(0)
    filled_base: Decimal = Decimal(0)
    filled_quote: Decimal = Decimal(0)
    # Refusals in a row of this level's close, and when it may be sent again.
    _close_refusals: int = 0
    _close_retry_at: float = 0.0
    # Its entry was refused: not sent again while the market is through its price.
    _open_refused: bool = False


@dataclass
class GridExecutorConfig:
    trading_pair: str
    side: TradeType
    start_price: Decimal
    end_price: Decimal
    limit_price: Decimal
    total_amount_quote: Decimal
    min_spread_between_orders: Decimal
    min_order_amount_quote: Decimal = Decimal(0)
    max_open_orders: int = 10
    max_orders_per_batch: int = 10
    order_frequency: float = 0.0
    activation_bounds: Optional[Decimal] = None
    safe_extra_spread: Decimal = Decimal(0)
    triple_barrier_config: Optional[TripleBarrierConfig] = None
    leverage: int = 1
    keep_position: bool = False
    # Continuous market-making grid: when True, a fully round-tripped level
    # (COMPLETE) is re-armed to a fresh NOT_ACTIVE slot each tick so the grid
    # keeps working its band (buy the dip, sell the pop, re-arm, repeat) instead
    # of draining to all-COMPLETE and terminating. Default False preserves the
    # classic one-shot ladder (grid/rgrid fill_anchored=0). D-Grid sets it True.
    recycle_levels: bool = False
    connector_name: str = "nado"

    def __post_init__(self) -> None:
        for f in ("start_price", "end_price", "limit_price", "total_amount_quote",
                  "min_spread_between_orders", "min_order_amount_quote", "safe_extra_spread"):
            setattr(self, f, _dec(getattr(self, f)))
        if self.activation_bounds is not None:
            self.activation_bounds = _dec(self.activation_bounds)


def generate_grid_levels(cfg: GridExecutorConfig) -> List[GridLevel]:
    lo, hi = sorted([cfg.start_price, cfg.end_price])
    spread = cfg.min_spread_between_orders
    if spread > 0 and hi > 0:
        max_by_spread = int((hi - lo) / (hi * spread))
    else:
        max_by_spread = cfg.max_open_orders
    n = max(1, min(cfg.max_open_orders, max_by_spread + 1))
    if n == 1:
        prices = [lo]
    else:
        step = (hi - lo) / (n - 1)
        prices = [lo + step * i for i in range(n)]
    cap = cfg.total_amount_quote / n
    step_frac = cfg.min_spread_between_orders + cfg.safe_extra_spread
    return _ladder_levels(prices, cap, cfg.side, step_frac, start_index=0)


def _ladder_levels(
    prices: List[Decimal], cap_quote: Decimal, side: TradeType, step_frac: Decimal,
    *, start_index: int,
) -> List[GridLevel]:
    """Build fresh NOT_ACTIVE grid levels from a list of open prices. The close
    leg sits one ``step_frac`` away on the profit side (above for a long grid,
    below for a short). Shared by initial generation and in-place re-centering.
    """
    levels: List[GridLevel] = []
    for i, p in enumerate(prices):
        if p <= 0:
            continue
        if side is TradeType.BUY:
            close_price = p * (Decimal(1) + step_frac)
        else:
            close_price = p * (Decimal(1) - step_frac)
        levels.append(GridLevel(index=start_index + i, open_price=p,
                                close_price=close_price, amount_base=cap_quote / p))
    return levels


def _ladder_prices(start: Decimal, end: Decimal, count: int) -> List[Decimal]:
    lo, hi = sorted([start, end])
    if count <= 1:
        return [lo]
    step = (hi - lo) / (count - 1)
    return [lo + step * i for i in range(count)]


class GridExecutor(Executor):
    def __init__(
        self,
        config: GridExecutorConfig,
        *,
        user_id: int,
        controller_id: str,
        adapter: NadoAdapterBase,
        inventory: Optional[InventoryRepository] = None,
        executor_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            user_id=user_id,
            controller_id=controller_id,
            trading_pair=config.trading_pair,
            adapter=adapter,
            inventory=inventory,
            keep_position=config.keep_position,
            executor_id=executor_id,
        )
        self.config = config
        self.levels: List[GridLevel] = generate_grid_levels(config)
        self._last_place_ts = 0.0
        # Real venue-order activity counters (cumulative for this executor's
        # life) so /status and the per-cycle log can report actual placements
        # instead of the always-0 engine cycle result. Summed per controller.
        self.orders_placed = 0
        self.orders_filled = 0
        self.orders_cancelled = 0
        # Accumulators for an external reduce-only close (a profit tier), mirroring
        # the per-level ones so a multi-price fill is ingested as exact deltas.
        self._book_recorded_base = Decimal(0)
        self._book_recorded_quote = Decimal(0)
        self._book_recorded_fee = Decimal(0)
        # The crossing exit (profit tier or stop-out flatten) whose fill is not
        # booked yet, and the tier base booked since ``take_settled_exit``.
        self._exit_id: Optional[str] = None
        self._settled_exit = Decimal(0)
        # A stop-out in progress.
        self._stopping: Optional[CloseType] = None
        # An order that may be live and cannot be polled or cancelled (see
        # ``_untracked``). Sending more next to it could double it, so this
        # executor only works what it already has.
        self.lost_order = False
        # The same for the stop-out's own flatten: never sent a second time.
        self._flatten_lost = False
        # Closes refused in this pass, and (when, how much) of the book the venue was
        # first seen not to hold. See ``_write_off_missing``.
        self._refused_closes = 0
        self._missing: Optional[Tuple[float, Decimal]] = None

    def _owns_anything(self) -> bool:
        """An order on the venue, or inventory nobody else would close."""
        return self._exit_id is not None or self._net_base() > 0 or any(
            lv.open_order_id or lv.close_order_id for lv in self.levels)

    def _terminate(self, close_type: CloseType) -> None:
        # gridengine-4: ending cancels and closes nothing, so an executor may not
        # give up over a failed venue call while it still owns something. It stays
        # active and the next tick tries again; the stop-out is what ends it.
        if close_type is CloseType.FAILED and self._owns_anything():
            return
        super()._terminate(close_type)

    @property
    def open_side(self) -> TradeType:
        return self.config.side

    @property
    def close_side(self) -> TradeType:
        return self.config.side.opposite

    # -- placement --------------------------------------------------------
    def _within_bounds(self, price: Decimal, mid: Decimal) -> bool:
        ab = self.config.activation_bounds
        if ab is None or mid <= 0:
            return True
        return abs(price - mid) / mid <= ab

    async def _place_open(self, level: GridLevel) -> None:
        order = await self._guard(
            lambda: self.adapter.place_order(
                self.trading_pair, self.open_side, OrderType.LIMIT_MAKER,
                level.amount_base, level.open_price, self.config.leverage, False,
            ),
            label="grid_open", fatal=False,
        )
        level.open_order_id = order.id
        level.state = GridLevelState.OPEN_ORDER_PLACED
        self.orders_placed += 1

    async def _place_close(self, level: GridLevel) -> None:
        await self._place_close_remaining(
            level,
            level.filled_base - level._close_recorded - level._close_booked_base,
        )

    async def _passive_close_price(self, target: Decimal) -> Decimal:
        """``target``, or the passive side of the book when the market has already
        passed it. The leg is post-only: at the old target the venue refuses it, and
        the touch is a better price than the target anyway."""
        try:
            book = await self.adapter.order_book(self.trading_pair)
        except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(no book: the venue judges the target itself)
            logger.debug("grid %s: no book to price the close against: %s", self.id, exc)
            return target
        tick = self.adapter.tick_size(self.trading_pair)
        bid = book.bids[0].price if book.bids else Decimal(0)
        ask = book.asks[0].price if book.asks else Decimal(0)
        if self.close_side is TradeType.SELL:
            return target if bid <= 0 or target >= bid + tick else max(target, ask, bid + tick)
        return target if ask <= 0 or target <= ask - tick else min(target, bid or target, ask - tick)

    async def _place_close_remaining(self, level: GridLevel, base_amount: Decimal) -> None:
        """Rest the exit for ``base_amount``. A close that cannot be placed leaves the
        level OPEN_ORDER_FILLED without an id, and every tick tries again
        (gridengine-2/-4/-5): it never raises, or the caller would lose the rest of
        its pass over one leg."""
        if base_amount <= 0:
            level.state = GridLevelState.COMPLETE
            return
        if self.lost_order or self.adapter.executes_throttled_this_cycle():
            return      # a drained budget is not asked again once per rung
        if self._refused_closes >= _MAX_REJECTED_RUNGS or time.time() < level._close_retry_at:
            return
        price = await self._passive_close_price(level.close_price)
        try:
            order = await self._guard(
                lambda: self.adapter.place_order(
                    self.trading_pair, self.close_side, OrderType.LIMIT_MAKER,
                    base_amount, price, self.config.leverage, True,
                ),
                label="grid_close", fatal=False,
            )
        except (AdapterThrottled, ExecutorFailed) as exc:
            if isinstance(exc, ExecutorFailed):
                if _untracked(exc):
                    self._note_lost_order(exc)
                else:
                    self._refused_closes += 1
                    level._close_refusals += 1
                    if level._close_refusals > 1:
                        level._close_retry_at = time.time() + min(
                            _CLOSE_RETRY_MAX_S, 30.0 * 2 ** min(level._close_refusals - 2, 10))
            logger.warning("grid %s: close for the rung at %s not placed (will be retried): %s",
                           self.id, level.open_price, exc)
            return
        level._close_refusals, level._close_retry_at = 0, 0.0
        self._missing = None            # the venue does hold something to close
        # The venue counts this order's fills from zero, so what an earlier close
        # leg of this level filled moves out of the per-order counters.
        level._close_booked_base += level._close_recorded
        level._close_recorded = level._close_quote_recorded = level._close_fee_recorded = Decimal(0)
        level.close_order_id = order.id
        level.state = GridLevelState.CLOSE_ORDER_PLACED
        self.orders_placed += 1

    async def _write_off_missing(self) -> None:
        """The venue refused a reduce-only close: drop from the book what the account
        no longer holds.

        gridengine-4: a position closed by hand, by a TP/SL or by a liquidation left
        its rungs asking for a close that can never be accepted, so the ladder never
        ended, and the retry sold into the next position the user opened. Two reads
        must agree, since one can be older than our last fill; a failed read decides
        nothing. Base under a close order of ours is left out: that order may be what
        closed it, and its own poll books it."""
        if self._exit_id is not None:
            return
        try:
            # ownership-P2: the account's net says nothing about this ladder while the user
            # holds the other side. Written off for it, the ladder was bought again and again.
            share = await self.adapter.own_share(self.trading_pair)
            held = share[0] if share is not None else await self.adapter.held_base(self.trading_pair)
        except Exception as exc:  # noqa: BLE001 - unknown, not flat
            logger.warning("grid %s: position read failed: %s", self.id, exc)
            held = None
        if held is None:
            return
        ours = self._our_side(held)
        if share is None and ours == 0 and _dec(held) != 0:
            return      # somebody holds the other side: ours may be netted into that
        loose = [(lv, lv.filled_base - lv._close_recorded - lv._close_booked_base)
                 for lv in self.levels if lv.close_order_id is None]
        gone = sum((base for _lv, base in loose), Decimal(0)) - ours
        if gone <= 0:
            self._missing = None
            return
        if share is None:       # with a share, the fills on record say the same
            now = time.time()
            if self._missing is None:
                self._missing = (now, gone)
                return
            since, first = self._missing
            if now - since < _GONE_CONFIRM_S:
                return
            gone = min(gone, first)
        self._missing = None
        logger.warning("grid %s: %s of %s was closed outside this run (the account holds %s); "
                       "taken off the book", self.id, gone, self.trading_pair, held)
        if self.inventory is not None:
            # At the average entry, so the write-off itself books no profit or loss.
            # Not a fill of ours: the trade recorder never sees it.
            hold = self.inventory.get(self.user_id, self.trading_pair, self.controller_id)
            entry = hold.avg_buy_price if self.open_side is TradeType.BUY else hold.avg_sell_price
            self.inventory.apply_fill(self.user_id, self.trading_pair, self.controller_id,
                                      self.close_side, gone, gone * (entry or Decimal(0)))
        for lv, base in loose:
            take = min(base, gone)
            if take <= 0:
                continue
            gone -= take
            lv._close_booked_base += take
            lv._close_refusals, lv._close_retry_at = 0, 0.0
            if self._stopping is None:
                await self._maybe_complete_level(lv)

    def _our_side(self, held: object) -> Decimal:
        return max(Decimal(0), _dec(held) if self.open_side is TradeType.BUY else -_dec(held))

    def _note_lost_order(self, exc: Exception) -> None:
        self.lost_order = True
        logger.error("grid %s: an order on %s may be live but cannot be tracked; no new "
                     "orders from this ladder: %s", self.id, self.trading_pair, exc)

    def _ingest(self, level: GridLevel, order: NadoOrder, side: TradeType, *, opening: bool) -> None:
        """Record the *delta* between the venue's current cumulative fill
        totals and what this level has already booked. BUG-GR-4 fix: track
        recorded base/quote/fee explicitly so multi-price (VWAP) fills give
        the right marginal price for each new chunk.
        BUG-GR-3 fix: pass the fee delta to the inventory book.
        """
        if opening:
            recorded_b = level._open_recorded
            recorded_q = level._open_quote_recorded
            recorded_f = level._open_fee_recorded
        else:
            recorded_b = level._close_recorded
            recorded_q = level._close_quote_recorded
            recorded_f = level._close_fee_recorded
        delta_base = order.filled_base - recorded_b
        if delta_base <= 0:
            return
        delta_quote = order.filled_quote - recorded_q
        delta_fee = order.fee_quote - recorded_f
        # Use the marginal price of this *chunk*, not the running VWAP.
        price = (delta_quote / delta_base) if delta_base > 0 else Decimal(0)
        self._record_fill(
            Fill(order.id, self.trading_pair, side, delta_base, price, delta_fee, time.time()),
            order,
        )
        if opening:
            level._open_recorded = order.filled_base
            level._open_quote_recorded = order.filled_quote
            level._open_fee_recorded = order.fee_quote
            level.filled_base = order.filled_base
            level.filled_quote = order.filled_quote
        else:
            level._close_recorded = order.filled_base
            level._close_quote_recorded = order.filled_quote
            level._close_fee_recorded = order.fee_quote

    # -- lifecycle --------------------------------------------------------
    async def on_create(self) -> None:
        self._activate()
        await self._maybe_place_opens()

    async def _maybe_place_opens(self) -> None:
        # Regime gate / inventory cap: the owning controller sets this flag
        # to stop NEW entry orders while letting existing close legs, stops,
        # and fills keep managing. Pause is "stop digging", never "flatten".
        if self.suppress_new_entries or self.lost_order:
            return
        if self.config.order_frequency > 0:
            if time.time() - self._last_place_ts < self.config.order_frequency:
                return
        mid = await self._guard(lambda: self.adapter.mid_price(self.trading_pair), label="mid")
        placed = rejected = 0
        last_rejection: Optional[ExecutorFailed] = None
        for level in self.levels:
            if placed >= self.config.max_orders_per_batch or rejected >= _MAX_REJECTED_RUNGS:
                break
            # Per-cycle opening budget (all strategies): once this cycle has issued
            # its allotted opening placements across every executor on this session,
            # stop opening NEW rungs — leave them NOT_ACTIVE so the next tick re-scans
            # and places them (identical to the suppress_new_entries / batch-cap
            # deferral: no state mutates, size is unchanged, close legs and stops keep
            # running). Bounds the deep-ladder signing burst without resizing orders.
            # EXECUTE-BUDGET-BACKOFF: also stop laying rungs once a placement this cycle
            # was throttled by the execute budget — the bucket is drained, so the rest
            # would 429 anyway. Remaining rungs are placed next tick once it refills.
            if self.adapter.opening_budget_exhausted() or self.adapter.execute_budget_exhausted():
                break
            if level._open_refused and (level.open_price >= mid if self.open_side is TradeType.BUY
                                        else level.open_price <= mid):
                continue    # post-only and the market is still through it: refused again
            if level.state is GridLevelState.NOT_ACTIVE and self._within_bounds(level.open_price, mid):
                # gridengine-3: once a rung rests, a rung that fails is left
                # NOT_ACTIVE for the next tick. Letting the failure end this
                # executor would abandon the resting rungs, and the controller
                # would lay a second full ladder on top of them.
                try:
                    await self._place_open(level)
                except AdapterThrottled:
                    if not self.orders_placed:
                        raise                       # nothing rests: a clean defer
                    break
                except ExecutorFailed as exc:
                    if _untracked(exc):
                        self._note_lost_order(exc)
                    if self.is_terminated:
                        raise
                    if self.lost_order:
                        break
                    rejected += 1
                    level._open_refused = True
                    last_rejection = exc
                    logger.warning("grid %s: rung at %s not placed (retried next tick): %s",
                                   self.id, level.open_price, exc)
                    continue
                placed += 1
        if placed:
            self._last_place_ts = time.time()
        if last_rejection is not None and not self.orders_placed:
            self._terminate(CloseType.FAILED)       # no rung could be placed at all
            raise last_rejection

    async def _withdraw_open(self, lv: GridLevel, *, why: str, place_close: bool = True) -> bool:
        """Take one level's resting OPEN off the venue. True only when the slot is
        genuinely free afterwards; False when the order may still rest, its last
        fills are unknown, or it had filled (its close leg is then working)."""
        oid = lv.open_order_id
        if oid is None:
            return True
        # Cancel the stale resting open, then re-poll to capture any partial fill
        # that landed before the cancel (BUG-GR-1 pattern).
        try:
            # Deliberately NOT via self._guard: _guard counts failures against the
            # executor's budget and TERMINATES it FAILED after a few, and
            # _terminate() does not cancel resting orders — so a spell of cancel
            # errors killed the ladder outright and it never re-quoted again,
            # reproducing the very stale-quote symptom this branch exists to fix
            # (probed: 4 failed re-centers -> FAILED, then zero orders on every
            # later tick). This runs again next cycle, so a transient cancel
            # failure must cost nothing but this round. Audit round 3.
            await self.adapter.cancel_order(oid)
            self.orders_cancelled += 1
        except Exception as exc:  # noqa: BLE001
            # RECENTER-ORPHAN (fail closed). ``cancel_order`` only returns after
            # verifying the order really is off the book, so an exception here
            # means it is STILL LIVE on the venue. Freeing the slot would re-quote
            # on top of it AND drop its id, so nothing could ever cancel it again —
            # the ladder would run at double the intended exposure. Keep the level
            # bound to its live order and let the next cycle retry.
            logger.warning(
                "grid %s: %s cancel failed for %s (retrying next cycle, level kept): %s",
                self.id, why, oid, exc,
            )
            return False
        try:
            refreshed = await self.adapter.order_status(oid)
            self._ingest(lv, refreshed, self.open_side, opening=True)
        except Exception as exc:  # noqa: BLE001
            # FAIL CLOSED, like the cancel above (audit round 4). The cancel
            # SUCCEEDED, so this order is off the book — but we do not know how
            # much of it FILLED before it went. Freeing the slot here discards that
            # fill: the level is re-quoted as if empty, the held base is never given
            # a close leg, and the position silently drifts from what the ladder
            # thinks it holds. Keep the level and re-probe next cycle; the id is
            # retained so the fill can still be recovered.
            logger.warning(
                "grid %s: %s status probe failed for %s (%s) — keeping the level so an "
                "unknown partial fill is not discarded",
                self.id, why, oid, exc,
            )
            return False
        if not refreshed.state.is_terminal:
            # Off the book, but how much of it filled is not known yet: keep the
            # level, on_tick books the fill (gridengine-10).
            return False
        lv.open_order_id = None
        if lv.filled_base > 0:
            # Partial inventory now held — book its close leg and keep it.
            lv.state = GridLevelState.OPEN_ORDER_FILLED
            if place_close:
                await self._place_close(lv)
            return False
        return True

    async def withdraw_resting_opens(self) -> None:
        """Pull every resting ENTRY off the venue; close legs and stops stay.

        ``suppress_new_entries`` only stops NEW levels — the ladder already on the
        book keeps filling. That is right for a regime pause and wrong for a hit
        loss limit, where each of those fills is fresh exposure past the limit."""
        if self.is_terminated:
            return
        for lv in self.levels:
            if lv.state is GridLevelState.OPEN_ORDER_PLACED and lv.open_order_id is not None:
                # What filled gets its close leg from this executor's own tick, which
                # follows: asking twice in one tick would count two refusals.
                if await self._withdraw_open(lv, why="loss-limit withdraw", place_close=False):
                    lv.state = GridLevelState.NOT_ACTIVE

    async def recenter(self, start_price: object, end_price: object) -> None:
        """Re-quote the resting (unfilled) open ladder around a new ``[start,
        end]`` band WITHOUT realizing the held position. Levels that hold
        inventory (``OPEN_ORDER_FILLED`` / ``CLOSE_ORDER_PLACED``) keep their
        close legs working at the original target — only free / completed slots
        are cancelled and re-priced. This is a true grid re-center, NOT a
        flatten: no market order, no reduce-only close.
        """
        if self.is_terminated or self._stopping is not None:
            return
        start = _dec(start_price)
        end = _dec(end_price)
        if start <= 0 or end <= 0:
            return

        kept: List[GridLevel] = []
        for lv in self.levels:
            if lv.state in (GridLevelState.OPEN_ORDER_FILLED, GridLevelState.CLOSE_ORDER_PLACED):
                kept.append(lv)  # holding inventory — leave the close leg working
                continue
            if lv.state is GridLevelState.OPEN_ORDER_PLACED and lv.open_order_id is not None:
                if not await self._withdraw_open(lv, why="recenter"):
                    kept.append(lv)
                    continue
            # NOT_ACTIVE, COMPLETE, or an emptied open: this slot is free to recycle.

        # Re-quote the free capacity across the new band. Per-level size stays
        # total / max_open_orders so the grid's notional-per-level is unchanged.
        fresh_count = max(0, self.config.max_open_orders - len(kept))
        if fresh_count > 0:
            spread = self.config.min_spread_between_orders
            lo, hi = sorted([start, end])
            if spread > 0 and hi > 0:
                max_by_spread = int((hi - lo) / (hi * spread)) + 1
                fresh_count = max(1, min(fresh_count, max_by_spread))
            cap = self.config.total_amount_quote / Decimal(max(1, self.config.max_open_orders))
            step_frac = self.config.min_spread_between_orders + self.config.safe_extra_spread
            prices = _ladder_prices(start, end, fresh_count)
            fresh = _ladder_levels(prices, cap, self.open_side, step_frac, start_index=len(kept))
        else:
            fresh = []
        self.levels = kept + fresh
        logger.info(
            "grid %s recentered: kept=%s holding inventory, requoted=%s opens in [%s, %s]",
            self.id, len(kept), len(fresh), start, end,
        )
        # Place the re-priced opens now (subject to the usual suppress/bounds). The
        # caller awaits this outside the orchestrator, so a failure here would end
        # the whole controller; on_tick lays the rungs instead.
        try:
            await self._maybe_place_opens()
        except (AdapterThrottled, ExecutorFailed) as exc:
            logger.warning("grid %s: re-centered rungs not placed (retried next tick): %s", self.id, exc)

    def _exit_cross_price(self, mid: Decimal) -> Optional[Decimal]:
        """A limit price far enough THROUGH the touch to cross, and no further.

        LIMIT ORDERS ONLY: an exit must act, so it is priced aggressively; but it is
        still a limit, so a gapped or thin book cannot fill it at an arbitrary
        price the way a naked MARKET order can. ``None`` when there is no usable
        mid — the caller then has nothing safe to price against.
        """
        if mid is None or mid <= 0:
            return None
        slip = _EXIT_CROSS_BP / Decimal(10000)
        if self.close_side is TradeType.SELL:
            return mid * (Decimal(1) - slip)     # sell down through the bid
        return mid * (Decimal(1) + slip)         # buy up through the ask

    def _unclosed_base(self) -> Decimal:
        held = sum(
            (lv.filled_base - lv._close_recorded - lv._close_booked_base
             for lv in self.levels),
            Decimal(0),
        )
        return max(Decimal(0), held)

    async def _ingest_book(self, order: NadoOrder, *, crossed: bool = False) -> Decimal:
        """Book the fill of an external reduce-only close (a profit tier).

        Mirrors :meth:`_ingest` — marginal price for the chunk, fee delta passed
        through — but against this executor's booking accumulators rather than a
        level's, and it advances per-level close accounting by the SAME delta so
        ``_net_base`` and the resting close legs stay consistent with the venue.
        Returns the base newly closed.
        """
        delta_base = _dec(getattr(order, "filled_base", 0) or 0) - self._book_recorded_base
        if delta_base <= 0:
            return Decimal(0)
        delta_quote = _dec(getattr(order, "filled_quote", 0) or 0) - self._book_recorded_quote
        delta_fee = _dec(getattr(order, "fee_quote", 0) or 0) - self._book_recorded_fee
        self._book_recorded_base += delta_base
        self._book_recorded_quote += delta_quote
        self._book_recorded_fee += delta_fee
        price = (delta_quote / delta_base) if delta_base > 0 else Decimal(0)
        self._record_fill(
            Fill(order.id, self.trading_pair, self.close_side, delta_base, price,
                 delta_fee, time.time()),
            order,
            crossed=crossed or None,
        )
        await self._advance_close_accounting(delta_base)
        return delta_base

    @property
    def held_base(self) -> Decimal:
        """What this ladder holds, signed. From its own books: no read."""
        net = self._net_base()
        return net if self.open_side is TradeType.BUY else -net

    @property
    def stop_unsettled(self) -> bool:
        """A stop-out sent a close, or left an order, whose fill is not known yet."""
        return self._stopping is not None and not self.is_terminated and (
            self._exit_id is not None or self._flatten_lost or any(
                lv.open_order_id or lv.close_order_id for lv in self.levels))

    @property
    def exit_pending(self) -> bool:
        """A crossing exit was sent and what it filled is not known yet."""
        return self._exit_id is not None or self.lost_order

    def take_settled_exit(self) -> Decimal:
        """Base closed by a tier after its ``reduce_position`` call returned."""
        settled, self._settled_exit = self._settled_exit, Decimal(0)
        return settled

    def _track_exit(self, order: NadoOrder) -> None:
        """``order`` is the crossing exit to settle; its fills count from zero."""
        self._exit_id = order.id
        self._book_recorded_base = Decimal(0)
        self._book_recorded_quote = Decimal(0)
        self._book_recorded_fee = Decimal(0)
        self.orders_placed += 1

    async def _book_exit(self, order: Optional[NadoOrder]) -> Decimal:
        """Book what a crossing exit filled so far (a marketable limit IS a taker
        fill), attributed across the levels like any external close."""
        if order is None:
            return Decimal(0)
        booked = await self._ingest_book(order, crossed=True)
        if order.state.is_terminal:
            self._exit_id = None
        return booked

    async def _settle_exit(self) -> None:
        """Book the pending tier; withdraw it when the market moved away from its
        limit (it would rest as a stale order), then book again."""
        if self._exit_id is None:
            return
        booked = await self._book_exit(await self._stop_poll(self._exit_id))
        if self._exit_id is not None:
            await self._stop_cancel(self._exit_id)
            booked += await self._book_exit(await self._stop_poll(self._exit_id))
        self._settled_exit += booked
        if booked > 0:
            self.orders_filled += 1

    async def reduce_position(
        self, amount_base: object, mid: Optional[Decimal] = None,
    ) -> Decimal:
        """Close up to ``amount_base`` of held inventory by CROSSING, and return
        the base actually reduced.

        TAKER RISK EXITS (2026-08-08, product ruling). This is D-Grid's profit-tier
        scale-out — a risk exit, and every risk exit crosses now. A brief maker
        experiment rested it post-only and chased the touch; that produced the
        whole class of defects this replaced: a tier chasing a reversing mid until
        it booked a LOSS, a slice stranded below one lot, an order orphaned on the
        flat branch with nobody left to drive it, and a partial fill colliding with
        the level close watermark. An exit that may not fill is not an exit.
        Entries and the ladder's paired per-level close legs stay post-only —
        those have no deadline and earn the spread.

        Only what actually FILLED is booked: booking the request would inject a
        phantom close at price 0 into inventory and wrongly advance per-level
        accounting. The venue's reply does not say what a marketable limit filled,
        so the order stays pending (``exit_pending``) until a poll does; no other
        exit is sent meanwhile, and ``take_settled_exit`` hands over the late part
        (gridengine-1: reading that reply as "unfilled" sold the slice every tick).

        DGRID-BOOK-RACE fix (kept): the reduction is routed THROUGH this executor
        rather than fired at the adapter behind its back, so the fill lands in the
        shared inventory AND advances per-level close accounting — its resting
        close legs and the controller's net view cannot drift apart.
        """
        if self.is_terminated or self._stopping is not None or self.exit_pending:
            return Decimal(0)
        amount = _dec(amount_base)
        if amount <= 0:
            return Decimal(0)
        reduce = min(amount, self._unclosed_base())
        if reduce <= 0:
            return Decimal(0)
        # No min-notional guard: a crossing order is not subject to the venue's
        # RESTING minimum, which is exactly why crossing is the right tool for an
        # exit that would otherwise be too small to place at all.
        if mid is None:
            mid = await self._guard(
                lambda: self.adapter.mid_price(self.trading_pair), label="grid_book_mid",
            )
        # NOT via _guard: it terminates the executor FAILED after its retries, and
        # _terminate cancels nothing — so a transient venue error on a DISCRETIONARY
        # profit tier used to kill the ladder and strand every resting order on the
        # venue with no executor driving them. A tier is best-effort; the stop-out
        # flatten is the path that may terminate.
        try:
            order = await self.adapter.place_order(
                self.trading_pair, self.close_side, OrderType.LIMIT,
                reduce, self._exit_cross_price(_dec(mid or 0)),
                self.config.leverage, True,
            )
        except AdapterOutcomeUnknown as exc:
            if exc.order is None:
                self._note_lost_order(exc)
                return Decimal(0)
            order = exc.order
        except Exception as exc:  # noqa: BLE001 - booking is best-effort, retry next tick
            logger.warning("grid %s: profit-tier book failed (retry next tick): %s",
                           self.id, exc)
            return Decimal(0)
        if order is None:
            return Decimal(0)
        self._track_exit(order)
        booked = await self._book_exit(order)
        if booked > 0:
            self.orders_filled += 1
        return booked

    async def _maybe_complete_level(self, lv: GridLevel) -> bool:
        """Complete a level whose inventory is fully closed, cancelling any close
        leg still resting for base that is already gone.

        Needed because a level can be closed by TWO orders — its own close leg and
        an external booking (profit tier / stop-out flatten) — and neither alone
        reports "FILLED" for the whole level. Without this, a level closed half by
        a tier and half by a partial close-leg fill stays CLOSE_ORDER_PLACED with
        an oversized order still on the book: reduce-only stops it over-closing,
        but it is a stale order against inventory the executor no longer holds.
        """
        if lv._close_recorded + lv._close_booked_base < lv.filled_base:
            return False
        # BOTH legs. A level can be completed while its OPEN order is still resting
        # and only partially filled — an external close books the filled part, which
        # is all this level "holds". Clearing only the close leg left the entry live
        # on the venue, and with recycle_levels (D-Grid's default) the recycled slot
        # DISCARDS the id and places a second entry at the same price: two live
        # orders on one rung, the orphan invisible to _net_base, to
        # _cancel_all_resting and to the flat check that gates the next phase.
        for attr, label in (("open_order_id", "grid_open_complete_cancel"),
                            ("close_order_id", "grid_close_complete_cancel")):
            oid = getattr(lv, attr)
            if oid is None:
                continue
            cid = oid
            try:
                await self._guard(lambda: self.adapter.cancel_order(cid), label=label)
                self.orders_cancelled += 1
            except Exception as exc:  # noqa: BLE001 - retried: the order may still rest
                logger.warning("grid %s: completing level cancel failed for %s: %s",
                               self.id, cid, exc)
                return False
            if not await self._ingest_cancelled(lv, cid, opening=attr == "open_order_id"):
                return False        # on_tick polls it until its fill is known
            setattr(lv, attr, None)
        if lv._close_recorded + lv._close_booked_base < lv.filled_base:
            lv.state = GridLevelState.OPEN_ORDER_FILLED     # its entry filled some more
            return True                                     # on_tick rests the exit for it
        lv.state = GridLevelState.COMPLETE
        return True

    async def _ingest_cancelled(self, lv: GridLevel, oid: str, *, opening: bool) -> bool:
        """Book what a just-cancelled leg filled up to its cancel; False = not known yet."""
        order = await self._stop_poll(oid)
        if order is None:
            return False
        self._ingest(lv, order, self.open_side if opening else self.close_side, opening=opening)
        return order.state.is_terminal

    async def _advance_close_accounting(self, filled: Decimal) -> None:
        """Attribute ``filled`` base of closing volume across the levels holding
        inventory, so resting close legs don't try to re-close it."""
        remaining = filled
        for lv in self.levels:
            if remaining <= 0:
                break
            lv_held = lv.filled_base - lv._close_recorded - lv._close_booked_base
            if lv_held <= 0:
                continue
            take = min(lv_held, remaining)
            lv._close_booked_base += take
            remaining -= take
            if self._stopping is not None and (lv.open_order_id or lv.close_order_id):
                continue        # the stop-out is still settling this level's orders
            if await self._maybe_complete_level(lv):
                continue
            # Booked only PART of this level: its resting close leg is now sized for
            # base the level no longer holds. reduce_only is an account-level flag,
            # not per-level, so with other rungs still holding inventory the
            # oversized leg fills in full and closes ANOTHER rung's base at this
            # rung's price. Re-place it at what is actually left.
            if lv.state is GridLevelState.CLOSE_ORDER_PLACED and lv.close_order_id:
                cid = lv.close_order_id
                try:
                    await self._guard(lambda: self.adapter.cancel_order(cid),
                                      label="grid_close_resize_cancel")
                    self.orders_cancelled += 1
                except Exception as exc:  # noqa: BLE001 - cancel is best-effort
                    logger.warning("grid %s: close-leg resize cancel failed for %s: %s",
                                   self.id, cid, exc)
                    continue          # leave it be rather than double-place
                if not await self._ingest_cancelled(lv, cid, opening=False):
                    continue          # on_tick places the rest once its fill is known
                lv.close_order_id = None
                lv.state = GridLevelState.OPEN_ORDER_FILLED
                await self._place_close_remaining(
                    lv, lv.filled_base - lv._close_recorded - lv._close_booked_base,
                )

    async def on_tick(self) -> None:
        if self.is_terminated:
            return
        if self._stopping is not None:
            # Finish the stop-out whatever the price does now: its ladder is
            # already cancelled, and resuming would lay a new one.
            await self._stop_out(self._stopping)
            return
        await self._settle_exit()
        mid = await self._guard(lambda: self.adapter.mid_price(self.trading_pair), label="mid")
        if self._stop_breached(mid):
            await self._stop_out(CloseType.STOP_LOSS)
            return
        if self._take_profit_breached(mid):
            # GRID-TP-DEAD fix: the configured take_profit was passed into the
            # barrier but never read, so an executor-level TP never fired (only
            # the per-level close legs + the session rail booked profit). Honor
            # it now — a favorable move of ``take_profit`` from the average entry
            # flattens the position to lock the gain.
            await self._stop_out(CloseType.TAKE_PROFIT)
            return
        failed = 0
        for level in self.levels:
            try:
                await self._process_level(level, mid)
            except ExecutorFailed as exc:
                # One unreadable order must not stop the others from being managed.
                failed += 1
                logger.warning("grid %s: rung at %s not managed this tick: %s",
                               self.id, level.open_price, exc)
                if failed >= _MAX_REJECTED_RUNGS:
                    break
        refused, self._refused_closes = self._refused_closes, 0
        if failed >= _MAX_REJECTED_RUNGS:
            return
        if refused:
            await self._write_off_missing()
        if self.config.recycle_levels:
            # Continuous grid: re-arm round-tripped levels so the band keeps
            # working. New entries still pass through _maybe_place_opens, which
            # honors suppress_new_entries (the controller's net-exposure cap),
            # so this can't accumulate past the inventory limit.
            self._recycle_completed_levels()
        await self._maybe_place_opens()
        if not self.config.recycle_levels and all(
            lv.state is GridLevelState.COMPLETE for lv in self.levels
        ):
            self._terminate(CloseType.COMPLETED)

    def _recycle_completed_levels(self) -> None:
        """Reset fully round-tripped levels (open filled + close filled) back to
        a fresh NOT_ACTIVE slot at the same band price so ``_maybe_place_opens``
        re-issues the entry. The completed round trip is already booked into the
        shared inventory, so zeroing the level's local accounting is safe — the
        new open is a new position with its own close leg. Price-following is
        handled separately by the controller's re-center (which re-prices free
        slots toward the current mid)."""
        for i, lv in enumerate(self.levels):
            if lv.state is GridLevelState.COMPLETE:
                self.levels[i] = GridLevel(
                    index=lv.index, open_price=lv.open_price,
                    close_price=lv.close_price, amount_base=lv.amount_base,
                )

    def _take_profit_breached(self, mid: Decimal) -> bool:
        """True when price has moved FAVORABLY by ``take_profit`` from the
        average entry (BUY: up; SELL: down). Mirrors ``_stop_breached``'s
        avg-entry reference so SL and TP use one consistent basis. Inert until
        there is a real average entry (no position ⇒ nothing to take)."""
        tb = self.config.triple_barrier_config
        if tb is None or tb.take_profit is None:
            return False
        avg = self._avg_entry()
        if avg is None:
            return False
        if self.open_side is TradeType.BUY and mid >= avg * (Decimal(1) + tb.take_profit):
            return True
        if self.open_side is TradeType.SELL and mid <= avg * (Decimal(1) - tb.take_profit):
            return True
        return False

    def _stop_breached(self, mid: Decimal) -> bool:
        lp = self.config.limit_price
        if self.open_side is TradeType.BUY:
            if lp > 0 and mid <= lp:
                return True
        else:
            if lp > 0 and mid >= lp:
                return True
        tb = self.config.triple_barrier_config
        if tb is not None and tb.stop_loss is not None:
            avg = self._avg_entry()
            if avg is not None:
                if self.open_side is TradeType.BUY and mid <= avg * (Decimal(1) - tb.stop_loss):
                    return True
                if self.open_side is TradeType.SELL and mid >= avg * (Decimal(1) + tb.stop_loss):
                    return True
        return False

    def _avg_entry(self) -> Optional[Decimal]:
        base = sum((lv.filled_base for lv in self.levels), Decimal(0))
        quote = sum((lv.filled_quote for lv in self.levels), Decimal(0))
        return (quote / base) if base > 0 else None

    async def _process_level(self, level: GridLevel, mid: Decimal) -> None:
        if level.state is GridLevelState.OPEN_ORDER_PLACED:
            assert level.open_order_id is not None
            oid = level.open_order_id
            order = await self._guard(lambda: self.adapter.order_status(oid), label="grid_open_status")
            # Always ingest any partial fills first so we don't lose inventory
            # records when the order is about to be cancelled (BUG-GR-1) or
            # was externally cancelled/rejected (BUG-GR-2).
            self._ingest(level, order, self.open_side, opening=True)
            if order.state is OrderState.FILLED:
                level.state = GridLevelState.OPEN_ORDER_FILLED
                self.orders_filled += 1
                await self._place_close(level)
                return
            if order.state in (OrderState.CANCELLED, OrderState.REJECTED):
                # BUG-GR-2 fix: external cancel/reject. If we got any fills,
                # close them via the close leg; otherwise return to NOT_ACTIVE
                # so the next placement cycle re-issues the open.
                level.open_order_id = None
                if level.filled_base > 0:
                    level.state = GridLevelState.OPEN_ORDER_FILLED
                    await self._place_close(level)
                else:
                    level.state = GridLevelState.NOT_ACTIVE
                return
            if self.config.activation_bounds is not None and not self._within_bounds(level.open_price, mid):
                # BUG-GR-1 fix: cancel, then RE-POLL to capture any fills that
                # arrived between status and cancel. If any base was filled,
                # treat the level as opened and book the close leg.
                try:
                    await self._guard(lambda: self.adapter.cancel_order(oid), label="grid_cancel")
                    self.orders_cancelled += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "grid %s: out-of-bounds cancel failed for %s — order may still be resting: %s",
                        self.id, oid, exc,
                    )
                try:
                    post_cancel = await self._guard(
                        lambda: self.adapter.order_status(oid), label="grid_open_post_cancel",
                    )
                    self._ingest(level, post_cancel, self.open_side, opening=True)
                    if not post_cancel.state.is_terminal:
                        # Still resting, or gone with its fill not listed yet
                        # (gridengine-10): keep polling the same order.
                        return
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "grid %s: post-cancel status probe failed for %s — last fills may be unbooked: %s",
                        self.id, oid, exc,
                    )
                    return      # keep the id: dropping it would lose the fill
                level.open_order_id = None
                if level.filled_base > 0:
                    level.state = GridLevelState.OPEN_ORDER_FILLED
                    await self._place_close(level)
                else:
                    level.state = GridLevelState.NOT_ACTIVE
        elif level.state is GridLevelState.OPEN_ORDER_FILLED:
            await self._place_close(level)      # its close could not be placed earlier
        elif level.state is GridLevelState.CLOSE_ORDER_PLACED:
            assert level.close_order_id is not None
            cid = level.close_order_id
            order = await self._guard(lambda: self.adapter.order_status(cid), label="grid_close_status")
            self._ingest(level, order, self.close_side, opening=False)
            if order.state is OrderState.FILLED:
                level.state = GridLevelState.COMPLETE
                self.orders_filled += 1
                return
            # A tier may already have closed the rest of this level, so the level
            # can be whole even when THIS order is only partially filled.
            if await self._maybe_complete_level(level):
                return
            if order.state in (OrderState.CANCELLED, OrderState.REJECTED):
                # BUG-GR-2 fix: re-place the close leg for the remaining base
                # if any. If the level is fully closed via partials, complete it.
                level.close_order_id = None
                remaining = (level.filled_base - level._close_recorded
                             - level._close_booked_base)
                if remaining <= 0:
                    level.state = GridLevelState.COMPLETE
                else:
                    # Drop back to OPEN_ORDER_FILLED so _place_close re-issues
                    # against the remaining inventory.
                    level.state = GridLevelState.OPEN_ORDER_FILLED
                    if self.adapter.own_part is not None:
                        # ownership-P9: a close by hand cancels this leg too. Placed again it
                        # sells what the user has bought since.
                        await self._write_off_missing()
                        remaining = (level.filled_base - level._close_recorded
                                     - level._close_booked_base)
                    if remaining > 0:
                        await self._place_close_remaining(level, remaining)

    # -- stop / teardown --------------------------------------------------
    async def _cancel_all_resting(self) -> Set[str]:
        """Cancel every order of the ladder; returns the ones now off the book."""
        return {
            oid for level in self.levels
            for oid in (level.open_order_id, level.close_order_id)
            if oid is not None and await self._stop_cancel(oid)
        }

    async def _stop_cancel(self, oid: str) -> bool:
        try:
            # Not fatal: a failed cancel must not end the executor that has to
            # retry it and close the position.
            await self._guard(lambda: self.adapter.cancel_order(oid), label="grid_cancel_all", fatal=False)
            self.orders_cancelled += 1
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "grid %s: stop-out cancel failed for %s — order may still be resting: %s",
                self.id, oid, exc,
            )
            return False

    def _net_base(self) -> Decimal:
        opened = sum((lv.filled_base for lv in self.levels), Decimal(0))
        closed = sum(
            (lv._close_recorded + lv._close_booked_base for lv in self.levels),
            Decimal(0),
        )
        return opened - closed

    async def _stop_out(self, close_type: CloseType) -> None:
        """Cancel everything, close what is held, terminate. A pass that cannot
        finish leaves the executor active and ``on_tick`` runs it again: ending with
        an order whose fill is not known yet would lose that position."""
        self._stopping = close_type = self._stopping or close_type
        gone = await self._cancel_all_resting()
        # After cancelling open orders, re-poll levels to absorb any last
        # partial fills (BUG-GR-1 again at stop-out time).
        unknown: List[str] = []
        closing = Decimal(0)        # in close legs that left the book, so probably filled
        for level in self.levels:
            for attr, opening in (("open_order_id", True), ("close_order_id", False)):
                oid = getattr(level, attr)
                if oid is None:
                    continue
                refreshed = await self._stop_poll(oid)
                if refreshed is not None:
                    self._ingest(level, refreshed, self.open_side if opening else self.close_side, opening=opening)
                if refreshed is None or not refreshed.state.is_terminal:
                    unknown.append(oid)
                    if not opening and oid in gone and refreshed is not None:
                        closing += refreshed.amount_base - refreshed.filled_base
                else:
                    setattr(level, attr, None)
        # The exit an earlier pass or a profit tier sent: a second one before we know what it
        # filled would sell the same base twice.
        if self._exit_id is not None:
            await self._stop_cancel(self._exit_id)
            await self._book_exit(await self._stop_poll(self._exit_id))
        net = self._net_base() - closing
        netted = Decimal(0)
        if self._flatten_lost:
            await self._write_off_missing()     # all that can still tell what it did
        elif not self.config.keep_position and net > 0 and self._exit_id is None:
            net, netted = await self._closable(net)
            if net <= 0:
                await self._write_off_missing()
        if not self._flatten_lost and not self.config.keep_position and net > 0 and self._exit_id is None:
            stop_mid = await self._guard(
                lambda: self.adapter.mid_price(self.trading_pair), label="grid_stop_mid",
            )
            exit_px = self._exit_cross_price(_dec(stop_mid or 0))
            try:
                flat = await self._guard(
                    lambda: self.adapter.place_order(
                        self.trading_pair, self.close_side, OrderType.LIMIT, net,
                        exit_px, self.config.leverage, True,
                    ),
                    label="grid_flatten",
                )
            except ExecutorFailed as exc:
                if _untracked(exc):         # a second flatten could sell the base twice
                    self._note_lost_order(exc)
                    self._flatten_lost = True
                    raise
                await self._write_off_missing()
                if self._net_base() > closing:
                    raise
            else:
                self._track_exit(flat)
                await self._book_exit(flat)
        remaining = Decimal(0) if self.config.keep_position else self._net_base() - netted
        if unknown or self._exit_id is not None or remaining > Decimal("1e-12"):
            logger.warning(
                "grid %s: %s not finished (open base=%s, flatten=%s, unresolved orders=%s); "
                "executor remains active for retry",
                self.id, close_type.name, remaining, self._exit_id, unknown,
            )
            return
        self._terminate(close_type)

    async def _closable(self, net: Decimal) -> Tuple[Decimal, Decimal]:
        """``(closable, netted)`` of ``net`` beside somebody else's position: no more than
        the run's own part (ownership-P9), and what of that is already gone against an
        opposite position, which no reduce-only order can close. All of it when unknown."""
        try:
            share = await self.adapter.own_share(self.trading_pair)
        except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(a stop must act; it closes no more than its own fills)
            logger.warning("grid %s: the run's part of %s is unreadable: %s", self.id, self.trading_pair, exc)
            return net, Decimal(0)
        if share is None:
            return net, Decimal(0)
        own = min(net, self._our_side(share[0]))
        closable = min(own, self._our_side(share[1]))
        return closable, own - closable

    async def _stop_poll(self, oid: str) -> Optional[NadoOrder]:
        """One order's state during a stop-out; ``None`` = could not be read."""
        try:
            return await self._guard(
                lambda: self.adapter.order_status(oid), label="grid_stop_status", fatal=False)
        except Exception as exc:  # noqa: BLE001 - unknown: the next pass asks again
            logger.warning("grid %s: stop-out status refresh failed for %s: %s", self.id, oid, exc)
            return None

    async def on_stop(self, close_type: CloseType = CloseType.EARLY_STOP) -> None:
        if self.is_terminated:
            return
        await self._stop_out(close_type)
