"""ui-i18n-translations-invalid-mdv2: a translation of valid MarkdownV2 must be valid too.

Telegram refuses the message otherwise; the bot then resends it as plain text."""
from __future__ import annotations

import re

import pytest

from tests.handlers.strategy_card_rig import cards  # noqa: F401 - installs the test stubs
from tests.handlers.md2 import find_problems
from src.nadobro import i18n
from src.nadobro.handlers import formatters

LANGS = ("zh", "fr", "ar", "ru", "ko")


def _filled(text: str) -> str:
    return re.sub(r"\{\w*\}", "X", text)


# Prose that already carries MarkdownV2 is sent with that parse mode. A plain label
# ("Unrealized PnL") has nothing to escape in English, so its caller escapes it.
PROMPTS = {"Enter take profit price:", "Enter stop loss price:"}  # sent as MarkdownV2 (messages.py)
MARKDOWN = [k for k in i18n._TEXTS if (k in PROMPTS or re.search(r"[\\*`_]", k)) and not find_problems(_filled(k))]


@pytest.mark.parametrize("lang", LANGS)
def test_a_translation_is_as_valid_as_its_source(lang):
    assert len(MARKDOWN) > 100
    broken = {k: find_problems(_filled(i18n._TEXTS[k][lang]))[:1] for k in MARKDOWN if lang in i18n._TEXTS[k]}
    assert {k: v for k, v in broken.items() if v} == {}


@pytest.mark.parametrize("lang", LANGS)
def test_a_translation_keeps_every_placeholder(lang):
    for key, entry in i18n._TEXTS.items():
        if lang in entry:
            assert set(re.findall(r"\{\w*\}", entry[lang])) == set(re.findall(r"\{\w*\}", key)), key


@pytest.mark.parametrize("lang", ("en",) + LANGS)
@pytest.mark.parametrize("position", [
    {"unrealized_pnl": 1.2, "liquidation_price": 90000.0}, {},
])
def test_the_positions_card_renders(lang, position):
    p = {"product_name": "BTC-PERP", "side": "LONG", "amount": 0.01, "price": 95000.0, **position}
    with i18n.language_context(lang):
        text = i18n.localize_text(
            formatters.fmt_positions([p, p], prices={"BTC": {"mid": 95100.0}}, mode_label="MAINNET"), lang)
    assert not find_problems(text)


@pytest.mark.parametrize("lang", LANGS)
def test_the_language_change_is_confirmed_in_the_new_language(lang):
    import inspect

    from src.nadobro.handlers import settings_handler

    key = "✅ *Language updated* to *{lang}*\\."
    assert f'"{key}"'.replace("\\", "\\\\") in inspect.getsource(settings_handler)
    assert i18n.localize_text(key, lang) != key


# The /revoke card told people to switch 1-Click Trading off first. From then on the
# bot can neither cancel their orders nor close their positions.
@pytest.mark.parametrize("card", ["fmt_revoke_card", "fmt_wallet_revoke_steps_card"])
@pytest.mark.parametrize("lang", ("en",) + LANGS)
def test_revoking_says_to_stop_everything_in_the_bot_first(lang, card):
    with i18n.language_context(lang):
        text = getattr(formatters, card)()
    assert not find_problems(text)
    first = text.index("1\\.")
    assert first < text.index("/stop\\_all") < text.index("2\\.") < text.index("Nado →")
    warning = "Nadobro can no longer cancel orders or close positions"
    assert (warning in text) is (lang == "en")
    if lang != "en":
        assert "Disable the toggle" not in text and "Settings" not in text
