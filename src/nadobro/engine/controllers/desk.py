"""Desk controller — runs a user's text-to-trade execution plans.

One controller per (user, network) owns ALL of that user's active plans:
``awaiting_trigger`` plans get a dumb absolute price/time check each tick;
fired plans run their entry leg (market / limit / TWAP via the existing
executors); completed entries optionally arm an exit watcher (TP / SL /
trailing) that closes the ACTUAL filled amount — never the requested one.

Layering: the DB is owned by the service-side desk runner, which injects
async callables (``plans_provider`` / ``claim_trigger`` / ``finish`` /
``checkpoint`` / ``spot_open``). The controller never imports services and
only sees the venue through the adapter, like every other controller.

Restart contract (a 24h TWAP must survive a deploy):
- nothing is placed before ``claim_trigger`` wins the guarded DB update;
- progress (fills, phase) is checkpointed after every tick;
- on re-attach, a TWAP resumes a *remainder* schedule from the checkpoint
  (worst case one slice of overlap — documented, alerted);
- an ambiguous one-shot entry (market/limit spawned, outcome unknown) is
  FAILED loudly with a "check your portfolio" alert, never re-fired blind.

Venue contract (nothing is assumed that the venue did not confirm):
- every order that may still rest or fill is in the checkpoint
  (``open_orders``) from the moment it is placed until it is confirmed over. A
  plan that ends with one left keeps it there, and the desk runner goes on
  cancelling it by digest;
- a triggered exit stays triggered (``exit_reason``) until it is done: a
  throttled or refused close, or one that found an empty book, is sent again,
  whatever the price does meanwhile;
- a close whose reply was lost is not sent again before the position shows what
  it did (``_exit_outcome``);
- an exit sells at most what the plan filled AND the venue still holds;
- the account has ONE net position per market, shared with the user's strategies
  and copies (``others_base``). What is left of a plan is the net without theirs, so
  a flat net is no proof that a plan's lot is gone, and a net that is there none that
  it is the plan's. While they hold the other side, a triggered exit waits: a
  reduce-only order has nothing to reduce, and any other would open a position. The
  account loses nothing on the netted size meanwhile.

Spot market hours (tokenized stocks): when ``spot_open`` reports the market
closed, waiting triggers hold their fire and a running TWAP is suspended
(resting slice cancelled, fills kept) then resumed with the remaining size
when the market reopens — slices are never burned into a closed book.
"""
from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field as dc_field
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.nadobro.engine.controllers.controller_base import Controller
from src.nadobro.engine.desk_plan import (
    ExecutionPlan,
    entry_reference,
    exit_price_problems,
    trigger_satisfied,
)
from src.nadobro.engine.executors.order_executor import OrderExecutor, OrderExecutorConfig
from src.nadobro.engine.executors.twap_executor import TWAPExecutor, TWAPExecutorConfig
from src.nadobro.engine.adapter.base import NadoOrder
from src.nadobro.engine.risk import ExecutorRequest
from src.nadobro.engine.types import (
    CloseType,
    ExecutionStrategy,
    OrderType,
    PositionAction,
    TradeType,
    _dec,
)

logger = logging.getLogger(__name__)

# Plan phases (in-memory + checkpointed; orthogonal to the DB status, which
# only knows awaiting_trigger/running/terminal).
PH_WAITING = "waiting"
PH_ENTRY = "entry"
PH_SUSPENDED = "suspended"      # spot market closed mid-entry
PH_EXIT_WATCH = "exit_watch"
PH_EXITING = "exiting"
PH_FINISHING = "finishing"      # outcome settled; only the DB write is missing

_PROGRESS_MARKS = (25, 50, 75)

# A close the venue refuses this often in a row ends the plan, and the user is told
# to close by hand. Nothing else counts: a throttled close never reached the venue,
# and one that found nothing to trade against works once there is a book again.
EXIT_MAX_TRIES = 20
# Between two attempts: 5s at first, then up to this.
EXIT_BACKOFF_CAP_S = 30.0
# A close whose reply was lost and that has no digest may still land this long (the
# venue's accept window, plus some lag of the position read).
EXIT_UNKNOWN_S = 120.0
# Tell the user once when a triggered exit has been throttled this long.
EXIT_LATE_S = 60.0
# How long an entry may wait out a throttle. Past it the price the user confirmed
# is history, so the plan ends instead of buying at whatever comes next.
ENTRY_WAIT_S = 300.0
# How often an armed perp plan checks that its position still exists. Each check
# is a venue read, and the exit itself always checks again.
HELD_POLL_S = 120.0
HELD_CONFIRM_S = 5.0
# Beside a strategy or a copy, the plan's part is worked out from recorded fills,
# which can trail the venue: a part that looks gone must stay so for this long.
SHARED_CONFIRM_S = 120.0
# How often a triggered exit looks whether the other side has let go.
NETTED_POLL_S = 10.0
# A position read this soon after the entry may not show it yet.
HELD_LAG_S = 30.0
# Tell the user once when an order's end has been unconfirmed this long.
UNSETTLED_LATE_S = 30.0
# An order that is off the book but whose fills stay unreadable for this many
# ticks ends the plan: what it owns is not known, so nothing more is placed.
FILLS_UNKNOWN_MAX = 24
# The same for an entry of this session whose market orders rest nothing but whose
# fills stay unreadable: past this, the part that is known gets its exits.
FILLS_WAIT_S = 120.0

FILLS_UNREAD = "what its orders filled could not be read. Check Portfolio before running it again"
SEND_CUT = ("sending the order was interrupted and its outcome is unknown. "
            "Check Portfolio before running it again")

ENDED_ELSEWHERE = "the position was closed outside the Desk"


# True while an order that closes a plan is being placed or polled: who tags it (the
# runner's placement hook, the fill recorder) is only told its digest.
DESK_EXIT: ContextVar[bool] = ContextVar("desk_exit", default=False)


@dataclass
class _PlanRun:
    plan: ExecutionPlan
    phase: str = PH_WAITING
    entry_exec_id: Optional[str] = None
    exit_exec_id: Optional[str] = None
    # fills accumulated across entry executors (suspend/resume spawns several)
    prior_base: Decimal = Decimal(0)
    prior_quote: Decimal = Decimal(0)
    prior_fees: Decimal = Decimal(0)
    target_quote: Decimal = Decimal(0)   # total entry notional, set at fire time
    deadline_ts: float = 0.0             # limit-entry expiry
    entry_started: bool = False
    entry_sending: bool = False          # a first order is on the wire
    unread: Decimal = Decimal(0)         # size (coins or USD) of orders of unknown outcome
    entry_done: bool = False
    exit_reason: str = ""
    pending_failure: str = ""            # set by sync recovery; failed on next advance
    entry_wait_since: float = 0.0        # entry throttled since
    suspending: bool = False             # market closed; the slice is not confirmed pulled yet
    carry: List[Dict[str, Any]] = dc_field(default_factory=list)  # orders of an earlier session
    saved_orders: List[Dict[str, Any]] = dc_field(default_factory=list)  # as last persisted
    unsettled_since: float = 0.0         # an ended leg whose order is not confirmed over
    told_unsettled: bool = False
    fills_unknown: int = 0
    # exit leg
    exit_sent: bool = False              # a close may be at the venue
    exit_amount: Decimal = Decimal(0)    # of that close
    exit_ts: float = 0.0                 # when it was sent
    exit_held: Optional[Decimal] = None  # held just before it (None = not known)
    exit_tries: int = 0                  # refusals in a row
    exit_delay: float = 0.0
    next_exit_ts: float = 0.0
    exit_wait_since: float = 0.0         # close throttled since
    told_late: bool = False
    closed_base: Decimal = Decimal(0)    # closed so far, and what it had cost
    closed_cost: Decimal = Decimal(0)
    exit_quote: Decimal = Decimal(0)     # proceeds so far
    # is the perp position still there?
    watch_since: float = 0.0
    next_held_ts: float = 0.0
    seen_held: bool = False
    flat_reads: int = 0
    flat_since: float = 0.0
    shared: bool = False                 # a strategy or a copy holds the market too
    told_netted: bool = False
    final: Optional[tuple[str, Optional[str]]] = None  # (status, error) to write
    hwm: Optional[Decimal] = None        # trailing high-water (long)
    lwm: Optional[Decimal] = None        # trailing low-water (short)
    notified: set = dc_field(default_factory=set)
    cancelled: bool = False              # by the user; only its orders are still handled
    dirty: bool = True                   # needs checkpoint
    halted: bool = False                 # entry suspended by a loss limit
    reduces: bool = False                # entry closes a position: sent reduce-only

    def executor_totals(self, orch) -> tuple[Decimal, Decimal, Decimal]:
        """prior + current entry executor fills = (base, quote, fees)."""
        base, quote, fees = self.prior_base, self.prior_quote, self.prior_fees
        if self.entry_exec_id:
            ex = orch.get(self.entry_exec_id)
            if ex is not None:
                base += _exec_filled_base(ex)
                quote += _exec_filled_quote(ex)
                fees += _exec_fees(ex)
        return base, quote, fees


def _exec_filled_base(ex) -> Decimal:
    return _dec(getattr(ex, "filled_base", None) or getattr(ex, "_recorded_base", 0) or 0)


def _exec_filled_quote(ex) -> Decimal:
    return _dec(getattr(ex, "filled_quote", None) or getattr(ex, "_recorded_quote", 0) or 0)


def _exec_fees(ex) -> Decimal:
    return _dec(getattr(ex, "_fees_paid_quote", 0) or 0)


def _live_orders(ex) -> List[NadoOrder]:
    """The orders of ``ex`` that may still rest or fill."""
    orders = getattr(ex, "open_orders", None)
    if orders is None:
        orders = [getattr(ex, "order", None)]
    return [o for o in orders if o is not None and not o.state.is_terminal]


def _order_record(order: NadoOrder, leg: str) -> Dict[str, Any]:
    return {
        "digest": order.id, "trading_pair": order.trading_pair, "side": order.side.value,
        "order_type": order.order_type.value, "amount_base": str(order.amount_base),
        "price": str(order.price) if order.price is not None else None,
        "filled_base": str(order.filled_base), "filled_quote": str(order.filled_quote),
        "leg": leg,
    }


def unidentified_entry(plan, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The record of a resting entry that was sent but never written down (a crash
    in between, or a row from before ``open_orders``). It has no digest: the
    runner's sweep looks for it in the book by side, price and size."""
    if (getattr(plan, "algo", "") != "limit" or not plan.limit_price
            or not state.get("entry_started") or state.get("entry_done")
            or state.get("open_orders")):
        return None
    price = _dec(plan.limit_price)
    amount = _dec(plan.size_base) if plan.size_base else _dec(plan.size_quote or 0) / price
    return {
        "digest": "", "trading_pair": plan.venue_pair(),
        "side": "BUY" if plan.side == "buy" else "SELL", "order_type": "LIMIT",
        "amount_base": str(amount), "price": str(price),
        "filled_base": str(state.get("filled_base") or 0),
        "filled_quote": str(state.get("filled_quote") or 0), "leg": "entry",
    }


@dataclass
class SettledOrder:
    base: Decimal          # filled since the record was written
    quote: Decimal
    fills_known: bool      # False: off the book, but the fills could not be read


async def settle_order(adapter, rec: Dict[str, Any]) -> Optional[SettledOrder]:
    """Cancel one recorded order by digest. ``None`` = not confirmed, it may
    still be live. Never raises."""
    digest = str(rec.get("digest") or "")
    try:
        gone = bool(await adapter.cancel_order(digest))
    except Exception as exc:  # noqa: BLE001 - unconfirmed; the caller tries again
        logger.warning("desk: cancel of %s not confirmed: %s", digest, exc)
        return None
    try:
        order = await adapter.order_status(digest)
    except Exception as exc:  # noqa: BLE001 - the cancel itself may still be confirmed
        logger.warning("desk: status of %s unreadable: %s", digest, exc)
        order = None
    if order is None or not order.state.is_terminal:
        return SettledOrder(Decimal(0), Decimal(0), False) if gone else None
    return SettledOrder(
        max(Decimal(0), order.filled_base - _dec(rec.get("filled_base") or 0)),
        max(Decimal(0), order.filled_quote - _dec(rec.get("filled_quote") or 0)),
        True,
    )


class DeskController(Controller):
    """``configs`` (injected by services/desk_runtime):

    - ``plans_provider``: async () -> list of {plan_id, status, plan, state}
    - ``claim_trigger``:  async (plan_id) -> bool (guarded DB transition)
    - ``finish``:         async (plan_id, status, error|None) -> None
    - ``checkpoint``:     async (plan_id, dict) -> None
    - ``spot_open``:      async (product) -> bool (market-hours; perps always True)
    - ``others_base``:    async (trading_pair) -> signed base the user's strategies and
      copies hold on a perp; raises when unknown (optional: nobody else trades)
    - ``wallet``:         main address the session trades on (recorded with each plan)
    """

    LIMIT_ENTRY_TTL_SECONDS = 7 * 24 * 3600.0

    def __init__(self, **kwargs: object) -> None:
        kwargs.setdefault("name", "desk")
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.trading_pair = str(self.cfg("trading_pair", "DESK") or "DESK")
        self._plans_provider = self.cfg("plans_provider")
        self._claim_trigger = self.cfg("claim_trigger")
        self._finish = self.cfg("finish")
        self._checkpoint = self.cfg("checkpoint")
        self._spot_open = self.cfg("spot_open")
        self._others_base = self.cfg("others_base")
        self._wallet = str(self.cfg("wallet") or "").lower()
        if not all(callable(c) for c in (
            self._plans_provider, self._claim_trigger, self._finish, self._checkpoint,
        )):
            raise ValueError("DeskController requires plans_provider/claim_trigger/finish/checkpoint")
        # The user confirmed an exact size: too small is refused, never grown.
        self.adapter.grow_openings = False
        self._runs: Dict[str, _PlanRun] = {}
        self._events: List[Dict[str, Any]] = []
        self._mid_cache: Dict[str, Decimal] = {}

    # -- events --------------------------------------------------------------
    def _emit(self, etype: str, plan: ExecutionPlan, **extra: Any) -> None:
        self._events.append({
            "type": etype, "plan_id": plan.plan_id, "summary": plan.describe(),
            "product": plan.product, "market": plan.market, **extra})
        logger.info("desk[%s] %s plan=%s %s", self.user_id, etype, plan.plan_id, extra)

    def consume_desk_events(self) -> List[Dict[str, Any]]:
        out, self._events = self._events, []
        return out

    # -- helpers ---------------------------------------------------------------
    async def _mid(self, product: str) -> Optional[Decimal]:
        if product in self._mid_cache:
            return self._mid_cache[product]
        try:
            mid = await self.adapter.mid_price(product)
        except Exception:  # noqa: BLE001 - one bad feed must not stall other plans
            logger.warning("desk[%s]: mid_price failed for %s", self.user_id, product,
                           exc_info=True)
            return None
        if mid and mid > 0:
            self._mid_cache[product] = mid
            return mid
        return None

    async def _entries_allowed(self, run: _PlanRun) -> bool:
        """May this plan's entry leg trade now? (exits never ask) While a loss limit
        is hit only an entry that shrinks what the account holds may."""
        if self.loss_halt and not await self._entry_reduces(run):
            return False
        return await self._market_open(run.plan)

    async def _entry_reduces(self, run: _PlanRun) -> bool:
        """Selling spot, or a perp order no larger than the opposite position. The
        perp case is then sent reduce-only, so it cannot flip the position."""
        plan = run.plan
        if plan.market == "spot":
            return plan.side == "sell"
        if run.reduces:
            return True
        mid = await self._mid(plan.venue_pair())
        if mid is None:
            return False
        try:
            held = await self.adapter.held_base(plan.venue_pair())
        except Exception:  # noqa: BLE001 - position unknown: hold, the Close button still works
            logger.warning("desk[%s]: position read failed", self.user_id, exc_info=True)
            return False
        left = (
            _dec(plan.size_base) - run.prior_base if plan.size_base
            else (_dec(plan.size_quote or 0) - run.prior_quote) / mid
        )
        if held is None or held == 0 or (held > 0) == (plan.side == "buy") or left > abs(held):
            return False
        run.reduces = True
        return True

    async def _halt_entry(self, run: _PlanRun, ex: Any) -> None:
        """Take an entry off the venue, keep its fills, and wait. Repeated until the
        cancel is confirmed: until then the order is live and must stay ours."""
        if not await self._pull(ex):
            self._unsettled(run)
            return
        run.unsettled_since = 0.0
        self._absorb_entry(run, ex)
        if run.unread > 0:
            await self._cut_entry(run, FILLS_UNREAD, "entry_unread")
            return
        if run.prior_base > 0 and run.plan.exits and not run.plan.exits.is_empty():
            # Part of it filled: its stop matters now, the remainder does not.
            run.entry_done = True
            run.dirty = True
            await self._entry_finished(run)
            return
        # Nothing is on the venue: a restart may simply place the remainder.
        run.entry_started = run.plan.algo == "twap"
        run.phase = PH_SUSPENDED
        run.halted = True
        run.dirty = True
        self._emit("entry_halted", run.plan, reason="loss limit")

    async def _market_open(self, plan: ExecutionPlan) -> bool:
        if plan.market != "spot" or not callable(self._spot_open):
            return True
        try:
            return bool(await self._spot_open(plan.product))
        except Exception:  # noqa: BLE001 - fail open: hours feed down != halt trading
            return True

    def _entry_side(self, plan: ExecutionPlan) -> TradeType:
        return TradeType.BUY if plan.side == "buy" else TradeType.SELL

    def _state_dict(self, run: _PlanRun) -> Dict[str, Any]:
        base, quote, fees = run.executor_totals(self.orchestrator)
        return {
            "phase": run.phase,
            "entry_started": run.entry_started,
            "entry_done": run.entry_done,
            "filled_base": str(base),
            "filled_quote": str(quote),
            "fees": str(fees),
            "target_quote": str(run.target_quote),
            "unread": str(run.unread),
            "deadline_ts": run.deadline_ts,
            "hwm": str(run.hwm) if run.hwm is not None else None,
            "lwm": str(run.lwm) if run.lwm is not None else None,
            "exit_reason": run.exit_reason,
            "exit_sent": run.exit_sent,
            "exit_amount": str(run.exit_amount),
            "exit_ts": run.exit_ts,
            "exit_held": str(run.exit_held) if run.exit_held is not None else None,
            "closed_base": str(run.closed_base),
            "closed_cost": str(run.closed_cost),
            "exit_quote": str(run.exit_quote),
            "notified": sorted(run.notified),
            "open_orders": self._open_orders(run),
            "final": list(run.final) if run.final else None,
            "wallet": self._wallet or None,
        }

    def _open_orders(self, run: _PlanRun) -> List[Dict[str, Any]]:
        """Every order of the plan that may still rest or fill."""
        out = [dict(o) for o in run.carry]
        for exec_id, leg in ((run.entry_exec_id, "entry"), (run.exit_exec_id, "exit")):
            if exec_id:
                out += [_order_record(o, leg) for o in _live_orders(self.orchestrator.get(exec_id))]
        return out

    async def _save(self, run: _PlanRun) -> bool:
        """Checkpoint now. A failure is survivable: the run stays dirty."""
        state = self._state_dict(run)
        try:
            await self._checkpoint(run.plan.plan_id, state)
        except Exception:  # noqa: BLE001 - retried at the end of every tick
            logger.warning("desk[%s]: checkpoint failed for %s",
                           self.user_id, run.plan.plan_id, exc_info=True)
            run.dirty = True
            return False
        run.dirty = False
        run.saved_orders = state["open_orders"]
        return True

    async def _pull(self, ex) -> bool:
        """Stop ``ex``. True once nothing it placed can still rest or fill; until
        then call it again (stopping an ended executor re-tries its cancel)."""
        if ex is None:
            return True
        if not ex.is_terminated or _live_orders(ex):
            try:
                await ex.on_stop(CloseType.EARLY_STOP)
            except Exception:  # noqa: BLE001 - unconfirmed; tried again
                logger.warning("desk[%s]: executor stop failed", self.user_id, exc_info=True)
        return ex.is_terminated and not _live_orders(ex)

    @property
    def has_runs(self) -> bool:
        return bool(self._runs)

    def owns(self, plan_id: str) -> bool:
        return plan_id in self._runs

    # -- lifecycle ---------------------------------------------------------------
    async def on_start(self) -> None:
        await self._reconcile()

    async def on_tick(self) -> None:
        self._mid_cache.clear()
        await self._reconcile()

        # Drive every owned executor first (slices, closes), then read states. While a
        # loss limit is hit a TWAP entry is not driven: its next slice would open.
        held_back = {
            run.entry_exec_id for run in self._runs.values()
            if self.loss_halt and run.plan.algo == "twap" and not run.reduces
        }
        closing_entries = {run.entry_exec_id for run in self._runs.values() if run.reduces}
        for ex in self.my_executors(active_only=True):
            if ex.id in held_back:
                continue
            action = getattr(getattr(ex, "config", None), "position_action", None)
            token = DESK_EXIT.set(action is PositionAction.CLOSE and ex.id not in closing_entries)
            try:
                await self.orchestrator.tick(ex.id)
            finally:
                DESK_EXIT.reset(token)

        for run in list(self._runs.values()):
            if run.cancelled:
                continue
            try:
                await self._advance(run)
            except Exception:  # noqa: BLE001 - one plan must not stall the rest
                logger.exception("desk[%s]: advance failed for plan %s",
                                 self.user_id, run.plan.plan_id)

        # Checkpoint after advancing — the restart contract.
        for run in list(self._runs.values()):
            if run.dirty:
                await self._save(run)

    async def on_stop(self, reason: str = "stopped") -> None:
        """Pull every order and record what could not be confirmed, so that a
        rebuilt session or the runner's sweep carries on from the truth."""
        for run in self._runs.values():
            touched = False
            if run.entry_exec_id:
                await self._pull(self.orchestrator.get(run.entry_exec_id))
                touched = True
            if run.exit_exec_id:
                ex = self.orchestrator.get(run.exit_exec_id)
                if ex is not None and await self._pull(ex) and self._book_exit(run, ex):
                    run.final = ("completed", None)
                    run.phase = PH_FINISHING
                touched = True
            if touched or run.dirty:
                await self._save(run)

    # -- reconcile against the store ------------------------------------------------
    async def _reconcile(self) -> None:
        try:
            records = await self._plans_provider() or []
        except Exception:  # noqa: BLE001 - provider down: keep driving what we have
            logger.warning("desk[%s]: plans_provider failed", self.user_id, exc_info=True)
            return

        seen: set[str] = set()
        for rec in records:
            plan = rec.get("plan")
            status = str(rec.get("status") or "")
            if not isinstance(plan, ExecutionPlan):
                continue
            seen.add(plan.plan_id)
            if plan.plan_id in self._runs:
                continue
            if status == "awaiting_trigger":
                self._runs[plan.plan_id] = _PlanRun(plan=plan)
            elif status == "running":
                self._recover(plan, rec.get("state") or {})

        # Plans that vanished from the active set were cancelled (or finished
        # by us — already dropped). Stop their executors; keep their fills.
        for plan_id in [p for p in self._runs if p not in seen]:
            await self._drop_cancelled(self._runs[plan_id])

    async def _drop_cancelled(self, run: _PlanRun) -> None:
        plan_id = run.plan.plan_id
        run.cancelled = True             # may take several ticks; it trades no more
        pulled = not run.carry
        for exec_id in (run.entry_exec_id, run.exit_exec_id):
            if exec_id and not await self._pull(self.orchestrator.get(exec_id)):
                pulled = False
        # The row is terminal now: whatever it still lists under ``open_orders``
        # is the runner's sweep to finish, so hand over only once it is written.
        orders = self._open_orders(run)
        if orders != run.saved_orders and not await self._save(run):
            return
        self._runs.pop(plan_id, None)
        if run.final is None:           # else the user already knows how it ended
            self._emit("plan_cancelled" if pulled else "cancel_unconfirmed", run.plan)

    def _recover(self, plan: ExecutionPlan, state: Dict[str, Any]) -> None:
        """Re-attach a plan that was RUNNING before a restart."""
        run = _PlanRun(plan=plan)
        run.entry_started = bool(state.get("entry_started"))
        run.entry_done = bool(state.get("entry_done"))
        run.prior_base = _dec(state.get("filled_base") or 0)
        run.prior_quote = _dec(state.get("filled_quote") or 0)
        run.prior_fees = _dec(state.get("fees") or 0)
        run.target_quote = _dec(state.get("target_quote") or 0)
        run.unread = _dec(state.get("unread") or 0)
        run.deadline_ts = float(state.get("deadline_ts") or 0)
        run.notified = set(state.get("notified") or [])
        run.exit_reason = str(state.get("exit_reason") or "")
        hwm, lwm = state.get("hwm"), state.get("lwm")
        run.hwm = _dec(hwm) if hwm else None
        run.lwm = _dec(lwm) if lwm else None
        run.exit_sent = bool(state.get("exit_sent"))
        run.exit_amount = _dec(state.get("exit_amount") or 0)
        run.exit_ts = float(state.get("exit_ts") or 0)
        exit_held = state.get("exit_held")
        run.exit_held = _dec(exit_held) if exit_held is not None else None
        run.closed_base = _dec(state.get("closed_base") or 0)
        run.closed_cost = _dec(state.get("closed_cost") or 0)
        run.exit_quote = _dec(state.get("exit_quote") or 0)
        run.saved_orders = list(state.get("open_orders") or [])
        run.carry = [dict(o) for o in run.saved_orders if o.get("digest")]

        final = state.get("final")
        if final:
            # The plan was over; only the status write was lost. Trade nothing.
            run.final = (str(final[0]), final[1])
            run.phase = PH_FINISHING
            self._runs[plan.plan_id] = run
            return
        wallet = str(state.get("wallet") or "").lower()
        if wallet and self._wallet and wallet != self._wallet:
            run.pending_failure = "it was started on another wallet"
            self._runs[plan.plan_id] = run
            return
        if (run.exit_sent and plan.market == "spot"
                and not any(o.get("leg") == "exit" for o in run.carry)):
            run.pending_failure = "its close was interrupted and the outcome is unknown"
            self._runs[plan.plan_id] = run
            return

        if run.entry_done:
            # Entry leg already finished before the restart. Route through
            # _tick_entry -> _entry_finished, which re-arms the exit watch
            # (fills permitting), re-attempts a lost finish_plan, or fails a
            # zero-fill plan — never re-fires the entry.
            run.phase = PH_ENTRY
            run.entry_exec_id = None
            self._runs[plan.plan_id] = run
            if plan.exits and not plan.exits.is_empty() and run.prior_base > 0:
                self._emit("plan_recovered", plan, detail="exit watch re-armed")
            return

        if run.entry_started and plan.algo in ("market", "limit"):
            # One-shot order with unknown outcome (a lost resting limit is
            # just as unknowable): never re-fire blind — fail loudly instead.
            run.pending_failure = (
                "a restart interrupted this order and its outcome is unknown"
            )
            self._carry_lost_entry(run, state)
            run.entry_exec_id = None
            self._runs[plan.plan_id] = run
            self._emit("plan_ambiguous", plan)
            return

        # TWAP / limit remainder (or nothing placed yet): respawn on next advance.
        run.phase = PH_ENTRY if run.entry_started else PH_WAITING
        # claim already won before the restart — skip straight to entry
        if not run.entry_started:
            run.phase = PH_ENTRY
        run.entry_exec_id = None
        self._runs[plan.plan_id] = run
        if run.entry_started:
            self._emit("plan_recovered", plan,
                       detail="resuming remainder (≤1 slice may overlap)")

    @staticmethod
    def _carry_lost_entry(run: _PlanRun, state: Dict[str, Any]) -> None:
        lost = unidentified_entry(run.plan, state)
        if lost is not None:
            run.carry.append(lost)       # the runner's sweep finds and cancels it
            run.dirty = True

    # -- phase machine ------------------------------------------------------------
    async def _advance(self, run: _PlanRun) -> None:
        if run.phase == PH_FINISHING:
            await self._write_final(run)
            return
        if run.pending_failure:
            await self._fail(run, run.pending_failure)
            return
        if run.carry and not await self._settle_carry(run):
            return
        if run.phase == PH_WAITING:
            await self._tick_waiting(run)
        elif run.phase == PH_ENTRY:
            await self._tick_entry(run)
        elif run.phase == PH_SUSPENDED:
            await self._tick_suspended(run)
        elif run.phase == PH_EXIT_WATCH:
            await self._tick_exit_watch(run)
        elif run.phase == PH_EXITING:
            await self._tick_exiting(run)

    async def _settle_carry(self, run: _PlanRun) -> bool:
        """Take the orders an earlier session left off the venue and book what
        they filled. Nothing new is placed before that is known."""
        for rec in list(run.carry):
            res = await settle_order(self.adapter, rec)
            if res is None:
                self._unsettled(run)
                return False
            if not res.fills_known:
                run.fills_unknown += 1
                if run.fills_unknown >= FILLS_UNKNOWN_MAX:
                    run.pending_failure = "what its last order filled could not be read. Check Portfolio"
                return False
            run.carry.remove(rec)
            run.dirty = True
            if rec.get("leg") == "exit":
                run.exit_sent = False
                self._shrink(run, res.base, res.quote)
            else:
                run.prior_base += res.base
                run.prior_quote += res.quote
        run.unsettled_since = 0.0
        return True

    def _unsettled(self, run: _PlanRun) -> None:
        """An order that should be over is not confirmed over. Checked again every
        tick; the user hears of it once it takes long."""
        now = time.time()
        run.dirty = True
        run.unsettled_since = run.unsettled_since or now
        if now - run.unsettled_since >= UNSETTLED_LATE_S and not run.told_unsettled:
            run.told_unsettled = True
            self._emit("order_unsettled", run.plan)

    async def _tick_waiting(self, run: _PlanRun) -> None:
        plan = run.plan
        if not await self._entries_allowed(run):
            return  # hold fire: (stock-token) market closed, or a loss limit is hit
        mid = await self._mid(plan.venue_pair())
        if mid is None:
            return
        if not trigger_satisfied(plan.entry_trigger, mid=float(mid)):
            return
        won = False
        try:
            won = bool(await self._claim_trigger(plan.plan_id))
        except Exception:  # noqa: BLE001 - claim failure: retry next tick
            logger.warning("desk[%s]: claim_trigger failed for %s",
                           self.user_id, plan.plan_id, exc_info=True)
            return
        if not won:
            # Another worker owns it — drop; reconcile will re-add if needed.
            self._runs.pop(plan.plan_id, None)
            return
        self._emit("trigger_fired", plan, mid=str(mid))
        run.phase = PH_ENTRY
        run.dirty = True
        await self._spawn_entry(run, mid)

    async def _spawn_entry(self, run: _PlanRun, mid: Decimal) -> None:
        plan = run.plan
        if not plan.product:
            await self._fail(run, "plan has no product")
            return
        # Market-qualified key: the adapter routes spot vs perp (and the
        # product_id) entirely from this string. A bare base would hit the
        # perp on a dual-listed asset.
        product = plan.venue_pair()
        leverage = int(plan.leverage or 1) if plan.market == "perp" else 1
        side = self._entry_side(plan)

        if run.prior_base <= 0 and run.unread <= 0:
            # The price moved since the card. Past its own stop or target the plan
            # would open and close at once.
            wrong = exit_price_problems(plan, entry_reference(plan, float(mid)))
            if wrong:
                await self._fail(run, "nothing was placed. " + " ".join(wrong))
                return

        if run.target_quote <= 0:
            run.target_quote = (
                _dec(plan.size_quote) if plan.size_quote
                else _dec(plan.size_base or 0) * mid
            )
        # A size given in coins is worked in coins: at a dollar target set once,
        # a moving price would trade more or fewer coins than were confirmed.
        remaining_base: Optional[Decimal] = None
        if plan.size_base:
            remaining_base = _dec(plan.size_base) - run.prior_base - run.unread
            remaining_quote = remaining_base * mid
            left = remaining_base / _dec(plan.size_base)
        else:
            remaining_quote = run.target_quote - run.prior_quote - run.unread
            left = remaining_quote / run.target_quote if run.target_quote > 0 else Decimal(0)
        # A remainder under the venue minimum cannot be placed at its own size.
        too_small = (
            plan.algo != "twap" and run.prior_base > 0
            and remaining_quote < _dec(self.adapter.min_notional(product) or 0)
        )
        if remaining_quote <= 0 or too_small:
            run.entry_done = True
            await self._entry_finished(run)
            return

        run.entry_started = True
        run.dirty = True
        # Persist entry_started BEFORE anything touches the venue: a crash
        # between placement and an end-of-tick checkpoint would otherwise
        # recover as "nothing placed" and re-fire a one-shot order blind.
        if not await self._save(run):
            # The checkpoint is the durable marker recovery uses to avoid
            # re-firing one-shot orders after a crash. If it did not land, do
            # not touch the venue yet; retry the checkpoint/spawn next tick.
            run.entry_started = False
            run.dirty = True
            return

        if plan.algo == "twap":
            total_secs = float(plan.duration_minutes or 60) * 60.0
            interval = float(plan.interval_seconds or 30)
            # Resume case: scale duration to the remaining fraction, floor at
            # one interval so the config stays valid.
            if run.prior_quote > 0 or run.unread > 0:
                total_secs = max(interval, total_secs * float(left))
            twap_cfg = TWAPExecutorConfig(
                product, side, remaining_quote, total_secs, interval,
                mode="MAKER" if plan.exec_mode == "maker" else "TAKER",
                leverage=leverage, total_amount_base=remaining_base, reduce_only=run.reduces,
            )
            ex: Any = TWAPExecutor(twap_cfg, user_id=self.user_id, controller_id=self.id,
                                   adapter=self.adapter, inventory=self.inventory)
        else:
            amount_base = (
                remaining_base if remaining_base is not None
                else remaining_quote / (_dec(plan.limit_price) if (plan.algo == "limit" and plan.limit_price) else mid)
            )
            order_cfg = OrderExecutorConfig(
                product, side, amount_base,
                ExecutionStrategy.LIMIT if plan.algo == "limit" else ExecutionStrategy.MARKET,
                price=_dec(plan.limit_price) if plan.algo == "limit" else None,
                leverage=leverage,
                position_action=PositionAction.CLOSE if run.reduces else PositionAction.OPEN,
            )
            ex = OrderExecutor(order_cfg, user_id=self.user_id, controller_id=self.id,
                               adapter=self.adapter, inventory=self.inventory)
            if plan.algo == "limit" and run.deadline_ts <= 0:
                run.deadline_ts = time.time() + self.LIMIT_ENTRY_TTL_SECONDS

        run.entry_sending = True         # stays set when this tick is cut short here
        ok = await self.spawn_executor(ex, ExecutorRequest(order_amount_quote=remaining_quote))
        run.entry_sending = False
        if not ok:
            await self._entry_refused(run, ex)
            return
        run.entry_wait_since = 0.0
        run.entry_exec_id = ex.id
        # Its digest must survive a crash: a resting entry nobody knows of fills
        # days later, with no stop.
        await self._save(run)

    def _refusal(self, ex) -> tuple[str, str]:
        """(kind, text) of the spawn that just returned False. Read it at once:
        the reason is kept per controller, not per plan."""
        reason = self.orchestrator.last_spawn_reason(self.id) or ""
        if reason == "controller_stopped":
            return "stopped", reason
        if reason.startswith("execute_throttled"):
            return "throttled", "Nado is limiting requests"
        if reason.startswith("executor_failed"):
            if ex.retries < ex.MAX_ATTEMPTS:     # given up without retrying: see Executor._guard
                return "unknown", "the outcome of the order is unknown. Check Portfolio before running it again"
            return "refused", "Nado did not accept the order: " + reason.split(":", 1)[1][:200]
        return "refused", "the risk engine refused the order (budget/limits)"

    async def _entry_refused(self, run: _PlanRun, ex) -> None:
        kind, text = self._refusal(ex)
        if kind in ("throttled", "stopped"):
            # Nothing reached the venue: place it on a later tick.
            now = time.time()
            run.entry_started = False
            run.dirty = True
            run.entry_wait_since = run.entry_wait_since or now
            if kind == "stopped" or now - run.entry_wait_since < ENTRY_WAIT_S:
                return
            text = "Nado kept limiting requests, so the order was not placed"
        await self._cut_entry(run, text)

    async def _cut_entry(self, run: _PlanRun, why: str, event: str = "entry_cut") -> None:
        """The entry ends early. What it filled is kept and guarded."""
        run.entry_done = True
        run.dirty = True
        if run.prior_base <= 0:
            await self._fail(run, why)
            return
        self._emit(event, run.plan, error=why, filled_base=str(run.prior_base))
        await self._entry_finished(run)

    async def _tick_entry(self, run: _PlanRun) -> None:
        plan = run.plan
        if run.entry_done and run.entry_exec_id is None:
            await self._entry_finished(run)
            return
        if run.entry_exec_id is None:
            if run.entry_started and (plan.algo != "twap" or run.entry_sending):
                # The tick that sent it was cut short, so it may be live.
                self._carry_lost_entry(run, self._state_dict(run))
                await self._cut_entry(run, SEND_CUT)
                return
            # recovered remainder (or spawn pending): need a mid to size it
            if not await self._entries_allowed(run):
                run.phase = PH_SUSPENDED
                run.halted = bool(self.loss_halt)
                run.dirty = True
                return
            mid = await self._mid(plan.venue_pair())
            if mid is None:
                return
            await self._spawn_entry(run, mid)
            return

        ex = self.orchestrator.get(run.entry_exec_id)
        if ex is None:
            run.entry_exec_id = None
            return

        # A loss limit was hit: whatever could still open exposure comes off the venue
        # and waits. A perp order that turns out to close a position comes off too and
        # goes straight back as reduce-only. (A market entry has already filled.)
        live = not ex.is_terminated or bool(_live_orders(ex))
        if self.loss_halt and live and plan.algo != "market":
            was_reducing = run.reduces
            if not await self._entry_reduces(run) or (run.reduces and not was_reducing):
                await self._halt_entry(run, ex)
                return

        # Spot market closed mid-run: suspend (cancel resting, keep fills).
        if run.suspending or (
            not ex.is_terminated and plan.algo == "twap" and not await self._market_open(plan)
        ):
            run.suspending = True
            if not await self._pull(ex):
                self._unsettled(run)     # its slice may still fill
                return
            run.suspending = False
            run.unsettled_since = 0.0
            self._absorb_entry(run, ex)
            run.phase = PH_SUSPENDED
            run.halted = False
            run.dirty = True
            self._emit("entry_suspended", plan, reason="market closed")
            return

        expired = bool(run.deadline_ts and time.time() > run.deadline_ts)  # limit entries only
        if not ex.is_terminated and not expired:
            if plan.algo == "market":
                self._unsettled(run)     # it rests nothing: only its fills are late
            self._notify_progress(run)
            run.dirty = True
            return

        # Expired, or ended by a failed poll: its order may still be live, and
        # the entry is over only when that order is.
        unread: List[NadoOrder] = []
        if not await self._pull(ex):
            self._unsettled(run)
            unread = _live_orders(ex)
            if (not unread or any(o.order_type is not OrderType.MARKET for o in unread)
                    or time.time() - run.unsettled_since < FILLS_WAIT_S):
                return
        run.unsettled_since = 0.0

        # Entry executor finished — absorb and move on.
        self._absorb_entry(run, ex)
        if unread or run.unread > 0:
            if run.prior_base <= 0:      # the runner's sweep goes on reading them
                run.carry += [_order_record(o, "entry") for o in unread]
            await self._cut_entry(run, FILLS_UNREAD, "entry_unread")
            return
        failure = str(getattr(ex, "failure", "") or "")
        if failure:
            await self._cut_entry(run, "Nado did not accept the order: " + failure[:200])
            return
        run.entry_done = True
        await self._entry_finished(run)

    @staticmethod
    def _absorb_entry(run: _PlanRun, ex) -> None:
        run.prior_base += _exec_filled_base(ex)
        run.prior_quote += _exec_filled_quote(ex)
        run.prior_fees += _exec_fees(ex)
        run.unread += _dec(getattr(ex, "unread", 0) or 0)
        run.entry_exec_id = None
        run.dirty = True

    def _notify_progress(self, run: _PlanRun) -> None:
        if run.plan.algo != "twap" or run.target_quote <= 0:
            return
        base, quote, _ = run.executor_totals(self.orchestrator)
        done = base / _dec(run.plan.size_base) if run.plan.size_base else quote / run.target_quote
        pct = int(float(done) * 100)
        for mark in _PROGRESS_MARKS:
            if pct >= mark and mark not in run.notified:
                run.notified.add(mark)
                self._emit("entry_progress", run.plan, pct=mark,
                           filled_base=str(base), filled_quote=str(quote))

    async def _tick_suspended(self, run: _PlanRun) -> None:
        if run.deadline_ts and time.time() > run.deadline_ts:
            run.entry_done = True             # a limit entry that expired while waiting
            run.dirty = True
            await self._entry_finished(run)
            return
        if await self._entries_allowed(run):
            run.phase = PH_ENTRY
            run.dirty = True
            self._emit("entry_unhalted" if run.halted else "entry_resumed", run.plan)
            run.halted = False

    async def _entry_finished(self, run: _PlanRun) -> None:
        plan = run.plan
        base, quote, fees = run.prior_base, run.prior_quote, run.prior_fees
        vwap = (quote / base) if base > 0 else Decimal(0)

        if base <= 0 and run.closed_base > 0:
            await self._complete(run)    # its close went through before a rebuild
            return
        if base <= 0:
            await self._fail(run, (
                "a loss limit held the entry until it expired"
                if self.loss_halt else "entry leg filled nothing"
            ))
            return

        if plan.exits and not plan.exits.is_empty():
            run.phase = PH_EXIT_WATCH
            run.watch_since = time.time()
            run.dirty = True
            self._emit("entry_filled", plan, filled_base=str(base), vwap=str(vwap),
                       fees=str(fees), exits_armed=True)
            return

        await self._complete(run)

    # -- exit watcher (uniform for spot sell-leg and perp reduce-only) -------------
    def _exit_levels(self, run: _PlanRun) -> Dict[str, Optional[Decimal]]:
        """Absolute TP/SL levels vs ACTUAL entry VWAP. For a buy entry TP is
        above and SL below; for a sell (short) entry, mirrored."""
        plan, ex = run.plan, run.plan.exits
        base, quote, _ = run.prior_base, run.prior_quote, run.prior_fees
        vwap = (quote / base) if base > 0 else Decimal(0)
        if ex is None or vwap <= 0:
            return {"tp": None, "sl": None, "trail_pct": None}
        is_long = plan.side == "buy"
        tp = sl = None
        if ex.tp_price is not None:
            tp = _dec(ex.tp_price)
        elif ex.tp_pct is not None:
            k = _dec(ex.tp_pct) / 100
            tp = vwap * (1 + k) if is_long else vwap * (1 - k)
        if ex.sl_price is not None:
            sl = _dec(ex.sl_price)
        elif ex.sl_pct is not None:
            k = _dec(ex.sl_pct) / 100
            sl = vwap * (1 - k) if is_long else vwap * (1 + k)
        trail = _dec(ex.trailing_pct) / 100 if ex.trailing_pct is not None else None
        return {"tp": tp, "sl": sl, "trail_pct": trail}

    async def _tick_exit_watch(self, run: _PlanRun) -> None:
        plan = run.plan
        if run.exit_reason:
            # Triggered already. A bounce does not call a stop back.
            await self._spawn_exit(run)
            return
        if await self._closed_elsewhere(run):
            return
        mid = await self._mid(plan.venue_pair())
        if mid is None:
            return
        levels = self._exit_levels(run)
        is_long = plan.side == "buy"
        reason = ""

        # stop-loss first: capital protection beats profit taking on a gap
        sl = levels["sl"]
        if sl is not None and ((is_long and mid <= sl) or (not is_long and mid >= sl)):
            reason = "stop_loss"

        trail = levels["trail_pct"]
        if not reason and trail is not None and plan.market == "perp":
            if is_long:
                run.hwm = mid if run.hwm is None or mid > run.hwm else run.hwm
                if mid <= run.hwm * (1 - trail):
                    reason = "trailing_stop"
            else:
                run.lwm = mid if run.lwm is None or mid < run.lwm else run.lwm
                if mid >= run.lwm * (1 + trail):
                    reason = "trailing_stop"
            run.dirty = True

        tp = levels["tp"]
        if not reason and tp is not None and ((is_long and mid >= tp) or (not is_long and mid <= tp)):
            reason = "take_profit"

        if not reason:
            return

        run.exit_reason = reason
        run.dirty = True
        self._emit("exit_triggered", plan, reason=reason, mid=str(mid))
        await self._spawn_exit(run)

    async def _held(self, run: _PlanRun) -> Optional[Decimal]:
        """What the venue holds on the plan's side (negative: the opposite side).
        ``None`` = could not be read, which is never "flat"."""
        try:
            held = await self.adapter.held_base(run.plan.venue_pair())
        except Exception:  # noqa: BLE001 - unknown
            logger.warning("desk[%s]: position read failed for %s",
                           self.user_id, run.plan.plan_id, exc_info=True)
            return None
        if held is None:
            return None
        return held if run.plan.side == "buy" else -held

    async def _part(self, run: _PlanRun, net: Optional[Decimal]) -> Optional[Decimal]:
        """What is left of the plan's lot while the account holds ``net`` on its side.
        ``None`` = cannot be told."""
        if net is None or run.plan.market != "perp" or not callable(self._others_base):
            return net
        pair = run.plan.venue_pair()
        try:
            others = await self._others_base(pair)
        except Exception:  # noqa: BLE001 - unknown
            logger.warning("desk[%s]: owners of %s unreadable", self.user_id, pair, exc_info=True)
            return None
        lot = self.adapter.lot_size(pair)
        run.shared = abs(others) > lot / 2
        if not run.shared:
            return net
        part = net - (others if run.plan.side == "buy" else -others)
        return (part / lot).to_integral_value() * lot if lot > 0 else part

    def _note_held(self, run: _PlanRun, held: Optional[Decimal]) -> Optional[bool]:
        """True = the plan's position is gone (two flat reads in a row), False = it is
        there, None = cannot tell yet."""
        if held is None:
            return None
        if held > 0 and held >= self.adapter.lot_size(run.plan.venue_pair()):
            run.seen_held, run.flat_reads = True, 0
            return False
        if not run.seen_held and time.time() - run.watch_since < HELD_LAG_S:
            return None                  # the read may trail our own entry
        now = time.time()
        run.flat_reads += 1
        run.flat_since = now if run.flat_reads == 1 else run.flat_since
        sure = run.flat_reads >= 2 and now - run.flat_since >= (SHARED_CONFIRM_S if run.shared else 0)
        return True if sure else None

    async def _closed_elsewhere(self, run: _PlanRun) -> bool:
        """End a perp plan whose position somebody else closed. Left armed, its
        stop would later close a position it does not own."""
        now = time.time()
        if run.plan.market != "perp" or now < run.next_held_ts:
            return False
        run.next_held_ts = now + HELD_POLL_S
        if not self._note_held(run, await self._part(run, await self._held(run))):
            if run.flat_reads:
                run.next_held_ts = now + HELD_CONFIRM_S
            return False
        await self._end(run, "cancelled", ENDED_ELSEWHERE, "position_closed")
        return True

    async def _exit_outcome(self, run: _PlanRun) -> bool:
        """A close was sent, but its reply was lost and there is no digest to ask
        the venue by. True once its effect is booked and the rest may be closed.
        Sending it again blind could sell what the user holds besides the plan:
        reduce-only does not tell the two apart."""
        before = run.exit_held if run.plan.market == "perp" else None
        if before is not None:
            held = await self._held(run)
            if held is None:
                self._exit_wait(run, "the position could not be read to see what the last close did")
                return False
            slack = self.adapter.lot_size(run.plan.venue_pair()) / 2
            gone = before - held
            if -slack <= gone <= run.exit_amount + slack:     # else others traded it too
                if gone >= run.exit_amount - slack:
                    gone = run.exit_amount
                elif before > run.exit_amount + slack and time.time() < run.exit_ts + EXIT_UNKNOWN_S:
                    # It may still land. (Without other holdings a second close is
                    # harmless, and a stop does not wait.)
                    self._exit_wait(run, "Nado has not confirmed what the last close did")
                    return False
                run.exit_sent = False
                gone = max(gone, Decimal(0))
                mid = await self._mid(run.plan.venue_pair())
                self._shrink(run, gone, gone * (mid or Decimal(0)))
                return True
        await self._fail(run, f"exit ({run.exit_reason}): sending the close was interrupted "
                              "and its outcome is unknown. Check Portfolio")
        return False

    async def _spawn_exit(self, run: _PlanRun) -> None:
        plan = run.plan
        if time.time() < run.next_exit_ts:
            return
        if run.exit_sent and not await self._exit_outcome(run):
            return
        amount = run.prior_base
        if amount <= 0 or not plan.product:
            await self._complete(run)
            return
        if not await self._market_open(plan):
            self._exit_wait(run, "the market is closed")
            return
        product = plan.venue_pair()
        # A spot close is clamped to the balance by the adapter, so that read is
        # needed here only once something was closed or refused.
        before: Optional[Decimal] = None
        if plan.market == "perp" or run.exit_tries or run.closed_base > 0:
            net = await self._held(run)
            part = await self._part(run, net)
            gone = self._note_held(run, part)
            if gone:
                if run.closed_base > 0:
                    await self._complete(run)
                else:
                    await self._end(run, "cancelled", ENDED_ELSEWHERE, "position_closed")
                return
            if run.flat_reads and (part is not None or (net is not None and run.shared)):
                return                   # flat once: the next ticks confirm it
            if net is not None and (gone is False or part is None):
                if net < self.adapter.lot_size(product) or net <= 0:
                    self._exit_netted(run, known=part is not None)
                    return
                amount, before = min(amount, net, net if part is None else part), net
        close_side = TradeType.SELL if plan.side == "buy" else TradeType.BUY
        cfg = OrderExecutorConfig(
            product, close_side, amount, ExecutionStrategy.MARKET,
            leverage=int(plan.leverage or 1) if plan.market == "perp" else 1,
            # CLOSE for spot too: the adapter then never grows the order to the
            # venue minimum and never sells more than the balance (it drops the
            # reduce-only flag, which spot does not know).
            position_action=PositionAction.CLOSE,
        )
        ex = OrderExecutor(cfg, user_id=self.user_id, controller_id=self.id,
                           adapter=self.adapter, inventory=self.inventory)
        notional = amount * (self._mid_cache.get(product) or Decimal(1))
        run.exit_sent, run.exit_amount, run.exit_held = True, amount, before
        run.exit_ts = time.time()
        await self._save(run)            # best effort: a stop never waits for the DB
        token = DESK_EXIT.set(True)
        try:
            ok = await self.spawn_executor(ex, ExecutorRequest(order_amount_quote=notional))
        finally:
            DESK_EXIT.reset(token)
        if not ok:
            await self._exit_refused(run, ex)
            return
        run.exit_wait_since = 0.0
        run.exit_tries = 0
        run.exit_exec_id = ex.id
        run.phase = PH_EXITING
        await self._save(run)

    def _exit_netted(self, run: _PlanRun, *, known: bool) -> None:
        """The account holds nothing on the plan's side to reduce. Unless it is known
        that others net it out, that is only a read to repeat."""
        if not known:
            self._exit_wait(run, "whose position is open there could not be read")
            return
        run.next_exit_ts = time.time() + NETTED_POLL_S
        if not run.told_netted:
            run.told_netted = True
            self._emit("exit_netted", run.plan, reason=run.exit_reason)

    async def _exit_refused(self, run: _PlanRun, ex) -> None:
        kind, text = self._refusal(ex)
        now = time.time()
        run.dirty = True
        if kind == "unknown":
            return                       # exit_sent stays: see _exit_outcome
        run.exit_sent = False
        if kind == "stopped":
            return
        if kind == "throttled":
            run.exit_wait_since = run.exit_wait_since or now
            if now - run.exit_wait_since >= EXIT_LATE_S and not run.told_late:
                run.told_late = True
                self._emit("exit_retry", run.plan, reason=run.exit_reason, error=text)
            return
        run.exit_tries += 1
        if run.exit_tries >= EXIT_MAX_TRIES:
            await self._fail(run, f"exit ({run.exit_reason}) could not be executed: {text}. "
                                  "Close manually from Portfolio")
            return
        self._exit_wait(run, text)

    def _exit_wait(self, run: _PlanRun, why: str) -> None:
        """Nothing was closed this time. Try again after a pause; the user hears of
        it once."""
        run.exit_delay = min(EXIT_BACKOFF_CAP_S, run.exit_delay * 2 or 5.0)
        run.next_exit_ts = time.time() + run.exit_delay
        if not run.told_late:
            run.told_late = True
            self._emit("exit_retry", run.plan, reason=run.exit_reason, error=why)

    @staticmethod
    def _shrink(run: _PlanRun, base: Decimal, proceeds: Decimal) -> None:
        """Book ``base`` as closed. The rest keeps the ENTRY vwap: taking close
        PROCEEDS off the entry COST would warp the TP/SL levels of what is left."""
        base = min(base, run.prior_base)
        cost = run.prior_quote / run.prior_base * base if run.prior_base > 0 else Decimal(0)
        run.prior_base -= base
        run.prior_quote -= cost
        run.closed_base += base
        run.closed_cost += cost
        run.exit_quote += proceeds
        run.dirty = True

    def _book_exit(self, run: _PlanRun, ex) -> bool:
        """Absorb a settled close. True when it closed everything that was left."""
        before = run.prior_base
        base = _exec_filled_base(ex)
        run.prior_fees += _exec_fees(ex)
        run.exit_exec_id = None
        run.exit_sent = False
        if base > 0:
            run.seen_held, run.flat_reads = True, 0
        self._shrink(run, base, _exec_filled_quote(ex))
        return base >= before * _dec("0.999")

    async def _tick_exiting(self, run: _PlanRun) -> None:
        ex = self.orchestrator.get(run.exit_exec_id) if run.exit_exec_id else None
        if ex is None:
            # restart lost the executor: re-arm the watch; it re-fires
            run.phase = PH_EXIT_WATCH
            run.exit_exec_id = None
            run.dirty = True
            return
        if not ex.is_terminated:
            return
        if not await self._pull(ex):
            self._unsettled(run)         # it may still fill: closing again now could sell twice
            return
        run.unsettled_since = 0.0
        if self._book_exit(run, ex):
            await self._complete(run)
            return
        run.phase = PH_EXIT_WATCH        # still triggered: the rest goes next tick
        closed = _exec_filled_base(ex)
        if closed <= 0:
            self._exit_wait(run, "the order found nothing to trade against")
            return
        run.exit_delay, run.told_late = 0.0, False
        self._emit("exit_partial", run.plan, closed_base=str(closed))

    # -- terminal -------------------------------------------------------------------
    async def _complete(self, run: _PlanRun) -> None:
        base = run.prior_base + run.closed_base
        quote = run.prior_quote + run.closed_cost
        vwap = (quote / base) if base > 0 else Decimal(0)
        summary: Dict[str, Any] = {
            "filled_base": str(base), "filled_quote": str(quote),
            "vwap": str(vwap), "fees": str(run.prior_fees),
        }
        if run.exit_reason:
            summary["exit_reason"] = run.exit_reason
        if run.closed_base > 0:
            summary["exit_quote"] = str(run.exit_quote)
        await self._end(run, "completed", None, "plan_completed", **summary)

    async def _fail(self, run: _PlanRun, error: str) -> None:
        await self._end(run, "failed", error, "plan_failed", error=error)

    async def _end(self, run: _PlanRun, status: str, note: Optional[str],
                   etype: str, **extra: Any) -> None:
        """The plan is over. From here on only its status is written: it is never
        traded again, also when that write fails or the session is rebuilt."""
        run.final = (status, note)
        run.phase = PH_FINISHING
        run.dirty = True
        self._emit(etype, run.plan, **extra)
        await self._write_final(run)

    async def _write_final(self, run: _PlanRun) -> None:
        assert run.final is not None
        status, error = run.final
        plan_id = run.plan.plan_id
        # A terminal row's ``open_orders`` are cancelled by the runner's sweep, so
        # it must not list an order that is over.
        if self._open_orders(run) != run.saved_orders and not await self._save(run):
            return
        try:
            await self._finish(plan_id, status, error)
        except Exception:  # noqa: BLE001 - the run stays, and only this write is retried
            logger.warning("desk[%s]: finish(%s) failed for %s",
                           self.user_id, status, plan_id, exc_info=True)
            run.dirty = True
            return
        self._runs.pop(plan_id, None)
