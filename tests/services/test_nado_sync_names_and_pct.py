"""Names and uPnL percentages of the rows in a portfolio snapshot."""
from __future__ import annotations


def test_sync_resolves_placeholder_product_names():
    from unittest.mock import patch

    from src.nadobro.venue.nado_sync import _resolve_product_names

    positions = [{"product_id": 2, "symbol": "Product_2", "product_name": ""}]
    orders = [{"product_id": 4, "product_name": "Product_4"}]
    matches = [{"product_id": 2, "product_name": ""}]
    with patch(
        "src.nadobro.config.get_product_name",
        side_effect=lambda pid, network=None: {2: "BTC-PERP", 4: "ETH-PERP"}[int(pid)],
    ):
        _resolve_product_names(positions, orders, matches, "mainnet")
    assert positions[0]["symbol"] == "BTC-PERP"
    assert positions[0]["product_name"] == "BTC-PERP"
    assert orders[0]["product_name"] == "ETH-PERP"
    assert matches[0]["product_name"] == "BTC-PERP"
    # Real names are never overwritten.
    keep = [{"product_id": 2, "symbol": "KBTC", "product_name": "KBTC"}]
    _resolve_product_names(keep, [], [], "mainnet")
    assert keep[0]["symbol"] == "KBTC"


def test_unrealized_pnl_pct_cross_falls_back_to_margin_used():
    from decimal import Decimal

    from src.nadobro.quant.portfolio_calculator import unrealized_pnl_pct

    # SDK cross rows often omit leverage; margin_used must back the pct
    # instead of returning None (rendered as a fake 0.00%).
    value = unrealized_pnl_pct(
        est_pnl=Decimal("-19.19"),
        margin_used=Decimal("82"),
        notional_value=Decimal("164"),
        leverage=None,
        isolated=False,
    )
    assert value is not None and value < 0
