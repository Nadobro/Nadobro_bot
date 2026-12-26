"""What ``create_alert`` refuses, against the real alerts tables of a local Postgres.

The duplicate and the limit are counted from rows, per user and per network: only a real
table shows that an alert of the other network, of another user or a removed one is not
counted. Skipped without a database (see CLAUDE.md for the local one).
"""
from __future__ import annotations

import os

import pytest

from src.nadobro.notify import alert_service as al
from src.nadobro.notify.alert_service import Now

UID, OTHER = 990_101, 990_102
PRODUCTS = {"BTC": 2, "ETH": 4}


def _db_reachable() -> bool:
    if not os.environ.get("DATABASE_URL"):
        return False
    try:
        import psycopg2

        psycopg2.connect(os.environ["DATABASE_URL"]).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")


@pytest.fixture(autouse=True)
def tables(monkeypatch):
    from src.nadobro.db import execute, init_db

    def clean():
        for network in ("mainnet", "testnet"):
            execute(f"DELETE FROM alerts_{network} WHERE user_id IN (%s, %s)", (UID, OTHER))

    init_db()
    clean()
    # The market list is Nado's: nothing here asks it.
    monkeypatch.setattr(al, "get_product_id", lambda name, network=None: PRODUCTS.get(str(name).upper()))
    monkeypatch.setattr(al, "get_product_name", lambda pid, network=None: {2: "BTC-PERP", 4: "ETH-PERP"}[pid])
    monkeypatch.setattr(al, "_network_of", lambda _uid: "mainnet")
    monkeypatch.setattr(al, "_vault_deposit_watch_rows", lambda *_a: [])
    monkeypatch.setattr(al, "_outbox", {})
    yield
    clean()


AT = Now(price=100_000.0, funding=0.03, pnl=12.4, position=True)


def create(kind="above", value=120_000.0, coin="BTC", uid=UID, network="mainnet", now=AT):
    return al.create_alert(uid, coin, kind, value, network=network, now=now)


def listed(uid=UID, network="mainnet"):
    return [(a["product"], a["condition"], a["target"]) for a in al.get_user_alerts(uid, network)]


def test_an_alert_is_saved_on_the_network_it_was_asked_for():
    done = create(network="testnet")
    assert done["success"] and done["network"] == "testnet" and done["current"] == 100_000.0
    assert done["product"] == "BTC-PERP" and done["condition"] == "above" and done["target"] == 120_000.0
    assert listed(network="testnet") == [("BTC-PERP", "above", 120_000.0)] and listed() == []


@pytest.mark.parametrize("kind, value, passed", [
    ("above", 100_000.0, True), ("above", 99_999.0, True), ("above", 100_000.01, False),
    ("below", 100_000.0, True), ("below", 110_000.0, True), ("below", 99_999.99, False),
    ("funding_above", 0.03, True), ("funding_above", 0.031, False), ("funding_below", 0.05, True),
    ("funding_below", -0.01, False), ("pnl_above", 12.4, True), ("pnl_above", 50.0, False),
    ("pnl_below", 20.0, True), ("pnl_below", -50.0, False),
])
def test_a_level_the_market_has_already_passed_is_refused(kind, value, passed):
    done = create(kind, value)
    assert done["success"] is not passed
    if passed:
        assert done["refused"] == al.PASSED and done["current"] == AT.of(kind) and listed() == []
    else:
        assert listed() == [("BTC-PERP", kind, value)]


@pytest.mark.parametrize("kind", ["above", "below", "funding_above", "funding_below", "pnl_above", "pnl_below"])
def test_what_is_not_known_refuses_nothing(kind):
    assert create(kind, 1.0, now=Now())["success"]


def test_the_same_alert_is_refused_and_names_the_one_that_exists():
    first = create()
    again = create(value=120_000.0000000001)
    assert again["refused"] == al.DUPLICATE and again["alert_id"] == first["alert_id"] and len(listed()) == 1


def test_another_level_side_coin_user_or_network_is_another_alert():
    create()
    for other in (dict(value=120_001.0), dict(kind="below", value=90_000.0), dict(coin="ETH"), dict(uid=OTHER),
                  dict(network="testnet")):
        assert create(**other)["success"], other
    assert len(listed()) == 4 and len(listed(OTHER)) == 1 and len(listed(network="testnet")) == 1


def test_the_list_reads_real_rows():
    create(value=120_000.0)
    create("funding_below", -0.01, coin="ETH")
    rows = al.get_user_alerts(UID, "mainnet")
    assert {(r["product"], r["condition"], r["target"], r["kind"], r["network"]) for r in rows} == {
        ("BTC-PERP", "above", 120_000.0, "price", "mainnet"), ("ETH-PERP", "funding_below", -0.01, "price", "mainnet")}
    assert all(isinstance(r["id"], int) and len(r["created_at"]) == 19 for r in rows)


def test_a_removed_alert_can_be_set_again():
    first = create()
    assert al.delete_alert(UID, first["alert_id"], network="mainnet")["success"]
    assert listed() == [] and create()["success"]


def test_twenty_alerts_are_the_most_for_one_user_on_one_network():
    assert al.MOST == 20
    for n in range(20):
        assert create(value=120_000.0 + n)["success"]
    full = create(value=130_000.0)
    assert full["refused"] == al.LIMIT and len(listed()) == 20
    assert create(value=130_000.0, network="testnet")["success"]
    assert create(value=130_000.0, uid=OTHER)["success"]
    al.delete_alert(UID, al.get_user_alerts(UID, "mainnet")[0]["id"], network="mainnet")
    assert create(value=130_000.0)["success"]


def test_a_duplicate_is_named_before_the_limit():
    for n in range(20):
        create(value=120_000.0 + n)
    assert create(value=120_000.0)["refused"] == al.DUPLICATE


@pytest.mark.parametrize("kind", ["pnl_above", "pnl_below"])
def test_a_pnl_alert_needs_an_open_position(kind):
    none = create(kind, 50.0 if kind == "pnl_above" else -50.0, now=Now(position=False))
    assert none["refused"] == al.NO_POSITION and "BTC" in none["error"] and listed() == []
    # Not read is not "none": the alert is set, and the scan judges it once positions are read.
    assert create(kind, 50.0 if kind == "pnl_above" else -50.0, now=Now(position=None))["success"]
    assert create("above", 120_000.0, now=Now(price=1.0, position=False))["success"]


def test_an_unknown_coin_or_kind_is_refused():
    assert create(coin="NOPE")["refused"] == al.UNKNOWN_COIN
    assert create(kind="sideways")["refused"] == al.UNKNOWN_KIND and listed() == []


def test_a_database_error_is_answered_and_not_raised(monkeypatch):
    def down(*_a, **_k):
        raise RuntimeError("pool exhausted")

    monkeypatch.setattr(al, "insert_alert", down)
    assert create()["refused"] == al.NOT_SAVED
    monkeypatch.setattr(al, "get_alerts_by_user", down)
    assert create()["refused"] == al.NOT_SAVED


def test_an_alert_is_removed_only_on_the_network_that_is_named():
    main, test = create(), create(network="testnet")
    assert main["alert_id"] and test["alert_id"]
    assert al.delete_alert(UID, test["alert_id"], network="testnet")["success"]
    assert listed() == [("BTC-PERP", "above", 120_000.0)] and listed(network="testnet") == []
    assert not al.delete_alert(OTHER, main["alert_id"], network="mainnet")["success"] and len(listed()) == 1


def test_the_position_is_read_when_the_caller_did_not(monkeypatch):
    asked = []

    def read(uid, network, coin, what):
        asked.append((uid, network, coin, tuple(what)))
        return Now(position=False)

    monkeypatch.setattr(al, "read_now", read)
    assert al.create_alert(UID, "BTC", "pnl_above", 50.0, network="testnet")["refused"] == al.NO_POSITION
    assert asked == [(UID, "testnet", "BTC", ("pnl",))]


# ── what is read for an alert (no database) ─────────────────────

class _Client:
    def __init__(self, positions=(), price=100_000.0, rate=0.0003):
        self.positions, self.price, self.rate = positions, price, rate

    def get_market_price(self, _pid):
        if isinstance(self.price, Exception):
            raise self.price
        return {"mid": self.price}

    def get_funding_rate(self, _pid):
        return {"funding_rate": self.rate}

    def get_all_positions(self):
        if isinstance(self.positions, Exception):
            raise self.positions
        return list(self.positions)


def _reads(monkeypatch, client):
    monkeypatch.setattr("src.nadobro.users.user_service.get_user_readonly_client", lambda _u, network=None: client)
    monkeypatch.setattr(al, "_public_client", lambda _n: _Client())
    return al.read_now(UID, "mainnet", "BTC", ("price", "funding", "pnl"))


def test_the_figures_of_a_coin_are_read_in_the_units_of_an_alert(monkeypatch):
    held = [{"product_name": "BTC-PERP", "amount": 0.01, "unrealized_pnl": 30.0},
            {"product_name": "BTC-PERP", "amount": 0.02, "unrealized_pnl": -5.5},
            {"product_name": "ETH-PERP", "amount": 1.0, "unrealized_pnl": 99.0}]
    now = _reads(monkeypatch, _Client(held))
    assert now.price == 100_000.0 and now.funding == pytest.approx(0.03) and now.pnl == 24.5 and now.position is True


def test_no_position_no_account_and_an_unread_account_are_three_things(monkeypatch):
    assert _reads(monkeypatch, _Client([])).position is False
    nobody = _reads(monkeypatch, None)
    assert nobody.position is False and nobody.price == 100_000.0       # the price needs no account
    unread = _reads(monkeypatch, _Client(RuntimeError("positions unavailable")))
    assert unread.position is None and unread.pnl is None and unread.price == 100_000.0


def test_a_read_that_fails_leaves_the_figure_unknown_and_raises_nothing(monkeypatch):
    now = _reads(monkeypatch, _Client([], price=RuntimeError("down")))
    assert now.price is None and now.funding is None and now.position is False
    assert _reads(monkeypatch, _Client([], price=0.0)).price is None
    assert al.read_now(UID, "mainnet", "NOPE") == Now()
