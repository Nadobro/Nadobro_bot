"""The SQL behind the copy stop: funding of the copied positions, the edit of SL and TP,
and the budget they are a percentage of (real Postgres; skips without one)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.trading.test_copy_mirror_restart_db import _db_reachable

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

USER = 990_017_055
WALLET = "0xtest_sltp_rule_leader"
E18 = 10 ** 18


@pytest.fixture()
def mirror():
    from src.nadobro.db import execute
    from src.nadobro.models import database as db

    def clean():
        execute("DELETE FROM copy_positions WHERE user_id = %s", (USER,))
        execute("DELETE FROM copy_mirrors WHERE user_id = %s", (USER,))
        execute("DELETE FROM copy_traders WHERE wallet_address = %s", (WALLET,))
        execute("DELETE FROM funding_payments_mainnet WHERE user_id = %s", (USER,))
        execute("DELETE FROM funding_payments_testnet WHERE user_id = %s", (USER,))

    clean()
    tid = db.upsert_copy_trader(WALLET, label="rule", is_curated=True)
    yield db.create_copy_mirror_v2(
        user_id=USER, trader_id=tid, network="mainnet", margin_per_trade=100.0, max_leverage=5.0,
        cumulative_stop_loss_pct=5.0, cumulative_take_profit_pct=50.0, total_allocated_usd=200.0)
    clean()


def _row(mirror_id, pid, size, side="long", hours_ago=10.0):
    from src.nadobro.db import execute
    from src.nadobro.models.database import insert_copy_position

    opened = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    execute("UPDATE copy_mirrors SET created_at = LEAST(created_at, %s) WHERE id = %s", (opened, mirror_id))
    return insert_copy_position({
        "mirror_id": mirror_id, "user_id": USER, "product_id": pid, "product_name": f"P{pid}", "side": side,
        "entry_price": 100.0, "size": size, "opened_at": opened})


def _pay(pid, usd, balance, hours_ago, network="mainnet"):
    from src.nadobro.db import execute

    execute(
        f"INSERT INTO funding_payments_{network} (user_id, product_id, amount_x18, balance_amount_x18, paid_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (USER, pid, int(usd * E18), None if balance is None else int(balance * E18),
         datetime.now(timezone.utc) - timedelta(hours=hours_ago)))


def _paid(mirror_id):
    from src.nadobro.models.database import get_mirror_funding_paid

    return get_mirror_funding_paid(mirror_id, "mainnet")


def test_no_funding_is_zero(mirror):
    assert _paid(mirror) == 0.0


def test_funding_of_the_copied_positions_only(mirror):
    _row(mirror, 2, 10.0)
    _pay(2, 1.5, 10, 5)
    _pay(2, -0.5, 10, 4)                    # received
    _pay(2, 9.0, 10, 11)                    # before the copy was opened
    _pay(4, 9.0, 10, 5)                     # another coin
    _pay(2, 9.0, 10, 5, network="testnet")
    assert _paid(mirror) == pytest.approx(1.0)


def test_the_users_own_part_of_the_position_is_left_out(mirror):
    _row(mirror, 2, 10.0)
    _pay(2, 4.0, 40, 5)
    _row(mirror, 6, 10.0, side="short")
    _pay(6, 2.0, -20, 5)
    assert _paid(mirror) == pytest.approx(1.0 + 1.0)


def test_a_payment_without_a_position_size_is_a_cost_in_full(mirror):
    _row(mirror, 2, 10.0)
    _pay(2, 1.25, None, 5)
    _pay(2, 0.75, 0, 4)
    assert _paid(mirror) == pytest.approx(2.0)


def test_a_partial_close_does_not_change_the_funding_already_paid(mirror):
    from src.nadobro.models.database import close_copy_position, reduce_copy_position

    row = _row(mirror, 2, 10.0)
    _pay(2, 1.0, 10, 5)
    reduce_copy_position(row, 2.0, 1.0)
    assert _paid(mirror) == pytest.approx(1.0)
    close_copy_position(row)
    assert _paid(mirror) == pytest.approx(1.0)
    _pay(2, 9.0, 10, -1)                    # an hour after the copy was closed
    assert _paid(mirror) == pytest.approx(1.0)


def test_an_earlier_run_of_the_same_copy_is_not_counted(mirror):
    from src.nadobro.db import execute

    _row(mirror, 2, 10.0)
    _pay(2, 1.0, 10, 5)
    execute("UPDATE copy_mirrors SET created_at = now() WHERE id = %s", (mirror,))
    assert _paid(mirror) == 0.0


def test_the_budget_and_the_accounts_stay_as_they_are(mirror):
    """The dollar base of SL and TP is what was allocated at the start of the copy."""
    from src.nadobro.models import database as db

    db.update_mirror_accounting(mirror, pnl_delta=-4.0, fees_delta=1.0, volume_delta=500.0)
    db.set_mirror_unrealized(mirror, -2.0)
    before = db.get_copy_mirror(mirror)
    assert db.set_mirror_exit(mirror, USER, "sl", 12.5) and db.set_mirror_exit(mirror, USER, "tp", 0.0)
    after = db.get_copy_mirror(mirror)
    assert after["total_allocated_usd"] == 200.0
    assert (after["cumulative_stop_loss_pct"], after["cumulative_take_profit_pct"]) == (12.5, 0.0)
    assert {k for k in before if before[k] != after[k]} == {"cumulative_stop_loss_pct", "cumulative_take_profit_pct"}

    db.pause_copy_mirror(mirror)
    assert db.set_mirror_exit(mirror, USER, "sl", 20.0), "a paused copy can be edited"
    db.resume_copy_mirror(mirror)
    # Another start for the same trader cannot replace the budget under open positions.
    assert db.create_copy_mirror_v2(user_id=USER, trader_id=before["trader_id"], network="mainnet",
                                    total_allocated_usd=5000.0) is None
    assert db.get_copy_mirror(mirror)["total_allocated_usd"] == 200.0


def test_only_the_owner_and_only_while_it_runs(mirror):
    from src.nadobro.models import database as db

    assert not db.set_mirror_exit(mirror, USER + 1, "sl", 50.0)
    db.request_copy_mirror_stop(mirror)
    assert not db.set_mirror_exit(mirror, USER, "sl", 50.0)
    db.stop_copy_mirror(mirror)
    assert not db.set_mirror_exit(mirror, USER, "sl", 50.0)
    assert db.get_copy_mirror(mirror)["cumulative_stop_loss_pct"] == 5.0


def test_the_finished_session_carries_the_funding(mirror, monkeypatch):
    from src.nadobro.models import database as db
    from src.nadobro.trading import copy_service as cs

    monkeypatch.setattr(cs, "get_mirror_funding_paid", db.get_mirror_funding_paid)
    session = db.insert_strategy_session(
        {"user_id": USER, "strategy": "copy", "product_name": "rule", "network": "mainnet"})
    db.set_mirror_session(mirror, session)
    _row(mirror, 2, 10.0)
    _pay(2, 1.0, 10, 5)
    cs._finalize_mirror_session(db.get_copy_mirror(mirror), "user_stop")
    assert float(db.get_strategy_session_by_id(session)["total_funding_paid"]) == pytest.approx(1.0)


@pytest.mark.parametrize("side,account,paid,copys", [
    ("long", -40.0, -4.0, 1.0),             # the account's short receives, the copied long pays
    ("short", 40.0, 4.0, -1.0),
    ("long", 40.0, 4.0, 1.0),
    ("short", -40.0, 4.0, 1.0),             # the rate is below zero: shorts pay
])
def test_a_copy_against_the_users_bigger_position_pays_its_own_side(mirror, side, account, paid, copys):
    from src.nadobro.db import execute

    _row(mirror, 2, 10.0, side=side)
    _pay(2, paid, account, 5)
    execute("UPDATE funding_payments_mainnet SET rate_x18 = %s WHERE user_id = %s",
            (int(1e15) if paid * account > 0 else int(-1e15), USER))
    assert _paid(mirror) == pytest.approx(copys)


def test_which_paused_copies_the_poller_judges(mirror):
    """Only one with an open position, an SL or TP, and a known wallet."""
    from src.nadobro.db import execute
    from src.nadobro.models import database as db

    def polled():
        return mirror in [m["id"] for m in db.get_all_active_mirrors_v2()]

    assert polled()
    db.set_mirror_follower(mirror, "0xAAAA")
    db.pause_copy_mirror(mirror)
    assert not polled(), "nothing is open"
    row = _row(mirror, 2, 1.0)
    assert polled()
    db.set_mirror_exit(mirror, USER, "sl", 0.0)
    assert polled(), "it has a take profit"
    db.set_mirror_exit(mirror, USER, "tp", 0.0)
    assert not polled()
    db.set_mirror_exit(mirror, USER, "sl", 5.0)
    execute("UPDATE copy_mirrors SET follower_address = NULL WHERE id = %s", (mirror,))
    assert not polled(), "the account linked now may be another one"
    db.set_mirror_follower(mirror, "0xAAAA")
    db.close_copy_position(row)
    assert not polled()
    db.request_copy_mirror_stop(mirror)
    assert polled()


def test_the_boot_pause_records_the_wallet_a_copy_was_trading_on(mirror):
    from src.nadobro.db import execute
    from src.nadobro.models import database as db

    execute("DELETE FROM users WHERE telegram_id = %s", (USER,))
    assert db.pause_copy_mirrors([mirror]) == [mirror]
    assert db.get_copy_mirror(mirror)["follower_address"] is None, "no wallet is known"
    execute("INSERT INTO users (telegram_id, main_address) VALUES (%s, %s)", (USER, "0xAAAA"))
    try:
        db.pause_copy_mirrors([mirror])
        execute("UPDATE users SET main_address = '0xBBBB' WHERE telegram_id = %s", (USER,))
        db.pause_copy_mirrors([mirror])
        found = db.get_copy_mirror(mirror)
        assert found["paused"] and found["follower_address"] == "0xaaaa"
    finally:
        execute("DELETE FROM users WHERE telegram_id = %s", (USER,))
