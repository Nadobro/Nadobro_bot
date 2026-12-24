"""Minimal Pinecone REST client: list/create index, query, upsert.

Replaces the ``pinecone`` SDK (2026-12-23). The SDK's only hard requirement
beyond HTTP is ``orjson``, which carries four unpatched memory-safety and
key-confusion advisories (PYSEC-2026-4403..4406) with no fixed upstream
release. The bot uses four endpoints, so it talks to them directly with
``requests`` and the standard ``json`` module — orjson is no longer installed.

Sync on purpose: every caller already runs off the event loop.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

CONTROL_PLANE_URL = "https://api.pinecone.io"
API_VERSION = "2025-01"
TIMEOUT_SECONDS = 15.0
# A new serverless index usually needs a few seconds before it has a host.
CREATE_POLL_ATTEMPTS = 10
CREATE_POLL_SECONDS = 2.0


class PineconeError(RuntimeError):
    pass


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Api-Key": api_key,
        "X-Pinecone-API-Version": API_VERSION,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _call(session: requests.Session, method: str, url: str, api_key: str, body: Any = None) -> dict:
    # ``json=`` serializes with the standard library encoder.
    resp = session.request(
        method, url, headers=_headers(api_key), json=body, timeout=TIMEOUT_SECONDS,
    )
    if resp.status_code >= 400:
        # Never echo the body's vectors or the key; status + a short reason only.
        raise PineconeError(f"Pinecone {method} failed: HTTP {resp.status_code}")
    if not resp.content:
        return {}
    data = resp.json()
    return data if isinstance(data, dict) else {}


class PineconeIndex:
    """The two data-plane calls the bot makes, with the SDK's call shapes."""

    def __init__(self, host: str, api_key: str, session: Optional[requests.Session] = None) -> None:
        host = host.strip().rstrip("/")
        self._base = host if host.startswith("https://") else f"https://{host}"
        self._api_key = api_key
        self._session = session or requests.Session()

    def query(
        self, *, vector: list[float], top_k: int = 5, namespace: Optional[str] = None,
        include_metadata: bool = True, filter: Optional[dict] = None,  # noqa: A002 - SDK name
    ) -> dict:
        body: dict[str, Any] = {
            "vector": vector, "topK": int(top_k), "includeMetadata": bool(include_metadata),
        }
        if namespace:
            body["namespace"] = namespace
        if filter:
            body["filter"] = filter
        return _call(self._session, "POST", f"{self._base}/query", self._api_key, body)

    def upsert(self, *, vectors: list[dict], namespace: Optional[str] = None) -> dict:
        body: dict[str, Any] = {"vectors": vectors}
        if namespace:
            body["namespace"] = namespace
        return _call(self._session, "POST", f"{self._base}/vectors/upsert", self._api_key, body)


def _is_ready(described: dict) -> bool:
    status = described.get("status")
    ready = status.get("ready", True) if isinstance(status, dict) else True
    return bool(described.get("host")) and bool(ready)


def connect_index(
    api_key: str, index_name: str, *, dimension: int, metric: str = "cosine",
    cloud: str = "aws", region: str = "us-east-1",
    session: Optional[requests.Session] = None,
) -> PineconeIndex:
    """The named serverless index, created if it does not exist yet."""
    session = session or requests.Session()
    listed = _call(session, "GET", f"{CONTROL_PLANE_URL}/indexes", api_key)
    host = ""
    for idx in listed.get("indexes") or []:
        if isinstance(idx, dict) and str(idx.get("name")) == index_name:
            host = str(idx.get("host") or "")
            break
    else:
        created = _call(session, "POST", f"{CONTROL_PLANE_URL}/indexes", api_key, {
            "name": index_name, "dimension": int(dimension), "metric": metric,
            "spec": {"serverless": {"cloud": cloud, "region": region}},
        })
        for _ in range(CREATE_POLL_ATTEMPTS):
            if _is_ready(created):
                break
            time.sleep(CREATE_POLL_SECONDS)
            created = _call(session, "GET", f"{CONTROL_PLANE_URL}/indexes/{index_name}", api_key)
        host = str(created.get("host") or "")
        logger.info("Created Pinecone index: %s", index_name)
    if not host:
        raise PineconeError(f"Pinecone index {index_name!r} has no host yet")
    return PineconeIndex(host, api_key, session)
