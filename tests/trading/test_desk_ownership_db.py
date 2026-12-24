"""Whose fill is it on a market the Desk shares with a strategy (real Postgres).

ownership-P5: a Desk fill the venue sync saw first was given to the running strategy.
ownership-P4: a Desk exit was booked as an opening short, so the strategy's ledger
showed a position nobody had.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.nadobro.engine.adapter.nado import ProductMeta
from src.nadobro.engine.controllers.desk import DESK_EXIT
from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan
from src.nadobro.engine.types import OrderType, TradeType


def _db_reachable() -> bool:
    if not (os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL")):
        return False
    try:
        import psycopg2

        psycopg2.connect(os.environ.get("SUPABASE_DATABASE_URL") or os.environ["DATABASE_URL"]).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

UID, NET, PID, WALLET = 990_555_1, "mainnet", 2, "0xdeskownertest"
D, X18 = Decimal, 10 ** 18
META = {"BTC-PERP": ProductMeta(PID, D("0.01"), D("0.001"), D(1), is_perp=True)}


@pytest.fixture
def run(monkeypatch):
    """A Mid run on BTC-PERP and a Desk session of the same user, on a fake venue."""
    from src.nadobro.db import execute, execute_returning, init_db
    from src.nadobro.models.database import upsert_copy_trader
    from src.nadobro.strategy import engine_runtime
    from src.nadobro.trading import desk_runtime, live_session
    from src.nadobro.users import user_service
    from src.nadobro.venue import nado_sync

    def wipe():
        for t in ("copy_positions", "copy_mirrors", "trades_mainnet", "strategy_sessions"):
            execute(f"DELETE FROM {t} WHERE user_id = %s", (UID,))
        execute("DELETE FROM copy_traders WHERE wallet_address = %s", (WALLET,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE %s", ("0xdeskowner%",))

    init_db()
    wipe()
    sid = execute_returning(
        "INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, status) "
        "VALUES (%s, 'mid', 2, 'BTC', 'mainnet', now() - interval '1 hour', 'running') RETURNING id", (UID,))["id"]
    n = itertools.count(1)

    def place(_pid, _size, *_a, **_k):
        return {"success": True, "digest": f"0xdeskowner{next(n)}"}

    client = SimpleNamespace(place_limit_order=place, place_market_order=place)
    started = {}

    async def start(_uid, _net, _strategy, configs, adapter, _inventory):
        started.update(configs=configs, adapter=adapter)

    monkeypatch.setattr(engine_runtime, "RUNTIME", SimpleNamespace(_controllers={}, start=start))
    monkeypatch.setattr(engine_runtime, "build_product_meta_from_catalog", lambda _c: META)
    monkeypatch.setattr(user_service, "get_user", lambda _u: None)
    monkeypatch.setattr(user_service, "get_user_nado_client", lambda *_a, **_k: client)
    monkeypatch.setattr(desk_runtime, "_RUNNING", set())
    monkeypatch.setattr(desk_runtime, "_SESSION_WALLET", {})

    def sync(digest, base, price=100):
        base = D(str(base))
        nado_sync._write_matches(UID, NET, [{
            "digest": digest, "base_filled": str(int(base * X18)), "quote_filled": str(int(-base * price * X18)),
            "fee": "0", "product_id": PID, "product_name": "BTC-PERP", "timestamp": int(time.time()),
            "submission_idx": str(int(time.time() * 1000) * 1000 + next(n)), "isolated": False}])

    def desk(base, order_type=OrderType.MARKET, *, closes=False):
        """An order through the adapter the runner builds for the Desk."""
        async def body():
            if not started:
                await desk_runtime._ensure_session(UID, NET)
            token = DESK_EXIT.set(closes)
            try:
                return (await started["adapter"].place_order(
                    "BTC-PERP", TradeType.BUY if base > 0 else TradeType.SELL, order_type, abs(D(str(base))),
                    D(100), reduce_only=closes)).id
            finally:
                DESK_EXIT.reset(token)

        return asyncio.run(body())

    def tagged(base, **tag):
        from src.nadobro.trading.order_intents import link_digest_intent

        digest = f"0xdeskowner{next(n)}"
        link_digest_intent(digest, NET, product_id=PID, **tag)
        sync(digest, base)

    def copy(side, size):
        tid = upsert_copy_trader(WALLET, label="t", is_curated=True)
        mid = execute_returning("INSERT INTO copy_mirrors (user_id, trader_id, network) VALUES (%s, %s, 'mainnet') "
                                "RETURNING id", (UID, tid))["id"]
        execute("INSERT INTO copy_positions (mirror_id, user_id, product_id, product_name, side, size) "
                "VALUES (%s, %s, 2, 'BTC-PERP', %s, %s)", (mid, UID, side, size))

    def ledger():
        from src.nadobro.models.database import get_strategy_session_by_id

        return live_session.foreign_ledger(UID, NET, get_strategy_session_by_id(sid))

    yield SimpleNamespace(sid=sid, sync=sync, desk=desk, tagged=tagged, copy=copy, ledger=ledger,
                          others=lambda: live_session.others_base(UID, NET, PID), started=started)
    wipe()


def _row(digest):
    from src.nadobro.db import query_one

    return query_one("SELECT source, strategy_session_id, via_nadobro FROM trades_mainnet WHERE order_digest = %s",
                     (digest,))


@pytest.mark.parametrize("order_type", [OrderType.LIMIT, OrderType.LIMIT_MAKER, OrderType.MARKET])
def test_a_desk_fill_the_sync_sees_first_is_not_the_strategys(run, order_type):
    run.tagged(25, source="strategy", strategy_session_id=run.sid)
    digest = run.desk(100, order_type)
    run.sync(digest, 100)                               # before the Desk polled it
    assert dict(_row(digest)) == {"source": "manual", "strategy_session_id": None, "via_nadobro": True}
    assert run.ledger() == (100, 100, 25)


def test_a_desk_exit_only_ever_closes(run):
    run.tagged(25, source="strategy", strategy_session_id=run.sid)
    run.sync(run.desk(25), 25)
    run.tagged(-25, source="manual", reduce_only=True)  # the user closed the Desk's 25
    digest = run.desk(-25, closes=True)
    run.sync(digest, -25)
    assert run.ledger() == (0, 0, 0)                    # was a foreign short of 25
    assert _row(digest)["strategy_session_id"] is None


def test_the_fill_recorder_keeps_the_tag_of_the_placement(run, monkeypatch):
    from src.nadobro.db import query_one
    from src.nadobro.trading import engine_persistence as ep

    monkeypatch.setattr(ep, "_resolve_engine_fill_product", lambda *_a: (PID, "BTC-PERP"))
    monkeypatch.setattr("src.nadobro.users.user_service.update_trade_stats", lambda *_a, **_k: None)

    def record(digest):
        ep.DbTradeRecorder().record(f"desk:{UID}:{NET}", "BTC-PERP", TradeType.SELL, D(5), D(100), D(0), digest)
        value = query_one("SELECT value FROM order_intents WHERE order_digest = %s", (digest,))["value"]
        return value["source"], value.get("reduce_only", False)

    assert record(run.desk(-5, closes=True)) == ("desk", True)
    assert record("0xdeskowner_lost_tag") == ("desk", False)


def test_others_are_the_live_runs_and_copies_only(run):
    from src.nadobro.db import execute

    assert run.others() == 0
    run.tagged(-25, source="strategy", strategy_session_id=run.sid)
    run.tagged(7, source="manual")
    run.sync(run.desk(30), 30)
    assert run.others() == pytest.approx(-25)
    run.copy("LONG", 4)
    assert run.others() == pytest.approx(-21)
    assert asyncio.run(run.started["configs"]["others_base"]("BTC-PERP")) == D("-21.0")
    execute("UPDATE strategy_sessions SET status = 'stopped' WHERE id = %s", (run.sid,))
    assert run.others() == pytest.approx(4)


@pytest.mark.parametrize("base,ended", [(25, 1), (-25, 0), (None, 0)])
def test_a_flat_account_ends_a_plan_only_when_nobody_else_can_have_netted_it(run, monkeypatch, base, ended):
    """After "close BTC" the account is flat. A strategy on the other side is a reason for
    that too, and unreadable owners are no proof."""
    from src.nadobro.trading import desk_store, live_session

    plan = ExecutionPlan(algo="market", market="perp", product="BTC", side="buy", size_base=25, exits=ExitPlan(sl_pct=5))
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: [{"plan": plan, "state": {"entry_done": True}}])
    monkeypatch.setattr(desk_store, "finish_plan", lambda *_a, **_k: True)
    monkeypatch.setattr("src.nadobro.config.get_product_id", lambda *_a, **_k: PID)
    if base is None:
        monkeypatch.setattr(live_session, "others_base", lambda *_a: 1 / 0)
    else:
        run.tagged(base, source="strategy", strategy_session_id=run.sid)
    assert desk_store.end_plans_for_closed_position(UID, NET, ["BTC-PERP"]) == ended
