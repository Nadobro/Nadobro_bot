"""sameproductcontention-9: a Start never treats an unreadable order book as an
empty one, and never joins a product another owner is about to trade."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from _life_rig import UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def start(rig):  # noqa: F811
    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_started"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
    return lambda strategy="grid": rig.br.start_user_bot(UID, strategy, "BTC", leverage=3)


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_a_denied_order_read_refuses_the_start(rig, start, strategy):  # noqa: F811
    """The real client: a denied refresh read is None, a plain one is []."""
    rig.venue.get_open_orders = lambda pid, sender=None, refresh=False: None if refresh else []
    ok, msg = start(strategy)
    assert ok is False and "Could not read your open orders" in msg
    assert rig.sessions == {} and rig.kv == {}


def test_a_failing_order_read_refuses_the_start(rig, start):  # noqa: F811
    def _boom(*_a, **_k):
        raise RuntimeError("venue timeout")

    rig.venue.get_open_orders = _boom
    ok, msg = start()
    assert ok is False and "Could not read your open orders" in msg


def test_orders_on_an_isolated_child_are_seen(rig, start):  # noqa: F811
    rig.mp.setattr(rig.ts, "is_product_id_isolated_only", lambda *_a, **_k: True)
    rig.mp.setattr(rig.ts, "_order_sender_params", lambda *_a: [None, "0xchild"])
    rig.venue.get_open_orders = lambda pid, sender=None, refresh=False: (
        [{"digest": "0xmanual"}] if sender == "0xchild" else [])
    ok, msg = start()
    assert ok is False and "Detected 1 open order" in msg


@pytest.mark.parametrize("product,market,starts", [
    ("BTC", "perp", False), ("BTC-PERP", None, False), ("BTC", "spot", True), ("ETH", "perp", True),
])
def test_an_active_desk_plan_on_the_same_market_refuses_the_start(rig, start, product, market, starts):  # noqa: F811
    rig.desk_plans = [{"plan": SimpleNamespace(plan_id="p1", product=product, market=market), "status": "armed"}]
    ok, msg = start()
    assert ok is starts, msg
    assert starts or "desk plan is active on BTC-PERP" in msg


def test_a_clear_book_starts(rig, start):  # noqa: F811
    ok, msg = start()
    assert ok, msg


def test_a_start_that_was_confirmed_for_another_network_starts_nothing(rig):  # noqa: F811
    """The network can change between the check of the button and the start behind it."""
    now = rig.br.get_user(UID).network_mode.value
    other = "testnet" if now == "mainnet" else "mainnet"
    ok, said = rig.br.start_user_bot(UID, "grid", "BTC", leverage=3, network=other)
    assert not ok and "Nothing was started" in said
    assert not (rig.br.get_user_bot_state(UID, now) or {}).get("running")
