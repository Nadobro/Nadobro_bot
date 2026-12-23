"""Delta Neutral: the cycle timeout lands while a leg is at the venue.

A market order cannot be taken back, and its reply was thrown away with the cycle: the
leg had no owner, the controller stayed in OPENING, a phase no tick served, and the
account was left with one naked leg. Follow-up of the unknown-outcome work.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine.adapter.base import AdapterError
from src.nadobro.engine.controllers import delta_neutral
from src.nadobro.engine.controllers.delta_neutral import DNPhase
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.types import TradeType
from tests.engine._mock_nado import MockNadoAdapter
from tests.engine.controllers.test_dn_execution_hardening import _dn, _kinds


class SlowVenue(MockNadoAdapter):
    """Holds back the reply of the n-th placement; ``lands`` = it reached the book."""

    def __init__(self, slow, lands=True):
        super().__init__(mid=D(100))
        self.venue_held = {"L": D(0), "S": D(0)}
        self.slow, self.lands, self.calls = slow, lands, 0
        self.waiting, self.go = asyncio.Event(), asyncio.Event()

    async def place_order(self, *a, **k):
        self.calls += 1
        slow = self.calls == self.slow
        order = await super().place_order(*a, **k) if self.lands or not slow else None
        if slow:
            self.waiting.set()
            await self.go.wait()
            if order is None:
                raise AdapterError("rejected")
        return order

    def opened(self, pair):
        return [o for o in self.placed if o.trading_pair == pair
                and o.side is (TradeType.BUY if pair == "L" else TradeType.SELL)]


async def _cut(step, venue):
    task = asyncio.ensure_future(step)
    await venue.waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _reply(venue, orch, c):
    """Let the hanging placement answer, and wait until it is finished."""
    venue.go.set()
    for _ in range(10_000):
        if not orch.finishing(c.id):
            return
        await asyncio.sleep(0.001)
    raise AssertionError("the interrupted placement never finished")


def test_long_leg_cut_short_is_closed_again():
    async def body():
        venue = SlowVenue(slow=1)
        orch, c = _dn(venue, InventoryRepository())
        await _cut(orch.spawn_controller(c), venue)
        await orch.tick_controller(c.id)
        assert venue.calls == 1, "nothing may be placed while the first leg is in the air"
        await _reply(venue, orch, c)
        for _ in range(4):
            await orch.tick_controller(c.id)
        assert venue.venue_held["L"] == 0, "the long leg was left naked"
        assert c.phase is DNPhase.DONE and "leg_rollback" in _kinds(c)
        assert len(venue.opened("L")) == 1
    asyncio.run(body())


def test_short_leg_cut_short_completes_the_hedge():
    async def body():
        venue = SlowVenue(slow=2)
        orch, c = _dn(venue, InventoryRepository())
        await _cut(orch.spawn_controller(c), venue)
        await _reply(venue, orch, c)
        await orch.tick_controller(c.id)
        assert c.phase is DNPhase.HOLDING and c.opened_at is not None
        assert venue.venue_held["L"] == -venue.venue_held["S"] != 0
        assert venue.calls == 2
    asyncio.run(body())


def test_an_open_that_placed_nothing_is_tried_again(monkeypatch):
    monkeypatch.setattr(delta_neutral, "_OPEN_RETRY_SECONDS", 0.0)

    async def body():
        venue = SlowVenue(slow=1, lands=False)
        orch, c = _dn(venue, InventoryRepository())
        await _cut(orch.spawn_controller(c), venue)
        venue.fail_on, venue.fail_remaining = {"place_order"}, 9
        await _reply(venue, orch, c)         # after the executor's own retries ran out
        venue.fail_remaining = 0
        for _ in range(3):
            await orch.tick_controller(c.id)
        assert c.phase is DNPhase.HOLDING and c.cycles_completed == 0
        assert len(venue.opened("L")) == len(venue.opened("S")) == 1
    asyncio.run(body())


def test_a_close_cut_short_is_not_sent_twice():
    async def body():
        venue = SlowVenue(slow=3)
        orch, c = _dn(venue, InventoryRepository(), extra={"hold_seconds": 0})
        await orch.spawn_controller(c)
        await _cut(orch.tick_controller(c.id), venue)
        assert c.phase is DNPhase.CLOSING
        await _reply(venue, orch, c)
        for _ in range(4):
            await orch.tick_controller(c.id)
        assert c.phase is DNPhase.DONE and c.cycles_completed == 1
        assert venue.calls == 4, "the long leg was sold twice"
        assert venue.venue_held == {"L": 0, "S": 0}
    asyncio.run(body())


def test_a_stop_during_the_open_leaves_nothing_behind():
    async def body():
        venue = SlowVenue(slow=2)
        orch, c = _dn(venue, InventoryRepository())
        await _cut(orch.spawn_controller(c), venue)
        stop = asyncio.ensure_future(orch.stop_controller(c.id))
        await asyncio.sleep(0.05)
        await _reply(venue, orch, c)
        await stop
        assert venue.venue_held == {"L": 0, "S": 0}
    asyncio.run(body())
