"""A translated keyboard keeps everything about a button except its words."""

import pytest
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup

from src.nadobro.i18n import localize_markup

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")


@pytest.mark.parametrize("lang", LANGS)
def test_a_coloured_button_stays_coloured_in_every_language(lang):
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("🏠 Home", callback_data="nav:main", api_kwargs={"style": "danger"}),
        InlineKeyboardButton("🏠 Home", copy_text=CopyTextButton("0xabc")),
    ]])
    coloured, copy = localize_markup(markup, lang).to_dict()["inline_keyboard"][0]
    assert (coloured["style"], coloured["callback_data"]) == ("danger", "nav:main")
    assert "style" not in copy and copy["copy_text"] == {"text": "0xabc"}


@pytest.mark.parametrize("lang", LANGS)
def test_a_reply_keyboard_button_keeps_its_colour(lang):
    markup = ReplyKeyboardMarkup([[KeyboardButton("🏠 Home", api_kwargs={"style": "primary"})]])
    assert localize_markup(markup, lang).to_dict()["keyboard"][0][0]["style"] == "primary"
