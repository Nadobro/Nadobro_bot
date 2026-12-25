"""Owner rule 2026-12-24 for a Volume run: the session rail counts the coins the run holds,
a rebuilt controller keeps them, and a stop is reported with its result."""
from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.engine.types import TradeType
from tests.engine.controllers.test_volume_bot_algos import SpreadAdapter
from tests.strategy.test_mm_run_continuity import engine  # noqa: F401 - a fixture
from tests.strategy.test_stop_during_open import SPOT, fills  # noqa: F401 - a fixture

SID = 990201
EXIT_FEE = 0.00043


@pytest.fixture
def run(rig):  # noqa: F811
    """A Volume run on $200 whose own fills are in Postgres; the real rail judges them."""
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("needs the local test Postgres")
    from src.nadobro.db import execute
    from src.nadobro.models.database import init_db

    init_db()
    p = rig.mp.setattr
    p(rig.ls, "get_live_session_snapshot", rig.real_snapshot)
    p(rig.br, "get_spot_product_id", lambda *_a, **_k: SPOT)
    p("src.nadobro.config.get_spot_product_id", lambda *_a, **_k: SPOT)
    p(rig.br, "cleanup_strategy_positions", lambda _u, _n, state: rig.cleanups.append(state) or {"success": True})
    rig.cleanups, rig.bid, rig.result = [], 100.0, {"success": True, "action": "engine_ticked"}
    rig.ask = None                              # None: the same as the bid
    rig.venue.get_market_price = lambda _pid, **_k: {
        "bid": rig.bid, "ask": rig.bid if rig.ask is None else rig.ask, "mid": rig.bid or 100.0}

    async def _cycle(*_a, **_k):
        return dict(rig.result)

    p(rig.er, "run_engine_cycle", _cycle)
    p(rig.er, "engine_v2_enabled", lambda: True)

    def fill(side, size, price, fee=0.0):
        execute(
            "INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, "
            "price, fill_price, fill_fee, status, source, strategy_session_id, filled_at, created_at) VALUES "
            "(%s, %s, 'KBTC', 'limit', %s, %s, %s, %s, %s, %s, 'filled', 'strategy', %s, now(), now())",
            (UID, SPOT, side, size, size, price, price, fee, SID))

    def look(bid, *, sl=5.0, tp=50.0, **extra):
        """One job of the scheduler at this bid; the stop reason, or None while it runs."""
        rig.bid = bid
        rig.settings = dict(rig.br._strategy_defaults("vol"), sl_pct=sl, tp_pct=tp,
                            session_margin_usd=200.0, interval_seconds=0)
        rig.run_state("vol", "KBTC", session=SID, run_margin_usd=200.0, session_margin_usd=200.0, **extra)
        rig.sessions[SID].update(row)
        asyncio.run(rig.job(strategy="vol"))
        assert rig.state()["running"] is (rig.sessions[SID].get("stop_reason") is None)
        return rig.sessions[SID].get("stop_reason")

    def clean():
        execute("DELETE FROM trades_mainnet WHERE strategy_session_id = %s", (SID,))

    row = {"product_id": None}                  # what a spot run's row says
    rig.fill, rig.look, rig.row = fill, look, row
    clean()
    try:
        yield rig
    finally:
        clean()


def _bid(result, *, base=2.0, spent=200.0):
    """The bid at which selling ``base`` leaves the run with ``result``."""
    return (spent + result) / (base * (1 - EXIT_FEE))


@pytest.mark.parametrize("paused", [False, True])
def test_the_owners_example_with_coins_held(run, paused):
    run.paused = paused                         # the controller does not tick then
    run.fill("long", 2.0, 100.0)
    assert run.look(_bid(-9.99)) is None
    assert run.look(_bid(99.99)) is None
    assert run.look(_bid(-10.001)) == "sl_hit"
    assert "$-10.00 / -5.00% of margin" in run.notes[-1]
    assert run.look(_bid(100.001)) == "tp_hit"
    assert "$100.00 / 50.00% of margin" in run.notes[-1]
    # What it sells is what the fills say, not a state that has not seen the buy.
    assert [s["vol_size_from_fills"] for s in run.cleanups] == [True, True]


def test_fees_and_earlier_cycles_are_part_of_the_result(run):
    run.fill("long", 2.0, 100.0, fee=0.5)
    run.fill("short", 2.0, 99.0, fee=0.5)       # -2 and 1 of fees
    run.fill("long", 2.0, 100.0, fee=0.5)
    assert run.look(_bid(-9.99 + 3.5)) is None
    assert run.look(_bid(-10.001 + 3.5)) == "sl_hit"


def test_a_raised_and_a_lowered_number_are_followed_live(run):
    run.fill("long", 2.0, 100.0)
    assert run.look(_bid(-15), sl=10.0) is None
    assert run.look(_bid(-15), sl=7.0) == "sl_hit"
    assert run.look(_bid(30), tp=20.0) is None
    assert run.look(_bid(30), tp=14.0) == "tp_hit"


@pytest.mark.parametrize("bid, ask", [(0.0, 0.0), (0.0, 80.0), (80.0, 0.0), (500.0, 400.0)])
def test_a_book_that_cannot_be_read_stops_nothing(run, bid, ask):
    run.fill("long", 2.0, 100.0)
    run.ask = ask                               # $80 is -$40, $500 is +$800
    assert run.look(bid) is None and run.cleanups == []


def test_the_users_own_position_is_no_part_of_the_run(run):
    """A perp the user already held when the run started is on its row as a baseline. No
    exchange stop is placed on it for the run's coins either."""
    run.mp.setenv("NADO_VENUE_STOP_ENABLED", "1")
    run.venue.list_trigger_orders = AsyncMock(return_value=[])
    run.venue.place_reduce_only_stop = AsyncMock(return_value={"success": True, "digest": "0xstop"})
    run.row.update(product_id=2, config_snapshot={"baseline_size": 1.0, "baseline_entry": 150.0})
    run.fill("long", 2.0, 100.0)
    assert run.look(_bid(-9.99)) is None and run.look(_bid(99.99)) is None
    run.venue.place_reduce_only_stop.assert_not_called()
    assert run.look(_bid(-10.001)) == "sl_hit"


def test_funding_of_the_users_perp_is_no_part_of_the_run(run):
    """Coins pay no funding. What the row then holds is that of the user's own perp."""
    run.row.update(product_id=2, total_funding_paid=6.0)
    run.fill("long", 2.0, 100.0)
    assert run.look(_bid(-9.99)) is None
    run.row.update(total_funding_paid=-95.0)
    assert run.look(_bid(6)) is None


def test_the_session_of_a_volume_run_names_no_perp(rig):  # noqa: F811
    sid = rig.br._create_session(UID, "vol", "BTC", NET, {"strategy": "vol"})
    assert rig.sessions[sid]["product_id"] is None


def test_the_rail_leaves_a_running_exit_to_the_controller_for_a_minute(run):
    run.fill("long", 2.0, 100.0)
    run.result["vol_exit_since"] = time.time() - 5
    assert run.look(_bid(-12)) is None
    run.result["vol_exit_since"] = time.time() - 61
    assert run.look(_bid(-12)) == "sl_hit"


@pytest.mark.parametrize("own,stored,words", [
    ("session_loss_limit", "sl_hit", "session SL hit (PnL $-10.30 / -5.15% of margin)"),
    ("take_profit", "tp_hit", "session TP hit (PnL $-10.30 / -5.15% of margin)"),
])
def test_a_stop_by_the_controller_is_reported_like_the_rails(run, own, stored, words):
    run.result.update(done=True, stop_reason=own, session_volume_usd=1240.0, vol_result_usd=-10.3)
    assert run.look(100.0) == stored
    assert words in run.notes[-1] and "completed" not in run.notes[-1]
    assert ("session SL" in str(run.state().get("last_error"))) is (stored == "sl_hit")


# -- a rebuilt controller ------------------------------------------------------------
@pytest.fixture
def rebuilt(engine, fills):  # noqa: F811
    venue = SpreadAdapter(mid=D(96), auto_fill_market=False)
    engine.patch(engine.er, "build_adapter", lambda *_a, **_k: venue)

    def new_state(**over):
        return {"strategy": "vol", "runs": 3, "leverage": 1, "session_margin_usd": 200.0, "sl_pct": 5.0,
                "tp_pct": 50.0, "target_volume_usd": 10_000.0, "strategy_session_id": fills.session, **over}

    def cycle(state=None, **over):
        state = new_state(**over) if state is None else state
        return asyncio.run(engine.er._run_engine_cycle_locked(990188, NET, state, None, 96.0, "KBTC", SPOT))

    fills.cycle, fills.new_state, fills.venue = cycle, new_state, venue
    fills.controller = lambda: engine.er.RUNTIME._controllers[(990188, NET, "vol")]
    return fills


@pytest.mark.parametrize("runs", [3, 0])       # 0: rebuilt before its first cycle was saved
def test_a_rebuild_sells_what_the_run_holds_and_buys_nothing_on_top(rebuilt, runs):
    rebuilt.row("0xlate_buy", "long", 2.0)
    # One the engine never saw fill, and a state from before both.
    rebuilt.tag("0xlate_more")
    rebuilt.indexed("0xlate_more", 0.5)
    assert rebuilt.cycle(vol_open_base=0.0, runs=runs)["success"]
    assert [(o.side, o.amount_base) for o in rebuilt.venue.placed] == [(TradeType.SELL, D("2.5"))]
    c = rebuilt.controller()
    assert c.session_loss_limit_usd == 10 and c.profit_target_usd == 100
    assert float(c._run_result(D(96))) == pytest.approx(-10.0 - 0.01 - 2.5 * 96 * EXIT_FEE, abs=0.01)


@pytest.mark.parametrize("unknown", ["archive", "book", "no fills"])
def test_a_rebuild_that_cannot_know_what_is_held_places_nothing(rebuilt, unknown):
    if unknown != "no fills":
        rebuilt.row("0xlate_buy", "long", 2.0)
        rebuilt.tag("0xlate_quote")
    if unknown == "archive":
        rebuilt.archive = None
    rebuilt.off_book = unknown != "book"
    res = rebuilt.cycle(vol_open_base=2.0)
    assert res["success"] is False and rebuilt.venue.placed == []


def test_a_first_cycle_that_cannot_read_the_fills_places_nothing(rebuilt, monkeypatch):
    monkeypatch.setattr("src.nadobro.models.database.get_session_live_metrics", lambda *_a, **_k: {})
    assert rebuilt.cycle(runs=0)["success"] is False and rebuilt.venue.placed == []


def test_an_order_only_its_tag_is_left_of_is_not_placed_twice(rebuilt):
    """The process ended during the first cycle: the buy filled, nothing recorded it."""
    rebuilt.tag("0xlate_first")
    rebuilt.indexed("0xlate_first", 2.0)
    assert rebuilt.cycle(runs=0)["success"]
    assert [(o.side, o.amount_base) for o in rebuilt.venue.placed] == [(TradeType.SELL, 2)]


def test_a_new_run_starts_by_buying(rebuilt):
    assert rebuilt.cycle(runs=0)["success"]
    assert [o.side for o in rebuilt.venue.placed] == [TradeType.BUY]


def test_a_flat_rebuild_goes_on_with_its_result(rebuilt):
    rebuilt.row("0xlate_buy", "long", 2.0)
    rebuilt.row("0xlate_sell", "short", 2.0)
    assert rebuilt.cycle()["success"]
    c = rebuilt.controller()
    assert [o.side for o in rebuilt.venue.placed] == [TradeType.BUY]
    assert c._held_base() == 0 and c.session_volume_usd == 400


def test_a_rebuild_in_the_middle_of_an_exit_finishes_it(rebuilt):
    """The run reached its stop. That it was rebuilt before the coins were sold, and that
    the price came back meanwhile, does not start it again."""
    rebuilt.row("0xlate_buy", "long", 2.0)
    state = rebuilt.new_state()
    rebuilt.venue.set_mid(94)
    rebuilt.cycle(state)
    reached = rebuilt.controller()._exit_since
    assert reached and rebuilt.venue.placed[-1].price < 94
    rebuilt.controller()._set_failed()
    rebuilt.venue.set_mid(99)
    rebuilt.cycle(state)
    c, sell = rebuilt.controller(), rebuilt.venue.placed[-1]
    assert c._emergency_exit_reason == "session_loss_limit" and c._exit_since == reached
    assert sell.side is TradeType.SELL and sell.price < 99 and sell.amount_base == 2
    rebuilt.venue.fill_order(sell.id, price=99)
    res = rebuilt.cycle(state)
    assert res["done"] and res["stop_reason"] == "session_loss_limit"
    assert not [o for o in rebuilt.venue.placed if o.side is TradeType.BUY]


@pytest.mark.parametrize("held", [0.0, 2.0])
def test_a_rebuild_past_the_stop_buys_nothing(rebuilt, held):
    """The last sell filled while the controller was gone: the run is at -$12 or worse."""
    rebuilt.row("0xlate_buy", "long", 2.0)
    if not held:
        from src.nadobro.db import execute

        rebuilt.row("0xlate_sell", "short", 2.0)
        execute("UPDATE trades_mainnet SET price = 94 WHERE order_digest = '0xlate_sell'", ())
    rebuilt.venue.set_mid(94)
    rebuilt.cycle()
    assert not [o for o in rebuilt.venue.placed if o.side is TradeType.BUY]
    if held:
        assert rebuilt.venue.placed[-1].price < 94         # crosses at once
        rebuilt.venue.fill_order(rebuilt.venue.placed[-1].id, price=94)
    res = rebuilt.cycle()
    assert res["done"] and res["stop_reason"] == "session_loss_limit"
    assert res["vol_result_usd"] == pytest.approx(-12.0, abs=0.01)
    assert not [o for o in rebuilt.venue.placed if o.side is TradeType.BUY]
