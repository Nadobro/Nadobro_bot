"""A Market Maker start runs what its review showed, reads the account itself, and leaves
what it read for the screens."""
import asyncio
from dataclasses import replace

import pytest

from _life_rig import KEY, NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.strategy.market_maker import FROM_RECORD, MarketMaker, engine_settings

RECORD = MarketMaker(coin="BTC", mode="grid", margin=200, leverage=4, stop_pct=5, minutes=45)


@pytest.fixture
def start(rig, monkeypatch):  # noqa: F811
    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_started"}

    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    monkeypatch.setattr(rig.er, "run_engine_cycle", _cycle)
    rig.settings.update(engine_settings(RECORD))
    rig.br._last_start_facts.clear()
    return lambda record=RECORD, network=NET: rig.br.start_market_maker(UID, network, record)


@pytest.mark.parametrize("mode", ["grid", "mid", "rgrid", "dgrid"])
def test_the_run_has_the_numbers_of_the_record(rig, start, mode):  # noqa: F811
    record = replace(RECORD, mode=mode)
    rig.settings.clear()
    rig.settings.update(engine_settings(record))
    ok, msg = start(record)
    assert ok, msg
    state = rig.state()
    assert (state["strategy"], state["product"], state["run_margin_usd"]) == (mode, "BTC", 200)
    assert state["leverage"] == 4 and state["mm_run_duration_minutes"] == 45 and state[FROM_RECORD]


@pytest.mark.parametrize("record,network", [(replace(RECORD, margin=201), NET), (RECORD, "testnet")])
def test_a_review_that_is_no_longer_true_starts_nothing(rig, start, record, network):  # noqa: F811
    assert start(record, network) == (False, rig.br.SETUP_CHANGED)
    assert KEY not in rig.kv and not rig.sessions


def test_a_leverage_above_the_market_runs_at_the_markets(rig, start, monkeypatch):  # noqa: F811
    from src.nadobro import config

    for module in (rig.br, config):
        monkeypatch.setattr(module, "get_product_max_leverage", lambda *a, **k: 20)
    record = replace(RECORD, leverage=40)
    rig.settings.update(engine_settings(record))
    ok, msg = start(record)
    assert ok, msg
    state = rig.state()
    assert state["leverage"] == 20 and rig.er._effective_leverage(state) == 20


def test_a_second_tap_starts_nothing(rig, start):  # noqa: F811
    assert start()[0] and not start()[0]
    assert len(rig.sessions) == 1


def test_the_start_reads_the_account_itself_and_the_screens_see_what_it_read(rig, start):  # noqa: F811
    br = rig.br
    assert br.last_start_facts(UID, NET, "BTC") is None
    assert br.read_start_facts(UID, NET, "BTC").position == 0
    rig.venue.pos = {2: -0.5}       # opened after the review was drawn
    ok, msg = start()
    assert not ok and "0.500000" in msg and not rig.sessions
    assert br.last_start_facts(UID, NET, "BTC-PERP").position == -0.5
    assert br.last_start_facts(UID, NET, "ETH") is None


def test_an_account_that_cannot_be_read_starts_nothing(rig, start):  # noqa: F811
    rig.venue.positions_error = RuntimeError("throttled")
    ok, msg = start()
    assert not ok and "Could not read" in msg and not rig.sessions
    assert rig.br.last_start_facts(UID, NET, "BTC").position is None


def test_a_broken_volume_read_does_not_lose_the_time_limit(rig, start, monkeypatch):  # noqa: F811
    def _down(*_a, **_k):
        raise RuntimeError("no volume")
    monkeypatch.setattr(rig.br, "_best_effort_pair_24h_volume_usd", _down)
    assert start()[0] and rig.state()["mm_run_duration_minutes"] == 45


@pytest.mark.parametrize("mode", ["grid", "rgrid"])
def test_the_time_limit_closes_and_stops_a_run_started_from_the_record(rig, start, mode):  # noqa: F811
    record = replace(RECORD, mode=mode)
    rig.settings.clear()
    rig.settings.update(engine_settings(record))
    assert start(record)[0]
    rig.run_state(mode, started_at="2026-01-01T00:00:00+00:00", mm_run_duration_minutes=45)
    rig.venue.pos = {2: 0.01}
    asyncio.run(rig.job(strategy=mode, safety_only=True))
    assert rig.venue.pos == {} and rig.sessions[1]["stop_reason"] == "duration_reached"


@pytest.mark.parametrize("state,stopping,want", [
    ({}, False, None),
    ({"running": False, "strategy": "grid", "product": "BTC-PERP"}, False, None),
    ({"running": True, "strategy": "vol", "product": "BTC-PERP"}, False, ("vol", "BTC", False)),
    ({"running": False, "strategy": "grid", "product": "ETH"}, True, ("grid", "ETH", True)),
])
def test_what_keeps_a_new_run_from_starting(monkeypatch, state, stopping, want):
    from src.nadobro.strategy import bot_runtime as br

    monkeypatch.setattr(br, "_load_state", lambda *_a: state)
    monkeypatch.setattr(br, "is_stop_in_progress", lambda *_a: stopping)
    found = br.run_in_the_way(1, "mainnet")
    assert (found and (found["strategy"], found["product"], found["stopping"])) == want


def test_an_unread_run_state_is_not_taken_for_nothing_running(monkeypatch):
    from src.nadobro.strategy import bot_runtime as br

    def down(*_a):
        raise RuntimeError("no database")

    monkeypatch.setattr(br, "_load_state", down)
    with pytest.raises(RuntimeError):
        br.run_in_the_way(1, "mainnet")
