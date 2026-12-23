"""Engine adapter base — the venue-agnostic Adapter interface (ABC) plus the
value objects exchanged with executors.

Both the live ``NadoAdapter`` (``engine/adapter/nado.py``) and the test
``MockNadoAdapter`` implement :class:`NadoAdapterBase`. This module imports
NOTHING from ``connectors/`` or ``services/nado_client`` so test doubles can
depend on it without touching the venue or the 1CT signer.

Implemented in Phase 1.
"""
from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, AsyncIterator, Awaitable, Callable, Coroutine, List, Optional

from src.nadobro.engine.types import OrderType, TradeType
from src.nadobro.utils.env import env_int

# Per-cycle placement cap (all strategies). Bounds how many EXPOSURE-GROWING or
# requoting venue writes one engine cycle may issue on a single strategy session,
# so a deep-ladder re-quote burst can't flood the rate-limited venue and starve
# the (shared, single-GIL) event loop — the failure that hung the whole bot when
# a 15-level Mid book churned hundreds of orders in one 180s cycle. It counts and
# gates ONLY openings/requotes (place_order with reduce_only/never_grow False,
# cancel_and_place, place_trigger_order); it NEVER counts or gates a risk-reducing
# write (a reduce-only close/flatten, or the inherently-reduce-only protective
# stop), so the book can always trim or exit even when the opening budget is spent.
# It NEVER changes per-order size — it only withholds whole placements, which the
# reconcile-style controllers re-issue on the next cycle (the #268 lesson: a cap
# must not resize orders as a side effect). <=0 disables it. Read at call time so
# a redeploy — or a test monkeypatch — picks up the new value.
_OPENING_CAP_PER_CYCLE = env_int("NADO_MAX_OPENINGS_PER_CYCLE", 20)


# Placements still being sent or tracked, for every adapter in the process. Each is
# its own task, so cancelling the caller (SIGTERM, a cycle timeout) cannot stop an
# order that is already on its way from being tracked and linked to its run.
inflight_placements: set["asyncio.Task[Any]"] = set()


def track_inflight(step: Coroutine[Any, Any, Any]) -> "asyncio.Task[Any]":
    task = asyncio.ensure_future(step)
    inflight_placements.add(task)
    task.add_done_callback(inflight_placements.discard)
    return task


class OrderState(Enum):
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"

    @property
    def is_terminal(self) -> bool:
        return self in (OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED)


class AdapterError(Exception):
    """Venue error raised by an adapter. Executors retry on these per the
    executor retry policy (3 attempts, exponential backoff)."""


class AdapterThrottled(AdapterError):
    """A CLIENT-SIDE budget throttle: the per-wallet EXECUTE bucket is drained, so
    the placement was NOT sent to the venue (no round trip). Distinct from a venue
    rejection because (a) retrying immediately is pointless — the bucket refills over
    seconds, not milliseconds — and (b) it must NOT fail the executor: the placement
    is simply DEFERRED to a later cycle. The executor retry policy skips its 3-attempt
    loop for this, and controllers back off the rest of the cycle via
    ``execute_budget_exhausted()`` instead of spamming ~40 doomed placements that drain
    the budget until reads also 429 and the gateway circuit opens (prod 2026-09-04)."""


class AdapterClosed(AdapterThrottled):
    """The strategy is stopping, so the entry was NOT sent. A throttle subclass on
    purpose: every caller already treats that as "not placed, not a failure"."""


@dataclass
class NadoOrder:
    id: str
    trading_pair: str
    side: TradeType
    order_type: OrderType
    amount_base: Decimal
    price: Optional[Decimal] = None
    state: OrderState = OrderState.OPEN
    filled_base: Decimal = Decimal(0)
    filled_quote: Decimal = Decimal(0)
    fee_quote: Decimal = Decimal(0)

    @property
    def avg_fill_price(self) -> Optional[Decimal]:
        if self.filled_base <= 0:
            return None
        return self.filled_quote / self.filled_base


class AdapterOutcomeUnknown(AdapterError):
    """A placement was SENT but the venue's reply was lost: the order may be live.

    Never retry it — a re-send is a second order. ``order`` is the order as the
    adapter now tracks it (its id is ``digest``, computed before sending):
    adopt it and poll ``order_status`` like any placed order; the adapter reports
    it gone only once the venue can no longer accept it. ``order`` is ``None``
    only when the digest could not be computed, and then nothing can be tracked."""

    def __init__(self, message: str, *, digest: Optional[str] = None,
                 order: Optional[NadoOrder] = None) -> None:
        super().__init__(message)
        self.digest = digest
        self.order = order


@dataclass
class Fill:
    order_id: str
    trading_pair: str
    side: TradeType
    amount_base: Decimal
    price: Decimal
    fee_quote: Decimal
    timestamp: float

    @property
    def amount_quote(self) -> Decimal:
        return self.amount_base * self.price


@dataclass
class OrderBookLevel:
    price: Decimal
    amount: Decimal


@dataclass
class OrderBookSnapshot:
    trading_pair: str
    bids: List[OrderBookLevel] = field(default_factory=list)
    asks: List[OrderBookLevel] = field(default_factory=list)
    timestamp: float = 0.0

    @property
    def best_bid(self) -> Optional[Decimal]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[Decimal]:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Optional[Decimal]:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return (bid + ask) / Decimal(2)


class NadoAdapterBase(abc.ABC):
    """Contract that every Nado adapter (live or simulated) must satisfy.

    All ``async`` methods may raise :class:`AdapterError` on transient venue
    failures; executors apply the retry policy around them.
    """

    connector_name: str = "nado"

    # False = an opening order that the venue finds too small is refused, not grown
    # to the venue minimum. The Desk sets it: its user confirmed an exact size.
    grow_openings: bool = True

    # -- per-cycle placement budget (see _OPENING_CAP_PER_CYCLE) --------------
    # State is lazy (getattr-defaulted) so every concrete adapter — live,
    # simulated, or a test double — inherits the budget without changing its
    # __init__. The live adapter increments the counter on each successful
    # opening/requote via _note_opening_placement(); the simulator never
    # increments, so the cap is inert in backtests (as intended).
    def begin_cycle(self) -> None:
        """Reset this session's per-cycle counters. Called once per engine cycle
        (the tick path) before the controller places anything.

        Also advances the STATUS EPOCH: within one cycle every per-level
        order_status poll shares a single open-orders read (and a single
        budget-denied result), so a 40-quote ladder costs one gateway read per
        tick instead of forty — and a denial costs one bucket wait, not forty."""
        self._cycle_openings = 0
        # EXECUTE-BUDGET-BACKOFF (prod 2026-09-04): a placement throttled by the
        # per-wallet execute bucket this cycle. Once one is throttled the bucket is
        # drained and every further placement this cycle would throttle too, so
        # controllers DEFER further openings (see execute_budget_exhausted). Carry the
        # previous cycle's count (like reads) so a recenter — which runs BEFORE any
        # placement sets this cycle's flag — can defer on last cycle's throttle
        # (execute_budget_contended) instead of escaping uncaught.
        self._executes_throttled_last_cycle = int(getattr(self, "_cycle_executes_throttled", 0))
        self._cycle_executes_throttled = 0
        # AUDIT-DENY-2026-09-02-F3 (grid + dgrid audits): a ladder recenter is
        # decided BEFORE the cycle's status polls run, so "this cycle" always
        # reads 0 there. Keep the previous cycle's count as the signal such
        # early decisions use (venue_reads_contended()).
        self._reads_throttled_last_cycle = int(getattr(self, "_cycle_reads_throttled", 0))
        self._cycle_reads_throttled = 0
        self._status_epoch = int(getattr(self, "_status_epoch", 0)) + 1

    # -- stopping (lifecycle-tick-places-after-stop) --------------------------
    # Stop runs beside the tick that is placing the ladder. Once closed, an entry
    # is refused wherever it comes from (a new executor, a grid rung, a trigger);
    # exits and protective stops still pass, so a position can always be closed.
    def close_openings(self) -> None:
        """Refuse every exposure-growing placement until :meth:`open_openings`."""
        self._openings_closed = True

    def open_openings(self) -> None:
        self._openings_closed = False
        self._late_openings_disowned = False

    def disown_late_openings(self) -> None:
        """Stop has finished: an entry whose reply arrives from now on has no owner,
        so the adapter cancels it itself."""
        self._late_openings_disowned = True

    def openings_closed(self) -> bool:
        return bool(getattr(self, "_openings_closed", False))

    def _refuse_if_closed(self, op: str) -> None:
        if self.openings_closed():
            raise AdapterClosed(f"{op} not sent: the strategy is stopping")

    def _note_read_throttled(self) -> None:
        """Record one open-orders read this cycle that the venue budget denied
        (or the venue failed). The affected quotes are HELD, never marked gone."""
        self._cycle_reads_throttled = getattr(self, "_cycle_reads_throttled", 0) + 1

    def reads_throttled_this_cycle(self) -> int:
        return int(getattr(self, "_cycle_reads_throttled", 0))

    def reads_throttled_last_cycle(self) -> int:
        return int(getattr(self, "_reads_throttled_last_cycle", 0))

    def venue_reads_contended(self) -> bool:
        """A status read was budget-denied this cycle OR the previous one.

        The signal for decisions taken BEFORE this cycle's polls — the grid and
        dgrid recenters run ahead of the executor ticks, so the previous
        cycle's denials are the freshest evidence they can have. Decisions
        taken AFTER the polls (Mid requotes in ``_reconcile``) use
        ``reads_throttled_this_cycle`` directly.
        """
        return self.reads_throttled_this_cycle() > 0 or self.reads_throttled_last_cycle() > 0

    def _note_opening_placement(self) -> None:
        """Record one successful exposure-growing / requoting placement."""
        self._cycle_openings = getattr(self, "_cycle_openings", 0) + 1

    def opening_placements_this_cycle(self) -> int:
        return int(getattr(self, "_cycle_openings", 0))

    def opening_budget_exhausted(self) -> bool:
        """True once this cycle has issued the configured number of opening/
        requote placements. Controllers consult this to DEFER further OPENING
        quotes (never a reducing/exit quote) to the next cycle. Cap <=0 disables
        the bound entirely."""
        if self.openings_closed():
            return True
        cap = _OPENING_CAP_PER_CYCLE
        if cap <= 0:
            return False
        return int(getattr(self, "_cycle_openings", 0)) >= cap

    def _note_execute_throttled(self) -> None:
        """Record one placement this cycle that the per-wallet EXECUTE budget denied
        (the client-side bucket was drained; the order never reached the venue)."""
        self._cycle_executes_throttled = getattr(self, "_cycle_executes_throttled", 0) + 1

    def executes_throttled_this_cycle(self) -> int:
        return int(getattr(self, "_cycle_executes_throttled", 0))

    def executes_throttled_last_cycle(self) -> int:
        return int(getattr(self, "_executes_throttled_last_cycle", 0))

    def execute_budget_contended(self) -> bool:
        """A placement was throttled by the execute budget THIS cycle OR the previous
        one — the signal for a decision taken BEFORE this cycle's own placements run
        (the grid / dgrid RECENTER, which places directly ahead of the executor tick
        loop). Because the recenter is the first placement, ``execute_budget_exhausted``
        (this-cycle only) still reads 0 there; using last cycle's throttle instead lets
        a sustained storm defer the recenter from its second cycle on, so it cannot keep
        escaping ``on_tick`` and skipping the SL/TP tick. Mirrors ``venue_reads_contended``."""
        return self.executes_throttled_this_cycle() > 0 or self.executes_throttled_last_cycle() > 0

    def execute_budget_exhausted(self) -> bool:
        """True once a placement this cycle was throttled by the per-wallet EXECUTE
        budget. The bucket refills over seconds, so once drained EVERY further
        placement this cycle would throttle too — controllers DEFER further OPENING
        placements to the next cycle instead of spamming ~40 doomed placements.
        Deferral is safe: an empty slot is re-spawned next cycle and a resting quote is
        left in place; no order is resized. (prod 2026-09-04: the un-capped requote burst
        drained the budget until reads also 429'd and the gateway circuit opened, which
        then broke Stop/close.)

        Scope note: this GATE never defers a reducing/exit placement (controllers gate
        only ``is_opening``). It is not a venue guarantee, though — a genuinely drained
        bucket cannot place ANYTHING, close included, so a maker close / stop-out flatten
        under a throttle storm is ATTEMPTED, throttles, and is retried next cycle (the
        executor stays ACTIVE, never FAILED). The HARD rails are unaffected: cancel_order
        and place_stop_order never raise AdapterThrottled, and the session SL/TP rail runs
        outside the engine on_tick path."""
        return self.openings_closed() or int(getattr(self, "_cycle_executes_throttled", 0)) > 0

    @abc.abstractmethod
    async def place_order(
        self,
        trading_pair: str,
        side: TradeType,
        order_type: OrderType,
        amount_base: Decimal,
        price: Optional[Decimal] = None,
        leverage: int = 1,
        reduce_only: bool = False,
    ) -> NadoOrder:
        ...

    @abc.abstractmethod
    async def cancel_order(self, order_id: str) -> bool:
        """Cancel an order. Idempotent: cancelling an unknown/terminal order
        returns ``False`` rather than raising."""
        ...

    @abc.abstractmethod
    async def order_status(self, order_id: str) -> NadoOrder:
        ...

    @abc.abstractmethod
    def fill_stream(self, trading_pair: str) -> AsyncIterator[Fill]:
        """Async generator yielding fills for ``trading_pair`` in order."""
        ...

    @abc.abstractmethod
    async def order_book(self, trading_pair: str) -> OrderBookSnapshot:
        ...

    @abc.abstractmethod
    async def mid_price(self, trading_pair: str) -> Decimal:
        ...

    @abc.abstractmethod
    def tick_size(self, trading_pair: str) -> Decimal:
        ...

    @abc.abstractmethod
    def lot_size(self, trading_pair: str) -> Decimal:
        ...

    @abc.abstractmethod
    def min_notional(self, trading_pair: str) -> Decimal:
        ...

    # Market-data reads (concrete defaults so test doubles need not implement
    # them; the live adapter overrides). Consumed via the MarketData service.
    async def candles(
        self, trading_pair: str, timeframe: str = "1h", limit: int = 200
    ) -> List[dict]:
        raise NotImplementedError

    async def funding_rate(self, trading_pair: str) -> Optional[Decimal]:
        raise NotImplementedError

    async def depth_book(
        self, trading_pair: str, depth: int = 10
    ) -> OrderBookSnapshot:
        """Sized order book — levels carry real ``amount``, unlike ``order_book``.

        ``order_book`` is the top-of-book hot path behind every ``mid_price``
        call and returns levels with zero size; loading it with the full ladder
        would put a heavier query on the most-called method in the engine. This
        is the separate, lower-cadence read for structure and microstructure
        work (imbalance, liquidity-at-price, adverse-selection defense).

        Implementations must degrade to an empty snapshot rather than raise:
        depth is an enrichment and no consumer may hard-depend on it.
        """
        raise NotImplementedError

    async def cancel_and_place(
        self,
        cancel_order_id: str,
        trading_pair: str,
        side: TradeType,
        order_type: OrderType,
        amount_base: Decimal,
        price: Decimal,
        leverage: int = 1,
        reduce_only: bool = False,
    ) -> NadoOrder:
        """Atomically cancel a resting order and place a new one; return the NEW
        order. Replaces a resting quote with NO gap between the cancel and the
        re-place, and for ONE execute round trip instead of two.

        A REJECTION is atomic and TOTAL: this raises :class:`AdapterError`, the
        OLD order is still resting and nothing new was placed, so a caller may
        fall back to the classic cancel-then-place. A LOST REPLY is not a
        rejection: it raises :class:`AdapterOutcomeUnknown`, the old order may be
        gone and the new one (``exc.order``) may be live. Adopt that order; never
        fall back, a second placement could be a second quote.

        Concrete default raises ``NotImplementedError``: only the live adapter
        (and the test doubles that exercise replace) implement it, and no
        controller may hard-depend on it — it is gated and always has a
        cancel-then-place fallback.
        """
        raise NotImplementedError

    def forget_cancelled(self, order_id: str) -> None:
        """Drop local bookkeeping for an order the VENUE already cancelled as
        part of an atomic :meth:`cancel_and_place` (so NO cancel is issued for
        it). Best-effort no-op by default."""
        return None

    # -- price-trigger orders (Reverse Grid rungs) ------------------------
    # A price trigger is a DIFFERENT venue primitive from a resting order: the
    # venue watches the mid and fires the order when it crosses a level, so a
    # trigger can sit on the crossing side of the mid (a BUY ABOVE / a SELL
    # BELOW) — which a post-only maker LIMIT cannot. Placement and cancellation
    # therefore route through their OWN methods and their OWN registry, never the
    # resting-order path (``place_order`` / ``cancel_order`` hit the wrong venue
    # service for a trigger and would leak it).
    async def place_trigger_order(
        self,
        trading_pair: str,
        side: TradeType,
        amount_base: Decimal,
        trigger_price: Decimal,
        *,
        slippage_pct: float = 0.5,
        dependency: Optional[str] = None,
        order_type: str = "ioc",
    ) -> NadoOrder:
        """Place a venue PRICE-TRIGGER **entry** order — the Reverse Grid rung
        primitive. The venue fires it when the mid crosses ``trigger_price``: a
        BUY rung fires on a RISE, a SELL rung on a FALL (momentum). It is NOT
        reduce-only — it OPENS/GROWS a position — and it is priced ``slippage_pct``
        THROUGH the level so it crosses and fills on trigger.

        ``order_type`` is the execution type of the order the venue submits WHEN
        the trigger fires. The default ``"ioc"`` (immediate-or-cancel) is
        deliberate: a fired momentum entry must fill NOW or not at all. With a
        plain ``"default"`` (GTC) order, a rung whose fire lagged a fast move by
        more than its slippage bound RESTS on the book as an untracked maker limit
        below/above the market — the controller can neither see it nor cancel it
        (it addresses triggers through the trigger service), and it fills later on
        a pullback as a phantom entry. IOC never rests; an unfilled rung is simply
        gone and :meth:`list_trigger_orders` lets the controller notice and re-arm.

        ``dependency`` (a prior rung's digest) chains this rung to fire only after
        that one fills, which builds a pyramid. The returned :class:`NadoOrder`
        carries the trigger digest as its ``id`` for a later
        :meth:`cancel_trigger_order`.

        Concrete default raises ``NotImplementedError``: only the live adapter and
        the trigger-aware test doubles implement it; no controller may hard-depend
        on it without a capability check.
        """
        raise NotImplementedError

    async def list_trigger_orders(self, trading_pair: str) -> Optional[List[str]]:
        """Digests of the account's trigger orders STILL PENDING (waiting for
        their price / dependency) on ``trading_pair``, per the venue's trigger
        service. ``None`` when the venue could not be read — callers must treat
        that as UNKNOWN (hold), never as "nothing pending".

        The Reverse Grid reconciles its ladder against this: a rung it believes is
        armed but the venue no longer holds (fired-but-unfilled IOC, rejected at
        the venue's 25-pending-triggers-per-product cap, expired, or cancelled by
        the venue on a linked-signer / health event) is re-armed instead of being
        trusted forever. Concrete default ``None`` (unsupported == unreadable)."""
        return None

    async def cancel_trigger_order(self, order_id: str) -> bool:
        """Cancel a resting price-trigger order via the venue's TRIGGER service.
        Idempotent: an unknown / already-fired / already-cancelled trigger returns
        ``False`` rather than raising.

        This is a DIFFERENT venue endpoint from :meth:`cancel_order` — a trigger
        digest cancelled through the regular order path is a no-op that LEAKS the
        trigger (it keeps watching the mid and can fire an unwanted entry). Only
        the live adapter and trigger-aware doubles implement it."""
        raise NotImplementedError

    async def place_stop_order(
        self,
        trading_pair: str,
        close_size: Decimal,
        stop_price: Decimal,
        position_is_long: bool,
        *,
        slippage_pct: float = 0.5,
    ) -> NadoOrder:
        """Place a venue REDUCE-ONLY protective / trailing stop that flattens (part
        of) an open position when the mid crosses ``stop_price`` AGAINST it: a
        long's stop fires on a FALL (``mid_price_below``, a SELL close), a short's
        on a RISE (``mid_price_above``, a BUY close). ``reduce_only`` means the
        venue guarantees it can only SHRINK the position — never grow or flip it —
        so even a wrong price/side is bounded.

        The Reverse Grid re-places this at a trailing level as the position's
        favourable extreme advances, which locks profit while letting the winner
        run; a fresh position arms it at the protective ``avg_entry`` distance. It
        is a venue trigger, so it is cancelled via :meth:`cancel_trigger_order`
        (the trigger service), and the returned :class:`NadoOrder` carries the stop
        digest as its ``id``. Concrete default raises ``NotImplementedError``."""
        raise NotImplementedError

    #: Set by the engine for a strategy run. Awaited with a reader of the account's signed
    #: size: ``own_share``'s answer.
    own_part: Optional[Callable[
        [Callable[[], Awaitable[Optional[Decimal]]]], Awaitable[Optional[tuple[Decimal, Decimal]]]]] = None

    async def own_share(self, trading_pair: str) -> Optional[tuple[Decimal, Decimal]]:
        """``(the run's signed part, the account's signed size)`` on ``trading_pair``, while
        somebody else's position (the user's, a copy's, the Desk's) is netted into the same
        number. None = no such position is known, so ``held_base`` is the run's. RAISES when
        unreadable."""
        if self.own_part is None:
            return None
        return await self.own_part(lambda: self.held_base(trading_pair))

    async def held_base(self, trading_pair: str) -> Optional[Decimal]:
        """Base units of ``trading_pair`` the account ACTUALLY holds, per the
        VENUE — the spot balance for a spot product, the signed position size for
        a perp. ``None`` means the venue could not be read.

        This exists because SPOT IS A BALANCE, NOT A POSITION. Every safety net
        built on ``get_all_positions()`` is structurally blind to a spot leg: on
        2026-07-28 a Delta Neutral run left ~$99 of kBTC unhedged and
        ``get_all_positions()`` returned an empty list while it sat there. Engine
        inventory is no substitute — it is per-controller bookkeeping and it
        disagreed with the venue in that very incident (0.00155 recorded against
        0.0031 filled).

        ``None`` (not 0) on failure is deliberate: callers must fail SAFE rather
        than conclude "flat" from a failed read.
        """
        return None

    def balance_not_listed(self, trading_pair: str) -> bool:
        """True when the last ``held_base`` returned ``None`` because the venue
        ANSWERED and simply does not list the coin (an account that never held it),
        rather than because the read failed. Only for "may I open?"."""
        return False

    def fill_is_final(self, order_id: str) -> bool:
        """Is the CANCELLED that ``order_status`` last returned for this order the
        last word on its size? False while the fills archive may still list a fill
        that beat the cancel: asking again can then show more filled."""
        return True

    async def funding_since(self, trading_pair: str, since_ts: float) -> Decimal:
        """Net funding the user has *received* on ``trading_pair`` since
        ``since_ts`` (epoch seconds), as a signed quote amount: positive = the
        user earned funding (the Delta Neutral short collecting it), negative =
        the user paid funding. Default 0 so test doubles need not implement it;
        the live adapter overrides via the indexer funding endpoint."""
        return Decimal(0)
