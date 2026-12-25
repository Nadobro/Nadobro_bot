"""The owner's SL/TP rule for Delta Neutral (DN-1, DN-2).

A $200 run with SL 5% ends at -$10 and with TP 50% at +$100: the result of BOTH legs over
all cycles, funding and every fee counted, the fee of the closing orders too. The real
cycle, rail and stop over recorded fills; the reads of those fills are proven against
Postgres in tests/services/test_sltp_rule_dn_fills_db.py.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture

PERP, SPOT = 2, 3
T0 = time.time() - 3600


def fill(product_id, side, base, price, fee=0.0, *, at=0.0, digest=None, order_type="match", synced=None):
    from datetime import datetime, timezone

    return {
        "product_id": product_id, "side": side, "size": base, "fill_size": base, "price": price,
        "fill_price": price, "fee": fee, "order_type": order_type, "order_digest": digest,
        "submission_idx": synced, "filled_at": datetime.fromtimestamp(T0 + at, tz=timezone.utc),
    }


def hedge(fees=0.0, price=100.0, at=0.0):
    """$200 per leg, opened at ``price``; ``fees`` is what the run has paid so far."""
    return [fill(SPOT, "long", 200.0 / price, price, fees, at=at), fill(PERP, "short", 200.0 / price, price, at=at)]


@pytest.fixture
def dn(rig, monkeypatch):  # noqa: F811
    pair = {"product": "BTC", "spot_product_id": SPOT, "perp_product_id": PERP, "spot_symbol": "KBTC"}
    p = monkeypatch.setattr
    p("src.nadobro.venue.product_catalog.get_dn_pair", lambda *a, **k: dict(pair))
    p(rig.br, "get_dn_pair", lambda *a, **k: dict(pair))
    monkeypatch.delenv("NADO_SLTP_CLOSE_FEE_BP", raising=False)
    rig.fills, rig.closed, rig.ticks = [], [], 0
    rig.prices = {SPOT: 100.0, PERP: 100.0}

    def _fills(session_id, user_id, network):
        assert (session_id, user_id, network) == (1, UID, NET)
        if rig.fills is None:
            raise RuntimeError("database down")
        return list(rig.fills)

    def _price(product_id, **_k):
        price = rig.prices[product_id]
        if isinstance(price, Exception):
            raise price
        return price if isinstance(price, dict) else {"mid": price}

    async def _engine(*_a, **_k):
        rig.ticks += 1
        return {"success": True, "action": "engine_ticked"}

    def _close(uid, asset, **kwargs):
        rig.closed.append((asset, kwargs.get("strategy_session_id")))
        return {"success": True}

    p(rig.mdb, "get_run_fills_of_both_legs", _fills, raising=False)
    p(rig.venue, "get_market_price", _price, raising=False)
    p(rig.er, "run_engine_cycle", _engine)
    p("src.nadobro.strategy.strategy_lifecycle._record_unseen_fills", lambda *a, **k: True)
    p("src.nadobro.strategy.strategy_lifecycle.close_delta_neutral_legs", _close)

    def start(**settings):
        """What Start leaves behind for a $200 Size: ``notional_usd`` keeps its default."""
        rig.settings = {"fixed_margin_usd": 200.0, "notional_usd": 50.0, "sl_pct": 0.0, "tp_pct": 0.0,
                        "auto_close_on_maintenance": 0, **settings}
        state = rig.run_state("dn", **rig.settings)
        rig.br._fix_run_margin("dn", state)
        rig.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps(state)

    def judge(how="cycle"):
        """One pass; True while the run is still live."""
        state = rig.state()
        rig.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "last_run_ts": 0})
        rig.paused = how == "pause"
        asyncio.run(rig.job(strategy="dn", **({"safety_only": True} if how == "safety" else {})))
        return rig.state()["running"]

    rig.start, rig.judge = start, judge
    return rig


PASSES = pytest.mark.parametrize("how", ["cycle", "safety", "pause"])


# The closing orders cost 4.3bp of the $400 that is open: $0.172.
@PASSES
def test_five_percent_of_a_200_dollar_run_is_ten_dollars(dn, how):
    dn.start(sl_pct=5.0)
    dn.fills = hedge(fees=9.99 - 0.172)
    assert dn.judge(how) and dn.closed == [] and dn.sessions[1]["status"] == "running"
    dn.fills = hedge(fees=10.00 - 0.172)
    assert not dn.judge(how)
    assert dn.closed == [("BTC", 1)], "both legs, once, by the existing close"
    assert dn.sessions[1]["stop_reason"] == "sl_hit"
    assert dn.notes[-1] == "🛑 DELTA NEUTRAL stopped on BTC-PERP (mainnet) — session SL hit (PnL $-10.00 / -5.00% of margin)."
    assert dn.ticks == (2 if how == "cycle" else 0), "a pause or safety pass never trades"


# Spot 160, perp 100: +$120 open, $0.2236 to close the $520 that is open.
@PASSES
def test_fifty_percent_of_a_200_dollar_run_is_a_hundred_dollars(dn, how):
    dn.start(tp_pct=50.0)
    dn.prices[SPOT] = 160.0
    dn.fills = hedge(fees=120 - 0.2236 - 99.99)
    assert dn.judge(how) and dn.closed == []
    dn.fills = hedge(fees=120 - 0.2236 - 100.00)
    assert not dn.judge(how)
    assert dn.closed == [("BTC", 1)] and dn.sessions[1]["stop_reason"] == "tp_hit"
    assert dn.notes[-1] == "✅ DELTA NEUTRAL target reached on BTC-PERP (mainnet) — session TP hit (PnL $100.00 / 50.00% of margin)."


def test_a_raised_and_a_lowered_stop_are_followed_live(dn):
    dn.start(sl_pct=5.0)
    dn.settings["sl_pct"] = 10.0
    dn.fills = hedge(fees=15.0)
    assert dn.judge() and dn.judge("safety")
    dn.settings["sl_pct"] = 5.0
    assert not dn.judge("safety")
    assert dn.sessions[1]["stop_reason"] == "sl_hit"


def test_an_edited_size_is_for_the_next_start(dn):
    dn.start(sl_pct=5.0)
    dn.settings["fixed_margin_usd"] = 1000.0
    dn.fills = hedge(fees=10.0)
    assert not dn.judge()


@pytest.mark.parametrize("price", [50.0, 105.0, 200.0])
def test_a_hedge_is_flat_whatever_the_price_does(dn, price):
    dn.start(sl_pct=1.0, tp_pct=1.0)
    dn.prices = {SPOT: price, PERP: price}
    dn.fills = hedge(fees=0.17)
    assert dn.judge() and dn.judge("safety")
    assert dn.state()["dn_result"] == {"session_pnl": 0.0, "fees": 0.17, "volume": 400.0}


def test_without_a_limit_nothing_stops_it_and_a_safety_pass_reads_nothing(dn):
    dn.start()
    dn.fills = hedge(fees=300.0)
    assert dn.judge() and dn.judge("pause")
    dn.fills = None
    dn.prices = {}
    assert dn.judge("safety") and dn.closed == []


def test_every_cycle_of_the_run_counts(dn):
    """Two closed cycles at -$4 each and one open at -$2 are the run's -$10. Nothing here
    comes from the controller, so one that was rebuilt in between loses none of it."""
    dn.start(sl_pct=5.0)
    done = []
    for n in range(2):
        done += hedge(fees=1.0, at=60 * n)
        done += [fill(SPOT, "short", 2.0, 99.0, 1.0, at=60 * n + 30), fill(PERP, "long", 2.0, 100.0, at=60 * n + 30)]
    dn.fills = done + hedge(fees=1.99 - 0.172, at=300)
    assert dn.judge()
    dn.fills = done + hedge(fees=2.00 - 0.172, at=300)
    assert not dn.judge()


def test_funding_paid_costs_and_funding_received_earns(dn):
    dn.start(sl_pct=5.0)
    dn.fills = hedge(fees=8.0)
    dn.sessions[1]["total_funding_paid"] = -1.0          # stored paid-positive: received $1
    assert dn.judge()
    dn.sessions[1]["total_funding_paid"] = 1.9
    assert not dn.judge()


@pytest.mark.parametrize("broken", [
    {"prices": {SPOT: 100.0, PERP: RuntimeError("throttled")}},
    {"prices": {SPOT: {"mid": 0, "bid": 0, "ask": 0}, PERP: 100.0}},
    {"prices": {SPOT: {"mid": 50.0, "bid": 100.0, "ask": 0.0}, PERP: 100.0}},
    {"prices": {SPOT: {"mid": 160.0, "bid": 159.9, "ask": 160.1, "stale": True}, PERP: 100.0}},
    {"fills": None},
    {"fills": hedge(fees=50.0) + [fill(0, "short", 1.0, 100.0)]},
    {"fills": hedge(fees=50.0) + [fill(PERP, "short", 1.0, 0.0)]},
])
@PASSES
def test_an_unreadable_leg_is_neither_a_loss_nor_a_profit(dn, broken, how):
    dn.start(sl_pct=5.0, tp_pct=5.0)
    dn.fills = hedge(fees=50.0)
    vars(dn).update(broken)
    before = dn.prices
    assert dn.judge(how) and dn.closed == [] and "dn_result" not in dn.state()
    dn.fills, dn.prices = hedge(fees=50.0), {SPOT: 100.0, PERP: 100.0}
    assert before is not dn.prices and not dn.judge(how), "judged again as soon as it can be read"


def test_a_failed_close_is_reported(dn, monkeypatch):
    monkeypatch.setattr("src.nadobro.strategy.strategy_lifecycle.close_delta_neutral_legs",
                        lambda *a, **k: {"success": False, "error": "spot leg still open"})
    dn.start(sl_pct=5.0)
    dn.fills = hedge(fees=20.0)
    dn.judge()
    assert "session SL triggered" in dn.notes[0] and "spot leg still open" in dn.notes[0]


def test_the_snapshot_shows_the_same_two_leg_result(dn):
    dn.start()
    dn.mp.setattr(dn.mdb, "get_session_live_metrics", lambda *a, **k: {"realized_pnl": -99.0, "fees": 1.0})
    dn.mp.setattr(dn.mdb, "get_session_turnover", lambda *a, **k: {"volume": 400.0, "fills": 2})
    dn.mp.setattr(dn.mdb, "count_open_orders_for_product", lambda *a, **k: 0)
    dn.prices = {SPOT: 105.0, PERP: 105.0}
    dn.fills = hedge(fees=0.5)
    snap = dn.real_snapshot(UID, NET, dn.sessions[1], state=dn.state(), client=dn.venue)
    assert snap["session_pnl"] == 0.0 and snap["session_pnl_net"] == -0.5 and snap["margin"] == 200.0
    assert snap["session_pnl_pct_net"] == -0.25 and snap["result_unknown"] is False
    dn.fills = None
    snap = dn.real_snapshot(UID, NET, dn.sessions[1], state=dn.state(), client=dn.venue)
    assert snap["result_unknown"] is True and snap["session_pnl"] == 0.0


def test_the_snapshot_never_falls_back_to_one_leg(dn):
    """With the pair unresolved the snapshot showed the short alone."""
    dn.start()
    dn.mp.setattr(dn.mdb, "get_session_live_metrics", lambda *a, **k: {"realized_pnl": -99.0, "fees": 1.0})
    dn.mp.setattr(dn.mdb, "get_session_turnover", lambda *a, **k: {"volume": 400.0, "fills": 2})
    dn.mp.setattr(dn.mdb, "count_open_orders_for_product", lambda *a, **k: 0)
    dn.mp.setattr("src.nadobro.venue.product_catalog.get_dn_pair", lambda *a, **k: {})
    dn.fills = hedge(fees=0.5)
    snap = dn.real_snapshot(UID, NET, dn.sessions[1], state=dn.state(), client=dn.venue)
    assert snap["result_unknown"] is True and snap["session_pnl"] == 0.0


def test_the_size_of_the_run_is_the_size_the_user_typed():
    """DN-2: $200 per leg was measured against the untouched $50 default."""
    from src.nadobro.strategy.strategy_registry import session_margin_usd
    from src.nadobro.trading.live_session import _resolve_margin

    conf = {"strategy": "dn", "fixed_margin_usd": 200.0, "notional_usd": 50.0, "cycle_notional_usd": 75.0}
    assert _resolve_margin(conf, None) == session_margin_usd(conf) == 200.0
    settings = {k: v for k, v in conf.items() if k != "strategy"}
    assert session_margin_usd(settings, "dn") == 200.0 and session_margin_usd(settings) == 50.0
    assert _resolve_margin({**conf, "run_margin_usd": 100.0}, None) == 100.0


def test_the_fast_poll_takes_a_hedge_only_when_a_limit_is_set(rig, monkeypatch):  # noqa: F811
    from src.nadobro.runtime import scheduler

    queued = []

    async def _enqueue(payload, **_k):
        queued.append(payload["strategy"])
        return True

    monkeypatch.setattr("src.nadobro.trading.execution_queue.enqueue_strategy", _enqueue)
    monkeypatch.setattr(scheduler, "_sltp_safety_poll_armed", lambda: True)
    for limits, expected in (({"sl_pct": 0.0, "tp_pct": 0.0}, []), ({"sl_pct": 5.0, "tp_pct": 0.0}, ["dn"]),
                             ({"sl_pct": 0.0, "tp_pct": 50.0}, ["dn"])):
        row = {"key": f"strategy_bot:{UID}:{NET}", "value": json.dumps({"running": True, "strategy": "dn", **limits})}
        monkeypatch.setattr("src.nadobro.db.query_all", lambda *a, _row=row, **k: [_row])
        queued.clear()
        asyncio.run(scheduler.tick_sltp_safety())
        assert queued == expected, limits


# -- a stop smaller than the run's own fees ---------------------------------------------
@pytest.mark.parametrize("sl, starts", [(0.1, False), (0.17, False), (0.3, True), (0.0, True)])
def test_a_stop_its_own_fees_would_trip_is_refused_at_start(dn, sl, starts):
    """Both legs in and out are 4 x $200 at 4.3bp: $0.34, or 0.17% of the $200."""
    dn.settings = {"fixed_margin_usd": 200.0, "notional_usd": 50.0, "sl_pct": sl, "tp_pct": 0.0}
    dn.mp.setattr("src.nadobro.trading.copy_service.copied_products", lambda *_a: set())
    ok, msg = dn.br.start_user_bot(UID, "dn", "BTC", leverage=1, slippage_pct=1.0)
    assert ok is starts, msg
    if not starts:
        assert msg.startswith(f"Your stop-loss of {sl:g}% of margin is $") and "first $400 order" in msg
        assert "about $0.34" in msg and "Set the stop-loss above 0.3%" in msg
        assert dn.sessions == {} and f"strategy_bot:{UID}:{NET}" not in dn.kv
