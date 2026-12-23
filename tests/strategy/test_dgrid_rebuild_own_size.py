"""sameproductcontention-4: a D-Grid rebuilt mid-run clears its own leftover position,
and only that. What it held comes from the telemetry the worker saves every cycle."""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from tests.strategy._grid_cycle_rig import cycles  # noqa: F401 - fixture


@pytest.mark.parametrize("held,left", [("0.5", "0"), ("7", "7"), ("-7", "-7")])
def test_rebuild_closes_its_own_size_only(cycles, held, left):  # noqa: F811
    async def body():
        rig = cycles.run("dgrid", notional_usd=100.0, cycle_notional_usd=100.0, levels=4,
                         dgrid_venue_baseline=0.0, grid_net_base=0.5)
        rig.v.pos = D(held)
        await rig.cycle(3)
        assert rig.v.pos == D(left)
        if D(left):
            assert rig.controller.gate_reason == "venue_foreign_position"
            assert rig.v.resting("BUY") == []
        else:
            assert rig.v.resting("BUY")
    asyncio.run(body())


def test_a_fresh_run_never_inherits_the_last_runs_size(cycles):  # noqa: F811
    async def body():
        rig = cycles.run("dgrid", notional_usd=100.0, cycle_notional_usd=100.0, levels=4,
                         dgrid_venue_baseline=0.0, grid_net_base=0.5, runs=0)
        rig.v.pos = D("0.5")
        await rig.cycle(2)
        assert rig.v.pos == D("0.5") and rig.controller.gate_reason == "venue_foreign_position"
    asyncio.run(body())
