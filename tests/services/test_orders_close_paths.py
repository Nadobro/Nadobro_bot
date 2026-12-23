"""Market closes: exact size, true filled amount, no resend of an order that may be live.

orders-unresolved-product-closes-all, orders-close-grown-to-min,
orders-partial-close-reported-full, unknownoutcomesiblings-07.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.trading import order_intents as oi  # noqa: E402
from src.nadobro.trading import trade_service as ts  # noqa: E402
from src.nadobro.users import settings_service as ss  # noqa: E402

BTC, ETH = 2, 4
LOST = "The exchange did not confirm this order, so it may have gone through."


class Venue:
    """Positions move only by what each order really fills."""

    subaccount_hex = "0xparent"

    def __init__(self, pos, *, fills=(), lost=(), min_block=False, unread_after=None, archive=True):
        self.pos = dict(pos)
        self.fills = list(fills)          # filled fraction per order; 1.0 when it runs out
        self.lost = set(lost)             # 1-based order numbers whose reply is lost
        self.min_block = min_block        # the venue refuses the exact size
        self.unread_after = unread_after  # positions stop being readable after N orders
        self.archive = archive
        self.orders, self.done = [], {}

    def get_all_positions(self, refresh=False):
        if self.unread_after is not None and len(self.orders) >= self.unread_after:
            raise RuntimeError("positions denied")
        return [{"product_id": p, "signed_amount": a, "product_name": f"P{p}"} for p, a in self.pos.items() if a]

    def get_market_price(self, _pid):
        return {"bid": 100.0, "ask": 100.0, "mid": 100.0}

    def get_all_open_orders(self, *a, **k):
        return []

    def get_open_orders(self, *a, **k):
        return []

    def place_market_order(self, pid, size, is_buy=False, never_grow=False, reduce_only=False, **k):
        assert reduce_only
        if self.min_block and never_grow:
            return {"success": False, "error": "too small", "min_notional_block": True}
        sent = max(size, 1.0) if not never_grow else size       # $100 minimum at a price of 100
        n = len(self.orders) + 1
        self.orders.append((pid, round(size, 8), never_grow))
        frac = self.fills.pop(0) if self.fills else 1.0
        done = min(sent * frac, abs(self.pos.get(pid, 0.0)))
        self.pos[pid] = round(self.pos.get(pid, 0.0) + (done if is_buy else -done), 10)
        self.done[f"0xd{n}"] = done
        if n in self.lost:
            return {"success": False, "outcome_unknown": True, "digest": f"0xd{n}", "error": LOST}
        return {"success": True, "digest": f"0xd{n}", "size": sent}


@pytest.fixture
def wire(monkeypatch):
    def _wire(venue):
        rows, closes, synced = {}, [], []
        p = monkeypatch.setattr
        ids = {"BTC": BTC, "ETH": ETH}
        p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value="mainnet")))
        p(ts, "get_user_nado_client", lambda *a, **k: venue)
        p(ts, "get_product_id", lambda n, **k: ids.get(str(n).upper().replace("-PERP", "")))
        p(ts, "get_product_name", lambda pid, **k: {BTC: "BTC-PERP", ETH: "ETH-PERP"}.get(pid, str(pid)))
        p(ts, "is_product_id_isolated_only", lambda *a, **k: False)
        p(ts, "_order_sender_params", lambda *a, **k: [None])
        p(ts, "get_trades_by_user", lambda *a, **k: list(rows.values()))
        p(ts, "find_open_trade", lambda *a, **k: {"id": 77})
        p(ts, "_POSITION_SETTLE_SECONDS", 0.0, raising=False)
        p(oi, "link_digest_intent", lambda *a, **k: True)
        p(ss, "get_user_settings", lambda *a, **k: ("mainnet", {"default_leverage": 3}))
        p(ts, "_resolve_fill_data", lambda _c, d, _n: (
            {"fill_price": 100.0, "fill_size": venue.done.get(d, 0), "fee": 0}
            if venue.archive and venue.done.get(d) else None))

        def _insert(row, network=None):
            rows[len(rows) + 1] = {**row, "id": len(rows) + 1}
            return len(rows)

        p(ts, "insert_trade", _insert)
        p(ts, "_enqueue_fill_sync", lambda *a, **k: synced.append(a[4]))
        p(ts, "_record_close_in_db", lambda _u, pid, size, pos, *a, **k: closes.append((pid, round(size, 8), round(pos, 8))))
        return SimpleNamespace(v=venue, rows=rows, closes=closes, synced=synced)
    return _wire


# -- orders-unresolved-product-closes-all --------------------------------------------
@pytest.mark.parametrize("name", ["HYPE", ""])
def test_a_scope_that_cannot_be_resolved_closes_nothing(wire, name):
    w = wire(Venue({BTC: 1.0, ETH: 5.0}))
    res = ts.close_all_positions(1, "mainnet", only_product=name, strategy_session_id=9)
    assert res["success"] is False and "nothing was closed" in res["error"].lower()
    assert w.v.orders == [] and w.v.pos == {BTC: 1.0, ETH: 5.0}


def test_no_scope_still_means_every_market(wire):
    w = wire(Venue({BTC: 1.0, ETH: 5.0}))
    assert ts.close_all_positions(1, "mainnet")["success"] is True
    assert w.v.pos == {BTC: 0.0, ETH: 0.0}


# -- orders-close-grown-to-min -------------------------------------------------------
def test_a_small_sized_close_is_not_grown(wire):
    w = wire(Venue({BTC: 2.0}))
    res = ts.close_position(1, "BTC", size=0.25)
    assert res["success"] is True and res["cancelled"] == pytest.approx(0.25)
    assert w.v.pos[BTC] == pytest.approx(1.75)


def test_a_small_sized_close_the_venue_refuses_says_so(wire):
    w = wire(Venue({BTC: 2.0}, min_block=True))
    res = ts.close_position(1, "BTC", size=0.25)
    assert res["success"] is False and "minimum order size" in res["error"]
    assert w.v.orders == [] and w.v.pos[BTC] == 2.0


@pytest.mark.parametrize("close", [
    lambda: ts.close_position(1, "BTC"), lambda: ts.close_all_positions(1, "mainnet")])
def test_a_whole_position_under_the_minimum_can_still_be_closed(wire, close):
    # reduce-only caps the grown order at the position itself.
    w = wire(Venue({BTC: 0.25}, min_block=True))
    res = close()
    assert res["success"] is True and res["cancelled"] == pytest.approx(0.25)
    assert w.v.pos[BTC] == 0


# -- orders-partial-close-reported-full ----------------------------------------------
def test_a_partial_fill_is_followed_up_for_the_rest(wire):
    w = wire(Venue({BTC: 2.0}, fills=[0.2]))
    res = ts.close_position(1, "BTC", size=1.0)
    assert [o[1] for o in w.v.orders] == [1.0, 0.8]
    assert res["success"] is True and res["cancelled"] == pytest.approx(1.0)
    assert w.closes == [(BTC, 0.2, 2.0), (BTC, 0.8, 1.8)] and w.v.pos[BTC] == pytest.approx(1.0)


def test_a_close_that_stays_short_reports_what_really_closed(wire):
    w = wire(Venue({BTC: 2.0}, fills=[0.2, 0.0, 0.0]))
    res = ts.close_position(1, "BTC", size=1.0)
    assert res["success"] is False and res["cancelled"] == pytest.approx(0.2)
    assert "0.2 of 1" in res["error"] and w.closes == [(BTC, 0.2, 2.0)]


def test_an_archive_that_is_silent_is_settled_by_the_position(wire):
    w = wire(Venue({BTC: 2.0}, fills=[0.2], archive=False))
    res = ts.close_position(1, "BTC", size=1.0)
    assert res["success"] is True and w.v.pos[BTC] == pytest.approx(1.0)


def test_a_sized_close_nobody_can_confirm_is_not_sent_again(wire):
    w = wire(Venue({BTC: 2.0}, unread_after=1, archive=False))
    res = ts.close_position(1, "BTC", size=1.0)
    assert len(w.v.orders) == 1 and res["success"] is False
    assert "check portfolio" in res["error"].lower()
    assert w.closes == [] and w.synced == ["0xd1"]


def test_a_sized_close_that_changed_nothing_is_not_sent_again(wire):
    w = wire(Venue({BTC: 2.0}, fills=[0.0], archive=False))
    res = ts.close_position(1, "BTC", size=1.0)
    assert len(w.v.orders) == 1 and res["success"] is False and w.closes == []


def test_a_full_close_whose_last_read_fails_is_not_reported_closed(wire):
    wire(Venue({BTC: 1.0}, unread_after=1))
    for res in (ts.close_position(1, "BTC"),):
        assert res["success"] is False and "could not confirm" in res["error"].lower()


def test_close_all_books_the_amount_that_filled(wire):
    w = wire(Venue({BTC: 1.0}, fills=[0.25, 0.0, 0.0]))
    res = ts.close_all_positions(1, "mainnet")
    assert res["success"] is False and res["cancelled"] == pytest.approx(0.25)
    assert w.closes == [(BTC, 0.25, 1.0)]


@pytest.mark.parametrize("n", [0, 1])
def test_close_all_reports_an_unreadable_position_book(wire, n):
    w = wire(Venue({BTC: 1.0}, unread_after=n))
    res = ts.close_all_positions(1, "mainnet")
    assert res["success"] is False and len(w.v.orders) == n


# -- unknownoutcomesiblings-07 -------------------------------------------------------
@pytest.mark.parametrize("close", [
    lambda: ts.close_position(1, "BTC", size=0.5), lambda: ts.close_position(1, "BTC"),
    lambda: ts.close_all_positions(1, "mainnet")])
def test_a_close_with_a_lost_reply_is_kept_and_never_resent(wire, close):
    w = wire(Venue({BTC: 1.0}, fills=[0.0], lost=[1]))
    res = close()
    assert len(w.v.orders) == 1
    assert res["success"] is False and res["pending"] is True and res["outcome_unknown"] is True
    assert "failed" not in res["error"].lower() and "may have gone through" in res["error"]
    (row,) = w.rows.values()
    assert row["status"] == "pending" and row["order_digest"] == "0xd1" and "CLOSE" in row["order_type"]
    assert row["error_message"].startswith(ts._SUBMIT_UNKNOWN_PREFIX) and w.synced == ["0xd1"]


@pytest.mark.parametrize("close,left", [
    (lambda: ts.close_position(1, "BTC", size=0.5), 0.5), (lambda: ts.close_position(1, "BTC"), 0),
    (lambda: ts.close_all_positions(1, "mainnet"), 0)])
def test_a_lost_reply_whose_position_closed_is_a_close(wire, close, left):
    w = wire(Venue({BTC: 1.0}, lost=[1], archive=False))
    res = close()
    assert res["success"] is True and w.v.pos[BTC] == left and len(w.v.orders) == 1
    assert len(w.closes) == 1 and w.rows == {}


def test_the_same_sized_close_waits_until_the_lost_one_has_expired(wire, monkeypatch):
    w = wire(Venue({BTC: 1.0}, fills=[0.0], lost=[1]))
    ts.close_position(1, "BTC", size=0.5)
    again = ts.close_position(1, "BTC", size=0.5)
    assert again["success"] is False and again["pending"] is True and len(w.v.orders) == 1
    now = ts.time.time()
    monkeypatch.setattr(ts.time, "time", lambda: now + 60)
    assert ts.close_position(1, "BTC", size=0.5)["success"] is True


@pytest.mark.parametrize("close", [
    lambda: ts.close_position(1, "BTC"), lambda: ts.close_all_positions(1, "mainnet")])
def test_a_full_close_nobody_can_confirm_is_not_sent_again(wire, close):
    w = wire(Venue({BTC: 1.0}, unread_after=1, archive=False))      # filled, but nothing can say so
    res = close()
    assert len(w.v.orders) == 1 and w.v.pos[BTC] == 0
    assert res["success"] is False and res["outcome_unknown"] is True
    assert "failed" not in res["error"].lower() and "check portfolio" in res["error"].lower()
    (row,) = w.rows.values()
    assert row["status"] == "pending" and row["order_digest"] == "0xd1" and w.synced == ["0xd1"]


def test_a_full_close_that_provably_fell_short_is_still_followed_up(wire):
    w = wire(Venue({BTC: 1.0}, fills=[0.0], archive=False))
    assert ts.close_position(1, "BTC")["success"] is True
    assert len(w.v.orders) == 2 and w.v.pos[BTC] == 0


@pytest.mark.parametrize("again,sent", [(0.3333333, 1), (0.5, 2), (0.334, 2)])
def test_a_lost_close_off_the_size_step_is_recognised_again(wire, monkeypatch, again, sent):
    w = wire(Venue({BTC: 2.0}, fills=[0.0], lost=[1]))
    real = w.v.place_market_order
    monkeypatch.setattr(ts, "get_product_size_increment", lambda *a, **k: 0.001, raising=False)

    def _aligned(pid, size, **k):
        size = int(size * 1000 + 1e-6) / 1000
        return {**real(pid, size, **k), "size": size}

    monkeypatch.setattr(w.v, "place_market_order", _aligned)
    ts.close_position(1, "BTC", size=0.3333333)
    ts.close_position(1, "BTC", size=again)
    assert len(w.v.orders) == sent


def test_a_close_off_the_size_step_is_complete_once_the_aligned_part_filled(wire, monkeypatch):
    w = wire(Venue({BTC: 2.0}))
    real = w.v.place_market_order
    monkeypatch.setattr(w.v, "place_market_order", lambda pid, size, **k: real(pid, round(size - size % 0.05, 8), **k))
    res = ts.close_position(1, "BTC", size=0.53)
    assert res["success"] is True and res["cancelled"] == pytest.approx(0.5) and len(w.v.orders) == 1
