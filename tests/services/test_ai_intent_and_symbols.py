"""aiqa-02 / aiqa-03: ordinary words are not indicators and not tickers."""
from __future__ import annotations

import pytest

from src.nadobro.llm import knowledge_service as ks
from src.nadobro.llm.conversation_intent import classify_conversation_intent, wants_market_call
from src.nadobro.llm.market_intel import parse_axes
from src.nadobro.llm.trading_bro_service import answer_mode_for_text
from src.nadobro.market_data.asset_resolver import resolve_asset
from src.nadobro.venue import product_catalog


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    """A warm catalog for both networks; the tests never reach the venue."""
    data = {
        "perps": {n: {"id": i} for i, n in enumerate(("BTC", "ETH", "SOL", "LINK", "NEAR", "AAPL", "WLD"), 2)},
    }
    data["aliases"] = {n.lower(): n for n in data["perps"]}
    entry = {"data": data, "ts": float("inf")}
    monkeypatch.setattr(product_catalog, "_catalog_cache", {"mainnet": entry, "testnet": entry})
    monkeypatch.setattr(product_catalog, "_build_dynamic_catalog", lambda *a, **k: pytest.fail("fetched"))


@pytest.mark.parametrize("text", [
    "What are the steps to deposit?",
    "Nado keeps saying my margin is low",
    "what's the latest version of the app?",
    "is my wallet persistent across devices?",
    "Any guidance on setting up a wallet?",
    "ANY GUIDANCE ON SETTING UP A WALLET?",
    "where are my referral earnings?",
    "show my bot earnings",
    "when do I get earnings?",
    "can you predict when support will reply",
    "I DON'T SEE the 4h chart",
    "what's BTC 24h volume",
])
def test_support_questions_are_not_market_calls(text):
    assert not wants_market_call(text)
    assert classify_conversation_intent(text).name not in {"chart_ta", "event_predict"}
    assert answer_mode_for_text(text) != "market_call"


@pytest.mark.parametrize("text, symbol", [
    ("ETH candles?", "ETH"),
    ("read the charts for eth", "ETH"),
    ("btc 4h", "BTC"),
    ("BTC 15min up or down", "BTC"),
    ("predicting sol going up?", "SOL"),
    ("wld chart", "WLD"),
    ("what does the RSI say for ADA?", "ADA"),
    ("link chart 4h", "LINK"),
    ("cbrs earnings beat or miss", "CBRS"),
    ("CBRS EARNINGS", "CBRS"),
    ("will xyzq beat earnings", "XYZQ"),
    ("Can you predict XYZQ earnings?", "XYZQ"),
    ("$PLUG eps", "PLUG"),
    ("bitcoin next move", "BTC"),
])
def test_real_calls_still_reach_market_call_with_the_right_asset(text, symbol):
    assert wants_market_call(text)
    assert resolve_asset(text).symbol == symbol


@pytest.mark.parametrize("text", [
    "When is funding paid?",
    "Does volume count toward points?",
    "Is there a minimum volume for the referral program?",
    "WHAT IS THE PRICE",
    "WHEN IS FUNDING PAID",
    "what is my PNL and TP price in USD",
    "send me the link to the volume stats",
    "Can I ask you something?",
])
def test_questions_naming_no_asset_get_no_quote_symbol(text):
    assert ks._resolve_quote_symbol(text, "mainnet") is None
    assert ks._direct_price_answer(text, "mainnet") is None


@pytest.mark.parametrize("text, symbol", [
    ("Can you tell me the price of ADA?", "ADA"),
    ("Tell me the price of PEPE", "PEPE"),
    ("price of pepe", "PEPE"),
    ("whats the price of $floki in $USD", "FLOKI"),
    ("FLOKI price", "FLOKI"),
    ("PRICE OF BTC", "BTC"),
    ("price of btc", "BTC"),
    ("how much is link", "LINK"),
    ("near funding", "NEAR"),
    ("Is the BTC price near 100k?", "BTC"),
    ("$INK price", "INK"),
    ("ETH-PERP funding", "ETH"),
])
def test_quote_symbol_is_the_named_asset(text, symbol):
    assert ks._resolve_quote_symbol(text, "mainnet") == symbol


def test_intent_check_never_fetches_the_catalog(monkeypatch):
    """The classifiers run on the event loop; a cold catalog must not trigger IO."""
    monkeypatch.setattr(product_catalog, "_catalog_cache", {})
    assert wants_market_call("ETH chart")
    assert not wants_market_call("What are the steps to deposit?")


def test_axes_ignore_words_that_contain_a_signal():
    assert parse_axes("BTC keeps missing the 4h trend, up or down?") == (True, True)
    assert parse_axes("BTC keeps the same steps, up or down?") == (False, True)
