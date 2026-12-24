"""sameproductcontention-2: a position somebody else opens while the Reverse Grid runs
is never adopted, stopped out or closed by it; what the ladder filled always is."""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from src.nadobro.engine.adapter.base import AdapterOutcomeUnknown
from src.nadobro.engine.types import TradeType
from tests.engine.test_reverse_grid_controller import PAIR, _adapter, _controller

D = Decimal


def _reduce(a):
    return [t["order"] for t in a._triggers.values()
            if t.get("kind") == "reduce" and not t["order"].state.is_terminal]


def _entries(a):
    return [t["order"] for t in a._triggers.values()
            if t.get("kind") != "reduce" and not t["order"].state.is_terminal]


async def _ticks(c, n=2):
    for _ in range(n):
        await c.on_tick()


@pytest.mark.parametrize("size", ["50", "-50", "0.5"])
def test_a_manual_position_is_never_adopted(size):
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        a.venue_held[PAIR] = D(size)
        await _ticks(c, 3)
        assert _reduce(a) == [], "no stop on somebody else's position"
        assert c._pos_base == 0 and c.grid_metrics()["grid_net_base"] == 0
        assert _entries(a) == [], "nothing keeps trading on top of it"
        assert (c.gate_verdict, c.gate_reason) == ("PAUSE", "venue_foreign_position")
        assert await c.flatten_now(D(100)) is True, "the RUN is flat"
        assert a.venue_held[PAIR] == D(size) and a.placed == []
        a.venue_held[PAIR] = D(0)
        await c.on_tick()
        assert c.gate_verdict == "QUOTE" and len(_entries(a)) == 4, "arms once it is gone"
        assert c.grid_metrics()["grid_venue_baseline"] == 0.0
    asyncio.run(body())


def test_a_manual_add_on_top_of_a_ladder_fill_keeps_a_stop_for_the_ladder_part():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        a.set_mid(D("101.5"))
        a.cross_triggers(D("101.5"))
        own = a.venue_held[PAIR]
        a.venue_held[PAIR] = own + D(50)
        await _ticks(c)
        assert c._pos_base == own and [o.amount_base for o in _reduce(a)] == [own]
        assert _entries(a) == [] and c.gate_reason == "venue_foreign_position"
        # The stop fires for the run's part only; the user's 50 stays.
        stop = _reduce(a)[0]
        a.set_mid(stop.price - 1)
        a.cross_triggers(stop.price - 1)
        await _ticks(c)
        assert a.venue_held[PAIR] == D(50) and c._pos_base == 0 and _reduce(a) == []
        assert c.gate_reason == "venue_foreign_position"
    asyncio.run(body())


def test_a_manual_close_while_the_run_is_in_a_position_is_the_users_own():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        a.set_mid(D("101.5"))
        a.cross_triggers(D("101.5"))
        own = a.venue_held[PAIR]
        await c.on_tick()
        a.venue_held[PAIR] = own + D(50)
        await _ticks(c)
        a.venue_held[PAIR] = own                         # the user closed theirs
        await _ticks(c)
        assert c._pos_base == own and [o.amount_base for o in _reduce(a)] == [own]
        assert c.gate_verdict == "QUOTE" and c._baseline_net == 0
    asyncio.run(body())


def test_flatten_now_closes_the_runs_part_only():
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        a.set_mid(D("101.5"))
        a.cross_triggers(D("101.5"))
        own = a.venue_held[PAIR]
        await c.on_tick()
        a.venue_held[PAIR] = own + D(50)
        for _ in range(3):
            if await c.flatten_now(D("101.5")):
                break
        assert a.venue_held[PAIR] == D(50)
        assert sum(o.amount_base for o in a.placed) == own
        assert c._pos_base == 0 and _reduce(a) == [] and _entries(a) == []
    asyncio.run(body())


def test_a_fast_wick_through_a_rung_is_the_runs_fill():
    """Price touched the level and came back between two ticks, so the mid never shows
    the cross. The rung is gone from the venue's list: the fill is the run's."""
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        rung = next(o for o in a.placed_triggers if o.side is TradeType.BUY)
        a.fire_trigger(rung.id)
        await c.on_tick()
        assert c._pos_base == rung.amount_base and len(_reduce(a)) == 1
        assert c._avg_entry == rung.price
    asyncio.run(body())


@pytest.mark.parametrize("held", ["1.9", "50"])
def test_an_unreadable_list_protects_up_to_the_ladders_size_and_no_more(held):
    """Unknown is not "nobody's": what the ladder can have filled keeps a stop."""
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        cap = sum(o.amount_base for o in a.placed_triggers if o.side is TradeType.BUY)
        a.fail_on, a.fail_remaining = {"list_trigger_orders"}, 10 ** 6
        a.venue_held[PAIR] = D(held)
        await _ticks(c, 3)
        assert [o.amount_base for o in _reduce(a)] == [min(D(held), cap)]
    asyncio.run(body())


def test_a_rung_cancelled_in_the_same_moment_it_fills_is_still_the_runs():
    """Chop stand-down / re-anchor: the cancel answered fine, the fill lands a tick later."""
    async def body():
        a = _adapter()
        c = _controller(a)
        await c.on_tick()
        size = next(o.amount_base for o in a.placed_triggers if o.side is TradeType.BUY)
        a.set_mid(D("103"))
        await c.on_tick()                                # cancels all, re-arms around 103
        for tid in list(a._triggers):
            a.drop_trigger(tid)
        c._rungs = []
        a.venue_held[PAIR] = size
        await c.on_tick()
        assert c._pos_base == size and len(_reduce(a)) == 1
    asyncio.run(body())


def test_a_rebuild_keeps_the_foreign_part_out():
    async def body():
        a = _adapter(venue_held={PAIR: D("50.99")})
        c = _controller(a, venue_baseline=D(50))
        await c.on_start()
        await _ticks(c)
        assert c._pos_base == D("0.99") and [o.amount_base for o in _reduce(a)] == [D("0.99")]
        b = _adapter(venue_held={PAIR: D(0)})            # everything was closed meanwhile
        c = _controller(b, venue_baseline=D(50))
        await c.on_start()
        await _ticks(c)
        assert b.placed == [] and c._baseline_net == 0 and len(_entries(b)) == 4
    asyncio.run(body())


@pytest.mark.parametrize("flat_ticks", [0, 3])
def test_a_rebuild_while_flat_does_not_adopt_what_is_opened_later(flat_ticks):
    """Only the FIRST read of a rebuild takes the position as the run's own, and a flat
    one is a first read too."""
    async def body():
        a = _adapter()
        c = _controller(a, venue_baseline=D(0))
        await c.on_start()
        await _ticks(c, 1 + flat_ticks)
        a.venue_held[PAIR] = D(50)
        await _ticks(c, 3)
        assert c._pos_base == 0 and _reduce(a) == [] and _entries(a) == []
        assert (c.gate_verdict, c.gate_reason) == ("PAUSE", "venue_foreign_position")
        assert await c.flatten_now(D(100)) is True and a.venue_held[PAIR] == D(50)
    asyncio.run(body())


async def _own_and_foreign():
    a = _adapter()
    c = _controller(a)
    await c.on_tick()
    a.set_mid(D("101.5"))
    a.cross_triggers(D("101.5"))
    own = a.venue_held[PAIR]
    await c.on_tick()
    a.venue_held[PAIR] = own + D(50)
    await _ticks(c)
    assert c._pos_base == own and c._baseline_net == 50
    return a, c, own


def _lose_replies(a, *, executed, digest):
    real, sent = a.place_order, []

    async def lost(*args, **kw):
        order = await real(*args, **kw) if executed else None
        sent.append(args[3])
        raise AdapterOutcomeUnknown("timeout", order=order if digest else None)
    a.place_order = lost
    return sent, lambda: setattr(a, "place_order", real)


@pytest.mark.parametrize("digest", [True, False])
def test_a_close_whose_reply_was_lost_is_not_sent_again(digest):
    """It filled. The second close would come out of the user's position."""
    async def body():
        a, c, _own = await _own_and_foreign()
        sent, restore = _lose_replies(a, executed=True, digest=digest)
        assert await c.flatten_now(D("101.5")) is False
        restore()
        for _ in range(4):
            if await c.flatten_now(D("101.5")):
                break
        assert a.venue_held[PAIR] == D(50) and len(sent) == 1
        assert c._pos_base == 0 and _reduce(a) == []
    asyncio.run(body())


@pytest.mark.parametrize("reply", ["lost", "ok"])
def test_a_close_is_not_repeated_while_the_position_read_trails_it(reply):
    async def body():
        a, c, _own = await _own_and_foreign()
        real_held, stale = a.held_base, a.venue_held[PAIR]

        async def trailing(_pair):
            return stale
        a.held_base = trailing
        closes = len(a.placed)
        if reply == "lost":
            _sent, restore = _lose_replies(a, executed=True, digest=True)
            await c.flatten_now(D("101.5"))
            restore()
        for _ in range(3):
            await c.flatten_now(D("101.5"))
        assert len(a.placed) == closes + 1, "sold the same base again"
        a.held_base = real_held
        for _ in range(3):
            if await c.flatten_now(D("101.5")):
                break
        assert a.venue_held[PAIR] == D(50) and c._pos_base == 0 and _reduce(a) == []
        assert len(a.placed) == closes + 1
    asyncio.run(body())


def test_a_lost_close_that_never_executed_is_sent_again_once_that_is_known():
    async def body():
        a, c, own = await _own_and_foreign()
        real = a.place_order

        async def lost(*args, **kw):
            a.auto_fill_market = False
            order = await real(*args, **kw)
            a.auto_fill_market = True
            raise AdapterOutcomeUnknown("timeout", order=order)
        a.place_order = lost
        assert await c.flatten_now(D("101.5")) is False
        a.place_order = real
        for _ in range(2):                                  # it may still execute
            assert await c.flatten_now(D("101.5")) is False
        assert a.venue_held[PAIR] == own + 50 and len(_reduce(a)) == 1, "its stop stays armed"
        await a.cancel_order(a.placed[-1].id)               # the venue: it never will
        for _ in range(3):
            if await c.flatten_now(D("101.5")):
                break
        assert a.venue_held[PAIR] == D(50) and c._pos_base == 0
    asyncio.run(body())
