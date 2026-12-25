"""Shared rig for the pages of Volume, Delta Neutral and copy trading: real ``handle_callback`` and
``handle_message``, real settings service, over an in-memory bot_state. Telegram, the user row, the
catalog, Nado's answers and what starts or stops a run are fakes."""
from __future__ import annotations

import asyncio
import json
import sys
from html import unescape
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

UID = 7_300_002
OWN = "0x" + "ab" * 20
BTC = {"spot_product_id": 1, "perp_product_id": 2, "spot_symbol": "KBTC", "perp_symbol": "BTC-PERP",
       "entry_allowed": True}


def swap(monkeypatch, owner, name, replacement):
    """Replace ``owner.name`` and every binding of it that another module has imported."""
    original = getattr(owner, name)
    monkeypatch.setattr(owner, name, replacement)
    for mod_name, mod in list(sys.modules.items()):
        if mod is not None and mod is not owner and mod_name.startswith("src.nadobro") \
                and mod.__dict__.get(name) is original:
            monkeypatch.setattr(mod, name, replacement)


class Client:
    def __init__(self, rig, network):
        self.rig, self.network = rig, network

    def _answer(self, value, cache_only):
        self.rig.reads.append(cache_only)
        if self.rig.nado_down and not cache_only:
            raise RuntimeError("no answer")
        return {} if self.rig.nado_down or (cache_only and self.rig.cold) else value

    def get_balance(self, cache_only=False):
        return self._answer({"exists": True, "balances": {0: 1000.0}}, cache_only)

    def get_market_price(self, product_id, cache_only=False):
        return self._answer(dict(self.rig.price), cache_only)

    def get_funding_rate(self, product_id, cache_only=False):
        return self._answer({"funding_rate": self.rig.funding}, cache_only)

    def get_all_funding_rates(self, cache_only=False):
        return self._answer({2: {"funding_rate": self.rig.funding}, 4: {"funding_rate": -0.0002}}, cache_only)


class Message:
    chat_id = UID

    def __init__(self, rig, text=None, photo=None):
        self.rig, self.text, self.photo = rig, text, photo
        self.chat = SimpleNamespace(id=UID, send_action=self._nothing)

    async def _nothing(self, *_a, **_k):
        return True

    async def delete(self):
        return True

    async def edit_text(self, text, **kw):
        self.rig.shown(text, kw.get("reply_markup"))

    async def reply_text(self, text, **kw):
        self.rig.shown(text, kw.get("reply_markup"))
        return Message(self.rig)

    async def reply_photo(self, photo, caption=None, **kw):
        self.rig.photos += 1
        self.rig.shown(caption, kw.get("reply_markup"))
        return Message(self.rig, photo=True)


class Rig:
    def __init__(self, monkeypatch):
        from src.nadobro.core import user_rate_limit
        from src.nadobro.handlers import desk_handler, messages
        from src.nadobro.handlers import account
        from src.nadobro.handlers.taps import bots, copying
        from src.nadobro.strategy import bot_runtime, strategy_pending_input
        from src.nadobro.trading import live_session, session_resolver, stop_loss_service
        from src.nadobro.users import onboarding_service, settings_service, user_service
        from src.nadobro.venue import nado_sync, product_catalog
        from src.nadobro import config

        self.bots, self.account, self.copying, self.ss = bots, account, copying, settings_service
        self.network, self.lang = "mainnet", "en"
        self.kv: dict[str, str] = {}
        self.state: dict = {}
        self.pages: list[tuple[str, object]] = []
        self.reads: list[bool] = []
        self.chat: list[str] = []            # text that no page took
        self.started: list[tuple[tuple, dict]] = []
        self.stopped = 0
        self.photos = 0
        self.price = {"bid": 99990.0, "ask": 100010.0, "mid": 100000.0}
        self.funding = 0.0003
        self.cold = self.nado_down = False
        self.start_answer = (True, "started")
        self.stop_answer = (True, "stopped")
        self.wallet = (True, "")
        self.onboarded = True
        self.ctx = SimpleNamespace(user_data={}, bot=None, application=SimpleNamespace(bot_data={}))
        p = monkeypatch.setattr

        monkeypatch.setattr(user_service, "_get_cached_user", lambda _uid: self.user())
        swap(monkeypatch, user_service, "get_or_create_user", lambda *_a, **_k: (self.user(), False, None))
        swap(monkeypatch, user_service, "get_user_readonly_client",
             lambda _uid, network=None: Client(self, network or self.network))
        swap(monkeypatch, user_service, "ensure_active_wallet_ready", lambda *_a, **_k: self.wallet)
        swap(monkeypatch, onboarding_service, "is_new_onboarding_complete", lambda *_a: self.onboarded)
        p(settings_service, "get_bot_state_raw", self.kv.get)
        p(settings_service, "set_bot_state", self._save)
        swap(monkeypatch, strategy_pending_input, "load_strategy_pending_input", lambda *_a: None)
        swap(monkeypatch, strategy_pending_input, "clear_strategy_pending_input", lambda *_a: None)

        p(product_catalog, "get_catalog", lambda *a, **k: product_catalog._build_static_catalog())
        p(product_catalog, "get_spot_catalog", lambda *a, **k: product_catalog._build_static_spot_catalog())
        swap(monkeypatch, product_catalog, "get_spot_min_notional_usd", lambda *a, **k: 100.0)
        swap(monkeypatch, product_catalog, "get_product_min_quote_notional_usd", lambda *a, **k: 100.0)
        swap(monkeypatch, product_catalog, "get_spot_taker_fee_rate", lambda *a, **k: 0.00035)
        swap(monkeypatch, product_catalog, "get_product_taker_fee_rate", lambda *a, **k: 0.00035)
        swap(monkeypatch, product_catalog, "get_spot_maker_fee_rate", lambda *a, **k: 0.00008)
        swap(monkeypatch, config, "get_nado_builder_routing_config", lambda *_a: (1, 10))
        swap(monkeypatch, config, "list_volume_spot_product_names", lambda **_k: ["KBTC", "WETH"])
        swap(monkeypatch, config, "get_dn_products", lambda **_k: ["BTC", "ETH"])
        swap(monkeypatch, config, "get_dn_pair", lambda product, **_k: {
            "BTC": BTC, "ETH": {**BTC, "spot_product_id": 3, "perp_product_id": 4, "spot_symbol": "WETH"},
        }.get(product, {}))
        swap(monkeypatch, config, "get_spot_product_id", lambda *a, **k: 1)

        p(bot_runtime, "get_user_bot_state", lambda _uid, _net: dict(self.state))
        p(bot_runtime, "is_stop_in_progress", lambda *_a: False)
        p(bot_runtime, "start_user_bot", self._start)
        p(bot_runtime, "stop_user_bot", self._stop)
        swap(monkeypatch, session_resolver, "resolve_current_strategy_session",
             lambda *_a, **_k: {"id": 7, "total_funding_paid": -0.5})
        p("src.nadobro.models.database.get_strategy_sessions_by_user", lambda *_a, **_k: [])
        p("src.nadobro.trading.copy_service.get_user_copies", lambda *_a, **_k: [])
        p(stop_loss_service, "list_active_stop_loss_rules", lambda *_a: [])
        p(nado_sync, "get_cached_snapshot", lambda *_a, **_k: {})
        p(nado_sync, "mark_user_active", lambda *_a: None)
        p(bots, "READ_SECONDS", 120.0)       # a busy machine is not a silent Nado
        p(live_session, "get_live_session_snapshot", lambda *a, **k: self._figures({
            "net_base": 0.001, "position_value": 100.0, "session_pnl_net": -1.25, "volume": 4000.0, "open_orders": 1}))
        p(live_session, "get_dn_run_result", lambda *a, **k: self._figures(self.hedge))
        self.hedge = {"legs": [(0.002, 200.0), (-0.002, -200.0)], "session_pnl_net": -0.75, "volume": 400.0,
                      "position_value": 400.0, "last_fill_at": None}
        p(account.pending_cleanup, "list_entries", lambda *_a: [])

        async def synced(*_a, **_k):
            if self.nado_down:
                raise RuntimeError("no answer")

        async def declined(*_a, **_k):
            return False

        async def to_chat(_update, _ctx, _uid, _name, text):
            self.chat.append(text)
            return True

        p(nado_sync, "sync_user", synced)
        p(desk_handler, "handle_desk_text", declined)
        p(messages, "handle_trade_intent_message", declined)
        p(messages, "_handle_managed_agent_message", to_chat)
        p(user_rate_limit, "check_rate_limit", lambda *_a, **_k: (True, 0.0))
        for held in (bots._quotes, bots._starting, account._figures, account._jobs, copying._starting, copying._stopping, copying._paused_here):
            held.clear()

    # -- fakes ---------------------------------------------------------------
    def user(self):
        from src.nadobro.models.database import UserRow

        return UserRow({"telegram_id": UID, "network_mode": self.network, "main_address": OWN,
                        "linked_signer_address": OWN, "encrypted_linked_signer_pk": "sealed",
                        "language": self.lang})

    def _save(self, key, value):
        self.kv[key] = value if isinstance(value, str) else json.dumps(value)

    def _figures(self, found):
        if self.nado_down:
            raise RuntimeError("no answer")
        return found

    def _start(self, *args, **kwargs):
        self.started.append((args, kwargs))
        if isinstance(self.start_answer, Exception):
            raise self.start_answer
        if self.start_answer[0]:
            self.run(kwargs["strategy"], kwargs["product"])
        return self.start_answer

    def _stop(self, *_a, **_k):
        self.stopped += 1
        if isinstance(self.stop_answer, Exception):
            raise self.stop_answer
        self.state["running"] = not self.stop_answer[0]
        return self.stop_answer

    def shown(self, text, markup):
        self.pages.append((text, markup))

    # -- the user --------------------------------------------------------------
    def _do(self, action):
        """One tap or message, with everything it leaves running behind it."""
        async def all_of_it():
            await action()
            while rest := asyncio.all_tasks() - {asyncio.current_task()}:
                await asyncio.gather(*rest)

        asyncio.run(all_of_it())
        return self.text

    def query(self, data, message=None):
        async def edit(text, **kw):
            self.shown(text, kw.get("reply_markup"))
            return True

        async def answer(*_a, **_k):
            return True

        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=UID, username="u"), answer=answer,
                               message=message or Message(self), edit_message_text=edit)

    def tap(self, *datas, message=None):
        """Tap these buttons. More than one: at the same moment."""
        from src.nadobro.handlers import callbacks

        async def press():
            await asyncio.gather(*(callbacks.handle_callback(
                SimpleNamespace(callback_query=self.query(d, message), effective_chat=SimpleNamespace(id=UID)),
                self.ctx) for d in datas))

        return self._do(press)

    def say(self, text):
        from src.nadobro.handlers import messages

        update = SimpleNamespace(message=Message(self, text), effective_user=SimpleNamespace(id=UID, username="u"),
                                 effective_chat=SimpleNamespace(id=UID), callback_query=None)
        return self._do(lambda: messages.handle_message(update, self.ctx))

    @property
    def text(self):
        """The page on the screen, as it is read."""
        import re

        return unescape(re.sub(r"<[^>]+>", "", self.pages[-1][0] or "")) if self.pages else ""

    @property
    def buttons(self):
        markup = self.pages[-1][1]
        return {b.text: b.callback_data for row in (markup.inline_keyboard if markup else ()) for b in row}

    def button(self, start):
        """The newest button whose callback starts like this."""
        for _text, markup in reversed(self.pages):
            for row in markup.inline_keyboard if markup else ():
                for b in row:
                    if (b.callback_data or "").startswith(start):
                        return b.callback_data
        raise AssertionError(f"no button {start}: {self.buttons}")

    # -- records -----------------------------------------------------------------
    def conf(self, strategy):
        return self.ss.get_strategy_settings(UID, strategy)[1]

    def save(self, strategy, **values):
        self.ss.update_user_settings(UID, lambda s: s["strategies"][strategy].update(values))

    def run(self, strategy, product="KBTC", **more):
        margin = 200.0 if strategy == "dn" else 100.0
        self.state = {"running": True, "strategy": strategy, "product": product, "strategy_session_id": 7,
                      "run_margin_usd": margin, "started_at": 1_700_000_000, "target_volume_usd": 20000.0,
                      "dn_hold_seconds": 3600, **more}


@pytest.fixture
def rig(monkeypatch):
    return Rig(monkeypatch)
