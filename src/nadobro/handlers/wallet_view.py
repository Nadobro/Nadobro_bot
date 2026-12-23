import logging

from eth_account import Account

from src.nadobro.core.async_utils import run_blocking
from src.nadobro.handlers.formatters import fmt_wallet_connect_card, fmt_wallet_info
from src.nadobro.handlers.keyboards import wallet_kb, wallet_kb_not_linked
from src.nadobro.i18n import get_active_language, localize_text
from src.nadobro.users.user_service import get_user_wallet_info
from src.nadobro.users.wallet_pending_flow import (
    clear_key_messages,
    load_key_messages,
    load_wallet_pending_flow,
    persist_wallet_pending_flow,
    remember_key_message,
)

logger = logging.getLogger(__name__)


async def note_key_message(context, telegram_id: int, text: str, chat_id, message_id) -> None:
    """SECURITY: call after sending any wallet card. If it showed the 1CT key,
    record the message so linking can remove it, even after a restart."""
    pk_hex = str((context.user_data.get("wallet_linked_signer_pk") if context is not None else None) or "")
    if not pk_hex or pk_hex not in text or chat_id is None or message_id is None:
        return
    try:
        await run_blocking(remember_key_message, int(telegram_id), chat_id, message_id)
    except Exception:  # policy: degrade-ok(the card itself was sent; only its clean-up is lost)
        logger.warning("wallet: could not record a signer card uid=%s", telegram_id, exc_info=True)


async def remove_key_messages(bot, telegram_id: int) -> None:
    """SECURITY: take every message that showed the 1CT key out of the chat."""
    try:
        for shown in await run_blocking(load_key_messages, int(telegram_id)):
            try:
                await bot.delete_message(**shown)
            except Exception:
                try:
                    # Telegram refuses to delete old messages. Blank the text instead.
                    await bot.edit_message_text(
                        localize_text("🔒 Trading key removed.", get_active_language()), **shown)
                except Exception as exc:
                    logger.warning("wallet: signer card not removed uid=%s: %s", telegram_id, exc)
        await run_blocking(clear_key_messages, int(telegram_id))
    except Exception:  # policy: degrade-ok(the wallet is already linked)
        logger.warning("wallet: signer card clean-up failed uid=%s", telegram_id, exc_info=True)


def _seed_wallet_flow_context(context, *, flow: str, pk_hex: str, linked_addr: str) -> None:
    context.user_data["wallet_flow"] = flow
    context.user_data["wallet_linked_signer_pk"] = pk_hex
    context.user_data["wallet_linked_signer_address"] = linked_addr


def hydrate_wallet_flow_context(context, telegram_id: int) -> bool:
    if context.user_data.get("wallet_flow"):
        return True
    pending = load_wallet_pending_flow(int(telegram_id))
    if not pending:
        return False
    _seed_wallet_flow_context(
        context,
        flow=pending["flow"],
        pk_hex=pending["pk_hex"],
        linked_addr=pending["linked_signer_address"],
    )
    return True


def _ensure_pending_wallet_signer(context, telegram_id: int) -> tuple[str, str]:
    pk_hex = str(context.user_data.get("wallet_linked_signer_pk") or "").strip()
    linked_addr = str(context.user_data.get("wallet_linked_signer_address") or "").strip()
    if pk_hex and linked_addr:
        persist_wallet_pending_flow(
            telegram_id,
            flow=str(context.user_data.get("wallet_flow") or "awaiting_main_address"),
            pk_hex=pk_hex,
            linked_signer_address=linked_addr,
        )
        return pk_hex, linked_addr
    pending = load_wallet_pending_flow(int(telegram_id))
    if pending:
        _seed_wallet_flow_context(
            context,
            flow=pending["flow"],
            pk_hex=pending["pk_hex"],
            linked_addr=pending["linked_signer_address"],
        )
        return pending["pk_hex"], pending["linked_signer_address"]
    account = Account.create()
    pk_hex = account.key.hex()
    if not pk_hex.startswith("0x"):
        pk_hex = "0x" + pk_hex
    linked_addr = account.address
    _seed_wallet_flow_context(
        context,
        flow="awaiting_main_address",
        pk_hex=pk_hex,
        linked_addr=linked_addr,
    )
    persist_wallet_pending_flow(
        telegram_id,
        flow="awaiting_main_address",
        pk_hex=pk_hex,
        linked_signer_address=linked_addr,
    )
    return pk_hex, linked_addr


def build_wallet_view_payload(telegram_id: int, context=None, verify_signer: bool = True):
    info = get_user_wallet_info(telegram_id, verify_signer=verify_signer)
    is_linked = bool(info and info.get("is_linked"))
    if not is_linked and context is not None:
        pk_hex, _ = _ensure_pending_wallet_signer(context, telegram_id)
        return fmt_wallet_connect_card(pk_hex), wallet_kb_not_linked()
    return fmt_wallet_info(info), (wallet_kb() if is_linked else wallet_kb_not_linked())
