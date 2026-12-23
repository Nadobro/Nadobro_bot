"""AI chat: nothing blocks the event loop, nothing crosses between users.

Finding ids refer to the 2026-12 codebase review (cluster "ai").
"""
from __future__ import annotations

import asyncio
import threading
import time
import types

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.llm import edge_scanner, knowledge_service as ks, vector_store as vs
from src.nadobro.llm.trading_bro_service import build_trading_bro_question
from src.nadobro.market_data import x_api_client


# ── helpers ──────────────────────────────────────────────────────────

def _reply(text="ok"):
    message = types.SimpleNamespace(content=text, tool_calls=None)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])


def _stream(text="ok"):
    delta = types.SimpleNamespace(content=text)
    return iter([types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta)])])


class _FakeLLM:
    """Records every completion request; answers both call styles."""

    def __init__(self, text="ok", error=None):
        self.calls = []

        def create(**kwargs):
            self.calls.append(kwargs)
            if error is not None:
                raise error
            return _stream(text) if kwargs.get("stream") else _reply(text)

        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))


async def _collect_stream(question, **kwargs):
    return "".join([chunk async for chunk in ks.stream_nado_answer(question, **kwargs)])


ANSWERERS = {"stream": _collect_stream, "answer": ks.answer_nado_question}


@pytest.fixture(params=sorted(ANSWERERS))
def answer(request):
    return ANSWERERS[request.param]


@pytest.fixture
def llm(monkeypatch):
    fake = _FakeLLM()
    monkeypatch.setattr(ks, "_gateway_client", lambda: fake)
    monkeypatch.setattr(ks, "_get_native_xai_client", lambda: None)
    monkeypatch.setattr(ks, "_get_user_network", lambda _uid: "mainnet")
    monkeypatch.setattr(vs, "is_available", lambda: False)
    monkeypatch.setattr(edge_scanner, "get_edges_context", lambda: "")
    monkeypatch.setattr(x_api_client, "is_available", lambda: False)
    monkeypatch.setattr(ks, "_chat_history", ks.defaultdict(list))
    return fake


def _slow(seen, name, result, seconds=0.0):
    def _call(*_args, **_kwargs):
        seen[name] = threading.current_thread() is threading.main_thread()
        time.sleep(seconds)
        return result

    return _call


# ── aiqa-01: no venue / CMC / X / vector-store IO on the event loop ─────

def test_price_question_keeps_the_event_loop_free(monkeypatch, llm, answer):
    seen = {}
    monkeypatch.setattr(ks, "_get_user_network", _slow(seen, "network", "mainnet"))
    monkeypatch.setattr(ks, "_resolve_quote_symbol", _slow(seen, "symbol", "BTC"))
    monkeypatch.setattr(ks, "_execute_price_brief", _slow(seen, "brief", ("BTC $1", []), 0.4))

    async def _run():
        gaps, stop = [], asyncio.Event()

        async def _ticker():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        ticker = asyncio.create_task(_ticker())
        await asyncio.sleep(0.03)
        text = await answer("price of BTC", telegram_id=7)
        await asyncio.sleep(0.03)
        stop.set()
        await ticker
        return text, max(gaps)

    text, worst_gap = asyncio.run(_run())
    assert "BTC $1" in text
    assert seen == {"network": False, "symbol": False, "brief": False}
    assert worst_gap < 0.3


def test_x_and_knowledge_lookups_run_off_the_loop(monkeypatch, llm, answer):
    seen = {}
    monkeypatch.setattr(x_api_client, "is_available", lambda: True)
    monkeypatch.setattr(ks, "_execute_x_search", _slow(seen, "x", ("[X/TWITTER RESULTS]\nhi", [])))
    asyncio.run(answer("what is x saying about SUI ETFs?"))
    assert seen == {"x": False}

    seen.clear()
    monkeypatch.setattr(ks, "_load_knowledge_base", _slow(seen, "file", "kb"))
    monkeypatch.setattr(ks, "_search_knowledge_sections", _slow(seen, "kb", "kb text"))
    asyncio.run(answer("how do nado points work"))
    assert seen == {"file": False, "kb": False}


def test_knowledge_fallback_after_a_failed_router_runs_off_the_loop(monkeypatch, llm, answer):
    seen = {}

    def _boom(*_a, **_k):
        raise RuntimeError("router down")

    monkeypatch.setattr(ks, "_run_agent_pipeline", _boom)
    monkeypatch.setattr(ks, "_search_knowledge_sections", _slow(seen, "kb", "kb text"))
    asyncio.run(answer("compare solana and ethereum for me"))
    assert seen == {"kb": False}


def test_nado_x_prompt_reads_the_knowledge_base_off_the_loop(monkeypatch, llm, answer):
    seen = {}
    monkeypatch.setattr(ks, "_get_native_xai_client", lambda: llm)
    monkeypatch.setattr(ks, "_search_knowledge_sections", _slow(seen, "kb", "kb text"))
    asyncio.run(answer("any new tweets from nado?"))
    assert seen == {"kb": False}


def test_market_call_reads_the_user_row_off_the_loop(monkeypatch):
    from src.nadobro.llm import market_call_service as mcs

    seen = {}
    monkeypatch.setattr(ks, "_get_user_network", _slow(seen, "network", "testnet"))
    monkeypatch.setattr(
        mcs, "build_market_data_pack",
        lambda _q, network: seen.setdefault("used", network) and mcs.EvidencePack(
            symbol="ETH", asset_class="nado_perp", horizon="4h", asks_event=False,
            asks_direction=True, tradeable_on_nado=True),
    )
    monkeypatch.setattr(mcs, "enrich_research_legs", lambda pack: pack)
    monkeypatch.setattr(mcs, "_claude_complete", lambda _pack, _name: "call")

    async def _run():
        return [c async for c in mcs.stream_market_call("ETH 4h up or down?", telegram_id=7)]

    assert asyncio.run(_run()) == ["call"]
    assert seen == {"network": False, "used": "testnet"}


# ── aiqa-06: searches use the user's words, not the prompt frame ────────

def test_x_search_uses_the_users_topic(monkeypatch, llm, answer):
    queries = []
    tweet = {"id": "1", "text": "SUI ETFs filed", "author_username": "a", "url": "u"}
    monkeypatch.setattr(x_api_client, "is_available", lambda: True)
    monkeypatch.setattr(
        x_api_client, "search_topic_tweets",
        lambda topic, **_k: queries.append(topic) or [tweet],
    )
    asyncio.run(answer(build_trading_bro_question("what is X saying about SUI ETFs?")))
    assert queries == ["SUI ETFs"]


def test_knowledge_search_uses_the_users_words(monkeypatch):
    queries = []
    monkeypatch.setattr(vs, "is_available", lambda: False)
    monkeypatch.setattr(ks, "_keyword_search_knowledge", lambda q, top_k=4: queries.append(q) or "kb")
    ks._search_knowledge_sections(build_trading_bro_question("how do deposits work?"))
    assert queries == ["how do deposits work?"]


def test_long_topics_fit_the_x_query_limit_and_keep_the_operator(monkeypatch):
    sent = []

    def _get(_url, headers=None, params=None, timeout=None):
        sent.append(params["query"])
        return types.SimpleNamespace(status_code=200, text="{}", json=lambda: {})

    monkeypatch.setenv("X_API_BEARER_TOKEN", "test-token")
    monkeypatch.setattr(x_api_client.requests, "get", _get)
    monkeypatch.setattr(x_api_client, "_credits_depleted_until", 0.0)
    x_api_client.search_topic_tweets("solana " * 200)
    x_api_client.search_recent_tweets("ethereum " * 200)
    assert len(sent) == 2 and all(len(q) <= 512 for q in sent)
    assert sent[0].endswith("solana -is:retweet")
    assert sent[1].endswith("ethereum")


# ── aiqa-07 / secrets-shared-qa-history: one user's chat stays theirs ───

class _MemoryIndex:
    """A vector index where everything matches everything (worst case)."""

    def __init__(self):
        self.rows = []

    def upsert(self, *, vectors, namespace=None):
        self.rows.extend((namespace, v) for v in vectors)

    def query(self, *, vector, top_k=5, namespace=None, include_metadata=True):
        return {"matches": [
            {"id": v["id"], "score": 0.9, "metadata": v["metadata"]}
            for ns, v in self.rows if ns == namespace
        ][:top_k]}


def test_one_users_answer_never_reaches_another_users_context(monkeypatch, llm):
    index = _MemoryIndex()
    # A row the old code already stored in production must not be served either.
    index.upsert(namespace="qa_history", vectors=[
        {"id": "old", "values": [0.1], "metadata": {"title": "q", "text": "old 0xOLD answer"}}])
    monkeypatch.setattr(vs, "is_available", lambda: True)
    monkeypatch.setattr(vs, "_get_pinecone_index", lambda: index)
    monkeypatch.setattr(vs, "embed_text", lambda _t: [0.1])
    monkeypatch.setattr(ks, "_gateway_client", lambda: _FakeLLM("Alice, size down with 0xALICE"))

    before = set(threading.enumerate())
    asyncio.run(_collect_stream("how should I size my grid on nado?", telegram_id=1, user_name="Alice"))
    for t in set(threading.enumerate()) - before:
        t.join(timeout=1)

    context, _ = ks._execute_agent_tool("search_knowledge_base", {"query": "size my grid"}, "q")
    assert "0xALICE" not in context and "0xOLD" not in context
    assert len(index.rows) == 1, "a private answer was written to the shared index"
    leftovers = [v for v in vars(ks).values() if isinstance(v, dict) and "0xALICE" in repr(v)]
    assert leftovers == [ks._chat_history]
    assert set(ks._chat_history) == {1}


# ── aiqa-09: a stalled provider cannot hold a chat for ten minutes ──────

@pytest.mark.parametrize("module,accessor,cache", [
    ("llm.knowledge_service", "_get_native_xai_client", "_xai_client"),
    ("llm.knowledge_service", "_get_openai_client", "_openai_client"),
    ("llm.edge_scanner", "_get_xai_client", "_xai_client"),
    ("llm.edge_scanner", "_get_openai_client", "_openai_client"),
    ("llm.vector_store", "_get_openai_client", "_openai_client"),
])
def test_native_clients_have_bounded_timeouts(monkeypatch, module, accessor, cache):
    import importlib

    pytest.importorskip("openai")
    from src.nadobro import config

    mod = importlib.import_module(f"src.nadobro.{module}")
    monkeypatch.setenv("XAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test")
    monkeypatch.setattr(ks, "_gateway_client", lambda: None)
    monkeypatch.setattr(mod, cache, None)
    client = getattr(mod, accessor)()
    assert isinstance(client.timeout, float) and client.timeout <= 60
    assert client.max_retries <= 1


def test_market_scanner_sentiment_client_has_a_bounded_timeout(monkeypatch):
    import openai

    from src.nadobro.market_data import market_scanner

    built = {}

    def _client(**kwargs):
        built.update(kwargs)
        return _FakeLLM()

    monkeypatch.setenv("XAI_API_KEY", "test")
    monkeypatch.setattr(openai, "OpenAI", _client)
    monkeypatch.setattr(market_scanner, "_sentiment_cache", {})
    market_scanner._get_sentiment(["BTC"])
    assert built["timeout"] <= 60 and built["max_retries"] <= 1


def test_embedding_calls_carry_their_own_timeout_through_the_gateway(monkeypatch):
    calls = []

    def _create(**kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(data=[types.SimpleNamespace(embedding=[0.0], index=0)])

    client = types.SimpleNamespace(embeddings=types.SimpleNamespace(create=_create))
    monkeypatch.setattr(vs, "_embed_route", (client, "m"))
    assert vs.embed_text("a") and vs.embed_batch(["a"])
    assert [0 < c["timeout"] <= 60 for c in calls] == [True, True]


# ── aiqa-15: only a model that can search X gets the X-search prompt ────

def test_x_question_without_native_grok_never_claims_x_access(monkeypatch, llm, answer):
    monkeypatch.setattr(ks, "_run_agent_pipeline", lambda *_a: ("[X/TWITTER RESULTS]\nunavailable", []))
    text = asyncio.run(answer("what is x saying about SUI ETFs?"))
    systems = [c["messages"][0]["content"] for c in llm.calls]
    assert len(systems) == 1
    assert "real-time access to X" not in systems[0]
    assert "Based on:" not in text


def test_when_grok_search_fails_the_backup_model_is_told_so(monkeypatch, llm, answer):
    grok = _FakeLLM(error=RuntimeError("410 live search deprecated"))
    monkeypatch.setattr(ks, "_get_native_xai_client", lambda: grok)
    text = asyncio.run(answer("any new tweets from nado?"))
    assert grok.calls and len(llm.calls) == 1
    system = llm.calls[0]["messages"][0]["content"]
    assert "real-time access to X" not in system
    assert "Direct X search did not return" in system
    assert "Based on:" not in text


# ── aiqa-16: managed-agent start / stop run off the loop ────────────────

def test_managed_agent_stop_and_start_run_off_the_loop(monkeypatch):
    pytest.importorskip("psycopg2")
    from src.nadobro.llm import managed_agent_service as mas

    seen, started = {}, {}
    monkeypatch.setattr(mas, "stop_all_automation_for_user", _slow(seen, "stop", (True, "stopped")))
    out = asyncio.run(mas.handle_managed_agent_turn(1, "stop all"))
    assert out["route"] == "strategy_stop" and "stopped" in out["response"]

    user = types.SimpleNamespace(network_mode=types.SimpleNamespace(value="testnet"))
    ready = types.SimpleNamespace(ok=True, code="", reason="")
    monkeypatch.setattr(mas, "check_trading_readiness", _slow(seen, "ready", ready))
    monkeypatch.setattr(mas, "get_user", _slow(seen, "user", user))
    monkeypatch.setattr(mas, "get_perp_products", _slow(seen, "products", ["BTC", "ETH"]))

    def _start(telegram_id, **kwargs):
        seen["start"] = threading.current_thread() is threading.main_thread()
        started.update(kwargs, telegram_id=telegram_id)
        return True, "live"

    monkeypatch.setattr(mas, "start_user_bot", _start)
    out = asyncio.run(mas.handle_managed_agent_turn(1, "start grid ETH 4x short"))
    assert out["route"] == "strategy_start_ok"
    assert started == {
        "telegram_id": 1, "strategy": "grid", "product": "ETH",
        "leverage": 4.0, "slippage_pct": 1.0, "direction": "short",
    }
    assert set(seen) == {"stop", "ready", "user", "products", "start"}
    assert not any(seen.values())
