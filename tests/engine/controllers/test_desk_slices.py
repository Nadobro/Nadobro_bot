"""Desk TWAPs that stay at the confirmed size, book every fill, and never leave two
slices out; and exit prices that make no sense for the entry.

copydesk-01-twap-slice-min-notional, copydesk-11-twap-taker-fills-lost,
mmengine-twap-taker-fills-lost, mmengine-twap-places-after-failed-cancel,
copydesk-21-desk-tpsl-side-unchecked.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.adapter.base import AdapterError, AdapterOutcomeUnknown, AdapterThrottled
from src.nadobro.engine.controllers import desk as desk_mod
from src.nadobro.engine.controllers.desk import PH_EXIT_WATCH
from src.nadobro.engine.desk_plan import (
    EntryTrigger, ExecutionPlan, ExitPlan, fit_interval, min_slice_usd, twap_slice_count, validate_plan,
)
from src.nadobro.engine.executors import twap_executor as tw
from src.nadobro.engine.executors.twap_executor import TWAPExecutor, TWAPExecutorConfig
from src.nadobro.engine.types import CloseType, OrderType, TradeType
from tests.engine._late_venue import LateVenue
from tests.engine.controllers.test_desk_controller import make_desk, record, ticks

D = Decimal
PAIR = "ETH-PERP"


class Slices(LateVenue):
    """LateVenue with scripted placement and cancel failures."""

    def __init__(self, min_notional=1, **kw):
        super().__init__(min_notional=D(min_notional), **kw)
        self.refuse: list = []
        self.cancel_down = False

    async def place_order(self, *a, **kw):
        if self.refuse:
            exc = self.refuse.pop(0)
            if exc is not None:
                raise exc
        return await super().place_order(*a, **kw)

    async def cancel_order(self, order_id):
        if self.cancel_down:
            raise AdapterError("cancel down")
        return await super().cancel_order(order_id)

    def usd(self):
        return [o.amount_base * D(100) for o in self.placed]


def twap(v, quote=None, base=None, n=5, mode="TAKER", side=TradeType.BUY):
    cfg = TWAPExecutorConfig(PAIR, side, D(quote or base * 100), n * 20, 20, mode=mode,
                             total_amount_base=D(base) if base else None)
    return TWAPExecutor(cfg, user_id=1, controller_id="c", adapter=v)


async def run_out(ex, slots, step=20):
    for _ in range(slots):
        ex.start_ts -= step
        await ex.on_tick()


# -- copydesk-01: the size --------------------------------------------------------

@pytest.mark.parametrize("quote,n", [(500, 120), (100, 20), (333, 7), (150, 40)])
def test_slices_under_the_minimum_are_merged_and_the_total_stays(quote, n):
    async def body():
        v = Slices(min_notional=100, mid=100)
        ex = twap(v, quote=quote, n=n)
        await ex.on_create()
        await run_out(ex, n + 1)
        assert ex.is_terminated
        assert all(u >= 100 for u in v.usd()) and sum(v.usd()) == D(quote)

    asyncio.run(body())


def test_a_coin_twap_sends_exactly_its_coins_whatever_the_lot():
    async def body():
        v = Slices(mid=100)
        ex = twap(v, base=1, n=7)
        await ex.on_create()
        await run_out(ex, 8)
        assert len(v.placed) == 7 and v.bought() == D(1)

    asyncio.run(body())


def test_a_throttled_slice_goes_out_later_and_the_total_stays():
    async def body():
        v = Slices(mid=100)
        ex = twap(v, quote=500)
        await ex.on_create()
        v.refuse = [AdapterThrottled("budget")]
        ex.start_ts -= 20
        with pytest.raises(AdapterThrottled):
            await ex.on_tick()
        await run_out(ex, 5)
        assert sum(v.usd()) == D(500) and ex.filled_quote == D(500)

    asyncio.run(body())


def test_the_plan_is_fitted_to_the_minimum():
    # $500 over an hour every 30s is 120 slices of $4.17; Nado wants $100.
    floor = min_slice_usd(100, 0.001, 2500)
    every = fit_interval(3600, 30, 500, floor)
    assert twap_slice_count(3600, every) == 4 and every == 900
    assert fit_interval(3600, 30, 500_000, floor) == 30
    assert twap_slice_count(3600, fit_interval(3600, 30, 101, floor)) == 1
    for n in range(1, 2001):
        assert twap_slice_count(3600, 3600 / n) == n


def _twap_plan(**kw):
    base = dict(algo="twap", market="perp", product="ETH", side="buy", size_quote=500.0, leverage=2,
                duration_minutes=10, interval_seconds=60)
    base.update(kw)
    return ExecutionPlan(**base)


def _problems(plan, mid=2500.0, **kw):
    return validate_plan(plan, perp_symbols={"ETH"}, spot_symbols={"ETH"}, mid_price=mid, **kw)


def test_a_total_under_the_minimum_is_refused():
    assert _problems(_twap_plan(size_quote=99.0), min_notional_usd=100)
    assert not _problems(_twap_plan(size_quote=103.0), min_notional_usd=100, lot=0.001)
    # $100 is 0.04 ETH at 2500, but 0.041 lots of 0.001 at 2400 are only $98.4.
    assert "rounded down" in _problems(_twap_plan(size_quote=100.0), mid=2400.0,
                                       min_notional_usd=100, lot=0.001)[0]


def test_the_desk_never_lets_an_opening_order_grow():
    from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta

    class Client:
        def __init__(self):
            self.calls = []

        def place_market_order(self, *a, **kw):
            self.calls.append(kw)
            return {"success": True, "digest": "0x1"}

        def place_limit_order(self, *a, **kw):
            self.calls.append(kw)
            return {"success": True, "digest": "0x2"}

    async def body():
        client = Client()
        a = NadoAdapter(client, {PAIR: ProductMeta(4, D("0.1"), D("0.001"), D(100), is_perp=True)})
        make_desk(a, [])
        await a.place_order(PAIR, TradeType.BUY, OrderType.MARKET, D("0.01"))
        await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT, D("0.01"), D(100))
        assert [c["never_grow"] for c in client.calls] == [True, True]
        assert a._cycle_openings == 2                  # they still count as openings

    asyncio.run(body())


# -- copydesk-11 / mmengine-twap-taker-fills-lost ------------------------------------

def test_fills_listed_after_the_placement_are_booked():
    async def body():
        v = Slices(mid=100)
        v.hide_next = 5
        ex = twap(v, quote=500)
        await ex.on_create()
        await run_out(ex, 5)
        assert ex.filled_base == 0 and not ex.is_terminated
        v.unlisted.clear()
        await ex.on_tick()
        assert ex.is_terminated and ex.close_type is CloseType.COMPLETED
        assert ex.filled_base == D(5) and len(v.placed) == 5

    asyncio.run(body())


def test_the_end_does_not_wait_for_ever_and_hands_the_open_orders_on():
    async def body():
        v = Slices(mid=100)
        v.hide_next = 1
        ex = twap(v, quote=100, n=1)
        await ex.on_create()
        await ex.on_tick()
        assert not ex.is_terminated
        ex._finish_since -= tw.SETTLE_WAIT_S + 1
        await ex.on_tick()
        assert ex.is_terminated and len(ex.open_orders) == 1
        v.unlisted.clear()
        await ex.on_stop()
        assert ex.open_orders == [] and ex.filled_base == D(1)
        assert v.cancelled == []                       # a market order never rests

    asyncio.run(body())


def test_an_unreadable_status_or_price_does_not_end_the_twap():
    async def body():
        v = Slices(mid=100)
        v.hide_next = 1
        ex = twap(v, quote=500)
        await ex.on_create()
        v.price_down = v.status_down = True
        await run_out(ex, 2)
        assert not ex.is_terminated and len(v.placed) == 1
        v.price_down = v.status_down = False
        v.unlisted.clear()
        await run_out(ex, 3)
        assert ex.is_terminated and ex.filled_base == D(5)

    asyncio.run(body())


async def _desk(plan, v):
    orch, c, store = make_desk(v, [record(plan)])
    await orch.spawn_controller(c)
    await ticks(orch, c, 1)
    run = c._runs.get(plan.plan_id)
    return orch, c, store, run, orch.get(run.entry_exec_id) if run and run.entry_exec_id else None


def _events(c):
    return [e["type"] for e in c.consume_desk_events()]


def test_a_desk_twap_arms_its_stop_on_what_it_really_bought():
    async def body():
        v = Slices(mid=100)
        v.hide_next = 10
        plan = _twap_plan(size_quote=1000.0, exits=ExitPlan(sl_pct=5.0))
        orch, c, store, run, ex = await _desk(plan, v)
        for _ in range(10):
            ex.start_ts -= 60
            await ticks(orch, c, 1)
        assert store["finished"] == [] and len(v.placed) == 10
        assert len(store["checkpoints"][plan.plan_id]["open_orders"]) == 10
        v.unlisted.clear()
        await ticks(orch, c, 3)
        assert run.phase == PH_EXIT_WATCH and run.prior_base == D(10)
        assert store["checkpoints"][plan.plan_id]["open_orders"] == []
        v.set_mid(94)
        await ticks(orch, c, 2)
        assert v.sold() == D(10)

    asyncio.run(body())


@pytest.mark.parametrize("known", [True, False])
def test_fills_that_stay_unreadable_are_reported_not_called_nothing(known):
    async def body():
        v = Slices(mid=100)
        v.hide_next = 0 if known else 1
        plan = _twap_plan(size_quote=200.0, duration_minutes=2, exits=ExitPlan(sl_pct=5.0))
        orch, c, store, run, ex = await _desk(plan, v)
        v.hide_next = 1
        ex.start_ts -= 60
        await ticks(orch, c, 1)
        ex._finish_since -= tw.SETTLE_WAIT_S + 1
        await ticks(orch, c, 1)
        assert store["finished"] == []
        run.unsettled_since -= desk_mod.FILLS_WAIT_S + 1
        await ticks(orch, c, 1)
        seen = _events(c)
        if known:
            assert "entry_unread" in seen and run.phase == PH_EXIT_WATCH and run.prior_base == D(1)
        else:
            assert "plan_failed" in seen and "could not be read" in store["finished"][0][2]
            # The runner's sweep goes on from these.
            assert len(store["checkpoints"][plan.plan_id]["open_orders"]) == 2

    asyncio.run(body())


def test_a_refused_later_slice_ends_the_entry_with_a_message_and_keeps_the_stop():
    async def body():
        v = Slices(mid=100)
        orch, c, _store, run, ex = await _desk(_twap_plan(exits=ExitPlan(sl_pct=5.0)), v)
        v.refuse = [AdapterError("no")] * 3
        ex.start_ts -= 60
        await ticks(orch, c, 2)
        assert "entry_cut" in _events(c) and run.phase == PH_EXIT_WATCH

    asyncio.run(body())


def test_a_slice_of_unknown_outcome_is_never_bought_again():
    async def body():
        gate = {"open": True}
        v = Slices(mid=100)
        plan = _twap_plan(market="spot", leverage=None)
        orch, c, store = make_desk(v, [record(plan)], spot_open=lambda: gate["open"])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        run = c._runs[plan.plan_id]
        v.refuse = [asyncio.CancelledError()]
        orch.get(run.entry_exec_id).start_ts -= 60
        with pytest.raises(asyncio.CancelledError):
            await ticks(orch, c, 1)
        gate["open"] = False
        await ticks(orch, c, 1)
        gate["open"] = True
        await ticks(orch, c, 2)
        assert orch.get(run.entry_exec_id).config.total_amount_quote == D(400)
        assert D(store["checkpoints"][plan.plan_id]["unread"]) == D(50)

    asyncio.run(body())


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), AdapterOutcomeUnknown("lost")])
def test_a_first_slice_of_unknown_outcome_ends_the_plan(exc):
    async def body():
        v = Slices(mid=100)
        v.refuse = [exc]
        plan = _twap_plan()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        try:
            await ticks(orch, c, 1)
        except asyncio.CancelledError:
            pass
        await ticks(orch, c, 3)
        assert v.placed == [] and "unknown" in store["finished"][0][2]

    asyncio.run(body())


# -- mmengine-twap-places-after-failed-cancel -----------------------------------------

def test_no_maker_slice_is_placed_while_the_last_one_may_rest():
    async def body():
        v = Slices(mid=100)
        ex = twap(v, quote=500, mode="MAKER")
        await ex.on_create()
        v.cancel_down = True
        await run_out(ex, 2)
        assert len(v.placed) == 1 and not ex.is_terminated
        v.cancel_down = False
        await ex.on_tick()
        assert len(v.placed) == 2 and v.placed[0].id in v.cancelled
        assert ex.current_index == 2 and ex.lost_slices == 2

    asyncio.run(body())


def test_a_maker_slice_that_filled_during_the_failed_cancel_is_booked():
    async def body():
        v = Slices(mid=100)
        ex = twap(v, quote=500, mode="MAKER")
        await ex.on_create()
        v.cancel_down = True
        await run_out(ex, 1)
        v.fill_order(v.placed[0].id, price=D(100))
        await ex.on_tick()
        assert ex.filled_base == D(1) and len(v.placed) == 2 and ex.lost_slices == 0

    asyncio.run(body())


# -- copydesk-21: exit prices -----------------------------------------------------------

def _priced(side="buy", mid=100.0, algo="market", **kw):
    exits = ExitPlan(tp_price=kw.pop("tp", None), sl_price=kw.pop("sl", None))
    return validate_plan(
        ExecutionPlan(algo=algo, market="perp", product="ETH", side=side, size_base=1.0, exits=exits, **kw),
        perp_symbols={"ETH"}, spot_symbols=set(), mid_price=mid)


@pytest.mark.parametrize("ok,kw", [
    (True, dict(tp=110, sl=90)),
    (False, dict(sl=110)),
    (False, dict(tp=90)),
    (False, dict(sl=100)),
    (True, dict(side="sell", tp=90, sl=110)),
    (False, dict(side="sell", sl=90)),
    (False, dict(side="sell", tp=110)),
    # The limit is the entry, not today's price.
    (True, dict(algo="limit", limit_price=80.0, tp=90, sl=70)),
    (False, dict(algo="limit", limit_price=80.0, sl=85)),
    # So is the trigger.
    (True, dict(entry_trigger=EntryTrigger("price_above", price=120.0), sl=110, tp=130)),
    (False, dict(entry_trigger=EntryTrigger("price_below", price=80.0), sl=90)),
    (True, dict(entry_trigger=EntryTrigger("price_cross", price=80.0), sl=75, tp=90)),
    (True, dict(entry_trigger=EntryTrigger("pct_move", pct=-10.0), sl=85, tp=95)),
    (True, dict(sl=110, mid=None)),                    # no price: the caller refuses that itself
])
def test_exit_prices_must_be_on_the_right_side_of_the_entry(ok, kw):
    assert (_priced(**kw) == []) is ok


def test_a_plan_whose_stop_was_passed_before_it_starts_places_nothing():
    async def body():
        v = Slices(mid=85)
        plan = _twap_plan(algo="market", exits=ExitPlan(sl_price=90.0))
        _orch, _c, store, _run, _ex = await _desk(plan, v)
        assert v.placed == [] and store["finished"][0][1] == "failed"
        assert "Stop-loss" in store["finished"][0][2]

    asyncio.run(body())
