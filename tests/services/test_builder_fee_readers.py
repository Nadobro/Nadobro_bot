"""Every view of a fill the venue confirmed shows the fee the run's result counts.

The engine recorder splits its 1bp builder share out of the fee; the venue sync then writes
the whole fee and leaves that split behind. A view that added the two showed 1bp too much
per fill. Real recorder, sync and database."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")

UID, NET, PID = 990_893, "mainnet", 2
SIZE, FEE, X18 = 0.08, 3.44, 10 ** 18                     # $8,000 at 4.3bp, builder share included
OPENED = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)


@pytest.fixture
def engine_fill(monkeypatch):
    from src.nadobro.db import execute, init_db
    from src.nadobro.engine.types import TradeType
    from src.nadobro.trading import engine_persistence as ep
    from src.nadobro.venue import nado_sync

    def clean():
        for table in ("trades_mainnet", "positions", "strategy_sessions"):
            execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        execute("DELETE FROM users WHERE telegram_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xbuilderfee%%'")

    init_db()
    clean()
    execute("INSERT INTO users (telegram_id) VALUES (%s)", (UID,))
    monkeypatch.setattr(ep, "_resolve_engine_fill_product", lambda *_a: (PID, "BTC-PERP"))

    def fill(n, buy, price, strategy, minutes):
        digest, sign, at = f"0xbuilderfee{n}", 1 if buy else -1, OPENED + timedelta(minutes=minutes)
        source = "manual" if strategy == "desk" else "strategy"
        execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s, 'filled', %s::jsonb, %s)",
                (f"t:{digest}", json.dumps({"source": source, "product_id": PID}), digest))
        ep.DbTradeRecorder().record(f"{strategy}:{UID}:{NET}", "BTC-PERP", TradeType.BUY if buy else TradeType.SELL,
                                    SIZE, price, FEE, digest, timestamp=at.timestamp())
        nado_sync._write_matches(UID, NET, [{
            "submission_idx": str(990_893_000 + n), "product_id": PID, "product_name": "BTC-PERP", "digest": digest,
            "base_filled": str(round(sign * SIZE * 1e9) * 10 ** 9),
            "quote_filled": str(round(-sign * SIZE * price * 1e9) * 10 ** 9),
            "fee": str(round(FEE * X18)), "builder_fee": str(round(0.80 * X18)), "isolated": False,
            "timestamp": int(at.timestamp()), "order": {"appendix": str(77 << 48 | 10 << 38 | 1)}}])

    yield fill
    clean()


def test_history_and_the_settled_position_count_it_once(engine_fill):
    from src.nadobro.db import execute, query_one
    from src.nadobro.models.database import settle_closed_manual_positions
    from src.nadobro.trading.trade_service import compute_round_trips

    engine_fill(1, True, 100_000.0, "desk", 1)
    engine_fill(2, False, 100_000.0, "desk", 30)
    (trip,) = compute_round_trips(UID, NET)
    assert trip["fees"] == pytest.approx(2 * FEE)         # was 2 * (3.44 + 0.80)

    execute("INSERT INTO positions (user_id, network, product_id, pair, side, size, avg_entry_price, opened_at, closed_at, status) "
            "VALUES (%s, %s, %s, 'BTC-PERP', 'long', %s, 100000, %s, now(), 'closed')", (UID, NET, PID, SIZE, OPENED))
    settle_closed_manual_positions(UID, NET)
    row = query_one("SELECT metadata->>'close_fees' AS fees FROM positions WHERE user_id = %s", (UID,))
    assert float(row["fees"]) == pytest.approx(FEE)


def test_the_markout_grade_counts_it_once(engine_fill):
    from src.nadobro.db import execute
    from src.nadobro.trading import markout_scorer

    execute("INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, status) "
            "VALUES (%s, 'grid', 2, 'BTC', %s, %s, 'running')", (UID, NET, OPENED))
    engine_fill(3, True, 100_000.0, "grid", 1)
    (row,) = [r for r in markout_scorer.select_ungraded_fills(NET) if r["user_id"] == UID]
    assert markout_scorer._fee_bp(row) == pytest.approx(8.6)      # a round trip at 4.3bp
