"""gridengine-5: rebuilding a FAILED grid controller forgot the position it held.

start() drops the old executors and clears the run's inventory, so the rebuild laid
a fresh ladder next to a long nobody tracked: no exit, and invisible to the cap.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from tests.strategy._grid_cycle_rig import cycles  # noqa: F401 - fixture


async def _hold_then_fail(rig):
    await rig.cycle(2)
    rig.v.move(rig.v.resting("BUY")[-1]["price"])
    await rig.cycle()
    assert rig.v.pos > 0 and rig.net == rig.v.pos
    rig.controller._set_failed()


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_recovery_closes_the_runs_position_before_the_new_ladder(cycles, strategy):  # noqa: F811
    async def body():
        rig = cycles.run(strategy)
        await _hold_then_fail(rig)
        failed, held = rig.controller, rig.v.pos
        out = await rig.cycle()
        assert rig.controller is failed, "rebuilt before the close was booked"
        assert out["success"] and out["engine_diag"]["gate_verdict"] == "PAUSE"
        await rig.cycle(3)
        assert rig.controller is not failed and rig.controller.is_active
        assert rig.v.pos == 0 == rig.net
        sold = sum(D(str(s[1])) for s in rig.v.sent if s[0] == "SELL" and not s[3])
        assert sold == held, "the close was sent twice"
        assert rig.v.resting("BUY") and not rig.v.resting("SELL")
    asyncio.run(body())


def test_recovery_waits_while_the_close_is_throttled(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("grid")
        await _hold_then_fail(rig)
        failed, held = rig.controller, rig.v.pos
        rig.v.throttle = set(range(rig.v.calls + 1, rig.v.calls + 50))
        for _ in range(4):
            await rig.cycle()
            assert rig.controller is failed and rig.v.pos == held and rig.net == held
            assert not rig.v.resting("BUY"), "a new ladder next to a position nobody tracks"
        rig.v.throttle = set()
        await rig.cycle(4)
        assert rig.controller.is_active and rig.controller is not failed and rig.v.pos == 0
    asyncio.run(body())


def test_recovery_leaves_the_users_own_position_alone(cycles):  # noqa: F811
    """The user bought more on the same market during the run: only the run's part goes."""
    async def body():
        rig = cycles.run("grid")
        await _hold_then_fail(rig)
        rig.v.pos += D(3)
        await rig.cycle(4)
        assert rig.v.pos == D(3)
    asyncio.run(body())


def test_a_controller_that_failed_flat_is_rebuilt_at_once(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("grid")
        await rig.cycle(2)
        failed = rig.controller
        failed._set_failed()
        await rig.cycle(2)
        assert rig.controller is not failed and rig.controller.is_active
        assert rig.v.resting("BUY")
    asyncio.run(body())


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_recovery_ends_when_the_position_was_closed_by_hand(cycles, strategy):  # noqa: F811
    async def body():
        rig = cycles.run(strategy)
        await _hold_then_fail(rig)
        failed = rig.controller
        rig.v.pos = D(0)
        for dg in [d for d, o in rig.v.orders.items() if o["ro"]]:
            rig.v.orders.pop(dg)
        await rig.cycle(4)
        assert rig.controller is not failed and rig.controller.is_active
        assert sum(1 for r in rig.v.refused if r[3] == "reduce-only") <= 6 and rig.v.pos == 0
    asyncio.run(body())


def test_recovery_does_not_rebuild_over_a_close_nobody_can_track(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("grid")
        await _hold_then_fail(rig)
        failed, held, real, sent = rig.controller, rig.v.pos, rig.v.place_limit_order, []

        def lost(pid, size, price, is_buy, **k):
            if k.get("reduce_only") and not k.get("post_only"):
                sent.append(size)
                return {"success": False, "outcome_unknown": True, "error": "timeout"}
            return real(pid, size, price, is_buy, **k)
        rig.v.place_limit_order = lost
        for _ in range(4):
            out = await rig.cycle()
            assert out["action"] == "engine_winding_down" and rig.controller is failed
        assert rig.v.pos == held == rig.net and len(sent) == 1 and not rig.v.resting("BUY")
    asyncio.run(body())
