"""Delta Neutral's saved SL 0.6% / TP 0.8% were defaults nobody chose and nothing read.
Now that both limits work, exactly those values become "off", once; any other is kept."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy.strategy_registry import settings_strategy_defaults  # noqa: E402
from src.nadobro.users import settings_service as ss  # noqa: E402

KEY = "user_settings:1:mainnet"


@pytest.fixture
def saved(monkeypatch):
    data: dict[str, str] = {}
    monkeypatch.setattr(ss, "get_bot_state_raw", data.get)
    monkeypatch.setattr(ss, "set_bot_state", lambda key, value: data.__setitem__(key, json.dumps(value)))
    monkeypatch.setattr(ss, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value="mainnet")))

    def _save(**dn):
        data[KEY] = json.dumps({"strategies": {"dn": {"fixed_margin_usd": 200.0, **dn}}})

    return _save


def _limits():
    conf = ss.get_user_settings(1)[1]["strategies"]["dn"]
    return conf["sl_pct"], conf["tp_pct"]


def test_a_hedge_has_no_limit_until_its_user_sets_one(saved):
    dn = settings_strategy_defaults()["dn"]
    assert (dn["sl_pct"], dn["tp_pct"]) == (0.0, 0.0)
    assert _limits() == (0.0, 0.0)


@pytest.mark.parametrize("stored,kept", [((0.6, 0.8), (0.0, 0.0)), ((5.0, 0.8), (5.0, 0.0)),
                                         ((0.6, 50.0), (0.0, 50.0)), ((0.7, 0.6), (0.7, 0.6))])
def test_only_the_old_defaults_are_turned_off(saved, stored, kept):
    saved(sl_pct=stored[0], tp_pct=stored[1])
    assert _limits() == kept


@pytest.mark.parametrize("had_saved_settings", [True, False])
def test_a_limit_chosen_later_is_kept_even_when_it_equals_the_old_default(saved, had_saved_settings):
    if had_saved_settings:
        saved(sl_pct=0.6, tp_pct=0.8)
    ss.update_user_settings(1, lambda s: s["strategies"]["dn"].update(sl_pct=0.6))
    assert _limits() == (0.6, 0.0)


# ── the size per side ($100 for a new user, owner decision 2026-12-25) ──
def _size():
    return ss.get_user_settings(1)[1]["strategies"]["dn"]["fixed_margin_usd"]


def test_a_new_user_starts_at_100_dollars_per_side(saved):
    assert _size() == 100.0


@pytest.mark.parametrize("stored, size", [
    ({"notional_usd": 50.0}, 100.0),                                # saved with the defaults, never chosen
    ({"notional_usd": 250.0}, 250.0),                               # chosen in an older version
    ({"notional_usd": 50.0, "fixed_margin_usd": 50.0}, 50.0),       # chosen
    ({"notional_usd": 250.0, "fixed_margin_usd": 400.0}, 400.0)])
def test_a_size_the_user_chose_is_kept(saved, stored, size):
    ss.set_bot_state(KEY, {"strategies": {"dn": stored}})
    assert _size() == size
