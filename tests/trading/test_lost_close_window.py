"""A close whose reply was lost is sent again once it can no longer be live, not two minutes
later (final review, orders O2): the position keeps losing meanwhile."""
from __future__ import annotations

import time

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.trading import trade_service as ts  # noqa: E402


def _row(age, digest):
    return {"id": 7, "product_id": 1, "status": "pending", "order_type": "market", "side": "short", "size": 5.0,
            "error_message": ts._SUBMIT_UNKNOWN_PREFIX + " lost", "order_digest": digest, "created_at": time.time() - age}


@pytest.mark.parametrize("age,digest,reduce_only,held_back", [
    (10, "0xa", True, True), (30, "0xa", True, False), (30, "0xa", False, True), (30, None, True, True),
    (130, None, True, False),
])
def test_only_a_signed_close_gets_the_short_window(monkeypatch, age, digest, reduce_only, held_back):
    monkeypatch.setattr(ts, "get_trades_by_user", lambda *_a, **_k: [_row(age, digest)])
    monkeypatch.setattr(ts, "_parse_trade_timestamp", float)
    found = ts._recent_unknown_submit(
        1, network="mainnet", product_id=1, side="short", size=5.0,
        signed_window_s=ts._LOST_CLOSE_WINDOW_SECONDS if reduce_only else None)
    assert bool(found) is held_back


def test_the_reply_says_how_long_the_order_can_still_arrive():
    out = ts._unknown_submit_payload({"outcome_unknown": True, "digest": "0xa", "accepts_until": 123.0}, 7)
    assert out["accepts_until"] == 123.0 and out["outcome_unknown"]
