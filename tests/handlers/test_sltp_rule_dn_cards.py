"""Delta Neutral's stop loss on the status card: percent and dollars of the size the user typed.
The setup and running pages are tested in ``test_taps_bots.py``."""
from __future__ import annotations

from tests.handlers.md2 import find_problems
from tests.handlers.strategy_card_rig import plain
from src.nadobro.handlers.formatters import fmt_status_overview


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
