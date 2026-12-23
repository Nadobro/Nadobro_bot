"""ui-strategy-input-survives-back: a "type a number" prompt ends when the user leaves it.

Nothing cancelled the Custom Margin prompt except a nav:* tap, and it was persisted
for an hour. "close all" got "Invalid value", and a price typed for an alert (or a
size typed for a trade) was saved as the strategy's margin instead.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from tests.handlers.strategy_card_rig import UID, cards  # noqa: F401



async def _declines(*_a, **_k):
    return False


KEY = f"strategy_pending_input:{UID}"


@pytest.fixture
def chat(cards, monkeypatch):
    """Real button router and real message dispatcher; the far ends are recorded."""
    from src.nadobro.handlers import alerts_handler, callbacks, messages, vault_handler

    chat = SimpleNamespace(cards=cards, commands=[], relayed=[], ctx=cards.ctx)
    p = monkeypatch.setattr

    async def _no(*_a, **_k):
        return False

    def _records(name):
        async def _sink(*a, **_k):
            chat.commands.append((name, a[-1]))
            return True
        return _sink

    async def _relay(_ctx, _chat, text):
        chat.relayed.append(text)
        return {"handled": True, "ok": True}

    async def _drawn(*_a, **_k):
        return None

    p(messages, "_handle_wallet_flow", _no)
    p(messages, "handle_pending_text_trade_confirmation", _no)
    p(messages, "_handle_pending_text_close_all_confirmation", _no)
    p(messages, "handle_position_management_intent", _records("position"))
    p(messages, "_handle_interaction_intent_message", _records("view"))
    p(messages, "handle_trade_intent_message", _no)
    p(messages, "relay_user_reply_to_lowiqpts", _relay)
    p(vault_handler, "handle_vault_text", _no)
    p(callbacks, "_edit_loc", _drawn)
    p(alerts_handler, "_edit_loc", _drawn)
    p(alerts_handler, "get_user", lambda *_a: cards.user)
    p(callbacks, "get_user", lambda *_a: cards.user)
    p(callbacks, "_handle_portfolio", _drawn)
    p(callbacks, "_handle_points", _drawn)
    p(callbacks, "handle_trade_card_callback", _drawn)

    async def _relay_idle(*_a):
        return {"handled": False}

    chat.no_relay = lambda: p(messages, "relay_user_reply_to_lowiqpts", _relay_idle)

    def tap(data):
        async def _answer(*_a, **_k):
            return None

        query = SimpleNamespace(data=data, answer=_answer, message=None, from_user=SimpleNamespace(id=UID))
        asyncio.run(callbacks._handle_callback_inner(
            SimpleNamespace(callback_query=query), chat.ctx, query, data, UID, 0.0))

    def say(text):
        update = SimpleNamespace(message=SimpleNamespace(text=text), effective_chat=SimpleNamespace(id=1),
                                 effective_user=SimpleNamespace(id=UID, username="u"))
        asyncio.run(messages._handle_message_inner(update, chat.ctx, UID, "u", text, 0.0))

    def restart():
        """Memory is gone, bot_state is not."""
        chat.ctx.user_data.clear()

    chat.tap, chat.say, chat.restart = tap, say, restart
    return chat


def _margin(chat):
    return chat.cards.conf("grid")["notional_usd"]


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("left_by", [
    "strategy:config_section:grid:setup", "strategy:config:grid", "strategy:preview:grid",
    "strategy:set:grid:spread_bp:10", "portfolio:view", "points:view", "home:mode", "card:trade:start",
])
def test_any_other_button_ends_the_prompt(chat, left_by, restarted):
    margin = _margin(chat)
    chat.tap("strategy:input:grid:notional_usd")
    assert KEY in chat.cards.kv
    if restarted:
        chat.restart()
    chat.tap(left_by)
    assert KEY not in chat.cards.kv and "pending_strategy_input" not in chat.ctx.user_data
    chat.say("95000")
    assert _margin(chat) == margin
    assert chat.relayed == ["95000"]


@pytest.mark.parametrize("restarted", [False, True])
def test_a_price_typed_for_an_alert_creates_the_alert(chat, restarted):
    margin = _margin(chat)
    chat.tap("strategy:input:grid:notional_usd")
    if restarted:
        chat.restart()
    chat.tap("alert:cond:BTC:above")
    chat.say("95000")
    assert chat.cards.alerts == [("BTC", "above", 95000.0)]
    assert _margin(chat) == margin


def test_the_prompt_still_takes_the_number_it_asked_for(chat):
    for restarted, value in ((False, 150.0), (True, 175.0)):
        chat.tap("strategy:input:grid:notional_usd")
        if restarted:
            chat.restart()
        chat.say(f"{value:g}")
        assert _margin(chat) == value
        assert KEY not in chat.cards.kv


@pytest.mark.parametrize("text", ["close all", "Close everything", "close 0.5 btc", "what is my pnl?"])
def test_a_command_typed_at_the_prompt_is_obeyed(chat, monkeypatch, text):
    if "pnl" in text:       # not a position command: it goes on to the views
        monkeypatch.setattr("src.nadobro.handlers.messages.handle_position_management_intent", _declines)
        monkeypatch.setattr("src.nadobro.handlers.desk_handler.handle_desk_text", _declines)
    chat.no_relay()
    margin = _margin(chat)
    chat.tap("strategy:input:grid:notional_usd")
    chat.say(text)
    assert chat.commands == [("view" if "pnl" in text else "position", text)]
    assert not chat.cards.replies and _margin(chat) == margin
    assert KEY not in chat.cards.kv


def test_an_alert_price_must_be_a_number(chat, text="nan"):
    chat.tap("alert:cond:BTC:above")
    chat.say(text)
    assert not chat.cards.alerts and "Invalid value" in chat.cards.replies[-1]


@pytest.mark.parametrize("text", ["1,5", "150$", "$ 150", "5 %", "ten", "nan", "inf", "-inf", "sl 1.5", "150 usd"])
def test_a_mistyped_number_is_asked_for_again(chat, text):
    """Never handed on: "sl 1.5" typed at a stop prompt must not move a live stop."""
    margin = _margin(chat)
    chat.tap("strategy:input:grid:notional_usd")
    chat.say(text)
    assert "Invalid value" in chat.cards.replies[-1]
    assert not chat.commands and not chat.relayed
    assert _margin(chat) == margin and json.loads(chat.cards.kv[KEY])["field"] == "notional_usd"
