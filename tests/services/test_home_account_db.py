"""The summary behind Home and Stop, read with the real SQL against a real Postgres."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from tests.services.test_ledger_review_db import _db_reachable

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")
UID, NET = 990_201, "testnet"


@pytest.fixture
def run():
    """A Grid run that bought 0.02 BTC and sold 0.01 of it again."""
    from src.nadobro.db import execute, init_db, query_one
    from src.nadobro.handlers import account
    from src.nadobro.venue import nado_sync

    init_db()

    def wipe():
        nado_sync.clear_cache()
        account._figures.clear()
        for table in ("trades_testnet", "strategy_sessions"):
            execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        execute("DELETE FROM bot_state WHERE key LIKE %s", (f"%:{UID}:%",))
        execute("DELETE FROM users WHERE telegram_id = %s", (UID,))

    wipe()
    execute("INSERT INTO users (telegram_id, network_mode, main_address, linked_signer_address) VALUES (%s, %s, %s, %s)",
            (UID, NET, "0x" + "a1" * 20, "0x" + "c3" * 20))
    sid = int(query_one(
        "INSERT INTO strategy_sessions (user_id, strategy, product_name, product_id, network, status, started_at) "
        "VALUES (%s, 'grid', 'BTC-PERP', 2, %s, 'running', now() - interval '1 hour') RETURNING id", (UID, NET))["id"])
    for side, size, price in (("long", "0.02", "100000"), ("short", "0.01", "101000")):
        execute(
            "INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, price, fill_size, "
            "fill_price, status, strategy_session_id, source, filled_at) "
            "VALUES (%s, 2, 'BTC-PERP', 'limit', %s, %s, %s, %s, %s, 'filled', %s, 'strategy', now())",
            (UID, side, size, price, size, price, sid))
    yield sid
    wipe()


def _bot(run, **state):
    from src.nadobro.models.database import set_bot_state

    set_bot_state(f"strategy_bot:{UID}:{NET}", {
        "running": True, "strategy": "grid", "product": "BTC", "strategy_session_id": run, "run_margin_usd": 100.0,
        "last_run_ts": 1.0, **state})


def test_what_a_run_holds_comes_from_its_own_fills(run):
    from src.nadobro.models.database import get_session_open_legs

    assert get_session_open_legs(run, NET, UID) == {2: (Decimal("0.01"), Decimal("100000"))}


def test_the_summary_is_read_with_the_real_records(run):
    from src.nadobro.handlers import account
    from src.nadobro.strategy import pending_cleanup

    _bot(run)
    now = asyncio.run(account.load(UID))
    assert (now.network, now.bot.run_id, now.bot.coin, now.bot.stop_loss) == (NET, run, "BTC", 5)
    assert now.balance is None and now.positions is None      # nothing was read from Nado yet

    alone = asyncio.run(account.run_blocking_db(account.read_run, UID))
    assert alone.running and alone.run_id == run

    from src.nadobro.db import execute

    _bot(run, running=False)
    execute("UPDATE strategy_sessions SET status = 'stopped', stop_reason = %s, stopped_at = now() WHERE id = %s",
            (account.RESTARTED, run))
    pending_cleanup.record_failed(UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": run},
                                  "user_stop", "429", flatten_unconfirmed=True)
    now = asyncio.run(account.load(UID))
    assert now.bot is None and [a.kind for a in now.alerts] == [account.STOP_OPEN, account.UNWATCHED]
    assert now.facts.left == {2: 0.01} and now.facts.ended[0] == 2 and now.facts.ended[1] > 0
