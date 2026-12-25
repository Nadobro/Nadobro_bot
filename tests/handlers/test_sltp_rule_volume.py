"""Owner rule 2026-12-24 on the Volume cards: the stop and target are dollars of the user's
own margin, and there is a take profit only when the user set one."""
from __future__ import annotations

import pytest

from src.nadobro import i18n
from src.nadobro.quant.vol_fee_estimator import estimate_vol_fees
from src.nadobro.strategy import strategy_registry as registry
from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import NET, cards, plain  # noqa: F401 - a fixture


def _card(order=200, sl=5.0, **kw):
    from src.nadobro.handlers.strategy_handler import _vol_fee_agreement_text

    est = estimate_vol_fees(margin_usd=order, target_volume_usd=10_000, taker_fee_rate="0.0004",
                            builder_fee_rate="0.0001")
    text = _vol_fee_agreement_text(est, "KBTC", NET, sl_pct=sl, **kw)
    assert find_problems(text) == []
    return plain(text)


def test_the_start_card_shows_the_owners_example():
    text = _card(margin_usd=200.0, tp_pct=50.0)
    assert "Session stop: 5% of margin ($10.00)" in text and "-$10.00" in text
    assert "Take profit: 50% of margin ($100.00)" in text and "+$100.00" in text
    assert "no take profit" not in text and "no profit target" not in text


def test_the_start_card_says_when_there_is_no_take_profit():
    assert "There is no take profit" in _card(margin_usd=200.0)


def test_a_raised_order_moves_the_fees_and_never_the_stop():
    text = _card(order=115, margin_usd=100.0, tp_pct=1.0)
    assert "Session stop: 5% of margin ($5.00)" in text and "$5.75" not in text
    assert "Take profit: 1% of margin ($1.00)" in text
    assert "Margin per cycle: $100\n" in text and "Order size: $115" in text
    assert "Order size" not in _card(order=100, margin_usd=100.0)


@pytest.mark.parametrize("sl,shown", [(2.5, "2.5%"), (0.05, "0.05%"), (5.0, "5%"), (12.25, "12.25%")])
def test_a_percentage_is_shown_as_it_was_set(sl, shown):
    assert f"Session stop: {shown} of margin" in _card(sl=sl, margin_usd=100.0)


def test_consent_covers_the_take_profit_and_the_margin():
    from src.nadobro.handlers.strategy_handler import _vol_fee_quote_key

    est = estimate_vol_fees(margin_usd=115, target_volume_usd=10_000, taker_fee_rate="0.0004",
                            builder_fee_rate="0.0001")

    def key(**kw):
        return _vol_fee_quote_key(est, 5.0, network=NET, **{"margin_usd": 100.0, "tp_pct": 1.0, **kw})

    assert key() == key() and key(tp_pct=2.0) != key() and key(margin_usd=110.0) != key()


def test_a_new_user_has_no_take_profit_and_a_saved_one_is_kept(cards):  # noqa: F811
    assert registry.SETTINGS_STRATEGY_DEFAULTS["vol"]["tp_pct"] == 0.0
    assert registry.effective_sl_tp_pct("vol", cards.conf("vol")) == (5.0, 0.0)
    assert "Take profit: off" in plain(cards.tap("strategy:preview:vol"))
    cards.save("vol", tp_pct=1.0)
    assert registry.effective_sl_tp_pct("vol", cards.conf("vol")) == (5.0, 1.0)
    assert "Take profit: 1.00%" in plain(cards.tap("strategy:preview:vol"))


@pytest.mark.parametrize("typed", [False, True])
def test_the_reply_to_a_change_names_the_dollars(cards, monkeypatch, typed):  # noqa: F811
    monkeypatch.setattr("src.nadobro.strategy.bot_runtime._load_state", lambda *_a: {})
    cards.save("vol", session_margin_usd=200.0)
    if typed:
        cards.tap("strategy:input:vol:sl_pct")
        assert cards.say("10")
        text = cards.replies[-1]
    else:
        text = cards.tap("strategy:set:vol:sl_pct:10")
    assert "Stop at -$20.00 (10%), no take profit" in plain(text) and find_problems(text) == []


@pytest.mark.parametrize("typed", [False, True])
def test_the_reply_names_the_dollars_of_the_live_run_when_its_margin_is_another(cards, monkeypatch, typed):  # noqa: F811
    live = {"running": True, "strategy": "vol", "run_margin_usd": 200.0}
    monkeypatch.setattr("src.nadobro.strategy.bot_runtime._load_state", lambda *_a: live)
    cards.save("vol", session_margin_usd=500.0)
    if typed:
        cards.tap("strategy:input:vol:sl_pct")
        assert cards.say("10")
        text = cards.replies[-1]
    else:
        text = cards.tap("strategy:set:vol:sl_pct:10")
    assert "Stop at -$50.00 (10%)" in plain(text)
    assert "Current run, margin $200: Stop at -$20.00 (10%)" in plain(text) and find_problems(text) == []
    assert "next Start" not in text
    live["run_margin_usd"] = 500.0
    assert "Current run" not in cards.tap("strategy:set:vol:sl_pct:10")


def test_a_take_profit_can_be_turned_off_again(cards):  # noqa: F811
    cards.save("vol", tp_pct=1.0)
    cards.tap("strategy:input:vol:tp_pct")
    assert "`0` to disable" in cards.cards[-1][0]
    assert cards.say("0") and cards.conf("vol")["tp_pct"] == 0
    cards.save("vol", tp_pct=1.0)
    assert "no take profit" in cards.tap("strategy:set:vol:tp_pct:0") and cards.conf("vol")["tp_pct"] == 0
    assert "strategy:set:vol:tp_pct:0" in cards.buttons()
    cards.tap("strategy:set:vol:sl_pct:0")       # a Volume run always has a stop loss
    assert cards.conf("vol")["sl_pct"] == 5.0


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_the_new_lines_are_translated(lang, monkeypatch):
    from src.nadobro.handlers import strategy_handler as sh

    english = [sh._vol_exits_usd(200, 5, tp) for tp in (0, 50)]
    with i18n.language_context(lang):
        shown = [sh._vol_exits_usd(200, 5, tp) for tp in (0, 50)]
        texts = [_card(order=115, margin_usd=100.0, tp_pct=tp) for tp in (0.0, 1.0)]
    assert all(a != b for a, b in zip(shown, english)) and not any(find_problems(t) for t in shown)
    assert not any("Every round trip" in t for t in texts)
    assert "There is no take profit" not in texts[0] and "Order size" not in texts[0]
    assert "The run also ends" not in texts[1]
