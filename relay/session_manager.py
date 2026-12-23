import logging
import os
import secrets
from typing import Optional

import asyncpg

from relay.db import get_pool
from relay import lowiq_turn
from relay.telegram_client import click_message_button, get_lowiqpts_entity, send_message

logger = logging.getLogger("relay.sessions")


def _generate_session_id() -> str:
    return f"sess_{secrets.token_urlsafe(16)}"


# Serialises claims of the @lowiqpts conversation (see _claim_conversation).
_CLAIM_LOCK_K1 = 0x4C4F5751
_CLAIM_LOCK_K2 = 0x434C414D


def _env_seconds(name: str, default: float) -> float:
    return float(os.environ.get(name) or default)


def _channel_busy() -> dict:
    return {
        "ok": False,
        "error": "channel_busy",
        "detail": "LOWIQPTS relay channel is busy with another refresh. Try again in a minute.",
    }


async def _claim_conversation(conn, telegram_user_id: int) -> bool:
    """True when this user may open a conversation now. Call inside a
    transaction that then inserts the session.

    All users share one Telegram account talking to @lowiqpts and its replies
    carry no session id, so two open conversations would swap reports. One is
    open at a time. A holder gives way only when someone else asks, so a slow
    answer is still waited for while the channel is not wanted. Bot polling does
    not count as activity: it goes on for abandoned conversations too.
    """
    await conn.execute(
        "SELECT pg_advisory_xact_lock($1::int, $2::int)", _CLAIM_LOCK_K1, _CLAIM_LOCK_K2
    )
    expired = await conn.fetch(
        """
        UPDATE relay_sessions
        SET status = 'expired', updated_at = now()
        WHERE status = 'active' AND telegram_user_id <> $1
          AND (updated_at < now() - make_interval(secs => $2::double precision)
               OR created_at < now() - make_interval(secs => $3::double precision))
        RETURNING id
        """,
        telegram_user_id,
        _env_seconds("RELAY_SESSION_IDLE_SECONDS", 300),
        _env_seconds("RELAY_SESSION_MAX_SECONDS", 900),
    )
    for row in expired:
        logger.info("Session %s gave way to a waiting user", row["id"])
    # The short quiet period keeps a trailing message of the last conversation
    # from landing in the next one.
    busy = await conn.fetchval(
        """
        SELECT 1 FROM relay_sessions
        WHERE telegram_user_id <> $1
          AND (status = 'active' OR updated_at > now() - make_interval(secs => $2::double precision))
        LIMIT 1
        """,
        telegram_user_id,
        _env_seconds("RELAY_SESSION_HANDOFF_SECONDS", 10),
    )
    if busy:
        return False
    await conn.execute(
        """
        UPDATE relay_sessions SET status = 'closed', updated_at = now()
        WHERE telegram_user_id = $1 AND status = 'active'
        """,
        telegram_user_id,
    )
    return True


async def create_session(
    telegram_user_id: int,
    chat_id: int,
    wallet: str,
    request_id: str,
) -> dict:
    pool = get_pool()
    session_id = _generate_session_id()
    entity = await get_lowiqpts_entity()
    wait_sec = float(os.environ.get("RELAY_LOWIQ_CHANNEL_WAIT_SECONDS", "180") or "180")

    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                existing = await conn.fetchval(
                    "SELECT id FROM relay_sessions WHERE request_id = $1 AND status = 'active'",
                    request_id,
                )
                if existing:
                    return {"ok": True, "session_id": existing}
                if not await _claim_conversation(conn, telegram_user_id):
                    return _channel_busy()
                await conn.execute(
                    """
                    INSERT INTO relay_sessions
                        (id, telegram_user_id, chat_id, wallet, request_id, lowiqpts_chat_id, status)
                    VALUES ($1, $2, $3, $4, $5, $6, 'active')
                    """,
                    session_id,
                    telegram_user_id,
                    chat_id,
                    wallet,
                    request_id,
                    entity.id,
                )
        except asyncpg.UniqueViolationError:
            return _channel_busy()

    async def _send_nado():
        await send_message(entity, f"/nado {wallet}")

    try:
        ok = await lowiq_turn.run_exclusive_lowiq_channel(
            pool,
            timeout_seconds=wait_sec,
            coro=_send_nado,
        )
        if not ok:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE relay_sessions SET status = 'failed', updated_at = now() WHERE id = $1",
                    session_id,
                )
            return _channel_busy()
    except Exception as e:
        logger.error(
            "Telegram send failed for session %s, cleaning up: %s",
            session_id,
            e,
            exc_info=True,
        )
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE relay_sessions SET status = 'failed', updated_at = now() WHERE id = $1",
                session_id,
            )
        raise

    logger.info("Session %s created for wallet=%s req=%s", session_id, wallet[:10], request_id)
    return {"ok": True, "session_id": session_id}


async def reply_to_session(session_id: str, text: str) -> dict:
    pool = get_pool()
    wait_sec = float(os.environ.get("RELAY_LOWIQ_CHANNEL_WAIT_SECONDS", "180") or "180")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, status FROM relay_sessions WHERE id = $1",
            session_id,
        )
    if not row:
        return {"ok": False, "error": "session_not_found"}
    if row["status"] != "active":
        return {"ok": False, "error": "session_closed"}

    entity = await get_lowiqpts_entity()

    async def _send_reply():
        await send_message(entity, text)

    ok = await lowiq_turn.run_exclusive_lowiq_channel(
        pool,
        timeout_seconds=wait_sec,
        coro=_send_reply,
    )
    if not ok:
        return {
            "ok": False,
            "error": "channel_busy",
            "detail": "LOWIQPTS relay channel is busy; retry shortly.",
        }

    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE relay_sessions SET updated_at = now() WHERE id = $1",
            session_id,
        )

    logger.info("Reply sent in session %s: %s", session_id, text[:40])
    return {"ok": True}


async def close_session(session_id: str, reason: Optional[str] = None) -> dict:
    pool = get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE relay_sessions SET status = 'closed', updated_at = now() WHERE id = $1 AND status = 'active'",
            session_id,
        )
    if result == "UPDATE 0":
        return {"ok": False, "error": "session_not_found_or_already_closed"}

    logger.info("Session %s closed (reason=%s)", session_id, reason or "none")
    return {"ok": True}


async def reply_option_to_session(session_id: str, option_text: str, source_message_id: int) -> dict:
    pool = get_pool()
    wait_sec = float(os.environ.get("RELAY_LOWIQ_CHANNEL_WAIT_SECONDS", "180") or "180")
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, status FROM relay_sessions WHERE id = $1",
            session_id,
        )
    if not row:
        return {"ok": False, "error": "session_not_found"}
    if row["status"] != "active":
        return {"ok": False, "error": "session_closed"}

    entity = await get_lowiqpts_entity()

    async def _click_option():
        await click_message_button(entity, int(source_message_id), str(option_text))

    ok = await lowiq_turn.run_exclusive_lowiq_channel(
        pool,
        timeout_seconds=wait_sec,
        coro=_click_option,
    )
    if not ok:
        return {
            "ok": False,
            "error": "channel_busy",
            "detail": "LOWIQPTS relay channel is busy; retry shortly.",
        }

    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE relay_sessions SET updated_at = now() WHERE id = $1",
            session_id,
        )

    logger.info("Option clicked in session %s: %s", session_id, option_text[:40])
    return {"ok": True}


async def get_active_session_ids() -> list[str]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id FROM relay_sessions WHERE status = 'active'"
        )
    return [row["id"] for row in rows]


async def cleanup_idle_sessions() -> int:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            UPDATE relay_sessions
            SET status = 'expired', updated_at = now()
            WHERE status = 'active'
              AND GREATEST(updated_at, COALESCE(last_polled_at, updated_at))
                  < now() - interval '5 minutes'
            RETURNING id
            """
        )
    count = len(rows or [])
    if count > 0:
        logger.info("Cleaned up %d idle sessions", count)
    return count
