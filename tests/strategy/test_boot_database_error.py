"""bootshutdownwindow-02: a database error during the boot stand-down must not
leave a run from the previous process live in this one."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import KEY, NET, UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def old_run(rig):  # noqa: F811
    """A grid the PREVIOUS process was running, deep in loss, position open."""
    rig.run_state("grid", boot_id="previous-process")
    rig.venue.pos = {2: 0.01, 4: 2.0}
    rig.venue.orders = [{"product_id": 2, "digest": "0xgrid"}]
    rig.pnl(-50.0)
    rig.mp.setattr(rig.br, "_BOOT_RETRY_DELAYS", (0.0, 0.0), raising=False)
    rig.mp.setattr(rig.br, "_BOOT_RETRY_SECONDS", 0.02, raising=False)
    rig.mp.setattr("src.nadobro.trading.engine_persistence.terminate_engine_executors", lambda _c: None)
    rig.mp.setattr("src.nadobro.trading.engine_persistence.clear_controller_progress", lambda _c: None)
    return rig


def _fail(rig, name, times):  # noqa: F811
    real, left = getattr(rig.br, name), [times]

    def _flaky(*a, **k):
        if left[0] > 0:
            left[0] -= 1
            raise RuntimeError("server closed the connection unexpectedly")
        return real(*a, **k)
    rig.mp.setattr(rig.br, name, _flaky)


def _stood_down(rig):  # noqa: F811
    return (
        rig.state()["running"] is False
        and rig.sessions[1]["stop_reason"] == "redeploy_stand_down"
        and rig.venue.closes == [] and rig.venue.orders == []
        and len([n for n in rig.notes if "stopped by a restart" in n]) == 1
    )


@pytest.mark.parametrize("name", ["query_all", "execute_returning"])
def test_one_failed_statement_is_retried(old_run, name):
    _fail(old_run, name, 1)
    assert asyncio.run(old_run.br.boot_stand_down_strategies()) == 1
    assert _stood_down(old_run)


@pytest.mark.parametrize("name", ["query_all", "execute_returning"])
def test_a_longer_outage_is_finished_in_the_background(old_run, name):
    _fail(old_run, name, 5)

    async def _go():
        await old_run.br.boot_stand_down_strategies()
        for _ in range(100):
            if old_run.state()["running"] is False and old_run.notes:
                break
            await asyncio.sleep(0.02)
    asyncio.run(_go())
    assert _stood_down(old_run)


@pytest.mark.parametrize("payload", [{"safety_only": True}, {"nudge": True}, {}])
def test_a_run_from_an_older_process_is_never_traded_or_closed(old_run, payload):
    """The safety poll and fill nudges read the row directly."""
    async def _engine(*_a, **_k):
        raise AssertionError("the old run traded after a restart")
    old_run.mp.setattr(old_run.er, "run_engine_cycle", _engine)
    asyncio.run(old_run.job(**payload))
    assert _stood_down(old_run)


def test_a_row_written_before_this_release_counts_as_old(old_run):
    old_run.run_state("grid", boot_id=None)
    asyncio.run(old_run.job(safety_only=True))
    assert _stood_down(old_run)


def test_the_stand_down_leaves_a_run_started_in_this_process_alone(old_run):
    """Telegram is already answering while boot works through the old rows."""
    old_run.run_state("grid", boot_id=old_run.br.BOOT_ID)
    assert asyncio.run(old_run.br.boot_stand_down_strategies()) == 0
    assert old_run.state()["running"] is True and old_run.notes == []


def test_with_the_stand_down_switched_off_old_runs_keep_working(old_run):
    old_run.mp.setenv("NADO_BOOT_STAND_DOWN_STRATEGIES", "false")
    old_run.pnl(-50.0)
    asyncio.run(old_run.job(safety_only=True))
    assert any("SL hit" in n for n in old_run.notes)


def test_a_started_run_belongs_to_this_process(rig):  # noqa: F811
    rig.mp.setattr(rig.br, "_ensure_task", lambda *_a: None)
    rig.mp.setattr(rig.er, "engine_v2_enabled", lambda: False)
    ok, msg = rig.br.start_user_bot(UID, strategy="grid", product="BTC", leverage=3, slippage_pct=1.0)
    assert ok, msg
    assert rig.state()["boot_id"] == rig.br.BOOT_ID
