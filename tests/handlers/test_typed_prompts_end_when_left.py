"""ui-trade-card-input-survives-home, ui-alert-typo-drops-pending.

A trade card waiting for a typed size kept taking every message after the user had
gone Home: "close all" got no answer at all and an alert price became the card's
size. An alert prompt did the opposite: one typo ended it, so the corrected price
created nothing.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.handlers.test_preview_network_binding import (  # noqa: F401
    MAINNET, _card_to, h, messages, trade_card, trade_card_cb,
)
from tests.handlers.md2 import find_problems
from src.nadobro import i18n
from src.nadobro.handlers import state_reset


@pytest.fixture
def app(h, monkeypatch):  # noqa: F811
    from src.nadobro.handlers import vault_handler

    h.alerts, h.commands = [], []

    def _alert(_uid, product, condition, target):
        h.alerts.append((product, condition, target))
        return {"success": True, "product": product}

    async def _position(_u, _c, _t, text):
        h.commands.append(text)
        return True

    async def _relay(*_a):
        return {"handled": False}

    async def _no(*_a, **_k):
        return False

    monkeypatch.setattr(messages, "create_alert", _alert)
    monkeypatch.setattr(messages, "handle_position_management_intent", _position)
    monkeypatch.setattr(messages, "relay_user_reply_to_lowiqpts", _relay)
    monkeypatch.setattr(vault_handler, "handle_vault_text", _no)
    return h


def _session(h):  # noqa: F811
    return h.ctx.user_data.get(trade_card.TRADE_CARD_SESSION_KEY) or {}


async def _to_text_step(h, state):  # noqa: F811
    """Leave a real card waiting for typed text."""
    if state == "limit_price":
        sid = await _card_to(h, order_type="limit", stop_after="size")
    elif state == "size_custom_input":
        sid = await _card_to(h, order_type="market", stop_after="product")
        await h.tap(h.button(trade_card_cb(sid, "lev", "5")))
        await h.tap(h.button(trade_card_cb(sid, "size_custom")))
    else:
        sid = await _card_to(h, order_type="market", stop_after="product")
        await h.tap(h.button(trade_card_cb(sid, "lev", "5")))
        await h.tap(h.button(trade_card_cb(sid, "size", "")))
        await h.tap(h.button(trade_card_cb(sid, "tpsl", "edit")))
        await h.tap(h.button(trade_card_cb(sid, "tp_prompt" if state == "tp_input" else "sl_prompt")))
    assert _session(h)["state"] == state
    return sid


STATES = ("size_custom_input", "limit_price", "tp_input", "sl_input")


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("way_out", ["reply_home", "start", "alert:menu", "strategy:preview:grid", "wallet:view"])
def test_leaving_the_card_ends_its_typed_input(app, state, way_out):
    async def go():
        await _to_text_step(app, state)
        before = {k: _session(app).get(k) for k in ("size", "limit_price", "tp", "sl")}
        if way_out == "reply_home":
            await app.say("🏠 Home")
        elif way_out == "start":
            state_reset.clear_pending_user_state(app.ctx, 7_300_001)
        else:
            await app.tap(way_out, message_id=909)
        await app.say("close all")
        await app.tap("alert:cond:BTC:above", message_id=909)
        await app.say("95000")
        assert app.commands == ["close all"]
        assert app.alerts == [("BTC", "above", 95000.0)]
        assert {k: _session(app).get(k) for k in before} == before

    asyncio.run(go())


@pytest.mark.parametrize("state", STATES)
def test_the_card_the_user_left_still_works_when_they_come_back(app, state):
    async def go():
        sid = await _to_text_step(app, state)
        await app.tap("wallet:view", message_id=909)
        await app.tap(trade_card_cb(sid, "back"))           # the button still on that card
        back = {"size_custom_input": "size", "limit_price": "size"}.get(state, "tpsl_edit")
        assert _session(app)["state"] == back
        if state == "size_custom_input":                    # ...and asks for a size again
            await app.tap(app.button(trade_card_cb(sid, "size_custom")))
            await app.say("0.25")
            assert _session(app)["size"] == 0.25

    asyncio.run(go())


@pytest.mark.parametrize("state,key", list(zip(STATES, ("size", "limit_price", "tp", "sl"))))
def test_the_card_still_takes_the_number_it_asked_for(app, state, key):
    async def go():
        await _to_text_step(app, state)
        await app.say("0.5")
        assert _session(app)[key] == 0.5

    asyncio.run(go())


@pytest.mark.parametrize("text", ["ten", "1,5", "nan", "inf", "-1", "0", "sl 1.5"])
def test_a_mistyped_card_number_is_answered_and_does_not_keep_the_card_alive(app, text):
    async def go():
        await _to_text_step(app, "size_custom_input")
        session = _session(app)
        size, stamp = session.get("size"), session["last_updated"] - 800
        session["last_updated"] = stamp
        mark = app.screen.mark()
        await app.say(text)
        assert "trade card is waiting for a number" in "\n".join(app.screen.texts(mark))
        assert (session.get("size"), session["state"]) == (size, "size_custom_input")
        assert session["last_updated"] == stamp and not app.commands

    asyncio.run(go())


def test_a_command_typed_at_the_card_is_obeyed(app):
    async def go():
        await _to_text_step(app, "size_custom_input")
        await app.say("close all")
        assert app.commands == ["close all"]
        await app.say("close 0.5 btc")
        assert app.commands == ["close all", "close 0.5 btc"]

    asyncio.run(go())


def test_a_desk_order_typed_at_the_card_reaches_the_desk(app, monkeypatch):
    from src.nadobro.trading import desk_plans

    desk = []

    async def _takes(_u, _c, _t, text):
        desk.append(text)
        return True

    async def _no(*_a, **_k):
        return False

    monkeypatch.setattr(messages, "handle_position_management_intent", _no)
    monkeypatch.setattr("src.nadobro.handlers.desk_handler.handle_desk_text", _takes)
    monkeypatch.setattr(desk_plans, "resolve_catalogs", lambda *_a, **_k: ({"BTC", "ETH"}, {"KBTC", "WETH"}))

    async def go():
        await _to_text_step(app, "size_custom_input")
        size = _session(app).get("size")
        await app.say("twap buy 1 btc over 2h")
        assert desk == ["twap buy 1 btc over 2h"] and _session(app).get("size") == size

    asyncio.run(go())


def test_an_expired_card_takes_nothing(app):
    async def go():
        await _to_text_step(app, "size_custom_input")
        _session(app)["last_updated"] -= 901
        await app.say("close all")
        assert app.commands == ["close all"] and not _session(app)

    asyncio.run(go())


# --------------------------------------------------------------------------- alerts
@pytest.mark.parametrize("cond,typed,target", [
    ("above", "95,000", 95000.0), ("above", "$95,000.50", 95000.5), ("below", "$ 0.0215", 0.0215),
    ("above", "1,250,000", 1250000.0), ("funding_above", "0.01%", 0.01), ("funding_below", "-0.02 %", -0.02),
    ("pnl_below", "-$50", -50.0), ("pnl_below", "$-50", -50.0), ("above", "1e5", 100000.0),
])
def test_an_alert_price_is_read_the_way_people_write_it(app, cond, typed, target):
    async def go():
        await app.tap(f"alert:cond:BTC:{cond}")
        await app.say(typed)
        assert app.alerts == [("BTC", cond, target)]
        assert "pending_alert" not in app.ctx.user_data

    asyncio.run(go())


@pytest.mark.parametrize("typed", [
    "0,0215", "95,00", "1,5", "9,5000", "95.000.000", "nan", "inf", "--5", "95k", "ten", "sl 1.5", "5%", "0", "-5",
])
def test_an_unclear_alert_price_is_asked_for_again_and_never_guessed(app, typed):
    async def go():
        await app.tap("alert:cond:BTC:above")
        mark = app.screen.mark()
        await app.say(typed)
        assert not app.alerts and "Invalid value" in "\n".join(app.screen.texts(mark))
        await app.say("95000")
        assert app.alerts == [("BTC", "above", 95000.0)] and not app.commands

    asyncio.run(go())


def test_the_typed_condition_form_also_survives_a_typo(app):
    async def go():
        await app.tap("alert:product:BTC")
        for typo in ("above", "95000", "over 95000", "above 9,5"):
            await app.say(typo)
            assert not app.alerts, typo
        await app.say("above $95,000")
        assert app.alerts == [("BTC", "above", 95000.0)]

    asyncio.run(go())


@pytest.mark.parametrize("first", ["alert:cond:BTC:above", "alert:product:BTC"])
def test_a_command_typed_at_the_alert_prompt_is_obeyed(app, first):
    async def go():
        await app.tap(first)
        await app.say("close all")
        assert app.commands == ["close all"] and "pending_alert" not in app.ctx.user_data

    asyncio.run(go())


@pytest.mark.parametrize("left_by", ["wallet:view", "card:trade:start", "strategy:preview:grid"])
def test_an_alert_prompt_ends_when_the_user_leaves_it(app, left_by):
    async def go():
        await app.tap("alert:cond:BTC:above")
        await app.tap(left_by, message_id=909)
        assert "pending_alert" not in app.ctx.user_data

    asyncio.run(go())


def test_a_failed_save_keeps_the_prompt_for_the_retry(app, monkeypatch):
    def _boom(*_a):
        raise RuntimeError("pool exhausted")

    async def go():
        good = messages.create_alert
        await app.tap("alert:cond:BTC:above")
        monkeypatch.setattr(messages, "create_alert", _boom)
        with pytest.raises(Exception):      # the harness reports the logged error
            await app.say("95000")
        monkeypatch.setattr(messages, "create_alert", good)
        await app.say("95000")
        assert app.alerts == [("BTC", "above", 95000.0)]

    asyncio.run(go())


@pytest.mark.parametrize("lang", ("en", "zh", "fr", "ar", "ru", "ko"))
def test_the_waiting_reply_renders_in_every_language(lang):
    text = i18n.localize_text(messages.CARD_WAITS_FOR_A_NUMBER, lang)
    assert not find_problems(text)
    assert lang == "en" or text != messages.CARD_WAITS_FOR_A_NUMBER
