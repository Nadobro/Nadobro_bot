"""Desk plans on a market a strategy or a copy trades too (ownership-P3, ownership-P4).

The account has one net position per market. ``others`` is what the user's strategies
and copies hold of it: the plan's own part is the net without them.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.controllers import desk as desk_mod
from src.nadobro.engine.types import TradeType
from tests.engine.controllers.test_desk_controller import make_desk, record, ticks
from tests.engine.controllers.test_desk_exit_safety import Venue, due, perp, sells

D = Decimal
PAIR = "ETH-PERP"


async def shared(plan, *, others, before=0):
    """The plan filled on top of ``before``; ``others`` of the net is a strategy's."""
    v = Venue(mid=D(100), venue_held={PAIR: D(before)})
    orch, c, store = make_desk(v, [record(plan)])
    owners = {"base": D(others)}

    async def others_base(pair):
        assert pair == PAIR
        if owners["base"] is None:
            raise RuntimeError("db down")
        return owners["base"]

    c._others_base = others_base
    await orch.spawn_controller(c)
    await ticks(orch, c, 3)
    c.consume_desk_events()
    c._runs[plan.plan_id].watch_since = 0.0            # the entry was a while ago

    async def step(n=1):
        for _ in range(n):
            due(c)
            await ticks(orch, c, 1)

    return v, c, store, owners, step


def kinds(c):
    return [e["type"] for e in c.consume_desk_events()]


@pytest.fixture
def sure_at_once(monkeypatch):
    monkeypatch.setattr(desk_mod, "SHARED_CONFIRM_S", 0.0)


# -- ownership-P3 -------------------------------------------------------------

@pytest.mark.parametrize("side,others", [("buy", -1), ("sell", 1), ("buy", -3)])
def test_a_net_that_a_strategy_cancels_out_leaves_the_plan_armed(sure_at_once, side, others):
    async def body():
        v, c, store, _, step = await shared(perp(side=side), others=others, before=others)
        await step(6)
        assert store["finished"] == [] and kinds(c) == []

    asyncio.run(body())


def test_a_stop_that_has_nothing_to_reduce_waits_says_so_once_and_closes_when_it_can(sure_at_once):
    async def body():
        v, c, store, owners, step = await shared(perp(), others=-1, before=-1)
        v.set_mid(94)
        await step(5)
        assert len(v.placed) == 1 and store["finished"] == []        # only the entry
        assert kinds(c) == ["exit_triggered", "exit_netted"]
        v.venue_held[PAIR], owners["base"] = D(1), D(0)              # the strategy bought back
        v.set_mid(99)
        await step(3)
        assert sells(v) == [D(1)] and v.reduce_only[-1] is True
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_smaller_net_is_closed_and_the_rest_waits(sure_at_once):
    async def body():
        v, c, store, owners, step = await shared(perp(), others="-0.4", before="-0.4")
        v.set_mid(94)
        await step(5)
        assert sells(v) == [D("0.6")] and store["finished"] == []
        assert kinds(c) == ["exit_triggered", "exit_partial", "exit_netted"]
        v.venue_held[PAIR], owners["base"] = D("0.4"), D(0)
        await step(3)
        assert sells(v) == [D("0.6"), D("0.4")] and store["finished"][0][1] == "completed"

    asyncio.run(body())


# -- ownership-P4 -------------------------------------------------------------

def test_a_stop_does_not_sell_the_strategys_position_after_a_hand_close(sure_at_once):
    async def body():
        v, c, store, _, step = await shared(perp(), others=1, before=1)
        v.venue_held[PAIR] = D(1)                                    # the user closed the Desk's 1
        v.set_mid(94)
        await step(4)
        assert sells(v) == [] and v.venue_held[PAIR] == D(1)
        assert store["finished"][0][1] == "cancelled" and "position_closed" in kinds(c)

    asyncio.run(body())


@pytest.mark.parametrize("closed,sold", [("5", "1"), ("5.7", "0.3")])
def test_a_hand_close_goes_to_the_users_own_lot_before_the_desks(sure_at_once, closed, sold):
    """The user holds 5 by hand, the strategy 2, the plan 1."""
    async def body():
        v, _c, store, _, step = await shared(perp(), others=2, before=7)
        v.venue_held[PAIR] -= D(closed)
        await step(3)
        assert store["finished"] == []
        v.set_mid(94)
        await step(5)
        assert sells(v) == [D(sold)] and v.venue_held[PAIR] == D(2)
        assert store["finished"][0][1] == "completed"

    asyncio.run(body())


def test_a_part_that_only_looks_gone_for_a_moment_does_not_end_the_plan():
    """The strategy sold 1 and that fill is not recorded yet."""
    async def body():
        v, _c, store, owners, step = await shared(perp(), others=1, before=1)
        v.venue_held[PAIR] = D(1)
        await step(5)
        assert store["finished"] == []
        owners["base"] = D(0)
        v.set_mid(94)
        await step(3)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

    asyncio.run(body())


# -- unreadable owners --------------------------------------------------------

def test_unreadable_owners_never_disarm_the_plan_or_hold_back_its_stop(sure_at_once):
    async def body():
        v, c, store, owners, step = await shared(perp(), others=1, before=1)
        owners["base"] = None
        await step(4)
        v.set_mid(94)
        await step(2)
        assert sells(v) == [D(1)] and store["finished"][0][1] == "completed"

        v, c, store, owners, step = await shared(perp(), others=-1, before=-1)
        owners["base"] = None
        v.set_mid(94)
        await step(30)                                               # flat, and why is not known
        assert sells(v) == [] and store["finished"] == [] and "exit_retry" in kinds(c)

    asyncio.run(body())


def test_owners_that_turn_unreadable_do_not_free_the_strategys_position_for_sale():
    """The plan's lot already looked gone when the read failed."""
    async def body():
        v, _c, store, owners, step = await shared(perp(), others=1, before=1)
        v.venue_held[PAIR] = D(1)
        v.set_mid(94)
        await step(1)
        owners["base"] = None
        await step(4)
        assert sells(v) == [] and store["finished"] == []

    asyncio.run(body())


def test_only_the_order_that_closes_a_plan_is_marked_as_its_exit():
    async def body():
        marks = []

        class Marked(Venue):
            async def place_order(self, pair, side, *a, **kw):
                marks.append((side, desk_mod.DESK_EXIT.get()))
                return await super().place_order(pair, side, *a, **kw)

        v = Marked(mid=D(100))
        orch, c, _ = make_desk(v, [record(perp(algo="twap", duration_minutes=1, interval_seconds=30))])
        await orch.spawn_controller(c)
        await ticks(orch, c, 2)
        ex = c.my_executors(active_only=True)[0]
        ex.start_ts -= 120
        await ticks(orch, c, 6)
        v.set_mid(94)
        await ticks(orch, c, 2)
        assert len(marks) == 3 and set(marks) == {(TradeType.BUY, False), (TradeType.SELL, True)}
        assert desk_mod.DESK_EXIT.get() is False

    asyncio.run(body())
