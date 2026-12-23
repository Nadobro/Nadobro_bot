"""The ladder's position can be closed by somebody else: by hand, a TP/SL, a liquidation.

gridengine-2/-4/-5 follow-up: the venue then refuses every reduce-only close, and the
ladder asked for them on every tick for as long as it lived. It never ended, and once
the user opened a new position the retry sold into that one.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

from tests.engine.controllers.test_grid_close_leg import Rig, clock  # noqa: F401 - fixture


def _close_by_hand(rig, left=D(0)):
    """The venue drops reduce-only orders with the position they would reduce."""
    rig.v.pos = left
    for dg in [d for d, o in rig.v.orders.items() if o["ro"]]:
        rig.v.orders.pop(dg)


async def _holding(clock, **cfg):  # noqa: F811
    rig = Rig(clock, **cfg)
    await rig.start()
    rig.v.move(99.55)
    await rig.tick(2)
    assert rig.v.pos > 0
    rig.assert_covered()
    return rig


def _refused_closes(rig):
    return sum(1 for r in rig.v.refused if r[3] == "reduce-only")


def _executor(rig):
    return rig.orch.list(rig.c.id)[0]


def test_refused_closes_stop_and_the_book_follows_the_venue(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        pnl = rig.inv.get(1, "BTC-PERP", rig.c.id).realized_pnl
        _close_by_hand(rig)
        await rig.tick(20)
        assert rig.net == 0 and _executor(rig).held_base == 0
        assert 0 < _refused_closes(rig) <= 12, "the refused closes never stop"
        entries = len(rig.v.refused) - _refused_closes(rig)
        assert entries <= 6, "the same entry is sent through the market every tick"
        assert rig.inv.get(1, "BTC-PERP", rig.c.id).realized_pnl == pnl, "a write-off is not a trade"
    asyncio.run(body())


def test_a_position_opened_by_hand_afterwards_is_not_sold(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        _close_by_hand(rig)
        await rig.tick(5)
        rig.v.orders.clear()                            # the ladder's new entries are not the point
        rig.v.pos = D(50)
        await rig.tick(2)
        rig.v.move(101.5)
        await rig.tick(3)
        assert rig.v.pos == 50
    asyncio.run(body())


def test_a_partly_closed_position_keeps_its_exit(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        _close_by_hand(rig, left=D(1))
        real = rig.v.place_limit_order

        def capped(pid, size, price, is_buy, **k):
            if k.get("reduce_only"):
                resting = sum(D(str(o["size"])) for o in rig.v.resting("SELL"))
                if resting + D(str(size)) > rig.v.pos:
                    rig.v.calls += 1
                    return {"success": False, "error": "reduce only"}
            return real(pid, size, price, is_buy, **k)
        rig.v.place_limit_order = capped
        await rig.tick(12)
        assert rig.net == rig.v.pos == 1 and rig.covered <= 1
    asyncio.run(body())


def test_an_unreadable_position_is_not_flat(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        held = rig.net
        _close_by_hand(rig)
        rig.v.get_all_positions = lambda **_k: (_ for _ in ()).throw(RuntimeError("denied"))
        await rig.tick(20)                              # ten minutes
        assert rig.net == held, "a failed read wrote the position off"
        assert _refused_closes(rig) <= 40, "no backoff while the venue keeps refusing"
    asyncio.run(body())


def test_one_stale_flat_read_does_not_lose_a_position(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        held = rig.net
        for dg in [d for d, o in rig.v.orders.items() if o["ro"]]:
            rig.v.orders.pop(dg)
        real_pos, real_place = rig.v.get_all_positions, rig.v.place_limit_order
        rig.v.get_all_positions = lambda **_k: []
        rig.v.place_limit_order = lambda *_a, **_k: {"success": False, "error": "busy"}
        await rig.tick()
        rig.v.get_all_positions, rig.v.place_limit_order = real_pos, real_place
        await rig.tick(3)
        assert rig.net == held
        rig.assert_covered()
    asyncio.run(body())


def test_a_stop_out_of_a_position_that_is_gone_ends(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        ex = _executor(rig)
        _close_by_hand(rig)
        ex.config.limit_price = D(98)
        rig.v.mid = 97.5
        await rig.tick(3)
        assert ex.is_terminated and ex.close_type.name == "STOP_LOSS" and rig.net == 0
    asyncio.run(body())


def _lose_the_flatten(rig, *, executed):
    """The flatten's reply is lost and there is no digest to look it up by."""
    real, sent = rig.v.place_limit_order, []

    def lost(pid, size, price, is_buy, **k):
        if k.get("reduce_only") and not k.get("post_only"):
            sent.append(size)
            if executed:
                real(pid, size, price, is_buy, **k)
            return {"success": False, "outcome_unknown": True, "error": "timeout"}
        return real(pid, size, price, is_buy, **k)
    rig.v.place_limit_order = lost
    return sent


def test_a_lost_flatten_lays_no_ladder_next_to_the_position(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        ex, held = _executor(rig), rig.v.pos
        ex.config.limit_price = D(98)
        sent = _lose_the_flatten(rig, executed=False)
        rig.v.mid = 97.5
        await rig.tick()
        rig.v.mid = 100.0
        await rig.tick(4)
        assert len(sent) == 1, "the flatten may be live: it is never sent twice"
        assert not rig.v.resting("BUY") and rig.v.pos == held == rig.net
        assert not ex.is_terminated, "it still owns the position"
    asyncio.run(body())


def test_a_lost_flatten_that_filled_ends_the_stop_out(clock):  # noqa: F811
    async def body():
        rig = await _holding(clock)
        ex = _executor(rig)
        ex.config.limit_price = D(98)
        sent = _lose_the_flatten(rig, executed=True)
        rig.v.mid = 97.5
        await rig.tick(4)
        assert len(sent) == 1 and rig.v.pos == 0 == rig.net
        assert ex.is_terminated and ex.close_type.name == "STOP_LOSS"
    asyncio.run(body())
