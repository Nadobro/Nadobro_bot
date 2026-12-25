"""Delta Neutral's stop loss and take profit on its cards: settable, shown in percent and
in dollars of the size the user typed (DN-1, DN-2), and off again with a 0."""
from __future__ import annotations

import pytest

from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import cards, plain  # noqa: F401 - cards is a fixture
from src.nadobro import i18n
from src.nadobro.handlers.formatters import fmt_status_overview

SAFETY = "strategy:config_section:dn:safety"


@pytest.fixture
def dn(cards, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cards.sh, "get_dn_pair", lambda *a, **k: {"spot_symbol": "KBTC", "entry_allowed": True})
    cards.save("dn", fixed_margin_usd=200.0)
    return cards


def test_both_are_off_until_they_are_set(dn):
    for data in (SAFETY, "strategy:preview:dn"):
        assert "Stop loss: off · Take profit: off" in plain(dn.tap(data)), data


def test_tapped_limits_are_saved_and_shown_in_dollars_of_the_size(dn):
    dn.tap("strategy:set:dn:sl_pct:5")
    text = dn.tap("strategy:set:dn:tp_pct:50")
    assert dn.conf("dn")["sl_pct"] == 5.0 and dn.conf("dn")["tp_pct"] == 50.0
    shown = "Stop loss: 5% (-$10.00) · Take profit: 50% (+$100.00)"
    for card in (text, dn.tap(SAFETY), dn.tap("strategy:preview:dn")):
        assert shown in plain(card)
        assert not find_problems(card), find_problems(card)[:2]


def test_the_safety_tab_offers_every_button_it_needs(dn):
    dn.tap(SAFETY)
    offered = set(dn.buttons())
    for field in ("sl_pct", "tp_pct"):
        assert {f"strategy:set:dn:{field}:5", f"strategy:set:dn:{field}:0", f"strategy:input:dn:{field}"} <= offered


@pytest.mark.parametrize("field,label", [("sl_pct", "SL"), ("tp_pct", "TP")])
def test_a_limit_can_be_typed_and_turned_off_again(dn, field, label):
    assert "or 0 to disable" in plain(dn.tap(f"strategy:input:dn:{field}"))
    assert dn.say("7")
    assert f"{label}: 7.00%" in plain(dn.replies[-1]) and dn.conf("dn")[field] == 7.0
    dn.tap(f"strategy:input:dn:{field}")
    assert dn.say("0")
    assert f"{label}: off" in plain(dn.replies[-1]) and dn.conf("dn")[field] == 0.0
    dn.tap(f"strategy:set:dn:{field}:5")
    dn.tap(f"strategy:set:dn:{field}:0")
    assert dn.conf("dn")[field] == 0.0


def test_the_status_card_shows_the_result_the_stop_judges():
    status = {
        "running": True, "strategy": "dn", "product": "BTC", "runs": 4, "interval_seconds": 90,
        "dn_size_usd": 200.0, "notional_usd": 50.0, "sl_pct": 5.0, "tp_pct": 0.0,
        "session_analytics_pnl_usd": -77.0, "session_fees_usd": 1.0, "session_volume_usd": 100.0,
        "dn_result": {"session_pnl": -3.25, "fees": 0.75, "volume": 800.0},
    }
    text = fmt_status_overview(status, {"onboarding_complete": True})
    shown = plain(text)
    assert "PnL: -$3.25" in shown and "Fees: $0.75" in shown and "77" not in shown
    assert "Stop loss: 5% (-$10.00) · Take profit: off" in shown
    assert not find_problems(text), find_problems(text)[:2]


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_the_new_lines_are_translated(dn, lang):
    english = dn.tap(SAFETY)
    with i18n.language_context(lang):
        text = dn.tap(SAFETY)
    assert "Stop loss: " not in text and "percentage of the size of one leg" not in text
    assert "percentage of the size of one leg" in english
    assert not find_problems(text), find_problems(text)[:2]
