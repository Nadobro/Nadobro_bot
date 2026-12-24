"""TWAP Executor — slices the parent size across
``total_duration / order_interval`` and works the slices over time.

- The amount due at each slot is the parent's linear target so far, less what was
  already sent. So nothing is lost to rounding, and the amounts SENT never add up
  to more than the parent, whatever is known about their fills.
- A slot whose amount is under the venue minimum sends nothing and leaves it to
  the next one; a tail under the minimum goes with the slice before it. No slice
  is ever grown.
- MAKER posts each slice at mid; if it is unfilled when the next slice comes
  due it is cancelled and rolled forward (the slice is *lost*, not retried). The
  next one is placed only once the venue confirmed that the old one is gone.
- TAKER fires a MARKET order at each scheduled time. The fills of an order can be
  listed late, so every slice is polled until it is settled.
- A read that fails says nothing: the tick is skipped, the TWAP goes on.
- Metrics: ``average_executed_price`` (VWAP), ``filled_amount_base``,
  ``cumulative_fees``, ``trade_pnl`` (vs price at t0), ``net_pnl``.

Slice scheduling is derived from ``start_ts`` (mutable so tests can advance
the clock deterministically).

Implemented in Phase 3.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

from src.nadobro.engine.adapter.base import (
    AdapterError, AdapterOutcomeUnknown, AdapterThrottled, Fill, NadoAdapterBase, NadoOrder,
    OrderState,
)
from src.nadobro.engine.desk_plan import twap_slice_count
from src.nadobro.engine.executor_base import Executor, ExecutorFailed
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.types import CloseType, OrderType, TradeType, _dec

# A slice is sent only when it is worth this much more than the venue minimum: a
# market sell is priced up to 1% under the touch, and the venue looks at that price.
MIN_SLICE_MARGIN = Decimal("1.02")
# Unsettled slices read per tick (each read is an archive query).
POLLS_PER_TICK = 5
# How long the end of the TWAP waits for its last slices to settle. After that it
# ends with ``open_orders`` left, and its owner calls on_stop until they are gone.
SETTLE_WAIT_S = 60.0


@dataclass
class TWAPExecutorConfig:
    trading_pair: str
    side: TradeType
    total_amount_quote: Decimal
    total_duration: float
    order_interval: float
    mode: str = "MAKER"  # "MAKER" | "TAKER"
    activation_bounds: Optional[Decimal] = None
    leverage: int = 1
    connector_name: str = "nado"
    # MAKER slice offset from mid in bps: a BUY rests BELOW mid and a SELL
    # ABOVE it (buy low / sell high), re-anchored to the live mid every slice
    # so the quotes follow price. 0 = legacy at-mid pricing.
    maker_offset_bp: float = 0.0
    # Set when the size was given in coins: the slices are then shares of it, and
    # the price decides only what they cost.
    total_amount_base: Optional[Decimal] = None
    # Slices that close an existing position: the venue then refuses to flip it.
    reduce_only: bool = False

    def __post_init__(self) -> None:
        self.total_amount_quote = _dec(self.total_amount_quote)
        if self.total_amount_base is not None:
            self.total_amount_base = _dec(self.total_amount_base)
        if self.order_interval <= 0:
            raise ValueError("order_interval must be > 0")
        if self.total_duration < self.order_interval:
            raise ValueError("total_duration must be >= order_interval")

    @property
    def n_orders(self) -> int:
        return twap_slice_count(self.total_duration, self.order_interval)

    @property
    def amount_per_order_quote(self) -> Decimal:
        return self.total_amount_quote / Decimal(self.n_orders)

@dataclass
class _Slice:
    """One order: the budget it uses, and what was booked from it."""
    order: NadoOrder
    budget: Decimal
    base: Decimal = Decimal(0)
    quote: Decimal = Decimal(0)
    fee: Decimal = Decimal(0)


class TWAPExecutor(Executor):
    def __init__(
        self,
        config: TWAPExecutorConfig,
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
            keep_position=True,
            executor_id=executor_id,
        )
        self.config = config
        self.n_orders = config.n_orders
        self.start_ts = 0.0
        self.current_index = -1
        self.current_order: Optional[NadoOrder] = None   # the last slice sent
        self._open: List[_Slice] = []                    # sent, not settled yet
        # The parent, in coins or in USD, and how much of it was sent or forfeited.
        self._total = (config.total_amount_base if config.total_amount_base is not None
                       else config.total_amount_quote)
        self._used = Decimal(0)
        self.failure = ""        # why a placement ended the TWAP early
        self.unread = Decimal(0)  # budget of orders whose outcome can never be read
        self.orders_placed = 0
        self._finish_since = 0.0
        self.filled_base = Decimal(0)
        self.filled_quote = Decimal(0)
        self.lost_slices = 0
        self.p0: Optional[Decimal] = None
        self.last_mid: Optional[Decimal] = None

    @property
    def is_maker(self) -> bool:
        return self.config.mode.upper() == "MAKER"

    @property
    def average_executed_price(self) -> Optional[Decimal]:
        return (self.filled_quote / self.filled_base) if self.filled_base > 0 else None

    def _due_index(self, now: float) -> int:
        elapsed = now - self.start_ts
        return min(self.n_orders - 1, int(elapsed // self.config.order_interval))

    # -- slice execution --------------------------------------------------
    def _slice_price(self, mid: Decimal) -> Decimal:
        # Rest INSIDE the book: buy below mid, sell above it (offset in bps),
        # re-anchored to the live mid each slice so the ladder follows price.
        offset = _dec(self.config.maker_offset_bp or 0) / Decimal(10000)
        if not self.is_maker or offset <= 0:
            return mid
        return mid * (1 - offset if self.config.side is TradeType.BUY else 1 + offset)

    def _size_slice(self, index: int, px: Decimal) -> tuple[Decimal, Decimal, bool]:
        """(coins, budget they use, whether that is the rest of the parent)."""
        unit = px if self.config.total_amount_base is None else Decimal(1)
        lot = self.adapter.lot_size(self.trading_pair)
        floor = self.adapter.min_notional(self.trading_pair) * MIN_SLICE_MARGIN

        def coins(budget: Decimal) -> Decimal:
            base = max(Decimal(0), budget) / unit
            return (base / lot).to_integral_value(rounding=ROUND_FLOOR) * lot if lot > 0 else base

        last = index >= self.n_orders - 1
        want = self._total * (index + 1) / self.n_orders - self._used
        rest = self._total - self._used - want
        if not last and coins(rest) * px < floor:
            want, last = want + rest, True               # too small to go on its own
        base = coins(want)
        if not last and base * px < floor:
            return Decimal(0), Decimal(0), False
        return base, base * unit, last

    async def _place_slice(self, index: int, mid: Decimal) -> None:
        px = self._slice_price(mid)
        base, budget, last = self._size_slice(index, px)
        before = self.current_index
        # On the books before it is sent: a send that is cut short may have landed,
        # and must not be repeated.
        self.current_index = self.n_orders - 1 if last else index
        if base <= 0:
            return
        self._used += budget
        sent = False
        try:
            order = await self._guard(
                lambda: self.adapter.place_order(
                    self.trading_pair, self.config.side,
                    OrderType.LIMIT_MAKER if self.is_maker else OrderType.MARKET,
                    base, px if self.is_maker else None, self.config.leverage,
                    self.config.reduce_only,
                ),
                label="twap_maker" if self.is_maker else "twap_taker",
            )
            sent = True
            self.orders_placed += 1
        except AdapterThrottled:
            sent = True                                  # known: it did not go out
            self._used -= budget
            self.current_index = before
            raise
        except ExecutorFailed as exc:
            sent = not isinstance(exc.__cause__, AdapterOutcomeUnknown)
            self.failure = str(exc)
            raise
        finally:
            self.unread += Decimal(0) if sent else budget
        piece = _Slice(order, budget)
        self.current_order = order
        self._open.append(piece)
        self._ingest(piece, order)
        if self.is_terminated:
            # Stopped while the order was on the wire: that stop did not see it.
            await self.on_stop(self.close_type or CloseType.EARLY_STOP)

    def _ingest(self, piece: _Slice, order: NadoOrder) -> None:
        # BUG-TWAP-2 / TWAP-3 fix: exact delta ingestion with real fee delta.
        piece.order = order
        if self.current_order is not None and self.current_order.id == order.id:
            self.current_order = order
        if order.state.is_terminal and piece in self._open:
            self._open.remove(piece)
        delta_base = order.filled_base - piece.base
        if delta_base <= 0:
            return
        delta_quote = order.filled_quote - piece.quote
        delta_fee = order.fee_quote - piece.fee
        self._record_fill(
            Fill(order.id, self.trading_pair, self.config.side, delta_base,
                 delta_quote / delta_base, delta_fee, time.time()),
            order,
        )
        piece.base, piece.quote, piece.fee = order.filled_base, order.filled_quote, order.fee_quote
        self.filled_base += delta_base
        self.filled_quote += delta_quote
        if self.config.total_amount_base is None and piece.quote > piece.budget:
            # It cost more than it was sized for: the later slices get less.
            self._used += piece.quote - piece.budget
            piece.budget = piece.quote

    @property
    def open_orders(self) -> List[NadoOrder]:
        """Orders that may still rest, or whose fills are not known in full."""
        return [piece.order for piece in self._open]

    async def _settle(self) -> bool:
        """Read the unsettled slices, a few per call. True when none is left."""
        for piece in list(self._open)[:POLLS_PER_TICK]:
            oid = piece.order.id
            try:
                order = await self._guard(
                    lambda: self.adapter.order_status(oid), label="twap_status", fatal=False)
            except (ExecutorFailed, AdapterError) as exc:
                logger.warning("twap %s: slice %s not readable now: %s", self.id, oid, exc)
            else:
                self._ingest(piece, order)
            if piece in self._open:                      # the others get their turn
                self._open.remove(piece)
                self._open.append(piece)
        return not self._open

    async def _clear(self) -> bool:
        """Take what still rests off the book. True once every slice is settled."""
        for piece in list(self._open):
            if piece.order.order_type is OrderType.MARKET:
                continue                                 # it never rests
            oid = piece.order.id
            try:
                await self._guard(
                    lambda: self.adapter.cancel_order(oid), label="twap_cancel", fatal=False)
            except (ExecutorFailed, AdapterError) as exc:
                logger.warning(
                    "twap %s: slice cancel failed for %s — order may still be resting: %s",
                    self.id, oid, exc,
                )
        return await self._settle()

    # -- lifecycle --------------------------------------------------------
    async def on_create(self) -> None:
        self._activate()
        self.start_ts = time.time()
        mid = await self._read_mid()
        if mid is not None:                              # else on_tick places it
            await self._place_slice(0, mid)

    async def _read_mid(self) -> Optional[Decimal]:
        try:
            mid = await self._guard(
                lambda: self.adapter.mid_price(self.trading_pair), label="twap_mid", fatal=False)
        except (ExecutorFailed, AdapterError) as exc:
            logger.warning("twap %s: %s; no slice is placed this tick", self.id, exc)
            return None
        self.p0 = self.p0 or mid
        self.last_mid = mid
        return mid

    async def on_tick(self) -> None:
        if self.is_terminated:
            return
        await self._settle()
        mid = await self._read_mid()
        now = time.time()
        due = self._due_index(now)
        while mid is not None and self.current_index < due and not self.is_terminated:
            if self.is_maker and not await self._roll(due):
                break                                    # tried again next tick
            await self._place_slice(self.current_index + 1, mid)
        if self.is_terminated or self.current_index < self.n_orders - 1:
            return
        if self._last_slice_resolved(now):
            await self._finish(now)

    def _count_lost(self) -> None:
        if self.is_maker and self.current_order is not None:
            if self.current_order.state is not OrderState.FILLED:
                self.lost_slices += 1
            self.current_order = None

    async def _roll(self, due: int) -> bool:
        """Clear the book for the maker slice that is due now. False while the one
        before it may still rest: two would be out at once. Slots that passed in
        the meantime are lost like any slice whose time is over."""
        if not await self._clear():
            return False
        self._count_lost()
        missed = due - self.current_index - 1
        if missed > 0:
            self.lost_slices += missed
            self._used += self._total * missed / self.n_orders
            self.current_index += missed
        return True

    def _last_slice_resolved(self, now: float) -> bool:
        if not self.is_maker or self.current_order is None:
            return True
        if self.current_order.state is OrderState.FILLED:
            return True
        return (now - self.start_ts) >= self.config.total_duration

    async def _finish(self, now: float) -> None:
        self._finish_since = self._finish_since or now
        if self._open and not await self._clear() and now - self._finish_since < SETTLE_WAIT_S:
            return
        self._count_lost()
        p0 = self.p0 or Decimal(0)
        mark = self.last_mid or p0
        if self.config.side is TradeType.BUY:
            trade_pnl = (mark - p0) * self.filled_base
        else:
            trade_pnl = (p0 - mark) * self.filled_base
        self._net_pnl_quote = trade_pnl - self._fees_paid_quote
        self._terminate(CloseType.COMPLETED)

    def metrics(self) -> Dict[str, object]:
        base = super().metrics()
        base.update(
            {
                "average_executed_price": self.average_executed_price,
                "filled_amount_base": self.filled_base,
                "cumulative_fees": self._fees_paid_quote,
                "lost_slices": self.lost_slices,
                "n_orders": self.n_orders,
            }
        )
        return base

    async def on_stop(self, close_type: CloseType = CloseType.EARLY_STOP) -> None:
        """Also called again on an ended executor that has ``open_orders`` left:
        a cancel, or the read of the fills, may not have been confirmed."""
        await self._clear()
        self._terminate(close_type)
