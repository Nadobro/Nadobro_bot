"""Handover (a): the exchange refuses every trigger order on an isolated-margin-only
market (nado_client._isolated_trigger_refusal). A Reverse Grid is made of them, so it
started, armed nothing and sat there; D-Grid did the same in its trend phase."""
from __future__ import annotations

from decimal import Decimal

import pytest

from src.nadobro.venue import product_catalog
from _life_rig import UID, rig  # noqa: F401 - rig is a fixture


@pytest.fixture
def start(rig):  # noqa: F811
    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_started"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
    rig.mp.setattr(product_catalog, "is_product_isolated_only", lambda *_a, **_k: True)
    rig.mp.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    return lambda strategy: rig.br.start_user_bot(UID, strategy, "BTC", leverage=5)


def test_the_reverse_grid_refuses_an_isolated_only_market(rig, start):  # noqa: F811
    ok, msg = start("rgrid")
    assert ok is False and "isolated margin" in msg and "BTC-PERP" in msg
    assert rig.sessions == {} and rig.kv == {}


def test_dgrid_starts_there_without_its_trend_phase_and_says_so(rig, start):  # noqa: F811
    ok, msg = start("dgrid")
    assert ok, msg
    assert "trend phase is off" in msg
    state = rig.br._load_state(UID, "mainnet")
    # Every cycle maps from the run's state, so it holds on each of them and after a
    # rebuild, whatever the user has the switch set to meanwhile.
    for switch in (None, 0, 1):
        cfg = rig.er.map_strategy_config(
            "dgrid", {**state, "dgrid_trend_follow": switch}, Decimal("100"), product="BTC")
        assert cfg["dgrid_trend_follow"] is False


def test_other_markets_and_the_older_trend_follower_are_unchanged(rig, start):  # noqa: F811
    rig.mp.setenv("NADO_REVGRID_TRIGGER_ENABLED", "0")
    ok, msg = start("rgrid")
    assert ok, msg


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid"])
def test_a_cross_margin_market_starts_as_before(rig, start, strategy):  # noqa: F811
    rig.mp.setattr(product_catalog, "is_product_isolated_only", lambda *_a, **_k: False)
    ok, msg = start(strategy)
    assert ok and "trend phase is off" not in msg
    cfg = rig.er.map_strategy_config(
        "dgrid", dict(rig.br._load_state(UID, "mainnet")), Decimal("100"), product="BTC")
    assert cfg["dgrid_trend_follow"] is True


def test_the_dgrid_card_does_not_promise_the_trend_phase(monkeypatch):
    from src.nadobro.handlers import strategy_handler as sh

    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    conf = {"notional_usd": 100.0, "levels": 4, "product": "BTC", "dgrid_trend_follow": 1}
    for isolated in (True, False):
        monkeypatch.setattr(product_catalog, "is_product_isolated_only", lambda *_a, _i=isolated, **_k: _i)
        text = sh._strategy_config_section_text("dgrid", conf, "mainnet", "setup").replace("\\", "")
        assert ("Auto-switch" not in text) is isolated, text
        assert ("isolated margin" in text) is isolated, text
