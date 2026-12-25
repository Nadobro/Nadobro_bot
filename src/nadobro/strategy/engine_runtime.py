"""Engine v2 runtime connector (production hardening A).

Wires the engine into a runnable whole: constructs the ExecutorOrchestrator
(with a real RiskEngine + DB-backed kill switch), the NadoAdapter, the
DB-backed inventory, and the strategy Controllers — then drives them and
persists executor lifecycle rows.

This is the integration point bot_runtime's async loop calls (via
``services/strategy_runtime``): start a controller for a running strategy,
tick it each cycle, persist state. The engine library stays DB/venue-agnostic;
all the real wiring lives here.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass, replace
from enum import Enum
import asyncio
import logging
import os
import time
from decimal import Decimal
from typing import Any, Dict, Iterable, Optional

from src.nadobro.engine.adapter.base import NadoAdapterBase
from src.nadobro.engine.controllers.controller_base import Controller, ControllerState
from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController
from src.nadobro.engine.controllers.desk import DeskController
from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
from src.nadobro.engine.controllers.grid_trading import GridController
from src.nadobro.engine.controllers.fill_anchored import FillAnchoredQuotingController
from src.nadobro.engine.controllers.rgrid import RGridController
from src.nadobro.engine.controllers.reverse_grid import ReverseGridController
from src.nadobro.engine.controllers.market_making import MarketMakingController
from src.nadobro.engine.controllers.volume_bot import VolumeBotController
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.risk import RiskEngine
# Re-exported for the handlers layer (handlers may import strategy but not
# engine — see tests/lint/test_architecture_layers.py): the human-readable
# quote-gate pause reasons rendered on /status and in gate notifications.
from src.nadobro.engine.routines.regime_gate import GATE_REASON_HUMAN as GATE_REASON_HUMAN  # noqa: F401
from src.nadobro.engine.routines.regime_gate import REVGRID_GATE_REASONS as REVGRID_GATE_REASONS  # noqa: F401
from src.nadobro.engine.routines.regime_gate import VENUE_GATE_REASONS as VENUE_GATE_REASONS  # noqa: F401
from src.nadobro.engine.routines.regime_gate import gate_resume_text as gate_resume_text  # noqa: F401
from src.nadobro.engine.types import (
    RiskLimits,
    RiskState,
    TradeType,
    TripleBarrierConfig,
    _as_bool,
    _dec,
)
from src.nadobro.utils.env import env_float

logger = logging.getLogger(__name__)

# Strategy id (bot_runtime's keys) -> engine controller class.
CONTROLLER_REGISTRY: Dict[str, type] = {
    "grid": GridController,
    # rgrid = Reverse Grid: its OWN controller and its own maker executor
    # (engine/controllers/rgrid.py + executors/rgrid_maker_executor.py). Both legs
    # REST post-only off the average of the buy and sell exposure prices — the bid
    # above it, the ask below — so a break fills them without paying the spread.
    # The one order that crosses is the armed trailing stop (MARKET, reduce-only),
    # which has to act where a post-only order cannot rest. It does NOT switch
    # between grid and reverse-grid phases;
    # that switcher is D-Grid, and running rgrid on it (the pre-2026-08-06 wiring)
    # is what produced "Reverse GRID switched RGRID → GRID … now quoting the LONG
    # ladder" on users' R-Grid sessions.
    "rgrid": RGridController,
    # revgrid = the trigger-based Reverse Grid rebuild (ReverseGridController):
    # native venue price-trigger rungs (buys ABOVE mid, sells BELOW) instead of the
    # maker-only rgrid that could not place them. BUILDABLE (so the backtester can
    # drive it) but deliberately NOT in ENGINE_MAPPED_STRATEGIES yet — like `desk`,
    # it is not exposed to the live strategy cycle until it is validated on real
    # tapes + a testnet paper run and given its map_strategy_config branch.
    "revgrid": ReverseGridController,
    "dgrid": DynamicGridController,
    "mid": MarketMakingController,
    "dn": DeltaNeutralController,
    "vol": VolumeBotController,
    # NOTE: live copy trading is trading/copy_service.py (poll-based), not an
    # engine controller. The old CopyController was unreachable (never in
    # ENGINE_MAPPED_STRATEGIES) and was removed with its tests.
    # Desk text-to-trade plans. NOT in ENGINE_MAPPED_STRATEGIES — desk
    # sessions are driven by services/desk_runtime's scheduler job, not by
    # bot_runtime strategy cycles.
    "desk": DeskController,
}


# --------------------------------------------------------------------------
# construction
# --------------------------------------------------------------------------
def build_adapter(
    client: object, products: Dict[str, object], on_place: Optional[Any] = None,
    registry: Optional[Any] = None,
) -> NadoAdapterBase:
    """Construct the live Nado adapter from a NadoClient + product-metadata map.
    ``products`` maps trading_pair -> ProductMeta (see adapter/nado.py).
    ``on_place`` (optional) is called with each placed digest for session linking.
    ``registry`` (optional) knows orders placed by an earlier adapter."""
    from src.nadobro.engine.adapter.nado import NadoAdapter

    return NadoAdapter(client, products, registry=registry, on_place=on_place)  # type: ignore[arg-type]


def build_risk_engine(limits: Optional[RiskLimits] = None) -> RiskEngine:
    from src.nadobro.trading.engine_persistence import DbKillSwitchStore

    return RiskEngine(limits or RiskLimits(), kill_switch=DbKillSwitchStore())


def build_orchestrator(
    *,
    limits: Optional[RiskLimits] = None,
    risk_state_provider: Optional[Any] = None,
    trade_recorder: Optional[object] = None,
) -> ExecutorOrchestrator:
    return ExecutorOrchestrator(
        risk_engine=build_risk_engine(limits),
        risk_state_provider=risk_state_provider or (lambda _cid: RiskState()),
        trade_recorder=trade_recorder,
    )


def deterministic_controller_id(strategy: str, user_id: int, network: str) -> str:
    """Stable, cross-process controller id. BUG-ER-2 fix: with this, a second
    worker that tries to start the same strategy hits the engine_executors
    table's existing rows and we can detect the duplicate via
    ``_remote_active(...)``.
    """
    return f"{strategy}:{int(user_id)}:{str(network)}"


def revgrid_trigger_enabled() -> bool:
    """Route the ``rgrid`` strategy to the trigger-based ``ReverseGridController``
    (native venue price-trigger rungs) instead of the legacy maker ``RGridController``.

    DEFAULT OFF — a deliberate no-default-flip: ``rgrid`` keeps its shipped controller
    until the trigger rebuild is validated on a testnet paper run. The strategy id,
    UI, session identity and SL/TP plumbing are all UNCHANGED — only the engine
    controller and its config dict change under the flag. Flip on a TESTNET deploy
    (``NADO_REVGRID_TRIGGER_ENABLED=1``) to run the paper trial; never a live default
    until that trial passes (see the Aug-2026 grid-family regression)."""
    from src.nadobro.utils.env import env_bool

    return env_bool("NADO_REVGRID_TRIGGER_ENABLED", False)


def build_controller(
    strategy: str,
    *,
    user_id: int,
    configs: Dict[str, object],
    orchestrator: ExecutorOrchestrator,
    adapter: NadoAdapterBase,
    inventory: object,
    limits: Optional[RiskLimits] = None,
    controller_id: Optional[str] = None,
) -> Controller:
    cls = CONTROLLER_REGISTRY.get(strategy)
    # Grid opt-in: fill-anchored maker quoting replaces the classic ladder when the
    # user enables ``fill_anchored``. rgrid is NEVER overridden here — Reverse Grid
    # has exactly one engine, and the registry already points at it.
    if strategy != "rgrid" and configs.get("controller_override") == "fill_anchored":
        cls = FillAnchoredQuotingController
    # Flag-gated Reverse Grid rebuild: run the trigger controller for `rgrid` when the
    # env flag is on (testnet paper trial). map_strategy_config produces the matching
    # config under the same flag.
    if strategy == "rgrid" and revgrid_trigger_enabled():
        cls = ReverseGridController
    if cls is None:
        raise ValueError(f"no engine controller for strategy '{strategy}'")
    return cls(
        user_id=user_id, orchestrator=orchestrator, adapter=adapter, inventory=inventory,
        configs=configs, limits=limits, controller_id=controller_id,
    )


# --------------------------------------------------------------------------
# runtime manager
# --------------------------------------------------------------------------
def _cancel_resting_for_stop(user_id: int, network: str, strategy: str) -> dict:
    """Blocking: cancel the strategy's resting venue orders when the engine stop
    has no local controller. Scoped to the products of the session being stopped
    (every stop path finalizes it BEFORE the engine stop, so it is usually no
    longer 'running'); unresolvable means not cancelled, never account-wide - that
    also took the user's own orders on other markets (bootshutdownwindow-06)."""
    from src.nadobro.models.database import get_strategy_session_by_id
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.strategy.pending_cleanup import product_ids_for
    from src.nadobro.trading.engine_persistence import (
        resolve_running_session_id, resolve_stopping_session_id,
    )

    wallet = bot_runtime._load_state(int(user_id), network).get("wallet_address")
    if bot_runtime._is_other_wallet(int(user_id), wallet):
        return {"success": False, "error": "the run belongs to a wallet that is no longer linked"}
    sid = (resolve_running_session_id(strategy, user_id, network)
           or resolve_stopping_session_id(strategy, user_id, network))
    row = (get_strategy_session_by_id(int(sid)) if sid else None) or {}
    pids = product_ids_for(strategy, str(row.get("product_name") or ""), network)
    if not pids and row.get("product_id") is not None:
        pids = [int(row["product_id"])]
    return bot_runtime.cancel_orders_on_products(
        int(user_id), network, pids, session_id=bot_runtime._own_orders_session(strategy, sid))


def _session_fill_provider(session_id: int, network: str, pid_by_pair: dict[str, int]):
    """A controller's way to ask what its session holds on a pair, from the recorded
    fills. ``None`` = unknown."""
    async def provider(pair: str):
        pid = pid_by_pair.get(str(pair))
        if pid is None:
            return None
        try:
            from src.nadobro.core.async_utils import run_blocking_db
            from src.nadobro.models.database import get_session_net_base_by_product

            by_pid = await run_blocking_db(get_session_net_base_by_product, session_id, network)
        except Exception:  # noqa: BLE001  # policy: degrade-ok(unknown -> the controller falls back to what it knows)
            logger.warning("session-fill attribution read failed for %s", pair, exc_info=True)
            return None
        return (by_pid or {}).get(int(pid))

    return provider


def _own_part_reader(telegram_id: int, network: str, session_id: int):
    """``adapter.own_part`` for a run: what the order tags leave of the account's size."""
    async def own_part(read_held) -> Optional[tuple[Decimal, Decimal]]:
        from src.nadobro.core.async_utils import run_blocking_db
        from src.nadobro.models.database import get_strategy_session_by_id
        from src.nadobro.trading import live_session

        ledger = await run_blocking_db(
            lambda: live_session.foreign_ledger(telegram_id, network, get_strategy_session_by_id(session_id)))
        if not ledger[0]:
            return None
        held = await read_held()
        if held is None:
            raise RuntimeError("the account's position could not be read")
        own = float(held) - live_session.foreign_part(float(held), ledger)
        return _dec(str(round(own, 9))), _dec(held)

    return own_part


async def _sweep_triggers_for_stop(user_id: int, network: str, strategy: str) -> dict:
    """Cancel the bot's own venue trigger orders for a strategy stopped WITHOUT a
    local controller (product + session resolved from the running session row;
    falls back to the user's saved product when the session is already
    finalized). The protective stops stay armed, as in a local stop: this runs before
    the close, and the sweep that follows it clears them once flat. Returns the sweep
    result; never raises."""
    from src.nadobro.core.async_utils import run_blocking_db, run_blocking_sdk
    from src.nadobro.strategy.venue_triggers import cancel_bot_trigger_orders

    def _scope() -> tuple[Optional[int], Optional[int], list]:
        pid: Optional[int] = None
        sid: Optional[int] = None
        st: dict = {}
        try:
            from src.nadobro.strategy.bot_runtime import _load_state
            st = _load_state(user_id, network) or {}
        except Exception:  # policy: degrade-ok(the session row can still scope the sweep)
            logger.debug("trigger sweep: saved run unreadable user=%s", user_id, exc_info=True)
        stops = [d for d in [st.get("grid_stop_digest"),
                             *((st.get("_venue_stop") or {}).get("digests") or [])] if d]
        try:
            from src.nadobro.models.database import get_strategy_session_by_id
            from src.nadobro.trading.engine_persistence import resolve_running_session_id
            _sid = resolve_running_session_id(strategy, user_id, network)
            row = get_strategy_session_by_id(int(_sid)) if _sid else None
            if row and row.get("product_id") is not None:
                pid = int(row["product_id"])
                sid = int(_sid)
        except Exception:  # policy: degrade-ok(fall through to the saved product)
            pid, sid = None, None
        if pid is None:
            try:
                from src.nadobro.config import get_product_id
                product = str(st.get("product") or "").strip()
                if product and product.upper() != "MULTI":
                    pid = get_product_id(product, network=network)
            except Exception:  # policy: degrade-ok(no scope -> no sweep)
                pid = None
        return pid, sid, stops

    pid, sid, stops = await run_blocking_db(_scope)
    if not pid:
        return {"success": True, "cancelled": 0, "skipped": "no product to scope the sweep to"}
    from src.nadobro.trading.trade_service import get_user_nado_client
    client = await run_blocking_sdk(get_user_nado_client, user_id, network=network)
    if client is None:
        return {"success": True, "cancelled": 0, "skipped": "no client"}
    res = await cancel_bot_trigger_orders(
        client, network, int(pid), session_id=sid, exclude_digests=stops, keep_rail_stops=True)
    if not res.get("success"):
        logger.warning(
            "stop: venue trigger sweep not confirmed user=%s strategy=%s pid=%s: %s",
            user_id, strategy, pid, res.get("error"),
        )
    return res


async def _hold_build_for_loss_limit(
    user_id: int, network: str, strategy: str, state: dict,
) -> None:
    """A run without a working controller while a loss limit is hit. Nobody drives its
    orders, so take them off the venue as a rebuild would, and close what only the
    controller would have closed (the hedge legs of dn, the held spot of vol — the
    session SL/TP rail covers the other strategies' positions). Retried every cycle
    until confirmed, then left alone until the build is allowed again."""
    from src.nadobro.core.async_utils import run_blocking_db, run_blocking_sdk
    from src.nadobro.strategy.strategy_lifecycle import cleanup_strategy_positions
    from src.nadobro.trading.engine_persistence import get_controller_progress

    if state.get("loss_hold_clean"):
        return
    if strategy == "dn" and not state.get("loss_hold_dn_progress"):
        # stop() clears it, and the resumed run must not restart its cycle count.
        cid = deterministic_controller_id(strategy, user_id, network)
        progress = await run_blocking_db(get_controller_progress, cid) or {}
        if progress:
            state["loss_hold_dn_progress"] = {
                "cycles_completed": int(progress.get("cycles_completed") or 0),
                "funding_earned_usd": float(progress.get("funding_earned_usd") or 0),
            }
    await RUNTIME.stop(user_id, network, strategy)
    if strategy in ("dn", "vol"):
        result = await run_blocking_sdk(cleanup_strategy_positions, user_id, network, state)
    else:
        result = await run_blocking_sdk(_cancel_resting_for_stop, user_id, network, strategy)
        if result.get("success") and strategy in ("rgrid", "dgrid"):
            result = await _sweep_triggers_for_stop(user_id, network, strategy)
    if result.get("success"):
        state["loss_hold_clean"] = True
    else:
        logger.warning(
            "loss-limit hold: orders of a run without a controller not confirmed off user=%s "
            "network=%s strategy=%s: %s", user_id, network, strategy, result.get("error"),
        )


async def _refresh_loss_limits(orch: ExecutorOrchestrator, user_id: int, network: str) -> None:
    """Give the risk gate this tick's account loss limits and figures.

    Read here, on every tick, rather than fixed at session start: the figures move
    each poll, and strategies outside the live-reconfigure path (dn, vol, desk)
    would otherwise keep whatever limit they started with. Only the loss fields are
    replaced — the per-strategy size caps from ``map_risk_limits`` stay as they are."""
    from src.nadobro.core.async_utils import run_blocking_db
    from src.nadobro.trading import loss_limits

    risk = getattr(orch, "risk", None)
    if risk is None:
        return
    floor, max_drawdown, state = await run_blocking_db(loss_limits.risk_state, int(user_id), network)
    risk.limits = replace(risk.limits, daily_pnl_floor_quote=floor, max_drawdown_pct=max_drawdown)
    orch.risk_state_provider = lambda _cid: replace(state)


class EngineRuntime:
    """Owns live controllers keyed by (user_id, network, strategy). Driven from
    bot_runtime's async loop: ``start`` once, ``tick`` each cycle, ``stop`` on
    teardown. Persists executor lifecycle rows after each tick."""

    def __init__(
        self,
        *,
        executor_store: Optional[object] = None,
        trade_recorder: Optional[object] = None,
    ) -> None:
        self._controllers: Dict[tuple, Controller] = {}
        self._orchestrators: Dict[tuple, ExecutorOrchestrator] = {}
        self._executor_store = executor_store
        self._trade_recorder = trade_recorder
        # Per-session dirty tracking for executor persistence: executor id ->
        # the signature last written successfully (see _persist_executors).
        self._persisted_sig: Dict[tuple, Dict[str, tuple]] = {}
        self._persist_inflight: Dict[tuple, "asyncio.Future"] = {}
        # Runs whose stop sent a close and never learned what it filled.
        self._unsettled_closes: set = set()

    def _key(self, user_id: int, network: str, strategy: str) -> tuple:
        return (user_id, network, strategy)

    def is_running(self, user_id: int, network: str, strategy: str) -> bool:
        c = self._controllers.get(self._key(user_id, network, strategy))
        if c is not None and c.is_active:
            return True
        # BUG-ER-2 fix: cross-process visibility. Another worker process may
        # have started this strategy; check engine_executors under the
        # deterministic controller id. SCOPED to the CURRENT run's session id
        # (NO-ORDERS fix): controller_id is stable across runs, so a prior run's
        # non-terminated row would otherwise make this return True forever and
        # the build/tick gate would skip building — strategy never places an
        # order. Scoping to the active session means only THIS run's executors
        # count, and stale rows from dead runs are ignored.
        from src.nadobro.trading.engine_persistence import resolve_running_session_id
        session_id = resolve_running_session_id(strategy, user_id, network)
        return _remote_active(strategy, user_id, network, session_id)

    def has_local_active(self, user_id: int, network: str, strategy: str) -> bool:
        """True only when THIS process holds a live (active) controller for the
        strategy — the precondition for ``tick`` to do anything. Distinct from
        ``is_running`` (which also trusts cross-process engine_executors rows)."""
        c = self._controllers.get(self._key(user_id, network, strategy))
        return c is not None and c.is_active

    def needs_recovery(self, user_id: int, network: str, strategy: str) -> bool:
        """BUG-TICK-1 recovery: True when a locally-registered controller has
        entered the terminal FAILED state. Such a controller will never tick
        again (``is_active`` is permanently False), so the engine cycle must
        tear it down and rebuild a fresh one instead of silently no-op'ing
        forever — the exact silent-stall this audit chased."""
        c = self._controllers.get(self._key(user_id, network, strategy))
        return c is not None and c.state is ControllerState.FAILED

    async def wind_down_failed(self, user_id: int, network: str, strategy: str) -> bool:
        """Close what a FAILED grid controller still holds; True once nothing is left.

        gridengine-5: ``start`` drops the old executors and clears the run's
        inventory, and a stop-out needs more than one pass (the venue does not say
        in its reply what the flatten filled). Rebuilding after one pass laid a new
        ladder next to a position with no exit. Each executor closes only the base
        of its own rungs, so a position of the user's is never touched."""
        from src.nadobro.engine.executors.grid_executor import GridExecutor

        key = self._key(user_id, network, strategy)
        controller, orch = self._controllers.get(key), self._orchestrators.get(key)
        if controller is None or orch is None:
            return True
        left = [ex for ex in orch.list(controller.id, active_only=True) if isinstance(ex, GridExecutor)]
        if not left:
            return True
        begin_cycle = getattr(controller.adapter, "begin_cycle", None)
        if callable(begin_cycle):
            begin_cycle()
        for ex in left:
            try:
                await orch.stop(ex.id)
            except Exception as exc:  # noqa: BLE001 - the next cycle tries again
                logger.warning("recovery stop-out of %s not finished (retried next cycle): %s", ex.id, exc)
        await self._persist_executors(orch, key)
        return all(ex.is_terminated for ex in left)

    async def _settle_stop(self, key: tuple, orch: ExecutorOrchestrator, controller: Controller) -> None:
        """Repeat an unfinished stop-out until what its close filled is known.

        ownership-P1: the venue does not say in its reply what a crossing close filled, so
        one pass never knew. The close that follows a stop then took the run for still
        holding its position and sold that size again, out of the user's own."""
        from src.nadobro.engine.executors.grid_executor import GridExecutor

        def _unknown() -> list:
            return [ex for ex in orch.list(controller.id, active_only=True)
                    if isinstance(ex, GridExecutor) and ex.stop_unsettled]

        self._unsettled_closes.discard(key)
        if not _unknown():
            return
        self._unsettled_closes.add(key)
        try:
            shared = await controller.adapter.own_share(_unknown()[0].trading_pair) is not None
        except Exception:  # noqa: BLE001  # policy: degrade-ok(unknown is treated as shared: the stop waits)
            shared = True
        if not shared:
            return          # the whole position is the run's: what is left of it is closed by its size
        deadline, close_sent = time.monotonic() + _STOP_SETTLE_SECONDS, False
        begin_cycle = getattr(controller.adapter, "begin_cycle", None)
        while True:
            if callable(begin_cycle):
                begin_cycle()
            for ex in _unknown():
                try:
                    await orch.stop(ex.id)
                except Exception as exc:  # noqa: BLE001 - asked again until the deadline
                    logger.warning("stop-out of %s not finished yet: %s", ex.id, exc)
            if not _unknown():
                self._unsettled_closes.discard(key)
                return
            if not close_sent and any(ex.exit_pending for ex in _unknown()):
                # Orders cancelled moments ago can use up the time before the close goes out.
                deadline, close_sent = max(deadline, time.monotonic() + _CLOSE_SETTLE_SECONDS), True
            if time.monotonic() >= deadline:
                logger.error("stop %s: what the run's last orders filled is not known in time", key)
                return
            await asyncio.sleep(0.5)

    def close_unsettled(self, user_id: int, network: str, strategy: str) -> bool:
        """The last stop of this run sent a close and never learned what it filled."""
        from src.nadobro.engine.executors.grid_executor import GridExecutor

        key = self._key(user_id, network, strategy)
        controller, orch = self._controllers.get(key), self._orchestrators.get(key)
        if controller is not None and orch is not None and any(     # a stop that ran out of time
                isinstance(ex, GridExecutor) and ex.stop_unsettled
                for ex in orch.list(controller.id, active_only=True)):
            return True
        return key in self._unsettled_closes

    async def start(
        self,
        user_id: int,
        network: str,
        strategy: str,
        configs: Dict[str, object],
        adapter: NadoAdapterBase,
        inventory: object,
        *,
        limits: Optional[RiskLimits] = None,
        risk_state_provider: Optional[Any] = None,
        keep_inventory: bool = False,
    ) -> Controller:
        # BUG-ER-1 fix: if a previous instance is still registered (e.g. the
        # controller failed mid-tick or the user restarted the strategy
        # without an explicit stop), tear it down BEFORE replacing it with a
        # fresh orchestrator/controller. Otherwise the old orchestrator's
        # active executors keep ticking against the venue with no owner.
        key = self._key(user_id, network, strategy)
        if key in self._controllers or key in self._orchestrators:
            try:
                await self.stop(user_id, network, strategy)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "stale engine runtime cleanup failed for %s; replacing anyway",
                    key, exc_info=True,
                )

        # Fresh run = clean inventory. controller_id is stable across runs, so a
        # new session must NOT inherit the prior run's engine_position_hold (it
        # would skew exposure caps / sizing). PnL is already session-scoped via
        # trades_<network>; this keeps the engine's own position view per-run.
        # ``keep_inventory``: the SAME run being rebuilt. Its position is still open
        # on the venue, so the hold is the one thing that must survive.
        cid = deterministic_controller_id(strategy, user_id, network)
        clear_inv = getattr(inventory, "clear_for_controller", None)
        if callable(clear_inv) and not keep_inventory:
            try:
                clear_inv(cid)
            except Exception:  # noqa: BLE001 - best-effort; never block start
                logger.debug("inventory clear_for_controller failed for %s", cid, exc_info=True)

        self._unsettled_closes.discard(key)
        orch = build_orchestrator(
            limits=limits,
            risk_state_provider=risk_state_provider,
            trade_recorder=self._trade_recorder,
        )
        controller = build_controller(
            strategy, user_id=user_id, configs=configs, orchestrator=orch,
            adapter=adapter, inventory=inventory, limits=limits,
            controller_id=deterministic_controller_id(strategy, user_id, network),
        )
        self._orchestrators[key] = orch
        self._controllers[key] = controller
        try:
            spawned = await orch.spawn_controller(controller)
        except Exception:
            # If spawn_controller raised, roll back our bookkeeping so a
            # retry can start clean rather than crashing on the duplicate
            # registration check above.
            self._orchestrators.pop(key, None)
            self._controllers.pop(key, None)
            raise
        if not spawned:
            # Controller refused to start (kill switch / risk gate). Roll
            # back so the dispatch result clearly says "not running".
            self._orchestrators.pop(key, None)
            self._controllers.pop(key, None)
        return controller

    async def tick(self, user_id: int, network: str, strategy: str) -> None:
        key = self._key(user_id, network, strategy)
        controller = self._controllers.get(key)
        orch = self._orchestrators.get(key)
        if controller is None or orch is None:
            return
        # Per-cycle placement budget: the adapter is built ONCE at session start
        # and reused for every tick, so its opening/requote counter must be zeroed
        # at the top of each cycle. The START path (build_adapter) hands the
        # controller a fresh 0-counter, so only the tick path needs the reset.
        adapter = getattr(controller, "adapter", None)
        begin_cycle = getattr(adapter, "begin_cycle", None)
        if callable(begin_cycle):
            begin_cycle()
        orch.prune_keep_predicate = lambda ex, _key=key: self._unpersisted(_key, ex)
        await _refresh_loss_limits(orch, user_id, network)
        await orch.tick_controller(controller.id)
        await self._persist_executors(orch, key)
        # Venue read-budget visibility: the gateway bucket logs denials at DEBUG,
        # which is how a 40-quote ladder ran 4-minute cycles in total silence.
        # One WARNING per cycle, only when it happened, with what the engine did
        # about it (held, not re-quoted) so the effect is never mistaken for a
        # placement bug.
        throttled = getattr(adapter, "reads_throttled_this_cycle", None)
        if callable(throttled):
            n = int(throttled() or 0)
            if n:
                logger.warning(
                    "venue read budget denied %s open-orders read(s) this cycle "
                    "user=%s network=%s strategy=%s — resting quotes HELD (not "
                    "marked gone, not re-quoted); status retries next cycle",
                    n, user_id, network, strategy,
                )

    async def stop(self, user_id: int, network: str, strategy: str) -> None:
        key = self._key(user_id, network, strategy)
        orch = self._orchestrators.get(key)
        controller = self._controllers.get(key)
        cid = deterministic_controller_id(strategy, user_id, network)
        if orch is not None and controller is not None:
            # A stop is a fresh burst of status probes (cancel-confirm, flatten
            # sizing). Open a new status epoch so a denial stored by the last
            # tick is retried now rather than held for every probe — otherwise
            # a refilled bucket is never consulted and the flatten is sized from
            # stale fills (audit AUDIT-DENY-2026-09-02-STOP-EPOCH).
            _begin = getattr(getattr(controller, "adapter", None), "begin_cycle", None)
            if callable(_begin):
                _begin()
            await orch.stop_controller(controller.id)
            await self._settle_stop(key, orch, controller)
            # Final rows are written UNCONDITIONALLY (a tick's pass may be in
            # flight — wait for it, then write), and any row the batch could not
            # reach is swept TERMINATED so is_running/_remote_active never sees a
            # stopped session as live (audit 2026-09-03, finding 9).
            await self._persist_executors(orch, key, force=True)
            try:
                from src.nadobro.core.async_utils import run_blocking_db as _run_db
                from src.nadobro.trading.engine_persistence import terminate_engine_executors
                await _run_db(terminate_engine_executors, cid)
            except Exception:  # noqa: BLE001
                logger.debug("post-stop executor terminate sweep failed for %s", cid, exc_info=True)
        else:
            # Cross-process stop: this process doesn't own the orchestrator, so
            # mark the controller's non-terminated engine_executors rows
            # TERMINATED in the DB. Without this a stop handled outside the owner
            # process leaves stale ACTIVE rows that _remote_active would treat as
            # "still running" — blocking the next run from ever building.
            try:
                from src.nadobro.core.async_utils import run_blocking_db as _run_db
                from src.nadobro.trading.engine_persistence import terminate_engine_executors
                await _run_db(terminate_engine_executors, cid)
            except Exception:  # noqa: BLE001
                logger.debug("cross-process executor terminate sweep failed for %s", cid, exc_info=True)
            # The VENUE half (2026-09-03, session 312): with no local controller
            # there is no GridExecutor._stop_out to cancel the resting quotes, and
            # a DB-only terminate left a stood-down ladder filling for hours after
            # its "completion". Cancel the strategy's resting orders on the venue
            # here; an unreadable book is a WARNING, never silently "clear".
            try:
                from src.nadobro.core.async_utils import run_blocking_sdk as _run_sdk
                res = await _run_sdk(_cancel_resting_for_stop, user_id, network, strategy)
                if not res.get("success"):
                    logger.warning(
                        "cross-process stop could not confirm the venue book is clear user=%s "
                        "network=%s strategy=%s: %s", user_id, network, strategy, res.get("error"),
                    )
            except Exception:  # noqa: BLE001
                logger.warning("cross-process venue cancel failed user=%s strategy=%s",
                               user_id, strategy, exc_info=True)
            # VENUE TRIGGERS (2026-09-16): with no local controller nothing ran
            # ``on_stop``, so a Reverse Grid's armed entry rungs / trailing stop
            # (venue trigger orders, invisible to the resting cancel above) would
            # stay armed. Sweep the bot's own triggers on the session's product.
            if strategy in ("rgrid", "dgrid"):
                try:
                    await _sweep_triggers_for_stop(user_id, network, strategy)
                except Exception:  # noqa: BLE001
                    logger.warning("cross-process venue trigger sweep failed user=%s strategy=%s",
                                   user_id, strategy, exc_info=True)
        self._controllers.pop(key, None)
        self._orchestrators.pop(key, None)
        self._persisted_sig.pop(key, None)
        # Clear the live-progress row so a stopped strategy doesn't leave stale
        # cycles/funding behind for the next start. Best-effort.
        try:
            from src.nadobro.trading.engine_persistence import clear_controller_progress

            from src.nadobro.core.async_utils import run_blocking_db as _run_db
            await _run_db(clear_controller_progress, deterministic_controller_id(strategy, user_id, network))
        except Exception:  # noqa: BLE001
            logger.debug("clear dn progress failed", exc_info=True)

    async def _persist_executors(
        self, orch: ExecutorOrchestrator, key: tuple, *, force: bool = False
    ) -> None:
        """Persist executor lifecycle rows — DIRTY ones only, batched, OFF the loop.

        2026-09-03 (py-spy on the live process): this used to upsert EVERY
        executor the orchestrator had ever held, one blocking execute() each,
        ON THE EVENT LOOP, every tick — 1,532 executors × ~135 ms (a session-id
        lookup plus the upsert, ~67 ms a round trip to the pooler) ≈ 207 s per
        tick for the 20-level fill-anchored ladder, growing ~2.7 s a cycle. The
        frozen loop was the 180 s cycle timeouts, the scheduler jobs missed by
        minutes, the dropped taps, the stale Portfolio refresh and the websocket
        drops. Now an executor is written only when its stored fields changed
        (a terminated one exactly once), the session id is resolved once per
        controller, and the batch runs on the DB worker pool in one transaction,
        so the loop no longer blocks on executor persistence and a cycle
        timeout can cancel. (The per-fill trade recorder still writes on the
        loop — bounded per fill, tracked as the next follow-up.)

        The batch is a shielded task: a cancelled tick does NOT release the
        in-flight guard (the DB thread keeps running; the guard clears when it
        lands), a tick that finds a pass in flight defers (the dirty state
        carries over), and ``stop()`` passes ``force=True`` to wait for the
        pass and then write the final TERMINATED rows unconditionally.
        """
        store = self._executor_store
        if store is None:
            return
        inflight = self._persist_inflight.get(key)
        if inflight is not None and not inflight.done():
            if not force:
                logger.debug("executor persistence still in flight for %s — deferred to next tick", key)
                return
            try:
                await asyncio.shield(inflight)
            except Exception:  # policy: degrade-ok(the batch task already logged its WARNING; the forced pass below rewrites every dirty row)
                pass
        from src.nadobro.trading.engine_persistence import executor_persist_signature, executor_row
        sigs = self._persisted_sig.setdefault(key, {})
        executors = orch.list()
        rows: list = []
        cids: list = []
        pending: list = []
        for ex in executors:
            try:
                sig = executor_persist_signature(ex)
                if sigs.get(ex.id) == sig:
                    continue
                rows.append(executor_row(ex, None))
            except Exception:  # noqa: BLE001 - persistence must not break a tick
                logger.warning("executor row build failed for %s", ex.id, exc_info=True)
                continue
            cids.append(ex.controller_id)
            pending.append((ex.id, sig))
        live_ids = {ex.id for ex in executors}
        for gone in [eid for eid in sigs if eid not in live_ids]:
            sigs.pop(gone, None)                 # pruned by the orchestrator
        if not rows:
            return
        task = asyncio.ensure_future(
            self._write_executor_rows(store, key, rows, cids, pending, executors)
        )
        self._persist_inflight[key] = task

        def _clear(t: "asyncio.Future", _key: tuple = key) -> None:
            if self._persist_inflight.get(_key) is t:
                self._persist_inflight.pop(_key, None)

        task.add_done_callback(_clear)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise                                # the batch lands on its own
        except Exception:  # policy: degrade-ok(the batch task logged the failure at WARNING; the same rows are retried next tick)
            pass

    async def _write_executor_rows(
        self, store: object, key: tuple, rows: list, cids: list, pending: list, executors: list
    ) -> None:
        """The off-loop half of ``_persist_executors``: one batched write, then
        the signatures are recorded ONLY on success so a failed batch is
        retried with the same rows next tick."""
        from src.nadobro.core.async_utils import run_blocking_db as _run_db
        try:
            save_rows = getattr(store, "save_rows", None)
            if callable(save_rows):
                await _run_db(save_rows, rows, cids)
            else:                                # a save()-only store: still off the loop
                by_id = {ex.id: ex for ex in executors}
                for eid, _sig in pending:
                    ex = by_id.get(eid)
                    if ex is not None:
                        await _run_db(store.save, ex)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - persistence must not break a tick
            logger.warning("executor persistence failed for %s (%d rows) — retried next tick",
                           key, len(rows), exc_info=True)
            return
        sigs = self._persisted_sig.get(key)
        if sigs is not None:                     # stop() may have dropped the session already
            for eid, sig in pending:
                sigs[eid] = sig

    def _unpersisted(self, key: tuple, ex: object) -> bool:
        """True while an executor's CURRENT signature has not been written —
        the orchestrator must not prune it yet (a failed batch is retried)."""
        if self._executor_store is None:
            return False
        from src.nadobro.trading.engine_persistence import executor_persist_signature
        sigs = self._persisted_sig.get(key) or {}
        try:
            return sigs.get(getattr(ex, "id", None)) != executor_persist_signature(ex)
        except Exception:  # policy: degrade-ok(an unreadable signature keeps the executor — never prune what could not be persisted)
            return True

def _should_build_controller(
    *, needs_recovery: bool, has_local_active: bool, worker_mode: bool, is_running: bool
) -> bool:
    """Decide whether THIS process must (re)build the controller before ticking.

    - A locally-FAILED controller always rebuilds (recovery).
    - With a live LOCAL controller, never rebuild (just tick).
    - With NO local controller: the cycle-running worker ADOPTS (builds) so a
      crashed/recycled worker doesn't no-op forever against a stale remote row;
      a non-worker (e.g. the scheduler's local fallback) only builds when no
      live owner exists (``not is_running``), so it never double-builds.
    """
    if needs_recovery:
        return True
    if has_local_active:
        return False
    return worker_mode or not is_running


def _fingerprint_value(value: object) -> object:
    """Comparable representation for config/risk objects.

    Decimal/dataclass/Enum instances do not always compare predictably once
    nested inside generic dicts, and callables such as candle providers must not
    participate in live-config equality.
    """
    if callable(value):
        return "<callable>"
    if isinstance(value, Decimal):
        return ("Decimal", str(value))
    if isinstance(value, Enum):
        return ("Enum", value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return (
            type(value).__name__,
            tuple(
                (field.name, _fingerprint_value(getattr(value, field.name)))
                for field in fields(value)
            ),
        )
    if isinstance(value, dict):
        return tuple(
            (str(k), _fingerprint_value(v))
            for k, v in sorted(value.items(), key=lambda item: str(item[0]))
            if not callable(v)
        )
    if isinstance(value, (list, tuple)):
        return tuple(_fingerprint_value(v) for v in value)
    return value


def _live_config_signature(
    configs: Dict[str, object], limits: Optional[RiskLimits] = None
) -> tuple:
    """Stable signature for parameters that should change a live controller.

    Excludes mid-derived price anchors so ordinary market movement does not
    churn a controller. Includes risk limits because leverage/notional changes
    must also update the runtime risk engine before the next order is spawned.
    """
    cfg_sig = tuple(
        (str(k), _fingerprint_value(v))
        for k, v in sorted(configs.items(), key=lambda item: str(item[0]))
        if k not in _LIVE_CONFIG_SIGNATURE_EXCLUDE and not callable(v)
    )
    return (cfg_sig, _fingerprint_value(limits) if limits is not None else None)


def _grid_bounds_for_side(configs: Dict[str, object], side: TradeType, mid: object) -> Dict[str, object]:
    """Rebuild side-correct grid bounds from stable step/level knobs.

    This mirrors the mapping/recenter math while keeping the helper local to the
    runtime reconfig path, where the live executor side is known.
    """
    mid_dec = _dec(mid)
    if mid_dec <= 0:
        return {}
    step = _dec(configs.get("step_pct") or configs.get("min_spread_between_orders") or 0)
    levels = int(configs.get("levels_count") or configs.get("max_open_orders") or 0)
    if step <= 0 or levels < 1:
        return {}
    span = step * Decimal(max(levels - 1, 1))
    maker_offset = max(step / Decimal(2), Decimal("0.00015"))
    if side is TradeType.SELL:
        return {
            "start_price": mid_dec * (Decimal(1) + maker_offset),
            "end_price": mid_dec * (Decimal(1) + maker_offset + span),
            "limit_price": Decimal(0),
        }
    return {
        "start_price": mid_dec * (Decimal(1) - maker_offset - span),
        "end_price": mid_dec * (Decimal(1) - maker_offset),
        "limit_price": Decimal(0),
    }


def _cap_grid_levels(strategy: str, configs: Dict[str, object], min_notional: object, mid: object) -> None:
    """GRID-MIN-NOTIONAL-INFLATE: no more rungs than the ladder's size can fund.

    A rung is ``total_amount_quote / levels`` and the client grows any opening order
    under the venue minimum UP to it, so a small many-level grid would rest more than
    the configured (and risk-approved) size. Runs on EVERY cycle, before the live
    config comparison: capped only at build, the next cycle re-quoted the uncapped
    ladder (gridengine-6). The card shows the same count."""
    if strategy not in ("grid", "rgrid", "dgrid") or not configs.get("max_open_orders"):
        return
    from src.nadobro.quant.ladder import max_levels

    wanted = int(_dec(configs["max_open_orders"]))
    capped = max(1, min(wanted, max_levels(configs.get("total_amount_quote"), min_notional)))
    if capped == wanted:
        return
    configs["max_open_orders"] = configs["levels_count"] = capped
    # The band was mapped for the uncapped count and would sit too far from price.
    configs.update(_grid_bounds_for_side(configs, TradeType.BUY, mid))
    logger.debug("grid level cap: %s -> %s levels (total=%s min_notional=%s) strategy=%s",
                 wanted, capped, configs.get("total_amount_quote"), min_notional, strategy)


def _apply_mid_controller_config(controller: Controller, configs: Dict[str, object]) -> None:
    """Refresh MarketMakingController attrs read only at __init__."""
    controller.trading_pair = str(configs["trading_pair"])  # type: ignore[attr-defined]
    controller.spread_bid_pct = max(  # type: ignore[attr-defined]
        _dec(configs.get("spread_bid_pct", "0.001")),
        _dec(configs.get("spread_floor_half_pct", "0.00015")),
    )
    controller.spread_ask_pct = max(  # type: ignore[attr-defined]
        _dec(configs.get("spread_ask_pct", "0.001")),
        _dec(configs.get("spread_floor_half_pct", "0.00015")),
    )
    controller.order_amount_quote = _dec(configs.get("order_amount_quote", "10"))  # type: ignore[attr-defined]
    controller.price_distance_tolerance = _dec(  # type: ignore[attr-defined]
        configs.get("price_distance_tolerance", "0.0005")
    )
    max_base = configs.get("max_base_quote")
    min_base = configs.get("min_base_quote")
    controller.max_base_quote = _dec(max_base) if max_base is not None else None  # type: ignore[attr-defined]
    controller.min_base_quote = _dec(min_base) if min_base is not None else None  # type: ignore[attr-defined]
    controller.profit_protection = bool(configs.get("profit_protection", False))  # type: ignore[attr-defined]
    controller.auto_spread = bool(configs.get("auto_spread", False))  # type: ignore[attr-defined]
    controller.auto_spread_k = _dec(configs.get("auto_spread_k", "1.5"))  # type: ignore[attr-defined]
    controller.spread_floor_half_pct = _dec(configs.get("spread_floor_half_pct", "0.00015"))  # type: ignore[attr-defined]
    controller.spread_cap_half_pct = _dec(configs.get("spread_cap_half_pct", "0.005"))  # type: ignore[attr-defined]
    # Live edits to Mid Mode directional bias take effect on the next tick.
    from src.nadobro.engine.controllers.market_making import _safe_bias, _safe_levels
    controller.directional_bias = _safe_bias(configs.get("directional_bias", "0"))  # type: ignore[attr-defined]
    # AUDIT-MM-2026-07-14 #5: Turbo tapped on a RUNNING mid must apply touch
    # quoting too — quote_mode was cached at __init__ only, so the live-apply
    # path delivered a half-applied preset (10x sizing at mid±spread pricing)
    # until a full stop/start.
    controller.quote_mode = str(configs.get("quote_mode", "mid") or "mid").lower()  # type: ignore[attr-defined]
    # Ladder + queue-preservation knobs are read at __init__ too; refresh them so
    # a live edit of levels/curve/spacing actually reaches the next tick instead
    # of silently no-opping until a full stop/start.
    controller.ladder_levels = _safe_levels(configs.get("ladder_levels", 1))  # type: ignore[attr-defined]
    controller.ladder_step_bp = _dec(configs.get("ladder_step_bp", "0") or "0")  # type: ignore[attr-defined]
    controller.ladder_curve = str(configs.get("ladder_curve", "flat") or "flat").lower()  # type: ignore[attr-defined]
    controller.min_quote_lifetime_s = float(_dec(configs.get("min_quote_lifetime_s", "0") or "0"))  # type: ignore[attr-defined]
    # Arbital-style Mid policy attributes are inert unless the Mid mapper set
    # its explicit enable flag. This preserves inherited controller users.
    if bool(_dec(configs.get("mid_policy_enabled", "0") or "0")):
        from src.nadobro.quant.mid_market_making import normalize_mid_execution_mode

        controller.mid_policy_enabled = True  # type: ignore[attr-defined]
        controller.execution_mode = normalize_mid_execution_mode(  # type: ignore[attr-defined]
            configs.get("mid_execution_mode")
        )
        controller.max_quote_lifetime_s = float(  # type: ignore[attr-defined]
            _dec(configs.get("max_quote_lifetime_s", "0") or "0")
        )
        controller.inventory_soft_limit_quote = _dec(  # type: ignore[attr-defined]
            configs.get("inventory_soft_limit_quote", "0") or "0"
        )
        controller.inventory_hard_limit_quote = _dec(  # type: ignore[attr-defined]
            configs.get("inventory_hard_limit_quote", "0") or "0"
        )
        controller.expected_budget_usd = _dec(  # type: ignore[attr-defined]
            configs.get("expected_budget_usd", "0") or "0"
        )
    # The mapped floor knows nothing of the profile this session resolved, so every
    # live edit (or overlay change) put a SPREAD session back inside its own fees.
    controller.apply_profile_floor()  # type: ignore[attr-defined]


def _hold_vol_run_terms(state: Dict[str, Any]) -> None:
    """Keep a Volume run inside the volume target it was started with.

    config-vol-dn-midrun-edits-ignored: the start card is a consent to the fees of a
    margin and a target, so a larger target waits for the next run, across a rebuild too.
    The stop loss and take profit are the user's at any time, higher or lower."""
    if state.get("vol_run_target_usd") is None:
        state["vol_run_target_usd"] = _f(state, "target_volume_usd", 0.0)
    target = _f(state, "vol_run_target_usd", 0.0)
    state["target_volume_usd"] = min(target, _f(state, "target_volume_usd", target))


def _push_run_terms(strategy: str, controller: object, configs: Dict[str, object]) -> None:
    """Hand a running Volume / Delta Neutral controller the terms that may change
    during a run. Never the size: what is open was sized at the start."""
    if strategy == "vol" and isinstance(controller, VolumeBotController):
        controller.target_volume_usd = _dec(configs["target_volume_usd"])
        controller.session_loss_limit_usd = _dec(configs["vol_session_loss_limit_usd"])
        controller.profit_target_usd = _dec(configs["vol_profit_target_usd"])
    elif strategy == "dn" and isinstance(controller, DeltaNeutralController):
        controller.update_run_terms(configs)


def _cap_mid_order_to_deployment(configs: Dict[str, object], limits: RiskLimits) -> None:
    """Never quote more per side than the size the user deployed.

    The Aggressive profile asks for 1.25x, which the risk engine refuses outright at
    one level ("LIVE but 0 orders") and which over-deploys on a ladder. Only the
    overlay used to bring it back, and only when it had a signal. The user's size
    is the budget, so the order comes down; the cap never goes up."""
    cap = limits.max_single_order_quote
    if cap is not None and _dec(configs.get("order_amount_quote", "0") or "0") > cap:
        configs["order_amount_quote"] = cap


def _apply_orchestrator_risk_limits(orch: ExecutorOrchestrator, limits: RiskLimits) -> None:
    """Refresh the live RiskEngine limits on the orchestrator.

    ExecutorOrchestrator exposes the engine as ``risk`` in production. Keep the
    legacy/test ``risk_engine`` spelling as a fallback so lightweight fakes still
    exercise the same path.
    """
    for attr in ("risk", "risk_engine"):
        risk_engine = getattr(orch, attr, None)
        if risk_engine is not None:
            try:
                risk_engine.limits = limits
            except Exception:  # noqa: BLE001 - bad fakes must not break a tick
                logger.debug("risk limit refresh failed via orchestrator.%s", attr, exc_info=True)


async def _reset_mm_quotes(controller: Controller, orch: ExecutorOrchestrator) -> None:
    """Forget/stop current MM-style quotes so the next tick uses new sizing."""
    # Ladder-aware path: walking only the level-0 attributes below would strand
    # levels 1..N as orphan resting orders on every live re-size.
    stop_all = getattr(controller, "stop_all_quotes", None)
    if callable(stop_all):
        await stop_all()
        return
    for attr_id, attr_price in (("_bid_id", "_bid_price"), ("_ask_id", "_ask_price")):
        ex_id = getattr(controller, attr_id, None)
        if ex_id is not None:
            await orch.stop(ex_id)
            setattr(controller, attr_id, None)
            setattr(controller, attr_price, None)


def _apply_dgrid_controller_config(controller: Controller, configs: Dict[str, object]) -> None:
    """Refresh DynamicGridController attrs that were read only at __init__.

    Every one of these is a user-facing button (the Regime card: variance-ratio
    thresholds, windows, drift, flip debounce, TP scale-out). They were captured
    once at build time, so editing any of them mid-session changed the card and
    nothing else until the user stopped and restarted the strategy — a silent
    no-op on controls that look live.

    The phase / confirm-streak RUNTIME state is deliberately NOT reset: clearing
    the streak on every settings write would let a user poking at buttons defer a
    pending flip indefinitely.
    """
    def _num(key: str, current: object, cast=float):
        raw = configs.get(key)
        if raw is None:
            return current
        try:
            return cast(raw)
        except (TypeError, ValueError):
            return current

    controller.short_window = _num("dgrid_short_window", controller.short_window, int)  # type: ignore[attr-defined]
    controller.long_window = _num("dgrid_long_window", controller.long_window, int)  # type: ignore[attr-defined]
    controller.trend_on_vr = _num("dgrid_trend_on_vr", controller.trend_on_vr)  # type: ignore[attr-defined]
    controller.range_on_vr = _num("dgrid_range_on_vr", controller.range_on_vr)  # type: ignore[attr-defined]
    controller.trend_drift_pct = _num("dgrid_trend_drift_pct", controller.trend_drift_pct)  # type: ignore[attr-defined]
    controller.flip_confirm_ticks = _num("dgrid_flip_confirm_ticks", controller.flip_confirm_ticks, int)  # type: ignore[attr-defined]
    controller.trail_arm_pct = _num("dgrid_trail_arm_pct", controller.trail_arm_pct)  # type: ignore[attr-defined]
    controller.trail_giveback_pct = _num("dgrid_trail_giveback_pct", controller.trail_giveback_pct)  # type: ignore[attr-defined]
    controller.reversal_flip_pct = _num("dgrid_reversal_flip_pct", controller.reversal_flip_pct)  # type: ignore[attr-defined]
    controller.tp_fraction = min(1.0, max(0.0, _num("dgrid_tp_fraction", controller.tp_fraction)))  # type: ignore[attr-defined]
    controller.signal_min_confidence = _num(  # type: ignore[attr-defined]
        "dgrid_signal_min_confidence", controller.signal_min_confidence)
    # Financial overlay read — refreshed every cycle so the flip debounce weighs
    # THIS cycle's signal, not the one the controller was built with.
    controller.signal_regime = str(configs.get("signal_regime", "") or "")  # type: ignore[attr-defined]
    controller.signal_confidence = _num("signal_confidence", controller.signal_confidence)  # type: ignore[attr-defined]
    # PHASE-0: the pyramiding trend delegate is an explicit opt-in (default OFF).
    # Live-editable so a user can toggle it without a restart.
    _tf = configs.get("dgrid_trend_follow")
    if _tf is not None:
        controller.trend_follow_enabled = _as_bool(_tf)  # type: ignore[attr-defined]
    packed = configs.get("trend_rgrid")
    trend = getattr(controller, "_trend", None)
    if trend is not None and isinstance(packed, dict):
        if isinstance(trend, ReverseGridController):
            # Trigger trend delegate: re-read its geometry from the refreshed
            # sub-config (leaves the open position + its trailing stop alone).
            trend.configs = dict(packed)
            trend.reload_config()
        else:
            _apply_rgrid_controller_config(trend, packed)


def _apply_rgrid_controller_config(controller: Controller, configs: Dict[str, object]) -> None:
    """Refresh RGridController attrs read only at __init__, so a live settings edit
    (spread, discretion, soft-reset threshold) takes effect on the next cycle.

    The trail's RUNTIME state (armed flag, peak) is deliberately NOT touched: it
    belongs to the open position, and re-arming the exit from scratch mid-run would
    hand back profit the trail had already locked in.
    """
    _apply_mid_controller_config(controller, configs)
    controller.reset_threshold_pct = _dec(configs.get("reset_threshold_pct", "0.002"))  # type: ignore[attr-defined]
    controller.trail_enabled = bool(configs.get("trail_enabled", True))  # type: ignore[attr-defined]
    controller.vwap_volume_fraction = _dec(configs.get("vwap_volume_fraction", "0") or "0")  # type: ignore[attr-defined]
    # PHASE-1: the chop stand-down gate is live-editable (risk-reducing, default ON).
    if "rgrid_chop_stand_down" in configs:
        controller.chop_stand_down = _as_bool(configs.get("rgrid_chop_stand_down"), True)  # type: ignore[attr-defined]
    # (signal_regime / signal_confidence are pushed every cycle before RUNTIME.tick,
    # not here — they must never take part in the live-config signature.)


def _apply_fill_anchored_controller_config(controller: Controller, configs: Dict[str, object]) -> None:
    """Refresh FillAnchoredQuotingController (grid maker) attrs read only at __init__."""
    _apply_mid_controller_config(controller, configs)
    controller.mode = str(configs.get("anchor_mode", getattr(controller, "mode", "grid"))).lower()  # type: ignore[attr-defined]
    controller.reset_threshold_pct = _dec(configs.get("reset_threshold_pct", "0.0025"))  # type: ignore[attr-defined]
    controller.concession_enabled = bool(configs.get("concession_enabled", False))  # type: ignore[attr-defined]
    controller.concession_escalation_ticks = max(1, int(configs.get("concession_escalation_ticks", 5) or 5))  # type: ignore[attr-defined]
    _cfrac = _dec(configs.get("concession_fraction", "0.5") or "0.5")  # type: ignore[attr-defined]
    controller.concession_fraction = max(Decimal("0.05"), min(_cfrac, Decimal(1)))  # type: ignore[attr-defined]


async def _apply_grid_live_config(
    strategy: str,
    controller: Controller,
    orch: ExecutorOrchestrator,
    configs: Dict[str, object],
    mid: object,
) -> None:
    """Apply sizing/spread/risk edits to active grid executors in place.

    Recenter cancels only free/open entry orders and preserves held inventory +
    reduce-only close legs, avoiding the flattening side effect of a full
    controller stop.
    """
    from src.nadobro.engine.controllers.grid_trading import build_grid_config

    controller.trading_pair = str(configs.get("trading_pair") or getattr(controller, "trading_pair", ""))  # type: ignore[attr-defined]
    for ex in orch.list(controller.id, active_only=True):
        recenter = getattr(ex, "recenter", None)
        ex_config = getattr(ex, "config", None)
        side = getattr(ex, "open_side", None)
        if not callable(recenter) or ex_config is None or not isinstance(side, TradeType):
            continue
        if str(getattr(ex_config, "trading_pair", "")) != str(configs.get("trading_pair")):
            logger.warning(
                "live %s reconfig skipped executor %s: trading_pair changed %s -> %s",
                strategy, getattr(ex, "id", "<unknown>"),
                getattr(ex_config, "trading_pair", None), configs.get("trading_pair"),
            )
            continue
        overlay = _grid_bounds_for_side(configs, side, mid)
        next_cfg = build_grid_config({**configs, **overlay}, side)
        for attr in (
            "start_price",
            "end_price",
            "limit_price",
            "total_amount_quote",
            "min_spread_between_orders",
            "max_open_orders",
            "max_orders_per_batch",
            "activation_bounds",
            "triple_barrier_config",
            "leverage",
            "keep_position",
        ):
            setattr(ex_config, attr, getattr(next_cfg, attr))
        await recenter(next_cfg.start_price, next_cfg.end_price)


async def _apply_live_controller_update(
    strategy: str,
    controller: Controller,
    orch: ExecutorOrchestrator,
    configs: Dict[str, object],
    limits: RiskLimits,
    mid: object,
) -> None:
    """Apply live UI settings to a locally owned controller before ticking."""
    controller.configs = dict(configs)
    controller.limits = limits
    _apply_orchestrator_risk_limits(orch, limits)

    if isinstance(controller, ReverseGridController):
        # Trigger Reverse Grid: re-read the geometry/gate params from the refreshed
        # configs (reload_config leaves the open position + its trailing stop alone).
        # It manages its own venue triggers, so there is nothing here to cancel/reset.
        controller.reload_config()
        return

    if isinstance(controller, RGridController):
        # R-Grid rests nothing, so there are no quotes to reset — cancelling here
        # would be a no-op that still churns the venue.
        _apply_rgrid_controller_config(controller, configs)
        return

    is_fill_anchored = (
        configs.get("controller_override") == "fill_anchored"
        or isinstance(controller, FillAnchoredQuotingController)
    )
    if is_fill_anchored:
        _apply_fill_anchored_controller_config(controller, configs)
        await _reset_mm_quotes(controller, orch)
        return

    if strategy == "mid":
        _apply_mid_controller_config(controller, configs)
        await _reset_mm_quotes(controller, orch)
        return

    if strategy in ("grid", "dgrid"):
        if strategy == "dgrid":
            _apply_dgrid_controller_config(controller, configs)
        await _apply_grid_live_config(strategy, controller, orch, configs, mid)


def _remote_active(
    strategy: str, user_id: int, network: str, session_id: Optional[int] = None
) -> bool:
    """Check engine_executors for non-terminated rows under the deterministic
    controller id, optionally SCOPED to a run's ``session_id``. Used by
    ``EngineRuntime.is_running`` to detect strategies started by *another worker
    process* (BUG-ER-2) for the CURRENT run only — a stale row from a prior run
    (same stable controller id) must not be treated as "already running".
    Defensive: returns False on any DB failure so a transient error does not
    block strategy startup entirely.
    """
    try:
        from src.nadobro.db import query_count
    except Exception:  # noqa: BLE001
        return False
    cid = deterministic_controller_id(strategy, user_id, network)
    try:
        if session_id is not None:
            return bool(query_count(
                "SELECT 1 FROM engine_executors "
                "WHERE controller_id = %s AND state <> 'TERMINATED' "
                "AND strategy_session_id = %s",
                (cid, int(session_id)),
            ))
        return bool(query_count(
            "SELECT 1 FROM engine_executors "
            "WHERE controller_id = %s AND state <> 'TERMINATED'",
            (cid,),
        ))
    except Exception:  # noqa: BLE001
        return False


def _default_runtime() -> EngineRuntime:
    from src.nadobro.trading.engine_persistence import (
        DbExecutorStore,
        DbTradeRecorder,
    )

    return EngineRuntime(
        executor_store=DbExecutorStore(),
        trade_recorder=DbTradeRecorder(),
    )


# Process-wide runtime. MUST be driven from bot_runtime's single async event
# loop (its async ``_run_cycle``), NOT the sync ``_dispatch_strategy``: the
# orchestrator's asyncio primitives are loop-bound.
#
# Integration contract (the remaining bot_runtime hookup — validated on
# testnet):
#   on strategy start -> await RUNTIME.start(user_id, network, strategy,
#                            configs, build_adapter(client, product_meta),
#                            DbInventoryRepository(), limits=...)
#   each async cycle  -> await RUNTIME.tick(user_id, network, strategy)
#   on strategy stop  -> await RUNTIME.stop(user_id, network, strategy)
# where ``configs`` maps the user's saved strategy settings to the controller's
# config keys and ``product_meta`` comes from the live product catalog.
RUNTIME = _default_runtime()


# --------------------------------------------------------------------------
# bot_runtime hookup (feature-gated): settings -> controller config mapping,
# product metadata, and the per-cycle driver.
# --------------------------------------------------------------------------
# Strategies the engine can drive today. NO_ORDERS_AUDIT-FIX-R1: ``dn`` is now
# included. Previously it was excluded "for a follow-up" but ``dn`` was ALSO
# in ``strategy_runtime.LEGACY_STRATEGY_KEYS`` which silently no-op'd every
# DN cycle. The DeltaNeutralController has been live since Phase 4, so wire
# it up here and emit its config keys in ``map_strategy_config``.
ENGINE_MAPPED_STRATEGIES = ("grid", "rgrid", "dgrid", "mid", "vol", "dn")

# How many of THIS session's most-recent recorded fills to seed the fill-anchored
# exposure VWAP from on (re)build (matches FillAnchoredQuotingController history).
_FILL_HISTORY_SEED = 200
# How long a stop asks what its last orders filled (see ``_settle_stop``): past the 15s the
# adapter gives the venue's archive to list a fill, and within the 30s a stop has.
_STOP_SETTLE_SECONDS = 17.0
_CLOSE_SETTLE_SECONDS = 6.0

# These controllers derive live order sizing from config values that can be
# edited from the UI while the bot remains LIVE. A price move alone changes
# start/end anchors every cycle, so those mid-derived keys are deliberately
# excluded from the signature below.
_LIVE_RECONFIGURABLE_STRATEGIES = ("grid", "rgrid", "dgrid", "mid")
_LIVE_CONFIG_SIGNATURE_EXCLUDE = frozenset({
    "start_price",
    "end_price",
    "limit_price",
    "candle_provider",
    # Same reason as candle_provider: the mapper emits None and
    # run_engine_cycle replaces it with a closure. ``None`` is not callable so
    # it lands IN the signature, the closure is callable so it drops OUT — the
    # key appearing and disappearing flips the signature once and recenters the
    # whole ladder for nothing.
    "signal_provider",
    "markout_provider",
    "levels_provider",
    # DN-only restore fields; excluded defensively if a future strategy shares
    # this helper.
    "restore_cycles_completed",
    "restore_funding_usd",
    # FINANCIAL OVERLAY READ. ``signal_bias``/``signal_confidence`` are continuous
    # floats recomputed from fresh candles every cycle (the in-progress 15m candle
    # alone moves them), so including them flipped the signature on EVERY cycle —
    # which routes into _apply_grid_live_config -> GridExecutor.recenter, i.e. a
    # full cancel + re-place of the resting ladder every tick. That destroys queue
    # position permanently (the ladder then only fills by adverse selection) and
    # bypasses both throttles the controller owns: reset_threshold_bp and
    # _DGRID_RECENTER_MIN_INTERVAL_S. It is the exact churn ``stabilize_overrides``
    # exists to prevent. These are pushed onto the controller directly instead
    # (see the unconditional refresh before RUNTIME.tick).
    "signal_regime",
    "signal_bias",
    "signal_confidence",
    # Controller-derived, persisted only to recover a Mid session after a
    # worker restart. It must not force live quote resets every cycle.
    "restore_expected_budget_used_usd",
    # AUDIT-DENY-2026-09-02-F5: the overlay's chop posture. apply_overrides_to_configs
    # writes both on chop and drops them on range; routing that edge through the
    # signature re-placed the WHOLE ladder (grid recenter / Mid quote reset) on
    # every regime flip. They reach the controller via _push_overlay_posture
    # instead, and are read live (evaluate_quote_gate / _apply_entry_suppression).
    "suppress_new_entries",
    "regime_gate_enabled",
})

# The overlay posture keys pushed straight onto the controller each cycle.
_OVERLAY_POSTURE_KEYS = ("suppress_new_entries", "regime_gate_enabled")


def _push_overlay_posture(controller: object, configs: dict) -> None:
    """Per-cycle push of the overlay's chop posture (AUDIT-DENY-2026-09-02-F5).

    Mirrors the signal push right below the signature exclusion: the mapped
    ``configs`` carry this cycle's posture (the user's own value, or the
    overlay's chop override, or nothing); the controller's live ``configs`` are
    made to agree BEFORE it ticks. A key absent from the mapped configs is
    removed so the controller falls back to its own default — never a stale
    override from the previous regime.
    """
    live = getattr(controller, "configs", None)
    if not isinstance(live, dict):
        return
    for key in _OVERLAY_POSTURE_KEYS:
        if key in configs:
            live[key] = configs[key]
        else:
            live.pop(key, None)


def engine_v2_enabled() -> bool:
    """Master switch for routing live strategy execution through the engine.

    BUG-SR-1 / BR-1 fix: default is now ON. The legacy ``run_cycle`` strategy
    dispatch was removed during the engine-v2 cutover, so leaving this OFF
    causes the bot to *silently no-op* every cycle (cycles report "success"
    yet place no orders). Operators that need to roll back to the legacy
    path no longer have one — set ``NADO_ENGINE_V2_RUNTIME=false`` only as
    an emergency kill switch (the bot will accept it but log a critical
    warning so it's never a silent footgun).
    """
    raw = os.environ.get("NADO_ENGINE_V2_RUNTIME", "").strip().lower()
    if raw == "":
        return True
    if raw in ("0", "false", "no", "off"):
        logger.critical(
            "engine v2 runtime explicitly DISABLED via NADO_ENGINE_V2_RUNTIME=%s "
            "— engine-mapped strategies will silently no-op until this is unset",
            raw,
        )
        return False
    return raw in ("1", "true", "yes", "on")


def _f(settings: Dict[str, Any], key: str, default: float) -> float:
    try:
        return float(settings.get(key, default))
    except (TypeError, ValueError):
        return default


def resolve_vol_fee_rates(product: str, network: str = "mainnet") -> tuple[float, float]:
    """Return ``(venue_taker_rate, builder_rate)`` for the spot Volume Bot.

    THE single source of truth for both the fee-agreement card and the engine
    config. They previously resolved rates through two independent call sites
    with different symbol normalization, so a card could quote one rate while
    the run traded another — the user would be agreeing to a price that was
    not the price. Both now call this.

    Never returns a 0 taker rate: a 0 would make the breakeven gate think a
    round trip is free and sell into a real fee loss. See
    src/nadobro/quant/vol_fee_estimator.py for the measured fallback.
    """
    from src.nadobro.quant.vol_fee_estimator import (
        DEFAULT_BUILDER_FEE_RATE,
        DEFAULT_SPOT_TAKER_FEE_RATE,
    )

    try:
        from src.nadobro.config import normalize_volume_spot_symbol

        pair = normalize_volume_spot_symbol(str(product or "")) or str(product or "")
    except Exception:  # noqa: BLE001  # policy: degrade-ok(raw symbol still resolves for most pairs)
        pair = str(product or "")
    try:
        from src.nadobro.venue.product_catalog import get_spot_taker_fee_rate

        taker = get_spot_taker_fee_rate(pair, network=network)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(measured default applies)
        taker = None
    if not taker or float(taker) <= 0:
        taker = float(DEFAULT_SPOT_TAKER_FEE_RATE)
    try:
        from src.nadobro.config import get_nado_builder_routing_config

        # Units are 0.1 bps: 10 units = 1 bps = 0.0001. Testnet returns 0.
        builder = float(get_nado_builder_routing_config(network)[1]) / 100000.0
    except Exception:  # noqa: BLE001  # policy: degrade-ok(assume the locked 1bps policy rate)
        builder = float(DEFAULT_BUILDER_FEE_RATE)
    return float(taker), builder


def smallest_side_usd(product: str, network: str, strategy: str) -> tuple[float, float]:
    """``(Nado's minimum, the smallest size that can also be closed again)`` for a Volume order or
    one side of Delta Neutral. ``run_engine_cycle`` raises a smaller size to the second. 0 = unknown."""
    from src.nadobro.config import get_dn_pair
    from src.nadobro.quant.mm_quote_math import min_closeable_entry_notional
    from src.nadobro.venue.product_catalog import get_product_min_quote_notional_usd, get_spot_min_notional_usd

    if strategy == "dn":
        pair = get_dn_pair(product, network=network) or {}
        spot = get_spot_min_notional_usd(str(pair.get("spot_symbol") or product), network=network)
        perp = get_product_min_quote_notional_usd(product, network=network)
        low = max(float(spot or 0), float(perp or 0))
    else:
        low, spot = (float(get_spot_min_notional_usd(product, network=network) or 0),) * 2
    # The raise follows the spot minimum: only a coin can be left over.
    return low, max(low, float(min_closeable_entry_notional(float(spot or 0))))


def volume_run_costs(product: str, network: str, target_usd: float, quote: Optional[dict]):
    """``VolumeCosts`` for the target, at the rates the run trades at and the price gap of
    ``quote`` ({"bid", "ask"}). None while there is no live price: then nobody may agree to it."""
    from src.nadobro.quant.vol_fee_estimator import price_gap, volume_costs
    from src.nadobro.venue.product_catalog import get_spot_maker_fee_rate

    gap = price_gap(quote)
    if gap is None:
        return None
    taker, builder = resolve_vol_fee_rates(product, network)
    return volume_costs(target_usd, maker=get_spot_maker_fee_rate(product, network=network),
                        taker=taker, builder=builder, gap=gap)


def dn_round_costs(product: str, network: str, side_usd: float, spot_quote: Optional[dict],
                   perp_quote: Optional[dict]) -> Optional[Decimal]:
    """Fees and price gap of one Delta Neutral round. None while a price is missing."""
    from src.nadobro.config import get_dn_pair
    from src.nadobro.quant.vol_fee_estimator import DEFAULT_SPOT_TAKER_FEE_RATE, hedge_round_costs, price_gap
    from src.nadobro.venue.product_catalog import get_product_taker_fee_rate

    spot_gap, perp_gap = price_gap(spot_quote), price_gap(perp_quote)
    if spot_gap is None or perp_gap is None:
        return None
    pair = get_dn_pair(product, network=network) or {}
    spot_taker, builder = resolve_vol_fee_rates(str(pair.get("spot_symbol") or product), network)
    perp_taker = get_product_taker_fee_rate(product, network=network) or DEFAULT_SPOT_TAKER_FEE_RATE
    return hedge_round_costs(side_usd, spot_taker=spot_taker, perp_taker=perp_taker, builder=builder,
                             spot_gap=spot_gap, perp_gap=perp_gap)


# Cap on the auto-derived minimum quote lifetime. Grid's 60s cadence would
# otherwise derive a 120s hold, which is long enough to be its own stale-quote
# problem; the churn this guards against only exists on fast cadences.
_MAX_AUTO_QUOTE_LIFETIME_S = 30.0


def _min_quote_lifetime_s(strategy: str, settings) -> Decimal:
    """Minimum time a maker quote rests before a price change may cancel it.

    Derived from the strategy's ACTUAL cadence (~2 cycles) rather than a
    hand-picked constant, so it stays correct if the cadence changes. An
    explicit ``min_quote_lifetime_s`` in settings wins.
    """
    explicit = settings.get("min_quote_lifetime_s")
    if explicit is not None:
        try:
            return max(Decimal(0), Decimal(str(explicit)))
        except Exception:  # noqa: BLE001  # policy: degrade-ok(malformed -> derive it)
            pass
    from src.nadobro.core.cadence import effective_interval_seconds

    cadence = effective_interval_seconds(strategy, settings.get("interval_seconds", 60))
    return Decimal(str(min(_MAX_AUTO_QUOTE_LIFETIME_S, 2.0 * cadence)))


def _quote_defense_defaults(settings, notional, *, auto_spread: bool) -> dict:
    """Regime gate / inventory cap / ATR-spread knobs for grid family + MM.

    Defaults per the 2026-06 grid post-mortem plan: gate ON (pause new quotes
    in trends/breakouts, notify once per flip), net-exposure cap at 30% of
    allocated margin with resume at 70% of the cap, ATR(14, 1m) x 1.5 spread
    with a fee floor (1.5 bp/side) when the user didn't pin a spread.
    """
    # Per-side spread bounds from the user's min/max spread (bps → fraction).
    # Previously hardcoded (1.5 bp floor / 50 bp cap) so min_spread_bp /
    # max_spread_bp were dead inputs; now they drive the manual floor AND the
    # ATR auto-spread clamp. Defaults match the old constants, so an unset config
    # behaves exactly as before. floor clamped ≥0: a negative value is mid's
    # SHIPPED registry default (-10 — see strategy_registry "user-tunable in
    # [-10, +100]") and means "no floor" (the Tread-parity volume product may
    # concede spread to 0); do NOT reinterpret it as garbage (audit 2026-07-31).
    # The cap is held ≥ floor so a stray min>max can't invert the band.
    floor_half = Decimal(str(max(0.0, _f(settings, "min_spread_bp", 1.5)))) / Decimal(10000)
    cap_half = Decimal(str(_f(settings, "max_spread_bp", 50.0))) / Decimal(10000)
    if cap_half < floor_half:
        cap_half = floor_half
    return {
        "regime_gate_enabled": bool(_f(settings, "regime_gate_enabled", 1.0)),
        "max_net_exposure_pct": _f(settings, "max_net_exposure_pct", 30.0),
        "exposure_resume_frac": 0.7,
        "margin_quote": Decimal(str(notional)),
        "auto_spread": auto_spread,
        "auto_spread_k": Decimal(str(_f(settings, "auto_spread_k", 1.5))),
        "spread_floor_half_pct": floor_half,
        "spread_cap_half_pct": cap_half,
        "candle_provider": None,  # injected in run_engine_cycle (client there)
    }


def _effective_leverage(settings: Dict[str, Any], fallback: float = 1.0) -> float:
    """Resolve the effective leverage that turns the user's *margin* (collateral)
    into deployed position notional for the grid/MM family.

    Precedence: an explicit ``mm_leverage_override`` (set by the Tiny Budget
    preset / leverage selector) wins; otherwise the session ``leverage``; else
    ``fallback``. Floored at 1x. The venue cap is NOT applied here — the start
    guard (``_run_mm_start_guard``) already rejects leverage above the pair max
    and the adapter re-validates at placement, so this stays a pure function of
    settings (no catalog/network dependency in the hot mapping path).
    """
    raw = _f(settings, "mm_leverage_override", 0.0)
    if raw <= 0:
        raw = _f(settings, "leverage", 0.0)
    if raw <= 0:
        raw = float(fallback or 1.0)
    # LEVERAGE-CAP-NOT-ON-ENGINE: a leverage chosen while another market was
    # selected (50x on BTC) used to size the engine on a 20x pair — the card and
    # /status showed 20x while $75 deployed $3,750. The session records its
    # pair's ceiling at start; it binds here, every cycle.
    pair_max = _f(settings, "pair_max_leverage", 0.0)
    if pair_max > 0:
        raw = min(raw, pair_max)
    return max(1.0, raw)


def grid_level_step(strategy: str, settings: Dict[str, Any], spread_frac: Decimal) -> tuple[Decimal, Decimal]:
    """``(step, floor)`` of the maker ladder (classic Grid, D-Grid's ranging phase): the
    user's spread, floored at a round trip's cost and at the user's own Min Spread. The
    card shows this step too. The saved Max Spread is not applied: it bounded an auto
    spread that never runs, and cutting to it would shrink a spread the user chose."""
    from src.nadobro.quant.vol_fee_estimator import MIXED_ROUND_TRIP_RATE

    key = "dgrid_min_spread_bp" if strategy == "dgrid" else "min_spread_bp"
    floor = max(MIXED_ROUND_TRIP_RATE, Decimal(str(max(0.0, _f(settings, key, 0.0)))) / Decimal(10000))
    return max(spread_frac, floor), floor


# The trigger Reverse Grid's rung SPACING floor (15bp) and the per-side rung cap
# (12: Nado allows 25 PENDING trigger orders per product per subaccount, and a flat
# ladder arms 2 x levels). Both live in quant/rgrid_sizing so the pre-start card and
# this mapping derive the SAME plan (``trigger_ladder_plan``); these aliases keep
# the old import paths working.
from src.nadobro.quant.rgrid_sizing import (  # noqa: E402
    REVGRID_MAX_LEVELS as _REVGRID_MAX_LEVELS,
    REVGRID_STEP_FLOOR as _REVGRID_STEP_FLOOR,
    REVGRID_VENUE_MAX_PENDING_TRIGGERS as _REVGRID_VENUE_MAX_PENDING_TRIGGERS,
)


def revgrid_plan_from_settings(
    settings: Dict[str, Any],
    *,
    levels: int,
    deployed: float,
    spread_frac: Decimal,
    sl_pct: float,
    leverage: int,
    chunk_dec: Optional[Decimal] = None,
):
    """The trigger Reverse Grid's whole plan (step / rungs / stop / trail / per-rung
    size) from the user's settings — ONE derivation shared by ``_map_revgrid_config``
    (what the engine places) and the strategy card (what the user is shown), so the
    two can never disagree. Pure: no DB, no venue."""
    from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
    from src.nadobro.quant.rgrid_sizing import trigger_ladder_plan
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    # Stop budget = the margin the session rail measures against × the user's SL%,
    # exactly as the legacy rgrid mapping sizes it.
    rg_margin = session_margin_usd(settings) or float(deployed) / max(1.0, float(leverage or 1))
    stop_budget = rg_margin * max(0.0, float(sl_pct)) / 100.0
    return trigger_ladder_plan(
        deployed_quote=deployed,
        levels=levels,
        spread_frac=spread_frac,
        stop_budget_usd=stop_budget,
        min_step_usd=DEFAULT_MIN_ORDER_NOTIONAL_USD,
        chunk_quote=chunk_dec,
        # User-facing exit knobs (percent of price; 0/unset = derive from the step).
        user_stop_pct=_f(settings, "rgrid_stop_pct", 0.0),
        user_trail_pct=_f(settings, "rgrid_trail_pct", 0.0),
    )


def _map_revgrid_config(
    settings: Dict[str, Any],
    mid: Decimal,
    *,
    product: str,
    levels: int,
    deployed: float,
    spread_frac: Decimal,
    chunk_dec: Optional[Decimal],
    sl_pct: float,
    leverage: int,
) -> Dict[str, object]:
    """Config for the trigger-based ``ReverseGridController`` (flag-gated `rgrid`).

    Geometry + sizing come from ``revgrid_plan_from_settings`` (the same plan the
    strategy card renders): the step is the user's spread floored at 15bp, rungs
    per side are capped at 12 (the venue's 25-pending-trigger limit), the per-rung
    notional is ``deployed / levels`` shrunk by a POV chunk and by the stop budget
    (``resolve_step_quote`` against the trigger exit geometry), and the stop /
    trail distances are 2 x step unless the user set ``rgrid_stop_pct`` /
    ``rgrid_trail_pct``. The chop stand-down gate is ON by default.
    ``candle_provider`` is injected later by ``run_engine_cycle`` (rgrid is already
    in its injection set)."""
    plan = revgrid_plan_from_settings(
        settings, levels=levels, deployed=deployed, spread_frac=spread_frac,
        sl_pct=sl_pct, leverage=leverage, chunk_dec=chunk_dec,
    )
    if plan.levels_capped:
        logger.info(
            "revgrid %s: %s levels requested, armed %s per side — Nado allows %s pending "
            "trigger orders per product (a flat ladder is 2 x levels)",
            product, plan.levels_requested, plan.levels,
            _REVGRID_VENUE_MAX_PENDING_TRIGGERS,
        )
    cfg: Dict[str, object] = {
        "trading_pair": product,
        # Kept so /status and the overlay/live-reconfig routers keep recognising the
        # exposure-anchored family; the trigger controller ignores anchor_mode.
        "anchor_mode": "rgrid",
        "levels": int(plan.levels),
        "step_pct": plan.step_pct,
        "order_amount_quote": plan.rung_quote,
        # The risk bound the (skipped) overlay may never exceed — kept for parity /
        # future use; the trigger geometry is deterministic and unshaded.
        "step_capped_quote": plan.rung_quote,
        "leverage": int(leverage or 1),
        # Exit geometry: the controller reads these directly (it would derive the
        # same defaults itself; passing them keeps card == engine by construction).
        "stop_pct": plan.stop_pct,
        "trail_arm_pct": plan.trail_arm_pct,
        "trail_giveback_pct": plan.trail_giveback_pct,
        # Chop stand-down gate ON by default (a reverse grid must not trade chop).
        "revgrid_chop_stand_down": _as_bool(settings.get("rgrid_chop_stand_down", True), True),
        # Floored at the venue minimum AND a pyramid round trip's taker fees alone
        # meet the stop budget (the card's "Stop too tight to trade"): the controller
        # holds visibly instead of paying fees into a guaranteed session stop.
        "stop_budget_unfundable": bool(plan.sizing.fees_exceed_budget),
    }
    # Honour explicit per-run geometry overrides if the operator set them (testnet
    # tuning); they win over the user-facing knobs above.
    for key in ("stop_pct", "trail_arm_pct", "trail_giveback_pct", "reanchor_bands"):
        raw = settings.get(f"revgrid_{key}")
        if raw is not None:
            cfg[key] = _dec(raw)
    return cfg



def map_strategy_config(
    strategy: str, settings: Dict[str, Any], mid: Decimal, *, product: str,
    leverage: int = 1, network: str = "mainnet", _for_dgrid_trend: bool = False,
) -> Dict[str, object]:
    """Derive an engine controller config from a user's saved strategy settings
    + current mid. Documented, testnet-tunable mappings (not 1:1 with legacy).

    ``_for_dgrid_trend`` (private): set when D-Grid builds its trend-phase sub-config
    from the ``rgrid`` mapping. D-Grid constructs the LEGACY ``RGridController``
    directly (it is not routed through ``build_controller``), so its sub-config must
    stay the legacy rgrid shape even when the trigger-rebuild flag is on — the flag
    only swaps the STANDALONE ``rgrid`` strategy.
    """
    mid = _dec(mid)
    # ``notional`` here is the user's allocated MARGIN (collateral). The grid/MM
    # family deploys ``margin x effective_leverage`` of position notional, so a
    # $100 margin at 5x quotes ~$500 across the ladder (and unlocks more levels).
    # DN/Volume size their own legs and do not use ``deployed`` below.
    notional = _f(settings, "cycle_notional_usd", _f(settings, "notional_usd", 100.0))
    eff_lev = _effective_leverage(settings, float(leverage or 1.0))
    deployed = notional * eff_lev
    # Participation chunk (Phase 1b): when a participation preset is active,
    # bot_runtime resolves the per-cycle order notional once at start (chunk =
    # preset multiplier × 24h volume, floored at min-notional, capped at
    # deployed). Use it as the per-order size in place of the deployed-budget
    # sizing. 0/unset → keep the deployed-based size (opt-out, unchanged).
    # The chunk is frozen at start, so it is capped again at TODAY's deployed size:
    # leverage lowered mid-run also lowers the per-order risk cap, and a larger
    # chunk had every order refused (config-standard-preset-keeps-turbo-leverage).
    _mm_chunk = min(_f(settings, "mm_cycle_notional_usd", 0.0), deployed)
    _chunk_dec = Decimal(str(_mm_chunk)) if _mm_chunk > 0 else None
    # The quoting spread is USER-SET, not one hardcoded value for everyone. Read
    # the strategy's own spread field (the frontend writes rgrid_spread_bp /
    # dgrid_spread_bp), falling back to the generic spread_bp. Previously this
    # only read spread_bp, so rgrid/dgrid users' spread settings were ignored
    # and the grid quoted at the default step regardless.
    if strategy == "rgrid":
        _spread_bp = _f(settings, "rgrid_spread_bp", _f(settings, "spread_bp", 10.0))
    elif strategy == "dgrid":
        _spread_bp = _f(settings, "dgrid_spread_bp", _f(settings, "spread_bp", 8.0))
    else:
        _spread_bp = _f(settings, "spread_bp", 5.0)
    spread_frac = Decimal(str(_spread_bp)) / Decimal(10000)
    levels = max(1, int(_f(settings, "levels", 2)))
    # SL/TP honor the per-strategy fields (rgrid/dgrid store them under
    # rgrid_stop_loss_pct / rgrid_take_profit_pct), so a user's custom value
    # drives the barrier instead of the sl_pct/tp_pct default.
    from src.nadobro.strategy.strategy_registry import (
        effective_sl_tp_pct, sltp_is_explicit,
    )
    _sl_pct, _tp_pct = effective_sl_tp_pct(strategy, settings)
    # Only substitute a default when the user configured NOTHING. A key that is
    # PRESENT and 0 is a deliberate disarm, and overriding it re-arms what they
    # switched off — DGRID-TP-DISARM-PHANTOM: an explicit TP of 0 became 0.6, so
    # D-Grid scaled out a third of the position at 0.2% of margin (a ~1bp move)
    # for a user who had disarmed TP precisely to let a trend run.
    _sl_set, _tp_set = sltp_is_explicit(strategy, settings)
    if _tp_pct <= 0 and not _tp_set:
        _tp_pct = _f(settings, "tp_pct", 0.0)
    if _sl_pct <= 0 and not _sl_set:
        _sl_pct = _f(settings, "sl_pct", 0.5)
    # UNITS INVARIANT (CLAUDE.md): a user value is either a price-move barrier OR a
    # %-of-margin rail — never both. ``_tp_pct`` / ``_sl_pct`` are the user's
    # numbers and they are **% of MARGIN**: that is what the UI says, and it is what
    # ``_evaluate_session_pnl_rail`` measures (live PnL incl. uPnL, net of fees).
    #
    # They therefore do NOT become an executor ``triple_barrier_config``. That
    # barrier is a PRICE-return fraction from a single executor's avg entry
    # (engine/types.py), which is a different quantity in two compounding ways:
    #   * per LEVEL, not per session — with 4 levels and one filled, an 0.8% price
    #     move is $0.20 on a $25 level while the user asked for an $0.80 stop, so
    #     it fired ~``levels`` times early and paid taker fees to do it;
    #   * leverage-blind — position notional is margin x leverage, so the same 0.8%
    #     means 0.8% of margin at 1x and 39% at 49x.
    # (Guardrail: DGRID-DUAL-UNIT-SLTP in tests/engine/test_sltp_invariants.py.)
    #
    # The session rail is the single enforcement point, exactly as it already is for
    # rgrid and mid. The ladder's own per-level take-profit is unaffected: a filled
    # BUY level is still closed by its paired SELL one step up.
    #
    # ``cfg["tp_pct"]`` / ``cfg["sl_pct"]`` stay PERCENTS below, because
    # DynamicGridController._tp_tier_ladder reads tp_pct as a percent and compares
    # the ladder against ``upnl_pct`` — also a percent. Handing it a /100 fraction
    # made every tier 100x too small: with the shipped 1.2% TP the tiers landed at
    # 0.004 / 0.008 / 0.012 % of margin, so D-Grid scaled out a third of the
    # position on the first favourable tick and never let a winner run. Its
    # controller tests pass a percent directly, so they never saw it.

    if strategy == "mid":
        # BIAS-TEXT-COERCION (2026-07-30): settings may carry the legacy TEXT
        # values ("neutral"/"long_bias"/"short_bias" — the set_text UI path and
        # old configs store them). _f() coerced any text to 0.0, silently
        # neutralizing an explicit user lean, while the overlay's user-bias
        # filter resolved the same text to ±1 — the two paths disagreed. Use
        # the shared resolver so text and float biases mean the same thing
        # everywhere.
        from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value
        from src.nadobro.quant.mid_market_making import resolve_mid_execution_profile
        from src.nadobro.quant.vol_fee_estimator import MAKER_ROUND_TRIP_RATE

        _mid_bias = _resolve_directional_bias_value(settings.get("directional_bias"))
        # Directional bias intentionally builds one-sided inventory, which would
        # otherwise be choked by the symmetric net-exposure cap. Per the docs,
        # extreme bias (±1) is allowed up to 20% more directional exposure (and
        # therefore needs ~20% more margin headroom); scale the cap linearly with
        # |bias| so the lean is effective but still bounded.
        _bias_exposure_mult = 1.0 + 0.20 * abs(_mid_bias)
        # Inventory ceiling: an explicit positive value is honored as-is; <= 0
        # means AUTO = the deployed size, so the cap stays coherent with the
        # order size at any leverage (a $60 cap under a $1,000 quote suppressed
        # the bid after every single fill). The registry default is unchanged —
        # the Turbo Volume preset writes 0 to opt in.
        _inv_cap = _f(settings, "inventory_soft_limit_usd", deployed)
        _inv_hard = _f(settings, "inventory_hard_limit_usd", 0.0)
        if _inv_cap <= 0:
            # An explicit hard limit bounds the auto soft one: the user's number
            # is never raised to fit ours.
            _inv_cap = min(deployed, _inv_hard) if _inv_hard > 0 else deployed
        if _inv_hard <= 0:
            _inv_hard = _inv_cap * 1.25
        _inv_hard = max(_inv_hard, _inv_cap)
        _mid_execution = resolve_mid_execution_profile(settings.get("mid_execution_mode"))
        spread_frac *= Decimal(str(_mid_execution.spread_multiplier))
        _order_amount = (
            (_chunk_dec or Decimal(str(deployed)))
            * Decimal(str(_mid_execution.size_multiplier))
        )
        return {
            "trading_pair": product,
            "order_gap_fixed": bool(settings.get("order_gap_fixed")),
            "spread_bid_pct": spread_frac,
            "spread_ask_pct": spread_frac,
            # Mid Mode directional bias in [-1, +1]: the controller skews the
            # per-side spreads (documented ±0.2 alpha-tilt) to lean the book
            # long/short. _f coerces the legacy text default ("neutral") to 0.0.
            "directional_bias": _mid_bias,
            # Notional deployed per SIDE. ``ladder_levels`` below subdivides it
            # across levels — the total is identical either way, so resurrecting
            # the (previously dead) ``levels`` input changes the SHAPE of the
            # book, never its size. With a participation preset, the per-cycle
            # chunk replaces the full size.
            "order_amount_quote": _order_amount,
            # LADDER (Phase 2, 2026-08-02): Mid used to place ONE bid + ONE ask
            # and then wait in position — ``levels`` was read here and thrown
            # away. Now the side's deployment is split across ``levels`` levels
            # stepping away from the target, so the book scales into an adverse
            # move and back out of it. Each level is clamped to the venue
            # min-notional by the planner, and levels=1 reproduces the old
            # single-quote behaviour exactly.
            "ladder_levels": levels,
            # Step per level. Touch mode glues to a one-tick book where a
            # spread-sized step would be nonsense, so it takes the planner's
            # auto spacing (one tick, floored at 1bp); mid mode steps by the
            # quoted spread, matching how the classic grid ladder spaces levels.
            "ladder_step_bp": (
                Decimal(0)
                if str(settings.get("mm_quote_mode") or "mid").lower() == "touch"
                else spread_frac * Decimal(10000)
            ),
            "ladder_curve": str(settings.get("size_curve") or "flat"),
            # PHASE 0 (queue preservation): Mid runs on an 8s fast cadence, so a
            # tolerance-driven cancel could bin a quote after 8s of queue time.
            # On BTC-PERP the spread is a single tick — a quote cannot be
            # improved, only re-queued at the back — so queue position IS the
            # fill rate. Hold each quote for ~2 cycles before a mere price
            # change may cancel it. Safety cancels are never delayed.
            "min_quote_lifetime_s": _min_quote_lifetime_s(strategy, settings),
            "max_base_quote": Decimal(str(_inv_hard)),
            "min_base_quote": Decimal(str(-_inv_hard)),
            "mid_policy_enabled": Decimal(1),
            "mid_execution_mode": _mid_execution.name,
            "max_quote_lifetime_s": Decimal(str(_mid_execution.quote_ttl_seconds)),
            "inventory_soft_limit_quote": Decimal(str(_inv_cap)),
            "inventory_hard_limit_quote": Decimal(str(_inv_hard)),
            "expected_budget_usd": Decimal(str(max(0.0, _f(settings, "expected_budget_usd", 0.0)))),
            "restore_expected_budget_used_usd": Decimal(
                str(max(0.0, _f(settings, "mid_budget_used_usd", 0.0)))
            ),
            "interval_seconds": _mid_execution.interval_seconds,
            # Quote mode: "mid" (default, mid ± spread) or "touch" (join the
            # best bid/ask — Turbo Volume). Unknown values fall back to "mid".
            # POLICY (2026-07-15): mid is MAKER-ONLY — the cross-on-deadline
            # taker flatten was removed (fees + Nado wash-trading policy).
            "quote_mode": str(settings.get("mm_quote_mode") or "mid"),
            # Mid Mode v3 Phase 2: read the SIZED book once per tick and record
            # microprice / imbalance / spread. OBSERVATION ONLY — it does not
            # price a quote or change a requote decision. Set here and nowhere
            # else, so the two controllers that INHERIT MarketMakingController
            # (fill-anchored Grid, R-Grid) keep their shipped behaviour exactly.
            "microstructure_log": Decimal(1) if _f(settings, "microstructure_log", 1.0) > 0 else Decimal(0),
            # --- Mid Mode v3 Phase 5: objective profile + fee floor ----------
            # Mid had ONE behaviour for every market, which is why spread
            # capture on BTC loses by 25-45x: the one-tick book has no edge to
            # capture, so quoting for one just pays the fee on every fill. The
            # selector reads the live spread once at session start and runs
            # VOLUME (queue priority, quoting inside the fee is the point) or
            # SPREAD (delta* = f + edge, so a quote can never rest inside the
            # fee). ``mid_objective`` = auto | volume | spread; auto is the
            # default and an explicit choice always wins.
            #
            # Set in THIS branch only. FillAnchoredQuotingController and
            # RGridController inherit MarketMakingController, so a default-on
            # flag would silently re-price Grid and R-Grid.
            "profile_enabled": (
                Decimal(1) if _f(settings, "mid_profile_enabled", 1.0) > 0 else Decimal(0)
            ),
            "mid_objective": str(settings.get("mid_objective") or "auto"),
            # Round-trip maker+builder fee in bp. The venue's per-product maker
            # rate is signed and often a rebate, so the conservative shipped
            # default (5.0bp) is used unless a setting overrides it.
            "fee_round_trip_bp": Decimal(
                str(_f(settings, "fee_round_trip_bp",
                       float(MAKER_ROUND_TRIP_RATE) * 10_000.0))
            ),
            "min_edge_bp": Decimal(str(_f(settings, "min_edge_bp", 1.0))),
            # Inventory reservation price. Long inventory shifts the quoting
            # anchor DOWN so the ask works it off — bounded to half the
            # half-spread, so the sides can never cross. Separate from
            # directional_bias, which stays the user's field.
            "inventory_skew_enabled": (
                Decimal(1) if _f(settings, "inventory_skew_enabled", 1.0) > 0 else Decimal(0)
            ),
            "inventory_skew_gamma": Decimal(str(_f(settings, "inventory_skew_gamma", 0.1))),
            # --- Level recycling ("fill the gaps"): OPT-IN, default OFF -------
            # After a level round-trips (buy fills, its paired sell closes), re-arm
            # the entry at ~the same price so a reversal re-fills it. Implemented by
            # pinning the quoting anchor to a slowly-DRIFTING reference instead of
            # the live mid (Mid's reconciler already re-places a terminated level).
            # Bounds unchanged: the band floor (2% below the anchor by default), the
            # inventory / net-exposure cap, and the session %-margin SL rail remain
            # the falling-knife backstops. Existing Mid users are untouched (OFF).
            "mid_recycle_enabled": (
                Decimal(1) if _f(settings, "mid_recycle_enabled", 0.0) > 0 else Decimal(0)
            ),
            # drift (default: slow EMA toward the mid, so the grid follows a
            # persistent move) or static (freeze the anchor at the session's mid).
            "mid_recycle_anchor_mode": str(settings.get("mid_recycle_anchor_mode") or "drift"),
            "mid_recycle_drift_alpha": Decimal(str(_f(settings, "mid_recycle_drift_alpha", 0.02))),
            # The user setting is a PERCENT (2.0 = 2%); the controller reads a fraction.
            "mid_recycle_floor_pct": (
                Decimal(str(_f(settings, "mid_recycle_floor_pct", 2.0))) / Decimal(100)
            ),
            # --- Mid Mode v3 Phase 6: alpha, mark-out defence, STP -----------
            # The blended Hyperliquid forecast moves the quoting ANCHOR (never
            # directional_bias, which the user owns) and is hard-clamped to
            # +/-0.35 until per-component scoring earns better weights. The
            # providers below are injected in run_engine_cycle, where the
            # network and product are known; engine/ has no module-level edge
            # to market_data/, so they arrive as callables.
            "alpha_enabled": (
                Decimal(1) if _f(settings, "mid_alpha_enabled", 1.0) > 0 else Decimal(0)
            ),
            "alpha_max": Decimal(str(_f(settings, "alpha_max", 0.35))),
            "alpha_strength": Decimal(str(_f(settings, "alpha_strength", 0.5))),
            "degraded_spread_mult": Decimal(
                str(_f(settings, "degraded_spread_mult", 1.25))
            ),
            # The venue has no self-trade prevention and the controller only had
            # a crossed-BOOK bail, which never looked at our own ladder.
            "self_trade_prevention": (
                Decimal(1) if _f(settings, "self_trade_prevention", 1.0) > 0 else Decimal(0)
            ),
            "signal_provider": None,      # injected in run_engine_cycle
            "markout_provider": None,     # injected in run_engine_cycle
            # --- Mid Mode v3 Phase 7: support/resistance ladder shaping ------
            # S/R is the ONE slow-timeframe object with quoting value, because
            # it is a PRICE rather than a direction: EMA/RSI/MACD cannot change
            # between two 3-8s quote decisions, so they can only set the
            # envelope. Reshaping only — the per-side deployment is unchanged.
            "level_weights_enabled": (
                Decimal(1) if _f(settings, "level_weights_enabled", 1.0) > 0 else Decimal(0)
            ),
            "level_tolerance_bp": Decimal(str(_f(settings, "level_tolerance_bp", 25.0))),
            "level_boost": Decimal(str(_f(settings, "level_boost", 1.5))),
            "levels_provider": None,      # injected in run_engine_cycle
            # --- Mid Mode v3 Phase 8: atomic cancel_and_place requote --------
            # Fuse a requote's cancel+replace into ONE signed venue request: no
            # gap where the side is unquoted, one execute round trip instead of
            # two. Mid only (the controller base is shared with Grid/R-Grid),
            # and it always falls back to the classic stop-then-spawn on any
            # failure — a fused replace is atomic, so it can never leave a
            # half-done state and can only ever be as good as the two separate
            # calls it replaces.
            "cancel_and_place_enabled": (
                Decimal(1) if _f(settings, "cancel_and_place_enabled", 1.0) > 0 else Decimal(0)
            ),
            "price_distance_tolerance": (spread_frac / Decimal(2)) or Decimal("0.0005"),
            "leverage": int(eff_lev),
            # Regime gate + inventory cap + ATR auto-spread (2026-06 upgrade).
            # auto_spread engages when the user left spread unset/zero. margin_quote
            # tracks the DEPLOYED size so the net-exposure cap scales with leverage.
            **_quote_defense_defaults(settings, deployed, auto_spread=spread_frac <= 0),
            # Bias-scaled net-exposure cap (overrides the _quote_defense_defaults
            # value): +20% at |bias|=1 so a directional lean isn't suppressed.
            "max_net_exposure_pct": _f(settings, "max_net_exposure_pct", 30.0) * _bias_exposure_mult,
            # MID-GATE-DEFAULT (2026-07-31): regime gate OFF by default for Mid —
            # the same decision GRID-IN-TRENDS made for grid/rgrid, for the same
            # symptom ("always paused, silently never quotes"). Mid is the
            # volume product: on Nado's thin books the gate's volume-profile
            # verdicts (breakout/expansion) read PAUSE 46-61% of minutes and a
            # paused FLAT book quotes nothing at all, so sessions sat dark.
            # Backstops that stay armed: session SL/TP rail, net-exposure cap,
            # inventory ceiling (the TWAP fast-move pause exists too but is
            # opt-in — twap_pause_move_bp defaults to 0). An explicit
            # regime_gate_enabled=1 in settings re-arms the gate, and the
            # signal overlay still arms it while suppressing entries.
            **(
                {"regime_gate_enabled": 0.0}
                if "regime_gate_enabled" not in settings
                else {}
            ),
        }
    if strategy == "dn":
        # NO_ORDERS_AUDIT-FIX-R1: DN config keys for DeltaNeutralController.
        # The controller expects trading_pair_long/short, hedge_ratio,
        # leg_amount_quote, max_drift_pct, and barriers. ``product`` here is
        # the base symbol (e.g. "QQQ"); the long leg is the SPOT pair and the
        # short leg is the PERP. run_engine_cycle resolves the real per-leg
        # product_ids + isolated flag via get_dn_pair (see _materialize_dn_leg_meta).
        from src.nadobro.engine.types import TripleBarrierConfig as _TBC

        base = str(product or "").upper().split("-", 1)[0]
        # Nado spot is quoted/collateralized in USDT0 (see config SPOT ids).
        # The real spot product_id is resolved from the catalog in
        # _materialize_dn_leg_meta — this string is the display/inventory key.
        long_pair = f"{base}-USDT0"        # spot leg
        short_pair = f"{base}-PERP"         # perp leg
        hedge_ratio = Decimal(str(_f(settings, "dn_hedge_ratio", 1.0)))
        leg_quote = Decimal(str(_f(settings, "fixed_margin_usd", notional)))
        max_drift = Decimal(str(_f(settings, "dn_max_drift_pct", 5.0))) / Decimal(100)
        # Hold duration is now the MINIMUM hold: default 1h, clamp [60s, 24h].
        # After it elapses the controller keeps the hedge open while funding
        # stays favorable and closes BOTH legs on a funding flip (or at the
        # max-hold safety cap). funding_exit_enabled=False restores a fixed hold.
        hold_seconds = int(max(60.0, min(_f(settings, "dn_hold_seconds", 3600.0), 86400.0)))
        # Safety cap on the total hold; 0 disables it (hold while favorable).
        # Clamp to <= 7d so a stray setting can't strand a hedge indefinitely.
        max_hold_seconds = int(max(0.0, min(_f(settings, "dn_max_hold_seconds", 86400.0), 604800.0)))
        funding_exit_enabled = _f(settings, "dn_funding_exit", 1.0) >= 0.5
        funding_flip_confirmations = int(max(1.0, _f(settings, "dn_funding_flip_confirmations", 2.0)))
        funding_poll_seconds = int(max(0.0, _f(settings, "dn_funding_poll_seconds", 60.0)))
        # Volume-farming: repeat open->hold->close N times with a gap between.
        cycles = int(max(1.0, _f(settings, "dn_cycles", 1.0)))
        cycle_gap_seconds = int(max(0.0, _f(settings, "dn_cycle_gap_seconds", 30.0)))
        # Per-leg TP/SL are OFF by default for DN: a one-sided TP would close a
        # single leg early and break the hedge. Only honor them if the operator
        # explicitly opts in via dn_leg_tp_pct / dn_leg_sl_pct.
        leg_tp = Decimal(str(_f(settings, "dn_leg_tp_pct", 0.0))) / Decimal(100)
        leg_sl = Decimal(str(_f(settings, "dn_leg_sl_pct", 0.0))) / Decimal(100)
        return {
            "trading_pair": long_pair,  # for parent base-class .trading_pair if read
            "trading_pair_long": long_pair,
            "trading_pair_short": short_pair,
            "hedge_ratio": hedge_ratio,
            "leg_amount_quote": leg_quote,
            "max_drift_pct": max_drift,
            "hold_seconds": hold_seconds,            # minimum hold
            "max_hold_seconds": max_hold_seconds,
            "funding_exit_enabled": funding_exit_enabled,
            "funding_flip_confirmations": funding_flip_confirmations,
            "funding_poll_seconds": funding_poll_seconds,
            "cycles": cycles,
            "cycle_gap_seconds": cycle_gap_seconds,
            "barriers": _TBC(take_profit=leg_tp or None, stop_loss=leg_sl or None),
            # Strictly 1x short by design (margin = full notional). Surfaced so
            # the adapter sizes isolated margin correctly for the perp leg.
            "leverage": 1,
        }
    if strategy == "vol":
        from src.nadobro.quant.vol_fee_estimator import (
            DEFAULT_BUILDER_FEE_RATE as _VOL_DEFAULT_BUILDER_RATE,
            DEFAULT_SPOT_TAKER_FEE_RATE as _VOL_DEFAULT_TAKER_RATE,
            clamp_margin_usd as _vol_clamp_margin,
            round_trips as _vol_round_trips,
        )

        interval = max(1.0, _f(settings, "interval_seconds", 60))
        # VOL-MARGIN fix: the vol card collects the run size under
        # ``session_margin_usd`` (strategy_handler), but the generic ``notional``
        # above only reads cycle_notional_usd/notional_usd — so a user who set
        # "$500" still traded the $100 default. Prefer the user's session margin,
        # then fall back to the legacy keys.
        vol_notional = _f(
            settings, "session_margin_usd",
            _f(settings, "cycle_notional_usd", _f(settings, "notional_usd", 100.0)),
        )
        # Product band $100-$500 (2026-07-31). The UI enforces it on entry;
        # re-clamp here so a stale or hand-edited config can never start an
        # out-of-band run — the fee estimate the user agreed to was quoted
        # against a banded margin.
        vol_notional = float(_vol_clamp_margin(vol_notional))
        # Normalize the trading pair so the VolumeBotController validation
        # sees a canonical base (e.g. ``KBTC``) regardless of whether
        # ``state.product`` was stored as ``KBTC`` (current UI) or as a
        # dashed pair like ``KBTC-USDC0`` (legacy/tests).
        try:
            from src.nadobro.config import normalize_volume_spot_symbol

            vol_pair = normalize_volume_spot_symbol(str(product or "")) or str(product or "")
        except Exception:
            vol_pair = str(product or "")
        try:
            from src.nadobro.venue.product_catalog import get_spot_maker_fee_rate

            spot_maker_fee_rate = get_spot_maker_fee_rate(vol_pair, network=network)
        except Exception:
            spot_maker_fee_rate = None
        # v4 taker mode: the venue taker rate drives BOTH the breakeven gate
        # and the fee estimate the user agreed to, so both MUST come from the
        # same resolver — see resolve_vol_fee_rates. The builder fee is charged
        # ON TOP of the venue fee (trades_mainnet keeps builder_fee in its own
        # column), so the breakeven carries it explicitly.
        spot_taker_fee_rate, builder_fee_rate = resolve_vol_fee_rates(vol_pair, network)
        if spot_maker_fee_rate is None:
            if settings.get("vol_maker_fee_rate") is not None:
                spot_maker_fee_rate = _f(settings, "vol_maker_fee_rate", 0.0)
            else:
                spot_maker_fee_rate = _f(settings, "vol_maker_fee_bp", 0.0) / 10000.0
        return {
            "trading_pair": vol_pair,
            "total_amount_quote": Decimal(str(vol_notional)),
            # Compatibility only; the Volume controller now places one order per
            # leg and waits for full fill instead of TWAP slicing over time.
            "total_duration": interval * 4,
            "order_interval": interval,
            "market": "spot",
            "leverage": 1,
            "spot_maker_fee_rate": Decimal(str(spot_maker_fee_rate or 0.0)),
            # VOL-LOOP / VOL-NO-CAP: cumulative volume target (0 = single
            # round-trip) and a hard cycle ceiling so the loop can't run away.
            "target_volume_usd": Decimal(str(_f(settings, "target_volume_usd", 0.0))),
            # Enough for the target the user agreed to: at 100 cycles a $100 order stopped
            # near $20k of a $100k target. Double, because a cycle can fill in part.
            "max_cycles": int(max(1, _f(settings, "vol_max_cycles", max(
                100, 2 * _vol_round_trips(_f(settings, "target_volume_usd", 0.0), vol_notional))))),
            # v3 quoting: passive distance below the touch for the buy
            # (0 = join/improve the best bid — the v2 5bp-under-mid default
            # rested BELOW the best bid on tight books and stalled for hours).
            "vol_buy_offset_bp": _f(settings, "vol_buy_offset_bp", 0.0),
            # Bounded round-trip cost in bp of notional (replaces the v2
            # forced-profit sell floor that made cycles impossible in a flat
            # or falling market). The session SL rail stays the hard backstop.
            "vol_max_cycle_loss_bp": _f(settings, "vol_max_cycle_loss_bp", 20.0),
            # Requote cadence for BOTH legs: unfilled after this many seconds
            # → cancel and re-place at the fresh touch (0 disables).
            "vol_requote_seconds": _f(settings, "vol_requote_seconds", 20.0),
            # Maker-first deadline: a leg unfilled this long is finished with
            # a marketable LIMIT priced vol_cross_slippage_bp through the
            # touch (still price-bounded; fills as taker). 0 = pure maker.
            "vol_cross_after_seconds": _f(settings, "vol_cross_after_seconds", 25.0),
            "vol_cross_slippage_bp": _f(settings, "vol_cross_slippage_bp", 15.0),
            # v4 TAKER MODE (docs/volume_bot_taker_v4.md): market orders on
            # both legs, with a patient sell that waits for a price strictly
            # above the entry AND at/above fee-inclusive breakeven. 0 restores
            # the v3 maker path.
            # Only forward the legacy kill-switch when the user actually set
            # it — mapping a default here would pin every run to taker and the
            # execution-algo default could never apply.
            **(
                {"vol_taker_mode": 1.0 if _f(settings, "vol_taker_mode", 1.0) != 0 else 0.0}
                if "vol_taker_mode" in settings else {}
            ),
            "spot_taker_fee_rate": Decimal(str(spot_taker_fee_rate)),
            "vol_builder_fee_rate": Decimal(str(builder_fee_rate)),
            # Taker execution bound: both legs are marketable LIMITs priced
            # this far through the touch (AUDIT-VOL-2026-07-31 F1 — a naked
            # MARKET is an IOC at 1% that the adapter never overrides).
            "vol_taker_slippage_bp": _f(settings, "vol_taker_slippage_bp", 15.0),
            # EXECUTION ALGO (2026-07-31): maker TWAP is the DEFAULT. Measured
            # on KBTC spot, resting instead of crossing costs 3.6bp vs 14.3bp
            # per round trip — ~4x the volume per unit of the session loss
            # budget. Price impact at this size is 0.00bp, so this is a fee
            # decision, not an impact one. "chase" = same ladder, impatient;
            # "taker" = cross immediately (v4.1 behaviour / kill-switch).
            "vol_execution_algo": str(
                settings.get("vol_execution_algo") or "twap"
            ).strip().lower(),
            "vol_twap_horizon_seconds": _f(settings, "vol_twap_horizon_seconds", 120.0),
            "vol_chase_interval_seconds": _f(settings, "vol_chase_interval_seconds", 20.0),
            "vol_cross_tolerance_frac": _f(settings, "vol_cross_tolerance_frac", 0.5),
            "vol_max_taker_frac": _f(settings, "vol_max_taker_frac", 0.25),
            # Hard deadline (x horizon) after which a maker leg crosses no
            # matter what. Without it a PARTIALLY filled leg can sit under the
            # debt tolerance forever once chases are spent — the v3 stall.
            "vol_leg_hard_deadline_mult": _f(settings, "vol_leg_hard_deadline_mult", 3.0),
            # A marketable limit RESTS if it cannot fully sweep, and taker mode
            # disables the maker rescues — so a taker leg still live after this
            # long is cancelled and re-placed (TAKER-REST-STALL).
            "vol_taker_fill_timeout_seconds": _f(
                settings, "vol_taker_fill_timeout_seconds", 10.0
            ),
            # The user's stop loss and take profit in dollars of the run's margin: 5% of
            # a $200 margin is -$10, 50% is +$100. The controller judges them on the
            # whole run (realized plus the coins held, after fees) because it knows its
            # own fills first; the session rail judges the same two numbers off the
            # recorded fills, also while the controller does not tick.
            "vol_session_loss_limit_usd": Decimal(str(
                vol_notional * max(0.0, _f(settings, "sl_pct", 5.0)) / 100.0
            )),
            "vol_profit_target_usd": Decimal(str(
                vol_notional * max(0.0, _f(settings, "tp_pct", 0.0)) / 100.0
            )),
        }
    # grid / rgrid / dgrid family.
    #
    # REVERSE GRID — its own controller + taker executor (RGridController). Both
    # legs price off the average of the buy/sell exposure prices and CROSS the
    # spread on a break; it never switches phase (that is D-Grid), rests no
    # ladder, and has no maker mode to opt out of.
    if strategy == "rgrid":
        # Flag-gated trigger rebuild: produce the ReverseGridController config
        # instead (testnet paper trial). build_controller swaps the class under the
        # same flag; everything else about the `rgrid` strategy is unchanged.
        # NEVER for D-Grid's trend sub-config (_for_dgrid_trend): D-Grid builds a
        # legacy RGridController directly and would choke on the new config shape.
        if revgrid_trigger_enabled() and not _for_dgrid_trend:
            return _map_revgrid_config(
                settings, mid, product=product, levels=levels, deployed=deployed,
                spread_frac=spread_frac, chunk_dec=_chunk_dec, sl_pct=_sl_pct,
                leverage=leverage,
            )
        # The threshold ARMS the trailing soft reset, and the controller refuses one
        # that sits inside the entry band (an exit narrower than the trigger that
        # opened the trade would arm before the break is even established). The old
        # 0.125% default was BELOW 2 x the shipped 10bp spread, so a user who never
        # touched the button had the soft reset silently disabled. Default to the
        # registry's 0.2%, never below 2 x spread, so it is always armable.
        _spread_pct = float(spread_frac * Decimal(100)) if spread_frac > 0 else 0.1
        _reset_pct = _f(
            settings, "rgrid_reset_threshold_pct",
            _f(settings, "grid_reset_threshold_pct",
               _f(settings, "reset_threshold_pct", max(0.2, 2.0 * _spread_pct))),
        )
        _band = spread_frac if spread_frac > 0 else Decimal("0.001")
        # STEP vs STOP BUDGET. R-Grid crosses the spread on both legs, and the
        # session stop is a % of MARGIN judged net of fees — so leverage buys size
        # but not stop budget. At $100/49x/4 levels the $1,225 step costs $1.05 per
        # round trip against a $0.80 stop: the session stopped out on the FIRST
        # entry+exit whichever way price went. Cap the step so at least ~3 round
        # trips fit inside the stop. Only ever shrinks it, and is skipped when the
        # user disarmed their stop (no budget to size against).
        from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
        from src.nadobro.quant.rgrid_sizing import (
            exit_band_frac, exit_cost_frac, resolve_step_quote, step_band_frac,
        )
        from src.nadobro.strategy.strategy_registry import (
            effective_sl_tp_pct,
            session_margin_usd,
        )

        _rg_sl_pct = max(0.0, effective_sl_tp_pct("rgrid", settings)[0])
        # The budget must use the margin the RAIL measures against, NOT the
        # deployment basis ``notional`` above. They resolve in opposite order
        # (rail: notional_usd first; deployment: cycle_notional_usd first), so a
        # user with a larger cycle size was sizing the cap against a budget 2.5x
        # what the rail would enforce.
        _rg_margin = session_margin_usd(settings) or notional
        # THE ADVERSE MOVE THE BUDGET MUST COVER is the distance to R-Grid's own
        # exit, and that is NOT the entry band — the controller derives it as
        # arm + band (``exit_band_frac``), ~3x the band at the shipped settings.
        # Sizing against one band while the controller waits for three is the
        # failure this argument exists to prevent, just with the wrong number: the
        # session rail fires first and the strategy never exits on its own terms.
        # Same source of truth as RGridController._exit_band().
        _rg_exit_move = exit_band_frac(_band, Decimal(str(_reset_pct)) / Decimal(100))
        # Everything a full pyramid can realise reaching that exit: the trigger
        # distance, the round trip, AND the bounded crossing print (the exit is
        # priced through the touch so it actually fills). Sizing against fees alone
        # left up to 1.8x the stop on the table at the shipped defaults.
        _rg_exit_cost = exit_cost_frac(_band, Decimal(str(_reset_pct)) / Decimal(100))
        _step_plan = resolve_step_quote(
            deployed_quote=deployed,
            levels=levels,
            chunk_quote=_chunk_dec,
            stop_budget_usd=_rg_margin * _rg_sl_pct / 100.0,
            min_step_usd=DEFAULT_MIN_ORDER_NOTIONAL_USD,
            band_frac=step_band_frac(_band, Decimal(str(_reset_pct)) / Decimal(100)),
        )
        # THE PYRAMID HAS TO FIT INSIDE ITS OWN CEILING.
        #
        # ``margin_quote`` for this family is the DEPLOYED notional (margin x
        # leverage), the step is ``deployed / levels``, and a full pyramid is
        # therefore 100% of it. The shared MM default of 30% admitted 1.0-1.4
        # steps — R-Grid took its entry and then had every add refused. It could
        # not pyramid at all, which is the whole strategy.
        #
        # A later stop-budget ``min()`` then mapped a 1% stop at 5x to ~29% of
        # deployed: one rung, then silence. That clamp is gone. The step cap
        # still shrinks each add so a ``levels``-rung plan fits the budget; the
        # inventory cap now admits the full deployed notional so a winner can
        # keep adding. When that larger book exceeds the stop, the session rail
        # is the backstop — the same 2026-08-13 ruling as the exit-widen.
        #
        # A DISARMED stop still holds the conservative 30% ceiling. There is no
        # rail behind a 100% pyramid if the user turned the stop off.
        #
        # PHASE-0 EMERGENCY REVERT (2026-08-24): the DEFAULT ceiling is 30% again
        # (undo ecea1a2's 100% pyramid default). The default R-Grid must not build a
        # full-notional book whose only backstop is the loose session rail while the
        # trend geometry is still net-losing in chop (measured -2673bp chop /
        # -393bp range at overlay x1.5, commit 5be3b9b). Full-notional pyramiding
        # returns in the Phase-1 rework as a GATED, backtest-validated behaviour,
        # not a silent default. An explicit user ``max_net_exposure_pct`` is still
        # honoured (up to 100% with an armed stop) for opt-in / testing.
        _rg_budget = _dec(str(_rg_margin * _rg_sl_pct / 100.0))
        _rg_default_pct = 30.0
        _rg_exposure_pct = _f(settings, "max_net_exposure_pct", _rg_default_pct)
        if _rg_exposure_pct <= 0:
            _rg_exposure_pct = _rg_default_pct
        if _rg_budget > 0:
            _rg_exposure_pct = min(100.0, _rg_exposure_pct)
        else:
            _rg_exposure_pct = min(30.0, _rg_exposure_pct)
        # Largest adverse move the *planned* pyramid (levels x step, already
        # stop-budget-capped per add) can take and still leave the strategy's
        # own exit inside the budget. Sized against that plan, NOT against the
        # 100% inventory cap: shrinking the exit to fit a full-deployed book
        # would undo the exit-widen. Overlay-scaled spread and a large Reset
        # knob still need this ceiling so they cannot push the exit out to
        # 1010bp. 0 = no budget (disarmed stop), so no ceiling.
        _rg_exit_cap = Decimal(0)
        if _rg_budget > 0 and deployed > 0:
            # Exposure actually reachable for EXIT sizing, including the floor
            # the controller applies (`_projected_order_within_exposure` never
            # lets the cap fall below one step, or the first order could not
            # place). Capped at ``levels x step`` so a 100% inventory cap does
            # not silently shrink the exit band.
            _rg_step = _dec(str(_step_plan.step))
            _rg_reach = max(
                _rg_step,
                min(_dec(str(deployed)) * _dec(str(_rg_exposure_pct)) / Decimal(100),
                    _rg_step * Decimal(max(1, int(levels)))),
            )
            if _rg_reach > 0:
                _rg_exit_cap = max(
                    Decimal(0),
                    _rg_budget / _rg_reach
                    - (_rg_exit_cost - _rg_exit_move),   # fees + crossing print
                )
        if _step_plan.capped:
            logger.info(
                "rgrid step capped by the stop budget: %s -> %s (stop $%.2f, round "
                "trip $%.2f, ~%.1f trips fit)%s",
                _step_plan.uncapped, _step_plan.step, float(_step_plan.stop_budget_usd),
                float(_step_plan.round_trip_cost), float(_step_plan.round_trips_in_budget),
                " [FLOORED at the venue minimum — the stop is too tight for any "
                "placeable size]" if _step_plan.floored else "",
            )
        return {
            "trading_pair": product,
            # Kept so /status, the live-reconfig router and the overlay keep
            # recognising this as the exposure-anchored family.
            "controller_override": "fill_anchored",
            "anchor_mode": "rgrid",
            # Maker on both legs, post-only. Kept as an explicit key so a config
            # dump shows the execution model rather than implying it.
            "passive_only": True,
            "trail_enabled": True,     # the documented soft reset
            "reset_threshold_pct": Decimal(str(_reset_pct)) / Decimal(100),
            # The trigger offset from the exposure average, per leg.
            "spread_bid_pct": _band,
            "spread_ask_pct": _band,
            # ONE resting quote of this size per break: deployed/levels, shrunk by
            # a POV chunk and by the stop budget (see resolve_step_quote above).
            # Never grown by either. The step is priced against the TAKER round
            # trip even though both legs are makers — a deliberately conservative
            # bound, and the one order that does cross (the trailing stop) is
            # therefore already inside the budget.
            "order_amount_quote": _step_plan.step,
            # The risk-bound the overlay may not exceed (see _maybe_apply_overlay).
            "step_capped_quote": _step_plan.step,
            # Ceiling on the controller's own exit distance, so a live-scaled
            # spread or a large Reset threshold cannot push the exit past the
            # point where the session rail would fire first. 0 = no budget to
            # size against (disarmed stop), so no ceiling.
            "exit_band_cap": _rg_exit_cap,
            # Surfaced so /status and the config card can explain a step that is
            # smaller than margin x leverage / levels.
            "step_uncapped_quote": _step_plan.uncapped,
            "step_capped_by_stop": bool(_step_plan.capped),
            "step_below_venue_minimum": bool(_step_plan.floored),
            "ladder_levels": 1,        # no resting ladder
            "min_quote_lifetime_s": _min_quote_lifetime_s(strategy, settings),
            "price_distance_tolerance": (spread_frac / Decimal(2)) or Decimal("0.0005"),
            "leverage": int(eff_lev),
            # Exposure-price window. Spec: "a rolling VWAP over the most recent
            # portion of filled volume (e.g. last 12% of quantity when discretion is
            # 0.06)" — the window is discretion on EACH side, so the volume fraction
            # is 2x the knob. Clamped to the whole retained window.
            "vwap_volume_fraction": min(
                1.0, max(0.0, _f(settings, "rgrid_discretion", 0.0)) * 2.0
            ),
            **_quote_defense_defaults(settings, deployed, auto_spread=spread_frac <= 0),
            # After the defaults on purpose, so this wins the dict literal.
            # R-Grid has no break counter: it adds one step per break until this
            # cap stops it. PHASE-0 (2026-08-24): the DEFAULT is the conservative
            # 30% ceiling (armed or disarmed) — see ``_rg_default_pct`` above. Full
            # 100%-of-deployed pyramiding is now an EXPLICIT opt-in (a user
            # ``max_net_exposure_pct`` up to 100%, honoured only with an armed stop;
            # a disarmed stop still clamps to 30% so the book cannot run without a
            # rail). When an opted-in 100% book exceeds the stop-capped
            # ``levels x step`` plan, the session rail is the backstop.
            "max_net_exposure_pct": _rg_exposure_pct,
            # The regime gate would pause momentum exactly when it must act. OFF
            # unless the user (or the overlay's suppress posture) re-arms it; the
            # net-exposure cap, the trailing soft reset and the session SL/TP rails
            # are the backstops.
            **({"regime_gate_enabled": 0.0} if "regime_gate_enabled" not in settings else {}),
            # ADD EXECUTION MODEL. "maker" (default) rests the add post-only, which
            # cannot fill a clean trend (0 fills, measured). "cross" fires a bounded
            # marketable-limit add on confirmed momentum (mid extended one
            # add-spacing past the reference), trend-gated. Revertible without a
            # logic redeploy; the taker cost is pre-budgeted (the step is already
            # sized against the TAKER round trip above).
            "add_mode": str(settings.get("rgrid_add_mode") or "maker").strip().lower(),
            # How far through the touch the crossing add prices (bp). Bounded — a
            # gapped book refuses and it re-fires next tick rather than filling wild.
            "add_cross_bp": _f(settings, "rgrid_add_cross_bp", 10.0),
            # Extra spacing (bp) over the trail giveback each add must clear so the
            # MARGINAL add is net-of-fee positive. Add-trigger pricing only; the exit
            # geometry (exit_band>arm) is untouched.
            "add_cushion_bp": _f(settings, "rgrid_add_cushion_bp", 13.0),
            # Trend gate for cross-mode opens/adds (exits never gated). PHASE-0:
            # default ON regardless of add_mode — a trend follower must never add
            # against the trend read.
            "trend_gate": _as_bool(settings.get("rgrid_trend_gate"), True),
            # PHASE-1 chop stand-down: R-Grid quotes NO new entries or adds unless a
            # directional trend is confirmed by the variance-regime classifier. This
            # is the fix for the dominant August bleed (a trend follower must not
            # trade chop). Risk-reducing (can only PREVENT trades), so default ON.
            # Set rgrid_chop_stand_down=0 to disable.
            "rgrid_chop_stand_down": _as_bool(settings.get("rgrid_chop_stand_down"), True),
            # Regime-classifier windows/thresholds (same DEFAULTS as D-Grid so the
            # two strategies agree on what "a trend" is, but R-Grid-namespaced so no
            # D-Grid phase-switcher key leaks into an R-Grid config).
            "rgrid_regime_short_window": int(max(2, _f(settings, "dgrid_short_window_points", 4))),
            "rgrid_regime_long_window": int(max(4, _f(settings, "dgrid_long_window_points", 12))),
            "rgrid_regime_trend_on_vr": _f(settings, "dgrid_trend_on_variance_ratio", 1.25),
            "rgrid_regime_range_on_vr": _f(settings, "dgrid_range_on_variance_ratio", 1.15),
            "rgrid_regime_trend_drift_pct": _f(settings, "dgrid_trend_drift_pct", 0.30),
            # Consecutive same-direction sustained-drift ticks required before the
            # chop gate admits entries (debounces high-vol swing-chop).
            "rgrid_trend_confirm_ticks": int(max(1, _f(settings, "rgrid_trend_confirm_ticks", 3))),
        }
    #
    # GRID's fill-anchored maker mode (FillAnchoredQuotingController) — opt-in via
    # fill_anchored=1. Default for grid is the classic multi-level recycling ladder.
    _fa_default = 0.0
    if strategy == "grid" and bool(_f(settings, "fill_anchored", _fa_default)):
        from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value

        default_reset = 0.25
        # The UI writes the reset threshold under ``grid_reset_threshold_pct`` but
        # the controller reads ``reset_threshold_pct``; translate here so the
        # "Reset Threshold" button actually drives the soft reset. Percent →
        # fraction. (Also fixes live edits: _apply_fill_anchored_controller_config
        # refreshes from this same mapped value each cycle.)
        _reset_pct = _f(settings, "grid_reset_threshold_pct",
                        _f(settings, "reset_threshold_pct", default_reset))
        return {
            "trading_pair": product,
            "controller_override": "fill_anchored",
            "anchor_mode": strategy,
            "reset_threshold_pct": Decimal(str(_reset_pct)) / Decimal(100),
            "spread_bid_pct": spread_frac if spread_frac > 0 else Decimal("0.001"),
            "spread_ask_pct": spread_frac if spread_frac > 0 else Decimal("0.001"),
            # LADDER (Phase 2, 2026-08-02): fill-anchored used to rest ONE bid +
            # ONE ask of deployed/levels and then wait in position — it deployed
            # a FRACTION of the budget the classic grid ladder deploys with the
            # same settings. Now the full budget is spread across ``levels``
            # levels stepping away from the anchor, restoring parity with the
            # classic ladder and giving the strategy something to scale in and
            # out of. A participation chunk still sizes the side directly.
            # rgrid is EXCLUDED from the ladder: it runs taker-momentum, firing
            # ONE market order of order_amount_quote per break. Handing it the
            # full side deployment would multiply its step size by ``levels``
            # while never resting a ladder at all, so it keeps the per-step
            # sizing it has always had.
            # rgrid fires ONE taker of this size per break, so its step stays
            # deployed/levels. A POV chunk may only make that step SMALLER:
            # the $1000 throughput floor is capped at the deployed budget.
            "order_amount_quote": _chunk_dec or Decimal(str(deployed)),
            "ladder_levels": levels,
            # Step by the quoted spread, so level i sits at the anchor ± (i+1)
            # spreads — the same geometry as the classic grid ladder.
            "ladder_step_bp": (spread_frac if spread_frac > 0 else Decimal("0.001")) * Decimal(10000),
            "ladder_curve": str(settings.get("size_curve") or "flat"),
            "min_quote_lifetime_s": _min_quote_lifetime_s(strategy, settings),
            "price_distance_tolerance": (spread_frac / Decimal(2)) or Decimal("0.0005"),
            "leverage": int(eff_lev),
            "momentum": False,          # grid is a maker book (no-cross capture)
            # Directional bias. Grid's registry carries a directional_bias setting
            # that nothing read — the fill-anchored controller applies the same skew
            # Mid does, so honour it (and the overlay's signal, which lands on this
            # same key). NOTE: unlike Mid, grid's net-exposure cap is NOT scaled up
            # by |bias| — the lean works inside the cap the user already has, so
            # enabling this cannot raise anyone's exposure.
            "directional_bias": _resolve_directional_bias_value(settings.get("directional_bias")),
            # Two-step stall escalation: after the soft-reset maker leg stalls for N
            # ticks, a bounded reduce-only taker concession flattens part of the
            # one-sided exposure before the SL rail.
            "concession_enabled": True,
            "concession_escalation_ticks": int(max(1.0, _f(settings, "grid_concession_ticks", 5.0))),
            "concession_fraction": _f(settings, "grid_concession_fraction", 0.5),
            **_quote_defense_defaults(settings, deployed, auto_spread=spread_frac <= 0),
            # GRID-IN-TRENDS default: quote in every regime (inventory cap +
            # soft-reset + session SL/TP rail are the backstops). An explicit
            # regime_gate_enabled=1 re-arms the gate.
            **({"regime_gate_enabled": 0.0} if "regime_gate_enabled" not in settings else {}),
        }
    #
    # NO_ORDERS_AUDIT-FIX-R4: spread_bp is now interpreted as the per-level
    # STEP (distance between adjacent grid levels), not the total band. With
    # `levels` levels stepping by `spread_frac` each:
    #
    #   * grid  (BUY, long):  N levels stepping DOWN from mid.
    #                         span = (levels - 1) * spread_frac
    #                         start = mid * (1 - span)  (lo)
    #                         end   = mid               (hi)  — all buys ≤ mid
    #
    #   * dgrid: side is chosen dynamically per tick. We DON'T fix the band
    #     here; instead we pass ``step_pct`` and ``levels_count`` so the
    #     DynamicGridController can rebuild the side-correct band against
    #     a fresh mid before spawning the executor.
    #
    # Why the old code was wrong: it used a symmetric band (mid ± band) where
    # band = step × levels. A BUY grid then had levels ABOVE mid, which a
    # post-only LIMIT_MAKER buy gets rejected for (would cross the book).
    # Those levels never placed — silent partial failure.

    # Floor the per-level step so a near-zero spread_bp doesn't collapse the
    # grid to one price level (which then divides by zero in
    # generate_grid_levels).
    # DGRID-FEE-FLOOR (audit 2026-08-12): this used to floor ONLY a zero/negative
    # value, so any positive step passed through raw — and a completed level earns
    # exactly ``step`` gross while paying a maker round trip (~5 bp: 1.5 bp/side +
    # 1 bp builder routing on both legs). The shipped "Spread 2bp" preset button
    # and the 3 bp Turbo preset were therefore net-NEGATIVE on every completed
    # level: the bot paid to trade. ``dgrid_min_spread_bp`` looked like the floor
    # but only reaches ``spread_floor_half_pct``, which this manual-step path never
    # reads. Floor at the real cost so a level cannot complete at a loss; the
    # 5 bp constant the old fallback used was already exactly this round trip.
    # Floored at the MIXED round trip (maker in, taker out), not the maker one:
    # flooring at the maker round trip only buys break-even, which the cost-aware
    # backtester measures as net -0.0001 across trend/range/chop — a level that
    # completes for nothing. The mixed rate is what a level actually risks paying,
    # because grid exits escalate to a bounded crossing order on the risk path.
    # Measured net at 5bp: -0.0001 / -0.0004 / -0.0003 (trend/range/chop);
    # at ~7bp and above: positive in all three. See tests/engine/backtester/.
    spread_frac, _step_floor = grid_level_step(strategy, settings, spread_frac)
    span = spread_frac * Decimal(max(levels - 1, 1))

    # GRID-DUAL-UNIT fix: do NOT derive a hard ``limit_price`` stop from the
    # user's sl_pct. That stop is referenced to the run/rebuild mid and ignores
    # how much of the grid has actually filled, so it fires on a brief wick to
    # mid*(1-sl) even when little is at risk — a premature stop-out on top of the
    # session margin-% rail. SL is now governed by the fee-aware %-of-margin
    # session rail ALONE — the executor avg-entry barrier this comment used to
    # name second is no longer constructed for the ladder either (DGRID-DUAL-UNIT,
    # 2026-08-06: one user number must be a price barrier OR a margin rail, never
    # both). limit_price stays available as an explicit catastrophic stop but is
    # no longer auto-set from sl.
    # POST-ONLY-CROSS fix: the boundary level nearest mid must be a strict maker,
    # or a post-only LIMIT_MAKER placed AT mid crosses the book and the venue
    # rejects it (error_code 2008 — seen on every rgrid SELL and, once grids
    # ladder past one level, on the top BUY too). Offset the near boundary by at
    # least half a grid step (floored at 1.5 bp) onto the maker side: buys
    # strictly below mid, sells strictly above.
    maker_offset = max(spread_frac / Decimal(2), Decimal("0.00015"))
    # Only grid and dgrid reach here (rgrid returned above with its
    # exposure-anchored config): a long band stepping DOWN from mid. dgrid
    # recomputes the side-correct band against a fresh mid at on_tick.
    start_price = mid * (Decimal(1) - maker_offset - span)
    end_price = mid * (Decimal(1) - maker_offset)
    limit_price = Decimal(0)

    cfg: Dict[str, object] = {
        "trading_pair": product,
        "start_price": start_price,
        "end_price": end_price,
        "limit_price": limit_price,
        # Deployed position notional = margin x effective leverage (see top).
        # A participation chunk caps the per-cycle ladder notional when active.
        "total_amount_quote": _chunk_dec or Decimal(str(deployed)),
        "min_spread_between_orders": spread_frac,
        # Carry the mapped step floor so the OVERLAY can honour it. The overlay
        # scales min_spread_between_orders by up to 0.75x and used to clamp it only
        # against a stale 1.5bp PER-SIDE constant, so a 6.8bp floored step became
        # 5.1bp — below the worst-case round trip the floor exists to clear. The
        # overlay cannot re-derive this (it depends on the user's Min Spread), so the
        # value has to travel with the config.
        "step_floor_pct": _step_floor,
        "max_open_orders": levels,
        "leverage": int(eff_lev),
        # Continuous laddering for the whole GridExecutor family (classic grid
        # and D-Grid): re-arm round-tripped levels so
        # the ladder keeps working its band instead of draining to COMPLETE and
        # terminating. Bounded by the net-exposure cap + session rails. (Default
        # grid/rgrid run the fill-anchored controller, which already re-quotes
        # every tick; Mid is the market-making controller, likewise continuous —
        # this flag only affects the multi-level ladder executor.)
        "recycle_levels": True,
        # No ``triple_barrier_config``: the user's SL/TP are %-of-margin session
        # rails, never also a per-level price barrier (see the UNITS INVARIANT note
        # above). GridExecutorConfig defaults it to None and every read is guarded.
        # NO_ORDERS_AUDIT-FIX-R4: extra knobs consumed by DynamicGridController
        # so it can rebuild the side-correct band on the fly. Ignored by
        # GridController / ShortLadderController.
        "step_pct": spread_frac,
        "levels_count": levels,
        # PERCENT of margin (not the price fraction above) — this is what
        # DynamicGridController's tiered scale-out measures uPnL against.
        "tp_pct": float(_tp_pct),
        "sl_pct": float(_sl_pct),
        # Regime gate + inventory cap + ATR auto-step (2026-06 upgrade).
        # margin_quote = DEPLOYED notional so the net-exposure cap scales with
        # leverage instead of choking a leveraged ladder at 30% of collateral.
        **_quote_defense_defaults(settings, deployed, auto_spread=spread_frac <= 0),
    }
    # NO_ORDERS_AUDIT-FIX-R2: DynamicGridController requires a candle_provider
    # callable to classify the volatility regime. Without one, _candles()
    # returns [] and on_tick exits early — no executor ever spawned, no orders
    # placed. We bind the provider in ``run_engine_cycle`` because it needs
    # access to the live ``client`` and ``product_id`` to call
    # ``client.get_candlesticks(...)``; setting ``"candle_provider": None``
    # here makes the contract explicit and lets the cycle driver inject the
    # real provider on first start.
    if strategy == "dgrid":
        # D-Grid is the phase SWITCHER: a long mean-reversion ladder in ranges
        # and an embedded R-Grid trend follower on a clear directional signal
        # (both directions). Standalone R-Grid never reaches this branch.
        cfg["candle_provider"] = None
        # Trend phase = which controller runs in the RGRID phase, decided ONCE here.
        _dgrid_trend_uses_trigger = revgrid_trigger_enabled()
        # AUTO-SWITCH (2026-08-28, user directive): D-Grid switches GRID<->RGRID with
        # the regime (via the rebuilt trigger ReverseGridController) so it stays
        # in-market instead of holding a single-side ladder that fills a couple levels
        # and idles ("places 2 orders and stops"). Default ON — but ONLY when the RGRID
        # phase runs the trigger delegate (validated on the real Aug tapes once the
        # backtester booked the delegate's MARKET close symmetrically: +207bp trend,
        # -107bp chop, fee_leak 0 — a real trend-follower, NOT the old pyramiding bleed;
        # see tests/engine/backtester/test_dgrid_autoswitch_net_floor.py).
        #
        # PHASE-0 GUARD still holds when the flag is OFF: there the delegate would be
        # the OLD RGridController that pyramids to 100% of deployed and was net-losing
        # on the honest backtester (the measured August bleed), so trend-follow stays
        # OFF by default in that case. Either way an explicit dgrid_trend_follow wins.
        cfg["dgrid_trend_follow"] = _as_bool(
            settings.get("dgrid_trend_follow"), _dgrid_trend_uses_trigger
        )
        # Recorded at start (bot_runtime), like the pair's leverage ceiling: the exchange
        # refuses triggers on this market, so the trend phase would arm nothing. The
        # ranging ladder runs throughout; the start message and the card say so.
        if _dgrid_trend_uses_trigger and _as_bool(settings.get("triggers_refused"), False):
            cfg["dgrid_trend_follow"] = False
        # (recycle_levels is set for the whole GridExecutor family above.)
        cfg["dgrid_short_window"] = int(max(2, _f(settings, "dgrid_short_window_points", 4)))
        cfg["dgrid_long_window"] = int(max(4, _f(settings, "dgrid_long_window_points", 12)))
        _trend_on_vr = _f(settings, "dgrid_trend_on_variance_ratio", 1.25)
        _range_on_vr = _f(settings, "dgrid_range_on_variance_ratio", 1.15)
        # HYSTERESIS SANITY: the classifier enters RGRID at VR >= trend_on and
        # returns to GRID at VR <= range_on, so range_on must sit BELOW trend_on.
        # The two are separate buttons, so a user can invert them (range 1.15 with
        # trend 1.0); the classifier then reads every VR in [trend_on, range_on] as
        # a trend (the trend branch is tested first) and the band is meaningless.
        # Clamp the release below the trigger rather than silently running an
        # inverted band; the card shows the effective pair.
        if _range_on_vr > _trend_on_vr:
            logger.info(
                "dgrid: range_on VR %.2f exceeds trend_on VR %.2f — clamped to %.2f so "
                "the hysteresis band is well-formed (user=%s)",
                _range_on_vr, _trend_on_vr, _trend_on_vr, settings.get("user_id", "?"),
            )
            _range_on_vr = _trend_on_vr
        cfg["dgrid_trend_on_vr"] = _trend_on_vr
        cfg["dgrid_range_on_vr"] = _range_on_vr
        # Sustained-drift trend filter: flip the grid direction on a slow one-way
        # grind the variance ratio misses (a steady decline keeps VR<1 yet bleeds
        # a long grid). Percent over the long window; 0 disables.
        cfg["dgrid_trend_drift_pct"] = _f(settings, "dgrid_trend_drift_pct", 0.30)
        # Tiered profit-booking: scale out reduce-only as the run's uPnL climbs
        # past these tiers, closing dgrid_tp_fraction each time. The tiers are
        # ANCHORED to the user's TP in the controller (top tier == tp_pct), so
        # the ladder completes exactly AT the user's setting and never before —
        # the shape below only sets the RELATIVE spacing of the scale-out.
        cfg["dgrid_tp_tiers_pct"] = settings.get("dgrid_tp_tiers_pct") or [2.0, 4.0, 6.0]
        cfg["dgrid_tp_fraction"] = _f(settings, "dgrid_tp_fraction", 0.33)
        # The user's allocated MARGIN (= notional), so the controller measures
        # the tier % against the SAME basis as the session TP rail — NOT the
        # deployed notional (margin x leverage) that margin_quote carries.
        # The tier ladder is anchored to the user's TP, so its denominator MUST be
        # the margin the session rail measures against — not the deployment basis
        # ``notional``, which resolves cycle-first while the rail resolves
        # notional-first. With cycle_notional_usd=250 and notional_usd=100 the
        # tiers demanded $1/$2/$3 of uPnL while the rail took profit at $1.20 (the
        # ladder dead above rung one); with cycle 50 they fired at half the user's
        # TP. Same hazard the R-Grid step cap already fixed above.
        from src.nadobro.strategy.strategy_registry import (
            session_margin_usd as _rail_margin_usd,
        )

        cfg["tp_margin_basis"] = Decimal(str(_rail_margin_usd(settings) or notional))
        # Confirm-ticks debounce a flip: wait an extra tick to avoid whipsaw.
        cfg["dgrid_flip_confirm_ticks"] = int(max(1, _f(settings, "dgrid_flip_confirm_ticks", 2)))
        # Trend-capture redesign (2026-06): as a run goes in profit, ratchet a
        # trailing take-profit so a reversal still closes green, and flip
        # long<->short on a confirmed price reversal from the run's extreme
        # (faster than waiting for the variance classifier to cross). Percents.
        cfg["dgrid_trail_arm_pct"] = _f(settings, "dgrid_trail_arm_pct", 1.0)
        cfg["dgrid_trail_giveback_pct"] = _f(settings, "dgrid_trail_giveback_pct", 0.5)
        cfg["dgrid_reversal_flip_pct"] = _f(settings, "dgrid_reversal_flip_pct", 0.4)
        # Reset re-center drives an IN-PLACE re-quote of the resting ladder
        # (GridExecutor.recenter) — no flatten, no realized loss — so it can
        # follow price closely without bleeding fees. Pass the user's explicit
        # threshold through when set; otherwise pass 0 so the controller picks
        # its geometry default (~one band width of drift) and the ladder FOLLOWS
        # price as it trends instead of going stale ("placed a few orders and
        # stopped"). 50bp was too coarse — BTC rarely drifts that far inside one
        # 30-60s tick, so it almost never re-centered.
        cfg["dgrid_reset_threshold_bp"] = _f(
            settings, "dgrid_reset_threshold_bp",
            _f(settings, "grid_reset_threshold_pct", 0.0) * 100.0,
        )
        # Financial overlay: below this confidence its read is not worth an extra
        # confirm tick on a flip (see DynamicGridController._required_confirm_ticks).
        cfg["dgrid_signal_min_confidence"] = _f(settings, "dgrid_signal_min_confidence", 0.45)
        cfg["spread_floor_half_pct"] = (
            Decimal(str(max(0.0, _f(settings, "dgrid_min_spread_bp", 2.0)))) / Decimal(10000)
        )
        # Trend phase is R-Grid (add with the move, flip when it turns), not a
        # mirrored short ladder. Map the rgrid keys the delegate reads; dgrid
        # spread fills in when the user never set rgrid_spread_bp.
        _rg_settings = dict(settings)
        if not _f(_rg_settings, "rgrid_spread_bp", 0.0):
            _rg_settings["rgrid_spread_bp"] = float(_spread_bp)
        if _dgrid_trend_uses_trigger:
            # D-Grid's trend phase runs the trigger ReverseGridController too, so the
            # two stay consistent (and the one kill-switch reverts both). Its OWN chop
            # stand-down gate is DISABLED: D-Grid's parent classifier already confirms
            # the trend before spawning it, and the nested controller has no candle
            # feed of its own — so it arms whenever D-Grid is in the RGRID phase.
            _trend_spread_frac = (
                Decimal(str(_f(_rg_settings, "rgrid_spread_bp", float(_spread_bp))))
                / Decimal(10000)
            )
            _trend_cfg = _map_revgrid_config(
                _rg_settings, mid, product=product, levels=levels, deployed=deployed,
                spread_frac=_trend_spread_frac, chunk_dec=_chunk_dec, sl_pct=_sl_pct,
                leverage=leverage,
            )
            _trend_cfg["revgrid_chop_stand_down"] = False
            cfg["trend_rgrid"] = _trend_cfg
            cfg["trend_uses_trigger"] = True
        else:
            cfg["trend_rgrid"] = map_strategy_config(
                "rgrid", _rg_settings, mid, product=product,
                leverage=leverage, network=network, _for_dgrid_trend=True,
            )
            cfg["trend_uses_trigger"] = False

    # GRID in-place re-center: honor the user's reset threshold so the classic
    # long ladder follows price ("reset and continue") instead of going stale.
    # Drives GridExecutor.recenter (no flatten); the controller floors it above
    # the band. (rgrid never reaches here — it runs the exposure-anchored
    # controller, where the same knob arms its trailing soft reset.)
    if strategy == "grid":
        # Re-center ON by default: pass the user's explicit reset through, else 0
        # so the controller uses its band-width auto-follow (50bp was too coarse —
        # the ladder rarely re-centered and went stale below mid).
        cfg["reset_threshold_bp"] = _f(settings, "grid_reset_threshold_pct", 0.0) * 100.0
        # GRID-IN-TRENDS (user directive 2026-06-21): plain Grid was gated OUT of
        # trends/expansions by default and silently never quoted (the "always
        # market paused" report). Default the regime gate OFF for grid so it
        # quotes in every regime; the inventory net-exposure cap, the in-place
        # recenter, and the live-session SL/TP rails remain the backstops. Still
        # user-overridable: an explicit regime_gate_enabled=1 re-arms the gate.
        if "regime_gate_enabled" not in settings:
            cfg["regime_gate_enabled"] = 0.0
    return cfg


def map_risk_limits(
    settings: Dict[str, Any], strategy: Optional[str] = None, *, leverage: float = 1.0,
) -> RiskLimits:
    # Delta Neutral sizes each leg from ``fixed_margin_usd`` (NOT ``notional_usd``),
    # so its risk caps must follow the leg size or the Risk Engine rejects every
    # leg with ``max_single_order_quote`` and the controller never places an order
    # (the "LIVE but 0 orders" bug). Cap = per-leg notional × headroom; the
    # base-matched short can be slightly larger than the long (mid gap / hedge
    # ratio) and the venue may bump a leg up to its min-notional, hence the 2×.
    if str(strategy or "").lower() == "dn":
        leg = _f(settings, "fixed_margin_usd", _f(settings, "notional_usd", 100.0))
        hedge = max(1.0, _f(settings, "dn_hedge_ratio", 1.0))
        per_order_cap = max(1.0, leg * hedge) * 2.0
        return RiskLimits(
            # 2 legs + headroom for the close/trim and next-cycle overlap.
            max_open_executors=6,
            max_single_order_quote=Decimal(str(per_order_cap)),
            max_position_size_quote=Decimal(str(per_order_cap)),
        )
    # Volume bot sizes off session_margin_usd (same key order as its config
    # branch). The generic grid fallback below reads cycle_notional_usd /
    # notional_usd — keys vol never sets — so EVERY vol session got $100 caps:
    # a configured $500 margin failed its first buy spawn outright, and even
    # the default $100 died on the close because the venue lot-rounds the buy
    # fill UP (prod session 104: held $101.01, sell request > $100 cap →
    # rejected 1.4s after the fill, spot stranded). Headroom covers lot
    # rounding plus the touch moving between the two legs.
    if str(strategy or "").lower() == "vol":
        vol_margin = _f(
            settings, "session_margin_usd",
            _f(settings, "cycle_notional_usd", _f(settings, "notional_usd", 100.0)),
        )
        vol_cap = max(10.0, vol_margin) * 1.25 + 25.0
        return RiskLimits(
            # Resting leg + its replacement mid-requote + one recovery spawn.
            max_open_executors=3,
            max_single_order_quote=Decimal(str(vol_cap)),
            max_position_size_quote=Decimal(str(vol_cap)),
        )
    # Grid/MM family: caps must follow the DEPLOYED notional (margin x leverage),
    # or the Risk Engine rejects every leveraged order — the same "LIVE but 0
    # orders" failure the DN branch above guards against. With leverage=1 this is
    # identical to the legacy margin-sized behavior (tests rely on that).
    margin = _f(settings, "cycle_notional_usd", _f(settings, "notional_usd", 100.0))
    eff_lev = _effective_leverage(settings, float(leverage or 1.0))
    deployed = margin * eff_lev
    levels = max(1, int(_f(settings, "levels", 2)))
    cap = _f(settings, "session_notional_cap_usd", 0.0) or (deployed * levels)
    # LADDER-EXECUTOR-STARVATION (2026-08-03): ``levels + 2`` was sized for the
    # CLASSIC grid, where one GridExecutor holds every level. The laddered
    # quoters spawn one OrderExecutor per level PER SIDE, so they need 2 x
    # levels. Under the old cap, `_quote_side(BUY)` runs first and eats the
    # budget, and from levels=3 up the deep ask rungs were rejected every tick
    # with `risk:max_open_executors` — a permanent 2:1 long-skewed book that
    # accumulates inventory in a downtrend with half the depth to unwind it.
    # Mid ladders unconditionally; GRID only on its fill-anchored path. rgrid is
    # excluded on purpose: it rests exactly one quote per side (ladder_levels=1)
    # and its own toggle was removed, so an fill_anchored=1 left behind in a
    # user's bot_state from that removed button would otherwise still double
    # R-Grid's executor budget for a book that never uses it.
    _laddered = strategy == "mid" or (
        strategy == "grid" and bool(_f(settings, "fill_anchored", 0.0))
    )
    _executor_budget = (2 * levels + 2) if _laddered else (levels + 2)
    return RiskLimits(
        max_open_executors=_executor_budget,
        # A single bumped level can be up to the whole deployed size (when the
        # min-notional cap collapses the ladder to one level).
        max_single_order_quote=Decimal(str(deployed)),
        max_position_size_quote=Decimal(str(max(cap, deployed * 1.2))),
    )


def note_run_venue_position(
    telegram_id: int, network: str, strategy: str, snap: Dict[str, Any]
) -> None:
    """Hand the session rail's position read to the running Mid controller, so it
    notices a position the user closed by hand without a venue read of its own
    (sameproductcontention-5). An unread, estimated or undated position says nothing."""
    if strategy != "mid" or not snap.get("position_known") or snap.get("position_estimated") \
            or snap.get("position_unknown"):
        return
    read_at = _f(snap, "position_synced_ts", 0.0)
    controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
    if read_at > 0 and isinstance(controller, MarketMakingController):
        controller.note_venue_base(str(_f(snap, "net_base", 0.0)), read_at)


def _persist_dn_progress(telegram_id: int, network: str, strategy: str) -> None:
    """Write the live DN controller progress (cycles-completed + funding-earned
    + phase) to engine_controller_state so the main process can surface it in
    /status. Cross-process via the deterministic controller id. Best-effort —
    never breaks a cycle."""
    if strategy != "dn":
        return
    try:
        controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        if controller is None:
            return
        from src.nadobro.trading.engine_persistence import upsert_controller_progress

        upsert_controller_progress(
            controller.id,
            telegram_id,
            strategy=strategy,
            network=network,
            cycles_completed=int(getattr(controller, "cycles_completed", 0) or 0),
            funding_earned_usd=getattr(controller, "cumulative_funding", 0) or 0,
            phase=str(getattr(getattr(controller, "phase", None), "value", "") or ""),
        )
    except Exception:  # noqa: BLE001 - persistence must not break a cycle
        logger.debug("dn progress persist failed", exc_info=True)


def _friendly_start_error(reason: str) -> str:
    """Map an internal spawn-rejection reason to a user-facing message."""
    low = str(reason or "").lower()
    if "max_single_order_quote" in low or "max_position_size_quote" in low:
        return ("Order size exceeds this strategy's risk limit. Lower the Size or "
                "raise the cap, then start again.")
    if "max_open_executors" in low:
        return "Too many open legs for this strategy's risk limit."
    if "kill_switch" in low:
        return "Trading is paused (kill switch active). Try again shortly."
    if "insufficient" in low or "margin" in low or "health" in low:
        return "Not enough margin to open both legs. Add margin or lower the Size."
    return f"Strategy failed to start: {reason}" if reason else "Strategy failed to start."


def _opt_int(value: object) -> Optional[int]:
    """``int(value)`` or ``None`` if missing/unparseable (typed so mypy is happy
    with ``Any | None`` catalog fields)."""
    if value is None:
        return None
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


def _x18_dec(value: object, default: str) -> Decimal:
    """Convert an x18-scaled catalog field (stored as an int-ish string, value
    × 1e18) to a real Decimal. Falls back to ``default`` when missing/unparseable
    — but a legitimate 0 is preserved."""
    if value is None:
        return _dec(default)
    try:
        return _dec(str(int(str(value)))) / _dec(10 ** 18)
    except (TypeError, ValueError):
        try:
            return _dec(value)
        except Exception:  # noqa: BLE001
            return _dec(default)


def build_product_meta_from_catalog(client: object) -> Dict[str, object]:
    """{trading_pair -> ProductMeta} from the live product catalog, with each
    product's real tick_size / lot_size / min_notional plus is_perp /
    isolated_only.

    The previous implementation expected ``client.get_all_products_info()`` to
    return a ``"products"`` list of richly-described dicts, but that method
    actually returns ``{"perp": [{"id": ...}], "spot": [{"id": ...}]}`` — so it
    produced an EMPTY dict and every engine strategy silently fell back to the
    permissive ``ProductMeta(pid, 0.01, 0.001, 1)`` with wrong increments. We now
    read the resolved perp + spot catalogs (which carry the x18-scaled
    increments and the isolated_only flag) and key each product under its base,
    canonical symbol, and — for perps — the ``BASE-PERP`` alias, so whichever
    string a strategy uses for ``trading_pair`` resolves.
    """
    from src.nadobro.engine.adapter.nado import ProductMeta
    from src.nadobro.venue import product_catalog as pc

    out: Dict[str, object] = {}
    network = str(getattr(client, "network", None) or "mainnet")

    def _register(meta: object, keys: Iterable[str], *, overwrite: bool) -> None:
        for key in keys:
            k = str(key or "").strip()
            if k and (overwrite or k not in out):
                out[k] = meta

    # Perps: id + price/size increments + min notional + isolated flag.
    try:
        perps = (pc.get_catalog(network=network, client=client) or {}).get("perps") or {}
    except Exception:  # noqa: BLE001
        logger.warning("perp catalog unavailable", exc_info=True)
        perps = {}
    for base, row in (perps.items() if isinstance(perps, dict) else []):
        if not isinstance(row, dict):
            continue
        pid = _opt_int(row.get("id"))
        if pid is None:
            continue
        meta = ProductMeta(
            product_id=pid,
            tick_size=_x18_dec(row.get("price_increment_x18"), "0.01"),
            lot_size=_x18_dec(row.get("size_increment_x18"), "0.001"),
            min_notional=_x18_dec(row.get("min_size_x18"), "1"),
            is_perp=True,
            isolated_only=bool(row.get("isolated_only")),
        )
        symbol = str(row.get("symbol") or f"{base}-PERP")
        # Market-qualified aliases (``BASE-PERP``) let a caller that handles
        # BOTH markets for the same base — the Desk controller — address the
        # perp unambiguously even when a spot listing shares the base.
        _register(meta, (base, symbol, f"{base}-PERP", f"{symbol}-PERP"), overwrite=True)

    # Spots: id + (best-effort) increments; never isolated. Don't clobber a perp
    # alias on a base collision (perps registered first).
    try:
        spots = (pc.get_spot_catalog(network=network) or {}).get("spots") or {}
    except Exception:  # noqa: BLE001
        logger.warning("spot catalog unavailable", exc_info=True)
        spots = {}
    for base, row in (spots.items() if isinstance(spots, dict) else []):
        if not isinstance(row, dict):
            continue
        pid = _opt_int(row.get("id"))
        if pid is None:
            continue
        meta = ProductMeta(
            product_id=pid,
            tick_size=_x18_dec(row.get("price_increment_x18"), "0.01"),
            lot_size=_x18_dec(row.get("size_increment_x18"), "0.001"),
            min_notional=_x18_dec(row.get("min_size_x18"), "1"),
            is_perp=False,
            isolated_only=False,
        )
        symbol = str(row.get("symbol") or base)
        # Base/symbol keys must NOT clobber a perp on a dual-listed base (a
        # grid/MM strategy keyed by bare base expects its perp). But the
        # ``BASE-SPOT`` alias is spot-only and collision-free — it's how the
        # Desk controller routes a spot plan on a dual-listed asset (e.g.
        # "buy 2 ETH" -> ETH-SPOT) to the SPOT product, not the perp.
        _register(meta, (base, symbol), overwrite=False)
        _register(meta, (f"{base}-SPOT", f"{symbol}-SPOT"), overwrite=True)

    return out


def _materialize_dn_leg_meta(
    meta: Dict[str, object],
    configs: Dict[str, Any],
    client: object,
    network: str,
    product: str,
) -> None:
    """Register ProductMeta for the DN spot (long) and perp (short) legs, keyed
    by the exact ``trading_pair_long`` / ``trading_pair_short`` strings the
    controller uses, with each leg's REAL product_id and the perp's
    isolated-only flag resolved from the DN pair catalog.

    Safety: we never fall back to a shared product_id for the two legs (that
    would trade one product twice). If a leg's id can't be resolved we leave it
    unregistered so the adapter raises a clear "Unknown trading pair" and the
    controller fails to start cleanly instead of mis-trading.
    """
    from src.nadobro.engine.adapter.nado import ProductMeta
    from src.nadobro.venue.product_catalog import (
        get_dn_pair,
        is_product_isolated_only,
    )

    base = str(product or "").upper().split("-", 1)[0]
    long_sym = str(configs.get("trading_pair_long") or "")
    short_sym = str(configs.get("trading_pair_short") or "")

    dn: Dict[str, Any] = {}
    try:
        dn = dict(get_dn_pair(base, network=network, client=client) or {})
    except Exception:  # noqa: BLE001 - catalog is best-effort
        logger.warning("dn: get_dn_pair failed for %s", base, exc_info=True)
    try:
        iso = bool(is_product_isolated_only(base, network=network, client=client))
    except Exception:  # noqa: BLE001
        iso = False

    spot_pid = dn.get("spot_product_id")
    perp_pid = dn.get("perp_product_id")

    # AUDIT round 3: these legs used to be built with LITERAL
    # tick/lot/min_notional (0.01 / 0.001 / 1). On kBTC the real values are
    # 1.0 / 0.00005 / 100, so the spot-exit clamp floored a 0.00155 balance to
    # 0.001 and STRANDED ~35% of the leg, and the sub-min MARKET fallback could
    # never fire ($99 > a fake $1 minimum). Reuse the catalog's real meta for the
    # leg's product_id and keep the literals only as a last resort.
    _by_pid = {}
    for _m in meta.values():
        try:
            _by_pid[int(getattr(_m, "product_id"))] = _m
        except (TypeError, ValueError, AttributeError):
            continue

    def _leg_meta(pid: int, *, is_perp: bool, iso: bool) -> object:
        src = _by_pid.get(int(pid))
        if src is not None:
            return ProductMeta(
                int(pid), _dec(getattr(src, "tick_size", "0.01")),
                _dec(getattr(src, "lot_size", "0.001")),
                _dec(getattr(src, "min_notional", "1")),
                is_perp=is_perp, isolated_only=iso,
            )
        logger.warning(
            "dn: no catalog meta for product_id=%s — falling back to placeholder "
            "tick/lot/min_notional, which can strand part of a leg on exit", pid,
        )
        return ProductMeta(int(pid), _dec("0.01"), _dec("0.001"), _dec("1"),
                           is_perp=is_perp, isolated_only=iso)

    if long_sym:
        if spot_pid is not None:
            meta[long_sym] = _leg_meta(int(spot_pid), is_perp=False, iso=False)
        else:
            logger.error(
                "dn: could not resolve SPOT product_id for %s (long leg %s); "
                "leaving unregistered so the controller fails cleanly",
                base, long_sym,
            )

    if short_sym:
        if perp_pid is not None:
            meta[short_sym] = _leg_meta(int(perp_pid), is_perp=True, iso=iso)
        else:
            logger.error(
                "dn: could not resolve PERP product_id for %s (short leg %s); "
                "leaving unregistered so the controller fails cleanly",
                base, short_sym,
            )


# Funding barely moves tick-to-tick (settled hourly), and every read charges
# the archive host's shared per-IP token bucket — cache per (network, pid).
_OVERLAY_FUNDING_TTL = 300.0
_OVERLAY_FUNDING_CACHE: Dict[tuple, tuple[float, Optional[float]]] = {}
# Persist the overlay signal only when the APPLIED action changed, plus a
# heartbeat so the audit log still shows a quiet-but-alive overlay.
#
# The heartbeat doubles as the sampling floor for signal grading
# (``llm/signal_scorer.py``): every row written here becomes one labeled example
# per horizon, so a quiet regime still produces evidence instead of a gap.
# 10 minutes is denser than the shortest graded horizon (15m), which is
# deliberate — but it also means consecutive rows share most of their forward
# window, so grades are strongly autocorrelated and the effective sample size is
# well below the row count. ``quant/scoring.MIN_SAMPLES_FOR_TRUST`` is the floor
# for acting on a metric; treat it as a lower bound, not a guarantee.
_OVERLAY_PERSIST_HEARTBEAT = env_float("NADO_OVERLAY_PERSIST_HEARTBEAT_SECONDS", 600.0)


async def _maybe_apply_overlay(
    telegram_id: int,
    network: str,
    strategy: str,
    product: str,
    product_id: object,
    configs: Dict[str, object],
    state: Dict[str, Any],
    *,
    client: object,
    mid: float,
    limits: Optional[RiskLimits] = None,
) -> None:
    """Compute the multi-timeframe signal and apply BOUNDED overrides to the
    mapped ``configs`` in place. Best-effort: any failure leaves the base config
    untouched. Candle fetch + persistence run off the event loop.

    ``limits`` are the risk caps mapped from the user's settings BEFORE the
    overlay ran; the per-order size is clamped back to them (see below)."""
    try:
        from src.nadobro.strategy.overlay_actuator import (
            APPLIED_OVERRIDE_KEYS,
            apply_overrides_to_configs,
            compute_overrides,
            overlay_applies,
            stabilize_overrides,
        )

        if not overlay_applies(strategy):
            return
        # The trigger Reverse Grid's geometry is fully DETERMINISTIC — the engine +
        # the venue book decide every entry/exit, and the handoff forbids the LLM
        # overlay from shading it. Skip the overlay entirely for the flag-routed
        # rgrid (the session rail remains the risk bound).
        if strategy == "rgrid" and revgrid_trigger_enabled():
            return
        pid = _opt_int(product_id)
        if pid is None or client is None or not hasattr(client, "get_candlesticks"):
            return

        from src.nadobro.core.async_utils import run_blocking, run_blocking_sdk
        from src.nadobro.strategy import market_features as _mf
        from src.nadobro.llm.signal_engine import build_signal
        from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

        def _gather() -> Dict[str, Dict[str, object]]:
            def _fetch(p, tf, lim):
                return client.get_candlesticks(int(p), tf, int(lim))  # type: ignore[attr-defined]

            return _mf.multi_tf_features(_fetch, network, int(pid))

        features = await run_blocking_sdk(_gather)
        if not features:
            return

        # Live funding + current position side so the signal can flag when the
        # carry is hostile to what the strategy is actually holding. Funding is
        # one batched indexer read (off-loop, best-effort); position side is read
        # from the controller's in-memory inventory — no extra SDK call.
        funding_rate: Optional[float] = None
        if hasattr(client, "get_perp_funding_rates"):
            _fkey = (str(network), int(pid))
            _fhit = _OVERLAY_FUNDING_CACHE.get(_fkey)
            if _fhit is not None and (time.time() - _fhit[0]) < _OVERLAY_FUNDING_TTL:
                funding_rate = _fhit[1]
            else:
                try:
                    def _funding():
                        return client.get_perp_funding_rates([int(pid)])  # type: ignore[attr-defined]

                    rates = await run_blocking_sdk(_funding) or {}
                    entry = rates.get(int(pid)) or rates.get(str(pid)) or {}
                    raw = entry.get("funding_rate") if isinstance(entry, dict) else None
                    funding_rate = float(raw) if raw is not None else None
                    _OVERLAY_FUNDING_CACHE[_fkey] = (time.time(), funding_rate)
                except Exception:  # noqa: BLE001 - funding context is optional
                    funding_rate = None

        position_side: Optional[str] = None
        try:
            controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
            inv = getattr(controller, "inventory", None)
            if controller is not None and inv is not None:
                hold = inv.get(telegram_id, controller.trading_pair, controller.id)
                net_base = float(getattr(hold, "net_amount_base", 0) or 0)
                if net_base > 0:
                    position_side = "long"
                elif net_base < 0:
                    position_side = "short"
        except Exception:  # noqa: BLE001 - position side is an optional enrichment
            position_side = None

        base_sl, base_tp = effective_sl_tp_pct(strategy, state)
        signal = build_signal(
            features,
            funding_rate=funding_rate,
            position_side=position_side,
            base_sl_pct=(base_sl if base_sl > 0 else 0.5),
            base_tp_pct=(base_tp if base_tp > 0 else 1.0),
        )
        # ADVISORY TIER (NanoGPT / DMind). Read-through cache: a HIT shades the
        # deterministic signal in the risk-REDUCING direction only; a MISS returns
        # it untouched and refreshes in the background, so a cycle never waits on
        # inference. Disabled or unconfigured ⇒ no change at all.
        from src.nadobro.llm.signal_advisor import advise as _advise

        signal, advisor_verdict = await _advise(
            signal, features, network=network, product=product
        )
        overrides = compute_overrides(strategy, signal, gap_fixed=bool(state.get("order_gap_fixed")))
        # USER-BIAS-WINS (2026-07-30): Mid's directional_bias is a user-facing
        # Long/Short/Neutral control, but the overlay stamped the AI signal's
        # bias over it every cycle (even at confidence 0.01), so the setting
        # never reached live quoting. The overlay may steer the lean only while
        # the user is neutral; an explicit user lean is a binding contract.
        # USER-BIAS-WINS: grid joined mid as a bias consumer, so the guard must
        # cover it too or the overlay silently overrides the user's own lean —
        # the exact defect AUDIT-MID-2026-07-30 fixed for mid.
        if strategy in ("mid", "grid") and "directional_bias" in overrides:
            from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value

            if abs(_resolve_directional_bias_value(state.get("directional_bias"))) > 1e-9:
                overrides.pop("directional_bias")
        # Dead-band against the previously APPLIED values so a 4th-decimal
        # signal wobble doesn't flip the live-config signature every candle
        # refresh (each flip recenters the grid ladder / resets Mid quotes).
        prev_applied = state.get("overlay_applied")
        overrides = stabilize_overrides(
            prev_applied if isinstance(prev_applied, dict) else None, overrides
        )
        applied = {k: overrides.get(k) for k in APPLIED_OVERRIDE_KEYS if k in overrides}
        applied_changed = applied != prev_applied
        state["overlay_applied"] = applied
        changed = apply_overrides_to_configs(strategy, configs, overrides)
        # Hand the signal's READ (not just its effects) to the controllers that can
        # use it: D-Grid weighs it when deciding whether to flip phase, R-Grid and
        # the cards surface it so a decision can be explained after the fact.
        configs["signal_regime"] = str(signal.regime)
        configs["signal_bias"] = float(signal.bias)
        configs["signal_confidence"] = float(signal.confidence)
        if advisor_verdict is not None:
            state["overlay_advisor"] = {
                "provider": advisor_verdict.get("provider"),
                "agree": bool(advisor_verdict.get("agree", True)),
                "confidence_delta": float(advisor_verdict.get("confidence_delta") or 0.0),
            }
        else:
            state.pop("overlay_advisor", None)

        # OVERLAY-SIZE-VS-RISK-CAP (2026-07-30): the overlay's size_factor can
        # scale order_amount_quote up to 1.25x, but ``limits`` were mapped from
        # the user's settings before the overlay — for Mid the base order
        # already sits exactly AT max_single_order_quote (one full deployed
        # quote per side), so any up-scale made the risk engine refuse every
        # spawn ("LIVE but 0 orders", the DN/vol cap-bug class). The user's
        # deployed margin is the binding budget: clamp the per-order size back
        # to the cap rather than raising the cap.
        #
        # GRID-TOTALQUOTE-UNCAPPED (audit 2026-08-12): this clamp originally
        # covered order_amount_quote only. The CLASSIC grid config ships
        # ``total_amount_quote`` and NO ``order_amount_quote`` (see the grid branch
        # of map_strategy_config), and GridController hands the whole ladder to the
        # risk gate as one ExecutorRequest(order_amount_quote=cfg.total_amount_quote)
        # — so an overlay size-up sailed past this clamp, risk.py refused the spawn,
        # and the session reported LIVE with zero orders while retrying every tick.
        # Measured 528.70 against a 500.0 cap. Clamp EVERY size key the overlay can
        # scale (overlay_actuator scales exactly these two), so the fix cannot be
        # lost again the next time a strategy picks the other key.
        _cap = getattr(limits, "max_single_order_quote", None)
        if _cap is not None:
            for _size_key in ("order_amount_quote", "total_amount_quote"):
                _val = configs.get(_size_key)
                if _val is not None and Decimal(str(_val)) > _cap:
                    configs[_size_key] = _cap
                    changed[_size_key] = str(_cap)
        _oaq = configs.get("order_amount_quote")
        # R-GRID STEP CAP is a RISK bound, not a preference: the step was sized so
        # one taker round trip stays inside the session stop budget. The overlay's
        # size_factor (up to 1.25x) is applied AFTER that and is otherwise only
        # clamped back to max_single_order_quote, which sits far above the capped
        # step — so a confident signal quietly turned a "33% of the stop per round
        # trip" budget into ~41%. The overlay may shrink the step, never grow it
        # past what the stop can absorb. (Audit 2026-08-06.)
        if strategy == "rgrid":
            _step_cap = configs.get("step_capped_quote")
            if _step_cap is not None and _oaq is not None:
                _now = Decimal(str(configs.get("order_amount_quote")))
                if _now > Decimal(str(_step_cap)):
                    configs["order_amount_quote"] = Decimal(str(_step_cap))
                    changed["order_amount_quote"] = str(_step_cap)

        # Persist the signal + applied action for audit (off loop).
        # Throttled: only when the APPLIED action changed, plus a heartbeat —
        # an unconditional insert every tick bloats overlay_signals by ~2k
        # rows/day/session without adding information.
        _last_persist = float(state.get("overlay_persist_ts") or 0.0)
        if not applied_changed and (time.time() - _last_persist) < _OVERLAY_PERSIST_HEARTBEAT:
            if changed:
                logger.debug(
                    "overlay held steady user=%s strategy=%s regime=%s",
                    telegram_id, strategy, signal.regime,
                )
            return
        try:
            from src.nadobro.models.database import insert_overlay_signal

            row = {
                "user_id": int(telegram_id),
                "network": network,
                "strategy": strategy,
                "product_id": int(pid),
                "product_name": str(product or ""),
                "strategy_session_id": _opt_int(state.get("strategy_session_id")),
                "bias": signal.bias,
                "regime": signal.regime,
                "confidence": signal.confidence,
                "entry_ok": bool(signal.entry_ok),
                "scale": signal.scale,
                "spread_mult": signal.spread_mult,
                "sl_pct": signal.sl_pct,
                "tp_pct": signal.tp_pct,
                "action_json": changed,
                "reasons_json": list(signal.reasons),
                "risks_json": list(signal.risks),
            }
            await run_blocking(insert_overlay_signal, row)
            state["overlay_persist_ts"] = time.time()
        except Exception:  # noqa: BLE001 - persistence must never break a tick
            logger.debug("overlay signal persist failed", exc_info=True)

        if changed:
            logger.info(
                "overlay applied user=%s network=%s strategy=%s regime=%s bias=%.2f conf=%.2f changed=%s",
                telegram_id, network, strategy, signal.regime, signal.bias,
                signal.confidence, list(changed.keys()),
            )
    except Exception:  # noqa: BLE001 - overlay is advisory; never break the cycle
        logger.warning("overlay apply failed user=%s strategy=%s", telegram_id, strategy, exc_info=True)


# (loop, lock) per (user, network, strategy). An asyncio.Lock is bound to the loop
# that first awaits it, so the loop is part of the identity — see _cycle_lock.
_CYCLE_LOCKS: Dict[str, tuple] = {}
_warned_mp_cycle_lock = False


def _cycle_lock(telegram_id: int, network: str, strategy: str) -> "asyncio.Lock":
    """One lock per (user, network, strategy) so build+start is atomic.

    AUDIT round 3 — two hazards this deliberately handles:

    1. LOOP BINDING. An asyncio.Lock belongs to the loop that first awaits it.
       bot_runtime normally runs every cycle on the latched ``_runtime_loop``, but
       ``_run_engine_start_sync`` can fall through to ``asyncio.run()`` when no
       loop is latched — which would cache a lock bound to a loop that is closed
       moments later, and every later cycle for that key would raise
       "got Future attached to a different loop". The loop is therefore part of the
       cache identity: a different (or dead) loop gets a fresh lock. Exclusion
       within a loop is all an asyncio primitive can offer, and that is the case
       the DN double-open race actually lives in.

    2. CROSS-PROCESS. If NADO_RUNTIME_MODE is ever switched to multiprocess, cycles
       run in worker PROCESSES and a module-level dict in the parent excludes
       nothing — the double-open would come back SILENTLY. Production is
       RUNTIME_MODE=single / NADO_USE_MULTIPROCESS_STRATEGIES=false today (verified
       on Fly), so this warns loudly rather than pretending to protect.
    """
    import asyncio as _aio

    global _warned_mp_cycle_lock
    if not _warned_mp_cycle_lock:
        try:
            from src.nadobro.runtime.runtime_supervisor import is_multiprocess_enabled

            if is_multiprocess_enabled():
                _warned_mp_cycle_lock = True
                logger.error(
                    "CYCLE-LOCK is in-process only, but the runtime is in "
                    "MULTIPROCESS mode — build+start is NOT serialized across "
                    "workers and a duplicate open (e.g. a Delta Neutral double "
                    "hedge) can recur. Use single mode or add a cross-process lock."
                )
        except Exception:  # noqa: BLE001  # policy: degrade-ok(multiprocess probe is a diagnostic; a failed import loses the warning, never the lock)
            pass

    try:
        loop = _aio.get_running_loop()
    except RuntimeError:
        loop = None

    key = f"{telegram_id}:{network}:{strategy}"
    cached = _CYCLE_LOCKS.get(key)
    if cached is not None:
        cached_loop, cached_lock = cached
        if cached_loop is loop and (loop is None or not loop.is_closed()):
            return cached_lock
        logger.warning(
            "CYCLE-LOCK rebound for %s: the cached lock belongs to a different or "
            "closed event loop. Serialization holds WITHIN a loop only.", key,
        )
    lock = _aio.Lock()
    _CYCLE_LOCKS[key] = (loop, lock)
    return lock


def release_cycle_lock(telegram_id: int, network: str, strategy: str) -> None:
    """Drop a cached lock when a strategy stops, so _CYCLE_LOCKS cannot grow
    without bound across long-lived processes."""
    _CYCLE_LOCKS.pop(f"{telegram_id}:{network}:{strategy}", None)


async def run_engine_cycle(
    telegram_id: int,
    network: str,
    state: Dict[str, Any],
    client: object,
    mid: float,
    product: str,
    product_id: int,
) -> dict:
    """Serialized entry point for one engine cycle.

    DN-DOUBLE-OPEN (prod session 167, 2026-07-28). ``_should_build_controller``
    is a read-then-act check with NO mutual exclusion, and bot_runtime's eager
    kickoff calls this function DIRECTLY — outside the ``_job_locks`` that
    serialize scheduled cycles. Those two raced 0.4s apart on a Delta Neutral
    start: both saw ``is_running`` False, both built a controller, both ran
    ``on_start``, and the hedge opened TWICE (``engine_started ...
    active_executors=2`` logged twice, 1.65s apart). One orphaned spot leg was
    left behind and the user ended up holding ~$99 of UNHEDGED spot BTC.

    A per-user lock makes build+start atomic, so the second caller sees the
    first's controller and ticks it instead of opening a second position. This
    guards every engine-mapped strategy, not just DN — any of them can be
    double-started by the same race.
    """
    strategy = str(state.get("strategy") or "")
    async with _cycle_lock(telegram_id, network, strategy):
        return await _run_engine_cycle_locked(
            telegram_id, network, state, client, mid, product, product_id,
        )


async def _run_engine_cycle_locked(
    telegram_id: int,
    network: str,
    state: Dict[str, Any],
    client: object,
    mid: float,
    product: str,
    product_id: int,
) -> dict:
    """Gated per-cycle driver called from bot_runtime's async loop. Starts the
    controller on first cycle, ticks it thereafter. Returns a dispatch-style
    result dict. Live execution validated on testnet.

    Always call via ``run_engine_cycle`` — this body is NOT re-entrant."""
    from src.nadobro.trading.engine_persistence import DbInventoryRepository

    strategy = str(state.get("strategy") or "")
    if strategy not in ENGINE_MAPPED_STRATEGIES:
        return {"success": False, "error": f"strategy '{strategy}' not engine-mapped"}

    if strategy == "vol":
        _hold_vol_run_terms(state)
    settings = {k: v for k, v in state.items() if not isinstance(v, (dict, list))}
    _start_lev = _f(settings, "leverage", 1)
    configs = map_strategy_config(strategy, settings, _dec(mid), product=product,
                                  leverage=int(_start_lev), network=network)
    limits = map_risk_limits(settings, strategy, leverage=_start_lev)

    # Financial overlay (background, no user config): compute a multi-timeframe
    # signal and apply BOUNDED overrides to the mapped configs before the
    # live-reconfigure path pushes them to the controller. Best-effort — any
    # failure leaves the base config untouched so a tick never breaks. The
    # overlay's own drawdown kill-switch lives in bot_runtime's session rail.
    await _maybe_apply_overlay(
        telegram_id, network, strategy, product, product_id, configs, state,
        client=client, mid=mid, limits=limits,
    )
    if strategy == "mid":
        _cap_mid_order_to_deployment(configs, limits)

    # NO_ORDERS_AUDIT-FIX-R2: inject the dgrid candle_provider HERE, because
    # this is where ``client`` and ``product_id`` are available. The provider
    # closure is recreated on every cycle, which is fine — the controller only
    # caches a reference at on_start.
    if strategy in ("grid", "rgrid", "dgrid", "mid") and configs.get("candle_provider") is None:
        _cli = client
        _pid = int(product_id)

        async def _candle_provider(_pair: str) -> list:
            # ASYNC: get_candlesticks is a sync SDK/REST call; with the gate
            # this provider now runs on EVERY tick of four strategies, so it
            # must go through the SDK thread pool instead of blocking the
            # event loop (the exact starvation class the blocking lint guards
            # — invisible here because the call is one level indirect).
            try:
                from src.nadobro.core.async_utils import run_blocking_sdk

                # 1m candles, last 200 — enough for ema_slow_period=50 + atr_window=14.
                return await run_blocking_sdk(
                    _cli.get_candlesticks, _pid, timeframe="1m", limit=200  # type: ignore[attr-defined]
                ) or []
            except Exception:  # noqa: BLE001 - never let candle fetch break a tick
                logger.warning(
                    "candle_provider failed for pair=%s product_id=%s",
                    _pair, _pid, exc_info=True,
                )
                return []

        configs["candle_provider"] = _candle_provider

    # Mid Mode v3 Phase 6: the forecast and mark-out providers. Injected HERE
    # for the same reason candle_provider is — this is where the network and
    # product are known — and as callables because engine/ has no module-level
    # import edge to market_data/. Mid only: FillAnchoredQuotingController and
    # RGridController inherit the same controller class.
    if strategy == "mid" and configs.get("signal_provider") is None:
        _net = str(network)
        _uid = int(telegram_id)
        _prod = str(product or "")

        async def _signal_provider(pair: str, nado_mid: object) -> object:
            """Hyperliquid forecast components, or an absence marker.

            Returns None when the feed should have this market and does not —
            the controller reads that as DEGRADED and widens. Returns
            ``{"supported": False}`` for a market HL never lists (equity/RWA),
            which must NOT read as degradation.
            """
            try:
                from src.nadobro.trading import hl_signals

                hl_signals.ensure_registered()
                return hl_signals.build_components(pair or _prod, nado_mid)
            except Exception:  # noqa: BLE001 - never let the feed break a tick
                logger.debug("signal_provider failed pair=%s", pair, exc_info=True)
                return None

        async def _markout_provider(half_spread_bp: float) -> float:
            """Measured-adverse-selection widening. TTL-cached, never blocking."""
            try:
                from src.nadobro.trading import markout_defense

                return await markout_defense.widen_factor(
                    _uid, _net, _prod, half_spread_bp=float(half_spread_bp),
                    product_id=int(product_id),
                )
            except Exception:  # noqa: BLE001 - a grading outage must not move quotes
                logger.debug("markout_provider failed product=%s", _prod, exc_info=True)
                return 1.0

        async def _levels_provider() -> object:
            """Support/resistance from HL 1m candles. TTL-cached, non-blocking."""
            try:
                from src.nadobro.trading import hl_levels, hl_signals

                return await hl_levels.levels_for(hl_signals.coin_for(_prod))
            except Exception:  # noqa: BLE001 - no levels just leaves the shape alone
                logger.debug("levels_provider failed product=%s", _prod, exc_info=True)
                return {}

        configs["signal_provider"] = _signal_provider
        configs["markout_provider"] = _markout_provider
        configs["levels_provider"] = _levels_provider

        # Phase 7 fast requote: announce interest so a material move on HL's
        # pushed book wakes this session via the existing nudge path instead of
        # waiting up to 8s for the next tick. The announcement EXPIRES, so a
        # stopped session stops being nudged with nothing to unregister, and
        # the listener is attached exactly once (module-level function, so the
        # registry's equality dedupe fires).
        try:
            from src.nadobro.strategy import hl_fast_requote

            hl_fast_requote.ensure_registered()
            hl_fast_requote.note_active(_uid, _net, _prod)
        except Exception:  # noqa: BLE001 - a missing feed just means slower ticks
            logger.debug("hl fast requote registration failed", exc_info=True)

    # BUG-TICK-1 recovery: if the local controller went terminal-FAILED (a
    # genuinely fatal error, or an exhausted transient-error streak), force a
    # rebuild even though a stale executor row may still make is_running()
    # report True via _remote_active. start() tears the FAILED controller down
    # before replacing it, so this cleanly resurrects a stalled strategy.
    needs_recovery = RUNTIME.needs_recovery(telegram_id, network, strategy)
    if needs_recovery:
        logger.warning(
            "engine controller FAILED for user=%s network=%s strategy=%s — "
            "rebuilding (BUG-TICK-1 recovery)",
            telegram_id, network, strategy,
        )
        if (strategy in ("grid", "rgrid", "dgrid")
                and not await RUNTIME.wind_down_failed(telegram_id, network, strategy)):
            return {
                "success": True, "action": "engine_winding_down", "strategy": strategy,
                "engine_diag": {"controller": "recovery", "gate_verdict": "PAUSE",
                                "gate_reason": "venue_residual", "gate_paused": True},
            }
    # Build decision. RUNTIME.tick only works on a LOCAL controller, so the
    # process running this cycle must own one. A worker that runs cycles ADOPTS
    # (builds) when it has no local active controller — even if a dead process
    # left a non-terminated executor row making is_running() True — otherwise a
    # crashed/recycled worker would no-op forever. The main/non-worker fallback
    # still defers to a live owner (is_running True) so it never double-builds.
    from src.nadobro.strategy.bot_runtime import is_process_worker_mode
    _has_local = RUNTIME.has_local_active(telegram_id, network, strategy)
    _worker_mode = is_process_worker_mode()
    _should_build = _should_build_controller(
        needs_recovery=needs_recovery,
        has_local_active=_has_local,
        worker_mode=_worker_mode,
        # is_running is only needed for the non-worker defer case; skip the DB
        # round-trip when the worker will adopt anyway.
        is_running=(False if (_worker_mode and not _has_local)
                    else RUNTIME.is_running(telegram_id, network, strategy)),
    )
    if _should_build:
        # Building opens exposure (Delta Neutral hedges at once), so the run must
        # still be the live one: a Stop can land while this cycle is working.
        from src.nadobro.core.async_utils import run_blocking_db as _run_db_live
        from src.nadobro.strategy.bot_runtime import is_run_live
        _not_live = {"success": True, "action": "run_no_longer_live", "strategy": strategy}
        if not await _run_db_live(is_run_live, telegram_id, network, state):
            logger.info("engine build skipped: run no longer live user=%s strategy=%s", telegram_id, strategy)
            return _not_live
        # A build OPENS (the ladder / hedge / first buy is placed in on_start,
        # before any tick is gated), so it waits while a loss limit is hit.
        from src.nadobro.core.async_utils import run_blocking_db
        from src.nadobro.trading import loss_limits

        _halt = await run_blocking_db(loss_limits.blocked_reason, int(telegram_id), network)
        if _halt:
            logger.warning(
                "engine build held by loss limit (%s) user=%s network=%s strategy=%s",
                _halt, telegram_id, network, strategy,
            )
            if int(_f(state, "runs", 0)) > 0:       # a fresh run has nothing out there
                await _hold_build_for_loss_limit(telegram_id, network, strategy, state)
            return {"success": True, "action": "loss_limit_hold", "strategy": strategy,
                    "paused_reason": _halt}
        state.pop("loss_hold_clean", None)
        _held_dn_progress = state.pop("loss_hold_dn_progress", None)
        meta = build_product_meta_from_catalog(client)
        # ensure the traded pair has metadata (fallback to a permissive default)
        if product not in meta:
            from src.nadobro.engine.adapter.nado import ProductMeta

            meta[product] = ProductMeta(int(product_id), _dec("0.01"), _dec("0.001"), _dec("1"))
        _cap_grid_levels(strategy, configs, meta[product].min_notional, mid)
        # NO_ORDERS_AUDIT-FIX-R1: DN needs metadata for BOTH legs (spot long +
        # perp short), each with its OWN product_id. The old fallback keyed both
        # legs to the SAME ``product_id`` — which would have traded the perp
        # twice instead of spot+perp. Resolve real per-leg ids (and the perp's
        # isolated-only flag) from the DN pair catalog.
        if strategy == "dn":
            _materialize_dn_leg_meta(meta, configs, client, network, product)
            # DN-ATTRIBUTION: give the controller a way to ask "what did THIS
            # session actually buy?" from the PERSISTED fills. Injected here (the
            # candle_provider pattern) because this is where the resolved per-leg
            # product_ids exist — the controller only knows pair STRINGS, and the
            # fill rows carry venue product names (KBTC), so names do not join.
            # engine/ stays DB-agnostic; only this closure touches the DB, and it
            # does so off the event loop.
            _sid = state.get("strategy_session_id")
            if _sid:
                _pid_by_pair = {}
                for _pair in (configs.get("trading_pair_long"), configs.get("trading_pair_short")):
                    _m = meta.get(str(_pair or ""))
                    if _m is not None:
                        try:
                            _pid_by_pair[str(_pair)] = int(getattr(_m, "product_id"))
                        except (TypeError, ValueError, AttributeError):
                            continue

                configs["session_fill_provider"] = _session_fill_provider(
                    int(_sid), network, _pid_by_pair)
        # SPOT-EXIT-GUARANTEE (moved AFTER _materialize_dn_leg_meta, audit round
        # 3: it used to run BEFORE the DN legs were registered, so
        # meta.get("BASE-USDT0") was always None and the floor was DEAD for DN).
        # A leg sized AT the venue minimum cannot be closed
        # by a resting limit — fees plus any adverse tick put the exit notional
        # under the floor, the venue rejects it, and the leg strands naked (kBTC
        # minimum $100 vs a ~$99 DN leg, 2026-07-28). Floor the ENTRY so the EXIT
        # still clears. Only ever RAISES the size, and only for the spot-holding
        # strategies; the perp side has no balance to strand.
        if strategy in ("dn", "vol"):
            try:
                from src.nadobro.quant.mm_quote_math import min_closeable_entry_notional

                _key = "leg_amount_quote" if strategy == "dn" else "total_amount_quote"
                _cur = float(configs.get(_key) or 0)
                _spot_pair = str(configs.get("trading_pair_long") or configs.get("trading_pair") or product)
                _mn = float(getattr(meta.get(_spot_pair), "min_notional", 0) or 0)
                _floor = min_closeable_entry_notional(_mn)
                if _floor > 0 and 0 < _cur < _floor:
                    configs[_key] = _dec(str(_floor))
                    # RISK-LIMITS MUST FOLLOW THE RAISE (audit round 4).
                    # `limits` was computed by map_risk_limits from the PRE-floor
                    # settings — for dn, per_order_cap = fixed_margin_usd * hedge
                    # * 2. A $50 leg therefore gets a $100 cap, and the floored
                    # $115 leg is REJECTED by the risk engine: the session goes
                    # LIVE and places nothing, which is the exact "LIVE but 0
                    # orders" failure that comment block warns about. Recompute the
                    # caps from the size we are actually going to trade. Safe here:
                    # `limits` is not consumed until build_orchestrator below.
                    _size_key = ("fixed_margin_usd" if strategy == "dn"
                                 else "session_margin_usd")
                    limits = map_risk_limits(
                        dict(settings, **{_size_key: _floor}),
                        strategy, leverage=_start_lev,
                    )
                    logger.warning(
                        "%s leg raised %.2f -> %.2f so the EXIT clears the venue "
                        "min notional %.2f on %s; risk caps recomputed to "
                        "single=%s position=%s (user=%s)",
                        strategy, _cur, _floor, _mn, _spot_pair,
                        limits.max_single_order_quote, limits.max_position_size_quote,
                        telegram_id,
                    )
            except Exception:  # noqa: BLE001 - best-effort, never block start
                logger.debug("closeable-entry floor skipped", exc_info=True)
            # DN-CYCLES fix: a rebuild (restart / worker handoff / recovery) used
            # to reset the controller's cycle counter to 0 and re-run the whole
            # configured cycle count. Restore the persisted progress so the
            # rebuilt controller resumes the count instead of restarting it.
            # GUARD: only restore for a run that has already ticked at least once
            # (state["runs"] > 0). A fresh user start has runs == 0, so a stale
            # progress row left by a prior crashed run (the controller_id is
            # stable across runs) can never bleed into a new run.
            if int(_f(state, "runs", 0)) > 0:
                try:
                    from src.nadobro.trading.engine_persistence import (
                        get_controller_progress,
                    )

                    _cid = deterministic_controller_id(strategy, telegram_id, network)
                    _prog = get_controller_progress(_cid) or _held_dn_progress or {}
                    if _prog:
                        configs["restore_cycles_completed"] = int(
                            _prog.get("cycles_completed") or 0
                        )
                        configs["restore_funding_usd"] = _prog.get("funding_earned_usd") or 0
                        # OPTION-1 anti-doubling reconcile: a rebuild (worker
                        # handoff / process restart) loses the in-memory
                        # controller, and RUNTIME.start clears the engine's
                        # inventory view — so on_start would open a SECOND hedge
                        # on top of the prior instance's still-open venue legs,
                        # orphaning the originals (no executor handle manages
                        # them). True "resume" needs executor rehydration; until
                        # then, if the persisted phase shows a cycle was in
                        # progress, FLATTEN any existing DN legs on the venue
                        # before re-opening so the new cycle starts from flat —
                        # never 2x exposure, never an unmanaged orphan. Closing
                        # nothing (already flat) is a safe no-op.
                        _phase = str(_prog.get("phase") or "").upper()
                        if _phase in {"OPENING", "HOLDING", "CLOSING"}:
                            try:
                                from src.nadobro.core.async_utils import run_blocking_sdk
                                from src.nadobro.trading.trade_service import (
                                    close_delta_neutral_legs,
                                )
                                logger.warning(
                                    "dn rebuild mid-cycle (phase=%s) — flattening any "
                                    "existing legs before re-open user=%s product=%s",
                                    _phase, telegram_id, product,
                                )
                                await run_blocking_sdk(
                                    close_delta_neutral_legs,
                                    telegram_id, product, network,
                                    source="dn_rebuild_reconcile",
                                    # Scoped to this session's own fills — an
                                    # unscoped flatten sold the user's holdings.
                                    strategy_session_id=state.get("strategy_session_id"),
                                )
                            except Exception:  # noqa: BLE001 - best-effort safety net
                                logger.warning(
                                    "dn rebuild reconcile flatten failed user=%s product=%s",
                                    telegram_id, product, exc_info=True,
                                )
                except Exception:  # noqa: BLE001 - restore is best-effort, never block start
                    logger.debug("dn progress restore skipped", exc_info=True)
        # VOL-STOP-RESET (self-review 2026-07-31): the controller's result, volume and
        # coins live in memory. A rebuild (recovery / worker handoff) that forgets them
        # restarts the user's stop loss from zero, buys on top of what is held and never
        # sells it. The run's recorded fills say what it did, up to the last order. They
        # are its session's own, so a fresh start never inherits a prior run.
        if strategy == "vol":
            configs["restore_cycles_completed"] = int(_f(state, "vol_cycles_completed", 0.0))
            if state.get("strategy_session_id"):
                from src.nadobro.core.async_utils import run_blocking
                from src.nadobro.strategy.strategy_lifecycle import volume_run_so_far

                so_far = await run_blocking(
                    volume_run_so_far, telegram_id, network, state, int(product_id))
                if so_far is None:
                    # Not known is not "nothing": placing an order now could buy twice.
                    return {
                        "success": False, "action": "engine_rebuild_waiting", "strategy": strategy,
                        "error": "Could not read what this run has traded so far, so no new order is "
                                 "placed. The bot tries again in a few seconds.",
                    }
                configs.update(so_far)
                # A stop loss or take profit that was reached stays reached.
                configs["restore_exit_reason"] = state.get("vol_exit_reason")
                configs["restore_exit_since"] = state.get("vol_exit_since")
                configs["restore_exit_result"] = state.get("vol_result_usd")
            elif int(_f(state, "runs", 0)) > 0:
                configs["restore_session_realized_pnl_usd"] = _f(state, "session_realized_pnl_usd", 0.0)
                configs["restore_session_volume_usd"] = _f(state, "volume_done_usd", 0.0)
        # VENUE BASELINE RESTORE (2026-09-16): the trigger Reverse Grid and D-Grid
        # capture the run's venue baseline (always 0 — a foreign position blocks
        # arming) on their first read and persist it as telemetry every cycle. A
        # REBUILD of the controller mid-session (worker handoff / FAILED-controller
        # recovery) must restore it, or the run's OWN open position would be read
        # as a foreign one — held forever, with the delegate's stop already
        # cancelled by the teardown. Same runs>0 guard as DN: a fresh start (runs
        # == 0, fresh state dict) never inherits one.
        if strategy in ("rgrid", "dgrid") and int(_f(state, "runs", 0)) > 0:
            _seed_key = "dgrid_venue_baseline" if strategy == "dgrid" else "grid_venue_baseline"
            _seed = state.get(_seed_key)
            if _seed is not None:
                try:
                    configs["venue_baseline"] = _dec(str(_seed))
                except Exception:  # noqa: BLE001 - an unusable seed is no seed
                    logger.debug("venue baseline restore skipped (unusable %r)", _seed)
                if strategy == "dgrid" and state.get("grid_net_base") is not None:
                    # sameproductcontention-4: how much of the venue's position is the
                    # run's own to clear. The rest belongs to somebody else.
                    configs["venue_own_base"] = _dec(str(_f(state, "grid_net_base", 0.0)))
                    # A fill after the last save is not in it, but it is in the session's
                    # recorded fills once the sync has seen it.
                    if state.get("strategy_session_id"):
                        configs["session_fill_provider"] = _session_fill_provider(
                            int(state["strategy_session_id"]), network, {product: int(product_id)})
        # Fill-anchored (grid/rgrid) exposure VWAP must be peculiar to THIS
        # session + user. Seed it from the run's OWN recorded fills
        # (get_session_recent_fills is scoped by strategy_session_id + user_id) so
        # the anchor is provably session-scoped and survives a rebuild — never the
        # whole platform or another run/strategy. Empty for a fresh session.
        if configs.get("controller_override") == "fill_anchored":
            try:
                from src.nadobro.core.async_utils import run_blocking_db
                from src.nadobro.trading.engine_persistence import resolve_running_session_id
                from src.nadobro.models.database import get_session_recent_fills

                _sid = await run_blocking_db(
                    resolve_running_session_id, strategy, telegram_id, network
                )
                if _sid:
                    configs["seed_fills"] = await run_blocking_db(
                        get_session_recent_fills,
                        int(_sid), network, limit=_FILL_HISTORY_SEED, user_id=telegram_id,
                    )
            except Exception:  # noqa: BLE001 - seeding is best-effort, never block start
                logger.debug("fill-anchored seed_fills skipped", exc_info=True)
        # Wire placement-time digest→session linking so every venue fill is
        # attributed to this run (source='strategy') even when the executor's own
        # fill detection misses it — the root fix for session-volume undercount.
        _placement_recorder = getattr(RUNTIME, "_trade_recorder", None)
        _placement_cid = deterministic_controller_id(strategy, telegram_id, network)

        def _link_placed_digest(digest: str) -> None:
            if _placement_recorder is not None and hasattr(_placement_recorder, "link_placement"):
                _placement_recorder.link_placement(_placement_cid, digest)

        adapter = build_adapter(client, meta, on_place=_link_placed_digest)
        if state.get("strategy_session_id"):
            adapter.own_part = _own_part_reader(telegram_id, network, int(state["strategy_session_id"]))
        # Again, now that the reads above are done: from here to the controller being
        # registered nothing waits, and a registered controller is one Stop can stop.
        if not await _run_db_live(is_run_live, telegram_id, network, state):
            return _not_live
        started_controller = await RUNTIME.start(
            telegram_id, network, strategy, configs, adapter, DbInventoryRepository(),
            limits=limits,
            # mmengine-mid-rebuild-resets-exposure: Mid does nothing about a position
            # it does not know of, so a rebuild that forgot it quoted a fresh full
            # deployment on top. Runs > 0 = this run has already cycled (the guard the
            # restores above use), so a new run still starts clean.
            keep_inventory=strategy == "mid" and int(_f(state, "runs", 0)) > 0,
        )
        # Fail loudly when the controller could not start. If on_start raised
        # (e.g. a leg rejected by the risk gate or the venue), spawn_controller
        # marks the controller FAILED and EngineRuntime.start unregisters it.
        # Returning success here is what produced the silent "LIVE but 0 orders"
        # state — instead, surface the reason and let the caller tear down.
        registered = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        orch = RUNTIME._orchestrators.get((telegram_id, network, strategy))      # noqa: SLF001
        start_failed = registered is None or (
            started_controller is not None
            and started_controller.state is ControllerState.FAILED
        )
        if start_failed and not await _run_db_live(is_run_live, telegram_id, network, state):
            return _not_live            # stopped while it was starting, not a failure
        if start_failed:
            reason = (
                getattr(started_controller, "_start_error", None)
                or "controller failed to start"
            )
            logger.error(
                "engine start FAILED user=%s network=%s strategy=%s reason=%s",
                telegram_id, network, strategy, reason,
            )
            try:
                await RUNTIME.stop(telegram_id, network, strategy)
            except Exception:  # noqa: BLE001
                logger.warning("engine start cleanup failed after spawn failure", exc_info=True)
            return {
                "success": False,
                "error": _friendly_start_error(str(reason)),
                "action": "engine_start_failed",
                "strategy": strategy,
            }
        active_n = len(orch.list(registered.id, active_only=True)) if (registered and orch) else 0
        logger.info(
            "engine_started user=%s network=%s strategy=%s active_executors=%s",
            telegram_id, network, strategy, active_n,
        )
        # Seed progress immediately so /status shows it right after Start
        # (DN spawns on_start, so there's no follow-up tick to wait for).
        _persist_dn_progress(telegram_id, network, strategy)
        action = "engine_recovered" if needs_recovery else "engine_started"
        if needs_recovery:
            state["last_recovery_ts"] = time.time()
        start_result: Dict[str, Any] = {"success": True, "action": action, "strategy": strategy}
        try:
            counts_fn = getattr(registered, "order_counts", None)
            if callable(counts_fn):
                _counts = counts_fn() or {}
                if _counts:
                    start_result["order_counts"] = _counts
            if strategy == "vol":
                vol_metrics_fn = getattr(registered, "volume_metrics", None)
                if callable(vol_metrics_fn):
                    _vol_metrics = vol_metrics_fn() or {}
                    start_result.update(_vol_metrics)
                    for key, value in _vol_metrics.items():
                        state[key] = value
        except Exception:  # noqa: BLE001 - start telemetry is best-effort
            logger.debug("engine start telemetry skipped", exc_info=True)
        return start_result

    if strategy in _LIVE_RECONFIGURABLE_STRATEGIES and _has_local:
        controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        orch = RUNTIME._orchestrators.get((telegram_id, network, strategy))      # noqa: SLF001
        if controller is not None and orch is not None:
            if strategy in ("grid", "rgrid", "dgrid"):
                try:
                    _floor: object = controller.adapter.min_notional(product)
                except Exception:  # noqa: BLE001 - a pair the adapter does not know cannot be ordered either
                    _floor = 0
                _cap_grid_levels(strategy, configs, _floor, mid)
            old_sig = _live_config_signature(controller.configs, controller.limits)
            new_sig = _live_config_signature(configs, limits)
            # A grid edit re-places the ladder, so it waits while a loss limit is hit
            # (the signature still differs, so it is applied once the limit clears).
            await _refresh_loss_limits(orch, telegram_id, network)
            _provider = getattr(orch, "risk_state_provider", None)
            _requote_held = (
                strategy in ("grid", "dgrid")
                and configs.get("controller_override") != "fill_anchored"
                and _provider is not None and orch.risk is not None
                and not orch.risk.loss_check(_provider(controller.id))[0]
            )
            if old_sig != new_sig and not _requote_held:
                await _apply_live_controller_update(strategy, controller, orch, configs, limits, mid)
                logger.info(
                    "engine live config updated user=%s network=%s strategy=%s",
                    telegram_id, network, strategy,
                )

    if strategy in ("vol", "dn"):
        _push_run_terms(
            strategy, RUNTIME._controllers.get((telegram_id, network, strategy)), configs)  # noqa: SLF001

    # Overlay read -> controller, every cycle and OUTSIDE the live-config path.
    # D-Grid weighs it when deciding a flip and R-Grid surfaces it on /status, but
    # neither may cost a venue round trip: this is a pure attribute write, whereas
    # letting it flip the config signature re-quotes the whole ladder (see
    # _LIVE_CONFIG_SIGNATURE_EXCLUDE).
    try:
        _sig_ctrl = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        if _sig_ctrl is not None and hasattr(_sig_ctrl, "signal_regime"):
            _sig_ctrl.signal_regime = str(configs.get("signal_regime", "") or "")
            try:
                _sig_ctrl.signal_confidence = float(configs.get("signal_confidence", 0.0) or 0.0)
            except (TypeError, ValueError):
                _sig_ctrl.signal_confidence = 0.0
        if _sig_ctrl is not None:
            _push_overlay_posture(_sig_ctrl, configs)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(advisory read; the tick must run)
        logger.debug("overlay signal push failed", exc_info=True)

    await RUNTIME.tick(telegram_id, network, strategy)
    # Regime-gate transition: surfaced exactly once per QUOTE<->PAUSE flip so
    # bot_runtime can notify the user ("paused — trending; resumes on range").
    gate_event = None
    dn_events: list = []
    dgrid_event = None
    dgrid_metrics: Dict[str, Any] = {}
    grid_metrics: Dict[str, Any] = {}
    order_counts: Dict[str, Any] = {}
    vol_metrics: Dict[str, Any] = {}
    try:
        controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        if controller is not None:
            gate_event = controller.consume_gate_event()
            consume_dn = getattr(controller, "consume_dn_events", None)
            if callable(consume_dn):
                dn_events = consume_dn() or []
            # Dynamic Grid: surface the GRID<->RGRID flip (notify once) and the
            # live phase/variance telemetry (powers the /status dashboard,
            # which previously always read GRID / 0.00 / 0.0bp).
            consume_dgrid = getattr(controller, "consume_dgrid_event", None)
            if callable(consume_dgrid):
                dgrid_event = consume_dgrid()
            metrics_fn = getattr(controller, "dgrid_metrics", None)
            if callable(metrics_fn):
                dgrid_metrics = metrics_fn() or {}
            # Grid / Reverse Grid anchor/side/reset telemetry for /status.
            grid_metrics_fn = getattr(controller, "grid_metrics", None)
            if callable(grid_metrics_fn):
                grid_metrics = grid_metrics_fn() or {}
            # Real venue-order activity (placed/filled/cancelled) — the cycle
            # result otherwise carries no count, leaving the per-cycle log and
            # /status stuck at 0 for engine strategies.
            counts_fn = getattr(controller, "order_counts", None)
            if callable(counts_fn):
                order_counts = counts_fn() or {}
            # Mid Mode v3: the resolved profile, the fee floor, alpha and the
            # defensive state, for /mm_status. ``ladder_metrics`` had NO reader
            # until now, so the dashboard could not say which playbook was
            # running or whether the signal feed was alive.
            if strategy == "mid":
                lm_fn = getattr(controller, "ladder_metrics", None)
                if callable(lm_fn):
                    state["mm_engine_metrics"] = lm_fn() or {}
                    state["mid_budget_used_usd"] = float(
                        state["mm_engine_metrics"].get("expected_budget_used_usd") or 0.0
                    )
            if strategy == "vol":
                vol_metrics_fn = getattr(controller, "volume_metrics", None)
                if callable(vol_metrics_fn):
                    vol_metrics = vol_metrics_fn() or {}
                    for key, value in vol_metrics.items():
                        state[key] = value
            # DN: surface the live funding rate + unfavorable-debounce to
            # /status. These were referenced by the status card but NEVER
            # written anywhere, so the dashboard showed "Rate 0.000000"
            # permanently. The controller refreshes last_funding_rate each
            # (throttled) HOLDING poll; persist it into runtime state here.
            if strategy == "dn":
                _fr = getattr(controller, "last_funding_rate", None)
                if _fr is not None:
                    try:
                        state["dn_last_funding_rate"] = float(_fr)
                    except (TypeError, ValueError):
                        pass
                state["dn_unfavorable_count"] = int(
                    getattr(controller, "funding_unfavorable_count", 0) or 0
                )
    except Exception:  # policy: degrade-ok(gate notify is best-effort)
        gate_event = None
        vol_metrics = {}
    # Persist DN live progress so /status (main process) can read it from the
    # worker that runs the cycle.
    _persist_dn_progress(telegram_id, network, strategy)
    # NO_ORDERS_AUDIT-FIX-DIAG: capture the decisive "why no orders" facts for
    # the grid family (gate verdict/reason, candle count, mid, active executors,
    # last spawn-refusal reason) so bot_runtime can log them in the SERVICES
    # stream — the controllers log these but under engine.controllers, which is
    # easy to miss. Surfaced as result["engine_diag"]; cheap, best-effort.
    engine_diag: Dict[str, Any] = {}
    try:
        orch = RUNTIME._orchestrators.get((telegram_id, network, strategy))  # noqa: SLF001
        controller = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        if controller is not None:
            active_n = len(orch.list(controller.id, active_only=True)) if orch is not None else None
            spawn_reason = orch.last_spawn_reason(controller.id) if orch is not None else None
            engine_diag = {
                # Controller identity FIRST: the candle/mid/phase/vr telemetry
                # below exists ONLY on the DynamicGrid family. For FillAnchored
                # (Momentum/taker), MarketMaking (mid) and the classic Grid
                # ladder those attributes are absent, and emitting their
                # getattr defaults (candles=0 mid=None phase=None) falsely reads
                # as a starved grid — the exact misdiagnosis this identity + the
                # conditional fields below prevent.
                "controller": type(controller).__name__,
                "active_executors": active_n,
                "gate_verdict": getattr(controller, "gate_verdict", None),
                "gate_reason": getattr(controller, "gate_reason", None) or "",
                "gate_paused": bool(getattr(controller, "gate_paused", False)),
                "spawn_refused": spawn_reason,
            }
            # Only report regime/candle telemetry the controller actually has,
            # so an absent field prints as "n/a" (not a misleading 0/None).
            if hasattr(controller, "_last_candle_count"):
                engine_diag["candle_count"] = int(getattr(controller, "_last_candle_count", 0) or 0)
            if hasattr(controller, "_last_mid"):
                engine_diag["mid"] = str(getattr(controller, "_last_mid", None))
            if hasattr(controller, "current_phase"):
                engine_diag["phase"] = getattr(controller, "current_phase", None)
            if hasattr(controller, "variance_ratio"):
                engine_diag["variance_ratio"] = float(getattr(controller, "variance_ratio", 0.0) or 0.0)
            # RE-QUOTE DIAGNOSTIC: why the ladder did (not) follow price this
            # cycle. A grid that stops moving while the market trends loses its
            # edge, and the gate is invisible without these three numbers:
            # drift from the anchor, the threshold it must clear, and the anchor
            # itself. (Fly retains only ~100 log lines, so this must be on the
            # per-cycle line to be catchable in a real trending window.)
            if hasattr(controller, "realized_move_bp"):
                engine_diag["move_bp"] = round(
                    float(getattr(controller, "realized_move_bp", 0.0) or 0.0), 1)
            if hasattr(controller, "reset_threshold_bp"):
                engine_diag["reset_bp"] = round(
                    float(getattr(controller, "reset_threshold_bp", 0.0) or 0.0), 1)
            # ``_grid_anchor_mid`` is DynamicGrid's name for it. R-Grid keeps its
            # own on ``_last_anchor``/``_anchor``, so this printed anchor=n/a for
            # rgrid — and the anchor is the ONE number that explains a dark
            # R-Grid, because its triggers are anchor x (1 -+ band). A session
            # reported as "no orders, just skipping" (2026-08-09) showed
            # active=0 mid=1916.75 anchor=n/a for exactly that reason; the anchor
            # was frozen on its seed and printing it would have said so at once.
            _anchor = next(
                (getattr(controller, attr, None)
                 for attr in ("_grid_anchor_mid", "_last_anchor", "_anchor")
                 if getattr(controller, attr, None) is not None),
                None,
            )
            if _anchor is not None:
                engine_diag["anchor"] = str(_anchor)
            logger.debug(
                "engine_ticked user=%s strategy=%s active_executors=%s",
                telegram_id, strategy, active_n,
            )
    except Exception:  # noqa: BLE001  # policy: degrade-ok(diagnostics-only block)
        engine_diag = {}
    result: Dict[str, Any] = {"success": True, "action": "engine_ticked", "strategy": strategy}
    if vol_metrics:
        result.update(vol_metrics)
    # VOL-LOOP completion: a controller that has finished its work (e.g. Volume
    # reached its target volume / cap) signals it via ``completed`` so bot_runtime
    # can finalize the session instead of leaving the strategy idling "running".
    try:
        _ctrl_done = RUNTIME._controllers.get((telegram_id, network, strategy))  # noqa: SLF001
        if _ctrl_done is not None and getattr(_ctrl_done, "completed", False):
            result["done"] = True
            result["action"] = "engine_completed"
            result["stop_reason"] = str(getattr(_ctrl_done, "stop_reason", "") or "completed")
            _vol_done = getattr(_ctrl_done, "session_volume_usd", None)
            if _vol_done is not None:
                result["session_volume_usd"] = float(_vol_done)
    except Exception:  # noqa: BLE001 - completion surfacing is best-effort
        logger.debug("completion surface failed", exc_info=True)
    if engine_diag:
        result["engine_diag"] = engine_diag
    if gate_event:
        result["gate_event"] = gate_event
    if dn_events:
        result["dn_events"] = dn_events
    if dgrid_metrics:
        result["dgrid_metrics"] = dgrid_metrics
    if grid_metrics:
        result["grid_metrics"] = grid_metrics
    if order_counts:
        result["order_counts"] = order_counts
    if dgrid_event:
        result["dgrid_event"] = dgrid_event
    return result
