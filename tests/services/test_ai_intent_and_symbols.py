"""aiqa-02 / aiqa-03: ordinary words are not indicators and not tickers."""
from __future__ import annotations

import time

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
        "perps": {n: {"id": i} for i, n in enumerate(("BTC", "ETH", "SOL", "LINK", "NEAR", "AAPL", "WLD", "HYPE", "PUMP"), 2)},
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
    "When do I get my invite earnings?",
    "Where can I see my ref earnings?",
    "invite earnings",
    "how do refs earnings work",
    "bonus earnings this week?",
    "where do I find copied earnings",
    "how do we claim friend earnings",
    "earnings of my squad",
    "is it risky to trade before earnings",
    "send me the chart link",
    "what is behind the 4h chart pump",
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
    ("4h chart hype", "HYPE"),
    ("RSI link?", "LINK"),
    ("what is your call on cbrs earnings", "CBRS"),
    ("My CBRS earnings play: beat or miss?", "CBRS"),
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
    "Does ADL use mark price?",
    "Can I place an IOC order at the bid?",
    "Is there a KYC volume limit?",
    "Is there a VIP volume tier?",
    "Is there a ZZZQ rule about volume?",
    "Does ZZZQ use mark price?",
    "send me the price link",
    "what is behind this price pump",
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
    ("price hype", "HYPE"),
    ("funding rate hype", "HYPE"),
    ("price link", "LINK"),
    ("quote link", "LINK"),
    ("PRICE HYPE", "HYPE"),
    ("whats price hype now?", "HYPE"),
    ("price FLOKI", "FLOKI"),
    ("how much is FLOKI?", "FLOKI"),
    ("what is FLOKI trading at", "FLOKI"),
    ("24h volume for FLOKI", "FLOKI"),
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


@pytest.mark.parametrize("text, answered", [
    ("ZZZQ volume tier", False),  # nobody quotes it: probably not a ticker at all
    ("ADA price", True),  # a known coin keeps the honest "no live quote"
])
def test_an_unknown_name_without_a_quote_goes_to_the_normal_answer(monkeypatch, text, answered):
    looked_up = []

    def _no_quote(symbol):
        looked_up.append(symbol)
        return f"[MARKET STATS] No live quote for {symbol} right now.", []

    monkeypatch.setattr(ks, "_execute_offvenue_quote", _no_quote)
    assert bool(ks._direct_price_answer(text, "mainnet")) is answered
    assert looked_up == [text.split()[0]]


@pytest.mark.parametrize("unit, tail", [
    ("op ", "chart"), ("mu ", "1h"), ("link ", "chart"), ("OP ", "chart 4h"),
    ("price ", "zz"), ("FLOKI ", "volume"), ("op" + " " * 40, "chart"), ("earnings for ", "x"),
])
def test_longest_message_is_classified_quickly(unit, tail):
    """The classifiers run on the event loop, before any rate limit."""
    text = unit * ((4096 - len(tail)) // len(unit)) + tail
    classify_conversation_intent("warm up BTC chart")
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        classify_conversation_intent(text)
        best = min(best, time.perf_counter() - started)
    assert best < 0.1  # about 0.01 s; one regex search per word took 0.13-0.4 s
