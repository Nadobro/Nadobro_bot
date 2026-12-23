"""sameproductcontention-10: a Volume stop cancels the run's own spot orders only."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

import src.nadobro.trading.trade_service as ts  # noqa: E402

UID, PID, SID, NET = 990_320, 1, 990_320, "mainnet"


class _Venue:
    def __init__(self, book):
        self.book, self.cancelled = book, []

    def get_open_orders(self, _pid, refresh=False, sender=None):
        return None if self.book is None else [{"digest": d} for d in self.book]

    def cancel_order(self, _pid, digest, sender=None):
        self.cancelled.append(digest)
        return {"success": True}


@pytest.fixture
def stop(monkeypatch):
    def _stop(book, *, owned=(), session=SID):
        def _linked(network, digests, session_id):
            assert (network, session_id) == (NET, SID)
            if owned is None:
                raise RuntimeError("db down")
            return {d.lower() for d in digests if d in owned}

        venue, p = _Venue(book), monkeypatch.setattr
        p(ts, "session_linked_digests", _linked, raising=False)
        p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value=NET)))
        p(ts, "get_user_nado_client", lambda *a, **k: venue)
        return venue, ts.stop_volume_spot_cleanup(
            UID, PID, "KBTC", network=NET, strategy_session_id=session, max_base_size=0.0)
    return _stop


def test_the_users_own_limit_order_stays_and_is_reported(stop):
    venue, res = stop(["0xMine", "0xRun"], owned=("0xRun",))
    assert venue.cancelled == ["0xRun"]
    assert res["success"] is True and res["cancelled_orders"] == 1 and res["orders_left"] == 1


@pytest.mark.parametrize("kw", [{"owned": None}, {"session": None}])
def test_when_ownership_is_unknown_nothing_is_cancelled_and_the_stop_is_not_clear(stop, kw):
    venue, res = stop(["0xMine", "0xRun"], **kw)
    assert venue.cancelled == [] and res["success"] is False and "tell which" in res["error"]


def test_an_empty_book_needs_no_ownership(stop):
    assert stop([], owned=None)[1]["success"] is True


def test_an_unread_book_is_still_not_clear(stop):
    assert stop(None)[1]["success"] is False


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")
def test_the_session_is_read_from_the_order_tags_and_the_trade_rows():
    from src.nadobro.db import execute, init_db
    from src.nadobro.trading.engine_persistence import DbTradeRecorder
    from src.nadobro.trading.order_intents import link_digest_intent, session_linked_digests

    init_db()

    def _wipe():
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xVoL%%'", ())
        execute("DELETE FROM trades_mainnet WHERE user_id = %s", (UID,))

    _wipe()
    try:
        DbTradeRecorder._link_intent("0xVoLa", SID, NET)
        link_digest_intent("0xVoLb", NET, source="vol_stop", strategy_session_id=SID)
        DbTradeRecorder._link_intent("0xVoLc", SID + 1, NET)
        DbTradeRecorder._link_intent("0xVoLd", SID, "testnet")
        execute("INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, status, "
                "order_digest, strategy_session_id) VALUES (%s, 1, 'KBTC', 'limit', 'long', 1, 'pending', '0xVoLe', %s)",
                (UID, SID))
        found = session_linked_digests(NET, [f"0xVoL{c}" for c in "abcdef"], SID)
        assert found == {"0xvola", "0xvolb", "0xvole"}
    finally:
        _wipe()


def test_the_user_is_told_about_the_orders_a_stop_left():
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br

    state = {"strategy": "vol", "product": "KBTC"}
    fmt = br._left_orders_fmt({"success": True, "orders_left": 2}, NET, state)
    text = br._user_text(br._LEFT_ORDERS_TEXT, **fmt)
    assert "2 resting KBTC" in text and NET in text
    assert br._left_orders_fmt({"success": True, "orders_left": 0}, NET, state) is None
    assert br._own_orders_session("vol", "77") == 77 and br._own_orders_session("vol", "t123") == 0
    assert br._own_orders_session("grid", "77") is None


def test_a_repeated_volume_stop_also_leaves_the_users_orders(stop, monkeypatch):
    venue, _ = stop(["0xMine", "0xRun"], owned=("0xRun",))
    venue.cancelled.clear()
    res = ts.cancel_resting_orders_for_user(UID, NET, only_pid=PID, only_session_id=SID)
    assert venue.cancelled == ["0xRun"] and res["success"] is True
    assert ts.cancel_resting_orders_for_user(UID, NET, only_session_id=SID)["success"] is False
