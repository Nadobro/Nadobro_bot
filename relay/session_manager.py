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
    open at a time, and a message we sent keeps the channel until it is answered
    (``awaiting_reply_since``), even when its conversation was cancelled: the
    answer would otherwise land in the next user's conversation. @lowiqpts can
    take 20+ minutes, so only RELAY_ANSWER_WAIT_SECONDS ends that wait.

    With nothing unanswered, a holder gives way when someone else asks. Bot
    polling does not count as activity: it goes on for abandoned conversations.
    """
    await conn.execute(
        "SELECT pg_advisory_xact_lock($1::int, $2::int)", _CLAIM_LOCK_K1, _CLAIM_LOCK_K2
    )
    answer_wait = _env_seconds("RELAY_ANSWER_WAIT_SECONDS", 1800)
    expired = await conn.fetch(
        """
        UPDATE relay_sessions
        SET status = 'expired', updated_at = now()
        WHERE status = 'active' AND telegram_user_id <> $1
          AND (updated_at < now() - make_interval(secs => $2::double precision)
               OR created_at < now() - make_interval(secs => $3::double precision))
          AND (awaiting_reply_since IS NULL
               OR awaiting_reply_since < now() - make_interval(secs => $4::double precision))
        RETURNING id
        """,
        telegram_user_id,
        _env_seconds("RELAY_SESSION_IDLE_SECONDS", 300),
        _env_seconds("RELAY_SESSION_MAX_SECONDS", 900),
        answer_wait,
    )
    for row in expired:
        logger.info("Session %s gave way to a waiting user", row["id"])
    # The short quiet period keeps a trailing message of the last conversation
    # (the image after its summary) from landing in the next one.
    busy = await conn.fetchval(
        """
        SELECT 1 FROM relay_sessions
        WHERE telegram_user_id <> $1
          AND (status = 'active'
               OR updated_at > now() - make_interval(secs => $2::double precision)
               OR awaiting_reply_since > now() - make_interval(secs => $3::double precision))
        LIMIT 1
        """,
        telegram_user_id,
        _env_seconds("RELAY_SESSION_HANDOFF_SECONDS", 10),
        answer_wait,
    )
    if busy:
        return False
    # Whatever other users still had unanswered is past the wait: given up on, so
    # it must not use up an answer to this conversation.
    await conn.execute(
        """
        UPDATE relay_sessions SET awaiting_reply_since = NULL
        WHERE telegram_user_id <> $1 AND awaiting_reply_since IS NOT NULL
        """,
        telegram_user_id,
    )
    await conn.execute(
        """
        UPDATE relay_sessions SET status = 'closed', updated_at = now()
        WHERE telegram_user_id = $1 AND status = 'active'
        """,
        telegram_user_id,
    )
    return True


async def _send_in_session(session_id: str, send) -> dict:
    """Send one message for an open conversation, on the shared channel.

    It is recorded as unanswered before it goes out, so a fast reply cannot be
    missed. A send that raises stays recorded: it may have been delivered."""
    pool = get_pool()
    sent = False

    async def _turn():
        nonlocal sent
        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE relay_sessions SET awaiting_reply_since = now(), updated_at = now()
                WHERE id = $1 AND status = 'active'
                """,
                session_id,
            )
        if result == "UPDATE 0":
            return  # closed while waiting for the channel: no longer ours to use
        sent = True
        await send()

    ok = await lowiq_turn.run_exclusive_lowiq_channel(
        pool,
        timeout_seconds=float(os.environ.get("RELAY_LOWIQ_CHANNEL_WAIT_SECONDS", "180") or "180"),
        coro=_turn,
    )
    if not ok:
        return {
            "ok": False,
            "error": "channel_busy",
            "detail": "LOWIQPTS relay channel is busy; retry shortly.",
        }
    return {"ok": True} if sent else {"ok": False, "error": "session_closed"}


async def create_session(
    telegram_user_id: int,
    chat_id: int,
    wallet: str,
    request_id: str,
) -> dict:
    pool = get_pool()
    session_id = _generate_session_id()
    entity = await get_lowiqpts_entity()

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

    try:
        result = await _send_in_session(
            session_id, lambda: send_message(entity, f"/nado {wallet}")
        )
        if not result["ok"]:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE relay_sessions SET status = 'failed', updated_at = now()
                    WHERE id = $1 AND status = 'active'
                    """,
                    session_id,
                )
            return result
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


async def _session_problem(session_id: str) -> Optional[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, status FROM relay_sessions WHERE id = $1",
            session_id,
        )
    if not row:
        return {"ok": False, "error": "session_not_found"}
    if row["status"] != "active":
        return {"ok": False, "error": "session_closed"}
    return None


async def reply_to_session(session_id: str, text: str) -> dict:
    problem = await _session_problem(session_id)
    if problem:
        return problem
    entity = await get_lowiqpts_entity()
    result = await _send_in_session(session_id, lambda: send_message(entity, text))
    if result["ok"]:
        logger.info("Reply sent in session %s: %s", session_id, text[:40])
    return result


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
    problem = await _session_problem(session_id)
    if problem:
        return problem
    entity = await get_lowiqpts_entity()
    result = await _send_in_session(
        session_id,
        lambda: click_message_button(entity, int(source_message_id), str(option_text)),
    )
    if result["ok"]:
        logger.info("Option clicked in session %s: %s", session_id, option_text[:40])
    return result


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
