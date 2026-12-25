"""CLICK-PATH: opening the Alpha Agent card must not wait on the venue. The bots' own pages:
test_taps_bots.py and test_market_maker_taps.py."""
from __future__ import annotations

from unittest.mock import MagicMock

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import strategy_handler
from src.nadobro.models.database import UserRow
from src.nadobro.users import user_service


def test_cached_user_balance_never_hits_the_gateway(monkeypatch):
    strategy_handler._balance_cache.clear()
    client = MagicMock()
    client.get_balance.return_value = {"exists": True, "balances": {0: 10.0}}
    monkeypatch.setattr(strategy_handler, "get_user_readonly_client", lambda tid: client)
    assert strategy_handler._cached_user_balance(1)["exists"] is True
    client.get_balance.assert_called_once_with(cache_only=True)


def test_cached_user_balance_warms_off_thread_on_pending(monkeypatch):
    strategy_handler._balance_cache.clear()
    client = MagicMock()
    client.get_balance.return_value = {"exists": False, "balances": {}, "pending": True}
    warm = MagicMock()
    monkeypatch.setattr(strategy_handler, "get_user_readonly_client", lambda tid: client)
    monkeypatch.setattr("src.nadobro.handlers.home_card._warm_balance_async", warm)
    assert strategy_handler._cached_user_balance(1) == {}
    warm.assert_called_once_with(client)


def test_preview_skips_on_chain_signer_check(monkeypatch):
    user = UserRow({
        "telegram_id": 1,
        "main_address": "0x" + "1" * 40,
        "linked_signer_address": "0x" + "2" * 40,
        "encrypted_linked_signer_pk": "pk",
        "network_mode": "mainnet",
    })
    ro = MagicMock()
    monkeypatch.setattr(user_service, "get_user", lambda tid: user)
    monkeypatch.setattr(user_service, "get_user_readonly_client", lambda *a, **k: ro)
    ready, _msg = user_service.ensure_active_wallet_ready(1, verify_on_chain=False)
    assert ready is True
    ro.verify_linked_signer.assert_not_called()
