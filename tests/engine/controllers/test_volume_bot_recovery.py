"""Volume bot: what happens when an order is refused, rests, or ends in doubt.

Findings: mmengine-vol-one-reject-ends-session, mmengine-vol-cross-remainder-stall,
and two follow-ups of the unknown-outcome work: a leg that is placed again before the
fill of the cancelled one is listed, and a placement cut short by the cycle timeout.
"""
from __future__ import annotations

import asyncio
import copy
import time
from decimal import Decimal as D

import pytest

from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled, OrderState
from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
from src.nadobro.engine.controllers.volume_bot import VolumeBotController
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import OrderType, TradeType
from tests.engine.controllers.test_volume_bot_algos import SpreadAdapter
from tests.engine.test_adapter_fill_index_lag import LaggingVenue


class Venue(SpreadAdapter):
    """Can refuse, throttle or hang a placement, and can list fills late."""

    def __init__(self, **kw):
        kw.setdefault("mid", D(100))
        super().__init__(auto_fill_market=False, **kw)
        self.refuse = 0
        self.throttle = 0
        self.late = False                   # fills of cancelled orders are not listed yet
        self.gate: asyncio.Event | None = None
        self.cancel_fails = 0

    async def place_order(self, *a, **k):
        if self.refuse:
            self.refuse -= 1
            raise AdapterError("post-only order crosses the book")
        if self.throttle:
            self.throttle -= 1
            raise AdapterThrottled("execute budget")
        order = await super().place_order(*a, **k)
        if self.gate is not None:
            await self.gate.wait()
        return copy.copy(self._orders[order.id])

    async def cancel_order(self, order_id):
        if self.cancel_fails:
            self.cancel_fails -= 1
            raise AdapterError("gateway timeout")
        return await super().cancel_order(order_id)

    async def order_status(self, order_id):
        order = await super().order_status(order_id)
        if self.late and order.state is OrderState.CANCELLED:
            order.filled_base = order.filled_quote = D(0)
        return order

    def fill_is_final(self, order_id):
        return not self.late

    def side(self, side):
        return [o for o in self.placed if o.side is side]


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)
    return now


def _bot(venue, **cfg):
    orch = ExecutorOrchestrator()
    c = VolumeBotController(
        user_id=1, orchestrator=orch, adapter=venue, inventory=InventoryRepository(),
        controller_id="VB",
        configs={"trading_pair": "KBTC", "total_amount_quote": "100",
                 "target_volume_usd": "1000000", "spot_taker_fee_rate": "0.00033",
                 "vol_builder_fee_rate": "0.0001", **cfg})
    return c, orch


async def _tick(c, clock, seconds=0.0):
    clock[0] += seconds
    c.adapter.begin_cycle()
    await c.orchestrator.tick_controller(c.id)


def _open_orders(venue):
    return [o for o in venue.placed if not o.state.is_terminal]


# -- mmengine-vol-one-reject-ends-session -----------------------------------------
def test_one_refused_buy_does_not_end_the_session(clock):
    async def body():
        venue = Venue()
        venue.refuse = Executor.MAX_ATTEMPTS
        c, orch = _bot(venue)
        assert await orch.spawn_controller(c)
        assert not c.completed, c.stop_reason
        await _tick(c, clock, 1)
        assert not venue.placed, "asked again at the same cached price"
        await _tick(c, clock, 15)
        assert len(venue.placed) == 1 and c.phase == "pending_fill"
    asyncio.run(body())


def test_buys_refused_every_time_end_the_run_as_a_failure(clock):
    async def body():
        venue = Venue()
        venue.refuse = 10 ** 6
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        for _ in range(3):
            await _tick(c, clock, 15)
        assert c.completed and c.stop_reason == "buy_spawn_failed"
    asyncio.run(body())


def test_a_throttled_buy_waits_for_the_budget_however_long(clock):
    async def body():
        venue = Venue()
        venue.throttle = 20
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        for _ in range(19):
            await _tick(c, clock, 31)
            assert not c.completed, c.stop_reason
        await _tick(c, clock, 31)
        assert len(venue.placed) == 1
    asyncio.run(body())


def test_a_refused_sell_is_tried_again_while_the_base_is_held(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        venue.fill_order(venue.placed[0].id)
        venue.refuse = 2 * Executor.MAX_ATTEMPTS
        for _ in range(3):
            await _tick(c, clock, 15)
        assert not c.completed, c.stop_reason
        sells = venue.side(TradeType.SELL)
        assert [o.amount_base for o in sells] == [venue.placed[0].amount_base]
        assert c.session_volume_usd == c.entry_quote, "the buy leg was counted again"
    asyncio.run(body())


def test_a_refused_requote_goes_on_with_the_same_leg(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        started = c.leg_started_ts
        venue.refuse = Executor.MAX_ATTEMPTS
        await _tick(c, clock, 21)
        assert not c.completed and not _open_orders(venue)
        await _tick(c, clock, 15)
        assert len(_open_orders(venue)) == 1
        assert c.leg_started_ts == started and c.buy_retries == 0
    asyncio.run(body())


def test_an_emergency_exit_never_gives_up(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue, vol_session_loss_limit_usd="5")
        await orch.spawn_controller(c)
        venue.fill_order(venue.placed[0].id)
        await _tick(c, clock)
        venue.set_mid(D(80))
        venue.refuse = 12 * Executor.MAX_ATTEMPTS
        for _ in range(12):
            await _tick(c, clock, 15)
            assert not c.completed, c.stop_reason
        await _tick(c, clock, 15)
        last = venue.placed[-1]
        assert last.side is TradeType.SELL and last.price < D(80)
        venue.fill_order(last.id)
        await _tick(c, clock)
        assert c.stop_reason == "session_loss_limit" and c.sold_base == c.entry_base
    asyncio.run(body())


# -- mmengine-vol-cross-remainder-stall --------------------------------------------
async def _crossed_buy(venue, clock, maker_part=None):
    c, orch = _bot(venue)
    await orch.spawn_controller(c)
    if maker_part is not None:
        venue.fill_order(venue.placed[0].id, amount=maker_part, partial=True)
    await _tick(c, clock, 400)              # past the patience of the leg
    assert c.last_order_kind == "buy_cross"
    return c, orch


def test_a_cross_that_rests_part_filled_sells_what_was_bought(clock):
    async def body():
        venue = Venue()
        c, _ = await _crossed_buy(venue, clock, maker_part=D("0.3"))
        venue.fill_order(venue.placed[-1].id, amount=D("0.2"), partial=True)
        await _tick(c, clock, 1)
        assert c.volume_metrics()["vol_open_base"] == 0.5, "the cross fill is held too"
        await _tick(c, clock, 15)
        sells = venue.side(TradeType.SELL)
        assert [o.amount_base for o in sells] == [D("0.5")]
        assert len(_open_orders(venue)) == 1
    asyncio.run(body())


def test_a_cross_that_filled_nothing_crosses_again_at_the_fresh_ask(clock):
    async def body():
        venue = Venue()
        c, _ = await _crossed_buy(venue, clock)
        venue.set_mid(D(103))
        await _tick(c, clock, 15)
        assert len(_open_orders(venue)) == 1
        last = venue.placed[-1]
        assert last.price > D(103) and last.order_type is OrderType.LIMIT
        assert last.amount_base * last.price <= D(100)
    asyncio.run(body())


def test_a_sell_cross_that_rests_goes_back_to_chasing(clock):
    async def body():
        venue = Venue()
        c, _ = _bot(venue)
        await c.orchestrator.spawn_controller(c)
        venue.fill_order(venue.placed[0].id)
        await _tick(c, clock)
        await _tick(c, clock, 400)
        cross = venue.placed[-1]
        assert c.last_order_kind == "sell_cross"
        venue.fill_order(cross.id, amount=D("0.4"), partial=True)
        await _tick(c, clock, 15)
        live = _open_orders(venue)
        assert len(live) == 1 and live[0].id != cross.id
        assert live[0].amount_base == c.entry_base - D("0.4")
    asyncio.run(body())


def test_a_cross_never_buys_more_than_the_cycle_size(clock):
    """The client grows an order under the venue minimum: a small rest is not bought."""
    async def body():
        venue = Venue(min_notional=D(20))
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        first = venue.placed[0]
        venue.fill_order(first.id, amount=first.amount_base * D("0.9"), partial=True)
        await _tick(c, clock, 400)
        assert len(venue.side(TradeType.BUY)) == 1
        assert [o.amount_base for o in venue.side(TradeType.SELL)] == [first.amount_base * D("0.9")]
    asyncio.run(body())


def test_one_failed_book_read_during_a_cross_loses_no_volume(clock):
    """The cross reads the book, takes the maker order off, and reads it again."""
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        venue.fill_order(venue.placed[0].id, amount=D("0.3"), partial=True)
        real, reads = venue.order_book, []

        async def second_read_fails(pair):
            reads.append(pair)
            if len(reads) == 2:
                raise AdapterError("no book")
            return await real(pair)
        venue.order_book = second_read_fails
        await _tick(c, clock, 400)
        assert len(reads) == 2 and not _open_orders(venue)
        while not c.cycles_completed:
            for order in _open_orders(venue):
                venue.fill_order(order.id)
            await _tick(c, clock, 2)
            assert len(venue.placed) < 10
        traded = sum(o.filled_quote for o in venue.placed)
        assert c.session_volume_usd == traded and traded > D(190)
    asyncio.run(body())


def test_a_cross_that_is_refused_every_time_sells_what_was_bought(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        venue.fill_order(venue.placed[0].id, amount=D("0.3"), partial=True)
        venue.refuse = 3 * Executor.MAX_ATTEMPTS
        await _tick(c, clock, 400)
        for _ in range(4):
            await _tick(c, clock, 15)
        assert not c.completed, c.stop_reason
        assert [o.amount_base for o in venue.side(TradeType.SELL)] == [D("0.3")]
        assert c.session_volume_usd == c.entry_quote > 0
    asyncio.run(body())


# -- the cancelled order's fill is not listed yet -------------------------------------
def test_a_leg_is_not_bought_again_before_the_last_word_on_its_cancel(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        venue.fill_order(venue.placed[0].id, amount=D("0.6"), partial=True)
        venue.late = True                   # the fill beat the cancel, nobody lists it yet
        c.entry_base = c.entry_quote = D(0)
        await _tick(c, clock, 21)
        await _tick(c, clock, 3)
        assert len(venue.placed) == 1, "bought again on top of an unlisted fill"
        venue.late = False
        await _tick(c, clock, 3)
        assert [o.amount_base for o in venue.side(TradeType.SELL)] == [D("0.6")]
        assert len(venue.side(TradeType.BUY)) == 1
    asyncio.run(body())


@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
def test_an_order_that_could_not_be_cancelled_has_no_twin(clock, side):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        if side is TradeType.SELL:
            venue.fill_order(venue.placed[0].id)
            await _tick(c, clock)
        venue.cancel_fails = 2 * Executor.MAX_ATTEMPTS
        for _ in range(4):
            await _tick(c, clock, 21)
            assert len(_open_orders(venue)) <= 1
        assert len(venue.side(side)) >= 2, "never quoted again"
    asyncio.run(body())


def test_a_cross_on_an_unreadable_book_leaves_the_buy_alone(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)

        async def down(_pair):
            raise AdapterError("no book")
        venue.order_book = down
        await _tick(c, clock, 400)
        del venue.order_book
        for _ in range(3):
            await _tick(c, clock, 1)
        assert len(_open_orders(venue)) == 1
    asyncio.run(body())


def test_the_real_adapter_says_when_a_cancel_is_final(clock, monkeypatch):
    """The gateway's cancel reply names no sizes, and the archive trails."""
    from src.nadobro.engine import order_lifecycle
    from src.nadobro.engine.adapter import nado

    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0)

    async def body():
        order_lifecycle.clear()
        v = LaggingVenue()
        a = NadoAdapter(v, {"KBTC": ProductMeta(
            product_id=1, tick_size=D(1), lot_size=D("0.001"), min_notional=D(1), is_perp=False)})

        async def cancel(*, product_id, digests):
            for d in digests:
                v.book.pop(d, None)
            return {"success": True}
        v.cancel_orders = cancel
        c, orch = _bot(a, total_amount_quote="100")
        await orch.spawn_controller(c)
        digest = v.placed[0][0]
        size = v.placed[0][3]
        for _ in range(2):
            await _tick(c, clock, 1)
        v.fill(digest, size * 0.6)          # just before the cancel; not listed
        await _tick(c, clock, 21)
        await _tick(c, clock, 3)
        assert len(v.placed) == 1, "bought again on top of an unlisted fill"
        v.index()
        for _ in range(6):                  # until the archive had time to catch up
            await _tick(c, clock, 3)
        assert [(s, round(q, 6)) for _d, _k, s, q in v.placed[1:]] == [(False, round(size * 0.6, 6))]
        order_lifecycle.clear()
    asyncio.run(body())


# -- the cycle timeout lands while an order is on the wire ----------------------------
async def _cut(step, venue):
    """Run ``step`` and cancel it while its placement is at the venue."""
    placed = len(venue.placed)
    venue.gate = asyncio.Event()
    task = asyncio.ensure_future(step)
    while len(venue.placed) == placed:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return venue.placed[-1]


async def _finished(orch, c):
    """Wait until the placement that was cut short is finished, however slow the machine."""
    for _ in range(10_000):
        if not orch.finishing(c.id):
            return
        await asyncio.sleep(0.001)
    raise AssertionError("the interrupted placement never finished")


@pytest.mark.parametrize("algo", ["taker", "twap"])
def test_a_buy_cut_short_is_not_bought_twice(clock, algo):
    async def body():
        venue = Venue()
        c, orch = _bot(venue, vol_execution_algo=algo)
        order = await _cut(orch.spawn_controller(c), venue)
        assert c.is_active, "a rebuilt controller would not know of the order"
        await _tick(c, clock, 1)
        assert len(venue.placed) == 1, "placed again with the first one in the air"
        venue.fill_order(order.id)
        venue.gate.set()
        await _finished(orch, c)
        venue.gate = None
        await _tick(c, clock, 1)
        await _tick(c, clock, 1)
        assert len(venue.side(TradeType.BUY)) == 1
        assert [o.amount_base for o in venue.side(TradeType.SELL)] == [order.amount_base]
    asyncio.run(body())


def test_a_resting_buy_cut_short_is_taken_off_and_placed_again(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        order = await _cut(orch.spawn_controller(c), venue)
        venue.gate.set()
        await _finished(orch, c)
        venue.gate = None
        await _tick(c, clock, 1)
        assert venue._orders[order.id].state is OrderState.CANCELLED
        assert len(_open_orders(venue)) == 1 and c.buy_retries == 0
        assert len(orch.list(c.id, active_only=True)) == 1
    asyncio.run(body())


def test_a_sell_cut_short_is_not_sold_twice(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await orch.spawn_controller(c)
        buy = venue.placed[0]
        venue.fill_order(buy.id)
        order = await _cut(orch.tick_controller(c.id), venue)
        venue.fill_order(order.id)
        venue.gate.set()
        await _finished(orch, c)
        venue.gate = None
        await _tick(c, clock, 1)
        assert len(venue.side(TradeType.SELL)) == 1
        assert c.cycles_completed == 1
    asyncio.run(body())


def test_a_placement_cut_short_and_then_refused_is_placed_again(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        real, started, go = venue.place_order, asyncio.Event(), asyncio.Event()

        async def refuse(*_a, **_k):
            started.set()
            await go.wait()
            raise AdapterError("refused")
        venue.place_order = refuse
        task = asyncio.ensure_future(orch.spawn_controller(c))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        go.set()
        await _finished(orch, c)
        venue.place_order = real
        assert not orch.list(c.id, active_only=True)
        await _tick(c, clock, 1)
        assert len(_open_orders(venue)) == 1
    asyncio.run(body())


def test_a_stop_waits_for_the_placement_that_was_cut_short(clock):
    async def body():
        venue = Venue()
        c, orch = _bot(venue)
        await _cut(orch.spawn_controller(c), venue)
        stop = asyncio.ensure_future(orch.stop_controller(c.id))
        await asyncio.sleep(0.05)
        assert not stop.done()
        venue.gate.set()
        await stop
        assert not _open_orders(venue) and not orch.list(c.id, active_only=True)
    asyncio.run(body())
