"""The questions of the old setup cards that were still open at a restart. No new ones are
saved: the pages in ``handlers/taps`` keep theirs in memory."""

import time

from src.nadobro.db import execute
from src.nadobro.models.database import get_bot_state

STRATEGY_PENDING_TTL_SECONDS = 3600


def _key(telegram_user_id: int) -> str:
    return f"strategy_pending_input:{int(telegram_user_id)}"


def load_strategy_pending_input(telegram_user_id: int) -> dict | None:
    row = get_bot_state(_key(telegram_user_id))
    if not row or not isinstance(row, dict):
        return None
    ts = float(row.get("_ts") or row.get("ts") or 0)
    if ts and time.time() - ts > STRATEGY_PENDING_TTL_SECONDS:
        clear_strategy_pending_input(telegram_user_id)
        return None
    return {
        "strategy": row.get("strategy"),
        "field": row.get("field"),
        "section": row.get("section"),
    }


def clear_strategy_pending_input(telegram_user_id: int) -> None:
    execute("DELETE FROM bot_state WHERE key = %s", (_key(telegram_user_id),))
