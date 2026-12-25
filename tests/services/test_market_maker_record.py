"""One saved record for the four Market Maker modes: filled once, never changing a number
the user chose, and translated into what each engine reads."""
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy import market_maker as mm  # noqa: E402
from src.nadobro.strategy.engine_runtime import map_strategy_config  # noqa: E402
from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct  # noqa: E402
from src.nadobro.users import settings_service as ss  # noqa: E402

KEY = "user_settings:1:mainnet"
MODES = ("grid", "mid", "rgrid", "dgrid")


@pytest.fixture
def store(monkeypatch):
    data: dict = {}
    last: dict = {}
    monkeypatch.setattr(ss, "get_bot_state_raw", lambda key: data.get(key))
    monkeypatch.setattr(ss, "set_bot_state", lambda key, value: data.__setitem__(key, json.dumps(value)))
    monkeypatch.setattr(ss, "get_user", lambda _t: SimpleNamespace(network_mode=SimpleNamespace(value="mainnet")))
    monkeypatch.setattr(ss, "get_last_strategy_session", lambda *_a: last.get("row"))
    return SimpleNamespace(data=data, last=last)


def _old(store, mode, coin="ETH-PERP", **conf):
    ss.update_user_settings(1, lambda s: s["strategies"][mode].update(conf))
    store.last["row"] = {"strategy": mode, "product_name": coin} if coin else None


def test_a_new_user_gets_the_defaults_and_no_notice(store):
    network, record = ss.get_market_maker(1)
    assert network == "mainnet" and record == mm.MarketMaker() and not record.moved
    assert (record.mode, record.coin, record.stop_pct, record.profit_pct, record.minutes) == ("grid", "BTC", 5, 0, 0)


@pytest.mark.parametrize("mode,keys", [
    ("grid", ("spread_bp", "sl_pct", "tp_pct")), ("mid", ("spread_bp", "sl_pct", "tp_pct")),
    ("rgrid", ("rgrid_spread_bp", "rgrid_stop_loss_pct", "rgrid_take_profit_pct")),
    ("dgrid", ("dgrid_spread_bp", "rgrid_stop_loss_pct", "rgrid_take_profit_pct")),
])
def test_the_last_used_mode_wins_and_every_chosen_number_is_kept(store, mode, keys):
    gap, stop, profit = keys
    other = "mid" if mode != "mid" else "grid"
    _old(store, other, notional_usd=999.0, cycle_notional_usd=999.0, sl_pct=33.0)
    _old(store, mode, **{"notional_usd": 200.0, "cycle_notional_usd": 200.0, "mm_leverage_override": 12.0,
                         "levels": 7, "mm_duration_minutes": 90, gap: 25.0, stop: 3.0, profit: 8.0})
    before = json.loads(store.data[KEY])["strategies"]
    _n, record = ss.get_market_maker(1)
    assert record == mm.MarketMaker(coin="ETH", mode=mode, margin=200, leverage=12, stop_pct=3, orders=7,
                                    gap_pct=0.25, profit_pct=8, minutes=90, moved=True)
    after = json.loads(store.data[KEY])
    assert after["strategies"] == before and "running" not in str(after)
    # Moved once: later edits of the old settings do not come back into the record.
    ss.update_user_settings(1, lambda s: s["strategies"][mode].update(notional_usd=1.0, cycle_notional_usd=1.0))
    assert ss.get_market_maker(1)[1] == record


def test_the_size_that_ran_is_the_one_that_is_kept(store):
    _old(store, "grid", notional_usd=75.0, cycle_notional_usd=300.0)
    assert ss.get_market_maker(1)[1].margin == 300


def test_values_nobody_chose_stay_automatic(store):
    _old(store, "mid", spread_bp=-3.0, tp_pct=0.6)
    ss.update_user_settings(1, lambda s: s["migrations"].remove(ss.MM_TP_MIGRATION))
    record = ss.get_market_maker(1)[1]
    assert (record.orders, record.gap_pct, record.profit_pct, record.leverage) == (0, 0, 0, 5)


def test_without_a_run_the_mode_with_own_numbers_is_taken(store):
    _old(store, "dgrid", coin=None, notional_usd=150.0, cycle_notional_usd=150.0)
    record = ss.get_market_maker(1)[1]
    assert (record.mode, record.margin, record.coin, record.moved) == ("dgrid", 150, "BTC", True)


def test_nothing_is_saved_when_the_old_settings_or_runs_cannot_be_read(store, monkeypatch):
    store.data[KEY] = "{broken"
    with pytest.raises(RuntimeError):
        ss.get_market_maker(1)
    with pytest.raises(RuntimeError):
        ss.update_market_maker(1, margin=50)
    assert store.data == {KEY: "{broken"}

    store.data.clear()

    def _down(*_a):
        raise ConnectionError("db")
    monkeypatch.setattr(ss, "get_last_strategy_session", _down)
    with pytest.raises(ConnectionError):
        ss.get_market_maker(1)
    assert store.data == {}


def test_an_update_changes_one_number_and_keeps_the_rest_of_the_settings(store):
    ss.update_user_settings(1, lambda s: s.update(slippage=2.5))
    ss.update_market_maker(1, margin=250, mode="rgrid", coin="sol-perp")
    _n, record = ss.update_market_maker(1, gap_pct=0.3, moved=False)
    assert record == mm.MarketMaker(margin=250, mode="rgrid", coin="SOL", gap_pct=0.3)
    assert ss.get_user_settings(1)[1]["slippage"] == 2.5


@pytest.mark.parametrize("bad", [
    {"margin": 0}, {"margin": float("nan")}, {"leverage": 0}, {"leverage": 2.5}, {"stop_pct": 101}, {"stop_pct": -1},
    {"gap_pct": 3}, {"gap_pct": -0.1}, {"profit_pct": 500}, {"minutes": 99999}, {"mode": "vol"}, {"coin": " "},
    {"orders": 21}, {"orders": 1.5}, {"margin": float("inf")},
])
def test_a_bad_value_is_refused_and_not_saved(store, bad):
    ss.get_market_maker(1)
    before = dict(store.data)
    with pytest.raises(ValueError):
        ss.update_market_maker(1, **bad)
    assert store.data == before


@pytest.mark.parametrize("name", ["stop_pct", "gap_pct", "profit_pct", "minutes", "orders"])
def test_zero_turns_it_off_or_automatic(store, name):
    assert getattr(ss.update_market_maker(1, **{name: 0})[1], name) == 0


@pytest.mark.parametrize("mode", MODES)
def test_each_engine_reads_the_five_inputs(store, monkeypatch, mode):
    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    ss.update_market_maker(1, mode=mode, margin=200, leverage=4, stop_pct=6, profit_pct=9, gap_pct=0.3, orders=3,
                           minutes=60)
    conf = ss.get_strategy_settings(1, mode)[1]
    assert effective_sl_tp_pct(mode, conf) == (6, 9)
    assert conf["mm_duration_minutes"] == 60 and conf["notional_usd"] == conf["cycle_notional_usd"] == 200
    cfg = map_strategy_config(mode, conf, Decimal(100), product="BTC", leverage=4)
    gap = {"mid": "spread_bid_pct", "rgrid": "step_pct"}.get(mode, "min_spread_between_orders")
    assert cfg[gap] == Decimal("0.003") and cfg["leverage"] == 4
    count = {"mid": "ladder_levels", "rgrid": "levels"}.get(mode, "max_open_orders")
    assert cfg[count] == 3
    # A mode the user is not in reads the same numbers.
    assert ss.get_strategy_settings(1, "grid")[1]["notional_usd"] == 200


@pytest.mark.parametrize("mode", MODES)
def test_the_gap_is_fixed_only_when_the_user_chose_it(mode):
    record = mm.MarketMaker(mode=mode)
    assert mm.engine_settings(record)[mm.GAP_FIXED] == 0
    assert mm.engine_settings(replace(record, gap_pct=0.1))[mm.GAP_FIXED] == 1


def test_other_strategies_keep_their_own_settings(store):
    ss.get_market_maker(1)
    assert mm.FROM_RECORD not in ss.get_strategy_settings(1, "vol")[1]


def test_a_live_run_follows_its_stop_loss_and_take_profit_only(store):
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br

    ss.update_market_maker(1, margin=100, stop_pct=5)
    state = {"strategy": "grid", "running": True, **ss.get_strategy_settings(1, "grid")[1], "run_margin_usd": 100.0}
    at_start = dict(state)
    ss.update_market_maker(1, margin=500, leverage=20, gap_pct=1, orders=9, minutes=30, stop_pct=2, profit_pct=4)
    br._merge_saved_settings(1, state)
    assert state == {**at_start, "sl_pct": 2, "tp_pct": 4}

    store.data[KEY] = "{broken"
    br._merge_saved_settings(1, state)
    assert state == {**at_start, "sl_pct": 2, "tp_pct": 4}


@pytest.mark.parametrize("mode", ["grid", "mid", "rgrid", "dgrid"])
def test_a_saved_record_gives_a_start_the_same_settings_as_the_one_on_the_screen(mode):
    """The start compares the two, so saving and loading may not change a single number."""
    import json

    shown = mm.MarketMaker(coin="ETH", mode=mode, margin=133.33, leverage=7, stop_pct=2.5, orders=6,
                           gap_pct=0.13, profit_pct=33.3, minutes=90)
    loaded = mm.from_saved(json.loads(json.dumps(mm.to_saved(shown))))
    assert loaded == shown and mm.engine_settings(loaded, mode) == mm.engine_settings(shown)
