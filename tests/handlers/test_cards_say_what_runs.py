"""The cards name what the run does with a setting (final review, screens U2 and U6-U9)."""
from __future__ import annotations

import pytest

from tests.handlers import formatter_fixtures as fx
from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import UID, NET, cards, plain  # noqa: F401
from src.nadobro.strategy import bot_runtime as br, engine_runtime as er

WAITS = "next start"


@pytest.fixture
def live(cards, monkeypatch):  # noqa: F811
    state = {"running": True, "strategy": "vol", "vol_run_target_usd": 10000.0}
    monkeypatch.setattr(br, "_load_state", lambda *_a: dict(state))
    cards.save("vol", session_margin_usd=100.0, target_volume_usd=10000.0, sl_pct=5.0)
    cards.live = state
    return cards


@pytest.mark.parametrize("field,value,waits", [
    # The stop loss is followed live, raised or lowered (owner rule 2026-12-24).
    ("sl_pct", "10", False), ("sl_pct", "2", False), ("tp_pct", "2", False), ("target_volume_usd", "50000", True),
    ("target_volume_usd", "5000", False), ("session_margin_usd", "500", True),
])
def test_an_edit_the_volume_run_ignores_says_so(live, field, value, waits):
    text = plain(live.tap(f"strategy:set:vol:{field}:{value}"))
    assert (WAITS in text.lower()) is waits, text


def test_a_typed_edit_says_so_too(live):
    live.tap("strategy:input:vol:target_volume_usd")
    assert live.say("40000")
    assert WAITS in plain(live.replies[-1]).lower()


def test_no_note_without_a_run(live):
    live.live["running"] = False
    assert WAITS not in plain(live.tap("strategy:set:vol:session_margin_usd:500")).lower()


def test_a_delta_neutral_size_edit_during_a_run_says_so(live):
    live.live["strategy"] = "dn"
    assert WAITS in plain(live.tap("strategy:set:dn:fixed_margin_usd:500")).lower()


@pytest.mark.parametrize("held,new,waits", [
    (5000.0, 9000, True), (5000.0, 5000, False), (5000.0, 100, False), (None, 9000, False)])
def test_only_a_larger_volume_target_waits(held, new, waits):
    run = {"strategy": "vol", "target_volume_usd": held}
    assert er.edit_waits_for_next_start("target_volume_usd", new, run) is waits
    assert er.edit_waits_for_next_start("sl_pct", new, run) is False


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_the_start_card_says_that_pov_may_use_less(cards, strategy):  # noqa: F811
    assert "POV is on" not in plain(cards.tap(f"strategy:preview:{strategy}"))
    cards.save(strategy, participation_preset="passive")
    text = cards.tap(f"strategy:preview:{strategy}")
    assert "POV is on" in plain(text) and not find_problems(text)


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_the_start_card_says_when_not_every_level_fits(cards, monkeypatch, strategy):  # noqa: F811
    monkeypatch.setattr("src.nadobro.venue.product_catalog.get_product_min_quote_notional_usd", lambda *_a, **_k: 100.0)
    cards.save(strategy, notional_usd=20.0, cycle_notional_usd=20.0, levels=10)
    conf = cards.conf(strategy)
    note = plain(cards.sh._band_cap_note(conf, NET, 10)).strip()
    assert note and note in plain(cards.tap(f"strategy:preview:{strategy}"))


@pytest.mark.parametrize("mode", ["aggressive", "passive", "normal"])
def test_mids_card_shows_the_spread_its_mode_runs(cards, mode):  # noqa: F811
    from src.nadobro.quant.mid_market_making import resolve_mid_execution_profile

    cards.save("mid", mid_execution_mode=mode, spread_bp=10.0)
    text = plain(cards.tap("strategy:preview:mid"))
    runs = 10.0 * resolve_mid_execution_profile(mode).spread_multiplier
    assert (f"runs at {runs:+.1f} bp" in text) is (runs != 10.0), text


@pytest.mark.parametrize("reason", ["venue_foreign_position", "venue_rejected_triggers", "stop_budget_too_tight"])
def test_status_names_what_ends_a_hold(reason):
    from src.nadobro.handlers import formatters

    resume = er.gate_resume_text(reason)
    text = plain(formatters.fmt_status_overview(
        dict(fx.STATUS_RUNNING, strategy="rgrid", mm_gate_verdict="PAUSE", mm_gate_reason=reason, mm_gate_since_ts=0),
        fx.ONBOARDING_DONE))
    assert resume and resume in text
