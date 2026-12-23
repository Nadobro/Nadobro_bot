"""Unknown-outcome contract on the engine side.

Findings: infra-03, orders-http-timeout-marked-failed, unknownoutcomesiblings-04.

The venue may have taken an order whose reply was lost. The engine used to treat
that as a failure: ``_guard`` sent the same order up to three times, and the ones
that landed were tracked by nobody, so Stop never cancelled them. Now the adapter
tracks the order under its locally computed digest, looks for it once, and raises
``AdapterOutcomeUnknown`` carrying it; the executor adopts it and never re-sends.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D

import pytest

from src.nadobro.engine.adapter import base, nado
from src.nadobro.engine.adapter.base import AdapterError, OrderState
from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
from src.nadobro.engine.controllers.reverse_grid import ReverseGridController
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.executors.order_executor import OrderExecutor, OrderExecutorConfig
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import ExecutionStrategy, OrderType, TradeType

PAIR = "BTC-PERP"
PID = 2
META = {PAIR: ProductMeta(product_id=PID, tick_size=D(1), lot_size=D("0.001"),
                          min_notional=D(1), is_perp=True)}


class LossyVenue:
    """A NadoClient double: orders land (or not) and every reply is lost."""

    def __init__(self, *, lands: bool = True, readable: bool = True):
        self.lands, self.readable = lands, readable
        self.book: dict[str, dict] = {}
        self.triggers: dict[str, dict] = {}
        self.matches: list[dict] = []
        self.sent: list[str] = []
        self.cancelled: list[str] = []
        self.trigger_cancelled: list[str] = []
        self.accepts_for = 90.0
        self.lossy = True

    def _reply(self, digest, store, row):
        self.sent.append(digest)
        if self.lands:
            store[digest] = row
        if not self.lossy:
            return {"success": True, "digest": digest, "response": {"digest": digest}}
        return {"success": False, "outcome_unknown": True, "error": "no reply",
                "digest": digest, "accepts_until": time.time() + self.accepts_for}

    def _digest(self):
        return "0x" + f"{len(self.sent) + 1:064x}"

    def place_limit_order(self, _pid, size, price, is_buy=True, **_k):
        d = self._digest()
        return self._reply(d, self.book, {"digest": d, "amount": size, "price": price, "is_buy": is_buy})

    def place_market_order(self, _pid, size, is_buy=True, **_k):
        d = self._digest()
        res = self._reply(d, {}, {})
        if self.lands:
            self.matches.append({"digest": d, "base_filled": str(size), "quote_filled": str(size * 100), "fee": "0.01"})
        return res

    def cancel_and_place(self, *, cancel_digests, size, price, is_buy=True, **_k):
        d = self._digest()
        if self.lands:
            for old in cancel_digests:
                self.book.pop(old, None)
        return self._reply(d, self.book, {"digest": d, "amount": size, "price": price, "is_buy": is_buy})

    async def place_entry_trigger_order(self, *, direction_is_buy, trigger_price, size, **_k):
        d = self._digest()
        return self._reply(d, self.triggers, {"order": {"digest": d}, "status": "waiting_price"})

    async def place_reduce_only_stop(self, **_k):
        d = self._digest()
        return self._reply(d, self.triggers, {"order": {"digest": d}, "status": "waiting_price"})

    def get_open_orders(self, _pid, _refresh=False, sender=None):
        return list(self.book.values()) if self.readable else None

    async def get_matches(self, *, product_ids=None, **_k):
        return list(self.matches) if self.readable else None

    async def get_trigger_orders(self, **_k):
        if not self.readable:
            raise RuntimeError("denied")
        return list(self.triggers.values())

    async def cancel_orders(self, *, product_id, digests):
        self.cancelled.extend(digests)
        gone = [d for d in digests if self.book.pop(d, None) is None]
        return {"success": not gone, "error": "order not found" if gone else None}

    async def cancel_trigger_orders(self, *, product_id, digests):
        self.trigger_cancelled.extend(digests)
        gone = [d for d in digests if self.triggers.pop(d, None) is None]
        return {"success": not gone, "error": "order not found" if gone else None}

    def get_market_price(self, _pid, **_k):
        return {"bid": 99.0, "ask": 101.0, "mid": 100.0}


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(Executor, "BASE_BACKOFF", 0.0)


def _limit_executor(adapter):
    return OrderExecutor(
        OrderExecutorConfig(trading_pair=PAIR, side=TradeType.BUY, amount_base=D("0.01"),
                            execution_strategy=ExecutionStrategy.LIMIT_MAKER, price=D(90)),
        user_id=1, controller_id="c", adapter=adapter)


# -- the executor path --------------------------------------------------------
@pytest.mark.parametrize("readable", [True, False])
def test_lost_reply_is_sent_once_and_stop_cancels_the_live_order(readable):
    async def body():
        v = LossyVenue(readable=readable)
        ex = _limit_executor(NadoAdapter(v, META))
        orch = ExecutorOrchestrator()
        assert await orch.spawn(ex)
        assert len(v.sent) == 1, f"the same order was sent {len(v.sent)} times"
        assert ex.order is not None and ex.order.id == v.sent[0]
        v.readable = True
        await ex.on_stop()
        assert v.book == {}, "the order that landed is still resting after Stop"
    asyncio.run(body())


def test_order_that_never_landed_is_held_then_released():
    """Absent from the book is not proof while the venue may still accept it."""
    async def body():
        v = LossyVenue(lands=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        oid = err.value.order.id
        assert err.value.digest == oid
        a.begin_cycle()
        assert (await a.order_status(oid)).state is OrderState.OPEN
        a._unresolved[oid] = time.time() - 1
        a.begin_cycle()
        assert (await a.order_status(oid)).state is OrderState.CANCELLED
    asyncio.run(body())


def test_order_that_lands_late_is_picked_up_with_its_fills():
    async def body():
        v = LossyVenue(lands=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.place_order(PAIR, TradeType.BUY, OrderType.MARKET, D("0.01"))
        oid = err.value.order.id
        assert err.value.order.state is OrderState.PARTIALLY_FILLED and err.value.order.filled_base == 0
        v.matches.append({"digest": oid, "base_filled": "0.01", "quote_filled": "1.0", "fee": "0.01"})
        a.begin_cycle()
        st = await a.order_status(oid)
        assert st.state is OrderState.FILLED and st.filled_base == D("0.01")
        assert oid not in a._unresolved
    asyncio.run(body())


def test_lost_reply_found_on_the_venue_returns_the_order():
    async def body():
        v = LossyVenue()
        linked = []
        a = NadoAdapter(v, META, on_place=linked.append)
        order = await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        assert order.id == v.sent[0] and order.state is OrderState.OPEN
        filled = await a.place_order(PAIR, TradeType.BUY, OrderType.MARKET, D("0.01"))
        assert filled.state is OrderState.FILLED and filled.filled_base == D("0.01")
        assert linked == v.sent, "Stop's sweep and volume attribution need the session link"
    asyncio.run(body())


def test_unknown_order_is_linked_and_registered_even_when_unresolved():
    async def body():
        v = LossyVenue(readable=False)
        linked = []
        a = NadoAdapter(v, META, on_place=linked.append)
        with pytest.raises(base.AdapterOutcomeUnknown):
            await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        assert linked == v.sent and v.sent[0] in a._orders
    asyncio.run(body())


def test_plain_rejection_is_still_a_plain_error():
    async def body():
        v = LossyVenue()
        v.place_limit_order = lambda *_a, **_k: {"success": False, "error": "account health"}
        with pytest.raises(AdapterError) as err:
            await NadoAdapter(v, META).place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        assert not isinstance(err.value, base.AdapterOutcomeUnknown)
    asyncio.run(body())


def test_cancel_and_place_lost_reply_tracks_the_new_order():
    async def body():
        v = LossyVenue(readable=False)
        v.book["0xold"] = {"digest": "0xold", "amount": 0.01, "price": 90}
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.cancel_and_place("0xold", PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(91))
        new = err.value.order.id
        assert new == v.sent[0]
        v.readable = True
        assert await a.cancel_order(new) and v.book == {}
    asyncio.run(body())


def test_unknown_without_a_digest_fails_once_and_is_never_retried():
    async def body():
        v = LossyVenue()
        sent = []

        def place(*_a, **_k):
            sent.append(1)
            return {"success": False, "outcome_unknown": True, "error": "no reply", "digest": None}

        v.place_limit_order = place
        ex = _limit_executor(NadoAdapter(v, META))
        assert await ExecutorOrchestrator().spawn(ex) is False
        assert sent == [1] and ex.is_terminated
    asyncio.run(body())


# -- triggers -----------------------------------------------------------------
def _revgrid(adapter):
    return ReverseGridController(
        user_id=1, orchestrator=object(), adapter=adapter, inventory=None,
        configs={"trading_pair": PAIR, "levels": 2, "step_pct": D("0.01"),
                 "order_amount_quote": D(100), "revgrid_chop_stand_down": False})


@pytest.mark.parametrize("readable", [True, False])
def test_reverse_grid_tracks_a_rung_whose_reply_was_lost(readable):
    """unknownoutcomesiblings-04: the rung was re-placed on the next tick and the
    first one outlived Stop, opening a position after the user had stopped."""
    async def body():
        v = LossyVenue()
        a = NadoAdapter(v, META)

        async def held(_p):
            return D(0)
        a.held_base = held
        c = _revgrid(a)
        await c.on_start()
        v.readable = readable
        await c.on_tick()
        v.lossy, v.readable = False, True
        for _ in range(12):
            a.begin_cycle()
            await c.on_tick()
        assert len(v.triggers) == 4, f"{len(v.triggers)} rungs armed for a 4-rung ladder"
        await c.on_stop("user")
        assert v.triggers == {}, "a rung outlived Stop"
    asyncio.run(body())


def test_rung_that_never_landed_is_not_relaid_until_the_venue_cannot_take_it():
    async def body():
        v = LossyVenue(lands=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.place_trigger_order(PAIR, TradeType.BUY, D(1), D(101))
        oid = err.value.order.id
        assert await a.list_trigger_orders(PAIR) == [oid]
        with pytest.raises(AdapterError):
            await a.cancel_trigger_order(oid)       # "not found" proves nothing yet
        a._unresolved[oid] = time.time() - 1
        assert await a.list_trigger_orders(PAIR) == []
        assert await a.cancel_trigger_order(oid) is True, "past the deadline and absent: gone"
        assert oid not in a._trigger_orders and oid not in a._unresolved
    asyncio.run(body())


def test_stop_with_a_lost_reply_never_replaces_the_working_stop():
    """The old stop may be the only one on the venue, so it must stay armed; the
    new one may be live too, so it must be cancelled later, never forgotten."""
    async def body():
        v = LossyVenue()
        v.lossy = False
        a = NadoAdapter(v, META)
        c = _revgrid(a)
        await c.on_start()
        await c._ensure_stop(D(1), D(95))
        good = c._stop_digest
        v.lossy, v.readable = True, False
        await c._ensure_stop(D(1), D(98))
        assert c._stop_digest == good and good in v.triggers
        v.lossy, v.readable = False, True
        await c._retry_stale_stops()
        assert set(v.triggers) == {good}
    asyncio.run(body())


def test_missing_stop_is_not_hidden_by_the_grace_window():
    """A stop we are unsure of must not be reported as armed."""
    async def body():
        v = LossyVenue(lands=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown):
            await a.place_stop_order(PAIR, D(1), D(95), True)
        assert await a.list_trigger_orders(PAIR) == []
    asyncio.run(body())


def _landed_filled_and_unreadable(v):
    """The order lands and fills at once; the reply and the archive both miss it."""
    row = next(iter(v.book.values()))
    v.book.clear()
    return {"digest": row["digest"], "base_filled": str(row["amount"]),
            "quote_filled": str(row["amount"] * row["price"]), "fee": "0"}


def test_cancel_does_not_write_off_a_lost_order_that_filled(monkeypatch):
    """Stop, a requote or a recenter cancels it before the archive lists the fill:
    it was finalised CANCELLED(0), for good."""
    async def body():
        v = LossyVenue(readable=False)
        a, inv = NadoAdapter(v, META), InventoryRepository()
        ex = _limit_executor(a)
        ex.inventory = inv
        await ex.on_create()
        v.readable = True
        late = _landed_filled_and_unreadable(v)

        async def listed_a_second_later(_s):
            v.matches.append(late)
        monkeypatch.setattr(nado, "_late_fill_pause", listed_a_second_later)
        a.begin_cycle()
        await ex.on_stop()
        assert ex.order.state is OrderState.FILLED
        assert inv.get(1, PAIR, "c").net_amount_base == D("0.01")
    asyncio.run(body())


def test_cancelled_lost_order_stays_open_until_the_archive_had_its_time(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(nado.time, "time", lambda: now[0])
    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0)

    async def body(fills):
        v = LossyVenue(readable=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        oid = err.value.digest
        v.readable = True
        late = _landed_filled_and_unreadable(v)
        assert await a.cancel_order(oid)
        now[0] += nado._FILL_INDEX_LAG_S - 1
        a.begin_cycle()
        assert not (await a.order_status(oid)).state.is_terminal
        if fills:
            v.matches.append(late)
        now[0] += 2                       # not the 90s the venue might have taken it for
        a.begin_cycle()
        return (await a.order_status(oid)).state
    assert asyncio.run(body(True)) is OrderState.FILLED
    assert asyncio.run(body(False)) is OrderState.CANCELLED


def test_denied_book_never_finalises_a_cancelled_lost_order(monkeypatch):
    """It may have landed after the cancel looked for it."""
    now = [time.time()]
    monkeypatch.setattr(nado.time, "time", lambda: now[0])
    monkeypatch.setattr(nado, "_LATE_FILL_WAIT_S", 0.0)

    async def body():
        v = LossyVenue(lands=False)
        a = NadoAdapter(v, META)
        with pytest.raises(base.AdapterOutcomeUnknown) as err:
            await a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D("0.01"), D(90))
        oid = err.value.digest
        assert await a.cancel_order(oid)
        v.book[oid] = {"digest": oid, "amount": 0.01, "price": 90, "is_buy": True}
        v.readable = False

        async def nothing_listed(**_k):
            return []
        v.get_matches = nothing_listed    # the archive has its own budget and answers
        now[0] += 60
        a.begin_cycle()
        assert not (await a.order_status(oid)).state.is_terminal
        v.readable = True
        a.begin_cycle()
        assert (await a.order_status(oid)).state is OrderState.OPEN
        assert await a.cancel_order(oid) and v.book == {}
    asyncio.run(body())
