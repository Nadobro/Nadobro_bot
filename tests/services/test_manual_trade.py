"""What the trade screens read, and the parts of the order they rely on."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.models import database as db  # noqa: E402
from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan  # noqa: E402
from src.nadobro.trading import desk_store  # noqa: E402
from src.nadobro.trading import live_session, manual_trade as mt, order_intents as oi  # noqa: E402
from src.nadobro.trading import stop_loss_service as sl, trade_service as ts  # noqa: E402
from src.nadobro.venue import nado_sync  # noqa: E402
from src.nadobro.venue.nado_client import NadoClient  # noqa: E402
from tests.services import test_orders_close_paths as closing, test_orders_open_paths as opening  # noqa: E402
from tests.services.test_orders_close_paths import BTC, wire as close_wire  # noqa: E402,F401
from tests.services.test_orders_open_paths import wire as open_wire  # noqa: E402,F401

UID, NET = 1, "mainnet"
MARKET = mt.Rules(BTC, "BTC", 0.0001, 1.0, 100.0)


# ── figures ─────────────────────────────────────────────────────
def test_a_size_is_cut_to_whole_steps_and_never_grown():
    assert mt.whole_steps(0.00169, 0.0001) == D("0.0016")
    assert mt.whole_steps(0.3, 0.1) == D("0.3"), "0.3 is three steps, not two"
    assert mt.whole_steps(1, None) is None and mt.whole_steps(None, 0.1) is None


@pytest.mark.parametrize("price, tick, sent", [
    (60123.456, 1.0, "60123"), (60123.456, 0.1, "60123.5"), (60123.456, 0.001, "60123.46"), (2000.127, 0.01, "2000.13"),
    (0.0215678, 0.0000001, "0.021568"), (3.14159, 0.05, "3.15"), (0, 0.01, "0"),
])
def test_the_price_shown_is_the_price_sent(price, tick, sent):
    assert mt.on_tick(price, tick) == D(sent)


def test_the_worst_price_is_never_past_the_slippage():
    assert mt.worst_price(60_000.7, True, 1, 1.0) == 60_600 and mt.worst_price(60_000.7, False, 1, 1.0) == 59_401
    assert mt.worst_price(None, True, 1, 1.0) is None and mt.worst_price(1, True, 1, None) is None


@pytest.mark.parametrize("long, stop, price", [(True, True, 57_600), (True, False, 62_400), (False, True, 62_400), (False, False, 57_600)])
def test_a_percent_is_a_share_of_the_margin(long, stop, price):
    assert mt.exit_price(60_000, long, stop, percent=20, leverage=5, price_step=1.0) == price
    assert mt.exit_price(60_000, long, stop, dollars=24, size=0.01, price_step=1.0) == price
    # 0.01 BTC at 5x is $120 of margin, and 20% of that is $24.
    assert abs(mt.result_at(price, 60_000, 0.01 if long else -0.01, long, 0)) == 24


def test_a_result_counts_the_fees_of_both_sides():
    assert mt.result_at(110, 100, 2, True, 0.001) == D("20") - D("0.42")
    assert mt.result_at(110, None, 2, True, 0.001) is None and mt.exit_price(None, True, True, percent=5, leverage=2) is None


def test_a_stop_that_would_need_a_price_below_zero_does_not_exist():
    assert mt.exit_price(100, True, True, percent=200, leverage=1, price_step=0.01) is None


# ── the account ─────────────────────────────────────────────────
@pytest.fixture
def client(monkeypatch):
    c = SimpleNamespace(
        rows=[], orders={None: []}, children=[], saldo={"exists": True, "balances": {"0": 250.0, 1: 0.5}},
        get_market_price=lambda _p: {"bid": 99, "ask": 101, "mid": 100})
    c.get_all_positions = lambda refresh=False: c.rows() if callable(c.rows) else c.rows
    c.get_balance = lambda force=False: c.saldo
    c.get_open_orders = lambda _pid, refresh=False, sender=None: c.orders[sender]
    c._isolated_subaccounts = lambda: c.children
    monkeypatch.setattr(mt, "get_user_readonly_client", lambda *_a, **_k: c)
    monkeypatch.setattr(mt, "get_user_nado_client", lambda *_a, **_k: c)
    return c


def _denied():
    raise RuntimeError("denied")


def test_an_account_without_a_deposit_is_empty_and_an_unread_one_is_unknown(client):
    assert mt.balance(UID, NET) == {0: 250.0, 1: 0.5}
    client.saldo = {"exists": False}
    assert mt.balance(UID, NET) == {}
    client.saldo = None
    assert mt.balance(UID, NET) is None


def test_the_position_is_the_net_of_the_account(client):
    assert mt.position(UID, NET, BTC) is None
    client.rows = [{"product_id": BTC, "signed_amount": -0.5, "amount": 0.5, "entry_price": 100, "liquidation_price": 140},
                   {"product_id": 4, "signed_amount": 9, "amount": 9, "entry_price": 1}]
    p = mt.position(UID, NET, BTC, fresh=True)
    assert (p.size, p.entry, p.liquidation, p.long) == (-0.5, 100.0, 140.0, False)
    client.rows = _denied
    with pytest.raises(RuntimeError):
        mt.position(UID, NET, BTC)


def test_a_price_of_zero_is_not_a_price(client):
    assert mt.market_price(UID, NET, BTC)["mid"] == 100
    client.get_market_price = lambda _p: {"bid": 0, "ask": 0, "mid": 0}
    assert mt.market_price(UID, NET, BTC) is None


@pytest.fixture
def rules(monkeypatch):
    kept = [{"product": "BTC-PERP", "side": "LONG", "stop_price": 90}, {"product": "BTC", "side": "LONG", "stop_price": 95},
            {"product": "BTC", "side": "SHORT", "stop_price": 120}, {"product": "ETH", "side": "LONG", "stop_price": 99}]
    monkeypatch.setattr(sl, "list_active_stop_loss_rules", lambda *_a: kept)
    monkeypatch.setattr(oi, "take_profit_digests", lambda _n, digests: {d for d in digests if d.startswith("0xtp")})
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: [])
    return kept


def _desk(done=True, **plan):
    exits = ExitPlan(**{k: plan.pop(k) for k in list(plan) if k.startswith(("sl_", "tp_", "trailing"))})
    return {"state": {"entry_done": done}, "plan": ExecutionPlan(
        **{"market": "perp", "product": "BTC", "side": "buy", "exits": exits, **plan})}


@pytest.mark.parametrize("record, stop, profit", [
    (_desk(sl_price=93.0), 93.0, "off"), (_desk(sl_pct=5.0, tp_price=130.0), None, 130.0), (_desk(trailing_pct=2.0), None, "off"),
    (_desk(tp_pct=3.0), "off", None), (_desk(done=False, sl_price=93.0), "off", "off"), (_desk(side="sell", sl_price=93.0), "off", "off"),
    (_desk(product="ETH", sl_price=93.0), "off", "off"), (_desk(market="spot", sl_price=93.0), "off", "off")])
def test_a_stop_the_desk_watches_is_not_no_stop(client, rules, monkeypatch, record, stop, profit):
    rules.clear()
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: [record])
    assert mt.exits(UID, NET, MARKET, True) == (stop, profit)


def test_the_first_stop_counts_and_unread_desk_orders_are_unknown(client, rules, monkeypatch):
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: [_desk(sl_price=97.0)])
    assert mt.exits(UID, NET, MARKET, True) == (97.0, "off")
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: _denied())
    assert mt.exits(UID, NET, MARKET, True) == (95.0, None)


def test_the_exits_are_the_first_that_fire_on_this_side(client, rules):
    client.orders = {None: [{"digest": "0xTP1", "price": 130}, {"digest": "0xmine", "price": 105}],
                     "0xchild": [{"digest": "0xtp2", "price": 125}]}
    client.children = [("0xchild", BTC), ("0xother", 4)]
    assert mt.exits(UID, NET, MARKET, True) == (95.0, 125.0)
    rules.clear()
    client.orders, client.children = {None: []}, []
    assert mt.exits(UID, NET, MARKET, True) == ("off", "off")


def test_exits_that_cannot_be_read_are_unknown_and_not_off(client, rules, monkeypatch):
    client.orders = {None: None}
    assert mt.exits(UID, NET, MARKET, True) == (95.0, None)
    monkeypatch.setattr(sl, "list_active_stop_loss_rules", lambda *_a: _denied())
    client.orders = {None: []}
    assert mt.exits(UID, NET, MARKET, True) == (None, "off")


def test_taking_an_exit_off_says_whether_it_worked(client, monkeypatch):
    cleared = []
    monkeypatch.setattr(sl, "clear_stop_loss_rules", lambda *a, **_k: cleared.append(a))
    monkeypatch.setattr(ts, "_cancel_bot_take_profits", lambda *_a, **_k: False)
    assert mt.remove_exit(UID, NET, MARKET, "sl") is True and cleared == [(UID, NET, "BTC")]
    assert mt.remove_exit(UID, NET, MARKET, "tp") is False
    monkeypatch.setattr(sl, "clear_stop_loss_rules", lambda *_a, **_k: _denied())
    assert mt.remove_exit(UID, NET, MARKET, "sl") is False


# ── who else trades there ───────────────────────────────────────
@pytest.fixture
def running(monkeypatch):
    s = SimpleNamespace(runs=[], mirrors=[], copied={})
    p = monkeypatch.setattr
    p(db, "get_running_strategy_sessions", lambda *_a: s.runs)
    p(db, "get_user_active_mirrors_v2", lambda *_a: s.mirrors)
    p(db, "get_open_copy_position_for_product", lambda mirror, pid: s.copied.get((mirror, pid)))
    p(live_session, "_session_product_ids_for_turnover", lambda run, *_a: run["pids"])
    return s


def test_a_bot_is_found_on_each_market_it_trades(running):
    assert mt.bot_on_market(UID, NET, BTC) is None
    running.runs = [{"strategy": "DN", "pids": {BTC, 1}}]
    assert mt.bot_on_market(UID, NET, 1) == mt.bot_on_market(UID, NET, BTC) == "dn" and mt.bot_on_market(UID, NET, 4) is None
    running.mirrors, running.copied = [{"id": 7}], {(7, 4): {"size": 1}}
    assert mt.bot_on_market(UID, NET, 4) == "copy"


def test_unread_bots_are_not_no_bots(running, monkeypatch):
    monkeypatch.setattr(db, "get_running_strategy_sessions", lambda *_a: _denied())
    with pytest.raises(RuntimeError):
        mt.bot_on_market(UID, NET, BTC)


# ── what came of it ─────────────────────────────────────────────
def test_only_the_record_of_this_close_is_shown(client, monkeypatch):
    now, stored = datetime.now(timezone.utc), []
    row = {"id": 5, "product_id": BTC, "is_long": True, "update_ts": now}
    book = [{**row, "id": 1, "update_ts": now - timedelta(hours=1)}, {**row, "id": 2, "is_long": False}, {**row, "id": 3, "product_id": 4}]
    monkeypatch.setattr(nado_sync, "_fetch_venue_positions", lambda *_a: ["newest"])
    monkeypatch.setattr(db, "upsert_venue_positions", lambda *a: stored.append(a))
    monkeypatch.setattr(db, "get_venue_positions", lambda *_a, **_k: book)
    since = now - timedelta(minutes=1)
    assert mt.closed_window(UID, NET, BTC, True, since) is None and stored == [(UID, NET, ["newest"])]
    book.append(row)
    assert mt.closed_window(UID, NET, BTC, True, since)["id"] == 5


@pytest.fixture
def order(client, monkeypatch):
    row = {"id": 9, "user_id": UID, "product_id": BTC, "order_type": "market", "status": "pending", "order_digest": "0xA",
           "created_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()}
    monkeypatch.setattr(db, "get_trade_by_id", lambda *_a, **_k: row)
    monkeypatch.setattr(ts, "_resolve_fill_data", lambda *_a: row.get("nado"))
    monkeypatch.setattr(mt, "markets", lambda *_a: ["BTC"])
    monkeypatch.setattr(mt, "get_product_id", lambda *_a, **_k: BTC)
    return row


HOLDS = [{"product_id": BTC, "signed_amount": 1.0}]


@pytest.mark.parametrize("change, held, outcome", [
    ({"fill_size": 1}, [], "filled"), ({"nado": {"fill_size": 1, "fill_price": 5}}, [], "filled"),
    ({"status": "failed"}, HOLDS, "failed"), ({"user_id": 2}, [], "unknown"),
    ({}, [], "failed"), ({}, HOLDS, "unknown"), ({}, _denied, "unknown"),
    ({"created_at": datetime.now(timezone.utc).isoformat()}, [], "unknown"),
    ({"order_type": "limit", "order_digest": "0xREST"}, [], "waits"), ({"order_type": "limit"}, [], "unknown"),
])
def test_what_came_of_an_order_without_an_answer(order, client, change, held, outcome):
    if change.get("created_at"):
        change = {**change, "created_at": datetime.now(timezone.utc).isoformat()}
    order.update(change)
    client.rows, client.orders = held, {None: [{"digest": "0xrest"}]}
    assert mt.order_outcome(UID, NET, 9)[0] == outcome


def test_an_order_that_closed_the_position_did_not_fail(order, client):
    client.rows = []
    assert mt.order_outcome(UID, NET, 9, reduces=True)[0] == "unknown", "flat is what it was sent for"


def test_the_order_just_sent_is_found_by_what_was_asked(monkeypatch):
    now = datetime.now(timezone.utc)
    row = {"id": 7, "product_id": BTC, "size": 0.5, "side": "long", "created_at": now.isoformat()}
    book = [{**row, "id": 1, "side": "short"}, {**row, "id": 2, "size": 0.4},
            {**row, "id": 3, "created_at": (now - timedelta(hours=1)).isoformat()}]
    monkeypatch.setattr(db, "get_trades_by_user", lambda *_a, **_k: book)
    assert mt.last_order(UID, NET, BTC, True, 0.5) is None
    book.append(row)
    assert mt.last_order(UID, NET, BTC, True, 0.5) == 7


def test_an_order_filled_when_the_position_moved_by_exactly_that():
    assert mt.bought(1.0, mt.Position(1.5, None), 0.5) and mt.bought(0.5, None, -0.5)
    assert not mt.bought(1.0, mt.Position(1.4, None), 0.5) and not mt.bought(0, None, 0.5)


# ── the order ───────────────────────────────────────────────────
def test_the_worst_price_goes_out_as_the_limit(open_wire):  # noqa: F811
    w = open_wire(opening.Venue())
    assert opening._market(limit_price=60_600.0)["success"] is True
    spot = ts.execute_spot_market_order(UID, "BTC", 0.01, True, network=NET, spot_product_id=1, limit_price=60_500.0)
    assert spot["success"] is True and spot["trade_id"], "without it a fill not on record yet cannot be checked"
    assert [o.limit_price for o in w.v.market] == [60_600.0, 60_500.0]
    opening._market()
    assert not hasattr(w.v.market[-1], "limit_price"), "bots keep their own slippage"


@pytest.mark.parametrize("limit, price", [(100.4, 100.4), (None, 102.0)])
def test_the_client_sends_that_price_and_not_the_market_plus_slippage(limit, price):
    sent = []
    fake = SimpleNamespace(get_market_price=lambda _p: {"bid": 99.0, "ask": 100.0, "mid": 99.5},
                           place_order=lambda _pid, _size, at, *_a, **_k: sent.append(at) or {"success": True})
    NadoClient.place_market_order(fake, BTC, 1.0, is_buy=True, slippage_pct=2.0, limit_price=limit)
    assert sent == [pytest.approx(price)]


def test_a_half_close_leaves_the_other_orders_and_the_stop(close_wire, monkeypatch):  # noqa: F811
    w = close_wire(closing.Venue({BTC: 2.0}))
    touched = []
    monkeypatch.setattr(ts, "_cancel_open_orders_for_product", lambda *_a, **_k: touched.append("orders") or (0, []))
    monkeypatch.setattr(sl, "clear_stop_loss_rules", lambda *_a, **_k: touched.append("stop"))
    res = ts.close_position(UID, "BTC", size=1.0, network=NET, cancel_open_orders=False, never_grow=True)
    assert res["success"] is True and w.v.pos[BTC] == 1.0 and w.v.orders == [(BTC, 1.0, True)] and touched == []


def test_a_close_that_could_not_be_checked_is_not_a_failure(close_wire):  # noqa: F811
    close_wire(closing.Venue({BTC: 1.0}, unread_after=1))
    assert ts.close_position(UID, "BTC", network=NET)["unconfirmed"] is True


def test_exits_are_set_on_the_network_of_the_screen(open_wire, monkeypatch):  # noqa: F811
    w, asked = open_wire(opening.Venue(pos=0.01)), []
    monkeypatch.setattr(ts, "get_user_nado_client", lambda _u, network=None: asked.append(network) or w.v)
    assert ts.apply_tp_sl_to_open_position(UID, "BTC", sl_price=57_000.0, network="testnet")["success"] is True
    assert set(asked) == {"testnet"} and w.rules[0]["network"] == "testnet"
