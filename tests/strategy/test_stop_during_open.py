"""lifecycle-stop-undone-by-inflight-cycle, second pass: Stop lands while a controller
is still opening its legs - in a scheduled cycle, or in the kickoff of a start."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from decimal import Decimal

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.engine import orchestrator
from src.nadobro.engine.inventory import InventoryRepository
from tests.engine._mock_nado import MockNadoAdapter


@pytest.fixture
def dn(rig):  # noqa: F811
    """A Delta Neutral run on a real engine whose first order hangs at the venue."""
    from src.nadobro.trading import engine_persistence as ep

    er, br, p = rig.er, rig.br, rig.mp.setattr
    p(orchestrator, "STOP_TICK_WAIT_S", 0.1)     # the reply outlives the stop's wait
    p(er, "RUNTIME", er.EngineRuntime())
    p(ep, "resolve_running_session_id", lambda *_a: None)
    p(ep, "resolve_stopping_session_id", lambda *_a: 1)
    p(ep, "terminate_engine_executors", lambda *_a: None)
    p(ep, "clear_controller_progress", lambda *_a: None)
    p(ep, "get_controller_progress", lambda *_a: {})
    p(ep, "DbInventoryRepository", InventoryRepository)
    p(er, "_remote_active", lambda *_a: False)
    p(er, "_persist_dn_progress", lambda *a, **k: None)
    p(er, "build_product_meta_from_catalog", lambda _c: {})
    p(er, "_materialize_dn_leg_meta", lambda *_a: None)

    async def _no_overlay(*_a, **_k):
        return None

    p(er, "_maybe_apply_overlay", _no_overlay)
    p(br, "_session_fee_truth_summary", lambda _s: "")
    p(br, "_ensure_task", lambda *_a: None)

    rig.log, rig.in_flight = [], threading.Event()
    rig.release: asyncio.Event | None = None
    rig.hang_on = 1

    class _Slow(MockNadoAdapter):
        async def place_order(self, pair, side, *a, **k):
            # The venue accepts the order at once; it is the REPLY that hangs.
            res = await super().place_order(pair, side, *a, **k)
            rig.log.append(f"send {side.name} {pair}")
            if len([x for x in rig.log if x.startswith("send")]) == rig.hang_on:
                rig.in_flight.set()
                await rig.release.wait()
            rig.log.append(f"filled {side.name} {pair}")
            return res

    p(er, "build_adapter", lambda *a, **k: _Slow(mid=Decimal("100")))

    def _cleanup(*_a, **_k):
        rig.log.append("cleanup")
        return {"success": True}

    p(br, "cleanup_strategy_positions", _cleanup)

    def _run(path):
        async def _go():
            rig.release = asyncio.Event()
            p(br, "_runtime_loop", asyncio.get_running_loop())
            state = rig.run_state("dn", fixed_margin_usd=150.0, leverage=1, dn_cycles=1, dn_hold_seconds=3600)
            if path == "cycle":
                work = asyncio.create_task(rig.job(strategy="dn"))
            else:
                work = asyncio.create_task(asyncio.to_thread(
                    br._run_engine_start_sync,
                    lambda: br._kickoff_cycle(UID, NET, state, lambda: er.run_engine_cycle(
                        UID, NET, state, rig.venue, 100.0, "BTC", 2)),
                    user_id=UID, network=NET, strategy="dn"))
            await asyncio.to_thread(rig.in_flight.wait, 5)
            ok, msg = await asyncio.to_thread(br.stop_user_bot, UID)
            assert ok, msg
            rig.log.append("stopped")
            rig.release.set()
            res = await asyncio.wait_for(work, 20)
            await br.drain_session_stops(10)
            return res
        return asyncio.run(_go())

    rig.go = _run
    return rig


@pytest.mark.parametrize("path", ["kickoff", "cycle"])
def test_a_stop_during_the_first_leg_opens_no_second_one(dn, path):
    dn.go(path)
    after = dn.log[dn.log.index("stopped") + 1:]
    assert not [x for x in after if x.startswith("send")], dn.log
    assert after.index("cleanup") > after.index([x for x in after if x.startswith("filled BUY")][0])
    assert dn.state()["running"] is False and dn.er.RUNTIME._controllers == {}


@pytest.mark.parametrize("path", ["kickoff", "cycle"])
def test_a_stop_during_the_second_leg_is_cleaned_up_after(dn, path):
    dn.hang_on = 2
    dn.go(path)
    after = dn.log[dn.log.index("stopped") + 1:]
    assert after[-1] == "cleanup" and any(x.startswith("filled SELL") for x in after), dn.log


def test_a_start_that_was_stopped_says_so(rig):  # noqa: F811
    async def _engine(*_a, **_k):
        await asyncio.to_thread(rig.br.stop_user_bot, UID)
        rig.venue.orders.append({"product_id": 2, "digest": "0xlate"})
        return {"success": True, "action": "run_no_longer_live"}

    rig.mp.setattr(rig.er, "run_engine_cycle", _engine)
    rig.mp.setattr(rig.er, "engine_v2_enabled", lambda: True)
    rig.mp.setattr(rig.br, "_ensure_task", lambda *_a: None)

    async def _go():
        rig.mp.setattr(rig.br, "_runtime_loop", asyncio.get_running_loop())
        res = await asyncio.to_thread(
            rig.br.start_user_bot, UID, strategy="mid", product="BTC", leverage=3, slippage_pct=1.0)
        await rig.br.drain_session_stops(10)
        return res

    ok, msg = asyncio.run(_go())
    assert not ok and "stopped while it was starting" in msg
    assert rig.venue.orders == []


# -- what the run holds, against Postgres --------------------------------------------
SPOT, PERP = 1, 2


@pytest.fixture
def fills(monkeypatch):
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("needs the local test Postgres")
    from src.nadobro.db import execute, query_all
    from src.nadobro.models.database import init_db
    from src.nadobro.strategy import strategy_lifecycle as sl
    from src.nadobro.trading import trade_service as ts
    from src.nadobro.venue import nado_archive

    def _archive(_net, digests, strict=False):
        if f.archive is None:
            if strict:
                raise nado_archive.ArchiveReadUnavailable("denied")
            return {}
        return {d: f.archive[d] for d in digests if d in f.archive}

    init_db()
    uid, sid = 990188, 990188

    def _clean():
        execute("DELETE FROM trades_mainnet WHERE user_id = %s", (uid,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xlate%%'", ())

    class Fills:
        archive: dict = {}
        closed: list = []
        session = sid
        off_book = True

        def tag(self, digest):
            execute("INSERT INTO order_intents (intent_id, status, value, order_digest, updated_at) "
                    "VALUES (%s, 'filled', %s::jsonb, %s, now())",
                    (f"engine:{digest}", json.dumps({"source": "strategy", "strategy_session_id": sid}), digest))

        def row(self, digest, side, size, product=SPOT, status="filled"):
            execute("INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, "
                    "price, status, order_digest, source, strategy_session_id, filled_at, created_at) VALUES "
                    "(%s, %s, 'X', 'market', %s, 1, %s, 100, %s, %s, 'strategy', %s, now(), now())",
                    (uid, product, side, size, status, digest, sid))

        def indexed(self, digest, amount, product=SPOT, asked=None):
            self.archive[digest] = {"digest": digest, "product_id": product, "fill_size": abs(amount),
                                    "fill_price": 100.0, "fee": 0.01, "original_amount": asked or amount}

        def rows(self):
            return [(r["order_digest"], r["side"], float(r["fill_size"] or 0)) for r in query_all(
                "SELECT * FROM trades_mainnet WHERE user_id = %s ORDER BY id", (uid,))]

        def cleanup(self, strategy, **state):
            return sl.cleanup_after_late_cycle(
                uid, NET, {"strategy": strategy, "product": "BTC", "strategy_session_id": sid, **state})

    f = Fills()
    f.archive, f.closed = {}, []
    p = monkeypatch.setattr
    p(nado_archive, "query_orders_by_digests", _archive)
    p(sl, "cancel_resting_orders_for_user", lambda *_a, only_pid, only_session_id: (
        {"success": f.off_book} if (only_pid, only_session_id) == (SPOT, sid) else 1 / 0))
    p(ts, "get_product_name", lambda pid, **_k: f"P{pid}")
    p(sl, "get_spot_product_id", lambda *_a, **_k: SPOT)
    p(sl, "get_spot_metadata", lambda *_a, **_k: {"symbol": "KBTC"})
    p(sl, "_FILL_CONFIRM_SECONDS", 0.0)

    def _dn(*_a, strategy_session_id=None, **_k):
        f.closed.append({k: float(v) for k, v in ts._dn_session_owned_base(strategy_session_id, NET).items()})
        return {"success": True}

    p(sl, "close_delta_neutral_legs", _dn)
    p(sl, "stop_volume_spot_cleanup", lambda *_a, max_base_size=None, **_k:
      f.closed.append(max_base_size) or {"success": True})
    _clean()
    try:
        yield f
    finally:
        _clean()


def test_a_leg_the_engine_never_saw_fill_is_closed(fills):
    """A market order's fill is learned from a later poll, and a stopped controller
    has none: only the order's tag is left of it."""
    fills.tag("0xlate_long")
    fills.indexed("0xlate_long", 0.5)
    assert fills.cleanup("dn")["success"]
    assert fills.closed == [{SPOT: 0.5}] and fills.rows() == [("0xlate_long", "long", 0.5)]


def test_a_short_leg_is_recorded_as_a_short(fills):
    fills.tag("0xlate_short")
    fills.indexed("0xlate_short", -0.5, PERP)
    assert fills.cleanup("dn")["success"] and fills.closed == [{PERP: -0.5}]


def test_an_order_nobody_can_account_for_is_not_flat(fills):
    fills.tag("0xlate_long")
    res = fills.cleanup("dn")
    assert not res["success"] and "could not confirm" in res["error"]


@pytest.mark.parametrize("strategy", ["dn", "vol"])
def test_a_close_that_is_not_recorded_yet_is_not_made_twice(fills, strategy):
    """The first cleanup sold the coins; its row has no size until the venue's fill is
    indexed. Selling again would take the user's own."""
    fills.row("0xlate_buy", "long", 0.5)
    fills.row("0xlate_sell", "short", None)
    assert not fills.cleanup(strategy, vol_open_base=0.5)["success"]
    fills.indexed("0xlate_sell", -0.5)
    fills.closed.clear()
    assert fills.cleanup(strategy, vol_open_base=0.5)["success"]
    assert fills.closed == [{SPOT: 0.0} if strategy == "dn" else 0.0]


def test_volume_sells_what_its_fills_say_not_what_the_old_state_says(fills):
    fills.row("0xlate_buy", "long", 0.5)
    assert fills.cleanup("vol", vol_open_base=9.0)["success"] and fills.closed == [0.5]


# -- the first Stop: its state is a copy from before the controller's last fills -------
def _stop(state):
    from src.nadobro.strategy import strategy_lifecycle as sl

    return sl.cleanup_strategy_positions(
        990188, NET, {"strategy": "vol", "product": "BTC", "strategy_session_id": 990188, **state})


def test_a_stop_does_not_sell_again_what_the_run_sold_after_its_state_was_saved(fills):
    fills.row("0xlate_buy", "long", 0.5)
    fills.row("0xlate_sell", "short", 0.5)
    assert _stop({"vol_open_base": 0.5})["success"] and fills.closed == [0.0]


def test_a_stop_waits_for_a_sell_whose_size_is_not_known_yet(fills):
    fills.row("0xlate_buy", "long", 0.5)
    fills.row("0xlate_sell", "short", None)
    res = _stop({"vol_open_base": 0.5})
    assert not res["success"] and "could not confirm" in res["error"].lower()
    assert fills.closed == [0.0], "its resting orders are still cancelled"


@pytest.mark.parametrize("strategy", ["dn", "vol"])
def test_a_sell_whose_reply_was_lost_is_not_made_twice(fills, strategy):
    fills.row("0xlate_buy", "long", 0.5)
    fills.row("0xlate_sell", "short", None, status="pending")
    assert not fills.cleanup(strategy, vol_open_base=0.5)["success"]


@pytest.mark.parametrize("recorded,sold", [(0.5, 0.5), (0.7, 0.7), (None, 0.5)])
def test_a_stop_still_sells_what_the_run_holds(fills, recorded, sold):
    """0.7: the buy filled further after the state was saved. Selling 0.5 left coins behind
    that nobody watches, under the words "Everything it bought is sold"."""
    if recorded:
        fills.row("0xlate_buy", "long", recorded)
    assert _stop({"vol_open_base": 0.5})["success"] and fills.closed == [sold]


def test_a_buy_that_filled_after_the_state_was_saved_is_sold(fills):
    fills.row("0xlate_buy", "long", 0.5)
    assert _stop({"vol_open_base": 0.0})["success"] and fills.closed == [0.5]


def test_a_sell_that_only_left_its_tag_is_not_made_twice(fills):
    """The engine ended before it read the fill, so no trades row exists for it."""
    fills.row("0xlate_buy", "long", 0.5)
    fills.tag("0xlate_buy")
    fills.tag("0xlate_sell")
    fills.indexed("0xlate_buy", 0.5)
    fills.indexed("0xlate_sell", -0.5)
    assert _stop({"vol_open_base": 0.5})["success"] and fills.closed == [0.0]
    assert fills.rows() == [("0xlate_buy", "long", 0.5), ("0xlate_sell", "short", 0.5)]


def test_a_sell_that_filled_further_than_recorded_counts_in_full(fills):
    fills.row("0xlate_buy", "long", 0.5)
    fills.row("0xlate_sell", "short", 0.2)
    fills.tag("0xlate_sell")
    fills.indexed("0xlate_sell", -0.4, asked=-0.5)
    assert _stop({"vol_open_base": 0.5})["success"] and fills.closed == [pytest.approx(0.1)]


@pytest.mark.parametrize("listed", [True, False])
def test_a_quote_that_never_filled_does_not_block_the_stop(fills, listed):
    fills.row("0xlate_buy", "long", 0.5)
    fills.tag("0xlate_quote")
    if listed:
        fills.indexed("0xlate_quote", 0, asked=-0.5)
    assert _stop({"vol_open_base": 0.5})["success"] and fills.closed == [0.5]


@pytest.mark.parametrize("unknown", ["archive", "book"])
def test_a_quote_nobody_can_account_for_sells_nothing(fills, unknown):
    fills.row("0xlate_buy", "long", 0.5)
    fills.tag("0xlate_quote")
    if unknown == "archive":
        fills.archive = None
    else:
        fills.off_book = False                   # it may still fill after our own sell
    res = _stop({"vol_open_base": 0.5})
    assert not res["success"] and "nothing was sold" in res["error"] and fills.closed == [0.0]
