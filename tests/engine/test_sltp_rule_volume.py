"""Owner rule 2026-12-24 for the Volume controller: SL and TP are a percentage of the run's
margin, judged on realized + unrealized - fees of the run, in every phase that holds coins."""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import TradeType
from tests.engine.controllers.test_volume_bot_algos import SpreadAdapter, _vb

# $200 with SL 5% and TP 50%.
OWNER = {"total_amount_quote": "200", "vol_session_loss_limit_usd": "10", "vol_profit_target_usd": "100"}


class Venue(SpreadAdapter):
    closed = False                      # no book at all: a market outside its hours

    async def order_book(self, trading_pair):
        if self.closed:
            raise RuntimeError("no book")
        return await super().order_book(trading_pair)


async def _run(phase: str, **cfg):
    venue, orch = Venue(mid=D(100), auto_fill_market=False), ExecutorOrchestrator()
    c = _vb(venue, orch, **{**OWNER, **cfg})
    await orch.spawn_controller(c)
    buy = orch.get(c.buy_id).order
    if phase != "flat":
        part = phase == "part_filled_buy"
        venue.fill_order(buy.id, amount=buy.amount_base * D("0.6") if part else None, price=D(100), partial=part)
        await orch.tick_controller(c.id)
        assert c.phase == ("pending_fill" if part else "pending_close_fill")
    if phase == "market_closed":
        venue.closed = True
        c.leg_quoted_ts -= 60
        await orch.tick_controller(c.id)
        c._enter_market_closed()
        venue.closed = False
    return venue, orch, c


async def _worth(venue, orch, c, usd: str):
    """A tick in which the run as a whole is worth ``usd``."""
    bid = (await venue.order_book("KBTC")).best_bid
    c.session_realized_pnl_usd += D(usd) - c._run_result(bid)
    c._last_bag_check_ts = 0.0
    await orch.tick_controller(c.id)


HOLDING = ["part_filled_buy", "resting_sell", "market_closed"]


@pytest.mark.parametrize("phase", ["flat", *HOLDING])
@pytest.mark.parametrize("before,at,reason", [
    ("-9.99", "-10.00", "session_loss_limit"), ("99.99", "100.00", "take_profit")])
def test_the_owners_example(phase, before, at, reason):
    async def go():
        venue, orch, c = await _run(phase)
        await _worth(venue, orch, c, before)
        assert not c._emergency_exit_reason and not c.completed
        await _worth(venue, orch, c, at)
        assert c._emergency_exit_reason == reason
        held = c._held_base()
        for _ in range(4):
            if c.completed:
                break
            sell = orch.get(c.sell_id or "")
            if sell is not None and not sell.is_terminated:
                venue.fill_order(sell.order.id, price=sell.order.price)
            await orch.tick_controller(c.id)
        assert c.completed and c.stop_reason == reason and c._held_base() == 0
        sold = sum(o.filled_base for o in venue._orders.values() if o.side is TradeType.SELL)
        assert sold == held
        assert not [o for o in venue._orders.values() if not o.state.is_terminal]
    asyncio.run(go())


@pytest.mark.parametrize("phase", HOLDING)
def test_the_exit_crosses_at_once_and_buys_no_more(phase):
    async def go():
        venue, orch, c = await _run(phase)
        buys = len([o for o in venue.placed if o.side is TradeType.BUY])
        await _worth(venue, orch, c, "-10")
        sell, bid = venue.placed[-1], (await venue.order_book("KBTC")).best_bid
        assert sell.side is TradeType.SELL and sell.price < bid and sell.amount_base == c._held_base()
        assert len([o for o in venue.placed if o.side is TradeType.BUY]) == buys
    asyncio.run(go())


def test_a_raised_and_a_lowered_number_count_from_the_next_look():
    async def go():
        venue, orch, c = await _run("resting_sell")
        c.session_loss_limit_usd = D(20)
        await _worth(venue, orch, c, "-15")
        assert not c._emergency_exit_reason
        c.session_loss_limit_usd = D(4)
        await _worth(venue, orch, c, "-4")
        assert c._emergency_exit_reason == "session_loss_limit"
    asyncio.run(go())


@pytest.mark.parametrize("book", ["none", "crossed"])
def test_a_book_that_cannot_be_read_is_neither_a_loss_nor_a_profit(book):
    async def go():
        venue, orch, c = await _run("resting_sell")
        venue.closed, venue.spread_bp = book == "none", D(-20) if book == "crossed" else venue.spread_bp
        c.session_realized_pnl_usd = D(500)
        c._last_bag_check_ts = 0.0
        await orch.tick_controller(c.id)
        assert not c._emergency_exit_reason
    asyncio.run(go())


def test_no_take_profit_means_none():
    async def go():
        venue, orch, c = await _run("resting_sell", vol_profit_target_usd="0")
        await _worth(venue, orch, c, "5000")
        assert not c._emergency_exit_reason
    asyncio.run(go())


def test_the_wait_after_a_refused_order_does_not_hold_the_stop():
    async def go():
        venue, orch, c = await _run("resting_sell")
        c._retry_at = 9e12
        await _worth(venue, orch, c, "-10")
        assert venue.placed[-1].price < 100 and c.last_order_kind == "sell_cross"
    asyncio.run(go())


def test_a_rebuilt_controller_goes_on_with_the_coins_it_holds():
    async def go():
        venue, orch = Venue(mid=D(96), auto_fill_market=False), ExecutorOrchestrator()
        c = _vb(venue, orch, **OWNER, restore_open_base="2", restore_open_cost="200",
                restore_session_realized_pnl_usd="-1.5")
        await orch.spawn_controller(c)
        assert [(o.side, o.amount_base) for o in venue.placed] == [(TradeType.SELL, D(2))]
        assert c.volume_metrics()["vol_open_base"] == 2.0
        assert D("-9.9") < c._run_result(D(96)) < D("-9.5")
        await _worth(venue, orch, c, "-10")
        assert c._emergency_exit_reason == "session_loss_limit"
    asyncio.run(go())


def test_a_rest_too_small_to_sell_stays_in_the_result_and_goes_with_the_next_sell():
    async def go():
        venue, orch, c = await _run("resting_sell")
        venue._min_notional = D(50)
        bought = c.entry_base
        sell = orch.get(c.sell_id).order
        venue.fill_order(sell.id, amount=bought * D("0.9"), price=D(100), partial=True)
        await venue.cancel_order(sell.id)
        await orch.tick_controller(c.id)
        left = bought - bought * D("0.9")
        assert c.phase == "pending_fill" and c._held_base() == left
        assert abs(c.session_realized_pnl_usd) < 1, "coins still held were booked as a loss"
        buy = orch.get(c.buy_id).order
        venue.fill_order(buy.id, price=D(100))
        await orch.tick_controller(c.id)
        assert venue.placed[-1].side is TradeType.SELL
        assert venue.placed[-1].amount_base == left + buy.amount_base
    asyncio.run(go())


@pytest.mark.parametrize("bid_now,stops", [(D(130), False), (D(100), True)])
def test_a_rest_is_part_of_the_result_a_cycle_ends_on(bid_now, stops):
    """Realized alone is past -$10 here; the coins still held decide whether the run is."""
    async def go():
        venue, orch, c = await _run("resting_sell")
        venue._min_notional = D(50)
        sell = orch.get(c.sell_id).order
        venue.fill_order(sell.id, amount=c.entry_base * D("0.9"), price=D(100), partial=True)
        await venue.cancel_order(sell.id)
        venue._mid = bid_now
        c._last_bag_check_ts = 9e12              # only the look at the end of the cycle counts
        c.session_realized_pnl_usd = D("-10")
        await orch.tick_controller(c.id)
        assert c.completed is stops and (c.stop_reason == "session_loss_limit") is stops
    asyncio.run(go())
