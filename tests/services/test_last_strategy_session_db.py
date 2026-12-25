"""The mode a user ran last, read from a real Postgres (skipped without one)."""
import os

import pytest

from src.nadobro.models.database import execute, get_last_strategy_session

USER = 990077
MODES = ("grid", "mid", "rgrid", "dgrid")

pytestmark = pytest.mark.skipif(
    not (os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL")), reason="no Postgres")


@pytest.fixture(autouse=True)
def _own_rows():
    from src.nadobro.db import init_db

    init_db()
    execute("DELETE FROM strategy_sessions WHERE user_id = %s", (USER,))
    yield
    execute("DELETE FROM strategy_sessions WHERE user_id = %s", (USER,))


def _run(strategy, day, network="mainnet", product="BTC-PERP", status="stopped"):
    execute(
        "INSERT INTO strategy_sessions (user_id, strategy, product_name, network, status, started_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)", (USER, strategy, product, network, status, f"2026-12-{day:02d}"))


def test_the_newest_run_of_the_four_modes_on_this_network():
    assert get_last_strategy_session(USER, "mainnet", MODES) is None
    _run("mid", 3, product="ETH-PERP")
    _run("grid", 1)
    _run("vol", 5)
    _run("dgrid", 6, network="testnet")
    last = get_last_strategy_session(USER, "mainnet", MODES)
    assert (last["strategy"], last["product_name"]) == ("mid", "ETH-PERP")
    assert get_last_strategy_session(USER, "testnet", MODES)["strategy"] == "dgrid"
