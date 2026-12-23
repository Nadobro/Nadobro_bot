"""An order that left the book before the archive listed its fill.

Findings: gridengine-10, mmengine-offbook-unindexed-fill-cancelled.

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
from src.nadobro.engine.types import ExecutionStrategy, OrderType, TradeType, TripleBarrierConfig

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
            {"digest": r["digest"], "amount": str(int(r["amount"] * 10**18)),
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
