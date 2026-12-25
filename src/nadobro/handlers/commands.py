import logging
from telegram import BotCommand, Update
from telegram.ext import CallbackContext
from telegram.constants import ParseMode
from src.nadobro.i18n import LANGUAGE_LABELS, language_context, get_user_language, localize_text, localize_markup, get_active_language
from src.nadobro.handlers.render_utils import plain_text_fallback
from src.nadobro.users.user_service import get_or_create_user, get_user
from src.nadobro.handlers.formatters import (
    fmt_ink_airdrop_card,
    fmt_ops_overview,
)
from src.nadobro.handlers.keyboards import status_kb
from src.nadobro.strategy.bot_runtime import get_user_bot_status
from src.nadobro.venue.nado_tooling_service import get_ops_diagnostics
from src.nadobro.handlers.taps import account, daily, start, stopping
from src.nadobro.handlers.taps.router import Tap
from src.nadobro.core.async_utils import run_blocking, run_blocking_db
from src.nadobro.screens.start import commands as command_menu
from src.nadobro.users.referral_service import (
    REFERRAL_LINK_PREFIX,
    normalize_referral_payload,
    redeem_referral_code,
)

logger = logging.getLogger(__name__)


async def set_command_menu(bot) -> None:
    """The seven commands of the menu. Telegram picks the list of the phone's language."""
    for lang in LANGUAGE_LABELS:
        with language_context(lang):
            menu = [BotCommand(name, words) for name, words in command_menu()]
        await bot.set_my_commands(menu, language_code=None if lang == "en" else lang)


async def cmd_start(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    username = update.effective_user.username
    language_code = getattr(update.effective_user, "language_code", None)

    await run_blocking_db(get_or_create_user, telegram_id, username, language_code=language_code)

    # /start is the universal escape hatch: commands never reach the text
    # pipeline (the MessageHandler filters out bot commands), so any stuck
    # multi-step flow (referral claim, custom inputs) must be cleared HERE or
    # the user stays trapped in it. A trading key that waits to be saved stays.
    from src.nadobro.handlers.state_reset import clear_pending_user_state

    await run_blocking_db(clear_pending_user_state, context, telegram_id)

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

    with language_context(get_user_language(telegram_id)):
        await daily.home(Tap(telegram_id, context, "home", message=update.message))


async def cmd_help(update: Update, context: CallbackContext):
    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        await start.help_page(Tap(telegram_id, context, "start", message=update.message))


async def _open(update: Update, context: CallbackContext, view: str) -> None:
    from src.nadobro.handlers.messages import _dispatch_reply_button

    telegram_id = update.effective_user.id
    with language_context(get_user_language(telegram_id)):
        await _dispatch_reply_button(update, context, telegram_id, view, "")


async def cmd_portfolio(update: Update, context: CallbackContext):
    await _open(update, context, "portfolio:view")


async def cmd_trade(update: Update, context: CallbackContext):
    await _open(update, context, "nav:trade")


async def cmd_alerts(update: Update, context: CallbackContext):
    await _open(update, context, "alert:menu")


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
        await account.disconnect(Tap(telegram_id, context, "account", message=update.message))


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
