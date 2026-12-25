"""The closed trades, finished runs and totals of the portfolio pages, and who owns what is
open, against a real Postgres: the rules live in the SQL."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

UID = 990_301
NET = "mainnet"
MINE, OLD_WALLET = "0x" + "aa" * 20, "0x" + "bb" * 20
NOW = datetime.now(timezone.utc)


def _db_reachable() -> bool:
    url = os.environ.get("SUPABASE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        return False
    try:
        import psycopg2

        psycopg2.connect(url).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")


def _wipe():
    from src.nadobro.db import execute

    for table in ("trades_mainnet", "venue_positions", "strategy_sessions", "funding_payments_mainnet"):
        execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
    execute("DELETE FROM order_intents WHERE order_digest LIKE %s", ("0xfolio%",))
    execute("DELETE FROM users WHERE telegram_id = %s", (UID,))


@pytest.fixture(autouse=True)
def _clean():
    from src.nadobro.db import execute, init_db

    init_db()
    _wipe()
    execute("INSERT INTO users (telegram_id, main_address) VALUES (%s, %s)", (UID, MINE))
    yield
    _wipe()


def _add(table: str, **row) -> int:
    from src.nadobro.db import query_one

    cols = ", ".join(row)
    return query_one(f"INSERT INTO {table} ({cols}) VALUES ({', '.join(['%s'] * len(row))}) RETURNING id",
                     tuple(row.values()))["id"]


def _trade(pnl="10", hours=1.0, name="BTC-PERP", wallet=MINE, **row) -> int:
    row = {"user_id": UID, "network": NET, "subaccount": wallet + "64" * 6, "product_id": 2, "product_name": name,
           "is_long": True, "open_id": int(hours * 10_000), "open_fee": "0.1", "close_fee": "0.2", "realized_pnl": pnl,
           "open_ts": NOW - timedelta(hours=hours + 1), "update_ts": NOW - timedelta(hours=hours), **row}
    return _add("venue_positions", **row)


def _run(pnl=5.0, hours=1.0, strategy="grid", **row) -> int:
    row = {"user_id": UID, "network": NET, "strategy": strategy, "product_id": 2, "product_name": "BTC-PERP",
           "status": "stopped", "total_fees_paid": 1.5, "total_volume_usd": 900.0, "realized_pnl": 99.0,
           "venue_realized_pnl": pnl, "started_at": NOW - timedelta(hours=hours + 2),
           "stopped_at": NOW - timedelta(hours=hours), **row}
    return _add("strategy_sessions", **row)


def test_what_a_bot_opened_counts_once_with_its_run():
    from src.nadobro.portfolio import ledger

    run = _run()
    mine, copied = _trade(), _trade("4", 2, strategy_session_id=_run(strategy="copy"), source="copy")
    _trade("5", 1.5, strategy_session_id=run, source="strategy")
    _trade(hours=3, is_open=True)
    _trade(hours=4, wallet=OLD_WALLET)  # of a wallet that is no longer linked
    _trade(hours=5, network="testnet")
    trades, runs = ledger.closed_trades(UID, NET), ledger.finished_runs(UID, NET)
    assert [r["id"] for r in trades["rows"]] == [mine, copied]
    assert trades["result"] == D("13.40") and not trades["older"]
    assert [r["id"] for r in runs["rows"]] == [run] and runs["result"] == D("3.50")
    assert ledger.closed_total(UID, NET) == {"count": 3, "result": D("16.90"), "fees": D("2.10")}


def test_the_window_limits_the_total():
    from src.nadobro.portfolio import ledger

    for hours in (1, 48, 24 * 20, 24 * 60):
        _trade("1.3", hours)
    assert [ledger.closed_total(UID, NET, w)["count"] for w in ("24h", "7d", "30d", "all")] == [1, 2, 3, 4]


def test_the_first_page_is_one_day_and_the_next_ones_go_on_after_it():
    from src.nadobro.portfolio import ledger

    today = [_trade("1.3", 1 + i / 100) for i in range(3)]
    older = [_trade("1.3", 30 + i) for i in range(ledger.PAGE + 1)]
    pages = [ledger.closed_trades(UID, NET, p) for p in range(3)]
    assert [[r["id"] for r in p["rows"]] for p in pages] == [today, older[:-1], older[-1:]]
    assert [p["older"] for p in pages] == [True, True, False]
    assert [p["result"] for p in pages] == [D("3.00"), D(ledger.PAGE), D("1.00")]


def test_a_figure_that_is_missing_makes_the_sum_unknown_and_not_zero():
    from src.nadobro.portfolio import ledger

    _trade()
    _run(total_fees_paid=None)
    assert ledger.closed_total(UID, NET) == {"count": 2, "result": None, "fees": None}
    assert ledger.finished_runs(UID, NET)["result"] is None


def _fill(run: int, side: str, size="0.002", price="100000", at=0.5) -> None:
    _add("trades_mainnet", user_id=UID, product_id=2, product_name="BTC-PERP", order_type="match", side=side,
         size=size, fill_size=size, price=price, fill_price=price, status="filled", source="strategy",
         strategy_session_id=run, filled_at=NOW - timedelta(hours=at))


@pytest.mark.parametrize("window", [None, True])     # the venue's record of the position: none, still open
def test_a_run_that_still_holds_something_has_no_result_yet(monkeypatch, window):
    """The close failed, or its fills have not arrived: the message about the end says loading, and
    the list of runs called the part before the close the result."""
    import asyncio

    from src.nadobro.handlers import pnl_cards
    from src.nadobro.handlers.taps.portfolio import _finished_run
    from src.nadobro.portfolio import ledger

    async def direct(call, *args):
        return call(*args)

    monkeypatch.setattr(pnl_cards, "run_blocking_db", direct)
    run, done = _run(0.0, hours=0.2), _run(5.0)
    _fill(run, "long")
    if window:
        _trade("0", 0.5, strategy_session_id=run, source="strategy", is_open=True)
    rows = {r["id"]: r for r in ledger.finished_runs(UID, NET)["rows"]}
    assert rows[run]["net"] is None and rows[done]["net"] == D("3.50")
    assert _finished_run(rows[run]).card is None and _finished_run(rows[done]).card == done
    assert ledger.closed_total(UID, NET)["result"] is None
    assert asyncio.run(pnl_cards._build(UID, NET, (str(run),))) is None      # an older button to its card
    _fill(run, "short", at=0.3)
    assert ledger.finished_runs(UID, NET)["rows"][0]["net"] == D("-1.50")


def test_a_run_whose_position_the_user_closed_himself_is_complete():
    from src.nadobro.portfolio import ledger

    run = _run(-4.0, hours=0.2)
    _fill(run, "long")
    _trade("-4", 0.1, strategy_session_id=run, source="strategy")
    assert ledger.finished_runs(UID, NET)["rows"][0]["net"] == D("-5.50")


def test_the_fee_of_a_close_by_hand_is_part_of_the_result_of_the_run():
    """The window of the run has the PnL of that close. Its fee was in no figure at all."""
    from src.nadobro.models.database import attribute_venue_positions
    from src.nadobro.portfolio import ledger

    left = _run(None, hours=0.5, total_fees_paid=0.1)             # a restart left its position open
    _fill(left, "long")
    price = {"avg_entry_price": "100000", "source": "strategy"}
    _trade("-4", 0.1, strategy_session_id=left, **price)      # 0.1 to open and 0.2 to close
    flat = _run(None, hours=0.5, total_fees_paid=0.1, product_id=4)      # its own fills are the whole position
    _fill(flat, "long"), _fill(flat, "short", at=0.52)
    _trade("1", 0.1, strategy_session_id=flat, product_id=4, **price)
    attribute_venue_positions(UID, NET)
    rows = {r["id"]: (r["net"], r["fees"]) for r in ledger.finished_runs(UID, NET)["rows"]}
    assert rows == {left: (D("-4.30"), D("0.30")), flat: (D("0.90"), D("0.10"))}


def test_nothing_closed_is_zero():
    from src.nadobro.portfolio import ledger

    assert ledger.closed_total(UID, NET) == {"count": 0, "result": D(0), "fees": D(0)}


def test_delta_neutral_has_the_figure_of_its_card():
    from src.nadobro.portfolio import ledger
    from src.nadobro.portfolio.pnl_card_builder import build_type_b_card_data

    _add("funding_payments_mainnet", user_id=UID, product_id=2, amount_x18=-2 * 10 ** 18, paid_at=NOW - timedelta(hours=2))
    run = _run(pnl=5.0, strategy="dn")
    card = build_type_b_card_data(UID, NET, run)
    assert ledger.finished_runs(UID, NET)["rows"][0]["net"] == D("5.50") == round(D(str(card["pnl"])), 2)
    assert card["fees"] == 1.5 and card["run"] == run and card["closed_at"] is not None


def test_the_buttons_of_a_card_go_to_the_next_trade_that_has_a_card():
    from src.nadobro.portfolio import ledger

    new, _spot, here, old = _trade(hours=1), _trade(hours=2, name="KBTC"), _trade(hours=3), _trade(hours=4)
    bots = _trade(hours=5, strategy_session_id=_run())
    assert ledger.neighbours(UID, NET, here) == (new, old)
    assert ledger.neighbours(UID, NET, new) == (None, here)
    assert ledger.neighbours(UID, NET, bots) == (None, None)


def test_the_fee_of_opening_leaves_out_what_is_closed():
    from src.nadobro.portfolio import ledger

    _trade(is_open=True, amount="1", total_open_amount="4", open_fee="2")
    assert ledger.open_fees(UID, NET) == {2: D("0.5")}


# ── who owns what is open ───────────────────────────────────────

@pytest.fixture
def running(monkeypatch):
    """What the runtime says: change ``bot``, ``copies``, ``plans`` or ``stops`` per test."""
    from types import SimpleNamespace

    from src.nadobro.portfolio import open_now
    from src.nadobro.strategy import pending_cleanup
    from src.nadobro.trading import live_session, stop_loss_service

    now = SimpleNamespace(bot={}, copies=[], plans=[], stops=[], others=0.0)
    monkeypatch.setattr(open_now, "_run_state", lambda *_a: now.bot)
    monkeypatch.setattr(open_now, "_run_result", lambda *_a: D("-1.5"))
    monkeypatch.setattr(open_now, "_copies", lambda *_a: now.copies)
    monkeypatch.setattr(open_now, "_plans", lambda *_a: now.plans)
    monkeypatch.setattr(stop_loss_service, "list_active_stop_loss_rules", lambda *_a: now.stops)
    monkeypatch.setattr(live_session, "others_base", lambda *_a, **_k: now.others)
    monkeypatch.setattr(pending_cleanup, "product_ids_for", lambda *_a: [2])
    return now


BTC = {"product_id": 2, "symbol": "BTC-PERP", "is_long": True, "amount": "0.5", "notional_value": "30000", "est_pnl": "12"}


def _order(n: int, pid: int = 2, amount="0.1", **row) -> dict:
    return {"product_id": pid, "product_name": "BTC-PERP" if pid == 2 else "ETH-PERP", "amount": amount, "price": "60000",
            "digest": f"0xfolio{n}", **row}


def _trigger(n: int, when: str, amount: str, pid: int = 2) -> dict:
    return {"is_trigger": True, "product_name": "BTC-PERP", "order": {
        "product_id": pid, "digest": f"0xfolio{n}", "order": {"amount": str(int(D(amount) * 10 ** 18)), "priceX18": "1"},
        "trigger": {"price_trigger": {"price_requirement": {when: str(61000 * 10 ** 18)}}}}}


def _read(orders=(), positions=(BTC,), **snap):
    from src.nadobro.portfolio import open_now

    return open_now.read(UID, NET, {"positions": list(positions), "open_orders": list(orders), "stale": False, **snap})


def _tag(n: int, source: str, session=None) -> None:
    from src.nadobro.db import execute

    execute("INSERT INTO order_intents (intent_id, value, order_digest) VALUES (%s, %s, %s)",
            (f"engine:{NET}:folio{n}", '{"source": "%s", "strategy_session_id": "%s"}' % (source, session), f"0xfolio{n}"))


def test_an_untouched_account_reads_as_the_users_own(running):
    running.stops = [{"product": "BTC", "side": "LONG", "stop_price": 58000.0}]
    now = _read([_order(1)])
    held = now.positions[0]
    assert (held.market, held.side, held.size, held.result, held.stop, held.stop_known) == (
        "BTC", "long", D("0.5"), D(12), 58000.0, True)
    assert [(o.kind, o.buy, o.owner) for o in now.orders] == [("limit", True, "")]
    assert now.runners == [] and now.orders_complete


def test_the_bots_part_of_a_shared_market_is_not_the_users(running):
    running.bot = {"strategy": "grid", "product": "BTC"}
    running.others = 0.5
    assert _read().positions == [] and _read().runners[0].name == "Market Maker"
    running.others = 0.2
    held = _read().positions[0]
    assert held.size == D("0.3") and held.result is None, "the result of a part is not known"


def test_the_owner_of_every_order(running):
    session = _run(status="running", stopped_at=None)
    running.bot = {"strategy": "grid", "product": "BTC", "strategy_session_id": session, "grid_stop_digest": "0xFOLIO3"}
    running.copies = [{"mirror_id": 1, "net_pnl": 2}]
    running.plans = [{"plan": None}]
    _tag(1, "strategy", session)
    _tag(4, "copy")
    _tag(5, "desk")
    _tag(6, "manual")
    orders = _read([_order(1), _order(2), _order(3, 4), _order(4, 4), _order(5, 4), _order(6), _order(7, 4)]).orders
    assert [o.owner for o in orders] == [
        "Market Maker", "Market Maker", "Market Maker", "Copy trading", "Your plan", "", ""]


def test_a_waiting_order_is_a_stop_a_target_or_an_entry(running):
    rows = [_trigger(1, "oracle_price_below", "-0.5"), _trigger(2, "oracle_price_above", "-0.5"),
            _trigger(3, "oracle_price_above", "0.5"), _trigger(4, "oracle_price_below", "-0.9")]
    orders = _read(rows).orders
    assert [o.kind for o in orders] == ["stop", "target", "trigger", "trigger"]
    assert orders[0].price == D(61000) and orders[0].size == D("0.5") and not orders[0].buy


def test_what_was_not_read_is_unknown_and_not_empty(running, monkeypatch):
    from src.nadobro.portfolio import open_now

    nothing = open_now.read(UID, NET, None)
    assert nothing.positions is None and nothing.orders is None and not nothing.orders_complete
    assert _read(positions=(), positions_unknown=True).positions is None
    assert _read(open_orders_unknown=True).orders is None
    kept = _read([_order(1)], trigger_orders_unknown=True)
    assert len(kept.orders) == 1 and not kept.orders_complete

    def _down(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(open_now, "_run_state", _down)
    now = _read([_order(1)])
    assert now.runners is None and now.orders is None, "whose order it is cannot be said"
    monkeypatch.setattr(open_now, "_plans", _down)
    assert _read().plans is None


def test_a_stop_loss_that_waits_at_nado_counts(running):
    stop = _trigger(1, "oracle_price_below", "-0.5")

    def seen(*orders, **snap):
        held = _read(orders, **snap).positions[0]
        return held.stop, held.stop_known

    assert seen(stop) == (61000.0, True)
    assert seen() == (None, True)
    assert seen(trigger_orders_unknown=True) == (None, False), "it may wait there unseen"
    assert seen(stale=True) == (None, False)
    assert seen(_trigger(1, "oracle_price_below", "-0.1")) == (None, False), "it covers a part only"


def test_a_run_without_a_session_does_not_own_every_order(running):
    running.bot = {"strategy": "grid", "product": "BTC"}
    assert [o.owner for o in _read([_order(7, 4)]).orders] == [""]


def test_a_position_without_a_value_has_no_known_closing_fee(running):
    _trade(is_open=True, amount="0.5", total_open_amount="0.5", open_fee="2")
    assert _read().positions[0].fees is not None
    assert _read(positions=[{**BTC, "notional_value": "0"}]).positions[0].fees is None
