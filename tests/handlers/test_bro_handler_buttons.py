"""aiqa-11: every Alpha Agent button that reads the bot status must answer."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("psycopg2")

from src.nadobro.handlers import bro_handler  # noqa: E402
from src.nadobro.llm import bro_llm  # noqa: E402
from src.nadobro.trading import budget_guard  # noqa: E402
from src.nadobro.users import settings_service, user_service  # noqa: E402
from tests.handlers.md2 import find_problems  # noqa: E402


@pytest.mark.parametrize("action, expected", [
    ("gameplan", "buy low"), ("explain", "because"), ("status", "Alpha Agent Status"),
])
def test_status_reading_buttons_answer(monkeypatch, action, expected):
    sent = []

    async def _edit(_query, text, **_kwargs):
        sent.append(text)

    position = {"product": "BTC", "side": "long", "entry_price": 1.0, "unrealized_pnl": 2.5, "notional_usd": 50}
    monkeypatch.setattr(bro_handler, "_edit_loc", _edit)
    monkeypatch.setattr(bro_handler, "get_user_bot_status", lambda _uid: {"running": False})
    monkeypatch.setattr(bro_handler, "get_perp_products", lambda *a, **k: ["BTC"])
    monkeypatch.setattr(settings_service, "get_strategy_settings", lambda *a: ("mainnet", {}))
    monkeypatch.setattr(budget_guard, "get_budget_status", lambda *a: {"positions": [position]})
    monkeypatch.setattr(user_service, "get_user_readonly_client", lambda _uid: None)
    monkeypatch.setattr(bro_handler, "get_user", lambda _uid: None)
    monkeypatch.setattr(bro_llm, "generate_game_plan", lambda *a: "buy low")
    monkeypatch.setattr(bro_llm, "explain_position", lambda *a: "because")
    if action == "status":
        monkeypatch.setattr(budget_guard, "get_budget_status", lambda *a: {"position_count": 1})

    asyncio.run(bro_handler._handle_bro(None, f"bro:{action}", 1, None))
    assert expected in sent[-1]
    assert find_problems(sent[-1]) == []
