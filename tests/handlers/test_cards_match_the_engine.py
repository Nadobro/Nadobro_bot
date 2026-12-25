"""The Volume and Delta Neutral cards show what the run will use
(ui-dn-required-margin-understated). The Market Maker's: test_market_maker_taps.py."""
from __future__ import annotations

import pytest

from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import cards, plain  # noqa: F401


def test_the_volume_and_neutral_cards_do_not_inherit_a_btc_pair(cards):
    for sid in ("vol", "dn"):
        settings = {"strategies": {sid: {}}}
        assert "product" not in cards.sh._conf_for_card(settings, sid, cards.ctx)


# -- delta neutral ---------------------------------------------------------------
@pytest.fixture
def dn(cards, monkeypatch):
    from src.nadobro.venue import product_catalog

    monkeypatch.setattr(cards.sh, "get_dn_pair", lambda *a, **k: {"spot_symbol": "KBTC", "entry_allowed": True})
    monkeypatch.setattr(product_catalog, "spot_min_notional_cached", lambda *a, **k: cards.floor)
    cards.floor = 0.0
    return cards


@pytest.mark.parametrize("leg,floor,need", [(50.0, 0.0, 100.0), (500.0, 0.0, 1000.0), (100.0, 100.0, 230.0)])
def test_delta_neutral_recommends_the_spot_cost_plus_the_short_margin(dn, leg, floor, need):
    dn.save("dn", fixed_margin_usd=leg)
    dn.floor = floor
    dn.balance = need - 1
    text = dn.tap("strategy:preview:dn")
    assert f"Recommended balance: about ${need:,.2f}" in plain(text)
    assert not find_problems(text), find_problems(text)[:2]
    dn.balance = need
    assert "Recommended balance" not in dn.tap("strategy:preview:dn")


def test_a_start_card_with_a_thin_wallet_still_renders(cards):
    """The tight-collateral warning is the text a user with too little money sees."""
    cards.balance = 1.0
    text = cards.tap("strategy:preview:dn")
    assert "⚠️" in text and not find_problems(text), find_problems(text)[:2]


def test_a_pair_that_cannot_be_traded_is_said_before_the_balance(dn, monkeypatch):
    """The larger recommendation must not hide the reason the start will be refused."""
    monkeypatch.setattr(dn.sh, "get_dn_pair", lambda *a, **k: {
        "spot_symbol": "KBTC", "entry_allowed": False, "entry_block_reason": "Spot book is closed."})
    dn.balance = 1.0
    text = plain(dn.tap("strategy:preview:dn"))
    assert "Spot book is closed." in text and "Recommended balance" not in text
