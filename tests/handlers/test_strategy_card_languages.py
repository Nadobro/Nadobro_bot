"""The strategy-card notes render as MarkdownV2 in every language the bot speaks."""
from __future__ import annotations

import pytest

from tests.handlers.strategy_card_rig import MM, cards  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")


@pytest.mark.parametrize("lang", LANGS)
def test_every_changed_card_renders_in_every_language(cards, lang):
    i18n.clear_missing_translations()
    shown = []
    with i18n.language_context(lang):
        for sid in MM:
            cards.save(sid, notional_usd=75.0, cycle_notional_usd=250.0, spread_bp=2.0)
            cards.save("dgrid", dgrid_spread_bp=2.0)
            for data in (f"strategy:preview:{sid}", f"strategy:config_section:{sid}:risk",
                         f"strategy:config_section:{sid}:setup",
                         f"strategy:set:{sid}:mm_duration_minutes:0",
                         f"strategy:preset:{sid}:turbo", f"strategy:preset:{sid}:standard"):
                shown.append((data, cards.tap(data)))
        cards.balance = 1.0
        shown.append(("dn", cards.tap("strategy:preview:dn")))
        cards.tap("strategy:input:mid:mm_duration_minutes")
        cards.say("0.5")
        shown.append(("0.5 minutes", i18n.localize_text(cards.replies[-1])))
    for data, text in shown:
        assert not find_problems(text), (data, find_problems(text)[:2])
        assert "{" not in text, data
    texts = "\n".join(t for _d, t in shown)
    for english in ("Now in force", "Cycle size", "net loss of", "Recommended balance",
                    "the next Start", "runs at", "Enter 1 minute", "Preset overrides cleared"):
        assert (english in texts) == (lang == "en"), english


@pytest.mark.parametrize("lang", LANGS[1:])
def test_the_new_buttons_are_translated(lang):
    for label in ("Until stopped", "POV Off"):
        assert i18n.localize_label(label, lang) != label
