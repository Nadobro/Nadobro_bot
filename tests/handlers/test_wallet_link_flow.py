"""Linking a 1CT wallet end to end over an in-memory chat and bot_state.

- secrets-1ct-key-left-in-chat: every message that showed the trading key is
  gone after linking, whichever way the card was opened, restart included.
- walletrelinkstalestate-same-wallet-two-users: "linked" is only said, and the
  address only saved, when Nado shows this bot's signer for that address.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import home_card, messages, wallet_handler, wallet_view
from src.nadobro.users import wallet_pending_flow
from src.nadobro.venue import nado_client

UID = 777
CHAT = 1
MAIN = "0x" + "ab" * 20


class Chat:
    """The Telegram chat: message_id -> text."""

    def __init__(self) -> None:
        self.texts: dict[int, str] = {}
        self.next_id = 100
        self.can_delete = True

    def post(self, text: str) -> "Message":
        self.next_id += 1
        self.texts[self.next_id] = text
        return Message(self, self.next_id)

    async def send_message(self, chat_id, text, **_kw):
        return self.post(text)

    async def delete_message(self, *, chat_id, message_id):
        if not self.can_delete:
            raise RuntimeError("message can't be deleted")
        self.texts.pop(message_id, None)

    async def edit_message_text(self, text, *, chat_id, message_id, **_kw):
        self.texts[message_id] = text

    def shows(self, needle: str) -> bool:
        return any(needle in text for text in self.texts.values())


class Message:
    def __init__(self, chat: Chat, message_id: int) -> None:
        self._chat = chat
        self.message_id = message_id
        self.chat_id = CHAT
        self.chat = SimpleNamespace(id=CHAT, send_action=self._noop)

    async def _noop(self, *_a, **_k):
        return None

    async def reply_text(self, text, **_kw):
        return self._chat.post(text)

    async def delete(self):
        self._chat.texts.pop(self.message_id, None)


class Query:
    def __init__(self, chat: Chat) -> None:
        self.message = chat.post("home card")

    async def edit_message_text(self, text, **_kw):
        self.message._chat.texts[self.message.message_id] = text
        return self.message


class Flow:
    def __init__(self, monkeypatch) -> None:
        self.chat = Chat()
        self.ctx = SimpleNamespace(user_data={}, bot=self.chat)
        self.kv: dict = {}
        self.saved: list = []
        self.checks: list = []
        # What Nado answers: "ours", "other", "none" or "unreadable".
        self.on_nado = "ours"

        monkeypatch.setattr(wallet_pending_flow, "get_bot_state", self.kv.get)
        monkeypatch.setattr(wallet_pending_flow, "set_bot_state", self.kv.__setitem__)
        monkeypatch.setattr(wallet_pending_flow, "execute", lambda _sql, params: self.kv.pop(params[0], None))
        monkeypatch.setattr(wallet_pending_flow, "encrypt_with_server_key", lambda raw: raw)
        monkeypatch.setattr(wallet_pending_flow, "decrypt_with_server_key", lambda raw: raw)
        for module in (wallet_view, wallet_handler):
            monkeypatch.setattr(module, "get_user_wallet_info", lambda *_a, **_k: {"is_linked": False})
        monkeypatch.setattr(messages, "encrypt_with_server_key", lambda raw: raw)
        monkeypatch.setattr(messages, "save_linked_signer", lambda *a: self.saved.append(a))
        monkeypatch.setattr(messages, "detach_previous_accounts", lambda *_a: [])
        # The reply-button path that does not go through the home card.
        monkeypatch.setattr(messages, "is_trade_card_mode_enabled", lambda: False)
        monkeypatch.setattr(messages, "active_network", self._active_network)
        monkeypatch.setattr(nado_client, "get_or_create_readonly_client", self._client)

    async def _active_network(self, _uid):
        return "mainnet"

    def _client(self, address, network, **_kw):
        def verify(expected, *, use_cache=True):
            self.checks.append((address, network, expected, use_cache))
            current = {"ours": expected.lower(), "other": "0x" + "cd" * 20}.get(self.on_nado)
            return {"verified": self.on_nado == "ours", "current_signer": current,
                    "error": "HTTP 429" if self.on_nado == "unreadable" else None}
        return SimpleNamespace(verify_linked_signer=verify)

    @property
    def shown_pk(self) -> str:
        return self.ctx.user_data["wallet_linked_signer_pk"]

    def _update(self, text: str):
        return SimpleNamespace(message=self.chat.post(text), effective_chat=SimpleNamespace(id=CHAT),
                               effective_user=SimpleNamespace(id=UID))

    async def open(self, how: str) -> None:
        if how == "button":
            await wallet_handler._handle_wallet(Query(self.chat), "wallet:view", UID, self.ctx)
        elif how == "text":
            await home_card.open_home_card_view_from_message(self._update("wallet"), self.ctx, UID, "wallet:view")
        else:
            await messages._dispatch_reply_button(self._update("Wallet"), self.ctx, UID, "wallet:view", "Wallet")

    async def paste(self, address: str = MAIN) -> None:
        update = self._update(address)
        assert await messages._handle_wallet_flow(update, self.ctx, UID, address)


@pytest.fixture
def flow(monkeypatch):
    return Flow(monkeypatch)


@pytest.mark.parametrize("restart", [False, True], ids=["same_process", "after_restart"])
@pytest.mark.parametrize("opened", [("button",), ("text",), ("reply_button",), ("button", "text", "reply_button")],
                         ids=lambda how: "+".join(how))
def test_linking_removes_the_key_from_the_chat(flow, opened, restart):
    async def scenario():
        for how in opened:
            await flow.open(how)
        pk = flow.shown_pk
        assert flow.chat.shows(pk)
        if restart:
            flow.ctx.user_data.clear()
        await flow.paste()
        return pk

    pk = asyncio.run(scenario())
    assert len(flow.saved) == 1 and flow.chat.shows("1CT linked")
    assert not flow.chat.shows(pk), "the trading key is still in the chat"
    assert flow.kv == {}


def test_a_key_message_that_cannot_be_deleted_is_blanked(flow):
    async def scenario():
        await flow.open("text")
        flow.chat.can_delete = False
        pk = flow.shown_pk
        await flow.paste()
        return pk

    assert not flow.chat.shows(asyncio.run(scenario()))


@pytest.mark.parametrize("on_nado,says", [
    ("other", "does not show this bot's trading key"),
    ("none", "does not show this bot's trading key"),
    ("unreadable", "Could not check"),
])
def test_an_unproven_address_is_not_linked_and_can_be_retried(flow, on_nado, says):
    async def scenario():
        await flow.open("text")
        pk = flow.shown_pk
        flow.on_nado = on_nado
        await flow.paste()
        assert flow.saved == []
        assert flow.chat.shows(says) and not flow.chat.shows("1CT linked")
        assert flow.chat.shows(pk), "the user still needs the key"
        # Confirmed on Nado since: the same key links on the next try.
        flow.on_nado = "ours"
        await flow.paste()
        return pk

    pk = asyncio.run(scenario())
    assert [(row[0], row[1], row[3]) for row in flow.saved] == [(UID, MAIN, pk.encode())]
    address, network, _signer, use_cache = flow.checks[-1]
    assert (address, network, use_cache) == (MAIN, "mainnet", False)
