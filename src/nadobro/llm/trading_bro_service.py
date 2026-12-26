"""Which service answers a chat message: the Market Call desk or the general answer.

A chat message never executes anything here; orders are parsed before this is reached.
"""
from __future__ import annotations

from collections.abc import AsyncIterator

from src.nadobro.llm.conversation_intent import classify_conversation_intent, wants_market_call
from src.nadobro.llm.knowledge_service import answer_nado_question, stream_nado_answer


def answer_mode_for_text(text: str) -> str:
    intent = classify_conversation_intent(text)
    if intent.name in {"chart_ta", "event_predict"}:
        return "market_call"
    if intent.name == "learn":
        q = (text or "").lower()
        if any(term in q for term in ("build", "create", "design", "architecture", "implement", "code")):
            return "strategy_design"
        return "educational_guide"
    if intent.name == "debug":
        return "debugging"
    if intent.name in {"market", "quote"}:
        return "market_analysis"
    if intent.name == "product_support":
        return "product_support"
    if intent.name == "casual":
        return "casual"
    return "general_trading_bro"


def build_trading_bro_question(text: str, *, mode: str | None = None) -> str:
    """The user's words with a guess at what kind of message it is. The voice itself is
    in ``llm/voice.py``, and ``knowledge_service`` takes this frame apart again."""
    selected_mode = mode or answer_mode_for_text(text)
    return f"Mode: {selected_mode}\n\nUser message:\n{text}"


async def stream_trading_bro_answer(
    text: str,
    telegram_id: int | None = None,
    user_name: str | None = None,
    *,
    mode: str | None = None,
    account: str = "",
) -> AsyncIterator[str]:
    if wants_market_call(text):
        from src.nadobro.llm.market_call_service import stream_market_call

        async for chunk in stream_market_call(text, telegram_id=telegram_id, user_name=user_name):
            yield chunk
        return
    framed = build_trading_bro_question(text, mode=mode)
    async for chunk in stream_nado_answer(
            framed, telegram_id=telegram_id, user_name=user_name, account=account):
        yield chunk


async def answer_trading_bro_question(
    text: str,
    telegram_id: int | None = None,
    user_name: str | None = None,
    *,
    mode: str | None = None,
    account: str = "",
) -> str:
    if wants_market_call(text):
        from src.nadobro.llm.market_call_service import stream_market_call

        chunks: list[str] = []
        async for chunk in stream_market_call(text, telegram_id=telegram_id, user_name=user_name):
            chunks.append(chunk)
        return "".join(chunks)
    framed = build_trading_bro_question(text, mode=mode)
    return await answer_nado_question(
        framed, telegram_id=telegram_id, user_name=user_name, account=account)
