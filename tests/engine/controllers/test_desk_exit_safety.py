"""Desk plans under a throttled venue, lost writes and positions closed elsewhere.

copydesk-09, -10, -13, -19, -20 and sameproductcontention-7. The rule behind all of
them: a triggered exit stays triggered, a request that was not confirmed is not
reported as done, and a plan only sells what it still owns.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.adapter.base import (
    AdapterError,
    AdapterOutcomeUnknown,
    AdapterThrottled,
    NadoOrder,
    OrderState,
)
from src.nadobro.engine.controllers import desk as desk_mod
from src.nadobro.engine.controllers.desk import PH_EXIT_WATCH
from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan
from src.nadobro.engine.types import OrderType, TradeType
from tests.engine._mock_nado import MockNadoAdapter
from tests.engine.controllers.test_desk_controller import make_desk, record, spot_market_plan, ticks

D = Decimal


class Venue(MockNadoAdapter):
    """Mock venue whose placements can be refused, and which logs reduce_only."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.refuse: list = []          # exceptions raised by the next placements
        self.empty_book = False         # an IOC is accepted and matches nothing
        self.zero_fills = 0
        self.lose_reply = 0             # placements that land, their reply lost, no digest
        self.reduce_only: list = []
        self.held_reads = 0

    async def place_order(self, pair, side, order_type, amount_base, price=None, leverage=1, reduce_only=False):
        if self.refuse:
            raise self.refuse.pop(0)
        self.reduce_only.append(reduce_only)
        if self.empty_book:
            self.zero_fills += 1
            return NadoOrder("empty", pair, side, order_type, amount_base, state=OrderState.CANCELLED)
        order = await super().place_order(pair, side, order_type, amount_base, price, leverage, reduce_only)
        if self.lose_reply:
            self.lose_reply -= 1
            raise AdapterOutcomeUnknown("reply lost")
        return order

    async def held_base(self, pair):
        self.held_reads += 1
        return await super().held_base(pair)


def perp(**kw):
    base = dict(algo="market", market="perp", product="ETH", side="buy", size_base=1.0, leverage=2,
                exits=ExitPlan(sl_pct=5.0))
    base.update(kw)
    return ExecutionPlan(**base)


def sells(v):
    return [o.amount_base for o in v.placed if o.side is TradeType.SELL]


async def armed(plan, **kw):
    """A desk whose plan has filled and is watching its exits."""
    v = Venue(mid=D(100), **kw)
    orch, c, store = make_desk(v, [record(plan)])
    await orch.spawn_controller(c)
    await ticks(orch, c, 3)
    run = c._runs[plan.plan_id]
    assert run.phase == PH_EXIT_WATCH
    c.consume_desk_events()
    return v, orch, c, store, run


def due(c):
    """Skip the wait between two exit attempts and two position reads."""
    for run in c._runs.values():
        run.next_exit_ts = run.next_held_ts = 0.0


# -- copydesk-09 --------------------------------------------------------------

def test_a_throttled_stop_is_sent_on_the_next_tick_even_if_the_price_bounced():
    async def body():
        v, orch, c, store, _ = await armed(perp())
        v.set_mid(94)
        v.refuse = [AdapterThrottled("budget")]
        await ticks(orch, c, 1)
        assert store["finished"] == [] and sells(v) == []
        v.set_mid(99)                                  # back above the stop
        await ticks(orch, c, 3)
        assert sells(v) == [D(1)]
        types = [e["type"] for e in c.consume_desk_events()]
        assert types.count("exit_triggered") == 1 and "plan_completed" in types

    asyncio.run(body())


def test_a_rejected_stop_is_retried_and_only_then_given_up_loudly():
    async def body():
        v, orch, c, store, _ = await armed(perp())
        v.set_mid(94)
        v.refuse = [AdapterError("no")] * 3            # one spawn = three quick attempts
        await ticks(orch, c, 1)
        assert store["finished"] == []
        assert [e["type"] for e in c.consume_desk_events()] == ["exit_triggered", "exit_retry"]
        await ticks(orch, c, 1)
        assert sells(v) == []                          # backing off
        due(c)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

        v, orch, c, store, _ = await armed(perp())
        v.set_mid(94)
        v.refuse = [AdapterError("no")] * 1000
        for _ in range(desk_mod.EXIT_MAX_TRIES):
            assert store["finished"] == []
            due(c)
            await ticks(orch, c, 1)
        assert store["finished"][0][1] == "failed" and "manually" in store["finished"][0][2]

    asyncio.run(body())


def test_a_spot_exit_whose_outcome_is_unknown_is_never_sent_twice():
    async def body():
        v, orch, c, store, _ = await armed(spot_market_plan(exits=ExitPlan(sl_pct=5.0)))
        v.set_mid(94)
        v.refuse = [AdapterOutcomeUnknown("reply lost")]
        await ticks(orch, c, 1)
        due(c)
        await ticks(orch, c, 3)
        assert sells(v) == []
        assert store["finished"][0][1] == "failed" and "unknown" in store["finished"][0][2]

    asyncio.run(body())


def test_a_throttled_entry_waits_and_is_placed_once():
    async def body():
        v = Venue(mid=D(100))
        plan = spot_market_plan()
        orch, c, store = make_desk(v, [record(plan)])
        v.refuse = [AdapterThrottled("budget")] * 2
        await orch.spawn_controller(c)
        await ticks(orch, c, 2)
        assert store["finished"] == [] and v.placed == []
        # Nothing reached the venue, so a restart here must not call it ambiguous.
        assert store["checkpoints"][plan.plan_id]["entry_started"] is False
        await ticks(orch, c, 3)
        assert [o.amount_base for o in v.placed] == [D(1)]
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_an_entry_throttled_for_minutes_is_given_up_not_filled_at_any_later_price():
    async def body():
        v = Venue(mid=D(100))
        plan = spot_market_plan()
        orch, c, store = make_desk(v, [record(plan)])
        v.refuse = [AdapterThrottled("budget")] * 2
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        c._runs[plan.plan_id].entry_wait_since -= desk_mod.ENTRY_WAIT_S + 1
        await ticks(orch, c, 1)
        assert store["finished"][0][1] == "failed" and v.placed == []

    asyncio.run(body())


def test_a_stop_that_finds_an_empty_book_keeps_trying_until_there_is_one():
    async def body():
        v, orch, c, store, run = await armed(perp())
        v.set_mid(94)
        v.empty_book = True
        for _ in range(3 * desk_mod.EXIT_MAX_TRIES):
            due(c)
            await ticks(orch, c, 1)
        assert store["finished"] == [] and v.zero_fills > desk_mod.EXIT_MAX_TRIES
        assert [e["type"] for e in c.consume_desk_events()] == ["exit_triggered", "exit_retry"]
        assert run.exit_delay == desk_mod.EXIT_BACKOFF_CAP_S
        v.empty_book = False
        due(c)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_stop_waits_for_a_closed_spot_market_without_using_up_its_tries():
    async def body():
        gate = {"open": True}
        v, plan = Venue(mid=D(100)), spot_market_plan(exits=ExitPlan(sl_pct=5.0))
        orch, c, store = make_desk(v, [record(plan)], spot_open=lambda: gate["open"])
        await orch.spawn_controller(c)
        await ticks(orch, c, 3)
        c.consume_desk_events()
        gate["open"] = False
        v.set_mid(94)
        v.refuse = [AdapterError("market closed")] * 1000
        for _ in range(2 * desk_mod.EXIT_MAX_TRIES):
            due(c)
            await ticks(orch, c, 1)
        assert store["finished"] == [] and len(v.refuse) == 1000
        assert [e["type"] for e in c.consume_desk_events()] == ["exit_triggered", "exit_retry"]
        gate["open"], v.refuse = True, []
        due(c)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

    asyncio.run(body())


# -- a perp close whose reply was lost, with no digest to ask by ----------------

async def lost_close(*, landed, held=5):
    """The user holds ``held`` ETH long, 1 of it from the plan. The stop's close is
    sent, and its reply is lost."""
    v, orch, c, store, run = await armed(perp(), venue_held={"ETH-PERP": 0})
    v.venue_held["ETH-PERP"] = D(held)
    v.set_mid(94)
    if landed:
        v.lose_reply = 1
    else:
        v.refuse = [AdapterOutcomeUnknown("reply lost")]
    await ticks(orch, c, 1)
    due(c)
    return v, orch, c, store, run


def test_a_perp_close_that_landed_without_a_reply_is_not_sent_again():
    async def body():
        v, orch, c, store, _ = await lost_close(landed=True)
        await ticks(orch, c, 3)
        assert sells(v) == [D(1)] and v.venue_held["ETH-PERP"] == D(4)
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_perp_close_that_never_landed_is_sent_once_that_is_certain():
    async def body():
        v, orch, c, store, run = await lost_close(landed=False)
        for _ in range(3):
            due(c)
            await ticks(orch, c, 1)
        assert sells(v) == [] and store["finished"] == []     # it may still land
        run.exit_ts -= desk_mod.EXIT_UNKNOWN_S
        due(c)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)] and v.venue_held["ETH-PERP"] == D(4)
        assert store["finished"][0][1] == "completed"

        # Nothing but the plan's own coins there: a second close cannot hurt, so
        # the stop does not wait.
        v, orch, c, store, _ = await lost_close(landed=False, held=1)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_lost_perp_close_that_cannot_be_checked_is_not_sent_again():
    async def body():
        v, orch, c, store, _ = await lost_close(landed=True)
        del v.venue_held["ETH-PERP"]                   # unreadable, which is not "flat"
        for _ in range(5):
            due(c)
            await ticks(orch, c, 1)
        assert sells(v) == [D(1)] and store["finished"] == []
        assert "exit_retry" in [e["type"] for e in c.consume_desk_events()]
        v.venue_held["ETH-PERP"] = D(7)                # the user bought more meanwhile
        due(c)
        await ticks(orch, c, 1)
        assert sells(v) == [D(1)]
        assert store["finished"][0][1] == "failed" and "unknown" in store["finished"][0][2]

    asyncio.run(body())


def test_a_lost_perp_close_is_checked_by_a_rebuilt_session_too():
    async def body():
        v, orch, c, store, run = await lost_close(landed=True)
        rec = record(run.plan, status="running", state=store["checkpoints"][run.plan.plan_id])
        orch2, c2, store2 = make_desk(v, [rec])
        await orch2.spawn_controller(c2)
        await ticks(orch2, c2, 4)
        assert sells(v) == [D(1)] and store2["finished"][0][1] == "completed"

    asyncio.run(body())


# -- copydesk-10 --------------------------------------------------------------

def test_a_spot_exit_is_sent_as_a_reducing_order():
    """reduce_only is what makes the adapter clamp to the balance and never grow."""
    async def body():
        v, orch, c, store, _ = await armed(spot_market_plan(size_base=0.04, exits=ExitPlan(sl_pct=5.0)))
        v.set_mid(94)
        await ticks(orch, c, 2)
        assert v.reduce_only == [False, True] and sells(v) == [D("0.04")]
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_spot_exit_clamped_to_the_balance_ends_when_the_balance_is_gone():
    async def body():
        class Clamping(Venue):
            async def place_order(self, pair, side, order_type, amount_base, price=None, leverage=1, reduce_only=False):
                if reduce_only:
                    amount_base = min(amount_base, self.venue_held[pair])
                    if amount_base <= 0:
                        raise AdapterError("venue balance is 0")
                return await super().place_order(pair, side, order_type, amount_base, price, leverage, reduce_only)

        plan = spot_market_plan(exits=ExitPlan(sl_pct=5.0))
        v = Clamping(mid=D(100), venue_held={"ETH-SPOT": 0})
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 2)
        v.venue_held["ETH-SPOT"] = D("0.6")            # the user sold 0.4 themselves
        v.set_mid(94)
        for _ in range(5):
            due(c)
            await ticks(orch, c, 1)
        assert sells(v) == [D("0.6")]
        assert [f[1] for f in store["finished"]] == ["completed"]

    asyncio.run(body())


# -- copydesk-20 --------------------------------------------------------------

def _failing_finish(c, store, times):
    real, left = c._finish, {"n": times}

    async def finish(plan_id, status, error):
        if left["n"]:
            left["n"] -= 1
            raise RuntimeError("db down")
        await real(plan_id, status, error)

    c._finish = finish


def test_a_lost_completed_write_does_not_sell_twice():
    async def body():
        v, orch, c, store, _ = await armed(spot_market_plan(exits=ExitPlan(sl_pct=5.0)))
        _failing_finish(c, store, 2)
        v.set_mid(94)
        await ticks(orch, c, 5)
        assert sells(v) == [D(1)]
        assert [f[1] for f in store["finished"]] == ["completed"]
        types = [e["type"] for e in c.consume_desk_events()]
        assert types == ["exit_triggered", "plan_completed"]

    asyncio.run(body())


def test_a_session_rebuilt_before_the_completed_write_does_not_sell_twice():
    async def body():
        v, orch, c, store, _ = await armed(spot_market_plan(exits=ExitPlan(sl_pct=5.0)))
        _failing_finish(c, store, 99)
        v.set_mid(94)
        await ticks(orch, c, 3)
        plan = store["records"][0]["plan"]
        rec = record(plan, status="running", state=store["checkpoints"][plan.plan_id])
        orch2, c2, store2 = make_desk(v, [rec])
        await orch2.spawn_controller(c2)
        await ticks(orch2, c2, 3)
        assert sells(v) == [D(1)] and store2["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_lost_failed_write_does_not_rearm_the_plan():
    async def body():
        v, orch, c, store, _ = await armed(perp())
        _failing_finish(c, store, 1)
        v.set_mid(94)
        v.refuse = [AdapterError("no")] * (3 * desk_mod.EXIT_MAX_TRIES)
        for _ in range(desk_mod.EXIT_MAX_TRIES + 3):
            due(c)
            await ticks(orch, c, 1)
        assert sells(v) == [] and [f[1] for f in store["finished"]] == ["failed"]

    asyncio.run(body())


# -- copydesk-13 --------------------------------------------------------------

def limit(**kw):
    base = dict(algo="limit", market="perp", product="ETH", side="buy", size_base=1.0, leverage=2,
                limit_price=95.0, exits=ExitPlan(sl_pct=5.0))
    base.update(kw)
    return ExecutionPlan(**base)


def test_a_resting_entry_is_on_record_as_soon_as_it_is_placed():
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        first = next(s for s, placed in store["checkpoint_log"] if placed)
        assert [(o["digest"], o["trading_pair"]) for o in first["open_orders"]] == [("ord-1", "ETH-PERP")]

    asyncio.run(body())


def test_an_unconfirmed_cancel_is_not_reported_as_pulled_and_stays_on_record():
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        c.consume_desk_events()
        v.fail_on, v.fail_remaining = {"cancel_order"}, 3
        store["records"] = []
        await ticks(orch, c, 1)
        assert [e["type"] for e in c.consume_desk_events()] == ["cancel_unconfirmed"]
        assert [o["digest"] for o in store["checkpoints"][plan.plan_id]["open_orders"]] == ["ord-1"]

    asyncio.run(body())


def test_a_confirmed_cancel_clears_the_record():
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        c.consume_desk_events()
        store["records"] = []
        await ticks(orch, c, 1)
        assert v.cancelled == ["ord-1"]
        assert [e["type"] for e in c.consume_desk_events()] == ["plan_cancelled"]
        assert store["checkpoints"][plan.plan_id]["open_orders"] == []

    asyncio.run(body())


@pytest.mark.parametrize("filled", [D(0), D("0.4")])
def test_a_cancelled_plan_trades_no_more_while_its_record_cannot_be_written(filled):
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        if filled:
            v.fill_order("ord-1", amount=filled, partial=True)
        c.consume_desk_events()
        real = c._checkpoint

        async def down(*_a):
            raise RuntimeError("db down")

        c._checkpoint = down
        store["records"] = []
        v.set_mid(80)                                  # below the stop
        await ticks(orch, c, 4)
        assert v.cancelled == ["ord-1"] and sells(v) == [] and store["finished"] == []
        assert c.consume_desk_events() == []
        c._checkpoint = real
        await ticks(orch, c, 2)
        assert [e["type"] for e in c.consume_desk_events()] == ["plan_cancelled"]
        assert sells(v) == [] and store["finished"] == [] and not c.has_runs
        saved = store["checkpoints"][plan.plan_id]
        assert saved["open_orders"] == [] and D(saved["filled_base"]) == filled

    asyncio.run(body())


def test_an_expired_limit_is_not_finished_while_its_order_may_still_rest():
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        c._runs[plan.plan_id].deadline_ts = 1.0
        v.fail_on, v.fail_remaining = {"cancel_order"}, 3
        await ticks(orch, c, 1)
        assert store["finished"] == []                 # still live on the venue
        await ticks(orch, c, 1)
        assert v.cancelled == ["ord-1"] and store["finished"][0][1] == "failed"

    asyncio.run(body())


def test_stopping_the_session_records_what_could_not_be_pulled():
    async def body():
        v, plan = Venue(mid=D(100)), limit()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        v.fail_on, v.fail_remaining = {"cancel_order"}, 99
        await orch.stop_controller(c.id)
        assert [o["digest"] for o in store["checkpoints"][plan.plan_id]["open_orders"]] == ["ord-1"]

    asyncio.run(body())


def test_a_twap_does_not_resume_over_a_slice_that_may_still_rest():
    async def body():
        v = Venue(mid=D(100))
        plan = ExecutionPlan(algo="twap", market="perp", product="ETH", side="buy", size_base=1.0,
                             duration_minutes=10, interval_seconds=60, exec_mode="maker")
        old = await v.place_order("ETH-PERP", TradeType.BUY, OrderType.LIMIT_MAKER, D("0.1"), D(99))
        v.fill_order(old.id, amount=D("0.04"), partial=True)
        state = {"entry_started": True, "entry_done": False, "filled_base": "0", "filled_quote": "0",
                 "fees": "0", "target_quote": "100",
                 "open_orders": [{"digest": old.id, "trading_pair": "ETH-PERP", "side": "BUY",
                                  "order_type": "LIMIT_MAKER", "amount_base": "0.1", "price": "99",
                                  "filled_base": "0", "filled_quote": "0", "leg": "entry"}]}
        orch, c, _store = make_desk(v, [record(plan, status="running", state=state)])
        v.fail_on, v.fail_remaining = {"cancel_order"}, 1
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        assert len(v.placed) == 1                      # cancel not confirmed: hold
        await ticks(orch, c, 1)
        assert v.cancelled == [old.id] and len(v.placed) == 2
        assert c._runs[plan.plan_id].prior_base == D("0.04")

    asyncio.run(body())


# -- sameproductcontention-7 --------------------------------------------------

def test_the_plan_ends_when_its_position_was_closed_elsewhere():
    async def body():
        v, orch, c, store, _ = await armed(perp(), venue_held={"ETH-PERP": 0})
        v.venue_held["ETH-PERP"] = D(0)
        due(c)
        await ticks(orch, c, 1)
        assert store["finished"] == []                 # one flat read is not enough
        due(c)
        await ticks(orch, c, 1)
        assert store["finished"][0][1] == "cancelled"
        assert [e["type"] for e in c.consume_desk_events()] == ["position_closed"]
        v.venue_held["ETH-PERP"] = D(5)                # someone else's long
        v.set_mid(90)
        await ticks(orch, c, 3)
        assert sells(v) == []

    asyncio.run(body())


@pytest.mark.parametrize("held", [D(0), D(-3)])
def test_a_triggered_stop_sells_nothing_when_the_position_is_gone(held):
    async def body():
        v, orch, c, store, run = await armed(perp(), venue_held={"ETH-PERP": 0})
        v.venue_held["ETH-PERP"] = held
        run.next_held_ts = 9e18
        v.set_mid(94)
        await ticks(orch, c, 3)
        assert sells(v) == [] and store["finished"][0][1] == "cancelled"

    asyncio.run(body())


def test_a_stop_never_sells_more_than_is_still_held():
    async def body():
        v, orch, c, store, run = await armed(perp(), venue_held={"ETH-PERP": 0})
        v.venue_held["ETH-PERP"] = D("0.3")
        v.set_mid(94)
        await ticks(orch, c, 5)
        assert sells(v) == [D("0.3")] and store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_an_unreadable_position_never_disarms_or_delays_the_stop():
    async def body():
        v, orch, c, store, _ = await armed(perp())     # held_base -> None (unknown)
        for _ in range(5):
            due(c)
            await ticks(orch, c, 1)
        assert store["finished"] == []
        v.set_mid(94)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)]

    asyncio.run(body())


def test_a_position_read_that_lags_the_fill_does_not_end_the_plan():
    async def body():
        v = Venue(mid=D(100))
        plan = perp()
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 2)
        v.venue_held["ETH-PERP"] = D(0)                # readable, not caught up yet
        for _ in range(4):
            due(c)
            await ticks(orch, c, 1)
        assert store["finished"] == []
        v.set_mid(94)
        await ticks(orch, c, 2)
        assert sells(v) == [D(1)]

    asyncio.run(body())


def test_the_position_is_not_read_on_every_tick():
    async def body():
        v, orch, c, _store, _ = await armed(perp(), venue_held={"ETH-PERP": 0})
        before = v.held_reads
        await ticks(orch, c, 10)
        assert v.held_reads - before <= 1

    asyncio.run(body())


# -- copydesk-19 --------------------------------------------------------------

def test_a_twap_given_in_coins_trades_that_many_coins_when_the_price_moves():
    async def body():
        v = Venue(mid=D(2500))
        plan = ExecutionPlan(algo="twap", market="perp", product="ETH", side="buy", size_base=10.0,
                             duration_minutes=10, interval_seconds=60)
        orch, c, store = make_desk(v, [record(plan)])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        ex = orch.get(c._runs[plan.plan_id].entry_exec_id)
        for i in range(1, 10):
            v.set_mid(2500 - 25 * i)
            ex.start_ts -= 60
            await ticks(orch, c, 1)
        await ticks(orch, c, 1)
        assert sum(o.amount_base for o in v.placed) == D(10)
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_suspended_coin_twap_resumes_only_the_missing_coins():
    async def body():
        gate = {"open": True}
        v = Venue(mid=D(100))
        plan = ExecutionPlan(algo="twap", market="spot", product="QQQX", side="buy", size_base=10.0,
                             duration_minutes=10, interval_seconds=60)
        orch, c, _store = make_desk(v, [record(plan)], spot_open=lambda: gate["open"])
        await orch.spawn_controller(c)
        await ticks(orch, c, 1)
        gate["open"] = False
        await ticks(orch, c, 1)
        gate["open"] = True
        v.set_mid(50)
        await ticks(orch, c, 2)
        ex = orch.get(c._runs[plan.plan_id].entry_exec_id)
        assert ex.config.total_amount_base == D(9) and ex.config.total_duration == 540.0

    asyncio.run(body())


# -- a tick cut short while an order was being sent ----------------------------

@pytest.mark.parametrize("leg", ["entry", "exit"])
def test_a_send_that_was_cut_short_is_not_repeated(leg):
    """The scheduler's timeout can land inside the placement: it may be live."""
    async def body():
        plan = spot_market_plan(exits=ExitPlan(sl_pct=5.0))
        if leg == "exit":
            v, orch, c, store, _ = await armed(plan)
            v.set_mid(94)
        else:
            v = Venue(mid=D(100))
            orch, c, store = make_desk(v, [record(plan)])
            await orch.spawn_controller(c)
        placed = len(v.placed)
        v.refuse = [asyncio.CancelledError()]
        with pytest.raises(asyncio.CancelledError):
            await ticks(orch, c, 1)
        await ticks(orch, c, 3)
        assert len(v.placed) == placed
        assert store["finished"][0][1] == "failed" and "unknown" in store["finished"][0][2]

    asyncio.run(body())
