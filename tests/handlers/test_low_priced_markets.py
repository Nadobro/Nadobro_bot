"""ui-subcent-prices-as-zero: KPEPE and KBONK prices printed as $0.00 or $0.02.

Prices at or above $1 keep the text they had; dollar amounts stay at cents."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from tests.handlers.test_preview_network_binding import h, messages  # noqa: F401 - installs the stubs
from src.nadobro.handlers import history_view
from src.nadobro.utils import visual


@pytest.mark.parametrize("value,shown", [
    ("0.003712", "0.003712"), ("0.0215", "0.0215"), ("0.00001234567", "0.00001235"), ("1e-9", "0.000000001"),
    ("0.5", "0.50"), ("0.12345", "0.1235"), ("0.99999", "1.00"), ("1", "1.00"), ("1.2345", "1.23"),
    ("95000.5", "95,000.50"), ("0", "0.00"), (None, "0.00"), (0.003712, "0.003712"),
])
def test_a_price_keeps_four_digits_below_a_dollar_and_cents_above(value, shown):
    assert visual.price_text(value) == shown


@pytest.mark.parametrize("value,shown", [
    (0.0037125, "0.0037125"), (1.2345, "1.2345"), (95000.0, "95,000.00"), (0.1 + 0.2, "0.30"), (1250000, "1,250,000.00"),
])
def test_a_trigger_price_is_shown_as_it_was_typed(value, shown):
    assert visual.price_text(value, exact=True) == shown


def test_the_trades_of_a_run_show_the_real_prices():
    row = {"product_name": "KPEPE-PERP", "is_long": True, "avg_entry_price": "0.003712", "avg_exit_price": "0.003801",
           "total_close_amount": "50000", "realized_pnl": "4.45", "close_fee": "0.05"}
    closed = "\n".join(history_view.window_lines(row, "mainnet"))
    assert "@ $0.003712 → $0.003801" in closed and "Fees -$0.05" in closed
    assert "@ $0.003712 · OPEN" in "\n".join(history_view.window_lines({**row, "is_open": True, "amount": "50000"}, "mainnet"))


ALERTS = [
    ("above", 0.0145, "$0.0145"), ("below", 1.2345, "$1.2345"), ("above", 95000, "$95,000"),
    ("funding_above", 0.01, "0.0100%"), ("pnl_below", -50, "−$50"),
]


@pytest.mark.parametrize("condition,target,shown", ALERTS)
def test_an_alert_names_the_level_it_fires_at_on_every_screen(condition, target, shown):
    from src.nadobro.screens import alerts

    alert = alerts.PriceAlert("KBONK", condition, target, 7)
    listed = alerts.alerts([alert], network="mainnet")
    assert listed.plain.split("\n")[2].endswith(f"  {shown}")
    assert listed.keyboard.inline_keyboard[0][0].text.endswith(f" {shown}")
    assert alerts.alert_set(alert, network="mainnet", now=None).plain.split("\n")[2].endswith(f"  {shown}")
    assert alerts.reached(alert, network="mainnet", now=target).plain.split("\n")[0].endswith(f" {shown}")


def test_what_the_ai_and_the_brief_are_told_keeps_the_real_price():
    from src.nadobro.llm import bro_llm, morning_brief
    from src.nadobro.market_data import market_scanner

    held = {"product": "KPEPE", "side": "long", "notional_usd": 185, "entry_price": 0.003712, "unrealized_pnl": 1.0}
    assert "entry=$0.003712" in bro_llm._format_positions([held])
    snap = {"assets": [{"product": "KPEPE", "current_price": 0.003712, "ema_9": 0.003701,
                        "bollinger": {"lower": 0.0036, "middle": 0.0037, "upper": 0.0038, "pct_b": 0.5}}]}
    text = market_scanner.format_snapshot_for_llm(snap)
    assert "KPEPE @ $0.003712" in text and "EMA_9: $0.003701" in text and "[0.0036 — 0.0037 — 0.0038]" in text
    row = NS(symbol="KPEPE", mid=0.003712, change_24h_pct=1.0)
    snapshot = NS(rows=[row], fear_greed_value=None, fear_greed_label=None)
    assert "$0.003712" in str(morning_brief._fallback_render(snapshot, NS(by_category={})))


def test_no_price_is_cut_to_cents_where_low_priced_markets_appear():
    """A price field formatted with two decimals shows KPEPE at $0.00."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "src" / "nadobro"
    cut = re.compile(r"\{[^{}]*(?:price|mid|bid|ask|entry|mark(?!out)|liq)[^{}]*:,?\.2f\}", re.I)
    for name in ("llm/bro_llm.py", "llm/knowledge_service.py", "llm/morning_brief.py", "market_data/market_scanner.py",
                 "trading/stop_loss_service.py", "trading/copy_service.py"):
        assert not cut.findall((root / name).read_text()), name
