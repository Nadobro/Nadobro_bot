"""Handover (d): which pending triggers the rail placed, asked of the real order_intents."""
from __future__ import annotations

import asyncio
import os

import pytest


def _db_reachable() -> bool:
    try:
        import psycopg2

        psycopg2.connect(os.environ.get("SUPABASE_DATABASE_URL") or os.environ["DATABASE_URL"]).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")


@pytest.fixture(autouse=True)
def _clean():
    from src.nadobro.db import execute, init_db

    init_db()
    execute("DELETE FROM order_intents WHERE order_digest ILIKE %s", ("0xVstop%",))
    yield
    execute("DELETE FROM order_intents WHERE order_digest ILIKE %s", ("0xVstop%",))


def test_only_the_rails_own_tag_on_this_network_vouches():
    from src.nadobro.db import execute
    from src.nadobro.strategy.venue_stop import _load_rail_stops, tag_stop
    from src.nadobro.trading.order_intents import link_digest_intent

    asyncio.run(tag_stop("mainnet", {"product_id": 2, "digests": ["0xVstopRail"]}, 7))
    asyncio.run(tag_stop("testnet", {"product_id": 2, "digests": ["0xVstopTest"]}, 7))
    link_digest_intent("0xVstopManual", "mainnet", source="manual", product_id=2, reduce_only=True)
    execute(
        "INSERT INTO order_intents (intent_id, status, value, order_digest, updated_at) "
        "VALUES (%s, 'filled', %s::jsonb, %s, now())",
        ("engine:mainnet:0xVstopEngine", '{"source": "strategy", "strategy_session_id": 7}', "0xVstopEngine"))
    asked = ["0xvstoprail", "0xvstoptest", "0xvstopmanual", "0xvstopengine", "0xvstopuser"]
    assert _load_rail_stops("mainnet", asked) == {"0xvstoprail"}
    assert _load_rail_stops("testnet", asked) == {"0xvstoptest"}


def test_the_session_sweep_would_take_the_stop_and_the_tag_keeps_it():
    """The registry vouches for the rail's stop like for any order of the session."""
    from src.nadobro.strategy import venue_triggers as vt
    from src.nadobro.strategy.venue_stop import tag_stop

    asyncio.run(tag_stop("mainnet", {"product_id": 2, "digests": ["0xVstopRail"]}, 7))

    class Client:
        cancelled: list = []

        async def get_trigger_orders(self, **_k):
            return [{"order": {"digest": "0xvstoprail"}, "status": "waiting_price"}]

        async def cancel_trigger_orders(self, *, product_id, digests):
            self.cancelled += digests
            return {"success": True}

    client = Client()
    asyncio.run(vt.cancel_bot_trigger_orders(client, "mainnet", 2, session_id=7, keep_rail_stops=True))
    assert client.cancelled == []
    asyncio.run(vt.cancel_bot_trigger_orders(client, "mainnet", 2, session_id=7))
    assert client.cancelled == ["0xvstoprail"]
