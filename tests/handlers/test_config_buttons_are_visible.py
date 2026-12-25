"""ui-buttons-no-visible-change, config-dgrid-spread-card-wrong-key.

Tapping a config button must change the card it sits on: seven groups saved the
value and showed the user exactly the same screen.
"""
from __future__ import annotations

import pytest

from tests.handlers.strategy_card_rig import cards, plain  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs


def _groups():
    from src.nadobro.handlers import strategy_handler as sh

    for sid in ("dn", "vol"):
        for section, _label in sh._strategy_config_sections(sid):
            groups: dict[str, list[str]] = {}
            for row in sh._strategy_config_section_kb(sid, section).inline_keyboard:
                for b in row:
                    parts = b.callback_data.split(":")
                    if parts[1] in ("set", "set_text"):
                        groups.setdefault(parts[3], []).append(b.callback_data)
            for field, taps in groups.items():
                yield pytest.param(sid, section, taps, id=f"{sid}-{section}-{field}")


@pytest.mark.parametrize("sid,section,taps", list(_groups()))
def test_every_option_of_a_button_group_shows_a_different_card(cards, sid, section, taps):
    seen = {}
    for tap in taps:
        cards.tap(f"strategy:config_section:{sid}:{section}")
        seen.setdefault(cards.tap(tap), []).append(tap)
        assert not find_problems(cards.cards[-1][0]), tap
    assert len(seen) == len(taps), [v for v in seen.values() if len(v) > 1]


@pytest.mark.parametrize("lang", ("zh", "fr", "ar", "ru", "ko"))
def test_the_target_line_is_translated(cards, lang):
    with i18n.language_context(lang):
        text = cards.tap("strategy:set:vol:target_volume_usd:25000")
    assert not find_problems(text)
    assert "Target volume" not in plain(text)
