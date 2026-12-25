"""What a Mid / Volume / Delta Neutral run keeps, and what it picks up, from one
engine cycle to the next: rebuilds, live setting edits and order-size caps."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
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
    # Like the stored inventory a live run uses, which does not say when it changed.
    p(hold, "get", lambda *a, _get=hold.get: replace(_get(*a), updated_at=0.0))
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


# -- config-vol-dn-midrun-edits-ignored ------------------------------------------

def _vol(**over):
    return {"strategy": "vol", "runs": 0, "leverage": 1, "session_margin_usd": 100.0,
            "target_volume_usd": 10_000.0, "sl_pct": 5.0, **over}


def test_a_volume_run_takes_a_tighter_target_and_stop_at_once(engine):
    async def go():
        state = _vol()
        await engine.cycle(state)
        c = engine.controller("vol")
        assert (c.target_volume_usd, c.session_loss_limit_usd) == (10_000, 5)
        state.update(target_volume_usd=2_000.0, sl_pct=2.0)      # the user's edit, merged
        await engine.cycle(state)
        assert engine.controller("vol") is c
        assert (c.target_volume_usd, c.session_loss_limit_usd) == (2_000, 2)
        # Back up again: the target no further than what the run was started with.
        state.update(target_volume_usd=20_000.0, sl_pct=5.0)
        await engine.cycle(state)
        assert (c.target_volume_usd, c.session_loss_limit_usd) == (10_000, 5)
    asyncio.run(go())


@pytest.mark.parametrize("rebuild", [False, True])
def test_a_volume_run_never_exceeds_the_terms_the_user_agreed_to(engine, rebuild):
    """The start card quotes fees for a margin and a volume target. A larger target waits
    for the next run, a rebuild included, and /status shows what runs. The stop loss is
    the user's at any time: raised or lowered, the live run follows (owner rule)."""
    async def go():
        state = _vol()
        await engine.cycle(state)
        state.update(target_volume_usd=100_000.0, sl_pct=10.0)
        if rebuild:
            await engine.er.RUNTIME.stop(UID, NET, "vol")
        await engine.cycle(state)
        c = engine.controller("vol")
        assert (c.target_volume_usd, c.session_loss_limit_usd) == (10_000, 10)
        assert (state["target_volume_usd"], state["sl_pct"]) == (10_000, 10)
        state["sl_pct"] = 3.0
        await engine.cycle(state)
        assert c.session_loss_limit_usd == 3
    asyncio.run(go())


@pytest.mark.parametrize("result, reason", [("-8", "session_loss_limit"), ("40", "take_profit")])
def test_a_volume_run_follows_a_raise_and_a_cut_of_stop_and_target(engine, result, reason):
    """$200 run: the live controller is held to the user's latest two numbers, in dollars
    of the margin it started with, and ends on them."""
    async def go():
        state = _vol(session_margin_usd=200.0, tp_pct=50.0)
        await engine.cycle(state)
        c = engine.controller("vol")
        assert (c.session_loss_limit_usd, c.profit_target_usd) == (10, 100)
        for sl, tp, pnl in ((10.0, 80.0, -15), (10.0, 80.0, 120), (20.0, 200.0, 399), (5.0, 0.0, 5_000)):
            state.update(sl_pct=sl, tp_pct=tp)
            c.session_realized_pnl_usd = Decimal(pnl)
            await engine.cycle(state)
            assert (c.session_loss_limit_usd, c.profit_target_usd) == (2 * sl, 2 * tp)
            assert engine.controller("vol") is c and not c._emergency_exit_reason
        state.update(sl_pct=4.0, tp_pct=20.0)
        c.session_realized_pnl_usd = Decimal(result)
        await engine.cycle(state)
        assert c.completed and c.stop_reason == reason
    asyncio.run(go())


def _dn(**over):
    return {"strategy": "dn", "runs": 0, "leverage": 1, "fixed_margin_usd": 100.0,
            "dn_hold_seconds": 21_600, "dn_cycles": 3, **over}


def test_a_delta_neutral_edit_reaches_the_running_hedge_but_never_its_size(engine):
    engine.adapter.auto_fill_market = True

    async def go():
        state = _dn()
        await engine.cycle(state)
        c = engine.controller("dn")
        assert c.phase.value == "HOLDING" and c.hold_seconds == 21_600
        placed = len(engine.adapter.placed)
        state.update(dn_hold_seconds=3_600, dn_cycles=2, dn_cycle_gap_seconds=90,
                     dn_max_drift_pct=2.0, fixed_margin_usd=500.0)
        await engine.cycle(state)
        assert engine.controller("dn") is c
        assert (c.hold_seconds, c.total_cycles, c.cycle_gap_seconds) == (3_600, 2, 90)
        assert c.max_drift_pct == Decimal("0.02") and c.min_hold_seconds == 3_600
        assert c.leg_amount_quote == 100 and len(engine.adapter.placed) == placed
        c.opened_at -= 3_601                                     # the NEW hold has passed
        await engine.cycle(state)
        assert c.phase.value != "HOLDING"
    asyncio.run(go())


def test_fewer_delta_neutral_cycles_end_the_run_instead_of_opening_another(engine):
    engine.adapter.auto_fill_market = True

    async def go():
        state = _dn()
        await engine.cycle(state)
        c = engine.controller("dn")
        c.opened_at -= 21_601
        for _ in range(3):
            await engine.cycle(state)
        assert c.phase.value == "WAITING" and c.cycles_completed == 1
        placed = len(engine.adapter.placed)
        state["dn_cycles"] = 1
        c.wait_until = 0.0
        res = await engine.cycle(state)
        assert res.get("done") is True and len(engine.adapter.placed) == placed
    asyncio.run(go())


# -- sameproductcontention-5-manual-close-desyncs-inventory ----------------------

def _resting(rig, side):
    return [o for o in rig.adapter._orders.values() if o.side is side and not o.state.is_terminal]


def _venue(rig, base, at, **over):
    """What the SL/TP rail read for this run after an engine cycle."""
    rig.er.note_run_venue_position(UID, NET, "mid", {
        "net_base": float(base), "position_synced_ts": at, "position_known": True,
        "position_estimated": False, "position_unknown": False, **over})


async def _hand_closed(rig, state):
    """Mid is long one deployment, then the user closes it by hand."""
    await rig.cycle(state)
    _long(rig, Decimal(1))
    await rig.cycle(state)
    assert _resting(rig, TradeType.SELL) and not _resting(rig, TradeType.BUY)
    return time.time() + 60


def test_mid_stops_selling_a_position_the_user_closed_by_hand(engine):
    async def go():
        state = _mid()
        t = await _hand_closed(engine, state)
        for i in range(2):                                      # two separate reads
            _venue(engine, 0, t + i)
            res = await engine.cycle(state)
        assert not _resting(engine, TradeType.SELL), "an ask that would open a real short"
        assert not _resting(engine, TradeType.BUY)
        assert res["engine_diag"]["gate_reason"] == "venue_position_changed"
        # The venue agrees again: quoting goes on.
        _venue(engine, 1, t + 5)
        res = await engine.cycle(state)
        assert _resting(engine, TradeType.SELL) and res["engine_diag"]["gate_verdict"] == "QUOTE"
    asyncio.run(go())


async def _trade_against(rig, state, own, real, cycles=10):
    """The run holds ``own`` and the account ``real``: fill whatever Mid quotes once it
    has noticed, and return the account position and the largest order it placed."""
    await rig.cycle(state)
    cid = rig.controller("mid").id
    for side, base in ((TradeType.BUY, 2 + max(own, 0)), (TradeType.SELL, 2 + max(-own, 0))):
        rig.hold.apply_fill(UID, PAIR, cid, side, Decimal(base), Decimal(base) * 100)
    t, seen, largest, res = time.time() + 60, 0, Decimal(0), {}
    for i in range(cycles):
        _venue(rig, real, t + 60 * i)
        res = await rig.cycle(state)
        rig.controller("mid")._filled_at = 0.0             # each read is newer than the fills
        if i == 0:
            continue                                       # one read alone proves nothing
        for side, sign in ((TradeType.BUY, 1), (TradeType.SELL, -1)):
            for o in _resting(rig, side):
                largest = max(largest, o.amount_base)
                rig.adapter.fill_order(o.id)
                real += sign * o.amount_base
                seen += 1
    assert res["engine_diag"]["gate_reason"] == "venue_position_changed"
    return real, seen, largest


@pytest.mark.parametrize("real", [3, -3])
def test_mid_leaves_a_position_the_user_opened_during_the_run_alone(engine, real):
    """The run is flat: the whole position is the user's, and closing it is not ours."""
    async def go():
        left, orders, _ = await _trade_against(engine, _mid(), 0, Decimal(real))
        assert (left, orders) == (real, 0)
    asyncio.run(go())


@pytest.mark.parametrize("own,real,left", [
    ("0.5", "3.5", "3"),            # the user added: only the run's own part is sold
    ("-0.5", "-3.5", "-3"),
    ("1", "0.5", "0"),              # the user closed half: never past flat
    ("0.5", "-1", "-1"),            # opposite signs: nothing reduces both
])
def test_mid_only_works_off_what_both_the_run_and_the_account_hold(engine, own, real, left):
    async def go():
        end, _, largest = await _trade_against(
            engine, _mid(levels=3), Decimal(own), Decimal(real))
        assert abs(end - Decimal(left)) < Decimal("0.01")
        assert largest <= min(abs(Decimal(own)), abs(Decimal(real))) + Decimal("0.001")
    asyncio.run(go())


def test_mid_holds_a_rest_the_venue_would_only_take_enlarged(engine):
    """The client grows an order under the venue minimum, which would sell more."""
    engine.adapter._min_notional = Decimal(60)

    async def go():
        left, orders, _ = await _trade_against(engine, _mid(), Decimal("0.5"), Decimal("3.5"))
        assert (left, orders) == (Decimal("3.5"), 0)
    asyncio.run(go())


@pytest.mark.parametrize("why", ["one_read", "same_read_twice", "estimated", "unknown",
                                 "unread", "older_than_the_last_fill", "no_timestamp", "within_a_lot"])
def test_mid_keeps_quoting_when_the_venue_read_proves_nothing(engine, why):
    over = {"estimated": {"position_estimated": True}, "unknown": {"position_unknown": True},
            "unread": {"position_known": False}}.get(why, {})

    async def go():
        state = _mid()
        t = await _hand_closed(engine, state)
        if why == "older_than_the_last_fill":
            t -= 120
        for i in range(1 if why == "one_read" else 3):
            at = 0.0 if why == "no_timestamp" else t + (0 if why == "same_read_twice" else i)
            _venue(engine, 0.999 if why == "within_a_lot" else 0, at, **over)
            res = await engine.cycle(state)
        assert _resting(engine, TradeType.SELL) and res["engine_diag"]["gate_verdict"] == "QUOTE"
    asyncio.run(go())


def test_a_position_from_before_the_first_fill_is_not_a_hand_close(engine):
    """A start baseline read a little late leaves a constant offset, not a change."""
    async def go():
        state = _mid(notional_usd=200.0, cycle_notional_usd=200.0)
        await engine.cycle(state)
        t = time.time() + 60
        for i in range(3):
            _venue(engine, 5, t + i)
            await engine.cycle(state)
        assert _resting(engine, TradeType.SELL) and _resting(engine, TradeType.BUY)
        _long(engine, Decimal("0.5"))
        for i in range(3):
            _venue(engine, 5.5, t + 100 + i)
            res = await engine.cycle(state)
        # (A half-full book has no room for another whole bid: that is the cap.)
        assert _resting(engine, TradeType.SELL) and res["engine_diag"]["gate_verdict"] == "QUOTE"
    asyncio.run(go())


def test_the_rail_hands_its_position_read_to_the_running_mid(engine):
    """No extra venue read: the session rail reads the position every cycle anyway."""
    from src.nadobro.strategy import bot_runtime as br
    from src.nadobro.trading import live_session as ls
    from src.nadobro.trading import session_resolver as sr

    snap = {"margin": 100.0, "net_base": 0.0, "position_synced_ts": time.time() + 60,
            "position_known": True, "position_estimated": False, "position_unknown": False}
    engine.patch(sr, "resolve_current_strategy_session", lambda *_a, **_k: {"id": 1, "status": "running"})
    engine.patch(ls, "get_live_session_snapshot", lambda *_a, **_k: dict(snap))

    async def go():
        state = _mid(sl_pct=5.0, tp_pct=0.0)
        await _hand_closed(engine, state)
        for _ in range(2):
            await br._evaluate_session_pnl_rail(UID, NET, state, "mid", "BTC", client=None, close_coro=None)
            await engine.cycle(state)
            snap["position_synced_ts"] += 1
        assert not _resting(engine, TradeType.SELL)
    asyncio.run(go())
