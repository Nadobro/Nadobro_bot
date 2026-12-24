"""A filled rung must always end up with its exit on the book.

gridengine-2: a throttled close was never placed again.
gridengine-4: a close whose target the market had passed was refused post-only
three times, the executor died and left the position uncovered and its buys resting.
gridengine-5: the same failure during a re-center failed the whole controller, and
the rebuild that followed forgot the position.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine import order_lifecycle
from src.nadobro.engine.adapter import nado
from src.nadobro.engine.controllers.controller_base import ControllerState
from src.nadobro.engine.controllers.grid_trading import GridController
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from tests.engine._fake_client import PAIR, FakeClient, adapter_for


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(nado.time, "time", lambda: now[0])
    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0, raising=False)
    monkeypatch.setattr(nado, "_OPEN_ORDERS_SNAP_TTL_S", 0.0)    # ticks are 30s apart
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)
    order_lifecycle.clear()
    yield now
    order_lifecycle.clear()


class Rig:
    def __init__(self, clock, **cfg):
        self.clock, self.v = clock, FakeClient(half_spread=0.01)
        self.a, self.inv = adapter_for(self.v), InventoryRepository()
        self.orch = ExecutorOrchestrator()
        self.c = GridController(
            user_id=1, orchestrator=self.orch, adapter=self.a, inventory=self.inv,
            configs={**dict(trading_pair=PAIR, start_price=99, end_price=D("99.9"), limit_price=0,
                            total_amount_quote=400, min_spread_between_orders="0.002",
                            step_pct="0.002", levels_count=4, max_open_orders=4,
                            recycle_levels=True, leverage=5, side="BUY"), **cfg})

    async def start(self):
        assert await self.orch.spawn_controller(self.c)
        await self.tick()

    async def tick(self, n=1):
        for _ in range(n):
            self.clock[0] += 30
            self.a.begin_cycle()
            await self.orch.tick_controller(self.c.id)

    @property
    def net(self):
        return self.inv.get(1, PAIR, self.c.id).net_amount_base

    @property
    def covered(self):
        return D(str(sum(o["size"] for o in self.v.resting("SELL"))))

    def assert_covered(self):
        assert self.c.state is ControllerState.ACTIVE
        assert self.orch.list(self.c.id, True), "no executor owns the position"
        assert self.v.pos > 0 and self.net == self.v.pos
        assert self.covered == self.v.pos, f"{self.covered} of {self.v.pos} has an exit"


def test_throttled_close_is_placed_on_the_next_tick(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.throttle = {r.v.calls + 1}
        r.v.move(99.85)
        await r.tick()
        assert r.v.pos > 0 and not r.v.resting("SELL")
        await r.tick()
        r.assert_covered()
        r.v.move(103)
        await r.tick(2)
        assert r.v.pos == 0 and r.net == 0
    asyncio.run(body())


def test_one_throttled_close_stops_the_others_only_for_that_tick(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        start = r.v.calls
        r.v.throttle = set(range(start + 1, start + 40))
        r.v.move(98.9)                                  # all four rungs fill
        await r.tick()
        assert r.v.calls == start + 1, "a drained budget must not be asked once per rung"
        r.v.throttle = set()
        await r.tick()
        r.assert_covered()
    asyncio.run(body())


def test_close_the_market_already_passed_rests_at_the_ask(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.move(99.85)
        r.v.mid = 100.4                                 # rebound past the 100.10 target
        await r.tick()
        r.assert_covered()
        assert not r.v.refused
        assert r.v.resting("SELL")[0]["price"] == pytest.approx(100.41)
        assert len(r.v.resting("BUY")) >= 3
    asyncio.run(body())


def test_refused_close_does_not_end_the_executor(clock):
    """The book can move between the read and the send, so a refusal must be survivable."""
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.move(99.85)
        real, r.v.get_market_price = r.v.get_market_price, lambda _p, **_k: {
            "bid": 99.84, "ask": 99.86, "mid": 99.85}
        r.v.mid = 100.4
        await r.tick()
        assert r.v.refused and r.v.pos > 0
        r.v.get_market_price = real
        await r.tick()
        r.assert_covered()
    asyncio.run(body())


@pytest.mark.parametrize("why", ["rebound", "throttle", "refused"])
def test_recenter_over_a_fresh_fill_keeps_the_position_covered(clock, why):
    async def body():
        r = Rig(clock)
        r.c.reset_threshold_bp = 30.0
        await r.start()
        r.v.move(99.85)
        r.v.mid = 100.8 if why != "throttle" else 99.5
        if why == "throttle":
            r.v.throttle = {r.v.calls + 1}
        real = r.a.order_book
        if why == "refused":
            async def stale(pair):
                book = await real(pair)
                book.bids[0].price = book.asks[0].price = D("99.0")
                return book
            r.a.order_book = stale
            mid = r.v.mid

            async def true_mid(_pair):
                return D(str(mid))
            r.a.mid_price = true_mid
        await r.tick()
        r.a.order_book = real
        await r.tick()
        r.assert_covered()
        ex = r.orch.list(r.c.id, True)[0]
        for lv in ex.levels:
            assert not (lv.state.name == "OPEN_ORDER_PLACED" and lv.open_order_id is None)
    asyncio.run(body())


def test_partly_closed_level_books_its_second_close_in_full(clock):
    """The fill counter of the first close must not be subtracted from the second."""
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.move(99.85)
        await r.tick()
        dg, o = next((d, o) for d, o in r.v.orders.items() if not o["buy"])
        r.v.orders.pop(dg)                              # 0.4 fills, then the venue drops it
        r.v._fill(dg, False, 0.4, o["price"])
        await r.tick(2)
        r.assert_covered()
        r.v.move(101)
        await r.tick(2)
        assert r.v.pos == 0 and r.net == 0
    asyncio.run(body())


def test_unreadable_price_does_not_abandon_the_ladder(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.move(99.85)
        real, r.v.get_market_price = r.v.get_market_price, lambda _p, **_k: {"bid": 0, "ask": 0, "mid": 0}
        await r.tick(2)
        r.v.get_market_price = real
        await r.tick(2)
        r.assert_covered()
    asyncio.run(body())


def test_ladder_that_died_holding_nothing_is_laid_again(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        ex = r.orch.list(r.c.id, True)[0]
        for lv in ex.levels:
            await r.a.cancel_order(lv.open_order_id)
        await r.tick()                                  # rungs re-laid
        ex = r.orch.list(r.c.id, True)[0]
        await ex._cancel_all_resting()
        for lv in ex.levels:
            lv.open_order_id, lv.state = None, type(lv.state).NOT_ACTIVE
        from src.nadobro.engine.types import CloseType
        ex._terminate(CloseType.FAILED)
        await r.tick()
        assert len(r.v.resting("BUY")) == 4
    asyncio.run(body())


def test_lost_reply_on_a_close_is_adopted_not_sent_again(clock):
    async def body():
        r = Rig(clock)
        await r.start()
        r.v.lose_reply = {r.v.calls + 1}
        r.v.move(99.85)
        await r.tick(3)
        r.assert_covered()
        assert len([s for s in r.v.sent if s[0] == "SELL"]) == 1
    asyncio.run(body())


def test_untrackable_close_is_never_sent_twice(clock):
    """No digest at all: the close may be live, so neither it nor a new rung follows."""
    async def body():
        from src.nadobro.engine.adapter.base import AdapterOutcomeUnknown
        r = Rig(clock)
        await r.start()
        real, sent = r.a.place_order, []

        async def lost(pair, side, *a):
            sent.append(side)
            raise AdapterOutcomeUnknown("timeout")
        r.a.place_order = lost
        r.v.move(99.85)
        await r.tick(3)
        assert len(sent) == 1
        r.a.place_order = real
        await r.tick(2)
        ex = r.orch.list(r.c.id, True)[0]
        assert ex.lost_order and not r.v.resting("SELL") and len(r.v.resting("BUY")) == 3
    asyncio.run(body())


def test_failed_cancel_of_a_completed_level_keeps_the_order(clock):
    """A tier can close a half-filled rung whose entry still rests: an entry that could
    not be cancelled is still live, so its id may not be dropped."""
    async def body():
        r = Rig(clock)
        await r.start()
        dg, o = max(((d, o) for d, o in r.v.orders.items() if o["buy"]), key=lambda x: x[1]["price"])
        ex = r.orch.list(r.c.id, True)[0]
        lv = next(x for x in ex.levels if x.open_order_id == dg)
        lv.filled_base = lv._close_booked_base = D("0.4")

        async def refuse(*, product_id, digests):
            return {"success": False, "error": "timeout"}
        r.v.cancel_orders = refuse
        assert not await ex._maybe_complete_level(lv)
        assert lv.open_order_id == dg and dg in r.v.orders
    asyncio.run(body())
