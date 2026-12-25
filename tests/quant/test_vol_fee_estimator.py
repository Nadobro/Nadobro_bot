"""What a Volume run and a Delta Neutral round cost: the numbers a user agrees to.

Never quote 0, never under-quote, never count a leg twice.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from src.nadobro.quant.vol_fee_estimator import (
    DEFAULT_SPOT_TAKER_FEE_RATE,
    MAX_MARGIN_USD,
    MIN_MARGIN_USD,
    clamp_margin_usd,
    hedge_round_costs,
    price_gap,
    round_trips,
    taker_breakeven_price,
    taker_sell_target,
    volume_costs,
)


def test_margin_band_is_100_to_500():
    assert clamp_margin_usd(25) == MIN_MARGIN_USD == Decimal("100")
    assert clamp_margin_usd(5000) == MAX_MARGIN_USD == Decimal("500")
    assert clamp_margin_usd(250) == Decimal("250")
    assert clamp_margin_usd(None) == Decimal("100")
    assert clamp_margin_usd("garbage") == Decimal("100")


RATES = {"maker": "0.00008", "taker": "0.00035", "builder": "0.0001"}


def test_the_costs_of_a_target_are_rate_times_the_volume_of_both_legs():
    """Both legs count toward the target, so doubling it (once per leg) would over-quote."""
    costs = volume_costs(10_000, **RATES, gap=Decimal("0.00054"))
    assert (costs.waiting, costs.at_once, costs.nadobro) == (Decimal("1.80"), Decimal("7.20"), Decimal("1.00"))


@pytest.mark.parametrize("missing", [None, 0, Decimal(0), "0"])
def test_a_missing_taker_rate_never_quotes_a_free_trade(missing):
    costs = volume_costs(10_000, **{**RATES, "taker": missing}, gap=Decimal(0))
    assert costs.at_once == Decimal(10_000) * (DEFAULT_SPOT_TAKER_FEE_RATE + Decimal("0.0001"))


def test_a_missing_maker_rate_is_the_usual_one_and_a_rebate_is_no_profit():
    assert volume_costs(10_000, **{**RATES, "maker": None}, gap=Decimal(0)).waiting == Decimal("2.50")
    assert volume_costs(10_000, **{**RATES, "maker": "-0.0005"}, gap=Decimal(0)).waiting == 0


def test_no_builder_part_on_testnet_and_no_negative_charge():
    assert volume_costs(10_000, **{**RATES, "builder": 0}, gap=Decimal(0)).nadobro == 0
    assert volume_costs(-500, **RATES, gap=Decimal(0)).at_once == 0


@pytest.mark.parametrize("quote, gap", [
    ({"bid": 99.5, "ask": 100.5}, Decimal("0.01")), ({"bid": 100, "ask": 100}, Decimal(0)),
    (None, None), ({}, None), ({"bid": 0, "ask": 100}, None), ({"bid": 101, "ask": 100}, None),
    ({"bid": 1, "ask": 100}, None), ({"bid": "x", "ask": 100}, None)])
def test_the_price_gap_is_known_only_with_a_real_quote(quote, gap):
    assert price_gap(quote) == gap


def test_a_delta_neutral_round_pays_four_market_orders_and_both_gaps():
    got = hedge_round_costs(500, spot_taker="0.00035", perp_taker="0.00035", builder="0.0001",
                            spot_gap=Decimal("0.0004"), perp_gap=Decimal("0.0001"))
    assert got == Decimal("1.15")


@pytest.mark.parametrize("target, order, trips", [(1000, 100, 5), (1050, 100, 6), (0, 100, 0), (1000, 0, 0), (1, 500, 1)])
def test_round_trips_round_up(target, order, trips):
    assert round_trips(target, order) == trips


def test_breakeven_is_above_entry_and_covers_both_legs():
    be = taker_breakeven_price(
        100, taker_fee_rate=Decimal("0.001"), builder_fee_rate=Decimal(0)
    )
    # sell x (1-r) == entry x (1+r)  →  100 x 1.001 / 0.999
    assert be == Decimal(100) * Decimal("1.001") / Decimal("0.999")
    assert be > Decimal(100)
    # Selling AT breakeven nets ~zero after both legs.
    net = be * (Decimal(1) - Decimal("0.001")) - Decimal(100) * (Decimal(1) + Decimal("0.001"))
    assert abs(net) < Decimal("0.000001")


def test_breakeven_of_no_entry_is_zero_not_a_tradable_price():
    assert taker_breakeven_price(0, taker_fee_rate=Decimal("0.001")) == Decimal(0)
    assert taker_breakeven_price(-5, taker_fee_rate=Decimal("0.001")) == Decimal(0)


def test_sell_target_satisfies_both_requirements():
    """max(above-entry, breakeven): strictly higher than the buy price AND not
    a fee-funded illusion."""
    # Fees dominate: breakeven wins.
    fee_heavy = taker_sell_target(
        100, taker_fee_rate=Decimal("0.005"), builder_fee_rate=Decimal(0),
        min_profit_bp=1,
    )
    assert fee_heavy > Decimal("100.5")

    # Fees ~0: the min-profit edge is what keeps it above the entry.
    edge_led = taker_sell_target(
        100, taker_fee_rate=Decimal("0"), builder_fee_rate=Decimal(0),
        min_profit_bp=50,
    )
    assert edge_led == Decimal("100.5")

    # Either way it is never at or below the entry.
    for bp in (0, 1, 50):
        t = taker_sell_target(
            100, taker_fee_rate=Decimal("0.0009"),
            builder_fee_rate=Decimal("0.0001"), min_profit_bp=bp,
        )
        assert t > Decimal(100), f"min_profit_bp={bp} produced a non-profitable target"
