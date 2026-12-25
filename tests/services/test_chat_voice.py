"""The chat voice: one place, reached by every message, and told the truth about the trader."""
from __future__ import annotations

import asyncio
import types

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.llm import edge_scanner, knowledge_service as ks, vector_store as vs, voice
from src.nadobro.llm.trading_bro_service import build_trading_bro_question
from src.nadobro.market_data import x_api_client


class _FakeLLM:
    def __init__(self, chunks=("ok",), fail_after=None):
        self.calls = []

        def create(**kwargs):
            self.calls.append(kwargs)
            if not kwargs.get("stream"):
                message = types.SimpleNamespace(content="ok", tool_calls=None)
                return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])

            def _gen():
                for n, text in enumerate(chunks):
                    if fail_after is not None and n >= fail_after:
                        raise RuntimeError("stream broke")
                    yield types.SimpleNamespace(
                        choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=text))])
            return _gen()

        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=create))


def _install(monkeypatch, fake):
    monkeypatch.setattr(ks, "_gateway_client", lambda: fake)
    monkeypatch.setattr(ks, "_get_native_xai_client", lambda: None)
    monkeypatch.setattr(ks, "_get_user_network", lambda _uid: "mainnet")
    monkeypatch.setattr(vs, "is_available", lambda: False)
    monkeypatch.setattr(edge_scanner, "get_edges_context", lambda: "")
    monkeypatch.setattr(x_api_client, "is_available", lambda: False)
    monkeypatch.setattr(ks, "_chat_history", ks.defaultdict(list))
    return fake


async def _stream(question, **kwargs):
    return "".join([c async for c in ks.stream_nado_answer(question, **kwargs)])


ANSWERERS = {"stream": _stream, "answer": ks.answer_nado_question}


@pytest.fixture(params=sorted(ANSWERERS))
def answer(request):
    return ANSWERERS[request.param]


def _system(call):
    return call["messages"][0]["content"]


# ── the frame carries no voice of its own ─────────────────────────────

def test_the_frame_is_the_kind_of_message_and_the_users_words():
    assert build_trading_bro_question("Explain D-GRID", mode="educational_guide") == (
        "Mode: educational_guide\n\nUser message:\nExplain D-GRID")


# ── what the voice says, once ─────────────────────────────────────────

def test_the_voice_bans_what_made_the_old_one_generic():
    prompt = voice.answer_prompt(
        current_date="2026-12-25", user_name="Jay", language="Answer in the language they write in.",
        context="", account="")
    for must in (
        "The first sentence carries the answer", "Match their length", "Never supply it from memory",
        "You cannot place, change, close or cancel anything", "never fill in a stock example",
        "No headings, tables, italics", 'no "actionable insight"',
    ):
        assert must in prompt
    for gone in ("Grok", "cool buddy", "WAGMI when", "🎯", "Think:"):
        assert gone not in prompt
    assert "ACCOUNT\nnot known right now" in prompt
    assert "CONTEXT\nnothing was looked up for this message" in prompt


def test_a_saved_language_gives_way_to_the_language_they_write_in():
    assert voice.language_line("en", "English") == "Answer in the language they write in."
    line = voice.language_line("fr", "Français")
    assert "Answer in Français, unless they write in another language" in line


# ── small talk is small ───────────────────────────────────────────────

def test_a_greeting_gets_the_short_prompt_and_one_model_call(monkeypatch, answer):
    fake = _install(monkeypatch, _FakeLLM())
    asyncio.run(answer(build_trading_bro_question("gm"), telegram_id=7, account="Bot: none running"))
    assert len(fake.calls) == 1
    assert "This message is small talk" in _system(fake.calls[0])
    assert "Bot: none running" in _system(fake.calls[0])
    assert fake.calls[0]["messages"][-1] == {"role": "user", "content": "gm"}


@pytest.mark.parametrize("text", ["btc", "eth", "sol"])
def test_a_bare_coin_is_not_small_talk(text):
    assert not ks._is_casual_message(text)


@pytest.mark.parametrize("text", ["what do you think of my idea", "send me the link", "I drink coffee"])
def test_ink_is_a_word_not_three_letters(text):
    assert not ks._is_ink_question(text)


def test_ink_itself_is_still_seen():
    assert ks._is_ink_question("is ink fast?")


# ── the model is told about the trader, and sees their own words ──────

def test_the_account_and_the_kind_of_message_reach_the_answer(monkeypatch, answer):
    fake = _install(monkeypatch, _FakeLLM())
    asyncio.run(answer(
        build_trading_bro_question("how do deposits work on nado?", mode="product_support"),
        telegram_id=7, account="Bot: Market Maker BTC Grid; state: running"))
    system = _system(fake.calls[-1])
    assert "ACCOUNT\nBot: Market Maker BTC Grid; state: running" in system
    assert "which may be wrong: product_support" in system
    assert fake.calls[-1]["messages"][-1]["content"] == "how do deposits work on nado?"


def test_history_keeps_what_the_user_typed_not_the_frame(monkeypatch, answer):
    _install(monkeypatch, _FakeLLM())
    asyncio.run(answer(build_trading_bro_question("how do deposits work on nado?"), telegram_id=7))
    said = [m["content"] for m in ks._chat_history[7] if m["role"] == "user"]
    assert said == ["how do deposits work on nado?"]


def test_the_lookup_step_sees_the_last_exchange(monkeypatch):
    fake = _install(monkeypatch, _FakeLLM())
    ks._run_agent_pipeline("and eth?", "xai", "mainnet", [
        {"role": "user", "content": "price of btc"}, {"role": "assistant", "content": "It is 1."}])
    roles = [m["role"] for m in fake.calls[0]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]


# ── a stream that broke is not answered twice ─────────────────────────

def test_a_broken_stream_keeps_what_was_said_and_adds_no_second_answer(monkeypatch):
    fake = _install(monkeypatch, _FakeLLM(chunks=("Half an answer. ", "never sent"), fail_after=1))
    monkeypatch.setattr(ks, "_get_openai_client", lambda: fake)
    text = asyncio.run(_stream(build_trading_bro_question("how do deposits work on nado?"), telegram_id=7))
    assert text == "Half an answer. "
    assert len([c for c in fake.calls if c.get("stream")]) == 1
