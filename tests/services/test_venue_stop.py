"""Decision-logic coverage for the venue-side reduce-only stop lifecycle
(``strategy/venue_stop.py``). Audit: VENUE-STOP.

Exercises place / refresh / cancel / idempotency / churn / orphan-reconcile
against a mock client — the SDK placement + reduce-only encoding live in
``NadoClient.place_reduce_only_stop`` and are validated on testnet (the live
trigger-service payloads can't be faithfully simulated here). The feature is OFF
by default.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy.venue_stop import (
    cancel_session_venue_stop,
    reconcile_venue_stops,
    sync_session_venue_stop,
)


class _MockClient:
    network = "mainnet"

    def __init__(self, place_ok: bool = True, digest: str = "0xdead", trigger_rows=None) -> None:
        self.placed: list[dict] = []
        self.cancelled: list[dict] = []
        self.listed: list[dict] = []
        self._place_ok = place_ok
        self._digest = digest
        self._rows = trigger_rows or []

    async def place_reduce_only_stop(self, **kw):
        self.placed.append(kw)
        if self._place_ok:
            return {"success": True, "response": {"digest": self._digest}}
        return {"success": False, "error": "boom"}

    async def cancel_trigger_orders(self, *, product_id, digests):
        self.cancelled.append({"product_id": product_id, "digests": list(digests)})
        return {"success": True}

    async def get_trigger_orders(self, *, product_ids=None, **kw):
        self.listed.append({"product_ids": product_ids})
        return list(self._rows)


def _row(digest, requirement="mid_price_below", status="waiting_price"):
    """A row exactly as ``get_trigger_orders`` returns it. The SDK model has no field
    for the appendix, so nothing in it says reduce-only (checked against the SDK)."""
    return {"status": status, "placed_at": 1, "updated_at": 1, "order": {
        "product_id": 2, "digest": digest, "signature": "0x0",
        "order": {"sender": "0x1", "priceX18": "1", "amount": "-1", "expiration": "1", "nonce": "1"},
        "trigger": {"price_trigger": {"price_requirement": {requirement: "1"}}}}}


class _Registry:
    """The order_intents tags, keyed like the table."""

    def __init__(self):
        self.tags: dict[str, dict] = {}
        self.broken = False

    def link(self, digest, network, **kw):
        if self.broken:
            return False
        self.tags[digest.lower()] = dict(kw, network=network)
        return True

    def rail_stops(self, network, digests):
        if self.broken:
            raise RuntimeError("db down")
        return {d for d in digests if self.tags.get(d, {}).get("network") == network
                and self.tags[d].get("reduce_only") and self.tags[d].get("source") == "strategy"}


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    from src.nadobro.core import async_utils
    from src.nadobro.strategy import venue_stop
    from src.nadobro.trading import order_intents

    async def inline(fn, *a, **k):
        return fn(*a, **k)
    reg = _Registry()
    monkeypatch.setattr(async_utils, "run_blocking_db", inline)
    monkeypatch.setattr(order_intents, "link_digest_intent", reg.link)
    monkeypatch.setattr(venue_stop, "_load_rail_stops", reg.rail_stops, raising=False)
    return reg


def _snap(side="long", size=1.0, entry=100.0, lev=10.0, pid=2, has_pos=True,
          margin=None, **extra):
    return {
        "product_id": pid, "has_position": has_pos, "position_size": size,
        "position_side": side, "entry_price": entry, "leverage": lev,
        "margin": entry * size / lev if margin is None else margin, "position_value": entry * size, **extra,
    }


def _run(coro):
    return asyncio.run(coro)


def test_disabled_by_default_is_a_noop(monkeypatch):
    monkeypatch.delenv("NADO_VENUE_STOP_ENABLED", raising=False)
    c = _MockClient()
    changed = _run(sync_session_venue_stop(c, _snap(), 10.0, {}))
    assert changed is False and not c.placed and not c.listed


def test_places_reduce_only_stop_below_entry_for_a_long(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    changed = _run(sync_session_venue_stop(c, _snap("long", 1.0, 100.0, 10.0), 10.0, state, now=1000.0))
    assert changed is True and len(c.placed) == 1
    kw = c.placed[0]
    assert kw["position_is_long"] is True
    assert kw["stop_price"] == pytest.approx(99.043)   # 10% / 10x = 1% below entry, less the closing fee
    assert kw["close_size"] == pytest.approx(1.0)
    assert state["_venue_stop"]["digests"] == ["0xdead"]
    assert state["_venue_stop"]["placed_ts"] == 1000.0


def test_prices_off_the_runs_margin_when_venue_leverage_is_zero(monkeypatch):
    # VENUE-STOP-REENTRY: priced against the SAME margin the software rail measures,
    # even when the venue-reported leverage is 0.
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    snap = dict(_snap("long", 1.0, 100.0, margin=10.0), leverage=0.0)
    _run(sync_session_venue_stop(c, snap, 10.0, {}, now=1.0))
    assert c.placed[0]["stop_price"] == pytest.approx(99.043)


@pytest.mark.parametrize("settled, stop", [
    # $200 at 10x, long from 100000, SL 5%. The run may lose $10, the closing fee is $0.86.
    (0.0, 99543.0),        # nothing banked: $9.14 to lose
    (28.0, 98143.0),       # +$30 realized, $2 fees: $37.14 to lose, not the same $9.14
    (-6.0, 99843.0),       # $6 already lost: only $3.14 left
])
def test_the_stop_order_ends_the_run_at_its_own_result(monkeypatch, settled, stop):
    """GM-8: priced on the bare percentage it closed a run that was up $18."""
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    snap = _snap("long", 0.02, 100000.0, margin=200.0, session_pnl_net=settled + 1.5, unrealized_pnl=1.5)
    _run(sync_session_venue_stop(c, snap, 5.0, {}, now=1.0))
    assert c.placed[0]["stop_price"] == pytest.approx(stop)


def test_no_stop_order_when_the_run_has_nothing_left_to_lose(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    _run(sync_session_venue_stop(c, _snap(size=0.02, entry=100000.0, margin=200.0, session_pnl_net=-10.0), 5.0, {}))
    assert c.placed == []


def test_a_high_leverage_stop_follows_a_small_change(monkeypatch):
    """0.1% of the price is 5% of the margin at 50x: that is not 'the same stop'."""
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c, state = _MockClient(), {}
    for now, settled in ((1.0, 0.0), (100.0, 2.0)):
        snap = _snap("long", 0.1, 100000.0, margin=200.0, session_pnl_net=settled, unrealized_pnl=0.0)
        _run(sync_session_venue_stop(c, snap, 5.0, state, now=now))
    assert [round(p["stop_price"]) for p in c.placed] == [99943, 99923]


def test_places_above_entry_for_a_short(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    _run(sync_session_venue_stop(c, _snap("short", 2.0, 100.0, 10.0), 10.0, {}, now=1.0))
    kw = c.placed[0]
    assert kw["position_is_long"] is False
    assert kw["stop_price"] == pytest.approx(100.957)  # 1% above entry, less the closing fee


def test_idempotent_when_position_unchanged(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
    changed = _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=2.0))
    assert changed is False and len(c.placed) == 1     # no second placement


def test_size_increase_always_reprices_immediately(monkeypatch):
    # A growing position must re-cover NOW (never under-cover), even inside the
    # min-reprice window.
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    monkeypatch.setenv("NADO_VENUE_STOP_MIN_REPRICE_SECONDS", "60")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(size=1.0), 10.0, state, now=1000.0))
    _run(sync_session_venue_stop(c, _snap(size=2.0), 10.0, state, now=1001.0))  # +1s, inside window
    assert len(c.placed) == 2 and len(c.cancelled) == 1   # repriced despite the window


def test_min_reprice_interval_defers_a_non_urgent_refresh(monkeypatch):
    # A small price drift (position shrank / entry nudged) within the window is
    # deferred — over-coverage is safe because reduce_only clamps to live size.
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    monkeypatch.setenv("NADO_VENUE_STOP_MIN_REPRICE_SECONDS", "60")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(entry=100.0), 10.0, state, now=1000.0))
    # entry moved enough to change the stop price, position SHRANK slightly, 1s later.
    changed = _run(sync_session_venue_stop(c, _snap(entry=100.5, size=0.9), 10.0, state, now=1001.0))
    assert changed is False and len(c.placed) == 1        # deferred within the window
    # ...but after the interval elapses it reprices.
    _run(sync_session_venue_stop(c, _snap(entry=100.5, size=0.9), 10.0, state, now=1100.0))
    assert len(c.placed) == 2


def test_side_flip_always_reprices_immediately(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    monkeypatch.setenv("NADO_VENUE_STOP_MIN_REPRICE_SECONDS", "60")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap("long"), 10.0, state, now=1000.0))
    _run(sync_session_venue_stop(c, _snap("short"), 10.0, state, now=1001.0))  # flip inside window
    assert len(c.placed) == 2 and c.placed[1]["position_is_long"] is False


def test_cancels_and_forgets_when_flat(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
    changed = _run(sync_session_venue_stop(c, _snap(has_pos=False, size=0.0), 10.0, state, now=2.0))
    assert changed is True and len(c.cancelled) == 1 and "_venue_stop" not in state


def test_explicit_cancel_also_reconciles_by_product(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
    changed = _run(cancel_session_venue_stop(c, state))
    assert changed is True and "_venue_stop" not in state
    assert len(c.cancelled) == 1                          # tracked digest cancelled
    assert c.listed                                       # reconcile-by-product listed too


def test_the_next_run_sweeps_the_stop_the_last_one_left(monkeypatch, registry):
    """Handover (d): the sweep looked for a top-level ``digest`` and ``reduce_only``. The
    venue's rows have neither, so it never cancelled one. What is ours is now known from
    the tag written at placement; the user's own TP/SL triggers carry none."""
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient(digest="0xOLD")
    _run(sync_session_venue_stop(c, _snap(), 10.0, {"strategy_session_id": 7}, now=1.0))
    assert registry.tags["0xold"] == {
        "network": "mainnet", "source": "strategy", "strategy_session_id": 7,
        "product_id": 2, "reduce_only": True}
    c._rows = [_row("0xOLD"), _row("0xmanual"), _row("0xgone", status="cancelled")]
    c._digest = "0xnew"
    state = {"strategy_session_id": 8}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=2.0))
    assert [d.lower() for row in c.cancelled for d in row["digests"]] == ["0xold"]
    assert state["_venue_stop"]["digests"] == ["0xnew"] and state["_venue_stop_reconciled"] is True


def test_the_sweep_leaves_the_engines_and_the_kept_stop(monkeypatch, registry):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    registry.link("0xrung", "mainnet", source="strategy", strategy_session_id=8)
    for d in ("0xkeep", "0xorphan"):
        registry.link(d, "mainnet", source="strategy", strategy_session_id=7, reduce_only=True)
    registry.link("0xother", "testnet", source="strategy", strategy_session_id=7, reduce_only=True)
    c = _MockClient(trigger_rows=[_row(d) for d in ("0xrung", "0xkeep", "0xorphan", "0xother")])
    assert _run(reconcile_venue_stops(c, 2, keep_digests=["0xKEEP"])) == 1
    assert c.cancelled == [{"product_id": 2, "digests": ["0xorphan"]}]


def test_an_unreadable_registry_sweeps_nothing_and_is_not_done(monkeypatch, registry):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    registry.broken = True
    c = _MockClient(trigger_rows=[_row("0xorphan")])
    assert _run(reconcile_venue_stops(c, 2)) is None and c.cancelled == []


def test_a_stop_is_tagged_whatever_the_reply_carried(monkeypatch, registry):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    c.place_reduce_only_stop = AsyncMock(side_effect=[
        {"success": True, "response": {}, "local_digest": "0xlocal"},
        {"success": False, "outcome_unknown": True, "digest": "0xmaybe"}])
    for want in ("0xlocal", "0xmaybe"):
        state = {"strategy_session_id": 7}
        _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
        assert state["_venue_stop"]["digests"] == [want] and want in registry.tags


def test_place_failure_clears_tracker_so_next_poll_retries(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(size=1.0), 10.0, state, now=1.0))
    c._place_ok = False
    _run(sync_session_venue_stop(c, _snap(size=3.0), 10.0, state, now=2.0))
    assert "_venue_stop" not in state                    # dropped -> next poll retries


def test_disarmed_sl_cancels_any_existing_stop(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
    changed = _run(sync_session_venue_stop(c, _snap(), 0.0, state, now=2.0))   # SL disarmed
    assert changed is True and len(c.cancelled) == 1 and "_venue_stop" not in state


def test_orphan_sweep_runs_once_per_session_on_first_manage(monkeypatch):
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient()
    state: dict = {}
    _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1.0))
    assert state.get("_venue_stop_reconciled") is True
    assert len(c.listed) == 1                             # reconciled on first manage
    _run(sync_session_venue_stop(c, _snap(size=2.0), 10.0, state, now=2.0))
    assert len(c.listed) == 1                             # not re-listed on later syncs


def test_stop_with_a_lost_reply_is_cancelled_before_the_next_one(monkeypatch):
    """unknownoutcomesiblings-04: a timed-out stop may be live. Forgetting its digest
    left it resting while the next poll armed another one beside it."""
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    c = _MockClient(digest="0xsecond")
    confirmed = c.place_reduce_only_stop

    async def lost_reply(**kw):
        c.placed.append(kw)
        return {"success": False, "outcome_unknown": True, "digest": "0xmaybe", "error": "timed out"}

    state: dict = {}
    c.place_reduce_only_stop = lost_reply
    assert asyncio.run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1000.0)) is True
    c.place_reduce_only_stop = confirmed
    asyncio.run(sync_session_venue_stop(c, _snap(), 10.0, state, now=1001.0))
    assert [d for row in c.cancelled for d in row["digests"]] == ["0xmaybe"]
    assert len(c.placed) == 2, "an unconfirmed stop is not relied on: a fresh one is armed"
    assert state["_venue_stop"]["digests"] == ["0xsecond"]


# ── unknown is never "flat", "gone" or "cancelled" ─────────────────────────


class _DeniedClient(_MockClient):
    """Real denial shapes: a budget-denied cancel is a result, a denied list is None."""

    deny_cancel = deny_list = True

    async def cancel_trigger_orders(self, *, product_id, digests):
        if self.deny_cancel:
            return {"success": False, "error": "Rate limited", "rate_limited": True}
        return await super().cancel_trigger_orders(product_id=product_id, digests=digests)

    async def get_trigger_orders(self, *, product_ids=None, **kw):
        if self.deny_list:
            return None
        return await super().get_trigger_orders(product_ids=product_ids)


def _armed(client, monkeypatch) -> dict:
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "1")
    state: dict = {}
    _run(sync_session_venue_stop(client, _snap(), 10.0, state, now=1.0))
    assert state["_venue_stop"]["digests"] == ["0xdead"]
    return state


@pytest.mark.parametrize("flag", [{"position_unknown": True}, {"position_known": False}])
def test_an_unread_position_keeps_the_stop_armed(monkeypatch, flag):
    """unknownoutcomesiblings-13: the flat-looking snapshot of a failed read."""
    c = _MockClient()
    state = _armed(c, monkeypatch)
    changed = _run(sync_session_venue_stop(
        c, dict(_snap(has_pos=False, size=0.0), **flag), 10.0, state, now=2.0))
    assert changed is False and c.cancelled == [] and "_venue_stop" in state


def test_a_denied_cancel_keeps_the_tracker_and_the_next_poll_retries(monkeypatch):
    """unknownoutcomesiblings-14: flat, but the venue never cancelled the stop."""
    c = _DeniedClient()
    state = _armed(c, monkeypatch)
    flat = _snap(has_pos=False, size=0.0)
    _run(sync_session_venue_stop(c, flat, 10.0, state, now=2.0))
    assert "_venue_stop" in state, "an armed stop was forgotten"
    c.deny_cancel = False
    _run(sync_session_venue_stop(c, flat, 10.0, state, now=3.0))
    assert "_venue_stop" not in state and c.cancelled[-1]["digests"] == ["0xdead"]


def test_a_denied_cancel_never_stacks_a_second_stop(monkeypatch):
    c = _DeniedClient()
    state = _armed(c, monkeypatch)
    _run(sync_session_venue_stop(c, _snap(size=3.0), 10.0, state, now=2.0))
    assert len(c.placed) == 1 and state["_venue_stop"]["digests"] == ["0xdead"]
    c.deny_cancel = False
    _run(sync_session_venue_stop(c, _snap(size=3.0), 10.0, state, now=3.0))
    assert len(c.placed) == 2 and state["_venue_stop"]["size"] == 3.0


def test_a_stop_that_already_fired_does_not_block_forever(monkeypatch):
    """The venue rejects the cancel, but a readable list no longer holds it."""
    c = _DeniedClient()
    state = _armed(c, monkeypatch)
    c.deny_list = False
    assert _run(cancel_session_venue_stop(c, state)) is True and "_venue_stop" not in state

    state = _armed(c, monkeypatch)
    c._rows = [{"order": {"digest": "0xDEAD"}, "status": "waiting_price"}]
    assert _run(cancel_session_venue_stop(c, state)) is False and "_venue_stop" in state


def test_session_end_reports_an_unconfirmed_cancel(monkeypatch):
    c = _DeniedClient()
    state = _armed(c, monkeypatch)
    assert _run(cancel_session_venue_stop(c, state)) is False
    assert state["_venue_stop"]["digests"] == ["0xdead"]
    # Switched off by an operator meanwhile: an armed stop is still ours to cancel.
    monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "0")
    c.deny_cancel = False
    assert _run(cancel_session_venue_stop(c, state)) is True and c.cancelled[-1]["digests"] == ["0xdead"]


def test_an_unread_list_is_swept_again_next_time(monkeypatch, registry):
    c = _DeniedClient()
    state = _armed(c, monkeypatch)
    assert _run(reconcile_venue_stops(c, 2)) is None
    assert not state.get("_venue_stop_reconciled")
    c.deny_list = c.deny_cancel = False
    c._rows = [_row("0xorphan")]
    registry.link("0xorphan", "mainnet", source="strategy", strategy_session_id=1, reduce_only=True)
    assert _run(sync_session_venue_stop(c, _snap(), 10.0, state, now=2.0)) is True, "the sweep must be persisted"
    assert c.cancelled[-1]["digests"] == ["0xorphan"] and state["_venue_stop_reconciled"] is True
