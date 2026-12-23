"""infra-10: the trade screens read the wallet and the price off the event loop.

A slow gateway used to hold every other user's buttons, Stop included."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")

from src.nadobro.handlers import intent_handlers as ih  # noqa: E402
from src.nadobro.handlers import messages as msgs  # noqa: E402
from src.nadobro.handlers import trade_card as tc  # noqa: E402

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


def test_a_second_tap_on_confirm_finds_nothing_to_place(seen, monkeypatch):
    ctx, sizes = _ctx(), []
    tc._set_trade_card_session(ctx, dict(FLOW))
    monkeypatch.setattr(tc, "ensure_active_wallet_ready", lambda _u: sizes.append(tc._get_trade_card_session(ctx)) or (False, "x"))
    asyncio.run(tc._execute_card_trade(None, ctx, UID, dict(FLOW), network=NET))
    assert len(sizes) == 1 and not sizes[0]
