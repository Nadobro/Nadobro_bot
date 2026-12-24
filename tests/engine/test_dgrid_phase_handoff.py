"""D-Grid hands over from one phase to the next.

Handover (b): the new ladder starts only once the old one has finished its stop-out.
sameproductcontention-4: what is left on the venue is closed only when the previous
phase can have left it; a position somebody else opened is never touched.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import OrderType, TradeType
from tests.engine._mock_nado import MockNadoAdapter

D = Decimal
PAIR = "BTC-PERP"
TREND = {"trading_pair": PAIR, "levels": 2, "step_pct": D("0.01"), "order_amount_quote": D(100)}


async def _rig(**cfg):
    adapter = MockNadoAdapter(mid=D(100), lot=D("0.001"), venue_held={PAIR: D(0)})
    orch = ExecutorOrchestrator()
    ctrl = DynamicGridController(
        user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
        configs={
            "trading_pair": PAIR, "total_amount_quote": D(300), "start_price": D(97),
            "end_price": D(100), "limit_price": D(0), "min_spread_between_orders": D("0.01"),
            "step_pct": D("0.01"), "levels_count": 3, "max_open_orders": 3,
            "regime_gate_enabled": 0.0, "dgrid_trend_follow": 1, "trend_uses_trigger": True,
            "dgrid_flip_confirm_ticks": 1, "trend_rgrid": dict(TREND), **cfg,
        })
    phase = {"want": "grid"}

    async def classify():
        return phase["want"]
    ctrl._classify = classify
    await orch.spawn_controller(ctrl)
    return adapter, orch, ctrl, phase


def _resting(adapter):
    return [o for o in adapter._orders.values() if not o.state.is_terminal]


def _markets(adapter):
    return [(o.side, o.amount_base) for o in adapter.placed if o.order_type is OrderType.MARKET]


def test_a_new_ladder_waits_until_the_old_one_is_off_the_venue():
    async def body():
        adapter, orch, ctrl, phase = await _rig()
        await orch.tick_controller(ctrl.id)
        old = {o.id for o in _resting(adapter)}
        assert old and ctrl.current_phase == "grid"
        adapter.fail_on, adapter.fail_remaining = {"cancel_order"}, 10 ** 6
        phase["want"] = "rgrid"
        for _ in range(3):
            await orch.tick_controller(ctrl.id)
        assert {o.id for o in _resting(adapter)} == old
        assert adapter.placed_triggers == [] and ctrl._trend is None, "two ladders at once"
        assert ctrl.consume_dgrid_event() is None, "no switch has happened yet"
        adapter.fail_on = set()
        await orch.tick_controller(ctrl.id)
        await orch.tick_controller(ctrl.id)
        assert _resting(adapter) == [] and ctrl.current_phase == "rgrid"
        assert len(adapter.placed_triggers) == 4
        assert (ctrl.consume_dgrid_event() or {}).get("to") == "rgrid", "the user is told once it did"
    asyncio.run(body())


@pytest.mark.parametrize("manual", ["-50", "50"])
def test_a_position_opened_by_hand_mid_run_is_never_closed_at_a_phase_change(manual):
    async def body():
        adapter, orch, ctrl, phase = await _rig()
        await orch.tick_controller(ctrl.id)
        adapter.venue_held[PAIR] = D(manual)
        phase["want"] = "rgrid"
        for _ in range(3):
            await orch.tick_controller(ctrl.id)
        assert _markets(adapter) == [] and adapter.venue_held[PAIR] == D(manual)
        assert adapter.placed_triggers == []
        assert (ctrl.gate_verdict, ctrl.gate_reason) == ("PAUSE", "venue_foreign_position")
        adapter.venue_held[PAIR] = D(0)
        await orch.tick_controller(ctrl.id)
        assert ctrl.current_phase == "rgrid" and ctrl.gate_verdict == "QUOTE"
    asyncio.run(body())


def test_a_position_opened_by_hand_during_the_trend_phase_survives_the_way_back():
    async def body():
        adapter, orch, ctrl, phase = await _rig()
        phase["want"] = "rgrid"
        await orch.tick_controller(ctrl.id)
        assert ctrl.current_phase == "rgrid"
        adapter.venue_held[PAIR] = D(50)
        for _ in range(2):
            await orch.tick_controller(ctrl.id)
        assert ctrl.gate_reason == "venue_foreign_position"
        phase["want"] = "grid"
        for _ in range(3):
            await orch.tick_controller(ctrl.id)
        assert adapter.venue_held[PAIR] == D(50) and _markets(adapter) == []
        assert _resting(adapter) == [] and ctrl.gate_reason == "venue_foreign_position"
    asyncio.run(body())


def test_what_the_ladder_left_behind_is_still_closed():
    """The stop-out booked its close in full, but the venue still holds a part of it."""
    async def body():
        adapter, orch, ctrl, phase = await _rig()
        adapter.fill_marketable_limits = True
        await orch.tick_controller(ctrl.id)
        adapter.fill_order(adapter.placed[0].id)
        await orch.tick_controller(ctrl.id)
        place = adapter.place_order

        async def short(pair, side, order_type, *args, **kw):
            order = await place(pair, side, order_type, *args, **kw)
            if side is TradeType.SELL and order_type is OrderType.LIMIT:
                adapter.venue_held[pair] += D("0.3")
            return order
        adapter.place_order = short
        phase["want"] = "rgrid"
        for _ in range(3):
            await orch.tick_controller(ctrl.id)
        assert _markets(adapter) == [(TradeType.SELL, D("0.3"))]
        assert adapter.venue_held[PAIR] == 0 and ctrl.current_phase == "rgrid"
    asyncio.run(body())


@pytest.mark.parametrize("held,closed", [("0.5", True), ("50", False), ("-0.5", False)])
def test_a_rebuild_closes_only_what_the_run_was_last_known_to_hold(held, closed):
    async def body():
        adapter, orch, ctrl, _ = await _rig(venue_baseline=D(0), venue_own_base=D("0.5"))
        adapter.venue_held[PAIR] = D(held)
        await orch.tick_controller(ctrl.id)
        assert bool(_markets(adapter)) is closed
        assert adapter.venue_held[PAIR] == (0 if closed else D(held))
    asyncio.run(body())


def test_the_card_and_a_rebuild_know_what_the_run_holds():
    async def body():
        adapter, orch, ctrl, _ = await _rig()
        await orch.tick_controller(ctrl.id)
        assert ctrl.dgrid_metrics()["grid_net_base"] == 0.0
        order = adapter.placed[0]
        adapter.fill_order(order.id)
        await orch.tick_controller(ctrl.id)
        assert ctrl.dgrid_metrics()["grid_net_base"] == float(order.amount_base)
    asyncio.run(body())
