"""Patched: engine/adapter/nado.py

Fixes applied (search for AUDIT-FIX in this file):
  AUDIT-FIX-1: cancel_order() now inspects the dict returned by
               NadoClient.cancel_orders. The client swallows internal errors
               and returns {"success": False, ...} instead of raising, so the
               original code treated silent failures as successful cancels —
               which could LEAK OPEN ORDERS on the venue (fund-safety risk).
  AUDIT-FIX-2: order_status() now uses the real fills aggregate
               (filled_quote from _fills_for) for partially-filled resting
               orders. The original code did `filled_base * ref.price` which
               is wrong when fills happen at a different price than the
               original limit (e.g. better fills for makers, or fills across
               multiple price ticks).
  AUDIT-FIX-3: place_order() no longer silently ignores the `leverage`
               parameter. Nado sets leverage at account level, so a per-order
               leverage hint cannot actually change leverage on this venue.
               To avoid misleading callers, we now log a one-time warning if
               a caller passes leverage != 1 without configuring it through
               the proper account/isolated-margin path.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, AsyncIterator, Awaitable, Callable, Coroutine, Dict, Iterable, List, Optional, Sequence

from src.nadobro.utils.env import env_float
from src.nadobro.engine.adapter.base import (
    AdapterError,
    AdapterOutcomeUnknown,
    AdapterThrottled,
    Fill,
    NadoAdapterBase,
    NadoOrder,
    OrderBookLevel,
    OrderBookSnapshot,
    OrderState,
)
from src.nadobro.engine import order_lifecycle, order_tags
from src.nadobro.engine.types import OrderType, TradeType, _dec
from src.nadobro.utils.x18 import from_x18

# The sole permitted venue import inside the engine.
from src.nadobro.venue.nado_client import NadoClient
# Pure-math isolated-margin sizing shared with the manual trade path so both
# size an isolated-only leg identically.
from src.nadobro.quant.margin import compute_isolated_margin

logger = logging.getLogger(__name__)


# --- thread-pool routing ----------------------------------------------------
# Every blocking call below used to go through ``asyncio.to_thread``, i.e. the
# event loop's IMPLICIT default executor — ``min(32, cpu_count + 4)`` workers,
# which is FIVE on the production 1-CPU Fly VM. The engine is the heaviest
# blocking-IO consumer in the process (a grid tick issues open-orders, positions,
# balance, candles, depth and N placements, each a gateway call with a ~12s read
# timeout), and it shared those five threads with venue/nado_sync's per-user
# snapshot writes and market_data's snapshot gather. Saturation showed up in
# production as 45s strategy cycles, APScheduler "maximum number of running
# instances reached", and an 84s p-max on Telegram taps.
#
# Route the work to the purpose-built pools instead (see core/async_utils):
# ``_exec`` for placements/cancels, ``_sdk`` for gateway READS, ``_db`` for
# psycopg2. Execution keeps its own pool so a portfolio-poll storm can never
# queue in front of an order or a cancel — that isolation previously came from
# execution sitting on the default executor while polling used the SDK pool,
# which quietly stopped working when the VM went to 1 CPU. Imports are
# function-local on purpose: engine/ has no module-level edge to core/
# (tests/lint/test_architecture_layers.py) and lazy imports are exempt there.
def _exec(func, *args, **kwargs):
    """Await an order placement / cancel on the dedicated execution pool."""
    from src.nadobro.core.async_utils import run_blocking_exec

    return run_blocking_exec(func, *args, **kwargs)


def _sdk(func, *args, **kwargs):
    """Await a blocking SDK/gateway READ on the dedicated SDK thread pool."""
    from src.nadobro.core.async_utils import run_blocking_sdk

    return run_blocking_sdk(func, *args, **kwargs)


def _db(func, *args, **kwargs):
    """Await a blocking psycopg2 call on the dedicated DB thread pool."""
    from src.nadobro.core.async_utils import run_blocking_db

    return run_blocking_db(func, *args, **kwargs)


# --- venue response field maps (confirm via scripts/capture_nado_shapes.py) --
_DIGEST_KEYS = ("digest", "order_digest", "order_id", "id")
_OPEN_FILLED_KEYS = ("filled", "filled_size", "cum_filled_size", "executed_size", "filled_base")
_PRICE_KEYS = ("price", "limit_price", "fill_price", "exec_price")
_MATCH_AMOUNT_KEYS = ("amount", "size", "base_filled", "filled_size", "filled_base")
_MATCH_FEE_KEYS = ("fee", "fee_quote", "fee_usd", "fee_amount")
_BID_KEYS = ("bid", "best_bid", "bid_price")
_ASK_KEYS = ("ask", "best_ask", "ask_price")
_MID_KEYS = ("mid", "mid_price", "mark", "mark_price", "price")
_OPEN_LIST_KEYS = ("orders", "open_orders", "data", "result")
_REJECTED_STATES = ("rejected", "expired", "failed", "error")
_CANCELLED_STATES = ("cancelled", "canceled", "voided")
_FILLED_STATES = ("filled", "matched", "complete", "completed")

# order_status polls fetch the WHOLE product open-orders list, and a grid ticks
# order_status once PER LEVEL — so an N-level ladder made N identical
# get_open_orders (query_orders) gateway calls every tick, a top cause of the
# venue 429 storms (and worse now that grid/rgrid/dgrid are multi-level). Coalesce
# them: the first status poll for a product fetches the snapshot, the rest of that
# tick's polls reuse it. TTL is far below the strategy tick interval (30-60s) so a
# fill is at most this stale before the next tick's fresh fetch. Poll-only path
# (verify-after-cancel / reconcile stay uncached — they need post-mutation truth).
_OPEN_ORDERS_SNAP_TTL_S = env_float("NADO_OPEN_ORDERS_SNAP_TTL_SECONDS", 2.0)

# Unknown outcomes: how long one placement may spend looking for an order whose
# reply was lost, and how long the venue may still accept it when the client did
# not say (the SDK's nonce window).
_RECONCILE_TIMEOUT_S = 5.0
_DEFAULT_ACCEPT_WINDOW_S = 90.0
# The fills archive trails the matching engine. An order that left the book without
# a (full) fill listed is not CANCELLED until this long has passed; when the WS feed
# reported a fill for it, not until the longer hold has (gridengine-10).
_FILL_INDEX_LAG_S = env_float("NADO_FILL_INDEX_LAG_SECONDS", 15.0)
_WS_FILL_HOLD_S = 600.0
# How long the cancels of ONE cycle may wait, in total, for the fills that beat them.
_LATE_FILL_WAIT_S = 3.0
_late_fill_pause = asyncio.sleep

# Placements still being sent or tracked, for every adapter in the process. Each is
# its own task, so cancelling the caller (SIGTERM, a cycle timeout) cannot stop an
# order that is already on its way from being tracked and linked to its run.
_inflight_placements: set["asyncio.Task[Any]"] = set()


def _track_inflight(step: Coroutine[Any, Any, Any]) -> "asyncio.Task[Any]":
    task = asyncio.ensure_future(step)
    _inflight_placements.add(task)
    task.add_done_callback(_inflight_placements.discard)
    return task


async def drain_placements(timeout: float) -> int:
    """Wait for the placements in flight on this loop. Shutdown must call this after
    cancelling the workers: an order that lands unlinked is one the boot sweep
    leaves armed as "not ours" (bootshutdownwindow-05). Returns how many are left."""
    loop, deadline = asyncio.get_running_loop(), time.monotonic() + timeout
    while True:
        pending = [t for t in list(_inflight_placements) if t.get_loop() is loop and not t.done()]
        left = deadline - time.monotonic()
        if not pending or left <= 0:
            return len(pending)
        await asyncio.wait(pending, timeout=left)


# AUDIT-FIX-3: warn once per process per non-unit leverage so we don't spam logs.
_warned_leverage_set: set[int] = set()


@dataclass
class ProductMeta:
    product_id: int
    tick_size: Decimal
    lot_size: Decimal
    min_notional: Decimal
    # ``is_perp`` / ``isolated_only`` drive margin routing in place_order. Nado
    # RWA perps on testnet are isolated-margin only: an order on such a product
    # MUST carry isolated_only + an isolated_margin amount or the venue rejects
    # it (error_code 2006). Defaults keep every existing 4-arg construction
    # (spot / cross perps) behaving as before.
    is_perp: bool = False
    isolated_only: bool = False


@dataclass
class _OrderRef:
    trading_pair: str
    product_id: int
    side: TradeType
    order_type: OrderType
    amount_base: Decimal
    price: Optional[Decimal]

    def to_record(self) -> Dict[str, Any]:
        return {
            "trading_pair": self.trading_pair,
            "product_id": int(self.product_id),
            "side": self.side.value,
            "order_type": self.order_type.value,
            "amount_base": str(self.amount_base),
            "price": str(self.price) if self.price is not None else None,
        }

    @classmethod
    def from_record(cls, rec: Dict[str, Any]) -> "_OrderRef":
        return cls(
            trading_pair=str(rec["trading_pair"]),
            product_id=int(rec["product_id"]),
            side=TradeType(rec["side"]),
            order_type=OrderType(rec["order_type"]),
            amount_base=_dec(rec["amount_base"]),
            price=_dec(rec["price"]) if rec.get("price") is not None else None,
        )


class OrderRegistry:
    """Persistence hook for the adapter's digest->ref registry."""

    def record(self, order_id: str, ref: _OrderRef) -> None:  # noqa: ARG002
        return None

    def forget(self, order_id: str) -> None:  # noqa: ARG002
        return None

    def lookup(self, order_id: str) -> Optional[_OrderRef]:  # noqa: ARG002
        return None

    def all_ids(self) -> Iterable[str]:
        return ()


def _match_dec(value: object) -> Decimal:
    """Convert an indexer match/fill amount to a HUMAN Decimal.

    The Nado indexer returns fill fields (base_filled / quote_filled / fee /
    priceX18) x18-scaled (value × 1e18). Reading them raw recorded fills 1e18×
    too large — the bug that made the DN short un-placeable (base-matched off an
    x18 fill → astronomical notional) and the long un-closeable (selling 1e18×
    the held size → venue error_code 5000 "Invalid value"). Auto-detect so an
    already-human value is left untouched: a big integer (≥ 1e9, no decimal
    point) is treated as x18; anything else is taken as-is. Mirrors
    portfolio_calculator._decimal_from_possible_x18.
    """
    if value is None:
        return Decimal(0)
    text = str(value)
    if any(c in text for c in ".eE"):
        return _to_dec(value)
    try:
        integer = int(text)
    except (TypeError, ValueError):
        return _to_dec(value)
    if abs(integer) >= 1_000_000_000:
        return from_x18(integer)
    return Decimal(integer)


def _to_dec(value: object, default: Decimal = Decimal(0)) -> Decimal:
    try:
        return _dec(value)
    except Exception:
        return default


def _funding_row_epoch(row: Dict[str, Any]) -> Optional[float]:
    """Best-effort epoch-seconds for a funding payment row (the indexer feed
    keys it ``timestamp``; the synced DB row uses ``paid_at``). Tolerates
    millisecond timestamps."""
    raw = row.get("timestamp")
    if raw is None:
        raw = row.get("paid_at")
    if raw is None:
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v / 1000.0 if v > 1e11 else v


def _first(d: Dict[str, Any], keys: Sequence[str], default: object = None) -> object:
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default


def _as_list(resp: object) -> list:
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for k in _OPEN_LIST_KEYS:
            v = resp.get(k)
            if isinstance(v, list):
                return v
    return []


def _client_call_succeeded(resp: Any) -> tuple[bool, str]:
    """AUDIT-FIX-1 helper.

    NadoClient methods catch internal exceptions and return a dict shaped like
    ``{"success": bool, "error": str, ...}``. Treat ``success != True`` as a
    real failure even though no exception was raised. Returns (ok, error_msg).
    """
    if isinstance(resp, dict):
        # Some upstream calls use the venue's raw response shape (no "success"
        # key). We only flag the call as failed when "success" is explicitly
        # falsy — silence means "treat as OK", which preserves backward
        # compatibility with venue endpoints that don't return a success flag.
        if "success" in resp and not resp.get("success"):
            return False, str(resp.get("error") or "venue returned success=False")
    return True, ""


_PENDING_TRIGGER_STATUSES = frozenset({
    "waiting_price", "waiting_dependency", "triggering", "twap_executing", "pending",
})


def _norm_digest(digest: object) -> str:
    """Canonical digest form for comparisons: lower-case hex with a ``0x`` prefix.
    The placement response and the trigger-service rows are compared by digest;
    a case or prefix difference between the two would make every armed rung look
    "gone" — the same failure as a denied read, so normalise both sides."""
    text = str(digest or "").strip().lower()
    if text and not text.startswith("0x"):
        text = "0x" + text
    return text


def _pending_trigger_digest(row: object) -> Optional[str]:
    """The digest of a ``get_trigger_orders`` row that is still PENDING, else
    ``None``. Rows are the plain-dict form of the trigger service's response
    (``{"order": {"digest": ..., ...}, "status": "waiting_price", ...}``); the
    digest may also sit at the top level in older shapes. A row whose status is
    unknown is treated as pending (conservative: an unknown rung is never
    declared gone)."""
    if not isinstance(row, dict):
        return None
    status = str(row.get("status") or "").strip().lower()
    if status and status not in _PENDING_TRIGGER_STATUSES:
        return None
    inner = row.get("order")
    digest = None
    if isinstance(inner, dict):
        digest = inner.get("digest") or inner.get("order_digest")
        if not digest:
            deeper = inner.get("order")
            if isinstance(deeper, dict):
                digest = deeper.get("digest")
    if not digest:
        digest = row.get("digest") or row.get("order_digest")
    text = str(digest or "").strip()
    return text.lower() if text else None


def _trigger_digest(resp: object) -> str:
    """Pull the trigger order's digest from a ``place_entry_trigger_order`` /
    ``place_reduce_only_stop`` response so a later cancel can target exactly this
    trigger. The trigger-service payload nests the digest under ``response`` (and
    sometimes ``response.data``) rather than at the top level, so probe the same
    shapes ``strategy/venue_stop.py::_extract_digest`` handles. Returns ``''``
    when no digest is present (the caller then fails the placement loudly — a
    trigger we can't address is a trigger we can't cancel)."""
    if not isinstance(resp, dict):
        return ""
    inner = resp.get("response")
    for container in (resp, inner if isinstance(inner, dict) else {}):
        if not isinstance(container, dict):
            continue
        for key in _DIGEST_KEYS:
            v = container.get(key)
            if v:
                return str(v)
        data = container.get("data")
        if isinstance(data, dict):
            for key in _DIGEST_KEYS:
                v = data.get(key)
                if v:
                    return str(v)
    return ""


class NadoAdapter(NadoAdapterBase):
    connector_name = "nado"

    def __init__(
        self,
        client: NadoClient,
        products: Dict[str, ProductMeta],
        registry: Optional[OrderRegistry] = None,
        on_place: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._client = client
        self._products = products
        # Optional placement hook: called with the venue digest right after a
        # successful placement (single choke point for all engine orders). The
        # runtime wires this to link digest→session at placement so fill volume
        # is attributed from the venue sync regardless of executor fill detection.
        self._on_place = on_place
        self._orders: Dict[str, _OrderRef] = {}
        self._registry: OrderRegistry = registry or OrderRegistry()
        # Phase C: last authoritative status snapshot per digest +
        # (lifecycle change-seq seen when it was taken). Lets order_status skip
        # a gateway poll while the WS lifecycle says nothing changed.
        self._status_cache: Dict[str, tuple[NadoOrder, int]] = {}
        # Per-product open-orders snapshot for intra-tick coalescing (see
        # _OPEN_ORDERS_SNAP_TTL_S): product_id -> (monotonic_ts, orders).
        # (monotonic_ts, orders_or_None, status_epoch). ``None`` = the read was
        # DENIED/failed this epoch — shared by every sibling poll so a 40-quote
        # ladder pays one bucket wait, not forty, and NO quote is marked gone.
        self._open_orders_snap: Dict[int, tuple[float, Optional[list], int]] = {}
        # SEPARATE registry for venue PRICE-TRIGGER orders (Reverse Grid rungs).
        # Kept apart from ``_orders`` on purpose: a trigger digest is cancelled
        # through the venue's trigger service (``cancel_trigger_order``), NOT the
        # resting-order path — mixing them would route a trigger cancel to the
        # wrong endpoint and leak the trigger. digest -> _OrderRef.
        self._trigger_orders: Dict[str, _OrderRef] = {}
        # Digests whose cancel the venue ACKED (or that a successful read showed
        # gone). For these, a later budget-DENIED open-orders read must NOT be
        # held as "still resting" — the book state is already known — but fall
        # through to fill resolution, so a fill that raced the cancel is still
        # captured (the old poisoned-[] path recovered it by accident).
        self._cancel_acked: set[str] = set()
        # Pairs the last balance read answered for without listing (balance_not_listed).
        self._balance_not_listed: set[str] = set()
        # Acked cancels whose reply also said how much was unfilled: final at once.
        self._cancel_exact: set[str] = set()
        # digest -> when we first knew the order was off the book, and the largest
        # (base, quote, fee) anything has proven filled. See _order_status_rest.
        self._off_book_since: Dict[str, float] = {}
        self._proven_fills: Dict[str, tuple[Decimal, Decimal, Decimal]] = {}
        # (status epoch, seconds of _LATE_FILL_WAIT_S used in it).
        self._late_wait_used: tuple[int, float] = (-1, 0.0)
        # Per-product matches snapshot for the HELD-quote fill check, keyed by
        # status epoch: one ARCHIVE read serves every held quote on the product
        # this cycle (a denied book read must not fan out into N archive reads).
        # (matches_or_None, epoch); None = the feed was unreadable this epoch.
        self._held_matches_snap: Dict[int, tuple[Optional[list], int]] = {}
        # Placements whose reply was lost (orders AND triggers): digest -> the
        # epoch second after which an order the venue does not show can no longer
        # turn up. Until then "not on the book" is not evidence that it is gone.
        self._unresolved: Dict[str, float] = {}
        # The entry rungs among them (see list_trigger_orders).
        self._unresolved_entries: set[str] = set()
        # Set by _held_status for the duration of one order_status call: a HELD
        # result must never be written into _status_cache (see order_status).
        self._last_status_held: bool = False

    # -- product metadata -------------------------------------------------
    def _meta(self, trading_pair: str) -> ProductMeta:
        meta = self._products.get(trading_pair)
        if meta is None:
            raise AdapterError(f"Unknown trading pair: {trading_pair}")
        return meta

    def tick_size(self, trading_pair: str) -> Decimal:
        return self._meta(trading_pair).tick_size

    def lot_size(self, trading_pair: str) -> Decimal:
        return self._meta(trading_pair).lot_size

    def min_notional(self, trading_pair: str) -> Decimal:
        return self._meta(trading_pair).min_notional

    # -- orders -----------------------------------------------------------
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
        if not reduce_only:
            self._refuse_if_closed("place_order")
        meta = self._meta(trading_pair)
        is_buy = side is TradeType.BUY
        amount = float(amount_base)

        # reduce_only is a PERP concept (shrink an open position). On a SPOT
        # product there is no position to reduce — the venue rejects a
        # reduce-only spot order with error_code 5000 "Invalid value", which is
        # what broke the Delta Neutral spot leg's close/rollback. Strip it for
        # spot; the DN close sells exactly the held base, so it flattens cleanly
        # without the flag.
        # SPOT-CLOSE-BUMP: capture the REDUCING intent before the flag is
        # stripped. The venue's min-notional retry in NadoClient.place_order used
        # to grow ANY rejected order (`max(size, target)`), so a spot close sized
        # to exactly the held base — a $99 leg against KBTC's $100 minimum — was
        # bumped ABOVE the balance and could never fill, stranding the leg naked.
        # ``never_grow`` is the flag that survives the strip; reduce_only cannot,
        # and for spot there is nothing else that says "this is an exit".
        never_grow = bool(reduce_only)
        if reduce_only and not bool(meta.is_perp):
            reduce_only = False

        # SPOT-EXIT-GUARANTEE. A reducing SPOT sell is clamped to the balance the
        # VENUE reports, floored to the lot size, and finished as MARKET when the
        # remainder cannot clear the venue's min notional.
        #
        # Both halves are needed because engine inventory is not venue truth: in
        # the 2026-07-28 DN incident the controller's hold said 0.00155 while the
        # venue had filled 0.0031, so a size taken from inventory can be too HIGH
        # (rejected: insufficient balance) as easily as too low. And KBTC's $100
        # min notional sits ABOVE a $99 leg, so the exit is otherwise unfillable
        # as a resting limit no matter what size we ask for — market orders are
        # not subject to the resting minimum (the DN $98.88 market sell did fill).
        if never_grow and not bool(meta.is_perp) and side is TradeType.SELL:
            # (balance clamp is spot-only: a perp has no balance to clamp, and
            # reduce_only already prevents a perp close from over-closing.)
            held = await self.held_base(trading_pair)
            if held is not None:
                avail = abs(float(held))
                if avail <= 0:
                    raise AdapterError(
                        f"spot close on {trading_pair}: venue balance is 0 — "
                        f"nothing to sell (asked {amount})"
                    )
                if amount > avail:
                    # DECIMAL, not float: float(0.00155) / float(0.00005) is
                    # 30.999999... so int() floored a whole lot away and left
                    # ~$3 of dust stranded on every exit — the very failure this
                    # clamp exists to prevent.
                    _avail_d = abs(_dec(str(held)))
                    _lot_d = _dec(meta.lot_size or 0)
                    if _lot_d > 0:
                        _lots = (_avail_d / _lot_d).to_integral_value(rounding="ROUND_FLOOR")
                        clamped_d = _lots * _lot_d
                    else:
                        clamped_d = _avail_d
                    clamped = float(clamped_d)
                    lot = float(_lot_d)
                    if clamped <= 0:
                        raise AdapterError(
                            f"spot close on {trading_pair}: balance {avail} is "
                            f"below one lot ({lot}) — cannot be sold"
                        )
                    logger.warning(
                        "SPOT-EXIT clamp %s: asked %.10f > venue balance %.10f "
                        "-> selling %.10f (lot %s). Engine inventory disagreed "
                        "with the venue; the clamp keeps the exit fillable.",
                        trading_pair, amount, avail, clamped, lot,
                    )
                    amount = clamped
                    amount_base = clamped_d
        # EXIT-MIN-NOTIONAL ESCAPE — applies to SPOT *and* PERP.
        # A RESTING order below the venue minimum can never fill, and never_grow
        # (correctly) forbids growing a close to reach the floor. Without an escape
        # the exit is simply refused: audit round 4 found the perp path had none,
        # so a sub-minimum reduce-only perp close retried 3x and terminated the
        # executor FAILED with the position still open. Market orders are not
        # subject to the resting minimum, and reduce_only means a market close
        # cannot over-close, so crossing is the safe way out for both.
        if never_grow and order_type is not OrderType.MARKET:
            _min_notional = float(meta.min_notional or 0)
            if _min_notional > 0:
                _ref = float(price) if price else float(await self.mid_price(trading_pair))
                if _ref > 0 and amount * _ref < _min_notional:
                    logger.warning(
                        "EXIT-MIN-NOTIONAL %s (%s): exit notional %.2f is under the "
                        "venue minimum %.2f, so a resting limit can never fill — "
                        "crossing instead of stranding the position.",
                        trading_pair, "perp" if meta.is_perp else "spot",
                        amount * _ref, _min_notional,
                    )
                    order_type = OrderType.MARKET

        # Isolated-margin routing. Nado RWA perps are isolated-only: the order
        # must carry isolated_only=True and an isolated_margin amount or the
        # venue rejects it (error_code 2006). We mirror the manual trade path —
        # post the computed margin on BOTH opens and reduce-only closes; the
        # reduce_only appendix bit prevents a close from growing the position.
        # The shared helper applies the safety buffer (notional * 1.20 at 1x),
        # so signing exactly the bare initial margin can't trip account health.
        isolated_only = bool(meta.isolated_only)
        isolated_margin: Optional[float] = None
        if isolated_only:
            ref_price = float(price) if price is not None else float(await self.mid_price(trading_pair))
            isolated_margin = compute_isolated_margin(amount, ref_price, int(leverage) or 1)
            if isolated_margin is None:
                raise AdapterError(
                    f"could not size isolated margin for {trading_pair} "
                    f"(amount={amount}, price={ref_price}, leverage={leverage})"
                )
        elif leverage and int(leverage) != 1 and int(leverage) not in _warned_leverage_set:
            # Cross-margin perps: leverage is account-level on Nado, so a
            # per-order hint can't change it. Warn once (AUDIT-FIX-3). Isolated
            # products are handled above and DO consume leverage, so they no
            # longer hit this misleading warning.
            _warned_leverage_set.add(int(leverage))
            logger.warning(
                "place_order received leverage=%s on a cross-margin product but "
                "Nado sets cross leverage at the account level; this hint is "
                "ignored. Use an isolated-only product to size margin per order.",
                leverage,
            )

        return await self._finish_placement(self._send_order(
            meta, _OrderRef(trading_pair, meta.product_id, side, order_type, amount_base, price),
            amount=amount, is_buy=is_buy, leverage=leverage, reduce_only=reduce_only,
            never_grow=never_grow, isolated_only=isolated_only, isolated_margin=isolated_margin,
        ), cancel=self.cancel_order, opening=not never_grow)

    async def _finish_placement(
        self, step: Coroutine[Any, Any, NadoOrder], *,
        cancel: Optional[Callable[[str], Awaitable[bool]]], opening: bool,
    ) -> NadoOrder:
        """Run a send-and-track step to its end even if the caller is cancelled. An
        order whose caller is gone has no owner: ``cancel`` takes it off the venue
        again (``None`` for a protective stop, which must stay armed)."""
        task: "asyncio.Task[NadoOrder]" = _track_inflight(step)
        try:
            order = await asyncio.shield(task)
        except asyncio.CancelledError:
            _track_inflight(self._drop_unowned(task, cancel))
            raise
        except AdapterOutcomeUnknown as exc:
            if opening and exc.order is not None and getattr(self, "_late_openings_disowned", False):
                await self._drop_unowned(task, cancel)
            raise
        if opening and getattr(self, "_late_openings_disowned", False):
            await self._drop_unowned(task, cancel)
        return order

    async def _drop_unowned(
        self, task: "asyncio.Task[NadoOrder]", cancel: Optional[Callable[[str], Awaitable[bool]]],
    ) -> None:
        try:
            order: Optional[NadoOrder] = await task
        except AdapterOutcomeUnknown as exc:
            order = exc.order
        except Exception:  # noqa: BLE001 - nothing was placed
            return
        if (order is None or cancel is None or order.state.is_terminal
                or order.order_type is OrderType.MARKET):
            return
        for _ in range(3):
            try:
                await cancel(order.id)
                logger.warning("cancelled %s on %s: its placement outlived the strategy "
                               "cycle that asked for it", order.id, order.trading_pair)
                return
            except AdapterError as exc:
                logger.debug("cancel of unowned %s failed: %s", order.id, exc)
                await asyncio.sleep(1.0)
        logger.error("%s on %s has no owner and could not be cancelled; it stays linked "
                     "to its session for the stop sweep", order.id, order.trading_pair)

    async def _send_order(
        self, meta: ProductMeta, ref: _OrderRef, *, amount: float, is_buy: bool, leverage: int,
        reduce_only: bool, never_grow: bool, isolated_only: bool, isolated_margin: Optional[float],
    ) -> NadoOrder:
        trading_pair, side, order_type = ref.trading_pair, ref.side, ref.order_type
        amount_base, price = ref.amount_base, ref.price
        if not never_grow:
            self._refuse_if_closed("place_order")       # Stop may have landed since
        # Phase B: tag every engine order with a unique 20-bit client_id so the
        # WS v2 order_update / fill streams (which echo it back as ``id``) can be
        # correlated to this controller / executor / grid level. The adapter is
        # the single choke point for engine orders, so auto-tagging here covers
        # all strategies without touching each executor.
        tag = order_tags.allocate_tag()
        order_tags.register(
            tag,
            trading_pair=trading_pair,
            product_id=meta.product_id,
            side=side.name,
            order_type=order_type.name,
            amount_base=str(amount_base),
            price=(str(price) if price is not None else None),
        )

        # Diagnostic: log the exact params we send so a venue rejection (e.g.
        # error_code 5000 "Invalid value") can be matched to the order shape and
        # compared against the working manual path.
        logger.info(
            "engine place_order pair=%s pid=%s side=%s type=%s amount_base=%s "
            "is_perp=%s isolated_only=%s isolated_margin=%s reduce_only=%s leverage=%s",
            trading_pair, meta.product_id, side.name, order_type.name, amount_base,
            meta.is_perp, isolated_only, isolated_margin, reduce_only, leverage,
        )
        try:
            if order_type is OrderType.MARKET:
                resp = await _exec(
                    self._client.place_market_order, meta.product_id, amount, is_buy,
                    isolated_only=isolated_only, isolated_margin=isolated_margin,
                    reduce_only=reduce_only, never_grow=never_grow, client_id=tag,
                )
            else:
                if price is None:
                    raise AdapterError("limit order requires a price")
                resp = await _exec(
                    self._client.place_limit_order, meta.product_id, amount, float(price), is_buy,
                    isolated_only=isolated_only, isolated_margin=isolated_margin,
                    post_only=order_type is OrderType.LIMIT_MAKER, reduce_only=reduce_only,
                    never_grow=never_grow, client_id=tag,
                )
        except AdapterError:
            order_tags.forget(tag=tag)
            raise
        except Exception as exc:  # noqa: BLE001 - normalize venue errors
            order_tags.forget(tag=tag)
            raise AdapterError(f"place_order failed: {exc}") from exc

        # AUDIT-FIX-1: also fail loudly when the client returned a non-raising
        # error dict. Placing an order and silently getting a no-op back is a
        # fund-safety risk because the caller assumes the order is live.
        ok, err = _client_call_succeeded(resp)
        if not ok:
            if resp.get("outcome_unknown"):
                return await self._resolve_unknown_order(
                    "place_order", resp, ref, tag, opening=not never_grow)
            order_tags.forget(tag=tag)
            # EXECUTE-BUDGET-BACKOFF (prod 2026-09-04): a client-side execute-budget
            # throttle (the order never reached the venue) is transient, not a venue
            # rejection. Note it so controllers defer further openings this cycle, and
            # raise AdapterThrottled so the executor does NOT burn its 3-attempt retry
            # budget or go FAILED (which churned into a respawn storm).
            if isinstance(resp, dict) and resp.get("rate_limited"):
                self._note_execute_throttled()
                raise AdapterThrottled(f"place_order throttled by execute budget: {err}")
            raise AdapterError(f"place_order rejected by venue: {err}")

        order = self._order_from_response(resp, trading_pair, side, order_type, amount_base, price)
        # Per-cycle placement budget: count only EXPOSURE-GROWING placements. A
        # reducing order is exempt — ``never_grow`` captured the reduce_only intent
        # BEFORE the spot strip (nado.py:371), so it is the reliable "this is an
        # exit" signal even on a spot leg where reduce_only was stripped to False.
        # Reducing writes are never counted and never capped: the book must always
        # be able to trim inventory or close. See NadoAdapterBase / _OPENING_CAP_PER_CYCLE.
        await self._track_order(order.id, ref, state=order.state, tag=tag, opening=not never_grow)

        # Reconcile fills if the venue claims FILLED but didn't include sizes.
        if order.state is OrderState.FILLED and order.filled_base <= 0:
            try:
                _fills = await self._fills_for(meta.product_id, order.id)
                fb, fq, fee = _fills if _fills is not None else (Decimal(0), Decimal(0), Decimal(0))
                if fb > 0:
                    # Only part of the fill may be listed yet: FILLED would end the
                    # polling and lose the rest.
                    whole = _dec(amount_base) - fb <= meta.lot_size
                    order = NadoOrder(
                        id=order.id, trading_pair=trading_pair, side=side,
                        order_type=order_type, amount_base=amount_base, price=price,
                        state=order.state if whole else OrderState.PARTIALLY_FILLED,
                        filled_base=fb, filled_quote=fq, fee_quote=fee,
                    )
                else:
                    order = NadoOrder(
                        id=order.id, trading_pair=trading_pair, side=side,
                        order_type=order_type, amount_base=amount_base, price=price,
                        state=OrderState.PARTIALLY_FILLED,
                        filled_base=Decimal(0), filled_quote=Decimal(0), fee_quote=Decimal(0),
                    )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "place_order: fills follow-up failed for %s; leaving state=PARTIAL",
                    order.id, exc_info=True,
                )
                order = NadoOrder(
                    id=order.id, trading_pair=trading_pair, side=side,
                    order_type=order_type, amount_base=amount_base, price=price,
                    state=OrderState.PARTIALLY_FILLED,
                    filled_base=Decimal(0), filled_quote=Decimal(0), fee_quote=Decimal(0),
                )
        return order

    async def _track_order(
        self, order_id: str, ref: _OrderRef, *, state: OrderState, tag: int, opening: bool,
    ) -> None:
        """Bookkeeping for one order the venue has (or may have) taken."""
        self._orders[order_id] = ref
        # Mutation: a new resting order changes the product's open-orders list,
        # so drop the coalesced snapshot.
        self._open_orders_snap.pop(int(ref.product_id), None)
        if opening:
            self._note_opening_placement()
        # Link the venue digest to the tag so stream events keyed by EITHER the
        # client id (tag) OR the digest resolve back to this order's metadata.
        order_tags.bind_digest(tag, order_id)
        if ref.order_type is OrderType.MARKET:
            # It never rests, and FILLED is only our assumption: seeded as such, the
            # lifecycle could not tell an IOC that matched nothing from a real fill.
            state = OrderState.OPEN
            if order_id not in self._unresolved:
                self._off_book_since[order_id] = time.time()
        order_lifecycle.seed(order_id, state=state, tag=tag)
        try:
            self._registry.record(order_id, ref)
        except Exception:  # noqa: BLE001 - persistence must not break placement
            logger.warning("order registry record failed for %s", order_id, exc_info=True)
        # Placement hook: link this digest to the live session NOW (before any
        # fill/venue-sync) so volume attribution doesn't depend on the executor
        # detecting the fill, and Stop's sweep recognises the order as ours.
        await self._link_placement(order_id)

    # -- unknown outcomes ---------------------------------------------------
    def _mark_unresolved(self, digest: str, resp: Dict[str, Any]) -> None:
        until = resp.get("accepts_until")
        deadline = float(until) if until else time.time() + _DEFAULT_ACCEPT_WINDOW_S
        self._unresolved[digest] = deadline + _FILL_INDEX_LAG_S

    def _still_unresolved(self, digest: str) -> bool:
        """True while an order whose reply was lost may yet turn up."""
        deadline = self._unresolved.get(digest)
        if deadline is None:
            return False
        if time.time() < deadline:
            return True
        self._unresolved.pop(digest, None)
        # The deadline already includes the archive's lag: do not wait it out twice.
        self._off_book_since.setdefault(digest, deadline - _FILL_INDEX_LAG_S)
        return False

    async def _resolve_unknown_order(
        self, op: str, resp: Dict[str, Any], ref: _OrderRef, tag: int, *, opening: bool,
    ) -> NadoOrder:
        """The reply to a placement was lost. Track the order, look for it once,
        and return it if the venue has it; otherwise raise with the tracked order."""
        err = str(resp.get("error") or "no reply")
        digest = str(resp.get("digest") or "")
        if not digest:
            logger.error("%s outcome UNKNOWN on %s and no digest to track it by", op, ref.trading_pair)
            raise AdapterOutcomeUnknown(f"{op} outcome unknown: {err}")
        self._mark_unresolved(digest, resp)
        # Seeded OPEN, never FILLED: a terminal lifecycle would end the polling.
        await self._track_order(digest, ref, state=OrderState.OPEN, tag=tag, opening=opening)
        try:
            found = await asyncio.wait_for(self._order_status_rest(digest, ref), _RECONCILE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - still unknown; order_status keeps looking
            logger.debug("%s reconcile read failed for %s: %s", op, digest, exc)
            found = None
        if found is not None and digest not in self._unresolved:
            logger.warning("%s reply was lost but the venue has %s (%s)", op, digest, found.state.value)
            return found
        logger.error("%s outcome UNKNOWN on %s: tracking %s until it is confirmed or expires",
                     op, ref.trading_pair, digest)
        state = OrderState.PARTIALLY_FILLED if ref.order_type is OrderType.MARKET else OrderState.OPEN
        raise AdapterOutcomeUnknown(
            f"{op} outcome unknown: {err}", digest=digest,
            order=self._mk_order(digest, ref, state, Decimal(0), Decimal(0), Decimal(0)),
        )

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
        """Atomically cancel ``cancel_order_id`` and place a fresh resting order.

        Mirrors :meth:`place_order`'s tagging, isolated-margin and registry
        bookkeeping for the NEW order, but leaves the OLD order's local
        bookkeeping ALONE: the caller settles the replaced executor first (to
        capture any fill that raced the cancel while its ref still resolves),
        then calls :meth:`forget_cancelled`. A rejection raises ``AdapterError``
        with the OLD order untouched on the venue, so the caller can fall back to
        cancel-then-place with no double-order risk. A LOST REPLY raises
        ``AdapterOutcomeUnknown``: the old order may be gone and the new one
        (``exc.order``, tracked here) may be live — do not place another.
        """
        if not cancel_order_id:
            raise AdapterError("cancel_and_place requires the resting order id")
        if price is None:
            raise AdapterError("cancel_and_place requires a price (resting order)")
        self._refuse_if_closed("cancel_and_place")      # the old order is swept by Stop
        meta = self._meta(trading_pair)
        is_buy = side is TradeType.BUY
        amount = float(amount_base)

        # A replace is never a reducing close in the MM path, but keep the same
        # perp/spot reduce_only handling as place_order for correctness.
        never_grow = bool(reduce_only)
        if reduce_only and not bool(meta.is_perp):
            reduce_only = False

        isolated_only = bool(meta.isolated_only)
        isolated_margin: Optional[float] = None
        if isolated_only:
            isolated_margin = compute_isolated_margin(amount, float(price), int(leverage) or 1)
            if isolated_margin is None:
                raise AdapterError(
                    f"could not size isolated margin for {trading_pair} "
                    f"(amount={amount}, price={price}, leverage={leverage})"
                )

        return await self._finish_placement(self._send_replace(
            cancel_order_id, meta,
            _OrderRef(trading_pair, meta.product_id, side, order_type, amount_base, price),
            amount=amount, is_buy=is_buy, reduce_only=reduce_only, never_grow=never_grow,
            isolated_only=isolated_only, isolated_margin=isolated_margin,
        ), cancel=self.cancel_order, opening=True)

    async def _send_replace(
        self, cancel_order_id: str, meta: ProductMeta, ref: _OrderRef, *, amount: float,
        is_buy: bool, reduce_only: bool, never_grow: bool, isolated_only: bool,
        isolated_margin: Optional[float],
    ) -> NadoOrder:
        trading_pair, side, order_type = ref.trading_pair, ref.side, ref.order_type
        amount_base, price = ref.amount_base, ref.price
        assert price is not None                        # cancel_and_place checked it
        tag = order_tags.allocate_tag()
        order_tags.register(
            tag,
            trading_pair=trading_pair,
            product_id=meta.product_id,
            side=side.name,
            order_type=order_type.name,
            amount_base=str(amount_base),
            price=str(price),
            replaces=str(cancel_order_id),
        )
        logger.info(
            "engine cancel_and_place pair=%s pid=%s cancel=%s side=%s type=%s "
            "amount_base=%s price=%s isolated_only=%s",
            trading_pair, meta.product_id, cancel_order_id, side.name,
            order_type.name, amount_base, price, isolated_only,
        )
        try:
            resp = await _exec(
                self._client.cancel_and_place,
                product_id=meta.product_id,
                cancel_digests=[cancel_order_id],
                size=amount,
                price=float(price),
                is_buy=is_buy,
                post_only=order_type is OrderType.LIMIT_MAKER,
                isolated_only=isolated_only,
                isolated_margin=isolated_margin,
                reduce_only=reduce_only,
                never_grow=never_grow,
                client_id=tag,
            )
        except Exception as exc:  # noqa: BLE001 - normalize; OLD order untouched
            order_tags.forget(tag=tag)
            raise AdapterError(f"cancel_and_place failed: {exc}") from exc

        ok, err = _client_call_succeeded(resp)
        if not ok:
            if resp.get("outcome_unknown"):
                return await self._resolve_unknown_order(
                    "cancel_and_place", resp, ref, tag, opening=True)
            # Atomic failure: nothing placed, OLD order still resting. Forget the
            # NEW tag; the caller falls back to cancel-then-place.
            order_tags.forget(tag=tag)
            # EXECUTE-BUDGET-BACKOFF: a throttled fused requote (atomic — the old order
            # is untouched) is a transient defer, not a venue rejection.
            if isinstance(resp, dict) and resp.get("rate_limited"):
                self._note_execute_throttled()
                raise AdapterThrottled(f"cancel_and_place throttled by execute budget: {err}")
            raise AdapterError(f"cancel_and_place rejected by venue: {err}")

        try:
            order = self._order_from_response(
                resp, trading_pair, side, order_type, amount_base, price
            )
        except Exception as exc:  # noqa: BLE001 - a malformed OK response must not leak the tag
            order_tags.forget(tag=tag)
            raise AdapterError(f"cancel_and_place response parse failed: {exc}") from exc
        # A fused requote is one signed venue write, so it counts against the
        # per-cycle budget like a fresh quote. cancel_and_place is a net-neutral
        # REPLACE (Mid only) — never a reducing close (nado.py:618-619) — so it is
        # always a budgeted opening/requote here.
        await self._track_order(order.id, ref, state=order.state, tag=tag, opening=True)
        # The venue cancelled the old order in the same write.
        self._cancel_acked.add(cancel_order_id)
        self._forget_unresolved(cancel_order_id)
        return order

    def forget_cancelled(self, order_id: str) -> None:
        """Local cleanup for an order the venue cancelled inside a
        cancel_and_place. No venue call — the cancel already happened."""
        if not order_id:
            return
        # The venue cancelled it inside the atomic replace: same invalidation
        # and acked-marking as an explicit cancel.
        self._status_cache.pop(order_id, None)
        self._forget_evidence(order_id)
        self._cancel_acked.add(order_id)
        ref = self._orders.pop(order_id, None) or self._registry.lookup(order_id)
        order_tags.forget(digest=order_id)
        try:
            self._registry.forget(order_id)
        except Exception:  # noqa: BLE001 - best-effort
            logger.debug("registry forget failed for %s", order_id, exc_info=True)
        if ref is not None:
            self._open_orders_snap.pop(int(ref.product_id), None)

    # -- price-trigger orders (Reverse Grid rungs) ------------------------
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
        """Place a venue PRICE-TRIGGER entry rung (see the base-class contract).

        Thin wrapper over :meth:`NadoClient.place_entry_trigger_order`: the client
        owns the per-side trigger encoding (BUY→``mid_price_above`` + a +amount,
        SELL→``mid_price_below`` + a −amount), the through-the-level pricing, and
        the increment / min-notional alignment. The adapter maps the engine's
        ``TradeType`` to the client's ``direction_is_buy`` flag, records the
        trigger digest in the SEPARATE ``_trigger_orders`` registry, and returns a
        :class:`NadoOrder` whose ``id`` is that digest.

        Attribution is DUAL-PATH, so the run's turnover / realized PnL / History are
        captured whether or not the venue echoes the trigger digest on the fill:
          1. PRIMARY — the placement session-link hook (``_on_place``) is called with
             the trigger digest. A Nado price trigger IS the order (conditionally
             activated), so if its fill carries this digest ``venue/nado_sync`` links
             it to the run via ``_back_link_intent``, exactly as for a resting order.
          2. BACKSTOP — if the fill carries a DIFFERENT digest (the trigger spawns a
             fresh order id), ``nado_sync``'s product+session-window fallback
             (``_resolve_session_by_window``) still attributes the fill to the session
             that owns the product during the run, labelling it ``source='strategy'``;
             it is gated on ``not intent_found`` so a manual-tagged fill is never
             swallowed. So no fill is lost regardless of the venue's fire semantics.
        It is NOT tagged with an order_tags client id (that path is for the WS
        executor fill stream, which a trigger controller does not use).
        """
        meta = self._meta(trading_pair)
        is_buy = side is TradeType.BUY
        amount = abs(float(amount_base))
        trig = float(trigger_price)
        if amount <= 0:
            raise AdapterError("place_trigger_order requires a positive amount")
        if trig <= 0:
            raise AdapterError("place_trigger_order requires a positive trigger price")
        self._refuse_if_closed("place_trigger_order")

        logger.info(
            "engine place_trigger_order pair=%s pid=%s side=%s amount_base=%s "
            "trigger_price=%s isolated_only=%s dependency=%s",
            trading_pair, meta.product_id, side.name, amount_base, trig,
            meta.isolated_only, dependency,
        )
        # The client method is ``async`` and offloads the blocking SDK call to the
        # execution pool itself (like place_reduce_only_stop / cancel_trigger_orders),
        # so AWAIT it directly — do NOT wrap it in _exec (which expects a sync fn).
        send = self._client.place_entry_trigger_order(
            product_id=meta.product_id,
            size=amount,
            trigger_price=trig,
            direction_is_buy=is_buy,
            slippage_pct=float(slippage_pct),
            isolated=bool(meta.isolated_only),
            dependency=dependency,
            order_type=str(order_type or "ioc"),
        )
        ref = _OrderRef(
            trading_pair, meta.product_id, side, OrderType.LIMIT,
            abs(_dec(amount_base)), _dec(trigger_price),
        )
        # A Reverse-Grid entry rung is an exposure-growing opening (base.py contract:
        # place_trigger_order OPENS/GROWS, never reduces), so it counts against the
        # per-cycle opening budget.
        return await self._finish_placement(
            self._track_trigger("place_trigger_order", send, ref, opening=True),
            cancel=self.cancel_trigger_order, opening=True)

    async def _track_trigger(
        self, op: str, send: Awaitable[Any], ref: _OrderRef, *, opening: bool,
    ) -> NadoOrder:
        """Send a trigger and turn the reply into a tracked order: raise on a
        rejection, and track-then-raise when the reply was lost."""
        try:
            resp = await send
        except Exception as exc:  # noqa: BLE001 - normalize venue errors
            raise AdapterError(f"{op} failed: {exc}") from exc
        ok, err = _client_call_succeeded(resp)
        unknown = not ok and bool(resp.get("outcome_unknown"))
        if not ok and not unknown:
            raise AdapterError(f"{op} rejected by venue: {err}")
        digest = _trigger_digest(resp)
        if not digest and isinstance(resp, dict):
            # Accepted, but the reply carried no digest: we know it anyway.
            digest = str(resp.get("local_digest") or "")
        if not digest:
            # A trigger we cannot address is a trigger we cannot cancel — fail
            # loudly rather than leak an untracked rung onto the venue.
            if unknown:
                raise AdapterOutcomeUnknown(f"{op} outcome unknown: {err}")
            raise AdapterError(f"{op}: venue did not return a trigger order digest")

        self._trigger_orders[digest] = ref
        if unknown:
            self._mark_unresolved(digest, resp)
        if opening:
            if unknown:
                self._unresolved_entries.add(digest)
            self._note_opening_placement()
        try:
            self._registry.record(digest, ref)
        except Exception:  # noqa: BLE001 - persistence must not break placement
            logger.warning("trigger registry record failed for %s", digest, exc_info=True)
        # Link the trigger digest to the live session so its fill is attributed to
        # this run (turnover / realized PnL). Best-effort, off the event loop — a
        # link failure must never fail a placed trigger.
        await self._link_placement(digest)
        order = self._mk_order(digest, ref, OrderState.OPEN, Decimal(0), Decimal(0), Decimal(0))
        if not unknown:
            return order
        try:
            pending = await asyncio.wait_for(
                self._pending_triggers(ref.trading_pair), _RECONCILE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - still unknown
            logger.debug("%s reconcile read failed for %s: %s", op, digest, exc)
            pending = None
        if pending is not None and _norm_digest(digest) in pending:
            logger.warning("%s reply was lost but the venue has %s", op, digest)
            return order
        logger.error("%s outcome UNKNOWN on %s: tracking %s until it is confirmed or expires",
                     op, ref.trading_pair, digest)
        raise AdapterOutcomeUnknown(f"{op} outcome unknown: {err}", digest=digest, order=order)

    async def list_trigger_orders(self, trading_pair: str) -> Optional[List[str]]:
        """Digests of this account's PENDING trigger orders on ``trading_pair``
        (see the base-class contract). One product-scoped trigger-service query;
        ``None`` on any read failure / budget denial (UNKNOWN, never "none pending").

        Includes entry rungs whose placement reply was lost, for as long as the
        venue may still accept them: reporting such a rung missing would lay a
        second one over it. A lost STOP is not included — protection we are not
        sure of must be re-armed, and a second reduce-only stop is harmless."""
        pending = await self._pending_triggers(trading_pair)
        if pending is None:
            return None
        pid, now = int(self._meta(trading_pair).product_id), time.time()
        for digest in self._unresolved_entries & self._unresolved.keys():
            ref = self._trigger_orders.get(digest)
            if ref is not None and int(ref.product_id) == pid and now < self._unresolved[digest]:
                pending.append(_norm_digest(digest))
        return pending

    async def _pending_triggers(self, trading_pair: str) -> Optional[List[str]]:
        """What the trigger service itself lists as pending; ``None`` = unreadable."""
        meta = self._meta(trading_pair)
        try:
            rows = await self._client.get_trigger_orders(
                product_ids=[int(meta.product_id)], limit=200, strict=True,
            )
        except Exception:  # noqa: BLE001 - unreadable trigger service => UNKNOWN
            logger.debug("list_trigger_orders failed pair=%s", trading_pair, exc_info=True)
            return None
        if rows is None:
            return None
        out: List[str] = []
        unexplained = 0
        for row in rows:
            digest = _pending_trigger_digest(row)
            if digest:
                out.append(_norm_digest(digest))
                continue
            status = str(row.get("status") or "").strip().lower() if isinstance(row, dict) else ""
            if not status or status in _PENDING_TRIGGER_STATUSES:
                # A row we can neither read a digest from nor explain as
                # non-pending: the venue row shape is not what we expect.
                unexplained += 1
        if unexplained:
            # Unknown, never "nothing pending" — a misread list would make every
            # armed rung look gone (the same failure as a denied read).
            logger.warning(
                "list_trigger_orders pair=%s: %s of %s rows unparseable — treating the "
                "list as unreadable", trading_pair, unexplained, len(rows),
            )
            return None
        listed = set(out)
        for digest in [d for d in self._unresolved if _norm_digest(d) in listed]:
            self._forget_unresolved(digest)          # it landed: an ordinary trigger now
        return out

    def _forget_unresolved(self, digest: str) -> None:
        self._unresolved.pop(digest, None)
        self._unresolved_entries.discard(digest)

    async def _trigger_never_landed(self, digest: str, ref: _OrderRef) -> bool:
        """A trigger whose placement reply was lost, that the venue can no longer
        accept and does not list: there is nothing to cancel."""
        deadline = self._unresolved.get(digest)
        if deadline is None or time.time() < deadline:
            return False
        pending = await self._pending_triggers(ref.trading_pair)
        return pending is not None and _norm_digest(digest) not in pending

    async def cancel_trigger_order(self, order_id: str) -> bool:
        """Cancel a resting price-trigger by digest via the venue TRIGGER service
        (see the base-class contract). Idempotent: an unknown trigger returns
        ``False`` without a venue call."""
        if not order_id:
            return False
        ref = self._trigger_orders.get(order_id) or self._registry.lookup(order_id)
        if ref is None:
            # Not one of our tracked triggers — nothing to cancel, and we have no
            # product_id to target the trigger service with anyway.
            return False
        # ``cancel_trigger_orders`` is async and offloads to the execution pool
        # itself — await it directly (NOT via _exec).
        try:
            resp = await self._client.cancel_trigger_orders(
                product_id=ref.product_id, digests=[order_id],
            )
        except Exception as exc:  # noqa: BLE001 - venue raised
            raise AdapterError(
                f"cancel_trigger_order failed for {order_id}: {exc}"
            ) from exc
        ok, err = _client_call_succeeded(resp)
        if not ok and not await self._trigger_never_landed(order_id, ref):
            raise AdapterError(
                f"cancel_trigger_order rejected by venue for {order_id}: {err}"
            )
        self._forget_unresolved(order_id)
        self._trigger_orders.pop(order_id, None)
        try:
            self._registry.forget(order_id)
        except Exception:  # noqa: BLE001 - best-effort
            logger.debug("trigger registry forget failed for %s", order_id, exc_info=True)
        return True

    async def place_stop_order(
        self,
        trading_pair: str,
        close_size: Decimal,
        stop_price: Decimal,
        position_is_long: bool,
        *,
        slippage_pct: float = 0.5,
    ) -> NadoOrder:
        """Place a reduce-only protective/trailing stop (see the base-class
        contract). Thin wrapper over :meth:`NadoClient.place_reduce_only_stop`,
        which owns the per-side stop encoding and the through-the-stop pricing; the
        adapter records the stop digest in the SAME ``_trigger_orders`` registry as
        the entry rungs so :meth:`cancel_trigger_order` addresses it, and returns a
        :class:`NadoOrder` whose ``id`` is the digest and whose ``side`` is the
        CLOSE side (a long is closed by a SELL)."""
        meta = self._meta(trading_pair)
        size = abs(float(close_size))
        stop = float(stop_price)
        if size <= 0:
            raise AdapterError("place_stop_order requires a positive close size")
        if stop <= 0:
            raise AdapterError("place_stop_order requires a positive stop price")
        close_side = TradeType.SELL if position_is_long else TradeType.BUY
        logger.info(
            "engine place_stop_order pair=%s pid=%s close_side=%s close_size=%s "
            "stop_price=%s position_is_long=%s isolated_only=%s",
            trading_pair, meta.product_id, close_side.name, close_size, stop,
            position_is_long, meta.isolated_only,
        )
        # Async client method (offloads to the exec pool itself) — await directly.
        send = self._client.place_reduce_only_stop(
            product_id=meta.product_id,
            close_size=size,
            stop_price=stop,
            position_is_long=bool(position_is_long),
            slippage_pct=float(slippage_pct),
            isolated=bool(meta.isolated_only),
        )
        ref = _OrderRef(
            trading_pair, meta.product_id, close_side, OrderType.LIMIT,
            abs(_dec(close_size)), _dec(stop_price),
        )
        # A reduce-only stop that fires books a CLOSE fill — it is linked like an
        # entry so the run's realized PnL and turnover include the exit.
        return await self._finish_placement(
            self._track_trigger("place_stop_order", send, ref, opening=False),
            cancel=None, opening=False)

    async def _link_placement(self, digest: str) -> None:
        """Best-effort placement→session link (off the event loop) for a trigger /
        stop digest, so a venue fill for it is attributed to the run. No-op when no
        ``_on_place`` hook is wired (e.g. a backtest / a non-session adapter)."""
        if self._on_place is None or not digest:
            return
        try:
            await _db(self._on_place, digest)
        except Exception:  # noqa: BLE001 - placement link is best-effort
            logger.debug("on_place link failed for %s", digest, exc_info=True)

    def _order_from_response(
        self, resp: object, trading_pair: str, side: TradeType, order_type: OrderType,
        amount_base: Decimal, price: Optional[Decimal],
    ) -> NadoOrder:
        data = resp if isinstance(resp, dict) else {}
        digest = str(_first(data, _DIGEST_KEYS, "") or "")
        if not digest:
            raise AdapterError("venue did not return an order id")
        filled_base = _to_dec(data.get("filled_base"))
        filled_quote = _to_dec(data.get("filled_quote"))
        fee_quote = _to_dec(_first(data, _MATCH_FEE_KEYS))
        raw_state = str(_first(data, ("status", "state"), "") or "").lower()

        if raw_state in _REJECTED_STATES:
            state = OrderState.REJECTED
        elif raw_state in _CANCELLED_STATES:
            state = OrderState.CANCELLED
        elif raw_state in _FILLED_STATES or order_type is OrderType.MARKET:
            state = OrderState.FILLED
        else:
            state = OrderState.OPEN

        return NadoOrder(
            id=digest, trading_pair=trading_pair, side=side, order_type=order_type,
            amount_base=amount_base, price=price, state=state,
            filled_base=filled_base, filled_quote=filled_quote, fee_quote=fee_quote,
        )

    async def cancel_order(self, order_id: str) -> bool:
        ref = self._orders.get(order_id) or self._registry.lookup(order_id)
        if ref is None:
            ref = await self._reconcile_order(order_id)
        if ref is None:
            return False
        self._orders[order_id] = ref
        # Mutation: drop the coalesced snapshot so any post-cancel re-poll (the
        # BUG-GR-1 capture-partial-fill probe) reads fresh, not a pre-cancel state.
        self._open_orders_snap.pop(int(ref.product_id), None)

        # AUDIT-FIX-1: NadoClient.cancel_orders catches internal SDK exceptions
        # and returns {"success": False, "error": "..."} instead of raising.
        # The previous version only wrapped the call in try/except, so a
        # silently-failed cancel was treated as success and the order stayed
        # open on the venue — leaking risk and producing ghost fills.
        try:
            resp = await self._client.cancel_orders(
                product_id=ref.product_id, digests=[order_id],
            )
        except Exception as exc:  # noqa: BLE001 - venue raised
            verified = await self._verify_no_longer_open(ref.product_id, order_id)
            if verified:
                await self._note_gone(order_id, ref)
                return True
            raise AdapterError(f"cancel_order failed for {order_id}: {exc}") from exc

        ok, err = _client_call_succeeded(resp)
        if not ok:
            # Client returned success=False. Confirm with a status probe before
            # surfacing as failure: the cancel may have raced with a fill, in
            # which case the order is gone from the open book and we can treat
            # as successful.
            verified = await self._verify_no_longer_open(ref.product_id, order_id)
            if verified:
                await self._note_gone(order_id, ref)
                return True
            raise AdapterError(
                f"cancel_order rejected by venue for {order_id}: {err}"
            )

        filled = self._cancelled_fill(resp, order_id)
        if filled is None:
            # The venue answered with what it cancelled, and this was not in it.
            await self._note_gone(order_id, ref)
            return True
        self._registry.forget(order_id)
        # Venue acked the cancel: invalidate the pre-cancel status snapshot and
        # mark the digest acked (see _cancel_acked / _order_status_rest).
        self._status_cache.pop(order_id, None)
        self._cancel_acked.add(order_id)
        self._forget_unresolved(order_id)      # it landed, and now it is gone
        if filled >= 0 and ref.price is not None:
            self._cancel_exact.add(order_id)
            fb, fq, fee = self._best_fills(order_id)
            more = filled - fb
            if more > 0:                       # a resting order fills at its own price
                self._best_fills(order_id, (fb + more, fq + more * ref.price, fee))
        return True

    @staticmethod
    def _cancelled_fill(resp: Any, order_id: str) -> Optional[Decimal]:
        """How much of a cancelled order had filled, from the venue's own row: its
        size, never ours, because the client rounds what we asked for to the lot.
        ``-1`` = the reply does not say; ``None`` = it lists what it cancelled and
        ``order_id`` is not there (it was already gone, so it probably filled)."""
        rows: Any = resp
        for key in ("response", "data"):
            if isinstance(rows, dict) and isinstance(rows.get(key), dict):
                rows = rows[key]
        rows = rows.get("cancelled_orders") if isinstance(rows, dict) else None
        if not isinstance(rows, list):
            return Decimal(-1)
        want = _norm_digest(order_id)
        for row in rows:
            if isinstance(row, dict) and _norm_digest(row.get("digest")) == want:
                try:
                    size, rest = abs(int(row["amount"])), abs(int(row["unfilled_amount"]))
                except (KeyError, TypeError, ValueError):
                    return Decimal(-1)
                return from_x18(max(0, size - rest))
        return None

    async def _note_gone(self, order_id: str, ref: _OrderRef) -> None:
        """A cancel found the order already off the book. We did not cancel it, so
        it may have FILLED: keep the ref and let order_status settle it. Callers
        place a replacement straight after a cancel, so give the archive a moment."""
        self._registry.forget(order_id)
        cached = self._status_cache.get(order_id)
        if cached is not None and cached[0].state.is_terminal:
            return                                # its outcome is already settled
        # Drop any pre-cancel snapshot so the WS short-circuit can't serve it.
        self._status_cache.pop(order_id, None)
        now = time.time()
        self._off_book_since.setdefault(order_id, now)
        if order_id in self._unresolved:
            # Its placement reply was lost, so it may never have landed, or landed
            # and filled. The venue has answered a LATER request without it: only
            # the archive's lag is left to wait out, not the whole accept window.
            self._unresolved[order_id] = min(self._unresolved[order_id], now + _FILL_INDEX_LAG_S)
        epoch, lot = int(getattr(self, "_status_epoch", 0)), self._meta(ref.trading_pair).lot_size
        while True:
            try:
                fills = await self._fills_for(ref.product_id, order_id)
            except AdapterError:
                fills = None
            if ref.amount_base - self._best_fills(order_id, fills)[0] <= lot:
                return
            used = self._late_wait_used[1] if self._late_wait_used[0] == epoch else 0.0
            if used >= _LATE_FILL_WAIT_S:
                return
            self._late_wait_used = (epoch, used + 1.0)
            await _late_fill_pause(1.0)

    async def _verify_no_longer_open(self, product_id: int, order_id: str) -> bool:
        try:
            open_orders = await _sdk(self._client.get_open_orders, product_id, True)
        except Exception:  # noqa: BLE001
            return False
        if open_orders is None:
            # DENIED-vs-EMPTY: the read could not be performed — absence proves
            # nothing. Reading a denied verify as "gone" made cancel_order report
            # success and FORGET the digest while the quote still rested, and the
            # controller re-quoted over it (audit AUDIT-DENY-2026-09-02-F2).
            self._note_read_throttled()
            return False
        return self._find_open(open_orders, order_id) is None

    async def order_status(self, order_id: str) -> NadoOrder:
        ref = self._orders.get(order_id) or self._registry.lookup(order_id)
        if ref is None:
            ref = await self._reconcile_order(order_id)
        if ref is None:
            raise AdapterError(f"unknown order id: {order_id}")
        self._orders[order_id] = ref

        # Phase C: WS-driven short-circuit. Return the last authoritative
        # snapshot WITHOUT a gateway poll when the lifecycle (local WS feed, or
        # the cross-process Redis mirror) proves it's still current. Amounts
        # always came from REST (below); the lifecycle only gates whether we
        # re-poll. No entry / stale ⇒ fall through to REST. One lifecycle read
        # (at most one Redis GET) per call.
        lc = order_lifecycle.get(order_id)
        cached = self._status_cache.get(order_id)
        if cached is not None:
            snap, seen_seq = cached
            # A terminal snapshot is permanent — never poll again.
            if snap.state.is_terminal:
                return snap
            if lc is not None and lc.fresh and lc.seq == seen_seq:
                return snap
            # A fresh WS event bumped the seq since our last snapshot (e.g. a
            # fill): capture the new amounts NOW — bypass the intra-tick
            # open-orders coalescing so we don't serve a pre-event snapshot shared
            # with sibling levels on this product.
            if lc is not None and lc.fresh and lc.seq != seen_seq:
                self._open_orders_snap.pop(int(ref.product_id), None)

        self._last_status_held = False
        order = await self._order_status_rest(order_id, ref)
        # DENIED-vs-EMPTY: a HELD result (this cycle's open-orders read was
        # denied) is NOT authoritative — never write it into the status cache.
        # Cached with the current lifecycle seq, a held OPEN would satisfy the
        # Phase-C short-circuit above on every later call — the lifecycle is
        # permanently "fresh" once terminal, which is every MARKET order (seeded
        # FILLED at placement) — and the fill would never be polled again
        # (audit AUDIT-DENY-2026-09-02-F1). Keep the last TRUSTED snapshot.
        hit = self._open_orders_snap.get(int(ref.product_id))
        held = (
            hit is not None and hit[1] is None
            and hit[2] == int(getattr(self, "_status_epoch", 0))
        ) or self._last_status_held
        if not held:
            self._status_cache[order_id] = (order, lc.seq if lc is not None else -1)
        return order

    async def _open_orders_coalesced(self, product_id: int) -> Optional[list]:
        """get_open_orders(product_id) coalesced per STATUS EPOCH (one engine
        cycle) so N per-level order_status polls share ONE gateway read — and,
        when the venue budget denies that read, share ONE denial (``None``)
        instead of each sleeping on the bucket. Falls back to the short TTL
        between epochs. Returns ``None`` = UNKNOWN (denied/failed); callers must
        HOLD the order's last known state, never treat it as gone.
        Only the read-only status-poll path uses this; mutation-verification
        paths call get_open_orders directly for post-cancel/place truth."""
        pid = int(product_id)
        now = time.monotonic()
        epoch = int(getattr(self, "_status_epoch", 0))
        hit = self._open_orders_snap.get(pid)
        if hit is not None:
            ts, snap, snap_epoch = hit
            # Same cycle: reuse whatever this cycle already learned, including a
            # denial. Across cycles a denial is retried; a real list survives the TTL.
            same_epoch = snap_epoch == epoch
            within_ttl = (now - ts) < _OPEN_ORDERS_SNAP_TTL_S
            # A real list: reuse within the cycle, or within the TTL across cycles.
            # A denial (None): reuse only within the cycle AND within the TTL, so a
            # long cycle (or a stop) retries a refilled bucket after ~2s instead
            # of holding every remaining probe on one stale denial.
            if (snap is not None and (same_epoch or within_ttl)) or (
                snap is None and same_epoch and within_ttl
            ):
                return snap
        orders = await _sdk(self._client.get_open_orders, pid, True)
        if orders is None:
            self._open_orders_snap[pid] = (now, None, epoch)
            self._note_read_throttled()
            return None
        snapshot = list(orders)
        self._open_orders_snap[pid] = (now, snapshot, epoch)
        return snapshot

    async def _order_status_rest(self, order_id: str, ref: _OrderRef) -> NadoOrder:
        try:
            open_orders = await self._open_orders_coalesced(ref.product_id)
        except Exception as exc:  # noqa: BLE001
            raise AdapterError(f"order_status failed: {exc}") from exc

        if open_orders is None and order_id not in self._cancel_acked and (
                order_id not in self._off_book_since or order_id in self._unresolved):
            # DENIED-vs-EMPTY: the BOOK read could not be performed, so the book
            # state is unknown. Reporting CANCELLED here is what re-spawned
            # duplicates while the original still rested on the venue. (A cancel-
            # ACKED digest is exempt, and so is one already seen off the book: its
            # book state is known — gone — and it falls through below to resolve
            # fills, capturing a fill that raced the cancel. Not so while its
            # placement is unresolved: it may have landed since.)
            #
            # But never go BLIND: the fills feed charges the ARCHIVE bucket, a
            # separate budget that usually still answers. Positive fill evidence
            # means the order cannot be fully resting — report it with real
            # amounts, so a filled quote is never hidden (the barrier stays live,
            # the close leg is placed, the stop-out flatten is sized right — audit
            # AUDIT-DENY-2026-09-02 sltp-F1). Only with NO fill evidence do we
            # HOLD: the last trusted snapshot, else assume it still rests (we
            # placed it and have no evidence otherwise); the next cycle retries.
            fb, fq, fee = await self._fills_for_held(ref.product_id, order_id)
            if fb > 0:
                self._unresolved.pop(order_id, None)
                fb, fq, fee = self._best_fills(order_id, (fb, fq, fee))
                lot = self._meta(ref.trading_pair).lot_size
                unfilled = ref.amount_base - fb
                state = OrderState.FILLED if unfilled <= lot else OrderState.PARTIALLY_FILLED
                return self._mk_order(order_id, ref, state, fb, fq, fee)
            return self._held_status(order_id, ref)

        resting = self._find_open(open_orders, order_id)
        if resting is not None:
            self._unresolved.pop(order_id, None)       # it landed: an ordinary order now
            self._off_book_since.pop(order_id, None)
            # x18-scaled on the gateway open-orders feed — convert to human so a
            # resting/partial fill isn't recorded 1e18× too large.
            filled_base = abs(_match_dec(_first(resting, _OPEN_FILLED_KEYS)))
            state = OrderState.PARTIALLY_FILLED if filled_base > 0 else OrderState.OPEN
            # AUDIT-FIX-2: pull real quote and fees from the match aggregate.
            # Previously this used filled_base * ref.price, which assumes every
            # fill happened at the resting limit price — wrong for makers that
            # got a better fill or for resting orders that crossed multiple
            # ticks. With this fix the executor records the true quote / fee
            # delta into Inventory.
            if filled_base > 0:
                _fills = await self._fills_for(ref.product_id, order_id)
                fb, fq, fee = _fills if _fills is not None else (Decimal(0), Decimal(0), Decimal(0))
                if fb > 0:
                    # The matches feed should agree with what's in the book; if
                    # there's drift, trust the matches feed (it's the source of
                    # truth for realized quote/fee).
                    fb, fq, fee = self._best_fills(order_id, (fb, fq, fee))
                    return self._mk_order(order_id, ref, state, fb, fq, fee)
                # Fall back to the original (less-accurate) estimate only when
                # the matches feed has no data yet.
                px = ref.price if ref.price is not None else _match_dec(_first(resting, ("priceX18", "price_x18", *(_PRICE_KEYS))))
                fb, fq, fee = self._best_fills(order_id, (filled_base, filled_base * px, Decimal(0)))
                return self._mk_order(order_id, ref, state, fb, fq, fee)
            return self._mk_order(order_id, ref, state, filled_base, Decimal(0), Decimal(0))

        # No longer resting -> aggregate fills for this digest.
        _fills = await self._fills_for(ref.product_id, order_id)
        if _fills is None and order_id not in self._cancel_exact:
            # DENIED-vs-EMPTY for the FILLS feed: the order is off the book but
            # its fills could not be read (archive budget denied / feed down).
            # Booking CANCELLED(filled=0) here hid real fills — inventory went
            # blind and the level was re-entered on top of a filled rung
            # (audit AUDIT-DENY-2026-09-02-F3). HOLD until the feed answers.
            return self._held_status(order_id, ref)
        filled_base, filled_quote, fee = self._best_fills(order_id, _fills)
        if filled_base > 0:
            self._unresolved.pop(order_id, None)
        elif self._still_unresolved(order_id):
            # Its placement reply was lost and the venue may still accept it:
            # "not there" is not "gone", and CANCELLED would re-place it.
            return self._held_status(order_id, ref)
        lot = self._meta(ref.trading_pair).lot_size
        if ref.amount_base - filled_base <= lot:
            state = OrderState.FILLED
        else:
            # Off the book, so any unfilled remainder is terminal — once the archive
            # has had time to list the fills. CANCELLED keeps the partial amounts so
            # executors can manage the inventory.
            state = OrderState.CANCELLED
            settled = (order_id in self._cancel_exact
                       or not self._fills_may_be_late(order_id, filled_base))
            if not settled:
                if order_id not in self._cancel_acked:
                    return self._held_status(order_id, ref)
                # We cancelled it, so it IS over — but do not make the amounts
                # permanent while a fill that raced the cancel may be unlisted.
                self._last_status_held = True
                return self._mk_order(order_id, ref, state, filled_base, filled_quote, fee)
        self._cancel_acked.discard(order_id)   # terminal: nothing left to resolve
        self._forget_evidence(order_id)
        return self._mk_order(order_id, ref, state, filled_base, filled_quote, fee)

    def _best_fills(
        self, order_id: str, fills: Optional[tuple[Decimal, Decimal, Decimal]] = None,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """The largest fill proven for ``order_id`` so far, counting ``fills``. The
        archive can trail what the book or a cancel reply already showed; at equal
        size it wins, because it carries the real quote and fee."""
        best = self._proven_fills.get(order_id, (Decimal(0), Decimal(0), Decimal(0)))
        if fills is not None and fills[0] > 0 and fills[0] >= best[0]:
            best = self._proven_fills[order_id] = fills
        return best

    def _fills_may_be_late(self, order_id: str, filled_base: Decimal) -> bool:
        """An off-book order is short of its size: could the archive just be behind?"""
        now = time.time()
        gone_for = now - self._off_book_since.setdefault(order_id, now)
        if gone_for < _FILL_INDEX_LAG_S:
            return True
        if filled_base > 0 or gone_for >= _WS_FILL_HOLD_S:
            return False
        # The WS feed reported a fill (a real event, not our own seed) that the
        # archive still does not list: booking zero would lose the position.
        lc = order_lifecycle.get(order_id)
        return (lc is not None and lc.last_ws_event_ts > 0
                and lc.state in (OrderState.FILLED, OrderState.PARTIALLY_FILLED))

    def _forget_evidence(self, order_id: str) -> None:
        self._forget_unresolved(order_id)
        self._cancel_exact.discard(order_id)
        self._off_book_since.pop(order_id, None)
        self._proven_fills.pop(order_id, None)

    async def _reconcile_order(self, order_id: str) -> Optional[_OrderRef]:
        for pair, meta in self._products.items():
            try:
                open_orders = await _sdk(
                    self._client.get_open_orders, meta.product_id, True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "reconcile: get_open_orders failed for %s (skipping product): %s",
                    pair, exc,
                )
                continue
            if open_orders is None:
                # DENIED-vs-EMPTY: the read could not be performed for this
                # product, so absence proves nothing — skip it; never conclude
                # an order is gone from a denied read.
                logger.debug("reconcile: get_open_orders denied for %s (skipping product)", pair)
                self._note_read_throttled()
                continue
            resting = self._find_open(open_orders, order_id)
            if resting is None:
                continue
            try:
                is_buy = bool(resting.get("is_buy") if isinstance(resting, dict) else False)
            except Exception:  # noqa: BLE001
                is_buy = False
            side = TradeType.BUY if is_buy else TradeType.SELL
            price = _to_dec(_first(resting, _PRICE_KEYS)) if isinstance(resting, dict) else Decimal(0)
            amount = _to_dec(_first(resting, ("amount", "size", "amount_base"))) if isinstance(resting, dict) else Decimal(0)
            ref = _OrderRef(
                trading_pair=pair, product_id=meta.product_id, side=side,
                order_type=OrderType.LIMIT,
                amount_base=amount if amount > 0 else Decimal(1),
                price=price if price > 0 else None,
            )
            try:
                self._registry.record(order_id, ref)
            except Exception:  # noqa: BLE001
                logger.warning("order registry re-record failed for %s", order_id, exc_info=True)
            return ref
        return None

    def _mk_order(
        self, order_id: str, ref: _OrderRef, state: OrderState, filled_base: Decimal,
        filled_quote: Decimal, fee: Decimal,
    ) -> NadoOrder:
        return NadoOrder(
            id=order_id, trading_pair=ref.trading_pair, side=ref.side, order_type=ref.order_type,
            amount_base=ref.amount_base, price=ref.price, state=state,
            filled_base=filled_base, filled_quote=filled_quote, fee_quote=fee,
        )

    @staticmethod
    def _find_open(open_orders: object, digest: str) -> Optional[Dict[str, Any]]:
        for o in _as_list(open_orders):
            if isinstance(o, dict) and str(_first(o, _DIGEST_KEYS, "")) == digest:
                return o
        return None

    def _held_status(self, order_id: str, ref: _OrderRef) -> NadoOrder:
        """The HOLD result for an order whose truth could not be read this call
        (book read denied, or off-book with fills unreadable or not listed yet): any
        PROVEN fill, else the last TRUSTED non-terminal snapshot, else assume it
        still rests — we placed it
        and have no evidence otherwise. Never CANCELLED: that re-spawned duplicates
        over still-resting quotes and booked unknown fills as zero. Flags the
        result as held so order_status never writes it into the status cache."""
        self._last_status_held = True
        fb, fq, fee = self._best_fills(order_id)
        if fb > 0:
            return self._mk_order(order_id, ref, OrderState.PARTIALLY_FILLED, fb, fq, fee)
        cached = self._status_cache.get(order_id)
        if cached is not None and not cached[0].state.is_terminal:
            return cached[0]
        return self._mk_order(order_id, ref, OrderState.OPEN, Decimal(0), Decimal(0), Decimal(0))

    async def _fills_for_held(self, product_id: int, digest: str) -> tuple[Decimal, Decimal, Decimal]:
        """Best-effort fills for a quote whose BOOK read was budget-denied.

        The matches feed charges the ARCHIVE bucket — a separate budget that
        usually still answers — so a filled quote need not be hidden behind a
        denied gateway read. Coalesced per product per status epoch (one archive
        read serves every held quote on the product this cycle) and NEVER raises:
        an unreadable feed is "no evidence" (the caller holds), not "no fills"."""
        pid = int(product_id)
        epoch = int(getattr(self, "_status_epoch", 0))
        hit = self._held_matches_snap.get(pid)
        if hit is not None and hit[1] == epoch:
            matches = hit[0]
        else:
            try:
                matches = await self._client.get_matches(product_ids=[pid])
            except Exception:  # noqa: BLE001 - unreadable feed => no evidence
                matches = None
            self._held_matches_snap[pid] = (matches, epoch)
        if not matches:
            return Decimal(0), Decimal(0), Decimal(0)
        res = await self._fills_for(pid, digest, matches=list(matches))
        return res if res is not None else (Decimal(0), Decimal(0), Decimal(0))

    async def _fills_for(
        self, product_id: int, digest: str, *, matches: Optional[list] = None
    ) -> Optional[tuple[Decimal, Decimal, Decimal]]:
        """Aggregate fills for ``digest``. ``None`` = the feed could not be read
        (UNKNOWN) — callers must HOLD, never treat it as zero fills."""
        if matches is None:
            try:
                matches = await self._client.get_matches(product_ids=[product_id])
            except Exception as exc:  # noqa: BLE001
                raise AdapterError(f"order_status fills failed: {exc}") from exc
            if matches is None:
                return None
        fb = fq = fee = Decimal(0)
        for m in matches or []:
            if str(_first(m, _DIGEST_KEYS, "")) != digest:
                continue
            # Use the per-match FILL fields (base_filled / quote_filled), not
            # ``amount`` (the order's total, which over-counts on multi-match),
            # and convert from x18 to human units (_match_dec). Take abs because
            # the indexer signs them by direction.
            base = abs(_match_dec(_first(m, ("base_filled", "base_filled_x18", "amount", "size", "filled_base"))))
            quote = abs(_match_dec(_first(m, ("quote_filled", "quote_filled_x18"))))
            if quote <= 0:
                # Older shapes without quote_filled: derive from price × base.
                px = _match_dec(_first(m, ("priceX18", "price_x18", *(_PRICE_KEYS))))
                quote = base * px
            fb += base
            fq += quote
            fee += abs(_match_dec(_first(m, _MATCH_FEE_KEYS)))
        return fb, fq, fee

    async def fill_stream(self, trading_pair: str) -> AsyncIterator[Fill]:
        meta = self._meta(trading_pair)
        try:
            matches = await self._client.get_matches(product_ids=[meta.product_id])
        except Exception as exc:  # noqa: BLE001
            raise AdapterError(f"fill_stream failed: {exc}") from exc
        for m in matches or []:
            # x18-scaled fill fields — convert to human (_match_dec).
            amt = abs(_match_dec(_first(m, ("base_filled", "base_filled_x18", "amount", "size", "filled_base"))))
            px = _match_dec(_first(m, ("priceX18", "price_x18", *(_PRICE_KEYS))))
            yield Fill(
                order_id=str(_first(m, _DIGEST_KEYS, "") or ""),
                trading_pair=trading_pair,
                side=TradeType.BUY if m.get("is_buy") else TradeType.SELL,
                amount_base=amt,
                price=px,
                fee_quote=abs(_match_dec(_first(m, _MATCH_FEE_KEYS))),
                timestamp=float(m.get("timestamp", time.time())),
            )

    # -- market data ------------------------------------------------------
    async def order_book(self, trading_pair: str) -> OrderBookSnapshot:
        meta = self._meta(trading_pair)
        try:
            data = await _sdk(self._client.get_market_price, meta.product_id)
        except Exception as exc:  # noqa: BLE001
            raise AdapterError(f"order_book failed: {exc}") from exc
        data = data or {}
        bid = _to_dec(_first(data, _BID_KEYS))
        ask = _to_dec(_first(data, _ASK_KEYS))
        if bid <= 0 and ask <= 0:
            mid = _to_dec(_first(data, _MID_KEYS))
            bid = ask = mid
        return OrderBookSnapshot(
            trading_pair=trading_pair,
            bids=[OrderBookLevel(bid, Decimal(0))] if bid > 0 else [],
            asks=[OrderBookLevel(ask, Decimal(0))] if ask > 0 else [],
            timestamp=time.time(),
        )

    async def mid_price(self, trading_pair: str) -> Decimal:
        book = await self.order_book(trading_pair)
        mid = book.mid
        if mid is None:
            raise AdapterError(f"no mid price for {trading_pair}")
        return mid

    async def candles(
        self, trading_pair: str, timeframe: str = "1h", limit: int = 200
    ) -> list:
        meta = self._meta(trading_pair)
        try:
            data = await _sdk(
                self._client.get_candlesticks, meta.product_id, timeframe, limit
            )
        except Exception as exc:  # noqa: BLE001
            raise AdapterError(f"candles failed: {exc}") from exc
        return list(data or [])

    async def depth_book(
        self, trading_pair: str, depth: int = 10
    ) -> OrderBookSnapshot:
        meta = self._meta(trading_pair)
        try:
            data = await _sdk(
                self._client.get_market_liquidity, meta.product_id, depth
            )
        except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(depth is an enrichment; callers stay fail-open)
            logger.debug("depth_book failed %s: %s", trading_pair, exc)
            data = None
        data = data or {}

        def _levels(rows) -> list:
            out = []
            for row in rows or []:
                try:
                    price, amount = Decimal(str(row[0])), Decimal(str(row[1]))
                except (IndexError, TypeError, ValueError, InvalidOperation):
                    continue
                if price > 0 and amount > 0:
                    out.append(OrderBookLevel(price, amount))
            return out

        return OrderBookSnapshot(
            trading_pair=trading_pair,
            bids=_levels(data.get("bids")),
            asks=_levels(data.get("asks")),
            timestamp=float(data.get("timestamp") or time.time()),
        )

    async def held_base(self, trading_pair: str) -> Optional[Decimal]:
        """Venue truth for how much of ``trading_pair`` the account holds.

        SPOT -> the balance map from ``get_balance()`` keyed by product_id
        (verified live: ``{0: 164.48, 1: 0.00155…}`` where 1 is kBTC).
        PERP -> the signed size from ``get_all_positions()``.
        ``None`` on any read failure so callers fail SAFE instead of reading a
        broken call as "flat" and leaving a leg naked.
        """
        meta = self._meta(trading_pair)
        self._balance_not_listed.discard(trading_pair)
        try:
            if bool(meta.is_perp):
                rows = await _sdk(self._client.get_all_positions)
                for row in (rows or []):
                    if not isinstance(row, dict):
                        continue
                    if int(row.get("product_id") or row.get("productId") or -1) != int(meta.product_id):
                        continue
                    # SIGN MATTERS. get_all_positions rows carry "amount" as the
                    # ABSOLUTE magnitude and the signed value under
                    # "signed_amount" (nado_client.py:1784-1797). Reading "amount"
                    # made a SHORT look positive, and DN derives the sweep SIDE
                    # from this sign — it would have SOLD MORE to "close" a short,
                    # doubling the position. Prefer the signed keys, and never
                    # fall back to an unsigned one.
                    raw = _first(row, ("signed_amount", "net_amount", "size"))
                    if raw is None:
                        _abs = _first(row, ("amount", "base_amount"))
                        if _abs is None:
                            return Decimal(0)
                        _side = str(row.get("side") or row.get("side_hint") or "").upper()
                        if _side not in ("LONG", "SHORT"):
                            logger.warning(
                                "held_base: perp row for %s has no signed amount and "
                                "no usable side — refusing to guess the sign", trading_pair,
                            )
                            return None
                        _mag = abs(_to_dec(_abs))
                        return _mag if _side == "LONG" else -_mag
                    return _to_dec(raw)
                return Decimal(0)
            # force=True: get_balance is read-through cached (30s, no invalidation on
            # a fill) and bot_runtime warms it on the START path — i.e. PRE-BUY. A
            # stale map lacking this product read as Decimal(0) and the clamp then
            # REFUSED a legitimate exit. Audit round 3. Cost is bounded: this runs
            # once per close, not per tick.
            data = await _sdk(self._client.get_balance, force=True)
            # get_balance does NOT raise on failure: a gateway-budget throttle or a
            # total SDK+REST failure both return {"exists": False, "balances": {}}.
            # Treating that as "flat" broke the documented None-on-failure contract
            # and made the clamp REFUSE a legitimate exit (avail <= 0 -> raise).
            if not data or data.get("exists") is False:
                logger.warning(
                    "held_base: balance read for %s returned no account data — "
                    "reporting UNKNOWN, not flat", trading_pair,
                )
                return None
            balances = data.get("balances")
            if not isinstance(balances, dict) or not balances:
                return None
            for key, amount in balances.items():
                try:
                    if int(key) == int(meta.product_id):
                        # A PRESENT key with 0 is genuinely flat.
                        return _to_dec(amount)
                except (TypeError, ValueError):
                    continue
            # ABSENT key = UNKNOWN, not flat (audit round 4). get_balance returns
            # an entry for every product it saw — including explicit 0.0 — so a
            # missing product means this snapshot cannot answer. Returning 0 here
            # made the exit clamp raise "balance is 0 — nothing to sell" and refuse
            # a legitimate close.
            logger.warning(
                "held_base: %s (product_id=%s) absent from the balance snapshot — "
                "reporting UNKNOWN, not flat", trading_pair, meta.product_id,
            )
            if not data.get("_cached"):
                self._balance_not_listed.add(trading_pair)
            return None
        except Exception as exc:  # noqa: BLE001 - unknown, NOT flat
            logger.warning("held_base read failed for %s: %s", trading_pair, exc)
            return None

    def balance_not_listed(self, trading_pair: str) -> bool:
        return trading_pair in self._balance_not_listed

    async def funding_rate(self, trading_pair: str) -> Optional[Decimal]:
        meta = self._meta(trading_pair)
        try:
            data = await _sdk(self._client.get_funding_rate, meta.product_id)
        except Exception as exc:  # noqa: BLE001
            raise AdapterError(f"funding_rate failed: {exc}") from exc
        if data is None:
            return None
        raw = _first(data, ("rate", "funding_rate", "funding", "hourly_funding")) if isinstance(data, dict) else data
        return _to_dec(raw) if raw is not None else None

    async def funding_since(self, trading_pair: str, since_ts: float) -> Decimal:
        """Net funding RECEIVED on the perp since ``since_ts`` (positive = the
        short collected funding). Pulls the user-scoped indexer funding feed and
        sums the product's payments. The indexer's amount is signed with
        positive = funding *paid* by the user, so we negate to report
        received-positive."""
        meta = self._meta(trading_pair)
        try:
            rows = await self._client.get_interest_and_funding_payments(
                product_ids=[meta.product_id]
            )
        except Exception as exc:  # noqa: BLE001 - normalize venue errors
            raise AdapterError(f"funding_since failed: {exc}") from exc
        from src.nadobro.quant.portfolio_calculator import funding_payment_amount

        paid_total = Decimal(0)
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("type") or "funding") != "funding":
                continue
            pid = row.get("product_id")
            if pid is not None:
                try:
                    if int(pid) != int(meta.product_id):
                        continue
                except (TypeError, ValueError):
                    pass
            ts = _funding_row_epoch(row)
            # DN-FUNDING-WINDOW fix: skip rows we can't date (ts is None). They
            # were previously summed regardless of the run window, leaking
            # pre-run funding into the run total and overstating funding earned.
            if ts is None or ts < float(since_ts):
                continue
            paid_total += funding_payment_amount(row)
        return -paid_total
