"""aiqa-18: one Pinecone failure must not switch the vector store off for good."""
from __future__ import annotations

import asyncio
import threading
import time
import types

import pytest

from src.nadobro import config
from src.nadobro.llm import edge_scanner, pinecone_rest as pr, vector_store as vs


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(config, "PINECONE_API_KEY", "k")
    monkeypatch.setattr(vs, "_pinecone_index", None)
    monkeypatch.setattr(vs, "_initialised", False)
    monkeypatch.setattr(vs, "_next_connect_at", 0.0, raising=False)
    monkeypatch.setattr(vs, "_kb_indexed_at", 0.0)
    monkeypatch.setattr(
        vs, "time", types.SimpleNamespace(time=time.time, monotonic=lambda: clock["now"]))
    return clock


def test_a_failed_connect_is_retried_after_a_pause(monkeypatch, _fresh):
    attempts, index = [], object()

    def _connect(*_a, **_k):
        attempts.append(1)
        if len(attempts) == 1:
            raise pr.PineconeError("timeout")
        return index

    monkeypatch.setattr(pr, "connect_index", _connect)
    assert vs._get_pinecone_index() is None
    assert vs._get_pinecone_index() is None
    assert len(attempts) == 1, "an outage must not cost every question a connect"
    _fresh["now"] += 61
    assert vs._get_pinecone_index() is index
    assert vs._get_pinecone_index() is index
    assert len(attempts) == 2


def test_only_one_thread_connects_and_the_rest_fall_back(monkeypatch):
    entered, release, attempts, index = threading.Event(), threading.Event(), [], object()

    def _connect(*_a, **_k):
        attempts.append(1)
        entered.set()
        release.wait(5)
        return index

    monkeypatch.setattr(pr, "connect_index", _connect)
    t = threading.Thread(target=vs._get_pinecone_index)
    t.start()
    assert entered.wait(5)
    assert vs._get_pinecone_index() is None
    release.set()
    t.join(5)
    assert vs._get_pinecone_index() is index and len(attempts) == 1


def test_no_api_key_disables_without_retrying(monkeypatch):
    monkeypatch.setattr(config, "PINECONE_API_KEY", "")
    monkeypatch.setattr(pr, "connect_index", lambda *_a, **_k: pytest.fail("no key, no connect"))
    assert vs._get_pinecone_index() is None
    assert vs._initialised is True


def test_a_failed_knowledge_index_is_retried_by_the_next_scan_only_until_it_works(monkeypatch):
    attempts, on_loop = [], []

    def _index(force=False):
        attempts.append(1)
        if len(attempts) == 1:
            raise pr.PineconeError("upsert failed")
        vs._kb_indexed_at = 1.0

    def _available():
        on_loop.append(threading.current_thread() is threading.main_thread())
        return True

    monkeypatch.setattr(vs, "is_available", _available)
    monkeypatch.setattr(vs, "index_knowledge_base", _index)
    monkeypatch.setattr(edge_scanner, "scan_edges", lambda: [])
    asyncio.run(edge_scanner.async_initial_scan())
    asyncio.run(edge_scanner.async_scan_edges())
    asyncio.run(edge_scanner.async_scan_edges())
    assert len(attempts) == 2
    assert on_loop and not any(on_loop), "is_available() connects: it must not run on the loop"
