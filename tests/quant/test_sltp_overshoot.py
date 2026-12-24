"""Pure invariants for the closing fee a run's stop loss and take profit include."""
from __future__ import annotations

import pytest

from src.nadobro.quant.sltp_overshoot import sl_trigger_pct


def test_the_trigger_is_the_users_number_less_the_closing_fee():
    assert sl_trigger_pct(5.0) == 5.0                  # nothing open: exactly the number
    assert sl_trigger_pct(10.0, 2.0) == pytest.approx(8.0)
    assert sl_trigger_pct(0.0, 2.0) == 0.0             # off stays off


def test_a_tiny_stop_never_fires_on_its_first_fill():
    assert sl_trigger_pct(1.0, 3.0) == pytest.approx(0.5)


# --- close-fee reserve (GRIDFAM-2026-09-27-SL-CLOSE-FEE) ---------------------

def test_close_cost_pct_is_the_taker_fee_on_the_open_notional_over_margin():
    from src.nadobro.quant.sltp_overshoot import close_cost_pct

    assert close_cost_pct(4900.0, 100.0, rate=0.00043) == pytest.approx(2.107)
    assert close_cost_pct(-4900.0, 100.0, rate=0.00043) == pytest.approx(2.107)  # short
    assert close_cost_pct(0.0, 100.0) == 0.0          # flat: nothing to close
    assert close_cost_pct(4900.0, 0.0) == 0.0         # no margin basis
    assert close_cost_pct(None, None) == 0.0


def test_close_fee_reserve_can_be_disabled_and_retuned(monkeypatch):
    from src.nadobro.quant.sltp_overshoot import close_cost_pct

    monkeypatch.setenv("NADO_SLTP_CLOSE_FEE_BP", "0")
    assert close_cost_pct(4900.0, 100.0) == 0.0
    monkeypatch.setenv("NADO_SLTP_CLOSE_FEE_BP", "5  # tier change")
    assert close_cost_pct(10000.0, 100.0) == pytest.approx(5.0)
