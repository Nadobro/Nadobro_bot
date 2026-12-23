"""Desk leftovers against a REAL Postgres: the scan matches the checkpoint text
(copydesk-12, copydesk-13), so only a real row proves it."""
from __future__ import annotations

import pytest

from tests.services.test_ledger_review_db import _db_reachable

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

UID = 990_201


@pytest.fixture(autouse=True)
def _rows():
    from src.nadobro.db import execute, init_db

    init_db()
    wipe = lambda: execute("DELETE FROM desk_plans_testnet WHERE user_id = %s", (UID,))  # noqa: E731
    wipe()
    yield
    wipe()


def _plan(state, *, end=True):
    from src.nadobro.engine.desk_plan import ExecutionPlan
    from src.nadobro.trading import desk_store as store

    plan = ExecutionPlan(algo="limit", market="perp", product="ETH", side="buy", size_base=1.0,
                         leverage=2, limit_price=95.0)
    store.insert_draft(UID, plan, "testnet")
    store.confirm_plan(plan.plan_id, UID, "testnet", plan)
    store.claim_trigger_fire(plan.plan_id, "testnet")
    store.update_state(plan.plan_id, "testnet", state)
    if end:
        store.finish_plan(plan.plan_id, "testnet", "cancelled")
    return plan.plan_id


def test_only_ended_plans_with_an_open_order_are_swept():
    from src.nadobro.db import execute
    from src.nadobro.trading import desk_store as store

    order = {"digest": "0x1", "trading_pair": "ETH-PERP"}
    left = _plan({"open_orders": [order]})
    _plan({"open_orders": []})
    _plan({"filled_base": "1"})
    _plan({"open_orders": [order]}, end=False)
    old = _plan({"open_orders": [order]})
    execute("UPDATE desk_plans_testnet SET finished_at = now() - interval '9 days' WHERE plan_id = %s", (old,))

    rows = [r for r in store.list_plans_with_open_orders("testnet") if r["user_id"] == UID]
    assert [r["plan_id"] for r in rows] == [left] and rows[0]["state"]["open_orders"] == [order]


def test_a_closed_position_ends_its_plan_with_the_reason():
    from src.nadobro.trading import desk_store as store

    plan_id = _plan({"entry_done": True}, end=False)
    assert store.end_plans_for_closed_position(UID, "testnet", {"ETH-PERP"}) == 1
    row = store.get_plan(plan_id, "testnet")
    assert (row["status"], row["error"]) == ("cancelled", store.POSITION_CLOSED_NOTE)
