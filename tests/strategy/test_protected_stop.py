"""lifecycle-cycle-timeout-aborts-stoploss and bootshutdownwindow-01: once a rail
decides to stop, the position gets closed and the user gets told - whatever
happens to the cycle that decided it."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture


def _slow_engine_stop(rig, seconds):  # noqa: F811
    async def _stop(*a, **_k):
        rig.engine_stops.append(a)
        await asyncio.sleep(seconds)
    rig.mp.setattr(rig.er.RUNTIME, "stop", _stop)


async def _until(cond, seconds=3.0):
    for _ in range(int(seconds / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)


def test_a_cycle_timeout_does_not_abort_the_stop_loss(rig, pending_cleanup_store):  # noqa: F811
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    rig.pnl(-10.0)
    rig.mp.setattr(rig.br, "_strategy_cycle_timeout_seconds", lambda *_a: 0.1)
    _slow_engine_stop(rig, 0.4)

    async def _go():
        await rig.job(safety_only=True)
        # The record is settled just after the user is told.
        await _until(lambda: rig.notes and not pending_cleanup_store.rows)
    asyncio.run(_go())
    assert rig.venue.pos == {}, "the timeout left the position open"
    assert any("SL hit" in n for n in rig.notes)
    assert pending_cleanup_store.rows == {}


def test_a_shutdown_waits_for_a_stop_loss_that_already_started(rig):  # noqa: F811
    rig.run_state("mid")
    rig.venue.pos = {2: 0.01}
    rig.pnl(-10.0)
    _slow_engine_stop(rig, 0.3)

    async def _go():
        worker = asyncio.create_task(rig.job(strategy="mid", safety_only=True))
        await _until(lambda: rig.engine_stops)
        assert await rig.br.drain_session_stops(5.0) is True
        worker.cancel()                       # what stop_workers() does next
        await asyncio.gather(worker, return_exceptions=True)
    asyncio.run(_go())
    assert rig.venue.pos == {} and any("SL hit" in n for n in rig.notes)


def test_the_drain_is_bounded(rig):  # noqa: F811
    rig.run_state("mid")
    rig.pnl(-10.0)
    _slow_engine_stop(rig, 1.0)

    async def _go():
        worker = asyncio.create_task(rig.job(strategy="mid", safety_only=True))
        await _until(lambda: rig.engine_stops)
        assert await rig.br.drain_session_stops(0.1) is False
        await worker
    asyncio.run(_go())


def test_main_drains_before_it_cancels_the_workers():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "main.py").read_text()
    assert text.index("await drain_session_stops(") < text.index("await stop_workers()")


@pytest.mark.parametrize("how", ["hangs", "raises"])
def test_a_close_that_fails_is_reported_and_recorded(rig, pending_cleanup_store, how):  # noqa: F811
    rig.run_state("grid")
    rig.pnl(-10.0)
    rig.mp.setattr(rig.br, "_SESSION_CLOSE_SECONDS", 0.05)

    async def _close(*_a, **_k):
        if how == "raises":
            raise RuntimeError("positions unavailable")
        await asyncio.sleep(0.5)
        return {"success": True}

    rig.mp.setattr(rig.br, "_close_session_product", _close)
    asyncio.run(rig.job(safety_only=True))
    assert any("close remaining exposure" in n for n in rig.notes), rig.notes
    (entry,) = [e for _k, e in pending_cleanup_store.scan("strategy_cleanup:")]
    assert entry["status"] == "failed" and entry["flatten_unconfirmed"] is True


def test_a_stuck_engine_stop_does_not_hold_back_the_close(rig):  # noqa: F811
    rig.run_state("grid")
    rig.venue.pos = {2: 0.01}
    rig.pnl(-10.0)
    rig.mp.setattr(rig.br, "_SESSION_ENGINE_STOP_SECONDS", 0.05)
    _slow_engine_stop(rig, 0.6)
    asyncio.run(rig.job(safety_only=True))
    assert rig.venue.pos == {} and any("SL hit" in n for n in rig.notes)


def test_nothing_starts_or_reports_clean_while_a_stop_is_closing(rig):  # noqa: F811
    rig.run_state("grid")
    rig.pnl(-10.0)
    _slow_engine_stop(rig, 0.4)
    seen = {}

    async def _go():
        worker = asyncio.create_task(rig.job(safety_only=True))
        await _until(lambda: rig.engine_stops)
        seen["start"] = await asyncio.to_thread(
            rig.br.start_user_bot, UID, strategy="grid", product="BTC", leverage=3, slippage_pct=1.0)
        seen["stop"] = await asyncio.to_thread(rig.br.stop_user_bot, UID)
        seen["retry"] = await asyncio.to_thread(rig.br.retry_pending_cleanups, UID, NET)
        await worker
    asyncio.run(_go())
    assert seen["start"][0] is False and "still being stopped" in seen["start"][1]
    assert seen["stop"][0] is False and "still being stopped" in seen["stop"][1]
    assert [r["ok"] for r in seen["retry"]] == [False]


# -- after a restart ------------------------------------------------------------
def _interrupted(store, **over):
    entry = {
        "strategy": "mid", "product": "BTC", "product_ids": None, "run_id": "9", "reason": "sl_hit",
        "status": "in_progress", "at": 1.0, "error": None, "flatten_unconfirmed": False, **over,
    }
    store.put(f"strategy_cleanup:{UID}:{NET}:mid:BTC:9", entry)


def test_boot_reports_an_interrupted_stop_and_never_closes_it(rig, pending_cleanup_store):  # noqa: F811
    rig.run_state("mid")
    rig.kv.clear()
    _interrupted(pending_cleanup_store)
    rig.venue.pos = {2: 0.01}
    rig.venue.orders = [{"product_id": 2, "digest": "0xq"}, {"product_id": 4, "digest": "0xmanual"}]
    asyncio.run(rig.br.boot_stand_down_strategies())
    assert rig.venue.pos == {2: 0.01} and rig.venue.closes == [], "boot must never flatten"
    assert [o["digest"] for o in rig.venue.orders] == ["0xmanual"]
    assert [n for n in rig.notes if "may still be open" in n and "BTC" in n]
    assert pending_cleanup_store.rows == {}


def test_an_interrupted_stop_is_reported_once_and_stays_retriable(rig, pending_cleanup_store):  # noqa: F811
    _interrupted(pending_cleanup_store)
    rig.venue.orders = [{"product_id": 2, "digest": "0xq"}]
    rig.venue.cancel_order = lambda *_a, **_k: {"success": False, "error": "rate limited"}
    asyncio.run(rig.br.boot_stand_down_strategies())
    asyncio.run(rig.br.boot_stand_down_strategies())
    assert len(rig.notes) == 1
    (entry,) = [e for _k, e in pending_cleanup_store.scan("strategy_cleanup:")]
    assert entry["status"] == "failed" and entry["flatten_unconfirmed"] is True


def test_a_second_stop_tap_says_the_position_may_be_open(rig, pending_cleanup_store):  # noqa: F811
    rig.run_state("mid")
    state = rig.state()
    rig.br._save_state(UID, NET, {**state, "running": False})
    _interrupted(pending_cleanup_store, status="failed", flatten_unconfirmed=True)
    _ok, msg = rig.br.stop_user_bot(UID)
    assert "may still be open" in msg and "BTC" in msg
    _interrupted(pending_cleanup_store, status="failed", flatten_unconfirmed=True)
    _ok, msg = rig.br.stop_all_user_bots(UID)
    assert "may still be open" in msg and "BTC" in msg
