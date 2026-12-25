"""The typed close-all that waits for "confirm": its copy in ``bot_state``."""
from __future__ import annotations

import logging
import time

from src.nadobro.db import execute
from src.nadobro.models.database import get_bot_state, set_bot_state

logger = logging.getLogger(__name__)

TEXT_CLOSE_ALL_PENDING_TTL_SECONDS = 600


def _close_all_key(telegram_user_id: int) -> str:
    return f"text_close_all_pending:{int(telegram_user_id)}"


def persist_text_close_all_pending(telegram_user_id: int) -> None:
    set_bot_state(_close_all_key(telegram_user_id), {"_ts": time.time()})


def load_text_close_all_pending(telegram_user_id: int) -> bool:
    row = get_bot_state(_close_all_key(telegram_user_id))
    if not row or not isinstance(row, dict):
        return False
    ts = float(row.get("_ts") or 0)
    if ts and time.time() - ts > TEXT_CLOSE_ALL_PENDING_TTL_SECONDS:
        clear_text_close_all_pending(telegram_user_id)
        return False
    return True


def clear_text_close_all_pending(telegram_user_id: int) -> bool:
    try:
        execute("DELETE FROM bot_state WHERE key = %s", (_close_all_key(telegram_user_id),))
        return True
    except Exception:
        logger.exception("Failed to clear text_close_all_pending for uid=%s", telegram_user_id)
        return False
