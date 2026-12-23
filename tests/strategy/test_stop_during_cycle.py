"""lifecycle-stop-undone-by-inflight-cycle: a Stop that lands inside a cycle is
final. The cycle may not bring the run back, re-hedge, or touch a newer run."""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from _life_rig import KEY, NET, UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def cycle(rig):  # noqa: F811
    """Run one trading cycle during which ``during`` (sync, in a worker thread
    like the real Stop button) happens."""
    rig.cleanups = []
    rig.mp.setattr(rig.br, "_session_fee_truth_summary", lambda _s: "")

    def _run(during, *, strategy="mid", then=lambda: None):
        async def _engine(*_a, **_k):
            await asyncio.to_thread(during)
            then()
            return {"success": True, "action": "engine_ticked", "grid_metrics": {"grid_mode": "x"}}

        rig.mp.setattr(rig.er, "run_engine_cycle", _engine)
        asyncio.run(rig.job(strategy=strategy))

    return _run


def _stop(rig):  # noqa: F811
    ok, msg = rig.br.stop_user_bot(UID)
    assert ok, msg


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid", "dn"])
def test_a_stop_inside_a_cycle_stays_stopped(rig, cycle, strategy):  # noqa: F811
    rig.run_state(strategy)
    rig.venue.pos = {2: 0.01, 4: 3.0}
    if strategy == "dn":
        rig.mp.setattr(rig.br, "cleanup_strategy_positions", lambda *_a: {"success": True})
    cycle(lambda: _stop(rig), strategy=strategy)
    assert rig.state()["running"] is False, "the in-flight cycle brought the run back"
    assert rig.sessions[1]["stop_reason"] == "user_stop"
    assert rig.venue.pos.get(4) == 3.0
    assert not [n for n in rig.notes if "already closed" in n]


def test_orders_the_tick_places_after_the_stop_are_cancelled(rig, cycle):  # noqa: F811
    rig.run_state("mid")
    late = {"product_id": 2, "digest": "0xlate"}
    other = {"product_id": 4, "digest": "0xmanual_eth"}
    cycle(lambda: _stop(rig), then=lambda: rig.venue.orders.extend([late, other]))
    assert [o["digest"] for o in rig.venue.orders] == ["0xmanual_eth"]


def test_a_late_order_that_cannot_be_cancelled_stays_recorded(rig, cycle, pending_cleanup_store):  # noqa: F811
    rig.run_state("mid")

    def _late():
        rig.venue.orders.append({"product_id": 2, "digest": "0xlate"})
        rig.venue.cancel_order = lambda *_a, **_k: {"success": False, "error": "rate limited"}

    cycle(lambda: _stop(rig), then=_late)
    assert len(pending_cleanup_store.scan("strategy_cleanup:")) == 1
    assert any("could not be confirmed" in n for n in rig.notes)


def test_a_position_found_after_the_stop_is_reported_not_closed(rig, cycle):  # noqa: F811
    """It may be the user's own trade opened right after Stop."""
    rig.run_state("mid")
    cycle(lambda: _stop(rig), then=lambda: rig.venue.pos.update({2: 0.02}))
    assert rig.venue.pos == {2: 0.02}
    assert any("position" in n for n in rig.notes)


def test_a_position_that_cannot_be_read_after_the_stop_is_not_flat(rig, cycle, pending_cleanup_store):  # noqa: F811
    rig.run_state("mid")

    def _late():
        rig.venue.pos.update({2: 0.02})
        rig.venue.positions_error = RuntimeError("denied")

    cycle(lambda: _stop(rig), then=_late)
    entry, = pending_cleanup_store.scan("strategy_cleanup:")
    assert entry[1]["flatten_unconfirmed"] is True
    assert any("could not be confirmed" in n for n in rig.notes), rig.notes


def test_the_rail_does_not_stop_a_run_the_user_already_stopped(rig, cycle):  # noqa: F811
    rig.run_state("mid")
    rig.venue.pos = {2: 0.01}
    rig.pnl(-50.0)
    cycle(lambda: _stop(rig))
    assert rig.sessions[1]["stop_reason"] == "user_stop"
    assert len(rig.venue.closes) == 1 and not [n for n in rig.notes if "SL hit" in n]


@pytest.mark.parametrize("pnl", [0.0, -50.0])
def test_an_old_cycle_never_touches_the_run_started_after_it(rig, cycle, pnl):  # noqa: F811
    rig.run_state("mid")
    rig.pnl(pnl)
    new_run = {"running": True, "strategy": "mid", "product": "BTC", "strategy_session_id": 2}

    def _stop_and_start_again():
        _stop(rig)
        rig.sessions[2] = {"id": 2, "strategy": "mid", "status": "running", "product_id": 2}
        rig.kv[KEY] = json.dumps(new_run)
        rig.venue.orders = [{"product_id": 2, "digest": "0xnew_run"}]
        rig.venue.pos = {2: 0.03}

    cycle(_stop_and_start_again)
    assert {k: rig.state().get(k) for k in new_run} == new_run
    assert rig.sessions[2]["status"] == "running"
    assert [o["digest"] for o in rig.venue.orders] == ["0xnew_run"] and rig.venue.pos == {2: 0.03}


def test_a_failing_cycle_does_not_bring_a_stopped_run_back(rig):  # noqa: F811
    rig.run_state("mid")
    rig.mp.setattr(rig.br, "_session_fee_truth_summary", lambda _s: "")

    async def _engine(*_a, **_k):
        await asyncio.to_thread(_stop, rig)
        raise RuntimeError("boom")

    rig.mp.setattr(rig.er, "run_engine_cycle", _engine)
    asyncio.run(rig.job(strategy="mid"))
    assert rig.state()["running"] is False


def test_a_controller_is_never_built_for_a_stopped_run(rig):  # noqa: F811
    """The Delta Neutral re-hedge: the cycle passed its checks, then Stop ran."""
    from src.nadobro.trading import engine_persistence as ep

    state = rig.run_state("dn", fixed_margin_usd=150.0, leverage=1)
    rig.kv[KEY] = json.dumps({**state, "running": False})
    built = []

    async def _start(*a, **_k):
        built.append(a)
        raise AssertionError("a new hedge was opened after Stop")

    p = rig.mp.setattr
    p(ep, "resolve_running_session_id", lambda *_a: None)
    p(rig.er, "_remote_active", lambda *_a: False)
    p(rig.er, "build_product_meta_from_catalog", lambda _c: {})
    p(rig.er, "_materialize_dn_leg_meta", lambda *_a: None)
    p(rig.er.RUNTIME, "start", _start)
    res = asyncio.run(rig.er.run_engine_cycle(UID, NET, state, rig.venue, 100.0, "BTC", 2))
    assert built == [] and res["success"] is True


@pytest.mark.skipif(not os.environ.get("NADO_TEST_DATABASE_URL"), reason="needs the local test database")
def test_the_conditional_save_against_postgres():
    from src.nadobro.db import execute, init_db
    from src.nadobro.strategy import bot_runtime as br

    init_db()
    uid = 990042
    live = {"running": True, "strategy_session_id": 7, "runs": 1}
    try:
        br._save_state(uid, NET, live)
        assert br._save_state_if_live(uid, NET, {**live, "runs": 2}) is True
        assert br._load_state(uid, NET)["runs"] == 2
        assert br._save_state_if_live(uid, NET, {**live, "strategy_session_id": 8}) is False
        br._save_state(uid, NET, {**live, "running": False})
        assert br._save_state_if_live(uid, NET, live) is False
        assert br._load_state(uid, NET)["running"] is False
        # One non-finite metric must not make every later save of the run fail.
        br._save_state(uid, NET, {**live, "last_mid": float("nan")})
        assert br._save_state_if_live(uid, NET, {**live, "m": {"x": [float("inf"), 1.5]}}) is True
        assert br._save_state_if_live(uid, NET, live) is True
        br._save_state(uid, NET, {"running": True})
        assert br._save_state_if_live(uid, NET, {"running": True, "runs": 3}) is True
    finally:
        execute("DELETE FROM bot_state WHERE key = %s", (br._state_key(uid, NET),))


@pytest.mark.skipif(not os.environ.get("NADO_TEST_DATABASE_URL"), reason="needs the local test database")
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_row_stored_before_values_were_cleaned_can_still_be_saved(bad):
    """json.dumps wrote NaN and Infinity as bare words; Postgres refuses to read them,
    so the run could not be saved, nor stood down on boot."""
    from src.nadobro.db import execute, init_db
    from src.nadobro.strategy import bot_runtime as br

    init_db()
    uid = 990043
    key = br._state_key(uid, NET)
    live = {"running": True, "strategy_session_id": 7, "note": "NaN"}

    def _old_row(**over):
        execute("INSERT INTO bot_state (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET "
                "value = EXCLUDED.value", (key, json.dumps({**live, "deep": {"x": [bad]}, **over})))

    try:
        _old_row()
        assert br._save_state_if_live(uid, NET, {**live, "runs": 2}) is True
        assert br._load_state(uid, NET)["runs"] == 2
        for over in ({"running": False}, {"strategy_session_id": 8}):
            _old_row(**over)
            assert br._save_state_if_live(uid, NET, {**live, "runs": 3}) is False
            stored = br._load_state(uid, NET)
            assert stored["runs"] == 0 and stored["note"] == "NaN"
            assert {k: stored[k] for k in over} == over
    finally:
        execute("DELETE FROM bot_state WHERE key = %s", (key,))


def test_the_first_cycle_of_a_start_finds_its_run_live(rig):  # noqa: F811
    """The build check reads the stored row, so Start must have saved it (with its
    session id) before the kickoff - or a start would silently place nothing."""
    live = []

    async def _engine(uid, net, state, *_a, **_k):
        live.append(rig.br.is_run_live(uid, net, state))
        return {"success": True, "action": "engine_ticked"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _engine)
    rig.mp.setattr(rig.er, "engine_v2_enabled", lambda: True)
    rig.mp.setattr(rig.br, "_ensure_task", lambda *_a: None)

    async def _go():
        rig.mp.setattr(rig.br, "_runtime_loop", asyncio.get_running_loop())
        return await asyncio.to_thread(
            rig.br.start_user_bot, UID, strategy="mid", product="BTC", leverage=3, slippage_pct=1.0)
    ok, msg = asyncio.run(_go())
    assert ok, msg
    assert live and all(live)
