"""sameproductcontention-4: a D-Grid rebuilt mid-run clears its own leftover position,
and only that. What it held comes from the telemetry the worker saves every cycle."""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from tests.engine._fake_client import PID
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


@pytest.mark.parametrize("held,recorded,left", [
    ("0.9", ["0", "0.9"], "0"),        # a buy filled after the last save; the sync sees it later
    ("0.9", [None, "0.9"], "0"),       # the record could not be read at first
    ("-0.9", ["-0.9"], "0"),
    ("7", ["0.9"], "7"),               # more than the session bought: partly the user's
    ("-0.9", ["0.9"], "-0.9"),
    ("0.9", [None], "0.9"),
])
def test_a_fill_after_the_last_save_is_the_runs_once_recorded(cycles, monkeypatch, held, recorded, left):  # noqa: F811
    from src.nadobro.models import database

    reads = list(recorded)

    def net_base(session_id, network):
        assert (session_id, network) == (1, "mainnet")
        now = reads.pop(0) if len(reads) > 1 else reads[0]
        if now is None:
            raise RuntimeError("db down")
        return {PID: D(now)}
    monkeypatch.setattr(database, "get_session_net_base_by_product", net_base)

    async def body():
        rig = cycles.run("dgrid", notional_usd=100.0, cycle_notional_usd=100.0, levels=4,
                         dgrid_venue_baseline=0.0, grid_net_base=0.0)
        rig.v.pos = D(held)
        await rig.cycle(4)
        assert rig.v.pos == D(left)
        assert bool(rig.v.resting("BUY")) is (left == "0")
        if D(left):
            assert rig.controller.gate_reason == "venue_foreign_position"
    asyncio.run(body())


def test_once_a_phase_has_armed_the_record_no_longer_claims_a_position(cycles, monkeypatch):  # noqa: F811
    """The run's part was closed by hand and never recorded; the user's next buy of the
    same size must not be taken for it."""
    from src.nadobro.models import database

    monkeypatch.setattr(database, "get_session_net_base_by_product", lambda *_a: {PID: D("0.5")})

    async def body():
        rig = cycles.run("dgrid", notional_usd=100.0, cycle_notional_usd=100.0, levels=4,
                         dgrid_venue_baseline=0.0, grid_net_base=0.0)
        await rig.cycle(2)
        rig.v.pos = D("0.5")
        assert await rig.controller._ensure_venue_flat_for_trend(D(str(rig.v.mid))) is False
        assert rig.v.pos == D("0.5")
    asyncio.run(body())
