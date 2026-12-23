"""ui-subcent-prices-as-zero: KPEPE and KBONK prices printed as $0.00 or $0.02.

Prices at or above $1 keep the text they had; dollar amounts stay at cents."""
from __future__ import annotations

import asyncio
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from tests.handlers.test_preview_network_binding import h, messages  # noqa: F401 - installs the stubs
from tests.handlers.md2 import find_problems
from src.nadobro.handlers import formatters, history_view, keyboards, orders_view, portfolio_deck, positions_view
from src.nadobro.utils import visual

ORDER = {"product_name": "KPEPE-PERP", "side": "LONG", "amount": D("50000"), "price": D("0.003655"), "digest": "0xabcdef0123456789aa"}
SNAP = {
    "network": "mainnet", "open_orders": [ORDER],
    "positions": [{
        "product_id": 9, "symbol": "KPEPE-PERP", "is_long": True, "amount": D("50000"),
        "avg_entry_price": D("0.003712"), "notional_value": D("185.6"), "est_pnl": D("1.2"),
        "est_liq_price": D("0.003011"),
    }],
    "summary": {"cross_positions": [{"product_id": 9, "mark_price": D("0.003736")}]},
}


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


def test_portfolio_screens_show_the_real_prices():
    text = positions_view.render_positions_view(SNAP)[0]
    for part in ("Entry $0.003712 → Mark $0.003736", "Liq $0.003011", "@ $0.003655", "Value $185.60"):
        assert part in text
    assert "@ $0.003655" in orders_view.render_orders_view(SNAP)[0]
    assert "$0.003655" in portfolio_deck.render_portfolio_deck(SNAP)[0]
    row = {"product_name": "KPEPE-PERP", "is_long": True, "avg_entry_price": "0.003712", "avg_exit_price": "0.003801",
           "total_close_amount": "50000", "realized_pnl": "4.45", "close_fee": "0.05"}
    closed = "\n".join(history_view.window_lines(row, "mainnet"))
    assert "@ $0.003712 → $0.003801" in closed and "Fees -$0.05" in closed
    assert "@ $0.003712 · OPEN" in "\n".join(history_view.window_lines({**row, "is_open": True, "amount": "50000"}, "mainnet"))


def test_the_chat_cards_show_the_real_prices():
    text = formatters.fmt_positions(
        [{"product_name": "KPEPE-PERP", "side": "LONG", "amount": 50000, "price": 0.003712, "unrealized_pnl": 1.2,
          "liquidation_price": 0.003011}], prices={"KPEPE": {"mid": 0.003736}},
    )
    assert not find_problems(text)
    plain = text.replace("\\", "")
    for part in ("Entry: $0.003712", "Mark: $0.003736", "Liq: $0.003011"):
        assert part in plain


@pytest.mark.parametrize("strategy", ["GRID", "RGRID", "DGRID"])
@pytest.mark.parametrize("anchor,buy,sell,stop", [
    ("0.003712", "0.003705", "0.00372", "0.0036"), ("95,000.50", "94,990.00", "95,010.00", "93,000.00"),
])
def test_the_status_card_shows_the_real_levels(strategy, anchor, buy, sell, stop):
    number = lambda text: float(text.replace(",", ""))  # noqa: E731
    status = dict(
        running=True, strategy=strategy, product="KPEPE", network="mainnet", rgrid_rungs_per_side=4,
        rgrid_anchor_price=number(anchor), rgrid_buy_exposure_price=number(buy),
        rgrid_sell_exposure_price=number(sell), rgrid_stop_level=number(stop),
    )
    text = formatters.fmt_status_overview(
        status, {"onboarding_complete": True, "has_key": True, "funded": True, "network": "mainnet"})
    assert not find_problems(text)
    plain = text.replace("\\", "").replace("*", "")
    for part in (f"Anchor: {anchor} |", f"Buy VWAP: {buy} |", f"Sell VWAP: {sell}\n"):
        assert part in plain
    assert strategy == "GRID" or f"Stop: {stop} |" in plain


ALERTS = [
    ("above", 0.0145, "$0.0145"), ("below", 1.2345, "$1.2345"), ("above", 95000, "$95,000.00"),
    ("funding_above", 0.01, "0.0100%"), ("pnl_below", -50, "$-50.00"),
]


@pytest.mark.parametrize("condition,target,shown", ALERTS)
def test_an_alert_is_listed_with_the_level_it_fires_at(condition, target, shown):
    alert = {"id": 7, "product": "KBONK", "condition": condition, "target": target, "network": "mainnet"}
    text = formatters.fmt_alerts([alert])
    assert not find_problems(text) and f"Target: *{shown}*" in text.replace("\\", "")
    assert keyboards.alert_delete_kb([alert]).inline_keyboard[0][0].text == f"🗑 #7 KBONK {condition} {shown}"


@pytest.mark.parametrize("condition,target,shown", ALERTS)
def test_the_alert_confirmation_and_notification_name_the_same_level(h, monkeypatch, condition, target, shown):  # noqa: F811
    from src.nadobro.runtime.scheduler import _format_alert_metric_value

    monkeypatch.setattr(messages, "create_alert", lambda *_a: {"success": True, "product": "KBONK"})

    async def go():
        await h.tap(f"alert:cond:KBONK:{condition}")
        await h.say(str(target))

    asyncio.run(go())
    assert h.screen.texts()[-1].replace("\\", "").endswith(shown)
    if condition in ("above", "below"):
        assert _format_alert_metric_value(condition, target) == shown
