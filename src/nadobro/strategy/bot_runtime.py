import asyncio
import contextlib
import functools
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone

# The margin a run was started with. Its SL and TP are a percentage of this amount.
RUN_MARGIN_KEY = "run_margin_usd"

# Keys that must never be overwritten from persisted strategy *settings* into live runtime state.
_STRATEGY_SETTINGS_RUNTIME_BLOCKLIST = frozenset({
    RUN_MARGIN_KEY,
    "running", "boot_id", "wallet_address", "strategy", "strategy_id_v2", "product", "last_run_ts", "runs", "started_at",
    "reference_price", "last_error", "error_streak", "last_action", "last_action_detail",
    "strategy_session_id", "bro_state", "mm_paused", "mm_pause_reason", "mm_last_metrics",
    "worker_group", "worker_last_heartbeat", "last_dispatch_ts", "last_cycle_ms",
    "last_cycle_result", "worker_pid", "grid_anchor_price", "grid_buy_exposure_price",
    "grid_sell_exposure_price", "grid_drift_from_anchor_pct", "grid_reset_active",
    "grid_reset_side", "grid_last_cycle_pnl_usd",
    # fill-anchored grid soft-reset telemetry (green/red trigger levels).
    "grid_reset_up_price", "grid_reset_down_price", "grid_soft_reset_engaged",
    "grid_net_base", "grid_reset_threshold_bp", "grid_mode",
    # trigger Reverse Grid ladder telemetry (rungs / step / stop / trail) and the
    # D-Grid run baseline — controller-derived, never user settings.
    "grid_rungs_armed", "grid_rungs_per_side", "grid_step_bp", "grid_stop_level",
    "grid_trail_armed", "dgrid_venue_baseline", "grid_venue_baseline",
    "grid_stop_digest", "grid_trigger_digests",
    # MM participation/duration (TWAP): preset + user duration are start-snapshot
    # (they freeze the chunk/run-duration computed at start, like vol_direction);
    # the computed run duration, chunk + one-shot notify flag are runtime-owned.
    # NOTE: twap_pause_move_bp is intentionally NOT here — it is read every cycle
    # so live UI edits to the fast-move pause threshold take effect mid-run.
    "participation_preset", "mm_duration_minutes", "mm_run_duration_minutes",
    "mm_duration_target_notified", "mm_cycle_notional_usd",
    # TWAP fast-move pause runtime telemetry (last mid baseline, paused flag).
    "twap_last_mid", "twap_paused",
    # Mid expected-budget consumption is controller-derived state. It is passed
    # back into the mapper on recovery, never read from user settings.
    "mid_budget_used_usd",
    "dn_last_funding_rate", "dn_unfavorable_count",
    "dn_mode", "order_observability",
    "last_error_category", "vol_order_attempts", "vol_order_failures", "last_order_error", "last_order_ts",
    "vol_market",
    # VOL perp direction is chosen at start (Start Long / Start Short). Saved dashboard
    # `vol_direction` must not overwrite live runtime each tick — that caused opposite-side
    # entries when UI showed one direction and stale settings said another.
    "vol_direction",
})

from src.nadobro.config import (
    get_dn_pair,
    get_dn_products,
    get_product_id,
    get_product_max_leverage,
    get_spot_product_id,
    get_perp_products,
    list_volume_spot_product_names,
    normalize_volume_spot_symbol,
)
from src.nadobro.models.database import (
    get_bot_state_raw, set_bot_state,
    insert_strategy_session, update_strategy_session, increment_session_metrics,
    get_running_strategy_sessions, rollup_session_from_trades,
)
from src.nadobro.db import execute_returning, query_all
from src.nadobro.users.admin_service import is_trading_paused
from src.nadobro.users.settings_service import get_strategy_settings
from src.nadobro.trading.trade_service import (
    close_all_positions,
    close_delta_neutral_legs,
    get_trade_analytics,
)
from src.nadobro.users.user_service import (
    get_user_nado_client,
    get_user_readonly_client,
    get_user,
    run_strategy_start_preflight,
)
from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.core.perf import timed_metric, record_metric
from src.nadobro.utils.env import env_bool, env_float, env_tristate
from src.nadobro.core.cadence import FAST_CADENCE_STRATEGIES, effective_interval_seconds
from src.nadobro.trading import execution_queue
from src.nadobro.trading.execution_queue import enqueue_strategy
from src.nadobro.core.feature_flags import legacy_bro_autoloop_enabled
from src.nadobro.strategy.strategy_registry import (
    SUPPORTED_STRATEGIES,
    migrate_state_strategy,
    normalize_strategy_id,
    runtime_strategy_default,
    strategy_display_name,
)
from src.nadobro.strategy.strategy_lifecycle import (
    cleanup_after_late_cycle,
    cleanup_strategy_positions,
    close_own_part_only,
    unresolved_close_product,
)
from src.nadobro.strategy import pending_cleanup, run_endings

logger = logging.getLogger(__name__)

STATE_PREFIX = "strategy_bot:"
RUNTIME_TICK_SECONDS = 20
BRO_MIGRATION_NOTICE = "Legacy Alpha Agent has been retired. Pick a strategy from the Strategy hub or use the Nado Vault."

# User-facing strategy names for runtime notifications. Several strategies share
# one controller (rgrid + dgrid both run DynamicGridController), so messages must
# name the mode the USER started, not the controller behind it.
_STRATEGY_DISPLAY_NAMES = {
    "grid": "GRID",
    "rgrid": "Reverse GRID",
    "dgrid": "Dynamic GRID",
    "mid": "Mid Mode",
    "vol": "Vol Bot",
    "dn": "Delta Neutral",
}


def _strategy_cycle_timeout_seconds() -> float | None:
    """Wall-clock cap for one strategy cycle (single-process path). 0 or unset disables."""
    raw = (os.environ.get("NADO_STRATEGY_CYCLE_TIMEOUT_SECONDS") or "180").strip()
    try:
        v = float(raw)
    except ValueError:
        return 180.0
    if v <= 0:
        return None
    return v


def _vol_use_multiprocess() -> bool:
    return env_bool("NADO_VOL_USE_MULTIPROCESS", False)


def _strategy_use_multiprocess(strategy: str) -> bool:
    strategy_key = str(strategy or "").lower().strip()
    specific = env_tristate(f"NADO_{strategy_key.upper()}_USE_MULTIPROCESS")
    if specific is not None:
        return specific
    if strategy_key == "vol":
        return _vol_use_multiprocess()
    return env_bool("NADO_USE_MULTIPROCESS_STRATEGIES", False)


def _vol_call_timeout_seconds() -> float:
    raw = (os.environ.get("NADO_VOL_CALL_TIMEOUT_SECONDS") or "12").strip()
    try:
        val = float(raw)
    except Exception:
        return 12.0
    return max(3.0, val)


MAX_OPEN_ORDERS_PER_PRODUCT = 6
STRATEGY_ERROR_ALERT_STREAK = 3

# Engine strategies that spawn their executors on the first *tick* (not in
# on_start). For these the eager kickoff must fire an immediate follow-up tick
# or the strategy posts nothing until the scheduler's next interval. rgrid now
# runs DynamicGridController (spawns in on_tick), so it joins this set.
_SPAWN_ON_TICK_STRATEGIES = {"dgrid", "rgrid", "mid"}

_bot_app = None
_runtime_loop: asyncio.AbstractEventLoop | None = None
_tasks: dict[str, asyncio.Task] = {}
_job_locks: dict[str, asyncio.Lock] = {}
_job_pending_payloads: dict[str, dict] = {}
_job_coalesce_counts: dict[str, int] = {}
_job_stats: dict[str, int] = {
    "cycles_started": 0,
    "cycles_ok": 0,
    "cycles_failed": 0,
    "coalesced_ticks": 0,
    "deferred_cycles": 0,
    "cycle_timeouts": 0,
    "vol_coalesced_ticks": 0,
    "vol_deferred_cycles": 0,
    "vol_overlap_skips": 0,
}
_process_worker_mode = False
_SAFETY_NOOP = "safety_noop"
_CYCLE_SKIP_MARKERS = frozenset({"maintenance_pause", "skipped_interval"})


def _normalize_strategy_id(strategy: str) -> str:
    return normalize_strategy_id(strategy)


def _migrate_state_strategy(state: dict) -> dict:
    return migrate_state_strategy(state)


def _safe_last_run_ts(raw) -> float:
    """Parse last_run_ts from JSON state (float, ISO string, or datetime)."""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, datetime):
        try:
            return float(raw.timestamp())
        except Exception:
            return 0.0
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return 0.0
        try:
            return float(s)
        except ValueError:
            pass
        try:
            iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
            return float(datetime.fromisoformat(iso).timestamp())
        except Exception:
            return 0.0
    return 0.0


def _strategy_display_name(strategy: str) -> str:
    return strategy_display_name(strategy)


def _market_label_for_strategy(strategy: str, product: str, state: dict | None = None) -> str:
    """Return a user-facing market label like 'KBTC SPOT' or 'BTC-PERP'.

    Volume is spot-only as of 2026-05 — its alerts must not show '-PERP'. All
    other strategies (GRID family, MM, MID, DN, BRO) trade perps and keep the
    legacy '-PERP' suffix.
    """
    s = str(strategy or "").strip().lower()
    p = str(product or "").upper()
    if s == "vol":
        return f"{p} SPOT"
    return f"{p}-PERP"


def _update_order_observability(state: dict, result: dict) -> None:
    obs = state.get("order_observability")
    if not isinstance(obs, dict):
        obs = {
            "cycles": 0,
            "ok_cycles": 0,
            "failed_cycles": 0,
            "cycles_with_orders": 0,
            "zero_order_cycles": 0,
            "orders_placed": 0,
            "orders_filled": 0,
            "orders_cancelled": 0,
            "last_action": "",
            "last_reason": "",
            "last_ts": 0.0,
        }

    orders_placed = int(result.get("orders_placed", 0) or 0)
    orders_filled = int(result.get("orders_filled", 0) or 0)
    orders_cancelled = int(result.get("orders_cancelled", 0) or 0)
    success = bool(result.get("success", True))

    obs["cycles"] = int(obs.get("cycles", 0) or 0) + 1
    if success:
        obs["ok_cycles"] = int(obs.get("ok_cycles", 0) or 0) + 1
    else:
        obs["failed_cycles"] = int(obs.get("failed_cycles", 0) or 0) + 1

    if orders_placed > 0:
        obs["cycles_with_orders"] = int(obs.get("cycles_with_orders", 0) or 0) + 1
    else:
        obs["zero_order_cycles"] = int(obs.get("zero_order_cycles", 0) or 0) + 1

    obs["orders_placed"] = int(obs.get("orders_placed", 0) or 0) + orders_placed
    obs["orders_filled"] = int(obs.get("orders_filled", 0) or 0) + orders_filled
    obs["orders_cancelled"] = int(obs.get("orders_cancelled", 0) or 0) + orders_cancelled
    obs["last_action"] = str(result.get("action") or "")
    obs["last_reason"] = str(
        result.get("reason")
        or result.get("detail")
        or result.get("error")
        or result.get("order_error")
        or ""
    )[:200]
    obs["last_ts"] = time.time()
    state["order_observability"] = obs


def _categorize_runtime_error(error_msg: str) -> str:
    msg = str(error_msg or "").lower()
    if not msg or msg == "none":
        return "unknown"
    if "wallet not initialized" in msg or "wallet client unavailable" in msg:
        return "wallet_not_initialized"
    if "wallet not linked" in msg:
        return "wallet_not_linked"
    if "builder routing misconfigured" in msg:
        return "builder_misconfigured"
    if "market price" in msg:
        return "market_data"
    if "timed out" in msg:
        return "timeout"
    if "network mismatch" in msg or "mode switched" in msg:
        return "network_mismatch"
    return "execution"


def _merge_vol_order_counters(state: dict, result: dict) -> None:
    for key in (
        "vol_phase",
        "volume_done_usd",
        "volume_remaining_usd",
        "session_volume_usd",
        "session_realized_pnl_usd",
        "vol_cycles_completed",
        "vol_entry_size",
        "vol_entry_quote",
        "vol_entry_price",
        "vol_entry_fill_ts",
        "vol_close_size",
        # VOL-OPEN-BASE-MERGE: the controller publishes vol_open_base
        # (entry_base - sold_base; 0 when flat) so the spot-sweep sizer
        # (_managed_volume_spot_size) sells the EXACT still-held base and 0 when
        # flat — but it was never in this whitelist, so it never reached state and
        # the guard was dead: a stop firing while the vol bot was flat in
        # cycle_gap fell through to the legacy sizer and could market-sell the
        # user's OWN pre-existing spot. Merge it so the guard actually engages.
        "vol_open_base",
        "vol_exit_since",
        "vol_last_order_digest",
        "vol_last_order_kind",
    ):
        if key in result:
            state[key] = result[key]
    attempts = int(result.get("vol_order_attempts") or 0)
    failures = int(result.get("vol_order_failures") or 0)
    if attempts > 0:
        state["vol_order_attempts"] = int(state.get("vol_order_attempts") or 0) + attempts
        state["last_order_ts"] = time.time()
    if failures > 0:
        state["vol_order_failures"] = int(state.get("vol_order_failures") or 0) + failures
    last_order_error = str(result.get("last_order_error") or "").strip()
    if last_order_error:
        state["last_order_error"] = last_order_error[:220]
        state["last_error_category"] = _categorize_runtime_error(last_order_error)


def _format_cycle_failure_error(strategy: str, result: dict) -> str:
    raw = str(result.get("error") or result.get("order_error") or "unknown").strip()
    category = _categorize_runtime_error(raw)
    action = str(result.get("action") or "cycle")
    return f"{strategy.upper()}[{action}/{category}]: {raw}"[:300]


def _cycle_result_label(ok: bool, error_msg: str | None) -> str:
    if not ok:
        return "error"
    marker = str(error_msg or "").strip().lower()
    if marker in _CYCLE_SKIP_MARKERS:
        return "skipped"
    return "ok"


def _is_quiet_safety_pass(ok: bool, error_msg: str | None) -> bool:
    """A rails-only pass (the 15s SL/TP poll) in which no rail fired."""
    return bool(ok) and error_msg == _SAFETY_NOOP


def set_bot_app(app):
    global _bot_app, _runtime_loop
    _bot_app = app
    try:
        _runtime_loop = asyncio.get_running_loop()
    except RuntimeError:
        # Called outside of event loop; _ensure_task will latch loop later.
        pass


def _task_key(telegram_id: int, network: str) -> str:
    return f"{telegram_id}:{network}"


def _state_key(telegram_id: int, network: str) -> str:
    return f"{STATE_PREFIX}{telegram_id}:{network}"


def _default_state() -> dict:
    return {
        "running": False,
        "strategy": None,
        "product": "BTC",
        "notional_usd": 100.0,
        "spread_bp": 5.0,
        "tp_pct": 1.0,
        "sl_pct": 0.5,
        "leverage": 3.0,
        "slippage_pct": 1.0,
        "interval_seconds": 60,
        "reference_price": 0.0,
        "started_at": None,
        "last_run_ts": 0.0,
        "last_error": None,
        "error_streak": 0,
        "runs": 0,
        "worker_group": None,
        "worker_last_heartbeat": 0.0,
        "last_dispatch_ts": 0.0,
        "last_cycle_ms": 0.0,
        "last_cycle_result": "",
        "worker_pid": None,
        "last_error_category": "",
        "vol_order_attempts": 0,
        "vol_order_failures": 0,
        "last_order_error": "",
        "last_order_ts": 0.0,
    }


def _load_state(telegram_id: int, network: str) -> dict:
    raw = get_bot_state_raw(_state_key(telegram_id, network))
    if not raw:
        return _default_state()
    try:
        loaded = json.loads(raw)
        state = _default_state()
        state.update(loaded if isinstance(loaded, dict) else {})
        _migrate_state_strategy(state)
        return state
    except Exception:
        logger.warning("Invalid bot state JSON for user %s", telegram_id)
        return _default_state()


# Every run is stamped with the process that started it. A run from an earlier
# process is stood down, never traded or closed (redeploys never resume).
BOOT_ID = pending_cleanup.BOOT_ID


_PG_INVALID_TEXT = "22P02"         # invalid_text_representation: not JSON


def _finite(value):
    """``value`` with NaN/Infinity as None: json.dumps writes them as bare words
    that Postgres rejects as JSON, which would fail every later conditional save."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _save_state(telegram_id: int, network: str, state: dict):
    set_bot_state(_state_key(telegram_id, network), _finite(state))


def _save_state_if_live(telegram_id: int, network: str, state: dict) -> bool:
    """Save a CYCLE's copy of the run, but only while that same run is still the
    live one; returns whether it was. One statement, so a Stop (or a Stop and a
    new Start) that landed while the cycle was working is never overwritten with
    the copy the cycle loaded before it (lifecycle-stop-undone-by-inflight-cycle).
    Start and Stop themselves use the unconditional ``_save_state``."""
    key = _state_key(telegram_id, network)

    def _save() -> bool:
        return execute_returning(
            """UPDATE bot_state SET value = %s, updated_at = %s
               WHERE key = %s
                 AND value::jsonb ->> 'running' = 'true'
                 AND COALESCE(value::jsonb ->> 'strategy_session_id', '') = %s
               RETURNING key""",
            (
                json.dumps(_finite(state)), datetime.now(timezone.utc).isoformat(),
                key, str(state.get("strategy_session_id") or ""),
            ),
        ) is not None

    try:
        return _save()
    except Exception as exc:
        if getattr(exc, "pgcode", None) != _PG_INVALID_TEXT:
            raise
    # The STORED row holds a NaN or Infinity, from before every save cleaned them.
    # Clean it in place, unless somebody wrote it meanwhile, and ask again.
    raw = get_bot_state_raw(key)
    execute_returning(
        "UPDATE bot_state SET value = %s WHERE key = %s AND value = %s RETURNING key",
        (json.dumps(_finite(json.loads(raw or "{}"))), key, raw),
    )
    return _save()


def is_run_live(telegram_id: int, network: str, state: dict) -> bool:
    """Whether the stored run is still the one ``state`` was loaded from. A row
    that does not exist cannot contradict it; an unreadable one raises."""
    raw = get_bot_state_raw(_state_key(telegram_id, network))
    if not raw:
        return True
    stored = json.loads(raw)
    return bool(stored.get("running")) and (
        str(stored.get("strategy_session_id") or "") == str(state.get("strategy_session_id") or "")
    )


# --- the wallet a run belongs to --------------------------------------------------
# Every venue client is resolved by USER, so after a re-link the rails, Stop and
# the cleanup retries of a run started on wallet A would act on wallet B.
def _linked_wallet(telegram_id: int) -> str:
    return str(getattr(get_user(telegram_id), "main_address", None) or "").lower()


def _is_other_wallet(telegram_id: int, recorded) -> bool:
    """Whether ``recorded`` (the wallet a run or cleanup belongs to) is not the one
    linked now. Compares the main address, never the signer: a new key for the same
    wallet is the same wallet. Nothing recorded (older rows) is unknown: False."""
    return bool(recorded) and str(recorded).lower() != _linked_wallet(telegram_id)


def _short_wallet(address) -> str:
    text = str(address or "")
    return f"{text[:6]}...{text[-4:]}" if len(text) > 12 else text


def _other_wallet_error(state: dict) -> str:
    return _user_text(
        "it was started on wallet {wallet} and a different wallet is linked now, so nothing was "
        "cancelled or closed. Check the orders and position of {wallet} on Nado",
        wallet=_short_wallet(state.get("wallet_address")),
    )


def _copy_still_closing(telegram_id: int, mirror: dict) -> bool:
    """Whether a stopped copy mirror still has a position it can close with the key
    that is linked now. Not when that key was disabled on Nado, or the position was
    closed by hand: its retries can then never succeed. Unreadable counts as yes."""
    from src.nadobro.trading import copy_service

    if not mirror.get("open_positions"):
        return False
    try:
        client = get_user_readonly_client(telegram_id, network=str(mirror.get("network") or "mainnet"))
        key = client.verify_linked_signer(get_user(telegram_id).linked_signer_address, use_cache=False)
        if not key.get("error") and not key.get("verified"):
            return False
        held = {int(p.get("product_id") or 0) for p in client.get_all_positions() or []}
        return any(int(cp["product_id"]) in held for cp in copy_service.get_open_copy_positions(mirror["mirror_id"]))
    except Exception:  # noqa: BLE001 - could not tell, so not provably finished
        logger.warning("copy mirror close state unreadable user=%s", telegram_id, exc_info=True)
        return True


def _end_stopped_copies(telegram_id: int) -> list[str]:
    """The key is going away, so end the mirrors that were stopped but not closed.
    Left active they would go on closing, on whatever wallet is linked next. Returns
    the names of those with a position on record."""
    from src.nadobro.trading import copy_service

    return _end_copies([m for m in copy_service.get_user_copies(telegram_id) or [] if m.get("stop_requested")])


def _end_copies(mirrors: list[dict]) -> list[str]:
    from src.nadobro.trading import copy_service

    names: list[str] = []
    for mirror in mirrors:
        if not mirror.get("mirror_id"):
            continue
        # A mirror with an open row is re-armed and closed when its trader is removed.
        for row in copy_service.get_open_copy_positions(mirror["mirror_id"]):
            copy_service.close_copy_position(row["id"], pnl=0.0, reason="wallet_removed")
        copy_service.stop_copy_mirror(mirror["mirror_id"])
        copy_service._clear_mirror_runtime_state(mirror["mirror_id"])
        copy_service._finalize_mirror_session(mirror, "wallet_removed")
        if mirror.get("open_positions"):
            names.append(f"{mirror.get('trader_label')} ({mirror.get('network')})")
    return names


def end_automation_of_dead_key(telegram_id: int, networks) -> bool:
    """End every copy mirror and Desk plan on ``networks`` without a venue call: Nado
    rejects whatever this account's key signs there now. Returns whether there was
    any. RAISES when one cannot be ended: it would act on the next wallet. The
    strategy itself is stopped by the caller. Blocking (DB)."""
    from src.nadobro.trading import copy_service, desk_store

    ended = False
    for network in networks:
        mirrors = copy_service.get_user_copies(telegram_id, network=network) or []
        _end_copies(mirrors)
        plans = desk_store.list_active_plans(telegram_id, network) or []
        for plan in plans:
            desk_store.finish_plan(plan["plan_id"], network, "cancelled", error="the wallet's trading key was replaced")
        ended = ended or bool(mirrors or plans)
    return ended


def wallet_change_refusal(telegram_id: int, new_address: str | None = None) -> str | None:
    """Why the linked wallet cannot be removed (or replaced by ``new_address``) right
    now, or None. Same principle as the network switch: stop, then change. Linking
    the wallet a run already belongs to is always fine. An unconfirmed cleanup does
    NOT refuse - it stays recorded for its own wallet - or a signer the user already
    disabled on Nado could never be removed. Blocking (DB)."""
    from src.nadobro.trading import copy_service, desk_store

    new = str(new_address or "").lower()
    if new and new == _linked_wallet(telegram_id):
        return None
    running: list[str] = []
    try:
        if telegram_id in _starts_in_progress:
            running.append(_user_text("a strategy that is starting"))
        for network in ("mainnet", "testnet"):
            state = _load_state(telegram_id, network)
            if state.get("running"):
                if not new or str(state.get("wallet_address") or "").lower() != new:
                    running.append(
                        f"{_strategy_display_name(str(state.get('strategy') or ''))} "
                        f"{str(state.get('product') or '').upper()} ({network})"
                    )
            elif is_stop_in_progress(telegram_id, network):
                running.append(_user_text("a strategy that is still being stopped ({network})", network=network))
            plans = desk_store.list_active_plans(telegram_id, network) or []
            if plans:
                running.append(_user_text("{n} desk plan(s) ({network})", n=len(plans), network=network))
        copies = copy_service.get_user_copies(telegram_id) or []
        copying = [m for m in copies if not m.get("stop_requested")]
        if copying:
            running.append(_user_text("{n} copied trader(s)", n=len(copying)))
        # Replacing the wallet outright ends no mirror (removing it does), so there
        # every position on record counts.
        closing = [
            m for m in copies if m.get("stop_requested") and _linked_wallet(telegram_id)
            and (m.get("open_positions") if new else _copy_still_closing(telegram_id, m))
        ]
        if closing:
            running.append(_user_text(
                "{n} stopped copy trade(s) whose positions are still being closed (wait, or close them on Nado)",
                n=len(closing)))
    except Exception:  # noqa: BLE001 - "could not read" is never "nothing running"
        logger.warning("wallet change check failed user=%s", telegram_id, exc_info=True)
        return _user_text("Could not check what is running on this wallet. Try again in a moment.")
    if not running:
        return None
    return _user_text(
        "This wallet is still in use by {items}. Stop it first (Stop, /stop_all or /desk), "
        "then change the wallet.",
        items=", ".join(running),
    )


def prepare_wallet_removal(telegram_id: int) -> str:
    """Last chance to clean up while the key still works: retry the unconfirmed
    stops (cancel-only) and end the copy mirrors that cannot finish closing. Returns a
    warning naming what may still be live, or ''. RAISES when a mirror cannot be ended:
    it would act on the next wallet."""
    from src.nadobro.trading import stop_loss_service

    labels: list[str] = []
    unprotected: list[str] = []
    for network in ("mainnet", "testnet"):
        try:
            unprotected.extend(
                f"{str(rule.get('product') or '').upper().removesuffix('-PERP')} ({network})"
                for rule in stop_loss_service.list_active_stop_loss_rules(telegram_id, network) or []
            )
        except Exception:  # policy: degrade-ok(a warning only; the user is still allowed to drop the key)
            logger.warning("wallet removal: stop-loss rules unreadable user=%s", telegram_id, exc_info=True)
        try:
            results = retry_pending_cleanups(telegram_id, network)
        except Exception:  # policy: degrade-ok(the records stay; the user is still allowed to drop the key)
            logger.warning("wallet removal: cleanup retry failed user=%s", telegram_id, exc_info=True)
            continue
        labels.extend(
            f"{_strategy_display_name(r['strategy'])} {r['product']} ({network})"
            for r in results if not r["ok"] or r["flatten_unconfirmed"]
        )
    labels.extend(_end_stopped_copies(telegram_id))
    notes: list[str] = []
    wallet = _short_wallet(_linked_wallet(telegram_id))
    if labels:
        notes.append(_user_text(
            "Orders or a position of {runs} may still be live on wallet {wallet}. Check it on Nado.",
            runs=", ".join(dict.fromkeys(labels)), wallet=wallet,
        ))
    if unprotected:
        # These rules close through the bot, which needs the key that is being removed.
        notes.append(_user_text(
            "Your stop-loss on {markets} no longer protects wallet {wallet}. Close the position or set "
            "a stop on Nado.",
            markets=", ".join(dict.fromkeys(unprotected)), wallet=wallet,
        ))
    return " ".join(notes)


class _RunNoLongerLive(Exception):
    """The run was stopped (and maybe replaced) while its cycle was working."""


# ``bot_state`` is an uncached KV table: every _load_state/_save_state is a live
# psycopg2 round-trip to Supabase. A single strategy cycle does 4-8 of them, and
# calling the sync versions from a coroutine put all of that on the event loop —
# multiplied by every running strategy, that is a steady stream of stalls that
# shows up as skipped APScheduler ticks and laggy taps. Coroutines must use these
# awaitable variants instead.
async def _load_state_async(telegram_id: int, network: str) -> dict:
    return await run_blocking_db(_load_state, telegram_id, network)


async def _save_state_async(telegram_id: int, network: str, state: dict) -> None:
    await run_blocking_db(_save_state, telegram_id, network, state)


async def _save_cycle_state(telegram_id: int, network: str, state: dict) -> None:
    """Save from inside a cycle; raises when the run is no longer this cycle's."""
    if not await run_blocking_db(_save_state_if_live, telegram_id, network, state):
        raise _RunNoLongerLive()


async def _claim_run_stop(telegram_id: int, network: str, state: dict) -> bool:
    """Persist ``running=False`` for this run. False when someone else already
    stopped or replaced it. A database error does not hold back a stop-loss."""
    state["running"] = False
    try:
        return await run_blocking_db(_save_state_if_live, telegram_id, network, state)
    except Exception:  # noqa: BLE001 - closing the position matters more than the flag
        logger.warning(
            "could not persist the stop of user=%s network=%s - closing anyway",
            telegram_id, network, exc_info=True,
        )
        return True


# --- stops in progress ----------------------------------------------------------
# An automatic stop (SL/TP, duration cap, ...) runs as its own task: the cycle
# that decided it can time out, and a shutdown cancels the worker that ran the
# cycle, but the position still has to be closed and the user told
# (lifecycle-cycle-timeout-aborts-stoploss, bootshutdownwindow-01).
_SESSION_ENGINE_STOP_SECONDS = 60.0
_SESSION_CLOSE_SECONDS = 120.0
_SETTLE_WAIT_SECONDS = 60.0
# A stop that has been "in progress" this long is hung; it no longer blocks Start.
_STOP_MARKER_MAX_SECONDS = 600.0
_stop_tasks: set[asyncio.Task] = set()
_active_stops: dict[str, list[float]] = {}
_active_stops_guard = threading.Lock()


@contextlib.contextmanager
def _stop_in_progress(telegram_id: int, network: str):
    key, since = _task_key(telegram_id, network), time.monotonic()
    with _active_stops_guard:
        _active_stops.setdefault(key, []).append(since)
    try:
        yield
    finally:
        with _active_stops_guard:
            held = _active_stops.get(key) or []
            if since in held:
                held.remove(since)
            if not held:
                _active_stops.pop(key, None)


def _stops_running(telegram_id: int, network: str) -> int:
    cutoff = time.monotonic() - _STOP_MARKER_MAX_SECONDS
    with _active_stops_guard:
        return sum(1 for t in _active_stops.get(_task_key(telegram_id, network), ()) if t > cutoff)


def is_stop_in_progress(telegram_id: int, network: str) -> bool:
    """A stop of this user's run is still cancelling or closing on ``network``."""
    return _stops_running(telegram_id, network) > 0


def _spawn_stop_task(telegram_id: int, network: str, awaitable) -> asyncio.Task:
    async def _go():
        with _stop_in_progress(telegram_id, network):
            return await awaitable

    def _done(task: asyncio.Task) -> None:
        _stop_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("session stop task failed user=%s", telegram_id, exc_info=task.exception())

    task = asyncio.create_task(_go())
    _stop_tasks.add(task)            # the loop itself only keeps a weak reference
    task.add_done_callback(_done)
    return task


async def _stop_step(telegram_id: int, network: str, awaitable, seconds: float):
    """Await one step of a stop for at most ``seconds``. A step that overruns
    raises TimeoutError here but is NOT cancelled: half a cancel sweep is worse
    than a late one."""
    task = _spawn_stop_task(telegram_id, network, awaitable)
    done, _pending = await asyncio.wait({task}, timeout=seconds)
    if not done:
        raise TimeoutError(f"did not finish within {seconds:.0f}s")
    return task.result()


async def drain_session_stops(timeout: float = 40.0) -> bool:
    """Shutdown: let stops that already started finish closing (bounded, inside
    the platform's kill timeout). Whatever is left stays recorded and is reported
    to its owner on the next boot."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while _stop_tasks or _active_stops:
        left = deadline - time.monotonic()
        if left <= 0:
            logger.error(
                "shutdown: %d session stop(s) did not finish in %.0fs - reported on the next boot",
                max(len(_stop_tasks), len(_active_stops)), timeout,
            )
            return False
        if _stop_tasks:
            await asyncio.wait(set(_stop_tasks), timeout=min(left, 1.0))
        else:
            await asyncio.sleep(min(left, 0.2))
    return True


def _engine_stop_timeout_seconds() -> float:
    raw = (os.environ.get("NADO_ENGINE_STOP_TIMEOUT_SECONDS") or "30").strip()
    try:
        return max(1.0, float(raw))
    except (TypeError, ValueError):
        return 30.0


# The wait for the first engine cycle ran out while that cycle was still running.
_ENGINE_START_PENDING = "engine_start_still_running"


def _error_text(exc: BaseException) -> str:
    """str(TimeoutError()) is empty, which left users with "failed: "."""
    return str(exc) or ("timed out waiting for the venue" if isinstance(exc, TimeoutError) else type(exc).__name__)


def _run_engine_stop_sync(coro_factory, *, user_id: int, network: str, strategy: str) -> tuple[bool, str | None]:
    """Run engine teardown from sync stop paths without losing the async stop."""
    timeout_s = _engine_stop_timeout_seconds()
    future = None
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    target_loop = _runtime_loop if _runtime_loop and _runtime_loop.is_running() else None

    try:
        if target_loop is not None and target_loop is not current_loop:
            future = asyncio.run_coroutine_threadsafe(coro_factory(), target_loop)
            future.result(timeout=timeout_s)
        elif current_loop is not None and current_loop.is_running():
            # This fallback is only for unexpected direct calls from async code.
            # Known handlers dispatch stop operations through run_blocking so we
            # can wait for venue/order teardown to finish.
            current_loop.create_task(coro_factory())
            logger.warning(
                "engine stop scheduled asynchronously from running loop user=%s network=%s strategy=%s",
                user_id,
                network,
                strategy,
            )
        else:
            asyncio.run(coro_factory())
        return True, None
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "engine runtime stop failed user=%s network=%s strategy=%s: %s",
            user_id,
            network,
            strategy,
            exc,
            exc_info=True,
        )
        if future is not None and not future.done():
            return False, f"timed out after {timeout_s:.0f}s and is still finishing in the background"
        return False, _error_text(exc)


def _run_engine_start_sync(
    coro_factory, *, user_id: int, network: str, strategy: str
) -> tuple[bool, dict | None, str | None]:
    """NO_ORDERS_AUDIT-FIX-R3: same shape as ``_run_engine_stop_sync`` but
    returns the coroutine's result dict so the caller can decide whether to
    surface a failure to the user. Eager engine starts from the sync
    ``start_user_bot`` path go through here.

    A wait that runs out is NOT a failed start: the coroutine keeps running and
    will place its orders. It is reported as ``_ENGINE_START_PENDING`` and never
    cancelled - an order already sent to the venue cannot be taken back.
    """
    timeout_s = _engine_stop_timeout_seconds()  # reuse the same env knob
    future = None
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    target_loop = _runtime_loop if _runtime_loop and _runtime_loop.is_running() else None
    try:
        if target_loop is not None and target_loop is not current_loop:
            future = asyncio.run_coroutine_threadsafe(coro_factory(), target_loop)
            result = future.result(timeout=timeout_s)
        elif current_loop is not None and current_loop.is_running():
            # We're already on the loop — schedule and don't wait. The
            # scheduler tick will pick it up on the next pass.
            current_loop.create_task(coro_factory())
            logger.info(
                "engine start scheduled asynchronously from running loop user=%s strategy=%s",
                user_id, strategy,
            )
            return True, {"success": True, "action": "engine_scheduled"}, None
        else:
            result = asyncio.run(coro_factory())
        if isinstance(result, dict):
            return bool(result.get("success", False)), result, result.get("error")
        return True, {"success": True}, None
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, TimeoutError) and future is not None and not future.done():
            logger.warning(
                "eager engine start still running after %.0fs user=%s network=%s strategy=%s",
                timeout_s, user_id, network, strategy,
            )
            return False, None, _ENGINE_START_PENDING
        logger.error(
            "eager engine start failed user=%s network=%s strategy=%s: %s",
            user_id, network, strategy, exc, exc_info=True,
        )
        return False, None, _error_text(exc)


def _stop_engine_runtime_for_state(telegram_id: int, network: str, state: dict) -> tuple[bool, str | None]:
    strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
    if not strategy:
        return True, None
    try:
        from src.nadobro.strategy import engine_runtime
    except Exception as exc:  # noqa: BLE001
        logger.warning("engine runtime import failed during stop user=%s: %s", telegram_id, exc, exc_info=True)
        return False, str(exc)
    if strategy not in engine_runtime.ENGINE_MAPPED_STRATEGIES:
        return True, None

    return _run_engine_stop_sync(
        lambda: engine_runtime.RUNTIME.stop(telegram_id, network, strategy),
        user_id=telegram_id,
        network=network,
        strategy=strategy,
    )


def dgrid_flip_reason(event: dict) -> str:
    """Human reason for a Dynamic Grid phase flip.

    Must describe the DECISION, not the raw sign of drift. ``direction`` is only
    ``sign(drift)``: a -0.001% wobble reads "down" even when the classifier ruled
    the market RANGING and correctly returned to the neutral long grid. Reading it
    as a verdict is what produced the reported contradiction —

        "switched RGRID → GRID — downtrend detected (variance ratio 0.83) …
         now quoting the LONG ladder"

    — a wrong message about a right decision. Only call it a trend when the
    classifier actually declared one (``trending``).
    """
    if str(event.get("reason") or "") == "reversal":
        return "reversal — locked profit, flipping"
    direction = str(event.get("direction") or "")
    if event.get("trending"):
        if direction == "down":
            return "downtrend detected"
        if direction == "up":
            return "uptrend detected"
    if str(event.get("to") or "").lower() == "grid":
        return "trend stalled — back to range mode"
    return "regime change"


async def _notify(telegram_id: int, text: str, **fmt_kwargs):
    if not _bot_app:
        return
    try:
        from src.nadobro.i18n import language_context, get_user_language, localize_text, get_active_language
        with language_context(get_user_language(telegram_id)):
            lang = get_active_language()
            translated = localize_text(text, lang)
            if fmt_kwargs:
                translated = translated.format(**fmt_kwargs)
            await _bot_app.bot.send_message(chat_id=telegram_id, text=translated)
    except Exception as e:
        logger.warning("Notify failed for %s: %s", telegram_id, e)


def _strategy_defaults(strategy: str) -> dict:
    default_bro_products = get_perp_products()[:6] or ["BTC", "ETH", "SOL"]
    return runtime_strategy_default(strategy, default_bro_products)


def _mark_previous_sessions_superseded(telegram_id: int, network: str) -> None:
    """Stop duplicate 'running' DB rows when user starts a new strategy on the same network."""
    try:
        rows = get_running_strategy_sessions(telegram_id, network)
        for row in rows:
            sid = row.get("id")
            # Copy mirrors share this table (strategy='copy') and run alongside a
            # strategy: starting one never supersedes the other.
            if not sid or str(row.get("strategy") or "").lower() == "copy":
                continue
            update_strategy_session(int(sid), {
                "status": "stopped",
                "stopped_at": datetime.now(timezone.utc).isoformat(),
                "stop_reason": "superseded_by_new_strategy",
            })
    except Exception as e:
        logger.warning("Could not supersede old sessions for user %s: %s", telegram_id, e)


def _schedule_bro_migration_notice(telegram_id: int) -> None:
    if not _bot_app:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = _runtime_loop
    if loop and loop.is_running():
        loop.create_task(_notify(telegram_id, BRO_MIGRATION_NOTICE))


def _migrate_legacy_bro_state(telegram_id: int, network: str, state: dict) -> dict:
    """Disable the retired Bro autoloop and request the same cleanup as Stop."""
    now = datetime.now(timezone.utc).isoformat()
    session_id = state.get("strategy_session_id")
    state["running"] = False
    state["last_action"] = "migrated_off_bro"
    state["last_action_detail"] = "Legacy Alpha Agent autoloop retired; cleanup requested."
    state["bro_migrated_at"] = state.get("bro_migrated_at") or now
    should_notify = not bool(state.get("bro_migration_notice_sent"))
    state["bro_migration_notice_sent"] = True
    _save_state(telegram_id, network, state)
    try:
        if session_id:
            update_strategy_session(
                int(session_id),
                {
                    "status": "migrated",
                    "stopped_at": now,
                    "stop_reason": "bro_autoloop_retired",
                },
            )
        else:
            rows = get_running_strategy_sessions(telegram_id, network)
            for row in rows:
                if str(row.get("strategy") or "").lower() != "bro":
                    continue
                update_strategy_session(
                    int(row["id"]),
                    {
                        "status": "migrated",
                        "stopped_at": now,
                        "stop_reason": "bro_autoloop_retired",
                    },
                )
    except Exception as e:
        logger.warning("Could not mark Bro session migrated user=%s network=%s: %s", telegram_id, network, e)
    try:
        cleanup_res = cleanup_strategy_positions(telegram_id, network, state)
    except Exception as e:
        cleanup_res = {"success": False, "error": str(e)}
    if not cleanup_res.get("success"):
        state["last_error"] = f"Legacy Alpha Agent cleanup failed: {str(cleanup_res.get('error') or 'unknown')[:220]}"
        _save_state(telegram_id, network, state)
    if should_notify:
        _schedule_bro_migration_notice(telegram_id)
    return cleanup_res


async def _close_session_product(telegram_id: int, network: str, state: dict) -> dict:
    """Cancel + flatten the run's OWN product for a session rail (lifecycle-rail-
    flattens-whole-account). The rails used to call ``close_all_positions``
    unscoped, which market-closed every other position on the account too. A
    position somebody else opened on the SAME product is left open as well."""
    unresolved = unresolved_close_product(network, state)
    if unresolved is not None:
        return unresolved
    own_only = await run_blocking(close_own_part_only, telegram_id, network, state)
    if own_only is not None:
        return own_only
    return await run_blocking(
        close_all_positions, telegram_id, network,
        only_product=str(state.get("product") or "").strip(),
        strategy_session_id=int(state.get("strategy_session_id") or 0) or None,
    )


def _is_legacy_vol_perp_state(state: dict) -> bool:
    """Return True for persisted Volume sessions from before the spot-only cutover."""
    strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
    if strategy != "vol":
        return False
    return str(state.get("vol_market") or "perp").strip().lower() != "spot"


async def _retire_legacy_vol_perp_state(telegram_id: int, network: str, state: dict) -> tuple[bool, str | None]:
    """Stop legacy VOL perp state before it can be interpreted as a spot cycle."""
    product = str(state.get("product") or "?").upper()
    _finalize_session(state, stop_reason="vol_perp_retired")
    state["running"] = False
    state["last_action"] = "vol_perp_retired"
    state["last_action_detail"] = "Volume Perp was retired; legacy session stopped before spot migration."
    state["last_error"] = "Volume Perp was retired; legacy session stopped and perp cleanup requested."
    await _save_state_async(telegram_id, network, state)

    close_res = await _close_session_product(telegram_id, network, state)
    if close_res.get("success"):
        await _notify(
            telegram_id,
            "Volume Perp on {product}-PERP ({network}) was retired and has been stopped. "
            "Perp cleanup was requested; start Volume again to use the spot loop.",
            product=product,
            network=network,
        )
        return True, None

    error = str(close_res.get("error") or "close_all_positions failed")
    latest = await _load_state_async(telegram_id, network)
    latest["running"] = False
    latest["last_error"] = f"Legacy Volume Perp cleanup failed: {error[:220]}"
    await _save_state_async(telegram_id, network, latest)
    await _notify(
        telegram_id,
        "Volume Perp on {product}-PERP ({network}) was retired and stopped, but cleanup failed. "
        "Please check Nado for any remaining perp orders or positions. Error: {error}",
        product=product,
        network=network,
        error=error[:180],
    )
    return False, latest["last_error"]


def _capture_position_baseline(telegram_id: int, network: str, product_id) -> dict:
    """Signed size + avg entry of any position that ALREADY exists on the product
    when a run starts, so the run's PnL/SL excludes it (baseline-adjusted). The
    common case is flat -> (0, 0). Best-effort; never blocks session creation."""
    if product_id is None:
        return {}
    try:
        from src.nadobro.models.database import get_open_position_rows_for_product
        rows = get_open_position_rows_for_product(int(telegram_id), network, int(product_id)) or []
    except Exception:  # noqa: BLE001
        return {}
    net_signed = 0.0
    entry = 0.0
    dom_abs = -1.0
    for r in rows:
        try:
            size = abs(float(r.get("size") or 0))
            signed = size if str(r.get("side") or "").lower() == "long" else -size
            net_signed += signed
            if size > dom_abs:
                dom_abs = size
                entry = float(r.get("avg_entry_price") or 0)
        except (TypeError, ValueError):
            continue
    if abs(net_signed) <= 1e-12:
        return {}
    return {"baseline_size": net_signed, "baseline_entry": entry}


def _create_session(telegram_id: int, strategy: str, product: str, network: str, state: dict) -> int | None:
    """Create a strategy_sessions row and return the session_id."""
    try:
        # A Volume run trades coins: a perp of the same name is the user's, not the run's.
        product_id = get_product_id(product, network=network) if product != "MULTI" and strategy != "vol" else None
        # The maker strategies start only when the start guard has just read the
        # VENUE flat, so they have no baseline. The synced positions table can
        # still show the position the user closed a moment ago; frozen in as a
        # baseline it is a phantom loss or gain on the SL/TP rail for the whole
        # run (accounting-stale-baseline-phantom-pnl).
        baseline = (
            {} if strategy in ("grid", "rgrid", "dgrid", "mid")
            else _capture_position_baseline(telegram_id, network, product_id)
        )
        snapshot = {
            k: v for k, v in state.items()
            if k in (
                    RUN_MARGIN_KEY, "notional_usd", "cycle_notional_usd", "spread_bp", "leverage",
                    "slippage_pct", "interval_seconds", "tp_pct", "sl_pct", "levels",
                    "budget_usd", "risk_level", "max_positions", "products",
                    # Grid / MM EXECUTION MODE + live knobs, so each session
                    # records the mode (anchored grid vs classic ladder) and the
                    # spread/leverage/reset it actually ran with — not just the
                    # current per-user settings (which can change between runs).
                    "fill_anchored", "mm_leverage_override",
                    "min_spread_bp", "max_spread_bp", "grid_reset_threshold_pct",
                    # Mid Mode directional bias (its key per-session knob).
                    "directional_bias",
                    "rgrid_spread_bp", "rgrid_stop_loss_pct", "rgrid_take_profit_pct",
                    "rgrid_discretion", "rgrid_reset_threshold_pct",
                    "dgrid_trend_on_variance_ratio", "dgrid_range_on_variance_ratio",
                    "dgrid_spread_bp", "dgrid_min_spread_bp", "dgrid_max_spread_bp",
                    "dgrid_short_window_points", "dgrid_long_window_points",
                    "target_volume_usd", "funding_entry_mode", "fixed_margin_usd", "vol_direction",
                    # Delta Neutral (engine v2) settings.
                    "dn_hold_seconds", "dn_cycles", "dn_cycle_gap_seconds",
                    "dn_max_drift_pct", "dn_hedge_ratio",
                )
        }
        # Baseline-adjust the run's PnL: record any pre-existing position so the
        # session SL/PnL counts only what THIS run does (see live_session).
        snapshot.update(baseline)
        session_id = insert_strategy_session({
            "user_id": telegram_id,
            "strategy": strategy,
            "product_name": product,
            "product_id": product_id,
            "network": network,
            "config_snapshot": json.dumps(snapshot),
        })
        if session_id:
            logger.info("Created strategy session #%s for user %s (%s/%s)", session_id, telegram_id, strategy, network)
        return session_id
    except Exception as e:
        logger.warning("Failed to create strategy session for user %s: %s", telegram_id, e)
        return None


def _resolve_session_network(state: dict) -> str:
    """Resolve the network for ``state`` for session rollup.

    ``state`` is keyed externally by ``(telegram_id, network)`` and does not
    currently carry the network inline. We probe a few common fields and
    fall back to ``mainnet`` so the rollup never crashes the stop path.
    """
    for key in ("network", "network_mode", "selected_network", "active_network"):
        val = state.get(key) if isinstance(state, dict) else None
        if val:
            text = str(val).lower()
            return "testnet" if text == "testnet" else "mainnet"
    return "mainnet"


def _finalize_session(state: dict, stop_reason: str = "stopped"):
    """Mark the strategy session as completed/stopped.

    Belt + suspenders: in addition to writing the status/stop_reason, re-run
    a rollup from ``trades_<network>`` so the persisted card numbers reflect
    every tagged fill — even late-arriving venue-sync rows. The status write
    happens AFTER the rollup so a rollup error doesn't leave the row open.
    """
    session_id = state.get("strategy_session_id")
    if not session_id:
        return
    network = _resolve_session_network(state)
    try:
        rollup_session_from_trades(int(session_id), network)
    except Exception as exc:
        logger.warning("Session rollup failed #%s: %s", session_id, exc)
    # Engine strategies (grid/dgrid/dn/...) record fills via DbTradeRecorder
    # with realized_pnl left NULL (grid PnL is portfolio-level) and funding in
    # the separate venue feed. Source the venue-authoritative realized PnL +
    # funding AFTER the human-column rollup so the session card matches reality.
    # Gated to engine strategies so legacy sessions keep their rollup PnL.
    try:
        from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

        strat = _normalize_strategy_id(str(state.get("strategy") or ""))
        if strat in ENGINE_MAPPED_STRATEGIES:
            from src.nadobro.models.database import rollup_engine_session_pnl_funding

            rollup_engine_session_pnl_funding(int(session_id), network)
    except Exception as exc:
        logger.warning("Engine session PnL/funding rollup failed #%s: %s", session_id, exc)
    try:
        update_strategy_session(int(session_id), {
            "status": "completed" if stop_reason in ("tp_hit", "target_reached", "target_volume_hit") else "stopped",
            "stopped_at": datetime.now(timezone.utc).isoformat(),
            "stop_reason": str(stop_reason)[:200],
        })
    except Exception as e:
        logger.warning("Failed to finalize session #%s: %s", session_id, e)


# A write during boot fails when the database route flaps; the statements are
# idempotent, so try again before giving up on the row.
_BOOT_RETRY_DELAYS = (0.5, 1.0, 2.0)
_BOOT_RETRY_SECONDS = 30.0      # the background pass over whatever is still left
_boot_retry_tasks: set[asyncio.Task] = set()


async def _boot_db(func, *args):
    for delay in _BOOT_RETRY_DELAYS:
        try:
            return await run_blocking_db(func, *args)
        except Exception:  # noqa: BLE001 - retried; the last attempt below raises
            logger.warning("boot stand-down: %s failed, retrying", getattr(func, "__name__", func), exc_info=True)
            await asyncio.sleep(delay)
    return await run_blocking_db(func, *args)


def _is_from_older_process(state: dict, strategy: str) -> bool:
    """A run this process did not start. Always False with the boot stand-down
    switched off: the operator then wants runs to survive a restart."""
    from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

    return (
        strategy in ENGINE_MAPPED_STRATEGIES
        and state.get("boot_id") != BOOT_ID
        and env_bool("NADO_BOOT_STAND_DOWN_STRATEGIES", True)
    )


async def boot_stand_down_strategies() -> int:
    """Redeploy rule (prod 2026-09-03, session 312): boot NEVER auto-resumes a
    strategy. The engine controller already stands down (it is not rebuilt on
    boot), but the DB session stayed 'running', bot_state.running stayed True, and
    the resting orders stayed LIVE on the venue — so a stood-down grid kept
    filling unmanaged for hours after the restart and the safety rail fired a
    phantom TP on that orphaned position. Stand every running engine strategy
    FULLY down: cancel its resting venue orders (leaving the open position for the
    user to manage), terminate its executor rows, finalize the session, clear the
    running flag, and notify the owner that resuming is user-initiated. Returns
    the number of sessions stood down.

    A stop the old process never finished is reported to its owner. Rows a
    database error kept from being handled are retried in the background; until
    then ``handle_strategy_job`` refuses to run them (``BOOT_ID``).
    """
    stood, complete = await _boot_pass()
    if not complete:
        logger.error("boot strategy stand-down incomplete - retrying every %.0fs", _BOOT_RETRY_SECONDS)
        task = asyncio.create_task(_finish_boot_stand_down())
        _boot_retry_tasks.add(task)
        task.add_done_callback(_boot_retry_tasks.discard)
    return stood


async def _finish_boot_stand_down() -> None:
    complete = False
    while not complete:
        await asyncio.sleep(_BOOT_RETRY_SECONDS)
        _stood, complete = await _boot_pass()
    logger.info("boot strategy stand-down completed in the background")


async def _boot_pass() -> tuple[int, bool]:
    """One pass over the previous process's rows: ``(stood down, complete)``."""
    complete = await _report_interrupted_stops()
    if not env_bool("NADO_BOOT_STAND_DOWN_STRATEGIES", True):
        return 0, complete
    try:
        rows = await _boot_db(
            query_all, "SELECT key, value FROM bot_state WHERE key LIKE %s", (f"{STATE_PREFIX}%",)
        )
    except Exception:  # noqa: BLE001 - boot must proceed; the background pass retries
        logger.warning("boot strategy stand-down: could not enumerate running sessions", exc_info=True)
        return 0, False
    stood = 0
    for row in rows or []:
        try:
            key = str(row.get("key") or "")
            state = json.loads(row.get("value") or "{}")
            if not isinstance(state, dict) or not state.get("running"):
                continue
            strategy = str(state.get("strategy") or "").lower().strip()
            if not _is_from_older_process(state, strategy):
                continue
            user_network = key.replace(STATE_PREFIX, "")
            telegram_id_str, network = user_network.split(":", 1)
            telegram_id = int(telegram_id_str)
        except Exception:  # policy: degrade-ok(a malformed bot_state row is skipped so the boot sweep stands down every other user)
            continue
        try:
            if await _boot_stand_down_one(telegram_id, network, state, strategy):
                stood += 1
        except Exception:  # noqa: BLE001 - one user's failure must not block the rest
            complete = False
            logger.warning("boot strategy stand-down failed for %s", key, exc_info=True)
    return stood, complete


async def _report_interrupted_stops() -> bool:
    """A stop the previous process recorded but never finished (it was closing when
    the process ended). Tell the owner their position may still be open and cancel
    what the run left resting; NEVER close or resume anything here. Returns
    whether every record was handled."""
    try:
        interrupted = await _boot_db(pending_cleanup.list_interrupted)
    except Exception:  # noqa: BLE001 - boot must proceed; the background pass retries
        logger.warning("boot: could not list interrupted stops", exc_info=True)
        return False
    complete = True
    for telegram_id, network, key, entry in interrupted:
        try:
            # Told once: from here on it is an ordinary unconfirmed stop.
            await _boot_db(pending_cleanup.mark_interrupted, key, entry)
            run = str(entry.get("run_id") or "")
            await run_endings.tell(
                run_endings.RunEnding(telegram_id, network, int(run) if run.isdigit() else 0,
                                      run_endings.RESTARTED, closed=False),
                functools.partial(
                    _notify, telegram_id,
                    "⚠️ A restart interrupted the stop of {strategy} on {product} ({network}). "
                    "Its position may still be open — please check Nado and close it if needed. "
                    "Nothing is closed or restarted automatically.",
                    strategy=_strategy_display_name(str(entry.get("strategy") or "")),
                    product=str(entry.get("product") or "your market"), network=network,
                ))
            await run_blocking(retry_pending_cleanups, telegram_id, network, key)
        except Exception:  # noqa: BLE001 - one user's failure must not block the rest
            complete = False
            logger.warning("boot: interrupted stop %s not handled", key, exc_info=True)
    return complete


async def _boot_stand_down_one(telegram_id: int, network: str, state: dict, strategy: str) -> bool:
    """Stand one run of the previous process down. The record and the cleared
    flag are persisted BEFORE anything slow or fallible, so no later failure can
    leave the row live. False when it was already stopped or replaced."""
    with _stop_in_progress(telegram_id, network):
        pending = await run_blocking_db(
            pending_cleanup.begin, telegram_id, network, state, "redeploy_stand_down",
        )
        state["running"] = False
        if not await _boot_db(_save_state_if_live, telegram_id, network, state):
            if _stops_running(telegram_id, network) <= 1:      # not the record of a stop at work
                await run_blocking_db(functools.partial(pending_cleanup.end, pending, ok=True))
            return False
        await _boot_stand_down_steps(telegram_id, network, state, strategy, pending)
        return True


def _boot_cancel_product_ids(network: str, state: dict, strategy: str) -> list[int]:
    """The products a stood-down run can have resting orders on; [] when unknown."""
    product = str(state.get("product") or "")
    pids = list(pending_cleanup.product_ids_for(strategy, product, network) or [])
    if _is_legacy_vol_perp_state(state):
        # A Volume row from before the spot-only cutover rests on the perp book.
        perp = pending_cleanup.product_ids_for("grid", product, network)
        pids += [p for p in perp or [] if p not in pids]
    return pids


async def _boot_stand_down_steps(telegram_id: int, network: str, state: dict, strategy: str, pending) -> None:
    from src.nadobro.strategy.engine_runtime import deterministic_controller_id

    # 1) Cancel THIS strategy's resting venue orders (fail-loud). Leave the open
    #    position — the user decides its fate; a redeploy must never flatten it.
    #    Always scoped to the products the run traded: an account-wide cancel took
    #    the user's take-profits and limits on every other market with it on each
    #    redeploy (bootshutdownwindow-06). Products that cannot be resolved are
    #    reported as not cancelled, never widened to the whole account.
    pids = await run_blocking_sdk(_boot_cancel_product_ids, network, state, strategy)
    if pending is not None and pids:
        pending.entry["product_ids"] = pids      # what a retry has to sweep
    other_wallet = await _boot_db(_is_other_wallet, telegram_id, state.get("wallet_address"))
    try:
        cancel = {"success": False} if other_wallet else await run_blocking_sdk(
            cancel_orders_on_products, telegram_id, network, pids,
            session_id=None if _is_legacy_vol_perp_state(state)      # its old orders carry no tag
            else _own_orders_session(strategy, state.get("strategy_session_id")),
        )
        order_ok = bool(cancel.get("success"))
    except Exception:  # noqa: BLE001 - reported below as not confirmed, and kept for a retry
        logger.warning("boot stand-down: cancel failed user=%s", telegram_id, exc_info=True)
        order_ok = False
    # 1b) VENUE TRIGGERS (2026-09-16): a Reverse Grid (rgrid, or D-Grid's trend
    #     phase) arms its entry rungs and trailing stop as venue TRIGGER orders,
    #     which the resting-order cancel above never sees. An armed entry rung is
    #     NOT reduce-only — after a restart it would fire on a price cross and open
    #     an unmanaged position. Sweep the bot's own ENTRY triggers on the product
    #     (digests the intent registry or the run's persisted telemetry vouches
    #     for — a user's manual TP/SL triggers are untouched). The run's protective
    #     reduce-only stop and the rail's reduce-only stop are deliberately LEFT
    #     ARMED: the position is being left open for the user, and a reduce-only
    #     stop is the only protection it has once the session rail is off. (Stale
    #     ones are reconciled by the next run.) Best-effort; an unconfirmed sweep
    #     is reported like an unconfirmed cancel.
    kept_stop = False
    if strategy in ("grid", "rgrid", "dgrid", "mid") and pids and not other_wallet:
        try:
            from src.nadobro.strategy.venue_triggers import cancel_session_trigger_orders_for_state
            from src.nadobro.trading.trade_service import get_user_nado_client
            _client = await run_blocking_sdk(get_user_nado_client, telegram_id, network=network)
            if _client is not None:
                _sweep = await cancel_session_trigger_orders_for_state(
                    _client, network, state, keep_protective=True,
                )
                kept_stop = bool(_sweep.get("kept_protective"))
                if not _sweep.get("success"):
                    order_ok = False
                    logger.warning(
                        "boot stand-down: venue trigger sweep not confirmed user=%s pids=%s: %s",
                        telegram_id, pids, _sweep.get("error"),
                    )
        except Exception:  # noqa: BLE001 - never block the stand-down on the sweep
            logger.warning("boot stand-down: venue trigger sweep failed user=%s", telegram_id, exc_info=True)
    # 2) Terminate stale executor rows + clear engine progress so the next run
    #    builds cleanly (mirrors the cross-process stop path).
    try:
        from src.nadobro.trading.engine_persistence import (
            clear_controller_progress,
            terminate_engine_executors,
        )
        cid = deterministic_controller_id(strategy, telegram_id, network)
        await run_blocking_db(terminate_engine_executors, cid)
        await run_blocking_db(clear_controller_progress, cid)
    except Exception:  # noqa: BLE001 - best-effort DB cleanup
        logger.debug("boot stand-down executor cleanup failed user=%s", telegram_id, exc_info=True)
    # 3) Finalize the session (the running flag was cleared before the venue work).
    if not order_ok:
        state["last_error"] = (
            "Stopped by a restart. Some resting orders may remain on Nado — "
            "please check and cancel them. Tap Start to resume."
        )
        await _save_state_async(telegram_id, network, state)
    # Not confirmed: kept for Stop / /stop_all / the network switch (never re-arms).
    # A run that names no market at all could never be retried: the owner is told
    # below, but a record would only lock the network switch for good.
    retriable = str(state.get("product") or "").strip().upper() not in ("", "MULTI")
    await run_blocking_db(functools.partial(
        pending_cleanup.end, pending, ok=order_ok or not retriable, error="resting orders not confirmed cancelled",
    ))
    await run_blocking_db(_finalize_session, state, "redeploy_stand_down")
    # 4) Notify the owner. Resuming is strictly user-initiated.
    product = str(state.get("product") or "").upper()
    label = _strategy_display_name(strategy)
    if order_ok:
        notice = functools.partial(
            _notify, telegram_id,
            "🔄 {strategy} on {product} ({network}) was stopped by a restart — resting orders "
            "cancelled; any open position is untouched{stop_note}. Tap Start to resume.",
            strategy=label, product=product or "your market", network=network,
            stop_note=(" (its protective venue stop is left in place)" if kept_stop else ""),
        )
    else:
        notice = functools.partial(
            _notify, telegram_id,
            "⚠️ {strategy} on {product} ({network}) was stopped by a restart, but resting orders "
            "could not be confirmed cancelled — please check Nado. Tap Start to resume.",
            strategy=label, product=product or "your market", network=network,
        )
    await run_endings.tell(run_endings.RunEnding(
        telegram_id, network, int(state.get("strategy_session_id") or 0), run_endings.RESTARTED, closed=False,
        stop_kept=kept_stop or None), notice)
    logger.info(
        "boot stand-down: %s user=%s network=%s (orders_cancelled=%s)",
        strategy, telegram_id, network, order_ok,
    )


def _available_quote_balance_for_network(client) -> float | None:
    """Return the available quote balance for ``client``.

    BUG-CC-3 fix: distinguish "definitely zero" from "we couldn't read it".
    Returning 0.0 on any exception silently masks API failures and would
    trip start-guards (e.g. "insufficient margin -> deny start") that the
    operator can't easily diagnose. We now return ``None`` on read failure
    so callers can decide whether to fail loud or fall back.
    """
    try:
        bal = client.get_balance() or {}
        if not bal or bal.get("unavailable"):
            return None
        balances = bal.get("balances", {}) or {}
        return float(balances.get(0, balances.get("0", 0.0)) or 0.0)
    except Exception:  # noqa: BLE001 - intentional: surface read failures
        logger.warning("get_balance failed during start guard", exc_info=True)
        return None


def _active_position_size_for_product(client, product_id: int) -> float | None:
    """Return the position size for ``product_id`` or ``None`` on read
    failure (BUG-CC-3 fix). Returning 0.0 on exception lets a stale API
    error silently say "no position" and pass start-guards that should fail
    closed.
    """
    try:
        for pos in client.get_all_positions() or []:
            if int(pos.get("product_id", -1)) != int(product_id):
                continue
            signed_amount = float(pos.get("signed_amount", 0) or 0.0)
            amount = abs(float(pos.get("amount", 0) or 0.0))
            size = abs(signed_amount) if abs(signed_amount) > 0 else amount
            if size > 1e-9:
                return size
        return 0.0
    except Exception:  # noqa: BLE001 - surface read failures
        logger.warning(
            "get_all_positions failed during start guard for product %s",
            product_id, exc_info=True,
        )
        return None


def _open_orders_before_start(client, network: str, product_id: int) -> list:
    """Every order resting on the product. RAISES when a book could not be read: a
    denied read is not an empty book (sameproductcontention-9). Isolated-only
    markets rest their orders on child subaccounts, so those are read too."""
    from src.nadobro.trading.trade_service import _order_sender_params, is_product_id_isolated_only

    isolated = is_product_id_isolated_only(product_id, network=network, client=client)
    orders: list = []
    for sender in (_order_sender_params(client, network) if isolated else [None]):
        rows = client.get_open_orders(product_id, refresh=True, **({"sender": sender} if sender else {}))
        if rows is None:
            raise RuntimeError("open-orders read denied")
        orders.extend(rows)
    return orders


def _active_desk_plans_on(telegram_id: int, network: str, product: str) -> list:
    """The user's armed or running perp desk plans on ``product``. RAISES when unreadable."""
    from src.nadobro.trading import desk_store

    base = product.upper().removesuffix("-PERP")
    return [
        plan for plan in (r.get("plan") for r in desk_store.list_active_plans(telegram_id, network))
        if str(getattr(plan, "market", None) or "perp").lower() != "spot"
        and str(getattr(plan, "product", None) or "").upper().removesuffix("-PERP") == base
    ]


def _run_mm_start_guard(telegram_id: int, network: str, product: str, leverage: float, state: dict, strategy: str = "") -> tuple[bool, str]:
    client = get_user_readonly_client(telegram_id, network=network) or get_user_nado_client(telegram_id, network=network)
    if not client:
        return False, "Could not initialize market-maker account checks. Please retry."

    product_id = get_product_id(product, network=network, client=client)
    if product_id is None:
        return False, f"Unknown product '{product}'."

    existing_position = _active_position_size_for_product(client, product_id)
    if existing_position is None:
        # BUG-CC-3 fix: fail closed when the position read failed. Previously
        # the helper returned 0.0 on exception, which silently passed this
        # guard and let MM start on top of a possibly-open position.
        return (
            False,
            "Could not read existing positions from the venue (network/API error). "
            "Please retry in a moment.",
        )
    if existing_position > 0:
        return (
            False,
            f"Close your existing {product.upper()}-PERP position before starting the MM bot. "
            f"Detected open size {existing_position:.6f}."
        )

    try:
        open_orders = _open_orders_before_start(client, network, product_id)
        desk_plans = _active_desk_plans_on(telegram_id, network, product)
    except Exception:  # noqa: BLE001 - "could not read" is never "nothing there"
        logger.warning("start guard: orders on product %s unreadable", product_id, exc_info=True)
        return False, _user_text(
            "Could not read your open orders on {product}. Nothing was started - please retry in a moment.",
            product=f"{product.upper()}-PERP",
        )
    if desk_plans:
        return False, _user_text(
            "A desk plan is active on {product}. Cancel it in /desk first, or start the bot on another market: "
            "both would trade the same position.",
            product=f"{product.upper()}-PERP",
        )
    if open_orders:
        return (
            False,
            f"Cancel existing {product.upper()}-PERP open orders before starting the MM bot. "
            f"Detected {len(open_orders)} open order(s)."
        )

    margin_usd = float(state.get("notional_usd") or 0.0)
    cycle_notional_cfg = float(state.get("cycle_notional_usd") or margin_usd or 0.0)
    cycle_notional = max(cycle_notional_cfg, margin_usd)
    inventory_soft_limit = float(
        state.get("inventory_soft_limit_usd")
        or (margin_usd * 0.60)
    )
    lev = max(1.0, float(leverage or 1.0))
    required_margin = margin_usd if margin_usd > 0 else (cycle_notional / lev if cycle_notional > 0 else 0.0)
    rebalance_buffer = inventory_soft_limit / lev if inventory_soft_limit > 0 else 0.0
    safety_buffer = max(5.0, required_margin * 0.20)
    recommended_available = required_margin + rebalance_buffer + safety_buffer
    available_quote = _available_quote_balance_for_network(client)
    if available_quote is None:
        # BUG-CC-3 fix: fail closed if we couldn't read the wallet balance.
        return (
            False,
            "Could not read your USDC balance from the venue (network/API error). "
            "Please retry in a moment.",
        )
    if available_quote + 1e-9 < recommended_available:
        return (
            False,
            f"Insufficient margin buffer for MM on {product.upper()}-PERP. "
            f"Available ${available_quote:,.2f}, recommended about ${recommended_available:,.2f} "
            f"(trade margin ${required_margin:,.2f} + rebalance buffer ${rebalance_buffer:,.2f} + safety ${safety_buffer:,.2f}). "
            f"Reduce margin or deposit more funds."
        )

    # --- Liquidation-safety guard (leverage vs maintenance margin) ----------
    # Higher leverage deploys more notional against the same collateral, shrinking
    # the adverse move to venue liquidation. Block a (leverage, session-SL) combo
    # that would risk liquidation before the stop trips, and forbid a disarmed
    # stop at a leverage where liquidation is only a small move away. The live
    # proximity rail (_evaluate_session_pnl_rail) is the runtime backstop; this is
    # the pre-start gate. Skipped at 1x. Best-effort: a resolver hiccup never
    # blocks start (the live rail still protects a started session).
    _lev_strategy = strategy or str(state.get("strategy") or "")
    try:
        from src.nadobro.strategy.engine_runtime import _effective_leverage
        eff_lev = float(_effective_leverage(state, float(leverage or 1.0)))
    except Exception:  # noqa: BLE001
        eff_lev = float(leverage or 1.0)
    if eff_lev > 1.0:
        try:
            from src.nadobro.config import get_product_maintenance_margin_fraction
            from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct
            from src.nadobro.quant.liquidation import liquidation_safety

            mmf = float(get_product_maintenance_margin_fraction(product, network=network))
            sl_pct, _tp_pct = effective_sl_tp_pct(_lev_strategy, state)
            sl_pct = float(sl_pct or 0.0)
            verdict = liquidation_safety(
                leverage=eff_lev, mmf=mmf, sl_pct=sl_pct, sl_armed=sl_pct > 0.0,
            )
            if not verdict.ok:
                P = product.upper()
                safe_sl = max(0.0, verdict.safe_max_sl_pct)
                safe_lev = max(1.0, verdict.max_safe_leverage)
                move_pct = verdict.liq_move_frac * 100.0
                if verdict.reason == "disarmed_sl_high_lev":
                    return False, (
                        f"At {eff_lev:.0f}x on {P}, venue liquidation is only a "
                        f"~{move_pct:.1f}% adverse price move away, so running with no "
                        f"session stop-loss is unsafe. Set a session stop-loss "
                        f"(≤ {safe_sl:.1f}% of margin) or lower leverage to ≤ {safe_lev:.0f}x."
                    )
                if verdict.reason == "sl_too_loose":
                    return False, (
                        f"At {eff_lev:.0f}x on {P}, venue liquidation hits near a "
                        f"{verdict.liq_loss_pct:.0f}% loss of margin (~{move_pct:.1f}% adverse "
                        f"move). Your session stop-loss of {sl_pct:.1f}% of margin is too loose "
                        f"to trip first. Set it ≤ {safe_sl:.1f}% of margin, or lower leverage "
                        f"to ≤ {safe_lev:.0f}x."
                    )
                return False, (
                    f"{eff_lev:.0f}x on {P} leaves no safe buffer before venue liquidation "
                    f"(~{move_pct:.1f}% adverse move). Lower leverage to ≤ {safe_lev:.0f}x."
                )

            # Cross-margin contagion (advisory, log-only): a high-leverage grid
            # shares the account's collateral, so its drawdown can liquidate OTHER
            # positions. Isolated-only markets post to a dedicated child subaccount
            # and are exempt. Best-effort — never blocks start.
            if eff_lev > verdict.l_arm:
                try:
                    from src.nadobro.venue.product_catalog import is_product_isolated_only
                    if not is_product_isolated_only(product, network=network):
                        others = [
                            p for p in (client.get_all_positions() or [])
                            if abs(float(p.get("size") or p.get("amount") or 0.0)) > 1e-9
                            and int(p.get("product_id") or -1) != int(product_id)
                        ]
                        if others:
                            logger.warning(
                                "liq-contagion: user=%s starting %s %s at %.0fx shares account "
                                "collateral with %d other open position(s); adverse move here can "
                                "affect their liquidation.",
                                telegram_id, _lev_strategy, product.upper(), eff_lev, len(others),
                            )
                except Exception:  # noqa: BLE001 - advisory only
                    logger.debug("liq-contagion check skipped", exc_info=True)
        except Exception:  # noqa: BLE001 - never block start on a resolver hiccup
            logger.debug("liquidation-safety start guard skipped", exc_info=True)

    # --- Fee-floor guard (SL-BELOW-FIRST-FILL-FEES) -------------------------
    # Refuse a stop-loss that ONE order's own fees would trip. Best-effort on the
    # price read only: no mid -> no verdict, the live rail still applies.
    try:
        mid_px = float((client.get_market_price(product_id) or {}).get("mid") or 0.0)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(no price -> skip this advisory gate)
        mid_px = 0.0
    from src.nadobro.strategy.start_guards import sl_fee_floor_verdict

    fee_ok, fee_msg = sl_fee_floor_verdict(
        _lev_strategy, state, mid=mid_px, product=product, leverage=eff_lev, network=network,
    )
    if not fee_ok:
        return False, fee_msg

    return True, ""


# AUDIT-DENY-2026-09-02-F3: the venue's per-wallet execute budget (600 weight/min,
# see venue/gateway_budget) bounds how fast a ladder can be re-quoted. A place is
# documented at 20 weight (perp order, no spot leverage) and a cancel at 1 per
# digest, so a full re-quote of Q resting quotes costs about Q * 21 weight.
# Surfaced at Start as a WARNING and never as an override (the user's levels and
# interval stand — the #268 lesson): when the interval is shorter than one full
# re-quote the venue throttles, resting quotes are HELD, and cycles run longer
# than the interval.
_VENUE_PLACE_WEIGHT = 20.0
_VENUE_CANCEL_WEIGHT = 1.0


def _venue_requote_budget_note(strategy: str, state: dict) -> str | None:
    """A human note when the configured ladder cannot be fully re-quoted within
    one interval under the venue's per-wallet execute budget; else ``None``."""
    try:
        from src.nadobro.venue import gateway_budget as _gb
        wallet_rps = float(getattr(_gb, "_WALLET_RPS", 9.0) or 9.0)
        levels = max(1, int(float(state.get("levels") or 2)))
        interval = float(effective_interval_seconds(strategy, int(state.get("interval_seconds") or 60)))
    except (TypeError, ValueError):
        return None
    two_sided = (
        strategy == "mid"
        or str(state.get("controller_override") or "") == "fill_anchored"
        or bool(state.get("fill_anchored"))
    )
    quotes = levels * (2 if two_sided else 1)
    full_requote_s = quotes * (_VENUE_PLACE_WEIGHT + _VENUE_CANCEL_WEIGHT) / max(wallet_rps, 0.1)
    if full_requote_s <= interval:
        return None
    return (
        f"⚠️ Venue budget: {quotes} resting quotes ≈ {full_requote_s:.0f}s of order budget per full "
        f"re-quote vs a {interval:.0f}s interval. When the venue throttles, resting quotes are held "
        f"(not re-quoted) and cycles run longer than the interval — fewer levels or a longer "
        f"interval avoids it."
    )


def _user_text(template: str, **fmt) -> str:
    """Localize a reply returned to a handler (it carries the user's language)."""
    from src.nadobro.i18n import localize_text

    text = localize_text(template)
    return text.format(**fmt) if fmt else text


def _refuse_start_over_running_state(telegram_id: int, network: str) -> str | None:
    """Why a new run may not start over the stored one, or None when it may.

    There is ONE run-state row per user and network: saving a new run over a live
    one abandons its resting orders and position with no rail and no Stop
    (lifecycle-start-over-running-orphans)."""
    try:
        current = _load_state(telegram_id, network)
    except Exception:  # noqa: BLE001 - unknown is not "nothing running"
        logger.warning("start refused: run state unreadable user=%s", telegram_id, exc_info=True)
        return _user_text(
            "Could not check whether a strategy is already running. Nothing was started - please try again."
        )
    if not current.get("running"):
        if is_stop_in_progress(telegram_id, network):
            return _user_text(
                "The previous strategy is still being stopped (cancelling orders and closing its "
                "position). Try again in a moment."
            )
        return None
    running_product = str(current.get("product") or "").upper() or "?"
    return _user_text(
        "{strategy} is already running on {product} ({network}). "
        "Stop {strategy} on {product} first, then start the new one.",
        strategy=_strategy_display_name(str(current.get("strategy") or "")),
        product=running_product, network=network,
    )


_starts_in_progress: set[int] = set()
_starts_guard = threading.Lock()


def _one_start_per_user(func):
    """Two quick Start taps run on two worker threads; without this both read
    "nothing running" and the second overwrites the first."""
    @functools.wraps(func)
    def _wrapped(telegram_id, *args, **kwargs):
        with _starts_guard:
            if telegram_id in _starts_in_progress:
                return False, _user_text("A strategy start is already in progress. Give it a few seconds.")
            _starts_in_progress.add(telegram_id)
        try:
            return func(telegram_id, *args, **kwargs)
        finally:
            with _starts_guard:
                _starts_in_progress.discard(telegram_id)
    return _wrapped


async def _kickoff_cycle(telegram_id: int, network: str, state: dict, cycle):
    """Run a start's first cycle. Like a scheduled one it is settled when Stop landed
    while it worked: Stop looked before this cycle's last orders reached the venue."""
    try:
        return await cycle()
    finally:
        try:
            live = await run_blocking_db(is_run_live, telegram_id, network, state)
        except Exception:  # noqa: BLE001 - settling checks again, and leaves a live run alone
            live = False
        if not live:
            # Not awaited: it waits for this very start to return.
            _spawn_stop_task(telegram_id, network, _settle_stopped_cycle(
                telegram_id, network, state, _normalize_strategy_id(state.get("strategy")), None,
            ))


@_one_start_per_user
def start_user_bot(
    telegram_id: int,
    strategy: str,
    product: str,
    leverage: float = 3.0,
    slippage_pct: float = 1.0,
    **kwargs,
) -> tuple[bool, str]:
    strategy = _normalize_strategy_id(strategy)
    if strategy not in SUPPORTED_STRATEGIES:
        return False, "Unknown strategy."
    if execution_queue.is_closed():
        return False, _user_text("The bot is restarting. Nothing was started - please try again in a minute.")
    try:
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
    except Exception:
        user = None
        network = "mainnet"

    if strategy == "bro":
        return False, "Legacy Alpha Agent has been retired. Pick a strategy from the Strategy hub."

    vol_market_kw = "perp"
    if strategy == "vol":
        # Volume is spot-only as of 2026-05. Ignore stale callers that still pass
        # vol_market="perp" so new sessions cannot persist the retired mode.
        vol_market_kw = "spot"
        product = normalize_volume_spot_symbol(str(product or "").strip())
        allowed_vol_spot = list_volume_spot_product_names(network=network)
        if product not in allowed_vol_spot:
            return False, (
                f"Volume spot supports only {', '.join(allowed_vol_spot) or 'no resolved spot pairs'} on {network}."
            )
        dir_spot = str(kwargs.get("direction") or "long").strip().lower()
        if dir_spot == "short":
            return False, "Volume spot mode is buy-then-sell only (direction must be long)."

    dn_pair = get_dn_pair(product, network=network) if strategy == "dn" else {}
    if strategy == "dn":
        product_id = int(dn_pair.get("perp_product_id")) if dn_pair.get("perp_product_id") is not None else None
    elif strategy == "vol" and vol_market_kw == "spot":
        product_id = get_spot_product_id(product, network=network)
    else:
        product_id = get_product_id(product, network=network)
    if product_id is None:
        return False, f"Unknown product '{product}'."
    if strategy == "dn" and not dn_pair:
        supported_products = ", ".join(get_dn_products(network=network) or ["BTC", "ETH"])
        return False, (
            "Delta Neutral currently supports assets with both Nado spot and perp markets. "
            f"Available now: {supported_products}."
        )
    if strategy == "dn" and not bool(dn_pair.get("entry_allowed", True)):
        return False, str(dn_pair.get("entry_block_reason") or f"{product.upper()} is not currently tradable for Delta Neutral.")
    if strategy == "dn":
        # The other perp strategies refuse any open position (_run_mm_start_guard).
        try:
            from src.nadobro.trading.copy_service import copied_products

            copied = product_id in copied_products(telegram_id, network)
        except Exception:  # noqa: BLE001 - "could not read" is never "nothing there"
            logger.warning("dn start: copied positions of user %s unreadable", telegram_id, exc_info=True)
            return False, _user_text("Could not check your copied positions. Nothing was started - please retry in a moment.")
        if copied:
            return False, _user_text(
                "A copied trade is open on {product}. Stop that copy first, or start Delta Neutral on another "
                "market: both would trade the same position.",
                product=f"{product.upper().removesuffix('-PERP')}-PERP",
            )
    if strategy == "dn":
        # Reject an undersized leg up front instead of letting the venue silently
        # bump it to the spot/perp min-notional ("$50 set but $97 executed").
        try:
            _, _dn_cfg = get_strategy_settings(telegram_id, "dn")
            leg_usd = float(_dn_cfg.get("fixed_margin_usd") or _dn_cfg.get("notional_usd") or 100.0)
            _dn_client = get_user_readonly_client(telegram_id, network=network)
            mins: list[tuple[float, str]] = []
            if _dn_client is not None:
                for _pid, _label in (
                    (dn_pair.get("spot_product_id"), "spot"),
                    (dn_pair.get("perp_product_id"), "perp"),
                ):
                    if _pid is not None:
                        _m = _dn_client.get_product_min_notional_usd(int(_pid))
                        if _m and _m > 0:
                            mins.append((float(_m), _label))
            if mins:
                need, leg_label = max(mins, key=lambda t: t[0])
                if leg_usd < need - 0.01:
                    return False, (
                        f"Size ${leg_usd:,.0f}/leg is below {product.upper()}'s {leg_label} "
                        f"minimum of ${need:,.0f}. Raise the Size to at least ${need:,.0f} so "
                        f"both legs trade at the size you set."
                    )
        except Exception:  # noqa: BLE001 - never block start on a resolver hiccup
            logger.debug("dn min-notional preflight skipped", exc_info=True)
    if strategy == "vol" and vol_market_kw == "spot":
        max_leverage = 1
        leverage = 1.0
    else:
        max_leverage = get_product_max_leverage(product, network=network)
        if strategy == "dn":
            max_leverage = min(max_leverage, 5)
        # NOTE (CEO directive 2026-05): Volume Perp now uses per-asset MAX leverage
        # rather than being pinned to 1x. The strategy itself overwrites
        # state["leverage"] at cycle start (volume_bot._resolve_max_leverage).
    strat_cfg = {}
    mid_override_selected = False
    if strategy == "mid":
        _, strat_cfg = get_strategy_settings(telegram_id, strategy)
        try:
            requested_mid_leverage = float(strat_cfg.get("mm_leverage_override") or 0.0)
        except (TypeError, ValueError):
            requested_mid_leverage = 0.0
        if requested_mid_leverage > 0:
            # The selected asset's live catalog ceiling always wins. This also
            # protects a legacy saved Mid setting after the user switches from
            # a high-cap asset to one with a lower safe limit.
            leverage = min(requested_mid_leverage, float(max_leverage))
            mid_override_selected = True
    # CEO directive: MM and Volume Perp coerce to MAX leverage internally — accept
    # the user's stale UI value silently rather than rejecting; the strategies
    # overwrite state["leverage"] at cycle start (mm_bot.py:~686, volume_bot.py:~884).
    if strategy in ("mm", "vol") and not (strategy == "vol" and vol_market_kw == "spot"):
        leverage = float(max_leverage)
    elif float(leverage or 0) > max_leverage:
        return False, f"Max leverage for {product.upper()} is {max_leverage}x."
    if float(leverage or 0) < 1:
        return False, "Leverage must be at least 1x."
    preflight_ok, preflight_msg = run_strategy_start_preflight(
        telegram_id, product, network, vol_market=vol_market_kw if strategy == "vol" else "perp"
    )
    if not preflight_ok:
        return False, preflight_msg

    # Volume spot places one post-only buy for the user's session margin. If
    # that one order is below the spot pair's min_notional, the venue rejects it.
    # Surface a precise actionable error instead.
    if strategy == "vol" and vol_market_kw == "spot":
        from src.nadobro.config import get_spot_metadata
        from src.nadobro.venue.product_catalog import _x18_to_float

        _, _vol_cfg = get_strategy_settings(telegram_id, "vol")
        _notional = float(
            _vol_cfg.get("session_margin_usd")
            or _vol_cfg.get("cycle_notional_usd")
            or _vol_cfg.get("notional_usd")
            or 100.0
        )
        spot_meta = get_spot_metadata(product, network=network) or {}
        min_size_x18 = spot_meta.get("min_size_x18")
        min_notional_usd = _x18_to_float(min_size_x18) if min_size_x18 else None
        # If the catalog lookup failed we don't block — we'd rather let the
        # user try than refuse on a transient catalog miss — but we log it.
        if min_notional_usd is None:
            logger.warning(
                "vol start: spot min_notional unavailable for %s on %s; "
                "skipping pre-flight check (transient catalog miss)",
                product, network,
            )
        elif _notional < float(min_notional_usd):
            return False, (
                f"Vol margin ${_notional:,.2f} is below the spot pair's "
                f"venue minimum ${float(min_notional_usd):,.2f}. "
                f"Raise margin to at least ${float(min_notional_usd):,.0f}."
            )

    if strategy != "mid":
        # Preserve the original lazy settings lookup for non-Mid strategies:
        # leverage validation above must be able to return without a database.
        _, strat_cfg = get_strategy_settings(telegram_id, strategy)
    refusal = _refuse_start_over_running_state(telegram_id, network)
    if refusal is not None:
        return False, refusal
    state = _default_state()
    state.update(_strategy_defaults(strategy))
    state.update(strat_cfg)
    state.update(
        {
            "running": True,
            "boot_id": BOOT_ID,
            "wallet_address": _linked_wallet(telegram_id),
            "strategy": strategy,
            "strategy_id_v2": 1,
            "product": (product if (strategy == "vol" and vol_market_kw == "spot") else str(product).upper()),
            # DN short is strictly 1x (engine forces it); vol is spot 1x. Don't
            # seed a misleading 3x that the start notification/status would echo.
            "leverage": 1.0 if strategy in ("vol", "dn") else float(leverage or 3.0),
            "slippage_pct": float(slippage_pct or 1.0),
            "reference_price": 0.0,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "last_run_ts": 0.0,
            "last_error": None,
            "runs": 0,
            # Reset quote-gate telemetry: a stale PAUSED verdict from the
            # previous session must not render on the new session's /status.
            "mm_gate_verdict": "",
            "mm_gate_reason": "",
            "mm_gate_since_ts": 0.0,
        }
    )
    # The engine clamps its effective leverage to this every cycle, so a stored
    # leverage chosen for another market can never exceed this pair's ceiling.
    state["pair_max_leverage"] = float(max_leverage)
    if strategy == "mid" and mid_override_selected:
        # The engine resolves this field before session leverage. Persist the
        # capped value into this session state so an old cross-asset setting
        # cannot bypass the safety ceiling after start.
        state["mm_leverage_override"] = float(leverage)
    if strategy != "vol":       # Volume settles its size below
        _fix_run_margin(strategy, state)
    if strategy == "dn":
        # As for the grids and Mid: a stop its own fees would trip ends the run at once.
        # Both legs are sized in dollars, so the check needs no price.
        from src.nadobro.strategy.start_guards import sl_fee_floor_verdict

        fee_ok, fee_msg = sl_fee_floor_verdict(
            "dn", state, mid=1.0, product=product.upper(), leverage=1.0, network=network)
        if not fee_ok:
            return False, fee_msg
    if strategy in ("grid", "rgrid", "dgrid", "mid"):
        mm_ok, mm_msg = _run_mm_start_guard(telegram_id, network, product.upper(), float(state.get("leverage") or leverage or 1.0), state, strategy)
        if not mm_ok:
            return False, mm_msg
        if strategy in ("rgrid", "dgrid"):
            from src.nadobro.strategy.venue_triggers import triggers_refused_on

            state["triggers_refused"] = triggers_refused_on(product.upper(), network)
            if strategy == "rgrid" and state["triggers_refused"]:
                return False, _user_text(
                    "{product} trades on isolated margin only, and trigger orders are not available there. "
                    "{strategy} is built from trigger orders, so it cannot run on this market. "
                    "Pick another market, or use GRID here.",
                    product=f"{product.upper()}-PERP", strategy=_strategy_display_name(strategy),
                )
        # Participation/Duration (TWAP): resolve the enforced run duration AND
        # the per-cycle order chunk once at start from the participation preset
        # (or a custom mm_duration_minutes) against the pair's 24h volume.
        # Both are opt-in — absent a preset/duration they stay 0 (unchanged).
        try:
            # Match map_strategy_config's deployed basis exactly: cycle_notional
            # fallback notional, × the EFFECTIVE leverage (mm_leverage_override,
            # venue-capped) — otherwise the duration + chunk cap would be skewed.
            from src.nadobro.strategy.engine_runtime import _effective_leverage
            _notional = float(state.get("cycle_notional_usd") or state.get("notional_usd") or 0.0)
            _deployed = _notional * _effective_leverage(state, float(state.get("leverage") or 1.0))
            _vol = _best_effort_pair_24h_volume_usd(telegram_id, network, product.upper())
            _dur = _resolve_mm_run_duration_minutes(state, _deployed, _vol)
            if _dur > 0:
                state["mm_run_duration_minutes"] = _dur
                state["mm_duration_target_notified"] = False
            from src.nadobro.venue.product_catalog import get_product_min_quote_notional_usd
            from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
            _min_notional = (
                get_product_min_quote_notional_usd(product.upper(), network=network)
                or DEFAULT_MIN_ORDER_NOTIONAL_USD
            )
            _chunk = _resolve_mm_cycle_notional_usd(state, _deployed, _vol, _min_notional)
            if _chunk > 0:
                state["mm_cycle_notional_usd"] = _chunk
        except Exception:  # noqa: BLE001  # policy: degrade-ok(participation is opt-in; never block start)
            logger.debug("mm participation wiring skipped user=%s", telegram_id, exc_info=True)
    if strategy == "vol":
        state["vol_market"] = vol_market_kw
        if vol_market_kw == "spot":
            state["vol_direction"] = "long"
            state["direction"] = "long"
        else:
            direction = str(kwargs.get("direction") or strat_cfg.get("vol_direction") or "long").strip().lower()
            direction = "short" if direction == "short" else "long"
            state["vol_direction"] = direction
            state["direction"] = direction
        _vol_margin = float(
            state.get("session_margin_usd")
            or state.get("cycle_notional_usd")
            or state.get("notional_usd")
            or state.get("fixed_margin_usd")
            or 100.0
        )
        # AUDIT-VOL-2026-07-31 F5: clamp to the $100-$500 band HERE, at the one
        # place the session state is written, so every downstream reader agrees:
        # map_strategy_config (order size), map_risk_limits (single-order cap)
        # and live_session._resolve_margin (the SL/TP denominator) all read
        # these keys. Clamping only in the config mapping left a stale $1000
        # config trading $500 while the stop measured against $1000 (a 2x
        # looser stop), and a stale sub-$100 config with a risk cap below its
        # own clamped order size (every buy rejected — a silent dead session).
        from src.nadobro.quant.vol_fee_estimator import clamp_margin_usd as _clamp_vol
        _vol_margin = float(_clamp_vol(_vol_margin))
        state["session_margin_usd"] = _vol_margin
        _fix_run_margin(strategy, state)
        state["vol_phase"] = "idle"
        state["session_realized_pnl_usd"] = 0.0
        state["volume_done_usd"] = 0.0
        state["volume_remaining_usd"] = float(state.get("target_volume_usd") or 0.0)
        try:
            from src.nadobro.venue.product_catalog import get_spot_maker_fee_rate

            _fee_rate = get_spot_maker_fee_rate(str(product), network=network)
            if _fee_rate is not None:
                state["vol_maker_fee_rate"] = float(_fee_rate)
                state["vol_maker_fee_bp"] = float(_fee_rate) * 10000.0
        except Exception:
            logger.debug("vol maker fee resolution skipped user=%s product=%s", telegram_id, product, exc_info=True)
        # Keep saved VOL prefs aligned with this run so dashboards / Advanced match execution.
        if vol_market_kw == "perp":
            try:
                from src.nadobro.users.settings_service import update_user_settings

                d = str(state.get("vol_direction") or "long").strip().lower()
                d = "short" if d == "short" else "long"

                def _sync_vol_direction_pref(settings: dict) -> None:
                    strategies = settings.setdefault("strategies", {})
                    vol_cfg = strategies.setdefault("vol", {})
                    vol_cfg["vol_direction"] = d

                update_user_settings(telegram_id, _sync_vol_direction_pref)
            except Exception:
                logger.warning(
                    "Could not sync vol_direction into user strategy prefs for user=%s",
                    telegram_id,
                    exc_info=True,
                )
    from src.nadobro.runtime.runtime_supervisor import strategy_worker_group

    state["worker_group"] = strategy_worker_group(strategy)
    # Only once every guard that can refuse this Start has passed: a refused Start
    # must leave existing rows alone (lifecycle-refused-start-kills-running).
    _mark_previous_sessions_superseded(telegram_id, network)
    session_id = _create_session(
        telegram_id,
        strategy,
        (product if (strategy == "vol" and vol_market_kw == "spot") else str(product).upper()),
        network,
        state,
    )
    if session_id:
        state["strategy_session_id"] = session_id
    else:
        # AUDIT-MM-2026-07-14 #3: fail CLOSED. The session SL/TP rail resolves
        # the running strategy_sessions row every cycle and silently no-ops
        # without one — a session started through a DB hiccup would trade with
        # NO loss bound (the engine itself has no per-strategy PnL floor).
        # Volume/fee reporting also keys off this row. Refuse to arm.
        state["running"] = False
        state["last_error"] = "strategy session record could not be created"
        _save_state(telegram_id, network, state)
        return False, (
            "Could not create the strategy session record (database hiccup). "
            "Not starting without the SL/TP safety rail — please try again."
        )
    # Persist network on state so _finalize_session can rollup against the
    # correct trades_<network> table after stop.
    state["network"] = "testnet" if str(network).lower() == "testnet" else "mainnet"
    _save_state(telegram_id, network, state)
    _ensure_task(telegram_id, network)

    # NO_ORDERS_AUDIT-FIX-R3: eager engine kickoff. Without this, the first
    # order doesn't post until the scheduler's next tick (up to
    # interval_seconds = 60s by default). Users hit Start, see no orders for
    # 60s, and assume the bot is broken. Kick the first run_engine_cycle
    # right now so on_start side-effects (executors spawned, orders posted)
    # happen within seconds.
    #
    # Failure handling: a transient failure here (e.g., mid feed returned
    # 0) is non-fatal — the scheduler tick will retry. A *hard* error
    # (e.g., engine_v2 disabled, controller construction failed) DOES bubble
    # up and we tear down the session so the user can retry cleanly.
    start_pending = False
    try:
        from src.nadobro.strategy import engine_runtime as _er

        if _er.engine_v2_enabled() and strategy in _er.ENGINE_MAPPED_STRATEGIES:
            from src.nadobro.runtime.runtime_supervisor import (
                is_multiprocess_enabled as _is_mp,
                strategy_worker_group as _swg,
                submit_cycle_job as _submit_job,
            )
            # MULTIPROCESS NO-ORDERS FIX: scheduled cycles run in the worker
            # pool, so the controller must be BUILT there. The old in-loop
            # kickoff built it in the MAIN process; the worker then saw
            # is_running() True (cross-process via engine_executors) and
            # RUNTIME.tick() no-op'd every cycle — the strategy never placed an
            # order. Dispatch the kickoff through the SAME pool as the scheduler
            # (a follow-up cycle for spawn-on-tick strategies so they quote
            # within seconds rather than after one interval).
            _mp_routed = bool(_is_mp() and _strategy_use_multiprocess(strategy))
            if _mp_routed:
                _wg = _swg(strategy)
                _payload = {"telegram_id": telegram_id, "network": network,
                            "strategy": strategy, "worker_group": _wg}
                _n_jobs = 2 if strategy in _SPAWN_ON_TICK_STRATEGIES else 1
                _mp_ok = True
                _mp_err = None
                for _ in range(_n_jobs):
                    _mp_ok, _mp_r, _mp_err = _run_engine_start_sync(
                        lambda: _submit_job(dict(_payload)),
                        user_id=telegram_id, network=network, strategy=strategy,
                    )
                    if not _mp_ok:
                        break
                start_pending = _mp_err == _ENGINE_START_PENDING
                logger.info(
                    "eager engine kickoff routed to worker pool user=%s strategy=%s "
                    "group=%s jobs=%s ok=%s err=%s",
                    telegram_id, strategy, _wg, _n_jobs, _mp_ok, _mp_err,
                )
            user_client = None if _mp_routed else get_user_nado_client(telegram_id, network)
            if _mp_routed:
                pass  # controller built + ticked in the worker pool above
            elif user_client is None:
                logger.warning(
                    "eager engine start: no Nado client for user=%s — skipping kickoff "
                    "(scheduler will retry on next tick)",
                    telegram_id,
                )
            else:
                # Resolve the mid + product_id the same way _run_cycle does.
                try:
                    mp = user_client.get_market_price(int(product_id)) or {}
                    mid_val = float(mp.get("mid", 0) or 0)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "eager engine start: get_market_price failed user=%s product_id=%s; "
                        "scheduler will retry", telegram_id, product_id, exc_info=True,
                    )
                    mid_val = 0.0
                # mid==0 is acceptable here for non-grid strategies; map_strategy_config
                # caps the grid band to a minimum, and mm/vol get a fresh mid on tick.
                def _first_cycle():
                    return _kickoff_cycle(telegram_id, network, state, lambda: _er.run_engine_cycle(
                        telegram_id, network, state, user_client, mid_val,
                        str(state.get("product") or product), int(product_id),
                    ))

                ok, _result, err = _run_engine_start_sync(
                    _first_cycle, user_id=telegram_id, network=network, strategy=strategy,
                )
                if ok and (_result or {}).get("action") == "run_no_longer_live":
                    return False, _user_text(
                        "{strategy} was stopped while it was starting.",
                        strategy=_strategy_display_name(strategy),
                    )
                if ok:
                    logger.info(
                        "eager engine kickoff OK user=%s strategy=%s on %s mid=%s",
                        telegram_id, strategy, network, mid_val,
                    )
                    # NO_ORDERS-FIX: dgrid/mid spawn their executors on the
                    # first *tick*, not in on_start — so the eager kickoff above
                    # only STARTS them and the grid wouldn't post until the
                    # scheduler's next tick (up to interval_seconds later). Fire
                    # one immediate follow-up cycle (now is_running() -> tick)
                    # so these strategies place orders within seconds like the
                    # spawn-on-start ones. Best-effort: a throttle/empty-candle
                    # tick is a no-op the scheduler retries.
                    if strategy in _SPAWN_ON_TICK_STRATEGIES:
                        ok2, _r2, err2 = _run_engine_start_sync(
                            _first_cycle, user_id=telegram_id, network=network, strategy=strategy,
                        )
                        logger.info(
                            "eager engine first-tick user=%s strategy=%s ok=%s err=%s",
                            telegram_id, strategy, ok2, err2,
                        )
                elif err == _ENGINE_START_PENDING:
                    # Still starting, and it may already have orders on the venue.
                    # The run stays live so the scheduler, the SL/TP rail and Stop
                    # all own it (lifecycle-eager-start-timeout-orphans). The cycle
                    # lock keeps the next cycle from building a second controller.
                    start_pending = True
                else:
                    logger.critical(
                        "eager engine kickoff FAILED user=%s strategy=%s on %s err=%s",
                        telegram_id, strategy, network, err,
                    )
                    # Tear down with Stop's full semantics: a start that failed
                    # half-way can have placed orders, so its venue half must be
                    # confirmed or stay recorded for a retry.
                    state["last_error"] = f"Engine start failed: {err}"
                    stopped = _stop_running_strategy(
                        telegram_id, network, state, stop_reason=f"eager_start_failed: {err}",
                    )
                    if not (stopped["engine_ok"] and stopped["cleanup_ok"] and stopped["triggers_ok"]):
                        return False, (
                            f"Engine failed to start: {err}\n" + _user_text(
                                "Some orders may still be on Nado. Tap Stop to retry the cleanup, "
                                "and check your positions."
                            )
                        )
                    return False, f"Engine failed to start: {err}"
    except Exception:
        # The eager kickoff is best-effort; don't block Start on it.
        logger.warning("eager engine kickoff threw — scheduler will retry", exc_info=True)

    if start_pending:
        return True, _user_text(
            "{strategy} on {product} ({network}) is starting. The venue is slow, so its first "
            "orders are still being placed. Check the strategy status in a minute.",
            strategy=_strategy_display_name(strategy),
            product=str(state.get("product") or product), network=network,
        )
    if strategy == "dn":
        leg_size = float(state.get("fixed_margin_usd") or state.get("notional_usd") or 100.0)
        hold_s = int(state.get("dn_hold_seconds") or 3600)
        hold_lbl = (
            f"{hold_s // 3600}h" if hold_s % 3600 == 0
            else (f"{hold_s // 60}m" if hold_s % 60 == 0 else f"{hold_s}s")
        )
        cycles = int(state.get("dn_cycles") or 1)
        return (
            True,
            f"DN bot started: {str(dn_pair.get('spot_symbol') or product.upper())} spot long + "
            f"{str(dn_pair.get('perp_symbol') or f'{product.upper()}-PERP')} short 1x ({network}) "
            f"| Size ${leg_size:,.0f}/leg | Hold {hold_lbl} | Cycles {cycles}",
        )
    if strategy == "vol":
        # Volume is spot-only as of 2026-05.
        session_margin = float(
            state.get("session_margin_usd") or state.get("fixed_margin_usd") or 100.0
        )
        target_volume = float(state.get("target_volume_usd") or 0.0)
        return (
            True,
            f"VOL spot bot started on {str(product).upper()} spot ({network}) "
            f"| Post-only buy/sell loop | Margin ${session_margin:,.0f} @ 1x "
            f"| Target volume ${target_volume:,.0f} | SL {state.get('sl_pct')}%",
        )
    if strategy in ("grid", "rgrid", "dgrid", "mid"):
        spread_key = {"rgrid": "rgrid_spread_bp", "dgrid": "dgrid_spread_bp"}.get(strategy, "spread_bp")
        margin_usd = float(state.get("notional_usd") or 0.0)
        cycle_notional_cfg = float(state.get("cycle_notional_usd") or margin_usd or 0.0)
        cycle_notional = max(cycle_notional_cfg, margin_usd)
        spread_bp = float(state.get(spread_key) or state.get("spread_bp") or 0.0)
        if strategy == "rgrid":
            # The Reverse Grid is a venue price-TRIGGER ladder (buys above / sells
            # below the mid, each rung fills as a taker when its level is crossed,
            # one trailing reduce-only stop) — not maker quotes, and the ladder is
            # placed once, so the per-cycle re-quote budget note does not apply.
            try:
                from src.nadobro.quant.rgrid_sizing import REVGRID_MAX_LEVELS, REVGRID_STEP_FLOOR
                _lv = min(max(1, int(float(state.get("levels") or 4))), REVGRID_MAX_LEVELS)
                _step_bp = max(spread_bp, float(REVGRID_STEP_FLOOR) * 10000.0)
            except Exception:  # policy: degrade-ok(message detail only)
                _lv, _step_bp = int(float(state.get("levels") or 4)), spread_bp
            return True, (
                f"{_strategy_display_name(strategy)} bot started on {product.upper()}-PERP ({network}) "
                f"| Trigger ladder: {_lv} rungs/side x {_step_bp:.0f}bp (buys above / sells below mid) "
                f"| Margin ${margin_usd:,.0f} | Notional ${cycle_notional:,.0f} | Trailing venue stop"
            )
        msg = (
            f"{_strategy_display_name(strategy)} bot started on {product.upper()}-PERP ({network}) "
            f"| Maker-only quotes | Margin ${margin_usd:,.0f} | Notional ${cycle_notional:,.0f} / cycle | Spread {spread_bp:.0f}bp"
        )
        if strategy == "dgrid" and state.get("triggers_refused"):
            msg += "\n" + _user_text(
                "The trend phase is off on this market: it needs trigger orders, which are not available on "
                "isolated margin. The ranging ladder runs throughout."
            )
        budget_note = _venue_requote_budget_note(strategy, state)
        if budget_note:
            logger.warning("start %s user=%s: %s", strategy, telegram_id, budget_note)
            msg += "\n" + budget_note
        return True, msg
    return (
        True,
        f"{_strategy_display_name(strategy)} bot started on {product.upper()}-PERP ({network}) "
        f"| TP {state.get('tp_pct')}% / SL {state.get('sl_pct')}%",
    )


def set_process_worker_mode(enabled: bool) -> None:
    global _process_worker_mode
    _process_worker_mode = bool(enabled)


def is_process_worker_mode() -> bool:
    """True inside a strategy-cycle worker process (set by run_cycle_job_sync).
    The engine build gate uses this to let the cycle-running worker ADOPT
    (build) its own controller when it has none locally — even if another
    (dead) process left a non-terminated executor row — without the main
    fallback double-building."""
    return _process_worker_mode


def run_cycle_job_sync(payload: dict) -> dict:
    telegram_id = int(payload.get("telegram_id"))
    network = str(payload.get("network"))
    started = time.perf_counter()
    set_process_worker_mode(True)
    try:
        state = _load_state(telegram_id, network)
        if not state.get("running"):
            return {
                "ok": True,
                "skipped": "not_running",
                "worker_pid": os.getpid(),
                "elapsed_ms": (time.perf_counter() - started) * 1000.0,
                "completed_at": time.time(),
            }
        ok, error_msg = asyncio.run(
            _run_cycle(
                telegram_id, network, state,
                nudge=bool(payload.get("nudge")),
                safety_only=bool(payload.get("safety_only")),
            )
        )
        return {
            "ok": bool(ok),
            "error": error_msg,
            "worker_pid": os.getpid(),
            "elapsed_ms": (time.perf_counter() - started) * 1000.0,
            "completed_at": time.time(),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "worker_pid": os.getpid(),
            "elapsed_ms": (time.perf_counter() - started) * 1000.0,
            "completed_at": time.time(),
        }
    finally:
        set_process_worker_mode(False)


def _cancel_leftover_resting_orders(telegram_id: int, network: str, state: dict, strategy: str) -> dict | None:
    """Cancel-only (never flatten) sweep of a stopped strategy's leftover resting
    orders, for a RETRIABLE stop (audit 2026-09-04 STOP-NOT-RETRIABLE).

    A prior Stop / /stop_all can clear ``running`` while its venue cancel FAILS
    (rate-limited), leaving orders resting on Nado. Because both stop paths gate on
    ``running``, the next Stop then reported "No running strategy bot found" and did
    nothing — a silent no-op over live resting orders. This lets a repeat stop
    re-attempt the cancel.

    ONLY runs when the sweep can be SCOPED PRECISELY to the strategy's own product —
    the single-perp maker strategies (grid/rgrid/dgrid/mid) whose one product
    ``get_product_id`` resolves. Returns ``None`` (caller skips) otherwise: vol (spot)
    and dn (two-leg) resolve wrong/None via the perp-only ``get_product_id``, and an
    unresolvable product would degrade to an UNSCOPED network-wide cancel that could
    wipe a user's unrelated/manual orders. Better to skip the residual (the user uses
    Close-All) than cancel more than this strategy owns. Positions are never touched."""
    if strategy not in ("grid", "rgrid", "dgrid", "mid"):
        return None
    if _is_other_wallet(telegram_id, state.get("wallet_address")):
        return None
    try:
        product = str(state.get("product") or "").strip()
        only_pid = get_product_id(product, network=network) if (product and product.upper() != "MULTI") else None
    except Exception:  # policy: degrade-ok(unresolved product -> skip residual rather than an unscoped cancel)
        only_pid = None
    if only_pid is None:
        return None
    from src.nadobro.trading.trade_service import cancel_resting_orders_for_user

    res = cancel_resting_orders_for_user(telegram_id, network, only_pid=int(only_pid))
    # Leftover VENUE TRIGGERS (Reverse Grid entry rungs) are swept too — same
    # precision (bot-owned digests only), same fail-loud contract. The position
    # may still be open here (a failed flatten is what this path retries), so the
    # protective reduce-only stops are KEPT.
    sweep = _sweep_bot_trigger_orders_sync(telegram_id, network, state, int(only_pid), keep_protective=True)
    if sweep is not None:
        if not sweep.get("success"):
            res["success"] = False
            res["error"] = (res.get("error") or "") + f" venue triggers not confirmed cancelled: {sweep.get('error')}"
        res["cancelled_triggers"] = int(sweep.get("cancelled") or 0)
    return res


def _own_orders_session(strategy: str, run_id) -> int | None:
    """The session a cancel is limited to. A Volume run trades a spot pair the user may
    trade too, so its sweeps take only its own orders, like its stop does
    (sameproductcontention-10). 0 = a Volume run whose session is not known."""
    if strategy != "vol":
        return None
    return int(run_id) if str(run_id or "").isdigit() else 0


def cancel_orders_on_products(telegram_id: int, network: str, product_ids, *, session_id: int | None = None) -> dict:
    """Cancel-only sweep of the user's resting orders on each of ``product_ids``
    (every resting order on those products — the precision of every stop path's
    sweep — or only those ``session_id`` placed). Success only when EVERY product's book is confirmed clear (DENIED !=
    EMPTY); no products means nothing could be scoped, which is a failure — never
    widen to an unscoped cancel. Positions are never touched."""
    pids = [int(p) for p in (product_ids or [])]
    if not pids:
        return {"success": False, "cancelled_orders": 0,
                "error": "cannot resolve the product to scope the cancel"}
    from src.nadobro.trading.trade_service import cancel_resting_orders_for_user

    cancelled = 0
    errors: list[str] = []
    for pid in pids:
        scope = {} if session_id is None else {"only_session_id": session_id}
        leg = cancel_resting_orders_for_user(telegram_id, network, only_pid=pid, **scope)
        cancelled += int(leg.get("cancelled_orders") or 0)
        if not leg.get("success"):
            errors.append(str(leg.get("error") or f"product {pid}: cancel not confirmed"))
    return {"success": not errors, "cancelled_orders": cancelled, "error": "; ".join(errors) or None}


def retry_pending_cleanups(telegram_id: int, network: str, only_key: str | None = None) -> list[dict]:
    """Retry every recorded pending stop cleanup on ``network``
    (``strategy/pending_cleanup.py``): a CANCEL-ONLY sweep of the products the
    stop recorded, plus the run's own entry triggers for the single-perp
    strategies (its protective reduce-only stop is kept — a position may still
    be open). Never flattens. Each confirmed entry is deleted. RAISES when the
    entries cannot be listed. One result per entry: ``{"strategy", "product",
    "ok", "error", "cancelled_orders", "flatten_unconfirmed", "other_wallet"}``.

    An entry of a wallet that is not linked now is left exactly as it is (it works
    again when that wallet is linked): ``other_wallet`` names it and ``ok`` is True,
    because it must not lock Stop or the network switch forever."""
    results: list[dict] = []
    stopping = is_stop_in_progress(telegram_id, network)
    for key, entry in pending_cleanup.list_entries(telegram_id, network):
        if only_key is not None and key != only_key:
            continue
        strategy = str(entry.get("strategy") or "")
        product = str(entry.get("product") or "")
        pids = entry.get("product_ids") or pending_cleanup.product_ids_for(
            strategy, product, network, market=entry.get("market"),
        )
        res = {
            "strategy": strategy, "product": product, "ok": False, "error": None,
            "cancelled_orders": 0,
            # A record whose stop never reported back may have left the position open.
            "flatten_unconfirmed": bool(entry.get("flatten_unconfirmed"))
            or entry.get("status") == pending_cleanup.IN_PROGRESS,
            "other_wallet": "",
        }
        if stopping and entry.get("status") == pending_cleanup.IN_PROGRESS:
            res["error"] = "still being stopped"      # its own stop will settle the record
            results.append(res)
            continue
        if _is_other_wallet(telegram_id, entry.get("wallet_address")):
            res.update(ok=True, other_wallet=str(entry["wallet_address"]), flatten_unconfirmed=True)
            results.append(res)
            continue
        if not pids:
            res["error"] = f"cannot resolve the {strategy or 'stopped run'} product to scope its cleanup"
            results.append(res)
            continue
        errors: list[str] = []
        try:
            swept = cancel_orders_on_products(
                telegram_id, network, pids, session_id=_own_orders_session(strategy, entry.get("run_id")))
            res["cancelled_orders"] = int(swept.get("cancelled_orders") or 0)
            if not swept.get("success"):
                errors.append(str(swept.get("error")))
            if strategy in pending_cleanup.PERP_STRATEGIES:
                sweep_state = dict(entry.get("trigger_state") or {}, strategy=strategy, product=product,
                                   _venue_stop=entry.get("stale_stop"))
                sweep = _sweep_bot_trigger_orders_sync(
                    telegram_id, network, sweep_state, int(pids[0]), keep_protective=True,
                    cancel_stale_stop=bool(entry.get("stale_stop")),
                )
                if sweep is not None and not sweep.get("success"):
                    errors.append(f"venue triggers not confirmed cancelled: {sweep.get('error')}")
            if not errors:
                pending_cleanup.delete(key)
        except Exception as exc:  # noqa: BLE001 - per entry; reported unconfirmed, retried next time
            errors.append(str(exc))
        res["ok"] = not errors
        res["error"] = "; ".join(errors) or None
        results.append(res)
    return results


def _retry_stop_leftovers(telegram_id: int, network: str, state: dict, strategy: str) -> dict | None:
    """The retriable half of Stop / /stop_all for a run that is no longer
    running: retry the recorded pending cleanups on ``network``; with none
    recorded, fall back to the product-scoped sweep of the saved run
    (STOP-NOT-RETRIABLE). ``None`` = nothing scoped to sweep."""
    try:
        results = retry_pending_cleanups(telegram_id, network)
    except Exception:  # policy: degrade-ok(unreadable record list -> the saved run's own sweep below; the network switch fails closed on it)
        logger.warning("stop retry: pending cleanups unreadable user=%s network=%s", telegram_id, network, exc_info=True)
        results = []
    if results:
        errors = [f"{r['strategy']} {r['product']}: {r['error']}" for r in results if not r["ok"]]
        return {
            "success": not errors,
            "cancelled_orders": sum(int(r["cancelled_orders"]) for r in results),
            "error": "; ".join(errors) or None,
            "positions_unconfirmed": [
                f"{_strategy_display_name(r['strategy'])} {r['product']}"
                + (f" (wallet {_short_wallet(r['other_wallet'])})" if r["other_wallet"] else "")
                for r in results if r["flatten_unconfirmed"]
            ],
        }
    return _cancel_leftover_resting_orders(telegram_id, network, state, strategy)


_LEFT_OPEN_TEXT = (
    "ℹ️ Your {side} {size} {product} position on {network} was not opened by {strategy}, so it was "
    "left open. All resting orders on this market were cancelled, including your own take-profit "
    "or stop orders: place them again if you need them."
)


_LEFT_UNSURE_TEXT = (
    "⚠️ A {side} {size} {product} position on {network} is still open. It could not be confirmed that "
    "{strategy} opened it, so it was not closed. All resting orders on this market were cancelled. "
    "Check it in Portfolio and close it there if you do not want it."
)


def _left_open_text(close_res: dict) -> str:
    return _LEFT_UNSURE_TEXT if close_res.get("left_unsure") else _LEFT_OPEN_TEXT


def _left_open_fmt(close_res: dict, network: str, state: dict) -> dict | None:
    """Fields of ``_left_open_text`` when a stop left a position open that is not proven
    to be the run's."""
    left = float(close_res.get("left_open") or 0.0) if isinstance(close_res, dict) else 0.0
    if not left:
        return None
    return {
        "side": "LONG" if left > 0 else "SHORT", "size": f"{abs(left):g}", "network": network,
        "product": f"{str(state.get('product') or '').upper().removesuffix('-PERP')}-PERP",
        "strategy": _strategy_display_name(str(state.get("strategy") or "")),
    }


_LEFT_ORDERS_TEXT = (
    "ℹ️ {count} resting {product} order(s) on {network} were not placed by {strategy}, so they were "
    "left in place. Check Orders if you want to cancel them."
)


def _left_orders_fmt(close_res: dict, network: str, state: dict) -> dict | None:
    """Fields of ``_LEFT_ORDERS_TEXT`` when a Volume stop left the user's own orders."""
    count = int(close_res.get("orders_left") or 0) if close_res.get("success") else 0
    if not count:
        return None
    return {
        "count": count, "network": network, "product": str(state.get("product") or "").upper(),
        "strategy": _strategy_display_name(str(state.get("strategy") or "")),
    }


def _position_unconfirmed_note(labels: list[str]) -> str:
    if not labels:
        return ""
    return _user_text(
        "The position of {runs} may still be open: its last stop could not confirm the close. "
        "Check your positions and use Close-All if needed.",
        runs=", ".join(labels),
    )


async def _sweep_session_triggers_async(
    client, network: str, state: dict, *, keep_protective: bool = False,
) -> bool:
    """Cancel the run's own venue triggers after a session-end FLATTEN (rail
    SL/TP, duration cap, stale session): the position is gone, so the run's
    protective stop and any leftover entry rung are stale. ``keep_protective``
    when the position may still be open: its reduce-only stop is all it has left.
    Best-effort; returns whether the sweep is CONFIRMED (the caller keeps the stop
    retriable if not)."""
    try:
        from src.nadobro.strategy.venue_triggers import cancel_session_trigger_orders_for_state
        res = await cancel_session_trigger_orders_for_state(
            client, network, state, keep_protective=keep_protective,
        )
        if not res.get("success"):
            logger.warning(
                "session end: venue trigger sweep not confirmed user=? strategy=%s: %s",
                state.get("strategy"), res.get("error"),
            )
            return False
        return True
    except Exception:  # noqa: BLE001 - best-effort; reported as unconfirmed
        logger.debug("session end: venue trigger sweep failed", exc_info=True)
        return False


async def _end_session_stop(pending, close_res, triggers_ok: bool, state: dict) -> None:
    """Close out an automatic session stop's pending-cleanup record: deleted when
    the flatten/cancel and the trigger sweep are confirmed, otherwise kept for
    Stop / /stop_all / the network switch to retry (cancel-only)."""
    close_ok = isinstance(close_res, dict) and bool(close_res.get("success"))
    await run_blocking_db(
        pending_cleanup.end, pending,
        ok=bool(close_ok and triggers_ok),
        error=(None if close_ok else str((close_res or {}).get("error") or "cleanup failed"))
        or "venue triggers not confirmed cancelled",
        flatten_unconfirmed=not close_ok, stale_stop=state.get("_venue_stop"),
    )


async def _clear_stopped_run_triggers(client, network: str, state: dict, *, flat: bool) -> bool:
    """Venue triggers after a session stop. Flat: every one of the run's triggers
    is stale. Not flat (or unknown): the reduce-only stops stay armed and only the
    entry rungs, which could open MORE, are cancelled."""
    if _normalize_strategy_id(str(state.get("strategy") or "")) not in ("grid", "rgrid", "dgrid", "mid"):
        return True
    if not flat:
        return await _sweep_session_triggers_async(client, network, state, keep_protective=True)
    try:
        from src.nadobro.strategy.venue_stop import cancel_session_venue_stop
        stop_gone = await cancel_session_venue_stop(client, state)
    except Exception:  # noqa: BLE001 - the sweep below still runs
        logger.warning("venue stop cancel on session stop failed", exc_info=True)
        stop_gone = False
    return await _sweep_session_triggers_async(client, network, state) and stop_gone


async def _stop_session(
    telegram_id: int, network: str, state: dict, strategy: str, *, reason: str, close, report,
    client=None, finalize: bool = True, finalize_after_close: bool = False, facts: dict | None = None,
) -> None:
    """Stop ONE run from inside its own cycle: claim it, stop the engine, close,
    tell the user. ``close`` is a no-arg callable returning an awaitable close
    result (None: nothing to close). The user gets the result screen (``run_endings``);
    ``facts`` are fields of its ``RunEnding``, and ``report(close_res)`` sends the short
    notice instead when that screen cannot be sent.

    Runs as a protected task: the calling cycle may time out or be cancelled by a
    shutdown while it works. Each step is bounded, a step that fails or hangs never
    skips the next one, and the user is always told."""
    task = _spawn_stop_task(telegram_id, network, _stop_session_steps(
        telegram_id, network, state, strategy, reason=reason, close=close, report=report,
        client=client, finalize=finalize, finalize_after_close=finalize_after_close, facts=facts or {},
    ))
    await asyncio.shield(task)


async def _stop_session_steps(
    telegram_id: int, network: str, state: dict, strategy: str, *, reason: str, close, report,
    client, finalize: bool, finalize_after_close: bool, facts: dict,
) -> None:
    if not await _claim_run_stop(telegram_id, network, state):
        await _settle_stopped_cycle(telegram_id, network, state, strategy, client)
        return
    if finalize and not finalize_after_close:
        await run_blocking_db(_finalize_session, state, stop_reason=reason)
    pending = await run_blocking_db(pending_cleanup.begin, telegram_id, network, state, reason)
    # Stop the engine controller FIRST so its resting maker orders are cancelled
    # before we flatten - otherwise the close races the still-live controller and
    # leaves "1 open orders remain".
    try:
        from src.nadobro.strategy import engine_runtime as _er_stop
        if strategy in _er_stop.ENGINE_MAPPED_STRATEGIES:
            await _stop_step(
                telegram_id, network, _er_stop.RUNTIME.stop(telegram_id, network, strategy),
                _SESSION_ENGINE_STOP_SECONDS,
            )
    except Exception:  # noqa: BLE001 - the close below is the backstop
        logger.warning("engine stop before %s close failed user=%s", reason, telegram_id, exc_info=True)
    if close is None:
        close_res: dict = {"success": True, "skipped": True}
    else:
        try:
            close_res = await _stop_step(telegram_id, network, close(), _SESSION_CLOSE_SECONDS)
            if not isinstance(close_res, dict):
                close_res = {"success": False, "error": "the close returned no result"}
        except Exception as exc:  # noqa: BLE001 - an unreadable or unfinished close is NOT closed
            close_res = {"success": False, "error": _error_text(exc)}
    closed = bool(close_res.get("success"))
    if not closed:
        logger.warning(
            "session %s close failed user=%s network=%s strategy=%s: %s",
            reason, telegram_id, network, strategy, close_res.get("error", "unknown"),
        )
    if finalize and finalize_after_close:
        await run_blocking_db(_finalize_session, state, stop_reason=reason)
    # The message says that the orders are cancelled, so it waits for the trigger sweep.
    try:
        triggers_ok = await _stop_step(
            telegram_id, network, _clear_stopped_run_triggers(client, network, state, flat=closed),
            _SESSION_ENGINE_STOP_SECONDS)
    except Exception:  # noqa: BLE001 - not confirmed; the record below keeps it retriable
        logger.warning("session %s trigger sweep failed user=%s", reason, telegram_id, exc_info=True)
        triggers_ok = False
    try:
        await _end_session_stop(pending, close_res, triggers_ok, state)
    except Exception:  # noqa: BLE001 - the user is told all the same
        logger.warning("session %s stop not recorded user=%s", reason, telegram_id, exc_info=True)

    async def _notice() -> None:
        await report(close_res)
        left_open = _left_open_fmt(close_res, network, state)
        if left_open:
            await _notify(telegram_id, _left_open_text(close_res), **left_open)
        left_orders = _left_orders_fmt(close_res, network, state)
        if left_orders:
            await _notify(telegram_id, _LEFT_ORDERS_TEXT, **left_orders)

    try:
        await run_endings.tell(run_endings.RunEnding(**{
            **_ending_facts(telegram_id, network, state, reason, close_res), "closed": closed and triggers_ok,
            **facts}), _notice)
    except Exception:  # noqa: BLE001 - the stop itself is done and recorded
        logger.warning("session %s report failed user=%s", reason, telegram_id, exc_info=True)


def _ending_facts(telegram_id: int, network: str, state: dict, reason: str, close_res: dict) -> dict:
    """What the state and the close say about a run that has just ended (``RunEnding``)."""
    closed_size = close_res.get("cancelled", close_res.get("closed_base"))
    return {
        "user_id": telegram_id, "network": network, "run": int(state.get("strategy_session_id") or 0),
        "reason": reason, "held": None if closed_size is None else float(closed_size or 0.0) > 0,
        **_left_to_user(close_res),
    }


def _left_to_user(close_res: dict) -> dict:
    """The position and orders that are not the run's, which a confirmed close left as they were."""
    if not close_res.get("success"):
        return {"left_open": 0.0, "orders_left": 0}
    return {"left_open": float(close_res.get("left_open") or 0.0), "orders_left": int(close_res.get("orders_left") or 0)}


def _limit_facts(sl_pct: float, tp_pct: float, margin: float, pnl: float, **more) -> dict:
    """The user's two limits in dollars and the result they were judged on (``RunEnding``)."""
    return {"result": pnl, "stop_loss": margin * sl_pct / 100.0 if sl_pct > 0 else None,
            "take_profit": margin * tp_pct / 100.0 if tp_pct > 0 else None, **more}


async def _settle_stopped_cycle(
    telegram_id: int, network: str, state: dict, strategy: str, client,
) -> None:
    """A cycle found that its run was stopped while it worked. Stop has already
    cancelled and closed; whatever this cycle put on the venue AFTER that is
    unowned, so cancel it. A position is only reported, never closed: by now it
    may be one the user opened. Delta Neutral and Volume are the exception: what
    they hold is known from the run's own fills, so that much is closed. A newer
    run is never touched.

    Always runs inside ``_spawn_stop_task`` (which refuses a Start meanwhile)."""
    from src.nadobro.strategy import engine_runtime as er

    deadline = time.monotonic() + _SETTLE_WAIT_SECONDS
    while _stops_running(telegram_id, network) > 1 or telegram_id in _starts_in_progress:
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.1)
    current = await _load_state_async(telegram_id, network)
    product = str(state.get("product") or "").upper()
    newer = current if current.get("running") else {}
    if newer and str(newer.get("strategy") or "") == strategy:
        return                      # it owns the engine slot
    if er.RUNTIME.has_local_active(telegram_id, network, strategy):
        try:
            await _stop_step(
                telegram_id, network, er.RUNTIME.stop(telegram_id, network, strategy),
                _SESSION_ENGINE_STOP_SECONDS,
            )
        except Exception:  # noqa: BLE001 - the sweep below reports what is left
            logger.warning("late engine stop failed user=%s strategy=%s", telegram_id, strategy, exc_info=True)
    own_fills = strategy in ("vol", "dn")
    if not own_fills and newer and str(newer.get("product") or "").upper() == product:
        return                      # its orders rest on the same book
    errors: list[str] = []
    position: float | None = 0.0
    if await run_blocking_db(_is_other_wallet, telegram_id, state.get("wallet_address")):
        errors.append(_other_wallet_error(state))
        position = None
    elif own_fills:
        try:
            res = await run_blocking(cleanup_after_late_cycle, telegram_id, network, state)
        except Exception as exc:  # noqa: BLE001 - an unfinished close is recorded and reported below
            res = {"success": False, "error": _error_text(exc)}
        if not res.get("success"):
            errors.append(str(res.get("error") or res.get("errors") or "cleanup failed"))
            position = None
    elif strategy in ("grid", "rgrid", "dgrid", "mid"):
        pids = pending_cleanup.product_ids_for(strategy, product, network)
        swept = await run_blocking_sdk(cancel_orders_on_products, telegram_id, network, pids)
        if not swept.get("success"):
            errors.append(str(swept.get("error") or "orders not confirmed cancelled"))
        if pids:
            if client is None:
                client = await run_blocking_sdk(get_user_nado_client, telegram_id, network)
            position = await run_blocking_sdk(_active_position_size_for_product, client, pids[0])
            if position is None:
                errors.append("the position could not be read")
            if not await _clear_stopped_run_triggers(client, network, state, flat=position == 0.0):
                errors.append("venue triggers not confirmed cancelled")
    label = _strategy_display_name(strategy)
    if errors:
        await run_blocking_db(
            pending_cleanup.record_failed, telegram_id, network, state, "stopped_during_cycle",
            "; ".join(errors), flatten_unconfirmed=position != 0.0, stale_stop=state.get("_venue_stop"),
        )
        await _notify(
            telegram_id,
            "⚠️ {strategy} on {product} ({network}) was stopped, but what it was still doing could not "
            "be confirmed cancelled or closed. Tap Stop to retry, and check your positions.",
            strategy=label, product=product, network=network,
        )
    elif position:
        await _notify(
            telegram_id,
            "⚠️ {strategy} was stopped, but a {product} position is open on {network}. "
            "It was left as it is - close it if you did not open it yourself.",
            strategy=label, product=product, network=network,
        )


def _sweep_bot_trigger_orders_sync(
    telegram_id: int, network: str, state: dict, product_id: int, *, keep_protective: bool = False,
    cancel_stale_stop: bool = False,
) -> dict | None:
    """Run the venue trigger sweep from a SYNC stop path. Returns the sweep result,
    or ``None`` when the client is unavailable / the strategy owns no triggers.
    (Every caller pairs it with a resting-order cancel that needs the same client
    and fails loud without one, so ``None`` here never confirms a stop on its own.)
    ``keep_protective``: the position is being left open — keep the run's and the
    rail's reduce-only stops; otherwise (flat) cancel them too. ``cancel_stale_stop``
    cancels exactly the rail stop recorded in ``state`` even so: a retry, after the
    run's own position was confirmed closed."""
    strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
    if strategy not in ("grid", "rgrid", "dgrid", "mid") or int(product_id or 0) <= 0:
        return None
    try:
        from src.nadobro.strategy.venue_triggers import cancel_session_trigger_orders_for_state
        from src.nadobro.trading.trade_service import get_user_nado_client

        client = get_user_nado_client(telegram_id, network=network)
    except Exception:  # noqa: BLE001
        return None
    if client is None:
        return None
    box: dict = {}

    async def _go():
        box["res"] = await cancel_session_trigger_orders_for_state(
            client, network, state, keep_protective=keep_protective,
        )
        if keep_protective and not cancel_stale_stop:
            return
        # The rail's OWN reduce-only venue stop (strategy/venue_stop.py) is only
        # intent-linked best-effort, so the sweep above can miss it — cancel it through
        # its tracker here so a manual Stop leaves no reduce-only trigger behind that
        # could clip the user's next position on this product (SL/TP trace
        # 2026-09-16; it used to linger until the NEXT run's first reconcile).
        try:
            from src.nadobro.strategy.venue_stop import cancel_session_venue_stop
            stop_gone = await cancel_session_venue_stop(
                client, state, product_id=int(product_id), reconcile=not keep_protective,
            )
        except Exception:  # noqa: BLE001 - reported as unconfirmed, kept for a retry
            logger.warning("stop: venue stop cancel failed", exc_info=True)
            stop_gone = False
        if not stop_gone and box["res"].get("success"):
            box["res"] = dict(box["res"], success=False, error="protective venue stop not confirmed cancelled")

    ok, err = _run_engine_stop_sync(_go, user_id=telegram_id, network=network, strategy=strategy)
    if not ok:
        return {"success": False, "cancelled": 0, "error": err or "sweep failed"}
    return box.get("res") or {"success": False, "cancelled": 0, "error": "sweep did not run"}


def _stop_running_strategy(
    telegram_id: int, network: str, state: dict, *, stop_reason: str, cancel_orders: bool = True,
) -> dict:
    """:func:`_stop_running_strategy_steps`, marked as a stop in progress so a new
    Start cannot put orders on a book that is still being cleared."""
    with _stop_in_progress(telegram_id, network):
        return _stop_running_strategy_steps(
            telegram_id, network, state, stop_reason=stop_reason, cancel_orders=cancel_orders,
        )


def _stop_running_strategy_steps(
    telegram_id: int, network: str, state: dict, *, stop_reason: str, cancel_orders: bool = True,
) -> dict:
    """Stop ONE running strategy on ``network`` with the Stop button's full
    semantics — the single implementation behind Stop, /stop_all and the network
    switch (the switch used to run a weaker copy that skipped the scheduler
    unregister and the venue trigger sweep, and only logged its failures).

    Callers hold no lock: a cycle can be working while this runs. Its saves are
    conditional (``_save_state_if_live``), so it cannot undo the stop.

    The stop is recorded as a pending cleanup (``strategy/pending_cleanup``) and
    ``running`` is cleared BEFORE its venue half runs, so no further cycle
    re-places orders — task / scheduler registration, engine stop,
    flatten + order cancel, the run's trigger sweep — and the record is deleted
    only once all of it is confirmed. A crash or an unconfirmed venue half leaves
    it pending for Stop / /stop_all / the network switch to retry.
    Returns ``{"engine_ok", "engine_error", "cleanup_ok", "cleanup_error",
    "triggers_ok", "left_open_note", "left_orders_note", "left_open", "orders_left"}``, the
    last two being the user's own position and orders on that market."""
    pending = pending_cleanup.begin(telegram_id, network, state, stop_reason) if cancel_orders else None
    state["running"] = False
    _save_state(telegram_id, network, state)
    _finalize_session(state, stop_reason=stop_reason)

    tk = _task_key(telegram_id, network)
    task = _tasks.pop(tk, None)
    if task:
        task.cancel()
    try:
        from src.nadobro.core.feature_flags import strategy_scheduler_enabled
        from src.nadobro.strategy.strategy_scheduler import get_scheduler

        if strategy_scheduler_enabled():
            get_scheduler().unregister(telegram_id, network)
    except Exception as e:
        logger.warning(
            "scheduler unregister failed for user %s on %s — stopped session may keep ticking: %s",
            telegram_id, network, e,
        )

    engine_ok, engine_error = _stop_engine_runtime_for_state(telegram_id, network, state)

    cleanup_ok, cleanup_error = True, None
    triggers_ok, left_open_note, left_orders_note = True, "", ""
    close_res: dict = {}
    if cancel_orders and _is_other_wallet(telegram_id, state.get("wallet_address")):
        cleanup_ok, cleanup_error = False, _other_wallet_error(state)
    elif cancel_orders:
        try:
            close_res = cleanup_strategy_positions(telegram_id, network, state)
        except Exception as e:  # an unreadable position book (DENIED-vs-EMPTY) is a failed cleanup, retriable
            close_res = {"success": False, "error": str(e)}
        # VENUE TRIGGERS (2026-09-16): the controller's on_stop cancelled its entry
        # rungs but LEFT its protective stop armed. Now that the flatten has run,
        # sweep the run's triggers: once FLAT every stop is stale (the run's and the
        # rail's) and is cancelled too; if the flatten FAILED the position is still
        # open, so the protective stops are kept and only leftover entry rungs go.
        # Precise (bot-owned digests only) and best-effort.
        if _normalize_strategy_id(str(state.get("strategy") or "")) in ("grid", "rgrid", "dgrid", "mid"):
            try:
                _product = str(state.get("product") or "").strip()
                _pid = get_product_id(_product, network=network) if (_product and _product.upper() != "MULTI") else None
                _sweep = (
                    _sweep_bot_trigger_orders_sync(
                        telegram_id, network, state, int(_pid),
                        keep_protective=not bool(close_res.get("success")),
                    ) if _pid else None
                )
                if _sweep is not None and not _sweep.get("success"):
                    # An armed entry rung is NOT reduce-only — it can still open a
                    # position — so an unconfirmed sweep leaves the stop retriable.
                    triggers_ok = False
                    logger.warning(
                        "stop: venue trigger sweep not confirmed user=%s strategy=%s: %s",
                        telegram_id, state.get("strategy"), _sweep.get("error"),
                    )
            except Exception:  # noqa: BLE001 - never block the stop on the sweep; it stays retriable
                triggers_ok = False
                logger.warning("stop: venue trigger sweep failed user=%s", telegram_id, exc_info=True)
        cleanup_ok = bool(close_res.get("success"))
        cleanup_error = None if cleanup_ok else str(close_res.get("error") or "unknown")
        left_open = _left_open_fmt(close_res, network, state)
        left_open_note = _user_text(_left_open_text(close_res), **left_open) if left_open else ""
        left_orders = _left_orders_fmt(close_res, network, state)
        left_orders_note = _user_text(_LEFT_ORDERS_TEXT, **left_orders) if left_orders else ""

    pending_cleanup.end(
        pending,
        ok=bool(engine_ok and cleanup_ok and triggers_ok),
        error=cleanup_error or (f"engine cleanup failed: {engine_error}" if not engine_ok else None)
        or "venue triggers not confirmed cancelled",
        flatten_unconfirmed=not cleanup_ok, stale_stop=state.get("_venue_stop"),
    )
    return {
        "engine_ok": engine_ok,
        "engine_error": engine_error,
        "cleanup_ok": cleanup_ok,
        "cleanup_error": cleanup_error,
        "triggers_ok": triggers_ok,
        "left_open_note": left_open_note,
        "left_orders_note": left_orders_note,
        **_left_to_user(close_res),
    }


def stop_user_bot(
    telegram_id: int, cancel_orders: bool = True, *, network: str | None = None, run: int | None = None,
) -> run_endings.StopAnswer:
    """Stop the user's bot: ``(ok, text)`` with the facts beside it (``StopAnswer``).
    ``network``: the one the user is on when it is left out. ``run``: stop only this
    ``strategy_sessions`` id; while another run is on, nothing at all is done."""
    answer = run_endings.StopAnswer
    if network is None:
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
    state = _load_state(telegram_id, network)
    session = int(state.get("strategy_session_id") or 0)
    if run is not None and state.get("running") and session != int(run):
        return answer(False, "Another strategy is running now. Nothing was stopped.", other_run=True)
    if not state.get("running"):
        # STOP-NOT-RETRIABLE (prod 2026-09-04): a prior stop may have cleared
        # ``running`` while its venue cancel failed (rate-limited), leaving orders
        # resting. Re-attempt a precisely-scoped cancel-only sweep so a repeat Stop
        # clears them instead of a silent "No running strategy bot found" no-op over
        # live orders. The helper returns None when it cannot scope safely (non
        # single-perp strategy, or unresolvable product) — then fall through unchanged.
        strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
        if cancel_orders:
            try:
                res = _retry_stop_leftovers(telegram_id, network, state, strategy)
            except Exception as exc:  # policy: degrade-ok(surfaced to the user as a stop-retry-failed message)
                return answer(False, f"Stop retry failed: {exc}")
            if res is not None:
                note = _position_unconfirmed_note(res.get("positions_unconfirmed") or [])
                if not res.get("success"):
                    return answer(False, (
                        "Nothing was actively running, but leftover resting orders could not be "
                        "confirmed cancelled — the venue may be rate-limited. Try again in a moment, "
                        f"or check Orders/Positions. ({res.get('error', 'unknown')})"
                        + (f"\n{note}" if note else "")
                    ))
                n = int(res.get("cancelled_orders") or 0)
                if n > 0:
                    return answer(True, (
                        f"No active loop was running — cancelled {n} leftover resting order(s) from a "
                        "previous stop. " + (note or "Any open position is untouched; use Close-All to flatten it.")
                    ))
                if note:
                    return answer(False, note)
        return answer(False, "No running strategy bot found.")

    res = _stop_running_strategy(telegram_id, network, state, stop_reason="user_stop", cancel_orders=cancel_orders)
    facts = {"run": session, "left_open": res["left_open"], "orders_left": res["orders_left"]}
    if cancel_orders:      # without it nothing was closed or cancelled
        facts |= {"closed": True if res["cleanup_ok"] else None, "size_left": 0.0 if res["cleanup_ok"] else None,
                  "cancelled": True if res["cleanup_ok"] and res["engine_ok"] and res["triggers_ok"] else None}
    if not res["cleanup_ok"]:
        return answer(False, f"Strategy loop stopped, but cleanup failed: {res['cleanup_error']}", **facts)
    if not res["engine_ok"]:
        return answer(
            False, f"Strategy loop stopped, but engine cleanup failed: {res['engine_error'] or 'unknown'}", **facts)
    if not res["triggers_ok"]:
        return answer(False, (
            "Strategy loop stopped, but its venue trigger orders could not be confirmed "
            "cancelled — tap Stop again to retry."
        ), **facts)

    parts = [
        "Strategy bot stopped. Open orders cancellation requested.",
        str(res.get("left_open_note") or ""),
        str(res.get("left_orders_note") or ""),
        _session_fee_truth_summary(state),
    ]
    return answer(True, "\n".join(p for p in parts if p), **facts)


def close_ended_dn_run(telegram_id: int, network: str, run: int) -> dict:
    """Close what a finished Delta Neutral run still holds, on both sides and no more than its
    own fills say: the close of its stop, once more. Refused while any bot runs on ``network``,
    and unless the run is known to be of the wallet that is linked now. Blocking."""
    with _stop_in_progress(telegram_id, network):
        state = _load_state(telegram_id, network)
        wallets = [state.get("wallet_address")] if int(state.get("strategy_session_id") or 0) == int(run) else []
        wallets += [entry.get("wallet_address") for _key, entry in pending_cleanup.list_entries(telegram_id, network)
                    if str(entry.get("run_id") or "") == str(int(run))]
        wallet = next((w for w in wallets if w), None)
        from src.nadobro.models.database import get_strategy_session_by_id

        session = get_strategy_session_by_id(int(run), user_id=telegram_id, network=network) or {}
        if state.get("running") or session.get("status") == "running":
            return {"success": False, "error": "a bot is running"}
        if normalize_strategy_id(str(session.get("strategy") or "")) != "dn":
            return {"success": False, "error": "not a Delta Neutral run"}
        if not wallet or _is_other_wallet(telegram_id, wallet):
            return {"success": False, "error": "the wallet of this run is not the linked one"}
        return cleanup_strategy_positions(telegram_id, network, {
            "strategy": "dn", "product": session.get("product_name"), "strategy_session_id": int(run)})


def _session_fee_truth_summary(state: dict) -> str:
    """One-line gross/fees/funding -> net decomposition for the ended session.

    The nine-run grid post-mortem lesson: judge by net-of-fees PnL, never by
    volume — volume is a cost. Surfacing the split at every stop makes fee
    drag impossible to miss.
    """
    session_id = state.get("strategy_session_id")
    if not session_id:
        return ""
    try:
        from src.nadobro.db import query_one

        row = query_one(
            "SELECT realized_pnl, total_fees_paid, total_funding_paid, total_volume_usd "
            "FROM strategy_sessions WHERE id = %s",
            (int(session_id),),
        )
    except Exception:  # policy: degrade-ok(summary is informational)
        return ""
    if not row:
        return ""
    gross = float(row.get("realized_pnl") or 0.0)
    fees = abs(float(row.get("total_fees_paid") or 0.0))
    funding = float(row.get("total_funding_paid") or 0.0)
    volume = float(row.get("total_volume_usd") or 0.0)
    net = gross - fees - funding
    funding_part = f" − funding ${funding:,.2f}" if funding > 0 else (
        f" + funding ${abs(funding):,.2f}" if funding < 0 else ""
    )
    return (
        f"Session result: gross {'+' if gross >= 0 else '-'}${abs(gross):,.2f}"
        f" − fees ${fees:,.2f}{funding_part}"
        f" = net {'+' if net >= 0 else '-'}${abs(net):,.2f}\n"
        f"Volume ${volume:,.0f} (volume is a cost — fees scale with it)"
    )


def stop_all_user_bots(telegram_id: int, cancel_orders: bool = True) -> tuple[bool, str]:
    stopped = 0
    residual_cancelled = 0
    residual_errors: list[str] = []
    unconfirmed: list[str] = []
    close_errors: list[str] = []
    stop_errors: list[str] = []
    left_open_notes: list[str] = []
    rows = query_all(
        "SELECT key, value FROM bot_state WHERE key LIKE %s",
        (f"{STATE_PREFIX}{telegram_id}:%",),
    )
    for row in rows:
        try:
            key = row.get("key", "")
            user_network = key.replace(STATE_PREFIX, "")
            user_id_str, network = user_network.split(":", 1)
            if int(user_id_str) != int(telegram_id):
                continue
            state = json.loads(row.get("value") or "{}")
            _migrate_state_strategy(state)
            if not state.get("running"):
                # STOP-NOT-RETRIABLE (prod 2026-09-04): a prior stop may have cleared
                # `running` while its venue cancel failed (rate-limited), leaving orders
                # resting. Re-attempt a cancel-only sweep so /stop_all is retriable and
                # reports the truth instead of "No running strategy bot found". Positions
                # are left for the user to close explicitly.
                strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
                if cancel_orders:
                    try:
                        res = _retry_stop_leftovers(telegram_id, network, state, strategy)
                        if res is None:
                            pass  # not safely scopeable (vol/dn/unresolvable) — skip, don't cancel network-wide
                        else:
                            unconfirmed.extend(res.get("positions_unconfirmed") or [])
                            if res.get("success"):
                                residual_cancelled += int(res.get("cancelled_orders") or 0)
                            else:
                                residual_errors.append(f"{network}/{strategy}: {res.get('error', 'cancel failed')}")
                    except Exception as exc:  # policy: degrade-ok(recorded per-row; one row's cleanup must not block the rest)
                        residual_errors.append(f"{network}/{strategy}: {exc}")
                continue
            res = _stop_running_strategy(
                telegram_id, network, state, stop_reason="user_stop_all", cancel_orders=cancel_orders,
            )
            if not res["engine_ok"]:
                close_errors.append(f"{network}: engine cleanup failed: {res['engine_error'] or 'unknown'}")
            if not res["cleanup_ok"]:
                close_errors.append(f"{network}: {res['cleanup_error']}")
            if not res["triggers_ok"]:
                close_errors.append(f"{network}: venue trigger orders not confirmed cancelled")
            left_open_notes += [str(res[k]) for k in ("left_open_note", "left_orders_note") if res.get(k)]
            stopped += 1
        except Exception as exc:
            key = str(row.get("key", ""))
            logger.warning("stop_all_user_bots failed for key=%s user=%s: %s", key, telegram_id, exc, exc_info=True)
            stop_errors.append(f"{key or 'unknown'}: {exc}")
            continue
    note = _position_unconfirmed_note(unconfirmed)
    if stopped > 0:
        all_errors = [*close_errors, *stop_errors, *residual_errors, *([note] if note else [])]
        cleanup_note = ""
        if cancel_orders and not all_errors:
            cleanup_note = (
                " Open resting orders were cancelled and positions closed on Nado per stopped strategy "
                "(same behavior as single-bot stop)."
            )
        cleanup_note = "\n".join([cleanup_note, *left_open_notes])
        if all_errors:
            return True, (
                f"Stopped {stopped} running strategy loop(s). Some stop/cleanup actions failed: "
                f"{'; '.join(all_errors)}{cleanup_note}"
            )
        return True, f"Stopped {stopped} running strategy loop(s).{cleanup_note}"
    if stop_errors:
        return False, f"No strategy bot was fully stopped. Errors: {'; '.join(stop_errors)}"
    if residual_cancelled > 0 or residual_errors or note:
        parts: list[str] = []
        if residual_cancelled > 0:
            parts.append(
                f"No active loop was running — cancelled {residual_cancelled} leftover resting "
                "order(s) from a previous stop. Any open position is untouched; use Close-All to flatten it."
            )
        else:
            parts.append("No active loop was running.")
        if residual_errors:
            parts.append(
                "Some leftover orders could not be confirmed cancelled — the venue may be rate-limited. "
                "Try again in a moment, or check Orders/Positions: " + "; ".join(residual_errors[:4])
            )
        if note:
            parts.append(note)
        return (not residual_errors and not note), " ".join(parts)
    return False, "No running strategy bot found."


def stop_all_automation_for_user(telegram_id: int) -> tuple[bool, str]:
    """Stop strategy loops (with Nado cleanup) and halt active copy mirrors."""
    ok_bot, msg_bot = stop_all_user_bots(telegram_id, cancel_orders=True)
    from src.nadobro.trading.copy_service import stop_all_copies

    ok_copy, msg_copy = stop_all_copies(telegram_id)
    parts = [msg_bot]
    no_active_copies = not ok_copy and msg_copy.strip() == "No active copy mirrors."
    copy_stop_failed = not ok_copy and not no_active_copies
    if ok_copy or copy_stop_failed:
        parts.append(msg_copy)
    combined = " ".join(parts)
    overall_ok = bool(ok_bot or ok_copy)
    if copy_stop_failed:
        # A strategy loop may have stopped successfully, but /stop_all is not
        # complete while a copy mirror is still retrying failed closes.
        overall_ok = False
    return overall_ok, combined


def get_user_bot_state(telegram_id: int, network: str | None = None) -> dict:
    """Public accessor for the persisted strategy state dict.

    Used by the Phase 3 /mm_status and /mm_fills handlers so they can read
    long-lived counters (mm_session_notional_done_usd, grid_*_fills, etc.)
    without going through the full status enrichment pipeline.
    """
    if not network:
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
    return _load_state(telegram_id, network)


def get_user_bot_status(telegram_id: int) -> dict:
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    state = _load_state(telegram_id, network)
    global_pause_active = bool(is_trading_paused())
    last_run = _safe_last_run_ts(state.get("last_run_ts"))
    # Option 1: show the countdown against the effective cadence (fast for
    # rgrid/mid) so the status card matches when the next cycle actually runs.
    interval = effective_interval_seconds(
        str(state.get("strategy") or "").lower().strip(),
        int(state.get("interval_seconds") or 60),
    )
    next_cycle_in = max(0, int(interval - (time.time() - last_run))) if last_run > 0 else 0
    other_running_networks: list[str] = []
    try:
        rows = query_all(
            "SELECT key, value FROM bot_state WHERE key LIKE %s",
            (f"{STATE_PREFIX}{telegram_id}:%",),
        )
        for row in rows:
            key = str(row.get("key", ""))
            key_part = key.replace(STATE_PREFIX, "")
            _, row_network = key_part.split(":", 1)
            if row_network == network:
                continue
            row_state = json.loads(row.get("value") or "{}")
            if row_state.get("running"):
                other_running_networks.append(row_network)
    except Exception:  # policy: degrade-ok(status display; cross-network list may be incomplete)
        pass

    running_sessions: list[dict] = []
    try:
        for row in get_running_strategy_sessions(telegram_id, network):
            running_sessions.append({
                "id": row.get("id"),
                "strategy": row.get("strategy"),
                "product_name": row.get("product_name"),
                "network": row.get("network"),
                "started_at": row.get("started_at"),
                "total_cycles": int(row.get("total_cycles") or 0),
            })
    except Exception:  # policy: degrade-ok(status display; session list may be incomplete)
        pass

    session_analytics = {"total_trades": 0}
    strategy_session_id = state.get("strategy_session_id")
    if strategy_session_id:
        try:
            session_analytics = get_trade_analytics(telegram_id, strategy_session_id=int(strategy_session_id))
        except Exception:
            session_analytics = {"total_trades": 0}

    # Live DN progress (cycles-completed + funding-earned) is written each tick
    # by the worker process into engine_controller_state; read it here so
    # /status reflects real progress, not just the configured cycle count.
    dn_progress: dict = {}
    engine_order_counts: dict = {}
    _strat_lc = str(state.get("strategy") or "").lower()
    try:
        from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES as _EMS
    except Exception:  # noqa: BLE001
        _EMS = ()
    if _strat_lc in _EMS:
        try:
            from src.nadobro.strategy.engine_runtime import deterministic_controller_id
            from src.nadobro.trading.engine_persistence import (
                get_controller_progress, count_engine_orders,
                resolve_running_session_id,
            )

            _cid = deterministic_controller_id(_strat_lc, telegram_id, network)
            # Real order counts from engine_executors — the engine cycle result
            # carries none, so the legacy order_observability stays 0 (Bug 3).
            # Scope to THIS run's session so prior runs of the same strategy
            # don't inflate the count (controller_id is stable across runs).
            _run_session_id = resolve_running_session_id(_strat_lc, telegram_id, network)
            engine_order_counts = count_engine_orders(_cid, _run_session_id)
            if _strat_lc == "dn":
                dn_progress = get_controller_progress(_cid) or {}
        except Exception:  # policy: degrade-ok(status display)
            dn_progress = {}
            engine_order_counts = {}

    try:
        from src.nadobro.strategy.strategy_fsm import infer_phase

        strategy_phase = infer_phase(state).to_dict()
    except Exception:
        strategy_phase = {"phase": "unknown", "detail": "", "recoverable": True, "allowed_actions": []}

    # Prefer the real per-order counts the worker accumulates into
    # order_observability (placed/filled/cancelled from the executors). Fall
    # back to the all-time engine_executors row count only when the worker
    # hasn't populated state yet (e.g. just after a restart).
    _state_obs = dict(state.get("order_observability") or {})
    if int(_state_obs.get("orders_placed") or 0) > 0:
        _order_obs = _state_obs
    else:
        _order_obs = {**_state_obs, **engine_order_counts}

    return {
        "network": network,
        "running": bool(state.get("running")),
        "global_pause_active": global_pause_active,
        "strategy": state.get("strategy"),
        "product": state.get("product"),
        "vol_market": state.get("vol_market") or ("spot" if str(state.get("strategy") or "").lower() == "vol" else "perp"),
        "notional_usd": state.get("notional_usd"),
        "cycle_notional_usd": state.get("cycle_notional_usd"),
        "spread_bp": state.get("spread_bp"),
        "tp_pct": state.get("tp_pct"),
        "sl_pct": state.get("sl_pct"),
        "interval_seconds": interval,
        "started_at": state.get("started_at"),
        "runs": state.get("runs", 0),
        "last_error": state.get("last_error"),
        "last_error_category": state.get("last_error_category") or "",
        "last_action": state.get("last_action"),
        "last_action_detail": state.get("last_action_detail"),
        "strategy_phase": strategy_phase,
        "last_run_ts": last_run,
        "next_cycle_in": next_cycle_in,
        "error_streak": int(state.get("error_streak") or 0),
        "pause_reason": state.get("mm_pause_reason") or "",
        "is_paused": bool(state.get("mm_paused")),
        # Quote-gate visibility (audit 2026-07-31, MID-GATE-STATUS-DEAD): the
        # worker persists these each engine cycle; without them here the
        # /status "Quoting: PAUSED (…)" line can never render.
        "mm_gate_verdict": str(state.get("mm_gate_verdict") or ""),
        "mm_gate_reason": str(state.get("mm_gate_reason") or ""),
        "mm_gate_since_ts": float(state.get("mm_gate_since_ts") or 0.0),
        "bro_state": state.get("bro_state"),
        "maker_fill_ratio": (state.get("mm_last_metrics") or {}).get("maker_fill_ratio"),
        "cancellation_ratio": (state.get("mm_last_metrics") or {}).get("cancellation_ratio"),
        "avg_quote_distance_bp": (state.get("mm_last_metrics") or {}).get("avg_quote_distance_bp"),
        "quote_refresh_rate": (state.get("mm_last_metrics") or {}).get("quote_refresh_rate"),
        "inventory_skew_usd": (state.get("mm_last_metrics") or {}).get("inventory_skew_usd"),
        "inventory_source": (state.get("mm_last_metrics") or {}).get("inventory_source") or state.get("mm_last_inventory_source"),
        "session_notional_done_usd": (state.get("mm_last_metrics") or {}).get("session_notional_done_usd"),
        "mid_execution_mode": (state.get("mm_engine_metrics") or {}).get("mid_execution_mode"),
        "inventory_state": (state.get("mm_engine_metrics") or {}).get("inventory_state"),
        "inventory_soft_limit_usd": (state.get("mm_engine_metrics") or {}).get("inventory_soft_limit_usd"),
        "inventory_hard_limit_usd": (state.get("mm_engine_metrics") or {}).get("inventory_hard_limit_usd"),
        "expected_budget_usd": (state.get("mm_engine_metrics") or {}).get("expected_budget_usd"),
        "expected_budget_used_usd": (state.get("mm_engine_metrics") or {}).get("expected_budget_used_usd"),
        "budget_stop_reason": (state.get("mm_engine_metrics") or {}).get("budget_stop_reason"),
        "worker_group": state.get("worker_group"),
        "worker_last_heartbeat": float(state.get("worker_last_heartbeat") or 0.0),
        "last_dispatch_ts": float(state.get("last_dispatch_ts") or 0.0),
        "last_cycle_ms": float(state.get("last_cycle_ms") or 0.0),
        "last_cycle_result": state.get("last_cycle_result") or "",
        "worker_pid": state.get("worker_pid"),
        "dn_last_funding_rate": state.get("dn_last_funding_rate"),
        "dn_unfavorable_count": state.get("dn_unfavorable_count"),
        "dn_mode": state.get("dn_mode") or state.get("funding_entry_mode"),
        # Engine-v2 DN settings (what the controller actually runs) so /status
        # matches the dashboard. Size = per-leg notional from fixed_margin_usd.
        "dn_size_usd": (
            state.get("fixed_margin_usd")
            if state.get("fixed_margin_usd") is not None
            else state.get("notional_usd")
        ),
        "dn_hold_seconds": state.get("dn_hold_seconds"),
        "dn_cycles": state.get("dn_cycles"),
        "dn_cycles_completed": dn_progress.get("cycles_completed"),
        "dn_funding_earned_usd": dn_progress.get("funding_earned_usd"),
        "dn_result": state.get("dn_result"),
        # Reverse GRID telemetry surface for runtime status.
        "rgrid_anchor_price": state.get("grid_anchor_price"),
        "rgrid_buy_exposure_price": state.get("grid_buy_exposure_price"),
        "rgrid_sell_exposure_price": state.get("grid_sell_exposure_price"),
        "rgrid_drift_from_anchor_pct": state.get("grid_drift_from_anchor_pct"),
        "rgrid_reset_active": bool(state.get("grid_reset_active")),
        "rgrid_reset_side": state.get("grid_reset_side"),
        "rgrid_last_cycle_pnl_usd": state.get("grid_last_cycle_pnl_usd"),
        # fill-anchored grid soft-reset levels (green = over-short rise trigger,
        # red = over-long fall trigger) for the order-monitor card.
        "grid_reset_up_price": float(state.get("grid_reset_up_price") or 0.0),
        "grid_reset_down_price": float(state.get("grid_reset_down_price") or 0.0),
        "grid_soft_reset_engaged": bool(state.get("grid_soft_reset_engaged")),
        "grid_net_base": float(state.get("grid_net_base") or 0.0),
        "rgrid_stop_loss_pct": state.get("rgrid_stop_loss_pct") or state.get("grid_stop_loss_pct") or state.get("sl_pct"),
        "rgrid_take_profit_pct": state.get("rgrid_take_profit_pct") or state.get("grid_take_profit_pct") or state.get("tp_pct"),
        "rgrid_reset_threshold_pct": state.get("rgrid_reset_threshold_pct") or state.get("grid_reset_threshold_pct"),
        "rgrid_reset_timeout_seconds": state.get("rgrid_reset_timeout_seconds") or state.get("grid_reset_timeout_seconds"),
        "rgrid_discretion": state.get("rgrid_discretion") or state.get("grid_discretion"),
        # Trigger Reverse Grid ladder telemetry (rgrid standalone; dgrid's trend
        # phase emits the same grid_* keys while its delegate runs).
        "rgrid_rungs_armed": int(state.get("grid_rungs_armed") or 0),
        "rgrid_rungs_per_side": int(state.get("grid_rungs_per_side") or 0),
        "rgrid_step_bp": float(state.get("grid_step_bp") or 0.0),
        "rgrid_stop_level": float(state.get("grid_stop_level") or 0.0),
        "rgrid_trail_armed": bool(state.get("grid_trail_armed")),
        "dgrid_venue_baseline": float(state.get("dgrid_venue_baseline") or 0.0),
        "dgrid_phase": state.get("dgrid_phase") or "",
        "dgrid_variance_ratio": float(state.get("dgrid_variance_ratio") or 0.0),
        "dgrid_realized_move_bp": float(state.get("dgrid_realized_move_bp") or 0.0),
        "dgrid_dynamic_spread_bp": float(state.get("dgrid_dynamic_spread_bp") or 0.0),
        "dgrid_reset_threshold_bp": float(state.get("dgrid_reset_threshold_bp") or 0.0),
        "dgrid_phase_changed": bool(state.get("dgrid_phase_changed")),
        "other_running_networks": other_running_networks,
        "strategy_session_id": strategy_session_id,
        "running_sessions": running_sessions,
        "order_observability": _order_obs,
        "session_trade_count": int(session_analytics.get("total_trades") or 0),
        "session_filled_trades": int(session_analytics.get("filled") or 0),
        "session_closed_trades": int(session_analytics.get("closed") or 0),
        "session_failed_trades": int(session_analytics.get("failed") or 0),
        "session_volume_usd": float(session_analytics.get("total_volume") or 0.0),
        "session_fees_usd": float(session_analytics.get("total_fees") or 0.0),
        "session_funding_usd": float(session_analytics.get("total_funding") or 0.0),
        "session_analytics_pnl_usd": float(session_analytics.get("total_pnl") or 0.0),
        "vol_order_attempts": int(state.get("vol_order_attempts") or 0),
        "vol_order_failures": int(state.get("vol_order_failures") or 0),
        "last_order_error": state.get("last_order_error") or "",
        "last_order_ts": float(state.get("last_order_ts") or 0.0),
        "target_volume_usd": float(state.get("target_volume_usd") or 0.0),
        "volume_done_usd": float(state.get("volume_done_usd") or 0.0),
        "volume_remaining_usd": float(state.get("volume_remaining_usd") or 0.0),
        "session_realized_pnl_usd": float(state.get("session_realized_pnl_usd") or 0.0),
        "vol_phase": state.get("vol_phase") or "",
        "vol_last_order_digest": state.get("vol_last_order_digest") or "",
        "vol_last_order_kind": state.get("vol_last_order_kind") or "",
        "vol_entry_digest": state.get("vol_entry_digest") or "",
        "vol_close_digest": state.get("vol_close_digest") or "",
        "vol_effective_margin_usd": float(state.get("vol_effective_margin_usd") or 0.0),
        "vol_closed_cycles": int(state.get("vol_closed_cycles") or 0),
        "vol_winning_cycles": int(state.get("vol_winning_cycles") or 0),
        "vol_losing_cycles": int(state.get("vol_losing_cycles") or 0),
        "vol_win_rate": float(state.get("vol_win_rate") or 0.0),
        "vol_avg_cycle_pnl_usd": float(state.get("vol_avg_cycle_pnl_usd") or 0.0),
        "runtime_diagnostics": get_runtime_diagnostics(),
    }


def get_runtime_diagnostics() -> dict:
    from src.nadobro.trading.execution_queue import get_queue_diagnostics
    from src.nadobro.runtime.runtime_supervisor import runtime_mode

    active_loops = len([t for t in _tasks.values() if not t.done()])
    pending_keys = len(_job_pending_payloads)
    pending_coalesced_ticks = sum(int(v or 0) for v in _job_coalesce_counts.values())
    return {
        "active_strategy_loops": active_loops,
        "tracked_job_locks": len(_job_locks),
        "pending_keys": pending_keys,
        "pending_coalesced_ticks": pending_coalesced_ticks,
        "queue": get_queue_diagnostics(),
        "stats": dict(_job_stats),
        "env": {
            "NADO_RUNTIME_MODE": runtime_mode(),
            "NADO_STRATEGY_WORKERS": (os.environ.get("NADO_STRATEGY_WORKERS") or "2").strip(),
            "NADO_STRATEGY_CYCLE_TIMEOUT_SECONDS": (os.environ.get("NADO_STRATEGY_CYCLE_TIMEOUT_SECONDS") or "180").strip(),
        },
    }


def stop_strategy_for_network_switch(telegram_id: int, network: str, state: dict) -> dict:
    """The strategy half of the fail-closed network switch
    (``strategy/network_switch.py``): stop the RUNNING run on the network being
    left with the Stop button's semantics (``_stop_running_strategy``). The
    runtime is single-active-network — Stop, /status and the cards only read the
    active network — so a run left behind would be stranded out of reach.

    Returns ``{"strategy", "product", "ok", "error", "left_open"}``; ``ok`` is True only when
    the engine stop, the flatten + cancel and the trigger sweep are all
    CONFIRMED (anything else stays recorded as a pending cleanup)."""
    strategy = _normalize_strategy_id(str(state.get("strategy") or ""))
    product = str(state.get("product") or "").upper()
    state["last_error"] = "Stopped due to network switch"
    res = _stop_running_strategy(telegram_id, network, state, stop_reason="network_switch")
    ok = bool(res["engine_ok"] and res["cleanup_ok"] and res["triggers_ok"])
    error = None
    if not ok:
        error = (
            res["cleanup_error"]
            or (f"engine cleanup failed: {res['engine_error'] or 'unknown'}" if not res["engine_ok"] else None)
            or "venue triggers not confirmed cancelled"
        )
    return {"strategy": strategy, "product": product, "ok": ok, "error": error,
            "left_open": bool(res.get("left_open_note"))}


def stop_runtime():
    for task_id, task in list(_tasks.items()):
        task.cancel()
        _tasks.pop(task_id, None)


def restore_running_bots(enabled: bool = False):
    if not enabled:
        logger.info("Skipping strategy auto-restore on startup (disabled).")
        return
    rows = query_all(
        "SELECT key, value FROM bot_state WHERE key LIKE %s",
        (f"{STATE_PREFIX}%",),
    )
    for row in rows:
        try:
            key = row.get("key", "")
            user_network = key.replace(STATE_PREFIX, "")
            user_id_str, network = user_network.split(":", 1)
            user_id = int(user_id_str)
            state = json.loads(row.get("value") or "{}")
            if state.get("running"):
                strategy = _normalize_strategy_id(state.get("strategy"))
                if strategy == "bro":
                    _migrate_legacy_bro_state(user_id, network, state)
                    logger.info(
                        "Retired legacy Bro autoloop session user=%s network=%s",
                        user_id,
                        network,
                    )
                    continue
                _ensure_task(user_id, network)
        except Exception as e:
            logger.warning(
                "restore_running_bots: skipping state row %r — a running strategy "
                "may not have been restored after restart: %s",
                row.get("key") if isinstance(row, dict) else row, e,
            )
            continue


def _schedule_task_on_loop(telegram_id: int, network: str):
    tk = _task_key(telegram_id, network)
    task = _tasks.get(tk)
    if task and not task.done():
        return
    _tasks[tk] = asyncio.create_task(_bot_loop(telegram_id, network))


def _ensure_task(telegram_id: int, network: str):
    from src.nadobro.core.feature_flags import strategy_scheduler_enabled

    if strategy_scheduler_enabled():
        from src.nadobro.strategy.strategy_scheduler import get_scheduler

        get_scheduler().register(telegram_id, network)
        return

    global _runtime_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        _runtime_loop = loop
        _schedule_task_on_loop(telegram_id, network)
        return

    if _runtime_loop and _runtime_loop.is_running():
        _runtime_loop.call_soon_threadsafe(_schedule_task_on_loop, telegram_id, network)
        return

    logger.error(
        "Could not start strategy loop for user %s on %s: no running event loop",
        telegram_id,
        network,
    )


async def _bot_loop(telegram_id: int, network: str):
    logger.info("Starting strategy loop for user %s on %s", telegram_id, network)
    await _notify(telegram_id, "Strategy loop started on {network}.", network=network)
    try:
        while True:
            state = await _load_state_async(telegram_id, network)
            if not state.get("running"):
                break
            # Option 1: same effective cadence as the central scheduler, so the
            # legacy per-user loop (scheduler disabled) also runs rgrid/mid fast.
            _strat = str(state.get("strategy") or "").lower().strip()
            interval = effective_interval_seconds(
                _strat, max(1, int(state.get("interval_seconds") or 60))
            )
            last_run = _safe_last_run_ts(state.get("last_run_ts"))
            now = time.time()
            # Avoid flooding the global strategy queue: only tick when the strategy interval has elapsed.
            if last_run > 0 and (now - last_run) < interval:
                wait_for = interval - (now - last_run)
                sleep_s = min(float(RUNTIME_TICK_SECONDS), max(0.5, wait_for))
                await asyncio.sleep(sleep_s)
                continue
            try:
                strategy = str(state.get("strategy") or "").lower().strip()
                lock = _job_locks.get(_task_key(telegram_id, network))
                if strategy == "vol" and lock and lock.locked():
                    _job_stats["vol_overlap_skips"] += 1
                    logger.info(
                        "Vol tick skipped while prior cycle still running user=%s network=%s",
                        telegram_id,
                        network,
                    )
                    await asyncio.sleep(min(float(RUNTIME_TICK_SECONDS), max(1.0, interval / 2.0)))
                    continue
                # Dedupe at the strategy's effective cadence. A fixed 20s
                # bucket silently discarded the supported 5s Turbo ticks when
                # the central scheduler was disabled.
                now_bucket = _legacy_strategy_dedupe_bucket(time.time(), interval)
                enqueued = await enqueue_strategy(
                    {"telegram_id": telegram_id, "network": network, "strategy": strategy},
                    dedupe_key=f"{telegram_id}:{network}:{now_bucket}",
                )
                if not enqueued:
                    logger.debug(
                        "Strategy tick deduped user=%s network=%s bucket=%s",
                        telegram_id,
                        network,
                        now_bucket,
                    )
            except Exception as cycle_error:
                logger.error("Cycle failure for user %s: %s", telegram_id, cycle_error, exc_info=True)
                state["last_error"] = str(cycle_error)
                await run_blocking_db(_save_state_if_live, telegram_id, network, state)
            # Poll cadence: honor a configured interval FASTER than the base
            # runtime tick for ANY strategy (Turbo Volume writes 5s grid/dgrid
            # intervals; previously only the FAST_CADENCE set got this, so a
            # fast grid interval silently polled at the 20s base tick). Slower
            # intervals keep the original base poll tick unchanged.
            await asyncio.sleep(max(0.5, min(float(RUNTIME_TICK_SECONDS), float(interval))))
    except asyncio.CancelledError:
        logger.info("Strategy loop cancelled for user %s", telegram_id)
    finally:
        _tasks.pop(_task_key(telegram_id, network), None)


def _legacy_strategy_dedupe_bucket(now: float, interval: float) -> int:
    """Stable queue-dedupe bucket for the legacy per-user scheduler path."""
    return int(float(now) / max(1.0, float(interval)))


# --- P2 fill-nudge ------------------------------------------------------------
# A venue WS ``fill`` event wakes the strategy runtime immediately, so an MM
# controller re-quotes within seconds of a fill instead of waiting out its
# tick interval. Registered as a nado_ws fill listener at boot (main.py).
# Monotonic clocks throughout (wall time jumps on NTP corrections and would
# stall or burst the debounce). Both dicts are size-bounded — user churn over
# a long-lived process must not grow them forever.
_NUDGE_MIN_SECONDS = env_float("NADO_FILL_NUDGE_MIN_SECONDS", 2.0)
# Fills also arrive for users with NO running engine strategy (manual traders,
# copy fills). Remember the negative for a window so those users don't cost a
# Postgres state read per fill-burst; a user who starts a strategy inside the
# window just misses nudges briefly (the scheduler still ticks normally).
_NUDGE_NEG_CACHE_SECONDS = 30.0
_NUDGE_DICT_MAX = 4096
_last_nudge_ts: dict[str, float] = {}
_nudge_skip_until: dict[str, float] = {}


def _nudge_prune(store: dict[str, float]) -> None:
    if len(store) > _NUDGE_DICT_MAX:
        for k in sorted(store, key=store.get)[: len(store) // 2]:
            store.pop(k, None)


def nudge_strategy_cycle(telegram_id: int, network: str) -> bool:
    """Schedule an immediate strategy cycle for this user (WS fill nudge).

    Deliberately bypasses the interval gate — a fill means the book changed
    and the controller should react NOW. Safe to fire liberally: cycles are
    serialized per user by ``_job_locks`` (overlaps coalesce, never double-run),
    and the in-memory debounce absorbs fill bursts. This function runs on
    the WS event loop, so it does no IO — all checks happen in the async
    task it schedules.
    """
    key = _task_key(telegram_id, network)
    now = time.monotonic()
    if now < _nudge_skip_until.get(key, 0.0):
        return False
    if now - _last_nudge_ts.get(key, 0.0) < _NUDGE_MIN_SECONDS:
        return False
    _last_nudge_ts[key] = now
    _nudge_prune(_last_nudge_ts)
    coro = _nudge_async(telegram_id, network, key)
    try:
        asyncio.get_running_loop().create_task(coro)
        return True
    except RuntimeError:
        if _runtime_loop and _runtime_loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, _runtime_loop)
            return True
    coro.close()
    return False


async def _nudge_async(telegram_id: int, network: str, key: str) -> None:
    try:
        state = await run_blocking(_load_state, telegram_id, network)
        strategy = str(state.get("strategy") or "").lower().strip()
        from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

        if not state.get("running") or strategy not in ENGINE_MAPPED_STRATEGIES:
            _nudge_skip_until[key] = time.monotonic() + _NUDGE_NEG_CACHE_SECONDS
            _nudge_prune(_nudge_skip_until)
            return
        _nudge_skip_until.pop(key, None)
        await enqueue_strategy(
            {"telegram_id": telegram_id, "network": network, "strategy": strategy,
             "nudge": True},
            dedupe_key=f"{key}:fillnudge:{int(time.time())}",
        )
        _job_stats["fill_nudges"] = int(_job_stats.get("fill_nudges", 0)) + 1
    except Exception:  # noqa: BLE001 - a nudge is opportunistic; the scheduler is the backstop
        logger.debug("fill nudge failed user=%s network=%s", telegram_id, network, exc_info=True)


async def handle_strategy_job(payload: dict):
    kind = str((payload or {}).get("kind") or "")
    if kind.startswith("time_limit"):
        # The DB time-limit watcher was removed: its arming path was never built,
        # so nothing could ever write positions.time_limit and the 60s poll could
        # only ever find zero rows. Engine strategies keep their own triple-barrier
        # time limit (engine/types.py, evaluated in position_executor). Kept as a
        # drop branch so a job still in the queue across the deploy dies quietly
        # instead of importing a deleted module.
        logger.debug("Dropping legacy time_limit job: %s", payload)
        return
    if kind == "condition_order":
        # Conditional orders were owned by the retired Strategy Studio.
        # Drop the job rather than dispatching to a deleted module.
        logger.debug("Dropping legacy condition_order job: %s", payload)
        return
    telegram_id = int(payload.get("telegram_id"))
    network = str(payload.get("network"))
    try:
        from src.nadobro.core.user_circuit import is_open, last_error

        if not payload.get("safety_only") and is_open(telegram_id, network):
            # The circuit pauses TRADING. The stop-loss rails still run: this tick
            # becomes a rails-only pass instead of being dropped.
            logger.info(
                "Strategy cycle reduced to its safety rails — user circuit open user=%s network=%s err=%s",
                telegram_id,
                network,
                last_error(telegram_id, network),
            )
            payload = {**payload, "safety_only": True, "nudge": False}
    except Exception:  # policy: degrade-ok(circuit probe is best-effort; cycle proceeds)
        pass
    key = _task_key(telegram_id, network)
    lock = _job_locks.setdefault(key, asyncio.Lock())
    _safety = bool(payload.get("safety_only"))
    if lock.locked():
        if _safety:
            # A real cycle (or another safety pass) already holds this user's job
            # lock and will run the rail itself — drop this redundant safety tick
            # rather than coalescing, so a safety pass can never displace a
            # pending trading tick.
            return
        payload_strategy = str(payload.get("strategy") or "").lower().strip()
        if payload_strategy == "vol" and key in _job_pending_payloads:
            # A fill nudge upgrades the already-pending Volume cycle even
            # though further overlap is otherwise dropped for load control.
            if payload.get("nudge"):
                _job_pending_payloads[key]["nudge"] = True
            _job_stats["vol_overlap_skips"] += 1
            logger.info(
                "Dropping extra overlapping vol tick user=%s network=%s pending_already_set",
                telegram_id,
                network,
            )
            return
        pending_payload = dict(payload)
        # Coalescing is last-payload-wins for ordinary ticks, but a fill nudge
        # must be sticky: a later scheduler tick must not erase its interval
        # bypass before the deferred cycle runs.
        if (_job_pending_payloads.get(key) or {}).get("nudge"):
            pending_payload["nudge"] = True
        _job_pending_payloads[key] = pending_payload
        _job_coalesce_counts[key] = int(_job_coalesce_counts.get(key, 0)) + 1
        _job_stats["coalesced_ticks"] += 1
        if payload_strategy == "vol":
            _job_stats["vol_coalesced_ticks"] += 1
        logger.info(
            "Coalescing overlapping strategy cycle for user %s on %s (pending=%s)",
            telegram_id,
            network,
            _job_coalesce_counts[key],
        )
        return

    async with lock:
        while True:
            # Per iteration: a trading tick deferred behind a safety pass is not
            # itself a safety pass.
            _safety = bool(payload.get("safety_only"))
            cycle_started = time.perf_counter()
            _job_stats["cycles_started"] += 1
            state = await _load_state_async(telegram_id, network)
            if not state.get("running"):
                _job_pending_payloads.pop(key, None)
                _job_coalesce_counts.pop(key, None)
                return
            _run_strategy = _normalize_strategy_id(state.get("strategy"))
            if _is_from_older_process(state, _run_strategy):
                # Boot could not handle this row yet. The poll and fill nudges read
                # rows directly, so without this they would trade or flatten it.
                _job_pending_payloads.pop(key, None)
                _job_coalesce_counts.pop(key, None)
                await _boot_stand_down_one(telegram_id, network, state, _run_strategy)
                return
            try:
                from src.nadobro.trading.execution_queue import get_queue_diagnostics
                from src.nadobro.runtime.runtime_supervisor import (
                    is_multiprocess_enabled,
                    strategy_worker_group,
                    submit_cycle_job,
                )

                qsz = int((get_queue_diagnostics() or {}).get("strategy_qsize") or 0)
                logger.info(
                    "Strategy cycle start user=%s network=%s strategy=%s queue_depth=%s",
                    telegram_id,
                    network,
                    state.get("strategy"),
                    qsz,
                )

                strategy = str(state.get("strategy") or "").lower().strip()
                use_multiprocess = is_multiprocess_enabled() and _strategy_use_multiprocess(strategy)
                if use_multiprocess:
                    strategy = str(state.get("strategy") or "")
                    worker_group = strategy_worker_group(strategy)
                    state["worker_group"] = worker_group
                    state["last_dispatch_ts"] = time.time()
                    if not await run_blocking_db(_save_state_if_live, telegram_id, network, state):
                        return
                    timeout_sec = _strategy_cycle_timeout_seconds() or 180.0
                    if str(strategy).lower().strip() == "vol":
                        timeout_sec = min(timeout_sec, 45.0)
                    delegated: dict = {}
                    delegated_timed_out = False
                    try:
                        delegated = await asyncio.wait_for(
                            submit_cycle_job(
                                {
                                    "telegram_id": telegram_id,
                                    "network": network,
                                    "strategy": strategy,
                                    "worker_group": worker_group,
                                    # AUDIT-MM-2026-07-14 #4: nudged cycles keep
                                    # their gate bypass in the worker too.
                                    "nudge": bool(payload.get("nudge")),
                                    # SLTP-FAST-POLL: a safety-only pass runs just
                                    # the rails (no trading tick) in the worker.
                                    "safety_only": _safety,
                                }
                            ),
                            timeout=timeout_sec,
                        )
                    except asyncio.TimeoutError:
                        delegated_timed_out = True
                        _job_stats["cycle_timeouts"] += 1
                        logger.error(
                            "Delegated strategy cycle timeout user=%s network=%s strategy=%s timeout=%.0fs; "
                            "not running local fallback because the worker job may still be active",
                            telegram_id,
                            network,
                            strategy,
                            timeout_sec,
                        )

                    if delegated_timed_out:
                        ok = False
                        error_msg = (
                            f"Delegated strategy cycle timed out after {timeout_sec:.0f}s; "
                            "worker may still be running"
                        )
                        refreshed = await _load_state_async(telegram_id, network)
                        refreshed["worker_group"] = worker_group
                        refreshed["worker_last_heartbeat"] = time.time()
                        refreshed["last_cycle_ms"] = (time.perf_counter() - cycle_started) * 1000.0
                        refreshed["last_cycle_result"] = _cycle_result_label(ok, error_msg)
                        await run_blocking_db(_save_state_if_live, telegram_id, network, refreshed)
                    else:
                        ok = bool(delegated.get("ok", True))
                        error_msg = delegated.get("error")
                        refreshed = await _load_state_async(telegram_id, network)
                        refreshed["worker_group"] = worker_group
                        refreshed["worker_last_heartbeat"] = float(delegated.get("completed_at") or time.time())
                        if not _is_quiet_safety_pass(ok, error_msg):
                            refreshed["last_cycle_ms"] = float(delegated.get("elapsed_ms") or 0.0)
                            refreshed["last_cycle_result"] = _cycle_result_label(ok, error_msg)
                        refreshed["worker_pid"] = delegated.get("worker_pid")
                        await run_blocking_db(_save_state_if_live, telegram_id, network, refreshed)
                else:
                    timeout_sec = _strategy_cycle_timeout_seconds()
                    strategy = str(state.get("strategy") or "").lower().strip()
                    if timeout_sec and strategy == "vol":
                        timeout_sec = min(timeout_sec, 45.0)
                    _nudged = bool(payload.get("nudge"))
                    try:
                        if timeout_sec:
                            ok, error_msg = await asyncio.wait_for(
                                _run_cycle(telegram_id, network, state, nudge=_nudged, safety_only=_safety),
                                timeout=timeout_sec,
                            )
                        else:
                            ok, error_msg = await _run_cycle(telegram_id, network, state, nudge=_nudged, safety_only=_safety)
                    except asyncio.TimeoutError:
                        _job_stats["cycle_timeouts"] += 1
                        tsec = timeout_sec or 180.0
                        ok = False
                        error_msg = (
                            f"Strategy cycle timed out after {tsec:.0f}s "
                            "(NADO_STRATEGY_CYCLE_TIMEOUT_SECONDS)"
                        )
                        logger.error(
                            "Strategy cycle timeout user=%s network=%s strategy=%s",
                            telegram_id,
                            network,
                            state.get("strategy"),
                        )
                    hb_state = await _load_state_async(telegram_id, network)
                    hb_state["worker_last_heartbeat"] = time.time()
                    if not _is_quiet_safety_pass(ok, error_msg):
                        hb_state["last_cycle_ms"] = (time.perf_counter() - cycle_started) * 1000.0
                        hb_state["last_cycle_result"] = _cycle_result_label(ok, error_msg)
                    # Conditional: a heartbeat never revives a run stopped meanwhile.
                    await run_blocking_db(_save_state_if_live, telegram_id, network, hb_state)
                if _is_quiet_safety_pass(ok, error_msg):
                    # The rails had nothing to do. That says nothing about the
                    # TRADING cycles, so it must not clear their error streak or
                    # close their circuit (lifecycle-safety-poll-hides-failures).
                    _job_stats["cycles_ok"] += 1
                elif ok:
                    _job_stats["cycles_ok"] += 1
                    try:
                        from src.nadobro.core.user_circuit import record_success

                        record_success(telegram_id, network)
                    except Exception as e:
                        logger.debug("user-circuit record_success failed: %s", e)
                    if _cycle_result_label(ok, error_msg) == "ok":
                        refreshed = await _load_state_async(telegram_id, network)
                        if refreshed.get("error_streak") or refreshed.get("last_error"):
                            refreshed["error_streak"] = 0
                            refreshed["last_error"] = None
                            refreshed["last_error_category"] = ""
                            await run_blocking_db(_save_state_if_live, telegram_id, network, refreshed)
                else:
                    _job_stats["cycles_failed"] += 1
                    try:
                        from src.nadobro.core.user_circuit import record_failure

                        if not _safety:  # the 15s poll must not open the trading circuit
                            record_failure(telegram_id, network, error_msg or "unknown cycle error")
                    except Exception as e:
                        logger.warning(
                            "user-circuit record_failure failed for user %s — "
                            "breaker may not open for a failing strategy: %s",
                            telegram_id, e,
                        )
                    await _mark_cycle_error(telegram_id, network, error_msg or "unknown cycle error")
            except Exception as e:
                _job_stats["cycles_failed"] += 1
                logger.error("Strategy cycle crash for user %s on %s: %s", telegram_id, network, e, exc_info=True)
                strategy_name = str(state.get("strategy") or "strategy").upper()
                try:
                    from src.nadobro.core.user_circuit import record_failure

                    if not _safety:
                        record_failure(telegram_id, network, str(e))
                except Exception as circuit_err:
                    logger.warning(
                        "user-circuit record_failure failed for user %s — "
                        "breaker may not open for a failing strategy: %s",
                        telegram_id, circuit_err,
                    )
                await _mark_cycle_error(telegram_id, network, f"{strategy_name}[cycle/crash]: {str(e)[:220]}")
            finally:
                elapsed_ms = (time.perf_counter() - cycle_started) * 1000.0
                record_metric("runtime.strategy_cycle.total", elapsed_ms)
                logger.info(
                    "Strategy cycle end user=%s network=%s elapsed_ms=%.1f",
                    telegram_id,
                    network,
                    elapsed_ms,
                )

            pending_payload = _job_pending_payloads.pop(key, None)
            coalesced_count = int(_job_coalesce_counts.pop(key, 0))
            if not pending_payload:
                break
            _job_stats["deferred_cycles"] += 1
            strategy_for_pending = str((pending_payload or {}).get("strategy") or state.get("strategy") or "").lower().strip()
            if strategy_for_pending == "vol":
                _job_stats["vol_deferred_cycles"] += 1
            # Carry the coalesced job's metadata into the next loop iteration.
            # Without this assignment the loop re-ran the original payload, so
            # a pending fill nudge silently lost nudge=True and hit the normal
            # interval gate.
            payload = pending_payload
            logger.info(
                "Running deferred coalesced strategy cycle for user %s on %s (%s coalesced tick(s))",
                telegram_id,
                network,
                coalesced_count or 1,
            )


async def _mark_cycle_error(telegram_id: int, network: str, error_msg: str):
    state = await _load_state_async(telegram_id, network)
    if not state.get("running"):
        return
    state["last_error"] = str(error_msg)[:300]
    state["last_error_category"] = _categorize_runtime_error(error_msg)
    streak = int(state.get("error_streak") or 0) + 1
    state["error_streak"] = streak
    if not await run_blocking_db(_save_state_if_live, telegram_id, network, state):
        return
    if streak == STRATEGY_ERROR_ALERT_STREAK:
        strategy = str(state.get("strategy") or "").upper() or "STRATEGY"
        product = str(state.get("product") or "?")
        await _notify(
            telegram_id,
            "⚠️ {strategy} health alert on {product}-PERP ({network}): "
            "{streak} consecutive cycle errors.\n"
            "Latest: {error}",
            strategy=strategy, product=product, network=network,
            streak=streak, error=str(error_msg)[:220],
        )


def _dispatch_strategy(strategy: str, telegram_id: int, network: str, state: dict,
                       client, mid: float, product_id: int, product: str, open_orders: list) -> dict:
    if strategy == "bro":
        if not legacy_bro_autoloop_enabled():
            return {"success": True, "action": "skipped", "reason": "legacy_bro_autoloop_disabled"}
        # Alpha Agent autoloop backend was removed; nothing to run even if the
        # legacy flag is force-enabled.
        return {"success": True, "action": "skipped", "reason": "alpha_agent_autoloop_removed"}
    # Engine v2: legacy run_cycle dispatch retired; strategies are managed by
    # engine controllers via the orchestrator (see services/strategy_runtime).
    from src.nadobro.strategy.strategy_runtime import dispatch_cycle

    return dispatch_cycle(
        strategy, telegram_id, network, state,
        client=client, mid=mid, product_id=product_id, product=product, open_orders=open_orders,
    )


# MM run-duration (TWAP/participation): Mid + Dynamic Grid treat the duration as
# a HARD cap (flatten at expiry); Grid + Reverse Grid treat it as a SOFT target
# (keep running past it to let grid/profit conditions complete — per the docs).
_MM_DURATION_HARD_CAP_STRATEGIES = ("mid", "dgrid")


def _mm_duration_is_hard_cap(strategy: str) -> bool:
    return str(strategy or "").lower() in _MM_DURATION_HARD_CAP_STRATEGIES


# TWAP fast-move pause: when the reference price moves more than the configured
# per-cycle threshold, the passive quoting modes pause re-quoting for that cycle
# to avoid chasing a fast market (documented TWAP behavior). Opt-in — 0/unset =
# off (the right threshold is pair-dependent, so we never force a default).
# R-Grid is EXCLUDED: its taker-momentum entry is meant to fire on fast moves,
# so pausing it would suppress the strategy's whole point.
DEFAULT_TWAP_PAUSE_MOVE_BP = 0.0
_TWAP_PAUSE_STRATEGIES = ("mid", "grid", "dgrid")


def _twap_should_pause(state: dict, strategy: str, mid: float) -> bool:
    """True when the per-cycle price move exceeds ``twap_pause_move_bp`` (so the
    bot should skip re-quoting this cycle). Tracks ``twap_last_mid`` /
    ``twap_paused`` for the next cycle + /status. Returns False (and disables)
    for R-Grid, for a 0/unset threshold, or for a bad mid."""
    if str(strategy or "").lower() not in _TWAP_PAUSE_STRATEGIES:
        return False
    try:
        thr_bp = float(state.get("twap_pause_move_bp", DEFAULT_TWAP_PAUSE_MOVE_BP) or 0.0)
        mid_f = float(mid)
    except (TypeError, ValueError):
        return False
    if thr_bp <= 0 or mid_f <= 0:
        state["twap_paused"] = False
        return False
    last = state.get("twap_last_mid")
    state["twap_last_mid"] = mid_f
    paused = False
    try:
        last_f = float(last) if last is not None else 0.0
        if last_f > 0:
            paused = (abs(mid_f - last_f) / last_f) > (thr_bp / 10000.0)
    except (TypeError, ValueError, ZeroDivisionError):
        paused = False
    state["twap_paused"] = paused
    return paused


def _resolve_mm_run_duration_minutes(state: dict, deployed_usd: float, vol_24h_usd: float) -> float:
    """The run's WALL-CLOCK cap in minutes (0 = no cap → runs until stopped).

    ``mm_duration_minutes`` is the user's run duration and is honored VERBATIM —
    "run for 100 hours" means 100 hours. It is NOT a participation/POV schedule.

    BUGFIX 2026-09-18 (prod session 320): this used to route a custom duration
    through ``pov_engine.bound_user_duration_minutes``, which clamps to
    ``[Aggressive_completion … 10×Passive_completion]``. On a thin deployed
    notional against a high-volume pair (e.g. $4,000 deployed on BTC-PERP at
    ~$195M/24h) that ceiling collapses to ~30 min, so a user's 6000-min (100h)
    request was silently cut to ~30 min — and only when the 24h-volume fetch
    happened to succeed at start, so the cut was non-deterministic. A
    participation preset paces SIZING (the per-cycle chunk via
    ``_resolve_mm_cycle_notional_usd`` and the margin multiplier); it must never
    impose a run cap. Never silently override an explicit user setting.

    ``deployed_usd`` / ``vol_24h_usd`` are retained for signature stability (the
    caller computes them for the chunk-sizing resolver) but no longer affect the
    run duration."""
    try:
        custom = float(state.get("mm_duration_minutes") or 0.0)
    except (TypeError, ValueError):
        custom = 0.0
    return custom if custom > 0 else 0.0


def _resolve_mm_cycle_notional_usd(
    state: dict, deployed_usd: float, vol_24h_usd: float, min_notional_usd: float
) -> float:
    """Participation-derived per-cycle order chunk in USD (0 = no override →
    keep the deployed-based order sizing). Only when a participation preset is
    set AND 24h volume is known.

    Delegates to ``pov_engine.cycle_notional_usd`` — the SINGLE source of truth
    shared with the pre-trade card. The two used to compute different numbers
    (the card assumed a 1/multiplier-minute cycle the bot never ran), so the
    preview and the live bot told the user different stories. Floored at the
    throughput minimum and the venue minimum, capped at the deployed budget."""
    from src.nadobro.quant import pov_engine

    preset = state.get("participation_preset")
    deployed = max(0.0, float(deployed_usd or 0.0))
    vol = max(0.0, float(vol_24h_usd or 0.0))
    if not preset or vol <= 0 or deployed <= 0:
        return 0.0
    # POV-CADENCE (2026-08-03): size against the cadence the bot ACTUALLY runs.
    # rgrid/mid are fast-cadence (min(configured, 8s)), so sizing off the raw
    # `interval_seconds` overstated the per-cycle chunk by up to 7.5x — the
    # participation preset then meant nothing like its nominal rate.
    return pov_engine.cycle_notional_usd(
        str(preset), vol,
        effective_interval_seconds(
            str(state.get("strategy") or "").lower().strip(),
            state.get("interval_seconds") or 60,
        ),
        deployed,
        venue_min_notional_usd=float(min_notional_usd or 0.0),
    )


def _best_effort_pair_24h_volume_usd(telegram_id: int, network: str, product: str) -> float:
    """Pair 24h USD volume for POV sizing; 0 on any failure (so duration stays
    opt-out rather than crashing the start)."""
    try:
        from src.nadobro.users.user_service import get_user_readonly_client
        client = get_user_readonly_client(telegram_id, network=network)
        if client is None:
            return 0.0
        pid = get_product_id(str(product).upper(), network=network)
        if pid is None:
            return 0.0
        stats = client.get_product_market_stats(int(pid)) or {}
        return float(stats.get("volume_24h_usd") or 0.0)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(volume is best-effort; duration just stays uncapped)
        return 0.0


async def _evaluate_mm_duration_rail(
    telegram_id: int, network: str, state: dict, strategy: str, product: str, *, client,
) -> tuple[bool, str | None] | None:
    """Enforce the MM run duration. Hard-cap modes (Mid/D-Grid) finalize +
    flatten at expiry; soft-target modes (Grid/R-Grid) notify once and keep
    running. ``None`` when no duration is set or it hasn't elapsed yet."""
    try:
        dur = float(state.get("mm_run_duration_minutes") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur <= 0:
        return None
    started_raw = state.get("started_at")
    if not started_raw:
        return None
    try:
        started = datetime.fromisoformat(str(started_raw))
        elapsed_min = (datetime.now(timezone.utc) - started).total_seconds() / 60.0
    except Exception:  # noqa: BLE001  # policy: degrade-ok(bad timestamp → skip the cap this cycle)
        return None
    if elapsed_min < dur:
        return None
    if not _mm_duration_is_hard_cap(strategy):
        # Grid / R-Grid: target only — keep running for profit conditions; tell
        # the user once that the planned duration elapsed.
        if not state.get("mm_duration_target_notified"):
            state["mm_duration_target_notified"] = True
            await _save_cycle_state(telegram_id, network, state)
            await _notify(
                telegram_id,
                "⏱️ {strategy} on {market} ({network}): planned duration "
                "({mins:.0f}m) reached — still running to let grid/profit conditions complete.",
                strategy=_strategy_display_name(strategy),
                market=_market_label_for_strategy(strategy, product, state),
                network=network, mins=dur,
            )
        return None
    # Mid / D-Grid: hard cap — finalize, then stop + flatten.
    state["last_action"] = "mm_duration_reached"

    async def _report(close_res: dict) -> None:
        fmt = dict(
            strategy=_strategy_display_name(strategy),
            market=_market_label_for_strategy(strategy, product, state),
            network=network, mins=dur,
        )
        if close_res.get("success"):
            await _notify(
                telegram_id,
                "⏱️ {strategy} on {market} ({network}): run duration ({mins:.0f}m) reached — "
                "orders cancelled and positions flattened.",
                **fmt,
            )
        else:
            await _notify(
                telegram_id,
                "⚠️ {strategy} on {market} ({network}): run duration ({mins:.0f}m) reached and the run "
                "stopped, but closing it could not be confirmed. A position may still be open — "
                "please check Nado. Error: {error}",
                error=close_res.get("error", "unknown"), **fmt,
            )

    await _stop_session(
        telegram_id, network, state, strategy, reason="duration_reached", client=client,
        close=lambda: _close_session_product(telegram_id, network, state), report=_report,
    )
    return True, None


def _liq_proximity_tripped(strategy: str, snap: dict) -> bool:
    """True when the live position has consumed enough of its runway to venue
    liquidation that we should protectively flatten NOW — closing before the
    venue does, to avoid the liquidation penalty.

    Uses venue-truth snapshot fields (entry/mark/liq/net_base), so it is
    cross-margin-correct: the venue's ``liq_price`` already reflects the whole
    account's collateral. Conservative by construction: any missing, zero, or
    wrong-side datum returns ``False`` so the caller falls through to the
    %-of-margin session SL rather than acting on a bad number. Env kill-switch
    ``NADO_LIQ_GUARD_ENABLED`` (default on)."""
    if str(strategy or "") not in ("grid", "rgrid", "dgrid", "mid"):
        return False
    try:
        from src.nadobro.utils.env import env_bool
        if not env_bool("NADO_LIQ_GUARD_ENABLED", True):
            return False
        liq = float(snap.get("liq_price") or 0.0)
        mark = float(snap.get("mark") or 0.0)
        if liq <= 0 or mark <= 0:
            return False
        from src.nadobro.quant.liquidation import consumed_runway, runway_trigger
        consumed = consumed_runway(
            float(snap.get("entry_price") or 0.0), mark, liq,
            float(snap.get("net_base") or 0.0),
        )
        if consumed is None:
            return False
        return consumed >= runway_trigger()
    except Exception:  # noqa: BLE001 - the guard must never raise into the rail
        logger.debug("liq-proximity check skipped", exc_info=True)
        return False


async def _report_session_stop(
    telegram_id: int, network: str, strategy: str, market: str, reason: str,
    pnl: float, pct: float, close_res: dict,
) -> None:
    """Tell the user that a run ended on its stop loss, take profit or a protective stop."""
    if close_res.get("success"):
        if reason == "tp_hit":
            _msg = ("✅ {strategy} target reached on {market} ({network}) — session TP hit "
                    "(PnL ${pnl} / {pct}% of margin).")
        elif reason == "overlay_drawdown":
            _msg = ("🛑 {strategy} stopped on {market} ({network}) — overlay drawdown "
                    "kill-switch (PnL ${pnl} / {pct}% of margin).")
        elif reason == "liq_guard":
            _msg = ("🛡 {strategy} protectively flattened on {market} ({network}) — approaching "
                    "venue liquidation; closed to avoid the liquidation penalty "
                    "(PnL ${pnl} / {pct}% of margin).")
        else:
            _msg = ("🛑 {strategy} stopped on {market} ({network}) — session SL hit "
                    "(PnL ${pnl} / {pct}% of margin).")
        await _notify(
            telegram_id,
            _msg,
            strategy=_strategy_display_name(strategy), market=market, network=network,
            pnl=f"{pnl:,.2f}", pct=f"{pct:.2f}",
        )
        return
    await _notify(
        telegram_id,
        "⚠️ {strategy} session {kind} triggered on {market} ({network}), but cleanup "
        "failed. Please close remaining exposure on Nado. Error: {error}",
        strategy=_strategy_display_name(strategy),
        kind=(
            "TP" if reason == "tp_hit"
            else "liquidation-protection" if reason == "liq_guard"
            else "SL"
        ),
        market=market, network=network, error=close_res.get("error", "unknown"),
    )


def _session_sl_error(pnl: float, pct: float, margin: float) -> str:
    return f"Stopped by session SL: PnL ${pnl:,.2f} ({pct:.2f}% of ${margin:,.2f} margin)."


# The archive lists a fill well within this. A position it still cannot explain after that
# counts in the run's result again: a loss is never hidden for good.
_FILL_LISTED_SECONDS = 60.0
_beyond_since: dict[int, float] = {}         # session id -> when its position first was unexplained


async def _evaluate_session_pnl_rail(
    telegram_id: int,
    network: str,
    state: dict,
    strategy: str,
    product: str,
    *,
    client,
    close_coro,
    market_label: str | None = None,
) -> tuple[bool, str | None] | None:
    """Session-level SL/TP guard driven by *live* Nado PnL (realized +
    unrealized) measured as a percentage of the configured margin.

    Returns ``(True, None)`` when a stop fired (session finalized, positions
    closed, user notified) so ``_run_cycle`` can return it directly; ``None``
    when no stop is warranted and the cycle should continue.

    This replaces the dead ``result["action"] == "grid_stop_loss_hit"`` branches:
    ``run_engine_cycle`` only ever returns ``action="engine_ticked"``, so those
    branches never fired and the session SL/TP never triggered — the bug that let
    a $1 stop ride to a $32 loss. The threshold is now ``% of margin`` (the
    user's intent: SL 1% of $100 = stop at -$1), not a leverage-blind
    ``% price move``, and PnL includes the open position's unrealized PnL so an
    open drawdown actually trips the stop.
    """
    # Honor the per-strategy SL/TP (rgrid/dgrid store them under rgrid_* keys);
    # previously this read sl_pct/tp_pct only, so a custom rgrid/dgrid SL was
    # ignored and the rail used the 0.8 default.
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

    sl_pct, tp_pct = effective_sl_tp_pct(strategy, state)
    # Nothing but the user moves these two numbers (owner rule 2026-12-24). A market
    # overlay may steer how a run quotes, never when it stops.
    # Never return early because both are off: the liquidation guard and the built-in stop
    # below protect exactly that run (LIQ-GUARD-PROXIMITY-ALWAYS-ON).
    from src.nadobro.trading.session_resolver import resolve_current_strategy_session

    sess = await run_blocking(
        resolve_current_strategy_session,
        telegram_id, network, strategy,
        state=state,
    )
    if not sess:
        return None
    if str(sess.get("status") or "").lower() != "running":
        session_id = sess.get("id") or state.get("strategy_session_id") or "unknown"
        logger.warning(
            "state still running for non-running strategy session #%s user=%s network=%s strategy=%s; stopping",
            session_id, telegram_id, network, strategy,
        )
        state["last_error"] = (
            f"Stopped because strategy session #{session_id} is no longer running; "
            "orders were cleaned up to prevent untracked fills."
        )

        async def _report_stale(close_res: dict) -> None:
            if close_res.get("success"):
                await _notify(
                    telegram_id,
                    "⚠️ {strategy} stopped on {network}: the tracked session was already closed, "
                    "so orders were cleaned up to prevent untracked fills.",
                    strategy=_strategy_display_name(strategy), network=network,
                )
            else:
                await _notify(
                    telegram_id,
                    "⚠️ {strategy} stopped on {network}: the tracked session was already closed, but its "
                    "cleanup could not be confirmed. A position may still be open — please check Nado. "
                    "Error: {error}",
                    strategy=_strategy_display_name(strategy), network=network,
                    error=close_res.get("error", "unknown"),
                )

        await _stop_session(
            telegram_id, network, state, strategy, reason="stale_session", client=client,
            close=close_coro, report=_report_stale, finalize=False,
        )
        return True, None

    from src.nadobro.trading.live_session import get_live_session_snapshot

    snap = await run_blocking(
        get_live_session_snapshot, telegram_id, network, sess,
        state=state, client=client,
    )
    if not snap.get("beyond_fills"):
        _beyond_since.pop(sess.get("id"), None)
    elif time.time() - _beyond_since.setdefault(sess.get("id"), time.time()) < _FILL_LISTED_SECONDS:
        # A fill of the run's, or a position the user just opened on the Nado site? The
        # newest fills say. When they show neither, the archive is a moment behind or was
        # not read: until it must have caught up, the run is judged on what is known to be
        # its own.
        from src.nadobro.venue.nado_sync import record_new_fills

        await run_blocking(record_new_fills, client, telegram_id, network, int(snap["product_id"]))
        snap = await run_blocking(
            get_live_session_snapshot, telegram_id, network, sess, state=state, client=client, fills_read=True)
    from src.nadobro.strategy.engine_runtime import note_run_venue_position
    note_run_venue_position(telegram_id, network, strategy, snap)
    if float(snap.get("margin") or 0.0) <= 0:
        # No margin basis to measure a % against — skip rather than divide by zero.
        return None
    # POSITION-UNKNOWN (unknownoutcomesiblings-01, -03): the position could not be read
    # or priced. That is not "flat" and not a loss, so nothing may fire on it, and the
    # resting venue stop must stay where it is; the next pass re-reads.
    if snap.get("position_unknown") or snap.get("position_known") is False:
        logger.warning(
            "session SL/TP skipped this poll: live position unreadable user=%s network=%s strategy=%s session=%s",
            telegram_id, network, strategy, sess.get("id"),
        )
        return None
    position_estimated = bool(snap.get("position_estimated") or snap.get("unrealized_estimated"))
    # Gross figures kept ONLY as the price-vs-fees breakdown for the log/message.
    pnl_gross = float(snap.get("session_pnl") or 0.0)
    pct_gross = float(snap.get("session_pnl_pct") or 0.0)
    # The rule (owner, 2026-08-28 and 2026-12-24): SL and TP are a percentage of the margin
    # of THIS run, judged on realized + unrealized PnL - fees - funding. $200 with SL 5%
    # ends at -$10, TP 50% at +$100. The message shows the same number.
    # Fees are counted EXACTLY ONCE (GRIDFAM-2026-09-27-RAIL-FEE-2X): the old note
    # here read prod #253 as "-3.56% gross = -10.90% net", but that -3.56% "price"
    # figure was replayed from fee-inclusive venue prices, so the rail subtracted
    # the fees a second time — #253's true net was about -2.94%. The snapshot's
    # realized replay is now gross of fees and ``session_pnl_net`` = gross - fees.
    pnl = float(snap.get("session_pnl_net", pnl_gross) or 0.0)
    pct = float(snap.get("session_pnl_pct_net", pct_gross) or 0.0)
    pct_net = pct
    fees_pct = pct_gross - pct_net       # the fee/funding drag, for the log breakdown

    # The order that ends the run is a TAKER order and pays one more fee on everything
    # still open (GRIDFAM-2026-09-27-SL-CLOSE-FEE), so SL and TP are both judged on what
    # the user would be left with after it. 0 when flat.
    from src.nadobro.quant.sltp_overshoot import close_cost_pct, sl_trigger_pct

    close_cost = close_cost_pct(snap.get("position_value"), snap.get("margin"))
    sl_trigger = sl_trigger_pct(sl_pct, close_cost)

    reason = ""
    # Live liquidation-proximity guard — HIGHEST priority, and evaluated even
    # when the user disarmed SL/TP. Protectively flatten before the venue
    # liquidates (avoiding the liquidation penalty). Cross-margin-correct: it
    # reads the venue's own liq_price from THIS snapshot (no extra read).
    if _liq_proximity_tripped(strategy, snap):
        reason = "liq_guard"
    if not reason and snap.get("result_unknown"):
        # The run's own fills could not be read. That is not "no loss and no fees": it
        # hid a $30 loss and took a profit that was not there. The next pass re-reads.
        logger.warning(
            "session SL/TP skipped this poll: the run's fills are unreadable user=%s network=%s strategy=%s session=%s",
            telegram_id, network, strategy, sess.get("id"),
        )
        return None
    # 1e-9: exactly -$10.00 or +$100.00 counts, whatever the last digit of the sum is.
    if not reason and sl_pct > 0 and pct_net - 1e-9 <= -sl_trigger:
        reason = "sl_hit"
    elif not reason and tp_pct > 0 and not position_estimated and pct_net - close_cost + 1e-9 >= tp_pct:
        # Never on an estimate: profit is only taken on a position actually read.
        # Symmetric: the TP also clears NET (profit is what the user actually nets)
        # — including the flatten's own fee (GRIDFAM-2026-09-27-SL-CLOSE-FEE).
        reason = "tp_hit"
    # The built-in 10% stop protects a run whose user set no stop loss, with or without a
    # take profit. It never cuts short a stop loss the user chose (owner rule 2026-12-24).
    if not reason and sl_pct <= 0:
        from src.nadobro.strategy.overlay_actuator import (
            OVERLAY_DRAWDOWN_CAP_PCT,
            overlay_applies,
            overlay_drawdown_breached,
        )
        if overlay_applies(strategy) and overlay_drawdown_breached(pct_net, OVERLAY_DRAWDOWN_CAP_PCT):
            reason = "overlay_drawdown"
    if not reason:
        # VENUE-STOP (gated OFF by NADO_VENUE_STOP_ENABLED): keep an exchange-
        # enforced reduce-only stop in sync with the live position so it protects
        # even if the bot lags/disconnects. Idempotent + best-effort; persist only
        # when it actually changed, so a steady position adds no per-poll DB write.
        venue_stop_changed = False
        try:
            from src.nadobro.strategy.venue_stop import sync_session_venue_stop
            # Not off an estimate: the stop already resting was priced from a real read.
            # Not for Volume: its coins are spot, and the stop would sit on a perp.
            if not position_estimated and strategy != "vol":
                venue_stop_changed = await sync_session_venue_stop(client, snap, sl_pct, state)
        except Exception:  # noqa: BLE001 - backstop must never break the rail
            logger.debug("venue stop sync failed", exc_info=True)
        if venue_stop_changed:
            await _save_cycle_state(telegram_id, network, state)
        return None

    # Visibility: log the NET loss the stop judged (= the user's real loss) with the
    # price-vs-fees breakdown and the buffered trigger, so a fee-heavy session and
    # any over/undershoot vs the configured number are diagnosable from logs.
    logger.info(
        "session rail fired reason=%s strategy=%s user=%s: NET=%.2f%% "
        "(stop -%.2f%%, trigger before the closing fee -%.2f%%) = price %.2f%% - fees/funding %.2f%% "
        "| close-fee reserve %.2f%% | fees=$%.2f margin=$%.2f",
        reason, strategy, telegram_id, pct_net, sl_pct, sl_trigger, pct_gross, fees_pct,
        close_cost, float(snap.get("fees") or 0.0), float(snap.get("margin") or 0.0),
    )
    # What the user is told is what they are left with: the closing fee included.
    pct -= close_cost
    pnl -= close_cost * float(snap.get("margin") or 0.0) / 100.0
    if reason == "tp_hit":
        state["last_error"] = None
    elif reason == "overlay_drawdown":
        from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT as _cap
        state["last_error"] = (
            f"Stopped by overlay drawdown kill-switch (≥{_cap:.0f}% of "
            f"margin): PnL ${pnl:,.2f} ({pct:.2f}% of "
            f"${float(snap.get('margin') or 0.0):,.2f} margin)."
        )
    elif reason == "liq_guard":
        state["last_error"] = (
            f"Protective flatten: approaching venue liquidation "
            f"(mark ${float(snap.get('mark') or 0.0):,.4f} vs liq "
            f"${float(snap.get('liq_price') or 0.0):,.4f}). Closed to avoid the "
            f"liquidation penalty. PnL ${pnl:,.2f} ({pct:.2f}% of "
            f"${float(snap.get('margin') or 0.0):,.2f} margin)."
        )
    else:
        state["last_error"] = _session_sl_error(pnl, pct, float(snap.get("margin") or 0.0))
    label = market_label or f"{product}-PERP"

    async def _report(close_res: dict) -> None:
        await _report_session_stop(telegram_id, network, strategy, label, reason, pnl, pct, close_res)

    await _stop_session(
        telegram_id, network, state, strategy, reason=reason, client=client,
        close=close_coro, report=_report, facts=_limit_facts(
            sl_pct, tp_pct, float(snap.get("margin") or 0.0), pnl, held=bool(snap.get("has_position"))),
    )
    return True, None


# How long the Volume controller may take to sell on a stop loss or take profit before the
# session rail does it.
_VOL_EXIT_SECONDS = 60.0


async def _evaluate_vol_rail(telegram_id: int, network: str, state: dict, product: str, client):
    """The session SL/TP of a Volume run. What it sells is sized from the recorded fills
    the result was judged on: ``state`` misses a buy that filled since the last cycle."""
    return await _evaluate_session_pnl_rail(
        telegram_id, network, state, "vol", product,
        client=client,
        close_coro=lambda: run_blocking(
            cleanup_strategy_positions, telegram_id, network,
            {**state, "vol_size_from_fills": bool(state.get("strategy_session_id"))}),
        market_label=_market_label_for_strategy("vol", product, state),
    )


async def _evaluate_dn_result_rail(
    telegram_id: int, network: str, state: dict, product: str, *, client,
) -> tuple[bool, str | None] | None:
    """Session SL/TP of a Delta Neutral run, judged on both legs together, over all its
    cycles, net of funding and every fee, the closing one included. Same contract, reasons
    and messages as ``_evaluate_session_pnl_rail``, which can only value one market: a
    hedge that is flat after a 5% move read -$10 there. Both limits are off unless the
    user set them."""
    from src.nadobro.quant.sltp_overshoot import close_cost_pct, sl_trigger_pct
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct
    from src.nadobro.trading.live_session import get_dn_run_result
    from src.nadobro.trading.session_resolver import resolve_current_strategy_session

    sess = await run_blocking(resolve_current_strategy_session, telegram_id, network, "dn", state=state)
    if not sess:
        return None
    result = await run_blocking_sdk(get_dn_run_result, telegram_id, network, sess, state=state, client=client)
    if result is None:
        return None         # unknown, not zero: the next pass reads again
    # The status card shows these, so it never disagrees with the stop.
    state["dn_result"] = {k: result[k] for k in ("session_pnl", "fees", "volume")}
    margin = result["margin"]
    if margin <= 0:
        return None
    sl_pct, tp_pct = effective_sl_tp_pct("dn", state)
    close_cost = close_cost_pct(result["position_value"], margin)
    pct_net = result["session_pnl_pct_net"]
    pct = pct_net - close_cost              # what the user is left with after the close
    if sl_pct > 0 and pct_net - 1e-9 <= -sl_trigger_pct(sl_pct, close_cost):
        reason = "sl_hit"
    elif tp_pct > 0 and pct + 1e-9 >= tp_pct:
        reason = "tp_hit"
    else:
        return None
    pnl = margin * pct / 100.0
    logger.info(
        "session rail fired reason=%s strategy=dn user=%s: result $%.2f (%.2f%% of $%.2f margin) | "
        "realized $%.2f open $%.2f fees $%.2f close-fee reserve %.2f%%",
        reason, telegram_id, pnl, pct, margin, result["realized_pnl"], result["unrealized_pnl"],
        result["fees"], close_cost,
    )
    state["last_error"] = None if reason == "tp_hit" else _session_sl_error(pnl, pct, margin)
    label = _market_label_for_strategy("dn", product, state)
    await _stop_session(
        telegram_id, network, state, "dn", reason=reason, client=client,
        report=functools.partial(_report_session_stop, telegram_id, network, "dn", label, reason, pnl, pct),
        close=lambda: run_blocking(cleanup_strategy_positions, telegram_id, network, state),
        facts=_limit_facts(sl_pct, tp_pct, margin, pnl),
    )
    return True, None


async def _run_sltp_safety_rails(
    telegram_id: int, network: str, state: dict, strategy: str, product: str, client,
) -> tuple[bool, str | None]:
    """Fast decoupled SL/TP safety pass: the SAME session rails a normal cycle
    runs at its tail (the MM run-duration rail + the %-of-margin session PnL
    rail), WITHOUT the trading tick. Enqueued by the scheduler's
    ``tick_sltp_safety`` and dispatched through the normal per-user job lock, so
    it is serialized with real cycles and never races a concurrent close.

    The per-strategy close_coro / rail set mirrors ``_run_cycle`` exactly
    (grid/rgrid/dgrid/mid + legacy → ``close_all_positions``; vol →
    ``cleanup_strategy_positions``; DN → its own two-leg rail).
    Returns the rail's ``(True, ...)`` when a stop fired, else
    ``(True, _SAFETY_NOOP)`` — a clean, no-op safety pass."""
    if strategy == "dn":
        from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

        rail = None
        if any(limit > 0 for limit in effective_sl_tp_pct(strategy, state)):
            rail = await _evaluate_dn_result_rail(telegram_id, network, state, product, client=client)
        return rail if rail is not None else (True, _SAFETY_NOOP)
    if strategy == "vol":
        rail = await _evaluate_vol_rail(telegram_id, network, state, product, client)
        return rail if rail is not None else (True, _SAFETY_NOOP)
    if strategy in ("grid", "rgrid", "dgrid", "mid"):
        dur_rail = await _evaluate_mm_duration_rail(
            telegram_id, network, state, strategy, product, client=client,
        )
        if dur_rail is not None:
            return dur_rail
    rail = await _evaluate_session_pnl_rail(
        telegram_id, network, state, strategy, product,
        client=client,
        close_coro=lambda: _close_session_product(telegram_id, network, state),
    )
    return rail if rail is not None else (True, _SAFETY_NOOP)


# The settings that hold the size of a run, per strategy.
_MARGIN_KEYS = {
    **dict.fromkeys(("grid", "rgrid", "dgrid", "mid"), ("notional_usd", "cycle_notional_usd")),
    "vol": ("session_margin_usd", "fixed_margin_usd", "notional_usd"),
    "dn": ("fixed_margin_usd",),
}


def _fix_run_margin(strategy: str, state: dict) -> None:
    """Write the margin this run starts with, once. Its SL and TP are a percentage of this
    amount for as long as it runs. Call it when every start rule has settled the size."""
    keys = _MARGIN_KEYS.get(strategy)
    if not keys:
        return
    # A maker run deploys ``cycle_notional_usd`` first; older settings can hold two sizes.
    order = ("cycle_notional_usd", "notional_usd") if "cycle_notional_usd" in keys else (*keys, "notional_usd")
    margin = next((m for m in (_as_amount(state.get(k)) for k in order) if m > 0), 0.0)
    if margin > 0:
        state.update({RUN_MARGIN_KEY: margin, **dict.fromkeys(keys, margin)})


def _as_amount(value: object) -> float:
    try:
        return float(value or 0.0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _run_margin(state: dict) -> float | None:
    """The margin a live run started with, or None when it is not recorded."""
    if (margin := _as_amount(state.get(RUN_MARGIN_KEY))) > 0:
        return margin
    if _normalize_strategy_id(str(state.get("strategy") or "")) != "vol":
        return None
    # A Volume run saved before the margin had its own key.
    from src.nadobro.quant.vol_fee_estimator import clamp_margin_usd

    margin = next((m for m in (_as_amount(state.get(k)) for k in _MARGIN_KEYS["vol"]) if m > 0), 0.0)
    return float(clamp_margin_usd(margin)) if margin > 0 else None


def _merge_saved_settings(telegram_id: int, state: dict) -> None:
    """Apply the latest saved strategy parameters (spreads, SL/TP, etc.) every
    cycle, so edits in the UI take effect without restarting the loop."""
    run_margin = _run_margin(state)
    try:
        strategy_key = str(state.get("strategy") or "").lower()
        if strategy_key:
            from src.nadobro.users.settings_service import get_strategy_settings

            _, cfg = get_strategy_settings(telegram_id, strategy_key)
            if isinstance(cfg, dict):
                from src.nadobro.strategy.strategy_registry import drop_cleared_mm_settings

                drop_cleared_mm_settings(strategy_key, state, cfg)
                for k, v in cfg.items():
                    if k in _STRATEGY_SETTINGS_RUNTIME_BLOCKLIST:
                        continue
                    state[k] = v
    except Exception:
        logger.warning("Failed to merge strategy settings into runtime state for user %s", telegram_id, exc_info=True)
    if run_margin is not None:
        # A run keeps the size it started with, so what its SL and TP are a percentage of
        # stays with it. An edited margin is for the next Start
        # (config-vol-rail-margin-100; owner rule 2026-12-24).
        keys = _MARGIN_KEYS.get(_normalize_strategy_id(str(state.get("strategy") or "")), ())
        state.update({RUN_MARGIN_KEY: run_margin, **dict.fromkeys(keys, run_margin)})


async def _stop_run_of_other_wallet(telegram_id: int, network: str, state: dict) -> None:
    """End a run whose wallet is no longer the linked one. Only its own controller
    is stopped (its adapter still holds the old wallet's client); nothing is sent
    through the newly linked wallet."""
    strategy = _normalize_strategy_id(state.get("strategy"))
    error = _other_wallet_error(state)
    state["last_error"] = f"Stopped: {error}."

    async def _not_ours() -> dict:
        return {"success": False, "error": error}

    async def _report(_close_res: dict) -> None:
        await _notify(
            telegram_id,
            "⚠️ {strategy} on {product} ({network}) was stopped: {error}.",
            strategy=_strategy_display_name(strategy),
            product=str(state.get("product") or "").upper(), network=network, error=error,
        )

    await _stop_session(
        telegram_id, network, state, strategy, reason="wallet_changed", close=_not_ours, report=_report,
    )


def _settle_when_stopped(cycle):
    """End a cycle quietly when its run was stopped while it worked."""
    @functools.wraps(cycle)
    async def _wrapper(telegram_id: int, network: str, state: dict, **kwargs):
        try:
            return await cycle(telegram_id, network, state, **kwargs)
        except _RunNoLongerLive:
            logger.info(
                "run stopped while its cycle was working user=%s network=%s strategy=%s",
                telegram_id, network, state.get("strategy"),
            )
            await asyncio.shield(_spawn_stop_task(telegram_id, network, _settle_stopped_cycle(
                telegram_id, network, state, _normalize_strategy_id(state.get("strategy")), None,
            )))
            return True, None
    return _wrapper


@_settle_when_stopped
async def _run_cycle(
    telegram_id: int, network: str, state: dict, *, nudge: bool = False,
    safety_only: bool = False,
) -> tuple[bool, str | None]:
    try:
        from src.nadobro.strategy.strategy_fsm import PHASE_SCANNING, apply_phase

        apply_phase(state, PHASE_SCANNING, "Strategy cycle started.")
    except Exception:  # policy: degrade-ok(phase indicator is display-only)
        pass
    await run_blocking_db(_merge_saved_settings, telegram_id, state)
    if await run_blocking_db(_is_other_wallet, telegram_id, state.get("wallet_address")):
        # Before anything that reads or closes: every client below is wallet B's.
        await _stop_run_of_other_wallet(telegram_id, network, state)
        return True, None

    # A global pause suspends TRADING. The rails below still run: closing is always
    # allowed, and a stop-loss an admin switched off is no stop-loss
    # (lifecycle-pause-disables-stoploss).
    paused = await run_blocking_db(is_trading_paused)
    if paused:
        state["last_action"] = "maintenance_pause"
        state["last_action_detail"] = "Global trading pause active. Strategy execution is suspended."
        if str(state.get("strategy", "")).lower() == "dn" and float(state.get("auto_close_on_maintenance") or 0) >= 0.5:
            state["last_error"] = "Auto-closed on maintenance pause."

            async def _report_pause(close_res: dict) -> None:
                if close_res.get("success"):
                    await _notify(telegram_id, "Delta Neutral stopped and auto-closed due to maintenance pause.")
                else:
                    await _notify(
                        telegram_id,
                        "Delta Neutral stop triggered, but auto-close cleanup failed. "
                        "Please close manually and check open orders. Error: {error}",
                        error=close_res.get('error', 'unknown'),
                    )

            await _stop_session(
                telegram_id, network, state, "dn", reason="maintenance_pause", report=_report_pause,
                close=lambda: run_blocking(
                    close_delta_neutral_legs,
                    telegram_id,
                    str(state.get("product") or ""),
                    network,
                    float(state.get("slippage_pct") or 1.0),
                    "dn",
                    state.get("strategy_session_id"),
                ),
            )
            return True, "maintenance_pause"
        await _save_cycle_state(telegram_id, network, state)
    user = await run_blocking(get_user, telegram_id)
    if not user:
        if not await _claim_run_stop(telegram_id, network, state):
            raise _RunNoLongerLive()
        await run_blocking_db(_finalize_session, state, stop_reason="user_deleted")
        return True, None
    if user.network_mode.value != network:
        state["last_error"] = f"Stopped because active mode switched to {user.network_mode.value}"
        if not await _claim_run_stop(telegram_id, network, state):
            raise _RunNoLongerLive()
        await run_blocking_db(_finalize_session, state, stop_reason="mode_switch")
        # This stand-down cancels nothing on the venue (only reachable by racing
        # the fail-closed switch): record it so Stop / /stop_all / the next switch
        # sweep whatever the run left resting.
        await run_blocking_db(
            pending_cleanup.record_failed, telegram_id, network, state,
            "mode_switch", "loop stood down without a venue cancel",
        )
        await run_endings.tell(
            run_endings.RunEnding(
                telegram_id, network, int(state.get("strategy_session_id") or 0), "mode_switch", closed=False),
            functools.partial(
                _notify, telegram_id,
                "Stopped {strategy} loop on {network}: active mode changed to {new_mode}.",
                strategy=state.get('strategy', '').upper(), network=network, new_mode=user.network_mode.value,
            ))
        return True, None

    strategy = _normalize_strategy_id(state.get("strategy"))
    state["strategy"] = strategy
    if strategy == "bro":
        cleanup_res = await run_blocking(_migrate_legacy_bro_state, telegram_id, network, state)
        if not cleanup_res.get("success"):
            return False, str(cleanup_res.get("error") or "Legacy Alpha Agent cleanup failed")[:300]
        return True, None

    last_run = _safe_last_run_ts(state.get("last_run_ts"))
    # Option 1: honour the per-strategy effective cadence (fast for rgrid/mid).
    # This in-cycle guard would otherwise skip every accelerated cycle back to
    # the raw 60s interval and silently defeat the faster scheduler cadence.
    # AUDIT-MM-2026-07-14 #4: a fill-NUDGED cycle uses a 1s minimum gap instead
    # of the full interval — reacting before the next scheduled tick is the
    # nudge's entire purpose, and this gate was silently discarding every
    # nudged cycle as "skipped_interval". Overlap safety is unchanged (the
    # per-user job lock upstream serializes cycles).
    interval = effective_interval_seconds(strategy, int(state.get("interval_seconds") or 60))
    gate_seconds = 1.0 if nudge else interval
    # A safety-only pass (the decoupled fast SL/TP poll) must bypass the trading
    # interval gate — its whole purpose is to check the rail BETWEEN normal
    # cycles — and it must not update last_run_ts (it returns before the trading
    # tick), so the strategy's own cadence is unchanged.
    if not paused and not safety_only and last_run > 0 and time.time() - last_run < gate_seconds:
        return True, "skipped_interval"

    product = state.get("product", "BTC")
    if _is_legacy_vol_perp_state(state):
        return await _retire_legacy_vol_perp_state(telegram_id, network, state)

    if strategy == "bro":
        client = await run_blocking(get_user_nado_client, telegram_id)
        if not client:
            client = await run_blocking(get_user_readonly_client, telegram_id)
        if not client:
            raise RuntimeError("Wallet client unavailable")
        if hasattr(client, "network") and client.network != network:
            raise RuntimeError(f"Network mismatch: expected {network}, got {client.network}")
        with timed_metric("runtime.strategy.dispatch.bro"):
            result = await run_blocking(
                _dispatch_strategy,
                strategy, telegram_id, network, state,
                client, 0.0, 0, "MULTI", [],
            )
        prev_runs = int(state.get("runs") or 0)
        state["last_run_ts"] = time.time()
        bro_action = result.get("action", "")
        bro_detail = result.get("detail", "")
        bro_confidence = result.get("confidence", 0)
        state["runs"] = prev_runs + 1
        state["last_error"] = result.get("error") or result.get("order_error")
        state["last_action"] = bro_action
        state["last_action_detail"] = bro_detail[:200] if bro_detail else ""
        _update_order_observability(state, result)
        await _save_cycle_state(telegram_id, network, state)
        if prev_runs == 0 or bro_action in ("open_long", "open_short", "close", "emergency_flatten", "blocked"):
            if bro_action == "hold":
                await _notify(
                    telegram_id,
                    "🧠 Alpha Agent cycle #{cycle} ({network}): "
                    "HOLD — {detail}\n"
                    "Confidence: {confidence} | Next scan in {interval}s",
                    cycle=state['runs'], network=network, detail=bro_detail[:150],
                    confidence=f"{bro_confidence:.0%}", interval=int(state.get('interval_seconds', 300)),
                )
            elif bro_action in ("open_long", "open_short"):
                side_label = "LONG 📈" if bro_action == "open_long" else "SHORT 📉"
                await _notify(
                    telegram_id,
                    "🧠 Alpha Agent cycle #{cycle} ({network}): "
                    "{side} — {detail}",
                    cycle=state['runs'], network=network, side=side_label, detail=bro_detail[:150],
                )
            elif bro_action == "blocked":
                await _notify(
                    telegram_id,
                    "🧠 Alpha Agent cycle #{cycle} ({network}): "
                    "Blocked — {detail}",
                    cycle=state['runs'], network=network, detail=bro_detail[:150],
                )
            elif bro_action:
                await _notify(
                    telegram_id,
                    "🧠 Alpha Agent cycle #{cycle} ({network}): "
                    "{action} — {detail}",
                    cycle=state['runs'], network=network, action=bro_action.upper(), detail=bro_detail[:150],
                )
        elif bro_action == "hold" and state["runs"] % 6 == 0:
            await _notify(
                telegram_id,
                "🧠 Alpha Agent update ({network}): Still scanning, {cycles} cycles run. "
                "Last: HOLD — {detail}",
                network=network, cycles=state['runs'], detail=bro_detail[:100],
            )
        logger.info(
            "Alpha Agent cycle #%d for user %s: action=%s confidence=%.2f detail=%s",
            state["runs"], telegram_id, bro_action, bro_confidence, bro_detail[:100],
        )

        # Increment bro session metrics
        session_id = state.get("strategy_session_id")
        if session_id:
            try:
                orders = 1 if bro_action in ("open_long", "open_short", "close") else 0
                filled = orders if result.get("success") else 0
                await run_blocking(
                    increment_session_metrics,
                    int(session_id),
                    cycles=1,
                    orders_placed=orders,
                    orders_filled=filled,
                    pnl=float(result.get("pnl", 0) or 0),
                    volume=float(result.get("placed_notional_usd", 0) or 0),
                )
            except Exception as e:
                logger.warning(
                    "session metrics not recorded for session %s — "
                    "cycle/PnL/volume counters will undercount: %s",
                    session_id, e,
                )

        if not result.get("success", True):
            return False, str(result.get("error") or result.get("order_error") or "unknown")[:300]
        return True, None

    dn_pair = get_dn_pair(product, network=network, client=None) if strategy == "dn" else {}
    if strategy == "vol":
        prod = normalize_volume_spot_symbol(str(product or ""))
        product_id = get_spot_product_id(prod, network=network)
    else:
        product_id = int(dn_pair.get("perp_product_id")) if dn_pair.get("perp_product_id") is not None else get_product_id(product, network=network)
    if product_id is None:
        raise RuntimeError(f"Invalid product '{product}'")

    # Use signing client so strategies can cancel orders and perform writes.
    # Falls back to readonly if signing client isn't available (read-only mode).
    # LOOP-STARVATION fix: these per-cycle VENUE reads go on the SDK pool, NOT
    # the 8-worker MISC pool. The MISC pool is the interactive click path's pool
    # (get_user, render helpers); a fleet of concurrent strategy cycles holding
    # MISC workers for the ~30s SDK timeout chain was queueing button taps
    # behind them (FIFO) — the ~100s tap latency in the callback.total SLO.
    client = await run_blocking_sdk(get_user_nado_client, telegram_id)
    if not client:
        client = await run_blocking_sdk(get_user_readonly_client, telegram_id)
    if not client:
        raise RuntimeError("Wallet client unavailable")

    if safety_only:
        # Decoupled fast SL/TP safety poll (SLTP-FAST-POLL): run ONLY the session
        # rails — no engine tick, no re-quote — so a high-leverage drawdown is
        # caught between the strategy's normal (slower) cycles. Dispatched through
        # the same per-user job lock as real cycles, so it never races a
        # concurrent close, and it left last_run_ts untouched above so trading
        # cadence is unchanged.
        return await _run_sltp_safety_rails(
            telegram_id, network, state, strategy, product, client
        )
    if paused:
        ok, detail = await _run_sltp_safety_rails(telegram_id, network, state, strategy, product, client)
        return ok, ("maintenance_pause" if _is_quiet_safety_pass(ok, detail) else detail)

    # Per-cycle reads: the mid always; the product's open orders ONLY for the
    # legacy dispatch path (the one consumer of the list), fetched lazily right
    # before it. Engine strategies used to gather an open-orders read with the mid
    # every cycle and never use it (audit 2026-09-27, F5: 2 gateway weight per
    # cycle, ~48% of a D-Grid session's gateway weight). It was a refresh=False
    # read whose only side effect was warming the 5s client cache: the engine
    # adapter's polls are refresh=True (they bypass that cache), and the rail's
    # DB-count fallback re-reads on a miss, so dropping it can never add weight
    # nor change what any DENIED-vs-EMPTY path sees.
    async def _fetch_mid() -> float:
        with timed_metric("runtime.market_price.fetch"):
            if strategy == "vol":
                try:
                    _mp = await asyncio.wait_for(
                        run_blocking_sdk(client.get_market_price, product_id),
                        timeout=_vol_call_timeout_seconds(),
                    )
                except asyncio.TimeoutError:
                    raise RuntimeError("VOL market price call timed out")
            else:
                _mp = await run_blocking_sdk(client.get_market_price, product_id)
        return float(_mp.get("mid") or 0.0)

    async def _fetch_open_orders():
        with timed_metric("runtime.open_orders.fetch"):
            if strategy == "vol":
                try:
                    return await asyncio.wait_for(
                        run_blocking_sdk(client.get_open_orders, product_id),
                        timeout=_vol_call_timeout_seconds(),
                    )
                except asyncio.TimeoutError:
                    raise RuntimeError("VOL open-orders call timed out")
            return await run_blocking_sdk(client.get_open_orders, product_id)

    open_orders = None
    mid = await _fetch_mid()
    if mid <= 0:
        raise RuntimeError("Could not fetch market price")

    reference_price = float(state.get("reference_price") or 0.0)
    if reference_price <= 0:
        state["reference_price"] = mid
        await _save_cycle_state(telegram_id, network, state)
        reference_price = mid

    # TWAP fast-move pause (Phase 3): for the passive quoting modes, skip this
    # cycle's re-quote when the price moved too fast (opt-in via twap_pause_move_bp).
    mm_twap_paused = False
    if strategy in _TWAP_PAUSE_STRATEGIES:
        _prev_twap_paused = bool(state.get("twap_paused"))
        mm_twap_paused = _twap_should_pause(state, strategy, mid)
        await _save_cycle_state(telegram_id, network, state)
        if mm_twap_paused and not _prev_twap_paused:
            await _notify(
                telegram_id,
                "⏸ {strategy} paused new quotes on {product} ({network}) — price moved "
                "too fast this cycle. Resting orders stay; quoting resumes when it settles.",
                strategy=strategy.upper(), product=product, network=network,
            )
        elif _prev_twap_paused and not mm_twap_paused:
            await _notify(
                telegram_id,
                "▶️ {strategy} resumed quoting on {product} ({network}) — price settled.",
                strategy=strategy.upper(), product=product, network=network,
            )

    if strategy not in ("grid", "rgrid", "dgrid", "mid", "dn", "vol"):
        # Legacy/directional strategies: same margin-based session-PnL rail as
        # the engine strategies (was a leverage-blind, direction-blind % price
        # move from a reference price — wrong units and would fire on favourable
        # moves too).
        rail = await _evaluate_session_pnl_rail(
            telegram_id, network, state, strategy, product,
            client=client,
            close_coro=lambda: _close_session_product(telegram_id, network, state),
        )
        if rail is not None:
            return rail

    from src.nadobro.strategy.engine_runtime import (
        ENGINE_MAPPED_STRATEGIES, engine_v2_enabled, run_engine_cycle,
    )

    if engine_v2_enabled() and strategy in ENGINE_MAPPED_STRATEGIES:
        # Engine v2 owns execution for this strategy (feature-gated).
        with timed_metric(f"runtime.strategy.engine.{strategy}"):
            if mm_twap_paused:
                # Skip the controller tick (no re-quote/re-anchor) this cycle;
                # resting orders stay put. The SL + duration rails below still
                # run, so safety is never paused — only quoting.
                result = {
                    "success": True, "action": "twap_paused",
                    "strategy": strategy, "paused_reason": "fast_move",
                }
            else:
                if not await run_blocking_db(is_run_live, telegram_id, network, state):
                    raise _RunNoLongerLive()       # stopped while we read the market
                result = await run_engine_cycle(
                    telegram_id, network, state, client, mid, product, product_id
                )
        # Real per-cycle order counts. run_engine_cycle returns the controller's
        # CUMULATIVE placed/filled/cancelled; convert to this-cycle deltas so the
        # log / "orders placed" notify / session metrics report actual activity
        # (the cycle result otherwise carries no count -> always 0). The
        # cumulative is then re-accumulated into order_observability for /status.
        if isinstance(result, dict) and isinstance(result.get("order_counts"), dict):
            _counts = result["order_counts"]
            _prev = state.get("_engine_order_counts_prev") or {}
            for _k in ("orders_placed", "orders_filled", "orders_cancelled"):
                _cum = int(_counts.get(_k, 0) or 0)
                _p = int(_prev.get(_k, 0) or 0)
                # Guard a worker restart resetting the cumulative below prev.
                result[_k] = (_cum - _p) if _cum >= _p else _cum
            state["_engine_order_counts_prev"] = {
                _k: int(_counts.get(_k, 0) or 0)
                for _k in ("orders_placed", "orders_filled", "orders_cancelled")
            }
        # Gate visibility (2026-07-31): persist the live quote-gate verdict so
        # /status can show "Quoting: PAUSED (…)" instead of a green "Last
        # cycle: OK" while the strategy sits dark. engine_diag carries the
        # controller's verdict every cycle; "since" only moves on a flip. The
        # keys ride the state saves already on this path (telemetry block /
        # end-of-cycle observability save).
        _gate_diag = result.get("engine_diag") if isinstance(result, dict) else None
        if isinstance(_gate_diag, dict) and _gate_diag.get("gate_verdict"):
            _gate_v = str(_gate_diag.get("gate_verdict") or "")
            if state.get("mm_gate_verdict") != _gate_v:
                state["mm_gate_since_ts"] = time.time()
            state["mm_gate_verdict"] = _gate_v
            state["mm_gate_reason"] = str(_gate_diag.get("gate_reason") or "")
        # Regime-gate flip: tell the user once per transition. Pause never
        # touches open positions — exits/close legs keep managing; only NEW
        # opening quotes wait for the range to return.
        gate_event = result.get("gate_event") if isinstance(result, dict) else None
        if gate_event:
            from src.nadobro.engine.routines.regime_gate import (
                GATE_REASON_HUMAN as _gate_reasons,
            )
            if str(gate_event.get("state")) == "PAUSE":
                await _notify(
                    telegram_id,
                    "⏸ {strategy} paused new quotes on {product} ({network}) — {why}.\n"
                    "Open positions and exits keep running; quoting resumes "
                    "automatically when the market ranges again.",
                    strategy=strategy.upper(), product=product, network=network,
                    why=_gate_reasons.get(str(gate_event.get("reason")), "unfavourable regime"),
                )
            else:
                await _notify(
                    telegram_id,
                    "▶️ {strategy} resumed quoting on {product} ({network}) — "
                    "market is ranging again.",
                    strategy=strategy.upper(), product=product, network=network,
                )
        # Dynamic Grid telemetry: persist live phase / variance / realized-move
        # so /status reflects reality (it previously always read GRID / 0.00 /
        # 0.0bp because nothing ever wrote these keys).
        # Grid / Reverse / Dynamic telemetry: persist live phase / variance /
        # anchor / side / reset so /status reflects reality (it previously read
        # GRID / 0.00 / 0.0bp / Anchor n/a / Side NONE because nothing wrote
        # these keys). dgrid_metrics also carries the shared grid_* block.
        _telemetry: dict = {}
        if isinstance(result, dict):
            _telemetry.update(result.get("dgrid_metrics") or {})
            _telemetry.update(result.get("grid_metrics") or {})
        # Self-heal: R-Grid used to run the D-Grid engine, so live R-Grid sessions
        # carry dgrid_phase / dgrid_variance_ratio in bot_state from before the
        # split. Nothing overwrites them now (the keys are only copied when
        # present), so a stale "DGRID phase: grid (var ratio 0.97)" would sit on
        # R-Grid's /status card forever. Drop them on the first cycle instead.
        _stale_dgrid = [
            _k for _k in ("dgrid_phase", "dgrid_variance_ratio", "dgrid_realized_move_bp",
                          "dgrid_reset_threshold_bp")
            if strategy != "dgrid" and _k in state and _k not in _telemetry
        ]
        if _telemetry or _stale_dgrid:
            for _k in _stale_dgrid:
                state.pop(_k, None)
            # The card/order-monitor read every one of these out of state (see
            # _bot_status_payload + formatters). Six of them were emitted by the
            # controllers and then never copied here, so the soft-reset levels, the
            # engaged flag, the net base and the two exposure legs rendered as
            # 0 / False / n/a for every grid-family session.
            for _k in ("dgrid_phase", "dgrid_variance_ratio", "dgrid_realized_move_bp",
                       "dgrid_reset_threshold_bp", "grid_anchor_price", "grid_reset_side",
                       "grid_drift_from_anchor_pct", "grid_reset_active",
                       "grid_mode", "grid_reset_threshold_bp", "grid_soft_reset_engaged",
                       "grid_reset_up_price", "grid_reset_down_price", "grid_net_base",
                       "grid_buy_exposure_price", "grid_sell_exposure_price",
                       # trigger Reverse Grid ladder + D-Grid baseline (2026-09-16)
                       "grid_rungs_armed", "grid_rungs_per_side", "grid_step_bp",
                       "grid_stop_level", "grid_trail_armed", "dgrid_venue_baseline",
                       "grid_venue_baseline", "grid_stop_digest", "grid_trigger_digests"):
                if _k in _telemetry:
                    state[_k] = _telemetry[_k]
            await _save_cycle_state(telegram_id, network, state)
        # Dynamic Grid flip: GRID<->RGRID is a directional change the user must
        # see — the old position was just closed (reduce-only) and the opposite
        # side armed. One message per flip.
        dgrid_event = result.get("dgrid_event") if isinstance(result, dict) else None
        if dgrid_event:
            # Dynamic Grid only. R-Grid used to share DynamicGridController and so
            # inherited these flip messages for a mode that has no phases at all;
            # it now runs its own exposure-anchored controller (engine_runtime
            # CONTROLLER_REGISTRY) and never emits a dgrid_event.
            #
            # The reason describes the DECISION, not the raw sign of drift — see
            # dgrid_flip_reason. The side is named from the phase we switch TO.
            _to_phase = str(dgrid_event.get("to", "")).lower()
            await _notify(
                telegram_id,
                "🔄 {mode} switched {frm} → {to} on {product} ({network}) — "
                "{why} (variance ratio {vr}). Previous position closed; "
                "now quoting {book}.",
                mode=_STRATEGY_DISPLAY_NAMES.get(str(strategy).lower(), str(strategy).upper()),
                frm=str(dgrid_event.get("from", "")).upper(),
                to=str(dgrid_event.get("to", "")).upper(),
                book=("the trend follower" if _to_phase == "rgrid" else "the LONG ladder"),
                product=product, network=network,
                why=dgrid_flip_reason(dgrid_event),
                vr=str(dgrid_event.get("variance_ratio", "")),
            )
        # Delta Neutral execution alerts: a hedge that is no longer a hedge
        # must NEVER be silent. One message per event, with the consequence.
        for dn_event in (result.get("dn_events") or []) if isinstance(result, dict) else []:
            kind = str(dn_event.get("kind") or "")
            detail = str(dn_event.get("detail") or "")
            dn_messages = {
                "leg_rollback": (
                    "⚠️ Delta Neutral on {product} ({network}): one leg failed to open — "
                    "rolling the other back so you are not left directional.\n{detail}"
                ),
                "open_waiting": (
                    "⏳ Delta Neutral on {product} ({network}): your current positions on Nado could "
                    "not be read, so the hedge has not been opened yet. The bot keeps trying.\n{detail}"
                ),
                "leg_dead": (
                    "⚠️ Delta Neutral on {product} ({network}): one leg of your hedge died — "
                    "closing both legs now to avoid directional exposure.\n{detail}"
                ),
                "close_stuck": (
                    "🚨 Delta Neutral on {product} ({network}): the exit is taking longer than "
                    "expected — the bot keeps retrying every cycle.\n{detail}"
                ),
                "residual_exposure": (
                    "🚨 Delta Neutral on {product} ({network}): a position remainder could not be "
                    "flattened after 3 attempts — check your positions.\n{detail}"
                ),
                "funding_flip": (
                    "💹 Delta Neutral on {product} ({network}): funding flipped unfavorable after the "
                    "minimum hold — closing both legs to stop paying funding.\n{detail}"
                ),
            }
            template = dn_messages.get(kind)
            if template:
                await _notify(
                    telegram_id, template,
                    product=product, network=network, detail=detail,
                )
    elif strategy in ENGINE_MAPPED_STRATEGIES:
        # BUG-BR-1 fix: engine-mapped strategy but engine disabled. The
        # legacy run_cycle path was removed, so this would silently no-op
        # every cycle. Surface a clear error in the result + log so the
        # operator notices.
        logger.critical(
            "engine-mapped strategy '%s' invoked with engine_v2 DISABLED for user %s on %s; "
            "legacy dispatch path was removed — strategy will not place orders",
            strategy, telegram_id, network,
        )
        result = {
            "success": False,
            "error": f"engine_v2 disabled and strategy '{strategy}' has no legacy dispatch path",
            "action": "engine_disabled_noop",
            "strategy": strategy,
        }
    else:
        # The legacy dispatch is the only consumer of the open-orders list; read it
        # here, after its session-PnL rail may have returned (a rail exit never
        # pays for an unused read) and never on the engine path.
        if open_orders is None:
            open_orders = await _fetch_open_orders()
        with timed_metric(f"runtime.strategy.dispatch.{strategy}"):
            if strategy == "vol":
                try:
                    result = await asyncio.wait_for(
                        run_blocking(
                            _dispatch_strategy,
                            strategy, telegram_id, network, state,
                            client, mid, product_id, product, open_orders,
                        ),
                        timeout=max(_vol_call_timeout_seconds(), 20.0),
                    )
                except asyncio.TimeoutError:
                    raise RuntimeError("VOL strategy dispatch timed out")
            else:
                result = await run_blocking(
                    _dispatch_strategy,
                    strategy, telegram_id, network, state,
                    client, mid, product_id, product, open_orders,
                )

    if strategy in ("grid", "rgrid", "dgrid", "mid"):
        # MM run-duration (participation/TWAP): hard cap for Mid/D-Grid, soft
        # target for Grid/R-Grid. Checked before the SL rail so an expired run
        # finalizes cleanly.
        dur_rail = await _evaluate_mm_duration_rail(
            telegram_id, network, state, strategy, product, client=client,
        )
        if dur_rail is not None:
            return dur_rail
        # Session SL/TP on live Nado PnL (% of margin). Replaces the dead
        # ``result["action"] == grid_stop_loss_hit | grid_take_profit_hit |
        # circuit_breaker`` / "session notional cap reached" branches: the engine
        # (run_engine_cycle) only ever returns action="engine_ticked", so none of
        # those ever fired and the session SL/TP never triggered.
        rail = await _evaluate_session_pnl_rail(
            telegram_id, network, state, strategy, product,
            client=client,
            close_coro=lambda: _close_session_product(telegram_id, network, state),
        )
        if rail is not None:
            return rail
    if strategy == "vol":
        # NO-EXPOSED-POSITION (2026-07-31): fold THIS cycle's vol counters into
        # state BEFORE the rail can fire. The rail's close path sizes its spot
        # sweep from state (vol_close_size / vol_entry_size via
        # _volume_spot_managed_size); merging afterwards meant a stop that
        # tripped on the same cycle as the first buy fill swept against a stale
        # 0, sold nothing, and still reported "positions closed" — leaving the
        # base sitting in the user's wallet. Merging is idempotent, and the
        # merge below still runs for the non-rail path.
        _merge_vol_order_counters(state, result)
        # The controller judges the same SL and TP and sells what it holds itself: let it
        # finish. The rail takes over an exit that does not get done, and judges every
        # cycle in which the controller found nothing or did not tick.
        exiting = time.time() - float(state.get("vol_exit_since") or 0.0) < _VOL_EXIT_SECONDS
        done = isinstance(result, dict) and result.get("done")
        rail = None if exiting or done else await _evaluate_vol_rail(
            telegram_id, network, state, product, client)
        if rail is not None:
            return rail
    if strategy == "dn" and not result.get("done"):
        # Never _evaluate_session_pnl_rail: it values one market, so an ordinary price
        # move looked like a full loss and closed a hedge that had lost nothing.
        rail = await _evaluate_dn_result_rail(telegram_id, network, state, product, client=client)
        if rail is not None:
            return rail

    # VOL-LOOP completion: the engine controller finished its work (e.g. Volume
    # reached its target volume / cycle cap) and signalled result["done"].
    # Finalize the session and tear the engine down — otherwise the strategy
    # would sit "running" forever (the old idle-in-'done'-phase bug).
    if isinstance(result, dict) and result.get("done"):
        reason = str(result.get("stop_reason") or "completed")
        # The controller's names for the user's two numbers; everything stored and shown
        # uses the names of the shared rail.
        reason = {"session_loss_limit": "sl_hit", "take_profit": "tp_hit"}.get(reason, reason)
        # VOL-DONE-NO-SWEEP (self-review 2026-07-31): the controller can
        # self-complete while STILL HOLDING base — _complete("unsold_inventory")
        # means exactly that. This branch finalized the session and tore the
        # engine down without ever sweeping, stranding the position in the
        # user's wallet permanently. Flatten FIRST, then finalize. The sweep is
        # sized from vol_open_base (what the bot actually still holds), so a
        # normal completion that ended flat is a no-op and can never touch the
        # user's own spot balance.
        if strategy == "vol":
            _merge_vol_order_counters(state, result)
        state["last_action"] = "engine_completed"
        market_label = _market_label_for_strategy(strategy, product, state)
        from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

        vol_usd = result.get("session_volume_usd")
        margin = _run_margin(state) or 0.0
        pnl = float(result.get("vol_result_usd") or 0.0)
        pct = pnl / margin * 100.0 if margin > 0 else 0.0
        if reason == "sl_hit":
            state["last_error"] = _session_sl_error(pnl, pct, margin)

        async def _report_done(close_res: dict) -> None:
            if reason in ("sl_hit", "tp_hit"):
                await _report_session_stop(
                    telegram_id, network, strategy, market_label, reason, pnl, pct, close_res)
                return
            fmt = dict(
                strategy=_strategy_display_name(strategy), market=market_label,
                network=network, reason=reason.replace("_", " "),
            )
            if not close_res.get("success"):
                await _notify(
                    telegram_id,
                    "⚠️ {strategy} completed on {market} ({network}) — {reason}, but selling what it still "
                    "held could not be confirmed. Please check your balance on Nado. Error: {error}",
                    error=str(close_res.get("error") or close_res.get("errors") or "unknown"), **fmt,
                )
            elif reason in ("buy_spawn_failed", "sell_spawn_failed"):
                await _notify(
                    telegram_id,
                    "⚠️ {strategy} stopped on {market} ({network}) before it was done: it could not place "
                    "its next order. Volume traded: ${vol}. Start it again to go on.",
                    vol=f"{float(vol_usd or 0):,.0f}", **fmt,
                )
            elif vol_usd:
                await _notify(
                    telegram_id,
                    "✅ {strategy} completed on {market} ({network}) — {reason}. "
                    "Volume traded: ${vol}.",
                    vol=f"{float(vol_usd):,.0f}", **fmt,
                )
            else:
                await _notify(
                    telegram_id,
                    "✅ {strategy} completed on {market} ({network}) — {reason}.",
                    **fmt,
                )

        await _stop_session(
            telegram_id, network, state, strategy, reason=reason, client=client, report=_report_done,
            close=(
                (lambda: run_blocking(cleanup_strategy_positions, telegram_id, network, state))
                if strategy == "vol" else None
            ),
            finalize_after_close=True,
            facts=(_limit_facts(*effective_sl_tp_pct(strategy, state), margin, pnl)
                   if reason in ("sl_hit", "tp_hit") else None),
        )
        return True, None

    prev_runs = int(state.get("runs") or 0)
    state["last_run_ts"] = time.time()
    state["runs"] = prev_runs + 1
    cycle_error = result.get("error") or result.get("order_error")
    state["last_error"] = cycle_error
    state["last_error_category"] = _categorize_runtime_error(cycle_error) if cycle_error else ""
    state["last_action"] = result.get("action", "cycle")
    state["last_action_detail"] = str(result.get("detail", ""))[:200]
    _merge_vol_order_counters(state, result)
    _update_order_observability(state, result)
    await _save_cycle_state(telegram_id, network, state)
    drift_seconds = max(0.0, state["last_run_ts"] - last_run - interval) if last_run > 0 else 0.0
    if drift_seconds > 0:
        record_metric("runtime.cycle_drift_ms", drift_seconds * 1000.0)

    # Notify user on first successful cycle with order placement confirmation
    orders_placed = int(result.get("orders_placed", 0))
    if prev_runs == 0 and result.get("success", True):
        market_label = _market_label_for_strategy(strategy, product, state)
        if orders_placed > 0:
            await _notify(
                telegram_id,
                "{strategy} is live on {market} ({network}) — {n} order(s) placed.",
                strategy=_strategy_display_name(strategy), market=market_label,
                network=network, n=orders_placed,
            )
        else:
            reason = result.get("reason") or result.get("detail") or result.get("action") or "waiting for conditions"
            reason = str(reason)
            # HUMANIZE-CYCLE1 (2026-07-31): "engine_ticked" is an internal
            # action name, not an explanation — users read it as a fault code.
            # Name the regime gate when it is the actual blocker; otherwise
            # translate the known action names into plain language.
            _diag1 = result.get("engine_diag") if isinstance(result, dict) else None
            if isinstance(_diag1, dict) and _diag1.get("gate_paused"):
                from src.nadobro.engine.routines.regime_gate import GATE_REASON_HUMAN, gate_resume_text
                from src.nadobro.i18n import get_user_language, localize_text

                _reason_key = str(_diag1.get("gate_reason") or "")
                _lang = get_user_language(telegram_id)
                _why = localize_text(GATE_REASON_HUMAN.get(_reason_key, "unfavourable regime"), _lang)
                reason = f"{_why}. {localize_text(gate_resume_text(_reason_key), _lang)}"
            elif reason in ("engine_ticked", "engine_completed"):
                reason = "no quoting opportunity this cycle; the engine keeps watching"
            await _notify(
                telegram_id,
                "{strategy} cycle #1 on {market} ({network}): no orders placed — {reason}",
                strategy=_strategy_display_name(strategy), market=market_label,
                network=network, reason=str(reason)[:300],
            )

    # Surface persistent order-placement failures (cycles 2-5)
    if 1 <= prev_runs <= 4 and result.get("success", True) and orders_placed == 0:
        reason = result.get("reason") or result.get("detail") or result.get("action") or ""
        if reason and reason not in ("below threshold", "wait", "waiting"):
            logger.warning(
                "%s cycle #%d for user %s: 0 orders placed — %s",
                strategy, prev_runs + 1, telegram_id, reason,
            )

    # NO_ORDERS_AUDIT-FIX-DIAG: one services-stream line per grid-family cycle
    # carrying the decisive "why no orders" facts (gate verdict/reason, candle
    # feed, mid, active executors, spawn-refusal reason). The controllers log
    # these under engine.controllers; surface them here so a silent no-orders
    # run is pinpointable from the same log stream as the cycle messages.
    _diag = result.get("engine_diag") if isinstance(result, dict) else None
    if _diag:
        # Render controller-specific telemetry as "n/a" when the controller
        # doesn't expose it (Momentum/taker & Mid have no candle/mid/phase/vr),
        # and always name the controller — so a "no orders" line is read
        # against the RIGHT controller instead of misdiagnosed as a starved
        # grid from getattr defaults.
        def _dv(key):
            return _diag[key] if key in _diag else "n/a"
        logger.info(
            "engine_diag user=%s strategy=%s controller=%s active=%s gate=%s/%s "
            "candles=%s mid=%s phase=%s vr=%s spawn_refused=%s "
            "move_bp=%s reset_bp=%s anchor=%s",
            telegram_id, strategy, _diag.get("controller") or "?",
            _diag.get("active_executors"),
            _diag.get("gate_verdict"), _diag.get("gate_reason") or "-",
            _dv("candle_count"), _dv("mid"), _dv("phase"),
            _dv("variance_ratio"), _diag.get("spawn_refused") or "-",
            _dv("move_bp"), _dv("reset_bp"), _dv("anchor"),
        )

    # Increment strategy session metrics from cycle result
    session_id = state.get("strategy_session_id")
    if session_id and result.get("success", True):
        try:
            await run_blocking(
                increment_session_metrics,
                int(session_id),
                cycles=1,
                orders_placed=orders_placed,
                orders_filled=int(result.get("orders_filled", 0)),
                orders_cancelled=int(result.get("orders_cancelled", 0)),
                volume=float(
                    result.get("placed_notional_usd", 0)
                    or result.get("cycle_placed_notional_usd", 0)
                    or 0
                ),
            )
        except Exception as e:
            logger.warning(
                "session metrics not recorded — cycle/PnL/volume counters will undercount: %s",
                e,
            )
        # Engine strategies don't carry fill data on the cycle result (fills are
        # bridged to trades_<network> by DbTradeRecorder). Periodically refresh
        # the running session's volume/fees/PnL/funding from the trade rows so
        # the session row stays live mid-run instead of only catching up at
        # finalize. Throttled (every 6th cycle) and offloaded via run_blocking
        # so we don't add a per-cycle synchronous DB round-trip to the event
        # loop — /mm_status reads live numbers on-demand regardless, and
        # _finalize_session always does the authoritative pass at stop.
        try:
            from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

            if (
                prev_runs % 6 == 0
                and _normalize_strategy_id(str(state.get("strategy") or "")) in ENGINE_MAPPED_STRATEGIES
            ):
                _net = _resolve_session_network(state)
                _sid = int(session_id)

                def _live_session_refresh():
                    from src.nadobro.models.database import (
                        rollup_engine_session_pnl_funding,
                        rollup_session_from_trades,
                    )

                    rollup_session_from_trades(_sid, _net)
                    rollup_engine_session_pnl_funding(_sid, _net)

                await run_blocking(_live_session_refresh)
        except Exception as e:
            logger.debug("live engine session refresh skipped #%s: %s", session_id, e)

    if not result.get("success", True):
        error_msg = _format_cycle_failure_error(strategy, result)
        return False, error_msg
    return True, None
