"""LOSS-LIMIT-REDUCE-ONLY: a hit loss limit stops new exposure and nothing else.

Every controller is driven through ``orch.tick_controller`` with a risk engine whose
state says "limit hit", the way ``EngineRuntime.tick`` feeds it. Three promises:
opening orders come off the venue, nothing new is opened, and exits keep working.
"""
from __future__ import annotations

import asyncio
import time
from decimal import Decimal

import pytest

from tests.engine._mock_nado import MockNadoAdapter

from src.nadobro.engine.adapter.base import AdapterError
from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController, DNPhase
from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
from src.nadobro.engine.controllers.fill_anchored import FillAnchoredQuotingController
from src.nadobro.engine.controllers.grid_trading import GridController
from src.nadobro.engine.controllers.market_making import MarketMakingController
from src.nadobro.engine.controllers.reverse_grid import ReverseGridController
from src.nadobro.engine.controllers.rgrid import RGridController
from src.nadobro.engine.controllers.volume_bot import VolumeBotController
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.risk import RiskEngine
from src.nadobro.engine.types import PositionAction, RiskLimits, RiskState, TradeType

PAIR = "BTC-PERP"


class Rig:
    def __init__(self, cls, configs, **adapter_kw):
        adapter_kw.setdefault("mid", Decimal(100))
        adapter_kw.setdefault("auto_fill_market", True)
        self.adapter = MockNadoAdapter(**adapter_kw)
        self.state = RiskState()
        self.orch = ExecutorOrchestrator(
            risk_engine=RiskEngine(RiskLimits()), risk_state_provider=lambda _cid: self.state,
        )
        self.c = cls(user_id=1, orchestrator=self.orch, adapter=self.adapter,
                     inventory=InventoryRepository(), configs=configs, controller_id="C")

    def hit(self, on=True):
        self.state = RiskState(is_blocked=on, block_reason="max_drawdown" if on else None)

    async def tick(self, n=1):
        for _ in range(n):
            await self.orch.tick_controller(self.c.id)

    def resting(self, side=None):
        return [
            o for o in self.adapter.placed
            if not getattr(self.adapter._orders[o.id], "state").is_terminal and (side is None or o.side is side)
        ]


GRID = {"trading_pair": PAIR, "start_price": "98", "end_price": "102", "limit_price": "80",
        "total_amount_quote": "100", "min_spread_between_orders": "0.01", "max_open_orders": 4}
MM = {"trading_pair": PAIR, "spread_bid_pct": "0.001", "spread_ask_pct": "0.001",
      "order_amount_quote": "100", "price_distance_tolerance": "0.0001", "max_base_quote": "1000"}
ANCHORED = {"trading_pair": PAIR, "anchor_mode": "grid", "spread_bid_pct": "0.001",
            "spread_ask_pct": "0.001", "order_amount_quote": "100", "price_distance_tolerance": "0.0001"}
RGRID = {"trading_pair": PAIR, "spread_bid_pct": "0.001", "spread_ask_pct": "0.001",
         "order_amount_quote": "100", "price_distance_tolerance": "0.0001", "rgrid_chop_stand_down": False}
CASES = {
    "mid": (MarketMakingController, MM),
    "grid": (GridController, GRID),
    "anchored": (FillAnchoredQuotingController, ANCHORED),
    "rgrid": (RGridController, RGRID),
}


@pytest.mark.parametrize("name", CASES)
def test_flat_book_goes_quiet_and_comes_back(name):
    cls, cfg = CASES[name]

    async def body():
        r = Rig(cls, dict(cfg))
        await r.orch.spawn_controller(r.c)
        await r.tick(2)
        before = len(r.resting())
        r.hit()
        await r.tick(4)
        assert r.resting() == [], "opening orders are off the venue"
        placed = len(r.adapter.placed)
        for mid in ("99", "101", "100"):
            r.adapter.set_mid(Decimal(mid))
            await r.tick(2)
        assert len(r.adapter.placed) == placed, "nothing is opened while the limit is hit"
        r.hit(False)
        await r.tick(3)
        assert before == 0 or r.resting(), "quoting resumes once the limit clears"

    asyncio.run(body())


@pytest.mark.parametrize("name", ["mid", "anchored"])
def test_makers_keep_only_a_reducing_quote_no_larger_than_the_position(name):
    cls, cfg = CASES[name]

    async def body():
        r = Rig(cls, dict(cfg))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        bid = r.resting(TradeType.BUY)[-1]
        held = bid.amount_base / 4
        r.adapter.fill_order(bid.id, amount=held, price=bid.price, partial=True)
        await r.tick()
        r.hit()
        await r.tick(3)
        assert r.resting(TradeType.BUY) == [], "no adds"
        asks = r.resting(TradeType.SELL)
        assert len(asks) == 1, "the way out stays quoted"
        assert asks[0].amount_base <= held, "it cannot flip the position"
        ex = r.orch.list(r.c.id, active_only=True)[0]
        assert ex.config.position_action is PositionAction.CLOSE, "and the venue will not let it"

    asyncio.run(body())


def test_grid_keeps_the_close_leg_of_a_filled_level():
    async def body():
        r = Rig(GridController, dict(GRID))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        buy = r.resting(TradeType.BUY)[0]
        r.adapter.fill_order(buy.id)
        r.hit()
        await r.tick(3)
        assert r.resting(TradeType.BUY) == []
        assert len(r.resting(TradeType.SELL)) == 1, "the filled level still takes its profit"

    asyncio.run(body())


def test_a_withdraw_whose_cancel_fails_is_retried():
    async def body():
        r = Rig(GridController, dict(GRID))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        assert r.resting(TradeType.BUY)
        real = r.adapter.cancel_order

        async def refuse(_oid):
            raise RuntimeError("venue busy")

        r.adapter.cancel_order = refuse
        r.hit()
        await r.tick()
        assert r.resting(TradeType.BUY), "still live, and still known"
        r.adapter.cancel_order = real
        await r.tick()
        assert r.resting(TradeType.BUY) == []

    asyncio.run(body())


def test_reverse_grid_takes_armed_rungs_off_and_rearms_later():
    async def body():
        r = Rig(ReverseGridController,
                {"trading_pair": PAIR, "levels": 2, "step_pct": Decimal("0.01"),
                 "order_amount_quote": Decimal(100), "revgrid_chop_stand_down": False},
                tick=Decimal("0.01"), lot=Decimal("0.0001"), min_notional=Decimal(1),
                venue_held={PAIR: Decimal(0)})
        await r.orch.spawn_controller(r.c)
        await r.tick()
        assert len(await r.adapter.list_trigger_orders(PAIR)) == 4
        r.hit()
        await r.tick(2)
        assert await r.adapter.list_trigger_orders(PAIR) == []
        r.hit(False)
        await r.tick(2)
        assert len(await r.adapter.list_trigger_orders(PAIR)) == 4

    asyncio.run(body())


def test_reverse_grid_keeps_the_stop_of_an_open_position():
    async def body():
        r = Rig(ReverseGridController,
                {"trading_pair": PAIR, "levels": 2, "step_pct": Decimal("0.01"),
                 "order_amount_quote": Decimal(100), "revgrid_chop_stand_down": False},
                tick=Decimal("0.01"), lot=Decimal("0.0001"), min_notional=Decimal(1),
                venue_held={PAIR: Decimal(0)})
        await r.orch.spawn_controller(r.c)
        await r.tick()
        r.adapter.set_mid(Decimal("101.1"))
        r.adapter.cross_triggers(Decimal("101.1"))
        r.hit()
        await r.tick(3)
        assert r.c._stop_digest or getattr(r.c, "_stop", None), "the protective stop is armed"
        assert all(rung.fired for rung in r.c._rungs), "no adds left"

    asyncio.run(body())


def test_volume_bot_sells_what_it_holds_then_waits():
    async def body():
        r = Rig(VolumeBotController,
                {"vol_taker_mode": 0, "trading_pair": "KBTC", "total_amount_quote": "100",
                 "target_volume_usd": "1000"})
        await r.orch.spawn_controller(r.c)
        buy = r.orch.get(r.c.buy_id).order
        r.adapter.fill_order(buy.id, amount=buy.amount_base / 2, price=buy.price, partial=True)
        r.hit()
        await r.tick(2)
        assert r.resting(TradeType.BUY) == []
        sells = r.resting(TradeType.SELL)
        assert sells and sells[-1].amount_base <= buy.amount_base / 2
        r.adapter.fill_order(sells[-1].id)
        await r.tick(3)
        buys = [o for o in r.adapter.placed if o.side is TradeType.BUY]
        assert len(buys) == 1, "no new round trip while the limit is hit"

    asyncio.run(body())


def test_delta_neutral_closes_on_time_and_opens_no_new_hedge():
    async def body():
        r = Rig(DeltaNeutralController,
                {"trading_pair_long": "L", "trading_pair_short": "S", "hedge_ratio": "1",
                 "leg_amount_quote": "50", "max_drift_pct": "0.05", "funding_exit_enabled": False,
                 "hold_seconds": 0, "cycles": 3, "cycle_gap_seconds": 0})
        await r.orch.spawn_controller(r.c)
        assert len(r.orch.list(r.c.id, active_only=True)) == 2
        r.hit()
        await r.tick(6)
        assert r.orch.list(r.c.id, active_only=True) == [], "the planned exit still ran"
        assert r.c.cycles_completed == 1 and r.c.phase is DNPhase.WAITING

    asyncio.run(body())


def test_dynamic_grid_withdraws_its_ladder():
    async def body():
        r = Rig(DynamicGridController,
                {"trading_pair": PAIR, "total_amount_quote": "100", "max_open_orders": 4,
                 "spread_pct": "0.01", "min_spread_between_orders": "0.005"})
        await r.orch.spawn_controller(r.c)
        await r.tick(2)
        r.hit()
        await r.tick(3)
        assert [o for o in r.resting() if o.side is TradeType.BUY] == []
        placed = len(r.adapter.placed)
        await r.tick(3)
        assert len(r.adapter.placed) == placed

    asyncio.run(body())


def test_kill_switch_still_freezes_everything():
    async def body():
        r = Rig(MarketMakingController, dict(MM))
        await r.orch.spawn_controller(r.c)
        r.orch.risk.kill_switch_on("ops")
        await r.tick()
        assert any(ev.kind == "controller_skipped" for ev in r.orch.event_log)
        assert r.adapter.placed == []

    asyncio.run(body())


def test_a_rejected_close_leg_neither_strands_the_other_entries_nor_kills_the_grid():
    async def body():
        r = Rig(GridController, dict(GRID))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        buy = r.resting(TradeType.BUY)[0]
        r.adapter.fill_order(buy.id, amount=buy.amount_base / 2, price=buy.price, partial=True)
        real = r.adapter.place_order

        async def reject(*_a, **_k):
            raise AdapterError("post-only would cross")

        r.adapter.place_order = reject
        r.hit()
        await r.tick(2)
        assert r.resting(TradeType.BUY) == [] and r.c.is_active
        assert len(r.orch.list(r.c.id, active_only=True)) == 1, "the executor that holds the stop lives on"
        r.adapter.place_order = real
        await r.tick()
        closes = r.resting(TradeType.SELL)
        assert [o.amount_base for o in closes] == [buy.amount_base / 2]

    asyncio.run(body())


def test_an_order_whose_cancel_failed_is_cancelled_again():
    async def body():
        r = Rig(RGridController, dict(RGRID))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        for mid in ("100.2", "100.1", "99.9", "99.8"):       # until a leg becomes postable
            r.adapter.set_mid(Decimal(mid))
            await r.tick()
            if r.resting():
                break
        assert r.resting()
        real = r.adapter.cancel_order

        async def refuse(_oid):
            raise AdapterError("venue busy")

        r.adapter.cancel_order = refuse
        r.hit()
        await r.tick(2)
        assert r.resting()
        r.adapter.cancel_order = real
        await r.tick()
        assert r.resting() == []

    asyncio.run(body())


def test_reverse_grid_takes_rungs_off_even_when_the_market_cannot_be_read():
    async def body():
        r = Rig(ReverseGridController,
                {"trading_pair": PAIR, "levels": 2, "step_pct": Decimal("0.01"),
                 "order_amount_quote": Decimal(100), "revgrid_chop_stand_down": False},
                tick=Decimal("0.01"), lot=Decimal("0.0001"), min_notional=Decimal(1),
                venue_held={PAIR: Decimal(0)})
        await r.orch.spawn_controller(r.c)
        await r.tick()
        r.adapter.venue_held = {}
        r.hit()
        await r.tick()
        assert await r.adapter.list_trigger_orders(PAIR) == []

    asyncio.run(body())


def test_a_hit_reaches_a_controller_that_is_backing_off():
    async def body():
        r = Rig(GridController, dict(GRID))
        await r.orch.spawn_controller(r.c)
        await r.tick()
        r.orch._controller_backoff_until[r.c.id] = time.time() + 60
        r.hit()
        await r.tick()
        assert r.resting(TradeType.BUY) == []

    asyncio.run(body())
