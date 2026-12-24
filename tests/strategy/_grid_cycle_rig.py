"""The real run_engine_cycle over the real NadoAdapter and a fake venue."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from src.nadobro.engine import order_lifecycle
from src.nadobro.engine.adapter import nado
from src.nadobro.engine.adapter.nado import ProductMeta
from src.nadobro.engine.executor_base import Executor
from src.nadobro.engine.inventory import InventoryRepository
from tests.engine._fake_client import PID, FakeClient, adapter_for

PRODUCT = "BTC"


class CycleRig:
    def __init__(self, monkeypatch, er, br, ep):
        self.er, self.br, self.now = er, br, [1_800_000_000.0]
        self.v = FakeClient(half_spread=0.01, min_notional=100.0)
        self.v.get_candlesticks = lambda *_a, **_k: []
        self.inv = InventoryRepository()
        self.a = adapter_for(self.v)
        self.a._products = {PRODUCT: next(iter(self.a._products.values()))}
        self.runtime = er.EngineRuntime()
        p = monkeypatch.setattr
        p(er, "RUNTIME", self.runtime)
        p(er, "build_adapter", lambda *_a, **_k: self.a)
        p(er, "build_product_meta_from_catalog", lambda _c: {
            PRODUCT: ProductMeta(PID, D("0.01"), D("0.001"), D(str(self.v.min_notional)), is_perp=True)})
        p(ep, "DbInventoryRepository", lambda: self.inv)
        p(ep, "terminate_engine_executors", lambda *_a, **_k: None)
        p(ep, "clear_controller_progress", lambda *_a, **_k: None)
        p(ep.DbKillSwitchStore, "is_engaged", lambda *_a, **_k: False)
        p(br, "is_process_worker_mode", lambda: True)
        p(br, "is_run_live", lambda *_a, **_k: True)

        async def _no_overlay(*_a, **_k):
            return None
        p(er, "_maybe_apply_overlay", _no_overlay)
        p(nado.time, "time", lambda: self.now[0])
        p(nado, "_LATE_FILL_WAIT_S", 0.0)
        p(nado, "_OPEN_ORDERS_SNAP_TTL_S", 0.0)
        p(Executor, "BASE_BACKOFF", 0.0)
        er._CYCLE_LOCKS.clear()

    def run(self, strategy, **settings):
        from src.nadobro.strategy import strategy_registry as reg
        self.strategy = strategy
        self.state = {**self.br._default_state(), **reg.SETTINGS_STRATEGY_DEFAULTS[strategy],
                      "strategy": strategy, "running": True, "product": PRODUCT, "leverage": 5.0,
                      "pair_max_leverage": 50.0, "strategy_session_id": 1, "runs": 1, **settings}
        return self

    async def cycle(self, n=1):
        for _ in range(n):
            self.now[0] += 45
            out = await self.er.run_engine_cycle(
                1, "mainnet", self.state, self.v, self.v.mid, PRODUCT, PID)
        return out

    @property
    def controller(self):
        return self.runtime._controllers.get((1, "mainnet", self.strategy))

    @property
    def net(self):
        return self.inv.get(1, PRODUCT, self.controller.id).net_amount_base

    def notional(self, side="BUY"):
        return sum(o["size"] * o["price"] for o in self.v.resting(side))


@pytest.fixture
def cycles(monkeypatch):
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br, engine_runtime as er
    from src.nadobro.trading import engine_persistence as ep
    order_lifecycle.clear()
    yield CycleRig(monkeypatch, er, br, ep)
    order_lifecycle.clear()
    er._CYCLE_LOCKS.clear()
