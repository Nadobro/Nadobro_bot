"""The stop-loss rule SQL against a REAL Postgres (orders-stale-sl-rule, infra-05)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")
UID, NET, PID = 990_330, "mainnet", 2


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def db():
    from src.nadobro.db import execute, init_db

    init_db()

    def _wipe():
        for t in ("positions", "users"):
            execute(f"DELETE FROM {t} WHERE {'user_id' if t == 'positions' else 'telegram_id'} = %s", (UID,))
        execute("DELETE FROM bot_state WHERE key LIKE %s", (f"stop_loss:{UID}:%",))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xslTP%%'", ())

    _wipe()
    execute("INSERT INTO users (telegram_id, telegram_username, language, network_mode) VALUES (%s,'x','en','mainnet')", (UID,))
    yield execute
    _wipe()


def _position(execute, opened, closed, *, pid=PID, iso=False):
    execute(
        "INSERT INTO positions (user_id, network, product_id, isolated, pair, side, size, status, opened_at, closed_at) "
        "VALUES (%s, %s, %s, %s, 'BTC-PERP', 'long', 0.1, %s, %s, %s)",
        (UID, NET, pid, iso, "closed" if closed else "open", _ago(opened), _ago(closed) if closed else None))


@pytest.mark.parametrize("rows,stale", [
    ([], False),
    ([(9_000, None)], False),                               # the same position all along
    ([(9_000, 3_000)], True),                               # closed, nothing synced since
    ([(9_000, 3_000), (1_000, None)], True),                # closed, then a newer one
    ([(9_000, 3_000), (2_950, None)], False),               # a read that missed it for a moment
    ([(9_000, 30)], False),                                 # not gone for long enough to tell
    ([(9_000, 7_300)], False),                              # closed before the stop was set
    ([(9_000, 3_000, True), (9_000, None, False)], False),  # the other margin account stayed open
])
def test_whether_the_stops_own_position_is_gone(db, rows, stale):
    from src.nadobro.trading import stop_loss_service as sl

    for opened, closed, *iso in rows:
        _position(db, opened, closed, iso=bool(iso and iso[0]))
    rule = {"user_id": UID, "network": NET, "created_at": _ago(7_200)}
    assert sl._position_closed_since(rule, PID) is stale


def test_a_cleared_rule_is_not_brought_back_by_an_older_copy(db):
    from src.nadobro.trading import stop_loss_service as sl

    rid = sl.register_stop_loss_rule(UID, NET, "BTC-PERP", "LONG", 59_000, 0.1)["rule_id"]
    keep = sl.register_stop_loss_rule(UID, NET, "BTC-PERP", "LONG", 55_000, 0.1)["rule_id"]
    (copy,) = [r for r in sl.list_active_stop_loss_rules(UID, NET) if r["rule_id"] == rid]
    key = sl._rule_key(UID, NET, "BTC-PERP", rid)
    assert sl._save_if_active(key, copy) is True
    assert sl.clear_stop_loss_rules(UID, NET, "BTC", reason="replaced", keep_rule_id=keep) == 1
    assert sl._save_if_active(key, copy) is False
    assert [r["rule_id"] for r in sl.list_active_stop_loss_rules(UID, NET)] == [keep]


def test_only_take_profits_are_recognised_as_such(db):
    from src.nadobro.trading import order_intents as oi

    oi.link_digest_intent("0xslTPa", NET, source="manual", reduce_only=True, kind=oi.TAKE_PROFIT_KIND)
    oi.link_digest_intent("0xslTPb", NET, source="manual", reduce_only=True)
    assert oi.take_profit_digests(NET, ["0xslTPa", "0xslTPb", "0xslTPc"]) == {"0xsltpa"}
    assert oi.take_profit_digests("testnet", ["0xslTPa"]) == set()

