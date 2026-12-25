"""Every way into a trade asks the loss limits; every way out does not."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy import bot_runtime, engine_runtime  # noqa: E402
from src.nadobro.trading import copy_service, loss_limits, trade_service  # noqa: E402

HIT = "limit hit"


@pytest.fixture
def hit(monkeypatch):
    monkeypatch.setattr(loss_limits, "opening_block", lambda *_a: HIT)
    monkeypatch.setattr(loss_limits, "blocked_reason", lambda *_a: loss_limits.DAILY)
    monkeypatch.setattr(copy_service, "opening_block", lambda *_a: HIT)


def _holding(monkeypatch, signed):
    rows = [{"product_id": 2, "signed_amount": signed}] if signed else []
    monkeypatch.setattr(trade_service, "get_user_readonly_client",
                        lambda *_a, **_k: SimpleNamespace(get_all_positions=lambda: rows))
    monkeypatch.setattr(trade_service, "get_product_id", lambda *_a, **_k: 2)


@pytest.mark.parametrize("signed,is_buy,size,refused", [
    (0, True, 1, True),         # opens
    (1, True, 1, True),         # adds to a long
    (-1, False, 1, True),       # adds to a short
    (1, False, 1, False),       # closes a long
    (1, False, 0.5, False),     # reduces a long
    (-1, True, 1, False),       # closes a short
    (1, False, 1.5, True),      # would flip into a short
])
def test_plain_orders_pass_only_when_they_reduce(hit, monkeypatch, signed, is_buy, size, refused):
    _holding(monkeypatch, signed)
    refusal, reduce_only = trade_service._loss_limit_gate(1, "mainnet", product="BTC", is_buy=is_buy, size=size)
    assert bool(refusal) is refused
    assert reduce_only is not refused, "what passes is sent reduce-only, so it cannot flip"


def test_reduce_only_is_never_asked_about(monkeypatch):
    def boom(*_a):
        raise AssertionError("an exit must not consult the loss limits")

    monkeypatch.setattr(loss_limits, "opening_block", boom)
    assert trade_service._loss_limit_gate(
        1, "mainnet", product="BTC", is_buy=False, size=9, reduce_only=True) == (None, True)


def test_no_position_read_when_no_limit_is_hit(monkeypatch):
    monkeypatch.setattr(loss_limits, "opening_block", lambda *_a: None)
    monkeypatch.setattr(trade_service, "get_user_readonly_client",
                        lambda *_a, **_k: pytest.fail("needless venue read"))
    assert trade_service._loss_limit_gate(1, "mainnet", product="BTC", is_buy=True, size=1) == (None, False)


def test_vault_deposits_are_refused(hit, monkeypatch):
    from src.nadobro.vault import nlp_vault_service as vault

    monkeypatch.setattr(vault, "get_user", lambda _u: None)
    assert vault.deposit_to_vault(1, 10) == {"success": False, "error": HIT}


class _Runtime:
    def __init__(self):
        self.stops = 0

    async def stop(self, *_a):
        self.stops += 1


def test_a_held_build_clears_the_orphaned_orders_once_confirmed(monkeypatch):
    runtime, answers, calls = _Runtime(), [{"success": False, "error": "busy"}, {"success": True}], []
    monkeypatch.setattr(engine_runtime, "RUNTIME", runtime)
    monkeypatch.setattr(engine_runtime, "_cancel_resting_for_stop",
                        lambda *a: calls.append(a) or answers.pop(0))
    state = {"runs": 3}
    for _ in range(4):
        asyncio.run(engine_runtime._hold_build_for_loss_limit(1, "mainnet", "mid", state))
    assert len(calls) == 2 == runtime.stops, "retried until confirmed, then left alone"


def test_a_held_hedge_is_closed_and_keeps_its_cycle_count(monkeypatch):
    from src.nadobro.strategy import strategy_lifecycle
    from src.nadobro.trading import engine_persistence

    closed = []
    monkeypatch.setattr(engine_runtime, "RUNTIME", _Runtime())
    monkeypatch.setattr(strategy_lifecycle, "cleanup_strategy_positions",
                        lambda *a: closed.append(a) or {"success": True})
    monkeypatch.setattr(engine_persistence, "get_controller_progress",
                        lambda _cid: {"cycles_completed": 2, "phase": "HOLDING", "funding_earned_usd": "1.5"})
    state = {"runs": 3, "strategy": "dn"}
    asyncio.run(engine_runtime._hold_build_for_loss_limit(1, "mainnet", "dn", state))
    assert len(closed) == 1
    assert state["loss_hold_dn_progress"] == {"cycles_completed": 2, "funding_earned_usd": 1.5}


def test_strategy_and_copy_starts_are_refused(hit, monkeypatch):
    monkeypatch.setattr(copy_service, "is_trading_paused", lambda: False)
    monkeypatch.setattr(copy_service, "get_copy_mirror",
                        lambda _id: {"id": 7, "user_id": 1, "active": True, "paused": True, "network": "mainnet"})
    monkeypatch.setattr(copy_service, "resume_copy_mirror", lambda _id: pytest.fail("resumed past a loss limit"))
    assert copy_service.resume_copy(1, 7) == (False, HIT)


def test_engine_gets_the_account_figures_every_tick(monkeypatch):
    state = loss_limits.RiskState(daily_pnl_quote=Decimal(-60), daily_anchor_utc="2026-01-01")
    monkeypatch.setattr(loss_limits, "risk_state", lambda *_a: (Decimal(-50), Decimal("0.1"), state))
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.risk import RiskEngine
    from src.nadobro.engine.types import RiskLimits

    orch = ExecutorOrchestrator(risk_engine=RiskEngine(RiskLimits(max_position_size_quote=Decimal(7))))
    asyncio.run(engine_runtime._refresh_loss_limits(orch, 1, "mainnet"))
    assert orch.risk.limits.daily_pnl_floor_quote == -50
    assert orch.risk.limits.max_drawdown_pct == Decimal("0.1")
    assert orch.risk.limits.max_position_size_quote == 7, "size caps are untouched"
    assert orch.risk_state_provider("C").daily_pnl_quote == -60


def test_starting_a_strategy_is_refused(hit, monkeypatch):
    monkeypatch.setattr(bot_runtime, "get_user", lambda _u: None)
    assert bot_runtime.start_user_bot(1, "grid", "BTC") == (False, HIT)
