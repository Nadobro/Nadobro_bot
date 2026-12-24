"""An order that left the book before the archive listed its fill.

Findings: gridengine-10, mmengine-offbook-unindexed-fill-cancelled, and the review of
their first fix (phantom sub-lot fills, the grid's own stop-out).

The fills archive trails the matching engine. Off the book + a readable archive
with no fill yet used to be booked CANCELLED(0) and cached as terminal for good:
the engine lost the position and re-entered the level on top of it, and a market
close was sent a second time at full size.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

import pytest

from src.nadobro.engine import order_lifecycle
from src.nadobro.engine.adapter import nado
from src.nadobro.engine.adapter.base import OrderState
from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.executors.grid_executor import (
    GridExecutor, GridExecutorConfig, GridLevelState,
)
from src.nadobro.engine.executors.order_executor import OrderExecutor, OrderExecutorConfig
from src.nadobro.engine.executors.position_executor import PositionExecutor, PositionExecutorConfig
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.types import (
    CloseType, ExecutionStrategy, OrderType, TradeType, TripleBarrierConfig,
)
from src.nadobro.venue.nado_client import NadoClient

PAIR, PID = "BTC-PERP", 2
META = {PAIR: ProductMeta(product_id=PID, tick_size=D(1), lot_size=D("0.001"),
                          min_notional=D(1), is_perp=True)}


class LaggingVenue:
    """The book is exact; a fill reaches ``matches`` only when ``index()`` runs."""

    _n = 0

    def __init__(self):
        self.book: dict[str, dict] = {}
        self.matches: list[dict] = []
        self.unindexed: list[dict] = []
        self.placed: list[tuple] = []
        self.position = 0.0
        self.deny_book = False
        self.market_fills = True
        self.index_on_wait = False

    def _digest(self):
        type(self)._n += 1
        return f"0xlag{type(self)._n:060x}"

    def fill(self, digest, size=None):
        row = self.book[digest]
        rest = row["amount"] - row["filled"]
        size = rest if size is None else size
        row["filled"] += size
        self._match(digest, size, row["price"], row["is_buy"])
        if row["amount"] - row["filled"] <= 1e-12:
            self.book.pop(digest)

    def _match(self, digest, size, price, is_buy):
        self.position += size if is_buy else -size
        self.unindexed.append({"digest": digest, "base_filled": str(size),
                               "quote_filled": str(size * price), "fee": "0.01"})

    def index(self):
        self.matches += self.unindexed
        self.unindexed = []

    def place_limit_order(self, _pid, size, price, is_buy=True, **_k):
        d = self._digest()
        self.placed.append((d, "limit", is_buy, size))
        self.book[d] = {"digest": d, "amount": size, "price": price, "is_buy": is_buy, "filled": 0.0}
        return {"success": True, "digest": d}

    def place_market_order(self, _pid, size, is_buy=True, **_k):
        d = self._digest()
        self.placed.append((d, "market", is_buy, size))
        if self.market_fills:
            self._match(d, size, 100.0, is_buy)
        return {"success": True, "digest": d}

    def get_open_orders(self, _pid, _refresh=False, sender=None):
        return None if self.deny_book else [dict(r) for r in self.book.values()]

    async def get_matches(self, *, product_ids=None, **_k):
        return list(self.matches)

    async def cancel_orders(self, *, product_id, digests):
        rows = [self.book.pop(d, None) for d in digests]
        if None in rows:
            return {"success": False, "error": "order not found"}
        return {"success": True, "response": {"data": {"cancelled_orders": [
            {"digest": r["digest"], "amount": str(int(round(r["amount"] * 10**6)) * 10**12),
             "unfilled_amount": str(int(round((r["amount"] - r["filled"]) * 10**6)) * 10**12)}
            for r in rows]}}}

    def get_market_price(self, _pid, **_k):
        return {"bid": 99.0, "ask": 101.0, "mid": 100.0}


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(nado.time, "time", lambda: now[0])
    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0, raising=False)
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)
    order_lifecycle.clear()
    yield now
    order_lifecycle.clear()


def _limit(a, side=TradeType.BUY, inv=None, price=D(99)):
    return OrderExecutor(
        OrderExecutorConfig(trading_pair=PAIR, side=side, amount_base=D(1),
                            execution_strategy=ExecutionStrategy.LIMIT_MAKER, price=price),
        user_id=1, controller_id="c", adapter=a, inventory=inv)


async def _poll(a, oid):
    a.begin_cycle()
    return await a.order_status(oid)


# -- the adapter ---------------------------------------------------------------
def test_unindexed_fill_is_held_then_booked(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        inv = InventoryRepository()
        ex = _limit(a, inv=inv)
        await ex.on_create()
        v.fill(ex.order.id)
        a.begin_cycle()
        await ex.on_tick()
        assert not ex.is_terminated, "a fill the archive has not listed was booked CANCELLED(0)"
        v.index()
        clock[0] += 5
        a.begin_cycle()
        await ex.on_tick()
        assert ex.order.state is OrderState.FILLED
        assert inv.get(1, PAIR, "c").net_amount_base == D(1)
    asyncio.run(body())


def test_partly_indexed_fill_is_not_finalised_early(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
        v.fill(o.id, 0.4)
        v.index()
        v.fill(o.id)
        st = await _poll(a, o.id)
        assert (st.state, st.filled_base) == (OrderState.PARTIALLY_FILLED, D("0.4"))
        v.index()
        st = await _poll(a, o.id)
        assert (st.state, st.filled_base) == (OrderState.FILLED, D(1))
    asyncio.run(body())


def test_order_that_really_went_unfilled_resolves_after_the_window(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
        v.book.clear()                                   # cancelled in the Nado UI
        assert (await _poll(a, o.id)).state is OrderState.OPEN
        clock[0] += nado._FILL_INDEX_LAG_S - 1
        assert (await _poll(a, o.id)).state is OrderState.OPEN
        clock[0] += 2
        assert (await _poll(a, o.id)).state is OrderState.CANCELLED
    asyncio.run(body())


def test_ws_fill_event_keeps_an_unlisted_fill_held_past_the_window(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
        v.fill(o.id)
        order_lifecycle.apply_fill(digest=o.id)
        await _poll(a, o.id)
        clock[0] += nado._FILL_INDEX_LAG_S * 2
        assert not (await _poll(a, o.id)).state.is_terminal
        v.index()
        assert (await _poll(a, o.id)).state is OrderState.FILLED
    asyncio.run(body())


def test_empty_ioc_still_ends_cancelled(clock):
    """A MARKET order that matched nothing must not be held as if it filled."""
    async def body():
        v = LaggingVenue()
        v.market_fills = False
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.MARKET, D(1))
        order_lifecycle.apply_order_update(digest=o.id, reason="cancelled")
        clock[0] += nado._FILL_INDEX_LAG_S + 1
        assert (await _poll(a, o.id)).state is OrderState.CANCELLED
    asyncio.run(body())


def test_market_order_with_part_of_its_fill_listed_stays_open_for_the_rest(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        listed = v.get_matches

        async def half(**k):
            rows = await listed(**k)
            return rows or [{"digest": v.placed[-1][0], "base_filled": "0.4", "quote_filled": "40", "fee": "0"}]
        v.get_matches = half
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.MARKET, D(1))
        assert (o.state, o.filled_base) == (OrderState.PARTIALLY_FILLED, D("0.4"))
        v.index()
        st = await _poll(a, o.id)
        assert (st.state, st.filled_base) == (OrderState.FILLED, D(1))
    asyncio.run(body())


def test_cancel_reply_proves_a_partial_fill_the_archive_has_not_listed(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        inv = InventoryRepository()
        ex = _limit(a, inv=inv)
        await ex.on_create()
        v.fill(ex.order.id, 0.4)
        await ex.on_stop()
        assert ex.order.state is OrderState.CANCELLED and v.book == {}
        assert inv.get(1, PAIR, "c").net_amount_base == D("0.4")
    asyncio.run(body())


def test_cancel_of_an_already_filled_order_is_not_booked_as_cancelled(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
        v.fill(o.id)
        assert await a.cancel_order(o.id) is True          # gone from the book
        assert not (await _poll(a, o.id)).state.is_terminal
        v.index()
        v.deny_book = True                                 # known gone: fills still resolve it
        st = await _poll(a, o.id)
        assert (st.state, st.filled_base) == (OrderState.FILLED, D(1))
    asyncio.run(body())


def test_cancel_waits_briefly_for_the_fill_that_beat_it(clock, monkeypatch):
    """Controllers stop an order and place its replacement in one go; the wait
    lets the fill reach them before they do."""
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        inv = InventoryRepository()
        ex = _limit(a, inv=inv)
        await ex.on_create()
        v.fill(ex.order.id)
        monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 3.0)

        async def sleep(_s):
            clock[0] += _s
            v.index()
        monkeypatch.setattr(nado, "_late_fill_pause", sleep)
        await ex.on_stop()
        assert ex.order.state is OrderState.FILLED
        assert inv.get(1, PAIR, "c").net_amount_base == D(1)
    asyncio.run(body())


# -- its consumers ---------------------------------------------------------------
def test_market_close_is_not_sent_twice_while_its_fill_is_unlisted(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        ex = PositionExecutor(
            PositionExecutorConfig(
                order_config=OrderExecutorConfig(PAIR, TradeType.BUY, D(1), ExecutionStrategy.MARKET),
                barriers=TripleBarrierConfig()),
            user_id=1, controller_id="c", adapter=a, inventory=InventoryRepository())
        await ex.on_create()
        v.index()
        await ex.on_tick()
        await ex.on_stop()                                  # sends the close
        for _ in range(3):                                  # Delta Neutral re-stops every tick
            a.begin_cycle()
            await ex.on_tick()
            await ex.on_stop()
        closes = [p for p in v.placed if not p[2]]
        assert len(closes) == 1, f"{len(closes)} full-size market closes were sent"
        v.index()
        a.begin_cycle()
        await ex.on_tick()
        assert ex.is_terminated and ex.exit_base == D(1)
    asyncio.run(body())


def _grid(a, inv):
    return GridExecutor(
        GridExecutorConfig(trading_pair=PAIR, side=TradeType.BUY, start_price=D(90), end_price=D(98),
                           limit_price=D(1), total_amount_quote=D(200),
                           min_spread_between_orders=D("0.01"), max_open_orders=2,
                           max_orders_per_batch=2, activation_bounds=None),
        user_id=1, controller_id="c", adapter=a, inventory=inv)


def test_recenter_keeps_a_level_whose_fill_is_unlisted(clock):
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        inv = InventoryRepository()
        ex = _grid(a, inv)
        await ex.on_create()
        lv = ex.levels[1]
        oid, base = lv.open_order_id, lv.amount_base
        v.fill(oid)
        a.begin_cycle()
        await ex.recenter(D(80), D(88))
        assert any(x.open_order_id == oid for x in ex.levels), "the filled level was re-quoted as free"
        v.index()
        a.begin_cycle()
        await ex.on_tick()
        held = next(x for x in ex.levels if x is lv)
        assert held.state is GridLevelState.CLOSE_ORDER_PLACED
        assert abs(inv.get(1, PAIR, "c").net_amount_base - base) < D("0.001")
    asyncio.run(body())


# -- sizes that are not whole lots -----------------------------------------------
LOT = 0.00005
FINE = {PAIR: ProductMeta(product_id=PID, tick_size=D(1), lot_size=D("0.00005"),
                          min_notional=D(100), is_perp=True)}


class LotVenue(LaggingVenue):
    """Sizes reach the venue as the real client sends them: floored to the lot."""

    mid = 100_000.0

    def _floor(self, size):
        size = NadoClient._align_size_to_increment(size, LOT)
        return size if size > 0 else None

    def place_limit_order(self, pid, size, price, is_buy=True, **k):
        if self._floor(size) is None:
            return {"success": False, "error": f"Order size {size} is below minimum increment"}
        return super().place_limit_order(pid, self._floor(size), price, is_buy, **k)

    def place_market_order(self, pid, size, is_buy=True, **k):
        if self._floor(size) is None:
            return {"success": False, "error": f"Order size {size} is below minimum increment"}
        return super().place_market_order(pid, self._floor(size), is_buy, **k)

    def get_market_price(self, _pid, **_k):
        return {"bid": self.mid - 1, "ask": self.mid + 1, "mid": self.mid}


def _fine_grid(a, inv, *, limit_price=D(0), rungs=4):
    return GridExecutor(
        GridExecutorConfig(trading_pair=PAIR, side=TradeType.BUY, start_price=D(98000),
                           end_price=D(99500), limit_price=limit_price,
                           total_amount_quote=D(200) * rungs,
                           min_spread_between_orders=D("0.001"), max_open_orders=rungs,
                           max_orders_per_batch=rungs),
        user_id=1, controller_id="c", adapter=a, inventory=inv)


def test_cancelling_untouched_quotes_books_nothing(clock):
    """The engine asked for 0.002020.. BTC, the venue rested 0.002: the difference
    was booked as a fill on every cancel."""
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        for i in range(20):
            px = D(99000 + 37 * i)
            ex = OrderExecutor(
                OrderExecutorConfig(trading_pair=PAIR, side=TradeType.BUY, amount_base=D(200) / px,
                                    execution_strategy=ExecutionStrategy.LIMIT_MAKER, price=px),
                user_id=1, controller_id="c", adapter=a, inventory=inv)
            await ex.on_create()
            a.begin_cycle()
            await ex.on_stop()
            assert ex.order.state is OrderState.CANCELLED
        assert v.position == 0
        assert inv.get(1, PAIR, "c").net_amount_base == 0
    asyncio.run(body())


def test_cancel_reply_counts_a_fill_on_an_order_the_client_sized_up(clock):
    """Bumped to the minimum notional, the venue order is LARGER than ours: our size
    minus the unfilled part hid a real fill."""
    async def body():
        v = LaggingVenue()
        a = NadoAdapter(v, META)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.9"), D(99))
        v.book[o.id]["amount"] = 1.0
        v.fill(o.id, 0.1)
        await a.cancel_order(o.id)
        assert (await _poll(a, o.id)).filled_base == D("0.1")
    asyncio.run(body())


def test_exact_cancel_reply_settles_the_order_without_the_archive(clock):
    async def body():
        v = LotVenue()
        a = NadoAdapter(v, FINE)
        o = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(200) / D(99000), D(99000))
        v.fill(o.id, 0.001)
        await a.cancel_order(o.id)

        async def denied(**_k):
            return None
        v.get_matches = denied
        st = await _poll(a, o.id)
        assert (st.state, st.filled_base) == (OrderState.CANCELLED, D("0.001"))
    asyncio.run(body())


def test_grid_recenter_without_fills_keeps_the_grid_alive(clock):
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        ex = _fine_grid(a, inv)
        await ex.on_create()
        assert len(v.book) == 4
        a.begin_cycle()
        await ex.recenter(D(98200), D(99700))
        assert not ex.is_terminated and len(v.book) == 4
        assert inv.get(1, PAIR, "c").net_amount_base == 0
    asyncio.run(body())


# -- the grid's own stop-out -----------------------------------------------------
async def _tick(a, ex, clock, seconds=2):
    clock[0] += seconds
    a.begin_cycle()
    await ex.on_tick()


def test_stop_out_waits_for_rungs_whose_fill_is_unlisted(clock):
    """Price fell through the ladder and past the stop. The executor ended with
    STOP_LOSS and no close order, leaving the whole position open."""
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        ex = _fine_grid(a, inv, limit_price=D(97500))
        await ex.on_create()
        for d in list(v.book):
            v.fill(d)
        held, v.mid = v.position, 97000.0
        await _tick(a, ex, clock)
        assert not ex.is_terminated
        v.mid = 98500.0                     # back above the stop: still stopping
        v.index()
        await _tick(a, ex, clock)
        closes = [p for p in v.placed if not p[2]]
        assert [c[3] for c in closes] == [pytest.approx(held)]
        assert len(v.placed) == 5, "the ladder was laid again during its stop-out"
        v.fill(closes[0][0])
        for _ in range(3):                  # sent and filled, but not listed yet
            await _tick(a, ex, clock)
        assert len(v.placed) == 5, "a second flatten was sent while the first was unlisted"
        v.index()
        await _tick(a, ex, clock)
        assert ex.is_terminated and ex.close_type is CloseType.STOP_LOSS
        assert v.position == pytest.approx(0)
        assert inv.get(1, PAIR, "c").net_amount_base == 0
    asyncio.run(body())


def test_stop_out_closes_the_known_part_first_and_the_late_part_once(clock):
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        ex = _fine_grid(a, inv, limit_price=D(97500))
        await ex.on_create()
        rungs = list(v.book)
        v.fill(rungs[0], 0.001)
        v.index()                           # part of one rung is known...
        for d in rungs:
            v.fill(d)                       # ...the rest is not
        held, v.mid = v.position, 97000.0
        for _ in range(8):
            await _tick(a, ex, clock)
            for d, *_ in [p for p in v.placed if not p[2] and p[0] in v.book]:
                v.fill(d)
            v.index()
        closes = [p[3] for p in v.placed if not p[2]]
        assert closes[0] == pytest.approx(0.001) and sum(closes) == pytest.approx(held)
        assert ex.is_terminated and v.position == pytest.approx(0)
        assert inv.get(1, PAIR, "c").net_amount_base == 0
    asyncio.run(body())


def test_stop_out_does_not_sell_again_what_a_close_leg_just_sold(clock):
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        ex = _fine_grid(a, inv, limit_price=D(97500))
        await ex.on_create()
        for d in list(v.book):
            v.fill(d)
        v.index()
        await _tick(a, ex, clock)           # four close legs rest
        legs = [p[0] for p in v.placed if not p[2]]
        assert len(legs) == 4
        v.fill(legs[-1])                    # one fills, unlisted, as the stop hits
        held, v.mid = v.position, 97000.0
        for _ in range(4):
            await _tick(a, ex, clock)
            for p in v.placed[8:]:
                if p[0] in v.book:
                    v.fill(p[0])
        assert sum(p[3] for p in v.placed[8:]) == pytest.approx(held)
        v.index()
        await _tick(a, ex, clock)
        assert ex.is_terminated and v.position == pytest.approx(0)
    asyncio.run(body())


def test_stop_out_survives_failed_cancels(clock):
    """Three failed cancels used to end the executor FAILED over a resting ladder."""
    async def body():
        v = LotVenue()
        a, inv = NadoAdapter(v, FINE), InventoryRepository()
        ex = _fine_grid(a, inv, limit_price=D(97500))
        await ex.on_create()
        cancel = v.cancel_orders

        async def refuse(**_k):
            return {"success": False, "error": "Rate limited"}
        v.cancel_orders, v.mid = refuse, 97000.0
        await _tick(a, ex, clock)
        assert not ex.is_terminated and len(v.book) == 4
        v.cancel_orders = cancel
        await _tick(a, ex, clock)
        assert ex.is_terminated and v.book == {}
    asyncio.run(body())
