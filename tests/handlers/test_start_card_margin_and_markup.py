"""Every Volume and Delta Neutral start card and typed-number prompt is MarkdownV2 that
Telegram accepts, and an unread balance is never shown as zero."""
from __future__ import annotations

import pytest

from tests.handlers.strategy_card_rig import cards, plain  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")


@pytest.mark.parametrize("sid", ("dn", "vol"))
def test_a_balance_not_read_yet_is_not_shown_as_zero(cards, monkeypatch, sid):
    monkeypatch.setattr(cards.sh, "_cached_user_balance", lambda *_a: {})
    text = plain(cards.tap(f"strategy:preview:{sid}"))
    assert "Balance: $0.00" not in text and "Balance: updating" in text


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("sid", ("dn", "vol"))
def test_every_start_card_renders(cards, sid, lang):
    with i18n.language_context(lang):
        for balance in (0.0, 1.0, 18.0, 50.0, 110.0, 5000.0):
            for ready in (True, False):
                cards.balance = balance
                cards.sh.ensure_active_wallet_ready = lambda *a, _r=ready, **k: (_r, "")
                text = cards.tap(f"strategy:preview:{sid}")
                assert not find_problems(text), (balance, ready, find_problems(text)[:2])


def _custom_inputs(cards):
    out = []
    for sid in ("dn", "vol"):
        for section, _label in cards.sh._strategy_config_sections(sid):
            kb = cards.sh._strategy_config_section_kb(sid, section)
            out += [b.callback_data for row in kb.inline_keyboard for b in row
                    if b.callback_data.startswith("strategy:input:")]
    return out


@pytest.mark.parametrize("lang", LANGS)
def test_every_typed_number_prompt_renders(cards, lang):
    prompts = _custom_inputs(cards)
    assert len(prompts) >= 8
    with i18n.language_context(lang):
        for data in prompts:
            text = i18n.localize_text(cards.tap(data))
            assert not find_problems(text), (data, find_problems(text)[:2])
