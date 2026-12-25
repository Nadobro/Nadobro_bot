"""The start screens: word for word as approved, and honest when a figure or a fact is missing."""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone

import pytest

from src.nadobro import i18n
from src.nadobro.handlers.intent_parser import parse_trade_intent
from src.nadobro.screens import start
from tests.screens.approved import APPROVED
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
WALLET = "0x7a3f" + "0" * 32 + "91c2"
KEY = "9c2e47b1…(full key here)…d08841af"
REAL_KEY = "0x" + "9c2e47b1" * 8
AT = datetime(2026, 12, 24, 11, 5, tzinfo=timezone.utc).timestamp()


def home(**over):
    return start.home_idle(**{"network": "mainnet", "balance": 1240.5, "positions": 0, "updated_at": AT, **over})


def actions(screen):
    return {b.text: b.callback_data or b.url or b.copy_text.text for row in screen.keyboard.inline_keyboard for b in row}


@pytest.mark.parametrize("sid, screen", [
    ("welcome", lambda: start.welcome(network="mainnet")),
    ("connect1", lambda: start.connect1(network="mainnet")),
    ("connect2", lambda: start.connect2(network="mainnet", address=WALLET, key=KEY)),
    ("connect_failed", lambda: start.connect_failed(network="mainnet", address=WALLET, key=KEY)),
    ("home_idle", home),
])
def test_approved(sid, screen):
    assert text_of(screen()) == APPROVED[sid][0]
    assert buttons_of(screen()) == APPROVED[sid][1]


# ── the trading key ─────────────────────────────────────────────

@pytest.mark.parametrize("lang", LANGS)
def test_a_tap_and_the_button_both_copy_exactly_the_key(lang):
    with i18n.language_context(lang):
        shown = start.connect2(network="mainnet", address=WALLET, key=REAL_KEY)
        failed = start.connect_failed(network="mainnet", address=WALLET, key=REAL_KEY)
    assert f"<code>{REAL_KEY}</code>" in shown.text
    assert REAL_KEY not in failed.text
    for screen in (shown, failed):
        assert [b.copy_text.text for row in screen.keyboard.inline_keyboard for b in row if b.copy_text] == [REAL_KEY]
        assert not any(REAL_KEY[2:] in (b.callback_data or "") for row in screen.keyboard.inline_keyboard for b in row)


def test_the_checks_carry_the_network_and_the_address():
    saved = actions(start.connect2(network="mainnet", address=WALLET, key=REAL_KEY))["I have saved it"]
    assert saved == "x:start:key:m:91c2"
    assert actions(start.connect_failed(network="testnet", address=WALLET, key=REAL_KEY))["Check again"] == "x:start:key:t:91c2"
    assert actions(start.no_account(network="testnet", address=WALLET))["Check again"] == "x:start:account:t:91c2"


def test_no_answer_from_nado_is_not_reported_as_a_missing_key():
    screen = start.connect_failed(network="mainnet", address=WALLET, key=REAL_KEY, answered=False)
    assert text_of(screen) == (
        "**Your key is not checked yet**\n🟡 Waiting for Nado · Mainnet\n\n"
        "Nado did not answer, so 0x7a3f…91c2 is not connected. Your key is still the same. Check again in a minute.")
    assert buttons_of(screen) == APPROVED["connect_failed"][1]


# ── Testnet ─────────────────────────────────────────────────────

def test_testnet_is_never_called_real_money():
    screens = [
        start.welcome(network="testnet"), start.connect1(network="testnet"),
        start.connect2(network="testnet", address=WALLET, key=REAL_KEY),
        start.connect_failed(network="testnet", address=WALLET, key=REAL_KEY),
        start.no_account(network="testnet", address=WALLET), start.address_not_valid(network="testnet"),
        home(network="testnet"), home(network="testnet", balance=0), start.home_unfinished(network="testnet"),
    ]
    for screen in screens:
        assert "Testnet" in text_of(screen)
        assert "real money" not in text_of(screen).lower()
        opens = [b.url for row in screen.keyboard.inline_keyboard for b in row if b.url]
        assert all(url.startswith("https://testnet.nado.xyz") for url in opens)


def test_welcome_on_testnet_offers_real_money():
    screen = start.welcome(network="testnet")
    assert text_of(screen).endswith("|This is **Testnet**. The money is not real")
    assert actions(screen)["Use real money"] == "x:start:net:m"
    assert actions(start.welcome(network="mainnet"))["Use test money"] == "x:start:net:t"


def test_step_one_on_testnet_points_to_the_faucet():
    screen = start.connect1(network="testnet")
    assert "take test USDT0 from the faucet" in text_of(screen)
    assert actions(screen)["Open Nado"] == start.NADO_FAUCET


# ── an address that does not work ───────────────────────────────

def test_an_address_that_is_not_valid():
    screen = start.address_not_valid(network="mainnet")
    assert text_of(screen).startswith("**That is not a wallet address**\nStep 1 of 2 · Mainnet\n\n")
    assert buttons_of(screen) == ["Open Nado", "Back"]


def test_a_possible_private_key_gets_a_warning():
    text = text_of(start.address_not_valid(network="mainnet", maybe_secret=True))
    assert text.startswith("**That may be a private key or a recovery phrase**\n🔴 Needs you · Mainnet")
    assert "Delete your message" in text and "send only the wallet address" in text


def test_a_wallet_without_an_account():
    screen = start.no_account(network="mainnet", address=WALLET)
    assert text_of(screen) == (
        "**This wallet has no Nado account yet**\n🔴 Needs you · Mainnet\n\n"
        "Open Nado with 0x7a3f…91c2 and add USDT0. If you use another wallet on Nado, change the address.")
    assert buttons_of(screen) == ["Check again {blue}", "Open Nado|Change address"]


# ── Home ────────────────────────────────────────────────────────

def test_home_right_after_connecting_says_so_first():
    text = text_of(home(just_connected=WALLET))
    assert text == "**Connected: 0x7a3f…91c2**\n\n" + APPROVED["home_idle"][0]


def test_an_unknown_balance_is_loading_and_never_zero():
    screen = home(balance=None)
    assert text_of(screen).startswith("**Your account is loading** · Mainnet")
    assert "$0" not in text_of(screen) and "need money" not in text_of(screen)
    assert buttons_of(screen) == APPROVED["home_idle"][1] + ["Refresh"]


def test_unknown_positions_are_not_reported_as_none():
    screen = home(positions=None)
    assert "Your positions are loading. No bot running." in text_of(screen)
    assert "No positions open" not in text_of(screen)
    assert buttons_of(screen)[-1] == "Refresh"
    assert "need money" not in text_of(home(positions=None, balance=0))


def test_open_positions_are_counted():
    text = text_of(home(positions=2))
    assert "Open positions: **2**" in text and "No positions open" not in text
    assert "need money" not in text_of(home(positions=2, balance=0))


@pytest.mark.parametrize("network, words, url", [
    ("mainnet", "add USDT0", start.NADO_MAINNET), ("testnet", "take test USDT0 from the faucet", start.NADO_FAUCET)])
def test_an_empty_account_is_told_what_to_do(network, words, url):
    screen = home(network=network, balance=0)
    assert text_of(screen).startswith("**$0.00** in your account") and words in text_of(screen)
    assert buttons_of(screen) == ["Open Nado {blue}|Refresh", "Market Maker", "Trade|Portfolio", "Other bots|More"]
    assert actions(screen)["Open Nado"] == url


def test_a_negative_account_keeps_its_sign():
    assert text_of(home(balance=-12.4, positions=1)).startswith("**−$12.40** in your account")


def test_no_time_is_shown_when_it_is_unknown():
    assert "Updated" not in text_of(home(updated_at=None))


def test_an_unfinished_connection_can_be_continued():
    first, second = start.home_unfinished(network="mainnet"), start.home_unfinished(network="mainnet", address=WALLET)
    assert "Two steps are left" in text_of(first)
    assert "One step is left" in text_of(second) and "0x7a3f…91c2" in text_of(second)
    for screen in (first, second):
        assert text_of(screen).startswith("**Your Nado account is not connected yet** · Mainnet")
        assert buttons_of(screen) == ["Continue connecting {blue}", "Help|Language"]


# ── Help ────────────────────────────────────────────────────────

def test_help():
    screen = start.help_screen()
    assert text_of(screen) == """**To trade, type a line like this**
`long ETH $1000 10x sl 3920`

|$1000 is the position size, not the margin. At 10x it uses $100 of margin
|sl is the stop loss price, tp the take profit price
|Write short instead of long if you expect the price to fall

You see the trade and confirm it before it is sent.

**To stop your bots**

|/stop asks first and shows what will be closed
|`/stop_all` stops every bot at once, without asking, and closes their positions at the market price"""
    assert buttons_of(screen) == ["Trade {blue}", "Home"]


def test_help_before_connecting_and_with_a_support_link():
    assert buttons_of(start.help_screen(connected=False))[0] == "Connect my Nado account {blue}"
    screen = start.help_screen(support_url="https://example.com/support")
    assert buttons_of(screen) == ["Trade {blue}", "Contact support", "Home"]
    assert actions(screen)["Contact support"] == "https://example.com/support"


@pytest.mark.parametrize("lang", LANGS)
def test_stop_all_cannot_be_sent_by_a_tap_and_copies_clean(lang):
    # Telegram turns a plain /command into a link that sends it.
    with i18n.language_context(lang):
        text = start.help_screen().text
    assert "<code>/stop_all</code>" in text
    assert "/stop_all" not in text.replace("<code>/stop_all</code>", "")


def test_the_typed_examples_are_read_the_way_the_screens_explain_them():
    order = parse_trade_intent("long ETH $200 5x")
    assert (order["direction"], order["size_usd"], order["leverage"], order["sl"]) == ("long", 200.0, 5, None)
    order = parse_trade_intent("long ETH $1000 10x sl 3920")
    assert (order["size_usd"], order["leverage"], order["sl"]) == (1000.0, 10, 3920.0)


# ── every language ──────────────────────────────────────────────

EVERY = [
    (lambda: start.welcome(network="mainnet"), ["Mainnet", "long ETH $200 5x"]),
    (lambda: start.welcome(network="testnet"), ["Testnet", "long ETH $200 5x"]),
    (lambda: start.connect1(network="mainnet"), ["Mainnet", "0x", "USDT0"]),
    (lambda: start.connect1(network="testnet"), ["Testnet", "0x", "USDT0"]),
    (lambda: start.address_not_valid(network="mainnet"), ["Mainnet", "0x", "42"]),
    (lambda: start.address_not_valid(network="testnet", maybe_secret=True), ["Testnet", "0x", "42"]),
    (lambda: start.maybe_key_sent(network="mainnet"), ["Mainnet"]),
    (lambda: start.no_account(network="mainnet", address=WALLET), ["Mainnet", "0x7a3f…91c2", "USDT0"]),
    (lambda: start.no_account(network="testnet", address=WALLET), ["Testnet", "0x7a3f…91c2", "USDT0"]),
    (lambda: start.connect2(network="mainnet", address=WALLET, key=REAL_KEY),
     ["Mainnet", "0x7a3f…91c2", REAL_KEY, "Settings, 1-Click Trading, Advanced"]),
    (lambda: start.connect_failed(network="mainnet", address=WALLET, key=REAL_KEY), ["Mainnet", "0x7a3f…91c2"]),
    (lambda: start.connect_failed(network="testnet", address=WALLET, key=REAL_KEY, answered=False),
     ["Testnet", "0x7a3f…91c2"]),
    (home, ["$1,240.50", "Mainnet", "long ETH $200 5x", "11:05 UTC"]),
    (lambda: home(just_connected=WALLET, network="testnet"), ["0x7a3f…91c2", "$1,240.50", "Testnet"]),
    (lambda: home(balance=None, positions=None, updated_at=None), ["Mainnet"]),
    (lambda: home(balance=0), ["$0.00", "USDT0"]),
    (lambda: home(balance=0, network="testnet"), ["$0.00", "USDT0", "Testnet"]),
    (lambda: home(positions=3), ["3"]),
    (lambda: start.home_unfinished(network="mainnet"), ["Mainnet"]),
    (lambda: start.home_unfinished(network="testnet", address=WALLET), ["Testnet", "0x7a3f…91c2"]),
    (lambda: start.help_screen(support_url="https://example.com"),
     ["long ETH $1000 10x sl 3920", "$1000", "$100", "sl", "tp", "/stop", "/stop_all"]),
    (lambda: start.help_screen(connected=False), ["/stop_all"]),
    (lambda: start.checking(network="mainnet", address=WALLET), ["Mainnet", "0x7a3f…91c2"]),
    (lambda: start.key_expired(network="testnet"), ["Testnet"]),
    (start.key_removed, []),
    (start.key_left_in_chat, []),
    (lambda: start.other_account_stopped(network="mainnet"), []),
    (lambda: start.replaced_by_another_account(network="mainnet"), ["Mainnet"]),
]


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("make, values", EVERY)
def test_every_language_shows_every_value(lang, make, values):
    i18n.clear_missing_translations()
    with i18n.language_context(lang):
        screen = make()
    assert i18n.get_missing_translations() == []
    assert not [v for v in values if v not in screen.plain]
    text_of(screen)  # only tags the design knows
    assert not re.search(r"\*\*|`|\{", html.unescape(screen.text))
    for row in (screen.keyboard.inline_keyboard if screen.keyboard else []):
        for b in row:
            assert len((b.callback_data or "").encode()) <= 64


def test_a_balance_that_shows_as_zero_is_an_empty_account():
    screen = start.home_idle(network="mainnet", balance=0.001, positions=0, updated_at=None)
    assert "**$0.00** in your account" in text_of(screen) and "You need money on Nado to trade." in text_of(screen)


def test_the_market_maker_button_opens_its_start_card():
    screen = start.home_idle(network="mainnet", balance=5, positions=0, updated_at=None)
    assert actions(screen)["Market Maker"] == "x:mm"
