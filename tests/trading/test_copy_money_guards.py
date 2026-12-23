"""Copy trading against a small fake venue: the mirror's wallet, the user's budget
cap, lost order replies, the market minimum and positions the user closed by hand.

Everything between the poll and the order functions is real; only the database rows,
the venue client and the two order functions are faked.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from types import SimpleNamespace

import pytest

from src.nadobro.trading import copy_service as cs

USER = 4242
WALLET_A = "0x" + "a" * 40
WALLET_B = "0x" + "b" * 40
MIN_NOTIONAL = 100.0


class Venue:
    """One wallet: positions, resting orders, and a market with a $100 minimum that
    raises a smaller order to it, as the real client does."""

    def __init__(self):
        self.mid = {1: 100.0, 2: 100.0, 3: 100.0}
        self.pos: dict[int, float] = {}
        self.resting: list[dict] = []
        self.cancels: list[str] = []
        self.cancel_result: dict = {"success": True}

    def get_market_price(self, pid, **_k):
        m = self.mid[int(pid)]
        return {"mid": m, "bid": m, "ask": m}

    def get_all_positions(self, **_k):
        return [
            {"product_id": p, "amount": abs(s), "signed_amount": s, "price": self.mid[p],
             "side": "LONG" if s > 0 else "SHORT", "unrealized_pnl": 0.0}
            for p, s in self.pos.items() if s
        ]

    def get_open_orders(self, pid, refresh=False, **_k):
        return [dict(o) for o in self.resting if o["product_id"] == int(pid)]

    def cancel_order(self, _pid, digest, **_k):
        self.cancels.append(digest)
        if self.cancel_result.get("success"):
            self.resting = [o for o in self.resting if o["digest"] != digest]
        return dict(self.cancel_result)


class Rig:
    def __init__(self, mp):
        self.mp = mp
        self.venue = Venue()
        self.linked = WALLET_A
        self.mirror = {
            "id": 5, "user_id": USER, "trader_id": 9, "network": "mainnet", "active": True,
            "paused": False, "stop_requested": False, "margin_per_trade": 500.0,
            "max_leverage": 1.0, "cumulative_stop_loss_pct": 0.0,
            "cumulative_take_profit_pct": 0.0, "total_allocated_usd": 500.0,
            "cumulative_pnl": 0.0, "follower_address": WALLET_A,
        }
        self.rows: list[dict] = []
        self.market: list[dict] = []
        self.maker: list[dict] = []
        self.notes: list[str] = []
        self.blocks: set[tuple[int, str]] = set()
        self.archive: dict[str, dict] = {}
        self.fill_ratio = 1.0           # share of a market order that fills
        self.maker_reply = None         # overrides the maker order's answer
        self._ids = itertools.count(1)

        async def inline(fn, *a, **k):
            return fn(*a, **k)

        async def note(_uid, text, reply_markup=None):
            self.notes.append(text)

        async def no_card(*_a, **_k):
            return False

        def p(name, value):
            mp.setattr(cs, name, value, raising=False)

        p("run_blocking", inline)
        p("_notify_user", note)
        p("_post_copy_close_card", no_card)
        p("get_user", lambda _u: SimpleNamespace(
            main_address=self.linked, linked_signer_address="0xsigner", language="en"))
        p("get_user_nado_client", lambda _u, network=None: self.venue)
        p("is_trading_paused", lambda: False)
        p("_archive_reads_unreliable", lambda _n: False)
        p("get_product_name", lambda pid, network=None: f"P{pid}-PERP")
        p("get_product_max_leverage", lambda *_a, **_k: 20.0)
        p("get_product_min_quote_notional_usd", lambda *_a, **_k: MIN_NOTIONAL)
        p("get_copy_mirror", lambda _m: dict(self.mirror))
        p("get_open_copy_positions", lambda _m: [r for r in self.rows if r["status"] == "open"])
        p("insert_copy_position", self._insert)
        p("close_copy_position", self._close)
        p("reduce_copy_position", self._reduce)
        p("grow_copy_position", self._grow)
        p("update_mirror_accounting", lambda *_a, **_k: None)
        p("set_mirror_unrealized", lambda *_a: None)
        p("_finalize_mirror_session", lambda *_a: None)
        p("stop_copy_mirror", lambda _m: self.mirror.update(active=False, stop_requested=False))
        p("request_copy_mirror_stop", lambda _m: self.mirror.update(
            active=True, stop_requested=True, paused=False))
        p("resume_copy_mirror", lambda _m: self.mirror.update(paused=False))
        p("set_mirror_follower", lambda _m, a: self.mirror.update(follower_address=a))
        p("get_reentry_blocks", lambda _m: [{"product_id": a, "side": b} for a, b in self.blocks])
        p("clear_reentry_block", lambda _m, pid: self.blocks.difference_update(
            {b for b in self.blocks if b[0] == pid}))
        p("set_bot_state", lambda *_a: None)
        p("execute_market_order", self._market_order)
        p("execute_limit_order", self._limit_order)
        p("query_orders_by_digests", lambda _n, ds, **_k: {d: self.archive[d] for d in ds if d in self.archive})
        p("query_order_by_digest", lambda _n, d, *_a: self.archive.get(d))
        p("MAKER_FILL_WAIT_SECONDS", 0.0)
        p("EXTERNAL_CLOSE_CONFIRM_SECONDS", 0.0)

    # -- database -------------------------------------------------------------
    def row(self, pid, size, *, entry=100.0, side="long", leader=10.0, leverage=1.0):
        r = {"id": next(self._ids), "product_id": pid, "product_name": f"P{pid}-PERP",
             "side": side, "size": size, "entry_price": entry, "leverage": leverage,
             "leader_size": leader, "status": "open"}
        self.rows.append(r)
        self.venue.pos[pid] = self.venue.pos.get(pid, 0.0) + (size if side == "long" else -size)
        return r

    def _find(self, rid):
        return next(r for r in self.rows if r["id"] == rid)

    def _insert(self, data):
        r = {**data, "id": next(self._ids), "status": "open"}
        self.rows.append(r)
        return r["id"]

    def _close(self, rid, pnl=0.0, reason="", block_reentry=False):
        r = self._find(rid)
        r.update(status="closed", reason=reason)
        if block_reentry:
            self.blocks.add((r["product_id"], r["side"]))

    def _reduce(self, rid, size, leader, pnl=0.0):
        self._find(rid).update(size=size, leader_size=leader)

    def _grow(self, rid, size, entry, leader):
        self._find(rid).update(size=size, entry_price=entry, leader_size=leader)

    # -- orders ---------------------------------------------------------------
    def _market_order(self, **k):
        self.market.append(k)
        pid = int(k["product"].removeprefix("P"))
        price = self.venue.mid[pid]
        sent = max(k["size"], MIN_NOTIONAL / price)
        held = self.venue.pos.get(pid, 0.0)
        fill = sent * self.fill_ratio
        if k.get("reduce_only"):
            fill = min(fill, abs(held))
        self.venue.pos[pid] = held + (fill if k["is_long"] else -fill)
        return {"success": True, "price": price, "fee": 0.01, "digest": "0xioc",
                "size": k["size"], "sent_size": sent, "fill_size": fill}

    def _limit_order(self, **k):
        self.maker.append(k)
        if self.maker_reply is not None:
            return self.maker_reply(k)
        pid = int(k["product"].removeprefix("P"))
        size = max(k["size"], MIN_NOTIONAL / k["price"])
        digest = f"0xm{len(self.maker)}"
        self.fill(digest, size, size, k["price"])
        self.venue.pos[pid] = self.venue.pos.get(pid, 0.0) + (size if k["is_long"] else -size)
        return {"success": True, "digest": digest}

    def fill(self, digest, filled, original, price=100.0):
        self.archive[digest] = {"fill_size": filled, "original_amount": original, "digest": digest,
                                "fill_price": price, "fee": 0.0, "builder_fee": 0.0, "is_filled": True}

    # -- driving --------------------------------------------------------------
    def poll(self, leader=None, **k):
        """One poll. ``leader``: product -> signed size, entered at 100, 1x."""
        book = {
            pid: {"product_id": pid, "side": "LONG" if s > 0 else "SHORT", "size": abs(s),
                  "entry_price": 100.0, "leverage": 1.0, "tp_price": None, "sl_price": None}
            for pid, s in (leader or {}).items()
        }
        asyncio.run(cs._sync_mirror_positions(dict(self.mirror), book, **k))

    @property
    def open_rows(self):
        return [r for r in self.rows if r["status"] == "open"]


def _clear():
    cs._PENDING_MAKER_OPENS.clear()
    cs._EXTERNAL_CLOSE_SUSPECTS.clear()
    cs._TP_BREACH_FIRST_SEEN.clear()
    getattr(cs, "_BUDGET_NOTICES", set()).clear()


@pytest.fixture
def rig(monkeypatch):
    _clear()
    yield Rig(monkeypatch)
    _clear()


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
