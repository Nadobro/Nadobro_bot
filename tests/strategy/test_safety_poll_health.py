"""lifecycle-safety-poll-hides-failures: the 15s rail-only pass is not a healthy
trading cycle, and an open user circuit never switches the rail off."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture(autouse=True)
def _clean_circuit():
    from src.nadobro.core import user_circuit

    user_circuit._states.clear()
    yield
    user_circuit._states.clear()


def _break_trading_cycles(rig):  # noqa: F811
    async def _boom(*_a, **_k):
        raise RuntimeError("signer revoked")

    rig.mp.setattr(rig.er, "run_engine_cycle", _boom)


def test_alert_is_raised_although_the_safety_poll_succeeds_in_between(rig):  # noqa: F811
    rig.run_state("grid")
    _break_trading_cycles(rig)

    async def _go():
        for _ in range(3):
            await rig.job()
            await rig.job(safety_only=True)

    asyncio.run(_go())
    state = rig.state()
    assert state["error_streak"] == 3 and "signer revoked" in state["last_error"]
    assert len([n for n in rig.notes if "health alert" in n]) == 1


def test_a_quiet_safety_pass_leaves_the_last_cycle_result_alone(rig):  # noqa: F811
    rig.run_state("grid", last_cycle_result="ok", last_cycle_ms=1234.0)
    asyncio.run(rig.job(safety_only=True))
    state = rig.state()
    assert (state["last_cycle_result"], state["last_cycle_ms"]) == ("ok", 1234.0)
    assert state["worker_last_heartbeat"] > 0


def test_open_user_circuit_still_enforces_the_stop(rig):  # noqa: F811
    from src.nadobro.core import user_circuit

    traded = []

    async def _cycle(*_a, **_k):
        traded.append(1)
        return {"success": True}

    rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    for _ in range(user_circuit._THRESHOLD):
        user_circuit.record_failure(UID, NET, "boom")
    assert user_circuit.is_open(UID, NET)

    asyncio.run(rig.job())
    assert traded == [], "the circuit no longer pauses trading"
    assert user_circuit.is_open(UID, NET), "a rail-only pass closed the trading circuit"
    rig.pnl(-40.0)
    asyncio.run(rig.job(safety_only=True))
    assert rig.venue.pos == {} and rig.state()["running"] is False


def test_failing_safety_passes_do_not_open_the_trading_circuit(rig):  # noqa: F811
    from src.nadobro.core import user_circuit

    rig.run_state("grid")

    async def _boom(*_a, **_k):
        raise RuntimeError("rail read failed")

    rig.mp.setattr(rig.br, "_run_sltp_safety_rails", _boom)

    async def _go():
        for _ in range(user_circuit._THRESHOLD + 1):
            await rig.job(safety_only=True)

    asyncio.run(_go())
    assert not user_circuit.is_open(UID, NET)


def test_a_trading_tick_deferred_behind_a_safety_pass_still_trades(rig):  # noqa: F811
    traded = []

    async def _go():
        started, release = asyncio.Event(), asyncio.Event()

        async def _rails(*_a, **_k):
            started.set()
            await release.wait()
            return True, "safety_noop"

        async def _cycle(*_a, **_k):
            traded.append(1)
            return {"success": True}

        rig.mp.setattr(rig.br, "_run_sltp_safety_rails", _rails)
        rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
        poll = asyncio.create_task(rig.job(safety_only=True))
        await started.wait()
        await rig.job()                      # coalesced behind the poll
        release.set()
        await poll

    rig.run_state("grid")
    asyncio.run(_go())
    assert traded == [1]
