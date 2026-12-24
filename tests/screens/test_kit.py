"""The shared pieces every screen is built from."""
from __future__ import annotations

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit
from tests.screens.design import buttons_of, text_of


def test_a_value_can_never_add_formatting():
    text = kit.say("Updated {time}", time="<b>x</b> **y** {time} `z`")
    assert text == "Updated &lt;b&gt;x&lt;/b&gt; **y** {time} `z`"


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
    (100000, "$100,000.00"), (0.5123, "$0.5123"), (0.00001234, "$0.00001234"),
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
        assert "\u2068−$5.00\u2069" in kit.say("Free to use  **{amount}**", amount=kit.usd(-5))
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
    s = kit.Screen(kit.page(kit.block(kit.say("Free to use  **{amount}**", amount="A&B_1")), kit.updated(1798122720)))
    assert s.plain == "Free to use  A&B_1\n\nUpdated 14:32 UTC"
    assert text_of(s) == "Free to use  **A&B_1**\n\n_Updated 14:32_"


def test_colours_and_the_chosen_mark_reach_the_button():
    kb = kit.keyboard([kit.button("Trade", "a", kit.GREEN)], [kit.button("Home", "b", chosen=True)])
    assert buttons_of(kit.Screen("x", kb)) == ["Trade {green}", "✓ Home"]
