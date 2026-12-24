"""ui-dgrid-required-margin-understated, ui-mm-start-cards-invalid-mdv2.

The start card must ask for the balance the start guard asks for, and every start
card and typed-number prompt must be MarkdownV2 that Telegram accepts.
"""
from __future__ import annotations

import re

import pytest

from tests.handlers.strategy_card_rig import MM, NET, UID, cards, plain  # noqa: F401
from tests.handlers.md2 import find_problems
from src.nadobro import i18n  # after the rig, which installs the test stubs

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
NEEDS = re.compile(r"Start needs about \$([\d,.]+) available")


@pytest.fixture
def guard(cards, monkeypatch):
    """The REAL start guard over the same settings and balance the card shows."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br
    from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage

    p = monkeypatch.setattr
    p(br, "get_user_readonly_client", lambda *a, **k: object())
    p(br, "get_product_id", lambda *a, **k: 2)
    p(br, "_active_position_size_for_product", lambda *a: 0.0)
    p(br, "_open_orders_before_start", lambda *a: [])
    p(br, "_active_desk_plans_on", lambda *a: [])
    p(br, "_available_quote_balance_for_network", lambda _c: cards.balance)

    def refused(sid):
        conf = cards.conf(sid)
        lev = resolve_mm_session_leverage(conf, cards.max_leverage)
        _ok, msg = br._run_mm_start_guard(UID, NET, "BTC", lev, dict(conf), sid)
        found = re.search(r"recommended about \$([\d,.]+) ", str(msg))
        return found.group(1) if found else None

    return refused


@pytest.mark.parametrize("sid", MM)
@pytest.mark.parametrize("balance", [18.0, 50.0, 110.0, 131.0, 5000.0])
@pytest.mark.parametrize("extra", [{}, {"mm_leverage_override": 2}, {"inventory_soft_limit_usd": 400.0}])
def test_the_start_card_warns_exactly_when_the_start_is_refused(cards, guard, sid, balance, extra):
    cards.save(sid, notional_usd=100.0, cycle_notional_usd=100.0, **extra)
    cards.balance = balance
    shown = NEEDS.search(plain(cards.tap(f"strategy:preview:{sid}")))
    assert (shown.group(1) if shown else None) == guard(sid)


@pytest.mark.parametrize("sid", MM + ("dn", "vol"))
def test_a_balance_not_read_yet_is_not_shown_as_zero(cards, monkeypatch, sid):
    monkeypatch.setattr(cards.sh, "_cached_user_balance", lambda *_a: {})
    text = plain(cards.tap(f"strategy:preview:{sid}"))
    assert "Balance: $0.00" not in text and "Balance: updating" in text


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("sid", MM + ("dn", "vol"))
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
    for sid in MM + ("dn", "vol"):
        for section, _label in cards.sh._strategy_config_sections(sid):
            kb = cards.sh._strategy_config_section_kb(sid, section)
            out += [b.callback_data for row in kb.inline_keyboard for b in row
                    if b.callback_data.startswith("strategy:input:")]
    return out


@pytest.mark.parametrize("lang", LANGS)
def test_every_typed_number_prompt_renders(cards, lang):
    prompts = _custom_inputs(cards)
    assert len(prompts) > 20
    with i18n.language_context(lang):
        for data in prompts:
            text = i18n.localize_text(cards.tap(data))
            assert not find_problems(text), (data, find_problems(text)[:2])
