"""A run limit the user can set, the user can also take off again.

config-run-duration-cannot-clear: one tap on "Duration 30m" capped every later run;
nothing in the UI could remove it. config-pov-cannot-turn-off: the same for POV.
"""
from __future__ import annotations

import pytest

from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import MM, cards, plain  # noqa: F401


def _engine_minutes(conf):
    from src.nadobro.strategy.bot_runtime import _resolve_mm_run_duration_minutes

    return _resolve_mm_run_duration_minutes(dict(conf), 500.0, 1e8)


@pytest.mark.parametrize("strategy", MM)
def test_a_button_takes_the_run_duration_off(cards, strategy):
    cards.tap(f"strategy:config_section:{strategy}:setup")
    cards.tap(f"strategy:set:{strategy}:mm_duration_minutes:30")
    assert _engine_minutes(cards.conf(strategy)) == 30
    off = f"strategy:set:{strategy}:mm_duration_minutes:0"
    assert cards.buttons()[off] == "Until stopped"
    text = cards.tap(off)
    assert _engine_minutes(cards.conf(strategy)) == 0
    assert "Run: until stopped" in plain(text) and "from the next Start" in plain(text)
    assert not find_problems(text), find_problems(text)[:2]


@pytest.mark.parametrize("strategy", MM)
def test_typing_zero_takes_the_run_duration_off(cards, strategy):
    cards.save(strategy, mm_duration_minutes=30)
    prompt = cards.tap(f"strategy:input:{strategy}:mm_duration_minutes")
    assert "0 runs until you stop it" in plain(prompt) and not find_problems(prompt)
    assert cards.say("0")
    assert _engine_minutes(cards.conf(strategy)) == 0
    assert "updated" in cards.replies[-1] and "from the next Start" in plain(cards.replies[-1])
    assert not find_problems(cards.replies[-1])


def test_a_fraction_of_a_minute_is_refused_not_stored_as_a_30_second_run(cards):
    cards.save("mid", mm_duration_minutes=60)
    cards.tap("strategy:input:mid:mm_duration_minutes")
    assert cards.say("0.5")
    assert "Enter 1 minute or more" in cards.replies[-1] and not find_problems(cards.replies[-1])
    cards.tap("strategy:set:mid:mm_duration_minutes:0.5")
    assert cards.conf("mid")["mm_duration_minutes"] == 60


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid"])
def test_pov_pacing_can_be_turned_off_from_the_card(cards, strategy):
    cards.tap(f"strategy:config_section:{strategy}:setup")
    cards.tap(f"strategy:set_text:{strategy}:participation_preset:passive")
    assert cards.conf(strategy)["participation_preset"] == "passive"
    off = f"strategy:set_text:{strategy}:participation_preset:off"
    assert off in cards.buttons()
    text = cards.tap(off)
    assert not cards.conf(strategy).get("participation_preset")
    assert "POV: OFF" in plain(text) and "from the next Start" in plain(text)
    assert not find_problems(text)
