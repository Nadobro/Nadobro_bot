"""Stop is asked for one run on one network, and says what it has confirmed."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture


def test_a_stop_for_another_run_does_nothing(rig):  # noqa: F811
    rig.run_state("grid", session=8)
    rig.venue.pos = {2: 0.01}
    answer = rig.br.stop_user_bot(UID, network=NET, run=7)
    assert tuple(answer) == (False, answer[1]) and answer.other_run and answer.closed is None
    assert rig.state()["running"] and rig.venue.pos and not rig.venue.closes and not rig.engine_stops


def test_the_network_that_was_asked_for_is_the_one_that_stops(rig):  # noqa: F811
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    rig.user.network_mode.value = "testnet"      # switched after the check was drawn
    assert rig.br.stop_user_bot(UID)[0] is False and rig.state()["running"]
    assert rig.br.stop_user_bot(UID, network=NET, run=1)[0] is True
    assert not rig.state()["running"] and rig.venue.pos == {}


def test_a_stop_says_what_is_confirmed(rig):  # noqa: F811
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    answer = rig.br.stop_user_bot(UID, network=NET, run=1)
    ok, text = answer
    assert ok and "stopped" in text
    assert (answer.closed, answer.cancelled, answer.size_left, answer.run) == (True, True, 0.0, 1)


@pytest.mark.parametrize("fails", ["position", "triggers"])
def test_what_is_not_confirmed_is_unknown_and_never_no(rig, fails):  # noqa: F811
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    if fails == "position":
        rig.venue.positions_error = RuntimeError("429")
    else:
        rig.mp.setattr(rig.br, "_sweep_bot_trigger_orders_sync", lambda *_a, **_k: {"success": False})
    answer = rig.br.stop_user_bot(UID, network=NET, run=1)
    assert answer[0] is False and answer.cancelled is None
    assert (answer.closed, answer.size_left) == ((None, None) if fails == "position" else (True, 0.0))


def test_the_users_own_part_is_named_beside_the_stop(rig):  # noqa: F811
    rig.run_state("grid", foreign_base_at_start=0.0)
    rig.mp.setattr(rig.br, "cleanup_strategy_positions", lambda *_a: {
        "success": True, "closed_base": 0.01, "left_open": 0.25})
    assert rig.br.stop_user_bot(UID, network=NET, run=1).left_open == 0.25


def test_a_shutdown_sends_the_short_notice_for_a_result_that_is_not_ready(rig):  # noqa: F811
    from src.nadobro.runtime import shutdown
    from src.nadobro.strategy import run_endings

    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    rig.pnl(-10.0)

    async def never(_ending):
        await asyncio.sleep(60)
        return True

    async def nothing(*_a, **_k):
        return True

    rig.mp.setattr("src.nadobro.engine.adapter.nado.drain_placements", nothing)
    rig.mp.setattr("src.nadobro.runtime.scheduler.drain_stop_loss_scan", nothing)
    rig.mp.setattr("src.nadobro.trading.execution_queue.stop_workers", nothing)
    rig.mp.setattr("src.nadobro.trading.execution_queue.close_queues", lambda: None)
    run_endings.set_sender(never)

    async def go():
        await rig.job(safety_only=True)
        assert not rig.notes
        await shutdown.finish_open_work(2.0)

    try:
        asyncio.run(go())
    finally:
        run_endings.set_sender(None)
    assert rig.venue.pos == {} and any("SL hit" in n for n in rig.notes)
