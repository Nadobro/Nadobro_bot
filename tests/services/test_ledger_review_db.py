"""Ledger review fixes (2026-10) against a REAL Postgres.

Each test cites its finding id. The venue client is a stub; every database read
and write is the real one, because the defects live in the SQL (what gets
closed, re-stamped, de-duplicated or skipped), not in the Python around it.
"""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _db_reachable() -> bool:
    if not (os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL")):
        return False
    try:
        import psycopg2

        psycopg2.connect(os.environ.get("SUPABASE_DATABASE_URL") or os.environ["DATABASE_URL"]).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

U1, U2 = 990_101, 990_102
SUB_A, SUB_B = "0x" + "aa" * 32, "0x" + "bb" * 32
X18 = 10 ** 18


@pytest.fixture(scope="module", autouse=True)
def _schema():
    from src.nadobro.db import init_db

    init_db()


@pytest.fixture(autouse=True)
def _clean():
    from src.nadobro.db import execute
    from src.nadobro.venue import nado_sync

    def wipe():
        nado_sync.clear_cache()
        for u in (U1, U2):
            for t in ("trades_mainnet", "trades_testnet", "venue_positions", "positions", "open_orders",
                      "strategy_sessions", "fill_sync_queue", "sync_log"):
                execute(f"DELETE FROM {t} WHERE user_id = %s", (u,))
            execute("DELETE FROM bot_state WHERE key LIKE %s", (f"%:{u}%",))
        execute("DELETE FROM order_intents WHERE order_digest LIKE %s", ("0xledger%",))

    wipe()
    for u in (U1, U2):
        execute("INSERT INTO users (telegram_id) VALUES (%s) ON CONFLICT DO NOTHING", (u,))
    yield
    wipe()
    for u in (U1, U2):
        execute("DELETE FROM users WHERE telegram_id = %s", (u,))


def _one(sql, *params):
    from src.nadobro.db import query_one

    return query_one(sql, params)


def _all(sql, *params):
    from src.nadobro.db import query_all

    return query_all(sql, params)


def _exec(sql, *params):
    from src.nadobro.db import execute

    execute(sql, params)


class VenueClient:
    """Minimal venue stub: a book of matches, a summary that may be denied."""

    network = "testnet"

    def __init__(self, sub=SUB_A, matches=(), summary=None):
        self.subaccount_hex = sub
        self.matches = sorted(matches, key=lambda m: -int(m["submission_idx"]))
        self.summary = summary
        self.match_calls: list = []
        self.deny_matches = False
        self.deny_older = False             # the newest page reads, older ones are throttled

    async def calculate_account_summary(self, ts=None):
        if self.summary is None:
            raise RuntimeError("venue throttled: account summary budget denied")
        return self.summary

    def get_all_open_orders(self, *_a, **_k):
        return []

    async def get_trigger_orders(self, limit=200, **_k):
        return []

    def get_balance(self):
        return {"exists": True, "balances": {0: "100"}}

    async def get_matches(self, limit=200, idx=None):
        self.match_calls.append(idx)
        if self.deny_matches or (self.deny_older and idx is not None):
            return None
        pool = [m for m in self.matches if idx is None or int(m["submission_idx"]) <= int(idx)]
        return [dict(m) for m in pool[:limit]]

    async def get_interest_and_funding_payments(self, limit=200):
        return []


def _match(idx, *, base="1", price="100", product_id=2, digest=None, ts=None):
    b = float(base)
    return {
        "submission_idx": str(idx), "product_id": product_id, "product_name": "BTC-PERP",
        "digest": digest or f"0xledger{idx}", "base_filled": str(int(b * X18)),
        "quote_filled": str(int(-b * float(price) * X18)), "fee": "0", "builder_id": 0,
        "timestamp": int(ts if ts is not None else time.time() - 3600), "isolated": False,
    }


def _sync(client, *, user=U1, reason="heavy", windows=None):
    """One real sync round (real DB). ``windows`` is the archive's position list."""
    from src.nadobro.venue import nado_archive, nado_sync

    def _query_positions(network, sub, *, limit=25, idx=None, open=None, product_id=None, **_k):  # noqa: A002
        rows = sorted((w for w in (windows or []) if w["subaccount"] == sub), key=lambda w: -w["open_id"])
        rows = [w for w in rows if (idx is None or w["open_id"] <= int(idx))
                and (product_id is None or w["product_id"] == int(product_id))
                and (open is None or w["is_open"] == open)]
        return [dict(w) for w in rows[:limit]]

    async def _run():
        nado_sync._inflight.clear()
        return await nado_sync.sync_user(user, network="testnet", reason=reason, max_age_ms=0)

    with ExitStack() as st:
        st.enter_context(patch.object(nado_sync, "get_user", return_value=SimpleNamespace(
            network_mode=SimpleNamespace(value="testnet"))))
        st.enter_context(patch.object(nado_sync, "get_user_nado_client", return_value=client))
        st.enter_context(patch.object(nado_sync, "_gateway_circuit_open", return_value=False))
        st.enter_context(patch.object(nado_sync, "fill_nudge_enabled", return_value=False))
        st.enter_context(patch.object(nado_sync, "portfolio_ws_enabled", return_value=False))
        st.enter_context(patch.object(nado_sync, "_resolve_product_names"))
        st.enter_context(patch("src.nadobro.config.get_product_name", return_value="BTC-PERP"))
        st.enter_context(patch.object(nado_archive, "query_positions", side_effect=_query_positions))
        out = asyncio.run(_run())
    assert out.get("error") is None, out.get("error")
    return out


def _open_row(user=U1, *, size="1", entry="3000", pnl="0", age_s=600):
    _exec(
        "INSERT INTO positions (user_id, network, product_id, isolated, pair, side, size, avg_entry_price, "
        "est_pnl, status, opened_at, synced_at) VALUES (%s,'testnet',2,false,'BTC-PERP','long',%s,%s,%s,'open',"
        "now() - interval '1 hour', now() - (%s * interval '1 second'))",
        user, size, entry, pnl, age_s,
    )


def _summary(size="1", entry="3000", pnl="0"):
    return {"cross_positions": [{
        "product_id": 2, "symbol": "BTC-PERP", "position_size": size, "notional_value": "3000",
        "avg_entry_price": entry, "est_pnl": pnl, "unsettled": pnl, "margin_used": "30",
    }], "isolated_positions": []}


# --- unknownoutcomesiblings-01 / -02 ----------------------------------------

def test_a_throttled_summary_never_closes_the_open_position_rows():
    """unknownoutcomesiblings-01: no cached summary (restart) + denied summary."""
    _open_row()
    out = _sync(VenueClient(summary=None), reason="poll")
    assert out["venue_throttled"] is True
    row = _one("SELECT status, closed_at FROM positions WHERE user_id = %s", U1)
    assert row["status"] == "open" and row["closed_at"] is None


def test_a_throttled_summary_does_not_restamp_old_rows_as_fresh():
    """unknownoutcomesiblings-02: a frozen row must keep its age so the SL/TP
    rail falls through to its own live read."""
    _sync(VenueClient(summary=_summary(pnl="7")), reason="poll")
    _exec("UPDATE positions SET synced_at = now() - interval '10 minutes' WHERE user_id = %s", U1)
    _sync(VenueClient(summary=None), reason="poll")
    row = _one("SELECT EXTRACT(EPOCH FROM now() - synced_at) AS age, est_pnl FROM positions WHERE user_id = %s", U1)
    assert float(row["age"]) > 500 and float(row["est_pnl"]) == 7


def test_a_successful_empty_summary_still_closes_the_rows():
    _open_row()
    _sync(VenueClient(summary={"cross_positions": [], "isolated_positions": []}), reason="poll")
    assert _one("SELECT status FROM positions WHERE user_id = %s", U1)["status"] == "closed"


# --- accounting-fill-queue-starvation / infra-08 -----------------------------

def _queue_row(trade_id, *, user=U1, age_min=5, attempts=0, last_attempt_min=None):
    _exec(
        "INSERT INTO fill_sync_queue (trade_id, network, user_id, subaccount_hex, order_digest, product_id, "
        "attempts, created_at) VALUES (%s,'testnet',%s,'0xsub',%s,2,%s, now() - (%s * interval '1 minute'))",
        trade_id, user, f"0xledgerq{trade_id}", attempts, age_min,
    )
    if last_attempt_min is not None:
        _exec("UPDATE fill_sync_queue SET last_attempt_at = now() - (%s * interval '1 minute') WHERE trade_id = %s "
              "AND network = 'testnet'", last_attempt_min, trade_id)


def test_ten_resting_orders_do_not_starve_a_newer_users_fill():
    """accounting-fill-queue-starvation / infra-08: the claim must rotate."""
    from src.nadobro.models import database as dbm

    _exec("DELETE FROM fill_sync_queue")
    for i in range(10):
        _queue_row(9_901_000 + i, age_min=60 - i)
    _queue_row(9_902_000, user=U2, age_min=1)
    seen: list[int] = []
    for _ in range(2):
        rows = dbm.claim_pending_fill_syncs(10)
        seen += [r["trade_id"] for r in rows]
        for r in rows:
            dbm.release_fill_sync(r["id"])
    assert 9_902_000 in seen


def test_a_long_resting_order_is_rechecked_at_a_slower_pace():
    """infra-08: entries now live for the order's lifetime, so a known-resting
    one must not be polled on every 30s tick. A new row is never delayed."""
    from src.nadobro.models import database as dbm

    _exec("DELETE FROM fill_sync_queue")
    _queue_row(9_903_000, age_min=600, attempts=40, last_attempt_min=1)     # checked a minute ago
    _queue_row(9_903_001, age_min=600, attempts=40, last_attempt_min=3)
    _queue_row(9_903_002, age_min=2, attempts=3, last_attempt_min=0.4)      # young: every tick
    assert {r["trade_id"] for r in dbm.claim_pending_fill_syncs(10)} == {9_903_001, 9_903_002}


def test_init_db_upgrades_an_old_fill_queue_in_place():
    from src.nadobro.db import init_db
    from src.nadobro.models import database as dbm

    _exec("DELETE FROM fill_sync_queue")
    _exec("ALTER TABLE fill_sync_queue DROP COLUMN last_attempt_at")
    _exec("INSERT INTO fill_sync_queue (trade_id, network, user_id, subaccount_hex, order_digest, product_id) "
          "VALUES (9904000,'testnet',%s,'0xsub','0xledgerold',2)", U1)
    init_db()
    init_db()
    assert [r["trade_id"] for r in dbm.claim_pending_fill_syncs(10)] == [9_904_000]


# --- accounting-shared-submission-idx ----------------------------------------

def _write(user, matches, **kw):
    from src.nadobro.venue import nado_sync

    with patch("src.nadobro.config.get_product_name", return_value="BTC-PERP"):
        return nado_sync._write_matches(user, "testnet", matches, **kw)


def test_both_sides_of_a_trade_between_two_bot_users_reach_the_ledger():
    """One match_orders transaction settles both sides under one submission_idx."""
    from src.nadobro.models import database as dbm

    assert _write(U1, [_match(555, base="-1", digest="0xledgermaker")]) == 1
    assert _write(U2, [_match(555, base="1", digest="0xledgertaker")]) == 1
    # re-syncing either side is still idempotent
    assert _write(U1, [_match(555, base="-1", digest="0xledgermaker")]) == 0
    assert _write(U2, [_match(555, base="1", digest="0xledgertaker")]) == 0
    assert [len(dbm.get_analytics_fills(u, "testnet")) for u in (U1, U2)] == [1, 1]


def test_one_user_owning_both_sides_keeps_both_fills():
    from src.nadobro.models import database as dbm

    pair = [_match(556, base="-1", digest="0xledgera"), _match(556, base="1", digest="0xledgerb")]
    assert _write(U1, pair) == 2 and _write(U1, pair) == 0
    assert len(dbm.get_analytics_fills(U1, "testnet")) == 2


def test_a_shared_wallets_second_user_does_not_take_the_first_users_recorder_row():
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
          "fill_price, status, order_digest, source) VALUES (%s,2,'BTC-PERP','match','long',1,1,100,100,'filled',"
          "'0xledger557','strategy')", U1)
    assert _write(U2, [_match(557)]) == 1
    assert _one("SELECT submission_idx FROM trades_testnet WHERE user_id = %s", U1)["submission_idx"] is None
    assert _write(U1, [_match(557)]) == 1
    assert _one("SELECT count(*) AS n FROM trades_testnet WHERE user_id = %s", U1)["n"] == 1


def test_init_db_replaces_the_global_submission_index_without_touching_rows():
    from src.nadobro.db import init_db

    _exec("DROP INDEX IF EXISTS trades_testnet_user_submission_idx")
    _exec("CREATE UNIQUE INDEX IF NOT EXISTS trades_testnet_submission_idx ON trades_testnet (submission_idx) "
          "WHERE submission_idx IS NOT NULL")
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, price, status, "
          "submission_idx) VALUES (%s,2,'BTC-PERP','match','long',1,100,'filled',558)", U1)
    init_db()
    init_db()
    names = {r["indexname"] for r in _all("SELECT indexname FROM pg_indexes WHERE tablename = 'trades_testnet'")}
    assert "trades_testnet_submission_idx" not in names and "trades_testnet_user_submission_idx" in names
    assert _one("SELECT count(*) AS n FROM trades_testnet WHERE submission_idx = 558")["n"] == 1
    # an old row without a digest is the same fill, not a second one
    assert _write(U1, [_match(558)]) == 0


# --- accounting-ledger-gap-after-backfill ------------------------------------

def _window(open_id, *, sub=SUB_A, product_id=2, is_open=False, realized=1.0, ts=None, **kw):
    ts = int(ts if ts is not None else time.time() - 3600)
    return {
        "subaccount": sub, "product_id": product_id, "isolated": False, "is_long": True, "open_id": open_id,
        "close_id": None if is_open else open_id, "submission_idx": open_id, "amount": 1 if is_open else 0,
        "realized_pnl": 0 if is_open else realized, "open_ts": ts, "update_ts": ts, "open_reason": "match_orders",
        "close_reason": "", "open_digest": f"0xledgerw{open_id}", "close_digest": None, "is_open": is_open, **kw,
    }


def _count(table, user=U1):
    return _one(f"SELECT count(*) AS n FROM {table} WHERE user_id = %s", user)["n"]


def _flat(sub=SUB_A, matches=()):
    return VenueClient(sub, matches=matches, summary={"cross_positions": []})


def test_more_than_a_page_of_fills_between_two_heavy_syncs_leaves_no_gap():
    client = _flat(matches=[_match(i) for i in range(1, 51)])
    windows = [_window(i) for i in range(1, 51)]
    for _ in range(2):
        _sync(client, windows=windows)
    client.matches = [_match(i) for i in range(550, 0, -1)]
    windows += [_window(i) for i in range(51, 551)]
    for _ in range(4):
        _sync(client, windows=windows)
    assert _count("trades_testnet") == 550
    assert _count("venue_positions") == 550
    client.match_calls.clear()
    _sync(client, windows=windows)
    assert client.match_calls == [None], "steady state reads only the newest page"


def test_a_gap_survives_a_denied_page_and_a_restart():
    from src.nadobro.venue import nado_sync

    client = _flat(matches=[_match(i) for i in range(1, 51)])
    _sync(client)
    client.matches = [_match(i) for i in range(1200, 0, -1)]
    _sync(client)                                   # sees 1001..1200: the gap is recorded
    client.deny_older = True
    for _ in range(4):
        _sync(client)
    assert _count("trades_testnet") == 250
    client.deny_older = False
    nado_sync.clear_cache()
    for _ in range(4):
        _sync(client)
    assert _count("trades_testnet") == 1200


def test_a_page_that_could_not_be_stored_is_read_again():
    from src.nadobro.venue import nado_sync

    client = _flat(matches=[_match(i) for i in range(1, 451)])
    real, failed = nado_sync._write_matches, []

    def flaky(user, network, page, **kw):
        if not failed and page and int(page[0]["submission_idx"]) <= 250:
            failed.append(1)
            raise RuntimeError("db hiccup")
        return real(user, network, page, **kw)

    with patch.object(nado_sync, "_write_matches", side_effect=flaky):
        for _ in range(3):
            _sync(client)
    assert failed and _count("trades_testnet") == 450


def test_a_gap_left_by_the_old_one_time_backfill_is_repaired():
    from src.nadobro.models.database import set_bot_state

    for name in ("match_backfill", "venue_positions_backfill", "venue_fill_stamp"):
        set_bot_state(f"{name}:testnet:{U1}", {"oldest_idx": 1, "done": True})
    client = _flat(matches=[_match(i) for i in range(1, 601)])
    windows = [_window(i) for i in range(1, 601)]
    for _ in range(4):
        _sync(client, windows=windows)
    assert _count("trades_testnet") == 600 and _count("venue_positions") == 600


# --- accounting-venue-window-never-closes ------------------------------------

def test_a_long_held_window_outside_the_newest_page_is_marked_closed():
    from src.nadobro.models import database as dbm

    client = _flat()
    windows = [_window(1, product_id=4, is_open=True)]
    _sync(client, windows=windows)
    windows += [_window(i, realized=0.0) for i in range(2, 300)]
    _sync(client, windows=windows)
    windows[0] = _window(1, product_id=4, realized=500.0, ts=time.time())
    _sync(client, windows=windows)
    row = _one("SELECT is_open, realized_pnl FROM venue_positions WHERE user_id = %s AND open_id = 1", U1)
    assert row["is_open"] is False and float(row["realized_pnl"]) == 500.0
    assert float(dbm.get_venue_pnl_windows(U1, "testnet")["pnl_windows"]["24h"]) == 500.0


def test_a_denied_window_read_never_closes_anything():
    from src.nadobro.venue import nado_archive, nado_sync

    windows = [_window(1, product_id=4, is_open=True)] + [_window(i) for i in range(2, 300)]
    _sync(_flat(), windows=windows)
    from src.nadobro.models.database import upsert_venue_positions
    upsert_venue_positions(U1, "testnet", windows[:1])

    def denied(*_a, **_k):
        raise nado_archive.ArchiveReadUnavailable("budget")

    with patch.object(nado_archive, "query_positions", side_effect=denied):
        asyncio.run(nado_sync._refresh_open_windows(_flat(), U1, "testnet", windows[-200:]))
    assert _one("SELECT is_open FROM venue_positions WHERE user_id = %s AND open_id = 1", U1)["is_open"] is True


# --- walletrelinkstalestate-ledger-mixed-and-backfill-skipped ----------------

def _link(sub, user=U1):
    _exec("UPDATE users SET main_address = %s WHERE telegram_id = %s", sub and sub[:42], user)


def _session(*, started_h, stopped_h, wallet=None, user=U1):
    row = _one("INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, "
               "stopped_at, status, subaccount) VALUES (%s,'mid',2,'BTC-PERP','testnet', now() - %s * interval '1 hour',"
               " now() - %s * interval '1 hour','stopped',%s) RETURNING id", user, started_h, stopped_h, wallet)
    return row["id"]


def test_a_newly_linked_wallet_gets_its_own_history_and_its_own_totals():
    from src.nadobro.models import database as dbm

    _link(SUB_A)
    a_windows = [_window(1, is_open=True), _window(2, realized=-510.0)]
    client_a = _flat(SUB_A, [_match(i) for i in range(1, 11)])
    for _ in range(2):
        _sync(client_a, windows=a_windows)
    assert float(dbm.get_venue_pnl_windows(U1, "testnet")["pnl_windows"]["all"]) == -510.0

    _link(SUB_B)
    b_windows = [_window(i, sub=SUB_B, realized=1.0) for i in range(1001, 1601)]
    client_b = _flat(SUB_B, [_match(i) for i in range(5001, 6501)])
    for _ in range(9):
        _sync(client_b, windows=b_windows)
    assert len(dbm.get_analytics_fills(U1, "testnet")) == 1500
    assert len(dbm.get_paired_trades(U1, "testnet")) >= 1
    assert float(dbm.get_venue_pnl_windows(U1, "testnet")["pnl_windows"]["all"]) == 600.0
    shown = dbm.get_venue_positions(U1, "testnet", limit=2000)
    assert len(shown) == 600 and not [w for w in shown if w["is_open"]]

    _link(SUB_A)                                    # nothing of wallet A was lost
    assert len(dbm.get_analytics_fills(U1, "testnet")) == 10
    assert len(dbm.get_venue_positions(U1, "testnet")) == 2
    _link(None)                                     # unlinked: the old view, everything
    assert len(dbm.get_analytics_fills(U1, "testnet")) == 1510


def test_rows_written_before_the_wallet_was_recorded_stay_visible():
    from src.nadobro.models import database as dbm

    _link(SUB_B)
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
          "fill_price, status, submission_idx) VALUES (%s,2,'BTC-PERP','match','long',1,1,100,100,'filled',7)", U1)
    _exec("INSERT INTO venue_positions (user_id, network, product_id, open_id, realized_pnl, update_ts, is_open) "
          "VALUES (%s,'testnet',2,7,5,now(),false)", U1)
    assert len(dbm.get_analytics_fills(U1, "testnet")) == 1
    assert len(dbm.get_venue_positions(U1, "testnet")) == 1


def test_another_wallets_trades_are_not_credited_to_a_past_session():
    _link(SUB_A)
    known = _session(started_h=30, stopped_h=20, wallet=SUB_A)
    old = _session(started_h=80, stopped_h=70)      # run before the wallet was recorded
    _link(SUB_B)
    at = [time.time() - h * 3600 for h in (25, 75)]
    windows = [_window(9000 + i, sub=SUB_B, realized=-900.0, ts=ts) for i, ts in enumerate(at)]
    client = _flat(SUB_B, [_match(8000 + i, ts=ts) for i, ts in enumerate(at)])
    _sync(client, windows=windows)
    for sid in (known, old):
        row = _one("SELECT total_volume_usd, venue_realized_pnl FROM strategy_sessions WHERE id = %s", sid)
        assert not row["total_volume_usd"] and row["venue_realized_pnl"] is None
    assert _count("trades_testnet") == 2 and _count("venue_positions") == 2


def test_a_lost_link_is_still_recovered_for_the_sessions_own_wallet():
    _link(SUB_A)
    sid = _session(started_h=30, stopped_h=20, wallet=SUB_A)
    ts = time.time() - 25 * 3600
    _sync(_flat(SUB_A, [_match(8100, ts=ts)]), windows=[_window(9100, realized=4.0, ts=ts)])
    row = _one("SELECT total_volume_usd, venue_realized_pnl FROM strategy_sessions WHERE id = %s", sid)
    assert float(row["total_volume_usd"]) == 100.0 and float(row["venue_realized_pnl"]) == 4.0


def test_a_new_session_records_the_wallet_it_runs_on():
    from src.nadobro.models.database import insert_strategy_session

    _link(SUB_A)
    sid = insert_strategy_session({"user_id": U1, "strategy": "mid", "network": "testnet", "product_id": 2})
    assert _one("SELECT subaccount FROM strategy_sessions WHERE id = %s", sid)["subaccount"] == SUB_A[:42]
    _link(None)
    assert insert_strategy_session({"user_id": U1, "strategy": "mid", "network": "testnet"})


def test_an_old_sessions_wallet_is_learned_from_its_own_orders():
    _link(SUB_A)
    sid = _session(started_h=2, stopped_h=1)
    _exec("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES "
          "('engine:testnet:ledger1','filled',%s::jsonb,'0xledger8200')", '{"strategy_session_id": %d}' % sid)
    _sync(_flat(SUB_A, [_match(8200)]))
    assert _one("SELECT subaccount FROM strategy_sessions WHERE id = %s", sid)["subaccount"] == SUB_A


def test_wallet_as_open_position_is_not_settled_with_wallet_bs_fill():
    _link(SUB_A)
    _sync(VenueClient(SUB_A, summary=_summary()))
    _exec("UPDATE positions SET opened_at = now() - interval '1 hour' WHERE user_id = %s", U1)
    _link(SUB_B)
    _sync(VenueClient(SUB_B, matches=[_match(8300, base="-1", price="13000", ts=time.time() - 60)],
                      summary={"cross_positions": []}))
    row = _one("SELECT status, close_realized_pnl FROM positions WHERE user_id = %s", U1)
    assert row["status"] == "closed" and row["close_realized_pnl"] is None


def test_the_same_product_open_on_both_wallets_is_two_positions():
    _link(SUB_A)
    _sync(VenueClient(SUB_A, summary=_summary(size="1", entry="3000")))
    _link(SUB_B)
    _sync(VenueClient(SUB_B, summary=_summary(size="2", entry="4000")))
    rows = _all("SELECT status, size, subaccount FROM positions WHERE user_id = %s ORDER BY id", U1)
    assert [(r["status"], float(r["size"]), r["subaccount"]) for r in rows] == [
        ("closed", 1.0, SUB_A), ("open", 2.0, SUB_B)]


# --- sameproductcontention-8-manual-close-hides-session-loss -----------------

def _live_run(size=0.01, price=60000):
    """A running session that bought ``size`` ten minutes ago."""
    sid = _one("INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, "
               "status) VALUES (%s,'mid',2,'BTC-PERP','testnet', now() - interval '1 hour','running') RETURNING id",
               U1)["id"]
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
          "fill_price, status, order_digest, source, strategy_session_id, filled_at) VALUES "
          "(%s,2,'BTC-PERP','LIMIT_MAKER','long',%s,%s,%s,%s,'filled','0xledgeropen','strategy',%s,"
          "now() - interval '10 minutes')", U1, size, size, price, price, sid)
    return sid


def _close_row(size, price, *, session=None, source="manual"):
    """What close_position / close_all_positions leave behind before the venue match syncs."""
    from src.nadobro.trading.order_intents import link_digest_intent

    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, price, close_price, "
          "status, order_digest, source, strategy_session_id, filled_at) VALUES (%s,2,'BTC-PERP','MARKET_CLOSE',"
          "'short',%s,%s,%s,'closed','0xledgerclose','manual',%s, now() - interval '5 minutes')",
          U1, size, price, price, session)
    assert link_digest_intent("0xledgerclose", "testnet", source=source, strategy_session_id=session, product_id=2)


def _close_match(idx, size, price):
    return _match(idx, base=-size, price=price, digest="0xledgerclose", ts=time.time() - 300)


def _metrics(sid):
    from src.nadobro.models.database import get_session_live_metrics

    return get_session_live_metrics(sid, "testnet", user_id=U1)


def test_a_loss_the_user_closes_by_hand_stays_in_the_session():
    sid = _live_run()
    _close_row(0.01, 59600)
    _write(U1, [_close_match(9001, 0.01, 59600)])
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-4.0) and m["net_base"] == pytest.approx(0.0)
    assert _count("trades_testnet") == 2


def test_a_hand_close_filled_in_parts_is_counted_once_in_full():
    sid = _live_run()
    _close_row(0.01, 59600)
    _write(U1, [_close_match(9002, 0.004, 59600)])      # the rest syncs a round later
    _write(U1, [_close_match(9003, 0.006, 59600)])
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-4.0)
    assert m["volume"] == pytest.approx(600 + 596)
    assert float(_one("SELECT SUM(fill_size) AS s FROM trades_testnet WHERE order_digest = '0xledgerclose'")["s"]
                 ) == pytest.approx(0.01)


def test_a_hand_close_larger_than_the_sessions_own_position_is_not_booked_to_it():
    sid = _live_run(size=0.0032)
    _close_row(0.02785, 59600)
    _write(U1, [_close_match(9004, 0.02785, 59600)])
    m = _metrics(sid)
    assert m["realized_pnl"] == 0.0 and m["net_base"] == pytest.approx(0.0032)


def test_a_strategy_stops_own_close_is_counted_in_its_session():
    sid = _live_run()
    _close_row(0.01, 59600, session=sid, source="strategy")
    _write(U1, [_close_match(9005, 0.01, 59600)])
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-4.0) and m["net_base"] == pytest.approx(0.0)
    assert float(_one("SELECT total_volume_usd AS v FROM strategy_sessions WHERE id = %s", sid)["v"]
                 ) == pytest.approx(1196)


def _hand_close(order_type, idx, size, price, *, digest, filled=None):
    """The user closes ``size`` by hand (Close / typed close, or a limit close) and it fills."""
    from src.nadobro.trading.order_intents import link_digest_intent

    # limit_close_position stores the order side in capitals and tags no digest.
    side, status = ("SELL", "pending") if order_type == "LIMIT_CLOSE" else ("short", "closed")
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, price, status, "
          "order_digest, source, filled_at) VALUES (%s,2,'BTC-PERP',%s,%s,%s,%s,%s,%s,'manual', "
          "CASE WHEN %s = 'closed' THEN now() END)", U1, order_type, side, size, price, status, digest, status)
    if order_type != "LIMIT_CLOSE":
        link_digest_intent(digest, "testnet", source="manual", product_id=2)
    return _match(idx, base=-(filled or size), price=price, digest=digest, ts=time.time())


def _engine_buy(sid, size, price, digest="0xledgeropen2", *, seen_late_s=0):
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
          "fill_price, status, order_digest, source, strategy_session_id, filled_at) VALUES "
          "(%s,2,'BTC-PERP','LIMIT_MAKER','long',%s,%s,%s,%s,'filled',%s,'strategy',%s, now() + %s * interval '1 second')",
          U1, size, size, price, price, digest, sid, seen_late_s)


KINDS = ["MARKET_CLOSE", "LIMIT_CLOSE"]


@pytest.mark.parametrize("first", KINDS)
@pytest.mark.parametrize("one_page", [False, True])
def test_a_position_closed_by_hand_in_two_parts_leaves_its_whole_loss_in_the_session(first, one_page):
    from src.nadobro.models.database import get_session_net_base_by_product

    sid = _live_run()
    a = _hand_close(first, 9010, 0.004, 59600, digest="0xledgerhand1")
    if not one_page:
        _write(U1, [a])
        assert _metrics(sid)["net_base"] == pytest.approx(0.006)
        assert float(get_session_net_base_by_product(sid, "testnet")[2]) == pytest.approx(0.006)
    b = _hand_close("MARKET_CLOSE", 9011, 0.006, 59000, digest="0xledgerhand2")
    _write(U1, [b, a] if one_page else [b])             # the venue pages newest first
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-7.6) and m["net_base"] == pytest.approx(0.0)


@pytest.mark.parametrize("seen_late_s", [0, 60])        # the engine stamps a fill when its poll sees it
@pytest.mark.parametrize("first", KINDS)
def test_a_hand_close_after_the_run_bought_again_is_counted(first, seen_late_s):
    sid = _live_run()
    _write(U1, [_hand_close(first, 9020, 0.01, 60000, digest="0xledgerhand1")])
    _engine_buy(sid, 0.01, 60000, seen_late_s=seen_late_s)
    _write(U1, [_hand_close("MARKET_CLOSE", 9021, 0.01, 59000, digest="0xledgerhand2")])
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-10.0) and m["net_base"] == pytest.approx(0.0)


@pytest.mark.parametrize("kind", KINDS)
def test_a_partial_hand_close_beside_the_users_own_position_stays_manual(kind):
    """The user already held 0.02 when the run started: which one they reduce is unknown."""
    sid = _live_run()
    _exec("UPDATE strategy_sessions SET config_snapshot = '{\"baseline_size\": 0.02}' WHERE id = %s", sid)
    part = _hand_close(kind, 9030, 0.004, 59600, digest="0xledgerhand1", filled=0.003)
    _write(U1, [part])
    _write(U1, [_match(9031, base=-0.001, price=59600, digest="0xledgerhand1", ts=time.time())])
    m = _metrics(sid)
    assert m["realized_pnl"] == 0.0 and m["net_base"] == pytest.approx(0.01)
    assert {(r["source"], r["strategy_session_id"]) for r in _all(
        "SELECT source, strategy_session_id FROM trades_testnet WHERE order_digest = '0xledgerhand1'")
            } == {("manual", None)}


def test_a_resting_limit_close_the_run_has_outgrown_counts_what_it_filled():
    """Placed for 0.01; the run sold 0.005 itself before it filled the other 0.005."""
    sid = _live_run()
    fill = _hand_close("LIMIT_CLOSE", 9041, 0.01, 59000, digest="0xledgerhand1", filled=0.005)
    _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
          "fill_price, status, order_digest, source, strategy_session_id, filled_at) VALUES "
          "(%s,2,'BTC-PERP','LIMIT_MAKER','short',0.005,0.005,60000,60000,'filled','0xledgersell','strategy',%s,"
          "now() - interval '1 minute')", U1, sid)
    _write(U1, [fill])
    m = _metrics(sid)
    assert m["realized_pnl"] == pytest.approx(-5.0) and m["net_base"] == pytest.approx(0.0)


def test_a_position_the_user_limit_closed_gets_its_exit_price():
    """The settlement compared the side with lower-case names only; a limit close stores SELL."""
    from src.nadobro.models.database import settle_closed_manual_positions

    _open_row(size="0.01", entry="60000")
    _write(U1, [_hand_close("LIMIT_CLOSE", 9045, 0.01, 59000, digest="0xledgerhand1")])
    _exec("UPDATE positions SET status = 'closed', closed_at = now() WHERE user_id = %s", U1)
    settle_closed_manual_positions(U1, "testnet")
    row = _one("SELECT close_price, close_realized_pnl FROM positions WHERE user_id = %s", U1)
    assert (float(row["close_price"] or 0), float(row["close_realized_pnl"] or 0)) == pytest.approx((59000, -10))


class _PositionsDenied:
    def __init__(self, mark):
        self.mark = mark

    def get_all_positions(self):
        raise RuntimeError("positions read budget-denied")

    def get_market_price(self, _pid):
        return {"mid": self.mark}

    def get_open_orders(self, *_a, **_k):
        return None


@pytest.mark.parametrize("closed_by", ["user", "engine"])
@pytest.mark.parametrize("row_age_s", [30, 180])        # a fresh row, and one past the staleness limit
def test_a_closed_positions_loss_is_not_counted_twice_while_the_summary_is_throttled(closed_by, row_age_s):
    """unknownoutcomesiblings-02: the summary (gateway) is denied, the fills page (archive) is served."""
    from src.nadobro.trading.live_session import get_live_session_snapshot

    _link(SUB_A)
    sid = _live_run()
    _sync(VenueClient(SUB_A, summary=_summary(size="0.01", entry="60000", pnl="-6")), reason="poll")
    _exec("UPDATE positions SET synced_at = now() - %s * interval '1 second' WHERE user_id = %s", row_age_s, U1)
    if closed_by == "user":
        fill = _hand_close("MARKET_CLOSE", 9050, 0.01, 59400, digest="0xledgerhand1")
    else:
        _close_row(0.01, 59400, session=sid, source="strategy")
        _exec("UPDATE trades_testnet SET filled_at = now() WHERE order_digest = '0xledgerclose'")
        fill = _match(9050, base=-0.01, price=59400, digest="0xledgerclose", ts=time.time())

    def snapshot(mark):
        return get_live_session_snapshot(
            U1, "testnet", dict(_one("SELECT * FROM strategy_sessions WHERE id = %s", sid)),
            state={"notional_usd": 100.0}, client=_PositionsDenied(mark))

    assert snapshot(59400.0)["session_pnl_net"] == pytest.approx(-6.0)     # the fill has not synced yet
    _sync(VenueClient(SUB_A, matches=[fill], summary=None))
    s = snapshot(59400.0)
    assert (s["realized_pnl"], s["unrealized_pnl"], s["net_base"]) == pytest.approx((-6.0, 0.0, 0.0))
    # The engine buys back at 59400: the stop still sees that lot fall.
    _engine_buy(sid, 0.01, 59400)
    s = snapshot(59000.0)
    assert s["session_pnl_net"] == pytest.approx(-10.0) and s["net_base"] == pytest.approx(0.01)


def test_a_fill_the_old_global_index_refuses_does_not_abort_the_sync():
    """accounting-shared-submission-idx: the index swap failed at boot, the old index still stands."""
    from src.nadobro.db import init_db

    _exec("DROP INDEX trades_testnet_user_submission_idx")
    _exec("CREATE UNIQUE INDEX trades_testnet_submission_idx ON trades_testnet (submission_idx) "
          "WHERE submission_idx IS NOT NULL")
    try:
        _write(U1, [_match(555, base="-1", digest="0xledgermaker"), _match(557, digest="0xledgermaker2")])
        _hand_close("LIMIT_CLOSE", 557, 1, 100, digest="0xledgerhand1")
        _exec("UPDATE trades_testnet SET user_id = %s WHERE order_digest = '0xledgerhand1'", U2)
        page = [_match(558, digest="0xledgerz"), _match(557, base="-1", digest="0xledgerhand1"),
                _match(555, digest="0xledgertaker"), _match(554, digest="0xledgery")]
        assert _write(U2, page) == 2
        assert [int(r["submission_idx"]) for r in _all(
            "SELECT submission_idx FROM trades_testnet WHERE user_id = %s AND submission_idx IS NOT NULL "
            "ORDER BY submission_idx", U2)] == [554, 558]
    finally:
        init_db()                                       # the next boot completes the swap
    assert _write(U2, page) >= 1
    assert int(_one("SELECT COUNT(*) AS n FROM trades_testnet WHERE user_id = %s AND submission_idx IS NOT NULL",
                    U2)["n"]) == 4


# --- the fill queue's volume credit ------------------------------------------
# accounting-testnet-fill-counted-mainnet, accounting-limit-close-volume-double,
# accounting-limit-order-expired-after-2h (status promotion, sync-first credit)

@pytest.fixture
def referred():
    """U1 was referred by U2. Returns U1's (total, mainnet, testnet) volume and referral events."""
    _exec("DELETE FROM fill_sync_queue")
    _exec("UPDATE users SET total_trades = 0, total_volume_usd = 0, mainnet_volume_usd = 0, testnet_volume_usd = 0 "
          "WHERE telegram_id = %s", U1)
    code = _one("INSERT INTO invite_codes (code_hash, public_code, code_type, code_prefix, created_by, "
                "referrer_user_id, network) VALUES ('ledgerhash','LEDGERX','referral','LED',%s,%s,'mainnet') "
                "RETURNING id", U2, U2)["id"]
    _exec("INSERT INTO referrals (referrer_user_id, referred_user_id, invite_code_id) VALUES (%s,%s,%s)", U2, U1, code)

    def read():
        u = _one("SELECT total_volume_usd t, mainnet_volume_usd m, testnet_volume_usd te, total_trades n "
                 "FROM users WHERE telegram_id = %s", U1)
        events = _all("SELECT network, volume_usd, trade_count_delta FROM referral_volume_events "
                      "WHERE referred_user_id = %s ORDER BY id", U1)
        return (tuple(round(float(u[k] or 0), 6) for k in ("t", "m", "te")), int(u["n"] or 0),
                [(e["network"], round(float(e["volume_usd"]), 6), int(e["trade_count_delta"])) for e in events])

    yield read
    _exec("DELETE FROM referral_volume_events WHERE referred_user_id = %s", U1)
    _exec("DELETE FROM referrals WHERE referred_user_id = %s", U1)
    _exec("DELETE FROM invite_codes WHERE code_hash = 'ledgerhash'")


def _order(digest, *, network="testnet", order_type="LIMIT", side="long", size=0.1, status="pending"):
    """A resting order as execute_limit_order / limit_close_position leave it."""
    from src.nadobro.models.database import insert_trade
    from src.nadobro.trading.trade_service import _enqueue_fill_sync

    tid = insert_trade({"user_id": U1, "product_id": 2, "product_name": "BTC-PERP", "order_type": order_type,
                        "side": side, "size": size, "price": 60000, "status": status, "order_digest": digest,
                        "source": "manual"}, network=network)
    _enqueue_fill_sync(tid, network, U1, SimpleNamespace(subaccount_hex=SUB_A), digest, 2)
    return tid


def _fill_tick(digest, filled, price=60000.0):
    """One real sync_pending_fills tick; the archive reports ``filled`` base."""
    from unittest.mock import AsyncMock, MagicMock

    from src.nadobro.runtime import scheduler
    from src.nadobro.trading import trade_service
    from src.nadobro.users import user_service
    from src.nadobro.venue import nado_archive

    order = {"digest": digest, "is_filled": filled > 0, "fill_price": price, "fill_size": filled, "fee": 0.0,
             "builder_fee": 0.0, "realized_pnl": 0, "first_fill_ts": int(time.time())}
    client = MagicMock(subaccount_hex=SUB_A)
    client.get_open_orders.return_value = [{"digest": digest}]
    _exec("UPDATE fill_sync_queue SET last_attempt_at = NULL")
    with (
        patch.object(nado_archive, "query_orders_by_digests", return_value={digest: order}),
        patch.object(nado_archive, "query_order_by_digest", return_value=order if filled else None),
        patch.object(nado_archive, "is_archive_rate_limited", return_value=False),
        patch.object(user_service, "get_user_nado_client", return_value=client),
        patch.object(trade_service, "get_user_nado_client", return_value=client),
        patch.object(scheduler, "_notify_limit_order_filled_once", new=AsyncMock()),
    ):
        asyncio.run(scheduler.sync_pending_fills())


def test_a_testnet_fill_is_credited_to_testnet(referred):
    _order("0xledgerq1")
    _fill_tick("0xledgerq1", 0.1)
    assert referred() == ((6000.0, 0.0, 6000.0), 0, [("testnet", 6000.0, 0)])


def test_a_limit_close_is_credited_once(referred):
    _order("0xledgerq2", network="mainnet", order_type="LIMIT_CLOSE", side="SELL")
    _fill_tick("0xledgerq2", 0.1)
    assert referred() == ((6000.0, 6000.0, 0.0), 1, [("mainnet", 6000.0, 1)])


def test_a_limit_close_filled_in_two_halves_is_credited_once(referred):
    _order("0xledgerq3", network="mainnet", order_type="LIMIT_CLOSE", side="SELL")
    _fill_tick("0xledgerq3", 0.05)
    _fill_tick("0xledgerq3", 0.1)
    assert referred() == ((6000.0, 6000.0, 0.0), 1, [("mainnet", 3000.0, 0), ("mainnet", 3000.0, 1)])


@pytest.mark.parametrize("order_type,side", [("LIMIT", "long"), ("LIMIT_CLOSE", "SELL")])
def test_a_fill_the_venue_sync_saw_first_is_still_credited(referred, order_type, side):
    """The credit was derived from the trade row's fill_size, which the sync writes too."""
    tid = _order("0xledgerq4", order_type=order_type, side=side)
    sign = 1 if side == "long" else -1
    _write(U1, [_match(9101, base=sign * 0.04, price=60000, digest="0xledgerq4")])
    row = _one("SELECT status, submission_idx, filled_at FROM trades_testnet WHERE id = %s", tid)
    assert row["status"] == "partially_filled" and int(row["submission_idx"]) == 9101 and row["filled_at"]
    _fill_tick("0xledgerq4", 0.04)
    _write(U1, [_match(9102, base=sign * 0.06, price=60000, digest="0xledgerq4")])
    _fill_tick("0xledgerq4", 0.1)
    assert referred()[0] == (6000.0, 0.0, 6000.0)
    assert _one("SELECT status FROM fill_sync_queue WHERE trade_id = %s", tid)["status"] == "resolved"


def test_a_queue_row_from_before_the_deploy_is_neither_lost_nor_credited_twice(referred):
    half = _order("0xledgerq5")                        # the old code credited the first half
    _exec("UPDATE trades_testnet SET status = 'partially_filled', fill_size = 0.05 WHERE id = %s", half)
    _exec("UPDATE fill_sync_queue SET credited_fill_size = NULL")
    _fill_tick("0xledgerq5", 0.1)
    assert referred()[0][2] == 3000.0
    synced = _order("0xledgerq6")                      # the old sync wrote fill_size, nobody credited it
    _exec("UPDATE trades_testnet SET fill_size = 0.1 WHERE id = %s", synced)
    _exec("UPDATE fill_sync_queue SET credited_fill_size = NULL")
    _fill_tick("0xledgerq6", 0.1)
    assert referred()[0][2] == 9000.0


@pytest.mark.parametrize("order_type,side,before,after", [
    ("LIMIT", "long", "pending", "filled"),
    ("LIMIT", "long", "cancelled", "filled"),           # a false cancel of the old code
    ("LIMIT_CLOSE", "SELL", "pending", "closed"),
])
def test_a_venue_match_promotes_the_status_of_its_order(order_type, side, before, after):
    """accounting-limit-order-expired-after-2h: with nobody polling the order any
    more, the synced fill stayed on a 'pending' row that no total counts."""
    from src.nadobro.models.database import get_analytics_fills

    tid = _order("0xledgerq7", order_type=order_type, side=side, status=before)
    _write(U1, [_match(9103, base=0.1 if side == "long" else -0.1, price=60000, digest="0xledgerq7")])
    assert _one("SELECT status FROM trades_testnet WHERE id = %s", tid)["status"] == after
    assert len(get_analytics_fills(U1, "testnet")) == 1


# --- accounting-desk-volume-skipped-on-sync-race ------------------------------

def _desk_fill(digest, base, price=50000):
    from src.nadobro.engine.types import TradeType
    from src.nadobro.trading import engine_persistence

    with patch.object(engine_persistence, "_resolve_engine_fill_product", return_value=(2, "BTC-PERP")):
        engine_persistence.DbTradeRecorder().record(
            f"desk:{U1}:testnet", "BTC-PERP", TradeType.BUY, base, price, "0", order_id=digest)


def _desk_rows(digest):
    return [(float(r["fill_size"]), r["via_nadobro"]) for r in _all(
        "SELECT fill_size, via_nadobro FROM trades_testnet WHERE order_digest = %s ORDER BY id", digest)]


def test_a_desk_fill_the_venue_sync_recorded_first_is_credited(referred):
    _write(U1, [_match(9201, base=0.1, price=50000, digest="0xledgerdesk1")])
    _desk_fill("0xledgerdesk1", "0.1")
    assert referred() == ((5000.0, 0.0, 5000.0), 1, [("testnet", 5000.0, 1)])
    assert _desk_rows("0xledgerdesk1") == [(0.1, True)]


def test_each_part_of_a_desk_order_is_credited_when_the_sync_runs_in_between(referred):
    _desk_fill("0xledgerdesk2", "0.05")
    _write(U1, [_match(9202, base=0.05, price=50000, digest="0xledgerdesk2")])
    _desk_fill("0xledgerdesk2", "0.05")
    _write(U1, [_match(9203, base=0.05, price=50000, digest="0xledgerdesk2")])
    assert referred()[0] == (5000.0, 0.0, 5000.0)
    assert _desk_rows("0xledgerdesk2") == [(0.05, True), (0.05, True)]


# --- accounting-dn-perp-only-pnl ---------------------------------------------

def _run_with_legs(strategy, products):
    """A finished run that filled one order per product, first leg on product 2."""
    sid = _one("INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, "
               "status, realized_pnl) VALUES (%s,%s,2,'BTC-PERP','testnet', now() - interval '1 hour','stopped', 0.4) "
               "RETURNING id", U1, strategy)["id"]
    for pid in products:
        _exec("INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
              "fill_price, status, order_digest, source, strategy_session_id, filled_at) VALUES "
              "(%s,%s,'P','match','long',1,1,100,100,'filled',%s,'strategy',%s, now())",
              U1, pid, f"0xledgerleg{pid}", sid)
    return sid


def _leg_window(open_id, product_id, realized):
    return {**_window(open_id, product_id=product_id, realized=realized), "open_digest": f"0xledgerleg{product_id}"}


def _attributed_pnl(sid, windows):
    from src.nadobro.models import database as dbm

    dbm.upsert_venue_positions(U1, "testnet", windows)
    dbm.attribute_venue_positions(U1, "testnet")
    return _one("SELECT * FROM strategy_sessions WHERE id = %s", sid)["venue_realized_pnl"]


def test_a_dn_runs_venue_pnl_needs_a_window_for_both_legs():
    """One leg alone is a directional number the hedge has already cancelled."""
    sid = _run_with_legs("dn", (2, 1))
    _exec("UPDATE strategy_sessions SET venue_realized_pnl = -50 WHERE id = %s", sid)     # what the old code stored
    assert _attributed_pnl(sid, [_leg_window(1, 2, -50.0)]) is None
    assert _attributed_pnl(sid, [_leg_window(2, 1, 50.5)]) == pytest.approx(0.5)


def test_other_strategies_keep_the_venue_figure_without_that_check():
    sid = _run_with_legs("grid", (2, 1))
    assert _attributed_pnl(sid, [_leg_window(1, 2, -50.0)]) == pytest.approx(-50.0)


# --- accounting-open-window-pnl-24h ------------------------------------------

DAY = 86_400


def _pnl_windows():
    from src.nadobro.models.database import get_venue_pnl_windows

    return {k: float(v) for k, v in get_venue_pnl_windows(U1, "testnet")["pnl_windows"].items()}


def _see(realized, days_ago, *, is_open=True):
    from src.nadobro.models.database import upsert_venue_positions

    row = {**_window(1, is_open=is_open), "realized_pnl": realized, "update_ts": int(time.time() - days_ago * DAY)}
    assert upsert_venue_positions(U1, "testnet", [row]) == 1


def test_adding_to_a_position_does_not_move_its_old_profit_into_today():
    _see(300.0, 8)              # stored by the old code too: no booking exists for it
    assert _pnl_windows() == {"24h": 0.0, "7d": 0.0, "30d": 300.0, "all": 300.0}
    _see(300.0, 0)              # today's add: nothing realized
    assert _pnl_windows() == {"24h": 0.0, "7d": 0.0, "30d": 300.0, "all": 300.0}


def test_each_partial_close_counts_in_the_period_it_happened():
    _see(300.0, 8)
    _see(250.0, 3)              # -50 three days ago
    _see(260.0, 0.1)            # +10 today
    _see(260.0, 0.1)            # re-read, unchanged
    assert _pnl_windows() == {"24h": 10.0, "7d": -40.0, "30d": 260.0, "all": 260.0}
    _see(265.0, 0.0, is_open=False)
    assert _pnl_windows() == {"24h": 15.0, "7d": -35.0, "30d": 265.0, "all": 265.0}
