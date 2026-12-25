"""A chat over the real stop / state code of ``_life_rig``, with Nado's account read in memory."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from _life_rig import NET, UID, WALLET, Rig

from src.nadobro.core import async_utils
from src.nadobro.handlers import account, callbacks, commands, messages
from src.nadobro.handlers.taps import endings, router, stopping


class Message:
    """One message of the chat. ``log`` is what the user saw, in order."""

    def __init__(self, log, photo=None):
        self.chat_id, self.message_id, self.photo, self.log, self.gone = UID, 1, photo, log, False
        self.text, self.keyboard = "", None
        self.chat = SimpleNamespace(id=UID, send_action=self._nothing)

    async def _nothing(self, *_a, **_k):
        return None

    def _draw(self, text, keyboard, how):
        self.text, self.keyboard = text, keyboard
        self.log.append((how, text, keyboard))
        return self

    async def edit_text(self, text, reply_markup=None, **_k):
        return self._draw(text, reply_markup, "edit")

    async def reply_text(self, text, reply_markup=None, **_k):
        return Message(self.log)._draw(text, reply_markup, "new")

    async def reply_photo(self, photo=None, caption="", reply_markup=None, **_k):
        return Message(self.log, photo=True)._draw(caption, reply_markup, "photo")

    async def delete(self):
        self.gone = True
        self.log.append(("deleted", "", None))


def buttons(keyboard) -> dict[str, str]:
    return {b.text: b.callback_data for row in keyboard.inline_keyboard for b in row} if keyboard else {}


class Daily(Rig):
    def __init__(self, mp):
        super().__init__(mp)
        self.log: list = []
        self.context = SimpleNamespace(user_data={}, bot=SimpleNamespace(), args=[])
        self.message = Message(self.log)
        self.legs: dict = {}            # what the run holds by its own fills: {product: (size, entry)}
        self.fills = 3
        self.copies: list = []
        self.copied: list = []
        self.synced = 0
        self.sync_error = None
        self.sync_hook = None
        self.sets: dict = {}
        self.user.linked_signer_address, self.user.encrypted_linked_signer_pk = "0x" + "cc" * 20, "sealed"
        self.snapshot = {
            "positions": [], "positions_unknown": False, "open_orders": [], "open_orders_unknown": False,
            "trigger_orders_unknown": False, "equity": {"total": 1204.12}, "spot_balances": {"0": 1204.12},
        }
        self.read_at(0.5)
        self.snap.update(position_known=True, position_unknown=False, net_base=0.0, position_value=0.0, open_orders=0,
                         volume=0.0, fees=0.0, foreign_size=0.0, mark=100.0, position_synced_ts=time.time())
        p, db = mp.setattr, "src.nadobro.models.database."
        for where in ("users.user_service", "handlers.network_guard", "handlers.taps.account", "handlers.taps.start",
                      "handlers.callbacks"):
            p(f"src.nadobro.{where}.get_user", lambda *_a, **_k: self.user)
        p("src.nadobro.handlers.taps.start.forget_key_message", lambda *_a: None)
        p("src.nadobro.handlers.taps.start.is_new_onboarding_complete", lambda _u: True)
        p("src.nadobro.handlers.taps.start.load_wallet_pending_flow", lambda _u: {"main_address": WALLET})
        p("src.nadobro.users.user_service.get_user_readonly_client", lambda *_a, **_k: self.venue)
        p(db + "get_session_open_legs", lambda *_a, **_k: {
            pid: (Decimal(str(size)), Decimal(str(entry))) for pid, (size, entry) in self.legs.items()})
        p(db + "get_strategy_sessions_by_user", lambda *_a, **_k: sorted(
            (dict(s) for s in self.sessions.values()), key=lambda s: -s["id"]))
        p(db + "get_session_live_metrics", lambda *_a, **_k: {
            "fills": self.fills, "realized_pnl": 2.06, "fees": 0.64,
            # The last fill of a run that is over is its close.
            "last_fill_ts": time.time() - (60 if any(s.get("status") == "running" for s in self.sessions.values()) else 0)})
        p(db + "count_open_orders_for_product", lambda *_a, **_k: 1, raising=False)
        p(db + "get_open_copy_positions", lambda *_a, **_k: list(self.copied))
        p("src.nadobro.trading.copy_service.get_user_copies",
          lambda _u, network=None: [dict(c) for c in self.copies if network in (None, c["network"])])
        p("src.nadobro.trading.copy_service.stop_all_copies", self._stop_copies)
        p("src.nadobro.trading.stop_loss_service.list_active_stop_loss_rules", lambda *_a: [])
        p("src.nadobro.venue.nado_sync.get_cached_snapshot", lambda *_a, **_k: dict(self.snapshot))
        p("src.nadobro.venue.nado_sync.mark_user_active", lambda *_a: None)
        p("src.nadobro.venue.nado_sync.sync_user", self._sync)
        p("src.nadobro.portfolio.pnl_card_builder.build_type_b_card_data", lambda *_a: {
            "strategy": self.sessions[1]["strategy"], "pnl": 2.06, "net_fees": 0.64, "volume": 2560.0})
        p("src.nadobro.portfolio.pnl_card_builder._net_funding_usd", lambda *_a: Decimal("0.5"))
        p("src.nadobro.portfolio.pnl_card_type_b.generate_type_b_card", lambda _d: b"png")
        p("src.nadobro.users.settings_service.update_user_settings", self._save_setting)
        p("src.nadobro.handlers.taps.daily.update_user_settings", self._save_setting)
        p(endings, "_FILLS_WAIT", (0,))
        for name in ("leave_strategy_prompt",):
            p(callbacks, name, self._nothing)
        p(callbacks, "clear_pending_user_state", lambda *_a: None)
        p(messages, "clear_pending_user_state", lambda *_a: None)
        account._figures.clear(), stopping._stopping.clear(), stopping._last_all.clear(), stopping._progress.clear()

    async def _nothing(self, *_a, **_k):
        return None

    def _stop_copies(self, _uid):
        if not self.copies:
            return False, "No active copy mirrors."
        self.copies.clear()
        return True, "Stopped"

    def _save_setting(self, _uid, change):
        settings = {"strategies": {self.state()["strategy"]: self.settings}}
        change(settings)
        self.sets = dict(settings["strategies"][self.state()["strategy"]])
        return NET, settings

    async def _sync(self, *_a, **_k):
        self.synced += 1
        if self.sync_hook:
            self.sync_hook()
        if self.sync_error:
            raise self.sync_error
        # The rig's Nado is what the account read shows.
        self.snapshot["positions"] = [self.position(pid, size) for pid, size in self.venue.pos.items()]
        self.snapshot["open_orders"] = [dict(o) for o in self.venue.orders]
        self.read_at(-0.001)
        return self.snapshot

    # -- scenario ----------------------------------------------------------
    @staticmethod
    def position(pid, size, pnl=1.0):
        name = {2: "BTC", 4: "ETH"}[pid]
        return {"product_id": pid, "symbol": f"{name}-PERP", "amount": size, "is_long": size > 0,
                "notional_value": abs(size) * 100, "est_pnl": pnl}

    def read_at(self, seconds_ago):
        self.snapshot["last_sync"] = datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc)

    def bot(self, strategy="grid", product="BTC", **extra):
        started = datetime.fromtimestamp(time.time() - 11520, timezone.utc).isoformat()
        return self.run_state(strategy, product, **{
            "run_margin_usd": 100.0, "started_at": started, "last_run_ts": time.time(), "runs": 9, **extra})

    def holds(self, size, pnl=1.42):
        """The running bot holds this, on Nado and by its fills."""
        self.venue.pos = {2: size}
        self.legs = {2: (size, 100.0)}
        self.snapshot["positions"] = [self.position(2, size)]
        self.snap.update(net_base=size, position_value=abs(size) * 100, session_pnl_net=pnl, open_orders=4,
                         volume=2560.0, fees=0.64)

    def closes(self):
        """The stop closes the position and its fill arrives."""
        stop = self.br.cleanup_strategy_positions

        def close(*a, **k):
            result = stop(*a, **k)
            if not self.venue.pos:
                self.legs = {}
            return result

        self.mp.setattr(self.br, "cleanup_strategy_positions", close)

    # -- the user ----------------------------------------------------------
    async def _settled(self):
        while async_utils._background_tasks:
            await asyncio.gather(*async_utils._background_tasks, return_exceptions=True)

    def _query(self, data, message=None):
        message = message or self.message

        async def edit(text, reply_markup=None, **_k):
            return await message.edit_text(text, reply_markup=reply_markup)

        return SimpleNamespace(id="q", data=data, message=message, edit_message_text=edit, answer=self._nothing,
                               from_user=SimpleNamespace(id=UID, username="u"), edit_message_reply_markup=self._nothing)

    def tap(self, *taps, message=None):
        """Tap these buttons one after another; what runs behind them ends before this returns."""
        async def go():
            for data in taps:
                query = self._query(data, message)
                await callbacks.handle_callback(
                    SimpleNamespace(callback_query=query, effective_user=query.from_user,
                                    effective_chat=SimpleNamespace(id=UID)), self.context)
            await self._settled()
        return self._run(go())

    def type(self, *texts):
        """Commands, or text typed at an open page, one after another."""
        update = SimpleNamespace(message=self.message, effective_user=SimpleNamespace(id=UID, username="u", language_code="en"),
                                 effective_chat=SimpleNamespace(id=UID))

        async def go():
            for text in texts:
                if text.startswith("/"):
                    await getattr(commands, "cmd_" + text[1:])(update, self.context)
                else:
                    self.taken = await router.typed(update, self.context, UID, text)
            await self._settled()
        return self._run(go())

    def _run(self, work):
        seen = len(self.log)
        asyncio.run(work)
        return self.log[seen:]

    @property
    def running(self):
        return json.loads(self.kv[f"strategy_bot:{UID}:{NET}"])["running"]


@pytest.fixture
def daily(monkeypatch):
    return Daily(monkeypatch)
