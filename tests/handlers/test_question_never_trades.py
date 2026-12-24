"""QUESTION-TRADES: a question is never an order; a typed close is confirmed.

Before this, the text parsers matched keywords anywhere in the message:
"did ETH ETF close green today" closed the ETH position at market, and
"should I long 2 ETH now?" opened one without a confirmation.
"""
from __future__ import annotations

import pytest

from src.nadobro.handlers import intent_parser as ip


@pytest.fixture(autouse=True)
def _products(monkeypatch):
    monkeypatch.setattr(ip, "get_perp_products", lambda **k: ["BTC", "ETH", "SOL"])


QUESTIONS = [
    "did ETH ETF close green today",
    "should I long 2 ETH now?",
    "should I buy ETH now",
    "is now a good time to buy bitcoin?",
    "what caused the sell off",
    "who is short BTC",
    "will ETH hit 5000 in this market",
    "how do I close my BTC position",
    "can I close ETH at a loss?",
    "what's the latest in the crypto market",
    "top 5 news in the ETH market today",
    "any reason to exit SOL",
]


@pytest.mark.parametrize("text", QUESTIONS)
def test_a_question_parses_as_no_trade_and_no_close(text):
    assert ip.parse_trade_intent(text) is None
    assert ip.parse_position_management_intent(text) is None
    interaction = ip.parse_interaction_intent(text)
    assert interaction is None or interaction.get("action") == "open_view"


@pytest.mark.parametrize("text,direction,size", [
    ("long 2 ETH", "long", 2.0),
    ("buy 0.5 btc 5x", "long", 0.5),
    ("can you short 3 SOL?", "short", 3.0),
    ("please buy 1 ETH", "long", 1.0),
    ("could you please long 2 ETH now", "long", 2.0),
])
def test_an_instruction_still_parses(text, direction, size):
    intent = ip.parse_trade_intent(text)
    assert intent and intent["direction"] == direction and intent["size"] == size
    assert intent["missing"] == []


@pytest.mark.parametrize("text", ["close ETH", "please close my ETH position", "can you exit SOL?"])
def test_a_close_instruction_still_parses(text):
    intent = ip.parse_position_management_intent(text)
    assert intent and intent["action"] == "close_market"


def test_no_text_trade_path_skips_the_confirmation():
    """Neither the auto-execute shortcut nor a direct venue close may come back."""
    import inspect

    from src.nadobro.handlers import intent_handlers as ih
    from src.nadobro.handlers import messages

    assert not hasattr(ih, "_auto_execute_requested")
    src = inspect.getsource(ih.handle_position_management_intent)
    assert "close_position," not in src and "limit_close_position," not in src
    src = inspect.getsource(messages._handle_interaction_intent_message)
    assert '"close_position"' not in src
