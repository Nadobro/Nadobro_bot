"""Shared rig: the REAL strategy callbacks, typed inputs and settings service over
an in-memory bot_state. Only Telegram, the user row and the catalog are faked."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

UID = 42
NET = "mainnet"
MM = ("grid", "rgrid", "dgrid", "mid")


class CardRig:
    def __init__(self, monkeypatch):
        from src.nadobro.handlers import messages, strategy_handler as sh
        from src.nadobro.strategy import strategy_pending_input as spi
        from src.nadobro.users import settings_service as ss

        self.sh, self.ss, self.messages = sh, ss, messages
        self.kv: dict[str, str] = {}
        self.cards: list[tuple[str, object]] = []
        self.replies: list[str] = []
        self.alerts: list[tuple] = []
        self.max_leverage = 50
        self.balance = 100000.0
        self.lang = "en"
        self.ctx = SimpleNamespace(user_data={}, bot=None)
        self.user = SimpleNamespace(
            network_mode=SimpleNamespace(value=NET), telegram_id=UID, main_address="0x" + "1" * 40,
        )
        p = monkeypatch.setattr

        async def _edit(_query, text, reply_markup=None, **kwargs):
            fmt = {k: v for k, v in kwargs.items() if k != "parse_mode"}
            self.cards.append((text.format(**fmt) if fmt else text, reply_markup))

        async def _reply(_message, text, **_k):
            self.replies.append(text)
            return SimpleNamespace(message_id=1, chat_id=1)

        async def _run(fn, *a, **k):
            return fn(*a, **k)

        p(sh, "_edit_loc", _edit)
        p(messages, "_reply_loc", _reply)
        for m in (sh, messages):
            p(m, "run_blocking", _run)
            p(m, "get_user", lambda *_a: self.user)
            p(m, "get_product_max_leverage", lambda *a, **k: self.max_leverage)
        p("src.nadobro.config.get_product_max_leverage", lambda *a, **k: self.max_leverage)
        p(ss, "get_user", lambda *_a: self.user)
        p(ss, "get_bot_state_raw", self.kv.get)
        p(ss, "set_bot_state", self._set)
        p(spi, "get_bot_state", lambda k: json.loads(self.kv[k]) if k in self.kv else None)
        p(spi, "set_bot_state", self._set)
        p(spi, "execute", lambda _sql, args=(): self.kv.pop(args[0], None))
        p(sh, "_strategy_available_products", lambda *a, **k: ("BTC", "ETH"))
        p(sh, "get_user_bot_status", lambda *_a: {})
        p(sh, "get_user_readonly_client", lambda *a, **k: None)
        p(sh, "ensure_active_wallet_ready", lambda *a, **k: (True, ""))
        p(sh, "get_user_wallet_info", lambda *a, **k: {"active_address": "0xabc"})
        p(sh, "_cached_user_balance", lambda *_a: {"exists": True, "balances": {0: self.balance}})
        p("src.nadobro.models.database.get_strategy_sessions_by_user", lambda *a, **k: [])
        p(messages, "create_alert", self._alert)
        monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")

    def _set(self, key, value):
        self.kv[key] = value if isinstance(value, str) else json.dumps(value)

    def _alert(self, _uid, product, condition, target):
        self.alerts.append((product, condition, target))
        return {"success": True, "product": product}

    # -- user actions ----------------------------------------------------------
    def tap(self, data: str) -> str:
        async def _answer(*_a, **_k):
            return None

        query = SimpleNamespace(data=data, answer=_answer, message=None)
        asyncio.run(self.sh._handle_strategy(query, data, self.ctx, UID))
        return self.cards[-1][0] if self.cards else ""

    def say(self, text: str) -> bool:
        """Type while a strategy prompt may be armed. True = the prompt took it."""
        update = SimpleNamespace(message=SimpleNamespace(text=text), effective_chat=SimpleNamespace(id=1))
        return asyncio.run(self.messages._handle_pending_strategy_input(update, self.ctx, UID, text))

    # -- state -----------------------------------------------------------------
    def conf(self, strategy: str) -> dict:
        return self.ss.get_strategy_settings(UID, strategy)[1]

    def save(self, strategy: str, **values) -> None:
        self.ss.update_user_settings(UID, lambda s: s["strategies"][strategy].update(values))

    def buttons(self) -> dict[str, str]:
        kb = self.cards[-1][1]
        return {b.callback_data: b.text for row in kb.inline_keyboard for b in row}


@pytest.fixture
def cards(monkeypatch):
    return CardRig(monkeypatch)


def plain(text: str) -> str:
    """MarkdownV2 card text as the user reads it."""
    return text.replace("\\", "").replace("*", "").replace("`", "")


__all__ = ["CardRig", "MM", "NET", "UID", "cards", "plain"]
