"""lifecycle-refused-start-kills-running / lifecycle-start-over-running-orphans:
a Start never disturbs what is already running."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from _life_rig import KEY, UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def engine(rig):  # noqa: F811
    rig.cycles = []

    async def _cycle(_uid, _net, state, *_a, **_k):
        rig.cycles.append(state["product"])
        return {"success": True, "action": "engine_started"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
    return rig


def _start(rig, strategy="grid", product="BTC"):  # noqa: F811
    return rig.br.start_user_bot(UID, strategy, product, leverage=3)


def test_refused_start_leaves_the_running_strategy_alone(engine):
    engine.run_state("mid")
    engine.venue.pos = {2: 0.01}
    before = engine.state()

    ok, _msg = _start(engine, "grid", "BTC")

    assert ok is False
    assert engine.sessions[1]["status"] == "running"
    assert engine.state() == before
    asyncio.run(engine.job(strategy="mid", safety_only=True))
    assert engine.venue.pos == {2: 0.01}, "the refused Start got the live run flattened"


def test_guard_refusal_does_not_touch_session_rows(engine):
    """No strategy is running, but the MM guard refuses: rows stay as they are."""
    engine.run_state("dn", product="ETH")
    engine.kv.pop(KEY)
    engine.venue.pos = {2: 0.01}
    ok, _msg = _start(engine, "grid", "BTC")
    assert ok is False
    assert engine.sessions[1]["status"] == "running"


@pytest.mark.parametrize("strategy,product", [("mid", "ETH"), ("grid", "ETH")])
def test_start_is_refused_while_another_run_is_live(engine, strategy, product):
    engine.run_state("grid")
    engine.venue.orders = [{"product_id": 2, "digest": "0xgrid_buy"}]
    before = engine.state()

    ok, msg = _start(engine, strategy, product)

    assert ok is False
    assert "Stop" in msg and "GRID" in msg and "BTC" in msg
    assert engine.state() == before
    assert engine.sessions[1]["status"] == "running" and len(engine.sessions) == 1
    assert engine.cycles == []


def test_unreadable_run_state_refuses_instead_of_overwriting(engine):
    def _boom(_key):
        raise RuntimeError("db down")

    engine.mp.setattr(engine.br, "get_bot_state_raw", _boom)
    ok, msg = _start(engine)
    assert ok is False and "try again" in msg.lower()
    assert engine.sessions == {} and engine.kv == {}


def test_a_stopped_run_does_not_block_a_new_one(engine):
    engine.run_state("grid", session_status="stopped")
    engine.kv[KEY] = json.dumps({**engine.state(), "running": False})
    ok, msg = _start(engine, "mid", "ETH")
    assert ok is True, msg
    assert engine.state()["product"] == "ETH" and engine.state()["running"] is True


def test_start_does_not_supersede_a_live_copy_mirror(engine):
    engine.sessions[7] = {"id": 7, "strategy": "copy", "status": "running", "product_name": "trader"}
    engine.sessions[8] = {"id": 8, "strategy": "grid", "status": "running", "product_name": "BTC"}
    ok, msg = _start(engine)
    assert ok is True, msg
    assert engine.sessions[7]["status"] == "running"
    assert engine.sessions[8]["stop_reason"] == "superseded_by_new_strategy"


def test_two_quick_start_taps_start_one_run(engine):
    entered, release = threading.Event(), threading.Event()

    def _slow_preflight(*_a, **_k):
        entered.set()
        release.wait(5)
        return True, ""

    engine.mp.setattr(engine.br, "run_strategy_start_preflight", _slow_preflight)
    results = []
    first = threading.Thread(target=lambda: results.append(_start(engine, "grid", "BTC")))
    first.start()
    assert entered.wait(5)
    engine.mp.setattr(engine.br, "run_strategy_start_preflight", lambda *a, **k: (True, ""))
    second = _start(engine, "mid", "ETH")
    release.set()
    first.join(10)
    assert results[0][0] is True
    assert second[0] is False and "already" in second[1].lower()
    assert len(engine.sessions) == 1 and engine.state()["strategy"] == "grid"
