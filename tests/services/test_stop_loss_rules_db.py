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


WALLET, OTHER = "0x" + "a" * 40, "0x" + "b" * 40


def _position(execute, opened, closed, *, pid=PID, iso=False, wallet=WALLET):
    execute(
        "INSERT INTO positions (user_id, network, product_id, isolated, pair, side, size, status, opened_at, closed_at, "
        "subaccount) VALUES (%s, %s, %s, %s, 'BTC-PERP', 'long', 0.1, %s, %s, %s, %s)",
        (UID, NET, pid, iso, "closed" if closed else "open", _ago(opened), _ago(closed) if closed else None,
         wallet and wallet + "0" * 24))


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
    rule = {"user_id": UID, "network": NET, "created_at": _ago(7_200), "wallet_address": WALLET}
    assert sl._position_closed_since(rule, PID) is stale


@pytest.mark.parametrize("wallet", [OTHER, None])
def test_only_a_position_of_the_rules_own_wallet_can_end_it(db, wallet):
    from src.nadobro.trading import stop_loss_service as sl

    _position(db, 9_000, 3_000, wallet=wallet)
    rule = {"user_id": UID, "network": NET, "created_at": _ago(7_200), "wallet_address": WALLET}
    assert sl._position_closed_since(rule, PID) is False


def test_linking_another_wallet_and_coming_back_keeps_the_stop(db):
    """The sync ends the old wallet's row on a switch; the position itself stayed open."""
    from src.nadobro.trading import stop_loss_service as sl
    from src.nadobro.venue.nado_sync import _write_positions

    held = [{"product_id": PID, "isolated": False, "symbol": "BTC-PERP", "is_long": True, "amount": 0.1}]
    rule = {"user_id": UID, "network": NET, "created_at": _ago(2_400), "wallet_address": WALLET}

    def _sync(wallet, positions, then):
        _write_positions(UID, NET, positions, subaccount=wallet + "0" * 24)
        db("UPDATE positions SET opened_at = opened_at - make_interval(secs => %s), "
           "closed_at = closed_at - make_interval(secs => %s) WHERE user_id = %s", (then, then, UID))

    _sync(WALLET, held, 3_600)
    _sync(OTHER, [], 600)
    _sync(WALLET, held, 600)
    assert sl._position_closed_since(rule, PID) is False
    _sync(WALLET, [], 600)                       # now it is really closed
    assert sl._position_closed_since(rule, PID) is True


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

