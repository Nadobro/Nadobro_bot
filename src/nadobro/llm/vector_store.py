"""Pinecone vector store for semantic search across the knowledge base and X findings.

Shared by every user, so it holds PUBLIC text only. Never index chat: an answer
carries the asker's name, balance and wallet, and any other user's similar
question would retrieve it (aiqa-07). The old ``qa_history`` namespace is neither
written nor read any more.

Uses OpenAI text-embedding-3-small for embeddings and Pinecone serverless for storage.
Degrades gracefully to keyword search when Pinecone is not configured.
"""

import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── Clients (lazy-init) ─────────────────────────────────────────────

_pinecone_index = None
_openai_client = None
_initialised = False
_connect_lock = threading.Lock()
_next_connect_at = 0.0
CONNECT_RETRY_SECONDS = 60.0

EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSION = 1536

KNOWLEDGE_FILE = Path(__file__).parent.parent / "data" / "nado_knowledge.txt"

# Namespace constants
NS_KNOWLEDGE = "knowledge"
NS_X_FINDINGS = "x_findings"
NS_NEWS_FINDINGS = "news_findings"

# One question vs the whole knowledge base (background, at startup).
EMBED_TIMEOUT_SECONDS = 15.0
EMBED_BATCH_TIMEOUT_SECONDS = 60.0


def _read_attr_or_key(obj, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _get_openai_client():
    global _openai_client
    if _openai_client is not None:
        return _openai_client
    from src.nadobro.config import OPENAI_API_KEY
    if not OPENAI_API_KEY:
        return None
    from openai import OpenAI
    from src.nadobro.llm.provider_runtime import native_client_limits

    _openai_client = OpenAI(
        api_key=OPENAI_API_KEY, **native_client_limits("openai_embeddings", EMBED_TIMEOUT_SECONDS),
    )
    return _openai_client


def _get_pinecone_index():
    """The connected index, or None (no key, or not reachable right now).

    A failed connect is retried after ``CONNECT_RETRY_SECONDS``. Only one thread
    connects at a time; the others get None and use the keyword fallback.
    """
    global _pinecone_index, _initialised, _next_connect_at
    if _initialised:
        return _pinecone_index
    if not _connect_lock.acquire(blocking=False):
        return None
    try:
        if _initialised:
            return _pinecone_index
        if time.monotonic() < _next_connect_at:
            return None

        from src.nadobro.config import PINECONE_API_KEY, PINECONE_INDEX_NAME
        if not PINECONE_API_KEY:
            logger.info("PINECONE_API_KEY not set — vector store disabled, using keyword fallback")
            _initialised = True
            return None

        try:
            # Direct REST client, not the pinecone SDK: the SDK requires orjson,
            # which has unpatched memory-safety advisories (see llm/pinecone_rest.py).
            from src.nadobro.llm.pinecone_rest import connect_index

            index_name = PINECONE_INDEX_NAME or "nadobro"
            _pinecone_index = connect_index(
                PINECONE_API_KEY, index_name, dimension=EMBEDDING_DIMENSION,
            )
        except Exception as e:
            _next_connect_at = time.monotonic() + CONNECT_RETRY_SECONDS
            logger.warning(
                "Pinecone connect failed, retrying in %.0fs: %s", CONNECT_RETRY_SECONDS, e,
            )
            return None
        _initialised = True
        logger.info("Connected to Pinecone index: %s", index_name)
        return _pinecone_index
    finally:
        _connect_lock.release()


def is_available() -> bool:
    """Check whether vector store is ready."""
    return _get_pinecone_index() is not None and _get_openai_client() is not None


# ── Embedding helpers ────────────────────────────────────────────────

# Cached embedding route: None = not yet probed, else (client, model).
_embed_route: Optional[tuple] = None


def _resolve_embed_route() -> Optional[tuple]:
    """Pick the embedding route once: NanoGPT gateway first, native OpenAI second.

    DIMENSION IS LOAD-BEARING. The Pinecone index is created with
    ``EMBEDDING_DIMENSION`` (see ``_get_pinecone_index``), so a gateway model that
    returns a different width cannot be used: it would either be rejected on
    upsert or, worse, land beside 1536-d vectors and make every similarity score
    meaningless. So the gateway is PROBED — one real embedding call, width
    checked — and rejected loudly on a mismatch rather than trusted.

    Probed once per process and cached, so this costs one extra call at most.
    """
    global _embed_route
    if _embed_route is not None:
        return _embed_route or None

    try:
        from src.nadobro.llm.llm_gateway import chat_client, model_for

        gw = chat_client()
        if gw is not None:
            gw_model = model_for("embed")
            try:
                probe = gw.embeddings.create(
                    model=gw_model, input=["dimension probe"], timeout=EMBED_TIMEOUT_SECONDS,
                )
                width = len(probe.data[0].embedding)
                if width == EMBEDDING_DIMENSION:
                    logger.info(
                        "embeddings routed through NanoGPT gateway (model=%s dim=%s)",
                        gw_model, width,
                    )
                    _embed_route = (gw, gw_model)
                    return _embed_route
                logger.warning(
                    "NanoGPT embed model %s returns dim=%s but the vector index is "
                    "dim=%s — refusing to mix widths; using native OpenAI. Set "
                    "NANOGPT_MODEL_EMBED to a %s-dimension model to route via the "
                    "gateway.", gw_model, width, EMBEDDING_DIMENSION, EMBEDDING_DIMENSION,
                )
            except Exception as exc:  # noqa: BLE001 - plan may not expose embeddings
                logger.info(
                    "NanoGPT embeddings unavailable (%s); using native OpenAI", exc,
                )
    except Exception:  # noqa: BLE001 - gateway import/config issue: fall back
        logger.debug("gateway embed probe failed", exc_info=True)

    native = _get_openai_client()
    _embed_route = (native, EMBEDDING_MODEL) if native else ()
    return _embed_route or None


def reset_embed_route() -> None:
    """Test hook — drop the cached route so env changes take effect."""
    global _embed_route
    _embed_route = None


def embed_text(text: str) -> Optional[list[float]]:
    """Embed a single text string. Returns None on failure."""
    route = _resolve_embed_route()
    if not route:
        return None
    client, model = route
    try:
        resp = client.embeddings.create(model=model, input=[text], timeout=EMBED_TIMEOUT_SECONDS)
        return resp.data[0].embedding
    except Exception:
        logger.warning("Embedding failed", exc_info=True)
        return None


def embed_batch(texts: list[str]) -> Optional[list[list[float]]]:
    """Embed a batch of texts. Returns None on failure."""
    if not texts:
        return None
    route = _resolve_embed_route()
    if not route:
        return None
    client, model = route
    try:
        resp = client.embeddings.create(model=model, input=texts, timeout=EMBED_BATCH_TIMEOUT_SECONDS)
        return [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]
    except Exception:
        logger.warning("Batch embedding failed", exc_info=True)
        return None


# ── Search ───────────────────────────────────────────────────────────

def search_similar(query: str, top_k: int = 5, namespace: Optional[str] = None) -> list[dict]:
    """Semantic search across vector store.

    Returns list of dicts: [{id, score, text, metadata}, ...]
    """
    index = _get_pinecone_index()
    if not index:
        return []

    vec = embed_text(query)
    if not vec:
        return []

    try:
        kwargs = {"vector": vec, "top_k": top_k, "include_metadata": True}
        if namespace:
            kwargs["namespace"] = namespace
        results = index.query(**kwargs)

        hits = []
        matches = _read_attr_or_key(results, "matches", []) or []
        for match in matches:
            meta = _read_attr_or_key(match, "metadata", {}) or {}
            hits.append({
                "id": _read_attr_or_key(match, "id", ""),
                "score": float(_read_attr_or_key(match, "score", 0) or 0),
                "text": _read_attr_or_key(meta, "text", ""),
                "title": _read_attr_or_key(meta, "title", ""),
                "source": _read_attr_or_key(meta, "source", ""),
                "namespace": namespace or "default",
            })
        return hits
    except Exception:
        logger.warning("Pinecone search failed", exc_info=True)
        return []


# ── Knowledge base indexing ──────────────────────────────────────────

_kb_indexed_at: float = 0.0
KB_REINDEX_INTERVAL = 3600  # 1 hour


def _parse_knowledge_sections(text: str) -> list[dict]:
    """Split knowledge base text into sections by ## headers."""
    import re
    sections = []
    parts = re.split(r'\n(?=##\s)', text)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        lines = part.split('\n', 1)
        title = lines[0].lstrip('#').strip()
        body = lines[1].strip() if len(lines) > 1 else ""
        sections.append({"title": title, "body": body, "text": part})
    return sections


def _section_id(title: str) -> str:
    """Deterministic ID for a KB section."""
    return f"kb_{hashlib.md5(title.encode()).hexdigest()[:12]}"


def knowledge_base_indexed() -> bool:
    """True once this process has indexed the knowledge base."""
    return _kb_indexed_at > 0


def index_knowledge_base(force: bool = False):
    """Index nado_knowledge.txt into Pinecone. Skips if recently done."""
    global _kb_indexed_at

    if not force and (time.time() - _kb_indexed_at) < KB_REINDEX_INTERVAL:
        return

    index = _get_pinecone_index()
    if not index:
        return

    try:
        kb_text = KNOWLEDGE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("Knowledge file not found: %s", KNOWLEDGE_FILE)
        return

    sections = _parse_knowledge_sections(kb_text)
    if not sections:
        return

    texts = [s["text"][:8000] for s in sections]
    embeddings = embed_batch(texts)
    if not embeddings:
        return

    vectors = []
    for sec, emb in zip(sections, embeddings):
        vectors.append({
            "id": _section_id(sec["title"]),
            "values": emb,
            "metadata": {
                "title": sec["title"],
                "text": sec["text"][:8000],
                "source": "knowledge_base",
            },
        })

    # Upsert in batches of 50
    for i in range(0, len(vectors), 50):
        batch = vectors[i:i + 50]
        index.upsert(vectors=batch, namespace=NS_KNOWLEDGE)

    _kb_indexed_at = time.time()
    logger.info("Indexed %d KB sections into Pinecone", len(vectors))


# ── X findings indexing ──────────────────────────────────────────────

def index_x_finding(finding: dict):
    """Store an edge/promotion finding from X scans.

    finding: {type, title, detail, source_url, found_at}
    """
    index = _get_pinecone_index()
    if not index:
        return

    text = f"{finding.get('title', '')} {finding.get('detail', '')}"
    vec = embed_text(text)
    if not vec:
        return

    finding_id = f"xf_{hashlib.md5(text.encode()).hexdigest()[:12]}"
    try:
        index.upsert(
            vectors=[{
                "id": finding_id,
                "values": vec,
                "metadata": {
                    "title": finding.get("title", ""),
                    "text": finding.get("detail", ""),
                    "source": finding.get("source_url", ""),
                    "finding_type": finding.get("type", "general"),
                    "found_at": finding.get("found_at", time.time()),
                },
            }],
            namespace=NS_X_FINDINGS,
        )
    except Exception:
        logger.warning("Failed to index X finding", exc_info=True)


def index_x_findings_batch(findings: list[dict]):
    """Batch upsert X findings."""
    index = _get_pinecone_index()
    if not index or not findings:
        return

    texts = [f"{f.get('title', '')} {f.get('detail', '')}" for f in findings]
    embeddings = embed_batch(texts)
    if not embeddings:
        return

    vectors = []
    for finding, emb, text in zip(findings, embeddings, texts):
        finding_id = f"xf_{hashlib.md5(text.encode()).hexdigest()[:12]}"
        vectors.append({
            "id": finding_id,
            "values": emb,
            "metadata": {
                "title": finding.get("title", ""),
                "text": finding.get("detail", ""),
                "source": finding.get("source_url", ""),
                "finding_type": finding.get("type", "general"),
                "found_at": finding.get("found_at", time.time()),
            },
        })

    for i in range(0, len(vectors), 50):
        batch = vectors[i:i + 50]
        index.upsert(vectors=batch, namespace=NS_X_FINDINGS)

    logger.info("Indexed %d X findings into Pinecone", len(vectors))
