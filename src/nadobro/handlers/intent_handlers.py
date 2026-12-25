import re
import logging
import time

from telegram.constants import ParseMode
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from src.nadobro.handlers.keyboards import confirm_close_all_kb
from telegram.ext import CallbackContext
from telegram.error import BadRequest

from src.nadobro.i18n import localize_text, get_active_language
from src.nadobro.handlers.render_utils import plain_text_fallback
from src.nadobro.handlers.network_guard import (
    bind_cb,
    network_of,
    network_unknown_message,
    normalize_network,
)
from src.nadobro.handlers.formatters import (
    escape_md,
    fmt_close_all_confirm,
    fmt_bracket_result,
    fmt_limit_close_result,
    order_failure_text,
)
from src.nadobro.handlers.intent_parser import parse_trade_intent, parse_position_management_intent
from src.nadobro.users.admin_service import is_trading_paused
from src.nadobro.users.onboarding_service import get_resume_step
from src.nadobro.trading.trade_service import (
    apply_tp_sl_to_open_position,
    close_position,
    get_account_and_performance_snapshot,
    limit_close_position,
    LIMIT_TPSL_REFUSED,
)
from src.nadobro.users.user_service import ensure_active_wallet_ready, get_user_readonly_client, get_user
from src.nadobro.venue.nado_tooling_service import tooling_enabled
from src.nadobro.core.async_utils import run_blocking, run_blocking_sdk
from src.nadobro.handlers.taps import trade as trade_tap
from src.nadobro.trading.text_trade_pending import persist_text_close_all_pending

logger = logging.getLogger(__name__)


async def _reply_md_safe(message, text: str, reply_markup=None) -> None:
    extra = {"reply_markup": reply_markup} if reply_markup is not None else {}
    try:
        await message.reply_text(text, parse_mode=ParseMode.MARKDOWN_V2, **extra)
    except BadRequest as e:
        if "Can't parse entities" not in str(e):
            raise
        logger.warning("intent_handlers: markdown parse fallback triggered: %s", e)
        await message.reply_text(plain_text_fallback(text), **extra)


def pending_expired(pending: dict, ttl_seconds: float) -> bool:
    """True when an in-memory prompt is too old to act on (or carries no time)."""
    return time.time() - float(pending.get("_ts") or 0) > ttl_seconds


async def handle_trade_intent_message(update, context: CallbackContext, telegram_id: int, text: str) -> bool:
    normalized_text = str(text or "").strip().lower()
    if tooling_enabled() and any(token in normalized_text for token in ("account snapshot", "performance snapshot", "portfolio snapshot")):
        snap = get_account_and_performance_snapshot(telegram_id, prefer_cli=True)
        perf = snap.get("performance") or {}
        account_src = str(snap.get("account_source") or "sdk").upper()
        account_ok = bool(snap.get("success"))
        total_trades = int(perf.get("total_trades") or 0)
        win_rate = float(perf.get("win_rate") or 0.0)
        total_pnl = float(perf.get("total_pnl") or 0.0)
        total_volume = float(perf.get("total_volume") or 0.0)
        pnl_str = f"+${total_pnl:,.2f}" if total_pnl >= 0 else f"-${abs(total_pnl):,.2f}"
        msg = (
            "📈 *Account & Performance Snapshot*\n\n"
            f"• Account source: *{escape_md(account_src)}*\n"
            f"• Account status: *{escape_md('OK' if account_ok else 'UNAVAILABLE')}*\n"
            f"• Total trades: *{escape_md(str(total_trades))}*\n"
            f"• Win rate: *{escape_md(f'{win_rate:.1f}%')}*\n"
            f"• Total PnL: *{escape_md(pnl_str)}*\n"
            f"• Total volume: *{escape_md(f'${total_volume:,.2f}')}*"
        )
        if not account_ok and snap.get("account_error"):
            msg += f"\n\n⚠️ {escape_md(str(snap.get('account_error')))}"
        await _reply_md_safe(update.message, msg)
        return True

    # The preview-only TWAP/trigger scaffold that used to live here was
    # superseded by the Desk pipeline (handlers/desk_handler.py), which parses
    # the same phrasing AND executes behind a confirm card. messages.py routes
    # Desk before this handler, so those messages never reach this point.

    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    intent = parse_trade_intent(text, network=network)
    if not intent:
        return False
    logger.info(
        "trade_intent_detected telegram_id=%s direction=%s product=%s order_type=%s missing=%s",
        telegram_id,
        intent.get("direction"),
        intent.get("product"),
        intent.get("order_type"),
        intent.get("missing"),
    )

    lang = get_active_language()
    spot = bool(re.search(r"\bspot\b", normalized_text))
    if set(intent.get("missing") or ()) - {"size"}:  # without a size the ticket opens, filled in so far
        missing = ", ".join(intent["missing"])
        await _reply_md_safe(
            update.message,
            localize_text("I can place this trade from text, but I need a bit more info\\.", lang) + "\n\n"
            f"Missing: *{escape_md(missing)}*\n\n"
            "Example: `buy 0\\.01 BTC 5x market` or `sell 0\\.2 ETH limit 3200`",
        )
        return True
    if intent.get("order_type") == "limit" and (intent.get("tp") or intent.get("sl")):
        await _reply_md_safe(update.message, f"⚠️ {escape_md(localize_text(LIMIT_TPSL_REFUSED, lang))}")
        return True

    await trade_tap.review_typed(update, context, telegram_id, {
        "coin": intent["product"], "spot": spot, "long": intent["direction"] == "long",
        "usd": intent.get("size_usd"), "size": intent.get("size"), "leverage": intent.get("leverage"),
        "at": intent.get("limit_price") if intent.get("order_type") == "limit" else None,
        "sl": intent.get("sl"), "tp": intent.get("tp"),
    })
    return True


async def handle_position_management_intent(update, context: CallbackContext, telegram_id: int, text: str) -> bool:
    """NL: TP/SL, market close, limit close, close all — must run before trade intents."""
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    intent = await run_blocking_sdk(lambda: parse_position_management_intent(
        text, network=network, client=get_user_readonly_client(telegram_id)))
    if not intent:
        return False

    logger.info(
        "position_management_intent telegram_id=%s action=%s product=%s",
        telegram_id,
        intent.get("action"),
        intent.get("product"),
    )

    lang = get_active_language()
    step = get_resume_step(telegram_id)
    if step != "complete":
        await _reply_md_safe(
            update.message,
            localize_text("⚠️ Setup incomplete\\. Resume onboarding at *{step}*\\.", lang).format(step=escape_md(step.upper())),
        )
        return True

    wallet_ready, wallet_msg = await run_blocking_sdk(ensure_active_wallet_ready, telegram_id)
    if not wallet_ready:
        await _reply_md_safe(update.message, f"⚠️ {escape_md(wallet_msg)}")
        return True

    action = intent.get("action")

    if action == "close_all":
        if is_trading_paused():
            await _reply_md_safe(update.message, localize_text("⏸ Trading is temporarily paused by admin\\.", lang))
            return True
        # Bound to the network this prompt was built on (PREVIEW-NETWORK-BIND):
        # both the typed "confirm" and the button check it before closing.
        context.user_data["pending_text_close_all"] = {"network": network, "_ts": time.time()}
        try:
            await run_blocking(persist_text_close_all_pending, int(telegram_id))
        except Exception:
            logger.exception("Failed to persist pending text close_all for uid=%s", telegram_id)
        try:
            await update.message.reply_text(
                fmt_close_all_confirm() + "\n\nType `confirm` to execute or `cancel` to discard\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=confirm_close_all_kb(network=network),
            )
        except BadRequest:
            await update.message.reply_text(
                "⚠️ Close all positions? Type confirm or cancel.",
                reply_markup=confirm_close_all_kb(network=network),
            )
        return True

    if is_trading_paused():
        await _reply_md_safe(update.message, localize_text("⏸ Trading is temporarily paused by admin\\.", lang))
        return True

    if action == "set_tp_sl":
        tp = intent.get("tp_price")
        sl = intent.get("sl_price")
        product = intent.get("product")
        if tp is None and sl is None:
            await _reply_md_safe(
                update.message,
                localize_text("I need a TP and/or SL price \\(e\\.g\\. *set TP on BTC at 69500*\\)\\.", lang),
            )
            return True
        if not product:
            await _reply_md_safe(
                update.message,
                localize_text(
                    "Which market is that for? Nothing was changed\\. Name the coin, like *set SL on ETH at 3400*\\.",
                    lang,
                ),
            )
            return True
        result = await run_blocking(apply_tp_sl_to_open_position, telegram_id, product, tp, sl)
        await _reply_md_safe(update.message, fmt_bracket_result(result))
        return True

    if action == "close_unclear":
        await _reply_md_safe(
            update.message,
            localize_text(
                "I can't tell how much to close, so nothing was closed\\. Give the amount in coins, like *close 0\\.5 ETH*\\. To close all of it, send *close ETH*\\.",
                lang,
            ),
        )
        return True

    if action == "close_market" and not intent.get("size") and intent.get("product"):
        await trade_tap.review_close(update, context, telegram_id, str(intent["product"]))
        return True

    if action in ("limit_close", "close_market"):
        await prompt_text_close_confirmation(
            update.message, context, telegram_id,
            network=network_of(user),
            product=str(intent.get("product") or ""),
            size=intent.get("size"),
            limit_price=intent.get("limit_price") if action == "limit_close" else None,
        )
        return True

    return False


PENDING_TEXT_CLOSE_KEY = "pending_text_close"
PENDING_TEXT_CLOSE_TTL_SECONDS = 600


def text_close_confirm_kb(*, network: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, close", callback_data=bind_cb("pos:confirm_text_close", network)),
        InlineKeyboardButton("✖️ Cancel", callback_data="pos:cancel_text_close"),
    ]])


async def prompt_text_close_confirmation(
    message, context, telegram_id: int, *, network: str | None, product: str,
    size=None, limit_price=None,
) -> None:
    """A typed close is confirmed with a button before anything is sent to the
    venue (QUESTION-TRADES): text is easy to mis-read and a close is not undoable.
    The prompt and its button are bound to ``network`` (PREVIEW-NETWORK-BIND)."""
    import time as _time

    network = normalize_network(network)
    if network is None:
        await network_unknown_message(message, kind="text_close", telegram_id=telegram_id)
        return
    context.user_data[PENDING_TEXT_CLOSE_KEY] = {
        "product": product, "size": size, "limit_price": limit_price,
        "network": network, "ts": _time.time(),
    }
    what = f"{size:g} {product}" if size else f"your whole {product} position"
    how = f"with a limit order at {limit_price:g}" if limit_price else "at market"
    await _reply_md_safe(
        message,
        f"⚠️ *Close {escape_md(what)} {escape_md(how)}?*\n\n"
        "Nothing is sent until you confirm\\.",
        reply_markup=text_close_confirm_kb(network=network),
    )


async def execute_pending_text_close(context, telegram_id: int) -> tuple[bool, str]:
    """Run the close the user just confirmed. ``(found, markdown_message)``."""
    import time as _time

    pending = context.user_data.pop(PENDING_TEXT_CLOSE_KEY, None)
    if not isinstance(pending, dict) or (
        _time.time() - float(pending.get("ts") or 0) > PENDING_TEXT_CLOSE_TTL_SECONDS
    ):
        return False, "⌛ That close request expired\\. Send it again if you still want it\\."
    if is_trading_paused():
        return True, "⏸ Trading is temporarily paused by admin\\."
    product, size = pending.get("product"), pending.get("size")
    if pending.get("limit_price"):
        result = await run_blocking(
            limit_close_position, telegram_id, product, pending["limit_price"], size
        )
        return True, fmt_limit_close_result(result)
    result = await run_blocking(
        close_position, telegram_id, product, size, network=pending.get("network"),
    )
    if result.get("success"):
        return True, (
            f"✅ *Market close*\n\n"
            f"Closed {escape_md(str(result.get('cancelled', 0)))} "
            f"{escape_md(str(result.get('product', product)))}\\."
        )
    return True, order_failure_text(result, "❌ *Close failed*")
