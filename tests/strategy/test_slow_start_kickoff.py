"""lifecycle-eager-start-timeout-orphans: a first start slower than the kickoff
wait is still starting. It keeps its session, its running flag and its rail."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import UID, rig  # noqa: F401 - rig is a fixture


async def _start_from_a_worker_thread(rig, strategy="grid"):  # noqa: F811
    rig.mp.setattr(rig.br, "_runtime_loop", asyncio.get_running_loop())
    return await asyncio.to_thread(rig.br.start_user_bot, UID, strategy, "BTC", 3)


def test_slow_first_start_keeps_the_run_owned(rig):  # noqa: F811
    rig.mp.setattr(rig.br, "_engine_stop_timeout_seconds", lambda: 0.05)

    async def _slow_cycle(*_a, **_k):
        await asyncio.sleep(0.3)
        rig.venue.orders.append({"product_id": 2, "digest": "0xlate"})
        return {"success": True, "action": "engine_started"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _slow_cycle)

    async def _go():
        result = await _start_from_a_worker_thread(rig)
        await asyncio.sleep(0.4)
        return result

    ok, msg = asyncio.run(_go())
    assert rig.venue.orders, "rig: the kickoff coroutine keeps running after the wait"
    assert rig.state()["running"] is True and rig.sessions[1]["status"] == "running", (
        "orders are live with no run, no rail and no record behind them"
    )
    assert ok is True and "still being placed" in msg
    assert rig.engine_stops == []


@pytest.mark.parametrize("error", [RuntimeError("bad config"), asyncio.TimeoutError()])
def test_a_start_that_really_failed_is_torn_down_with_a_reason(rig, error):  # noqa: F811
    async def _fails(*_a, **_k):
        rig.venue.orders.append({"product_id": 2, "digest": "0xpartial"})
        raise error

    rig.mp.setattr(rig.er, "run_engine_cycle", _fails)
    ok, msg = asyncio.run(_start_from_a_worker_thread(rig))
    assert ok is False
    assert msg.split(":", 1)[1].strip(), f"no reason given: {msg!r}"
    assert rig.state()["running"] is False
    assert rig.sessions[1]["status"] == "stopped"
    assert rig.venue.orders == [], "a half-finished start left its orders resting"


def test_a_failed_start_that_cannot_be_cleaned_up_stays_retriable(rig, pending_cleanup_store):  # noqa: F811
    async def _fails(*_a, **_k):
        raise RuntimeError("bad config")

    rig.mp.setattr(rig.er, "run_engine_cycle", _fails)
    rig.mp.setattr(rig.br, "cleanup_strategy_positions",
                   lambda *_a, **_k: {"success": False, "error": "rate limited"})
    ok, _msg = asyncio.run(_start_from_a_worker_thread(rig))
    assert ok is False
    assert len(pending_cleanup_store.scan("strategy_cleanup:")) == 1


def test_engine_stop_timeout_has_a_readable_reason(rig):  # noqa: F811
    rig.mp.setattr(rig.br, "_engine_stop_timeout_seconds", lambda: 0.05)

    async def _go():
        rig.mp.setattr(rig.br, "_runtime_loop", asyncio.get_running_loop())
        return await asyncio.to_thread(
            lambda: rig.br._run_engine_stop_sync(
                lambda: asyncio.sleep(0.3), user_id=UID, network="mainnet", strategy="grid"))

    ok, err = asyncio.run(_go())
    assert ok is False and "timed out" in err
