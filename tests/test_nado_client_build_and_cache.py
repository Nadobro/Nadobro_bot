"""Signing-client construction (infra-06, infra-11).

infra-06: the SDK swallows a failed ``get_contracts`` and hands back a client with
no endpoint address, chain id or trigger client. The bot cached that object for
the life of the process, so the user could neither trade nor cancel until restart.

infra-11: the client was built while holding the process-wide cache lock, and the
contracts lookup had no HTTP timeout, so one stuck socket blocked every user.

Real SDK objects are used throughout; only the network calls are replaced.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from eth_account import Account
from nado_protocol.engine_client import EngineClient

from src.nadobro.venue import gateway_budget
from src.nadobro.venue import nado_client as nc

MAIN = "0x" + "11" * 20
CONTRACTS = SimpleNamespace(endpoint_addr="0x" + "22" * 20, chain_id="57073")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # The simulated 429s must not open the process-wide breaker for other tests.
    monkeypatch.setattr(gateway_budget, "_gateway_rl", {})
    nc.clear_nado_client_cache()
    nc._client_cache.clear()
    contracts = getattr(nc, "_NETWORK_CONTRACTS", None)
    if contracts is not None:
        monkeypatch.setattr(nc, "_NETWORK_CONTRACTS", {})
        monkeypatch.setattr(nc, "_CONTRACTS_RETRY_AT", {})
        monkeypatch.setattr(nc, "_CONTRACTS_RETRY_COOLDOWN_SECONDS", 0.0)
    yield
    nc.clear_nado_client_cache()
    nc._client_cache.clear()


def _key() -> str:
    return Account.create().key.hex()


def test_failed_contracts_lookup_is_not_cached_and_next_call_recovers(monkeypatch):
    calls = []

    def get_contracts(self):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    key = _key()

    broken = nc.get_nado_client(key, "mainnet", main_address=MAIN)
    assert broken._initialized is False, "a client that cannot sign must not look ready"

    client = nc.get_nado_client(key, "mainnet", main_address=MAIN)
    ctx = client.client.context
    assert client._initialized is True
    assert ctx.engine_client.chain_id == 57073
    assert ctx.engine_client.endpoint_addr == CONTRACTS.endpoint_addr
    assert ctx.trigger_client is not None
    assert ctx.trigger_client.chain_id == 57073
    assert nc.get_nado_client(key, "mainnet", main_address=MAIN) is client, "a good client is cached"


def test_a_client_that_failed_to_initialize_repairs_itself(monkeypatch):
    """A caller may hold the object across the outage: it must still be able to
    initialize later, so the key may not be wiped by the failed attempt."""
    ok = {"v": False}

    def get_contracts(self):
        if not ok["v"]:
            raise RuntimeError("down")
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    client = nc.get_nado_client(_key(), "testnet", main_address=MAIN)
    assert client._ensure_sdk_client() is False
    ok["v"] = True
    assert client._ensure_sdk_client() is True
    assert client.private_key is None, "the raw key is dropped once the SDK holds it"


def test_contracts_are_looked_up_once_per_network(monkeypatch):
    calls = []

    def get_contracts(self):
        calls.append(self.url)
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    for _ in range(3):
        assert nc.get_nado_client(_key(), "mainnet", main_address=MAIN)._initialized
    assert len(calls) == 1
    assert nc.get_nado_client(_key(), "testnet", main_address=MAIN)._initialized
    assert len(calls) == 2, "each network has its own contracts"


def test_contracts_outage_is_not_hammered(monkeypatch):
    monkeypatch.setattr(nc, "_CONTRACTS_RETRY_COOLDOWN_SECONDS", 60.0)
    calls = []

    def get_contracts(self):
        calls.append(1)
        raise RuntimeError("HTTP 429 Too Many Requests")

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    for _ in range(5):
        assert nc.get_nado_client(_key(), "mainnet", main_address=MAIN)._initialized is False
    assert len(calls) == 1


def test_contracts_lookup_runs_with_a_timeout(monkeypatch):
    seen = {}

    def get_contracts(self):
        seen["timeout"] = getattr(self.session, "_nado_timeout_installed", False)
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    client = nc.get_nado_client(_key(), "mainnet", main_address=MAIN)
    assert seen["timeout"] is True, "an un-timed contracts call can block forever"
    engine = client.client.context.engine_client
    assert getattr(engine._querier.session, "_nado_timeout_installed", False), (
        "the nonce querier owns a second session and needs the timeout too"
    )


def test_a_stuck_first_build_does_not_block_another_user(monkeypatch):
    monkeypatch.setattr(EngineClient, "get_contracts", lambda self: CONTRACTS)
    key_b = _key()
    client_b = nc.get_nado_client(key_b, "mainnet", main_address=MAIN)

    started, release = threading.Event(), threading.Event()

    def stuck(self):
        started.set()
        release.wait(5)
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", stuck)
    # User A's first build is on testnet, whose contracts are not known yet.
    t = threading.Thread(target=nc.get_nado_client, args=(_key(), "testnet", MAIN), daemon=True)
    t.start()
    assert started.wait(5)
    try:
        t0 = time.monotonic()
        assert nc.get_nado_client(key_b, "mainnet", main_address=MAIN) is client_b
        assert time.monotonic() - t0 < 1.0, "a cached lookup waited behind another user's network call"
    finally:
        release.set()
        t.join(5)


def test_concurrent_first_builds_for_one_key_share_one_client(monkeypatch):
    def slow(self):
        time.sleep(0.05)
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", slow)
    key, out = _key(), []
    threads = [
        threading.Thread(target=lambda: out.append(nc.get_nado_client(key, "mainnet", main_address=MAIN)))
        for _ in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(out) == 6 and len({id(c) for c in out}) == 1


def test_a_cache_clear_during_a_build_is_not_undone(monkeypatch):
    """Unlinking a signer while its client is being built must not leave that
    client in the cache afterwards."""
    started, release = threading.Event(), threading.Event()

    def stuck(self):
        started.set()
        release.wait(5)
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", stuck)
    t = threading.Thread(target=nc.get_nado_client, args=(_key(), "mainnet", MAIN), daemon=True)
    t.start()
    assert started.wait(5)
    nc.clear_client_cache(address=MAIN, network="mainnet")
    release.set()
    t.join(5)
    assert not nc._NADO_CLIENT_CACHE


@pytest.mark.parametrize("which", ["main", "signer"])
def test_clear_client_cache_matches_main_and_signer_address(monkeypatch, which):
    monkeypatch.setattr(EngineClient, "get_contracts", lambda self: CONTRACTS)
    key = _key()
    client = nc.get_nado_client(key, "mainnet", main_address=MAIN)
    other = nc.get_nado_client(_key(), "mainnet", main_address="0x" + "33" * 20)
    address = MAIN.upper().replace("0X", "0x") if which == "main" else client.address
    nc.clear_client_cache(address=address, network="mainnet")
    assert client not in nc._NADO_CLIENT_CACHE.values()
    assert client not in nc._client_cache.values()
    assert other in nc._NADO_CLIENT_CACHE.values(), "another user's client must survive"


@pytest.mark.parametrize("send", ["place_order", "cancel_and_place"])
def test_a_strategy_holding_an_unready_client_can_trade_once_the_venue_answers(monkeypatch, send):
    """A run keeps the client it started with. Started during a 429 it refused every
    quote with "Client not initialized" until it was stopped and restarted."""
    up = []

    def get_contracts(self):
        if not up:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return CONTRACTS

    monkeypatch.setattr(EngineClient, "get_contracts", get_contracts)
    client = nc.get_nado_client(_key(), "mainnet", main_address=MAIN)
    # Everything past the readiness check is stubbed: nothing may reach the network.
    monkeypatch.setattr(nc.NadoClient, "_gateway_allowed", lambda self, **_k: False)
    order = {
        "place_order": lambda: client.place_order(2, 1.0, 99.0),
        "cancel_and_place": lambda: client.cancel_and_place(
            product_id=2, cancel_digests=["0x" + "ab" * 32], size=1.0, price=99.0),
    }[send]
    assert "not initialized" in order()["error"]
    up.append(1)
    assert order().get("rate_limited"), "still refused although the venue answers again"
