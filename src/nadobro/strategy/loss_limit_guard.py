"""Scheduler job behind the account loss limits (``trading/loss_limits.py``).

Every ``NADO_LOSS_LIMIT_POLL_SECONDS`` it reads the account value of each account
that has limits on, records it, and acts when a limit is newly hit: tells the owner,
and — only when they chose ``close`` — stops the automation on that network and
closes what is open. Everything else in the bot just asks ``loss_limits`` whether
new exposure is allowed, so a hit takes effect even if this job is slow.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Optional

from src.nadobro.core.async_utils import run_blocking, run_blocking_db, run_blocking_sdk
from src.nadobro.db import query_all
from src.nadobro.trading import loss_limits

logger = logging.getLogger(__name__)

_ACCOUNT_TIMEOUT_SECONDS = 25.0
_CONCURRENCY = 4
_DEFAULT_ACCOUNTS_LIMIT = 500
# A failing close-out is retried on every pass; the owner hears about it this often.
_CLOSE_FAILURE_NOTICE_SECONDS = 600.0

_last_close_notice: dict[tuple[int, str], float] = {}
_closing: dict[tuple[int, str], asyncio.Task] = {}
_reason_before: dict[tuple[int, str], Optional[str]] = {}


def accounts_with_limits() -> list[tuple[int, str]]:
    """``(telegram_id, network)`` of every account to watch."""
    accounts: set[tuple[int, str]] = set()
    rows = query_all(
        "SELECT key, value FROM bot_state WHERE key LIKE %s", (f"{loss_limits.CONFIG_PREFIX}%",),
    )
    own_settings: set[tuple[int, str]] = set()
    for row in rows or []:
        try:
            uid, network = str(row["key"])[len(loss_limits.CONFIG_PREFIX):].split(":", 1)
            raw = row.get("value")
            saved = json.loads(raw) if isinstance(raw, str) else raw
            account = (int(uid), network)
            own_settings.add(account)
            if loss_limits._config_from(saved).enabled:
                accounts.add(account)
        except (KeyError, TypeError, ValueError):
            logger.warning("loss limits: unreadable settings row %s", row.get("key"))
    if loss_limits.default_config().enabled:
        from src.nadobro.venue.nado_sync import active_users

        for user in active_users(_DEFAULT_ACCOUNTS_LIMIT) or []:
            account = (int(user["telegram_id"]), str(user.get("network") or "mainnet"))
            if account not in own_settings:
                accounts.add(account)
    return sorted(accounts)


async def read_account(telegram_id: int, network: str) -> Optional[tuple[float, list[dict]]]:
    """``(account value in USD, money moved in or out)``, or None without a wallet.

    The value is read first and the movements second, so a withdrawal between the
    two can only show as already accounted for, never as a loss."""
    from src.nadobro.users.user_service import get_user_nado_client, get_user_readonly_client
    from src.nadobro.venue.nado_archive import query_collateral_flows

    client = await run_blocking_sdk(get_user_nado_client, int(telegram_id), network)
    if client is None:   # no usable trading key; the account itself is still readable
        client = await run_blocking_sdk(get_user_readonly_client, int(telegram_id), network)
    if client is None:
        return None
    summary = await client.calculate_account_summary(ts=int(time.time()))
    value = (summary or {}).get("portfolio_value")
    if value in (None, ""):
        raise RuntimeError("account summary has no portfolio value")

    def _flows() -> list[dict]:
        children = {iso for iso, _pid in client._isolated_subaccounts()}
        return query_collateral_flows(network, client.subaccount_hex, own_subaccounts=children)

    return float(value), await run_blocking_sdk(_flows)


async def check_account(telegram_id: int, network: str) -> None:
    """One reading for one account; tells the owner about a newly hit limit."""
    reading = await read_account(telegram_id, network)
    if reading is None:
        return
    value, flows = reading
    record, new_hits = await run_blocking_db(
        loss_limits.observe, telegram_id, network, equity=value, flows=flows,
    )
    if record is None:
        return
    for name in new_hits:
        await _announce(telegram_id, network, name, record["hits"][name])
    status = await run_blocking_db(loss_limits.get_status, telegram_id, network)
    await _follow_block(telegram_id, network, status.reason)


async def _announce(telegram_id: int, network: str, name: str, hit: dict[str, Any]) -> None:
    from src.nadobro.strategy.bot_runtime import _notify

    logger.warning("loss limit HIT user=%s network=%s limit=%s %s", telegram_id, network, name, hit)
    if name == loss_limits.DAILY:
        head = "🛑 Daily loss limit reached on {network}: {pnl} today, limit {limit}."
        until = "New trades are blocked until 00:00 UTC."
    else:
        head = "🛑 Total drop limit reached on {network}: down {drop}% from the highest value, limit {limit}%."
        until = "New trades are blocked until you send /limits reset."
    then = (
        "Stopping automation and closing open perp positions now."
        if hit.get("action") == loss_limits.ACTION_CLOSE else
        "Open positions stay open, and closing always works. Orders you placed yourself stay on the book."
    )
    await _notify(
        telegram_id, f"{head}\n{until}\n{then}", network=network,
        pnl=f"-${abs(float(hit['daily_pnl_usd'])):,.2f}", drop=f"{float(hit['drawdown_pct']):.1f}",
        limit=(f"${float(hit['limit']):,.2f}" if name == loss_limits.DAILY else f"{float(hit['limit']):g}"),
    )


async def _follow_block(telegram_id: int, network: str, reason: Optional[str]) -> None:
    """On a change, wake the running strategy so it withdraws (or re-places) its
    entries now instead of at its next scheduled cycle."""
    from src.nadobro.strategy.bot_runtime import _notify, nudge_strategy_cycle

    account = (int(telegram_id), network)
    before = _reason_before.get(account)
    _reason_before[account] = reason
    if (before is None) == (reason is None):
        return
    nudge_strategy_cycle(telegram_id, network)
    if before == loss_limits.DAILY and reason is None:
        await _notify(telegram_id, "✅ {network}: the daily loss limit no longer blocks new trades.", network=network)


def _close_out_due(telegram_id: int, network: str) -> bool:
    status = loss_limits.get_status(telegram_id, network)
    return status.config.action == loss_limits.ACTION_CLOSE and bool((status.record or {}).get("close_due"))


async def _close_out(telegram_id: int, network: str) -> None:
    account = (int(telegram_id), network)
    errors = await run_blocking(_close_everything, int(telegram_id), network)
    from src.nadobro.strategy.bot_runtime import _notify

    if not errors:
        await run_blocking_db(loss_limits.mark_closed, telegram_id, network)
        _last_close_notice.pop(account, None)
        await _notify(
            telegram_id, "✅ Loss limit on {network}: automation is stopped and perp positions are closed. "
            "Spot tokens you hold were not sold.",
            network=network,
        )
        return
    logger.error("loss-limit close-out incomplete user=%s network=%s: %s", telegram_id, network, "; ".join(errors))
    now = time.time()
    if now - _last_close_notice.get(account, 0.0) >= _CLOSE_FAILURE_NOTICE_SECONDS:
        _last_close_notice[account] = now
        await _notify(
            telegram_id,
            "⚠️ Loss limit on {network}: not everything could be closed yet, and I keep retrying. "
            "Check your positions on Nado. Error: {error}",
            network=network, error="; ".join(errors)[:300],
        )


def _close_everything(telegram_id: int, network: str) -> list[str]:
    """Stop this network's automation, then flatten. Returns what is not done yet.

    Automation goes first, or it could reopen what is being closed; copies before the
    strategy, whose own stop closes the whole product and would leave a copy nothing
    to close. Each part runs even if an earlier one failed, and all of it is safe to
    repeat."""
    from src.nadobro.models.database import get_user_active_mirrors_v2
    from src.nadobro.strategy import pending_cleanup
    from src.nadobro.strategy.bot_runtime import (
        _is_other_wallet, _load_state, _stop_running_strategy, is_stop_in_progress,
        retry_pending_cleanups,
    )
    from src.nadobro.strategy.strategy_lifecycle import cleanup_strategy_positions
    from src.nadobro.trading import desk_store
    from src.nadobro.trading.copy_service import stop_copy
    from src.nadobro.trading.trade_service import close_all_positions

    errors: list[str] = []

    def attempt(label: str, step) -> None:
        try:
            error = step()
        except Exception as exc:  # noqa: BLE001 - reported and retried; the next part must still run
            logger.warning("loss-limit close-out: %s failed user=%s", label, telegram_id, exc_info=True)
            error = str(exc) or type(exc).__name__
        if error:
            errors.append(f"{label}: {error}")

    def stop_strategy() -> Optional[str]:
        state = _load_state(telegram_id, network) or {}
        if state.get("running"):
            result = _stop_running_strategy(telegram_id, network, state, stop_reason="loss_limit")
            if result["engine_ok"] and result["cleanup_ok"] and result["triggers_ok"]:
                return None
            return str(result["cleanup_error"] or result["engine_error"] or "orders not confirmed cancelled")
        if is_stop_in_progress(telegram_id, network):
            return "still being stopped"       # that stop is selling; a second sale would double it
        # Stopped already, perhaps by an earlier pass whose venue half failed. That
        # half is on record: finish it, or an entry trigger stays armed. The spot leg
        # of vol / dn has to be sold here, as the flatten below only covers perps.
        unsold = [
            entry for _key, entry in pending_cleanup.list_entries(telegram_id, network)
            if entry.get("strategy") in ("vol", "dn")
            and (entry.get("flatten_unconfirmed") or entry.get("status") == pending_cleanup.IN_PROGRESS)
            and not _is_other_wallet(telegram_id, entry.get("wallet_address"))
        ]
        if unsold and state.get("strategy") in ("vol", "dn"):
            sold = cleanup_strategy_positions(telegram_id, network, state)
            if not sold.get("success"):
                return str(sold.get("error") or "spot leg not sold")
        return "; ".join(str(r["error"]) for r in retry_pending_cleanups(telegram_id, network) if not r["ok"]) or None

    def stop_copies() -> Optional[str]:
        failed = []
        for mirror in get_user_active_mirrors_v2(telegram_id, network) or []:
            ok, message = stop_copy(telegram_id, int(mirror["id"]))
            if not ok:
                failed.append(message)
        return "; ".join(failed) or None

    try:
        copy_error = stop_copies()
    except Exception as exc:  # noqa: BLE001 - reported and retried like the parts below
        logger.warning("loss-limit close-out: copy trading failed user=%s", telegram_id, exc_info=True)
        copy_error = str(exc) or type(exc).__name__
    # A copy whose position is already gone keeps failing to close it. Once the
    # account is confirmed flat (below) that is bookkeeping, not exposure, and its
    # stop request keeps the mirror from opening anything.

    def cancel_desk_plans() -> None:
        for record in desk_store.list_active_plans(telegram_id, network) or []:
            desk_store.cancel_plan(str(record["plan_id"]), telegram_id, network)

    flat = False

    def flatten() -> Optional[str]:
        nonlocal flat
        result = close_all_positions(telegram_id, network=network)
        flat = bool(result.get("success")) and not result.get("products")
        if result.get("success"):
            return None
        return str(result.get("error") or "could not confirm everything is closed")

    attempt("strategy", stop_strategy)
    attempt("Desk plans", cancel_desk_plans)
    attempt("positions", flatten)
    if copy_error and not flat:
        errors.append(f"copy trading: {copy_error}")
    return errors


async def tick_loss_limits() -> None:
    """Scheduler entry point. One account's failure never holds up another's."""
    try:
        accounts = await run_blocking_db(accounts_with_limits)
    except Exception:  # noqa: BLE001 - next pass retries; stale figures block new orders by themselves
        logger.error("loss limits: could not list accounts", exc_info=True)
        return
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(telegram_id: int, network: str) -> None:
        async with gate:
            try:
                await asyncio.wait_for(check_account(telegram_id, network), timeout=_ACCOUNT_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001 - unknown is not "fine": figures go stale and block
                logger.warning(
                    "loss limits: no reading user=%s network=%s: %s", telegram_id, network, exc or type(exc).__name__,
                )
            try:
                await _start_close_out(telegram_id, network)
            except Exception:  # noqa: BLE001 - next pass retries
                logger.error("loss limits: close-out not started user=%s", telegram_id, exc_info=True)

    await asyncio.gather(*(one(uid, net) for uid, net in accounts))


async def _start_close_out(telegram_id: int, network: str) -> None:
    """Closing can outlast a poll, so it runs on its own: one at a time per account."""
    account = (int(telegram_id), network)
    running = _closing.get(account)
    if running is not None and not running.done():
        return
    if await run_blocking_db(_close_out_due, telegram_id, network):
        task = asyncio.create_task(_close_out(telegram_id, network))
        _closing[account] = task
        task.add_done_callback(_log_close_out_crash)


def _log_close_out_crash(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error("loss-limit close-out crashed; retrying on the next pass", exc_info=task.exception())
