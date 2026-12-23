"""Per-user cache invalidation guard.

Regression test for the scaling bug where ``switch_network`` and
``remove_user_private_key`` called ``clear_client_cache()`` and
``_readonly_cache.clear()`` with no arguments, evicting **every** user's cached
SDK session whenever any single user changed network or unlinked. The fix
introduces ``_invalidate_user_caches`` which targets only the active user's
entries; the test verifies a sibling cache entry survives the operation.
"""
from __future__ import annotations

from _stubs import install_test_stubs

install_test_stubs()

import pytest

from src.nadobro.venue import nado_client

from src.nadobro.users import user_service


def _seed_two_users():
    """Plant cache rows for two different wallets so we can prove the second
    survives when the first is invalidated.
    """
    addr_a = "0xaaaa000000000000000000000000000000000000"
    addr_b = "0xbbbb000000000000000000000000000000000000"
    # NadoClient cache keys are ``f"{addr.lower()}_{network}"``.
    nado_client._client_cache[f"{addr_a}_mainnet"] = object()
    nado_client._client_cache[f"{addr_a}_testnet"] = object()
    nado_client._client_cache[f"{addr_b}_mainnet"] = object()
    # Readonly cache keys live in user_service: ``"ro:<addr>:<network>"``.
    user_service._readonly_cache[f"ro:{addr_a}:mainnet"] = {"client": object(), "ts": 1.0}
    user_service._readonly_cache[f"ro:{addr_b}:mainnet"] = {"client": object(), "ts": 1.0}
    return addr_a, addr_b


def test_invalidate_user_caches_only_clears_target_address(monkeypatch):
    addr_a, addr_b = _seed_two_users()
    monkeypatch.setattr(
        "src.nadobro.venue.nado_sync.clear_cache", lambda *_a, **_k: None, raising=False,
    )
    user_service._invalidate_user_caches(addr_a, telegram_id=1)
    assert f"{addr_a}_mainnet" not in nado_client._client_cache
    assert f"{addr_a}_testnet" not in nado_client._client_cache
    assert f"ro:{addr_a}:mainnet" not in user_service._readonly_cache
    # User B's entries MUST survive — the scaling bug was that they did not.
    assert f"{addr_b}_mainnet" in nado_client._client_cache
    assert f"ro:{addr_b}:mainnet" in user_service._readonly_cache


def test_invalidate_user_caches_handles_missing_address(monkeypatch):
    """If the user was already unlinked (address is None), the helper must
    not touch any cache entries.
    """
    monkeypatch.setattr(
        "src.nadobro.venue.nado_sync.clear_cache", lambda *_a, **_k: None, raising=False,
    )
    nado_client._client_cache["0xdead_mainnet"] = object()
    user_service._invalidate_user_caches(None, telegram_id=2)
    assert "0xdead_mainnet" in nado_client._client_cache


@pytest.mark.parametrize("how", ["revoke", "relink"])
def test_a_replaced_signers_clients_are_dropped(monkeypatch, how):
    """secrets-revoked-signer-cached: signing clients are cached under the SIGNER's
    address and hold its decrypted key; clearing by wallet address missed them."""
    from types import SimpleNamespace

    from src.nadobro.strategy import bot_runtime

    wallet, old, new, other = ("0x" + c * 40 for c in "1234")
    user = SimpleNamespace(main_address=wallet, linked_signer_address=old)
    p = monkeypatch.setattr
    p(nado_client, "_client_cache", {})
    p(nado_client, "_NADO_CLIENT_CACHE", {})
    p(user_service, "get_user", lambda _u: user)

    def _execute(_sql, params=()):
        user.linked_signer_address = params[1] if len(params) > 1 else None

    p(user_service, "execute", _execute)
    p(user_service, "wallet_change_refusal", lambda *_a: None)
    p(bot_runtime, "prepare_wallet_removal", lambda _u: "")
    p("src.nadobro.users.audit_log.record_audit_event", lambda *_a, **_k: None)
    p("src.nadobro.venue.nado_sync.clear_cache", lambda *_a, **_k: None, raising=False)
    for signer in (old, new, other):
        for net in ("mainnet", "testnet"):
            client = SimpleNamespace(address=signer)
            nado_client._client_cache[nado_client._cache_key_for(signer, net)] = client
            nado_client._NADO_CLIENT_CACHE[("signer", f"digest-{signer}", net)] = client

    if how == "revoke":
        assert user_service.remove_user_private_key(1)[0] is True
    else:
        user_service.save_linked_signer(1, wallet, new, b"ciphertext")
    held = {c.address for cache in (nado_client._client_cache, nado_client._NADO_CLIENT_CACHE) for c in cache.values()}
    assert held == {new, other}
