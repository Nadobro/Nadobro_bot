"""Owner decision 2026-12-25: a paused copy with open copied trades still closes them at the
user's stop loss or take profit, judged exactly as while it runs. Nothing else goes on: no
trade is opened or added to, the copied trader is not read or followed, and it does not
resume by itself. Real poll, fake venue."""

from __future__ import annotations

import asyncio

import pytest

from src.nadobro import i18n
from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER, WALLET_B
from tests.trading.test_sltp_rule_copy import SIZE, _price_for, rig  # noqa: F401 - rig is a fixture


@pytest.fixture()
def paused(rig, monkeypatch):  # noqa: F811
    """The rig's copy ($200, stop loss 5%, take profit 50%), paused with one open position."""
    cs._clear_mirror_runtime_state(rig.mirror["id"])      # of the test before
    cs._OPEN_PNL.clear()
    rig.leader_reads = []
    rig.account_reads = 0
    read = rig.venue.get_all_positions

    def polled(*_a):
        m = rig.mirror
        exits = rig.open_rows and (m["cumulative_stop_loss_pct"] or m["cumulative_take_profit_pct"])
        return [dict(m)] if m["active"] and (m["stop_requested"] or not m["paused"] or exits) else []

    def counted(**k):
        rig.account_reads += 1
        return read(**k)

    def leader(*_a):
        rig.leader_reads.append(1)
        return {}

    monkeypatch.setattr(cs, "get_all_active_mirrors_v2", polled)
    monkeypatch.setattr(cs, "_load_leader_position_map", leader)
    monkeypatch.setattr(cs, "_leader_read_is_trustworthy", lambda *_a: True)
    monkeypatch.setattr(rig.venue, "get_all_positions", counted)
    rig.row(1, SIZE)
    rig.mirror["paused"] = True
    return rig


def _polls(rig, result=None, times=1):  # noqa: F811
    if result is not None:
        rig.venue.mid[1] = _price_for(result)
    for _ in range(times):
        asyncio.run(cs._poll_all_mirrors())


def test_the_stop_loss_of_a_paused_copy(paused):
    _polls(paused, -9.99, times=3)
    assert not paused.market and paused.mirror["active"] and paused.mirror["paused"]
    _polls(paused, -10.00)
    assert paused.sent == [(SIZE, True)] and not paused.open_rows and not paused.mirror["active"]
    [note] = paused.notes
    assert "Auto-Stopped" in note and "-$10.00" in note and "limit: 5.0%" in note


def test_the_take_profit_of_a_paused_copy(paused):
    _polls(paused, 99.99, times=3)
    assert not paused.market and paused.mirror["paused"]
    _polls(paused, 100.00)
    assert not paused.market, "a profit is confirmed by a second reading"
    _polls(paused)
    assert paused.sent == [(SIZE, True)] and not paused.mirror["active"]
    assert "Target Hit" in paused.notes[0] and "+$100.00" in paused.notes[0]


def test_nothing_else_goes_on_while_it_is_paused(paused):
    _polls(paused, 1.0, times=4)
    assert not paused.market and not paused.maker and not paused.notes
    assert paused.leader_reads == []
    assert paused.mirror["paused"] is True and paused.mirror["active"] is True


def test_the_admin_pause_does_not_hold_back_the_close(paused, monkeypatch):
    monkeypatch.setattr(cs, "is_trading_paused", lambda: True)
    _polls(paused, -10.00)
    assert paused.sent == [(SIZE, True)]


def test_an_unreadable_account_or_price_closes_nothing(paused, monkeypatch):
    paused.venue.mid[1] = 0.0

    def unreadable(**_k):
        raise RuntimeError("denied")

    monkeypatch.setattr(paused.venue, "get_all_positions", unreadable)
    _polls(paused, times=3)
    assert not paused.market and len(paused.open_rows) == 1 and paused.mirror["paused"]


def test_a_close_that_does_not_go_through_is_tried_again_and_nothing_resumes(paused):
    paused.fill_ratio = 0.5
    _polls(paused, -12.0)
    assert paused.mirror["active"] and paused.mirror["stop_requested"]
    assert "will be retried" in paused.notes[0]
    paused.fill_ratio = 1.0
    _polls(paused, 0.0)
    assert not paused.open_rows and not paused.mirror["active"]
    assert all(reduce_only for _size, reduce_only in paused.sent) and not paused.maker


def test_a_position_the_user_closed_ends_no_copy_that_is_paused(paused):
    """Nothing is open then, so there is nothing to judge until it is resumed."""
    paused.venue.pos.clear()
    _polls(paused, 1.0)                 # gone once: not believed yet
    _polls(paused, -50.0, times=3)
    assert not paused.open_rows and not paused.market
    assert paused.mirror["active"] and paused.mirror["paused"]


def test_a_profit_seen_before_the_position_was_gone_confirms_nothing_later(paused):
    _polls(paused, 120.0)
    assert cs._TP_BREACH_FIRST_SEEN
    paused.venue.pos.clear()            # its take profit order on Nado filled
    paused.fill("0xtp", SIZE, SIZE)
    paused.rows[0]["tp_order_digest"] = "0xtp"
    _polls(paused)
    assert not paused.open_rows and not paused.market and not cs._TP_BREACH_FIRST_SEEN and paused.mirror["paused"]


def test_an_order_that_fills_after_the_pause_gets_the_stop_loss(paused):
    paused.rows.clear()
    paused.venue.pos[1] = SIZE
    paused.fill("0xlate", SIZE, SIZE)
    cs._register_pending_maker_open(paused.mirror["id"], 1, {
        "digest": "0xlate", "user_id": USER, "product_name": "P1-PERP", "is_long": True, "leverage": 1.0,
        "leader_entry": 100.0, "leader_size": 10.0, "size": SIZE, "price": 100.0, "accepts_until": 0.0,
        "created_ts": 0.0, "cancel_confirmed": False, "follower_address": paused.linked})
    _polls(paused, 0.0)
    assert len(paused.open_rows) == 1 and not paused.market and paused.mirror["paused"]
    _polls(paused, -10.0)
    assert paused.sent == [(SIZE, True)] and not paused.maker and not paused.mirror["active"]


def test_a_paused_copy_without_open_trades_is_not_read(paused):
    paused.rows.clear()
    paused.venue.pos[1] = 7.0           # the user's own
    paused.mirror["cumulative_pnl"] = -50.0
    _polls(paused, times=3)
    assert paused.account_reads == 0 and not paused.market and paused.mirror["paused"]


def test_the_wallet_was_changed(paused):
    paused.linked = WALLET_B
    _polls(paused, -50.0)
    assert not paused.market and not paused.mirror["active"]
    assert "no longer linked" in paused.notes[0]


# ── Something changes while the pass runs ───────────────────────────────────

def _while_reading(rig, monkeypatch, change):  # noqa: F811
    read = rig.venue.get_all_positions

    def then_changed(**k):
        found = read(**k)
        change()
        return found

    monkeypatch.setattr(rig.venue, "get_all_positions", then_changed)


def test_a_pause_that_lands_in_a_poll_follows_the_trader_no_more(paused, monkeypatch):
    paused.mirror["paused"] = False
    _while_reading(paused, monkeypatch, lambda: paused.mirror.update(paused=True))
    _polls(paused, 1.0)                 # the trader closed everything
    assert paused.leader_reads and not paused.market and len(paused.open_rows) == 1


def test_a_pause_that_lands_in_a_poll_does_not_hold_back_the_stop_loss(paused, monkeypatch):
    paused.mirror["paused"] = False
    _while_reading(paused, monkeypatch, lambda: paused.mirror.update(paused=True))
    _polls(paused, -10.0)
    assert paused.sent == [(SIZE, True)] and not paused.mirror["active"]


@pytest.mark.parametrize("trader", [{2: -10.0}, {2: 5.0}, {}])
def test_a_pause_during_an_order_of_the_poll_follows_no_close_after_it(paused, monkeypatch, trader):
    """The trader turned, halved or closed coin 2 while the bot was busy on coin 1, for up
    to 20 seconds. The pause that landed then has said that his closes are not followed."""
    paused.mirror.update(paused=False, margin_per_trade=1000.0, total_allocated_usd=5000.0)
    paused.row(2, SIZE)
    side = {True: "LONG", False: "SHORT"}
    book = {1: 5.0, **trader} if not trader else {3: 10.0, 1: 10.0, **trader}
    monkeypatch.setattr(cs, "_load_leader_position_map", lambda *_a: {
        pid: {"product_id": pid, "side": side[size > 0], "size": abs(size), "entry_price": 100.0, "leverage": 1.0,
              "tp_price": None, "sl_price": None} for pid, size in (book if trader else {}).items()})
    for name in ("execute_market_order", "execute_limit_order"):
        def order(send=getattr(cs, name), **k):
            paused.mirror["paused"] = True
            return send(**k)
        monkeypatch.setattr(cs, name, order)
    _polls(paused)
    assert len(paused.market) + len(paused.maker) == 1
    assert 2 in {r["product_id"] for r in paused.open_rows} and paused.venue.pos[2] == SIZE


def test_a_resume_that_lands_in_the_pass_starts_nothing_in_it(paused, monkeypatch):
    _while_reading(paused, monkeypatch, lambda: paused.mirror.update(paused=False))
    _polls(paused, 1.0)
    assert not paused.market and not paused.maker and len(paused.open_rows) == 1


@pytest.mark.parametrize("stopped", [{"active": False}, {"stop_requested": True, "paused": False}])
def test_a_stop_that_lands_in_the_pass_is_left_to_the_stop(paused, monkeypatch, stopped):
    _while_reading(paused, monkeypatch, lambda: paused.mirror.update(stopped))
    _polls(paused, -50.0)
    assert not paused.market and paused.notes == []
    assert {k: paused.mirror[k] for k in stopped} == stopped


def test_a_stop_loss_raised_during_the_pass_counts(paused, monkeypatch):
    _while_reading(paused, monkeypatch, lambda: paused.mirror.update(cumulative_stop_loss_pct=10.0))
    _polls(paused, -10.0)
    assert not paused.market and paused.mirror["paused"]


# ── What the user is told ───────────────────────────────────────────────────

def test_the_restart_pauses_tells_what_still_works_and_the_stop_loss_goes_on(paused, monkeypatch):
    paused.mirror.update(paused=False, label="Alpha")
    monkeypatch.setattr(cs, "pause_copy_mirrors", lambda ids: paused.mirror.update(paused=True) or ids)
    assert asyncio.run(cs.boot_stand_down_mirrors()) == 1
    [note] = paused.notes
    assert "5% (-$10.00)" in note and "50% (+$100.00)" in note and "are not followed" in note
    assert "NOT monitored" not in note
    assert asyncio.run(cs.boot_stand_down_mirrors()) == 0, "the next restart does not announce it again"
    assert len(paused.notes) == 1
    _polls(paused, -10.0)
    assert paused.sent == [(SIZE, True)]


@pytest.mark.parametrize("lang", ["en", "zh", "fr", "ar", "ru", "ko"])
def test_a_copy_without_limits_is_said_to_have_no_protection(paused, monkeypatch, lang):
    monkeypatch.setattr(i18n, "get_user_language", lambda _u: lang)
    monkeypatch.setattr(cs, "pause_copy_mirror", lambda _m: None)
    paused.mirror["paused"] = False
    _ok, with_limits = cs.pause_copy(USER, 5)
    paused.mirror["cumulative_stop_loss_pct"] = 0.0
    if lang == "en":
        assert "stop loss off, take profit 50% (+$100.00)" in cs.pause_copy(USER, 5)[1]
    paused.mirror.update(cumulative_stop_loss_pct=0.0, cumulative_take_profit_pct=0.0)
    ok, without = cs.pause_copy(USER, 5)
    assert ok and "-$10.00" in with_limits and "$" not in without
    assert ("Nothing closes them" in without) is (lang == "en")
