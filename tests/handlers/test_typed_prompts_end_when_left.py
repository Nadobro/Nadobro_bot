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
    h, messages,
)
from src.nadobro.notify import alert_service


@pytest.fixture
def app(h, monkeypatch):  # noqa: F811
    from src.nadobro.handlers import vault_handler

    h.alerts, h.commands = [], []

    def _alert(_uid, product, condition, target, **_k):
        h.alerts.append((product, condition, target))
        return {"success": True, "alert_id": len(h.alerts), "product": product}

    async def _position(_u, _c, _t, text):
        h.commands.append(text)
        return True

    async def _relay(*_a):
        return {"handled": False}

    async def _no(*_a, **_k):
        return False

    monkeypatch.setattr(alert_service, "create_alert", _alert)
    monkeypatch.setattr(messages, "handle_position_management_intent", _position)
    monkeypatch.setattr(messages, "relay_user_reply_to_lowiqpts", _relay)
    monkeypatch.setattr(vault_handler, "handle_vault_text", _no)
    return h


# --------------------------------------------------------------------------- alerts
@pytest.mark.parametrize("cond,typed,target", [
    ("above", "95,000", 95000.0), ("above", "$95,000.50", 95000.5), ("below", "$ 0.0215", 0.0215),
    ("above", "1,250,000", 1250000.0), ("funding_above", "0.01%", 0.01), ("funding_below", "-0.02 %", -0.02),
    ("pnl_below", "-$50", -50.0), ("pnl_below", "$-50", -50.0), ("above", "1e5", 100000.0),
    ("above", "95k", 95000.0), ("above", "$1.2M", 1200000.0), ("pnl_above", "2k", 2000.0),
])
def test_an_alert_price_is_read_the_way_people_write_it(app, cond, typed, target):
    async def go():
        await app.tap(f"alert:cond:BTC:{cond}")
        await app.say(typed)
        assert app.alerts == [("BTC", cond, target)]
        assert "x_wait" not in app.ctx.user_data and "Alert set" in app.screen.texts()[-1]

    asyncio.run(go())


@pytest.mark.parametrize("typed", [
    "0,0215", "95,00", "1,5", "9,5000", "95.000.000", "nan", "inf", "--5", "95kk", "ten", "sl 1.5", "5%", "0", "-5",
])
def test_an_unclear_alert_price_is_asked_for_again_and_never_guessed(app, typed):
    async def go():
        await app.tap("alert:cond:BTC:above")
        mark = app.screen.mark()
        await app.say(typed)
        assert not app.alerts and "That is not a number." in "\n".join(app.screen.texts(mark))
        await app.say("95000")
        assert app.alerts == [("BTC", "above", 95000.0)] and not app.commands

    asyncio.run(go())


def test_a_rate_takes_no_shorthand(app):
    async def go():
        await app.tap("alert:cond:BTC:funding_above")
        await app.say("1k")
        assert not app.alerts and "That is not a number." in app.screen.texts()[-1]

    asyncio.run(go())


@pytest.mark.parametrize("first", ["alert:cond:BTC:above", "alert:product:BTC"])
def test_a_command_typed_at_the_alert_prompt_is_obeyed(app, first):
    async def go():
        await app.tap(first)
        await app.say("close all")
        assert app.commands == ["close all"] and not app.alerts

    asyncio.run(go())


@pytest.mark.parametrize("left_by", ["wallet:view", "card:trade:start", "strategy:preview:grid"])
def test_an_alert_prompt_ends_when_the_user_leaves_it(app, left_by):
    async def go():
        await app.tap("alert:cond:BTC:above")
        await app.tap(left_by, message_id=909)
        assert app.ctx.user_data.get("x_wait", {}).get("area") != "alerts"

    asyncio.run(go())


def test_a_failed_save_keeps_the_prompt_for_the_retry(app, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("pool exhausted")

    async def go():
        good = alert_service.create_alert
        await app.tap("alert:cond:BTC:above")
        monkeypatch.setattr(alert_service, "create_alert", _boom)
        with pytest.raises(Exception):      # the harness reports the logged error
            await app.say("95000")
        monkeypatch.setattr(alert_service, "create_alert", good)
        await app.say("95000")
        assert app.alerts == [("BTC", "above", 95000.0)]

    asyncio.run(go())


