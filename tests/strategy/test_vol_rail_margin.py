"""config-vol-rail-margin-100: Volume's SL/TP is measured against the margin the
run started with, not the $100 default the per-cycle settings merge puts back."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import rig  # noqa: F401 - fixture


@pytest.fixture
def vol(rig):  # noqa: F811
    p = rig.mp.setattr
    p(rig.ls, "get_live_session_snapshot", rig.real_snapshot)
    p(rig.mdb, "get_session_turnover", lambda *_a, **_k: {})
    p(rig.mdb, "count_open_orders_for_product", lambda *_a, **_k: 0)
    p(rig.br, "get_spot_product_id", lambda *_a, **_k: 1)
    p(rig.br, "cleanup_strategy_positions", lambda *_a, **_k: {"success": True})

    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_ticked"}

    p(rig.er, "run_engine_cycle", _cycle)

    def _go(margin, pnl, *, saved_margin=None, row_margin=None):
        # What get_strategy_settings really returns: the vol defaults ($100 basis
        # keys) with the user's own session_margin_usd on top.
        rig.settings = dict(
            rig.br._strategy_defaults("vol"), sl_pct=5.0, tp_pct=1.0,
            session_margin_usd=float(saved_margin or margin), interval_seconds=0,
        )
        rig.run_state(
            "vol", "KBTC", session_margin_usd=float(margin),
            notional_usd=float(row_margin or margin), fixed_margin_usd=float(row_margin or margin),
            vol_open_base=0.0,
        )
        rig.sessions[1]["product_id"] = None
        p(rig.mdb, "get_session_live_metrics",
          lambda *_a, **_k: {"realized_pnl": pnl, "fees": 0.0})
        asyncio.run(rig.job(strategy="vol"))
        return rig.sessions[1].get("stop_reason")

    return _go


def test_a_500_margin_run_uses_the_users_own_stop_and_target(vol):
    assert vol(500, -6.0) is None, "stopped at -$6 on a $25 stop"
    assert vol(500, 1.5) is None, "took profit at +$1.50 on a $5 target"
    assert vol(500, -25.5) == "sl_hit"
    assert vol(500, 5.5) == "tp_hit"


def test_editing_the_margin_mid_run_does_not_move_the_running_stop(vol):
    """The run keeps its size, so its loss basis stays with it."""
    assert vol(500, -6.0, saved_margin=100) is None


def test_a_run_saved_by_the_old_code_recovers_its_margin(vol):
    assert vol(500, -6.0, row_margin=100) is None


def test_the_run_keeps_its_margin_in_its_saved_state(vol, rig):  # noqa: F811
    vol(500, 0.0)
    state = rig.state()
    assert {state[k] for k in ("session_margin_usd", "fixed_margin_usd", "notional_usd")} == {500.0}
