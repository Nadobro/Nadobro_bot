"""What a trade of the user leaves behind: its order row, against a real Postgres, and an account
that is read again."""
from __future__ import annotations

import pytest

from src.nadobro.trading import order_intents, trade_service
from src.nadobro.venue import nado_sync
from tests.services.test_ledger_review_db import _db_reachable

UID, INTENT = 990_411, "own-trade-990411"


@pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")
def test_the_order_row_gets_its_number_and_its_status():
    """The row read back carries its two times. They are not JSON, so the update failed without a
    word: the order stayed pending without a number, and History could not tell whose fill it was."""
    from src.nadobro.db import execute, init_db, query_one

    init_db()
    wipe = lambda: execute("DELETE FROM order_intents WHERE intent_id = %s", (INTENT,))  # noqa: E731
    wipe()
    try:
        reserved, _row = order_intents.reserve_order_intent(
            INTENT, {"user_id": UID, "network": "testnet", "source": "manual", "product": "BTC"})
        assert reserved
        order_intents.update_order_intent(INTENT, status="submitted", order_digest="0xown1")
        order_intents.update_order_intent(INTENT, status="filled")
        row = query_one("SELECT status, order_digest, value FROM order_intents WHERE intent_id = %s", (INTENT,))
        assert (row["status"], row["order_digest"]) == ("filled", "0xown1")
        assert row["value"]["source"] == "manual" and row["value"]["order_digest"] == "0xown1"
    finally:
        wipe()


@pytest.mark.parametrize("source, kept", [(None, False), ("desk", False), ("strategy", True), ("copy", True)])
@pytest.mark.parametrize("fails", [False, True])
def test_the_account_is_read_again_after_a_trade_of_the_user(monkeypatch, source, kept, fails):
    """Home and the portfolio said "no positions" for seconds after the chat said "bought". An order
    whose reply is lost may have been filled too."""
    monkeypatch.setattr(trade_service, "_resolve_user_network", lambda _user, network: network or "testnet")

    def send(_user, **_kw):
        if fails:
            raise TimeoutError
        return {"success": True}

    nado_sync.set_cached_snapshot(UID, "testnet", {"positions": []})
    try:
        kw = {"network": "testnet", **({"source": source} if source else {})}
        if fails:
            with pytest.raises(TimeoutError):
                trade_service._makes_the_account_old(send)(UID, **kw)
        else:
            assert trade_service._makes_the_account_old(send)(UID, **kw) == {"success": True}
        assert (nado_sync.get_cached_snapshot(UID, "testnet") is not None) is kept
    finally:
        nado_sync.clear_cache(UID)


def test_every_way_to_trade_drops_the_saved_account():
    for call in (trade_service.execute_market_order, trade_service.execute_limit_order,
                 trade_service.close_position, trade_service.close_all_positions):
        assert call.__wrapped__.__name__ == call.__name__
