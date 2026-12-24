"""lifecycle-tick-places-after-stop: Stop while the engine is placing orders.

Stop cancelled the executors it saw and dropped the controller, while the tick (or
the start) in progress went on placing the rest of the ladder: those quotes rested
on the venue with no owner after the user was told the strategy had stopped.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine import orchestrator as orch_mod
from src.nadobro.engine.adapter.base import AdapterThrottled, OrderState
from src.nadobro.engine.adapter.nado import NadoAdapter
from src.nadobro.engine.controllers.controller_base import ControllerState
from src.nadobro.engine.controllers.grid_trading import GridController
from src.nadobro.engine.controllers.market_making import MarketMakingController
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import OrderType, TradeType
from tests.engine._mock_nado import MockNadoAdapter
from tests.engine.test_adapter_interrupted_placement import META, PAIR, SlowVenue


class _Slow(MockNadoAdapter):
    delay = 0.0

    async def place_order(self, *a, **k):
        await asyncio.sleep(self.delay)
        return await super().place_order(*a, **k)

    def resting(self):
        return [o.id for o in self._orders.values() if not o.state.is_terminal]


def _mid(adapter, orch):
    return MarketMakingController(
        user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
        configs={"trading_pair": PAIR, "spread_bid_pct": "0.01", "spread_ask_pct": "0.01",
                 "order_amount_quote": "10", "price_distance_tolerance": "0.001",
                 "max_base_quote": "1000", "ladder_levels": 4, "ladder_step_bp": "5"})


def _grid(adapter, orch):
    return GridController(
        user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
        configs=dict(trading_pair=PAIR, start_price=95, end_price=99, limit_price=0,
                     total_amount_quote=600, min_spread_between_orders="0.005", step_pct="0.005",
                     levels_count=6, max_open_orders=6, side="BUY"))


async def _placed(adapter, n):
    while len(adapter.placed) < n:
        await asyncio.sleep(0.002)


def test_stop_during_a_requote_leaves_nothing_resting():
    async def body():
        a, orch = _Slow(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
        c = _mid(a, orch)
        await orch.spawn_controller(c)
        a.begin_cycle()
        await orch.tick_controller(c.id)
        assert a.resting()
        a.delay = 0.02
        a.set_mid(110)
        a.begin_cycle()
        before = len(a.placed)
        tick = asyncio.create_task(orch.tick_controller(c.id))
        await _placed(a, before + 2)
        await orch.stop_controller(c.id)
        after_stop = len(a.placed)
        await tick
        assert len(a.placed) == after_stop, "orders were placed after Stop returned"
        assert a.resting() == [], f"{len(a.resting())} quotes rest with no owner"
    asyncio.run(body())


def test_stop_during_the_first_ladder_leaves_nothing_resting_and_stays_stopped():
    async def body():
        a, orch = _Slow(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
        a.delay = 0.02
        c = _grid(a, orch)
        start = asyncio.create_task(orch.spawn_controller(c))
        await _placed(a, 2)
        await orch.stop_controller(c.id)
        await start
        assert len(a.placed) <= 3, "the ladder was completed after Stop"
        assert a.resting() == []
        assert c.state is ControllerState.STOPPED, "the finished start revived a stopped controller"
    asyncio.run(body())


def test_a_tick_that_outlives_the_wait_is_swept_when_it_ends(monkeypatch):
    monkeypatch.setattr(orch_mod, "STOP_TICK_WAIT_S", 0.02)

    async def body():
        a, orch = _Slow(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
        a.delay = 0.1
        c = _grid(a, orch)
        start = asyncio.create_task(orch.spawn_controller(c))
        await asyncio.sleep(0.15)
        await orch.stop_controller(c.id)
        await start
        assert a.resting() == [] and c.state is ControllerState.STOPPED
    asyncio.run(body())


def test_a_controller_may_stop_itself_from_its_own_tick():
    async def body():
        a, orch = MockNadoAdapter(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
        c = _grid(a, orch)
        await orch.spawn_controller(c)

        async def on_tick():
            await orch.stop_controller(c.id)
        c.on_tick = on_tick
        await asyncio.wait_for(orch.tick_controller(c.id), 2)
        assert c.state is ControllerState.STOPPED
    asyncio.run(body())


def test_a_stopped_adapter_still_takes_exits_and_reopens_on_the_next_start():
    async def body():
        a, orch = MockNadoAdapter(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
        c = _grid(a, orch)
        await orch.spawn_controller(c)
        await orch.stop_controller(c.id)
        with pytest.raises(AdapterThrottled):
            await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
        exit_ = await a.place_order(PAIR, TradeType.SELL, OrderType.MARKET, D(1), None, 1, True)
        assert exit_.state is OrderState.OPEN
        assert await orch.spawn_controller(_grid(a, orch))
        assert await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
    asyncio.run(body())


def test_the_live_adapter_sends_no_entry_once_closed():
    async def body():
        v = SlowVenue()
        v.reply.set()
        a = NadoAdapter(v, META)
        a.close_openings()
        entries = (
            a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99)),
            a.cancel_and_place("0xold", PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99)),
            a.place_trigger_order(PAIR, TradeType.BUY, D(1), D(101)),
        )
        for entry in entries:
            with pytest.raises(AdapterThrottled):
                await entry
        assert not v.sent.is_set()
        assert a.opening_budget_exhausted() and a.execute_budget_exhausted()
        await a.place_order(PAIR, TradeType.SELL, OrderType.LIMIT_MAKER, D(1), D(101), reduce_only=True)
        await a.place_stop_order(PAIR, D(1), D(95), True)
        assert len(v.book) == len(v.triggers) == 1
    asyncio.run(body())


def test_an_entry_in_flight_when_the_wait_runs_out_is_cancelled_on_landing():
    async def body():
        v = SlowVenue()
        a = NadoAdapter(v, META)
        placing = asyncio.create_task(a.place_trigger_order(PAIR, TradeType.BUY, D(1), D(101)))
        while not v.sent.is_set():
            await asyncio.sleep(0.005)
        a.close_openings()
        a.disown_late_openings()
        v.reply.set()
        await placing
        assert v.triggers == [], "a rung armed after Stop had finished"
    asyncio.run(body())


def test_stop_while_a_hedge_opens_ends_flat_on_both_legs():
    """The short leg used to open after Stop had unwound the long: a naked short."""
    from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController

    async def body():
        a, orch = _Slow(mid=D(100), venue_held={"L": 0, "S": 0}), ExecutorOrchestrator()
        a.delay = 0.05
        c = DeltaNeutralController(
            user_id=1, orchestrator=orch, adapter=a, inventory=InventoryRepository(),
            configs={"trading_pair_long": "L", "trading_pair_short": "S", "hedge_ratio": "1",
                     "leg_amount_quote": "50", "max_drift_pct": "0.05"})
        start = asyncio.create_task(orch.spawn_controller(c))
        await asyncio.sleep(0.02)                         # the long leg is in flight
        await orch.stop_controller(c.id)
        await start
        assert a.venue_held == {"L": 0, "S": 0}
    asyncio.run(body())


def test_overlapping_sweeps_close_a_position_once(monkeypatch):
    """The tick ends while the stop's sweep is still sending the close; its own sweep
    sent a second full-size market close."""
    from src.nadobro.engine.executors.order_executor import OrderExecutorConfig
    from src.nadobro.engine.executors.position_executor import (
        PositionExecutor, PositionExecutorConfig,
    )
    from src.nadobro.engine.types import ExecutionStrategy, TripleBarrierConfig

    monkeypatch.setattr(orch_mod, "STOP_TICK_WAIT_S", 0.02)

    async def body():
        a, orch = _Slow(mid=D(100)), ExecutorOrchestrator()
        c = _grid(a, orch)

        async def nothing():
            pass
        c.on_start = nothing
        await orch.spawn_controller(c)
        ex = PositionExecutor(
            PositionExecutorConfig(
                order_config=OrderExecutorConfig(PAIR, TradeType.BUY, D(1), ExecutionStrategy.MARKET),
                barriers=TripleBarrierConfig()),
            user_id=1, controller_id=c.id, adapter=a, inventory=c.inventory)
        await orch.spawn(ex)
        ticking = asyncio.Event()
        c.on_tick = ticking.wait
        a.delay = 0.15
        tick = asyncio.create_task(orch.tick_controller(c.id))
        await asyncio.sleep(0)
        stop = asyncio.create_task(orch.stop_controller(c.id))
        await asyncio.sleep(0.1)                  # the wait ran out; the close is in flight
        ticking.set()
        await asyncio.gather(tick, stop)
        closes = [o for o in a.placed if o.side is TradeType.SELL]
        assert len(closes) == 1, f"{len(closes)} full-size closes were sent"
        assert ex.is_terminated
    asyncio.run(body())
