"""unknownoutcomesiblings-14: a stopped run's venue stop that the venue did not
confirm cancelled stays recorded, and Stop / the network switch retry it."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.strategy import bot_runtime, pending_cleanup

STOP = {"product_id": 2, "is_long": True, "stop_price": 90.0, "size": 0.01, "placed_ts": 1.0, "digests": ["0xstop"]}


_real_sweeps = (bot_runtime._sweep_bot_trigger_orders_sync, bot_runtime._sweep_session_triggers_async)


@pytest.fixture
def armed(rig, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    # The rig fakes both sweeps; this file is about the real ones.
    rig.mp.setattr(rig.br, "_sweep_bot_trigger_orders_sync", _real_sweeps[0])
    rig.mp.setattr(rig.br, "_sweep_session_triggers_async", _real_sweeps[1])
    rig.armed, rig.deny = ["0xstop"], True

    async def _list(*, product_ids=None, **_k):
        return [{"order": {"digest": d}, "status": "waiting_price"} for d in rig.armed]

    async def _cancel(*, product_id, digests):
        if rig.deny:
            return {"success": False, "error": "Rate limited"}
        rig.armed = [d for d in rig.armed if d not in digests]
        return {"success": True}

    rig.venue.get_trigger_orders, rig.venue.cancel_trigger_orders = _list, _cancel
    # As in production: the rail tags its stop as this session's when it places it.
    rig.mp.setattr("src.nadobro.models.database.get_bot_linked_digests",
                   lambda _net, ds, **_k: {d for d in ds if d == "0xstop"})
    rig.mp.setattr("src.nadobro.strategy.venue_stop._load_rail_stops",
                   lambda _net, ds: {d for d in ds if d == "0xstop"})
    rig.venue.pos = {2: 0.01}
    return rig


def _stop(armed, how):
    if how == "stop_loss":
        armed.pnl(-40.0)
        asyncio.run(armed.job(safety_only=True))
    else:
        armed.br.stop_user_bot(UID)


@pytest.mark.parametrize("how", ["stop_loss", "tapped"])
def test_an_unconfirmed_cancel_is_retried_by_digest(armed, how):
    armed.run_state("grid", _venue_stop=STOP)
    _stop(armed, how)
    assert armed.venue.pos == {}, "the close itself worked"
    (_key, entry), = pending_cleanup.list_entries(UID, NET)
    assert entry["status"] == "failed" and entry["stale_stop"]["digests"] == ["0xstop"]

    armed.deny = False
    assert armed.br.retry_pending_cleanups(UID, NET)[0]["ok"] is True
    assert armed.armed == [] and pending_cleanup.list_entries(UID, NET) == []


def test_a_retry_keeps_the_stop_of_a_position_that_may_be_open(armed):
    """The close failed: the stop is the only protection left."""
    armed.run_state("grid", _venue_stop=STOP)
    armed.mp.setattr("src.nadobro.strategy.strategy_lifecycle.close_all_positions",
                     lambda *_a, **_k: {"success": False, "error": "denied"})
    armed.deny = False
    _stop(armed, "tapped")
    assert armed.venue.pos == {2: 0.01}
    armed.br.retry_pending_cleanups(UID, NET)
    assert armed.armed == ["0xstop"]


def test_a_retry_after_a_crash_mid_stop_keeps_the_stop_too(armed):
    """The record was begun and never finished: nobody knows whether the close landed."""
    pending_cleanup.begin(UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": 7,
                                     "_venue_stop": STOP}, "stopped")
    armed.deny = False
    armed.br.retry_pending_cleanups(UID, NET)
    assert armed.armed == ["0xstop"]
