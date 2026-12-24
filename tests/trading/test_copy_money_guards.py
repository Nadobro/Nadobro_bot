"""Copy trading against a small fake venue (tests/trading/_copy_rig.py): the mirror's
wallet, the user's budget cap, lost order replies, the market minimum and positions the
user closed by hand."""

from __future__ import annotations

import asyncio
import time

import pytest

from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER, WALLET_A, WALLET_B, Rig


@pytest.fixture
def rig(monkeypatch):
    return Rig(monkeypatch)


# ── copydesk-08: the allocated amount is a cap ─────────────────────────────────

def _margin(rig):
    return sum(r["size"] * r["entry_price"] / r["leverage"] for r in rig.open_rows)


def test_open_positions_together_never_use_more_than_the_budget(rig):
    rig.venue.mid = {p: 100.0 for p in range(1, 9)}
    rig.poll({p: 10.0 for p in range(1, 9)})
    assert _margin(rig) == pytest.approx(500.0)
    assert len(rig.open_rows) == 2, "50% first entries of a $500 margin per trade"


def test_the_last_position_is_reduced_to_what_is_left(rig):
    rig.row(1, 3.5)                      # $350 of $500
    rig.poll({1: 10.0, 2: 10.0})
    assert rig.maker[0]["size"] == pytest.approx(1.5)
    assert _margin(rig) == pytest.approx(500.0)
    assert any("budget" in n for n in rig.notes)


def test_a_rest_below_the_market_minimum_is_not_spent(rig):
    rig.row(1, 4.5)                      # $50 left, the market takes $100 at least
    rig.poll({1: 10.0, 2: 10.0})
    rig.poll({1: 10.0, 2: 10.0})
    assert rig.maker == []
    assert len([n for n in rig.notes if "budget" in n]) == 1, "said once, not every poll"


def test_an_unresolved_open_counts_against_the_budget(rig):
    cs._PENDING_MAKER_OPENS[(5, 3)] = {
        "digest": "0xother", "user_id": USER, "size": 3.0, "price": 100.0, "leverage": 1.0,
        "created_ts": time.time(), "cancel_confirmed": False,
    }
    rig.venue.cancel_result = {"success": False, "error": "busy"}
    rig.poll({2: 10.0, 3: 10.0})
    assert rig.maker[0]["size"] == pytest.approx(2.0)


def test_a_leader_add_stays_inside_the_budget(rig):
    rig.row(1, 2.0)
    rig.row(2, 1.5)
    rig.poll({1: 20.0, 2: 10.0})         # leader doubles 1: wants +2.0, $150 is left
    assert rig.rows[0]["size"] == pytest.approx(3.5)
    assert _margin(rig) == pytest.approx(500.0)


def test_a_mirror_already_over_its_budget_is_left_alone(rig):
    rig.row(1, 4.0)
    rig.row(2, 4.0)
    rig.poll({1: 10.0, 2: 10.0, 3: 10.0})
    assert rig.market == [] and rig.maker == []
    assert len(rig.open_rows) == 2


# ── walletrelinkstalestate-copy-acts-on-new-wallet ─────────────────────────────

def _relink(rig, held):
    rig.linked = WALLET_B
    rig.venue.pos = dict(held)


def test_leader_close_never_sells_the_new_wallets_position(rig):
    rig.row(1, 1.0)
    _relink(rig, {1: 5.0})
    rig.poll({})
    assert rig.market == []
    assert rig.venue.pos == {1: 5.0}
    assert rig.mirror["active"] is False
    assert len(rig.notes) == 1 and "0xaaaa" in rig.notes[0] and "P1-PERP" in rig.notes[0]


def test_stop_copy_ends_the_mirror_without_an_order(rig):
    rig.row(1, 1.0)
    _relink(rig, {1: 5.0})
    ok, msg = cs.stop_copy(USER, 5)
    assert ok and rig.market == []
    assert "Flattened" not in msg and "0xaaaa" in msg
    assert rig.mirror["active"] is False and rig.open_rows == []


def test_stop_all_ends_the_mirror_without_an_order(rig):
    rig.row(1, 1.0)
    _relink(rig, {1: 5.0})
    rig.mp.setattr(cs, "get_user_active_mirrors_v2", lambda _u, network=None: [dict(rig.mirror)])
    ok, msg = cs.stop_all_copies(USER)
    assert ok and rig.market == [] and "0xaaaa" in msg


def test_nothing_is_opened_on_the_new_wallet(rig):
    rig.row(1, 1.0)
    _relink(rig, {})
    for _ in range(3):
        if rig.mirror["active"]:
            rig.poll({1: 10.0})
    assert rig.maker == [] and rig.market == []


def test_resume_is_refused_on_another_wallet(rig):
    rig.mirror["paused"] = True
    _relink(rig, {})
    ok, msg = cs.resume_copy(USER, 5)
    assert not ok and "0xaaaa" in msg and rig.mirror["paused"] is True


def test_resume_records_the_wallet_of_an_older_mirror(rig):
    rig.mirror.update(paused=True, follower_address=None)
    ok, msg = cs.resume_copy(USER, 5)
    assert ok and rig.mirror["follower_address"] == WALLET_A and "0xaaaa" in msg


def test_a_new_key_for_the_same_wallet_goes_on_copying(rig):
    rig.linked = WALLET_A.upper().replace("0X", "0x")
    rig.poll({1: 10.0})
    assert len(rig.open_rows) == 1


def test_an_unresolved_order_of_the_old_wallet_is_not_cancelled_from_the_new_one(rig):
    rig.mirror["paused"] = True
    cs._PENDING_MAKER_OPENS[(5, 1)] = {
        "digest": "0xold", "user_id": USER, "product_name": "P1-PERP", "created_ts": time.time(),
        "cancel_confirmed": False,
    }
    _relink(rig, {})
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert rig.venue.cancels == [] and cs._PENDING_MAKER_OPENS == {}
    assert "0xaaaa" in rig.notes[0]


def test_an_unreadable_user_is_not_another_wallet(rig):
    rig.row(1, 1.0)
    rig.mp.setattr(cs, "get_user", lambda _u: None)
    with pytest.raises(RuntimeError):
        rig.poll({})
    assert rig.mirror["active"] is True and rig.market == []


# ── unknownoutcomesiblings-08: the reply to a maker open was lost ──────────────

def _lost(rig, *, digest="0xlost", lands=True, accepts_in=60.0):
    def reply(k):
        pid = int(k["product"].removeprefix("P"))
        if lands:
            rig.venue.resting.append({
                "digest": "0xlost", "product_id": pid, "price": k["price"],
                "amount": k["size"], "side": "LONG" if k["is_long"] else "SHORT"})
        return {"success": False, "outcome_unknown": True, "digest": digest, "size": k["size"],
                "price": k["price"], "accepts_until": time.time() + accepts_in, "error": "timed out"}
    rig.maker_reply = reply


@pytest.mark.parametrize("digest", ["0xlost", None])
def test_a_lost_reply_never_leads_to_a_second_order(rig, digest):
    _lost(rig, digest=digest)
    rig.venue.cancel_result = {"success": False, "error": "busy"}
    rig.poll({1: 10.0})
    rig.poll({1: 10.0})
    assert len(rig.maker) == 1
    assert (5, 1) in cs._PENDING_MAKER_OPENS


@pytest.mark.parametrize("digest", ["0xlost", None])
def test_a_lost_order_that_filled_is_booked(rig, digest):
    _lost(rig, digest=digest)
    rig.venue.cancel_result = {"success": False, "error": "busy"}
    rig.poll({1: 10.0})
    rig.venue.resting = []
    rig.venue.pos[1] = 2.5
    rig.fill("0xlost", 2.5, 2.5)
    rig.poll({1: 10.0})
    assert [r["size"] for r in rig.open_rows] == [2.5]
    assert len(rig.maker) == 1 and cs._PENDING_MAKER_OPENS == {}


@pytest.mark.parametrize("digest", ["0xlost", None])
def test_a_lost_order_can_still_arrive_after_a_not_found_cancel(rig, digest):
    _lost(rig, digest=digest, lands=False)
    rig.venue.cancel_result = {"success": False, "error": "order not found"}
    rig.poll({1: 10.0})
    rig.poll({1: 10.0})
    assert len(rig.maker) == 1, "the venue may still accept it"
    cs._PENDING_MAKER_OPENS[(5, 1)]["accepts_until"] = time.time() - 1
    rig.maker_reply = None
    rig.poll({1: 10.0})
    assert len(rig.maker) == 2 and len(rig.open_rows) == 1


def test_a_lost_market_open_is_not_repeated(rig):
    rig.mp.setattr(cs, "MAKER_OPENS_ENABLED", False)
    calls = []

    def lost(**k):
        calls.append(k)
        return {"success": False, "outcome_unknown": True, "digest": "0xioc1", "size": k["size"],
                "accepts_until": time.time() + 60, "error": "timed out"}

    rig.mp.setattr(cs, "execute_market_order", lost)
    rig.venue.cancel_result = {"success": False, "error": "order not found"}
    rig.poll({1: 10.0})
    rig.poll({1: 10.0})
    assert len(calls) == 1


def test_a_refused_maker_order_is_still_a_clean_no_op(rig):
    rig.maker_reply = lambda _k: {"success": False, "error": "post-only would cross"}
    rig.poll({1: 10.0})
    assert cs._PENDING_MAKER_OPENS == {}


def test_giving_up_on_an_order_is_told_to_the_user(rig):
    cs._PENDING_MAKER_OPENS[(5, 1)] = {
        "digest": "0xstuck", "user_id": USER, "product_name": "P1-PERP",
        "created_ts": time.time() - 2 * cs.MAKER_PENDING_GIVE_UP_SECONDS - 1,
        "cancel_confirmed": False,
    }
    rig.venue.cancel_result = {"success": False, "error": "busy"}
    asyncio.run(cs._resolve_pending_maker_opens_for_mirror(dict(rig.mirror)))
    assert cs._PENDING_MAKER_OPENS == {}
    assert len(rig.notes) == 1 and "P1-PERP" in rig.notes[0]


# ── copydesk-07: partial fill, cancel refused ──────────────────────────────────

def test_a_partly_filled_order_that_could_not_be_cancelled_stays_tracked(rig):
    def reply(k):
        rig.fill("0xpart", 0.2, k["size"])
        rig.venue.pos[1] = 0.2
        return {"success": True, "digest": "0xpart"}

    rig.maker_reply = reply
    rig.venue.cancel_result = {"success": False, "error": "Rate limited"}
    rig.poll({1: 10.0})
    assert rig.open_rows == [] and (5, 1) in cs._PENDING_MAKER_OPENS

    # The cancel goes through at the next poll; more had filled in the meantime and
    # the archive lists it a moment later.
    def cancel(_pid, digest, **_k):
        rig.venue.cancels.append(digest)
        rig.venue.pos[1] = 0.7
        return {"success": True}

    rig.venue.cancel_order = cancel
    rig.poll({1: 10.0})
    assert rig.open_rows == [] and (5, 1) in cs._PENDING_MAKER_OPENS
    rig.fill("0xpart", 0.7, 2.5)
    rig.poll({1: 10.0})
    assert len(rig.venue.cancels) == 2 and len(rig.maker) == 1, "one refused, one done"
    assert [r["size"] for r in rig.open_rows] == [0.7]
    assert cs._PENDING_MAKER_OPENS == {}


def test_a_partial_fill_the_archive_lists_late_is_booked_in_full(rig):
    def reply(k):
        rig.fill("0xpart", 0.2, k["size"])
        rig.venue.pos[1] = 0.5
        return {"success": True, "digest": "0xpart"}

    rig.maker_reply = reply
    rig.poll({1: 10.0})
    assert rig.open_rows == []
    rig.fill("0xpart", 0.5, 2.5)
    rig.poll({1: 10.0})
    assert [r["size"] for r in rig.open_rows] == [0.5]


# ── copydesk-06 / copydesk-18: the market minimum ──────────────────────────────

def test_small_adds_wait_until_they_reach_the_market_minimum(rig):
    rig.mirror["total_allocated_usd"] = 5000.0
    rig.row(1, 1.5)
    rig.poll({1: 12.0})                  # +20% = $30
    assert rig.market == []
    assert rig.rows[0]["leader_size"] == 10.0, "the add is not forgotten"
    rig.poll({1: 18.0})                  # +80% = $120
    assert rig.rows[0]["size"] == pytest.approx(2.7) == pytest.approx(rig.venue.pos[1])
    assert rig.rows[0]["leader_size"] == 18.0


def test_a_rest_under_the_per_trade_cap_that_is_too_small_counts_as_the_cap(rig):
    rig.mirror["total_allocated_usd"] = 5000.0
    rig.row(1, 4.5)                      # $50 below the $500 per trade
    rig.poll({1: 20.0})
    assert rig.market == []
    assert rig.rows[0]["leader_size"] == 20.0, "a later trim is measured from here"


def test_small_trims_wait_until_they_reach_the_market_minimum(rig):
    rig.row(1, 2.0)
    rig.poll({1: 8.0})                   # -20% = $40
    assert rig.market == []
    assert rig.rows[0]["leader_size"] == 10.0
    rig.poll({1: 4.0})                   # -60% = $120
    assert rig.rows[0]["size"] == pytest.approx(0.8) == pytest.approx(rig.venue.pos[1])


def test_an_add_is_booked_at_what_was_filled(rig):
    rig.mirror.update(total_allocated_usd=5000.0, margin_per_trade=5000.0)
    rig.row(1, 4.0)
    rig.fill_ratio = 0.5
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == pytest.approx(6.0) == pytest.approx(rig.venue.pos[1])
    rig.fill_ratio = 1.0
    rig.poll({1: 20.0})                  # the missing half is still owed
    assert rig.rows[0]["size"] == pytest.approx(8.0) == pytest.approx(rig.venue.pos[1])


def test_a_trim_is_booked_at_what_was_filled(rig):
    rig.row(1, 8.0)
    rig.fill_ratio = 0.5
    rig.poll({1: 5.0})
    assert rig.rows[0]["size"] == pytest.approx(6.0) == pytest.approx(rig.venue.pos[1])
    rig.fill_ratio = 1.0
    rig.poll({1: 5.0})
    assert rig.rows[0]["size"] == pytest.approx(4.0) == pytest.approx(rig.venue.pos[1])


def test_a_close_that_filled_partly_keeps_the_rest_tracked(rig):
    rig.row(1, 4.0)
    rig.fill_ratio = 0.5
    ok, _msg = cs.stop_copy(USER, 5)
    assert not ok and rig.mirror["stop_requested"] is True
    assert [r["size"] for r in rig.open_rows] == [2.0]
    rig.fill_ratio = 1.0
    rig.poll({})
    assert rig.open_rows == [] and rig.venue.pos[1] == 0 and rig.mirror["active"] is False


def test_a_leader_close_that_filled_partly_is_finished_next_poll(rig):
    rig.row(1, 4.0)
    rig.fill_ratio = 0.5
    rig.poll({})
    assert [r["size"] for r in rig.open_rows] == [2.0]
    rig.fill_ratio = 1.0
    rig.poll({})
    assert rig.open_rows == [] and rig.venue.pos[1] == 0


# ── copydesk-17: a position the user closed by hand stays closed ───────────────

def _user_closes(rig):
    rig.poll({1: 10.0})
    assert len(rig.open_rows) == 1
    rig.venue.pos.clear()
    for _ in range(4):
        rig.poll({1: 10.0})


def test_a_position_closed_by_hand_is_not_opened_again(rig):
    _user_closes(rig)
    assert len(rig.maker) == 1 and rig.open_rows == []
    assert any("not be copied again" in n for n in rig.notes)


@pytest.mark.parametrize("exit_book", [{}, {2: 1.0}])
def test_it_is_copied_again_once_the_leader_has_left_it(rig, exit_book):
    _user_closes(rig)
    rig.poll(exit_book)
    before = len(rig.maker)
    rig.poll({1: 10.0, **exit_book})
    assert len(rig.maker) == before + 1


def test_an_untrusted_leader_read_is_not_the_leader_leaving(rig):
    _user_closes(rig)
    rig.poll({}, leader_trusted=False)
    rig.poll({1: 10.0})
    assert len(rig.maker) == 1


def test_a_leader_who_flips_is_copied_on_the_other_side(rig):
    _user_closes(rig)
    rig.poll({1: -10.0})
    assert [r["side"] for r in rig.open_rows] == ["short"]


def test_unreadable_exits_open_nothing(rig):
    def boom(_m):
        raise RuntimeError("db down")

    rig.mp.setattr(cs, "get_reentry_blocks", boom, raising=False)
    rig.poll({1: 10.0})
    assert rig.maker == []


def test_a_leader_add_does_not_reopen_a_position_just_closed_by_hand(rig):
    rig.mirror.update(margin_per_trade=5000.0, total_allocated_usd=5000.0)
    rig.row(1, 4.0)
    rig.row(2, 4.0)
    rig.venue.pos[1] = 0.0                       # closed by hand, and the leader adds
    for _ in range(4):
        rig.poll({1: 15.0, 2: 10.0})
    assert rig.market == [] and rig.maker == []
    assert [r["product_id"] for r in rig.open_rows] == [2] and rig.blocks == {(1, "long")}


# ── small copies (copydesk-18) ────────────────────────────────────────────────

def test_a_small_copy_follows_a_leader_who_nearly_leaves(rig):
    rig.row(1, 1.05)                             # $105: no trim of it reaches the minimum
    rig.poll({1: 7.0})
    assert rig.market == [], "a small cut waits"
    rig.poll({1: 0.6})
    assert rig.open_rows == [] and rig.venue.pos[1] == pytest.approx(0.0, abs=1e-9)
    assert any("not be copied again" in n for n in rig.notes)
    rig.poll({1: 0.6})
    assert rig.maker == [], "not opened again for the small rest"
    rig.poll({2: 1.0})
    rig.poll({1: 10.0, 2: 1.0})
    assert 1 in {r["product_id"] for r in rig.open_rows}, "a new position of the leader is"


def test_a_trim_just_below_the_minimum_is_sent_at_the_minimum(rig):
    rig.row(1, 2.0)
    rig.poll({1: 5.0})                           # half: $100, the market takes a little more
    assert rig.rows[0]["size"] == pytest.approx(0.98) == pytest.approx(rig.venue.pos[1])
    rig.poll({1: 5.0})
    assert len(rig.market) == 1


def test_a_copy_closed_with_a_leader_who_kept_dust_is_not_opened_again(rig):
    rig.row(1, 4.0)
    for _ in range(3):
        rig.poll({1: 0.4})
    assert len(rig.market) == 1 and rig.maker == [] and rig.open_rows == []


# ── sameproductcontention-6: a strategy on the same market ────────────────────

def test_nothing_is_opened_where_a_strategy_runs(rig):
    rig.strategy = {"running": True, "product": "P1"}
    rig.poll({1: 10.0, 2: 10.0})
    rig.poll({1: 10.0, 2: 10.0})
    assert [r["product_id"] for r in rig.open_rows] == [2], "the other market is copied"
    assert len([n for n in rig.notes if "strategy" in n]) == 1, "said once, not every poll"
    rig.strategy["running"] = False
    rig.poll({1: 10.0, 2: 10.0})
    assert {r["product_id"] for r in rig.open_rows} == {1, 2}


def test_an_unreadable_strategy_state_opens_nothing(rig):
    def boom(*_a):
        raise RuntimeError("db down")

    rig.mp.setattr("src.nadobro.strategy.bot_runtime._load_state", boom)
    rig.poll({1: 10.0})
    assert rig.maker == [] and rig.notes == []


def test_strategy_fills_are_not_a_close_of_the_copy(rig):
    rig.row(1, 2.0)
    rig.strategy = {"running": True, "product": "P1"}
    for net in (1.0, 0.0, -1.0, 0.0, 0.0):       # the strategy sells against the copy
        rig.venue.pos[1] = net
        rig.poll({1: 10.0})
    assert [r["size"] for r in rig.open_rows] == [2.0]
    assert rig.maker == [] and rig.market == []
    rig.strategy["running"] = False              # really gone: booked now
    rig.poll({1: 10.0})
    rig.poll({1: 10.0})
    assert rig.open_rows == [] and rig.maker == []


def test_a_leader_add_waits_for_the_strategy(rig):
    rig.mirror["total_allocated_usd"] = 5000.0
    rig.row(1, 2.0)
    rig.strategy = {"running": True, "product": "P1"}
    rig.poll({1: 20.0})
    assert rig.market == [] and rig.rows[0]["leader_size"] == 10.0
    rig.strategy["running"] = False
    rig.poll({1: 20.0})
    assert rig.rows[0]["size"] == pytest.approx(4.0)


@pytest.mark.parametrize("net", [-10.0, 0.0, 4.0])
@pytest.mark.parametrize("mid, stopped", [(80.0, True), (120.0, False)])
def test_the_stop_judges_the_copy_not_the_net_position(rig, net, mid, stopped):
    rig.mirror["cumulative_stop_loss_pct"] = 20.0        # $100
    rig.row(1, 10.0)
    rig.strategy = {"running": True, "product": "P1"}
    rig.venue.pos[1], rig.venue.entry, rig.venue.mid[1] = net, 100.0, mid
    rig.poll({1: 10.0})
    assert any("Auto-Stopped" in n for n in rig.notes) is stopped
    assert bool(rig.market) is stopped


def test_copied_products_are_known_to_a_strategy_start(rig):
    assert cs.copied_products(USER, "mainnet") == set()
    rig.row(1, 1.0)
    cs._PENDING_MAKER_OPENS[(5, 2)] = {"digest": "0xm"}
    cs._PENDING_MAKER_OPENS[(6, 3)] = {"digest": "0xother mirror"}
    assert cs.copied_products(USER, "mainnet") == {1, 2}
    rig.mp.setattr(cs, "_restore_saved_orders", lambda: False)
    with pytest.raises(RuntimeError):
        cs.copied_products(USER, "mainnet")


@pytest.mark.parametrize("copied, says", [({2}, "copied trade is open on BTC-PERP"), (None, "Could not check"), (set(), "no wallet")])
def test_delta_neutral_does_not_start_on_a_copied_market(monkeypatch, copied, says):
    from src.nadobro.strategy import bot_runtime as br

    def products(_u, _n):
        if copied is None:
            raise RuntimeError("db down")
        return copied

    monkeypatch.setattr(cs, "copied_products", products)
    monkeypatch.setattr(br, "get_user", lambda _u: None)
    monkeypatch.setattr(br, "get_dn_pair", lambda *_a, **_k: {"perp_product_id": 2, "spot_product_id": 1})
    monkeypatch.setattr(br, "get_strategy_settings", lambda *_a: ({}, {}))
    monkeypatch.setattr(br, "get_user_readonly_client", lambda *_a, **_k: None)
    monkeypatch.setattr(br, "get_product_max_leverage", lambda *_a, **_k: 5)
    monkeypatch.setattr(br, "run_strategy_start_preflight", lambda *_a, **_k: (False, "no wallet"))
    ok, msg = br.start_user_bot(USER, "dn", "BTC", leverage=1)
    assert not ok and says in msg
