"""Desk handler: preview card rendering + confirm-flow gating.

The money-relevant contracts pinned here:
- the preview card always states SPOT/PERP, the trigger, and that nothing
  executes before confirm;
- confirm is gated on ownership, DRAFT status, the 10-minute preview TTL,
  and the daily plan cap — and arms via the guarded store transition;
- discard only ever deletes drafts.
"""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import desk_handler
from src.nadobro.trading.desk_plans import (
    EntryTrigger,
    ExecutionPlan,
    ExitPlan,
    ST_DRAFT,
    ST_RUNNING,
)


def make_plan(**kw) -> ExecutionPlan:
    base = dict(algo="twap", market="spot", product="QQQX", side="buy",
                size_quote=500.0, duration_minutes=240, interval_seconds=30)
    base.update(kw)
    return ExecutionPlan(**base)


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------

def test_preview_card_states_market_trigger_and_consent():
    plan = make_plan(entry_trigger=EntryTrigger(kind="price_below", price=580.0, pct=-2.0))
    text = desk_handler.render_preview_card(plan, mid=600.0, balance_note="✅ ok")
    assert "SPOT" in text
    assert "QQQX" in text
    assert "TWAP over 240" in text
    assert "falls to $580" in text
    assert "Nothing executes until you confirm." in text
    assert "✅ ok" in text


def test_preview_card_perp_shows_long_and_leverage():
    plan = make_plan(market="perp", product="BTC", algo="market", side="buy",
                     size_base=0.1, size_quote=None, leverage=5,
                     exits=ExitPlan(tp_pct=5, sl_pct=3))
    text = desk_handler.render_preview_card(plan, mid=50000.0, balance_note="")
    assert "PERP" in text and "LONG" in text
    assert "Leverage: 5x" in text
    assert "TP +5%" in text and "SL -3%" in text
    assert "vs actual avg entry" in text


def test_desk_view_lists_progress():
    plan = make_plan()
    active = [{"plan": plan, "status": "running",
               "state": {"filled_quote": "250", "target_quote": "500"}}]
    text = desk_handler.render_desk_view(active, [])
    assert "50% filled" in text


# ---------------------------------------------------------------------------
# confirm gating
# ---------------------------------------------------------------------------

class FakeQuery:
    def __init__(self):
        self.edits = []


def _patch_store(**overrides):
    """Patch desk_store functions reached via run_blocking."""
    defaults = {
        "get_plan": None,
        "confirm_plan": True,
        "count_confirmed_today": 0,
        "discard_draft": True,
        "cancel_plan": True,
        "list_active_plans": [],
        "list_recent_plans": [],
    }
    defaults.update(overrides)
    patches = []
    for name, val in defaults.items():
        patches.append(patch.object(desk_handler.desk_store, name,
                                    lambda *a, _v=val, **k: _v))
    return patches


def run_callback(data, telegram_id=42, store=None, paused=False):
    edits = []

    async def fake_edit(query, text, **kw):
        edits.append((str(text), kw))

    async def body():
        with patch.object(desk_handler, "_edit_loc", fake_edit), \
             patch.object(desk_handler, "_network_of", lambda _tid: "mainnet"), \
             patch.object(desk_handler, "is_trading_paused", lambda: paused):
            ps = _patch_store(**(store or {}))
            for p in ps:
                p.start()
            try:
                await desk_handler.handle_desk_callback(FakeQuery(), data, telegram_id, None)
            finally:
                for p in ps:
                    p.stop()

    asyncio.run(body())
    return edits


def draft_record(plan, owner=42, status=ST_DRAFT):
    return {"row_id": 1, "user_id": owner, "plan_id": plan.plan_id,
            "status": status, "plan": plan, "state": {}}


def test_confirm_rejects_foreign_plan():
    plan = make_plan()
    edits = run_callback(f"desk:confirm:{plan.plan_id}", telegram_id=999,
                         store={"get_plan": draft_record(plan, owner=42)})
    assert edits and "gone" in edits[0][0]


def test_confirm_rejects_expired_preview():
    plan = make_plan()
    plan.created_ts = time.time() - 700  # past the 600s TTL
    edits = run_callback(f"desk:confirm:{plan.plan_id}",
                         store={"get_plan": draft_record(plan)})
    assert edits and "expired" in edits[0][0]


def test_confirm_enforces_daily_cap():
    plan = make_plan()
    edits = run_callback(f"desk:confirm:{plan.plan_id}",
                         store={"get_plan": draft_record(plan),
                                "count_confirmed_today": 5})
    assert edits and "limit reached" in edits[0][0]
    assert "5/5" in edits[0][0]


def test_confirm_arms_within_cap():
    plan = make_plan()
    edits = run_callback(f"desk:confirm:{plan.plan_id}",
                         store={"get_plan": draft_record(plan),
                                "count_confirmed_today": 2})
    assert edits and "Plan armed" in edits[0][0]
    assert "3/5" in edits[0][0]


def test_confirm_arms_nothing_while_trading_is_paused():
    """authz-desk-ignores-admin-pause."""
    plan = make_plan()
    edits = run_callback(f"desk:confirm:{plan.plan_id}", paused=True,
                         store={"get_plan": draft_record(plan)})
    assert "Plan armed" not in edits[0][0] and "paused" in edits[0][0]
    # The draft survives, so Confirm still works once trading resumes.
    callbacks = [b.callback_data for row in edits[0][1]["reply_markup"].inline_keyboard for b in row]
    assert f"desk:confirm:{plan.plan_id}" in callbacks


def test_confirm_is_idempotent_after_arming():
    plan = make_plan()
    edits = run_callback(f"desk:confirm:{plan.plan_id}",
                         store={"get_plan": draft_record(plan, status=ST_RUNNING)})
    assert edits and "Already handled" in edits[0][0]


def test_stop_active_plan_reports_fills_kept():
    plan = make_plan()
    edits = run_callback(f"desk:stop:{plan.plan_id}",
                         store={"get_plan": draft_record(plan, status=ST_RUNNING),
                                "cancel_plan": True})
    assert edits and "filled stays in your account" in edits[0][0]


# ---------------------------------------------------------------------------
# copydesk-01: slices under the venue minimum
# ---------------------------------------------------------------------------

def _send(text, mid=2500.0, venue_min=100.0, lot=0.001):
    from types import SimpleNamespace

    replies, drafts = [], []

    async def reply(body, **_kw):
        replies.append(str(body))

    async def body():
        with patch.object(desk_handler, "_network_of", lambda _t: "mainnet"), \
             patch.object(desk_handler, "ParseMode", SimpleNamespace(HTML="HTML")), \
             patch.object(desk_handler, "resolve_catalogs", lambda *_a: ({"ETH"}, {"ETH"})), \
             patch.object(desk_handler, "get_resume_step", lambda _t: "complete"), \
             patch.object(desk_handler, "ensure_active_wallet_ready", lambda _t: (True, "")), \
             patch.object(desk_handler, "_mid_for_plan", lambda *_a: mid), \
             patch.object(desk_handler, "_venue_size_rules", lambda *_a: (venue_min, lot)), \
             patch.object(desk_handler, "_balance_note", lambda *_a: ""), \
             patch.object(desk_handler.desk_store, "insert_draft",
                          lambda _t, plan, _n: drafts.append(plan) or 1):
            update = SimpleNamespace(message=SimpleNamespace(reply_text=reply))
            assert await desk_handler.handle_desk_text(update, None, 42, text)

    asyncio.run(body())
    return replies[0], drafts


def test_card_says_that_small_slices_became_fewer_larger_ones():
    text, drafts = _send("long $500 of ETH over 1h")
    assert "4 slices every 15 min" in text and "4 larger slices instead of 120" in text
    assert "$500.00" in text and "total stays the same" in text
    assert drafts[0].twap_slices() == 4 and drafts[0].size_quote == 500.0


def test_card_says_when_only_one_order_is_left():
    text, drafts = _send("long $103 of ETH over 1h")
    assert "1 order" in text and "one order at the start" in text
    assert drafts[0].twap_slices() == 1


def test_a_twap_whose_total_is_under_the_minimum_is_refused():
    text, drafts = _send("long $50 of ETH over 1h")
    assert drafts == [] and "below the $100 minimum" in text


def test_a_twap_with_large_enough_slices_is_left_alone():
    text, drafts = _send("long $50000 of ETH over 1h")
    assert "120 slices every 30s" in text and "minimum order" not in text


def test_the_venue_minimum_is_read_for_perps_too(monkeypatch):
    from src.nadobro.venue import product_catalog as pc

    monkeypatch.setattr(pc, "get_product_min_quote_notional_usd", lambda *_a, **_k: 100.0)
    monkeypatch.setattr(pc, "get_product_size_increment", lambda *_a, **_k: 0.001)
    assert desk_handler._venue_size_rules(make_plan(market="perp", product="ETH"), "mainnet") == (100.0, 0.001)
