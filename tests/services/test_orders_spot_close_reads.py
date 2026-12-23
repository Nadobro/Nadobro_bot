"""Spot closes judge the wallet on a FRESH read, and an unread wallet is never "empty".

infra-01: a denied balance read came back as ``{"exists": False, "balances": {}}``, was
read as 0 held, and a Delta Neutral stop reported the spot leg flat over a live holding.
infra-02: the sweep re-read a 30 s cached balance after its own sell, saw the coins it
had just sold, and sold the same amount again out of the user's own holdings.
infra-14: the same denied read told a funded user "Subaccount not found, deposit first".
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest

from _stubs import install_test_stubs

install_test_stubs()

import src.nadobro.trading.trade_service as ts  # noqa: E402
from src.nadobro.venue.nado_client import NadoClient  # noqa: E402

PID = 1
DENIED = {"exists": False, "balances": {}, "unavailable": True}


class _Venue:
    """A wallet with a 30 s read-through cache, like NadoClient.get_balance."""

    def __init__(self, held, *, deny=0, quote=100_000.0, fill=1.0):
        self.held, self.deny, self.quote, self.fill = held, deny, quote, fill
        self.cache = None
        self.sells = []
        self.reads = 0

    def get_balance(self, force=False, cache_only=False):
        if self.cache is not None and not force:
            return dict(self.cache)
        self.reads += 1
        if self.deny:
            self.deny -= 1
            return {**self.cache, "_cached": True} if self.cache else dict(DENIED)
        self.cache = {"exists": True, "balances": {0: self.quote, PID: self.held}}
        return dict(self.cache)

    def get_market_price(self, _pid):
        return {"bid": 100.0, "ask": 100.0, "mid": 100.0}

    def place_market_order(self, _pid, size, is_buy=False, **_k):
        self.sells.append(round(size, 8))
        self.held = round(self.held - size * self.fill, 8)
        return {"success": True, "digest": f"0xd{len(self.sells)}", "size": size}


@pytest.fixture
def wire(monkeypatch):
    def _wire(venue, *, fill_known=True):
        p = monkeypatch.setattr
        p(ts, "get_user_readonly_client", lambda *a, **k: venue)
        p(ts, "get_user_nado_client", lambda *a, **k: venue)
        p(ts, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value="mainnet")))
        p(ts, "ensure_active_wallet_ready", lambda *a, **k: (True, ""))
        p(ts, "_builder_route_payload", lambda *a, **k: {"builder_id": 1})
        p(ts, "get_spot_metadata", lambda *a, **k: {})
        p(ts, "get_product_id", lambda *a, **k: 2)
        p(ts, "get_product_max_leverage", lambda *a, **k: 50)
        p(ts, "insert_trade", lambda *a, **k: 1)
        p(ts, "update_trade", lambda *a, **k: None)
        p(ts, "update_trade_stats", lambda *a, **k: None)
        p(ts, "get_trades_by_user", lambda *a, **k: [])
        p(ts, "_enqueue_fill_sync", lambda *a, **k: None)
        p(ts, "_cancel_open_orders_for_product", lambda *a, **k: (0, []))
        p(ts, "_cancel_session_orders", lambda *a, **k: (0, [], 0))
        p(ts, "_resolve_fill_data", lambda *a, **k: (
            {"fill_price": 100.0, "fill_size": venue.sells[-1] * venue.fill, "fee": 0}
            if fill_known else None))
        p(ts, "_BALANCE_READ_DELAY_SECONDS", 0.0, raising=False)
        return venue
    return _wire


def _sweep(max_base):
    return ts._close_spot_leg_with_sweep(
        5, "BTC", PID, "KBTC", network="mainnet", slippage_pct=1.0,
        source="dn", strategy_session_id=9, max_base=max_base)


def test_a_denied_balance_read_is_not_a_flat_spot_leg(wire):
    venue = wire(_Venue(1.0, deny=99))
    res = _sweep(1.0)
    assert res["success"] is False and "could not read" in res["error"].lower()
    assert venue.sells == []


def test_one_denied_read_is_retried_and_the_leg_still_closes(wire):
    venue = wire(_Venue(1.0, deny=1))
    assert _sweep(1.0)["success"] is True
    assert venue.sells == [1.0] and venue.held == 0


def test_the_users_own_coins_survive_the_sweep_after_a_cached_read(wire):
    venue = wire(_Venue(5.0))            # 1.0 is the run's, 4.0 the user's own
    venue.get_balance()                   # a card warmed the 30 s cache
    res = _sweep(1.0)
    assert res["success"] is True and venue.sells == [1.0] and venue.held == 4.0


def test_the_sweep_never_sells_more_than_the_run_bought_when_the_wallet_reads_stale(wire):
    venue = wire(_Venue(5.0))
    stale = {"exists": True, "balances": {0: 1.0, PID: 5.0}}
    venue.get_balance = lambda *a, **k: dict(stale)      # the venue lags its own fill
    res = _sweep(1.0)
    assert venue.sells == [1.0]
    assert res["success"] is False        # unconfirmed, said so, but nothing sold twice


def test_a_partial_fill_is_followed_up_for_the_remainder_only(wire):
    venue = wire(_Venue(5.0, fill=0.5))
    _sweep(1.0)
    assert venue.sells == [1.0, 0.5, 0.25]
    assert venue.held == pytest.approx(4.125)


def test_an_unread_wallet_after_the_sell_is_not_reported_closed(wire):
    venue = wire(_Venue(1.0))
    real = venue.place_market_order

    def _sell(*a, **k):
        out = real(*a, **k)
        venue.deny = 99
        return out

    venue.place_market_order = _sell
    res = _sweep(1.0)
    assert venue.sells == [1.0] and res["success"] is False
    assert "could not read" in res["error"].lower()


def test_a_run_that_bought_nothing_needs_no_read(wire):
    venue = wire(_Venue(1.0, deny=99))
    assert _sweep(0.0)["success"] is True and venue.reads == 0


@pytest.mark.parametrize("cap,ok", [(1.0, False), (None, False), (0.0, True)])
def test_a_volume_stop_with_an_unread_wallet_is_not_flat(wire, cap, ok):
    venue = wire(_Venue(1.0, deny=99))
    res = ts.stop_volume_spot_cleanup(5, PID, "KBTC", network="mainnet", max_base_size=cap)
    assert res["success"] is ok and venue.sells == []
    if not ok:
        assert "could not read" in res["errors"][0].lower()


def test_a_volume_stop_reports_what_a_partial_sell_left(wire):
    wire(_Venue(1.0, fill=0.4))
    res = ts.stop_volume_spot_cleanup(5, PID, "KBTC", network="mainnet", max_base_size=1.0)
    assert res["success"] is False and "0.6" in res["errors"][0]


@pytest.mark.parametrize("call", ["perp", "spot_buy", "spot_sell", "spot_limit"])
def test_a_funded_user_is_not_told_to_deposit_when_the_read_was_denied(wire, call):
    wire(_Venue(1.0, deny=99))
    if call == "perp":
        ok, msg = ts.validate_trade(5, "BTC", 1.0, 5, enforce_rate_limit=False, network="mainnet")
    elif call == "spot_limit":
        ok, msg = ts.validate_spot_limit_order(5, PID, 1.0, 100.0, True, "mainnet", enforce_rate_limit=False)
    else:
        res = ts.execute_spot_market_order(
            5, "BTC", 1.0, is_buy=call == "spot_buy", network="mainnet", spot_product_id=PID)
        ok, msg = res["success"], res["error"]
    assert ok is False
    assert "could not read your balance" in msg.lower() and "deposit" not in msg.lower()


def test_an_account_that_does_not_exist_is_still_told_to_deposit(wire):
    venue = wire(_Venue(0.0))
    venue.get_balance = lambda *a, **k: {"exists": False, "balances": {}}
    ok, msg = ts.validate_trade(5, "BTC", 1.0, 5, enforce_rate_limit=False, network="mainnet")
    assert ok is False and "deposit" in msg.lower()


def test_the_client_marks_a_read_it_could_not_make():
    c = NadoClient(private_key="0xabc", network="mainnet")
    c._initialized, c.client = True, object()
    with mock.patch.object(NadoClient, "_read_balance_cache", return_value=None):
        with mock.patch.object(NadoClient, "_gateway_allowed", return_value=False):
            assert c.get_balance(force=True).get("unavailable") is True
        c._initialized = False
        with mock.patch.object(NadoClient, "_query_rest", return_value=None):
            assert c.get_balance(force=True).get("unavailable") is True
        with mock.patch.object(NadoClient, "_write_balance_cache"), mock.patch.object(
                NadoClient, "_query_rest",
                return_value={"status": "success", "data": {"exists": False, "spot_balances": []}}):
            assert "unavailable" not in c.get_balance(force=True)


def test_the_strategy_start_guard_treats_a_denied_read_as_unknown():
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br

    assert br._available_quote_balance_for_network(
        SimpleNamespace(get_balance=lambda: dict(DENIED))) is None
    assert br._available_quote_balance_for_network(
        SimpleNamespace(get_balance=lambda: {"exists": True, "balances": {0: 5.0}})) == 5.0
