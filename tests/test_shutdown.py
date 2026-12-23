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
    monkeypatch.setattr(eq, "_closed", False)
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


# -- nothing starts again once the process is ending ---------------------------
def test_a_fill_during_the_shutdown_does_not_start_the_workers_again(monkeypatch):
    async def body():
        ran = []

        async def _cycle(payload):
            ran.append(payload)

        monkeypatch.setattr(eq, "_strategy_handler", _cycle)
        monkeypatch.setattr(eq, "_alert_handler", _cycle)

        async def _stop():
            await asyncio.sleep(0.2)
            closed.append(True)

        closed = []
        br._spawn_stop_task(1, "mainnet", _stop())
        ending = asyncio.create_task(shutdown.finish_open_work(5.0))
        await asyncio.sleep(0.05)
        taken = [await eq.enqueue_strategy({"telegram_id": 2, "network": "mainnet", "strategy": "grid"}, "nudge"),
                 await eq.enqueue_alert({}, "scan")]
        await ending
        await asyncio.sleep(0.05)
        assert closed and taken == [False, False] and ran == []
        assert not [t for t in eq._workers if not t.done()]
    asyncio.run(body())


def test_no_strategy_starts_once_the_process_is_ending(monkeypatch):
    monkeypatch.setattr(br, "get_user", lambda *_a: pytest.fail("the start went on"))
    monkeypatch.setattr(br, "_user_text", lambda text, *_a, **_k: text)
    eq.close_queues()
    ok, text = br.start_user_bot(1, "grid", "BTC")
    assert not ok and "restarting" in text


def test_a_stop_loss_at_work_is_waited_for_and_its_user_told(monkeypatch):
    from types import SimpleNamespace

    from src.nadobro.notify import alert_service as al
    from src.nadobro.runtime import scheduler as sch

    async def body():
        sent = []

        async def _send(chat_id, text):
            sent.append((chat_id, text))

        def _close(_prices):
            time.sleep(0.3)
            return [{"user_id": 7, "text": "Stop-loss executed"}]

        monkeypatch.setattr(sch, "_bot_app", SimpleNamespace(bot=SimpleNamespace(send_message=_send)))
        monkeypatch.setattr(sch, "_check_client", object())
        monkeypatch.setattr(sch, "process_stop_losses", _close)
        monkeypatch.setattr(sch, "_stop_loss_scans", set())
        monkeypatch.setattr(al, "_outbox", {})
        eq._workers.append(asyncio.create_task(sch.handle_alert_job({})))
        await asyncio.sleep(0.05)
        await shutdown.finish_open_work(5.0)
        assert sent == [(7, "Stop-loss executed")]
    asyncio.run(body())


def test_copying_stops_before_the_wait_for_open_work():
    main = (ROOT / "main.py").read_text()
    assert main.index("await stop_copy_polling()") < main.index("await finish_open_work()")
