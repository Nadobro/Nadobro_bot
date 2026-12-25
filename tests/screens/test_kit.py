"""The shared pieces every screen is built from."""
from __future__ import annotations

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit
from tests.screens.design import buttons_of, text_of


def test_a_value_can_never_add_formatting():
    text = kit.say("Now  {price}", price="<b>x</b> **y** {price} `z`")
    assert text == "Now  &lt;b&gt;x&lt;/b&gt; **y** {price} `z`"


def test_an_unknown_figure_is_loading_never_zero():
    assert {kit.usd(None), kit.signed(None), kit.price(None), kit.coins(None, "BTC"), kit.lasted(None)} == {"loading"}
    with language_context("fr"):
        assert kit.usd(None) == "chargement"


@pytest.mark.parametrize("value, shown", [
    (1.42, "+$1.42"), (-5, "−$5.00"), (0, "$0.00"), (-0.001, "$0.00"), (1247.316, "+$1,247.32"),
])
def test_a_result_always_carries_its_sign(value, shown):
    assert kit.signed(value) == shown


@pytest.mark.parametrize("value, shown", [
    (100000, "$100,000.00"), (0.5123, "$0.5123"), (0.00001234, "$0.00001234"), (2.1234, "$2.1234"), (9.5, "$9.50"),
])
def test_a_small_coin_keeps_its_decimals(value, shown):
    assert kit.price(value) == shown


@pytest.mark.parametrize("seconds, shown", [
    (59, "0m"), (2880, "48m"), (3 * 3600 + 720, "3h 12m"), (7200, "2h"), (52 * 3600, "2d 4h"), (86400, "1d"),
])
def test_a_duration_is_short(seconds, shown):
    assert kit.lasted(seconds) == shown


@pytest.mark.parametrize("result, drawn", [
    (1.42, "−$5.00 ──────────┼──●"),
    (0, "−$5.00 ──────────●"),
    (-2.5, "−$5.00 ────●─────┼"),
    (-4.99, "−$5.00 ●─────────┼"),
    (-9, "−$5.00 ●─────────┼"),
    (500, "−$5.00 ──────────┼─────●"),
])
def test_the_stop_line_shows_how_near_the_stop_is(result, drawn):
    assert kit.stop_line(result, 5) == drawn


def test_the_stop_line_is_left_out_when_the_result_is_unknown_or_there_is_no_stop():
    assert kit.stop_line(None, 5) is None and kit.stop_line(1, None) is None and kit.stop_line(1, 0) is None


def test_a_time_is_shown_in_the_readers_own_zone():
    assert kit.clock(1798122720) == '<tg-time unix="1798122720" format="t">14:32 UTC</tg-time>'


def test_arabic_keeps_figures_left_to_right():
    with language_context("ar"):
        assert "\u2068−$5.00\u2069" in kit.say("**{amount}** in your account", amount=kit.usd(-5))
        assert kit.stop_line(1, 5).startswith("\u2066")


def test_buttons_that_do_not_fit_get_a_row_each():
    short = kit.keyboard([kit.button("Home", "a"), kit.button("Back", "b")])
    long = kit.keyboard([kit.button("Stop loss: {value}", "a", value="$1,234,567.00"), kit.button("Back", "b")])
    assert [len(r) for r in short.inline_keyboard] == [2]
    assert [len(r) for r in long.inline_keyboard] == [1, 1]


def test_a_button_needs_an_action_telegram_accepts():
    with pytest.raises(ValueError):
        kit.button("Home")
    with pytest.raises(ValueError):
        kit.button("Home", "x" * 65)


def test_the_plain_fallback_keeps_every_word():
    s = kit.Screen(kit.page(kit.block(kit.say("**{amount}** in your account", amount="A&B_1")),
                            kit.say("🟡 Waiting for Nado, figures from {time}", time=kit.clock(1798122720))))
    assert s.plain == "A&B_1 in your account\n\n🟡 Waiting for Nado, figures from 14:32 UTC"
    assert text_of(s) == "**A&B_1** in your account\n\n🟡 Waiting for Nado, figures from 14:32"


def test_colours_and_the_chosen_mark_reach_the_button():
    kb = kit.keyboard([kit.button("Trade", "a", kit.GREEN)], [kit.button("Home", "b", chosen=True)])
    assert buttons_of(kit.Screen("x", kb)) == ["Trade {green}", "✓ Home"]


def test_an_address_in_arabic_is_copied_without_invisible_marks():
    with language_context("ar"):
        line = kit.say("Account  `{wallet}`", wallet="0xabc")
        assert "<code>0xabc</code>" in line
        assert "\u2068$1.00\u2069" in kit.say("Free  {amount}", amount="$1.00")


@pytest.mark.parametrize("value, shown", [(0.07 * 100, "7%"), (0.068, "0.068%"), (50, "50%"), (None, "loading")])
def test_a_percent_never_shows_float_noise(value, shown):
    assert kit.percent(value) == shown


@pytest.mark.parametrize("value, sent", [
    (None, "?"), (100.0, "100"), (12.50, "12.5"), (0.1 + 0.2, "0.3"), (-0.0, "0"), (-0.5, "-0.5"), (0.00001234, "0.00001234"),
])
def test_a_number_in_a_callback_has_one_spelling(value, sent):
    assert kit.plain(value) == sent


def test_what_is_left_adds_up_with_the_figures_shown():
    # −$3.13 and −$10.00 are on the card, so what is left is $6.87.
    assert kit.usd(-3.125) == "−$3.13" and kit.usd(kit.left_to_stop(-3.125, 10)) == "$6.87"
    assert kit.left_to_stop(-5, 5) == 0 and kit.left_to_stop(-6, -5) == -1


def test_the_worth_of_a_short_has_no_minus():
    assert kit.worth(-1000) == "$1,000.00" and kit.worth(None) == "loading"


@pytest.mark.parametrize("sent, secret", [
    ("a" * 64, True), (" 0x" + "1F" * 32 + " ", True), ("apple " * 12, True), ("apple " * 24, True),
    ("0x" + "a" * 40, False), ("long ETH $200 5x", False), ("apple " * 11, False), ("", False),
    ("how do I open a Nado account with my phone wallet and add money", False),
])
def test_a_private_key_and_a_recovery_phrase_are_noticed(sent, secret):
    assert kit.maybe_secret(sent) is secret


def test_open_nado_goes_to_the_app_of_the_network():
    assert kit.open_nado("mainnet").url == "https://app.nado.xyz"
    assert kit.open_nado("testnet").url == "https://testnet.nado.xyz"


def test_chinese_sentences_have_no_space_between_them():
    assert kit.sentences("a.", None, "b.") == "a. b."
    with language_context("zh"):
        assert kit.sentences("a。", "b。") == "a。b。"


def test_the_kit_has_no_calm_dot_and_no_line_that_no_screen_uses():
    # A running or stopped bot is said in words, a fresh figure carries no time, real money is not labelled.
    for name in ("RUNNING", "STOPPED", "updated", "money_kind"):
        assert not hasattr(kit, name)
    assert (kit.WAITING, kit.NEEDS_YOU) == ("🟡", "🔴")
