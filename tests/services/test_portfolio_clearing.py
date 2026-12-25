"""Cancelling exactly the orders that were chosen, on the account each was placed from."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.portfolio import clearing
from src.nadobro.portfolio.open_now import OpenNow, OpenOrder
from src.nadobro.users import user_service

PARENT, CHILD = "0x" + "a1" * 32, "0x" + "c1" * 32


def _order(n: int, pid=2, trigger=False, sender="") -> OpenOrder:
    return OpenOrder(pid, "BTC", True, Decimal(1), None, f"0x{n}", is_trigger=trigger, sender=sender)


@pytest.fixture
def client(monkeypatch):
    class Client:
        subaccount_hex = PARENT.upper().replace("0X", "0x")
        calls: list = []
        lost = ""

        async def cancel_orders(self, *, product_id, digests):
            return self._sent("book", product_id, digests)

        async def cancel_trigger_orders(self, *, product_id, digests):
            return self._sent("triggers", product_id, digests)

        def cancel_order(self, product_id, digest, sender=None):
            return self._sent(sender, product_id, [digest])

        def _sent(self, where, pid, digests):
            self.calls.append((where, pid, digests))
            if self.lost == where:
                raise TimeoutError
            return {"success": True}

    made = Client()
    made.calls = []
    monkeypatch.setattr(user_service, "get_user_nado_client", lambda _uid, network: made if network == "testnet" else None)
    return made


ORDERS = [_order(1, sender=PARENT), _order(2, sender=CHILD), _order(3, pid=4), _order(4), _order(5, trigger=True)]


def test_every_order_is_cancelled_where_it_is(client):
    assert asyncio.run(clearing.cancel(7, "testnet", ORDERS)) is True
    assert client.calls == [(CHILD, 2, ["0x2"]), ("book", 2, ["0x1", "0x4"]), ("book", 4, ["0x3"]), ("triggers", 2, ["0x5"])]


def test_one_lost_answer_is_not_confirmed_and_the_rest_still_goes_out(client):
    client.lost = CHILD
    assert asyncio.run(clearing.cancel(7, "testnet", ORDERS)) is False
    assert len(client.calls) == 4
    assert asyncio.run(clearing.cancel(7, "mainnet", ORDERS)) is False, "no signing key"


@pytest.mark.parametrize("left, complete, accepted, confirmed", [
    ([], True, False, True),  # the answer was lost, but the order is gone
    ([_order(1)], True, True, False), ([_order(9)], True, True, True), ([], False, True, True), ([], False, False, False)])
def test_a_cancel_is_what_the_next_read_says(monkeypatch, left, complete, accepted, confirmed):
    async def cancel(*_a):
        return accepted

    async def fresh(*_a):
        return OpenNow("testnet", orders=left, orders_complete=complete), {}

    monkeypatch.setattr(clearing, "cancel", cancel)
    monkeypatch.setattr(clearing, "fresh", fresh)
    assert asyncio.run(clearing.cancel_and_check(7, "testnet", [_order(1)]))[0] is confirmed


def test_a_position_that_was_not_listed_shows_up_in_the_result():
    progress = clearing.Progress("testnet", [clearing.Part("working", "BTC", "long"), clearing.Part("done", bot="Market Maker")])
    snap = {"positions": [{"symbol": "ETH-PERP", "is_long": False, "amount": "-1"}]}
    clearing.check(progress, OpenNow("testnet", runners=[], orders=[], orders_complete=True), snap)
    assert [(p.state, p.market or p.bot) for p in progress.parts] == [
        ("done", "BTC"), ("done", "Market Maker"), ("unconfirmed", "ETH")]
    clearing.check(progress, OpenNow("testnet"), {"positions": [], "stale": True})
    assert [p.state for p in progress.parts][-1] == "unconfirmed" and not progress.orders_cancelled


def test_a_bot_that_runs_on_another_network_is_not_stopped(monkeypatch):
    from src.nadobro.strategy import bot_runtime

    monkeypatch.setattr(clearing, "_still_on", lambda *_a: False)
    monkeypatch.setattr(bot_runtime, "stop_user_bot", lambda *_a, **_k: pytest.fail("the wrong bot"))
    assert clearing._stop_bot(7, "testnet") is False


def test_one_copy_that_cannot_be_stopped_does_not_keep_the_others_running(monkeypatch):
    from src.nadobro.trading import copy_service

    asked = []

    def stop(_uid, mirror):
        asked.append(mirror)
        if mirror == 1:
            raise RuntimeError("db down")
        return True, ""

    monkeypatch.setattr(copy_service, "get_user_copies", lambda *_a: [{"mirror_id": 1}, {"mirror_id": 2}])
    monkeypatch.setattr(copy_service, "stop_copy", stop)
    assert clearing._stop_copies(7, "testnet") is False and asked == [1, 2]
