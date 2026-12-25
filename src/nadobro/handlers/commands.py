import logging
import os
from telegram import Update
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from src.nadobro.i18n import language_context, get_user_language, localize_text, localize_markup, get_active_language
from src.nadobro.handlers.render_utils import plain_text_fallback
from src.nadobro.users.user_service import get_or_create_user, get_user

INTRO_VIDEO_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "intro_video.mov")
from src.nadobro.handlers.formatters import (
    fmt_help,
    fmt_ink_airdrop_card,
    fmt_ops_overview,
    fmt_revoke_card,
)
from src.nadobro.handlers.keyboards import (
    persistent_menu_kb,
    onboarding_language_kb,
    onboarding_accept_tos_kb,
    status_kb,
    back_kb,
)
from src.nadobro.strategy.bot_runtime import get_user_bot_status
from src.nadobro.venue.nado_tooling_service import get_ops_diagnostics
from src.nadobro.users.onboarding_service import (
    is_new_onboarding_complete,
    get_new_onboarding_state,
)
from src.nadobro.handlers.taps import daily, stopping
from src.nadobro.handlers.taps.router import Tap
from src.nadobro.core.async_utils import run_blocking
from src.nadobro.users.referral_service import (
    REFERRAL_LINK_PREFIX,
    normalize_referral_payload,
    redeem_referral_code,
)
logger = logging.getLogger(__name__)


# New onboarding messages (exact copy from spec)
WELCOME_MSG = """Step 1 of 2 · Language

Welcome to Nadobro 👋

Trade perps on Nado straight from Telegram. Type the trade, tap to confirm, done. Automation, portfolio, and AI are all here too.

Pick your language:"""

WELCOME_CARD_MSG = """Step 2 of 2 · Accept terms

🔥 You're in.

Tapping *"Let's Get It"* means you're good with the Terms of Use & Privacy Policy.

🔐 How it works:
We spin up a secure 1CT signing key for your account. Your main wallet keys are never touched. Revoke whenever you want.

Ready?"""

async def cmd_start(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    username = update.effective_user.username
    language_code = getattr(update.effective_user, "language_code", None)

    user, is_new, _ = get_or_create_user(telegram_id, username, language_code=language_code)

    # /start is the universal escape hatch: commands never reach the text
    # pipeline (the MessageHandler filters out bot commands), so any stuck
    # multi-step flow (referral claim, custom inputs, wallet flow) must be
    # cleared HERE or the user stays trapped in it.
    from src.nadobro.handlers.state_reset import clear_pending_user_state

    clear_pending_user_state(context, telegram_id)

    start_arg = context.args[0] if getattr(context, "args", None) else None
    if start_arg:
        raw = str(start_arg).strip()
        if raw.lower().startswith(REFERRAL_LINK_PREFIX) or normalize_referral_payload(raw):
            normalized = normalize_referral_payload(raw)
            if normalized:
                try:
                    ok, msg = await run_blocking(
                        redeem_referral_code, telegram_id, username, normalized
                    )
                    if ok:
                        logger.info(
                            "Referral linked on /start telegram_id=%s code_prefix=%s",
                            telegram_id,
                            normalized[:3],
                        )
                    else:
                        logger.info(
                            "Referral redemption skipped on /start telegram_id=%s reason=%s",
                            telegram_id,
                            msg,
                        )
                except Exception as exc:
                    logger.warning(
                        "Referral redemption raised on /start telegram_id=%s: %s",
                        telegram_id,
                        exc,
                    )

    if not is_new_onboarding_complete(telegram_id):
        state = get_new_onboarding_state(telegram_id)
        if not state.get("language"):
            if is_new and os.path.exists(INTRO_VIDEO_PATH):
                try:
                    with open(INTRO_VIDEO_PATH, "rb") as vf:
                        await update.message.reply_video(video=vf)
                except Exception as e:
                    logger.warning("Failed to send intro video: %s", e)
            await update.message.reply_text(
                WELCOME_MSG,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=onboarding_language_kb(),
            )
            return
        with language_context(get_user_language(telegram_id)):
            lang = get_active_language()
            await update.message.reply_text(
                localize_text(WELCOME_CARD_MSG, lang),
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=localize_markup(onboarding_accept_tos_kb(), lang),
            )
        return

    with language_context(get_user_language(telegram_id)):
        await daily.home(Tap(telegram_id, context, "home", message=update.message))


async def cmd_help(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        # Always send a visible reply — same fix as /status. The card-edit
        # path applied the guide to the remembered home-card bubble, which may
        # have scrolled far off-screen, so /help looked like a silent no-op.
        lang = get_active_language()
        localized = localize_text(fmt_help(), lang)
        try:
            await update.message.reply_text(
                localized,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=localize_markup(back_kb(), lang),
            )
        except Exception:
            await update.message.reply_text(
                plain_text_fallback(localized),
                reply_markup=localize_markup(back_kb(), lang),
            )


async def _open_bot(update: Update, context: CallbackContext, page) -> None:
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        await page(Tap(telegram_id, context, "run", message=update.message))


async def cmd_status(update: Update, context: CallbackContext):
    await _open_bot(update, context, daily.bot)


async def cmd_stop(update: Update, context: CallbackContext):
    """The check screen. /stop_all is the one that acts at once."""
    await _open_bot(update, context, stopping.review)


async def cmd_ops(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        status = await run_blocking(get_user_bot_status, telegram_id)
        ops = await run_blocking(get_ops_diagnostics, telegram_id)
        text = fmt_ops_overview(status, ops)

        lang = get_active_language()
        localized = localize_text(text, lang)
        reply_markup = localize_markup(
            status_kb(
                is_running=bool(status.get("running")),
                strategy_label=str(status.get("strategy") or "").upper() or None,
            ),
            lang,
        )
        try:
            await update.message.reply_text(
                localized,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=reply_markup,
            )
        except Exception:
            await update.message.reply_text(
                plain_text_fallback(localized),
                reply_markup=reply_markup,
            )


async def cmd_stop_all(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        await stopping.stop_all(telegram_id, update.message)


async def cmd_revoke(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        lang = get_active_language()
        await update.message.reply_text(
            localize_text(fmt_revoke_card(), lang),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=localize_markup(persistent_menu_kb(), lang),
        )


async def cmd_airdrop(update: Update, context: CallbackContext):
    """/airdrop [address] — Ink airdrop allocation from the Nado archive.

    Without an argument, checks the user's linked main wallet. The airdrop is
    a mainnet program, so the mainnet archive is queried regardless of the
    bot's selected network — testnet mode must never show a false 0.
    """
    from src.nadobro.venue.nado_archive import normalize_evm_address, query_ink_airdrop

    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        lang = get_active_language()

        raw_arg = ""
        if getattr(context, "args", None):
            raw_arg = str(context.args[0] or "").strip()
        address = normalize_evm_address(raw_arg) if raw_arg else ""
        if raw_arg and not address:
            await update.message.reply_text(
                localize_text(
                    "That doesn't look like a wallet address. Send /airdrop 0x… with a 40-hex-character address.",
                    lang,
                )
            )
            return
        if not address:
            user = await run_blocking(get_user, telegram_id)
            address = normalize_evm_address(getattr(user, "main_address", "") or "")
            if not address:
                await update.message.reply_text(
                    localize_text(
                        "No wallet linked yet. Link one via /start, or check any address with /airdrop 0x…",
                        lang,
                    )
                )
                return

        amount = await run_blocking(query_ink_airdrop, "mainnet", address)
        if amount is None:
            # Archive unreachable / rate-limited — never claim "0" here.
            await update.message.reply_text(
                localize_text(
                    "Couldn't reach the Nado archive to check the allocation. Try again in a minute.",
                    lang,
                )
            )
            return

        localized = localize_text(fmt_ink_airdrop_card(address, amount), lang)
        try:
            await update.message.reply_text(localized, parse_mode=ParseMode.MARKDOWN_V2)
        except Exception:
            await update.message.reply_text(plain_text_fallback(localized))


async def cmd_mm_status(update: Update, context: CallbackContext):
    await _open_bot(update, context, daily.bot)


async def cmd_mm_fills(update: Update, context: CallbackContext):
    """The bot card: its Trades button lists the fills."""
    await _open_bot(update, context, daily.trades)
