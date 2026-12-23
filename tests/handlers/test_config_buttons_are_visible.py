"""ui-buttons-no-visible-change, config-dgrid-spread-card-wrong-key.

Tapping a config button must change the card it sits on: seven groups saved the
value and showed the user exactly the same screen.
"""
from __future__ import annotations

import pytest

from tests.handlers.strategy_card_rig import MM, cards, plain  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs


def _groups():
    from src.nadobro.handlers import strategy_handler as sh

    for sid in MM + ("dn", "vol"):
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


def test_the_dgrid_spread_button_shows_on_both_of_its_cards(cards):
    regime = plain(cards.tap("strategy:set:dgrid:dgrid_spread_bp:15"))
    assert "Starting spread: 15.0 bp" in regime
    assert "Starting spread: 15.0 bp" in plain(cards.tap("strategy:config_section:dgrid:setup"))


@pytest.mark.parametrize("typed,shown", [(5, "Interval: 5s"), (60, "Interval: 60s (runs every 8s)")])
@pytest.mark.parametrize("sid", ["mid", "rgrid"])
def test_the_interval_line_names_the_pace_that_runs(cards, sid, typed, shown):
    from src.nadobro.core.cadence import effective_interval_seconds

    cards.save(sid, interval_seconds=typed)
    text = plain(cards.tap(f"strategy:config_section:{sid}:setup"))
    assert shown + ("\n" if typed == 5 else "") in text
    assert effective_interval_seconds(sid, typed) == (5 if typed == 5 else 8)


@pytest.mark.parametrize("lang", ("zh", "fr", "ar", "ru", "ko"))
def test_the_new_lines_are_translated(cards, lang):
    with i18n.language_context(lang):
        text = "\n".join(cards.tap(d).replace("Interval: *45s*", "") for d in (
            "strategy:set:grid:twap_pause_move_bp:100", "strategy:set_text:grid:size_curve:linear",
            "strategy:set:grid:twap_pause_move_bp:0", "strategy:set:dgrid:dgrid_spread_bp:15",
            "strategy:set:vol:target_volume_usd:25000",
        ))
        cards.save("mid", interval_seconds=60)
        text += cards.tap("strategy:config_section:mid:setup")
    assert not find_problems(text)
    for english in ("Fast-move pause", "Starting spread", "Target volume", "runs every", "mode only", "Interval:"):
        assert english not in plain(text), english
