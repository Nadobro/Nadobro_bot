"""The start screens: word for word as written here, and honest when a figure or a fact is missing."""
from __future__ import annotations

import html
import re
from datetime import datetime, timezone

import pytest

from src.nadobro import i18n
from src.nadobro.handlers.intent_parser import parse_trade_intent
from src.nadobro.screens import start
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
WALLET = "0x7a3f" + "0" * 32 + "91c2"
KEY = "9c2e47b1…(full key here)…d08841af"
REAL_KEY = "0x" + "9c2e47b1" * 8
AT = datetime(2026, 12, 24, 11, 5, tzinfo=timezone.utc).timestamp()

KEY_BUTTONS = ["Check again {blue}", "Copy key|Open Nado", "Change address"]
HOME_BUTTONS = ["Market Maker {blue}", "Trade|Portfolio", "Other bots|More"]
HELP = """**To trade, type a line like this**
`long ETH $1000 10x sl 3920`
$1000 is the position size. At 10x it uses $100 of margin.
sl is the stop loss price, tp the take profit price.

/stop stops your bot and asks first.
`/stop_all` stops every bot without asking and closes their positions at the market price.

Outside Testnet the money is real. You can lose it.
Nadobro can trade your money. It cannot withdraw it.
If Nadobro restarts, a bot stops and its position stays open.
The stop loss of a trade works only while Nadobro is online."""

# The exact text and button rows of the main screens, in the notation of tests/screens/design.py.
EXPECTED = {
    "welcome": (
        "**Trade your Nado account from this chat**\nNadobro can trade your money. It cannot withdraw it.",
        ["Connect my Nado account {blue}", "Use test money|Language"]),
    "connect1": (
        "**Send the wallet address you use on Nado**\n"
        "It starts with 0x. Never send a password or a recovery phrase.\n"
        "No account yet? Open Nado and add USDT0.",
        ["Open Nado", "Back"]),
    "connect2": (
        "**Save this trading key on Nado**\n\n"
        f"`{KEY}`\n\n"
        "1  Copy the key\n2  On Nado: Settings, 1-Click Trading, Advanced\n3  Paste it, switch it on, save\n"
        "4  Confirm in wallet 0x7a3f…91c2\n\n"
        "Keep the key private.",
        ["Copy key|Open Nado", "I have saved it {blue}", "Finish later"]),
    "connect_failed": (
        "**Nado does not show this key yet**\n🔴 Press save on Nado and confirm in wallet 0x7a3f…91c2.",
        KEY_BUTTONS),
    "home_idle": ("**$1,240.50** free\nNo positions. No bot running.", HOME_BUTTONS),
    "home_unfinished": (
        "**Your Nado account is not connected yet**\n"
        "Two steps left: send your wallet address, then save a trading key on Nado.",
        ["Continue connecting {blue}", "Help|Language"]),
    "help": (HELP, ["Trade {blue}", "Home"]),
}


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
    ("home_unfinished", lambda: start.home_unfinished(network="mainnet")),
    ("help", start.help_screen),
])
def test_word_for_word(sid, screen):
    assert text_of(screen()) == EXPECTED[sid][0]
    assert buttons_of(screen()) == EXPECTED[sid][1]


def test_the_first_message_names_the_first_step():
    for network in ("mainnet", "testnet"):
        first = start.welcome(network=network).keyboard.inline_keyboard[0][0]
        assert (first.text, first.callback_data) == ("Connect my Nado account", "x:start:connect")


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
        "**Your key is not checked yet**\n🟡 Nado did not answer about 0x7a3f…91c2. Check again in a minute.")
    assert "does not show" not in text_of(screen) and "🔴" not in text_of(screen)
    assert buttons_of(screen) == KEY_BUTTONS


# ── Testnet ─────────────────────────────────────────────────────

def test_testnet_is_never_called_real_money():
    screens = [
        start.welcome(network="testnet"), start.connect1(network="testnet"),
        start.connect2(network="testnet", address=WALLET, key=REAL_KEY),
        start.connect_failed(network="testnet", address=WALLET, key=REAL_KEY),
        start.no_account(network="testnet", address=WALLET), start.address_not_valid(network="testnet"),
        home(network="testnet"), home(network="testnet", balance=0), start.home_unfinished(network="testnet"),
        start.address_not_valid(network="testnet", maybe_secret=True), start.maybe_key_sent(network="testnet"),
        start.checking(network="testnet", address=WALLET), start.key_expired(network="testnet"),
        start.other_account_stopped(network="testnet"), start.replaced_by_another_account(network="testnet"),
        home(network="testnet", just_connected=WALLET), home(network="testnet", balance=None, positions=None),
    ]
    for screen in screens:
        assert text_of(screen).split("\n")[1] == "Testnet"  # directly under the first line
        assert "real money" not in text_of(screen).lower()
        opens = [b.url for row in screen.keyboard.inline_keyboard for b in row if b.url]
        assert all(url.startswith("https://testnet.nado.xyz") for url in opens)


def test_welcome_on_testnet_offers_real_money():
    screen = start.welcome(network="testnet")
    assert text_of(screen) == ("**Trade your Nado account from this chat**\nTestnet\n"
                               "Nadobro can trade your money. It cannot withdraw it.")
    assert actions(screen)["Use real money"] == "x:start:net:m"
    assert actions(start.welcome(network="mainnet"))["Use test money"] == "x:start:net:t"


def test_step_one_on_testnet_points_to_the_faucet():
    screen = start.connect1(network="testnet")
    assert "take test USDT0 from the faucet" in text_of(screen)
    assert actions(screen)["Open Nado"] == start.NADO_FAUCET


# ── an address that does not work ───────────────────────────────

def test_an_address_that_is_not_valid():
    screen = start.address_not_valid(network="mainnet")
    assert text_of(screen) == ("**That is not a wallet address**\n"
                               "An address starts with 0x and has 42 characters. Send it again.")
    assert buttons_of(screen) == ["Open Nado", "Back"]


def test_a_possible_private_key_gets_a_warning():
    text = text_of(start.address_not_valid(network="mainnet", maybe_secret=True))
    assert text == ("**That may be a private key or a recovery phrase**\n"
                    "🔴 Delete your message now. If it was one, move your money to a new wallet.\n"
                    "Then send only the wallet address: 0x and 42 characters.")
    connected = text_of(start.maybe_key_sent(network="mainnet"))
    assert "Delete your message" in connected and "wallet address" not in connected


def test_a_wallet_without_an_account():
    screen = start.no_account(network="mainnet", address=WALLET)
    assert text_of(screen) == (
        "**This wallet has no Nado account yet**\n🔴 Open Nado with 0x7a3f…91c2 and add USDT0.")
    assert buttons_of(screen) == ["Check again {blue}", "Open Nado|Change address"]


# ── Home ────────────────────────────────────────────────────────

def test_home_right_after_connecting_says_so_first():
    text = text_of(home(just_connected=WALLET))
    assert text == "**Connected: 0x7a3f…91c2**\n\n" + EXPECTED["home_idle"][0]
    assert text_of(home(just_connected=WALLET, network="testnet")) == (
        "**Connected: 0x7a3f…91c2**\nTestnet\n\n" + EXPECTED["home_idle"][0])


def test_an_unknown_balance_is_loading_and_never_zero():
    screen = home(balance=None)
    assert text_of(screen) == "**Your account is loading**\nNo positions. No bot running."
    assert "$" not in text_of(screen) and "USDT0" not in text_of(screen)
    assert buttons_of(screen) == HOME_BUTTONS + ["Refresh"]


def test_unknown_positions_are_not_reported_as_none():
    screen = home(positions=None)
    assert "Your positions are loading. No bot running." in text_of(screen)
    assert "No positions." not in text_of(screen)
    assert buttons_of(screen)[-1] == "Refresh"
    assert "USDT0" not in text_of(home(positions=None, balance=0))


def test_open_positions_are_counted():
    text = text_of(home(positions=2))
    # With positions open not all of the account is free, so it is not called that.
    assert text == "**$1,240.50** in your account\nOpen positions: 2. No bot running."
    assert "USDT0" not in text_of(home(positions=2, balance=0))


@pytest.mark.parametrize("network, words, url", [
    ("mainnet", "Add USDT0 on Nado to trade.", start.NADO_MAINNET),
    ("testnet", "Take test USDT0 from the Nado faucet to trade.", start.NADO_FAUCET)])
def test_an_empty_account_is_told_what_to_do(network, words, url):
    screen = home(network=network, balance=0)
    assert text_of(screen).startswith("**$0.00** free\n") and text_of(screen).endswith("\n" + words)
    assert buttons_of(screen) == ["Open Nado {blue}|Refresh", "Market Maker", "Trade|Portfolio", "Other bots|More"]
    assert actions(screen)["Open Nado"] == url


def test_a_negative_account_keeps_its_sign():
    assert text_of(home(balance=-12.4, positions=1)).startswith("**−$12.40** in your account\n")
    assert text_of(home(balance=-12.4, positions=0)).startswith("**−$12.40** free\n")


def test_the_account_is_called_free_only_when_no_position_is_open():
    assert text_of(home(positions=0)).split("\n")[0] == "**$1,240.50** free"
    for positions in (None, 1, 7):
        first = text_of(home(positions=positions)).split("\n")[0]
        assert first == "**$1,240.50** in your account" and "free" not in first
    connected = text_of(home(positions=None, just_connected="0x" + "ab" * 20))
    assert "\n**$1,240.50** in your account\n" in connected and " free" not in connected
    assert text_of(home(balance=None, positions=3)).split("\n")[0] == "**Your account is loading**"


def test_no_time_is_shown():
    assert text_of(home(updated_at=None)) == text_of(home()) == EXPECTED["home_idle"][0]
    assert "tg-time" not in home().text and "11:05" not in home().text


def test_an_unfinished_connection_can_be_continued():
    first, second = start.home_unfinished(network="mainnet"), start.home_unfinished(network="mainnet", address=WALLET)
    assert "Two steps left" in text_of(first)
    assert text_of(second).endswith("\nOne step left: save the trading key on Nado for 0x7a3f…91c2.")
    for screen in (first, second):
        assert text_of(screen).startswith("**Your Nado account is not connected yet**\n")
        assert buttons_of(screen) == ["Continue connecting {blue}", "Help|Language"]


# ── Help ────────────────────────────────────────────────────────

RISKS = (
    "Outside Testnet the money is real. You can lose it.",
    "Nadobro can trade your money. It cannot withdraw it.",
    "If Nadobro restarts, a bot stops and its position stays open.",
    "The stop loss of a trade works only while Nadobro is online.",
)


@pytest.mark.parametrize("connected", [True, False])
def test_help_states_the_four_risks(connected):
    text = text_of(start.help_screen(connected=connected, support_url="https://example.com"))
    assert text == HELP and not [risk for risk in RISKS if risk not in text.split("\n")]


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
    order = parse_trade_intent("long ETH $1000 10x sl 3920")
    assert (order["direction"], order["size_usd"], order["leverage"], order["sl"]) == ("long", 1000.0, 10, 3920.0)


# ── every language ──────────────────────────────────────────────

def every(network):
    """Every state of every screen on one network, with the figures each language must keep."""
    usdt0 = ["USDT0"]
    return [
        (lambda: start.welcome(network=network), []),
        (lambda: start.connect1(network=network), ["0x", "USDT0"]),
        (lambda: start.address_not_valid(network=network), ["0x", "42"]),
        (lambda: start.address_not_valid(network=network, maybe_secret=True), ["0x", "42"]),
        (lambda: start.maybe_key_sent(network=network), []),
        (lambda: start.no_account(network=network, address=WALLET), ["0x7a3f…91c2", "USDT0"]),
        (lambda: start.connect2(network=network, address=WALLET, key=REAL_KEY),
         ["0x7a3f…91c2", REAL_KEY, "1  ", "2  ", "3  ", "4  ", "Settings, 1-Click Trading, Advanced"]),
        (lambda: start.connect_failed(network=network, address=WALLET, key=REAL_KEY), ["0x7a3f…91c2"]),
        (lambda: start.connect_failed(network=network, address=WALLET, key=REAL_KEY, answered=False),
         ["0x7a3f…91c2"]),
        (lambda: home(network=network), ["$1,240.50"]),
        (lambda: home(network=network, just_connected=WALLET), ["0x7a3f…91c2", "$1,240.50"]),
        (lambda: home(network=network, balance=None, positions=None, updated_at=None), []),
        (lambda: home(network=network, balance=0), ["$0.00"] + usdt0),
        (lambda: home(network=network, balance=-12.4, positions=3), ["−$12.40", "3"]),
        (lambda: start.home_unfinished(network=network), []),
        (lambda: start.home_unfinished(network=network, address=WALLET), ["0x7a3f…91c2"]),
        (lambda: start.checking(network=network, address=WALLET), ["0x7a3f…91c2"]),
        (lambda: start.key_expired(network=network), []),
        (lambda: start.other_account_stopped(network=network), ["Nado"]),
        (lambda: start.replaced_by_another_account(network=network), ["1-Click Trading"]),
    ]


NO_NETWORK = [
    (lambda: start.help_screen(support_url="https://example.com"),
     ["long ETH $1000 10x sl 3920", "$1000", "$100", "10x", "sl", "tp", "/stop", "/stop_all", "Testnet"]),
    (lambda: start.help_screen(connected=False), ["/stop_all"]),
    (start.key_removed, []),
    (start.key_left_in_chat, []),
]
EVERY = every("mainnet") + every("testnet") + NO_NETWORK


@pytest.mark.parametrize("lang", LANGS)
def test_no_separators_no_dots_and_no_network_name_for_real_money(lang):
    with i18n.language_context(lang):
        for network in ("mainnet", "testnet"):
            for make, _ in every(network) + NO_NETWORK:
                screen = make()
                labels = [b.text for row in (screen.keyboard.inline_keyboard if screen.keyboard else []) for b in row]
                for written in [screen.text, screen.plain, *labels]:
                    assert not [bad for bad in ("·", "|", "<blockquote", "🟢", "⚪", "Mainnet") if bad in written]
                    assert "Updated" not in written and "tg-time" not in written
                # Word order differs per language, so the bold news is anywhere in the first line.
                assert "<b>" in screen.text.split("\n")[0] and screen.text.count("<b>") <= 2
        for make, _ in every("testnet"):
            assert make().plain.split("\n")[1] == "Testnet"
        for make, _ in every("mainnet"):
            assert "Testnet" not in make().plain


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
    assert text_of(screen) == "**$0.00** free\nNo positions. No bot running.\nAdd USDT0 on Nado to trade."


def test_the_market_maker_button_opens_its_start_card():
    screen = start.home_idle(network="mainnet", balance=5, positions=0, updated_at=None)
    assert actions(screen)["Market Maker"] == "x:mm"
