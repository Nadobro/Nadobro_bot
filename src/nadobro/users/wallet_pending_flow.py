"""Persist in-progress wallet linking across webhook workers and restarts."""

from __future__ import annotations

import base64
import logging
import time

from src.nadobro.db import execute
from src.nadobro.models.database import get_bot_state, set_bot_state
from src.nadobro.core.crypto import decrypt_with_server_key, encrypt_with_server_key

logger = logging.getLogger(__name__)

WALLET_PENDING_TTL_SECONDS = 3600


def _key(telegram_user_id: int) -> str:
    return f"wallet_pending_flow:{int(telegram_user_id)}"


def persist_wallet_pending_flow(
    telegram_user_id: int, *, pk_hex: str, linked_signer_address: str, main_address: str = "",
) -> None:
    """``main_address``: the wallet the key is for, once the user has sent it."""
    ciphertext = encrypt_with_server_key(pk_hex.encode("utf-8"))
    set_bot_state(
        _key(telegram_user_id),
        {
            "encrypted_pk_b64": base64.b64encode(ciphertext).decode("ascii"),
            "linked_signer_address": linked_signer_address,
            "main_address": main_address,
            "_ts": time.time(),
        },
    )


def load_wallet_pending_flow(telegram_user_id: int) -> dict | None:
    """``{"pk_hex", "linked_signer_address", "main_address"}``, or None when no key waits."""
    row = get_bot_state(_key(telegram_user_id))
    if not row or not isinstance(row, dict):
        return None
    ts = float(row.get("_ts") or 0)
    if ts and time.time() - ts > WALLET_PENDING_TTL_SECONDS:
        clear_wallet_pending_flow(telegram_user_id)
        return None
    enc_b64 = row.get("encrypted_pk_b64")
    linked_addr = str(row.get("linked_signer_address") or "").strip()
    if not enc_b64 or not linked_addr:
        return None
    try:
        pk_hex = decrypt_with_server_key(base64.b64decode(str(enc_b64))).decode("utf-8")
    except Exception:
        logger.warning("Failed to decrypt wallet_pending_flow uid=%s", telegram_user_id)
        clear_wallet_pending_flow(telegram_user_id)
        return None
    # Rows written before the address was kept here have none.
    return {"pk_hex": pk_hex, "linked_signer_address": linked_addr,
            "main_address": str(row.get("main_address") or "")}


def _shown_messages_row(telegram_user_id: int) -> str:
    return f"wallet_key_messages:{int(telegram_user_id)}"


# Chat messages that show the plaintext 1CT signer. Stored apart from the
# pending key, which can expire while the messages stay visible.
_MAX_SHOWN_MESSAGES = 20


def load_key_messages(telegram_user_id: int) -> list[dict]:
    row = get_bot_state(_shown_messages_row(telegram_user_id))
    messages = row.get("messages") if isinstance(row, dict) else None
    return [m for m in messages or [] if isinstance(m, dict)]


def remember_key_message(telegram_user_id: int, chat_id: int, message_id: int) -> None:
    shown = {"chat_id": int(chat_id), "message_id": int(message_id)}
    messages = [m for m in load_key_messages(telegram_user_id) if m != shown]
    set_bot_state(
        _shown_messages_row(telegram_user_id),
        {"messages": [*messages, shown][-_MAX_SHOWN_MESSAGES:]},
    )


def forget_key_message(telegram_user_id: int, chat_id: int, message_id: int) -> None:
    """The message shows something else now, so it must not be deleted with the key."""
    shown = {"chat_id": int(chat_id), "message_id": int(message_id)}
    messages = load_key_messages(telegram_user_id)
    if shown in messages:
        set_bot_state(_shown_messages_row(telegram_user_id), {"messages": [m for m in messages if m != shown]})


def clear_key_messages(telegram_user_id: int) -> None:
    execute("DELETE FROM bot_state WHERE key = %s", (_shown_messages_row(telegram_user_id),))


def clear_wallet_pending_flow(telegram_user_id: int) -> None:
    execute("DELETE FROM bot_state WHERE key = %s", (_key(telegram_user_id),))
