"""The cards name what the run does with a setting (final review, screens U2 and U6-U9)."""
from __future__ import annotations

import pytest

from tests.handlers import formatter_fixtures as fx
from tests.handlers.strategy_card_rig import plain
from src.nadobro.strategy import engine_runtime as er


@pytest.mark.parametrize("reason", ["venue_foreign_position", "venue_rejected_triggers", "stop_budget_too_tight"])
def test_status_names_what_ends_a_hold(reason):
    from src.nadobro.handlers import formatters

    resume = er.gate_resume_text(reason)
    text = plain(formatters.fmt_status_overview(
        dict(fx.STATUS_RUNNING, strategy="rgrid", mm_gate_verdict="PAUSE", mm_gate_reason=reason, mm_gate_since_ts=0),
        fx.ONBOARDING_DONE))
    assert resume and resume in text
