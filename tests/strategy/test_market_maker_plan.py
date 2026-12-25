"""The plan and the start rules the Market Maker screens show are the engine's own."""
from dataclasses import replace
from decimal import Decimal

import pytest

from src.nadobro.strategy import engine_runtime as er
from src.nadobro.strategy.market_maker import MarketMaker, engine_settings
from src.nadobro.strategy.market_maker_plan import Market, largest_margin, most_orders, needed_balance, plan
from src.nadobro.strategy.start_guards import StartFacts, account_refusal, settings_refusal

MODES = ("grid", "mid", "rgrid", "dgrid")
BTC = Market(coin="BTC", max_leverage=50, min_order=100, trigger_orders=True, maintenance=0.01)
SETUP = MarketMaker(margin=100, leverage=5)
CLEAR = StartFacts(read_at=1.0, position=0.0, orders=0, desk_plans=0, free=1000.0)


@pytest.fixture(autouse=True)
def _as_in_production(monkeypatch):
    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")


def the_plan(record, market=BTC):
    return plan(record.mode, engine_settings(record), market)


def refused(record, market=BTC):
    return settings_refusal(record.mode, engine_settings(record), market)


def account(facts, record=SETUP):
    return account_refusal(record.mode, engine_settings(record), BTC, facts)


@pytest.mark.parametrize("mode,count,orders", [("grid", 2, 500), ("mid", 2, 500), ("dgrid", 4, 500)])
def test_the_whole_position_is_split_over_the_orders(mode, count, orders):
    p = the_plan(replace(SETUP, mode=mode))
    assert (p.orders, p.count, p.order_size, p.holds_at_most) == (orders, count, orders / count, orders)
    assert p.stops_adding_at == 150 and not p.stop_limits_orders


def test_reverse_grid_shows_the_size_the_stop_loss_allows():
    p = the_plan(replace(SETUP, mode="rgrid"))
    cfg = er.map_strategy_config("rgrid", engine_settings(replace(SETUP, mode="rgrid")), Decimal(90_000),
                                 product="BTC", leverage=5)
    assert p.orders == pytest.approx(float(cfg["order_amount_quote"]) * cfg["levels"])
    assert p.stop_limits_orders == (p.orders < 500)
    wide = the_plan(replace(SETUP, mode="rgrid", stop_pct=50))
    assert wide.orders == 500 and not wide.stop_limits_orders
    # More leverage does not raise it.
    ten, twenty = (the_plan(replace(SETUP, mode="rgrid", leverage=x)) for x in (10, 20))
    assert ten.stop_limits_orders and ten.orders == pytest.approx(twenty.orders)


def test_reverse_grid_never_shows_more_orders_than_nado_takes():
    assert the_plan(replace(SETUP, mode="rgrid", margin=5000, orders=20)).count == 12


@pytest.mark.parametrize("mode", ["grid", "mid", "dgrid"])
def test_a_small_run_shows_the_orders_that_fit_not_the_ones_asked_for(mode):
    p = the_plan(replace(SETUP, mode=mode, orders=10))
    assert (p.count, p.order_size) == (5, 100)


@pytest.mark.parametrize("mode,runs,smallest", [
    ("grid", 0.068, 0.068), ("mid", 0.05, 0.0225), ("rgrid", 0.15, 0.15), ("dgrid", 0.08, 0.068)])
def test_the_automatic_gap(mode, runs, smallest):
    p = the_plan(replace(SETUP, mode=mode))
    assert p.gap_pct == pytest.approx(runs) and p.smallest_gap_pct == pytest.approx(smallest)


@pytest.mark.parametrize("mode", MODES)
def test_a_chosen_gap_runs_and_a_too_small_one_says_what_runs_instead(mode):
    wide = the_plan(replace(SETUP, mode=mode, gap_pct=0.4))
    assert wide.gap_pct == pytest.approx(0.4) and wide.smallest_gap_pct <= 0.4
    small = the_plan(replace(SETUP, mode=mode, gap_pct=0.02))
    assert small.gap_pct == pytest.approx(small.smallest_gap_pct)
    assert small.gap_pct == pytest.approx({"grid": 0.068, "dgrid": 0.068, "rgrid": 0.15, "mid": 0.02}[mode])


def test_the_leverage_never_exceeds_the_market():
    p = the_plan(replace(SETUP, leverage=50), replace(BTC, max_leverage=20))
    assert (p.leverage, p.orders) == (20, 2000)


@pytest.mark.parametrize("margin,leverage,needs", [(100, 5, 132), (20, 5, 27.4), (500, 1, 900)])
def test_the_needed_balance_and_the_largest_margin_agree(margin, leverage, needs):
    assert needed_balance(margin, leverage) == pytest.approx(needs)
    assert largest_margin(needs, leverage) == pytest.approx(margin, abs=0.011)


def test_the_largest_margin_always_fits():
    for cents in range(0, 60_000, 37):
        free = cents / 100
        largest = largest_margin(free, 5)
        assert largest >= 0 and (largest == 0 or needed_balance(largest, 5) <= free + 1e-9)


@pytest.mark.parametrize("mode,smallest", [("grid", 20), ("mid", 20), ("dgrid", 20), ("rgrid", 80)])
def test_a_margin_too_small_for_nados_smallest_order(mode, smallest):
    record = replace(SETUP, mode=mode, stop_pct=40)
    assert the_plan(record).smallest_margin == smallest
    assert refused(replace(record, margin=smallest)) is None
    no = refused(replace(record, margin=smallest - 0.01))
    assert no.reason == "small_margin" and no.values["smallest"] == smallest


def test_reverse_grid_needs_trigger_orders_and_dynamic_grid_does_not():
    isolated = replace(BTC, trigger_orders=False)
    assert refused(replace(SETUP, mode="rgrid"), isolated).reason == "no_trigger_orders"
    assert refused(replace(SETUP, mode="dgrid"), isolated) is None


@pytest.mark.parametrize("stop", [0, 5, 80])
def test_the_leverage_it_offers_instead_starts(stop):
    no = refused(replace(SETUP, leverage=50, stop_pct=stop))
    if stop == 5:
        assert no is None
        return
    assert no.reason == "leverage"
    safe = no.values["safe_leverage"]
    assert 1 <= safe < 50 and refused(replace(SETUP, leverage=safe, stop_pct=stop)) is None
    assert refused(replace(SETUP, leverage=50, stop_pct=no.values["safe_stop_pct"])) is None


@pytest.mark.parametrize("mode", MODES)
def test_the_stop_loss_it_offers_instead_starts(mode):
    record = replace(SETUP, mode=mode, margin=100, leverage=20, stop_pct=0.1)
    no = refused(record)
    assert no.reason == "tight_stop" and no.values["first_fees"] > 0
    assert refused(replace(record, stop_pct=no.values["works_from_pct"])) is None


@pytest.mark.parametrize("unread", ["position", "orders", "desk_plans", "free"])
def test_what_could_not_be_read_is_never_taken_for_nothing(unread):
    assert account(CLEAR) is None
    assert account(replace(CLEAR, **{unread: None})).reason == "unread"


def test_what_the_account_holds_refuses_the_start():
    assert account(replace(CLEAR, position=-0.5)).values == {"size": -0.5}
    assert account(replace(CLEAR, orders=3)).values == {"count": 3}
    assert account(replace(CLEAR, desk_plans=1)).reason == "desk_plan"
    no = account(replace(CLEAR, free=131.99))
    assert no.reason == "balance" and no.values["needs"] == pytest.approx(132)
    assert account(replace(CLEAR, free=132)) is None


@pytest.mark.parametrize("margin,gap,trend_gap,waits", [(100, 0.1, 0.15, False), (100, 1, 1, False), (50, 0, 0.15, True)])
def test_dynamic_grid_tells_what_its_trend_phase_runs(margin, gap, trend_gap, waits):
    setup = replace(SETUP, mode="dgrid", margin=margin, gap_pct=gap)
    shown = plan("dgrid", engine_settings(setup), BTC)
    assert (shown.trend_gap_pct, shown.trend_waits) == (pytest.approx(trend_gap), waits)
    trend = er.map_strategy_config("dgrid", engine_settings(setup), Decimal(100), product="BTC", leverage=5)["trend_rgrid"]
    assert (shown.trend_count, shown.trend_order_size) == (trend["levels"], pytest.approx(float(trend["order_amount_quote"])))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("margin,stop", [(20, 5), (100, 5), (100, 0), (330, 2.5), (5000, 80)])
def test_every_number_of_orders_that_is_offered_runs_as_chosen(mode, margin, stop):
    setup = replace(SETUP, mode=mode, margin=margin, stop_pct=stop)
    most = most_orders(setup, BTC)
    assert 1 <= most <= (12 if mode == "rgrid" else 20)
    for count in range(2, most + 1):
        shown = the_plan(replace(setup, orders=count))
        assert shown.count == count and shown.order_size >= 100 * (1 - 1e-9)


def test_the_money_and_not_a_fixed_number_limits_the_orders():
    assert most_orders(SETUP, BTC) == 5         # $500 in orders of $100 or more
    assert most_orders(replace(SETUP, margin=20), BTC) == 1
    assert most_orders(replace(SETUP, margin=19), BTC) == 0      # $95: not even one
    assert most_orders(replace(SETUP, margin=5000), BTC) == 20
    assert most_orders(replace(SETUP, margin=5000, stop_pct=80, mode="rgrid"), BTC) == 12
