"""Leaving a preset gives back what the preset took, and says so.

config-standard-preset-keeps-turbo-leverage: Standard on a RUNNING session said
"back to default leverage (5x)" while the engine kept Turbo's 50x.
ui-turbo-exit-resets-user-sl: leaving Turbo threw away the stop, spread and levels
the user had chosen, before or after the preset, without a word.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from tests.handlers.strategy_card_rig import MM, UID, cards, plain  # noqa: F401

SL_KEY = {"grid": "sl_pct", "mid": "sl_pct", "rgrid": "rgrid_stop_loss_pct", "dgrid": "rgrid_stop_loss_pct"}


def _start(cards, strategy):
    """The state the start path stores for the saved settings: they, the resolved
    leverage, and the per-cycle size POV pacing freezes once."""
    from src.nadobro.strategy import bot_runtime, engine_runtime as er

    saved = cards.conf(strategy)
    state = {**saved, "strategy": strategy, "leverage": float(saved["mm_leverage_override"]), "pair_max_leverage": 50.0}
    deployed = float(state["notional_usd"]) * er._effective_leverage(state)
    chunk = bot_runtime._resolve_mm_cycle_notional_usd(state, deployed, 2e9, 100.0)
    if chunk > 0:
        state["mm_cycle_notional_usd"] = chunk
    return state


def _sizes(strategy, state):
    """(total the engine places, whether the risk engine takes its orders)."""
    from src.nadobro.engine.risk import ExecutorRequest, RiskEngine, RiskState
    from src.nadobro.strategy import engine_runtime as er

    cfg = er.map_strategy_config(strategy, state, Decimal(100), product="BTC-PERP", leverage=5)
    total = Decimal(str(cfg.get("total_amount_quote") or cfg["order_amount_quote"]))
    order = total / int(cfg.get("ladder_levels") or 1) if strategy == "mid" else total
    verdict = RiskEngine(er.map_risk_limits(state, strategy, leverage=5)).pre_executor_check(
        "c", ExecutorRequest(order_amount_quote=order, position_size_quote=order), RiskState())
    return float(total), verdict


@pytest.mark.parametrize("strategy", MM)
@pytest.mark.parametrize("preset", ["turbo", "tiny"])
@pytest.mark.parametrize("pov", [None, "aggressive", "passive"])
def test_standard_during_a_run_brings_the_engine_to_the_leverage_on_the_card(cards, monkeypatch, strategy, preset, pov):
    from src.nadobro.strategy import bot_runtime, engine_runtime as er

    monkeypatch.setattr(
        "src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *a, **k: 2000.0)
    cards.save(strategy, notional_usd=100.0, cycle_notional_usd=100.0)     # not the default margin
    cards.tap(f"strategy:pair:{strategy}:BTC")
    if pov:
        cards.tap(f"strategy:set_text:{strategy}:participation_preset:{pov}")
    cards.tap(f"strategy:preset:{strategy}:{preset}")
    state = _start(cards, strategy)
    assert state["leverage"] > 5 and bool(pov) == ("mm_cycle_notional_usd" in state)
    assert _sizes(strategy, state)[1][0]

    card = plain(cards.tap(f"strategy:preset:{strategy}:standard"))
    assert "leverage is now 5x" in card and "Position = $500" in card
    bot_runtime._merge_saved_settings(UID, state)

    assert state["notional_usd"] == 100.0 and state["leverage"] == er._effective_leverage(state) == 5.0
    total, verdict = _sizes(strategy, state)
    assert verdict[0], verdict
    if strategy != "rgrid":     # R-Grid sizes its rungs against the stop budget
        assert total == 500.0
    for key in ("mm_leverage_override", "mm_quote_mode", "max_net_exposure_pct",
                "min_order_notional_usd", "mm_collateral_safety_factor"):
        assert key not in state, key


@pytest.mark.parametrize("strategy", MM)
def test_a_lower_lev_button_during_a_paced_run_is_followed_too(cards, strategy):
    from src.nadobro.strategy import bot_runtime

    cards.save(strategy, notional_usd=100.0, cycle_notional_usd=100.0)
    cards.tap(f"strategy:set_text:{strategy}:participation_preset:aggressive")
    cards.tap(f"strategy:preset:{strategy}:turbo")
    state = _start(cards, strategy)
    cards.tap(f"strategy:set:{strategy}:mm_leverage_override:4")
    bot_runtime._merge_saved_settings(UID, state)
    total, verdict = _sizes(strategy, state)
    assert total <= 400.0 and verdict[0] and state["leverage"] == 4.0


@pytest.mark.parametrize("strategy", MM)
@pytest.mark.parametrize("preset", ["turbo", "tiny"])
def test_the_users_own_leverage_comes_back_and_a_second_tap_keeps_it(cards, monkeypatch, strategy, preset):
    from src.nadobro.strategy import bot_runtime, engine_runtime as er

    monkeypatch.setattr(
        "src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *a, **k: 2000.0)
    cards.save(strategy, notional_usd=100.0, cycle_notional_usd=100.0, mm_leverage_override=3)
    cards.tap(f"strategy:preset:{strategy}:{preset}")
    state = _start(cards, strategy)
    assert state["leverage"] > 5
    for _ in range(2):
        card = plain(cards.tap(f"strategy:preset:{strategy}:standard"))
        assert cards.conf(strategy)["mm_leverage_override"] == 3
        assert "leverage is now 3x" in card and "Position = $300" in card
    bot_runtime._merge_saved_settings(UID, state)
    assert state["leverage"] == er._effective_leverage(state) == 3.0


def test_a_tiny_row_older_than_the_preset_marker_is_still_cleared(cards):
    cards.save("grid", mm_leverage_override=22, min_order_notional_usd=2000.0, mm_collateral_safety_factor=1.1)
    cards.tap("strategy:preset:grid:standard")
    assert not {"mm_leverage_override", "min_order_notional_usd", "mm_collateral_safety_factor"} & set(cards.conf("grid"))


def test_a_run_started_at_its_own_leverage_is_not_resized_by_the_merge(cards):
    """Only a CLEARED override changes the size: nothing else may touch it."""
    from src.nadobro.strategy import bot_runtime

    state = {"strategy": "grid", "leverage": 12.0, "pair_max_leverage": 50.0, "notional_usd": 75.0}
    bot_runtime._merge_saved_settings(UID, state)
    assert state["leverage"] == 12.0


def test_a_failed_settings_read_leaves_the_running_size_alone(cards, monkeypatch):
    from src.nadobro.strategy import bot_runtime

    def _down(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(cards.ss, "get_strategy_settings", _down)
    state = {"strategy": "mid", "leverage": 50.0, "mm_leverage_override": 50.0, "mm_quote_mode": "touch"}
    bot_runtime._merge_saved_settings(UID, state)
    assert state["mm_leverage_override"] == 50.0 and state["mm_quote_mode"] == "touch"


@pytest.mark.parametrize("leave_to", ["standard", "tiny"])
@pytest.mark.parametrize("strategy", MM)
def test_values_set_after_turbo_survive_leaving_it(cards, monkeypatch, strategy, leave_to):
    monkeypatch.setattr(
        "src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *a, **k: 100.0)
    before = cards.conf(strategy)[SL_KEY[strategy]]
    note = plain(cards.tap(f"strategy:preset:{strategy}:turbo"))
    assert cards.conf(strategy)[SL_KEY[strategy]] == before, "Turbo replaced the user's stop"
    assert f"stop loss {before:g}%" in note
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

    cards.save("grid", **_turbo_preset_settings("grid", 50.0), sl_pct=20.0)    # it wrote a stop too
    card = plain(cards.tap("strategy:preset:grid:standard"))
    conf = cards.conf("grid")
    assert conf["sl_pct"] == 5.0 and conf["levels"] == 2 and "mm_leverage_override" not in conf
    assert "stop 5.00%" in card.lower() and "levels 2" in card.lower()
