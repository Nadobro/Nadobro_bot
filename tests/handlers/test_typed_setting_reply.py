"""What a typed strategy setting answers.

ui-mid-zero-tpsl-typed-rejected: a prompt said "or 0 to disable" and typing 0 was refused.
ui-update-confirmation-wrong-field: the reply never named the changed setting and
printed another key's value as the margin of the Volume bot and Delta Neutral.
"""
from __future__ import annotations

import re

import pytest

from tests.handlers.strategy_card_rig import cards, plain  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs


def _type(cards, sid, field, text):
    cards.tap(f"strategy:input:{sid}:{field}")
    assert cards.say(text)
    return plain(cards.replies[-1])


@pytest.mark.parametrize("field,label", [("tp_pct", "TP"), ("sl_pct", "SL")])
def test_delta_neutral_takes_the_zero_its_prompt_offers(cards, field, label):
    assert "or 0 to disable" in plain(cards.tap(f"strategy:input:dn:{field}"))
    reply = _type(cards, "dn", field, "0")
    assert cards.conf("dn")[field] == 0.0
    assert f"{label}: off" in reply and "0.00%" not in reply


@pytest.mark.parametrize("sid,field,text", [
    ("dn", "sl_pct", "0.01"), ("dn", "tp_pct", "-1"), ("vol", "sl_pct", "0"),
])
def test_nothing_else_opened_up(cards, sid, field, text):
    before = cards.conf(sid)[field]
    assert "Value out of range" in _type(cards, sid, field, text)
    assert cards.conf(sid)[field] == before


@pytest.mark.parametrize("sid,field,text,shown", [
    ("vol", "session_margin_usd", "300", "Session margin: $300.00"),
    ("vol", "target_volume_usd", "25000", "Target volume: $25,000.00"),
    ("dn", "fixed_margin_usd", "500", "Size (per leg): $500.00"),
    ("dn", "dn_hold_seconds", "7200", "Minimum hold: 2h"),
])
def test_the_reply_leads_with_the_setting_that_changed(cards, sid, field, text, shown):
    reply = _type(cards, sid, field, text)
    assert reply.split("\n\n")[1].split("\n")[0] == shown
    assert reply.count(shown) == 1


def test_the_volume_and_neutral_replies_name_only_what_those_bots_use(cards):
    cards.save("dn", fixed_margin_usd=500.0)
    vol, dn = _type(cards, "vol", "sl_pct", "4"), _type(cards, "dn", "dn_hold_seconds", "3600")
    assert "Session margin: $100.00" in vol and "Size (per leg): $500.00" in dn
    for reply in (vol, dn):
        assert not re.search(r"^Margin|Spread|Interval", reply, re.M)
    assert "SL: off" in dn and "TP: off" in dn          # both work now, and are off until set


@pytest.mark.parametrize("lang", ("en", "zh", "fr", "ar", "ru", "ko"))
def test_every_typed_setting_renders_in_every_language(cards, lang):
    from src.nadobro.handlers import strategy_handler as sh

    inputs = {
        tuple(b.callback_data.split(":")[2:4])
        for sid in ("dn", "vol")
        for section, _label in sh._strategy_config_sections(sid)
        for row in sh._strategy_config_section_kb(sid, section).inline_keyboard
        for b in row if b.callback_data.startswith("strategy:input:")
    }
    english = set()
    for sid, field in sorted(inputs):
        stored = float(cards.conf(sid).get(field) or 0.0)
        for value in (stored, 0.0):
            conf = {**cards.conf(sid), field: value}
            from src.nadobro.handlers.formatters import fmt_strategy_update

            with i18n.language_context(lang):
                text = fmt_strategy_update(sid, "mainnet", conf, field)
            assert not find_problems(text), (sid, field, find_problems(text)[:2])
            first = plain(text).split("\n\n")[1].split("\n")[0]
            assert "_" not in first, first
            if lang != "en":
                english.add(first) if first == plain(
                    fmt_strategy_update(sid, "mainnet", conf, field)).split("\n\n")[1].split("\n")[0] else None
    assert all(re.match(r"(TP|SL): ", line) for line in english), english
