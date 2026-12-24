"""unknownoutcomesiblings-07 against a REAL Postgres: the row of an order whose reply was
lost is really stored, queued for the fill sync, and found again by the resend guard."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest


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
UID, NET, PID = 990_311, "mainnet", 2
LOST = {"success": False, "outcome_unknown": True, "digest": "0xorderslost",
        "error": "The exchange did not confirm this order, so it may have gone through."}


class _Venue:
    subaccount_hex = "0x" + "cc" * 32

    def __init__(self):
        self.sent = 0

    def _send(self, *_a, **_k):
        self.sent += 1
        return dict(LOST)

    place_market_order = place_limit_order = _send

    def get_market_price(self, _pid):
        return {"bid": 60_000.0, "ask": 60_000.0, "mid": 60_000.0}

    def get_all_positions(self, refresh=False):
        return [{"product_id": PID, "signed_amount": 0.02, "product_name": "BTC-PERP"}]


@pytest.mark.parametrize("kind,order_type", [("market", "market"), ("limit", "limit"),
                                             ("close", "MARKET_CLOSE"), ("limit_close", "LIMIT_CLOSE")])
def test_a_lost_order_is_stored_queued_and_not_sent_again(monkeypatch, kind, order_type):
    from src.nadobro.db import execute, init_db, query_all
    from src.nadobro.trading import trade_service as ts
    from src.nadobro.users import settings_service as ss

    init_db()

    def _wipe():
        for t in ("trades_mainnet", "fill_sync_queue"):
            execute(f"DELETE FROM {t} WHERE user_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest = %s", (LOST["digest"],))

    venue, p = _Venue(), monkeypatch.setattr
    p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value=NET)))
    p(ts, "get_user_nado_client", lambda *a, **k: venue)
    p(ts, "validate_trade", lambda *a, **k: (True, ""))
    p(ts, "_builder_route_payload", lambda *a, **k: {})
    p(ts, "get_product_id", lambda *a, **k: PID)
    p(ts, "get_product_name", lambda *a, **k: "BTC-PERP")
    p(ts, "get_product_min_quote_notional_usd", lambda *a, **k: 100.0)
    p(ts, "is_product_isolated_only", lambda *a, **k: False)
    p(ts, "is_product_id_isolated_only", lambda *a, **k: False)
    p(ts, "_resolve_fill_data", lambda *a, **k: None)
    p(ts, "_POSITION_SETTLE_SECONDS", 0.0)
    p(ss, "get_user_settings", lambda *a, **k: (NET, {"default_leverage": 3}))
    calls = {
        "market": lambda: ts.execute_market_order(UID, "BTC", 0.01, True, network=NET),
        "limit": lambda: ts.execute_limit_order(UID, "BTC", 0.01, 59_000.0, True, network=NET),
        "close": lambda: ts.close_position(UID, "BTC", size=0.01, network=NET, cancel_open_orders=False),
        "limit_close": lambda: ts.limit_close_position(UID, "BTC", 65_000.0, 0.01),
    }
    _wipe()
    try:
        first, again = calls[kind](), calls[kind]()
        assert first["outcome_unknown"] is True and again["pending"] is True and venue.sent == 1
        (row,) = query_all("SELECT * FROM trades_mainnet WHERE user_id = %s", (UID,))
        assert (row["id"], row["status"], row["order_digest"], row["order_type"]) == (
            first["trade_id"], "pending", LOST["digest"], order_type)
        (queued,) = query_all("SELECT * FROM fill_sync_queue WHERE user_id = %s", (UID,))
        assert (queued["trade_id"], queued["order_digest"], queued["status"]) == (row["id"], LOST["digest"], "pending")
    finally:
        _wipe()
