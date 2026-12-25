"""``strategy:*`` buttons, of new and old messages.

The bots are set up and started on the pages in ``taps/``: ``market_maker.py`` for the four
modes, ``bots.py`` for Volume and Delta Neutral. What is left here is the status card, the
stop button and the dashboard of the retired Alpha Agent ("bro").

``callbacks.py`` imports this module lazily, so it may import from callbacks at the top.
"""
from __future__ import annotations

import time

from telegram.constants import ParseMode

from src.nadobro.config import get_perp_products
from src.nadobro.core.async_utils import run_blocking
from src.nadobro.core.perf import timed_metric
from src.nadobro.handlers.callbacks import _edit_loc, _handle_nav
from src.nadobro.handlers.commands import build_status_dashboard_parts
from src.nadobro.handlers.formatters import escape_md
from src.nadobro.handlers.keyboards import back_kb, bro_action_kb
from src.nadobro.handlers.network_guard import unbind_cb
from src.nadobro.handlers.taps import bots, market_maker
from src.nadobro.handlers.taps.router import Tap
from src.nadobro.strategy.bot_runtime import get_user_bot_status, stop_user_bot
from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES
from src.nadobro.users.settings_service import get_user_settings
from src.nadobro.users.user_service import ensure_active_wallet_ready, get_user_readonly_client, get_user_wallet_info


async def _handle_strategy(query, data, context, telegram_id):
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    strategy_id = parts[2] if len(parts) > 2 else ""

    if action == "status":
        # The same card as /status.
        body, merged_kb = await build_status_dashboard_parts(telegram_id)
        await _edit_loc(query, body, parse_mode=ParseMode.MARKDOWN_V2, reply_markup=merged_kb)
    elif action == "stop":
        ok, msg = await run_blocking(stop_user_bot, telegram_id, True)
        body, merged_kb = await build_status_dashboard_parts(telegram_id)
        prefix = "🛑" if ok else "⚠️"
        await _edit_loc(
            query,
            "{body}\n\n{prefix} {msg}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=merged_kb,
            body=body,
            prefix=prefix,
            msg=escape_md(msg),
        )
    elif strategy_id in MARKET_MAKING_STRATEGIES:
        # The four former start cards are one now. Their buttons still arrive from old messages.
        named = unbind_cb(data)[0].split(":")
        coin = named[3] if action in ("pair", "start", "startok") and len(named) > 3 else ""
        await market_maker.old_button(
            Tap(telegram_id, context, "mm", query=query, message=query.message), action, strategy_id, coin)
    elif strategy_id in ("vol", "dn"):
        await bots.strategy_button(query, data, context, telegram_id)
    elif strategy_id == "bro":
        await _alpha_agent(query, action, context, telegram_id)


async def _alpha_agent(query, action: str, context, telegram_id: int) -> None:
    from src.nadobro.core.feature_flags import legacy_bro_autoloop_enabled

    if action == "start":
        await _edit_loc(
            query, "❌ Legacy Alpha Agent has been retired\\. Pick a strategy from the Strategy hub\\.",
            parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb("nav:strategy_hub"))
        return
    if not legacy_bro_autoloop_enabled():
        await _handle_nav(query, "nav:strategy_hub", telegram_id, context)
        return
    with timed_metric("cb.strategy.preview.bro"):
        preview_text = await run_blocking(_build_bro_preview_text, telegram_id)
        bot_status = await run_blocking(get_user_bot_status, telegram_id) or {}
    is_running = bool(bot_status.get("running") and bot_status.get("strategy") == "bro")
    await _edit_loc(query, preview_text, parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=bro_action_kb(is_running=is_running))


# Balance of the Alpha Agent dashboard: a tap never waits for Nado.
_BALANCE_CACHE_TTL_SECONDS = 3.0
_balance_cache: dict[int, tuple[float, dict]] = {}


def _cached_user_balance(telegram_id: int) -> dict:
    now = time.time()
    cached = _balance_cache.get(int(telegram_id))
    if cached and (now - cached[0]) < _BALANCE_CACHE_TTL_SECONDS:
        return cached[1]
    client = get_user_readonly_client(telegram_id)
    bal: dict = {}
    if client:
        try:
            # Click path: never block a preview tap on get_subaccount_info.
            # Warm the cache off-thread so the next render is fresh.
            bal = client.get_balance(cache_only=True) or {}
            if bal.get("pending"):
                from src.nadobro.handlers.home_card import _warm_balance_async

                _warm_balance_async(client)
                return {}
        except Exception:
            bal = {}
    _balance_cache[int(telegram_id)] = (now, bal)
    return bal


def _wallet_collateral_usd_from_balance(bal: dict) -> float:
    if not isinstance(bal, dict) or not bal.get("exists"):
        return 0.0
    bals = bal.get("balances") or {}
    try:
        v = float(bals.get(0, 0) or 0.0)
    except (TypeError, ValueError):
        v = 0.0
    if v == 0.0:
        try:
            v = float(bals.get("0", 0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
    return v


def _build_bro_preview_text(telegram_id: int) -> str:
    network, settings = get_user_settings(telegram_id)
    conf = settings.get("strategies", {}).get("bro", {})
    budget = float(conf.get("budget_usd", 500))
    risk_level = conf.get("risk_level", "balanced")
    max_positions = int(conf.get("max_positions", 3))
    leverage_cap = int(conf.get("leverage_cap", 5))
    tp_pct = float(conf.get("tp_pct", 2.0))
    sl_pct = float(conf.get("sl_pct", 1.5))
    min_confidence = float(conf.get("min_confidence", 0.65))
    products = conf.get("products", get_perp_products()[:6] or ["BTC", "ETH", "SOL"])
    max_loss = float(conf.get("max_loss_pct", 15))
    cycle_seconds = int(conf.get("cycle_seconds", 300))

    available_margin = 0.0
    client = get_user_readonly_client(telegram_id)
    if client:
        try:
            bal = _cached_user_balance(telegram_id)
            available_margin = _wallet_collateral_usd_from_balance(bal)
        except Exception:
            pass

    bot_status = get_user_bot_status(telegram_id)
    is_running = bool(bot_status.get("running") and bot_status.get("strategy") == "bro")
    if is_running:
        status_emoji = "⏸️" if bool(bot_status.get("is_paused")) else "🟢"
        status_label = "PAUSED" if bool(bot_status.get("is_paused")) else "LIVE"
    else:
        status_emoji = "🟠"
        status_label = "READY"

    wallet_ready, _wallet_msg = ensure_active_wallet_ready(telegram_id, verify_on_chain=False)
    wallet_info = get_user_wallet_info(telegram_id, verify_signer=False) or {}
    wallet_addr = str(wallet_info.get("active_address") or "")
    wallet_short = "N/A"
    if wallet_addr:
        wallet_short = f"{wallet_addr[:6]}...{wallet_addr[-4:]}" if len(wallet_addr) >= 10 else wallet_addr
    account_status = "✅ Connected" if wallet_ready else "⚠️ Setup Needed"

    risk_emoji = {"conservative": "🛡️", "balanced": "⚖️", "aggressive": "🔥"}.get(risk_level, "⚖️")
    products_str = ", ".join(products)
    session_volume = float(bot_status.get("session_volume_usd") or 0.0)
    session_pnl = float((bot_status.get("bro_state") or {}).get("total_pnl") or 0.0)
    trade_count = int((bot_status.get("bro_state") or {}).get("trade_count") or 0)
    active_positions = len((bot_status.get("bro_state") or {}).get("active_positions") or [])
    warning = ""
    if not wallet_ready:
        warning = "⚠️ Open Wallet to link your 1CT signer and fund this mode\\."
    elif available_margin < budget * 0.2:
        warning = f"⚠️ Keep at least {escape_md(f'${budget * 0.2:,.2f}')} available for BRO allocations\\."

    return (
        "🧠 *Alpha Agent Dashboard*\n"
        f"Status: {status_emoji} *{escape_md(status_label)}*\n\n"
        "🔑 *Account*\n"
        f"• Status: *{escape_md(account_status)}*\n"
        f"• Wallet: `{escape_md(wallet_short)}`\n"
        f"• Balance: *{escape_md(f'${available_margin:,.2f}')}*\n\n"
        "⚙️ *Configuration*\n"
        f"• Budget: *{escape_md(f'${budget:,.0f}')}*\n"
        f"• Risk: {escape_md(risk_emoji)} *{escape_md(risk_level.upper())}*\n"
        f"• Assets: *{escape_md(products_str)}*\n"
        f"• Max Positions: *{escape_md(str(max_positions))}*\n"
        f"• Max Leverage: *{escape_md(f'{leverage_cap}x')}*\n"
        f"• TP/SL: *{escape_md(f'{tp_pct:.1f}% / {sl_pct:.1f}%')}*\n"
        f"• Min Confidence: *{escape_md(f'{min_confidence:.0%}')}*\n"
        f"• Cycle: *{escape_md(f'{cycle_seconds}s')}*\n"
        f"• Max Loss: *{escape_md(f'{max_loss:.0f}%')}*\n\n"
        "📊 *Statistics*\n"
        f"• Total Volume: *{escape_md(f'${session_volume:,.2f}')}*\n"
        f"• Trades: *{escape_md(str(trade_count))}*\n"
        f"• Open Positions: *{escape_md(str(active_positions))}*\n"
        f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n\n"
        "ℹ️ *How it works*\n"
        "Scans supported markets, scores setups with AI and sentiment, then opens only high\\-confidence trades under risk guardrails\\."
        + (f"\n\n{warning}" if warning else "")
    )
