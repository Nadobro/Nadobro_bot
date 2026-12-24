"""Opening orders and the TP/SL attached to them.

orders-limit-tpsl-dropped / copydesk-04, unknownoutcomesiblings-07, orders-tpsl-side-
not-validated, orders-tp-isolated-only, orders-open-grown-misreported.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.trading import order_intents as oi  # noqa: E402
from src.nadobro.trading import stop_loss_service as sl  # noqa: E402
from src.nadobro.trading import trade_service as ts  # noqa: E402
from src.nadobro.users import settings_service as ss  # noqa: E402

PID, UID, NET = 2, 1, "mainnet"
LOST = "The exchange did not confirm this order, so it may have gone through."
UNKNOWN = {"success": False, "outcome_unknown": True, "digest": "0xlost", "error": LOST}


class Venue:
    subaccount_hex = "0xparent"

    def __init__(self, *, mid=60_000.0, pos=0.0, child=None, reply=None, limit_reply=None, minimum=100.0):
        self.mid, self.pos, self.child = mid, pos, child
        self.reply, self.limit_reply, self.minimum = reply, limit_reply, minimum
        self.market, self.limits = [], []

    def get_market_price(self, _pid):
        return {"bid": self.mid, "ask": self.mid, "mid": self.mid}

    def get_balance(self, force=False):
        return {"exists": True, "balances": {0: 100_000.0, 1: 5.0}}

    def get_all_positions(self, refresh=False):
        row = {"product_id": PID, "signed_amount": self.pos}
        return [{**row, "subaccount": self.child} if self.child else row] if self.pos else []

    def _place(self, book, pid, size, price, is_buy, never_grow, k, reply):
        need = self.minimum / price
        if size < need:
            if never_grow:
                return {"success": False, "error": "min", "min_notional_block": True}
            size = need
        book.append(SimpleNamespace(pid=pid, size=round(size, 8), price=price, is_buy=is_buy, **k))
        return dict(reply) if reply else {"success": True, "digest": f"0x{len(book)}", "size": size}

    def place_market_order(self, pid, size, is_buy=True, never_grow=False, **k):
        r = self._place(self.market, pid, size, self.mid, is_buy, never_grow, k, self.reply)
        if r["success"]:
            self.pos += self.market[-1].size * (1 if is_buy else -1)
        return r

    def place_limit_order(self, pid, size, price, is_buy=True, never_grow=False, **k):
        return self._place(self.limits, pid, size, price, is_buy, never_grow, k, self.limit_reply)


@pytest.fixture
def wire(monkeypatch):
    def _wire(venue, *, fill=None, isolated=False):
        w = SimpleNamespace(v=venue, rows={}, intents=[], synced=[], rules=[], tags=[])
        p = monkeypatch.setattr
        p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value=NET)))
        for name in ("get_user_nado_client", "get_user_readonly_client"):
            p(ts, name, lambda *a, **k: venue)
        p(ts, "ensure_active_wallet_ready", lambda *a, **k: (True, ""))
        p(ts, "_builder_route_payload", lambda *a, **k: {"builder_id": 1})
        p(ts, "get_product_id", lambda *a, **k: PID)
        p(ts, "get_product_name", lambda *a, **k: "BTC-PERP")
        p(ts, "get_product_max_leverage", lambda *a, **k: 50)
        p(ts, "get_spot_metadata", lambda *a, **k: {})
        p(ts, "is_product_isolated_only", lambda *a, **k: isolated)
        p(ts, "get_product_min_quote_notional_usd", lambda *a, **k: venue.minimum, raising=False)
        p(ts, "get_last_trade_for_rate_limit", lambda *a, **k: None)
        p(ts, "find_open_trade", lambda *a, **k: None)
        p(ts, "update_trade_stats", lambda *a, **k: None)
        p(ts, "_clear_portfolio_caches", lambda *a, **k: None)
        p("src.nadobro.trading.live_session.run_on_market", lambda *a: None)
        p(ts, "_POSITION_SETTLE_SECONDS", 0.0)
        p(ts, "_resolve_fill_data", lambda *a, **k: fill)
        p(ts, "_resolve_fill_data_retry", lambda *a, **k: fill)
        p(ts, "_enqueue_fill_sync", lambda *a, **k: w.synced.append(a[4]))
        p(ts, "get_trades_by_user", lambda *a, **k: list(w.rows.values()))

        def _insert(row, network=None):
            i = len(w.rows) + 1
            w.rows[i] = {"created_at": datetime.now(timezone.utc).isoformat(), **row, "id": i}
            return i

        p(ts, "insert_trade", _insert)
        p(ts, "update_trade", lambda i, d, network=None: w.rows[i].update(d))
        p(oi, "reserve_order_intent", lambda i, d, **k: (True, d))
        p(oi, "update_order_intent", lambda i, **k: w.intents.append(k))
        p(oi, "link_digest_intent", lambda d, n, **k: w.tags.append(d) or True)
        p(ss, "get_user_settings", lambda *a, **k: (NET, {"default_leverage": 3}))
        p(sl, "register_stop_loss_rule", lambda **k: w.rules.append(k) or {
            "success": True, "stop_price": k["stop_price"], "rule_id": "r1"})
        monkeypatch.setattr("src.nadobro.users.audit_log.record_audit_event", lambda *a, **k: None)
        return w
    return _wire


def _market(size=0.01, is_long=True, **k):
    return ts.execute_market_order(UID, "BTC", size, is_long, leverage=5, network=NET, enforce_rate_limit=False, **k)


def _limit(size=0.01, price=59_000.0, is_long=True, **k):
    return ts.execute_limit_order(
        UID, "BTC", size, price, is_long, leverage=5, network=NET, enforce_rate_limit=False, **k)


# -- orders-limit-tpsl-dropped / copydesk-04 -----------------------------------------
@pytest.mark.parametrize("k", [{"tp_price": 65_000.0}, {"sl_price": 57_000.0}])
def test_a_limit_order_with_tp_or_sl_is_refused_not_stripped(wire, k):
    w = wire(Venue())
    res = _limit(**k)
    assert res["success"] is False and "limit order" in res["error"] and "Nothing was placed" in res["error"]
    assert w.v.limits == [] and w.rows == {}


def test_a_plain_limit_order_still_goes_out(wire):
    w = wire(Venue())
    assert _limit()["success"] is True and len(w.v.limits) == 1


# -- unknownoutcomesiblings-07 -------------------------------------------------------
def _spot_limit(price=59_000.0):
    return ts.execute_spot_limit_order(
        UID, "BTC", 0.01, price, True, enforce_rate_limit=False, network=NET, spot_product_id=1)


def _spot_market():
    return ts.execute_spot_market_order(UID, "BTC", 0.01, True, network=NET, spot_product_id=1)


def _limit_close(price=65_000.0):
    return ts.limit_close_position(UID, "BTC", price, 0.005)


@pytest.mark.parametrize("call", [_market, _limit, _spot_market, _spot_limit, _limit_close])
def test_an_order_with_a_lost_reply_stays_on_record_and_is_not_sent_twice(wire, call):
    w = wire(Venue(pos=0.01, reply=UNKNOWN, limit_reply=UNKNOWN))
    res = call()
    assert res["success"] is False and res["pending"] is True and res["outcome_unknown"] is True
    assert "may have gone through" in res["error"] and res["digest"] == "0xlost" and res["trade_id"] == 1
    row = w.rows[1]
    assert row["status"] == "pending" and row["order_digest"] == "0xlost"
    assert row["error_message"].startswith(ts._SUBMIT_UNKNOWN_PREFIX) and w.synced == ["0xlost"]
    assert all(i.get("status") != "failed" for i in w.intents)
    again = call()
    assert again["success"] is False and again["pending"] is True
    assert len(w.v.market) + len(w.v.limits) == 1 and len(w.rows) == 1


@pytest.mark.parametrize("call", [_limit, _spot_limit, _limit_close])
def test_another_price_is_another_order(wire, call):
    w = wire(Venue(pos=0.01, limit_reply=UNKNOWN))
    call()
    w.v.limit_reply = None
    assert call(price=58_500.0 if call is not _limit_close else 66_000.0)["success"] is True


@pytest.mark.parametrize("call", [_market, _limit, _spot_market, _spot_limit])
def test_a_definite_reject_is_still_a_failure(wire, call):
    no = {"success": False, "error": "Insufficient margin"}
    w = wire(Venue(reply=no, limit_reply=no))
    res = call()
    assert res["success"] is False and not res.get("pending") and w.rows[1]["status"] == "failed"


def test_a_lost_reply_the_archive_shows_filled_is_a_fill_and_gets_its_stop(wire):
    w = wire(Venue(reply=UNKNOWN), fill={"fill_price": 60_000.0, "fill_size": 0.01, "fee": 0, "is_filled": True})
    res = _market(sl_price=59_000.0)
    assert res["success"] is True and res["sl_armed"] is True and w.rows[1]["status"] == "filled"
    assert w.rules[0]["size"] == 0.01


def test_a_lost_reply_says_the_tp_and_sl_were_not_set(wire):
    w = wire(Venue(reply=UNKNOWN))
    res = _market(tp_price=65_000.0, sl_price=59_000.0)
    assert "were not set" in res["error"] and w.rules == [] and w.v.limits == []


def test_a_submit_timeout_is_marked_unknown_too(wire, monkeypatch):
    wire(Venue())
    monkeypatch.setattr(ts, "_submit_with_timeout", lambda *a, **k: (False, "timed out"))
    assert _market()["outcome_unknown"] is True and _spot_market()["outcome_unknown"] is True


def test_a_take_profit_with_a_lost_reply_is_not_called_failed(wire):
    w = wire(Venue(limit_reply=UNKNOWN))
    res = _market(tp_price=65_000.0)
    assert res["success"] is True and res["tp_set"] is False and res["tp_outcome_unknown"] is True
    w.v.pos = 0.01
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=65_000.0)
    assert res["success"] is False and res["outcome_unknown"] is True and "may have gone through" in res["error"]


# -- orders-tpsl-side-not-validated --------------------------------------------------
WRONG = [
    (True, {"tp_price": 50_000.0}), (True, {"sl_price": 65_000.0}), (True, {"sl_price": 60_000.0}),
    (False, {"tp_price": 65_000.0}), (False, {"sl_price": 50_000.0}),
    (True, {"tp_price": -1.0}), (True, {"sl_price": float("nan")}),
]


@pytest.mark.parametrize("is_long,levels", WRONG)
def test_a_tp_or_sl_on_the_wrong_side_opens_nothing(wire, is_long, levels):
    w = wire(Venue())
    res = _market(is_long=is_long, **levels)
    assert res["success"] is False and "Nothing was placed" in res["error"]
    assert w.v.market == [] and w.rows == {} and w.rules == []


@pytest.mark.parametrize("is_long,levels", [w for w in WRONG if list(w[1].values())[0] > 0])
def test_a_tp_or_sl_on_the_wrong_side_of_an_open_position_is_refused(wire, is_long, levels):
    w = wire(Venue(pos=0.01 if is_long else -0.01))
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", **levels)
    assert res["success"] is False and w.v.limits == [] and w.rules == []


def test_the_side_is_judged_on_the_market_not_the_entry(wire):
    # Long from 60k, now 70k: a stop at 65k locks in profit and is valid.
    w = wire(Venue(pos=0.01, mid=70_000.0))
    assert ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=65_000.0)["success"] is True
    assert len(w.rules) == 1


def test_levels_that_cannot_be_judged_are_refused(wire):
    w = wire(Venue(pos=0.01, mid=0.0))
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=59_000.0)
    assert res["success"] is False and "price" in res["error"].lower() and w.rules == []


@pytest.mark.parametrize("is_long,tp,stop", [(True, 65_000.0, 59_000.0), (False, 59_000.0, 65_000.0)])
def test_levels_on_the_right_side_are_set(wire, is_long, tp, stop):
    w = wire(Venue())
    res = _market(is_long=is_long, tp_price=tp, sl_price=stop)
    assert res["success"] is True and res["tp_set"] is True and res["sl_armed"] is True
    assert w.v.limits[0].is_buy is (not is_long)


# -- orders-tp-isolated-only ---------------------------------------------------------
def test_the_take_profit_of_an_isolated_market_rests_on_the_child_that_holds_the_position(wire):
    w = wire(Venue(child="0xchild"), isolated=True)
    res = _market(tp_price=65_000.0)
    assert res["tp_set"] is True
    tp, = w.v.limits
    assert tp.sender == "0xchild" and tp.isolated_only is True and tp.isolated_margin > 0 and tp.reduce_only is True


def test_an_isolated_take_profit_without_its_child_is_not_claimed(wire, monkeypatch):
    w = wire(Venue(child="0xchild"), isolated=True)
    monkeypatch.setattr(w.v, "get_all_positions", lambda refresh=False: [])
    res = _market(tp_price=65_000.0)
    assert res["success"] is True and res["tp_set"] is False and "Portfolio" in res["tp_error"]
    assert w.v.limits == []


# -- orders-open-grown-misreported ---------------------------------------------------
@pytest.mark.parametrize("call", [_market, _limit])
@pytest.mark.parametrize("known", [True, False])
def test_an_open_under_the_exchange_minimum_is_refused_not_grown(wire, monkeypatch, call, known):
    w = wire(Venue())
    if not known:
        monkeypatch.setattr(ts, "get_product_min_quote_notional_usd", lambda *a, **k: None, raising=False)
    res = call(size=0.0005)
    assert res["success"] is False and "minimum order size" in res["error"] and not res.get("pending")
    assert w.v.market == [] and w.v.limits == []


def test_a_copied_open_reports_the_size_that_was_sent(wire):
    w = wire(Venue())
    res = _market(size=0.0005, source="copy", sl_price=59_000.0)
    assert res["success"] is True and res["size"] == pytest.approx(100 / 60_000)
    assert w.rules[0]["size"] == pytest.approx(100 / 60_000)


def test_a_partly_filled_open_reports_and_protects_what_filled(wire):
    w = wire(Venue(minimum=1.0), fill={"fill_price": 60_000.0, "fill_size": 0.004, "fee": 0})
    res = _market(tp_price=65_000.0, sl_price=59_000.0)
    assert res["size"] == 0.004 and w.v.limits[0].size == 0.004 and w.rules[0]["size"] == 0.004


def test_a_reduce_only_order_is_not_grown(wire):
    w = wire(Venue(pos=1.0))
    res = _market(size=0.0005, is_long=False, source="copy", reduce_only=True)
    assert res["success"] is False and w.v.pos == 1.0
    w.v.pos = 0.0005                                # the whole position: reduce-only caps it there
    assert _market(size=0.0005, is_long=False, source="copy", reduce_only=True)["success"] is True


def test_a_small_part_cannot_be_closed_with_a_grown_limit(wire):
    w = wire(Venue(pos=1.0))
    res = ts.limit_close_position(UID, "BTC", 65_000.0, 0.0005)
    assert res["success"] is False and "minimum order size" in res["error"] and w.v.limits == []
    w.v.pos = 0.0005
    assert ts.limit_close_position(UID, "BTC", 65_000.0)["success"] is True


@pytest.mark.parametrize("held,ok", [(0.0, True), (1.0, False)])
def test_a_small_take_profit_never_closes_more_than_its_own_trade(wire, held, ok):
    # 0.0017 is over the minimum at 60k; a short's TP far below is not.
    w = wire(Venue(pos=-held))
    res = _market(size=0.0017, is_long=False, tp_price=50_000.0)
    assert res["success"] is True and res["tp_set"] is ok
    assert len(w.v.limits) == int(ok)


def test_a_submit_timeout_says_the_tp_and_sl_were_not_set(wire, monkeypatch):
    w = wire(Venue())
    monkeypatch.setattr(ts, "_submit_with_timeout", lambda *a, **k: (False, "timed out"))
    assert "were not set" in _market(sl_price=59_000.0)["error"] and w.rules == []
