"""bootshutdownwindow: Fly kills the process 60s after SIGTERM. Stops, cancelled
workers and orders already sent share ONE budget, and none can starve another."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest

from src.nadobro.engine.adapter import nado
from src.nadobro.runtime import shutdown
from src.nadobro.strategy import bot_runtime as br
from src.nadobro.trading import execution_queue as eq

ROOT = Path(__file__).resolve().parents[1 if Path(__file__).parent.name == "tests" else 2]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(eq, "_workers", [])
    monkeypatch.setattr(br, "_stop_tasks", set())
    monkeypatch.setattr(br, "_active_stops", {})


async def _stubborn(seconds):
    """A worker whose cleanup (the last sweep of its tick) waits on a venue that is down."""
    try:
        await asyncio.sleep(60)
    finally:
        await asyncio.sleep(seconds)


def test_a_worker_that_does_not_end_cannot_hold_the_shutdown():
    async def body():
        eq._workers.append(asyncio.create_task(_stubborn(30)))
        await asyncio.sleep(0)
        t = time.monotonic()
        await eq.stop_workers(0.2)
        assert time.monotonic() - t < 2
    asyncio.run(body())


def test_a_hung_stop_and_a_hung_worker_do_not_cost_the_order_in_flight():
    """The order answers after 0.15s of a 0.4s budget, while everything else hangs."""
    async def body():
        landed = []

        async def _order():
            await asyncio.sleep(0.15)
            landed.append(True)

        eq._workers.append(asyncio.create_task(_stubborn(30)))
        br._spawn_stop_task(1, "mainnet", asyncio.sleep(30))
        nado._track_inflight(_order())
        await asyncio.sleep(0)
        t = time.monotonic()
        await shutdown.finish_open_work(0.4)
        assert landed and time.monotonic() - t < 2
    asyncio.run(body())


def test_an_order_placed_by_a_stop_that_is_finishing_is_waited_for():
    async def body():
        landed = []

        async def _order():
            await asyncio.sleep(0.1)
            landed.append(True)

        async def _stop():
            await asyncio.sleep(0.1)
            nado._track_inflight(_order())

        br._spawn_stop_task(1, "mainnet", _stop())
        await asyncio.sleep(0)
        await shutdown.finish_open_work(5.0)
        assert landed
    asyncio.run(body())


def test_a_stop_survives_the_cancelling_of_the_cycle_that_started_it():
    async def body():
        closed = []

        async def _stop():
            await asyncio.sleep(0.1)
            closed.append(True)

        async def _cycle():
            await asyncio.shield(br._spawn_stop_task(1, "mainnet", _stop()))

        eq._workers.append(asyncio.create_task(_cycle()))
        await asyncio.sleep(0.01)
        await shutdown.finish_open_work(5.0)
        assert closed
    asyncio.run(body())


def test_the_budget_fits_the_platforms_kill_timeout():
    found = re.search(r"kill_timeout = '(?:(\d+)m)?(?:(\d+)s)?'", (ROOT / "fly.toml").read_text())
    kill = 60 * int(found[1] or 0) + int(found[2] or 0)
    assert shutdown.SHUTDOWN_BUDGET_SECONDS + 10 <= kill
    main = (ROOT / "main.py").read_text()
    assert "await finish_open_work()" in main and "drain_session_stops(" not in main
