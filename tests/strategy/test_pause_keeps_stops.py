"""lifecycle-pause-disables-stoploss: the admin trading pause suspends trading,
never the session SL/TP."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def paused(rig):  # noqa: F811
    async def _engine(*_a, **_k):
        raise AssertionError("traded during the pause")

    rig.mp.setattr(rig.er, "run_engine_cycle", _engine)
    rig.paused = True
    rig.venue.pos = {2: 0.01, 4: 3.0}
    rig.venue.orders = [{"product_id": 2, "digest": "0xgrid"}, {"product_id": 4, "digest": "0xmanual"}]
    return rig


@pytest.mark.parametrize("payload", [{}, {"safety_only": True}, {"nudge": True}])
@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_the_stop_loss_still_fires(paused, strategy, payload):
    paused.run_state(strategy, rgrid_stop_loss_pct=5.0)
    paused.pnl(-40.0)
    asyncio.run(paused.job(strategy=strategy, **payload))
    assert paused.venue.pos == {4: 3.0}
    assert paused.sessions[1]["stop_reason"] == "sl_hit" and paused.state()["running"] is False


def test_an_interval_that_has_not_elapsed_does_not_hide_the_stop(paused):
    import time

    paused.run_state("grid", last_run_ts=time.time())
    paused.pnl(-40.0)
    asyncio.run(paused.job())
    assert paused.state()["running"] is False


@pytest.mark.parametrize("payload", [{}, {"safety_only": True}])
def test_a_healthy_run_stays_paused_and_running(paused, payload):
    paused.run_state("grid", last_error="old", error_streak=2)
    asyncio.run(paused.job(**payload))
    state = paused.state()
    assert state["running"] is True and state["last_action"] == "maintenance_pause"
    assert state["error_streak"] == 2, "a paused pass is not a healthy trading cycle"
    assert paused.venue.closes == [] and paused.venue.cancels == []
    if not payload:
        assert state["last_cycle_result"] == "skipped"


def test_delta_neutral_auto_close_on_pause_is_kept(paused):
    closed = []
    paused.mp.setattr(paused.br, "close_delta_neutral_legs", lambda *a: closed.append(a) or {"success": True})
    paused.run_state("dn", auto_close_on_maintenance=1)
    asyncio.run(paused.job(strategy="dn"))
    assert len(closed) == 1 and paused.sessions[1]["stop_reason"] == "maintenance_pause"
