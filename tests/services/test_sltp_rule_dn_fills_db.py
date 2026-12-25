"""DN-1 against a REAL Postgres: which recorded fills make up a Delta Neutral run's result.

The engine's recorder, the venue sync and the bot's own close all write fills of one run;
the user's trades on the Nado site land beside them. Rail over these figures:
tests/strategy/test_sltp_rule_dn.py.
"""
from __future__ import annotations

import os
import time

import pytest

UID, NET, PERP, SPOT, X18 = 990_301, "testnet", 2, 3, 10 ** 18
TABLES = ("trades_testnet", "strategy_sessions")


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


@pytest.fixture
def run(monkeypatch):
    from src.nadobro.db import execute, init_db, query_one
    from src.nadobro.trading import engine_persistence as ep
    from src.nadobro.venue import nado_sync

    pair = {"product": "BTC", "spot_product_id": SPOT, "perp_product_id": PERP}
    for target in ("src.nadobro.venue.product_catalog.get_dn_pair", "src.nadobro.config.get_dn_pair"):
        monkeypatch.setattr(target, lambda *a, **k: dict(pair), raising=False)
    monkeypatch.setattr("src.nadobro.config.get_product_name", lambda pid, **k: f"P{pid}")
    monkeypatch.setattr(ep, "_resolve_engine_fill_product",
                        lambda _s, name, _n: (SPOT, "KBTC") if "USDT0" in name else (PERP, "BTC-PERP"))

    def wipe():
        nado_sync.clear_cache()
        for table in TABLES:
            execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE %s", ("0xdnrule%",))

    init_db()
    wipe()
    execute("INSERT INTO users (telegram_id) VALUES (%s) ON CONFLICT DO NOTHING", (UID,))
    sid = query_one(
        "INSERT INTO strategy_sessions (user_id, network, strategy, product_id, product_name, status, started_at) "
        "VALUES (%s, %s, 'dn', %s, 'BTC', 'running', now() - interval '1 hour') RETURNING id", (UID, NET, PERP))["id"]
    yield int(sid)
    wipe()
    execute("DELETE FROM users WHERE telegram_id = %s", (UID,))


def _record(sid, market, side, base, price, fee, digest):
    """One engine fill, as the executor books it."""
    from src.nadobro.engine.types import TradeType
    from src.nadobro.trading.engine_persistence import DbTradeRecorder
    from src.nadobro.trading.order_intents import link_digest_intent

    link_digest_intent(digest, NET, source="strategy", strategy_session_id=sid, product_id=PERP)
    DbTradeRecorder().record(f"dn:{UID}:{NET}", market, TradeType.BUY if side == "buy" else TradeType.SELL,
                             base, price, fee, digest)


def _venue(idx, product_id, base, price, fee, digest):
    """The venue's own record of a fill. Its quote is what moved: the fee is inside it."""
    from src.nadobro.venue.nado_sync import _write_matches

    _write_matches(UID, NET, [{
        "submission_idx": str(idx), "product_id": product_id, "digest": digest, "isolated": product_id == PERP,
        "base_filled": str(round(base * X18)), "quote_filled": str(round((-base * price - fee) * X18)),
        "fee": str(round(fee * X18)), "timestamp": int(time.time()),
    }])


class Venue:
    def __init__(self, spot, perp):
        self.prices = {SPOT: spot, PERP: perp}

    def get_market_price(self, pid):
        return {"mid": self.prices[pid], "bid": self.prices[pid], "ask": self.prices[pid]}


def _result(sid, spot=100.0, perp=100.0, funding=0.0):
    from src.nadobro.trading.live_session import get_dn_run_result

    session = {"id": sid, "strategy": "dn", "product_id": PERP, "product_name": "BTC", "total_funding_paid": funding}
    return get_dn_run_result(UID, NET, session, state={"strategy": "dn", "fixed_margin_usd": 200.0},
                             client=Venue(spot, perp))


def _open_hedge(sid):
    _record(sid, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot")
    _record(sid, "BTC-PERP", "sell", 2, 100, 0.1, "0xdnruleperp")


def test_a_hedge_reads_flat_before_and_after_the_venue_confirms_its_fills(run):
    _open_hedge(run)
    for confirmed in (False, True):
        if confirmed:
            _venue(9101, SPOT, 2, 100, 0.1, "0xdnrulespot")
        res = _result(run, spot=105.0, perp=105.0)
        assert res["session_pnl"] == pytest.approx(0.0) and res["fees"] == pytest.approx(0.2)
        assert res["session_pnl_pct_net"] == pytest.approx(-0.1) and res["position_value"] == pytest.approx(420.0)
    _venue(9102, PERP, -2, 100, 0.1, "0xdnruleperp")
    assert _result(run, 105.0, 105.0)["session_pnl_net"] == pytest.approx(-0.2)


def test_all_cycles_count_with_what_is_realized_and_what_is_open(run):
    _open_hedge(run)
    _record(run, "BTC-USDT0", "sell", 2, 98, 0.1, "0xdnrulespot2")
    _record(run, "BTC-PERP", "buy", 2, 99, 0.1, "0xdnruleperp2")
    _record(run, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot3")
    _record(run, "BTC-PERP", "sell", 2, 100, 0.1, "0xdnruleperp3")
    res = _result(run, spot=101.0, perp=100.0, funding=0.5)
    assert res["realized_pnl"] == pytest.approx(-2.0) and res["unrealized_pnl"] == pytest.approx(2.0)
    assert res["session_pnl"] == pytest.approx(-0.5) and res["session_pnl_net"] == pytest.approx(-1.1)
    assert res["volume"] == pytest.approx(1194.0)


def test_the_users_own_trades_on_the_nado_site_are_not_the_runs(run):
    _open_hedge(run)
    _venue(9111, PERP, 5, 100, 1.0, "0xdnruleown")         # no order of the bot: inside the run's time window
    res = _result(run, spot=120.0, perp=120.0)
    assert res["session_pnl"] == pytest.approx(0.0) and res["fees"] == pytest.approx(0.2)


def test_a_close_and_the_venues_fill_of_it_count_once(run):
    from src.nadobro.db import execute
    from src.nadobro.trading.order_intents import link_digest_intent

    _open_hedge(run)
    link_digest_intent("0xdnruleclose", NET, source="dn", strategy_session_id=run, product_id=SPOT)
    _venue(9121, SPOT, -2, 100, 0.1, "0xdnruleclose")
    execute(
        "INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
        "fill_price, status, order_digest, source, strategy_session_id, filled_at) "
        "VALUES (%s, %s, 'KBTC', 'MARKET_CLOSE', 'short', 2, 2, 100, 100, 'closed', %s, 'dn', %s, now())",
        (UID, SPOT, "0xdnruleclose", run))
    res = _result(run, spot=110.0, perp=110.0)
    assert res["session_pnl"] == pytest.approx(-20.0) and res["position_value"] == pytest.approx(220.0)


def test_a_fill_without_a_market_makes_the_result_unknown(run):
    from src.nadobro.db import execute

    _open_hedge(run)
    execute("UPDATE trades_testnet SET product_id = 0 WHERE user_id = %s AND order_digest = '0xdnrulespot'", (UID,))
    assert _result(run) is None


def test_a_leg_whose_fill_is_not_recorded_yet_makes_the_result_unknown(run):
    """A lost or late record of the short left the spot leg alone in the result: a 6%
    drop read -$12 on a hedge that had lost nothing. The venue's record brings it back."""
    from src.nadobro.db import execute
    from src.nadobro.trading.engine_persistence import DbTradeRecorder

    _record(run, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot")
    DbTradeRecorder().link_placement(f"dn:{UID}:{NET}", "0xdnruleperp")
    assert _result(run, spot=94.0, perp=94.0) is None
    _venue(9131, PERP, -2, 100, 0.1, "0xdnruleperp")
    assert _result(run, spot=94.0, perp=94.0)["session_pnl_net"] == pytest.approx(-0.2)
    # An order that never filled does not switch the stop off for the rest of the run.
    DbTradeRecorder().link_placement(f"dn:{UID}:{NET}", "0xdnrulenofill")
    assert _result(run) is None
    execute("UPDATE order_intents SET updated_at = now() - interval '11 minutes' WHERE order_digest = '0xdnrulenofill'")
    assert _result(run)["session_pnl_net"] == pytest.approx(-0.2)


def test_a_leg_the_sync_saw_before_its_tag_is_still_the_runs(run):
    """The indexer can show a fill before the placement has tagged its order. The row was
    marked as the user's own trade for good, and a 6% drop read -$12 on a sound hedge."""
    from src.nadobro.db import query_one
    from src.nadobro.trading.engine_persistence import DbTradeRecorder

    _record(run, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot")
    _venue(9141, PERP, -2, 100, 0.1, "0xdnruleperp")
    assert query_one("SELECT via_nadobro FROM trades_testnet WHERE order_digest = '0xdnruleperp'")["via_nadobro"] is False
    DbTradeRecorder().link_placement(f"dn:{UID}:{NET}", "0xdnruleperp")
    assert _result(run, spot=94.0, perp=94.0)["session_pnl_net"] == pytest.approx(-0.2)


def test_a_leg_whose_placement_tag_was_lost_is_still_the_runs(run):
    from src.nadobro.engine.types import TradeType
    from src.nadobro.trading.engine_persistence import DbTradeRecorder

    _record(run, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot")
    _venue(9142, PERP, -2, 100, 0.1, "0xdnruleperp")
    DbTradeRecorder().record(f"dn:{UID}:{NET}", "BTC-PERP", TradeType.SELL, 2, 100, 0.1, "0xdnruleperp")
    assert _result(run, spot=94.0, perp=94.0)["session_pnl_net"] == pytest.approx(-0.2)


def _close_as_a_rebuild_does(sid, *, perp_fill):
    """What close_delta_neutral_legs leaves behind: the perp close is a 'manual' row."""
    from src.nadobro.db import execute
    from src.nadobro.trading.order_intents import link_digest_intent
    from src.nadobro.trading.trade_service import _record_close_in_db

    link_digest_intent("0xdnruleclose", NET, source="dn_rebuild_reconcile", strategy_session_id=sid, product_id=PERP)
    _record_close_in_db(UID, PERP, 2, 2, "long", None, fill_price=100, network=NET, fill_data=perp_fill,
                        order_digest="0xdnruleclose", strategy_session_id=sid)
    execute(
        "INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
        "fill_price, fill_fee, status, order_digest, source, strategy_session_id, filled_at) VALUES "
        "(%s, %s, 'KBTC', 'MARKET', 'short', 2, 2, 100, 100, 0.1, 'filled', '0xdnrulesell', 'dn_rebuild_reconcile', %s, now())",
        (UID, SPOT, sid))


@pytest.mark.parametrize("known", [True, False])
def test_a_rebuild_in_the_middle_of_a_run_does_not_unbalance_the_result(run, known):
    """A rebuilt controller closes the old hedge and opens a new one. Until the sync saw the
    perp close, the result held two shorts against one spot leg: +6% read -$12."""
    _open_hedge(run)
    _venue(9151, SPOT, 2, 100, 0.1, "0xdnrulespot")
    _venue(9152, PERP, -2, 100, 0.1, "0xdnruleperp")
    _close_as_a_rebuild_does(run, perp_fill={"fill_price": 100, "fill_size": 2, "fee": 0.1} if known else None)
    _record(run, "BTC-USDT0", "buy", 2, 100, 0.1, "0xdnrulespot3")
    _record(run, "BTC-PERP", "sell", 2, 100, 0.1, "0xdnruleperp3")
    before = _result(run, spot=106.0, perp=106.0)
    if known:
        assert before["session_pnl_net"] == pytest.approx(-0.6) and before["volume"] == pytest.approx(1200.0)
    else:
        assert before is None
    _venue(9153, PERP, 2, 100, 0.1, "0xdnruleclose")
    after = _result(run, spot=106.0, perp=106.0)
    assert after["session_pnl_net"] == pytest.approx(-0.6) and after["volume"] == pytest.approx(1200.0)


def test_a_spot_sale_without_a_confirmed_fill_makes_the_result_unknown(run):
    from src.nadobro.db import execute

    _open_hedge(run)
    execute(
        "INSERT INTO trades_testnet (user_id, product_id, product_name, order_type, side, size, status, source, "
        "strategy_session_id, created_at) VALUES (%s, %s, 'KBTC', 'MARKET', 'short', 2, 'pending', 'dn', %s, now())",
        (UID, SPOT, run))
    assert _result(run) is None


def test_the_runs_own_fill_counts_even_when_its_time_is_before_the_start(run):
    """Venue times are whole seconds: a leg that filled in the second the run started is
    stamped before it."""
    from src.nadobro.db import execute

    _open_hedge(run)
    execute("UPDATE trades_testnet SET filled_at = (SELECT started_at - interval '1 second' FROM strategy_sessions "
            "WHERE id = %s) WHERE order_digest = '0xdnruleperp'", (run,))
    assert _result(run, spot=94.0, perp=94.0)["session_pnl_net"] == pytest.approx(-0.2)


def test_a_stop_closes_only_what_the_run_opened(run):
    """Trades the user makes on the Nado site during the run are booked to it. They may
    lower what the run holds, never add to it: a stop sold the user's own coins."""
    from src.nadobro.trading.trade_service import _dn_session_owned_base

    _open_hedge(run)
    _venue(9161, SPOT, 1, 100, 0.1, "0xdnruleown1")
    _venue(9162, PERP, -5, 100, 0.1, "0xdnruleown2")
    assert _dn_session_owned_base(run, NET) == {SPOT: 2, PERP: -2}
    _venue(9163, SPOT, -1.5, 100, 0.1, "0xdnruleown3")      # sold 0.5 more than they had bought
    _venue(9164, PERP, 9, 100, 0.1, "0xdnruleown4")
    assert _dn_session_owned_base(run, NET) == {SPOT: pytest.approx(1.5), PERP: 0}
