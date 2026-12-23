"""Leaving a preset gives back what the preset took, and says so.

config-standard-preset-keeps-turbo-leverage: Standard on a RUNNING session said
"back to default leverage (5x)" while the engine kept Turbo's 50x.
ui-turbo-exit-resets-user-sl: leaving Turbo threw away the stop, spread and levels
the user had chosen, before or after the preset, without a word.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from tests.handlers.strategy_card_rig import MM, cards, plain  # noqa: F401

SL_KEY = {"grid": "sl_pct", "mid": "sl_pct", "rgrid": "rgrid_stop_loss_pct", "dgrid": "rgrid_stop_loss_pct"}


@pytest.mark.parametrize("strategy", MM)
@pytest.mark.parametrize("preset", ["turbo", "tiny"])
def test_standard_during_a_run_brings_the_engine_to_the_leverage_on_the_card(cards, monkeypatch, strategy, preset):
    from src.nadobro.strategy import bot_runtime, engine_runtime as er

    monkeypatch.setattr(
        "src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *a, **k: 2000.0)
    cards.tap(f"strategy:pair:{strategy}:BTC")
    cards.tap(f"strategy:preset:{strategy}:{preset}")
    saved = cards.conf(strategy)
    started_at = float(saved["mm_leverage_override"])
    assert started_at > 5
    # What the start path stores: the saved settings plus the resolved leverage.
    state = {**saved, "strategy": strategy, "leverage": started_at, "pair_max_leverage": 50.0}

    card = plain(cards.tap(f"strategy:preset:{strategy}:standard"))
    assert "default leverage (5x)" in card
    bot_runtime._merge_saved_settings(1, state)

    assert er._effective_leverage(state) == 5.0
    margin = float(state["notional_usd"])
    if strategy != "rgrid":     # R-Grid sizes its rungs against the stop budget
        cfg = er.map_strategy_config(strategy, state, Decimal(100), product="BTC-PERP", leverage=5)
        assert float(cfg.get("total_amount_quote") or cfg["order_amount_quote"]) == margin * 5
    for key in ("mm_leverage_override", "mm_quote_mode", "max_net_exposure_pct",
                "min_order_notional_usd", "mm_collateral_safety_factor"):
        assert key not in state, key


def test_a_run_started_at_its_own_leverage_is_not_resized_by_the_merge(cards):
    """Only a CLEARED override changes the size: nothing else may touch it."""
    from src.nadobro.strategy import bot_runtime

    state = {"strategy": "grid", "leverage": 12.0, "pair_max_leverage": 50.0, "notional_usd": 75.0}
    bot_runtime._merge_saved_settings(1, state)
    assert state["leverage"] == 12.0


def test_a_failed_settings_read_leaves_the_running_size_alone(cards, monkeypatch):
    from src.nadobro.strategy import bot_runtime

    def _down(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(cards.ss, "get_strategy_settings", _down)
    state = {"strategy": "mid", "leverage": 50.0, "mm_leverage_override": 50.0, "mm_quote_mode": "touch"}
    bot_runtime._merge_saved_settings(1, state)
    assert state["mm_leverage_override"] == 50.0 and state["mm_quote_mode"] == "touch"


@pytest.mark.parametrize("leave_to", ["standard", "tiny"])
@pytest.mark.parametrize("strategy", MM)
def test_values_set_after_turbo_survive_leaving_it(cards, monkeypatch, strategy, leave_to):
    monkeypatch.setattr(
        "src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *a, **k: 100.0)
    cards.tap(f"strategy:preset:{strategy}:turbo")
    assert cards.conf(strategy)[SL_KEY[strategy]] > 5
    cards.tap(f"strategy:set:{strategy}:{SL_KEY[strategy]}:2")
    if strategy == "grid":
        cards.tap("strategy:set:grid:levels:1")
    card = plain(cards.tap(f"strategy:preset:{strategy}:{leave_to}"))
    conf = cards.conf(strategy)
    assert conf[SL_KEY[strategy]] == 2.0
    if strategy == "grid":
        assert conf["levels"] == 1
    assert "stop 2.00%" in card.lower()


def test_leaving_turbo_restores_the_values_it_replaced(cards):
    cards.save("grid", sl_pct=3.0, spread_bp=12.0, levels=6, interval_seconds=90, grid_reset_threshold_pct=0.5)
    cards.tap("strategy:preset:grid:turbo")
    assert cards.conf("grid")["levels"] == 8
    card = plain(cards.tap("strategy:preset:grid:standard"))
    conf = cards.conf("grid")
    assert (conf["sl_pct"], conf["spread_bp"], conf["levels"], conf["interval_seconds"],
            conf["grid_reset_threshold_pct"]) == (3.0, 12.0, 6, 90, 0.5)
    assert "mm_leverage_override" not in conf and conf["mm_preset"] == "standard"
    assert "levels 6" in card.lower() and "12.0 bp" in card


def test_a_turbo_retap_does_not_mistake_turbos_own_values_for_the_users(cards):
    cards.save("mid", sl_pct=3.0)
    cards.tap("strategy:preset:mid:turbo")
    cards.max_leverage = 20
    cards.tap("strategy:preset:mid:turbo")
    cards.tap("strategy:preset:mid:standard")
    assert cards.conf("mid")["sl_pct"] == 3.0


def test_a_turbo_saved_by_the_old_code_still_clears_and_names_the_result(cards):
    from src.nadobro.handlers.strategy_handler import _turbo_preset_settings

    cards.save("grid", **_turbo_preset_settings("grid", 50.0))
    card = plain(cards.tap("strategy:preset:grid:standard"))
    conf = cards.conf("grid")
    assert conf["sl_pct"] == 5.0 and conf["levels"] == 2 and "mm_leverage_override" not in conf
    assert "stop 5.00%" in card.lower() and "levels 2" in card.lower()
