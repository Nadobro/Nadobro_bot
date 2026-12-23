"""Restart semantics of copy mirrors (real Postgres; auto-skips without one).

``UNIQUE(user_id, trader_id, network)`` routes every stop→restart of the same
trader through ``create_copy_mirror_v2``'s ON CONFLICT upsert. A restart MUST
zero the whole accounting spine: keeping the previous run's
``cumulative_fees_usd`` started the new run at net = -fees, which could trip
the cumulative stop-loss rail with zero trades in the new run.
"""

import os
from types import SimpleNamespace

import pytest


def _db_reachable() -> bool:
    if not (os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL")):
        return False
    try:
        import psycopg2

        url = os.environ.get("SUPABASE_DATABASE_URL") or os.environ["DATABASE_URL"]
        psycopg2.connect(url).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

_USER = 990_017_001
_WALLET = "0xtest_restart_reset_leader"


@pytest.fixture()
def trader_id():
    from src.nadobro.db import execute
    from src.nadobro.models.database import upsert_copy_trader

    execute("DELETE FROM copy_positions WHERE user_id = %s", (_USER,))
    execute("DELETE FROM copy_mirrors WHERE user_id = %s", (_USER,))
    execute("DELETE FROM copy_traders WHERE wallet_address = %s", (_WALLET,))
    tid = upsert_copy_trader(_WALLET, label="restart-reset", is_curated=True)
    yield tid
    execute("DELETE FROM copy_positions WHERE user_id = %s", (_USER,))
    execute("DELETE FROM copy_mirrors WHERE user_id = %s", (_USER,))
    execute("DELETE FROM copy_traders WHERE id = %s", (tid,))


def test_restart_resets_accounting_and_session(trader_id):
    from src.nadobro.db import execute, query_one
    from src.nadobro.models.database import (
        create_copy_mirror_v2,
        stop_copy_mirror,
        update_mirror_accounting,
    )
    from src.nadobro.trading.copy_service import _rail_decision

    kwargs = dict(
        user_id=_USER, trader_id=trader_id, network="mainnet",
        margin_per_trade=100.0, max_leverage=5.0,
        cumulative_stop_loss_pct=10.0, cumulative_take_profit_pct=0.0,
        total_allocated_usd=500.0,
    )

    # Run 1: trade, pay fees, stop.
    mirror_id = create_copy_mirror_v2(**kwargs)
    update_mirror_accounting(mirror_id, pnl_delta=-20.0, fees_delta=60.0, volume_delta=4000.0)
    execute(
        "UPDATE copy_mirrors SET last_unrealized_pnl_usd = -33.0, strategy_session_id = 424242 WHERE id = %s",
        (mirror_id,),
    )
    stop_copy_mirror(mirror_id)

    # Run 2: restart the same trader — same row via ON CONFLICT.
    mirror_id2 = create_copy_mirror_v2(**kwargs)
    assert mirror_id2 == mirror_id

    row = query_one("SELECT * FROM copy_mirrors WHERE id = %s", (mirror_id2,))
    assert row["active"] is True and row["paused"] is False
    assert float(row["cumulative_pnl"]) == 0.0
    assert float(row["cumulative_fees_usd"]) == 0.0
    assert float(row["cumulative_volume_usd"]) == 0.0
    assert float(row["last_unrealized_pnl_usd"]) == 0.0
    assert row["strategy_session_id"] is None
    assert row["stopped_at"] is None and row["auto_stopped_reason"] is None

    # The first poll of the restarted mirror judges net = 0 + 0 - fees(=0):
    # the rail must NOT fire on a fresh run.
    net = float(row["cumulative_pnl"]) + 0.0 - float(row["cumulative_fees_usd"])
    assert _rail_decision(net, float(row["total_allocated_usd"]), 10.0, 0.0) is None


def _mirror(trader_id, **over):
    from src.nadobro.models.database import create_copy_mirror_v2

    return create_copy_mirror_v2(**{**dict(
        user_id=_USER, trader_id=trader_id, network="mainnet", margin_per_trade=100.0,
        max_leverage=5.0, total_allocated_usd=500.0,
    ), **over})


def test_the_wallet_is_recorded_and_only_a_missing_one_is_filled_in(trader_id):
    """walletrelinkstalestate-copy-acts-on-new-wallet"""
    from src.nadobro.models.database import get_copy_mirror, set_mirror_follower, stop_copy_mirror

    mirror_id = _mirror(trader_id)
    assert get_copy_mirror(mirror_id)["follower_address"] is None
    set_mirror_follower(mirror_id, "0xAAAA")
    set_mirror_follower(mirror_id, "0xBBBB")
    assert get_copy_mirror(mirror_id)["follower_address"] == "0xaaaa"
    stop_copy_mirror(mirror_id)
    assert _mirror(trader_id, follower_address="0xbbbb") == mirror_id
    assert get_copy_mirror(mirror_id)["follower_address"] == "0xbbbb"


def test_a_manual_exit_blocks_reentry_for_this_run_only(trader_id):
    """copydesk-17-copy-reopens-manual-close"""
    from src.nadobro.models.database import (
        clear_reentry_block,
        close_copy_position,
        get_reentry_blocks,
        insert_copy_position,
        stop_copy_mirror,
    )

    mirror_id = _mirror(trader_id)

    def closed(pid, **kw):
        row = insert_copy_position({
            "mirror_id": mirror_id, "user_id": _USER, "product_id": pid, "product_name": f"P{pid}-PERP",
            "side": "long", "entry_price": 100.0, "size": 1.0, "leverage": 1.0,
        })
        close_copy_position(row, **kw)

    closed(2, reason="external_close", block_reentry=True)
    closed(4, reason="leader_closed")
    blocks = [(r["product_id"], r["side"]) for r in get_reentry_blocks(mirror_id)]
    assert blocks == [(2, "long")]
    clear_reentry_block(mirror_id, 2)
    assert get_reentry_blocks(mirror_id) == []

    closed(2, reason="external_close", block_reentry=True)
    stop_copy_mirror(mirror_id)
    assert _mirror(trader_id) == mirror_id
    assert get_reentry_blocks(mirror_id) == [], "copying again is the user's new decision"


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("with_position", [False, True])
def test_starting_a_copy_that_exists_changes_nothing(trader_id, paused, with_position, monkeypatch):
    """copydesk-05-restart-active-copy-flattens"""
    from src.nadobro.db import execute, query_one
    from src.nadobro.models.database import insert_copy_position, update_mirror_accounting
    from src.nadobro.trading import copy_service as cs

    mirror_id = _mirror(trader_id)
    update_mirror_accounting(mirror_id, pnl_delta=-20.0, fees_delta=6.0)
    execute("UPDATE copy_mirrors SET paused = %s WHERE id = %s", (paused, mirror_id))
    if with_position:
        insert_copy_position({
            "mirror_id": mirror_id, "user_id": _USER, "product_id": 2, "product_name": "BTC-PERP",
            "side": "long", "entry_price": 100.0, "size": 1.0, "leverage": 1.0,
        })
    before = query_one("SELECT * FROM copy_mirrors WHERE id = %s", (mirror_id,))

    # A second tap that raced the first one gets here without start_copy's check.
    assert _mirror(trader_id, margin_per_trade=200.0) is None
    assert query_one("SELECT * FROM copy_mirrors WHERE id = %s", (mirror_id,)) == before

    monkeypatch.setattr(cs, "_user_text", lambda _u, t, **f: t.format(**f))
    monkeypatch.setattr(cs, "get_user", lambda _u: SimpleNamespace(main_address=None, linked_signer_address="0x1"))
    ok, msg = cs.start_copy(
        _USER, trader_id, network="mainnet", margin_per_trade=200.0, max_leverage=5.0, total_allocated_usd=500.0,
    )
    assert not ok and "already copy" in msg and ("Resume" in msg) is paused
    assert query_one("SELECT * FROM copy_mirrors WHERE id = %s", (mirror_id,)) == before


def test_a_stopped_mirror_with_an_open_row_still_closes_before_a_restart(trader_id):
    from src.nadobro.models.database import get_copy_mirror, insert_copy_position, stop_copy_mirror

    mirror_id = _mirror(trader_id)
    insert_copy_position({
        "mirror_id": mirror_id, "user_id": _USER, "product_id": 2, "product_name": "BTC-PERP",
        "side": "long", "entry_price": 100.0, "size": 1.0, "leverage": 1.0,
    })
    stop_copy_mirror(mirror_id)
    assert _mirror(trader_id) is None
    row = get_copy_mirror(mirror_id)
    assert row["active"] is True and row["stop_requested"] is True


def test_the_boot_pause_covers_running_mirrors_and_can_be_repeated(trader_id):
    """bootshutdownwindow-03"""
    from src.nadobro.models.database import (
        get_copy_mirror,
        pause_copy_mirrors,
        request_copy_mirror_stop,
        stop_copy_mirror,
    )

    running = _mirror(trader_id)
    stopping = _mirror(trader_id, network="testnet")
    request_copy_mirror_stop(stopping)
    for _ in range(2):
        assert pause_copy_mirrors([running, stopping]) == [running]
    assert get_copy_mirror(running)["paused"] is True
    stop_copy_mirror(running)
    assert pause_copy_mirrors([running]) == []
