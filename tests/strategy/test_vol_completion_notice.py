"""A Volume run that ends because no order can be placed is not a completed run
(mmengine-vol-one-reject-ends-session)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy import bot_runtime  # noqa: E402


def _notice(reason: str) -> str:
    state = {
        "running": True, "strategy": "vol", "product": "KBTC", "reference_price": 100.0,
        "notional_usd": 100.0, "interval_seconds": 1, "last_run_ts": 0.0, "vol_market": "spot",
    }
    sent: list[str] = []

    async def blocking(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def notify(_uid, text, **fmt):
        sent.append(text.format(**fmt))

    async def stop_session(*_a, report, **_k):
        await report({"success": True})

    engine = "src.nadobro.strategy.engine_runtime."
    client = SimpleNamespace(get_market_price=lambda _p: {"mid": 100.0})
    user = SimpleNamespace(network_mode=SimpleNamespace(value="mainnet"))
    with patch.multiple(
        bot_runtime, is_trading_paused=lambda *a, **k: False, run_blocking=blocking,
        get_user=lambda *_a, **_k: user, get_user_readonly_client=lambda *a, **k: client,
        get_user_nado_client=lambda *a, **k: client, _notify=notify, _stop_session=stop_session,
        _save_state=lambda *a, **k: None, _save_state_if_live=lambda *a, **k: True,
        is_run_live=lambda *a, **k: True,
    ), patch(engine + "engine_v2_enabled", return_value=True), patch(
        engine + "run_engine_cycle", AsyncMock(return_value={
            "success": True, "strategy": "vol", "done": True, "stop_reason": reason,
            "session_volume_usd": 1234.0}),
    ), patch("src.nadobro.users.settings_service.get_strategy_settings",
             return_value=("mainnet", {})), patch(
        "src.nadobro.trading.session_resolver.resolve_current_strategy_session", return_value=None,
    ):
        asyncio.run(bot_runtime._run_cycle(7, "mainnet", state))
    assert len(sent) == 1, sent
    return sent[0]


@pytest.mark.parametrize("reason", ["buy_spawn_failed", "sell_spawn_failed"])
def test_a_run_whose_orders_were_refused_is_not_reported_as_completed(reason):
    text = _notice(reason)
    assert "⚠️" in text and "✅" not in text and "$1,234" in text


def test_a_run_that_reached_its_target_is():
    assert _notice("target_volume_hit").startswith("✅")
