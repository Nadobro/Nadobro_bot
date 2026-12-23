"""The numbers on a strategy card are the numbers the run will use.

config-cycle-size-sl-basis, ui-start-card-ignores-cycle, config-card-3x-without-pair-tap,
ui-config-card-3x-vs-5x, ui-rgrid-start-card-rung-1x, ui-dn-required-margin-understated,
config-grid-spread-floor-undisclosed.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import MM, NET, cards, plain  # noqa: F401


def _start_state(cards, strategy, product="BTC"):
    """The state the start path hands the engine for the saved settings."""
    from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage

    conf = cards.conf(strategy)
    pair_max = float(cards.max_leverage)
    return {**conf, "strategy": strategy, "product": product, "pair_max_leverage": pair_max,
            "leverage": resolve_mm_session_leverage(conf, pair_max)}


def _engine_cfg(cards, strategy):
    from src.nadobro.strategy.engine_runtime import map_strategy_config

    return map_strategy_config(strategy, _start_state(cards, strategy), Decimal(100), product="BTC-PERP")


def _deployed(cards, strategy):
    from src.nadobro.strategy.engine_runtime import _effective_leverage

    state = _start_state(cards, strategy)
    return float(state.get("cycle_notional_usd") or state["notional_usd"]) * _effective_leverage(state)


# -- cycle size vs margin ------------------------------------------------------
@pytest.mark.parametrize("strategy", MM)
@pytest.mark.parametrize("how", ["button", "typed"])
def test_a_cycle_size_moves_the_stop_with_the_position(cards, strategy, how):
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    cards.tap(f"strategy:preview:{strategy}")
    if how == "button":
        cards.tap(f"strategy:set:{strategy}:cycle_notional_usd:250")
    else:
        cards.tap(f"strategy:input:{strategy}:cycle_notional_usd")
        assert cards.say("250")
    conf = cards.conf(strategy)
    assert session_margin_usd(conf) == 250.0
    assert _deployed(cards, strategy) == 1250.0


@pytest.mark.parametrize("strategy", ["grid", "dgrid", "mid"])
def test_the_risk_card_names_the_stop_in_dollars(cards, strategy):
    key = "rgrid_stop_loss_pct" if strategy == "dgrid" else "sl_pct"
    cards.save(strategy, notional_usd=250.0, cycle_notional_usd=250.0, **{key: 5.0})
    text = cards.tap(f"strategy:config_section:{strategy}:risk")
    assert "$12.50 (5.00% of $250 margin)" in plain(text)
    assert not find_problems(text), find_problems(text)[:2]


@pytest.mark.parametrize("strategy", MM)
def test_a_saved_size_that_differs_from_the_margin_is_disclosed_everywhere(cards, strategy):
    """Configs saved by the old Cycle button still hold two values."""
    cards.save(strategy, notional_usd=75.0, cycle_notional_usd=250.0)
    for data in (f"strategy:config_section:{strategy}:setup",
                 f"strategy:config_section:{strategy}:risk", f"strategy:preview:{strategy}"):
        text = cards.tap(data)
        assert "Cycle size $250 opens up to $1,250" in plain(text), data
        assert "$75 margin" in plain(text), data
        assert not find_problems(text), (data, find_problems(text)[:2])
    cards.save(strategy, notional_usd=250.0)
    assert "Cycle size" not in cards.tap(f"strategy:preview:{strategy}")


# -- leverage ------------------------------------------------------------------
@pytest.mark.parametrize("strategy", MM)
@pytest.mark.parametrize("first", ["preview", "config"])
def test_the_config_card_shows_the_start_leverage_before_a_pair_is_tapped(cards, strategy, first):
    if first == "preview":
        cards.tap(f"strategy:preview:{strategy}")
    text = plain(cards.tap(f"strategy:config_section:{strategy}:setup"))
    assert "Leverage: 5x" in text and f"Position: ${_deployed(cards, strategy):,.0f}" in text


def test_the_default_pair_is_remembered_but_still_checked_against_the_catalog(cards, monkeypatch):
    cards.tap("strategy:preview:grid")
    assert cards.ctx.user_data["strategy_pair:grid"] == "BTC"
    monkeypatch.setattr(cards.sh, "_strategy_available_products", lambda *a, **k: ("ETH", "SOL"))
    cards.tap("strategy:preview:grid")
    assert cards.ctx.user_data["strategy_pair:grid"] == "ETH"


@pytest.mark.parametrize("strategy", MM)
def test_an_override_above_the_pair_maximum_is_shown_as_it_will_run(cards, strategy):
    cards.save(strategy, mm_leverage_override=50)
    cards.max_leverage = 20
    text = plain(cards.tap(f"strategy:config_section:{strategy}:setup"))
    assert "Leverage: 20x" in text and f"Position: ${_deployed(cards, strategy):,.0f}" in text


def test_the_volume_and_neutral_cards_do_not_inherit_a_btc_pair(cards):
    for sid in ("vol", "dn"):
        settings = {"strategies": {sid: {}}}
        assert "product" not in cards.sh._conf_for_card(settings, sid, cards.ctx, NET)


@pytest.mark.parametrize("override", [None, 40])
def test_the_reverse_grid_start_card_shows_the_rung_the_engine_arms(cards, override):
    if override:
        cards.save("rgrid", mm_leverage_override=override)
        cards.max_leverage = 20
    before = cards.conf("rgrid")
    rung = float(_engine_cfg(cards, "rgrid")["order_amount_quote"])
    text = plain(cards.tap("strategy:preview:rgrid"))
    assert f"Per rung: {cards.sh.rgrid_rung_usd_text(rung)}\n" in text
    assert cards.conf("rgrid") == before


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


# -- spread floor ------------------------------------------------------------------
@pytest.mark.parametrize("strategy,key", [("grid", "spread_bp"), ("dgrid", "dgrid_spread_bp")])
def test_a_spread_under_the_fee_floor_shows_the_step_that_runs(cards, strategy, key):
    cards.save(strategy, **{key: 2.0})
    step = float(_engine_cfg(cards, strategy)["step_pct"]) * 10000
    assert step > 2.0
    for data in (f"strategy:config_section:{strategy}:setup", f"strategy:preview:{strategy}"):
        text = cards.tap(data)
        assert f"2.0 bp (runs at {step:.1f} bp, the minimum step)" in plain(text), data
        assert not find_problems(text), (data, find_problems(text)[:2])
    cards.save(strategy, **{key: 20.0})
    assert "runs at" not in cards.tap(f"strategy:config_section:{strategy}:setup")


def test_the_users_own_dgrid_minimum_is_the_floor_shown(cards):
    cards.save("dgrid", dgrid_spread_bp=5.0, dgrid_min_spread_bp=12.0)
    assert "runs at 12.0 bp" in plain(cards.tap("strategy:config_section:dgrid:setup"))


def test_fill_anchored_grid_quotes_its_raw_spread_and_says_so(cards):
    cards.save("grid", spread_bp=2.0, fill_anchored=1)
    assert _engine_cfg(cards, "grid")["ladder_step_bp"] == 2
    text = plain(cards.tap("strategy:config_section:grid:setup"))
    assert "Spread: 2.0 bp" in text and "runs at" not in text


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid"])
def test_the_turbo_note_names_the_step_that_runs(cards, strategy):
    text = cards.tap(f"strategy:preset:{strategy}:turbo")
    step = 15.0 if strategy == "rgrid" else float(_engine_cfg(cards, strategy)["step_pct"]) * 10000
    assert f"{step:.1f} bp steps" in plain(text) and "tight 3bp" not in text
    assert not find_problems(text), find_problems(text)[:2]


@pytest.mark.parametrize("strategy", MM + ("dn",))
def test_a_start_card_with_a_thin_wallet_still_renders(cards, strategy):
    """The tight-collateral warning is the text a user with too little money sees."""
    cards.balance = 1.0
    text = cards.tap(f"strategy:preview:{strategy}")
    assert "⚠️" in text and not find_problems(text), find_problems(text)[:2]


def test_a_pair_that_cannot_be_traded_is_said_before_the_balance(dn, monkeypatch):
    """The larger recommendation must not hide the reason the start will be refused."""
    monkeypatch.setattr(dn.sh, "get_dn_pair", lambda *a, **k: {
        "spot_symbol": "KBTC", "entry_allowed": False, "entry_block_reason": "Spot book is closed."})
    dn.balance = 1.0
    text = plain(dn.tap("strategy:preview:dn"))
    assert "Spot book is closed." in text and "Recommended balance" not in text
