"""Alerts: the list, setting one, every refusal and the message when one is reached."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import alerts, kit
from src.nadobro.screens.alerts import PriceAlert
from src.nadobro.screens.words import alerts as words
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
NETWORKS = ("mainnet", "testnet")
M = {"network": "mainnet"}
T = {"network": "testnet"}

PRICE = PriceAlert("BTC", "above", 95000, 11)
FUNDING = PriceAlert("ETH", "funding_below", -0.01, 12)
PNL = PriceAlert("BTC", "pnl_above", 50, 13)
EVERY = tuple(PriceAlert("BTC", kind, value, n) for n, (kind, value) in enumerate(
    (("above", 95000), ("below", 90000), ("funding_above", 0.01), ("funding_below", -0.01), ("pnl_above", 50),
     ("pnl_below", -50)), start=1))
REASONS = (alerts.PASSED, alerts.DUPLICATE, alerts.LIMIT, alerts.NO_POSITION, alerts.NOT_SAVED)
KIND_BUTTONS = ["Price above|Price below", "Funding above|Funding below", "PnL above|PnL below", "Back"]

# The exact text and button rows, in the notation of tests/screens/design.py.
EXPECTED = {
    "list": ("""**4 alerts**

BTC above  $95,000
ETH funding below  −0.0100%
BTC PnL above  $50
NLP Vault  when deposits open

Funding is the 24h rate.""", ["Remove BTC above $95,000", "Remove ETH funding below −0.0100%", "Remove BTC PnL above $50",
                              "Remove NLP Vault alert", "New alert|Back"]),
    "list_one_testnet": ("""**1 alert**
Testnet

BTC above  $95,000""", ["Remove BTC above $95,000", "New alert|Back"]),
    "list_empty": ("**No alerts**", ["New alert {blue}|Back"]),
    "list_empty_testnet": ("**No alerts**\nTestnet", ["New alert {blue}|Back"]),
    "not_read": ("**Your alerts could not be read**", ["Try again|Back"]),
    "coin": ("""**Which coin?**

Tap a coin, or type its name.""", ["BTC|ETH|SOL", "XRP", "Back"]),
    "coin_missing": ("""**Which coin?**
Testnet
Nado has no market called DOGE.

Tap a coin, or type its name.""", ["BTC", "Back"]),
    "kind": ("""**Which BTC alert?**

Now  $95,012.50""", KIND_BUTTONS),
    "kind_unknown": ("""**Which BTC alert?**
Testnet

Now  loading""", KIND_BUTTONS),
    "value_above": ("""**Alert when BTC is above which price?**

Now  $95,012.50
Type a price, like 100000.""", ["Back"]),
    "value_below_typo": ("""**Alert when BTC is below which price?**
Testnet
That is not a number.

Now  loading
Type a price.""", ["Back"]),
    "value_funding": ("""**Alert when BTC funding is above which rate?**

Now  0.0300%
Type the 24h rate in percent, like 0.01.""", ["Back"]),
    "value_pnl": ("""**Alert when your BTC PnL is below how much?**

Now  +$12.40
Type an amount in dollars, like -50.""", ["Back"]),
    "set": ("""**Alert set**

BTC above  $95,000
Now  $94,000.00""", ["Remove|Alerts"]),
    "set_testnet": ("""**Alert set**
Testnet

BTC PnL above  $50
Now  loading""", ["Remove|Alerts"]),
    "passed": ("""**BTC is already above $90,000**
Nothing was set.

Now  $95,012.50
Type a price, like 100000.""", ["Back"]),
    "duplicate": ("""**You already have this alert**
Testnet
Nothing was set.

BTC above  $95,000""", ["Alerts|Back"]),
    "limit": ("""**You already have 20 alerts**
Nothing was set. Remove one first.""", ["Alerts"]),
    "no_position": ("""**You have no open BTC position**
Nothing was set.""", ["Back"]),
    "not_saved": ("""**The alert could not be saved**
Nothing was set.""", ["Alerts|Back"]),
    "reached": ("""**BTC is above $95,000**
Now  $95,012.50""", []),
    "reached_testnet": ("""**ETH 24h funding is below −0.0100%**
Testnet
Now  −0.0125%""", []),
    "reached_pnl": ("""**Your BTC PnL is above $50**
Now  +$52.10""", []),
}


def listed(items=(PRICE, FUNDING, PNL), vault_watch=True, **kw):
    return alerts.alerts(items, **{**M, "vault_watch": vault_watch, **kw})


def actions(screen):
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row} if screen.keyboard else {}


def rows(screen):
    return buttons_of(screen) if screen.keyboard else []


# ── the exact screens ───────────────────────────────────────────

@pytest.mark.parametrize("sid, screen", [
    ("list", listed),
    ("list_one_testnet", lambda: listed((PRICE,), False, **T)),
    ("list_empty", lambda: listed((), False)),
    ("list_empty_testnet", lambda: listed((), False, **T)),
    ("not_read", lambda: alerts.not_read(**M)),
    ("coin", lambda: alerts.coin_page(coins=["BTC", "ETH", "SOL", "XRP"], **M)),
    ("coin_missing", lambda: alerts.coin_page(coins=["BTC"], missing="DOGE", **T)),
    ("kind", lambda: alerts.kind_page("BTC", price=95012.5, **M)),
    ("kind_unknown", lambda: alerts.kind_page("BTC", price=None, **T)),
    ("value_above", lambda: alerts.value_page("BTC", "above", now=95012.5, **M)),
    ("value_below_typo", lambda: alerts.value_page("BTC", "below", now=None, not_a_number=True, **T)),
    ("value_funding", lambda: alerts.value_page("BTC", "funding_above", now=0.03, **M)),
    ("value_pnl", lambda: alerts.value_page("BTC", "pnl_below", now=12.4, **M)),
    ("set", lambda: alerts.alert_set(PRICE, now=94000, **M)),
    ("set_testnet", lambda: alerts.alert_set(PNL, now=None, **T)),
    ("passed", lambda: alerts.refused(alerts.PASSED, PriceAlert("BTC", "above", 90000), now=95012.5, **M)),
    ("duplicate", lambda: alerts.refused(alerts.DUPLICATE, PRICE, **T)),
    ("limit", lambda: alerts.refused(alerts.LIMIT, PRICE, **M)),
    ("no_position", lambda: alerts.refused(alerts.NO_POSITION, PNL, **M)),
    ("not_saved", lambda: alerts.refused(alerts.NOT_SAVED, PRICE, **M)),
    ("reached", lambda: alerts.reached(PRICE, now=95012.5, **M)),
    ("reached_testnet", lambda: alerts.reached(FUNDING, now=-0.0125, **T)),
    ("reached_pnl", lambda: alerts.reached(PNL, now=52.1, **M)),
])
def test_the_screen_is_the_expected_one(sid, screen):
    s = screen()
    assert text_of(s) == EXPECTED[sid][0]
    assert rows(s) == EXPECTED[sid][1]


# ── the list ────────────────────────────────────────────────────

def test_every_kind_has_a_line_and_a_remove_button_of_its_own():
    s = listed(EVERY, False)
    lines = text_of(s).split("\n\n")[1].split("\n")
    assert lines == ["BTC above  $95,000", "BTC below  $90,000", "BTC funding above  0.0100%",
                     "BTC funding below  −0.0100%", "BTC PnL above  $50", "BTC PnL below  −$50"]
    assert rows(s)[:6] == ["Remove " + line.replace("  ", " ") for line in lines]


def test_a_remove_button_names_the_network_and_the_number_of_its_alert():
    assert actions(listed())["Remove BTC above $95,000"] == "x:alerts:del:m:11"
    assert actions(listed(**T))["Remove ETH funding below −0.0100%"] == "x:alerts:del:t:12"
    assert actions(listed(**T))["New alert"] == "x:alerts:new:t"


def test_the_vault_watch_is_switched_off_by_its_own_button_and_counts_as_an_alert():
    s = listed((), True)
    assert text_of(s) == "**1 alert**\n\nNLP Vault  when deposits open"
    assert actions(s)["Remove NLP Vault alert"] == "vault:watch:off"


def test_funding_is_explained_once_and_only_when_a_funding_alert_is_listed():
    assert text_of(listed()).count("24h") == 1
    assert "24h" not in text_of(listed((PRICE, PNL), False))


def test_the_list_leads_back_to_more_and_twenty_alerts_fit_in_it():
    many = tuple(PriceAlert("1000000MOGCOIN", "funding_below", -0.000125, n) for n in range(1, 21))
    s = listed(many, True)
    assert actions(s)["Back"] == kit.MORE == "x:home:more"
    assert text_of(s).startswith("**21 alerts**\n\n1000000MOGCOIN funding below  −0.000125%\n")
    assert len(s.keyboard.inline_keyboard) == 22 and len(s.text) < 4096


@pytest.mark.parametrize("kind, value, shown", [
    ("above", 0.0145, "$0.0145"), ("below", 1.2345, "$1.2345"), ("above", 95000.5, "$95,000.50"),
    ("above", 1250000, "$1,250,000"), ("funding_above", 0.01, "0.0100%"), ("funding_below", -0.02, "−0.0200%"),
    ("funding_above", 0.000125, "0.000125%"), ("pnl_above", 50.5, "$50.50"), ("pnl_below", -50, "−$50"),
])
def test_a_level_is_shown_to_the_digit_that_was_typed(kind, value, shown):
    assert alerts.level(kind, value) == shown


# ── setting one ─────────────────────────────────────────────────

def test_the_buttons_of_a_page_name_its_network_coin_and_kind():
    assert actions(alerts.coin_page(coins=["kBONK"], **T)) == {"kBONK": "x:alerts:coin:t:kBONK", "Back": kit.ALERTS}
    kinds = actions(alerts.kind_page("kBONK", price=0.02153, **T))
    assert kinds == {
        "Price above": "x:alerts:kind:t:kBONK:above", "Price below": "x:alerts:kind:t:kBONK:below",
        "Funding above": "x:alerts:kind:t:kBONK:funding_above", "Funding below": "x:alerts:kind:t:kBONK:funding_below",
        "PnL above": "x:alerts:kind:t:kBONK:pnl_above", "PnL below": "x:alerts:kind:t:kBONK:pnl_below",
        "Back": "x:alerts:new:t"}
    assert actions(alerts.value_page("kBONK", "above", now=0.02153, **T)) == {"Back": "x:alerts:coin:t:kBONK"}
    assert actions(alerts.alert_set(PRICE, now=1, **T)) == {"Remove": "x:alerts:del:t:11", "Alerts": kit.ALERTS}


@pytest.mark.parametrize("kind", alerts.KINDS)
def test_every_page_that_takes_typed_text_has_a_back_button(kind):
    for s in (alerts.coin_page(coins=[], **M), alerts.value_page("BTC", kind, now=None, **M),
              alerts.refused(alerts.PASSED, PriceAlert("BTC", kind, 1), now=2, **M)):
        assert "Back" in actions(s)


@pytest.mark.parametrize("kind, now, example", [
    ("above", 95012.5, "100000"), ("below", 95012.5, "90000"), ("above", 0.02153, "0.023"), ("below", 3.2, "3"),
    ("funding_above", None, "0.01"), ("funding_below", 0.5, "-0.01"), ("pnl_above", None, "50"), ("pnl_below", 3, "-50"),
])
def test_the_example_is_a_level_the_market_has_not_passed(kind, now, example):
    assert text_of(alerts.value_page("BTC", kind, now=now, **M)).endswith(f", like {example}.")


def test_a_price_page_without_a_price_gives_no_example_and_no_zero():
    text = text_of(alerts.value_page("BTC", "above", now=None, **M))
    assert text.endswith("Now  loading\nType a price.") and "$" not in text and "0" not in text


def test_funding_names_the_24h_rate_where_one_is_typed():
    assert "24h" in text_of(alerts.value_page("BTC", "funding_below", now=0.01, **M))
    assert "24h" not in text_of(alerts.value_page("BTC", "below", now=1, **M))


# ── refused ─────────────────────────────────────────────────────

@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("alert", EVERY)
def test_a_refusal_says_why_in_its_first_line_and_then_that_nothing_was_set(reason, alert):
    for network in NETWORKS:
        lines = text_of(alerts.refused(reason, alert, network=network, now=1)).split("\n")
        said = lines[2 if network == "testnet" else 1]
        assert lines[0].startswith("**") and lines[0].endswith("**") and len(lines[0]) > 20
        assert said.startswith("Nothing was set.")
        assert text_of(alerts.refused(reason, alert, network=network, now=1)).count("Nothing was set.") == 1


def test_every_refusal_has_words_of_its_own():
    said = [text_of(alerts.refused(r, PRICE, **M)).split("\n")[0] for r in REASONS]
    assert len(set(said)) == len(said)
    assert text_of(alerts.refused("something new", PRICE, **M)).startswith("**The alert could not be saved**")


@pytest.mark.parametrize("alert, first", [
    (EVERY[0], "**BTC is already above $95,000**"), (EVERY[1], "**BTC is already below $90,000**"),
    (EVERY[2], "**BTC 24h funding is already above 0.0100%**"), (EVERY[3], "**BTC 24h funding is already below −0.0100%**"),
    (EVERY[4], "**Your BTC PnL is already above $50**"), (EVERY[5], "**Your BTC PnL is already below −$50**"),
])
def test_a_passed_level_names_the_level_and_where_the_market_is(alert, first):
    text = text_of(alerts.refused(alerts.PASSED, alert, now=7, **M))
    assert text.startswith(first + "\nNothing was set.\n\nNow  ") and "loading" not in text


def test_the_limit_names_the_number_it_was_given():
    assert text_of(alerts.refused(alerts.LIMIT, PRICE, most=5, **M)).startswith("**You already have 5 alerts**")


# ── reached ─────────────────────────────────────────────────────

@pytest.mark.parametrize("alert, now, said", [
    (EVERY[0], 95012.5, "**BTC is above $95,000**\nNow  $95,012.50"),
    (EVERY[1], 89990, "**BTC is below $90,000**\nNow  $89,990.00"),
    (EVERY[2], 0.05, "**BTC 24h funding is above 0.0100%**\nNow  0.0500%"),
    (EVERY[3], -0.0125, "**BTC 24h funding is below −0.0100%**\nNow  −0.0125%"),
    (EVERY[4], 52.1, "**Your BTC PnL is above $50**\nNow  +$52.10"),
    (EVERY[5], -61, "**Your BTC PnL is below −$50**\nNow  −$61.00"),
])
def test_the_message_of_a_reached_alert(alert, now, said):
    s = alerts.reached(alert, now=now, **M)
    assert text_of(s) == said and s.keyboard is None and s.parse_mode == "HTML"
    assert text_of(alerts.reached(alert, now=now, **T)) == said.replace("\n", "\nTestnet\n", 1)
    assert s.plain == said.replace("**", "")


def test_a_small_coin_is_reached_at_its_real_price():
    s = alerts.reached(PriceAlert("kBONK", "below", 0.02153), now=0.021519, **M)
    assert text_of(s) == "**kBONK is below $0.02153**\nNow  $0.021519"


def test_a_coin_name_can_never_add_formatting():
    s = alerts.reached(PriceAlert("<b>&", "above", 1), now=2, **M)
    assert "&lt;b&gt;&amp; is above $1" in s.text and s.plain.startswith("<b>& is above $1")


# ── every screen, every language ────────────────────────────────

ALL = {
    "list": (lambda n: listed(**n), ("BTC", "$95,000", "−0.0100%", "$50", "NLP Vault", "4")),
    "list one": (lambda n: listed((PRICE,), False, **n), ("BTC", "$95,000")),
    "list of every kind": (lambda n: listed(EVERY, False, **n), ("$90,000", "0.0100%", "−$50", "6")),
    "list empty": (lambda n: listed((), False, **n), ()),
    "not read": (lambda n: alerts.not_read(**n), ()),
    "coin": (lambda n: alerts.coin_page(coins=["BTC", "ETH"], **n), ()),
    "coin missing": (lambda n: alerts.coin_page(coins=["BTC"], missing="DOGE", **n), ("DOGE",)),
    "kind": (lambda n: alerts.kind_page("BTC", price=95012.5, **n), ("BTC", "$95,012.50")),
    "kind unknown": (lambda n: alerts.kind_page("BTC", price=None, **n), ("BTC",)),
    **{f"value {k}": (lambda n, k=k: alerts.value_page("BTC", k, now=1.5, **n), ("BTC",)) for k in alerts.KINDS},
    "value unknown": (lambda n: alerts.value_page("BTC", "above", now=None, **n), ("BTC",)),
    "value typo": (lambda n: alerts.value_page("BTC", "above", now=95012.5, not_a_number=True, **n), ("BTC", "100000")),
    **{f"set {a.kind}": (lambda n, a=a: alerts.alert_set(a, now=1.5, **n), ("BTC",)) for a in EVERY},
    **{f"passed {a.kind}": (lambda n, a=a: alerts.refused(alerts.PASSED, a, now=1.5, **n), ("BTC",)) for a in EVERY},
    "duplicate": (lambda n: alerts.refused(alerts.DUPLICATE, PRICE, **n), ("BTC", "$95,000")),
    "limit": (lambda n: alerts.refused(alerts.LIMIT, PRICE, **n), ("20",)),
    "no position": (lambda n: alerts.refused(alerts.NO_POSITION, PNL, **n), ("BTC",)),
    "not saved": (lambda n: alerts.refused(alerts.NOT_SAVED, PRICE, **n), ()),
    **{f"reached {a.kind}": (lambda n, a=a: alerts.reached(a, now=1.5, **n), ("BTC",)) for a in EVERY},
}
BANNED = ("·", "|", "<blockquote", "🟢", "⚪", "🔴", "🟡", "Mainnet")


def _missing(monkeypatch):
    missed = []
    monkeypatch.setattr(kit.i18n, "_record_missing", lambda *a: missed.append(a))
    return missed


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ALL)
def test_every_screen_in_every_language_keeps_its_values(name, lang, monkeypatch):
    make, values = ALL[name]
    missed = _missing(monkeypatch)
    for network in NETWORKS:
        with language_context(lang):
            s = make({"network": network})
            text = re.sub("[\u2066\u2068\u2069]", "", text_of(s))
        assert not missed
        assert not [v for v in values if v not in text], text
        assert not re.search(r"\{\w+\}", text + "".join(actions(s))) and "**" not in s.text
        assert all(len(a.encode()) <= 64 for a in actions(s).values())
        assert name.startswith("reached") or s.keyboard.inline_keyboard


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ALL)
def test_no_screen_has_a_separator_a_dot_or_the_word_mainnet_and_testnet_is_named_on_line_two(name, lang):
    make, _ = ALL[name]
    for network in NETWORKS:
        with language_context(lang):
            s = make({"network": network})
        for where in (s.text, s.plain, *actions(s)):
            assert not [bad for bad in BANNED if bad in where], where
        if network == "testnet":
            assert s.plain.split("\n")[1] == "Testnet" and s.text.count("Testnet") == 1, s.plain
        else:
            assert "Testnet" not in s.text


@pytest.mark.parametrize("name", ALL)
def test_every_screen_opens_in_bold_with_one_bold_line_and_one_blue_button_at_most(name):
    s = ALL[name][0](M)
    assert s.text.startswith("<b>") and s.text.count("<b>") == 1
    styles = [(b.api_kwargs or {}).get("style") for row in (s.keyboard.inline_keyboard if s.keyboard else ()) for b in row]
    assert styles.count(kit.BLUE) <= 1 and kit.RED not in styles and kit.GREEN not in styles


def test_every_sentence_of_this_area_is_rendered_by_a_test(monkeypatch):
    """A branch nobody renders is a branch nobody has read."""
    used, real = set(), kit._translated
    monkeypatch.setattr(kit, "_translated", lambda key, lang: used.add(key) or real(key, lang))
    for make, _ in ALL.values():
        for network in NETWORKS:
            make({"network": network})
    assert set(words.WORDS) <= used


def test_no_translation_is_left_over():
    source = Path(alerts.__file__).read_text(encoding="utf-8")
    written = {n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant)}
    assert not set(words.WORDS) - written


@pytest.mark.parametrize("lang", LANGS[1:])
def test_every_translation_keeps_the_slots_and_the_bold_of_its_sentence(lang):
    for key, entry in words.WORDS.items():
        said = entry[lang]
        assert sorted(re.findall(r"\{\w+\}", said)) == sorted(re.findall(r"\{\w+\}", key)), key
        assert said.count("**") == key.count("**"), key
        assert said.startswith("**") == key.startswith("**") and said.endswith("**") == key.endswith("**"), key
        assert ("  " in said) == ("  " in key), key
        assert not [bad for bad in BANNED if bad in said], key


@pytest.mark.parametrize("lang", LANGS)
def test_two_buttons_in_a_row_fit_a_phone_in_every_language(lang):
    with language_context(lang):
        s = alerts.kind_page("BTC", price=1, **M)
    assert [len(row) for row in s.keyboard.inline_keyboard] == [2, 2, 2, 1]
