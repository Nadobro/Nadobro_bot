"""What the SL and TP of a copy are judged on must hold every cost and every loss of that
copy, and nothing of the user's own. Real poll, fake venue, accounts kept as the database
keeps them. $200 budget, SL 5% = -$10."""

from __future__ import annotations

import asyncio

import pytest

from src.nadobro.quant.sltp_overshoot import close_fee_rate
from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER, Rig

E = 100.0


@pytest.fixture()
def rig(monkeypatch):
    r = Rig(monkeypatch)
    r.mirror.update(total_allocated_usd=200.0, cumulative_stop_loss_pct=5.0, cumulative_take_profit_pct=50.0,
                    cumulative_fees_usd=0.0, margin_per_trade=2000.0)

    def book(_m, *, pnl_delta=0.0, fees_delta=0.0, volume_delta=0.0):
        r.mirror["cumulative_pnl"] += pnl_delta
        r.mirror["cumulative_fees_usd"] += fees_delta

    monkeypatch.setattr(cs, "update_mirror_accounting", book)
    monkeypatch.setattr(cs, "TP_CONFIRM_GAP_SECONDS", 0.0)
    full = r.venue.get_all_positions
    monkeypatch.setattr(r.venue, "get_all_positions", lambda **_k: [      # Nado has no PnL field
        {k: v for k, v in p.items() if k != "unrealized_pnl" or r.venue.entry} for p in full()])
    r.fee = 0.0                     # what a market order's answer says about its fee
    plain = r._market_order

    def order(**k):
        reply = plain(**k)
        return {**reply, "fee": r.fee} if "fee" in reply else reply

    monkeypatch.setattr(cs, "execute_market_order", order)
    return r


def _grow(rig):
    """The leader doubles; the copy follows with a market order."""
    rig.mirror["total_allocated_usd"] = 1000.0
    rig.row(1, 4.0)
    rig.poll({1: 10.0})
    rig.poll({1: 20.0})


def test_the_fee_of_an_add_counts(rig):
    rig.fee = 0.75
    _grow(rig)
    assert rig.sent == [(4.0, False)] and rig.open_rows[0]["size"] == 8.0
    assert rig.mirror["cumulative_fees_usd"] == pytest.approx(0.75)


def test_the_fee_of_an_add_confirmed_later_counts(rig):
    rig.lose = "filled"
    _grow(rig)
    rig.lose = None
    rig.archive["0xlostioc"] = {"fill_size": 4.0, "fill_price": E, "fee": 0.5, "builder_fee": 0.25,
                                "digest": "0xlostioc", "is_filled": True}
    rig.poll({1: 20.0})
    assert rig.open_rows[0]["size"] == 8.0
    assert rig.mirror["cumulative_fees_usd"] == pytest.approx(0.75)


def test_a_fee_the_exchange_has_not_told_is_not_zero(rig):
    rig.row(1, 4.0)
    rig.poll({1: 10.0})
    rig.poll({})
    assert not rig.open_rows
    assert rig.mirror["cumulative_fees_usd"] == pytest.approx(4.0 * E * close_fee_rate())
    _grow(rig)
    assert rig.mirror["cumulative_fees_usd"] == pytest.approx(8.0 * E * close_fee_rate())


def test_a_close_whose_price_is_unknown_keeps_its_loss(rig, monkeypatch):
    """The trader closes at a loss of $12 and the answer has no price: the stop still ends the copy."""
    rig.row(1, 4.0)
    rig.row(2, 1.0)
    rig.mirror["cumulative_stop_loss_pct"] = 0.0
    rig.venue.mid[1] = 97.0
    rig.poll({1: 10.0, 2: 10.0})
    priced = cs.execute_market_order
    monkeypatch.setattr(cs, "execute_market_order", lambda **k: {**priced(**k), "price": 0.0})
    rig.poll({2: 10.0})
    assert [r["product_id"] for r in rig.open_rows] == [2]
    assert rig.mirror["cumulative_pnl"] == pytest.approx(-12.0)
    rig.mirror["cumulative_stop_loss_pct"] = 5.0
    rig.poll({2: 10.0})
    assert not rig.mirror["active"]


def test_an_unread_coin_that_was_trimmed_counts_with_what_is_left_of_it(rig):
    """-$8 when last read, then half was sold: -$4 is booked and -$4 is open, not -$8."""
    rig.row(1, 4.0)
    rig.venue.mid[1] = 98.0
    rig.poll({1: 10.0})
    rig.poll({1: 5.0})
    assert rig.open_rows[0]["size"] == pytest.approx(2.0)
    rig.venue.mid[1] = 0.0
    rig.poll({1: 5.0})
    assert rig.mirror["active"] and not rig.mirror["stop_requested"]


@pytest.mark.parametrize("own_entry,price,runs", [
    (50.0, 97.0, False),        # the user's own coins are far in profit, the copy is at -$12
    (150.0, 99.0, True),        # the user's own coins are far in loss, the copy is at -$4
])
def test_the_users_own_coins_on_the_same_market_do_not_count(rig, own_entry, price, runs):
    rig.row(1, 4.0)
    rig.venue.pos[1] = 12.0                              # 8 of them are the user's
    rig.venue.entry = (4.0 * E + 8.0 * own_entry) / 12.0
    rig.venue.mid[1] = price
    rig.poll({1: 10.0})
    assert rig.mirror["active"] is runs
    assert rig.venue.pos[1] == pytest.approx(12.0 if runs else 8.0), "only the copy is closed"


def test_a_limit_moved_while_the_poll_runs_is_judged_in_that_poll(rig):
    rig.row(1, 4.0)
    rig.venue.mid[1] = 98.0                              # -$8.17 with the closing fee
    read_at_the_start_of_the_poll = dict(rig.mirror)
    rig.mirror["cumulative_stop_loss_pct"] = 4.0
    leader = {1: {"product_id": 1, "side": "LONG", "size": 10.0, "entry_price": E, "leverage": 1.0},
              2: {"product_id": 2, "side": "LONG", "size": 10.0, "entry_price": E, "leverage": 1.0}}
    asyncio.run(cs._sync_mirror_positions(read_at_the_start_of_the_poll, leader))
    assert not rig.mirror["active"]
    assert not rig.maker, "nothing is opened past the stop"


def test_a_close_after_the_stop_is_sent_once(rig):
    rig.row(1, 4.0)
    rig.venue.mid[1] = 97.0
    rig.lose = "filled"
    rig.poll({1: 10.0})
    assert rig.mirror["stop_requested"] and len(rig.market) == 1
    rig.lose = None
    rig.poll({1: 10.0})
    assert len(rig.market) == 1 and not rig.open_rows and rig.venue.pos[1] == 0.0
    assert not rig.mirror["active"]
