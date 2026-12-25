"""A paused Mid run says so (2026-07-31 session-178 post-mortem).

GATE-VISIBILITY: while the regime gate pauses quoting, /status used to read
   "LIVE … Last cycle: OK" with zero orders — the dark state was invisible.
   The card must name the paused state, the human reason, and how long.
"""

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers.formatters import fmt_status_overview  # noqa: E402

_ONBOARDING_OK = {
    "onboarding_complete": True,
    "network": "mainnet",
    "has_key": True,
    "funded": True,
}


def _mid_status(**extra) -> dict:
    base = {
        "running": True,
        "strategy": "mid",
        "product": "BTC",
        "runs": 21,
        "interval_seconds": 15,
        "spread_bp": 5.0,
        "notional_usd": 100.0,
        "cycle_notional_usd": 100.0,
        "last_cycle_result": "ok",
    }
    base.update(extra)
    return base


# --------------------------------------------------------------------------
# Gate visibility on /status
# --------------------------------------------------------------------------
def test_status_names_paused_quoting_with_human_reason():
    text = fmt_status_overview(
        _mid_status(
            mm_gate_verdict="PAUSE",
            mm_gate_reason="expansion",
            mm_gate_since_ts=0.0,  # no age line; the state line must still show
        ),
        _ONBOARDING_OK,
    )
    assert "PAUSED" in text
    assert "range is expanding" in text
    assert "resume" in text.lower()


def test_status_shows_quoting_active_when_gate_quotes():
    text = fmt_status_overview(
        _mid_status(mm_gate_verdict="QUOTE", mm_gate_reason=""),
        _ONBOARDING_OK,
    )
    assert "PAUSED" not in text
    assert "active" in text


def test_status_surfaces_mid_execution_inventory_and_budget_stop():
    text = fmt_status_overview(
        _mid_status(
            mid_execution_mode="passive",
            inventory_state="hard_long",
            expected_budget_usd=10.0,
            expected_budget_used_usd=10.0,
            budget_stop_reason="expected_budget_exhausted",
        ),
        _ONBOARDING_OK,
    )
    assert "PASSIVE" in text
    assert "hard\\_long" in text
    assert "Expected budget" in text
    assert "expected budget exhausted" in text


def test_status_without_gate_keys_renders_no_quoting_line():
    text = fmt_status_overview(_mid_status(), _ONBOARDING_OK)
    assert "Quoting" not in text


def test_status_unknown_gate_reason_falls_back_to_generic_copy():
    text = fmt_status_overview(
        _mid_status(mm_gate_verdict="PAUSE", mm_gate_reason="mystery_state"),
        _ONBOARDING_OK,
    )
    assert "PAUSED" in text
    assert "unfavourable regime" in text


# MID-GATE-STATUS-DEAD (audit 2026-07-31): the formatter read mm_gate_* keys,
# but get_user_bot_status — its only production feed — never exported them, so
# the "Quoting: PAUSED" line could never render. Pin the WHOLE path: worker
# state → get_user_bot_status → fmt_status_overview.
# --------------------------------------------------------------------------
def test_gate_pause_renders_end_to_end_through_get_user_bot_status(monkeypatch):
    from src.nadobro.strategy import bot_runtime as br

    worker_state = {
        "running": True,
        "strategy": "mid",
        "product": "BTC",
        "runs": 21,
        "interval_seconds": 15,
        "spread_bp": 5.0,
        "notional_usd": 100.0,
        "cycle_notional_usd": 100.0,
        "last_run_ts": 0.0,
        "mm_gate_verdict": "PAUSE",
        "mm_gate_reason": "expansion",
        "mm_gate_since_ts": 0.0,
    }
    monkeypatch.setattr(br, "get_user", lambda _tid: None)
    monkeypatch.setattr(br, "_load_state", lambda _tid, _net: dict(worker_state))
    monkeypatch.setattr(br, "is_trading_paused", lambda: False)
    monkeypatch.setattr(br, "get_running_strategy_sessions", lambda *_a, **_k: [])
    monkeypatch.setattr(br, "get_trade_analytics", lambda *_a, **_k: {"total_trades": 0})

    status = br.get_user_bot_status(1)
    assert status["mm_gate_verdict"] == "PAUSE"
    assert status["mm_gate_reason"] == "expansion"

    text = fmt_status_overview(status, _ONBOARDING_OK)
    assert "PAUSED" in text
    assert "range is expanding" in text


def test_reverse_grid_order_holds_say_what_ends_them():
    """gridengine-7/-9: neither hold ends "when the venue read recovers"."""
    def card(reason):
        return fmt_status_overview(
            _mid_status(strategy="rgrid", mm_gate_verdict="PAUSE", mm_gate_reason=reason), _ONBOARDING_OK)

    rejected = card("venue_rejected_triggers")
    assert "not accepting orders" in rejected and "pick another market" in rejected
    pending = card("venue_cancel_pending")
    assert "not confirmed cancelled" in pending and "old orders are gone" in pending
