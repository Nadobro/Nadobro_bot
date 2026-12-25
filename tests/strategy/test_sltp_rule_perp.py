"""The owner's rule (2026-12-24), through the real snapshot, settings merge and rail:
"$200 for a run and SL at 5% means a $10 loss with fees and unrealized PnL stops the
strategy session. A TP of 50% means an unrealized profit minus fees, if equal or more
than $100, the run stops."
"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from _life_rig import KEY, UID, rig  # noqa: F401 - rig is a fixture

BOTS = ["grid", "rgrid", "dgrid", "mid"]
ENTRY, FEE_RATE = 100_000.0, 0.00043


class Run:
    """A $200 run, long ``lev`` x $200 of BTC from 100000."""

    def __init__(self, rig, strategy, *, sl=5.0, tp=50.0, lev=5.0):  # noqa: F811
        self.rig, self.strategy = rig, strategy
        self.base = 200.0 * lev / ENTRY
        self.metrics = {"fills": 1, "realized_pnl": 0.0, "fees": 0.0}
        p = rig.mp.setattr
        p(rig.ls, "get_live_session_snapshot", rig.real_snapshot)
        p(rig.mdb, "get_session_live_metrics", lambda *_a, **_k: dict(self.metrics))
        p(rig.mdb, "get_session_turnover", lambda *_a, **_k: {})
        p(rig.mdb, "count_open_orders_for_product", lambda *_a, **_k: 0)
        rig.venue.pos = {2: self.base}
        real = rig.venue.get_all_positions
        rig.venue.get_all_positions = lambda **_k: [
            dict(r, amount=self.base, v_quote_balance=-ENTRY * self.base) for r in real()]
        self.save(sl=sl, tp=tp, margin=200.0)
        rig.run_state(strategy, run_margin_usd=200.0, **rig.settings)

    def save(self, *, sl, tp, margin):
        sl_key, tp_key = (("rgrid_stop_loss_pct", "rgrid_take_profit_pct")
                          if self.strategy in ("rgrid", "dgrid") else ("sl_pct", "tp_pct"))
        self.rig.settings = {"notional_usd": margin, "cycle_notional_usd": margin, sl_key: sl, tp_key: tp}

    def ends_at(self, result: float, *, fees=0.0, realized=0.0) -> str | None:
        """Why one pass ends the run whose result, closing fee included, is ``result``."""
        lots = {2: (self.base, self.base * ENTRY)} if self.rig.venue.pos else {}
        self.metrics.update(fees=fees, realized_pnl=realized, own_lots=lots)
        # result = realized + base * (mid - entry) - fees - base * mid * fee rate
        if self.rig.venue.pos:
            self.rig.venue.mid = (result - realized + fees + self.base * ENTRY) / (self.base * (1 - FEE_RATE))
        asyncio.run(self.rig.job(strategy=self.strategy, safety_only=True))
        if self.rig.state()["running"]:
            return None
        return self.rig.sessions[1]["stop_reason"]


@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("lev", [1.0, 5.0, 20.0])
@pytest.mark.parametrize("result, reason", [(-9.99, None), (-10.001, "sl_hit"), (99.99, None), (100.001, "tp_hit")])
def test_the_run_ends_at_ten_dollars_down_and_a_hundred_up(rig, strategy, lev, result, reason):  # noqa: F811
    assert Run(rig, strategy, lev=lev).ends_at(result, fees=3.0, realized=1.25) == reason


@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("realized, reason", [(-7.99, None), (-8.0, "sl_hit"), (101.99, None), (102.0, "tp_hit")])
def test_a_run_with_nothing_open_ends_at_the_exact_cent(rig, strategy, realized, reason):  # noqa: F811
    run = Run(rig, strategy)
    rig.venue.pos = {}
    assert run.ends_at(0.0, realized=realized, fees=2.0) == reason


@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("margin", [50.0, 1000.0])
def test_an_edited_margin_is_for_the_next_run(rig, strategy, margin):  # noqa: F811
    """GM-1: $50 saved during the run stopped it at -$3; $1,000 let it run to -$50."""
    run = Run(rig, strategy)
    run.save(sl=5.0, tp=50.0, margin=margin)
    assert run.ends_at(-9.99) is None and run.ends_at(99.99) is None
    state = run.rig.state()
    assert state["notional_usd"] == state["cycle_notional_usd"] == 200.0
    assert run.ends_at(-10.001) == "sl_hit"


@pytest.mark.parametrize("strategy", BOTS)
def test_the_running_bot_follows_a_raised_and_a_lowered_number(rig, strategy):  # noqa: F811
    run = Run(rig, strategy)
    run.save(sl=20.0, tp=80.0, margin=200.0)
    assert run.ends_at(-39.9) is None and run.ends_at(159.9) is None    # past the old numbers and the 10% stop
    run.save(sl=2.0, tp=80.0, margin=200.0)
    assert run.ends_at(-3.9) is None
    assert run.ends_at(-4.001) == "sl_hit"


@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("tp", [0.0, 50.0])
def test_a_run_without_a_stop_loss_ends_at_the_built_in_ten_percent(rig, strategy, tp):  # noqa: F811
    """BUILT-IN-STOP-BOTH-OFF: with the take profit off too, the rail returned before it judged
    anything, and only a liquidation ended the run."""
    run = Run(rig, strategy, sl=0.0, tp=tp)
    assert run.ends_at(-19.0) is None
    assert run.ends_at(-20.5) == "overlay_drawdown"


@pytest.mark.parametrize("strategy", BOTS)
def test_the_message_names_the_result_the_user_is_left_with(rig, strategy):  # noqa: F811
    Run(rig, strategy, lev=20.0).ends_at(-10.02, fees=3.0)
    assert any("PnL $-10.02 / -5.01% of margin" in n for n in rig.notes), rig.notes


@pytest.mark.parametrize("strategy", BOTS)
@pytest.mark.parametrize("metrics", [{}, {"fills": 3, "unreadable": True}])
def test_fills_that_cannot_be_read_end_nothing_and_the_next_pass_does(rig, strategy, metrics):  # noqa: F811
    run = Run(rig, strategy)
    good, run.metrics = run.metrics, dict(metrics)
    rig.mp.setattr(rig.mdb, "get_session_live_metrics", lambda *_a, **_k: dict(metrics))
    assert run.ends_at(-60.0) is None and run.ends_at(160.0) is None
    run.metrics = good
    rig.mp.setattr(rig.mdb, "get_session_live_metrics", lambda *_a, **_k: dict(run.metrics))
    assert run.ends_at(-60.0) == "sl_hit"


@pytest.mark.parametrize("strategy, state, margin", [
    ("grid", {"notional_usd": 75.0, "cycle_notional_usd": 200.0}, 200.0),    # saved by the old Cycle button
    ("mid", {"notional_usd": 200.0}, 200.0),
    ("dn", {"notional_usd": 50.0, "fixed_margin_usd": 200.0}, 200.0),
    ("vol", {"session_margin_usd": 200.0, "notional_usd": 100.0}, 200.0),
])
def test_a_run_is_measured_on_the_size_it_deploys(strategy, state, margin):
    from src.nadobro.strategy import bot_runtime as br
    from src.nadobro.trading.live_session import _resolve_margin

    br._fix_run_margin(strategy, state)
    assert _resolve_margin(state, None) == margin == state[br.RUN_MARGIN_KEY]


@pytest.mark.parametrize("strategy", BOTS)
def test_a_real_start_writes_the_margin_into_the_run(rig, strategy):  # noqa: F811
    rig.mp.setattr(rig.er, "run_engine_cycle", AsyncMock(return_value={"success": True, "action": "engine_started"}))
    rig.settings = {"notional_usd": 200.0, "cycle_notional_usd": 200.0}
    ok, msg = rig.br.start_user_bot(UID, strategy, "BTC", leverage=5, slippage_pct=1.0)
    assert ok, msg
    state = json.loads(rig.kv[KEY])
    assert state["run_margin_usd"] == 200.0
    assert json.loads(rig.sessions[state["strategy_session_id"]]["config_snapshot"])["run_margin_usd"] == 200.0
