"""The Pinecone REST client that replaced the SDK (and with it, orjson)."""
from __future__ import annotations

import json

import pytest

from src.nadobro.llm import pinecone_rest as pr


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload
        self.content = b"" if payload is None else json.dumps(payload).encode()

    def json(self):
        return self._payload


class _Session:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, headers=None, json=None, timeout=None):  # noqa: A002
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json, "timeout": timeout})
        return self.replies.pop(0)


def test_connects_to_an_existing_index_by_its_host():
    s = _Session([_Resp(payload={"indexes": [{"name": "other", "host": "o.example"},
                                             {"name": "nadobro", "host": "nb.svc.pinecone.io"}]})])
    idx = pr.connect_index("k", "nadobro", dimension=1536, session=s)
    assert idx._base == "https://nb.svc.pinecone.io"
    call = s.calls[0]
    assert (call["method"], call["url"]) == ("GET", "https://api.pinecone.io/indexes")
    assert call["headers"]["Api-Key"] == "k" and call["headers"]["X-Pinecone-API-Version"]
    assert call["timeout"] == pr.TIMEOUT_SECONDS


def test_creates_the_index_when_it_is_missing():
    s = _Session([_Resp(payload={"indexes": []}),
                  _Resp(status=201, payload={"name": "nadobro", "host": "new.svc.pinecone.io"})])
    idx = pr.connect_index("k", "nadobro", dimension=1536, session=s)
    assert idx._base == "https://new.svc.pinecone.io"
    assert s.calls[1]["json"] == {
        "name": "nadobro", "dimension": 1536, "metric": "cosine",
        "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}},
    }


def test_a_new_index_is_polled_until_it_has_a_host_and_is_ready(monkeypatch):
    naps = []
    monkeypatch.setattr("time.sleep", naps.append)
    s = _Session([_Resp(payload={"indexes": []}),
                  _Resp(status=201, payload={"name": "nadobro", "status": {"ready": False}}),
                  _Resp(payload={"name": "nadobro", "host": "new.example", "status": {"ready": False}}),
                  _Resp(payload={"name": "nadobro", "host": "new.example", "status": {"ready": True}})])
    idx = pr.connect_index("k", "nadobro", dimension=1536, session=s)
    assert idx._base == "https://new.example"
    assert s.calls[2]["url"] == "https://api.pinecone.io/indexes/nadobro"
    assert len(naps) == 2


def test_waiting_for_a_new_index_is_bounded(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    pending = [_Resp(payload={"name": "nadobro", "status": {"ready": False}}) for _ in range(100)]
    s = _Session([_Resp(payload={"indexes": []}), *pending])
    with pytest.raises(pr.PineconeError, match="no host yet"):
        pr.connect_index("k", "nadobro", dimension=1536, session=s)
    assert len(s.calls) == 2 + pr.CREATE_POLL_ATTEMPTS


def test_query_and_upsert_send_the_documented_bodies():
    s = _Session([_Resp(payload={"matches": [{"id": "a", "score": 0.9, "metadata": {"text": "t"}}]}),
                  _Resp(payload={"upsertedCount": 1})])
    idx = pr.PineconeIndex("nb.svc.pinecone.io", "k", s)
    out = idx.query(vector=[0.1, 0.2], top_k=3, namespace="x_findings", include_metadata=True)
    assert out["matches"][0]["id"] == "a"
    assert s.calls[0]["url"] == "https://nb.svc.pinecone.io/query"
    assert s.calls[0]["json"] == {
        "vector": [0.1, 0.2], "topK": 3, "includeMetadata": True, "namespace": "x_findings",
    }
    vectors = [{"id": "x", "values": [0.1], "metadata": {"title": "q"}}]
    idx.upsert(vectors=vectors, namespace="knowledge")
    assert s.calls[1]["url"] == "https://nb.svc.pinecone.io/vectors/upsert"
    assert s.calls[1]["json"] == {"vectors": vectors, "namespace": "knowledge"}


def test_an_http_error_raises_without_leaking_the_key_or_body():
    s = _Session([_Resp(status=401, payload={"error": "bad key k-secret"})])
    with pytest.raises(pr.PineconeError) as exc:
        pr.PineconeIndex("h", "k-secret", s).query(vector=[0.1])
    assert "401" in str(exc.value) and "k-secret" not in str(exc.value)


def test_the_vector_store_reads_rest_results(monkeypatch):
    from src.nadobro.llm import vector_store as vs

    s = _Session([_Resp(payload={"matches": [
        {"id": "kb1", "score": 0.81, "metadata": {"text": "body", "title": "T", "source": "knowledge"}},
    ]})])
    monkeypatch.setattr(vs, "_get_pinecone_index", lambda: pr.PineconeIndex("h", "k", s))
    monkeypatch.setattr(vs, "embed_text", lambda q: [0.0] * 3)
    hits = vs.search_similar("what is nado", top_k=2, namespace=vs.NS_KNOWLEDGE)
    assert hits[0]["id"] == "kb1" and hits[0]["text"] == "body" and hits[0]["score"] == 0.81
