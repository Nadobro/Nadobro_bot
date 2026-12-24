"""A translated keyboard keeps everything about a button except its words.

Checked against the real telegram library in its own process: other tests replace
``telegram`` with a stand-in that has no ``to_dict`` and no copy button."""

import subprocess
import sys
from pathlib import Path

CHECK = '''
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from src.nadobro.i18n import localize_markup

for lang in ("en", "zh", "fr", "ar", "ru", "ko"):
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("🏠 Home", callback_data="nav:main", api_kwargs={"style": "danger"}),
        InlineKeyboardButton("🏠 Home", copy_text=CopyTextButton("0xabc")),
    ]])
    coloured, copy = localize_markup(markup, lang).to_dict()["inline_keyboard"][0]
    assert (coloured["style"], coloured["callback_data"]) == ("danger", "nav:main"), lang
    assert "style" not in copy and copy["copy_text"] == {"text": "0xabc"}, lang

    reply = ReplyKeyboardMarkup([[KeyboardButton("🏠 Home", api_kwargs={"style": "primary"})]])
    assert localize_markup(reply, lang).to_dict()["keyboard"][0][0]["style"] == "primary", lang
print("checked")
'''


def test_a_button_keeps_its_colour_and_copy_text_in_every_language():
    run = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", CHECK],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0 and run.stdout.strip() == "checked", run.stderr[-2000:]
