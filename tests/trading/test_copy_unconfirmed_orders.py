"""Copy orders whose reply was lost, or that a restart interrupted, are found out about
and never sent a second time (unknownoutcomesiblings-09, -10, -16, copydesk-22)."""

from __future__ import annotations

import asyncio
import time

import pytest

from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER, Killed, Rig


@pytest.fixture
def rig(monkeypatch):
    r = Rig(monkeypatch)
    r.mirror.update(margin_per_trade=5000.0, total_allocated_usd=5000.0)
    return r


# ── a leader add ───────────────────────────────────────────────────────────────

def test_a_lost_add_that_filled_is_booked_not_repeated(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == 4.0
    rig.poll({1: 20.0})
    rig.poll({1: 20.0})
    assert len(rig.market) == 1
    assert rig.rows[0]["size"] == pytest.approx(8.0) == pytest.approx(rig.venue.pos[1])
    assert rig.rows[0]["leader_size"] == 20.0


def test_a_lost_add_is_booked_at_the_fill_the_archive_lists(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    rig.fill_ratio = 0.5
    rig.poll({1: 20.0})
    rig.fill("0xlostioc", 2.0, 4.0, price=106.0)
    rig.lose, rig.fill_ratio = None, 1.0
    rig.mp.setattr(cs, "SCALE_UPS_ENABLED", False)
    rig.poll({1: 20.0})
    row = rig.rows[0]
    assert (row["size"], row["entry_price"], row["leader_size"]) == (6.0, pytest.approx(102.0), 15.0)


def test_a_lost_add_that_never_arrived_is_sent_again_only_when_it_cannot_arrive(rig):
    rig.row(1, 4.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    rig.poll({1: 20.0})
    assert len(rig.market) == 1, "the venue may still accept it"
    rig.nothing_can_arrive_anymore()
    rig.poll({1: 20.0})
    assert len(rig.market) == 2 and rig.rows[0]["size"] == pytest.approx(8.0)


def test_a_lost_add_counts_against_the_budget(rig):
    rig.mirror["total_allocated_usd"] = 1000.0
    rig.row(1, 4.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.poll({1: 20.0, 2: 10.0})
    assert sum(k["size"] for k in rig.maker) <= 2.0 + 1e-9


def test_the_users_own_position_does_not_become_part_of_the_copy(rig):
    rig.row(1, 4.0)
    rig.venue.pos[1] = 7.0
    rig.lose = "filled"
    rig.poll({1: 20.0})
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == pytest.approx(8.0) and rig.venue.pos[1] == pytest.approx(11.0)


def test_nothing_is_added_while_the_account_is_unreadable(rig):
    rig.row(1, 4.0)

    def denied(**_k):
        raise RuntimeError("positions unavailable")

    rig.venue.get_all_positions = denied
    rig.poll({1: 20.0})
    assert rig.market == [] and rig.rows[0]["leader_size"] == 10.0


# ── a leader trim ──────────────────────────────────────────────────────────────

def test_a_lost_trim_that_filled_is_applied_once(rig):
    rig.row(1, 10.0)
    rig.lose = "filled"
    rig.poll({1: 5.0})
    rig.lose = None
    for _ in range(3):
        rig.poll({1: 5.0})
    assert len(rig.market) == 1
    assert rig.rows[0]["size"] == pytest.approx(5.0) == pytest.approx(rig.venue.pos[1])
    assert rig.rows[0]["leader_size"] == 5.0


def test_a_refused_trim_is_tried_again_at_once(rig):
    rig.row(1, 10.0)
    real = cs.execute_market_order
    rig.mp.setattr(cs, "execute_market_order", lambda **_k: {"success": False, "error": "Rate limited"})
    rig.poll({1: 5.0})
    assert cs._ROW_ORDERS == {}
    rig.mp.setattr(cs, "execute_market_order", real)
    rig.poll({1: 5.0})
    assert rig.rows[0]["size"] == pytest.approx(5.0)


def test_the_bracket_follows_a_late_booked_trim(rig):
    rig.row(1, 10.0)
    sizes = []
    rig.mp.setattr(cs, "_update_tp_sl_if_changed", lambda cp, *_a, force=False, **_k: force and sizes.append(cp["size"]))
    rig.lose = "filled"
    rig.poll({1: 5.0})
    rig.poll({1: 5.0})
    rig.poll({1: 5.0})
    assert sizes == [pytest.approx(5.0)]


# ── closes and the stop ────────────────────────────────────────────────────────

def test_a_lost_leader_close_is_our_own_close_not_the_users(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    rig.poll({})
    rig.poll({})
    assert len(rig.market) == 1 and rig.rows[0]["reason"] == "leader_closed"
    assert rig.blocks == set()


def test_a_stop_whose_close_went_through_unheard_finishes_without_a_second_order(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    ok, _msg = cs.stop_copy(USER, 5)
    assert not ok and rig.mirror["stop_requested"] is True
    rig.fill("0xlostioc", 4.0, 4.0)
    rig.venue.pos[1] = 3.0                       # meanwhile the user opened their own
    rig.poll({})
    assert rig.mirror["active"] is False and rig.open_rows == []
    assert len(rig.market) == 1 and rig.venue.pos[1] == 3.0


def test_a_stop_finishes_when_the_position_is_gone_and_the_venue_refuses_the_close(rig):
    rig.row(1, 4.0)
    rig.venue.pos.clear()
    rig.reject_flat = True
    rig.mirror["stop_requested"] = True
    rig.poll({})
    assert rig.mirror["active"] is True, "one look at an empty account is not proof"
    rig.poll({})
    assert rig.mirror["active"] is False and rig.open_rows == []
    assert not any("copied again" in n for n in rig.notes)


def test_a_stop_stays_pending_while_a_lost_close_cannot_be_looked_up(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    cs.stop_copy(USER, 5)

    def denied(**_k):
        raise RuntimeError("positions unavailable")

    read, rig.venue.get_all_positions = rig.venue.get_all_positions, denied
    rig.nothing_can_arrive_anymore()
    rig.poll({})
    assert len(rig.market) == 1 and rig.mirror["stop_requested"] is True
    for order in cs._ROW_ORDERS.values():
        order["accepts_until"] = time.time() - cs.MAKER_PENDING_GIVE_UP_SECONDS - 1
    rig.lose = None
    rig.poll({})
    assert any("could not be confirmed" in n for n in rig.notes)
    assert len(rig.market) == 2, "it does not wait forever"
    assert rig.mirror["active"] is True, "nothing says that the account is flat"
    rig.venue.get_all_positions = read
    for _ in range(3):
        rig.poll({})
    assert rig.mirror["active"] is False and rig.open_rows == []


def test_a_paused_copys_order_is_still_settled(rig):
    rig.row(1, 10.0)
    rig.lose = "filled"
    rig.poll({1: 5.0})
    rig.mirror["paused"] = True
    rig.mp.setattr(cs, "get_all_active_mirrors_v2", lambda *_a: [])
    rig.mp.setattr(cs, "is_trading_paused", lambda: False)
    asyncio.run(cs._poll_all_mirrors())
    assert rig.rows[0]["size"] == pytest.approx(5.0) and cs._ROW_ORDERS == {} and len(rig.market) == 1


def test_an_add_is_never_repeated_blindly(rig):
    rig.row(1, 4.0)
    rig.lose = "filled"
    rig.poll({1: 20.0})
    read = rig.venue.get_all_positions
    rig.venue.get_all_positions = _raises
    for order in cs._ROW_ORDERS.values():
        order["accepts_until"] = 1.0
    rig.poll({1: 20.0})
    rig.venue.get_all_positions = read
    rig.poll({1: 20.0})
    assert len(rig.market) == 1 and rig.rows[0]["size"] == pytest.approx(8.0)


def test_unusable_saved_orders_do_not_stop_copying(rig):
    rig.saved[cs._ROW_ORDER_STATE_KEY] = ["?"]
    rig.saved[cs._PENDING_STATE_KEY] = "{broken"
    rig.mp.setattr(cs, "_orders_restored", False)
    assert cs._restore_saved_orders() is True


def test_an_order_another_thread_is_sending_is_left_to_it(rig):
    row = rig.row(1, 4.0)
    cs._ROW_ORDERS[row["id"]] = {"mirror_id": 5, "kind": "close", "row_size": 4.0, "size": 4.0,
                                 "digest": "0xioc", "accepts_until": 0.0, "price": 0.0}
    cs._ROW_ORDERS_IN_HAND.add(row["id"])
    rig.fill("0xioc", 4.0, 4.0)
    rig.poll({})
    assert rig.market == [] and len(rig.open_rows) == 1


# ── a restart in between ───────────────────────────────────────────────────────

@pytest.mark.parametrize("leader, size", [({1: 5.0}, 5.0), ({1: 20.0}, 20.0)])
def test_a_restart_before_the_reply_does_not_repeat_the_order(rig, leader, size):
    rig.row(1, 10.0)
    rig.killed = True
    with pytest.raises(Killed):
        rig.poll(leader)
    rig.killed = False
    rig.restart()
    rig.poll(leader)
    assert len(rig.market) == 1
    assert rig.rows[0]["size"] == pytest.approx(size) == pytest.approx(rig.venue.pos[1])


def test_a_restart_right_after_the_booking_does_not_book_twice(rig):
    rig.row(1, 10.0)

    def die(*_a):
        raise Killed

    forget = cs._forget_row_order
    rig.mp.setattr(cs, "_forget_row_order", die)
    with pytest.raises(Killed):
        rig.poll({1: 5.0})
    rig.mp.setattr(cs, "_forget_row_order", forget)
    rig.restart()
    rig.fill("0xioc", 5.0, 5.0)
    rig.poll({1: 5.0})
    assert rig.rows[0]["size"] == pytest.approx(5.0) and cs._ROW_ORDERS == {}


def _resting(rig):
    def reply(k):
        rig.venue.resting.append({"digest": "0xm", "product_id": 1, "price": k["price"],
                                  "amount": k["size"], "side": "LONG"})
        return {"success": True, "digest": "0xm"}
    rig.maker_reply = reply


def _dies(*_a, **_k):
    raise Killed


def test_a_restart_during_the_maker_wait_leaves_a_record_of_the_order(rig):
    """copydesk-22"""
    _resting(rig)
    lookup = cs.query_orders_by_digests
    rig.mp.setattr(cs, "query_orders_by_digests", _dies)
    with pytest.raises(Killed):
        rig.poll({1: 10.0})
    rig.mp.setattr(cs, "query_orders_by_digests", lookup)
    rig.restart()
    assert cs._PENDING_MAKER_OPENS[(5, 1)]["digest"] == "0xm"
    size = rig.maker[0]["size"]
    rig.fill("0xm", size, size)
    rig.venue.resting, rig.venue.pos[1] = [], size
    rig.poll({1: 10.0})
    assert [(r["size"], r["leader_size"]) for r in rig.open_rows] == [(size, 10.0)]
    assert len(rig.maker) == 1 and cs._PENDING_MAKER_OPENS == {}


def test_a_restart_while_the_maker_order_is_being_sent_finds_it(rig):
    """copydesk-22"""
    _resting(rig)
    place = rig.maker_reply

    def dies_after_sending(k):
        place(k)
        raise Killed

    rig.maker_reply = dies_after_sending
    with pytest.raises(Killed):
        rig.poll({1: 10.0})
    rig.restart()
    rig.poll({1: 10.0})
    assert rig.venue.cancels == ["0xm"] and len(rig.maker) == 1


def test_a_restart_right_after_the_open_was_booked_does_not_book_it_twice(rig):
    """copydesk-22"""
    pop = cs._pop_pending_maker_open
    rig.mp.setattr(cs, "_pop_pending_maker_open", _dies)
    with pytest.raises(Killed):
        rig.poll({1: 10.0})
    assert len(rig.open_rows) == 1
    rig.mp.setattr(cs, "_pop_pending_maker_open", pop)
    rig.restart()
    rig.poll({1: 10.0})
    assert len(rig.open_rows) == 1 and cs._PENDING_MAKER_OPENS == {}


def test_a_stop_during_the_maker_wait_is_not_reported_as_done(rig):
    """copydesk-22: the order is out, so the account is not flat yet."""
    seen = []

    def stop_now(_n, _d):
        if not seen:
            seen.append(cs.stop_copy(USER, 5))
        return {}

    _resting(rig)
    rig.mp.setattr(cs, "query_orders_by_digests", stop_now)
    rig.poll({1: 10.0})
    assert seen[0][0] is False and rig.mirror["stop_requested"] is True
    rig.poll({})
    assert rig.mirror["active"] is False and rig.venue.resting == []


def test_a_stop_that_finished_during_the_open_does_not_lose_the_order(rig):
    _resting(rig)
    place = rig.maker_reply

    def stopped_meanwhile(k):
        cs.stop_copy_mirror(5)
        cs._clear_mirror_runtime_state(5)
        return place(k)

    rig.maker_reply = stopped_meanwhile
    rig.venue.cancel_result = {"success": False, "error": "Rate limited"}
    rig.poll({1: 10.0})
    assert rig.mirror["stop_requested"] is True and (5, 1) in cs._PENDING_MAKER_OPENS
    rig.venue.cancel_result = {"success": True}
    rig.poll({})
    assert rig.venue.resting == [] and rig.mirror["active"] is False


def test_a_finished_open_leaves_no_record(rig):
    rig.poll({1: 10.0})
    rig.maker_reply = lambda _k: {"success": False, "error": "post-only would cross"}
    rig.poll({1: 10.0, 2: 10.0})
    assert len(rig.open_rows) == 1 and cs._PENDING_MAKER_OPENS == {}


def test_saved_orders_are_not_overwritten_before_they_were_read(rig):
    rig.saved[cs._PENDING_STATE_KEY] = {"7:1": {"digest": "0xother", "user_id": 1}}
    rig.mp.setattr(cs, "_orders_restored", False)
    rig.mp.setattr(cs, "get_bot_state", _raises)
    cs._register_pending_maker_open(5, 1, {"digest": "0xm"})
    assert set(rig.saved[cs._PENDING_STATE_KEY]) == {"7:1"}
    rig.mp.setattr(cs, "get_bot_state", rig.saved.get)
    cs._persist_pending_maker_opens()
    assert set(rig.saved[cs._PENDING_STATE_KEY]) == {"7:1", "5:1"}


def _raises(*_a, **_k):
    raise RuntimeError("db down")


# ── an exit does not wait for an unconfirmed add or trim ──────────────────────

def _stop_at(rig, pct):
    rig.mirror["cumulative_stop_loss_pct"] = pct
    rig.venue.entry = 100.0


def _unreadable(rig):
    rig.mp.setattr(cs, "_archive_reads_unreliable", lambda _n: True)


@pytest.mark.parametrize("unreadable", [False, True])
def test_the_stop_loss_does_not_wait_for_an_unconfirmed_add(rig, unreadable):
    _stop_at(rig, 5.0)
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    if unreadable:
        _unreadable(rig)
    rig.venue.mid[1] = 50.0                      # -$500 of $5000
    rig.poll({1: 20.0})
    assert rig.sent == [(10.0, False), (10.0, True)] and rig.venue.pos[1] == 0
    assert rig.mirror["active"] is True, "the add may still arrive"
    said = len(rig.notes)
    rig.venue.mid[1] = 100.0
    rig.poll({1: 20.0})
    assert len(rig.market) == 2 and rig.maker == [] and len(rig.notes) == said, "stopped is stopped, said once"
    rig.mp.setattr(cs, "_archive_reads_unreliable", lambda _n: False)
    rig.nothing_can_arrive_anymore()
    rig.poll({1: 20.0})
    assert rig.mirror["active"] is False and cs._PENDING_MAKER_OPENS == {} == cs._ROW_ORDERS


@pytest.mark.parametrize("listed", [True, False])
def test_an_add_that_arrives_after_the_exit_is_closed_too(rig, listed):
    _stop_at(rig, 5.0)
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    rig.venue.mid[1] = 50.0
    rig.poll({1: 20.0})
    rig.venue.pos[1] = 10.0                      # the add lands now
    if listed:
        rig.fill("0xlostioc", 10.0, 10.0, price=50.0)
    else:
        cs._PENDING_MAKER_OPENS[(5, 1)]["digest"] = ""
    rig.poll({1: 20.0})
    assert rig.venue.pos[1] == 0 and rig.open_rows == [] and rig.mirror["active"] is False


@pytest.mark.parametrize("leader", [{}, {1: -10.0}])
def test_a_leader_close_or_flip_does_not_wait_for_an_unconfirmed_add(rig, leader):
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    rig.poll(leader)
    assert rig.sent == [(10.0, False), (10.0, True)] and rig.maker == []
    rig.nothing_can_arrive_anymore()
    rig.poll(leader)
    assert cs._PENDING_MAKER_OPENS == {}
    assert [r["side"] for r in rig.open_rows] == (["short"] if leader else [])


def test_the_users_stop_does_not_wait_for_an_unconfirmed_add(rig):
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    ok, _msg = cs.stop_copy(USER, 5)
    assert not ok and rig.venue.pos[1] == 0 and rig.mirror["stop_requested"] is True
    rig.nothing_can_arrive_anymore()
    rig.poll({})
    assert rig.mirror["active"] is False


def test_an_unconfirmed_add_is_taken_up_again_when_the_exit_did_not_close_it_all(rig):
    row = rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose = None
    rig.fill_ratio = 0.4
    rig.poll({})
    assert row["size"] == pytest.approx(6.0) and cs._ROW_ORDERS[row["id"]]["kind"] == "add"
    assert cs._committed_margin(5, rig.open_rows, 0.0) == pytest.approx(1600.0), "row and add count"
    rig.fill_ratio = 1.0
    rig.venue.pos[1] += 10.0                     # the add lands
    rig.poll({1: 16.0})
    assert row["size"] == pytest.approx(16.0) == pytest.approx(rig.venue.pos[1])


def test_an_unconfirmed_add_survives_a_restart_during_the_exit(rig):
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 20.0})
    rig.lose, rig.killed = None, True
    with pytest.raises(Killed):
        rig.poll({})
    rig.killed = False
    rig.restart()
    rig.poll({})
    assert rig.open_rows == [] and len(rig.market) == 2
    assert cs._PENDING_MAKER_OPENS[(5, 1)]["size"] == 10.0


def test_the_stop_loss_does_not_wait_for_an_unconfirmed_trim(rig):
    _stop_at(rig, 5.0)
    rig.row(1, 10.0)
    rig.lose = "dropped"
    rig.poll({1: 5.0})
    rig.lose = None
    rig.venue.mid[1] = 50.0
    rig.poll({1: 5.0})
    assert rig.sent == [(5.0, True), (10.0, True)] and rig.mirror["active"] is False


def test_an_order_being_settled_is_not_overtaken(rig):
    """A Stop tapped while the poller books the add waits for the next poll."""
    row = rig.row(1, 10.0)
    rig.lose = "filled"
    rig.poll({1: 20.0})
    rig.lose = None
    book, seen = cs._book_row_order, []

    def stop_now(*a, **k):
        if not seen:
            seen.append(cs.stop_copy(USER, 5))
        return book(*a, **k)

    rig.mp.setattr(cs, "_book_row_order", stop_now)
    rig.poll({1: 20.0})
    assert seen[0][0] is False and row["size"] == pytest.approx(20.0)
    rig.poll({})
    assert rig.venue.pos[1] == 0 and rig.mirror["active"] is False


# ── an order the archive has not listed yet (copydesk-18) ─────────────────────

def test_a_close_with_an_unknown_fill_is_not_a_full_close(rig):
    rig.row(1, 4.0)
    rig.archive_silent, rig.fill_ratio = True, 0.25
    ok, msg = cs.stop_copy(USER, 5)
    assert not ok and "Flattened" not in msg and rig.mirror["stop_requested"] is True
    rig.archive_silent, rig.fill_ratio = False, 1.0
    rig.poll({})
    assert rig.sent == [(4.0, True), (3.0, True)]
    assert rig.venue.pos[1] == 0 and rig.open_rows == [] and rig.mirror["active"] is False


def test_a_full_close_the_archive_lists_later_is_booked_once(rig):
    rig.row(1, 4.0)
    rig.archive_silent = True
    rig.poll({})
    rig.fill("0xioc", 4.0, 4.0)
    rig.poll({})
    assert len(rig.market) == 1 and rig.rows[0]["reason"] == "leader_closed"


def test_an_add_with_an_unknown_fill_is_booked_at_what_the_account_shows(rig):
    rig.row(1, 4.0)
    rig.archive_silent, rig.fill_ratio = True, 0.5
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == 4.0
    rig.mp.setattr(cs, "SCALE_UPS_ENABLED", False)
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == pytest.approx(6.0) == pytest.approx(rig.venue.pos[1])


def test_a_market_open_with_an_unknown_fill_is_booked_at_what_it_filled(rig):
    rig.mp.setattr(cs, "MAKER_OPENS_ENABLED", False)
    rig.archive_silent, rig.fill_ratio = True, 0.5
    rig.poll({1: 10.0})
    assert rig.open_rows == [] and len(rig.market) == 1
    filled = rig.venue.pos[1]
    rig.fill("0xioc", filled, 2 * filled)
    for _ in range(2):
        rig.poll({1: 10.0})
    assert [r["size"] for r in rig.open_rows] == [filled] and len(rig.market) == 1


# ── a maker order sent just before a restart (copydesk-22) ────────────────────

def _killed_while_sending(rig):
    _resting(rig)
    place = rig.maker_reply

    def dies_after_sending(k):
        place(k)
        raise Killed

    rig.maker_reply = dies_after_sending
    with pytest.raises(Killed):
        rig.poll({1: 10.0})
    rig.restart()


def test_an_order_sent_before_a_restart_is_found_away_from_the_leaders_entry(rig):
    rig.venue.mid[1] = 99.0
    _killed_while_sending(rig)
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert rig.venue.cancels == ["0xm"] and rig.venue.resting == []


def test_an_order_raised_to_the_minimum_and_rounded_is_found(rig):
    rig.mirror["margin_per_trade"] = 60.0        # a $30 first entry, sent as $100
    _killed_while_sending(rig)
    rig.venue.resting[0]["amount"] = 1.05
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert rig.venue.cancels == ["0xm"]


def test_a_similar_resting_order_is_never_taken_for_nothing(rig):
    _killed_while_sending(rig)
    rig.venue.resting[0]["price"] = 97.0         # not provably ours: not ours to cancel
    rig.nothing_can_arrive_anymore()
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert rig.venue.cancels == [] and (5, 1) in cs._PENDING_MAKER_OPENS
    cs._PENDING_MAKER_OPENS[(5, 1)]["created_ts"] -= 2 * cs.MAKER_PENDING_GIVE_UP_SECONDS
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert cs._PENDING_MAKER_OPENS == {} and "Check your open orders" in rig.notes[-1]


# ── a close that never arrived is not held back by the order guards ───────────

def test_every_copy_exit_carries_its_own_order_id(rig):
    """Without one, the 120s double-submit guard took a retry for the same order."""
    rig.row(1, 4.0)
    rig.lose = "dropped"
    rig.poll({})
    rig.nothing_can_arrive_anymore()
    rig.poll({})
    ids = [k.get("order_nonce") for k in rig.market]
    assert len(ids) == 2 and all(ids) and ids[0] != ids[1]


def test_a_close_below_the_minimum_is_reported_once_and_stays_open(rig, monkeypatch):
    from src.nadobro.notify import alert_service

    said = []
    monkeypatch.setattr(alert_service, "queue_notice", lambda uid, text, **_k: said.append((uid, text)))
    monkeypatch.setattr(cs, "_TOO_SMALL_TOLD", set())
    monkeypatch.setattr(cs, "execute_market_order", lambda **_k: {
        "success": False, "min_notional_block": True, "error": "below the minimum"})
    rig.row(1, 0.5)
    for _ in range(3):
        rig.poll({})
    assert [uid for uid, _t in said] == [USER] and "P1-PERP" in said[0][1]
    assert rig.rows[0]["status"] == "open"
