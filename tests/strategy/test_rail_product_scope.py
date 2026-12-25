"""lifecycle-rail-flattens-whole-account / orders-rail-closes-whole-account: a
session rail closes the strategy's own product, never the rest of the account."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from _life_rig import rig  # noqa: F401 - fixture


def _with_foreign_eth(rig):
    rig.venue.pos = {2: 0.01, 4: 3.0}
    rig.venue.orders = [
        {"product_id": 2, "digest": "0xgrid"}, {"product_id": 4, "digest": "0xmanual_eth"},
    ]


def _assert_only_btc_closed(rig):
    assert [c[0] for c in rig.venue.closes] == [2]
    assert rig.venue.pos == {4: 3.0}, "the rail market-closed the user's own ETH position"
    assert [o["digest"] for o in rig.venue.orders] == ["0xmanual_eth"]


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
@pytest.mark.parametrize("pct,sl,tp", [(-10.0, 5.0, 0.0), (10.0, 0.0, 5.0)])
def test_sl_and_tp_close_only_the_strategys_product(rig, strategy, pct, sl, tp):  # noqa: F811
    rig.run_state(
        strategy, sl_pct=sl, tp_pct=tp, rgrid_stop_loss_pct=sl, rgrid_take_profit_pct=tp,
    )
    _with_foreign_eth(rig)
    rig.pnl(pct)
    asyncio.run(rig.job(strategy=strategy, safety_only=True))
    _assert_only_btc_closed(rig)


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_duration_cap_closes_only_the_strategys_product(rig, strategy):  # noqa: F811
    started = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    rig.run_state(strategy, started_at=started, mm_run_duration_minutes=30)
    _with_foreign_eth(rig)
    asyncio.run(rig.job(strategy=strategy, safety_only=True))
    _assert_only_btc_closed(rig)
    assert rig.sessions[1]["stop_reason"] == "duration_reached" and not rig.state()["running"]


def test_stale_session_cleanup_closes_only_the_strategys_product(rig):  # noqa: F811
    rig.run_state("grid", session_status="stopped")
    _with_foreign_eth(rig)
    asyncio.run(rig.job(safety_only=True))
    _assert_only_btc_closed(rig)


def test_full_cycle_rail_closes_only_the_strategys_product(rig):  # noqa: F811
    rig.run_state("grid")
    _with_foreign_eth(rig)
    rig.pnl(-10.0)

    async def _cycle(*_a, **_k):
        return {"success": True, "action": "engine_ticked"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _cycle)
    asyncio.run(rig.job())
    _assert_only_btc_closed(rig)


@pytest.mark.parametrize("product", ["DELISTED", ""])
def test_unresolvable_product_closes_nothing_and_says_so(rig, product):  # noqa: F811
    """close_all_positions falls OPEN on a name it cannot resolve (every market)."""
    state = rig.run_state("grid", product=product)
    _with_foreign_eth(rig)
    res = asyncio.run(rig.br._close_session_product(42, "mainnet", state))
    assert res["success"] is False and res["error"]
    assert rig.venue.closes == [] and rig.venue.cancels == []

    from src.nadobro.strategy import strategy_lifecycle as sl
    rig.mp.setattr(sl, "get_product_id", lambda *_a, **_k: None, raising=False)
    res = sl.cleanup_strategy_positions(42, "mainnet", state)
    assert res["success"] is False and res["error"]
    assert rig.venue.closes == [] and rig.venue.cancels == []
