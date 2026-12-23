"""walletrelinkstalestate-vault-pnl-mixed, against a real Postgres.

``vault_lp_events`` was read by user only, so a newly linked wallet showed the
previous wallet's deposits as its own loss.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest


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

_USER = 990077
_WALLET_A = "0x" + "aa" * 32
_WALLET_B = "0x" + "bb" * 32


def _wipe():
    from src.nadobro.db import execute

    execute("DELETE FROM vault_lp_events_mainnet WHERE user_id = %s", (_USER,))
    execute("DELETE FROM bot_state WHERE key LIKE %s", (f"vault_%{_USER}%",))


class _Client:
    _initialized = True

    def __init__(self, subaccount, lp_balance):
        self.subaccount_hex = subaccount
        self.lp_balance = lp_balance

    def get_balance(self):
        return {"exists": True, "balances": {0: 100.0}}

    def resolve_nlp_product_id(self):
        return 11

    def get_max_nlp_mintable(self, **_k):
        return {"ok": True, "max_mintable_usdt0": 100.0}

    def get_nlp_position(self):
        return {
            "lp_balance": self.lp_balance, "lp_value_usdt0": self.lp_balance, "nav_usdt0": 1.0,
            "balance_known": True, "position_known": True, "unlocked_known": True,
            "lp_unlocked": self.lp_balance, "lp_locked": 0.0,
        }


class _User:
    class network_mode:  # noqa: N801 - mirrors the enum attr shape
        value = "mainnet"


@pytest.fixture
def vault(monkeypatch):
    from src.nadobro.db import init_db
    from src.nadobro.vault import nlp_vault_service as svc

    init_db()
    _wipe()
    archive = {
        _WALLET_A: {"events": [], "txs": [{
            "submission_idx": "501", "timestamp": 1_700_000_000,
            "tx": {"mint_nlp": {"quote_amount": str(5000 * 10**18)}},
        }]},
        _WALLET_B: {"events": [], "txs": []},
    }
    holder = {"client": None, "archive": archive}
    monkeypatch.setattr(svc, "query_nlp_lp_events", lambda _n, sub, limit=500: archive[sub])
    monkeypatch.setattr(svc, "get_user", lambda *_a: _User())
    monkeypatch.setattr(svc, "get_user_nado_client", lambda *_a: holder["client"])
    monkeypatch.setattr(svc, "get_pool_metrics", lambda *_a, **_k: {})

    def _open(subaccount, lp_balance):
        holder["client"] = _Client(subaccount, lp_balance)
        return svc.get_user_vault_snapshot(_USER)

    _open.archive = archive
    yield _open
    _wipe()


def test_a_newly_linked_wallet_does_not_inherit_the_old_wallets_deposits(vault):
    snap_a = vault(_WALLET_A, 5_100.0)
    assert snap_a["all_time_earned_usdt0"] == pytest.approx(100.0)

    snap_b = vault(_WALLET_B, 0.0)
    assert snap_b["all_time_earned_usdt0"] == 0.0
    assert snap_b["unrealized_pnl_usdt0"] == 0.0

    assert vault(_WALLET_A, 5_100.0)["all_time_earned_usdt0"] == pytest.approx(100.0)


def test_rows_written_before_the_deploy_are_claimed_by_the_right_wallet(vault):
    """Old rows carry no wallet. The first sync after the deploy stamps them;
    they are never dropped (a false gain) and never given to another wallet."""
    from src.nadobro.db import execute

    execute(
        """INSERT INTO vault_lp_events_mainnet
           (user_id, event_type, quote_usdt0, nlp_amount, submission_idx, event_ts)
           VALUES (%s, 'mint', 5000, 5000, '501', %s)""",
        (_USER, datetime.now(timezone.utc)),
    )
    assert vault(_WALLET_B, 0.0)["all_time_earned_usdt0"] == 0.0
    assert vault(_WALLET_A, 5_100.0)["all_time_earned_usdt0"] == pytest.approx(100.0)


def test_pnl_is_unknown_until_the_wallets_history_was_read_once(vault):
    """The archive returned nothing usable: "no deposits found" would show the
    whole position as profit."""
    vault.archive[_WALLET_A] = {"ok": False, "events": [], "txs": []}
    snap = vault(_WALLET_A, 5_100.0)
    assert snap["pnl_known"] is False
    assert snap["all_time_earned_usdt0"] == 0.0


def test_a_failed_archive_read_is_flagged(monkeypatch):
    from src.nadobro.venue import nado_archive

    monkeypatch.setattr(nado_archive, "_post", lambda *_a, **_k: None)
    assert nado_archive.query_nlp_lp_events("mainnet", _WALLET_A)["ok"] is False
