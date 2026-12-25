"""Shared rig: the REAL typed inputs and settings service over an in-memory bot_state.
Only Telegram, the user row and the catalog are faked."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

UID = 42
NET = "mainnet"


class CardRig:
    def __init__(self, monkeypatch):
        from src.nadobro.handlers import messages
        from src.nadobro.strategy import strategy_pending_input as spi
        from src.nadobro.users import settings_service as ss

        self.ss, self.messages = ss, messages
        self.kv: dict[str, str] = {}
        self.replies: list[str] = []
        self.alerts: list[tuple] = []
        self.max_leverage = 50
        self.ctx = SimpleNamespace(user_data={}, bot=None)
        self.user = SimpleNamespace(
            network_mode=SimpleNamespace(value=NET), telegram_id=UID, main_address="0x" + "1" * 40,
        )
        p = monkeypatch.setattr

        async def _reply(_message, text, **_k):
            self.replies.append(text)
            return SimpleNamespace(message_id=1, chat_id=1)

        async def _run(fn, *a, **k):
            return fn(*a, **k)

        p(messages, "_reply_loc", _reply)
        p(messages, "run_blocking", _run)
        p(messages, "get_user", lambda *_a: self.user)
        p("src.nadobro.config.get_product_max_leverage", lambda *a, **k: self.max_leverage)
        p(ss, "get_user", lambda *_a: self.user)
        p(ss, "get_bot_state_raw", self.kv.get)
        p(ss, "set_bot_state", self._set)
        p(spi, "get_bot_state", lambda k: json.loads(self.kv[k]) if k in self.kv else None)
        p(spi, "execute", lambda _sql, args=(): self.kv.pop(args[0], None))
        p("src.nadobro.models.database.get_strategy_sessions_by_user", lambda *a, **k: [])
        p("src.nadobro.notify.alert_service.create_alert", self._alert)
        monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")

    def _set(self, key, value):
        self.kv[key] = value if isinstance(value, str) else json.dumps(value)

    def _alert(self, _uid, product, condition, target, **_k):
        self.alerts.append((product, condition, target))
        return {"success": True, "alert_id": len(self.alerts), "product": product}

    # -- state -----------------------------------------------------------------
    def conf(self, strategy: str) -> dict:
        return self.ss.get_strategy_settings(UID, strategy)[1]

    def save(self, strategy: str, **values) -> None:
        self.ss.update_user_settings(UID, lambda s: s["strategies"][strategy].update(values))


@pytest.fixture
def cards(monkeypatch):
    return CardRig(monkeypatch)


def plain(text: str) -> str:
    """MarkdownV2 card text as the user reads it."""
    return text.replace("\\", "").replace("*", "").replace("`", "")


__all__ = ["CardRig", "NET", "UID", "cards", "plain"]
