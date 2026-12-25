"""ui-strategy-input-survives-back: a "type a number" prompt ends when the user leaves it.

Nothing cancelled the Custom Margin prompt except a nav:* tap, and it was persisted
for an hour. "close all" got "Invalid value", and a price typed for an alert (or a
size typed for a trade) was saved as the strategy's margin instead.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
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

    p("src.nadobro.handlers.taps.start.unasked", _no)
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
    p(callbacks.trade_tap, "old_button", _drawn)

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


@pytest.mark.parametrize("text", ["150", "150%", "150 %"])
def test_a_percentage_may_be_typed_with_its_sign(chat, text):
    chat.tap("strategy:input:grid:tp_pct")
    chat.say(text)
    assert chat.cards.conf("grid")["tp_pct"] == 150.0


@pytest.mark.parametrize("strategy", ["rgrid", "dgrid"])
def test_a_plain_stop_for_the_grid_family_reaches_the_key_it_runs_on(chat, strategy):
    """RG-6: it was saved as ``sl_pct``, which these two never read."""
    chat.tap(f"strategy:set:{strategy}:sl_pct:20")
    assert chat.cards.conf(strategy)["rgrid_stop_loss_pct"] == 20.0


DESK_ORDERS = [
    "twap buy 1 btc over 2h", "sell 0.5 eth at 3000", "long 0.01 btc if btc drops below 90000",
    "Accumulate 5 ETH over 24h", "long btc 100 usdc at 5x", "please buy $50 of eth",
]


@pytest.fixture
def desk(chat, monkeypatch):
    """The desk parser over a fixed catalog; what reaches the desk is recorded."""
    from src.nadobro.trading import desk_plans

    taken = []

    async def _takes(_u, _c, _t, text):
        taken.append(text)
        return True

    monkeypatch.setattr("src.nadobro.handlers.messages.handle_position_management_intent", _declines)
    monkeypatch.setattr("src.nadobro.handlers.desk_handler.handle_desk_text", _takes)
    monkeypatch.setattr(desk_plans, "resolve_catalogs", lambda *_a, **_k: ({"BTC", "ETH"}, {"KBTC", "WETH"}))
    chat.no_relay()
    return taken


@pytest.mark.parametrize("text", DESK_ORDERS)
def test_a_desk_order_typed_at_a_prompt_reaches_the_desk(chat, desk, text):
    margin = _margin(chat)
    for prompt in ("strategy:input:grid:notional_usd", "alert:cond:BTC:above"):
        chat.tap(prompt)
        chat.say(text)
        assert desk.pop() == text, prompt
        assert "pending_strategy_input" not in chat.ctx.user_data and "pending_alert" not in chat.ctx.user_data
    assert not chat.cards.replies and not chat.cards.alerts and _margin(chat) == margin


@pytest.mark.parametrize("text", ["5 eth", "set sl 94000 btc", "should I buy btc at 90000?", "i would like to long at 5x please"])
def test_a_text_that_is_not_a_whole_order_is_asked_for_again(chat, desk, text):
    chat.tap("strategy:input:mid:directional_bias")
    chat.say(text)
    assert not desk and "Invalid value" in chat.cards.replies[-1]
    assert "pending_strategy_input" in chat.ctx.user_data


def test_a_slash_command_ends_the_typed_prompts(chat, desk):
    """/desk used to leave the margin prompt armed, and the order typed next was refused."""
    from src.nadobro.handlers.update_serialization import with_user_serialized

    seen = []

    async def _cmd_desk(_update, context):
        seen.append((KEY in chat.cards.kv, "pending_alert" in context.user_data, "x_wait" in context.user_data))

    chat.tap("strategy:input:grid:notional_usd")
    chat.ctx.user_data.update(pending_alert={"product": "BTC"}, x_wait={"area": "tr", "what": "margin:1", "network": "testnet"})
    update = SimpleNamespace(message=SimpleNamespace(text="/desk"), effective_user=SimpleNamespace(id=UID))
    asyncio.run(with_user_serialized(_cmd_desk)(update, chat.ctx))
    assert seen == [(False, False, False)] and "pending_strategy_input" not in chat.ctx.user_data
    margin = _margin(chat)
    chat.say("95000")
    assert _margin(chat) == margin and not chat.cards.alerts


def test_every_command_is_registered_behind_that_wrapper():
    """Read, not imported: main.py loads the developer's .env."""
    source = (Path(__file__).resolve().parents[2] / "main.py").read_text()
    registered = re.findall(r"add_handler\(CommandHandler\((.*)\)\)$", source, re.MULTILINE)
    assert len(registered) == source.count("CommandHandler(") >= 15
    assert all("with_user_serialized(" in line for line in registered)
    names = [line.split('"')[1] for line in registered]
    assert len(names) == len(set(names)), "the second handler of a command never runs"
    from src.nadobro.screens.start import commands

    assert {name for name, _words in commands()} <= set(names)
