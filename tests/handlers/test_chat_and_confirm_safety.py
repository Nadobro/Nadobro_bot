"""Chat never starts or stops a strategy on a question, and "confirm" only ever confirms
what is on the screen (final review of the merged fixes, screens U1, U3 and U4)."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace as NS

import pytest

from tests.handlers import test_preview_network_binding as rig
from tests.handlers.test_preview_network_binding import MAINNET, _card_to, h, messages  # noqa: F401
from tests.handlers.test_typed_prompts_end_when_left import app  # noqa: F401
from src.nadobro.handlers import desk_handler
from src.nadobro.llm import managed_agent_service as ma

REAL_AGENT, REAL_DESK = messages._handle_managed_agent_message, desk_handler.handle_desk_text


@pytest.mark.parametrize("text", [
    "should I start grid on BTC?", "what happens if I run dgrid on BTC", "don't start grid BTC",
    "why did you start grid BTC?", "never run volume again", "is it smart to launch mid", "I don’t want to run grid",
])
def test_a_question_or_a_refusal_is_not_a_start(text):
    assert not ma._is_strategy_start_request(text)


@pytest.mark.parametrize("text", [
    "start grid on BTC", "ok please run dgrid ETH", "can you start mid on BTC?", "launch volume bot", "let's run r-grid",
])
def test_a_request_is_a_start(text):
    assert ma._is_strategy_start_request(text)


@pytest.mark.parametrize("text", ["what does stop all do?", "don't stop all", "why did you stop all my bots"])
def test_a_question_about_stopping_stops_nothing(text):
    assert not ma._is_strategy_stop_request(text)


def test_a_start_asked_for_in_chat_opens_the_start_card(h, monkeypatch):  # noqa: F811
    async def _relay(*_a):
        return {"handled": False}

    async def _quiet(*_a):
        return None

    p = monkeypatch.setattr
    p(messages, "_handle_managed_agent_message", REAL_AGENT)
    p(desk_handler, "handle_desk_text", REAL_DESK)
    p(desk_handler, "resolve_catalogs", lambda *_a: ({"BTC", "ETH"}, {"KBTC"}))
    p(messages, "is_managed_agent_enabled", lambda *_a: True)
    p(messages, "relay_user_reply_to_lowiqpts", _relay)
    p(messages, "_typing_heartbeat", _quiet)
    p(rig._Message, "chat", None, raising=False)
    p(messages, "start_user_bot", lambda *_a, **_k: pytest.fail("started from chat"))
    p(ma, "check_trading_readiness", lambda *_a, **_k: NS(ok=True, code="", reason=""))
    p(ma, "get_perp_products", lambda *_a, **_k: ["BTC", "ETH"])
    asyncio.run(h.say("start grid on ETH 4x"))
    assert h.button("strategy:preview:grid")
    assert h.ctx.user_data["strategy_pair:grid"] == "ETH"
    assert "Nothing is running yet" in "\n".join(h.screen.texts(0))


@pytest.fixture
def chat(h, monkeypatch):  # noqa: F811
    async def _relay(*_a):
        return {"handled": False}

    monkeypatch.setattr(messages, "relay_user_reply_to_lowiqpts", _relay)
    return h


@pytest.mark.parametrize("first", ["close all", "buy 0.01 BTC 5x market"])
def test_confirm_under_a_newer_card_runs_nothing_older(chat, first):
    async def go():
        await chat.say(first)
        await _card_to(chat, order_type="limit", stop_after="size")
        await chat.say("50000")
        mark = chat.screen.mark()
        await chat.say("confirm")
        return chat.screen.texts(mark)

    shown = "\n".join(asyncio.run(go()))
    rig._assert_nothing_executed(chat)
    assert "Nothing is waiting for a confirm" in shown


def test_a_close_all_typed_at_the_cards_price_step_is_gone_after_the_price(chat):
    async def go():
        sid = await _card_to(chat, order_type="limit", stop_after="size")
        await chat.say("close all")
        await chat.tap(rig.trade_card_cb(sid, "back"))
        await chat.tap(chat.button(rig.trade_card_cb(sid, "size")))
        await chat.say("50000")
        await chat.say("confirm")

    asyncio.run(go())
    rig._assert_nothing_executed(chat)


@pytest.mark.parametrize("prompt", [
    "pending_question", "pending_bro_input", "pending_admin_copy_wallet", "vault_pending_amount", "x_wait",
])
def test_an_alert_price_goes_to_the_alert_and_not_to_an_older_prompt(app, prompt):  # noqa: F811
    app.ctx.user_data[prompt] = {"field": "budget_usd", "network": rig.TESTNET, "area": "copy", "what": "total"}

    async def go():
        await app.tap("alert:cond:BTC:above", message_id=909)
        await app.say("95000")

    asyncio.run(go())
    assert [a[2] for a in app.alerts] == [95000.0]
    assert prompt not in app.ctx.user_data


def test_a_tap_forgets_a_typed_trade_saved_before_a_restart(h):  # noqa: F811
    h.bot_state[f"text_trade_pending:{rig.UID}"] = {"network": rig.TESTNET, "product": "BTC"}
    asyncio.run(h.tap("nav:main", message_id=909))
    assert f"text_trade_pending:{rig.UID}" not in h.bot_state


def test_a_failed_clear_is_tried_again_at_the_next_tap(monkeypatch):
    from src.nadobro.handlers import state_reset as sr

    answers, calls = [False, True, True], []

    def _clear(_uid):
        calls.append(threading.current_thread() is threading.main_thread())
        return answers.pop(0)

    monkeypatch.setattr(sr, "clear_text_trade_pending", _clear)
    monkeypatch.setattr(sr, "clear_text_close_all_pending", lambda _u: True)
    ctx = NS(user_data={})

    async def go():
        for _ in range(3):
            await sr.leave_typed_confirms(ctx, 1, "nav:main")

    asyncio.run(go())
    assert len(calls) == 2 and not any(calls)
