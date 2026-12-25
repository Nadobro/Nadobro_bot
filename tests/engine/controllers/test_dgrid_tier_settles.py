"""gridengine-1: a profit tier sold its slice again on every tick.

The venue's reply to a marketable limit does not say what it filled. The tier read
"nothing" and dropped the order, so the next tick sold the same slice again until
the whole position was gone, while the engine still thought it held all of it.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine import order_lifecycle
from src.nadobro.engine.adapter import nado
from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import CloseType
from tests.engine._fake_client import PAIR, FakeClient, adapter_for


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(nado.time, "time", lambda: now[0])
    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0)
    monkeypatch.setattr(nado, "_OPEN_ORDERS_SNAP_TTL_S", 0.0)
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)
    order_lifecycle.clear()
    yield now
    order_lifecycle.clear()


class Rig:
    def __init__(self, clock):
        self.clock, self.v = clock, FakeClient(half_spread=0.01)
        self.a, self.inv, self.orch = adapter_for(self.v), InventoryRepository(), ExecutorOrchestrator()
        self.c = DynamicGridController(
            user_id=1, orchestrator=self.orch, adapter=self.a, inventory=self.inv,
            configs=dict(trading_pair=PAIR, start_price=99, end_price=D("99.9"), limit_price=0,
                         total_amount_quote=500, min_spread_between_orders="0.02", step_pct="0.002",
                         levels_count=4, max_open_orders=4, recycle_levels=True, leverage=5,
                         margin_quote=500, max_net_exposure_pct=100, regime_gate_enabled=False,
                         dgrid_trend_follow=True, tp_pct=5, tp_margin_basis=100,
                         reset_threshold_bp=5000))

        async def _range():
            return "GRID"
        self.c._classify = _range

    async def hold(self):
        """All rungs filled, close legs far above, first tier (1.67%) reached."""
        assert await self.orch.spawn_controller(self.c)
        self.c.reset_threshold_bp = 5000.0
        await self.tick()
        self.v.move(98.0)
        await self.tick(2)
        assert self.v.pos > 0 and self.net == self.v.pos and self.tiers == []
        self.held = self.v.pos
        self.v.move(100.0)

    async def tick(self, n=1):
        for _ in range(n):
            self.clock[0] += 30
            self.a.begin_cycle()
            await self.orch.tick_controller(self.c.id)

    @property
    def ex(self):
        return self.orch.list(self.c.id, True)[0]

    @property
    def net(self):
        return self.inv.get(1, PAIR, self.c.id).net_amount_base

    @property
    def tiers(self):
        """Sizes of the crossing exits sent."""
        return [D(str(s[1])) for s in self.v.sent if s[0] == "SELL" and not s[3]]


def test_tier_is_sold_once_and_booked(clock):
    async def body():
        r = Rig(clock)
        await r.hold()
        await r.tick(6)
        crossed = {i for i, t in enumerate(r.c._tp_tier_ladder()[0])} & r.c._booked_tiers
        assert crossed, "the tier was never credited"
        want = r.held * D("0.33") * len(crossed)
        assert sum(r.tiers) == pytest.approx(want, abs=D("0.05"))
        assert r.net == r.v.pos == r.held - sum(r.tiers)
        # Every close leg left on the book is sized for what is still held.
        assert D(str(sum(o["size"] for o in r.v.resting("SELL")))) == r.v.pos
    asyncio.run(body())


def test_no_second_exit_while_the_first_is_unresolved(clock):
    async def body():
        r = Rig(clock)
        await r.hold()
        real, hidden = r.v.get_matches, set()

        async def lagging(**_k):
            return [m for m in await real() if m["digest"] not in hidden]
        await r.tick()
        assert len(r.tiers) == 1
        hidden.add(r.ex._exit_id)
        r.v.get_matches = lagging
        r.clock[0] -= 29                        # inside the archive's lag
        await r.tick()
        assert len(r.tiers) == 1 and r.ex.exit_pending
        r.v.get_matches = real
        await r.tick(3)
        assert r.net == r.v.pos == r.held - sum(r.tiers)
    asyncio.run(body())


def test_lost_reply_is_adopted(clock):
    async def body():
        r = Rig(clock)
        await r.hold()
        r.v.lose_reply = {r.v.calls + 1}
        await r.tick(6)
        assert r.net == r.v.pos == r.held - sum(r.tiers)
        assert sum(r.tiers) < r.held
    asyncio.run(body())


def test_exit_the_market_ran_away_from_is_withdrawn_and_retried(clock):
    async def body():
        r = Rig(clock)
        await r.hold()
        real = r.v.place_limit_order

        def runs_away(pid, size, price, is_buy, **k):
            if not is_buy and not k.get("post_only"):
                r.v.mid = 99.0                  # below the limit before the order lands
            return real(pid, size, price, is_buy, **k)
        r.v.place_limit_order = runs_away
        await r.tick()
        assert r.ex.exit_pending and r.v.pos == r.held
        stale = r.ex._exit_id
        r.v.place_limit_order = real
        await r.tick()
        assert stale not in r.v.orders and len(r.tiers) == 2
        await r.tick(3)
        assert r.net == r.v.pos == r.held - sum(r.tiers[1:])
    asyncio.run(body())


def test_stop_during_a_pending_tier_closes_only_the_rest(clock):
    async def body():
        r = Rig(clock)
        await r.hold()
        await r.tick()
        ex = r.ex
        for _ in range(3):
            r.clock[0] += 30
            r.a.begin_cycle()
            await ex.on_stop(CloseType.EARLY_STOP)
        assert ex.is_terminated and r.v.pos == 0 == r.net
        assert sum(r.tiers) == r.held
    asyncio.run(body())


def test_fill_that_races_the_close_leg_resize_is_booked(clock):
    """Booking a tier resizes a close leg; what that leg sold up to its cancel counts."""
    async def body():
        r = Rig(clock)
        await r.hold()
        real, raced = r.v.cancel_orders, []

        async def cancel(*, product_id, digests):
            o = r.v.orders.get(digests[0])
            if o and not o["buy"] and not raced:
                raced.append(digests[0])
                r.v._fill(digests[0], False, 0.1, o["price"])
                o["size"] = round(o["size"] - 0.1, 3)
                r.v.orders.pop(digests[0])
                return {"success": True}
            return await real(product_id=product_id, digests=digests)
        r.v.cancel_orders = cancel
        await r.tick(4)
        assert raced and r.net == r.v.pos
    asyncio.run(body())


def test_without_a_take_profit_nothing_is_sold_for_profit(clock):
    """Off used to fall back to fixed tiers at 2, 4 and 6% of the deployed size."""
    async def body():
        r = Rig(clock)
        r.c.configs["tp_pct"] = 0.0
        await r.hold()
        real = r.c._maybe_book_profit
        r.c._maybe_book_profit = lambda _mid: real(D(200))      # +100% on the position
        await r.tick(4)
        assert r.tiers == [] and r.c._tp_tier_ladder()[0] == []
        r.c.configs["tp_pct"] = 5.0                             # the live run follows the setting
        await r.tick(4)
        assert r.tiers
    asyncio.run(body())
