"""The per-cycle settings merge never resizes a run by itself."""
from __future__ import annotations

from tests.handlers.strategy_card_rig import UID, cards  # noqa: F401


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
