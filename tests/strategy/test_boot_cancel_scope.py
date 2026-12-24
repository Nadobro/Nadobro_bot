"""bootshutdownwindow-06: a redeploy cancels the stopped run's orders, never the
user's take-profits and limits on markets the run did not trade."""
from __future__ import annotations

import asyncio

import pytest

from _life_rig import NET, OTHER_WALLET, UID, WALLET, rig  # noqa: F401 - rig is a fixture
from src.nadobro.strategy import pending_cleanup

PERP = {"BTC": 2, "ETH": 4, "SOL": 8}


@pytest.fixture
def boot(rig):  # noqa: F811
    p = rig.mp.setattr
    p("src.nadobro.config.get_product_id", lambda name, **_k: PERP.get(str(name).upper()))
    p("src.nadobro.config.get_spot_product_id", lambda name, **_k: 1 if "BTC" in str(name).upper() else None)
    p("src.nadobro.config.get_dn_pair", lambda name, **_k: (
        {"spot_product_id": 1, "perp_product_id": 2} if str(name).upper() == "BTC" else {}))
    p("src.nadobro.trading.engine_persistence.terminate_engine_executors", lambda _c: None)
    p("src.nadobro.trading.engine_persistence.clear_controller_progress", lambda _c: None)
    p(rig.br, "_BOOT_RETRY_DELAYS", (0.0,))

    async def _no_triggers(*_a, **_k):
        return {"success": True, "cancelled": 0}

    p("src.nadobro.strategy.venue_triggers.cancel_session_trigger_orders_for_state", _no_triggers)
    rig.venue.pos = {2: -0.01}
    rig.venue.orders = [
        {"product_id": 1, "digest": "0xspot"}, {"product_id": 2, "digest": "0xperp"},
        {"product_id": 8, "digest": "0xsol_take_profit"}, {"product_id": 4, "digest": "0xeth_bid"},
    ]
    return rig


def _boot(boot, strategy, product="BTC", **extra):
    boot.run_state(strategy, product, boot_id="previous-process", **extra)
    assert asyncio.run(boot.br.boot_stand_down_strategies()) == 1
    assert boot.venue.closes == [], "a redeploy closed a position"
    return [o["digest"] for o in boot.venue.orders]


@pytest.mark.parametrize("strategy,extra,left", [
    ("grid", {}, ["0xspot"]),
    ("dn", {}, []),
    ("vol", {"vol_market": "spot"}, ["0xmy_spot_bid", "0xperp"]),
    ("vol", {"vol_market": "perp"}, []),          # a row from before the spot cutover
])
def test_only_the_runs_own_markets_are_cancelled(boot, strategy, extra, left):
    # A Volume run takes only the orders it placed: the user trades that spot pair too.
    boot.mp.setattr("src.nadobro.trading.trade_service.session_linked_digests",
                    lambda _net, digests, _sid: {d for d in digests if d == "0xspot"})
    if "0xmy_spot_bid" in left:
        boot.venue.orders.insert(1, {"product_id": 1, "digest": "0xmy_spot_bid"})
    assert _boot(boot, strategy, **extra) == [*left, "0xsol_take_profit", "0xeth_bid"]
    assert any("resting orders cancelled" in n for n in boot.notes)
    assert pending_cleanup.list_entries(UID, NET) == []


@pytest.mark.parametrize("strategy", ["grid", "dn", "vol"])
def test_an_unresolvable_market_cancels_nothing_and_says_so(boot, strategy):
    assert len(_boot(boot, strategy, "DELISTED")) == 4
    assert any("could not be confirmed cancelled" in n for n in boot.notes)
    # A catalog hiccup during boot: Stop retries it.
    assert [e["status"] for _k, e in pending_cleanup.list_entries(UID, NET)] == ["failed"]


def test_a_run_without_a_market_never_locks_the_network_switch(boot):
    assert len(_boot(boot, "grid", "MULTI")) == 4
    assert any("could not be confirmed cancelled" in n for n in boot.notes)
    assert pending_cleanup.list_entries(UID, NET) == []


@pytest.mark.parametrize("known,wallet", [(True, WALLET), (False, WALLET), (True, OTHER_WALLET)])
def test_an_engine_stop_without_a_controller_is_scoped_too(boot, known, wallet):
    """Stop finalizes the session before it stops the engine, so the 'running'
    session lookup found nothing and the cancel went account-wide."""
    boot.run_state("dn", session_status="stopped", wallet_address=wallet)
    known_run = known and wallet == WALLET
    p = boot.mp.setattr
    p("src.nadobro.trading.engine_persistence.resolve_running_session_id", lambda *_a: None)
    p("src.nadobro.trading.engine_persistence.resolve_stopping_session_id", lambda *_a: 1 if known else None)
    res = boot.er._cancel_resting_for_stop(UID, NET, "dn")
    left = [o["digest"] for o in boot.venue.orders]
    assert res["success"] is known_run
    assert left == (["0xsol_take_profit", "0xeth_bid"] if known_run
                    else ["0xspot", "0xperp", "0xsol_take_profit", "0xeth_bid"])


def test_an_engine_stop_without_a_controller_leaves_the_users_spot_orders(boot):
    boot.run_state("vol", session_status="stopped", wallet_address=WALLET, vol_market="spot")
    boot.venue.orders.insert(1, {"product_id": 1, "digest": "0xmy_spot_bid"})
    p = boot.mp.setattr
    p("src.nadobro.trading.engine_persistence.resolve_running_session_id", lambda *_a: None)
    p("src.nadobro.trading.engine_persistence.resolve_stopping_session_id", lambda *_a: 1)
    p("src.nadobro.trading.trade_service.session_linked_digests",
      lambda _net, digests, sid: {d for d in digests if d == "0xspot" and sid == 1})
    assert boot.er._cancel_resting_for_stop(UID, NET, "vol")["success"] is True
    assert [o["digest"] for o in boot.venue.orders][0] == "0xmy_spot_bid"
