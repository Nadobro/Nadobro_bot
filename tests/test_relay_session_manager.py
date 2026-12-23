"""The relay's session SQL, run against a real Postgres in its own schema.

authz-relay-cross-user-points / aiqa-10: every user shares one Telegram account
talking to @lowiqpts and replies carry no session id, so a second conversation
used to receive the first user's wallet report.
"""
import asyncio
import os
import re
import sys
import types
from types import SimpleNamespace

import pytest

if "asyncpg" not in sys.modules:
    asyncpg_mod = types.ModuleType("asyncpg")

    class _Pool:
        pass

    class _UniqueViolationError(Exception):
        pass

    asyncpg_mod.Pool = _Pool
    asyncpg_mod.UniqueViolationError = _UniqueViolationError
    sys.modules["asyncpg"] = asyncpg_mod

if "telethon" not in sys.modules:
    telethon_mod = types.ModuleType("telethon")
    telethon_events = types.ModuleType("telethon.events")
    telethon_tl_types = types.ModuleType("telethon.tl.types")

    class _TelegramClient:
        pass

    class _User:
        pass

    class _MessageMediaDocument:
        pass

    class _MessageMediaPhoto:
        pass

    class _NewMessage:
        class Event:
            pass

    telethon_mod.TelegramClient = _TelegramClient
    telethon_mod.events = telethon_events
    telethon_events.NewMessage = _NewMessage
    telethon_tl_types.User = _User
    telethon_tl_types.MessageMediaDocument = _MessageMediaDocument
    telethon_tl_types.MessageMediaPhoto = _MessageMediaPhoto
    sys.modules["telethon"] = telethon_mod
    sys.modules["telethon.events"] = telethon_events
    sys.modules["telethon.tl.types"] = telethon_tl_types

from relay import db as relay_db
from relay import event_store, session_manager

_SCHEMA = "relay_test"
_LOWIQ = 555
WALLET_A = "0x" + "Aa" * 20
WALLET_B = "0x" + "bb" * 20


def _dsn():
    return os.environ.get("SUPABASE_DATABASE_URL") or os.environ.get("DATABASE_URL")


def _db_reachable() -> bool:
    try:
        import psycopg2

        psycopg2.connect(_dsn()).close()
        return bool(_dsn())
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")


class _Conn:
    """The asyncpg calls the relay makes, over psycopg2. Queries run in threads,
    so concurrent requests really interleave."""

    def __init__(self) -> None:
        import psycopg2

        self._raw = psycopg2.connect(_dsn())
        self._raw.autocommit = True
        self._run(f"SET search_path TO {_SCHEMA}")

    def _run(self, sql, *args):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        with self._raw.cursor(cursor_factory=RealDictCursor) as cur:
            try:
                cur.execute(re.sub(r"\$(\d+)", r"%(p\1)s", sql), {f"p{i}": a for i, a in enumerate(args, 1)})
            except psycopg2.errors.UniqueViolation as exc:
                raise session_manager.asyncpg.UniqueViolationError() from exc
            return (cur.fetchall() if cur.description else []), cur.statusmessage

    async def fetch(self, sql, *args):
        return (await asyncio.to_thread(self._run, sql, *args))[0]

    async def fetchrow(self, sql, *args):
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return next(iter(row.values())) if row else None

    async def execute(self, sql, *args):
        return (await asyncio.to_thread(self._run, sql, *args))[1]

    def transaction(self):
        return _Transaction(self)


class _Transaction:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        await self._conn.execute("BEGIN")

    async def __aexit__(self, exc_type, *_rest):
        await self._conn.execute("ROLLBACK" if exc_type else "COMMIT")


class _Pool:
    def acquire(self):
        return _Acquire()


class _Acquire:
    async def __aenter__(self):
        self._conn = _Conn()
        return self._conn

    async def __aexit__(self, *_exc):
        self._conn._raw.close()


@pytest.fixture
def relay(monkeypatch):
    conn = _Conn()
    conn._run(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
    conn._run(f"CREATE SCHEMA {_SCHEMA}")
    sent: list[str] = []

    async def _send(_entity, text):
        sent.append(text)

    async def _entity():
        return SimpleNamespace(id=_LOWIQ)

    for module in (relay_db, session_manager, event_store):
        monkeypatch.setattr(module, "get_pool", _Pool)
    monkeypatch.setattr(session_manager, "send_message", _send)
    monkeypatch.setattr(session_manager, "get_lowiqpts_entity", _entity)
    asyncio.run(relay_db._ensure_tables())

    def age(session_id, *, idle=0, open_for=0):
        """Move a session's last exchange / start into the past."""
        conn._run(
            "UPDATE relay_sessions SET updated_at = updated_at - make_interval(secs => $1),"
            " awaiting_reply_since = awaiting_reply_since - make_interval(secs => $1),"
            " created_at = created_at - make_interval(secs => $2) WHERE id = $3",
            idle, open_for, session_id,
        )

    def status(session_id):
        return conn._run("SELECT status FROM relay_sessions WHERE id = $1", session_id)[0][0]["status"]

    yield SimpleNamespace(sent=sent, age=age, status=status)
    conn._run(f"DROP SCHEMA IF EXISTS {_SCHEMA} CASCADE")
    conn._raw.close()


def _incoming(text=""):
    """A message from @lowiqpts; an image has no text."""
    return event_store.find_session_for_incoming(_LOWIQ, text)


def _start(user, wallet, request_id=None):
    return session_manager.create_session(user, user, wallet, request_id or f"req-{user}-{wallet[-4:]}")


def test_a_second_user_waits_and_the_first_users_replies_stay_theirs(relay):
    async def scenario():
        first = await _start(1, WALLET_A)
        second = await _start(2, WALLET_B)
        assert second["ok"] is False and second["error"] == "channel_busy"
        # Replies with and without a wallet both belong to the only conversation.
        for text in (f"Wallet {WALLET_A.lower()} points: 1234", "Reply 0 to continue", ""):
            assert await _incoming(text) == first["session_id"]

    asyncio.run(scenario())
    assert relay.sent == [f"/nado {WALLET_A}"], "the second lookup must not be sent"


def test_simultaneous_starts_open_exactly_one_conversation(relay):
    async def scenario():
        return await asyncio.gather(*(_start(user, "0x" + f"{user:040x}") for user in range(1, 7)))

    results = asyncio.run(scenario())
    assert sorted(r["ok"] for r in results) == [False] * 5 + [True]
    assert {r["error"] for r in results if not r["ok"]} == {"channel_busy"}
    assert len(relay.sent) == 1


def test_the_channel_is_free_again_shortly_after_a_conversation_ends(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        assert await _incoming() == first
        await session_manager.close_session(first, "completed")
        # A trailing message of the first answer may still be on its way.
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        relay.age(first, idle=60)
        second = await _start(2, WALLET_B)
        assert second["ok"]
        # A very late answer names the first wallet: nobody gets it.
        assert await _incoming(f"{WALLET_A} points: 9") is None
        # An address the relay never looked up is no reason to lose an answer.
        assert await _incoming(
            "points: 9, tips to 0x" + "12" * 20) == second["session_id"]

    asyncio.run(scenario())


@pytest.mark.parametrize("quiet", [{"idle": 3600}, {"open_for": 3600}], ids=["silent", "open_too_long"])
def test_an_abandoned_conversation_cannot_block_everyone(relay, quiet):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        assert await _incoming("Reply 0 to continue") == first  # and the user never does
        await event_store.poll_events(first)  # the bot keeps polling it
        relay.age(first, **quiet)
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        assert relay.status(first) == "expired"
        relay.age(first, idle=60)
        assert (await _start(2, WALLET_B))["ok"]

    asyncio.run(scenario())


@pytest.mark.parametrize("late", ["", "Enter extra costs or send 0", f"{WALLET_A} points: 9"],
                         ids=["image", "prompt", "names_the_wallet"])
@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "still_open"])
def test_a_slow_answer_never_reaches_the_next_user(relay, cancelled, late):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        if cancelled:
            await session_manager.close_session(first, "cancelled_by_user")
        relay.age(first, idle=1500, open_for=1500)  # 25 minutes without an answer
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        assert await _incoming(late) == (None if cancelled else first)
        if not cancelled:
            await session_manager.close_session(first, "completed")
        # The image that follows its summary still has time to arrive.
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        relay.age(first, idle=11)
        second = await _start(2, WALLET_B)
        assert await _incoming() == second["session_id"]

    asyncio.run(scenario())


def test_an_answer_that_never_comes_frees_the_channel_in_the_end(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        await session_manager.close_session(first, "cancelled_by_user")
        relay.age(first, idle=1801)
        second = (await _start(2, WALLET_B))["session_id"]
        # The given-up message does not use up the second user's answer.
        assert await _incoming() == second
        await session_manager.close_session(second, "completed")
        relay.age(second, idle=11)
        assert (await _start(3, "0x" + "cc" * 20))["ok"]

    asyncio.run(scenario())


def test_a_superseded_lookup_still_holds_the_channel(relay):
    """Two lookups sent, one report back: the other report is still coming."""
    async def scenario():
        first = (await _start(1, WALLET_A, "req-1"))["session_id"]
        second = (await _start(1, WALLET_A, "req-2"))["session_id"]
        assert await _incoming() == second
        await session_manager.close_session(second, "completed")
        relay.age(first, idle=60)
        relay.age(second, idle=60)
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        assert await _incoming() is None

    asyncio.run(scenario())


def test_a_late_reply_for_a_finished_wallet_is_not_the_answer_awaited_now(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        await _incoming()
        await session_manager.close_session(first, "completed")
        relay.age(first, idle=60)
        second = (await _start(2, WALLET_B))["session_id"]
        assert await _incoming(f"{WALLET_A} points: 9") is None
        await session_manager.close_session(second, "cancelled_by_user")
        relay.age(second, idle=60)
        assert (await _start(3, "0x" + "cc" * 20))["error"] == "channel_busy"

    asyncio.run(scenario())


def test_the_users_own_answer_holds_the_channel_too(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        await _incoming("Reply 0 to continue")
        assert await session_manager.reply_to_session(first, "0") == {"ok": True}
        await session_manager.close_session(first, "cancelled_by_user")
        relay.age(first, idle=60)
        assert (await _start(2, WALLET_B))["error"] == "channel_busy"
        assert await session_manager.reply_to_session(first, "0") == {"ok": False, "error": "session_closed"}

    asyncio.run(scenario())
    assert relay.sent == [f"/nado {WALLET_A}", "0"]


def test_a_slow_answer_is_waited_for_while_nobody_else_asks(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        relay.age(first, idle=3600, open_for=3600)
        await event_store.poll_events(first)
        await session_manager.cleanup_idle_sessions()
        assert await _incoming("points: 5") == first

    asyncio.run(scenario())


def test_the_same_user_can_restart_at_once_with_another_wallet(relay):
    async def scenario():
        first = await _start(1, WALLET_A, "req-1")
        assert await _start(1, WALLET_A, "req-1") == first, "a retried request reuses its session"
        second = await _start(1, WALLET_B, "req-2")
        assert second["ok"] and second["session_id"] != first["session_id"]
        assert relay.status(first["session_id"]) == "closed"
        assert await _incoming("points: 5") == second["session_id"]

    asyncio.run(scenario())
    assert relay.sent == [f"/nado {WALLET_A}", f"/nado {WALLET_B}"]


def test_conversations_left_open_by_the_old_code_get_no_guessed_replies(relay):
    async def scenario():
        first = (await _start(1, WALLET_A))["session_id"]
        _Conn()._run(
            "INSERT INTO relay_sessions (id, telegram_user_id, chat_id, wallet, request_id, lowiqpts_chat_id)"
            " VALUES ('old', 2, 2, $1, 'req-old', $2)", WALLET_B, _LOWIQ)
        assert await _incoming("Reply 0 to continue") is None
        assert await _incoming(f"{WALLET_A.lower()} points: 1") == first
        assert await _incoming(f"{WALLET_B} points: 2") == "old"

    asyncio.run(scenario())
