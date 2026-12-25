"""Paused copies in the whole poll with the real rows and SQL: several copies of one user on
one coin, and on two networks (real Postgres; skips without one). Only the venue is fake."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.nadobro.strategy import bot_runtime
from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import WALLET_A, Venue
from tests.trading.test_copy_mirror_restart_db import _db_reachable

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

USER = 990_017_077
TRADERS = ["0xtest_paused_exits_a", "0xtest_paused_exits_b"]


@pytest.fixture()
def world(monkeypatch):
    from src.nadobro.db import execute
    from src.nadobro.models import database as db

    def clean():
        for table in ("copy_positions", "copy_mirrors"):
            execute(f"DELETE FROM {table} WHERE user_id = %s", (USER,))
        execute("DELETE FROM copy_traders WHERE wallet_address = ANY(%s)", (TRADERS,))
        execute("DELETE FROM users WHERE telegram_id = %s", (USER,))
        for state in (cs._PENDING_MAKER_OPENS, cs._ROW_ORDERS, cs._TP_BREACH_FIRST_SEEN, cs._OPEN_PNL,
                      cs._EXTERNAL_CLOSE_SUSPECTS):
            state.clear()

    clean()
    execute("INSERT INTO users (telegram_id, main_address) VALUES (%s, %s)", (USER, WALLET_A))
    w = SimpleNamespace(db=db, venue={"mainnet": Venue(), "testnet": Venue()}, orders=[], notes=[], read=[])

    async def note(_user, text, reply_markup=None):
        w.notes.append(text)

    def order(**k):
        w.orders.append((k["network"], k["product"], k["size"], k["reduce_only"]))
        venue, pid = w.venue[k["network"]], int(k["product"].removeprefix("P"))
        venue.pos[pid] += k["size"] if k["is_long"] else -k["size"]
        return {"success": True, "price": venue.mid[pid], "fee": 0.01, "digest": "0xioc", "size": k["size"],
                "sent_size": k["size"], "fill_size": k["size"]}

    def trader(_id, wallet, network):
        w.read.append((wallet, network))
        return {1: {"product_id": 1, "side": "LONG", "size": 10.0, "entry_price": 100.0, "leverage": 1.0}}

    for name, value in {
        "_notify_user": note, "execute_market_order": order, "_load_leader_position_map": trader,
        "get_user": lambda _u: SimpleNamespace(main_address=WALLET_A, linked_signer_address="0xs", language="en"),
        "get_user_nado_client": lambda _u, network=None: w.venue[network],
        "is_trading_paused": lambda: False, "_archive_reads_unreliable": lambda _n: False,
        "query_orders_by_digests": lambda *_a, **_k: {}, "query_order_by_digest": lambda *_a: None,
    }.items():
        monkeypatch.setattr(cs, name, value)
    monkeypatch.setattr(bot_runtime, "_load_state", lambda _u, _n: {})

    def copy(trader_no, network="mainnet", sl=5.0, size=4.0, wallet=WALLET_A):
        mirror = db.create_copy_mirror_v2(
            user_id=USER, trader_id=db.upsert_copy_trader(TRADERS[trader_no], label="t", is_curated=True),
            network=network, margin_per_trade=200.0, max_leverage=1.0, cumulative_stop_loss_pct=sl,
            cumulative_take_profit_pct=0.0, total_allocated_usd=200.0, follower_address=wallet)
        db.insert_copy_position({
            "mirror_id": mirror, "user_id": USER, "product_id": 1, "product_name": "P1-PERP", "side": "long",
            "entry_price": 100.0, "size": size, "leverage": 1.0, "leader_size": 10.0})
        w.venue[network].pos[1] = w.venue[network].pos.get(1, 0.0) + size
        w.venue[network].entry = 100.0
        return mirror

    w.copy = copy
    w.poll = lambda times=1: [asyncio.run(cs._poll_all_mirrors()) for _ in range(times)]
    yield w
    clean()


def test_a_paused_copy_closes_its_own_share_of_a_shared_coin(world):
    """Another copy of the user runs on the same coin, and the user holds some of it too."""
    stopped, runs = world.copy(0), world.copy(1, sl=50.0, size=3.0)
    world.venue["mainnet"].pos[1] += 2.0
    world.db.pause_copy_mirror(stopped)
    world.poll(2)
    assert not world.orders
    world.venue["mainnet"].mid[1] = 97.0        # -$12 for this one, -$9 for the other
    world.poll(3)
    assert world.orders == [("mainnet", "P1", 4.0, True)] and world.venue["mainnet"].pos[1] == 5.0
    assert not world.db.get_copy_mirror(stopped)["active"] and world.db.get_copy_mirror(runs)["active"]
    assert len(world.notes) == 1 and {wallet for wallet, _net in world.read} == {TRADERS[1]}


def test_a_paused_copy_is_judged_on_its_own_network(world):
    real, test = world.copy(0), world.copy(0, network="testnet")
    for mirror in (real, test):
        world.db.pause_copy_mirror(mirror)
    world.venue["testnet"].mid[1] = 97.0
    world.poll(3)
    assert world.orders == [("testnet", "P1", 4.0, True)] and not world.read
    left = world.db.get_copy_mirror(real)
    assert left["active"] and left["paused"] and not world.db.get_copy_mirror(test)["active"]


def test_the_users_pause_records_the_wallet_too(world):
    """Its reply says that the stop loss works, so it has to."""
    mirror = world.copy(0, wallet=None)
    ok, said = cs.pause_copy(USER, mirror)
    assert ok and "stop loss 5% (-$10.00)" in said
    world.venue["mainnet"].mid[1] = 97.0
    world.poll()
    assert world.orders == [("mainnet", "P1", 4.0, True)]
