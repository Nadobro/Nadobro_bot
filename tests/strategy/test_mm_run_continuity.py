"""What a Mid / Volume / Delta Neutral run keeps, and what it picks up, from one
engine cycle to the next: rebuilds, live setting edits and order-size caps."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.controllers.controller_base import ControllerState
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.types import TradeType
from tests.engine._mock_nado import MockNadoAdapter

UID, NET, PAIR = 7, "mainnet", "BTC-PERP"


@pytest.fixture
def engine(monkeypatch):
    """The real engine cycle and controllers on a mock venue and one shared hold."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br
    from src.nadobro.strategy import engine_runtime as er
    from src.nadobro.trading import engine_persistence as ep

    p = monkeypatch.setattr
    hold = InventoryRepository()
    adapter = MockNadoAdapter(mid=Decimal(100), auto_fill_market=False)
    p(er, "RUNTIME", er.EngineRuntime())
    p(er, "_remote_active", lambda *_a: False)
    p(er, "_persist_dn_progress", lambda *_a, **_k: None)
    p(er, "build_product_meta_from_catalog", lambda _c: {})
    p(er, "build_adapter", lambda *_a, **_k: adapter)
    p(er, "_materialize_dn_leg_meta", lambda *_a: None)
    p(ep, "DbInventoryRepository", lambda: hold)
    p(ep, "resolve_running_session_id", lambda *_a: None)
    p(ep, "terminate_engine_executors", lambda *_a: None)
    p(ep, "clear_controller_progress", lambda *_a: None)
    p(ep, "get_controller_progress", lambda *_a: {})
    p(ep.DbKillSwitchStore, "is_engaged", lambda _self: False)
    p(br, "is_run_live", lambda *_a: True)

    async def _overlay(*_a, **_k):
        return None

    p(er, "_maybe_apply_overlay", _overlay)

    class _Rig:
        pass

    rig = _Rig()
    rig.er, rig.hold, rig.adapter, rig.patch = er, hold, adapter, p
    rig.controller = lambda s: er.RUNTIME._controllers[(UID, NET, s)]

    async def cycle(state):
        # What the scheduled cycle does around the engine.
        res = await er._run_engine_cycle_locked(UID, NET, state, None, 100.0, PAIR, 2)
        state["runs"] = int(state.get("runs") or 0) + 1
        return res

    rig.cycle = cycle
    return rig


def _mid(**over):
    return {"strategy": "mid", "runs": 0, "leverage": 1, "notional_usd": 100.0,
            "cycle_notional_usd": 100.0, "spread_bp": 10.0, "levels": 1, **over}


# -- mmengine-mid-rebuild-resets-exposure ----------------------------------------

def _long(rig, base):
    rig.hold.apply_fill(UID, PAIR, rig.controller("mid").id, TradeType.BUY, base, base * 100)


def test_a_rebuilt_mid_still_knows_the_position_this_run_holds(engine):
    async def go():
        state = _mid()
        await engine.cycle(state)
        await engine.cycle(state)
        c = engine.controller("mid")
        _long(engine, Decimal(1))                     # $100 = one full deployment long
        c.state = ControllerState.FAILED              # the venue errored past its retries
        await engine.cycle(state)                     # rebuilds
        await engine.cycle(state)
        rebuilt = engine.controller("mid")
        assert rebuilt is not c
        assert rebuilt._base_value(Decimal(100)) == Decimal(100)
        bids = [o for o in engine.adapter._orders.values()
                if o.side is TradeType.BUY and not o.state.is_terminal]
        assert bids == [], "a rebuilt Mid bought again on top of a full position"
    asyncio.run(go())


def test_a_new_mid_run_never_inherits_the_last_runs_position(engine):
    async def go():
        state = _mid()
        await engine.cycle(state)
        _long(engine, Decimal(1))
        await engine.er.RUNTIME.stop(UID, NET, "mid")
        await engine.cycle(_mid())
        assert engine.controller("mid")._base_value(Decimal(100)) == 0
    asyncio.run(go())


# -- mmengine-mid-aggressive-over-cap --------------------------------------------

def test_aggressive_mid_deploys_the_users_size_and_is_not_refused(engine):
    """Aggressive asks for 1.25x per side, over the risk cap of one deployment. With
    no overlay signal nothing brought it back, so every order was refused."""
    async def go():
        state = _mid(mid_execution_mode="aggressive", leverage=5)
        await engine.cycle(state)
        await engine.cycle(state)
        live = [o for o in engine.adapter._orders.values() if not o.state.is_terminal]
        assert sorted(o.side.name for o in live) == ["BUY", "SELL"]
        assert all(o.amount_base * o.price <= Decimal("500.0001") for o in live)
    asyncio.run(go())


# -- mmengine-mid-fee-floor-lost -------------------------------------------------

def test_a_live_edit_keeps_the_fee_floor_of_the_spread_profile(engine):
    async def go():
        state = _mid(spread_bp=1.0, mid_objective="spread")
        await engine.cycle(state)
        await engine.cycle(state)
        c = engine.controller("mid")
        assert c.profile == "spread"
        floor = c.spread_floor_half_pct
        assert floor > engine.er._dec(c.configs["spread_floor_half_pct"])
        state["directional_bias"] = 0.2               # any edit re-applies the config
        await engine.cycle(state)
        assert engine.controller("mid") is c
        assert c.spread_floor_half_pct == floor
        assert min(c.spread_bid_pct, c.spread_ask_pct) >= floor
    asyncio.run(go())
