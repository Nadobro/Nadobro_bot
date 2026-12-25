"""The strategy-card notes render as MarkdownV2 in every language the bot speaks."""
from __future__ import annotations

import pytest

from tests.handlers.strategy_card_rig import cards  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")


@pytest.mark.parametrize("lang", LANGS)
def test_every_changed_card_renders_in_every_language(cards, lang):
    i18n.clear_missing_translations()
    shown = []
    with i18n.language_context(lang):
        for sid in ("vol", "dn"):
            for section, _label in cards.sh._strategy_config_sections(sid):
                shown.append((sid, cards.tap(f"strategy:config_section:{sid}:{section}")))
        cards.balance = 1.0
        shown.append(("dn", cards.tap("strategy:preview:dn")))
        shown.append(("note", cards.sh._next_start_note("fixed_margin_usd", 5, {"strategy": "dn"})))
    for data, text in shown:
        assert not find_problems(text), (data, find_problems(text)[:2])
        assert "{" not in text, data
    texts = "\n".join(t for _d, t in shown)
    for english in ("Recommended balance", "the next Start"):
        assert (english in texts) == (lang == "en"), english
