import logging
import math
import re
import time
import asyncio
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import CallbackContext
from telegram.constants import ParseMode, ChatAction
from src.nadobro.i18n import language_context, get_user_language, localize_text, localize_markup, get_active_language, resolve_reply_button_text
from src.nadobro.users.user_service import get_or_create_user, get_user
from src.nadobro.notify.alert_service import create_alert
from src.nadobro.llm.conversation_intent import classify_conversation_intent
from src.nadobro.llm.trading_bro_service import answer_mode_for_text, stream_trading_bro_answer
from src.nadobro.users.settings_service import update_user_settings
from src.nadobro.config import DUAL_MODE_CARD_FLOW
from src.nadobro.handlers.formatters import (
    alert_target_text, escape_md, format_ai_response, fmt_alert_menu_intro, fmt_bro_answer_card,
    fmt_referral_dashboard,
)
from src.nadobro.handlers.keyboards import (
    persistent_menu_kb, REPLY_BUTTON_MAP, alerts_kb, bro_answer_kb, referral_kb,
)
from src.nadobro.users.points_ui import points_scope_kb
from src.nadobro.handlers.taps.portfolio import open_close_all, open_portfolio
from src.nadobro.handlers.home_card import (
    open_home_card_view_from_message,
)
from src.nadobro.handlers.render_utils import plain_text_fallback
from src.nadobro.handlers.state_reset import (
    clear_pending_user_state, leave_strategy_prompt, leave_typed_prompts,
)
from src.nadobro.handlers.taps import account, bots, daily, market_maker, start
from src.nadobro.handlers.taps import trade as trade_tap
from src.nadobro.screens.kit import maybe_key
from src.nadobro.handlers.taps.router import Tap, typed
from src.nadobro.handlers.formatters import fmt_points_dashboard
from src.nadobro.users.points_service import (
    get_points_dashboard,
    looks_like_orphan_lowiqpts_reply,
    request_points_refresh,
    relay_user_reply_to_lowiqpts,
)
from src.nadobro.strategy.strategy_pending_input import (
    clear_strategy_pending_input,
    load_strategy_pending_input,
)
from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES
from src.nadobro.users.referral_service import (
    claim_referral_code, get_referral_dashboard, normalize_referral_payload, redeem_referral_code,
    validate_custom_code,
)
from src.nadobro.llm.managed_agent_state import is_managed_agent_enabled
from src.nadobro.llm.managed_agent_service import handle_managed_agent_turn


async def _reply_loc(message, text, parse_mode=None, reply_markup=None, **fmt):
    lang = get_active_language()
    localized = localize_text(text, lang)
    if fmt:
        try:
            localized = localized.format(**fmt)
        except (KeyError, ValueError) as e:
            import logging as _logging
            _logging.getLogger("nadobro").warning(
                "_reply_loc template error key=%r lang=%r err=%r", text[:60], lang, e
            )
            localized = text.format(**fmt)
    kwargs = {}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    if reply_markup is not None:
        kwargs["reply_markup"] = localize_markup(reply_markup, lang)
    try:
        return await message.reply_text(localized, **kwargs)
    except BadRequest as e:
        if "Can't parse entities" not in str(e) or kwargs.get("parse_mode") != ParseMode.MARKDOWN_V2:
            raise
        logger.warning("messages._reply_loc markdown parse fallback triggered: %s", e)
        fallback_kwargs = dict(kwargs)
        fallback_kwargs.pop("parse_mode", None)
        return await message.reply_text(plain_text_fallback(localized), **fallback_kwargs)


from src.nadobro.handlers.intent_handlers import (
    handle_position_management_intent,
    handle_trade_intent_message,
)
from src.nadobro.handlers.intent_parser import parse_interaction_intent, parse_position_management_intent
from src.nadobro.core.async_utils import run_blocking, run_blocking_db
from src.nadobro.core.perf import timed_metric, log_slow, increment_counter

logger = logging.getLogger(__name__)

STREAM_DRAFT_MIN_CHARS = 24
STREAM_DRAFT_MIN_SECONDS = 0.35


def is_trade_card_mode_enabled() -> bool:
    return bool(DUAL_MODE_CARD_FLOW)


async def handle_message(update: Update, context: CallbackContext):
    started = time.perf_counter()
    try:
        if not update.message or not update.message.text:
            return

        telegram_id = update.effective_user.id
        username = update.effective_user.username
        text = update.message.text.strip()

        # Always two psycopg2 round-trips (SELECT + last_active UPDATE) with no
        # cache in front of them. On the event loop that blocked every other
        # user's strategy tick and tap for the duration — hand it to the DB pool.
        await run_blocking_db(get_or_create_user, telegram_id, username)

        with language_context(get_user_language(telegram_id)):
            return await _handle_message_inner(update, context, telegram_id, username, text, started)
    finally:
        log_slow("message.total", threshold_ms=1000.0, started_at=started)


async def _handle_message_inner(update, context, telegram_id, username, text, started):
    # Before anything else can keep it, answer it or send it on.
    if maybe_key(text) and await start.unasked(Tap(telegram_id, context, "start", message=update.message), text):
        return

    if context.user_data.get("pending_referral_claim"):
        if await _handle_pending_referral_claim(update, context, telegram_id, text):
            return

    # Soft fallback: explicit "ref_<CODE>" pastes work outside the deep link
    # too, so a user who shares the raw start-payload string still gets linked.
    stripped = (text or "").strip()
    if stripped.lower().startswith("ref_"):
        normalized = normalize_referral_payload(stripped)
        if normalized:
            try:
                ok, msg = await run_blocking(
                    redeem_referral_code, telegram_id, username, normalized
                )
                if ok:
                    await update.message.reply_text(f"✅ {msg}")
                else:
                    await update.message.reply_text(f"ℹ️ {msg}")
            except Exception as exc:
                logger.warning("ref_ free-text redeem failed for %s: %s", telegram_id, exc)
            return

    resolved_text = resolve_reply_button_text(text, prefer=REPLY_BUTTON_MAP.__contains__)
    if resolved_text in REPLY_BUTTON_MAP:
        callback_data = REPLY_BUTTON_MAP[resolved_text]
        try:
            await _dispatch_reply_button(update, context, telegram_id, callback_data, text)
        except Exception as e:
            logger.error(f"Button dispatch error for '{text}': {e}", exc_info=True)
            lang = get_active_language()
            try:
                await _reply_loc(update.message, 
                    localize_text("⚠️ Something went wrong\\. Please try again\\.", lang),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=localize_markup(persistent_menu_kb(), lang),
                )
            except Exception:
                pass
        return

    # A page that says "or type an amount" takes it; anything else goes on below.
    if await typed(update, context, telegram_id, text):
        return
    if await start.unasked(Tap(telegram_id, context, "start", message=update.message), text):
        return

    # Strategy Lab / Bro FAQ / support-question text beats trade-card numerics, LOWIQPTS relay,
    # and chat agents. Hydrate from bot_state when user_data was lost (multi-worker webhooks).
    if await _handle_pending_strategy_input(update, context, telegram_id, text):
        return
    if await _handle_pending_bro_input(update, context, telegram_id, text):
        return
    if await _handle_pending_question(update, context, telegram_id, text):
        return

    if await _handle_pending_alert(update, context, telegram_id, text):
        return

    if await _handle_pending_admin_copy_wallet(update, context, telegram_id, text):
        return

    relay_result = await relay_user_reply_to_lowiqpts(context, update.effective_chat.id, text)
    if relay_result.get("handled"):
        if relay_result.get("cancelled"):
            await _reply_loc(
                update.message,
                "✅ Points request closed\\. Tap *🔄 Refresh* to start again\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=points_scope_kb(),
            )
        elif not relay_result.get("ok", False):
            await _reply_loc(
                update.message,
                escape_md(relay_result.get("error", "Could not relay your reply right now.")),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=points_scope_kb(),
            )
        return

    from src.nadobro.handlers.vault_handler import handle_vault_text
    if await handle_vault_text(update, context):
        return

    from src.nadobro.llm.brief_intent import is_brief_request
    if is_brief_request(text):
        from src.nadobro.handlers.brief_commands import _send_brief
        await _send_brief(update, context)
        return

    conversation_intent = classify_conversation_intent(text)
    allow_operational_intents = conversation_intent.name not in {"learn", "debug"}

    if allow_operational_intents and await handle_position_management_intent(update, context, telegram_id, text):
        return

    # Desk text-to-trade: TWAP / triggers / chained exits / spot, behind a
    # confirm card. Owns Buy/Sell (spot) and Long/Short (perp) phrasing; the
    # legacy one-shot parser below remains the fallback when Desk declines.
    if allow_operational_intents:
        from src.nadobro.handlers.desk_handler import handle_desk_text

        if await handle_desk_text(update, context, telegram_id, text):
            return

    if allow_operational_intents and await handle_trade_intent_message(update, context, telegram_id, text):
        return

    if await _handle_interaction_intent_message(update, context, telegram_id, text):
        return

    if text.strip().lower() == "confirm":
        # Any tap ends a typed preview. Never let the chat answer as if it had acted.
        await _reply_loc(
            update.message,
            "ℹ️ Nothing is waiting for a confirm\\. Send the request again\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
        return

    # Abuse / cost guard: the managed-agent path below makes LLM + market/DB
    # calls. Throttle it per-user so a single account can't spam expensive
    # inference. Quick paths above (buttons, trade flows) are intentionally not
    # rate-limited so normal UX stays snappy.
    from src.nadobro.core.user_rate_limit import check_rate_limit as _llm_rate_limit

    allowed, retry_after = _llm_rate_limit(telegram_id, "llm")
    if not allowed:
        wait = max(1, int(retry_after + 0.5))
        await _reply_loc(
            update.message,
            "⏳ Easy bro, you're firing faster than I can think. "
            f"Give me ~{wait}s and hit me again.",
        )
        return

    if await _handle_managed_agent_message(update, context, telegram_id, username, text):
        return

    # Safety net: if every other handler refused the message and it looks like a
    # LOWIQPTS reply (bare number / yes / no), the user almost certainly intended
    # it for a points refresh whose pending state was lost. Surface that instead
    # of dumping the user into the AI chat handler.
    if looks_like_orphan_lowiqpts_reply(text):
        await _reply_loc(
            update.message,
            "⚠️ No points refresh in progress\\. Tap *🏆 Refresh points* to start a new one\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=points_scope_kb(),
        )
        return

    await _handle_nado_question(update, context, text)


async def _dispatch_reply_button(update, context, telegram_id, callback_data, text):
    lang = get_active_language()
    leave_typed_prompts(context)
    await leave_strategy_prompt(context, telegram_id)
    if await account.opens(Tap(telegram_id, context, "account", message=update.message), callback_data):
        return
    if callback_data in ("market:view", "nav:market_radar", "market:radar", "home:market_radar"):
        callback_data = "points:view"

    if callback_data == "nav:main":
        await run_blocking_db(clear_pending_user_state, context, telegram_id)
        await daily.home(Tap(telegram_id, context, "home", message=update.message))
        return

    if callback_data in ("nav:trade", "portfolio:view"):
        await run_blocking_db(clear_pending_user_state, context, telegram_id)
        if await start.not_connected(Tap(telegram_id, context, "start", message=update.message)):
            return

    if callback_data in ("pos:view", "portfolio:view"):
        await run_blocking_db(clear_pending_user_state, context, telegram_id)
        await open_portfolio(update, context, telegram_id)
        return

    if is_trade_card_mode_enabled() and callback_data in (
        "points:view",
        "refer:view",
        "alert:menu",
    ):
        await run_blocking_db(clear_pending_user_state, context, telegram_id)
        await open_home_card_view_from_message(update, context, telegram_id, callback_data)
        return

    if callback_data == "nav:trade":
        await trade_tap.open_from_message(update, context, telegram_id)
        return

    if callback_data.startswith("trade_flow:"):  # keyboards of older versions
        if callback_data in ("trade_flow:home", "trade_flow:cancel"):
            await _reply_loc(update.message, 
                localize_text("↩️ Returned to home\\.", lang),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=localize_markup(persistent_menu_kb(), lang),
            )
            return
        await trade_tap.open_from_message(update, context, telegram_id, callback_data)
        return

    if callback_data == "nav:strategy_hub":
        await run_blocking_db(clear_pending_user_state, context, telegram_id)
        await bots.other_bots(Tap(telegram_id, context, "vol", message=update.message))
        return

    if callback_data == "points:view":
        payload = await run_blocking(get_points_dashboard, telegram_id, "week")
        await _reply_loc(
            update.message,
            fmt_points_dashboard(payload),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=localize_markup(points_scope_kb(), lang),
        )
        return

    if callback_data == "refer:view":
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        payload = await run_blocking(get_referral_dashboard, telegram_id, network)
        await _reply_loc(
            update.message,
            fmt_referral_dashboard(payload),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=localize_markup(referral_kb(can_generate=bool(payload.get("remaining_codes"))), lang),
        )
        return

    if callback_data == "points:refresh":
        result = await request_points_refresh(context, telegram_id, update.effective_chat.id)
        if result.get("ok"):
            await _reply_loc(
                update.message,
                "⏳ Refresh requested\\. I will post your points update as soon as LOWIQPTS replies\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=localize_markup(points_scope_kb(), lang),
            )
        else:
            await _reply_loc(
                update.message,
                escape_md(result.get("error", "Could not refresh points right now.")),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=localize_markup(points_scope_kb(), lang),
            )
        return

    if callback_data == "alert:menu":
        await _reply_loc(update.message, 
            fmt_alert_menu_intro(),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=localize_markup(alerts_kb(), lang),
        )
        return

    await _reply_loc(update.message, 
        localize_text("Use the menu for your next action\\.", lang),
        parse_mode=ParseMode.MARKDOWN_V2,
    )


async def _typing_heartbeat(chat, stop_event: asyncio.Event, interval_seconds: float = 3.0):
    """Keep Telegram's typing indicator alive while a response is being prepared."""
    while not stop_event.is_set():
        try:
            await chat.send_action(ChatAction.TYPING)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue


def _should_update_streaming_draft(text: str, last_len: int, last_ts: float, now_ts: float) -> bool:
    delta = len(text) - int(last_len or 0)
    if delta < STREAM_DRAFT_MIN_CHARS or (now_ts - float(last_ts or 0.0)) < STREAM_DRAFT_MIN_SECONDS:
        return False
    if not text:
        return False
    # Prefer word-like updates so the draft feels like it is typing, not dumping paragraphs.
    return text[-1].isspace() or text[-1] in ".,;:!?)]}\n"


# Digits with an optional decimal point and exponent; commas only as exact thousands
# groups, so a decimal comma ("0,0215") is asked for again and never misread.
_TYPED_AMOUNT = re.compile(r"(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d+)?(?:e[+-]?\d{1,2})?|\.\d+", re.IGNORECASE)


def _alert_target(text: str, condition: str) -> float | None:
    """The alert level in ``text``, or None when it is not clearly one number.

    A price or PnL may carry ``$``, a funding rate ``%``. A price must be above 0."""
    raw = "".join(text.split()) if re.fullmatch(r"\s*[-+$\s]*\S+\s*%?\s*", text) else ""
    funding = condition.startswith("funding")
    sign, body = re.fullmatch(r"([-+]?\$?[-+]?)(.*)", raw).groups()
    if funding:
        body = body.removesuffix("%")
    if (funding and "$" in sign) or len(sign.replace("$", "")) > 1 or not _TYPED_AMOUNT.fullmatch(body):
        return None
    value = float(body.replace(",", "")) * (-1.0 if "-" in sign else 1.0)
    if not math.isfinite(value) or (value <= 0 and condition in ("above", "below")):
        return None
    return value


async def _handle_pending_alert(update, context, telegram_id, text):
    pending = context.user_data.get("pending_alert")
    if not pending:
        return False

    product = pending["product"]
    pre_selected_condition = pending.get("condition")
    valid_conditions = ("above", "below", "funding_above", "funding_below", "pnl_above", "pnl_below")
    words = text.lower().split(maxsplit=1) or [""]

    if words[0] not in valid_conditions and await run_blocking(_is_chat_command, text, "mainnet"):
        context.user_data.pop("pending_alert", None)
        return False

    # The prompt stays armed until an alert exists: one typo used to end it, and the
    # corrected price then created nothing (ui-alert-typo-drops-pending).
    if pre_selected_condition:
        # Condition was picked via button — user only enters target value
        condition = pre_selected_condition
        target = _alert_target(text, condition)
        if target is None:
            await _reply_loc(update.message,
                "⚠️ Invalid value\\. Please enter a number\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return True
    else:
        # Legacy flow: user types "above 100000"
        condition = words[0]
        target = _alert_target(words[1], condition) if len(words) == 2 else None
        if condition not in valid_conditions or target is None:
            await _reply_loc(update.message,
                "⚠️ Invalid format\\. Use: `above 100000` or `below 90000`",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return True

    # Defensive wrap: an unhandled exception here was the root cause of the
    # "I can't create alerts" bug — any DB failure crashed the handler with
    # no user-visible reply. (Audit 2026-05.)
    try:
        result = await run_blocking(create_alert, telegram_id, product, condition, target)
    except Exception:
        logger.exception(
            "alert create failed user=%s product=%s condition=%s",
            telegram_id, product, condition,
        )
        await _reply_loc(update.message,
            "❌ Could not create alert\\. Please try again in a moment\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=persistent_menu_kb(),
        )
        return True
    if result["success"]:
        context.user_data.pop("pending_alert", None)
        target_str = alert_target_text(condition, target)
        await _reply_loc(update.message, 
            f"✅ Alert set\\!\n"
            f"{escape_md(result['product'])} {escape_md(condition)} "
            f"{escape_md(target_str)}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=persistent_menu_kb(),
        )
    else:
        await _reply_loc(update.message, 
            f"❌ {escape_md(result['error'])}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=persistent_menu_kb(),
        )
    return True


def _is_chat_command(text: str, network: str) -> bool:
    """Is this a request to the bot, not a failed attempt at the number asked for?

    Deliberately narrow: whatever is not recognised is asked for again. Nothing
    that starts like a number passes, and neither does "sl 1.5", which the chat
    would apply to a live position without a confirmation. A desk order counts when
    it names a product and a size; the desk shows its own confirm card. Sync, and it
    may load the product catalog: call it via run_blocking."""
    words = text.split()
    if not words or not words[0][0].isalpha():
        return False
    if not any(ch.isdigit() for ch in text):
        return len(words) >= 2 or text.lower() == "stop"
    managed = parse_position_management_intent(text, network=network)
    if managed:
        return managed.get("action") in ("close_all", "limit_close", "close_market", "close_unclear")
    if parse_interaction_intent(text, network=network):
        return True
    from src.nadobro.trading import desk_parser, desk_plans

    if not desk_parser.looks_like_desk_text(text):
        return False
    perps, spots = desk_plans.resolve_catalogs(network)
    order = desk_parser.parse_desk_intent(text, perp_symbols=perps, spot_symbols=spots, allow_llm=False)
    return order.plan is not None and not order.clarify


async def _handle_pending_strategy_input(update, context, telegram_id, text):
    """A number for a question of the old setup cards: the page of today shows what is saved."""
    pending = context.user_data.get("pending_strategy_input")
    if not pending:
        pending = await run_blocking(load_strategy_pending_input, int(telegram_id))
    if not pending:
        return False
    context.user_data.pop("pending_strategy_input", None)
    await run_blocking(clear_strategy_pending_input, int(telegram_id))
    strategy = pending.get("strategy")
    if not re.fullmatch(r"\$?\d[\d.,]*\s*%?", text.strip()):
        return False
    if strategy in ("vol", "dn"):
        await bots.open_setup(Tap(telegram_id, context, strategy, message=update.message), strategy)
    elif strategy in MARKET_MAKING_STRATEGIES:
        await market_maker.old_button(Tap(telegram_id, context, "mm", message=update.message), "input", strategy)
    else:
        return False
    return True


async def _handle_pending_bro_input(update, context, telegram_id, text):
    pending = context.user_data.get("pending_bro_input")
    if not pending:
        return False

    field = pending.get("field")
    section = pending.get("section")
    context.user_data.pop("pending_bro_input", None)

    if field == "tp_sl":
        try:
            parts = text.strip().split(",")
            tp = float(parts[0].strip())
            sl = float(parts[1].strip())
        except (ValueError, IndexError):
            await _reply_loc(update.message, 
                "⚠️ Invalid format\\. Use `TP,SL` \\(example: `2.0,1.5`\\)",
                parse_mode=ParseMode.MARKDOWN_V2,
            )
            return True
        if tp < 0.3 or tp > 20 or sl < 0.3 or sl > 10:
            await _reply_loc(update.message, "⚠️ TP: 0\\.3\\-20%, SL: 0\\.3\\-10%", parse_mode=ParseMode.MARKDOWN_V2)
            return True
        def _mutate(s):
            bro = s.setdefault("strategies", {}).setdefault("bro", {})
            bro["tp_pct"] = tp
            bro["sl_pct"] = sl
        await run_blocking_db(update_user_settings, telegram_id, _mutate)
        continue_callback = "strategy:preview:bro"
        if section:
            continue_callback = f"bro:config_section:{section}"
        await _reply_loc(update.message, 
            f"✅ Alpha Agent TP/SL set to {tp:.1f}%/{sl:.1f}%",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ Continue Editing", callback_data=continue_callback)],
                [InlineKeyboardButton("🧠 Alpha Agent", callback_data="strategy:preview:bro")],
            ]),
        )
        return True

    elif field == "risk_level":
        val = text.strip().lower()
        if val not in ("conservative", "balanced", "aggressive"):
            await _reply_loc(update.message, "⚠️ Choose: conservative, balanced, or aggressive")
            return True
        def _mutate(s):
            s.setdefault("strategies", {}).setdefault("bro", {})["risk_level"] = val
        await run_blocking_db(update_user_settings, telegram_id, _mutate)
        continue_callback = "strategy:preview:bro"
        if section:
            continue_callback = f"bro:config_section:{section}"
        await _reply_loc(update.message, 
            f"✅ Alpha Agent risk set to {val.upper()}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ Continue Editing", callback_data=continue_callback)],
                [InlineKeyboardButton("🧠 Alpha Agent", callback_data="strategy:preview:bro")],
            ]),
        )
        return True

    else:
        try:
            value = float(text.strip())
        except ValueError:
            await _reply_loc(update.message, "⚠️ Please enter a number\\.", parse_mode=ParseMode.MARKDOWN_V2)
            return True
        limits = {
            "budget_usd": (10, 100000),
            "min_confidence": (0.1, 1.0),
            "leverage_cap": (1, 40),
            "max_positions": (1, 10),
        }
        lo, hi = limits.get(field, (0, 99999))
        if value < lo or value > hi:
            await _reply_loc(update.message, f"⚠️ Range: {lo} to {hi}")
            return True
        int_fields = {"leverage_cap", "max_positions"}
        def _mutate(s):
            bro = s.setdefault("strategies", {}).setdefault("bro", {})
            bro[field] = int(value) if field in int_fields else value
        await run_blocking_db(update_user_settings, telegram_id, _mutate)
        continue_callback = "strategy:preview:bro"
        if section:
            continue_callback = f"bro:config_section:{section}"
        await _reply_loc(update.message, 
            f"✅ Alpha Agent {field} set to {value}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ Continue Editing", callback_data=continue_callback)],
                [InlineKeyboardButton("🧠 Alpha Agent", callback_data="strategy:preview:bro")],
            ]),
        )
        return True


async def _handle_pending_referral_claim(update, context, telegram_id, text):
    """User tapped 'Claim Custom Code' and is now typing their desired code."""
    raw = (text or "").strip()
    if raw.lower() in ("cancel", "❌ cancel"):
        context.user_data.pop("pending_referral_claim", None)
        await _reply_loc(
            update.message,
            "Referral claim cancelled.",
            reply_markup=localize_markup(persistent_menu_kb(), get_active_language()),
        )
        return True

    # Codes are permanent once claimed, so only treat the message as a claim
    # attempt when it PLAUSIBLY is one: a single bare alphanumeric token. Any
    # other text (a trade like "long btc 0.01", a menu button, a question)
    # exits the claim flow and falls through to normal handling — previously
    # the flow hijacked every message, and normalize_code stripping
    # punctuation meant "long btc 0.01" was silently claimed as "LONGBTC001".
    if not raw.isalnum():
        context.user_data.pop("pending_referral_claim", None)
        return False

    normalized, error = validate_custom_code(raw)
    if error:
        await _reply_loc(
            update.message,
            f"⚠️ {error}\n\nType another code, or send `cancel` to abort.",
        )
        return True

    username = update.effective_user.username if update.effective_user else None
    user = await run_blocking(get_user, telegram_id)
    network = user.network_mode.value if user else "mainnet"
    ok, msg, row = await run_blocking(
        claim_referral_code, telegram_id, normalized, network=network
    )
    if not ok:
        await _reply_loc(
            update.message,
            f"⚠️ {msg}\n\nType another code, or send `cancel` to abort.",
        )
        return True

    context.user_data.pop("pending_referral_claim", None)
    payload = await run_blocking(get_referral_dashboard, telegram_id, network)
    text_out = fmt_referral_dashboard(payload)
    has_code = bool(payload.get("has_code"))
    try:
        await update.message.reply_text(
            text_out,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=localize_markup(referral_kb(has_code=has_code), get_active_language()),
        )
    except BadRequest:
        await update.message.reply_text(
            plain_text_fallback(text_out),
            reply_markup=localize_markup(referral_kb(has_code=has_code), get_active_language()),
        )
    return True


async def _handle_pending_question(update, context, telegram_id, text):
    if not context.user_data.get("pending_question"):
        return False
    context.user_data.pop("pending_question", None)
    await _handle_nado_question(update, context, text)
    return True


async def _handle_nado_question(update, context, question):
    import random
    chat_id = update.effective_chat.id
    draft_id = random.randint(1, 2**31 - 1)
    telegram_id = update.effective_user.id
    user = update.effective_user
    user_name = user.first_name or user.username or "trader"
    answer_mode = answer_mode_for_text(question)

    try:
        await update.message.chat.send_action(ChatAction.TYPING)
    except Exception:
        pass

    typing_task = None
    stop_typing = asyncio.Event()

    full_text = ""
    last_draft_len = 0
    last_draft_ts = 0.0
    draft_ok = True

    try:
        typing_task = asyncio.create_task(_typing_heartbeat(update.message.chat, stop_typing))
        try:
            # Show immediate visual feedback while retrieval/LLM warm-up happens.
            await context.bot.send_message_draft(
                chat_id=chat_id,
                draft_id=draft_id,
                text=localize_text("🧠 Trading Bro\n\nThinking..."),
            )
            last_draft_ts = time.time()
        except Exception:
            draft_ok = False

        async for chunk in stream_trading_bro_answer(question, telegram_id=telegram_id, user_name=user_name):
            full_text += chunk
            now_ts = time.time()
            if draft_ok and _should_update_streaming_draft(full_text, last_draft_len, last_draft_ts, now_ts):
                try:
                    await context.bot.send_message_draft(
                        chat_id=chat_id,
                        draft_id=draft_id,
                        text=f"🧠 Trading Bro\n\n{full_text}",
                    )
                    last_draft_len = len(full_text)
                    last_draft_ts = now_ts
                except Exception:
                    draft_ok = False

        if full_text.strip():
            await _reply_loc(update.message,
                fmt_bro_answer_card(full_text, mode=answer_mode),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=bro_answer_kb(answer_mode),
            )
        else:
            await _reply_loc(update.message,
                "⚠️ I couldn't generate an answer\\. Please try again\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🏠 Home", callback_data="nav:main")],
                ]),
            )
    except Exception as e:
        logger.error(f"Nado Q&A error: {e}", exc_info=True)
        if full_text.strip():
            try:
                await _reply_loc(update.message,
                    fmt_bro_answer_card(full_text, mode=answer_mode),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=bro_answer_kb(answer_mode),
                )
                return
            except Exception:
                pass
        await _reply_loc(update.message, 
            "⚠️ Something went wrong answering your question\\. Please try again\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🏠 Home", callback_data="nav:main")],
            ]),
        )
    finally:
        stop_typing.set()
        if typing_task:
            try:
                await typing_task
            except Exception:
                pass


async def _handle_managed_agent_message(update, context, telegram_id, username, text):
    if not is_managed_agent_enabled(telegram_id):
        return False

    increment_counter("managed_agent.turn.received")
    stop_typing = asyncio.Event()
    typing_task = None
    try:
        typing_task = asyncio.create_task(_typing_heartbeat(update.message.chat, stop_typing))
        with timed_metric("managed_agent.turn"):
            result = await handle_managed_agent_turn(
                telegram_id=telegram_id,
                text=text,
                username=username,
            )
    finally:
        stop_typing.set()
        if typing_task:
            try:
                await typing_task
            except Exception:
                pass
    if not result.get("handled"):
        increment_counter("managed_agent.turn.unhandled")
        return False

    increment_counter("managed_agent.turn.handled")
    route = str(result.get("route") or "unknown")
    increment_counter(f"managed_agent.route.{route}")
    reply_markup = persistent_menu_kb() if result.get("show_menu") else None
    if route == "strategy_start_card":
        strategy, product = result["strategy"], result["product"]
        context.user_data[f"strategy_pair:{strategy}"] = product
        # Market Maker keeps its coin in the setup, so the button itself names it.
        card = f"pair:{strategy}:{product}" if strategy in MARKET_MAKING_STRATEGIES else f"preview:{strategy}"
        reply_markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "▶ Open start card", callback_data=f"strategy:{card}")]])
    raw = (result.get("response") or "").strip() or "Done."
    if route == "analysis":
        answer_mode = str(result.get("mode") or answer_mode_for_text(text))
        formatted = fmt_bro_answer_card(raw, mode=answer_mode)
        reply_markup = bro_answer_kb(answer_mode)
    else:
        formatted = format_ai_response(raw)
    try:
        await _reply_loc(
            update.message,
            formatted,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=reply_markup,
        )
    except Exception:
        await _reply_loc(update.message, escape_md(raw), reply_markup=reply_markup)
    return True


async def _handle_interaction_intent_message(update, context, telegram_id, text):
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    intent = parse_interaction_intent(text, network=network)
    if not intent:
        return False

    action = intent.get("action")
    if action == "open_view":
        callback_data = intent.get("target")
        if not callback_data:
            return False
        await _dispatch_reply_button(update, context, telegram_id, callback_data, text)
        return True

    if action == "close_menu":
        await open_portfolio(update, context, telegram_id)      # each position there has its own close
        return True

    if action == "close_all":
        await open_close_all(update, context, telegram_id)
        return True

    if action == "close_product":
        product = intent.get("product")
        if not product:
            return False
        await trade_tap.review_close(update, context, telegram_id, str(product))
        return True

    return False


async def _handle_pending_admin_copy_wallet(update, context, telegram_id, text):
    if not context.user_data.get("pending_admin_copy_wallet"):
        return False
    context.user_data.pop("pending_admin_copy_wallet", None)

    from src.nadobro.users.admin_service import is_admin as check_admin, add_copy_trader
    if not check_admin(telegram_id):
        await _reply_loc(update.message, "⚠️ Admin access required\\.", parse_mode=ParseMode.MARKDOWN_V2, reply_markup=persistent_menu_kb())
        return True

    import re
    parts = text.strip().split(None, 1)
    wallet = parts[0]
    label = parts[1] if len(parts) > 1 else wallet[:10]

    if not re.match(r'^0x[0-9a-fA-F]{40}$', wallet):
        await _reply_loc(update.message,
            "⚠️ Invalid wallet address\\. Must be 42 characters starting with `0x`\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=persistent_menu_kb(),
        )
        return True

    ok, msg = await run_blocking_db(add_copy_trader, telegram_id, wallet, label=label, is_curated=True)
    prefix = "✅" if ok else "⚠️"
    await _reply_loc(update.message,
        f"{prefix} {escape_md(msg)}",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=persistent_menu_kb(),
    )
    return True
