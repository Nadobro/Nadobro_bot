"""Delta Neutral controller — buy spot (long leg) + leverage-short the perp
(short leg) on the same underlying, hold the hedged pair for a configured
duration, then exit BOTH legs together so one side is never left exposed. The
strategy farms spot+perp volume and collects funding while staying delta
neutral, and can repeat for ``cycles`` rounds.

Lifecycle (driven by on_start + on_tick):

  OPENING  on_start opens both legs atomically (long first; short sized off the
           long's filled base × hedge_ratio so the legs match in BASE terms
           regardless of the spot/perp mid gap). If the short fails to spawn the
           long is rolled back — never carry an unhedged leg.
  HOLDING  hold until ``hold_seconds`` (the user's "Hold") elapses, then close
           BOTH legs — the hold is the PLANNED close time and is never exceeded.
           Each tick a drift gate flattens both legs early if the hedge breaks
           beyond ``max_drift_pct`` (safety), and — when ``funding_exit_enabled``
           — a confirmed funding flip closes BOTH legs EARLY (debounced) so the
           short stops paying funding. Funding rate + accrued earned are polled
           here (throttled) so the dashboard reflects them in real time.
  CLOSING  reduce-only MARKET closes fired on BOTH legs concurrently (same tick
           ⇒ same minute). Wait until both terminate.
  WAITING  pause ``cycle_gap_seconds`` between cycles.
  DONE     all cycles complete (or a drift break aborted further cycles).

Margin: the short leg trades the perp; Nado RWA perps are isolated-only, so the
adapter posts isolated margin for it automatically (see engine/adapter/nado.py
+ services/margin.py). The short is strictly 1x by design (margin = full
notional), so liquidation risk on the hedge is minimal.

Implemented in Phase 4; hardened for production in engine-v2.
"""
from __future__ import annotations

import asyncio
import logging
import time
from decimal import Decimal
from enum import Enum
import inspect
from typing import Dict, Optional

from src.nadobro.engine.controllers.controller_base import Controller
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.executors.order_executor import OrderExecutor, OrderExecutorConfig
from src.nadobro.engine.executors.position_executor import PositionExecutor, PositionExecutorConfig
from src.nadobro.engine.risk import ExecutorRequest
from src.nadobro.engine.types import (
    CloseType,
    ExecutionStrategy,
    PositionAction,
    TradeType,
    TripleBarrierConfig,
    _dec,
)

logger = logging.getLogger(__name__)


def _int_cfg(value: object, default: int) -> int:
    """Coerce a config value to int, defaulting only when it's missing (None) —
    NOT when it's a legitimate 0. Keeps hold_seconds=0 ("close immediately")
    distinct from "unset"."""
    if value is None:
        return default
    try:
        return int(value)  # type: ignore[call-overload]  # cfg values are int/float/str
    except (TypeError, ValueError):
        return default


# An open that could not read what the account holds tries again this much later,
# and tells the user on the third try in a row.
_OPEN_RETRY_SECONDS = 15.0
_OPEN_UNREAD_NOTIFY_AFTER = 3


class DNPhase(Enum):
    OPENING = "OPENING"
    HOLDING = "HOLDING"
    CLOSING = "CLOSING"
    WAITING = "WAITING"
    DONE = "DONE"


class DeltaNeutralController(Controller):
    resumes_interrupted_start = True

    def __init__(self, **kwargs: object) -> None:
        super().__init__(name="delta_neutral", **kwargs)  # type: ignore[arg-type]
        self.long_pair = str(self.cfg("trading_pair_long"))
        self.short_pair = str(self.cfg("trading_pair_short"))
        self.hedge_ratio = _dec(self.cfg("hedge_ratio", "1"))
        self.leg_amount_quote = _dec(self.cfg("leg_amount_quote", "50"))
        self._read_run_terms()
        # Strictly 1x short by design; surfaced so the perp leg's executor and
        # the adapter size isolated margin = full notional.
        self.leverage = max(1, _int_cfg(self.cfg("leverage"), 1))

        self.long_id: Optional[str] = None
        self.short_id: Optional[str] = None
        self.hedge_broken = False

        self.phase = DNPhase.OPENING
        # DN-CYCLES fix: the controller is rebuilt from scratch on a process
        # restart / worker handoff / FAILED-recovery, and its phase/cycle counter
        # live only in memory — so each rebuild reset cycles_completed to 0 and
        # ran the whole cycle count again, never honoring the configured number
        # of cycles. The engine persists progress to engine_controller_state;
        # run_engine_cycle injects it as ``restore_cycles_completed`` /
        # ``restore_funding_usd`` so a rebuilt controller resumes the count
        # instead of restarting it. Defaults to a clean start (0) for a fresh run.
        self.cycles_completed = max(0, _int_cfg(self.cfg("restore_cycles_completed"), 0))
        self.opened_at: Optional[float] = None      # hold-clock start (both legs open)
        self.wait_until: Optional[float] = None      # WAITING → OPENING gate
        self._abort_cycles = False                   # set on a drift break
        self._funding_flipped = False                # ... because funding turned unfavorable
        self.entry_funding_rate: Optional[Decimal] = None
        self.last_close_type: Optional[CloseType] = None
        # Funding accounting over the whole run (received-positive quote). The
        # short collects funding while the hedge is open; we poll the indexer
        # funding feed via the adapter and accumulate it for the PnL card.
        self.first_cycle_open_ts: Optional[float] = None
        self.cumulative_funding: Decimal = _dec(self.cfg("restore_funding_usd", "0") or "0")
        self._funding_before = self._funding_reported = self.cumulative_funding

        # Last observed perp funding rate + consecutive-unfavorable debounce,
        # surfaced for status/telemetry (dn_last_funding_rate / dn_unfavorable_count).
        self.last_funding_rate: Optional[Decimal] = None
        self.funding_unfavorable_count = 0
        self._last_funding_poll_ts: Optional[float] = None

        # Execution hardening (2026-06): one leg live while the other hangs is
        # the worst failure a "neutral" strategy can have. CLOSING re-issues
        # stops every tick (on_stop is idempotent), alerts once past the
        # deadline, and the cycle only counts as complete after the INVENTORY
        # confirms both pairs are flat — residue is swept with reduce-only
        # MARKET orders before anything else may happen.
        self.close_deadline_seconds = max(30, _int_cfg(self.cfg("close_deadline_seconds"), 180))
        self._close_deadline: Optional[float] = None
        self._close_stuck_notified = False
        self._residual_ids: list[str] = []
        self._residual_attempts = 0
        self._residual_alerted = False
        # False only while a CLOSING pass that never opened anything is in flight.
        self._cycle_counts = True
        # Opens in a row put off because the account could not be read.
        self._open_unread = 0
        # User-facing execution events, drained by engine_runtime each tick
        # (same transport as the regime gate's pause/resume notifications).
        self._dn_events: list[dict] = []

    # -- run terms ---------------------------------------------------------
    # How long, how often and when to get out. Never the leg size or hedge ratio.
    _RUN_TERM_KEYS = (
        "max_drift_pct", "hold_seconds", "max_hold_seconds", "cycles", "cycle_gap_seconds",
        "funding_exit_enabled", "funding_flip_threshold", "funding_flip_confirmations",
        "funding_poll_seconds",
    )

    def _read_run_terms(self) -> None:
        self.max_drift_pct = _dec(self.cfg("max_drift_pct", "0.05"))
        # Hold the hedged pair this long before closing both legs. Default 1h;
        # the engine_runtime mapping clamps the user setting to [60s, 24h]. Note
        # we only default on None — hold_seconds=0 is a valid "close immediately"
        # value (used in tests), so a falsy-zero `or` fallback would be wrong.
        self.hold_seconds = max(0, _int_cfg(self.cfg("hold_seconds"), 3600))
        # Volume farming: repeat open→hold→close this many times.
        self.total_cycles = max(1, _int_cfg(self.cfg("cycles"), 1))
        self.cycle_gap_seconds = max(0, _int_cfg(self.cfg("cycle_gap_seconds"), 30))
        # Hold + funding-flip exit (engine-v2): ``hold_seconds`` is the PLANNED
        # CLOSE time (the user's "Hold"). The hedge closes when it elapses and is
        # NEVER held past it. A confirmed funding flip closes BOTH legs EARLY
        # (debounced) so the short stops paying funding; the user can also close
        # manually any time, and the drift / dead-leg gates fire earlier still.
        #   - funding_exit_enabled=False simply disables the early funding exit;
        #     the hedge still closes at hold_seconds.
        #   - the short earns funding while rate > flip_threshold; "flip" =
        #     rate <= flip_threshold for funding_flip_confirmations polls in a row.
        # ``min_hold_seconds`` is retained only as the max_hold floor (so a
        # configured max cap can never be shorter than the hold itself).
        self.min_hold_seconds = self.hold_seconds
        _max_hold = max(0, _int_cfg(self.cfg("max_hold_seconds"), 86400))
        self.max_hold_seconds = max(_max_hold, self.min_hold_seconds) if _max_hold > 0 else 0
        self.funding_exit_enabled = bool(self.cfg("funding_exit_enabled", True))
        self.funding_flip_threshold = _dec(self.cfg("funding_flip_threshold", "0"))
        self.funding_flip_confirmations = max(1, _int_cfg(self.cfg("funding_flip_confirmations"), 2))
        self.funding_poll_seconds = max(0, _int_cfg(self.cfg("funding_poll_seconds"), 60))

    def update_run_terms(self, configs: Dict[str, object]) -> None:
        """Take the user's edits during a run (config-vol-dn-midrun-edits-ignored)."""
        fresh = {k: configs[k] for k in self._RUN_TERM_KEYS if k in configs}
        if any(self.configs.get(k) != v for k, v in fresh.items()):
            self.configs.update(fresh)
            self._read_run_terms()

    # -- helpers ----------------------------------------------------------
    def _emit_dn(self, kind: str, detail: str = "") -> None:
        self._dn_events.append({"kind": kind, "detail": str(detail)[:200]})

    def consume_dn_events(self) -> list:
        events, self._dn_events = self._dn_events, []
        return events

    def _net_base(self, pair: str) -> Decimal:
        if self.inventory is None:
            return Decimal(0)
        return self.inventory.get(self.user_id, pair, self.id).net_amount_base

    async def _account_net_base(self, pair: str) -> Optional[Decimal]:
        """Exposure on ``pair`` for the ADMISSION decision (may I open?).

        Venue truth, or ``None`` when it could not be read. The book is no stand-in
        for a failed read: every (re)build clears it, so it says "flat" exactly when
        a hedge was left behind (unknownoutcomesiblings-11). It does answer for a
        coin the venue answered about and does not list. NO attribution cap:
        refusing to open is always safe.
        """
        try:
            venue = await self.adapter.held_base(pair)
        except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(unknown -> the open waits)
            logger.warning("delta_neutral: held_base failed on %s: %s", pair, exc)
            return None
        if venue is None:
            return self._net_base(pair) if self.adapter.balance_not_listed(pair) else None
        return _dec(venue)

    async def _sweepable_net_base(self, pair: str) -> tuple[Decimal, Decimal]:
        """``(sweepable, unattributable)`` base on ``pair`` for the SWEEP.

        AUDIT round 4 — this replaces a rule that was worse than the bug it fixed.
        The previous version returned ``max(|venue|, |book|)`` capped at the
        controller's GROSS buys, which produced two catastrophic behaviours:

        * AN UNBOUNDED OSCILLATOR. The sweep's own fills are written back into the
          same inventory the rule reads, so every sweep flipped which side was
          larger: sell -> venue flat / book net-short -> next tick trusts the book
          and BUYS the same size back -> venue non-flat -> sell again. Probed at 12
          ticks / 14 taker orders with the phase pinned in CLOSING and the cycle
          never completing — roughly $90-300/day of pure fee burn, forever.
        * SELLING THE USER'S OWN COINS. ``buy_amount_base`` is CUMULATIVE gross
          buys, so after a clean round trip the book nets 0 while the cap still
          equals a whole leg — any kBTC the user held for their own reasons was
          claimed as DN residue and market-sold. Each sweep BUY then raised the
          cap further, so it self-inflated.

        The rule now: never take a max (that is what oscillated), and never sell
        more than this controller's own NET un-sold base. Venue exposure beyond
        that is returned separately as ``unattributable`` — we ALERT the user and
        leave it alone rather than trading coins we cannot prove are ours.
        """
        book = self._net_base(pair)
        try:
            venue_raw = await self.adapter.held_base(pair)
        except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(book-only sweep; the alert path still covers a bad read)
            logger.warning("delta_neutral: held_base failed on %s: %s", pair, exc)
            return book, Decimal(0)
        if venue_raw is None:
            return book, Decimal(0)
        venue = _dec(venue_raw)
        if venue == 0:
            return Decimal(0), Decimal(0)

        # NET base this controller is accountable for, on BOTH legs.
        # DN-SWEEP-CLOSES-USER-PERP (2026-12-23): the perp leg used to return the
        # whole venue position ("it nets out on the venue"), so a start over a
        # user's own -2 short swept all of it with a reduce-only BUY. The perp is
        # capped at this session's own net short exactly as the spot is capped at
        # its own net buys, and only on the side the session is actually on.

        # DN-ATTRIBUTION: prefer the PERSISTED per-session fills. The in-memory
        # hold is not a reliable answer to "what did this session buy?" —
        # EngineRuntime.start clears it for the controller id on every build, so a
        # rebuilt controller saw 0 and declared a stranded leg FLAT; and in prod
        # session 167 it recorded net-flat while the venue held ~$99 of spot. The
        # trades_<network> rows for that session correctly show 0.0031 bought vs
        # 0.00155 sold, so this can close a genuine orphan while still never
        # reaching a balance the session did not buy.
        owned_signed: Optional[Decimal] = None
        provider = self.cfg("session_fill_provider")
        if callable(provider):
            try:
                result = provider(pair)
                if inspect.isawaitable(result):
                    result = await result
                if result is not None:
                    owned_signed = _dec(result)
            except Exception as exc:  # noqa: BLE001  # policy: degrade-ok(fall back to the in-memory book below)
                logger.warning(
                    "delta_neutral: session-fill attribution failed on %s: %s", pair, exc,
                )
        if owned_signed is None:
            if self.inventory is None:
                return venue, Decimal(0)
            hold = self.inventory.get(self.user_id, pair, self.id)
            owned_signed = (_dec(getattr(hold, "buy_amount_base", 0) or 0)
                            - _dec(getattr(hold, "sell_amount_base", 0) or 0))
        if owned_signed == 0 or (owned_signed > 0) != (venue > 0):
            # Nothing of ours there, or the account sits on the OTHER side (the
            # session's leg is netted inside the user's own position): a
            # reduce-only order would trade the user's position, not ours.
            return Decimal(0), venue
        owned = abs(owned_signed)
        if abs(venue) <= owned:
            return venue, Decimal(0)
        sign = Decimal(1) if venue > 0 else Decimal(-1)
        return sign * owned, sign * (abs(venue) - owned)

    async def _safe_stop(self, executor_id: Optional[str], close_type: CloseType) -> bool:
        """Stop a leg without letting a venue hiccup strand the OTHER leg.
        on_stop is idempotent, so callers may retry every tick until the
        executor terminates."""
        if not executor_id:
            return True
        try:
            await self.orchestrator.stop(executor_id, close_type)
            ex = self._ex(executor_id)
            return ex is None or ex.is_terminated
        except Exception as exc:  # noqa: BLE001 - never propagate past a leg stop
            logger.warning(
                "delta_neutral: stop failed for leg %s (will retry): %s",
                executor_id, exc,
            )
            return False

    def _barriers(self) -> TripleBarrierConfig:
        b = self.cfg("barriers")
        return b if isinstance(b, TripleBarrierConfig) else TripleBarrierConfig()

    def _ex(self, executor_id: Optional[str]) -> Optional[Executor]:
        return self.orchestrator.get(executor_id) if executor_id else None

    def _entry_base(self, executor_id: Optional[str]) -> Decimal:
        ex = self._ex(executor_id)
        return _dec(getattr(ex, "entry_base", Decimal(0)) or 0)

    def _spawn_reason(self) -> str:
        """Why the most recent leg spawn was refused (e.g.
        ``risk:max_single_order_quote``), so on_start failures carry a cause the
        runtime can surface to the user instead of a silent 'LIVE / 0 orders'."""
        try:
            return self.orchestrator.last_spawn_reason(self.id) or "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"

    async def _spawn_leg(self, pair: str, side: TradeType, amount_base: Decimal) -> Optional[str]:
        """Spawn one leg as a MARKET PositionExecutor for ``amount_base``. The
        risk request is sized from the leg's own mid so the Risk Engine sees the
        true per-leg notional."""
        if amount_base <= 0:
            logger.warning(
                "delta_neutral: %s leg NOT spawned on %s — amount_base=%s <= 0",
                side.name, pair, amount_base,
            )
            return None
        try:
            mid = await self.adapter.mid_price(pair)
            amount_quote = amount_base * mid
            oc = OrderExecutorConfig(
                pair, side, amount_base, ExecutionStrategy.MARKET, leverage=self.leverage
            )
            ex = PositionExecutor(
                PositionExecutorConfig(order_config=oc, barriers=self._barriers()),
                user_id=self.user_id, controller_id=self.id, adapter=self.adapter,
                inventory=self.inventory,
            )
            # Ours from here on: a cycle timeout can cut the spawn short with the
            # order at the venue. The orchestrator then finishes it, and _tick_opening
            # finds the leg by this id.
            ex.finish_when_interrupted = True
            if side is TradeType.BUY:
                self.long_id = ex.id
            else:
                self.short_id = ex.id
            ok = await self.spawn_executor(
                ex, ExecutorRequest(order_amount_quote=amount_quote, position_size_quote=amount_quote)
            )
            if not ok:
                # Surface WHY (risk gate reason / kill switch) — a silent None
                # here was the hidden cause of a leg never placing.
                logger.warning(
                    "delta_neutral: %s leg spawn REFUSED on %s amount_base=%s "
                    "amount_quote=%s mid=%s reason=%s",
                    side.name, pair, amount_base, amount_quote, mid, self._spawn_reason(),
                )
                return None
            return ex.id
        except Exception as exc:  # noqa: BLE001 - caller's rollback MUST run
            # Raising here used to skip _open_cycle's long-leg rollback and
            # leave the user naked-long. Spawn failures are returned, never
            # thrown — the pairing logic owns the recovery.
            logger.warning("delta_neutral: %s leg spawn failed on %s: %s", side.name, pair, exc)
            return None

    async def _open_cycle(self) -> None:
        """Open both legs atomically. Long first; short sized off the long's
        filled base so the legs match in BASE terms (BUG-DN-3 fix — the prior
        per-leg quote/mid sizing let the spot and perp legs diverge enough to
        trip the drift gate on the first tick). Rolls the long back if the short
        can't spawn."""
        # DN-DOUBLE-OPEN (prod session 167, 2026-07-28): a hedged strategy must
        # NEVER stack a second pair on top of a live one. Two concurrent
        # on_start calls (eager kickoff racing the scheduled cycle) each ran
        # _open_cycle; the second overwrote long_id/short_id and orphaned the
        # first pair's legs, leaving the user holding unhedged spot.
        # The engine-level fix is the per-user cycle lock in
        # engine_runtime.run_engine_cycle; this is the invariant that must hold
        # even if a duplicate start arrives by any other route (worker handoff,
        # FAILED-recovery rebuild, restart). Refuse to open onto a non-flat
        # book — go CLOSING so the residual sweep flattens what is there first.
        # ORDER MATTERS (audit round 3). A LIVE hedge is non-flat BY DEFINITION,
        # so the venue check below always tripped first and MARKET-flattened a
        # perfectly healthy pair on any duplicate start — turning the original
        # double-open into a healthy-hedge teardown seconds after entry. The
        # live-leg case must be a pure no-op, and it must restore HOLDING:
        # _tick_waiting sets phase=OPENING before calling, and on_tick handles
        # neither OPENING nor DONE, so a bare return would strand the controller.
        for _leg_id in (self.long_id, self.short_id):
            _live = self._ex(_leg_id)
            if _live is not None and not _live.is_terminated:
                logger.warning(
                    "delta_neutral: duplicate open ignored — leg %s is still live; "
                    "the existing hedge is left ALONE (controller=%s)",
                    _leg_id, self.id,
                )
                self.phase = DNPhase.HOLDING
                return

        # Venue truth, not inventory: a leg stranded by an earlier run shows up
        # in the balance/position feed even when the controller's book says flat.
        # SAME FLATNESS RULE AS THE SWEEP (audit round 4). This used to refuse on
        # any `!= 0` while _residuals_flat ignores anything under
        # max($1, 0.2% of the leg) — so sub-dust the sweep would never act on made
        # DN refuse to open, go CLOSING, read flat, return to WAITING and refuse
        # again: a WAITING<->CLOSING spin on a fraction of a cent.
        _existing = {}
        _unread = []
        _tol = self._residual_tolerance_quote()
        for _p in (self.long_pair, self.short_pair):
            _n = await self._account_net_base(_p)
            if _n is None:
                _unread.append(_p)
                continue
            if _n == 0:
                continue
            try:
                _mid = await self.adapter.mid_price(_p)
            except Exception:  # noqa: BLE001  # policy: degrade-ok(unpriceable -> treat as material and refuse, the safe side)
                _existing[_p] = _n
                continue
            if abs(_n) * _mid > _tol:
                _existing[_p] = _n
        if _existing:
            logger.warning(
                "delta_neutral: refusing to open a second pair — the account is "
                "already non-flat (%s). Flattening the residue first "
                "(controller=%s)",
                ", ".join(f"{p} {n}" for p, n in _existing.items()), self.id,
            )
            self._emit_dn(
                "duplicate_open_blocked",
                "a hedge was already open; flattening leftover exposure instead "
                "of stacking a second position",
            )
            # A refused open never traded, so it must not count as a completed
            # cycle — _tick_closing increments unconditionally, which at the
            # default cycles=1 ended the whole run without ever hedging.
            self._cycle_counts = False
            await self._close_both_now(CloseType.EARLY_STOP)
            return
        if _unread:
            self._wait_for_a_readable_account(_unread)
            return
        self._open_unread = 0
        self.hedge_broken = False
        self.opened_at = None

        long_base = self.leg_amount_quote / await self.adapter.mid_price(self.long_pair)
        self.long_id = await self._spawn_leg(self.long_pair, TradeType.BUY, long_base)
        if self.long_id is None:
            raise RuntimeError(f"delta_neutral: long leg failed to spawn ({self._spawn_reason()})")

        # Base-match the short to what the long actually filled. Fall back to a
        # quote-matched estimate only if the long fill isn't known yet (async
        # fill) — the drift gate then reconciles any residual.
        filled_long = self._entry_base(self.long_id)
        if filled_long > 0:
            short_base = filled_long * self.hedge_ratio
        else:
            short_mid = await self.adapter.mid_price(self.short_pair)
            short_base = (self.leg_amount_quote * self.hedge_ratio) / short_mid

        self.short_id = await self._spawn_leg(self.short_pair, TradeType.SELL, short_base)
        if self.short_id is None:
            # Roll back the long leg so we don't carry unhedged exposure.
            # The rollback runs through the hardened CLOSING machinery:
            # retried stops every tick, a stuck-alert deadline, and an
            # inventory-verified residual sweep — a single throttled cancel
            # must never strand the long.
            self._emit_dn(
                "leg_rollback",
                f"short leg failed to open on {self.short_pair}; rolling back the long",
            )
            self._abort_cycles = True
            await self._close_both_now(CloseType.EARLY_STOP)
            return

        # If the short underfilled, trim the long so the hedge is balanced from
        # the start rather than waiting for the drift gate to react.
        await self._rebalance_after_open()
        await self._hold()

    async def _hold(self) -> None:
        """Both legs are open: start the hold."""
        now = time.time()
        self.opened_at = now
        if self.first_cycle_open_ts is None:
            self.first_cycle_open_ts = now
        self.entry_funding_rate = await self._read_funding_rate()
        # Reset the funding-flip debounce per cycle; seed last_funding_rate with
        # the entry reading so status shows it immediately.
        self.last_funding_rate = self.entry_funding_rate
        self.funding_unfavorable_count = 0
        self._last_funding_poll_ts = None
        self._cycle_counts = True
        self.phase = DNPhase.HOLDING

    async def _tick_opening(self) -> None:
        """An open that a cycle timeout cut short. Its orders have been seen through
        by the orchestrator: go on from the legs that are there."""
        legs = [self._ex(self.long_id), self._ex(self.short_id)]
        if all(ex is not None and not ex.is_terminated for ex in legs):
            await self._hold()               # an uneven fill is the drift gate's
            return
        if any(ex is not None and (not ex.is_terminated or _dec(getattr(ex, "entry_base", 0) or 0) > 0)
               for ex in legs):
            self._emit_dn("leg_rollback", "the open was cut short with one leg in place")
            self._abort_cycles = True
            await self._close_both_now(CloseType.EARLY_STOP)
            return
        logger.warning("delta_neutral: the open was cut short before any leg was in place; "
                       "trying again (controller=%s)", self.id)
        self.long_id = self.short_id = None
        self.wait_until = time.time() + _OPEN_RETRY_SECONDS
        self.phase = DNPhase.WAITING

    def _wait_for_a_readable_account(self, pairs: list[str]) -> None:
        """Put the open off: what the account holds on ``pairs`` is unknown, and a
        hedge opened now could sit on top of one already there. Nothing traded, so no
        cycle counts and the run stays up."""
        self._open_unread += 1
        logger.warning(
            "delta_neutral: open put off — could not read %s (try %s, controller=%s)",
            ", ".join(pairs), self._open_unread, self.id,
        )
        if self._open_unread == _OPEN_UNREAD_NOTIFY_AFTER:
            self._emit_dn("open_waiting", ", ".join(pairs))
        self.wait_until = time.time() + _OPEN_RETRY_SECONDS
        self.phase = DNPhase.WAITING

    async def _rebalance_after_open(self) -> None:
        """Trim the over-hedged long leg when the short underfilled, so the legs
        match in base terms. Only acts on a material imbalance (>0.5% of the
        long); smaller residuals are left to the drift gate. Best-effort — a
        failed trim never aborts the cycle (the drift gate remains the backstop)."""
        if self.hedge_ratio <= 0:
            return
        short_filled = self._entry_base(self.short_id)
        long_filled = self._entry_base(self.long_id)
        if short_filled <= 0 or long_filled <= 0:
            return
        desired_long = short_filled / self.hedge_ratio
        excess = long_filled - desired_long
        if excess <= long_filled * Decimal("0.005"):
            return
        long_ex = self._ex(self.long_id)
        reduce = getattr(long_ex, "reduce_position", None)
        if reduce is None:
            return
        try:
            reduced = await reduce(excess)
        except Exception:  # noqa: BLE001 - trim is best-effort
            logger.warning("delta_neutral: long-trim failed", exc_info=True)
            return
        if reduced and reduced > 0:
            logger.info(
                "delta_neutral: short underfilled — trimmed long by %s "
                "(long=%s short=%s ratio=%s)",
                reduced, long_filled, short_filled, self.hedge_ratio,
            )

    async def refresh_funding(self) -> Decimal:
        """Poll the indexer funding feed (via the adapter) for net funding
        received since the run's first leg opened, update the cumulative total,
        and return the delta since the previous poll. Best-effort: funding is
        indexed with a lag, so a poll may return 0 until the venue settles it."""
        if self.first_cycle_open_ts is None:
            return Decimal(0)
        try:
            total = await self.adapter.funding_since(self.short_pair, self.first_cycle_open_ts)
        except Exception:  # noqa: BLE001 - funding read is non-critical
            return Decimal(0)
        # The feed is read from this controller's first open; what an earlier one of the
        # same run received is on top of it.
        total += self._funding_before
        delta = total - self._funding_reported
        self._funding_reported = total
        self.cumulative_funding = total
        return delta

    @property
    def funding_quote(self) -> Decimal:
        """Net funding received so far this run (positive = earned)."""
        return self.cumulative_funding

    @property
    def completed(self) -> bool:
        """True once the run is finished — all configured cycles closed, or an
        early abort (drift break / dead leg / funding flip). The runtime reads
        this (``result["done"]``) to finalize the session and tear the engine
        down; without it a finished DN run idled 'running' forever in DONE."""
        return self.phase is DNPhase.DONE

    @property
    def stop_reason(self) -> str:
        """Why the run ended, for the completion notification."""
        if self.hedge_broken:
            return "hedge_broken"
        if self._funding_flipped:
            return "funding_flip"
        if self._abort_cycles:
            return "stopped_early"
        return "cycles_complete"

    async def _read_funding_rate(self) -> Optional[Decimal]:
        """Best-effort funding-rate snapshot for the perp leg (informational —
        the short earns funding when this is positive). Never breaks a cycle."""
        try:
            return await self.adapter.funding_rate(self.short_pair)
        except Exception:  # noqa: BLE001 - funding read is non-critical
            return None

    async def _poll_funding_and_check_flip(self) -> bool:
        """Throttled indexer funding poll during HOLDING.

        Refreshes the accrued funding EARNED (cumulative_funding) and the live
        RATE (last_funding_rate) so the dashboard updates in real time instead
        of staying at $0 / 0.0 until the hedge closes. Returns True iff
        funding-exit is enabled AND the rate has been unfavorable for the short
        for ``funding_flip_confirmations`` consecutive polls (the early-exit
        signal — the caller closes both legs).

        Conservative: a failed or lagged rate read (None) is treated as 'no
        signal' and never forces a close, so a venue hiccup can't unwind a
        still-favorable hedge."""
        now = time.time()
        if (
            self.funding_poll_seconds > 0
            and self._last_funding_poll_ts is not None
            and (now - self._last_funding_poll_ts) < self.funding_poll_seconds
        ):
            return False
        self._last_funding_poll_ts = now
        # Accrued funding earned → dashboard (refreshed regardless of the flip
        # exit so /status is live even when funding-exit is disabled).
        await self.refresh_funding()
        rate = await self._read_funding_rate()
        if rate is None:
            return False  # no signal — leave the debounce counter untouched
        self.last_funding_rate = rate
        if not self.funding_exit_enabled:
            return False
        if rate > self.funding_flip_threshold:
            # Still favorable for the short — reset the debounce.
            self.funding_unfavorable_count = 0
            return False
        self.funding_unfavorable_count += 1
        return self.funding_unfavorable_count >= self.funding_flip_confirmations

    async def _leg_value(self, pair: str) -> Decimal:
        if self.inventory is None:
            return Decimal(0)
        mid = await self.adapter.mid_price(pair)
        hold = self.inventory.get(self.user_id, pair, self.id)
        return abs(hold.net_amount_base) * mid

    async def _close_both_now(self, close_type: CloseType) -> None:
        """Fire reduce-only MARKET closes on BOTH legs concurrently so they exit
        within the same tick (⇒ same minute) — one side is never left exposed.
        Closes may not fill synchronously on a live venue; the CLOSING phase
        re-issues the stop for any leg still alive on every tick (on_stop is
        idempotent) and alerts once if the close exceeds the deadline. The old
        version fired each stop exactly once and DISCARDED the results
        (gather(return_exceptions=True)) — a throttled cancel on one leg left
        it open with no retry and no signal."""
        self.last_close_type = close_type
        # First, so that a cycle timeout between the two stops leaves CLOSING to
        # finish them.
        self.phase = DNPhase.CLOSING
        self._close_deadline = time.time() + self.close_deadline_seconds
        self._close_stuck_notified = False
        self._residual_ids = []
        self._residual_attempts = 0
        self._residual_alerted = False
        for eid in (self.long_id, self.short_id):
            await self._safe_stop(eid, close_type)

    def _both_legs_terminated(self) -> bool:
        for eid in (self.long_id, self.short_id):
            ex = self._ex(eid)
            if ex is not None and not ex.is_terminated:
                return False
        return True

    def _residual_tolerance_quote(self) -> Decimal:
        # Dust below max($1, 0.2% of the leg) is not worth a sweep order.
        return max(Decimal(1), self.leg_amount_quote * Decimal("0.002"))

    async def _residuals_flat(self) -> bool:
        """True only when the inventory shows BOTH pairs flat (within dust).

        Residue gets a reduce-only MARKET sweep, retried up to 3 rounds; if it
        still won't clear, the user is alerted ONCE with the exact exposure —
        a naked remainder must never be silent."""
        # Let in-flight sweep orders finish first.
        live_sweeps = []
        for sid in self._residual_ids:
            ex = self._ex(sid)
            if ex is not None and not ex.is_terminated:
                live_sweeps.append(sid)
        if live_sweeps:
            self._residual_ids = live_sweeps
            return False
        self._residual_ids = []

        residues: list[tuple[str, Decimal, Decimal]] = []  # (pair, net_base, value)
        unattributable: list[str] = []
        for pair in (self.long_pair, self.short_pair):
            net, orphan = await self._sweepable_net_base(pair)
            if orphan != 0:
                # Venue exposure this controller cannot prove it opened. We do NOT
                # trade it — that is how the previous rule ended up market-selling
                # the user's own coins. Tell them instead, with the exact size.
                unattributable.append(f"{pair} {orphan}")
            if net == 0:
                continue
            try:
                mid = await self.adapter.mid_price(pair)
            except Exception:  # noqa: BLE001 - retry valuation next tick
                return False
            value = abs(net) * mid
            if value > self._residual_tolerance_quote():
                residues.append((pair, net, value))
        if unattributable and not self._residual_alerted:
            self._residual_alerted = True
            detail = "; ".join(unattributable)
            logger.warning(
                "delta_neutral: venue exposure NOT attributable to this hedge (%s) "
                "— alerting instead of selling it (controller=%s)", detail, self.id,
            )
            self._emit_dn(
                "residual_exposure",
                f"exposure this hedge cannot account for is still open ({detail}). "
                f"It was NOT closed automatically — please review it.",
            )
        if not residues:
            # Unattributable exposure must not spin CLOSING forever: the user has
            # been told, so the cycle is allowed to finalize. Sweeping it would
            # mean trading coins we cannot prove are ours.
            return True

        if self._residual_attempts >= 3:
            if not self._residual_alerted:
                self._residual_alerted = True
                detail = "; ".join(f"{pair} {net}" for pair, net, _ in residues)
                self._emit_dn("residual_exposure", f"could not flatten after 3 sweeps: {detail}")
            # Keep trying on subsequent ticks anyway — never give up silently —
            # but the user has been told the hedge is not fully flat.
        self._residual_attempts += 1
        for pair, net, value in residues:
            side = TradeType.SELL if net > 0 else TradeType.BUY
            try:
                oc = OrderExecutorConfig(
                    pair, side, abs(net), ExecutionStrategy.MARKET,
                    leverage=self.leverage, position_action=PositionAction.CLOSE,
                )
                sweep = OrderExecutor(
                    oc, user_id=self.user_id, controller_id=self.id,
                    adapter=self.adapter, inventory=self.inventory,
                )
                self._residual_ids.append(sweep.id)    # before it can be cut short
                ok = await self.spawn_executor(
                    sweep, ExecutorRequest(order_amount_quote=value)
                )
                if ok:
                    logger.warning(
                        "delta_neutral: sweeping residual %s %s on %s (attempt %s)",
                        side.name, net, pair, self._residual_attempts,
                    )
            except Exception as exc:  # noqa: BLE001 - sweep retries next tick
                logger.warning("delta_neutral: residual sweep spawn failed on %s: %s", pair, exc)
        return False

    # -- lifecycle --------------------------------------------------------
    async def on_start(self) -> None:
        # DN-CYCLES fix: a rebuilt controller restores cycles_completed from
        # persisted progress. If the configured cycle count is already met, do
        # NOT open another cycle (that was the "ignores the cycle count" bug on
        # restart) — go straight to DONE so the run finalizes cleanly.
        if self.cycles_completed >= self.total_cycles:
            logger.info(
                "delta_neutral: restored cycles_completed=%s >= total_cycles=%s — "
                "no new cycle opened",
                self.cycles_completed, self.total_cycles,
            )
            self.phase = DNPhase.DONE
            return
        await self._open_cycle()
        if self.phase is DNPhase.CLOSING:
            # First-cycle rollback in flight: surface it loudly. The
            # controller stays ACTIVE so CLOSING keeps managing the unwind.
            logger.warning("delta_neutral: first cycle rolled back during open")

    async def on_tick(self) -> None:
        # Always progress child executors first (poll opening / barriers /
        # closing) before evaluating controller-level phase transitions.
        for ex in self.my_executors(active_only=True):
            await self.orchestrator.tick(ex.id)

        if self.orchestrator.finishing(self.id):
            return                           # what it placed is not known yet
        if self.phase is DNPhase.HOLDING:
            await self._tick_holding()
        elif self.phase is DNPhase.CLOSING:
            await self._tick_closing()
        elif self.phase is DNPhase.WAITING:
            await self._tick_waiting()
        elif self.phase is DNPhase.OPENING:
            await self._tick_opening()
        # DONE is terminal.

    async def _tick_holding(self) -> None:
        # Leg integrity FIRST: the drift gate below needs both leg values > 0,
        # so it is structurally blind to the worst case — one leg terminated
        # (zero-filled MARKET entry, FAILED executor, barrier fired alone)
        # while the other holds the position. Exactly-one-dead-leg means the
        # user is directional, not neutral: close everything immediately.
        long_ex, short_ex = self._ex(self.long_id), self._ex(self.short_id)
        long_dead = long_ex is None or long_ex.is_terminated
        short_dead = short_ex is None or short_ex.is_terminated
        if long_dead != short_dead:
            dead_pair = self.long_pair if long_dead else self.short_pair
            live_pair = self.short_pair if long_dead else self.long_pair
            self._emit_dn(
                "leg_dead",
                f"{dead_pair} leg died while {live_pair} is open — closing both",
            )
            self.hedge_broken = True
            self._abort_cycles = True
            await self._close_both_now(CloseType.EARLY_STOP)
            return
        if long_dead and short_dead:
            # Both legs ended on their own (e.g. barriers) — run the full
            # close accounting (residual sweep + cycle bookkeeping).
            await self._close_both_now(CloseType.EARLY_STOP)
            return

        # Drift gate (safety): close both immediately if the hedge breaks, and
        # do NOT start further cycles — a broken hedge signals something wrong.
        if self.hedge_ratio > 0:
            try:
                long_value = await self._leg_value(self.long_pair)
                short_value = await self._leg_value(self.short_pair)
            except Exception as exc:  # noqa: BLE001 - unreadable price: the timer below must still run
                logger.warning("delta_neutral: drift not checked this tick: %s", exc)
                long_value = short_value = Decimal(0)
            if short_value > 0 and long_value > 0:
                target_long = short_value / self.hedge_ratio
                drift = abs(long_value - target_long) / max(long_value, target_long)
                if drift > self.max_drift_pct:
                    self.hedge_broken = True
                    self._abort_cycles = True
                    await self._close_both_now(CloseType.EARLY_STOP)
                    return

        # Hold management. ``hold_seconds`` (the user's "Hold") is the PLANNED
        # CLOSE time: the hedge closes when it elapses and is NEVER held past it.
        # A confirmed funding flip can close BOTH legs EARLIER (a safety exit
        # that can only make us close SOONER, never later).
        if self.opened_at is None:
            return
        elapsed = time.time() - self.opened_at

        # Absolute backstop: never hold past max_hold_seconds (>= hold_seconds;
        # 0 = no extra cap). Redundant with the planned close below for a finite
        # hold — kept as a safety net for a degenerate config.
        if self.max_hold_seconds and elapsed >= self.max_hold_seconds:
            await self._close_both_now(CloseType.TIME_LIMIT)
            return

        # Throttled funding poll: refresh the live RATE + accrued EARNED for the
        # dashboard AND evaluate the funding-flip early exit. A confirmed flip
        # aborts further cycles — once the edge is gone we don't churn back into
        # unfavorable funding.
        if await self._poll_funding_and_check_flip():
            self._emit_dn(
                "funding_flip",
                f"funding flipped unfavorable ({self.last_funding_rate}/day) — closing the hedge",
            )
            self._abort_cycles = self._funding_flipped = True
            await self._close_both_now(CloseType.TIME_LIMIT)
            return

        # Planned close: the user's hold elapsed — close both legs now. This is
        # the guaranteed exit (the old behavior treated hold_seconds as a MINIMUM
        # and held on while funding stayed favorable, up to a hidden 24h cap —
        # which surprised users who set a finite hold and expected it to close).
        if elapsed >= self.hold_seconds:
            await self._close_both_now(CloseType.TIME_LIMIT)
            return

    async def _tick_closing(self) -> None:
        # 1) Re-issue stops for any leg still alive — the first attempt may
        #    have hit a venue throttle; retrying every tick is free and
        #    idempotent, and it is the difference between "spot closed, perp
        #    hanging" and both legs flat one tick later.
        if not self._both_legs_terminated():
            for eid in (self.long_id, self.short_id):
                ex = self._ex(eid)
                if ex is not None and not ex.is_terminated:
                    await self._safe_stop(eid, self.last_close_type or CloseType.EARLY_STOP)
            if (
                not self._close_stuck_notified
                and self._close_deadline is not None
                and time.time() > self._close_deadline
            ):
                self._close_stuck_notified = True
                stuck = [
                    pair for pair, eid in
                    ((self.long_pair, self.long_id), (self.short_pair, self.short_id))
                    if (ex := self._ex(eid)) is not None and not ex.is_terminated
                ]
                self._emit_dn(
                    "close_stuck",
                    f"close exceeded {self.close_deadline_seconds}s; still open: {', '.join(stuck)}",
                )
            if not self._both_legs_terminated():
                return

        # 2) Termination is NOT flatness: a close that died mid-way leaves the
        #    executor terminated FAILED with the position still on the venue.
        #    Verify against the INVENTORY and sweep any residue with
        #    reduce-only MARKET orders before the cycle may count as done.
        if not await self._residuals_flat():
            return
        if self._cycle_counts:
            self.cycles_completed += 1
        else:
            logger.info(
                "delta_neutral: CLOSING entered without an open (duplicate blocked) "
                "— not counting a cycle (controller=%s)", self.id,
            )
        self._cycle_counts = True
        # Settle funding earned so far before clearing the cycle. Funding is
        # indexed with a lag, so this may lag the true total until the venue
        # settles; the PnL card also reads the synced funding feed independently.
        await self.refresh_funding()
        self.long_id = None
        self.short_id = None
        self.opened_at = None
        if self._abort_cycles or self.cycles_completed >= self.total_cycles:
            self.phase = DNPhase.DONE
        else:
            self.wait_until = time.time() + self.cycle_gap_seconds
            self.phase = DNPhase.WAITING

    async def _tick_waiting(self) -> None:
        if self.cycles_completed >= self.total_cycles:
            # The user lowered the cycle count to what has already been done.
            self.phase = DNPhase.DONE
            return
        if self.loss_halt:
            return                    # loss limit hit: no new hedge until it clears
        if self.wait_until is not None and time.time() >= self.wait_until:
            self.wait_until = None
            self.phase = DNPhase.OPENING
            try:
                await self._open_cycle()
            except Exception as exc:  # noqa: BLE001 - a failed re-open ends the run
                logger.warning("delta_neutral: cycle re-open failed: %s", exc, exc_info=True)
                # A re-open may have opened the LONG before failing — never
                # walk away from it. Route through the hardened close.
                if self.long_id or self.short_id:
                    self._emit_dn("leg_rollback", f"cycle re-open failed mid-way: {exc}")
                    self._abort_cycles = True
                    await self._close_both_now(CloseType.EARLY_STOP)
                else:
                    self.phase = DNPhase.DONE
