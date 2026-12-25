"""From the green button to the engine, for each of the seven bots: every number on the review
page is the number the engine gets.

The buttons, the settings service, ``start_user_bot``, ``start_copy`` and the mapping to the
engine's settings are the real ones. Telegram, Nado, the catalog and the database are fakes. The
expected lines are written from what the engine got, so a line that shows anything else fails."""
from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace

import pytest

import _life_rig as life
from tests.handlers.taps_rig import rig  # noqa: F401 - a fixture
from tests.handlers.test_market_maker_taps import app, h  # noqa: F401 - app and h are fixtures
from tests.handlers.test_taps_copying import WHO, copies  # noqa: F401 - copies is a fixture
from src.nadobro.screens import kit
from src.nadobro.strategy import bot_runtime, engine_runtime
from src.nadobro.strategy.market_maker import engine_settings
from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT
from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct
from src.nadobro.trading import copy_service

REAL_START, REAL_START_COPY = bot_runtime.start_user_bot, copy_service.start_copy     # the rigs put stand-ins there


def run(monkeypatch, strategy, product, **handed_over) -> SimpleNamespace:
    """The real start with what the green button handed over: what its engine is configured with."""
    r = life.Rig(monkeypatch)
    r.settings = handed_over.pop("saved")
    cycles = []

    async def cycle(_uid, _network, state, _client, mid, traded, _pid):
        cycles.append((dict(state), mid, traded))
        return {"success": True, "action": "engine_started"}

    monkeypatch.setattr(engine_runtime, "run_engine_cycle", cycle)
    monkeypatch.setattr(bot_runtime, "_open_orders_before_start", lambda *_a: [])
    monkeypatch.setattr(copy_service, "copied_products", lambda *_a: set())
    ok, said = REAL_START(life.UID, strategy, product, **handed_over)
    assert ok, said
    state, mid, traded = cycles[0]
    leverage = state["leverage"]
    plain = {k: v for k, v in state.items() if not isinstance(v, (dict, list))}     # as run_engine_cycle does
    cfg = engine_runtime.map_strategy_config(
        strategy, plain, engine_runtime._dec(mid), product=traded, leverage=int(leverage), network=life.NET)
    if strategy == "mid":
        limits = engine_runtime.map_risk_limits(plain, strategy, leverage=leverage)
        engine_runtime._cap_mid_order_to_deployment(cfg, limits)
    margin, (stop, profit) = bot_runtime.run_margin(state), effective_sl_tp_pct(strategy, state)
    return SimpleNamespace(state=state, cfg=cfg, margin=margin, leverage=leverage,
                           stop=margin * stop / 100, profit=margin * profit / 100)


def read(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).replace("  ", " ")


def facts(page: str) -> list[str]:
    """The lines of the one block of "Label  value" lines. A figure elsewhere on the page must be one of theirs."""
    parts = page.split("\n\n")
    [block] = [part for part in parts if "  " in part]
    rest = "\n".join(part for part in parts if part is not block)
    figures = re.findall(r"\$[\d,.]*\d|[\d.]+%|\d+[hm]\b", read(rest))
    assert not [f for f in figures if f not in read(block)], figures
    return read(block).split("\n")


def minus(amount) -> str:
    return kit.usd(-amount)


# ── the Market Maker ────────────────────────────────────────────

def orders_of(mode: str, cfg: dict) -> tuple[float, int, float, float]:
    """Dollars in orders, their number, the size of one and the gap in percent, as the controllers read them."""
    if mode in ("grid", "dgrid"):
        total, count = float(cfg["total_amount_quote"]), cfg["max_open_orders"]
        return total, count, total / count, float(cfg["min_spread_between_orders"]) * 100
    if mode == "rgrid":
        size = float(cfg["order_amount_quote"])
        return size * cfg["levels"], cfg["levels"], size, float(cfg["step_pct"]) * 100
    total, count = float(cfg["order_amount_quote"]), cfg["ladder_levels"]
    assert cfg["spread_bid_pct"] == cfg["spread_ask_pct"]
    return total, count, total / count, float(cfg["spread_bid_pct"]) * 100


CHOSEN = dict(margin=200, leverage=4, stop_pct=5, profit_pct=50, minutes=90, gap_pct=0.2, orders=3)
OTHER = dict(margin=330.55, leverage=20, stop_pct=2.5, profit_pct=0, minutes=0, gap_pct=0.5, orders=6)
BARE = dict(margin=150, leverage=5, stop_pct=0, profit_pct=0, minutes=0, gap_pct=0, orders=0)


@pytest.mark.parametrize("setup", [CHOSEN, OTHER, BARE], ids=["chosen", "other", "bare"])
@pytest.mark.parametrize("mode", ["grid", "mid", "rgrid", "dgrid"])
def test_market_maker(app, monkeypatch, mode, setup):  # noqa: F811
    for button, name in (("margin", "margin"), ("leverage", "leverage"), ("stop", "stop_pct"), ("gap", "gap_pct"),
                         ("profit", "profit_pct"), ("time", "minutes"), ("orders", "orders")):
        app.tap(f"x:mm:mode:{mode}", f"x:mm:{button}:{setup[name]}")
        assert getattr(app.record, name) == setup[name]
    go = app.review()
    shown = facts(app.text)
    app.tap(go)
    [(started, coin, kwargs)] = app.starts
    e = run(monkeypatch, started, coin, saved=engine_settings(app.record), **kwargs)
    assert (e.state["strategy"], e.state["product"]) == (mode, "BTC")

    orders, count, size, gap = orders_of(mode, e.cfg)
    each = " each way" if mode in ("mid", "rgrid") else ""
    if mode == "rgrid" and orders < e.margin * e.leverage * (1 - 1e-9):
        each += ", limited by your stop loss"
    minutes = e.state["mm_run_duration_minutes"]
    trend = e.cfg.get("trend_rgrid")        # Dynamic Grid while the price runs one way
    assert (trend is not None) == (mode == "dgrid")
    if trend and setup["gap_pct"]:
        assert float(trend["step_pct"]) * 100 == gap
    assert shown == [f for f in (
        f"Margin {kit.dollars(e.margin)} at {kit.times(e.leverage)}",
        # A chosen number of orders is the same money, said as the orders the engine places.
        f"Orders {count} of {kit.dollars(size)}{each}" if setup["orders"] else f"Orders up to {kit.dollars(orders)}{each}",
        f"While the price runs one way {trend['levels']} of {kit.dollars(trend['order_amount_quote'])} each way"
        if trend and setup["orders"] else "",
        f"Stop loss {minus(e.stop)} after fees" if e.stop else
        f"No stop loss, safety limit about {minus(e.margin * OVERLAY_DRAWDOWN_CAP_PCT / 100)}",
        f"Take profit {kit.signed(e.profit)} after fees" if e.profit else "",
        f"Time limit {kit.lasted(minutes * 60)}, then it closes" if minutes else "",
        f"Order gap {kit.percent(gap)}" if setup["gap_pct"] else "",
        "Fees 0.02% to 0.04% per trade",      # Nado's rates with Nadobro's 0.01% in them, not a setting
    ) if f]
    assert (setup["minutes"] or 0) == (minutes or 0)
    assert not setup["orders"] or count == setup["orders"]


# ── Volume and Delta Neutral ────────────────────────────────────

def start_other(rig, monkeypatch, bot, **setup):  # noqa: F811
    rig.save(bot, **setup)
    rig.tap(f"strategy:start:{bot}")
    page = rig.pages[-1][0]
    shown = facts(page)
    rig.tap(rig.button(f"x:{bot}:go:"))
    [(_uid, kwargs)] = rig.started
    e = run(monkeypatch, saved=rig.conf(bot), **kwargs)
    e.page = page
    return shown, e


@pytest.mark.parametrize("bot, size", [("vol", "session_margin_usd"), ("dn", "fixed_margin_usd")])
def test_a_stop_loss_changed_after_the_tap_starts_nothing(rig, monkeypatch, bot, size):  # noqa: F811
    rig.save(bot, sl_pct=5.0, **{size: 200.0})
    rig.tap(f"strategy:start:{bot}")
    rig.tap(rig.button(f"x:{bot}:go:"))
    [(_uid, kwargs)] = rig.started
    strategy, product = kwargs.pop("strategy"), kwargs.pop("product")
    r = life.Rig(monkeypatch)
    monkeypatch.setattr(copy_service, "copied_products", lambda *_a: set())
    r.settings = {**rig.conf(bot), "sl_pct": 80.0}
    assert REAL_START(life.UID, strategy, product, **kwargs) == (False, bot_runtime.SETUP_CHANGED)
    assert not r.sessions


@pytest.mark.parametrize("margin, target, stop, profit", [(200.0, 10_000.0, 5.0, 50.0), (350.0, 25_000.0, 10.0, 0.0)])
def test_volume(rig, monkeypatch, margin, target, stop, profit):  # noqa: F811
    shown, e = start_other(rig, monkeypatch, "vol", session_margin_usd=margin, target_volume_usd=target,
                           sl_pct=stop, tp_pct=profit)
    cfg, half_gap = e.cfg, Decimal("0.0001")       # the rig's prices: 99,990 and 100,010
    volume, part = cfg["target_volume_usd"], cfg["vol_builder_fee_rate"]
    assert cfg["trading_pair"] == "KBTC" and float(cfg["total_amount_quote"]) == e.margin == margin
    assert float(cfg["vol_session_loss_limit_usd"]) == e.stop and float(cfg["vol_profit_target_usd"]) == e.profit
    assert shown == [f for f in (
        f"Volume {kit.dollars(volume)} on BTC spot",
        f"If orders wait to fill about {kit.usd(volume * (cfg['spot_maker_fee_rate'] + part))}",
        f"If they trade at once about {kit.usd(volume * (cfg['spot_taker_fee_rate'] + part + half_gap))}",
        f"Nadobro's part {kit.usd(volume * part)}, included",
        f"Stop loss {minus(e.stop)}",
        f"Take profit {kit.signed(e.profit)}" if e.profit else "",
    ) if f]


@pytest.mark.parametrize("side, hold, rounds, stop, profit", [
    (200.0, 86_400, 3, 5.0, 20.0), (400.0, 28_800, 1, 0.0, 0.0), (300.0, 43_200, 2, 2.5, 0.0)])
def test_delta_neutral(rig, monkeypatch, side, hold, rounds, stop, profit):  # noqa: F811
    shown, e = start_other(rig, monkeypatch, "dn", fixed_margin_usd=side, dn_hold_seconds=hold, dn_cycles=rounds,
                           sl_pct=stop, tp_pct=profit)
    leg, hours = float(e.cfg["leg_amount_quote"]), f"{e.cfg['hold_seconds'] // 3600}h"
    assert leg == e.margin == side and e.cfg["leverage"] == 1 and e.cfg["cycles"] == rounds
    funding = kit.cents(leg * 0.0003 * e.cfg["hold_seconds"] / 86_400)
    # Four trades of one side: 0.045% fees (0.01% is Nadobro's) and half of a price gap of 0.02%.
    costs = kit.cents(4 * leg * (0.00045 + 0.0001))
    assert shown == [f for f in (
        f"Buys {kit.dollars(leg)} of BTC", f"Shorts {kit.dollars(leg)} of BTC at 1x",
        f"Stop loss {minus(e.stop)}" if e.stop else "",
        f"Take profit {kit.signed(e.profit)}" if e.profit else "",
        f"Funding {kit.signed(funding)}",
        f"Costs {minus(costs)}",
        f"Expected about {kit.signed(funding - costs)} after {hours}",
        f"Rounds {e.cfg['cycles']}, about {kit.signed((funding - costs) * rounds)} in all" if rounds > 1 else "",
    ) if f]
    # A run without a stop loss is said once, under the figures.
    assert e.page.endswith("\nNo stop loss") == (not e.stop)
    assert ("A fast market can pass the stop loss." in e.page) == bool(e.stop)


# ── copy trading ────────────────────────────────────────────────

@pytest.mark.parametrize("total, trade, leverage, stop, profit", [
    ("500", "100", "10", "20%", None), ("1234.56", "150.5", "7.5", "$123.45", "$250")])
def test_copy_trading(copies, monkeypatch, total, trade, leverage, stop, profit):  # noqa: F811
    mirrors = []
    p = monkeypatch.setattr
    p(copy_service, "start_copy", REAL_START_COPY)
    p(copy_service, "is_trading_paused", lambda: False)
    p(copy_service, "get_user", lambda _u: SimpleNamespace(linked_signer_address="0x1", main_address="0x2"))
    p(copy_service, "get_copy_trader", lambda _t: {"active": True, "wallet_address": WHO, "owner_user_id": None})
    p(copy_service, "get_user_active_mirrors_v2", lambda *_a: [])
    p(copy_service, "count_user_active_mirrors", lambda *_a: 0)
    p(copy_service, "create_copy_mirror_v2", lambda **row: mirrors.append(row) or 9)
    p(copy_service, "insert_strategy_session", lambda _row: None)
    copies.tap(f"copy:lb:follow:{WHO}")
    for page, text in (("total", total), ("trade", trade), ("lev", leverage), ("sl", stop), ("tp", profit)):
        if text:
            copies.tap(f"x:copy:{page}")
            copies.say(text)
    shown = facts(copies.pages[-1][0])
    copies.tap(copies.button("x:copy:go:"))
    [row] = mirrors         # what the copying reads at every check
    budget = row["total_allocated_usd"]
    ends = [budget * row[f"cumulative_{kind}_pct"] / 100 for kind in ("stop_loss", "take_profit")]
    assert shown == [f for f in (
        f"Total up to {kit.dollars(budget)}",
        f"Per trade up to {kit.dollars(row['margin_per_trade'])} margin, {kit.times(row['max_leverage'])} at most",
        f"Stop loss {minus(ends[0])}", f"Take profit {kit.signed(ends[1])}" if ends[1] else "",
    ) if f]
    rail = lambda result: copy_service._rail_decision(result, budget, row["cumulative_stop_loss_pct"],  # noqa: E731
                                                      row["cumulative_take_profit_pct"])
    assert rail(-ends[0]) == "auto_stop_loss" and rail(-ends[0] * 0.5) is None
    assert rail(ends[1]) == ("auto_take_profit" if ends[1] else None)
