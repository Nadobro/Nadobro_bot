"""bootshutdownwindow-05: a placement whose caller is cancelled part way.

SIGTERM and the cycle timeout cancel the coroutine awaiting a placement, but the
request keeps running in its thread and lands. The digest was linked only after
that await, so the order belonged to nobody: the boot sweep skipped the armed
R-Grid rung as "not ours" and told the user the stand-down was clean.
"""
from __future__ import annotations

import asyncio
import threading
from decimal import Decimal as D

import pytest

from src.nadobro.core.async_utils import run_blocking_exec
from src.nadobro.engine.adapter import nado
from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.executors.order_executor import OrderExecutor, OrderExecutorConfig
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import ExecutionStrategy, OrderType, TradeType

PAIR = "BTC-PERP"
META = {PAIR: ProductMeta(product_id=2, tick_size=D(1), lot_size=D("0.001"),
                          min_notional=D(1), is_perp=True)}


class SlowVenue:
    """Placements block in their thread until ``reply`` is set, then land."""

    def __init__(self):
        self.reply = threading.Event()
        self.sent = threading.Event()
        self.book: list[str] = []
        self.triggers: list[str] = []
        self.n = 0

    def _land(self, store):
        self.sent.set()
        assert self.reply.wait(5)
        self.n += 1
        digest = f"0xslow{self.n:059x}"
        store.append(digest)
        return {"success": True, "digest": digest}

    def place_limit_order(self, *_a, **_k):
        return self._land(self.book)

    def cancel_and_place(self, **_k):
        return self._land(self.book)

    async def place_entry_trigger_order(self, **_k):
        return await run_blocking_exec(self._land, self.triggers)

    async def place_reduce_only_stop(self, **_k):
        return await run_blocking_exec(self._land, self.triggers)

    async def cancel_orders(self, *, product_id, digests):
        for d in digests:
            self.book.remove(d)
        return {"success": True}

    async def cancel_trigger_orders(self, *, product_id, digests):
        for d in digests:
            self.triggers.remove(d)
        return {"success": True}


def _place(a, kind):
    if kind == "limit":
        return a.place_order(PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
    if kind == "replace":
        return a.cancel_and_place("0xold", PAIR, TradeType.BUY, OrderType.LIMIT_MAKER, D(1), D(99))
    if kind == "rung":
        return a.place_trigger_order(PAIR, TradeType.BUY, D(1), D(101))
    return a.place_stop_order(PAIR, D(1), D(95), True)


async def _interrupt(v, coro):
    task = asyncio.create_task(coro)
    while not v.sent.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("kind", ["limit", "replace", "rung"])
def test_interrupted_entry_is_linked_and_cancelled(kind):
    async def body():
        v, linked = SlowVenue(), []
        await _interrupt(v, _place(NadoAdapter(v, META, on_place=linked.append), kind))
        v.reply.set()
        await nado.drain_placements(5)
        assert len(linked) == 1, "the order that landed was never linked to the run"
        assert v.book == [] and v.triggers == [], "an entry nobody owns stayed on the venue"
    asyncio.run(body())


def test_interrupted_protective_stop_is_linked_and_left_armed():
    async def body():
        v, linked = SlowVenue(), []
        await _interrupt(v, _place(NadoAdapter(v, META, on_place=linked.append), "stop"))
        v.reply.set()
        await nado.drain_placements(5)
        assert linked == v.triggers and len(linked) == 1
    asyncio.run(body())


def test_drain_gives_up_at_its_timeout():
    async def body():
        v = SlowVenue()
        await _interrupt(v, _place(NadoAdapter(v, META), "limit"))
        assert await nado.drain_placements(0.05) > 0
        v.reply.set()
        assert await nado.drain_placements(5) == 0
    asyncio.run(body())


def test_worker_shutdown_waits_for_the_placement(monkeypatch):
    """The real queue: stop_workers() returns only once the rung is accounted for."""
    from src.nadobro.trading import execution_queue as eq

    async def body():
        v, linked = SlowVenue(), []

        async def handler(_payload):
            await _place(NadoAdapter(v, META, on_place=linked.append), "rung")
        monkeypatch.setattr(eq, "_strategy_handler", None)
        monkeypatch.setattr(eq, "_alert_handler", None)
        eq.register_handlers(handler, handler)
        eq.start_workers(1, 1)
        await eq.enqueue_strategy({"telegram_id": 7, "strategy": "rgrid"}, "boot05")
        while not v.sent.is_set():
            await asyncio.sleep(0.005)
        asyncio.get_running_loop().call_later(0.05, v.reply.set)
        await eq.stop_workers()
        assert len(linked) == 1 and v.triggers == []
    asyncio.run(body())


def test_interrupted_spawn_leaves_no_orderless_executor():
    """A cycle timeout keeps the controller running: an ACTIVE executor without an
    order would hold its slot for good."""
    async def body():
        v = SlowVenue()
        orch = ExecutorOrchestrator()
        ex = OrderExecutor(
            OrderExecutorConfig(trading_pair=PAIR, side=TradeType.BUY, amount_base=D(1),
                                execution_strategy=ExecutionStrategy.LIMIT_MAKER, price=D(99)),
            user_id=1, controller_id="c", adapter=NadoAdapter(v, META))
        await _interrupt(v, orch.spawn(ex))
        v.reply.set()
        await nado.drain_placements(5)
        assert orch.list("c", active_only=True) == [] and v.book == []
    asyncio.run(body())
