"""One user, their chat and the bot's records in memory, for the pages before and behind the
trading screens. Taps and texts go through the real ``handle_callback`` / ``handle_message``."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace

from _stubs import install_test_stubs

install_test_stubs()

from telegram.error import BadRequest  # noqa: E402

from src.nadobro.handlers import callbacks, commands, messages, portfolio_deck  # noqa: E402
from src.nadobro.handlers.taps import account, start  # noqa: E402
from src.nadobro.models import database  # noqa: E402
from src.nadobro.notify import alert_service  # noqa: E402
from src.nadobro.strategy import bot_runtime, network_switch, strategy_pending_input  # noqa: E402
from src.nadobro.trading import copy_service, desk_store, stop_loss_service, text_trade_pending  # noqa: E402
from src.nadobro.users import user_service, wallet_handover, wallet_pending_flow  # noqa: E402
from src.nadobro.venue import nado_client, nado_sync  # noqa: E402

UID = 777
WALLET = "0x7a3f" + "0" * 32 + "91c2"
SIGNER = "0x" + "11" * 20


def swap(mp, module, name, new):
    """Replace a function in its own module and wherever it was imported by name."""
    old = getattr(module, name)
    for m in list(sys.modules.values()):
        if getattr(m, "__name__", "").startswith("src.nadobro") and m.__dict__.get(name) is old:
            mp.setattr(m, name, new)


class Message:
    def __init__(self, world, message_id, text="", keyboard=None, photo=()):
        self.world, self.message_id, self.chat_id = world, message_id, UID
        self.text, self.keyboard, self.photo = text, keyboard, photo
        self.chat = SimpleNamespace(id=UID, send_action=self._nothing)

    async def _nothing(self, *_a, **_k):
        return None

    async def reply_text(self, text, reply_markup=None, **_kw):
        return self.world.post(text, reply_markup)

    async def reply_photo(self, photo, caption, reply_markup=None, **_kw):
        if self.world.picture_error:
            raise self.world.picture_error
        self.world.pictures.append(photo)
        return self.world.post(caption, reply_markup, photo=(SimpleNamespace(file_id="picture-1"),))

    async def edit_text(self, text, reply_markup=None, **_kw):
        if self.photo:
            raise BadRequest("There is no text in the message to edit")
        return self._change(text, reply_markup)

    async def edit_caption(self, caption, reply_markup=None, **_kw):
        return self._change(caption, reply_markup)

    def _change(self, text, keyboard):
        if self.message_id not in self.world.chat:
            raise BadRequest("Message to edit not found")
        if text == self.text and _data(keyboard) == _data(self.keyboard):
            raise BadRequest("Message is not modified")
        self.text, self.keyboard = text, keyboard
        self.world.drawn.append(text)
        return self

    async def delete(self):
        self.world.chat.pop(self.message_id, None)


def _data(keyboard):
    return [(b.text, b.callback_data) for row in getattr(keyboard, "inline_keyboard", []) for b in row]


class World:
    def __init__(self, mp):
        self.mp = mp
        self.chat: dict[int, Message] = {}
        self.drawn: list[str] = []      # every text the bot put into the chat, in order
        self.pictures: list = []
        self.picture_error = None
        self.can_delete = True
        self.kv: dict = {}
        self.row = dict(telegram_id=UID, network_mode="mainnet", main_address=None, linked_signer_address=None,
                        encrypted_linked_signer_pk=None, language="en")
        self.on_nado = True             # does Nado list the key: True, False, None (no answer)
        self.nado_account = True
        self.asked = 0                  # how often Nado was asked about a wallet
        self.refusal = None             # why the wallet cannot change now
        self.runs: dict = {}            # network -> bot state
        self.live = dict(position_known=True, has_position=False, position_size=0.0, position_value=0.0,
                         position_synced_ts=time.time())
        self.plans, self.stops, self.copies, self.alerts = [], [], [], []
        self.snapshot = None
        self.switches, self.switch_result = [], None
        self.removed, self.removal = [], (True, "unlinked")
        self.saved, self.detached, self.notices = [], [], []
        self.to_chat: list[str] = []    # typed texts that reached the AI chat
        self.ctx = SimpleNamespace(user_data={}, args=[], bot=self, application=SimpleNamespace(bot_data={}))
        self._install()

    # -- the bot's side ----------------------------------------------------
    def _install(self):
        mp, kv = self.mp, self.kv
        mp.setattr(start, "_picture_id", None)
        mp.setattr(user_service, "_get_cached_user", lambda _uid: self._user())
        swap(mp, user_service, "get_or_create_user", lambda *_a, **_k: (self._user(), False, None))
        swap(mp, user_service, "update_user_language", lambda _u, lang, **_k: self.row.update(language=lang))
        swap(mp, user_service, "save_linked_signer", self._save)
        swap(mp, user_service, "remove_user_private_key", self._remove)
        swap(mp, user_service, "wallet_change_refusal", lambda *_a: self.refusal)
        swap(mp, database, "get_bot_state_raw", kv.get)
        swap(mp, database, "get_bot_state", lambda key: json.loads(kv[key]) if key in kv else None)
        swap(mp, database, "set_bot_state", lambda key, value: kv.__setitem__(key, json.dumps(value)))
        mp.setattr(wallet_pending_flow, "execute", lambda _sql, params: kv.pop(params[0], None))
        mp.setattr(wallet_pending_flow, "encrypt_with_server_key", lambda raw: raw[::-1])
        mp.setattr(wallet_pending_flow, "decrypt_with_server_key", lambda raw: raw[::-1])
        mp.setattr(start, "encrypt_with_server_key", lambda raw: b"sealed:" + raw)
        mp.setattr("src.nadobro.users.audit_log.record_audit_event", lambda *_a, **_k: None)
        for name in ("clear_text_trade_pending", "clear_text_close_all_pending"):
            swap(mp, text_trade_pending, name, lambda _uid: True)
        swap(mp, text_trade_pending, "load_text_trade_pending", lambda _uid: None)
        swap(mp, strategy_pending_input, "clear_strategy_pending_input", lambda _uid: None)
        swap(mp, strategy_pending_input, "load_strategy_pending_input", lambda _uid: None)
        swap(mp, bot_runtime, "get_user_bot_state", lambda _uid, network=None: dict(self.runs.get(network, {})))
        mp.setattr(account, "resolve_current_strategy_session", lambda *_a, **_k: {"id": 1})
        mp.setattr(account, "get_live_session_snapshot", lambda *_a, **_k: dict(self.live))
        mp.setattr(desk_store, "list_active_plans", lambda _uid, network: list(self.plans))
        mp.setattr(stop_loss_service, "list_active_stop_loss_rules", self._stops)
        mp.setattr(copy_service, "get_user_copies", lambda _uid, network=None: list(self.copies))
        swap(mp, alert_service, "get_user_alerts", lambda _uid: list(self.alerts))
        swap(mp, nado_sync, "get_cached_snapshot", lambda _uid, network=None: self.snapshot)
        mp.setattr(portfolio_deck, "snapshot_for_user", self._sync)
        mp.setattr(nado_client, "get_or_create_readonly_client", self._client)
        mp.setattr(network_switch, "switch_network", self._switch)
        swap(mp, wallet_handover, "detach_previous_accounts", lambda *_a: list(self.detached))

        async def home_text(_uid):
            return "HOME " + self.row["network_mode"]

        async def ai_chat(_u, _c, _uid, _name, text):
            self.to_chat.append(text)
            return True

        async def declines(*_a, **_k):
            return False

        mp.setattr(callbacks, "build_home_card_text_async", home_text)
        mp.setattr(messages, "_handle_managed_agent_message", ai_chat)
        mp.setattr("src.nadobro.handlers.desk_handler.handle_desk_text", declines)
        mp.setattr(messages, "handle_trade_intent_message", declines)
        mp.setattr(messages, "handle_position_management_intent", declines)
        mp.setattr("src.nadobro.core.user_rate_limit.check_rate_limit", lambda *_a, **_k: (True, 0.0))

    def _user(self):
        user = database.UserRow(dict(self.row))
        if self.row["network_mode"] is None:  # the database could not say
            user.network_mode = None
        return user

    def _save(self, _uid, address, signer, sealed):
        self.saved.append((address, signer, sealed))
        self.link(address, signer)

    def link(self, address=WALLET, signer=SIGNER):
        self.accept()
        self.row.update(main_address=address, linked_signer_address=signer, encrypted_linked_signer_pk="sealed")

    def accept(self):
        self.kv[f"onboarding_v2:{UID}"] = json.dumps({"language": "en", "tos_accepted": True})

    def _remove(self, _uid, network):
        self.removed.append(network)
        if self.removal[0]:
            self.row.update(main_address=None, linked_signer_address=None, encrypted_linked_signer_pk=None)
        return self.removal

    def _stops(self, _uid, _network):
        if isinstance(self.stops, Exception):
            raise self.stops
        return [{"product": p} for p in self.stops]

    async def _sync(self, _uid, **_k):
        return self.snapshot or {}

    def _client(self, _address, _network, **_k):
        self.asked += 1
        return SimpleNamespace(
            get_balance=lambda force=False: (
                {"exists": False, "balances": {}, "unavailable": True} if self.nado_account is None
                else {"exists": self.nado_account, "balances": {}}),
            verify_linked_signer=lambda _signer, use_cache=True: {
                "verified": bool(self.on_nado), "error": "HTTP 429" if self.on_nado is None else None})

    def _switch(self, _uid, target):
        self.switches.append(target)
        if isinstance(self.switch_result, Exception):
            raise self.switch_result
        source = self.row["network_mode"]
        if self.switch_result is not None and not self.switch_result.switched:
            return self.switch_result
        self.row["network_mode"] = target
        return self.switch_result or network_switch.NetworkSwitchResult(True, source, target)

    # -- the chat ----------------------------------------------------------
    def post(self, text, keyboard=None, photo=()):
        message = Message(self, 100 + len(self.drawn), text, keyboard, photo)
        self.chat[message.message_id] = message
        self.drawn.append(text)
        return message

    async def delete_message(self, *, chat_id, message_id):
        if not self.can_delete:
            raise BadRequest("Message can't be deleted")
        if self.chat.pop(message_id, None) is None:
            raise BadRequest("Message to delete not found")

    async def edit_message_text(self, text, *, chat_id, message_id, **_kw):
        self.chat[message_id].text = text
        self.chat[message_id].keyboard = None

    async def send_message(self, chat_id, text, reply_markup=None, **_kw):
        self.notices.append((chat_id, text, reply_markup))

    def shows(self, needle):
        return any(needle in m.text for m in self.chat.values())

    @property
    def last(self) -> Message:
        return self.chat[max(self.chat)]

    def button(self, label, message=None):
        return dict(_data((message or self.last).keyboard))[label]

    def waiting(self):
        """The trading key that waits to be saved on Nado, as stored."""
        return (wallet_pending_flow.load_wallet_pending_flow(UID) or {}).get("pk_hex")

    # -- the user's side ---------------------------------------------------
    def tap(self, data, message=None):
        """Tap a button by its callback; ``message`` defaults to the newest one."""
        message = message or (self.last if self.chat else self.post("an older message"))
        query = SimpleNamespace(data=data, message=message, from_user=SimpleNamespace(id=UID),
                                edit_message_text=message.edit_text, edit_message_caption=message.edit_caption)
        update = SimpleNamespace(callback_query=query, effective_user=query.from_user, message=None,
                                 effective_chat=SimpleNamespace(id=UID))

        async def run():
            await callbacks.handle_callback(update, self.ctx)
            await _settled()

        asyncio.run(run())
        return self.chat.get(message.message_id, message)

    def press(self, label):
        return self.tap(self.button(label))

    def _update(self, text):
        message = Message(self, 100 + len(self.drawn), text)
        self.drawn.append(text)
        self.chat[message.message_id] = message
        return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=UID, username="u", language_code="en"),
                               effective_chat=SimpleNamespace(id=UID), callback_query=None)

    def say(self, text):
        async def run():
            await messages.handle_message(self._update(text), self.ctx)
            await _settled()

        asyncio.run(run())

    def command(self, name):
        asyncio.run(getattr(commands, f"cmd_{name}")(self._update("/" + name), self.ctx))

    def restart(self):
        """What the process held in memory is gone."""
        self.ctx.user_data.clear()

    def synced(self, *markets, total=1240.5, free=800.0, **extra):
        self.snapshot = {"summary": {"funds_available": free}, "equity": {"total": total}, "stale": False,
                         "positions": [{"symbol": f"{m}-PERP"} for m in markets], "positions_unknown": False,
                         "monotonic_ts": time.time(), **extra}


async def _settled():
    """Let the background tasks of this tap finish."""
    from src.nadobro.core.async_utils import _background_tasks

    while _background_tasks:
        await asyncio.gather(*list(_background_tasks), return_exceptions=True)
