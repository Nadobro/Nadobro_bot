"""DN spot-leg verify-and-sweep on stop.

Regression: the manual DN close fired ONE spot sell with no verification, so a
partial fill / rejection left the KBTC leg in the wallet — the user stayed
directional after hitting Stop. ``_close_spot_leg_with_sweep`` now retries until
the leg is provably flat (or only dust remains) and reports any real residual.
"""
from __future__ import annotations

import src.nadobro.trading.trade_service as ts


class _FakeRO:
    def __init__(self, size: float, mid: float, pid: int = 1):
        self.size = size
        self.mid = mid
        self.pid = pid

    def get_balance(self, force=False):
        return {"balances": {self.pid: self.size}}

    def get_market_price(self, _pid):
        return {"mid": self.mid}


def _sweep(monkeypatch, ro, fake_sell):
    monkeypatch.setattr(ts, "get_user_readonly_client", lambda *a, **k: ro)
    monkeypatch.setattr(ts, "MIN_TRADE_SIZE_USD", 1.0)
    monkeypatch.setattr(ts, "execute_spot_market_order", fake_sell)
    return ts._close_spot_leg_with_sweep(
        1, "BTC", ro.pid, "KBTC", network="mainnet",
        slippage_pct=1.0, source="dn", strategy_session_id=None,
    )


def test_flat_after_one_sell(monkeypatch):
    ro = _FakeRO(size=1.0, mid=100.0)
    sells = []

    def fake_sell(telegram_id, asset, size, is_buy, **kw):
        sells.append(size)
        ro.size = 0.0                      # fully sold
        return {"success": True}

    res = _sweep(monkeypatch, ro, fake_sell)
    assert res["success"] is True
    assert res["rounds"] == 1
    assert sells == [1.0]


def test_retries_then_reports_residual(monkeypatch):
    ro = _FakeRO(size=1.0, mid=100.0)
    sells = []

    def fake_sell(telegram_id, asset, size, is_buy, **kw):
        sells.append(size)                 # "succeeds" but the balance never drops
        return {"success": True}

    res = _sweep(monkeypatch, ro, fake_sell)
    assert res["success"] is False         # exposure surfaced, not hidden
    assert res["rounds"] == 3              # retried up to max_rounds
    assert len(sells) == 3
    assert res["residual_value_usd"] == 100.0


def test_sub_min_dust_is_treated_as_flat(monkeypatch):
    ro = _FakeRO(size=0.005, mid=100.0)    # ~$0.50 < $1 minimum
    sells = []

    def fake_sell(*a, **k):
        sells.append(a)
        return {"success": True}

    res = _sweep(monkeypatch, ro, fake_sell)
    assert res["success"] is True
    assert res.get("dust") is True
    assert sells == []                     # never tried to sell un-sellable dust


def test_success_is_verified_not_sell_return(monkeypatch):
    """A sell that REPORTS failure but actually flattened the balance still
    counts as closed — the verdict is the post-trade balance, not the response."""
    ro = _FakeRO(size=1.0, mid=100.0)

    def fake_sell(telegram_id, asset, size, is_buy, **kw):
        ro.size = 0.0                      # actually flat
        return {"success": False, "error": "status unknown"}

    res = _sweep(monkeypatch, ro, fake_sell)
    assert res["success"] is True
    assert res["spot_size"] == 0.0


# --------------------------------------------------------------------------- #
# DN-STOP-SELLS-USER-HOLDINGS — Stop closes only what the session opened       #
# --------------------------------------------------------------------------- #

def test_sweep_never_sells_below_the_users_own_balance(monkeypatch):
    """The wallet holds 3.0; the session bought 1.0. Only 1.0 may be sold."""
    ro = _FakeRO(size=3.0, mid=100.0)
    sells = []

    def fake_sell(telegram_id, asset, size, is_buy, **kw):
        sells.append(size)
        ro.size -= size
        return {"success": True}

    monkeypatch.setattr(ts, "get_user_readonly_client", lambda *a, **k: ro)
    monkeypatch.setattr(ts, "MIN_TRADE_SIZE_USD", 1.0)
    monkeypatch.setattr(ts, "execute_spot_market_order", fake_sell)
    res = ts._close_spot_leg_with_sweep(
        1, "BTC", ro.pid, "KBTC", network="mainnet", slippage_pct=1.0,
        source="dn", strategy_session_id=7, max_base=1.0,
    )
    assert res["success"] is True
    assert sells == [1.0]
    assert ro.size == 2.0                  # the user's own coins are untouched


class _FakeClient:
    def __init__(self, signed):
        self.signed = signed

    def get_all_positions(self):
        return [{"product_id": 2, "signed_amount": self.signed}]


def _close_legs(monkeypatch, *, owned, ro, perp_signed, session_id=7, fill_frac=1.0):
    closes, sells = [], []

    client = _FakeClient(perp_signed)

    def fake_close(telegram_id, product, size=None, **kw):
        closes.append(size)
        assert kw.get("cancel_open_orders") is False   # never wipe the user's orders
        client.signed += size * fill_frac              # buying back a short
        return {"success": True}

    def fake_sell(telegram_id, asset, size, is_buy, **kw):
        sells.append(size)
        ro.size -= size
        return {"success": True}

    monkeypatch.setattr(ts, "get_user", lambda _t: None)
    monkeypatch.setattr(ts, "get_user_readonly_client", lambda *a, **k: ro)
    monkeypatch.setattr(ts, "get_user_nado_client", lambda *a, **k: client)
    monkeypatch.setattr(
        ts, "_normalize_net_positions",
        lambda rows: {int(r["product_id"]): r for r in rows},
    )
    monkeypatch.setattr(ts, "get_product_id", lambda *a, **k: 2)
    monkeypatch.setattr(ts, "MIN_TRADE_SIZE_USD", 1.0)
    monkeypatch.setattr(ts, "close_position", fake_close)
    monkeypatch.setattr(ts, "execute_spot_market_order", fake_sell)
    monkeypatch.setattr(ts, "_dn_session_owned_base", lambda sid, net: owned)
    res = ts.close_delta_neutral_legs(
        1, "BTC", network="mainnet", strategy_session_id=session_id,
        pair={"product": "BTC", "spot_product_id": 1, "spot_symbol": "KBTC"},
    )
    return res, closes, sells


def test_stop_closes_only_the_sessions_own_legs(monkeypatch):
    """User holds 3.0 spot and a 2.5 short; the session opened 1.0 of each."""
    ro = _FakeRO(size=3.0, mid=100.0)
    res, closes, sells = _close_legs(
        monkeypatch, owned={1: 1.0, 2: -1.0}, ro=ro, perp_signed=-2.5,
    )
    assert res["success"] is True
    assert closes == [1.0]                 # not the whole 2.5 short
    assert sells == [1.0]                  # not the whole 3.0 balance


def test_stop_closes_nothing_when_attribution_is_unknown(monkeypatch):
    ro = _FakeRO(size=3.0, mid=100.0)
    res, closes, sells = _close_legs(monkeypatch, owned=None, ro=ro, perp_signed=-2.5)
    assert res["success"] is False
    assert "nothing was closed" in res["error"]
    assert closes == [] and sells == []


def test_stop_never_sells_a_users_own_long_perp(monkeypatch):
    """Session shorted 1.0 but the account is net LONG there: a reduce-only
    close would sell the user's own long, so the perp is left alone."""
    ro = _FakeRO(size=1.0, mid=100.0)
    res, closes, sells = _close_legs(
        monkeypatch, owned={1: 1.0, 2: -1.0}, ro=ro, perp_signed=4.0,
    )
    assert closes == []
    assert sells == [1.0]
    assert res["success"] is True and "inside your own long" in res["note"]


def test_a_session_that_bought_nothing_sells_nothing(monkeypatch):
    ro = _FakeRO(size=3.0, mid=100.0)
    res, closes, sells = _close_legs(monkeypatch, owned={}, ro=ro, perp_signed=-2.5)
    assert res["success"] is True
    assert closes == [] and sells == []
    assert ro.size == 3.0


def test_a_partly_filled_perp_close_is_reported_not_hidden(monkeypatch):
    """The sized close is a market order and can partly fill; close_position only
    verifies a FULL close. The verdict is the position itself."""
    ro = _FakeRO(size=1.0, mid=100.0)
    res, closes, sells = _close_legs(
        monkeypatch, owned={1: 1.0, 2: -1.0}, ro=ro, perp_signed=-2.5, fill_frac=0.4,
    )
    assert closes == [1.0]
    assert res["success"] is False
    assert "NOT fully closed" in res["error"]
