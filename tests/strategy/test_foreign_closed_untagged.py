"""sameproductcontention-1, second pass: the user's position on a running strategy's
product can be closed by an order the bot has no tag for (its own TP bracket used to
leave none, and one placed on the Nado site never has one). The sync then gives that
fill to the run by time window, so only the run's TAGGED fills say what the run holds."""
from __future__ import annotations

import os

import pytest

from src.nadobro.trading import live_session as ls

UID, NET, PID = 990777, "mainnet", 2

needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")


class _Venue:
    def __init__(self, pos):
        self.pos, self.closes = pos, []

    def get_all_positions(self, **_k):
        if abs(self.pos) < 1e-12:
            return []
        return [{"product_id": PID, "amount": abs(self.pos), "signed_amount": self.pos,
                 "price": 60000.0, "v_quote_balance": -60000.0 * self.pos}]

    def get_market_price(self, *_a, **_k):
        return {"mid": 60000.0}

    def get_open_orders(self, *_a, **_k):
        return []


@pytest.fixture
def book():
    """A running GRID session whose fills go through the real venue sync."""
    import json

    from src.nadobro.db import execute, execute_returning, query_one
    from src.nadobro.models.database import init_db
    from src.nadobro.utils.x18 import to_x18
    from src.nadobro.venue import nado_sync

    init_db()

    def _clean():
        execute("DELETE FROM trades_mainnet WHERE user_id = %s", (UID,))
        execute("DELETE FROM strategy_sessions WHERE user_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xclosed%%'", ())

    _clean()
    sid = execute_returning(
        "INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, status) "
        "VALUES (%s, 'grid', 2, 'BTC', 'mainnet', now() - interval '1 hour', 'running') RETURNING id", (UID,))["id"]

    class Book:
        session = property(lambda self: dict(query_one("SELECT * FROM strategy_sessions WHERE id = %s", (sid,))))
        id, seq = sid, 990777000

        def fill(self, name, base, price=60000.0, **tag):
            """One venue fill; no tag means the bot has no record of the order."""
            digest = f"0xclosed_{name}"
            if tag:
                execute("INSERT INTO order_intents (intent_id, status, value, order_digest) "
                        "VALUES (%s, 'filled', %s::jsonb, %s)", (f"t:{digest}", json.dumps(tag), digest))
            Book.seq += 1
            nado_sync._write_matches(UID, NET, [{
                "submission_idx": str(Book.seq), "product_id": PID, "product_name": "BTC-PERP", "digest": digest,
                "base_filled": str(to_x18(base)), "quote_filled": str(to_x18(-base * price)), "fee": "0",
                "isolated": False}])

        def run(self, base):
            self.fill("run", base, source="strategy", strategy_session_id=sid)

        def user(self, base):
            self.fill("user", base, source="manual")

    try:
        yield Book()
    finally:
        _clean()


def _stop(book, venue, monkeypatch):
    """What Stop does with the position: the run's own part, or the whole product."""
    from src.nadobro.strategy import strategy_lifecycle as sl
    from src.nadobro.trading import trade_service as ts

    monkeypatch.setattr(sl, "get_product_id", lambda *a, **k: PID)
    monkeypatch.setattr(ts, "get_user_nado_client", lambda *a, **k: venue)
    monkeypatch.setattr(sl, "cancel_resting_orders_for_user",
                        lambda *a, **k: {"success": True, "cancelled_orders": 0})

    def _close(_uid, _product, size=None, **_k):
        venue.closes.append(size)
        venue.pos -= size if venue.pos > 0 else -size
        return {"success": True}

    def _close_all(*_a, **_k):
        venue.closes.append("all")
        venue.pos = 0.0
        return {"success": True}

    monkeypatch.setattr(sl, "close_position", _close)
    monkeypatch.setattr(sl, "close_all_positions", _close_all)
    return sl.cleanup_strategy_positions(
        UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": book.id})


@needs_db
@pytest.mark.parametrize("run,user", [
    (0.005, 0.1),
    (0.1, 0.1),             # the size left is also the size of the user's position
    (-0.005, 0.1),
    (0.1, 0.005),
])
def test_a_position_closed_by_an_untagged_order_leaves_only_the_runs(book, monkeypatch, run, user):
    book.run(run)
    book.user(user)
    book.fill("site_tp", -user, 61000.0)
    venue = _Venue(run)
    snap = ls.get_live_session_snapshot(UID, NET, book.session, state={"notional_usd": 100.0}, client=venue)
    assert snap["foreign_size"] == 0 and snap["net_base"] == pytest.approx(run)
    # The run opened at 60000 and is marked there. The site close sits among its fills, so
    # they do not add up to its position: the result is the venue's, and is said to be read so.
    assert snap["session_pnl_net"] == pytest.approx(0.0, abs=1e-6) and snap["unrealized_estimated"]
    assert _stop(book, venue, monkeypatch)["success"] and venue.pos == 0.0


@needs_db
def test_the_users_position_is_still_left_open_while_it_exists(book, monkeypatch):
    book.run(0.005)
    book.user(0.1)
    venue = _Venue(0.105)
    snap = ls.get_live_session_snapshot(UID, NET, book.session, state={"notional_usd": 100.0}, client=venue)
    assert snap["foreign_size"] == pytest.approx(0.1)
    assert _stop(book, venue, monkeypatch)["success"]
    assert venue.closes == [pytest.approx(0.005)] and venue.pos == pytest.approx(0.1)


@needs_db
def test_the_runs_own_close_counts_once(book):
    """A close is recorded at once as a synthetic row; its first venue fill lands on
    that row and the rest are inserted beside it."""
    from src.nadobro.db import execute

    book.run(0.005)
    book.user(0.1)
    assert ls._load_own_base(book.id, UID, NET, PID) == pytest.approx(0.005)
    execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES "
            "('t:c', 'filled', %s::jsonb, '0xclosed_c')",
            ('{"source": "strategy", "strategy_session_id": %d}' % book.id,))
    execute("INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
            "fill_price, status, order_digest, source, filled_at, created_at) VALUES "
            "(%s, 2, 'BTC-PERP', 'MARKET_CLOSE', 'short', 0.005, 0.005, 60000, 60000, 'filled', '0xclosed_c', "
            "'manual', now(), now())", (UID,))
    assert ls._load_own_base(book.id, UID, NET, PID) == pytest.approx(0.0)
    book.fill("c", -0.002)
    book.fill("c", -0.003)
    assert ls._load_own_base(book.id, UID, NET, PID) == pytest.approx(0.0)
    # So a repeated stop finds nothing of the run's in what is left.
    assert ls.foreign_part(0.1, ls.foreign_ledger(UID, NET, book.session)) == pytest.approx(0.1)


@needs_db
def test_a_tagged_limit_close_reduces_the_users_position(book):
    """limit_close_position stores its side as BUY/SELL and rests under one digest
    that can fill in several matches."""
    from src.nadobro.db import execute

    book.run(0.005)
    book.user(-0.1)
    execute("INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, price, status, "
            "order_digest, source, created_at) VALUES (%s, 2, 'BTC-PERP', 'LIMIT_CLOSE', 'BUY', 0.06, 59000, "
            "'pending', '0xclosed_lc', 'manual', now())", (UID,))
    tag = {"source": "manual", "product_id": PID, "reduce_only": True}
    book.fill("lc", 0.02, 59000.0, **tag)
    book.fill("lc", 0.04, 59000.0)
    foreign, _entry, own = ls.foreign_ledger(UID, NET, book.session)
    assert (foreign, own) == (pytest.approx(-0.04), pytest.approx(0.005))


# -- a close through the bot, beside the user's own position -------------------------
def _close_by_hand(book, name, base, price=60000.0):
    """What close_position(source='manual') leaves (a synthetic row and a tag), then its fill."""
    from src.nadobro.db import execute

    digest, side = f"0xclosed_{name}", "long" if base > 0 else "short"
    execute("INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
            "fill_price, status, order_digest, source, filled_at, created_at) VALUES "
            "(%s, 2, 'BTC-PERP', 'MARKET_CLOSE', %s, %s, %s, %s, %s, 'filled', %s, 'manual', now(), now())",
            (UID, side, abs(base), abs(base), price, price, digest))
    book.fill(name, base, price, source="manual", product_id=PID)


def _owner(name):
    """The session each fill of an order is counted in (None: the user's own)."""
    from src.nadobro.db import query_all

    return [r["strategy_session_id"] if r["source"] != "manual" else None for r in query_all(
        "SELECT source, strategy_session_id FROM trades_mainnet WHERE order_digest = %s ORDER BY id",
        (f"0xclosed_{name}",))]


def _snapshot(book, venue, mark=60000.0):
    venue.get_market_price = lambda *_a, **_k: {"mid": mark}
    return ls.get_live_session_snapshot(UID, NET, book.session, state={"notional_usd": 100.0}, client=venue)


@needs_db
@pytest.mark.parametrize("run,user", [(0.1, 0.1), (0.1, 0.5), (-0.1, -0.1)])
def test_closing_your_own_position_never_gives_the_runs_to_you(book, monkeypatch, run, user):
    """The close is as large as the run's position, but the user holds enough to cover it."""
    book.run(run)
    book.user(user)
    _close_by_hand(book, "hand", -run)
    assert _owner("hand") == [None]
    venue = _Venue(user)                                   # run + user - run
    snap = _snapshot(book, venue, mark=57000.0)
    assert snap["net_base"] == pytest.approx(run) and snap["has_position"]
    assert snap["foreign_size"] == pytest.approx(user - run)
    assert snap["session_pnl_net"] == pytest.approx(-3000.0 * run)
    _stop(book, venue, monkeypatch)
    assert venue.pos == pytest.approx(user - run)


@needs_db
def test_a_close_the_users_own_position_cannot_explain_is_the_runs(book):
    book.run(0.1)
    book.user(0.005)
    _close_by_hand(book, "hand", -0.1, 59000.0)
    assert _owner("hand") == [book.id]
    snap = _snapshot(book, _Venue(0.005))
    assert snap["net_base"] == pytest.approx(0.0) and snap["session_pnl_net"] == pytest.approx(-100.0)


@needs_db
def test_a_position_opened_after_the_close_does_not_claim_it(book):
    """Both fills arrive in one sync, the later one first."""
    from src.nadobro.db import execute

    book.run(0.1)
    book.user(0.1)
    execute("UPDATE trades_mainnet SET filled_at = now() + interval '30 seconds' "
            "WHERE user_id = %s AND order_digest = '0xclosed_user'", (UID,))
    _close_by_hand(book, "hand", -0.1, 59000.0)
    assert _owner("hand") == [book.id]


TP = {"source": "manual", "product_id": PID, "reduce_only": True}


@needs_db
def test_a_take_profit_on_the_runs_position_counts_in_the_run(book):
    """A take profit rests and leaves no row until it fills. 0.01 bought at 60000 and
    sold at 58000 is -20 for the run; left manual, the stop loss never saw it."""
    book.run(0.01)
    book.fill("tp", -0.004, 58000.0, **TP)
    book.fill("tp", -0.006, 58000.0)
    assert _owner("tp") == [book.id, book.id]
    assert _snapshot(book, _Venue(0.0))["session_pnl_net"] == pytest.approx(-20.0)
    book.fill("again", 0.01, 58000.0, source="strategy", strategy_session_id=book.id)
    venue = _Venue(0.01)
    venue.get_all_positions = lambda **_k: [{"product_id": PID, "amount": 0.01, "signed_amount": 0.01,
                                             "price": 58000.0, "v_quote_balance": -580.0}]
    assert _snapshot(book, venue, mark=57000.0)["session_pnl_net"] == pytest.approx(-30.0)


@needs_db
@pytest.mark.parametrize("user,parts", [
    (0.1, (-0.1,)),              # on the user's own position
    (0.1, (-0.06, -0.04)),
    (0.05, (-0.1, -0.05)),       # on both: the first part is as large as the run's own
    (0.1, (-0.15, -0.05)),       # on both: what is left for the last part is only the run's
])
def test_a_take_profit_that_covers_the_users_own_position_stays_manual(book, user, parts):
    book.run(0.1)
    book.user(user)
    book.fill("tp", parts[0], 61000.0, **TP)
    for part in parts[1:]:
        book.fill("tp", part, 61000.0)
    assert set(_owner("tp")) == {None}
    left = 0.1 + user + sum(parts)
    snap = _snapshot(book, _Venue(left))
    assert snap["net_base"] == pytest.approx(left) and snap["foreign_size"] == pytest.approx(0.0)


@needs_db
def test_an_opening_order_by_hand_is_never_booked_to_the_run(book):
    """A sell that is not reduce-only opens the user's own short beside the run's long."""
    book.run(0.1)
    book.fill("short", -0.04, source="manual", product_id=PID)
    assert _owner("short") == [None]
    foreign, _entry, own = ls.foreign_ledger(UID, NET, book.session)
    assert (foreign, own) == (pytest.approx(-0.04), pytest.approx(0.1))


# -- every order the bot places leaves a tag ----------------------------------------
@pytest.fixture
def tags(monkeypatch):
    from src.nadobro.trading import order_intents as oi

    seen = []
    monkeypatch.setattr(oi, "link_digest_intent", lambda d, n, **k: seen.append((d, n, k)) or True)
    return seen


@pytest.mark.parametrize("reply", [
    {"success": True, "digest": "0xtp"},
    # The reply was lost: the order may be resting, so its tag matters just as much.
    {"success": False, "outcome_unknown": True, "error": "timeout", "digest": "0xtp"},
])
def test_the_take_profit_bracket_is_tagged(tags, reply):
    from src.nadobro.trading import trade_service as ts

    class _Client:
        def place_limit_order(self, *_a, **_k):
            return reply

    ts._place_take_profit_order(
        client=_Client(), product_id=PID, size=0.1, is_long=True, tp_price=61000.0,
        network=NET, source="copy", strategy_session_id=9)
    (digest, network, tag), = tags
    assert (digest, network) == ("0xtp", NET)
    assert tag["source"] == "copy" and tag["strategy_session_id"] == 9
    assert tag["product_id"] == PID and tag["reduce_only"] is True


@pytest.mark.parametrize("call", ["tp", "limit_close"])
def test_hand_placed_closes_are_tagged(tags, monkeypatch, call):
    from types import SimpleNamespace

    from src.nadobro.trading import trade_service as ts
    from src.nadobro.users import settings_service as ss

    venue = _Venue(0.1)
    venue.place_limit_order = lambda *_a, **_k: {"success": True, "digest": "0xhand"}
    p = monkeypatch.setattr
    p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value=NET)))
    p(ts, "get_product_id", lambda *a, **k: PID)
    p(ts, "get_product_name", lambda *a, **k: "BTC-PERP")
    p(ts, "get_user_nado_client", lambda *a, **k: venue)
    p(ts, "is_product_isolated_only", lambda *a, **k: False)
    p(ts, "find_open_trade", lambda *a, **k: None)
    p(ts, "insert_trade", lambda *a, **k: None)
    p(ss, "get_user_settings", lambda *a, **k: (NET, {"default_leverage": 3}))
    if call == "tp":
        res = ts.apply_tp_sl_to_open_position(UID, "BTC", tp_price=61000.0)
    else:
        res = ts.limit_close_position(UID, "BTC", 61000.0)
    assert res["success"], res
    (digest, network, tag), = tags
    assert (digest, network, tag["source"], tag["reduce_only"], tag["product_id"]) == (
        "0xhand", NET, "manual", True, PID)
