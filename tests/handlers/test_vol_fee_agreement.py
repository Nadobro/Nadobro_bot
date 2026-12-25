"""What the user of the Volume bot agrees to is what the engine then runs at.

The pages themselves are tested in ``test_taps_bots.py``.
"""
from decimal import Decimal

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy import engine_runtime as er  # noqa: E402


def test_managed_agent_cannot_start_any_strategy():
    """The assistant cannot show what a run costs, so it starts nothing."""
    import src.nadobro.llm.managed_agent_service as mas

    assert not hasattr(mas, "start_user_bot")
    assert "start_user_bot" not in open(mas.__file__).read()


@pytest.mark.parametrize("product", ["KBTC", "KBTC-USDC0", "WETH"])
def test_the_page_and_the_engine_use_the_identical_rate(product):
    """One resolver for both: a page once quoted 5.3bp while the run traded at 4.5bp."""
    cfg = er.map_strategy_config(
        "vol", {"session_margin_usd": 100.0, "target_volume_usd": 10_000.0},
        Decimal(64000), product=product, network="mainnet",
    )
    engine = Decimal(str(cfg["spot_taker_fee_rate"])) + Decimal(str(cfg["vol_builder_fee_rate"]))
    costs = er.volume_run_costs(product, "mainnet", 1_000_000, {"bid": 64000, "ask": 64000})
    assert costs.at_once == 1_000_000 * engine > 0
    assert costs.nadobro == 1_000_000 * Decimal(str(cfg["vol_builder_fee_rate"]))


def test_costs_without_a_live_price_are_unknown():
    assert er.volume_run_costs("KBTC", "mainnet", 10_000, None) is None
    assert er.dn_round_costs("BTC", "mainnet", 500, {"bid": 1, "ask": 1}, None) is None


def test_a_wider_price_gap_costs_more():
    flat, wide = ({"bid": 64000, "ask": 64000}, {"bid": 63900, "ask": 64100})
    assert er.volume_run_costs("KBTC", "mainnet", 10_000, wide).at_once > er.volume_run_costs(
        "KBTC", "mainnet", 10_000, flat).at_once
    assert er.dn_round_costs("BTC", "mainnet", 500, wide, flat) > er.dn_round_costs("BTC", "mainnet", 500, flat, flat) > 0


@pytest.mark.parametrize("strategy, product", [("vol", "KBTC"), ("dn", "BTC")])
def test_the_smallest_size_is_nados_minimum_and_can_be_closed_again(strategy, product):
    """The perp-only accessor knows no spot pair: the page said $100 while the engine traded $115."""
    low, closable = er.smallest_side_usd(product, "mainnet", strategy)
    assert 0 < low <= closable


def test_a_run_makes_as_many_cycles_as_its_target_needs():
    """The review names the number of round trips; a fixed limit must not end the run before it."""
    settings = {"session_margin_usd": 100.0, "target_volume_usd": 500_000.0}
    cfg = er.map_strategy_config("vol", settings, Decimal(64000), product="KBTC", network="mainnet")
    assert int(cfg["max_cycles"]) >= 2500
    assert int(er.map_strategy_config("vol", {**settings, "vol_max_cycles": 7}, Decimal(64000), product="KBTC",
                                      network="mainnet")["max_cycles"]) == 7
