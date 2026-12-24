"""PositionExecutor exits spread over several orders, and unreadable prices.

mmengine-position-exit-double-count and unknownoutcomesiblings-12.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine.adapter.base import AdapterThrottled
from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController, DNPhase
from src.nadobro.engine.executors.order_executor import OrderExecutorConfig
from src.nadobro.engine.executors.position_executor import (
    PositionExecState,
    PositionExecutor,
    PositionExecutorConfig,
)
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import (
    CloseType, ExecutionStrategy, OrderType, TradeType, TripleBarrierConfig,
)
from tests.engine._late_venue import LateVenue

PAIR = "L"


async def _long(v, **barriers):
    inv = InventoryRepository()
    ex = PositionExecutor(
        PositionExecutorConfig(OrderExecutorConfig(PAIR, TradeType.BUY, D(1), ExecutionStrategy.MARKET),
                               TripleBarrierConfig(**barriers)),
        user_id=1, controller_id="c", adapter=v, inventory=inv)
    await ex.on_create()
    assert ex.position_state is PositionExecState.ACTIVE_POSITION
    return ex, inv


def _net(inv):
    return inv.get(1, PAIR, "c").net_amount_base


async def _until_done(ex, n=6):
    for _ in range(n):
        await ex.on_tick()


# -- mmengine-position-exit-double-count ---------------------------------------

def test_a_close_in_two_parts_after_a_trim_sells_what_was_bought():
    async def body():
        v = LateVenue(mid=100)
        ex, inv = await _long(v)
        await ex.reduce_position(D("0.1"))
        v.fills = [D(5) / D(9)]                        # 0.5 of the 0.9 close trades
        await ex.on_stop()
        await _until_done(ex)
        assert [o.amount_base for o in v.placed[1:]] == [D("0.1"), D("0.9"), D("0.4")]
        assert ex.is_terminated and v.sold() == D(1) and _net(inv) == 0
        assert ex.exit_base == D(1) and ex.exit_quote == D(100)

    asyncio.run(body())


def test_a_trim_and_one_clean_close_leave_the_books_flat():
    async def body():
        v = LateVenue(mid=100)
        ex, inv = await _long(v)
        await ex.reduce_position(D("0.1"))
        v.set_mid(110)
        await ex.on_stop()
        assert ex.is_terminated and ex.exit_base == D(1) and _net(inv) == 0
        assert ex.metrics()["net_pnl_quote"] == D("9.0")

    asyncio.run(body())


def test_a_close_that_fills_in_three_parts_never_oversells():
    async def body():
        v = LateVenue(mid=100)
        ex, _inv = await _long(v)
        v.fills = [D("0.6"), D("0.75")]                # 0.6 of 1, then 0.3 of 0.4
        await ex.on_stop()
        await _until_done(ex)
        assert [o.amount_base for o in v.placed[1:]] == [D(1), D("0.4"), D("0.1")]
        assert v.sold() == D(1)

    asyncio.run(body())


def test_a_trim_whose_fill_is_listed_late_is_not_sold_again():
    async def body():
        v = LateVenue(mid=100)
        ex, inv = await _long(v)
        v.hide_next = 1
        assert await ex.reduce_position(D("0.1")) == 0
        assert await ex.reduce_position(D("0.1")) == 0 and len(v.placed) == 2   # one at a time
        await ex.on_stop()
        await _until_done(ex)
        assert v.placed[-1].amount_base == D("0.9") and not ex.is_terminated
        v.unlisted.clear()
        await _until_done(ex)
        assert ex.is_terminated and v.sold() == D(1) and _net(inv) == 0

    asyncio.run(body())


def test_a_trim_that_filled_nothing_is_closed_with_the_rest():
    async def body():
        v = LateVenue(mid=100)
        ex, inv = await _long(v)
        v.hide_next, v.fills = 1, [0]
        await ex.reduce_position(D("0.1"))
        await ex.on_stop()
        v.unlisted.clear()
        await _until_done(ex)
        assert ex.is_terminated and v.sold() == D(1) and _net(inv) == 0

    asyncio.run(body())


def test_a_late_trim_is_booked_while_the_position_is_held():
    async def body():
        v = LateVenue(mid=100)
        ex, inv = await _long(v)
        v.hide_next = 1
        await ex.reduce_position(D("0.1"))
        v.unlisted.clear()
        await ex.on_tick()
        polls = v.polls
        await ex.on_tick()
        assert _net(inv) == D("0.9") and v.polls == polls   # settled: not read again

    asyncio.run(body())


def test_a_throttled_close_is_sent_on_the_next_tick():
    async def body():
        v = LateVenue(mid=100)
        ex, _inv = await _long(v, stop_loss=D("0.05"))
        v.throttle = 2
        v.set_mid(94)
        with pytest.raises(AdapterThrottled):
            await ex.on_tick()
        v.set_mid(99)
        await _until_done(ex)
        assert ex.close_type is CloseType.STOP_LOSS and v.sold() == D(1)

    asyncio.run(body())


# -- unknownoutcomesiblings-12 -------------------------------------------------

def test_an_unreadable_price_skips_the_tick_and_the_stop_still_works():
    async def body():
        v = LateVenue(mid=100)
        ex, _inv = await _long(v, stop_loss=D("0.05"))
        v.price_down = True
        await _until_done(ex)
        assert ex.position_state is PositionExecState.ACTIVE_POSITION and len(v.placed) == 1
        v.price_down = False
        v.set_mid(94)
        await ex.on_tick()
        assert ex.close_type is CloseType.STOP_LOSS and v.sold() == D(1)

    asyncio.run(body())


def test_the_time_limit_closes_without_a_price():
    async def body():
        v = LateVenue(mid=100)
        ex, _inv = await _long(v, time_limit=60)
        v.price_down = True
        ex.opened_at -= 61
        await ex.on_tick()
        assert ex.close_type is CloseType.TIME_LIMIT and v.sold() == D(1)

    asyncio.run(body())


@pytest.mark.parametrize("leg", ["entry", "close"])
def test_an_unreadable_order_status_does_not_end_the_leg(leg):
    async def body():
        v = LateVenue(mid=100)
        if leg == "entry":
            v.hide_next = 1
            ex = PositionExecutor(
                PositionExecutorConfig(OrderExecutorConfig(PAIR, TradeType.BUY, D(1), ExecutionStrategy.MARKET),
                                       TripleBarrierConfig()),
                user_id=1, controller_id="c", adapter=v)
            await ex.on_create()
        else:
            ex, _inv = await _long(v, take_profit=D("0.05"), take_profit_order_type=OrderType.LIMIT)
            v.set_mid(106)
            await ex.on_tick()
        before = ex.position_state
        v.status_down = True
        await _until_done(ex)
        assert ex.position_state is before and not ex.is_terminated
        v.status_down = False
        v.unlisted.clear()
        await ex.on_tick()
        assert not ex.is_terminated

    asyncio.run(body())


def _dn(v, **cfg):
    orch = ExecutorOrchestrator()
    c = DeltaNeutralController(
        user_id=1, orchestrator=orch, adapter=v, inventory=InventoryRepository(), controller_id="DN",
        configs={"trading_pair_long": "L", "trading_pair_short": "S", "hedge_ratio": "1",
                 "leg_amount_quote": "50", "max_drift_pct": "0.05", "funding_exit_enabled": False,
                 "hold_seconds": 3600, "cycles": 1, **cfg})
    return orch, c


def test_a_price_outage_does_not_close_a_healthy_hedge():
    async def body():
        v = LateVenue(mid=100)
        orch, c = _dn(v)
        await orch.spawn_controller(c)
        v.price_down = True
        for _ in range(5):
            await orch.tick_controller(c.id)
        assert c.is_active and c.phase is DNPhase.HOLDING and not c.hedge_broken
        assert len(v.placed) == 2
        c.opened_at -= 3601                            # the planned close needs no price
        await orch.tick_controller(c.id)
        assert len(v.placed) == 4 and not c.hedge_broken

    asyncio.run(body())
