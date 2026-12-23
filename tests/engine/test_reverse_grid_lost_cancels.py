"""gridengine-7 / sameproductcontention-3 / gridengine-9: what the Reverse Grid still
has armed on the venue is never forgotten, and a ladder the venue refuses is named."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled
from src.nadobro.engine.types import TradeType
from tests.engine.test_reverse_grid_controller import PAIR, _adapter, _controller

D = Decimal


def _live(a, *, kind=None):
    return [tid for tid, t in a._triggers.items()
            if not t["order"].state.is_terminal and (kind is None or t.get("kind") == kind)]


def _entries(a):
    return [tid for tid in _live(a) if a._triggers[tid].get("kind") != "reduce"]


def _refuse_cancels(a, on=True):
    a.fail_on = {"cancel_trigger_order"} if on else set()
    a.fail_remaining = 10 ** 6 if on else 0


def test_a_reanchor_whose_cancels_fail_never_stacks_a_second_ladder():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        old = set(_live(a))
        _refuse_cancels(a)
        a.set_mid(D("103"))
        await c.on_tick()
        assert set(_live(a)) == old, "nothing new arms while the old rungs may be live"
        assert old <= set(c.grid_metrics()["grid_trigger_digests"]), "Stop can still sweep them"
        assert (c.gate_verdict, c.gate_reason) == ("PAUSE", "venue_cancel_pending")
        _refuse_cancels(a, False)
        await c.on_tick()
        assert not old & set(_live(a))
        assert len(_live(a)) == 4 and c.gate_verdict == "QUOTE"
    asyncio.run(body())


def test_a_denied_trigger_list_never_clears_a_rung_whose_cancel_failed():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        old = set(_live(a))
        a.fail_on = {"cancel_trigger_order", "list_trigger_orders"}
        a.fail_remaining = 10 ** 6
        a.set_mid(D("103"))
        for _ in range(3):
            await c.on_tick()
        assert set(_live(a)) == old
    asyncio.run(body())


def test_a_rung_that_is_gone_from_the_venue_does_not_block_the_next_ladder():
    """A fired or expired rung can refuse its cancel for ever; the list settles it."""
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        for tid in list(_live(a)):
            a.drop_trigger(tid)
        _refuse_cancels(a)
        a.set_mid(D("103"))
        await c.on_tick()
        assert len(_live(a)) == 4 and c.gate_verdict == "QUOTE"
    asyncio.run(body())


def test_opposite_rungs_whose_cancel_failed_on_the_open_are_retried():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        sells = {o.id for o in a.placed_triggers if o.side is TradeType.SELL}
        a.set_mid(D("101.5"))
        a.cross_triggers(D("101.5"))
        _refuse_cancels(a)
        await c.on_tick()
        assert sells <= set(_live(a)) and sells <= set(c.grid_metrics()["grid_trigger_digests"])
        _refuse_cancels(a, False)
        await c.on_tick()
        assert not sells & set(_live(a))
    asyncio.run(body())


def test_flatten_now_is_not_done_while_a_trigger_may_still_be_armed():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        a.set_mid(D("101.5"))
        a.cross_triggers(D("101.5"))
        await c.on_tick()
        _refuse_cancels(a)
        assert await c.flatten_now(D("101.5")) is False
        assert a.venue_held[PAIR] == 0, "the close itself is not held back"
        assert set(_live(a)) <= set(c.grid_metrics()["grid_trigger_digests"])
        _refuse_cancels(a, False)
        assert await c.flatten_now(D("101.5")) is True
        assert _live(a) == []
    asyncio.run(body())


def test_a_rung_only_believed_fired_is_cancelled_when_the_position_closes():
    """sameproductcontention-3: with the trigger list unreadable a manual add inside
    the ladder's own size is booked to its rungs. They are still armed on the venue,
    so the reset has to cancel them before the next ladder arms."""
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        old = set(_live(a))
        a.fail_on = {"list_trigger_orders"}
        a.fail_remaining = 10 ** 6
        a.venue_held[PAIR] = D("1.5")                    # by hand: no rung fired
        await c.on_tick()
        assert any(r.fired for r in c._rungs)
        a.venue_held[PAIR] = D(0)
        await c.on_tick()
        await c.on_tick()
        assert not old & set(_live(a)), "the first ladder is off the venue"
        assert len(_entries(a)) == 4
    asyncio.run(body())


@pytest.mark.parametrize("exc,reason", [
    (AdapterError("rejected"), "venue_rejected_triggers"),
    (AdapterThrottled("budget"), ""),                    # deferred, not refused
])
def test_a_ladder_the_venue_refuses_is_named_on_the_card(exc, reason):
    async def body():
        a = _adapter()
        c = _controller(a)
        place = a.place_trigger_order

        async def refuse(*_a, **_k):
            raise exc
        a.place_trigger_order = refuse
        for _ in range(2):
            await c.on_tick()
        assert c.grid_metrics()["grid_rungs_armed"] == 0
        assert c.gate_reason == reason
        assert c.gate_verdict == ("PAUSE" if reason else "QUOTE")
        a.place_trigger_order = place
        await c.on_tick()
        assert c.gate_verdict == "QUOTE" and c.gate_reason == "" and len(_live(a)) == 4
    asyncio.run(body())


def test_one_refused_rung_does_not_pause_the_card():
    async def body():
        a = _adapter(fail_on=["place_trigger_order"], fail_times=1)
        c = _controller(a)
        await c.on_tick()
        assert c.gate_verdict == "QUOTE" and c.grid_metrics()["grid_rungs_armed"] == 3
    asyncio.run(body())


def test_every_hold_reason_is_worded_and_mirrored():
    from src.nadobro.engine.controllers.controller_base import _VENUE_GATE_REASONS
    from src.nadobro.engine.routines.regime_gate import GATE_REASON_HUMAN, VENUE_GATE_REASONS

    assert _VENUE_GATE_REASONS == VENUE_GATE_REASONS
    assert {"venue_rejected_triggers", "venue_cancel_pending"} <= VENUE_GATE_REASONS
    assert VENUE_GATE_REASONS <= set(GATE_REASON_HUMAN)
