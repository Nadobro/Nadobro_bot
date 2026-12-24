"""gridengine-3: a ladder interrupted part way must keep the rungs it laid.

A throttle on rung 4 made the orchestrator drop the executor, and a post-only
rejection made it terminate: either way the rungs already resting were owned by
nobody and the controller laid a second full ladder on top of them.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled, OrderState
from src.nadobro.engine.controllers.grid_trading import GridController
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from tests.engine._mock_nado import MockNadoAdapter

PAIR = "BTC-PERP"


class _Flaky(MockNadoAdapter):
    """Fails opening placements by rung price, or by running placement number."""

    def __init__(self, **k):
        super().__init__(**k)
        self.reject_above = None
        self.throttle_calls: set[int] = set()
        self.calls = 0

    async def place_order(self, pair, side, order_type, amount, price=None, leverage=1, reduce_only=False):
        if not reduce_only:
            self.calls += 1
            if self.calls in self.throttle_calls:
                self._note_execute_throttled()
                raise AdapterThrottled("budget")
            if self.reject_above is not None and price > self.reject_above:
                raise AdapterError("post-only order crosses book")
        return await super().place_order(pair, side, order_type, amount, price, leverage, reduce_only)

    def resting(self):
        return [o for o in self._orders.values() if not o.state.is_terminal]


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)


def _controller(adapter):
    orch = ExecutorOrchestrator()
    return GridController(
        user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
        configs=dict(trading_pair=PAIR, start_price=99, end_price=D("99.9"), limit_price=0,
                     total_amount_quote=400, min_spread_between_orders="0.002", step_pct="0.002",
                     levels_count=4, max_open_orders=4, recycle_levels=True, leverage=5, side="BUY")), orch


async def _tick(c, orch, a, n=1):
    for _ in range(n):
        a.begin_cycle()
        await orch.tick_controller(c.id)


@pytest.mark.parametrize("why", ["throttle", "reject"])
def test_interrupted_ladder_is_completed_not_duplicated(why):
    async def body():
        a = _Flaky(mid=D(100), auto_fill_market=False)
        if why == "throttle":
            a.throttle_calls = {4}
        else:
            a.reject_above = D("99.8")
        c, orch = _controller(a)
        a.begin_cycle()
        assert await orch.spawn_controller(c)
        assert len(a.resting()) == 3
        a.reject_above = None
        await _tick(c, orch, a, 3)
        rungs = a.resting()
        assert len(rungs) == 4, f"{len(rungs)} rungs rest for a 4-rung ladder"
        assert sum(o.amount_base * o.price for o in rungs) <= D(401)
        for o in rungs:                                  # every fill reaches the engine
            a.fill_order(o.id)
        await _tick(c, orch, a)
        held = c.inventory.get(1, PAIR, c.id).net_amount_base
        assert held == sum(o.amount_base for o in rungs)
    asyncio.run(body())


def test_a_ladder_that_cannot_place_anything_still_fails():
    async def body():
        a = _Flaky(mid=D(100), auto_fill_market=False)
        a.reject_above = D(0)
        c, orch = _controller(a)
        a.begin_cycle()
        await orch.spawn_controller(c)
        assert a.resting() == []
        assert orch.list(c.id, active_only=True) == []
        assert (orch.last_spawn_reason(c.id) or "").startswith("executor_failed")
    asyncio.run(body())


def test_a_rejected_rung_on_a_later_tick_does_not_kill_the_grid():
    async def body():
        a = _Flaky(mid=D(100), auto_fill_market=False)
        c, orch = _controller(a)
        a.begin_cycle()
        await orch.spawn_controller(c)
        top = max(a.resting(), key=lambda o: o.price)
        top.state = OrderState.CANCELLED                 # cancelled in the Nado UI
        a.reject_above = D("99.8")
        await _tick(c, orch, a, 2)
        assert len(orch.list(c.id, active_only=True)) == 1
        assert len(a.resting()) == 3
    asyncio.run(body())
