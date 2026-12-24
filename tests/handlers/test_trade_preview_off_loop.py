"""infra-10: the trade screens read the wallet and the price off the event loop.

A slow gateway used to hold every other user's buttons, Stop included."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")

from src.nadobro.handlers import callbacks as cb  # noqa: E402
from src.nadobro.handlers import intent_handlers as ih  # noqa: E402
from src.nadobro.handlers import messages as msgs  # noqa: E402
from src.nadobro.handlers import trade_card as tc  # noqa: E402
from src.nadobro.handlers.network_guard import bind_cb  # noqa: E402

UID, NET = 9, "mainnet"


class _Client:
    def __init__(self, seen):
        self.seen = seen

    def get_market_price(self, _pid):
        self.seen.append(threading.current_thread())
        return {"mid": 60_000.0}


@pytest.fixture
def seen(monkeypatch):
    seen: list = []

    def _off(result):
        return lambda *a, **k: seen.append(threading.current_thread()) or result

    async def _none(*_a, **_k):
        return None

    async def _net(_uid):
        return NET

    p = monkeypatch.setattr
    for mod in (msgs, tc, ih):
        p(mod, "ensure_active_wallet_ready", _off((False, "no wallet")))
        p(mod, "get_user_readonly_client", _off(_Client(seen)))
        p(mod, "get_product_id", _off(2))
        p(mod, "get_product_max_leverage", _off(50))
        p(mod, "is_trading_paused", lambda: False)
        p(mod, "get_resume_step", lambda _u: "complete")
    p(msgs, "_reply_loc", _none)
    p(msgs, "active_network", _net)
    p(msgs, "_get_user_settings", lambda *_a: {})
    p(tc, "_edit_message_safely", _none)
    p(tc, "get_user_settings", lambda _u: (NET, {}))
    p(ih, "_reply_md_safe", _none)
    p(ih, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value=NET)))
    p(ih, "get_user_settings", lambda _u: (NET, {}))
    return seen


def _ctx():
    return SimpleNamespace(user_data={}, bot=None)


UPDATE = SimpleNamespace(message=SimpleNamespace(), callback_query=None)
FLOW = {"network": NET, "product": "BTC", "size": 0.1, "leverage": 2, "state": "tpsl"}
STEPS = {
    "chat_preview": lambda: msgs._move_to_confirm(UPDATE, _ctx(), UID, dict(FLOW)),
    "chat_execute": lambda: msgs._execute_trade_flow(UPDATE, _ctx(), UID, dict(FLOW)),
    "card_preview": lambda: tc._load_preview_fields(dict(FLOW), UID),
    "card_execute": lambda: tc._execute_card_trade(None, _ctx(), UID, dict(FLOW), network=NET),
    "text_position": lambda: ih.handle_position_management_intent(UPDATE, _ctx(), UID, "close all positions"),
}


@pytest.mark.parametrize("step", sorted(STEPS))
def test_no_venue_read_runs_on_the_event_loop(seen, step):
    asyncio.run(STEPS[step]())
    assert seen and threading.main_thread() not in seen


def test_the_card_still_shows_the_price(seen):
    session = dict(FLOW)
    asyncio.run(tc._load_preview_fields(session, UID))
    assert session["price"] == 60_000.0 and session["est_margin"] == pytest.approx(3_000.0)


PENDING = {"direction": "long", "product": "BTC", "order_type": "market", "size": 0.1, "leverage": 2, "network": NET}


def _card(ctx):
    tc._set_trade_card_session(ctx, dict(FLOW, session_id="abc", state="confirm", origin_chat_id=1, origin_message_id=2))
    query = SimpleNamespace(message=SimpleNamespace(chat_id=1, message_id=2))
    update = SimpleNamespace(callback_query=query, message=None)
    return lambda: tc.handle_trade_card_callback(update, ctx, UID, "card:trade:abc:confirm")


def _chat(ctx):
    msgs._set_trade_flow(ctx, dict(FLOW))
    return lambda: msgs._handle_trade_flow_button(UPDATE, ctx, UID, "trade_flow:confirm")


def _typed(ctx):
    ctx.user_data[ih.PENDING_TEXT_TRADE_KEY] = {**PENDING, "_ts": time.time()}
    return lambda: ih.handle_pending_text_trade_confirmation(UPDATE, ctx, UID, "confirm")


def _preview(ctx):
    ctx.user_data["pending_trade"] = {**PENDING, "action": "long"}
    return lambda: cb._handle_exec_trade(None, bind_cb("exec_trade:1", NET), UID, ctx)


@pytest.mark.parametrize("screen", [_card, _chat, _typed, _preview])
def test_two_quick_confirms_place_one_trade(seen, monkeypatch, screen):
    """Updates run side by side: both taps used to read the trade before either took it."""
    ctx, placed, edits, stored = _ctx(), [], [], [dict(PENDING)]

    async def _net(_uid):
        await asyncio.sleep(0.005)               # a database read
        return NET

    async def _place(_q, _c, _u, action):
        await asyncio.sleep(0.02)
        placed.append(action["type"])

    async def _edit(_q, text, *_a, **_k):
        edits.append(text)

    p = monkeypatch.setattr
    for mod in (msgs, tc, ih, cb):
        p(mod, "active_network", _net)
    for mod in (msgs, tc, ih):
        p(mod, "ensure_active_wallet_ready", lambda _u: (True, ""))
    p(msgs, "execute_action_directly", _place)
    p(tc, "_edit_message_safely", _edit)
    p(cb, "_edit_loc", _edit)
    p(cb, "check_trading_readiness", lambda _u: SimpleNamespace(ok=True))
    p(cb, "_get_user_settings", lambda *_a: {})
    p(ih, "load_text_trade_pending", lambda _u: stored[0] if stored else None)
    p(ih, "clear_text_trade_pending", lambda _u: stored.clear())
    tap = screen(ctx)

    async def _go():
        await asyncio.gather(tap(), tap())
        await tap()                              # and a late third one

    asyncio.run(_go())
    assert len(placed) == 1
    if screen is _card:
        assert edits == [], "a second tap must not call the trade it repeats expired"


@pytest.mark.parametrize("why", ["not_ready", "other_card"])
def test_a_preview_that_could_not_be_placed_can_be_confirmed_again(seen, monkeypatch, why):
    ctx = _ctx()
    _preview(ctx)

    async def _net(_uid):
        return NET

    async def _none(*_a, **_k):
        return None

    p = monkeypatch.setattr
    p(cb, "active_network", _net)
    p(cb, "refuse_query", _none)
    p(cb, "_show_trading_readiness_block", _none)
    p(cb, "check_trading_readiness", lambda _u: SimpleNamespace(ok=False))
    card = NET if why == "not_ready" else "testnet"
    asyncio.run(cb._handle_exec_trade(None, bind_cb("exec_trade:1", card), UID, ctx))
    assert ctx.user_data["pending_trade"]["size"] == 0.1
