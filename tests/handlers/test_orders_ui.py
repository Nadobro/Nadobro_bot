"""What the user is told about an order: no TP/SL offered on a limit order that cannot
carry it (orders-limit-tpsl-dropped), and an order whose reply was lost is "not
confirmed", never "failed" (unknownoutcomesiblings-07)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import formatters as F  # noqa: E402
from src.nadobro.handlers import intent_handlers as ih  # noqa: E402
from src.nadobro.handlers import messages as M  # noqa: E402
from src.nadobro.handlers import trade_card as tc  # noqa: E402

LOST = {"success": False, "pending": True, "outcome_unknown": True,
        "error": "The exchange did not confirm this order, so it may have gone through."}


class _Chat:
    def __init__(self):
        self.said, self.text = [], ""

    async def reply_text(self, text, **_k):
        self.said.append(text)

    async def edit_message_text(self, text="", **_k):
        self.said.append(text)


def _ctx(**data):
    chat = _Chat()
    return chat, SimpleNamespace(user_data=data, bot=chat)


@pytest.fixture(autouse=True)
def _network(monkeypatch):
    async def _active(_uid):
        return "mainnet"

    for mod in (M, tc):
        monkeypatch.setattr(mod, "active_network", _active)


def test_the_card_goes_from_the_limit_price_to_the_preview():
    session = {"session_id": "s", "state": "limit_price", "order_type": "limit", "product": "BTC", "size": 0.01,
               "leverage": 5, "direction": "long", "network": "mainnet", "tp": 65_000.0, "sl": 1.0,
               "origin_chat_id": 1, "origin_message_id": 1}
    chat, ctx = _ctx()
    tc._set_trade_card_session(ctx, session)
    assert asyncio.run(tc.handle_trade_card_text_input(SimpleNamespace(message=chat), ctx, 1, "59000")) is True
    assert session["state"] == "confirm" and not session.get("tp") and not session.get("sl")
    assert "Trade Preview" in chat.said[-1] and "Take Profit" not in chat.said[-1]


@pytest.mark.parametrize("order_type,back", [("limit", "limit_price"), ("market", "tpsl")])
def test_back_from_the_cards_preview(order_type, back):
    assert tc._back_state("confirm", order_type) == back


def test_the_typed_flow_goes_from_the_limit_price_to_the_preview():
    flow = {"state": "limit_price", "order_type": "limit", "product": "BTC", "size": 0.01, "leverage": 5,
            "direction": "long", "network": "mainnet", "tp": 65_000.0}
    chat, ctx = _ctx(trade_flow=flow, trade_flow_limit_price_input=True)
    assert asyncio.run(M._handle_trade_flow_free_text(SimpleNamespace(message=chat), ctx, 1, "59000")) is True
    flow = ctx.user_data["trade_flow"]
    assert flow["state"] == "confirm" and flow["limit_price"] == 59_000.0 and not flow.get("tp")
    assert "Trade Preview" in chat.said[-1]
    asyncio.run(M._go_back(SimpleNamespace(message=chat), ctx, flow, "confirm", 1))
    assert ctx.user_data["trade_flow"]["state"] == "size"


def test_a_typed_limit_trade_with_a_stop_is_refused_before_the_preview(monkeypatch):
    p = monkeypatch.setattr
    p(ih, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value="mainnet")))
    p(ih, "get_resume_step", lambda _u: "complete")
    p(ih, "ensure_active_wallet_ready", lambda _u: (True, ""))
    p(ih, "is_trading_paused", lambda: False)
    p(ih, "parse_trade_intent", lambda *a, **k: {
        "direction": "long", "product": "BTC", "size": 0.01, "order_type": "limit", "limit_price": 59_000.0,
        "leverage": 5, "sl": 57_000.0, "missing": []})
    chat, ctx = _ctx()
    chat.text = "long 0.01 BTC limit 59000 sl 57000"
    assert asyncio.run(ih.handle_trade_intent_message(SimpleNamespace(message=chat), ctx, 1, chat.text)) is True
    assert "limit order" in chat.said[-1] and ih.PENDING_TEXT_TRADE_KEY not in ctx.user_data


@pytest.mark.parametrize("fmt", [F.fmt_trade_result, F.fmt_bracket_result, F.fmt_limit_close_result])
def test_a_lost_reply_is_not_called_a_failure(fmt):
    text = fmt(LOST)
    assert "not confirmed" in text and "Failed" not in text and "may have gone through" in text
    assert "Failed" in fmt({"success": False, "error": "Insufficient margin"})


@pytest.mark.parametrize("kind,func", [("close_position", "close_position"), ("close_all", "close_all_positions")])
def test_a_close_with_a_lost_reply_is_not_called_a_failure(monkeypatch, kind, func):
    monkeypatch.setattr(M, func, lambda *a, **k: dict(LOST))
    chat, ctx = _ctx()
    asyncio.run(M._execute_authorized_action(chat, ctx, 1, {"type": kind, "product": "BTC", "network": "mainnet"}))
    assert "not confirmed" in chat.said[-1] and "failed" not in chat.said[-1].lower()


def test_a_typed_close_with_a_lost_reply_is_not_called_a_failure(monkeypatch):
    import time

    monkeypatch.setattr(ih, "close_position", lambda *a, **k: dict(LOST))
    monkeypatch.setattr(ih, "is_trading_paused", lambda: False)
    _, ctx = _ctx(**{ih.PENDING_TEXT_CLOSE_KEY: {"product": "BTC", "network": "mainnet", "ts": time.time()}})
    found, text = asyncio.run(ih.execute_pending_text_close(ctx, 1))
    assert found and "not confirmed" in text and "failed" not in text.lower()
