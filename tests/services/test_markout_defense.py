"""Turning the mark-out ledger into a widening decision.

Three properties, in order of how much they cost if wrong:

* **widen only** — a mark-out series is evidence of harm, never evidence that
  quoting tighter is safe;
* **never block a tick** — the controller asks every 3-8s; the answer comes
  from a TTL cache and the query runs on the DB pool;
* **no evidence, no change** — below the sample floor the factor is 1.0.
"""
import asyncio
import threading

import pytest

from src.nadobro.quant import markout as mk
from src.nadobro.trading import markout_defense as md


@pytest.fixture(autouse=True)
def _clean():
    md.reset_state()
    yield
    md.reset_state()


def _sample(net_bp, horizon=60.0):
    return mk.MarkoutSample(
        horizon_nominal_s=horizon, horizon_actual_s=horizon, ref_price=100.0,
        markout_bp=net_bp + 5.0, net_markout_bp=net_bp, ref_source=mk.REF_CANDLE_1M,
    )


def _factor(user_id=1, product="BTC-PERP", **kw):
    """What a tick reads once the refresh behind the first read has run."""
    async def _read():
        await md.widen_factor(user_id, "mainnet", product, **kw)
        while md._inflight:
            await asyncio.sleep(0)
        return await md.widen_factor(user_id, "mainnet", product, **kw)
    return asyncio.run(_read())


# --- the decision -----------------------------------------------------------

def test_no_history_means_no_change(monkeypatch):
    monkeypatch.setattr(md, "_load_samples", lambda *a, **k: [])
    assert _factor(half_spread_bp=10.0) == 1.0


def test_too_few_samples_means_no_change(monkeypatch):
    monkeypatch.setattr(md, "_load_samples", lambda *a, **k: [_sample(-20.0)] * 5)
    assert _factor(half_spread_bp=10.0) == 1.0


def test_persistent_negative_markout_widens(monkeypatch):
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(-5.0)] * (md.MIN_SAMPLES + 10))
    factor = _factor(half_spread_bp=10.0)
    assert factor > 1.0
    # Covers the measured shortfall and no more: (10 + 5) / 10.
    assert factor == pytest.approx(1.5)


def test_profitable_fills_never_tighten(monkeypatch):
    # THE property. The fills that would have hurt at a tighter quote are, by
    # construction, absent from a sample that looks healthy.
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(40.0)] * (md.MIN_SAMPLES + 10))
    assert _factor(half_spread_bp=10.0) == 1.0


def test_the_widening_is_capped(monkeypatch):
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(-10_000.0)] * (md.MIN_SAMPLES + 10))
    assert _factor(half_spread_bp=10.0) == pytest.approx(md.MAX_FACTOR)


# --- caching ----------------------------------------------------------------

def test_the_answer_is_cached_so_a_tick_never_waits_on_the_database(monkeypatch):
    calls = []

    def _fake(*a, **k):
        calls.append(1)
        return [_sample(-5.0)] * (md.MIN_SAMPLES + 10)

    monkeypatch.setattr(md, "_load_samples", _fake)
    first = _factor(half_spread_bp=10.0)
    for _ in range(20):
        assert _factor(half_spread_bp=10.0) == first
    assert len(calls) == 1


def test_an_expired_entry_refreshes(monkeypatch):
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(-5.0)] * (md.MIN_SAMPLES + 10))
    _factor(half_spread_bp=10.0)
    monkeypatch.setattr(md, "_TTL_S", -1.0)
    monkeypatch.setattr(md, "_load_samples", lambda *a, **k: [])
    assert _factor(half_spread_bp=10.0) == 1.0


def test_a_failing_query_keeps_quoting_at_the_last_known_factor(monkeypatch):
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(-5.0)] * (md.MIN_SAMPLES + 10))
    good = _factor(half_spread_bp=10.0)
    assert good > 1.0
    monkeypatch.setattr(md, "_TTL_S", -1.0)

    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(md, "_compute", _boom)
    assert _factor(half_spread_bp=10.0) == pytest.approx(good)


def test_a_failing_query_with_no_history_is_neutral(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(md, "_compute", _boom)
    assert _factor(half_spread_bp=10.0) == 1.0


def test_the_cached_factor_is_readable_without_touching_the_database(monkeypatch):
    assert md.cached_factor(1, "mainnet", "BTC-PERP") is None
    monkeypatch.setattr(md, "_load_samples",
                        lambda *a, **k: [_sample(-5.0)] * (md.MIN_SAMPLES + 10))
    _factor(half_spread_bp=10.0)
    assert md.cached_factor(1, "mainnet", "BTC-PERP") == pytest.approx(1.5)


def test_products_are_cached_independently(monkeypatch):
    monkeypatch.setattr(md, "_load_samples",
                        lambda uid, net, prod, *a, **k:
                        [_sample(-5.0)] * (md.MIN_SAMPLES + 10) if prod == "BTC-PERP" else [])
    assert _factor(product="BTC-PERP", half_spread_bp=10.0) > 1.0
    assert _factor(product="ETH-PERP", half_spread_bp=10.0) == 1.0


def test_the_cache_is_bounded_so_a_long_lived_process_does_not_leak(monkeypatch):
    # Keyed per (user, network, product) in a process that runs for weeks.
    monkeypatch.setattr(md, "_CACHE_MAX", 10)
    monkeypatch.setattr(md, "_load_samples", lambda *a, **k: [])
    for uid in range(40):
        _factor(user_id=uid, half_spread_bp=10.0)
    assert len(md._cache) <= 10


# --- a read never waits (midhlsignalpath-levels-fetch-blocks-tick) -----------

def test_a_slow_query_never_holds_the_tick(monkeypatch):
    go = threading.Event()

    def _slow(*a, **k):
        go.wait(5)
        return [_sample(-5.0)] * (md.MIN_SAMPLES + 10)

    monkeypatch.setattr(md, "_load_samples", _slow)

    async def _tick():
        first = await asyncio.wait_for(
            md.widen_factor(1, "mainnet", "BTC-PERP", half_spread_bp=10.0), 1.0)
        go.set()
        while md._inflight:
            await asyncio.sleep(0.01)
        return first, await md.widen_factor(1, "mainnet", "BTC-PERP", half_spread_bp=10.0)

    assert asyncio.run(_tick()) == (1.0, pytest.approx(1.5))


# --- the rows it reads (midhlsignalpath-markout-defense-dead) ----------------

def _rows(n, *, buys=0.5, venue_basis=0.0, half=5.0, drift=0.0, fee=2.0):
    """Fills resting ``half`` bp from Nado's price, which sits ``venue_basis`` bp above
    the reference; the reference then moves ``drift`` bp against every fill."""
    out = []
    for i in range(n):
        buy = i < n * buys
        basis = venue_basis + (-half if buy else half)
        gross = (-basis if buy else basis) - drift
        out.append({"horizon_nominal_s": 60.0, "horizon_actual_s": 60.0, "ref_price": 100.0,
                    "side": "BUY" if buy else "SELL", "markout_bp": gross,
                    "net_markout_bp": gross - fee, "ref_source": "x", "basis_bp": basis})
    return out


@pytest.fixture
def ledger(monkeypatch):
    seen = {}

    def _use(rows):
        def _query(sql, params):
            seen["sql"], seen["product"] = " ".join(sql.split()), params[2]
            return rows
        monkeypatch.setattr("src.nadobro.db.query_all", _query, raising=False)
        return seen
    return _use


@pytest.mark.parametrize("buys,venue_basis", [(0.6, 8.0), (0.4, -8.0), (0.2, 15.0)])
def test_a_steady_venue_basis_is_not_toxicity(ledger, buys, venue_basis):
    ledger(_rows(100, buys=buys, venue_basis=venue_basis))
    assert _factor(half_spread_bp=5.0) == 1.0


def test_adverse_drift_still_widens_under_a_venue_basis(ledger):
    ledger(_rows(100, buys=0.6, venue_basis=8.0, drift=6.0))
    # 5 earned - 6 lost - 2 fee = -3 bp on a 5 bp half-spread.
    assert _factor(half_spread_bp=5.0) == pytest.approx(1.6)


def test_only_mids_own_fills_are_read_under_the_name_they_are_stored(ledger, monkeypatch):
    monkeypatch.setattr("src.nadobro.config.get_product_name",
                        lambda pid, network=None, client=None: f"BTC-PERP@{pid}")
    seen = ledger([])
    _factor(product="BTC", product_id=2, half_spread_bp=5.0)
    assert seen["product"] == "BTC-PERP@2"
    assert "strategy = 'mid'" in seen["sql"]
