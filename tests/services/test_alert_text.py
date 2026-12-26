"""Typed text about alerts: the one number of a page, and a whole sentence."""
from __future__ import annotations

import pytest

from src.nadobro.notify import alert_text
from src.nadobro.notify.alert_text import LIST, SET, Asked, parse, typed_value

COINS = ["BTC", "ETH", "SOL", "kBONK", "ME", "OP", "XRP"]


# ── one number ──────────────────────────────────────────────────

@pytest.mark.parametrize("kind, text, value", [
    ("above", "95000", 95000.0), ("above", "$95,000", 95000.0), ("above", " 95,000.50 ", 95000.5),
    ("above", "0.0215", 0.0215), ("above", ".5", 0.5), ("above", "1e5", 100000.0), ("above", "+5", 5.0),
    ("above", "95k", 95000.0), ("above", "95K", 95000.0), ("above", "$1.2m", 1200000.0), ("above", "1.2M", 1200000.0),
    ("below", "0.5k", 500.0), ("above", "$ 95k", 95000.0), ("above", "1,250k", 1250000.0),
    ("funding_above", "0.01", 0.01), ("funding_above", "0.01%", 0.01), ("funding_below", "-0.02 %", -0.02),
    ("funding_below", "−0.02", -0.02), ("funding_above", "0", 0.0),
    ("pnl_above", "50", 50.0), ("pnl_below", "-50", -50.0), ("pnl_below", "-$50", -50.0), ("pnl_below", "$-50", -50.0),
    ("pnl_above", "2k", 2000.0), ("pnl_below", "-1.5k", -1500.0), ("pnl_above", "0", 0.0),
])
def test_a_level_is_read_as_it_was_typed(kind, text, value):
    assert typed_value(text, kind) == pytest.approx(value)


@pytest.mark.parametrize("kind, text", [
    ("above", ""), ("above", "ten"), ("above", "0"), ("above", "-5"), ("above", "0,0215"), ("above", "95,00"),
    ("above", "1,5"), ("above", "9,5000"), ("above", "95.000.000"), ("above", "nan"), ("above", "inf"),
    ("above", "--5"), ("above", "95kk"), ("above", "k"), ("above", "95 000"), ("above", "5%"), ("above", "sl 1.5"),
    ("above", "above 95000"), ("above", "95000 usd"), ("above", "1e5k"), ("above", "1e999"), ("above", "95b"),
    ("funding_above", "1k"), ("funding_above", "$0.01"), ("funding_above", "0.01%%"), ("funding_above", "0,01"),
    ("pnl_above", "50%"), ("pnl_above", "+-50"), ("pnl_above", "fifty"),
])
def test_what_is_not_clearly_one_number_is_no_level(kind, text):
    assert typed_value(text, kind) is None


# ── a sentence that sets an alert ───────────────────────────────

@pytest.mark.parametrize("text, coin, kind, value", [
    ("alert me when BTC hits 70k", "BTC", None, 70000.0),
    ("notify me when ETH drops below 3000", "ETH", "below", 3000.0),
    ("tell me when btc is above 100k", "BTC", "above", 100000.0),
    ("alert btc above 70000", "BTC", "above", 70000.0),
    ("set alert BTC 70000", "BTC", None, 70000.0),
    ("alert me if BTC funding above 0.05", "BTC", "funding_above", 0.05),
    ("set an alert for my btc pnl above 50", "BTC", "pnl_above", 50.0),
    ("Alert me when BTC hits $70,000.", "BTC", None, 70000.0),
    ("hey bro, alert me when sol goes under $95!", "SOL", "below", 95.0),
    ("please set a price alert for ETH at 3,500", "ETH", None, 3500.0),
    ("create an alert: btc > 120k", "BTC", "above", 120000.0),
    ("add alert eth < 2.5k", "ETH", "below", 2500.0),
    ("let me know when bitcoin falls to 60k", "BTC", "below", 60000.0),
    ("ping me if ethereum pumps over 4000", "ETH", "above", 4000.0),
    ("alert me when kbonk drops below 0.015", "kBONK", "below", 0.015),
    ("alert me when BTC-PERP is over 1.2m", "BTC", "above", 1200000.0),
    ("alert me when btc funding drops below -0.01%", "BTC", "funding_below", -0.01),
    ("notify me when my eth profit is more than 200", "ETH", "pnl_above", 200.0),
    ("alert me when my btc loss is under -100", "BTC", "pnl_below", -100.0),
    ("warn me if my sol pnl falls below −50", "SOL", "pnl_below", -50.0),
    ("i want to set an alert for xrp above 3", "XRP", "above", 3.0),
    ("Can you alert me when BTC hits 70k?", "BTC", None, 70000.0),
    ("could you please set an alert for eth below 3000", "ETH", "below", 3000.0),
    ("new alert btc 150000", "BTC", None, 150000.0),
    ("alert me when OP is above 2", "OP", "above", 2.0),
    ("alert me when btc reaches 70000 usd", "BTC", None, 70000.0),
    ("alert me when btc reaches 70000usdt", "BTC", None, 70000.0),
])
def test_a_sentence_that_sets_an_alert(text, coin, kind, value):
    asked = parse(text, COINS)
    assert asked is not None and asked.action == SET
    assert (asked.coin, asked.kind, asked.value) == (coin, kind, pytest.approx(value)) and asked.unknown is None


@pytest.mark.parametrize("text, expected", [
    ("set an alert", Asked(SET)),
    ("new alert", Asked(SET)),
    ("alert btc", Asked(SET, "BTC")),
    ("alert me when btc drops", Asked(SET, "BTC", side="below")),
    ("set a funding alert for eth", Asked(SET, "ETH", metric="funding")),
    ("set a pnl alert", Asked(SET, metric="pnl")),
    ("alert me when PEPE hits 1", Asked(SET, unknown="PEPE", value=1.0)),
    ("set alert for dogwifhat above 3", Asked(SET, unknown="DOGWIFHAT", side="above", value=3.0)),
    # Two levels, a percent move, both directions: nothing is guessed.
    ("alert me when btc hits 70k or 80k", Asked(SET, "BTC")),
    ("alert me when btc drops 5%", Asked(SET, "BTC", side="below")),
    ("alert me when btc goes above or below 70k", Asked(SET, "BTC", value=70000.0)),
])
def test_what_a_sentence_leaves_out_is_left_open(text, expected):
    assert parse(text, COINS) == expected


@pytest.mark.parametrize("text", [
    "alerts", "my alerts", "show my alerts", "show me my alerts", "list alerts", "view alerts", "alert list",
    "what are my alerts?", "do i have any alerts?", "remove my BTC alert", "delete alert", "cancel all my alerts",
    "delete the eth funding alert", "turn off my alerts",
])
def test_a_sentence_about_the_alerts_one_has_opens_the_list(text):
    assert parse(text, COINS) == Asked(LIST)


# ── what is left to the chat and to the trade parsers ───────────

@pytest.mark.parametrize("text", [
    "how do alerts work?", "can you alert me?", "what is an alert", "what alerts can you set", "do alerts cost anything",
    "why did my alert not fire", "is there a limit on alerts", "can you alert me when something happens?",
    "could you alert me about btc?", "when does an alert fire", "are alerts free",
    "alert me when something big happens", "tell me a joke", "tell me about btc", "tell me when to buy btc",
    "let me know what you think of eth", "notify me", "remind me to check funding",
    "what is the btc price", "btc above 70000", "is btc above 70k", "", "   ", "a" * 200,
])
def test_a_question_or_small_talk_is_not_an_alert(text):
    assert parse(text, COINS) is None


@pytest.mark.parametrize("text", [
    "long btc 100", "short eth 0.5 at 3000", "buy 0.1 btc when price hits 70k", "sell btc if it drops below 60k",
    "close btc", "close all", "set sl 1.5", "tp 5", "alert me when btc hits 70k and buy 100",
    "tell me when btc hits 70k then long 0.1", "alert me and close my btc when it is above 80k",
    "set stop loss for btc at 60000", "notify me when btc hits 70k and sell",
])
def test_a_trade_order_is_never_an_alert(text):
    assert parse(text, COINS) is None


def test_a_market_named_like_a_plain_word_counts_only_in_capitals():
    assert parse("alert me when ME is above 2", COINS).coin == "ME"
    low = parse("alert me when btc is above 2", COINS)
    assert low.coin == "BTC"                    # "me" of "alert me" is not the market ME
    assert parse("alert me when it is above 2", COINS).coin is None


def test_a_coin_is_spelled_as_the_market_list_spells_it():
    assert parse("alert KBONK above 1", COINS).coin == "kBONK"
    assert parse("alert btc-perp above 1", ["BTC"]).coin == "BTC"
    assert parse("alert btc above 1", []) == Asked(SET, unknown="BTC", side="above", value=1.0)


@pytest.mark.parametrize("text, claims", [
    ("alert me when BTC hits 70k", True), ("my alerts", True), ("let me know when eth is 3k", True),
    ("notify me when btc drops", True), ("long btc 100", False), ("what is funding", False), ("", False),
])
def test_the_cheap_first_look_misses_nothing_the_parser_claims(text, claims):
    assert alert_text.mentions(text) is claims
    if parse(text, COINS) is not None:
        assert alert_text.mentions(text)


def test_kinds_are_taken_apart_and_put_together_again():
    for kind in alert_text.KINDS:
        assert alert_text.kind_of(alert_text.metric_of(kind), alert_text.side_of(kind)) == kind
