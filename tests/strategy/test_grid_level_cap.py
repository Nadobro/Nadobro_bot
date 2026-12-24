"""gridengine-6 / config-grid-level-cap-undone: a rung under the venue minimum is
grown to it, so the ladder may only have as many rungs as the size can fund.

The cap was applied when the controller was built and lost on the next cycle: the
uncapped ladder was re-quoted and a $500 grid of 10 levels rested $1,000.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.strategy._grid_cycle_rig import cycles  # noqa: F401 - fixture

LOT_USD = 0.11      # the client rounds a grown order up by at most one lot


@pytest.mark.parametrize("strategy,margin,levels,lev,rungs", [
    ("grid", 100.0, 10, 5, 5),
    ("grid", 75.0, 10, 5, 3),
    ("dgrid", 50.0, 4, 5, 2),
    ("dgrid", 100.0, 4, 3, 3),
    ("grid", 75.0, 2, 5, 2),            # shipped defaults: nothing to cap
])
def test_resting_size_stays_within_the_configured_size(cycles, strategy, margin, levels, lev, rungs):  # noqa: F811
    async def body():
        rig = cycles.run(strategy, notional_usd=margin, cycle_notional_usd=margin,
                         levels=levels, mm_leverage_override=float(lev))
        await rig.cycle(2)
        first = set(rig.v.orders)
        for _ in range(3):
            assert len(rig.v.resting("BUY")) == rungs
            assert rig.notional() <= margin * lev + rungs * LOT_USD
            await rig.cycle()
        assert set(rig.v.orders) == first, "the ladder was re-quoted for nothing"
    asyncio.run(body())


def test_cap_follows_edits_made_while_running(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("grid", notional_usd=100.0, cycle_notional_usd=100.0, levels=4)
        await rig.cycle(2)
        assert len(rig.v.resting("BUY")) == 4
        rig.state["levels"] = 12
        await rig.cycle(2)
        assert len(rig.v.resting("BUY")) == 5 and rig.notional() <= 500 + 5 * LOT_USD
        rig.state.update(notional_usd=200.0, cycle_notional_usd=200.0)
        await rig.cycle(2)
        assert len(rig.v.resting("BUY")) == 10 and rig.notional() <= 1000 + 10 * LOT_USD
    asyncio.run(body())


def test_capped_ladder_sits_at_the_price_not_in_the_uncapped_band(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("grid", notional_usd=75.0, cycle_notional_usd=75.0, levels=10, spread_bp=50.0)
        await rig.cycle()
        prices = sorted(o["price"] for o in rig.v.resting("BUY"))
        assert len(prices) == 3
        assert prices[-1] == pytest.approx(99.75, abs=0.02)
        assert prices[0] == pytest.approx(98.75, abs=0.02)      # 2 steps wide, not 9
    asyncio.run(body())
