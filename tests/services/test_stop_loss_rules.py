"""Bot-side stop-loss rules act on their own network, wallet, side and size only.

orders-sl-wrong-network-price / copydesk-02 / infra-04, orders-stale-sl-rule /
copydesk-03 / infra-05, orders-sl-move-not-replaced, ownership-P7 / ownership-P8.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.trading import live_session as ls  # noqa: E402
from src.nadobro.trading import order_intents as oi  # noqa: E402
from src.nadobro.trading import stop_loss_service as sl  # noqa: E402
from src.nadobro.trading import trade_service as ts  # noqa: E402
from src.nadobro.users import settings_service as ss  # noqa: E402
from src.nadobro.users import user_service as us  # noqa: E402

UID, NET, BTC = 7, "mainnet", 2
WALLET, OTHER = "0x" + "a" * 40, "0x" + "b" * 40
LOST = {"success": False, "outcome_unknown": True, "digest": "0xlost", "error": "may have gone through"}


class Venue:
    subaccount_hex = "0xparent"

    def __init__(self, pos=0.0, isolated=0.0):
        self.pos, self.isolated = pos, isolated     # signed; ``isolated`` sits on a child
        self.child_seen = True
        self.orders, self.resting, self.cancelled, self.lost, self.fill = [], {}, [], False, 1.0
        self.unread, self.min_usd = False, 0.0       # ``min_usd``: the market's minimum order

    def _isolated_subaccounts(self, refresh=False):
        return [("0xchild", BTC)] if self.isolated else []

    def get_all_positions(self, refresh=False):
        if self.unread:
            raise RuntimeError("positions denied")
        rows = [{"product_id": BTC, "signed_amount": self.pos}] if self.pos else []
        if self.isolated and (self.child_seen or refresh):
            rows.append({"product_id": BTC, "signed_amount": self.isolated, "subaccount": "0xchild"})
        return rows

    def get_market_price(self, _pid):
        return {"bid": 60_000.0, "ask": 60_000.0, "mid": 60_000.0}

    def get_open_orders(self, _pid, refresh=False, sender=None):
        return [{"digest": d} for d, s in self.resting.items() if s == sender]

    def cancel_order(self, _pid, digest, sender=None):
        self.cancelled.append(digest)
        self.resting.pop(digest)
        return {"success": True}

    def place_market_order(self, pid, size, is_buy=False, reduce_only=False, sender=None, never_grow=False, **_k):
        assert reduce_only
        if size * 58_800 < self.min_usd:
            if never_grow:
                return {"success": False, "error": "too small", "min_notional_block": True}
            size = min(self.min_usd / 58_800, abs(self.pos))
        self.orders.append((round(size, 8), "buy" if is_buy else "sell"))
        done = size * self.fill
        if sender == "0xchild":
            self.isolated = round(self.isolated + (done if is_buy else -done), 10)
        else:
            self.pos = round(self.pos + (done if is_buy else -done), 10)
        return dict(LOST) if self.lost else {"success": True, "digest": f"0xc{len(self.orders)}", "size": size}

    def place_limit_order(self, pid, size, price, is_buy=False, reduce_only=False, sender=None, **_k):
        digest = f"0xtp{len(self.resting) + len(self.cancelled) + 1}"
        self.resting[digest] = sender
        return {"success": True, "digest": digest, "size": size}


@pytest.fixture
def w(monkeypatch):
    """Rules in a dict store, the real close path, a venue that moves by what fills."""
    p = monkeypatch.setattr
    w = SimpleNamespace(v=Venue(), rows={}, wallet=WALLET, stale=False, tags={}, now=1_000.0,
                        prices={NET: {"BTC": {"mid": 60_000.0}}}, asked=[], run=None)
    p(sl, "query_all", lambda _q, params=(): [
        {"key": k, "value": v} for k, v in list(w.rows.items()) if k.startswith(params[0].rstrip("%"))])
    p(sl, "set_bot_state", lambda k, v: w.rows.__setitem__(k, json.dumps(v)))

    def _cas(_q, params):
        value, _at, key = params
        if key in w.rows and json.loads(w.rows[key]).get("active"):
            w.rows[key] = value
            return {"key": key}
        return None

    p(sl, "execute_returning", _cas, raising=False)
    p(sl, "query_one", lambda *_a: {"x": 1} if w.stale else None, raising=False)
    p(sl.time, "time", lambda: w.now)
    p(ls, "run_on_market", lambda *a: w.run, raising=False)
    user = lambda _u: SimpleNamespace(  # noqa: E731
        main_address=w.wallet, language="en", network_mode=SimpleNamespace(value=NET))
    p(ts, "get_user", user)
    p(us, "get_user", user)
    p(ts, "get_user_nado_client", lambda *a, **k: w.v)
    p(ts, "get_product_id", lambda n, **k: BTC if str(n).upper().replace("-PERP", "") == "BTC" else None)
    p(ts, "get_product_name", lambda *a, **k: "BTC-PERP")
    p(ts, "is_product_isolated_only", lambda *a, **k: False)
    p(ts, "is_product_id_isolated_only", lambda *a, **k: False)
    p(ts, "get_trades_by_user", lambda *a, **k: [])
    p(ts, "find_open_trade", lambda *a, **k: None)
    p(ts, "insert_trade", lambda *a, **k: 1)
    p(ts, "_enqueue_fill_sync", lambda *a, **k: None)
    p(ts, "_record_close_in_db", lambda *a, **k: None)
    p(ts, "_resolve_fill_data", lambda *a, **k: None)
    p(ts, "_resting_orders_by_sender", lambda *a, **k: ({}, []))
    p(ts, "_cancel_resting_orders", lambda *a, **k: (0, []))
    p(ts, "_POSITION_SETTLE_SECONDS", 0.0)
    p(ss, "get_user_settings", lambda *a, **k: (NET, {"default_leverage": 3}))
    p(oi, "link_digest_intent", lambda d, n, kind=None, **k: w.tags.__setitem__(d, kind) or True)
    p(ts, "take_profit_digests", lambda n, ds: {d for d in ds if w.tags.get(d) == "take_profit"}, raising=False)

    def _prices(network):
        w.asked.append(network)
        return w.prices.get(network)

    w.arm = lambda side="LONG", stop=59_000.0, size=0.1, net=NET: sl.register_stop_loss_rule(
        UID, net, "BTC-PERP", side, stop, size)["rule_id"]
    w.scan = lambda: sl.process_stop_losses(_prices)
    w.mark = lambda price, net=NET: w.prices.__setitem__(net, {"BTC": {"mid": price}})
    w.active = lambda: [json.loads(v) for v in w.rows.values() if json.loads(v).get("active")]
    return w


# -- own network ---------------------------------------------------------------------
def test_a_rule_is_judged_on_its_own_networks_price(w):
    w.v.pos = 0.1
    w.arm()
    w.mark(57_000.0, "testnet")
    assert w.scan() == [] and w.v.orders == [] and w.asked == [NET]
    w.mark(58_900.0)
    assert "Stop-loss executed" in w.scan()[0]["text"] and w.v.orders == [(0.1, "sell")]


def test_a_network_without_prices_waits_and_does_not_stop_the_other(w):
    w.v.pos = 0.1
    w.arm(net="testnet")
    w.arm()
    w.mark(58_900.0)                       # testnet has no price at all
    assert len(w.scan()) == 1
    assert [r["network"] for r in w.active()] == ["testnet"]


def test_a_market_the_venue_lists_in_mixed_case_is_watched_too(w):
    w.v.pos = 0.1
    w.arm()
    w.prices[NET] = {"Btc": {"mid": 58_900.0}}
    w.scan()
    assert w.v.pos == 0


def test_no_rules_means_no_price_read(w):
    assert w.scan() == [] and w.asked == []


# -- own position --------------------------------------------------------------------
def test_an_old_long_stop_never_touches_a_later_short(w):
    w.arm()
    w.v.pos = -0.5
    w.mark(58_900.0)
    note = w.scan()[0]["text"]
    assert w.v.orders == [] and w.v.pos == -0.5 and w.active() == []
    assert "Nothing was traded" in note


def test_a_flat_position_retires_the_rule_without_a_trade(w):
    w.arm()
    w.mark(58_900.0)
    w.scan()
    assert w.v.orders == [] and w.active() == []


def test_a_newer_position_on_the_same_side_is_not_closed_by_the_old_stop(w):
    w.arm()
    w.v.pos, w.stale = 0.1, True
    w.mark(58_900.0)
    w.scan()
    assert w.v.orders == [] and w.active() == []


def test_a_stop_closes_at_most_its_own_size_and_says_what_is_left(w):
    w.v.pos = 0.5
    w.arm(size=0.1)
    w.v.resting["0xmine"] = None
    w.mark(58_900.0)
    note = w.scan()[0]["text"]
    assert w.v.orders == [(0.1, "sell")] and w.v.pos == 0.4
    assert "0.4 is still open" in note and w.v.cancelled == []


def test_only_the_rules_side_is_closed_when_both_are_open(w):
    w.v.pos, w.v.isolated = 0.1, -0.3
    w.arm()
    w.mark(58_900.0)
    w.scan()
    assert w.v.pos == 0 and w.v.isolated == -0.3


def test_an_unread_position_keeps_the_stop_armed(w):
    w.arm()
    w.v.unread = True
    w.mark(58_900.0)
    assert "failed" in w.scan()[0]["text"] and len(w.active()) == 1
    w.v.unread, w.v.pos, w.now = False, 0.1, w.now + 30
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0


def test_a_position_the_cached_read_missed_keeps_its_stop(w):
    w.v.isolated, w.v.child_seen = 0.1, False
    w.arm()
    w.mark(58_900.0)
    w.scan()
    assert w.v.isolated == 0 or len(w.active()) == 1


# -- own wallet ----------------------------------------------------------------------
def test_a_rule_never_trades_another_wallet(w):
    w.arm()
    w.wallet, w.v.pos = OTHER, 0.1
    w.mark(58_900.0)
    assert "no longer linked" in w.scan()[0]["text"]
    assert w.v.orders == [] and w.active() == []


def test_a_rule_from_before_wallets_were_recorded_is_bound_to_the_current_one(w):
    w.arm()
    key = next(iter(w.rows))
    old = json.loads(w.rows[key])
    old.pop("wallet_address", None)
    w.rows[key] = json.dumps(old)
    w.scan()
    assert w.active()[0]["wallet_address"] == WALLET
    w.wallet, w.v.pos = OTHER, 0.1
    w.mark(58_900.0)
    w.scan()
    assert w.v.orders == []


# -- lost replies and partial fills --------------------------------------------------
def test_a_close_with_a_lost_reply_is_not_sent_twice(w, monkeypatch):
    w.v.pos = 0.3
    w.arm(size=0.1)
    w.v.lost = True
    real = w.v.get_all_positions
    before = [{"product_id": BTC, "signed_amount": 0.3}]
    monkeypatch.setattr(w.v, "get_all_positions", lambda refresh=False: before)    # the fill shows late
    w.mark(58_900.0)
    w.scan()
    monkeypatch.setattr(w.v, "get_all_positions", real)
    w.now += 5
    assert w.scan() == []
    w.now += 30
    assert "executed" in w.scan()[0]["text"]
    assert w.v.orders == [(0.1, "sell")] and w.v.pos == 0.2 and w.active() == []


def test_a_close_that_never_arrived_is_sent_again(w):
    w.v.pos = 0.3
    w.arm(size=0.1)
    w.v.lost, w.v.fill = True, 0.0
    w.mark(58_900.0)
    assert "failed" in w.scan()[0]["text"]
    w.v.lost, w.v.fill, w.now = False, 1.0, w.now + 30
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0.2


def test_a_partial_close_only_leaves_the_rest_to_close(w):
    w.v.pos = 0.5
    w.arm(size=0.1)
    w.v.fill = 0.5
    w.mark(58_900.0)
    w.scan()                               # three rounds of half fills
    sold = 0.5 - w.v.pos
    assert 0 < sold < 0.1 and w.active()[0]["size"] == pytest.approx(0.1 - sold)
    w.v.fill, w.now = 1.0, w.now + 30
    w.scan()
    assert w.v.pos == pytest.approx(0.4) and w.active() == []


def test_a_whole_close_that_could_not_be_read_is_not_sent_twice(w):
    w.v.pos = 0.1
    w.arm()
    real = w.v.place_market_order

    def _fill_then_deny(*a, **k):
        w.v.unread = True
        return real(*a, **k)

    w.v.place_market_order = _fill_then_deny
    w.mark(58_900.0)
    assert "failed" in w.scan()[0]["text"] and len(w.active()) == 1
    w.v.unread, w.now = False, w.now + 30
    assert "executed" in w.scan()[0]["text"]
    assert w.v.orders == [(0.1, "sell")] and w.active() == []


def test_a_close_by_hand_that_is_not_confirmed_does_not_hold_back_the_stop(w, monkeypatch):
    from datetime import datetime, timezone

    w.now = ts.time.time()
    row = {"product_id": BTC, "status": "pending", "order_type": "MARKET_CLOSE", "side": "short", "size": 0.1,
           "error_message": ts._SUBMIT_UNKNOWN_PREFIX, "created_at": datetime.now(timezone.utc).isoformat()}
    monkeypatch.setattr(ts, "get_trades_by_user", lambda *a, **k: [row])
    w.v.pos = 0.3
    w.arm(size=0.1)
    w.mark(58_900.0)
    assert "executed" in w.scan()[0]["text"] and w.v.pos == pytest.approx(0.2)


# -- the exchange's minimum order ----------------------------------------------------
def test_two_stops_that_are_each_under_the_minimum_close_as_one_order(w):
    w.v.pos, w.v.min_usd = 0.0034, 100.0         # two $102 opens at 60,000, each with a stop
    w.arm(size=0.0017)
    w.arm(size=0.0017, stop=58_950.0)
    w.arm(size=0.0017, stop=50_000.0)
    w.arm(size=0.0017, side="SHORT", stop=50_000.0)
    w.mark(58_800.0)
    assert len(w.scan()) == 1
    assert w.v.orders == [(0.0034, "sell")] and w.v.pos == 0


def test_joined_stops_leave_the_rest_of_the_position_and_the_other_stops_alone(w):
    w.v.pos = 0.5
    w.arm(size=0.1)
    w.arm(size=0.1, stop=58_950.0)
    w.arm(size=0.1, stop=50_000.0)
    w.mark(58_800.0)
    w.scan()
    assert w.v.orders == [(0.2, "sell")] and [r["stop_price"] for r in w.active()] == [50_000.0]


def test_a_small_stop_on_a_larger_position_closes_the_smallest_order_the_exchange_takes(w):
    w.v.pos, w.v.min_usd = 0.01, 100.0
    w.arm(size=0.001)
    w.mark(58_800.0)
    note = w.scan()[0]["text"]
    grown = 100 / 58_800
    assert w.v.orders == [(round(grown, 8), "sell")] and w.v.pos == pytest.approx(0.01 - grown) and w.active() == []
    assert "minimum order size" in note and f"{grown:g} BTC-PERP was closed instead of 0.001" in note
    assert f"{0.01 - grown:g} is still open" in note


def test_a_stop_waits_while_another_ones_close_is_unconfirmed(w, monkeypatch):
    """The position cannot tell whose close filled, so the second would report the first
    one's fill as its own and never close."""
    w.v.pos = 0.3
    w.arm(size=0.1)
    w.arm(size=0.1, stop=58_500.0)
    w.v.lost, real = True, w.v.get_all_positions
    monkeypatch.setattr(w.v, "get_all_positions", lambda refresh=False: [{"product_id": BTC, "signed_amount": 0.3}])
    w.mark(58_900.0)
    w.scan()                                     # sold, but nothing shows it yet
    monkeypatch.setattr(w.v, "get_all_positions", real)
    w.v.lost, w.now = False, w.now + 5
    w.mark(58_400.0)
    assert w.scan() == [] and len(w.v.orders) == 1
    w.now += 30
    w.scan()
    w.scan()
    assert w.v.orders == [(0.1, "sell")] * 2 and w.v.pos == pytest.approx(0.1) and w.active() == []


# -- moved, cleared ------------------------------------------------------------------
def test_moving_the_stop_replaces_the_old_one(w):
    w.v.pos = 0.1
    w.arm()
    other = w.arm(net="testnet")
    assert ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=55_000.0)["success"] is True
    assert sorted((r["network"], r["stop_price"]) for r in w.active()) == [(NET, 55_000.0), ("testnet", 59_000.0)]
    assert other in {r["rule_id"] for r in w.active()}
    w.mark(58_900.0)
    assert w.scan() == [] and w.v.pos == 0.1


def test_a_replacement_that_could_not_drop_the_old_stop_says_so(w, monkeypatch):
    w.v.pos = 0.1
    w.arm()
    monkeypatch.setattr(sl, "clear_stop_loss_rules", lambda *a, **k: 1 / 0, raising=False)
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=55_000.0)
    assert res["success"] is True and "may still fire" in res["warnings"][0]


def test_moving_the_take_profit_replaces_only_the_bots_old_one(w):
    w.v.pos = 0.1
    w.v.resting["0xmy_limit"] = None
    ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=65_000.0)
    first = next(d for d in w.v.resting if d.startswith("0xtp"))
    ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=70_000.0)
    assert w.v.cancelled == [first] and len(w.v.resting) == 2 and "0xmy_limit" in w.v.resting


@pytest.mark.parametrize("close", [
    lambda: ts.close_position(UID, "BTC", network=NET), lambda: ts.close_all_positions(UID, NET)])
def test_closing_the_position_clears_its_stop(w, close):
    w.v.pos = 0.1
    w.arm()
    w.arm(net="testnet")
    assert close()["success"] is True
    assert [r["network"] for r in w.active()] == ["testnet"]


def test_a_partial_or_failed_close_keeps_the_stop(w):
    w.v.pos = 0.3
    w.arm()
    assert ts.close_position(UID, "BTC", size=0.1, network=NET)["success"] is True
    assert len(w.active()) == 1
    w.v.unread = True
    assert ts.close_position(UID, "BTC", network=NET)["success"] is False
    assert len(w.active()) == 1


def test_a_stop_that_flattened_the_position_cancels_its_take_profit(w):
    w.v.pos = 0.1
    ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=65_000.0, sl_price=59_000.0)
    w.v.resting["0xmy_limit"] = None
    w.mark(58_900.0)
    w.scan()
    assert w.v.pos == 0 and list(w.v.resting) == ["0xmy_limit"]


def test_a_rule_moved_while_the_scan_works_is_not_brought_back(w, monkeypatch):
    w.v.pos = 0.1
    w.arm()
    real = ts.open_size_on_side

    def _moved(*a, **k):
        sl.clear_stop_loss_rules(UID, NET, "BTC", reason="replaced")
        return real(*a, **k)

    monkeypatch.setattr(ts, "open_size_on_side", _moved)
    w.mark(58_900.0)
    w.scan()
    assert w.v.orders == [] and w.active() == []


@pytest.mark.parametrize("price", [float("nan"), float("inf"), 0, "x"])
def test_an_unusable_stop_price_is_refused(w, price):
    assert sl.register_stop_loss_rule(UID, NET, "BTC-PERP", "LONG", price, 0.1)["success"] is False


def test_a_stop_message_shows_the_price_of_a_cheap_market(w):
    w.v.pos = 0.1
    w.arm(stop=0.003712)
    w.mark(0.0037)
    text = w.scan()[0]["text"]
    assert "$0.003712" in text and "$0.0037" in text and "$0.00 " not in text


# -- a strategy run on the same market -----------------------------------------------
@pytest.fixture
def beside(w, monkeypatch):
    """``beside(run, user)``: a live run and the user hold these on one netted account."""
    fills, own = [], [0.0]
    w.ledger_down, w.unrecorded, w.fills = False, False, fills

    def _fill(base, source="manual", close=False, ago=0.0):
        fills.append({"order_digest": f"0xf{len(fills)}", "source": source, "reduce_only": close, "synced": True,
                      "close_row": False, "side": "long" if base > 0 else "short", "base": abs(base), "price": 60_000.0,
                      "at": datetime.now(timezone.utc) - timedelta(seconds=ago)})

    def _load(*_a):
        if w.ledger_down:
            raise RuntimeError("database is down")
        return list(fills)

    def _record(_uid, _pid, size, _open, close_side, *_a, **_k):
        if not w.unrecorded:
            _fill(size if close_side == "long" else -size, close=True)

    def _trade(base):                                  # a fill of the run's own
        w.v.pos, own[0] = round(w.v.pos + base, 10), own[0] + base

    def _set(run, user, **others):
        w.run = {"id": 5, "product_id": BTC, "strategy": "mid", "started_at": "2026-01-01T00:00:00+00:00"}
        own[0], w.v.pos = run, round(run + user + sum(others.values()), 10)
        _fill(user, ago=60)
        for source, base in others.items():
            _fill(base, source, ago=60)

    monkeypatch.setattr(ls, "_load_foreign_fills", _load)
    monkeypatch.setattr(ls, "_load_own_base", lambda *_a: own[0])
    monkeypatch.setattr(ts, "_record_close_in_db", _record)
    w.fill, w.run_trades = _fill, _trade
    w.user_holds = lambda: sum(f["base"] if f["side"] == "long" else -f["base"] for f in fills if f["source"] == "manual")
    return _set


@pytest.mark.parametrize("side,sign,mark", [("LONG", 1, 58_900.0), ("SHORT", -1, 59_100.0)])
@pytest.mark.parametrize("user,sold", [(0.1, 0.0), (0.15, 0.05)])
def test_a_stop_outlives_the_opposite_run_that_hides_its_position(w, beside, side, sign, mark, user, sold):
    beside(-0.1 * sign, user * sign)
    w.arm(side, size=user)
    w.mark(mark)
    note = w.scan()[0]["text"]
    assert f"Closed: {sold:g}. Not closed yet: 0.1." in note and "opposite side" in note
    assert w.v.pos == 0 and w.active()[0]["size"] == pytest.approx(0.1)
    for _ in range(3):
        w.now += 20
        assert w.scan() == []                          # said once
    w.run_trades(0.04 * sign)                          # the run covers part of its side
    w.now += 20
    assert "Closed: 0.04. Not closed yet: 0.06." in w.scan()[0]["text"]
    w.run_trades(0.5 * sign)
    w.now += 20
    assert "executed" in w.scan()[0]["text"]
    assert w.active() == [] and w.user_holds() == pytest.approx(0) and w.v.pos == pytest.approx(0.44 * sign)


def test_the_stop_never_sells_the_runs_part(w, beside):
    beside(0.1, 0.1)
    w.arm(size=0.2)                                    # set from the account's whole position
    w.mark(58_900.0)
    assert "executed" in w.scan()[0]["text"]
    assert w.v.orders == [(0.1, "sell")] and w.v.pos == 0.1 and w.active() == []


@pytest.mark.parametrize("ratio", [0.5, 1, 2])
def test_closing_the_users_part_by_hand_ends_its_stop(w, beside, ratio):
    beside(0.1, 0.1 * ratio)
    w.arm(size=0.1 * ratio)
    w.arm("SHORT", stop=70_000.0)
    assert ts.close_position(UID, "BTC", size=0.1 * ratio, network=NET)["success"] is True
    assert [r["side"] for r in w.active()] == ["SHORT"]


def test_closing_some_of_the_users_part_by_hand_keeps_its_stop_for_the_rest(w, beside):
    beside(0.1, 0.1)
    w.arm()
    ts.close_position(UID, "BTC", size=0.04, network=NET)
    assert len(w.active()) == 1
    w.mark(58_900.0)
    assert "executed" in w.scan()[0]["text"]
    assert w.v.orders[-1] == (0.06, "sell") and w.v.pos == 0.1 and w.active() == []


def test_a_stop_whose_position_ended_unnoticed_is_removed_even_if_a_newer_one_is_open(w, beside):
    beside(0.1, 0.1)
    w.arm()
    w.fill(-0.1, close=True, ago=-1)                   # a take profit
    w.fill(0.1, ago=-2)
    w.mark(58_900.0)
    assert "Nothing was traded" in w.scan()[0]["text"]
    assert w.v.orders == [] and w.active() == []


def test_copied_and_desk_positions_are_not_the_users_part(w, beside):
    beside(0.1, 0.1, copy=0.2, desk=0.3)
    w.arm(size=0.7)
    w.mark(58_900.0)
    w.scan()
    assert w.v.orders == [(0.1, "sell")] and w.active() == []


def test_an_unreadable_ledger_sells_nothing_and_keeps_reminding(w, beside):
    beside(0.1, 0.1)
    w.arm()
    w.ledger_down = True
    w.mark(58_900.0)
    told = 0
    for _ in range(40):                                # ten minutes
        told += len(w.scan())
        w.now += 16
    assert told >= 2 and w.v.orders == [] and len(w.active()) == 1
    w.ledger_down = False
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0.1


def test_a_part_that_is_not_recorded_yet_is_waited_for_and_then_reported_once(w, beside):
    beside(0.1, 0.1)
    w.arm()
    hidden = [w.fills.pop()]
    w.mark(58_900.0)
    assert w.scan() == [] and len(w.active()) == 1
    for _ in range(8):
        w.now += 16
        hidden += [n["text"] for n in w.scan()]
    assert len(hidden) == 2 and "Close your part by hand, or stop the strategy" in hidden[1]
    assert w.v.orders == []
    w.fills.append(hidden[0])
    w.now += 16
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0.1


@pytest.mark.parametrize("recorded,other_lot", [(True, 0.0), (False, 0.0), (True, 0.2), (False, 0.2)])
def test_a_lost_close_is_not_repeated_out_of_what_is_left(w, beside, recorded, other_lot):
    beside(0.1, 0.1 + other_lot)
    w.arm()
    w.v.lost = True
    real, w.v.get_all_positions = w.v.get_all_positions, lambda refresh=False: [
        {"product_id": BTC, "signed_amount": 0.2 + other_lot}]     # the fill shows late
    w.mark(58_900.0)
    w.scan()
    w.v.get_all_positions, w.v.lost = real, False
    w.run_trades(0.1)                                  # hides the drop in the net
    for step in (30, 40, 20):
        w.now += step
        w.scan()
    assert w.v.orders == [(0.1, "sell")] and len(w.active()) == 1
    if recorded:
        w.fill(-0.1, close=True)                       # the venue's fill reaches our tables
    w.now += 40
    assert "executed" in w.scan()[0]["text"]
    assert w.v.orders == [(0.1, "sell")] and w.v.pos == pytest.approx(0.2 + other_lot) and w.active() == []


def test_a_lost_close_that_never_arrived_is_not_taken_for_the_runs_own_sale(w, beside):
    beside(0.1, 0.1)
    w.arm()
    w.v.lost, w.v.fill = True, 0.0
    w.mark(58_900.0)
    w.scan()
    w.v.lost, w.v.fill = False, 1.0
    w.run_trades(-0.1)                                 # looks as if the stop had filled
    w.now += 70
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0 and w.active() == []


def test_an_unrecorded_sale_of_the_run_is_not_taken_for_the_lost_close(w, beside):
    beside(0.1, 0.1)
    w.arm()
    w.v.lost, w.v.fill = True, 0.0
    w.mark(58_900.0)
    w.scan()
    w.v.lost, w.v.fill = False, 1.0
    w.v.pos = 0.1                                      # the run sold; its fill is not on record yet
    w.now += 200
    w.scan()
    assert len(w.active()) == 1 and len(w.v.orders) == 1
    w.v.pos = 0.2
    w.run_trades(-0.1)                                 # now it is
    w.now += 20
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0 and w.active() == []


def test_a_lost_close_is_settled_after_the_run_ended_too(w, beside, monkeypatch):
    from src.nadobro.models import database

    beside(0.1, 0.1)
    run = w.run
    monkeypatch.setattr(database, "get_strategy_session_by_id", lambda sid, **_k: run if sid == 5 else None)
    w.arm()
    w.v.lost, w.v.fill = True, 0.0
    w.mark(58_900.0)
    w.scan()
    w.v.lost, w.v.fill, w.run = False, 1.0, None
    w.run_trades(-0.1)                                 # its Stop sold its own part
    w.now += 70
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0 and w.active() == []


def test_a_stop_waits_while_it_cannot_tell_whether_a_run_is_live(w, monkeypatch):
    w.v.pos = 0.1
    w.arm()
    monkeypatch.setattr(ls, "run_on_market", lambda *a: 1 / 0, raising=False)
    w.mark(58_900.0)
    assert "failed" in w.scan()[0]["text"] and w.v.orders == [] and len(w.active()) == 1


def test_a_stop_below_the_minimum_order_never_grows_into_the_runs_part(w, beside):
    beside(0.1, 0.001)
    w.v.min_usd = 100.0
    w.arm(size=0.001)
    w.mark(58_800.0)
    assert "minimum order" in w.scan()[0]["text"]
    assert w.v.orders == [] and len(w.active()) == 1
    w.run_trades(-0.1)                                 # the run is out: the whole net is the user's
    w.now += 20
    assert "executed" in w.scan()[0]["text"] and w.v.pos == 0


def test_flattening_the_account_keeps_the_stop_of_a_hidden_part(w, beside):
    beside(-0.1, 0.15)
    w.arm(size=0.15)
    assert ts.close_position(UID, "BTC", network=NET)["success"] is True and w.v.pos == 0
    assert len(w.active()) == 1 and w.user_holds() == pytest.approx(0.1)


@pytest.mark.parametrize("run,user,side,stop", [
    (0.1, 0.05, "LONG", 59_000.0), (-0.1, 0.05, "LONG", 59_000.0), (-0.05, 0.05, "LONG", 59_000.0),
    (0.1, -0.05, "SHORT", 61_000.0),
])
def test_a_stop_set_beside_a_run_has_the_users_size_and_side(w, beside, run, user, side, stop):
    """ownership-P7: it took both from the account's net, which the run is part of."""
    beside(run, user)
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=stop)
    assert res["success"] is True, res
    assert [(r["side"], r["size"]) for r in w.active()] == [(side, pytest.approx(0.05))]


def test_a_take_profit_set_beside_a_run_covers_the_users_part_only(w, beside, monkeypatch):
    beside(0.1, 0.05)
    sizes, place = [], w.v.place_limit_order
    monkeypatch.setattr(w.v, "place_limit_order", lambda pid, size, *a, **k: sizes.append(size) or place(pid, size, *a, **k))
    assert ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=65_000.0)["success"] is True
    assert sizes == [pytest.approx(0.05)]


def test_a_runs_own_position_cannot_be_given_a_stop_by_hand(w, beside):
    beside(0.1, 0.0)
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=65_000.0, sl_price=59_000.0)
    assert res["success"] is False and "its own stop-loss" in res["error"]
    assert w.active() == [] and w.v.resting == {}


def test_a_stop_is_not_guessed_when_the_owners_cannot_be_read(w, beside):
    beside(0.1, 0.05)
    w.ledger_down = True
    res = ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=59_000.0)
    assert res["success"] is False and "retry" in res["error"] and w.active() == []
