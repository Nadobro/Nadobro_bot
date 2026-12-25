"""One user's whole way through the bot: real buttons, messages and commands, the real settings,
start, stop rails, close, fill records and results over the local Postgres. Only Telegram, the
Nado account, the product list and the trading engine (which would place the orders) are fakes."""
from __future__ import annotations

import asyncio
import functools
import itertools
import json
import re
import time
from html import unescape
from types import SimpleNamespace

import pytest
from tests.handlers.taps_rig import BTC, swap


def _load_everything():
    """A module that is first imported while the fakes are in place would keep them."""
    import pkgutil
    from importlib import import_module

    import src.nadobro as bot

    for module in pkgutil.walk_packages(bot.__path__, "src.nadobro."):
        import_module(module.name)


UID = 990_771_001
WALLET, SIGNER = "0x" + "d7" * 20, "0x" + "e8" * 20
FEE = 0.00043                                   # of every fill, as the stop loss counts the close
X18 = 10 ** 18
NAMES = {1: "KBTC", 2: "BTC-PERP", 3: "WETH", 4: "ETH-PERP"}


class Nado:
    """One account. Every order fills at once at the price now."""

    def __init__(self):
        self.main_address, self.network, self.subaccount_hex = WALLET, "mainnet", WALLET + "0" * 24
        self.price = {1: 100_000.0, 2: 100_000.0, 3: 4_000.0, 4: 4_000.0}
        self.coins, self.pos, self.paid = {0: 5_000.0}, {}, {}
        self.fees: dict[int, float] = {}        # that are still in ``paid``
        self.fills: list[dict] = []
        self.sent: list[tuple] = []
        self.resting: list[dict] = []
        self.down = False
        self._n = itertools.count(time.time_ns())

    def _up(self):
        if self.down:
            raise RuntimeError("no answer")

    def fill(self, pid, base):
        price, fee, digest = self.price[pid], abs(base) * self.price[pid] * FEE, f"0x{next(self._n):064x}"
        if pid in (1, 3):
            self.coins[pid] = self.coins.get(pid, 0.0) + base
            self.coins[0] -= base * price + fee
        else:
            self.pos[pid] = round(self.pos.get(pid, 0.0) + base, 9)
            self.paid[pid] = self.paid.get(pid, 0.0) - base * price - fee
            self.fees[pid] = self.fees.get(pid, 0.0) + fee
            if not self.pos[pid]:
                self.coins[0] += self.paid.pop(pid)
                self.pos.pop(pid)
                self.fees.pop(pid)
        self.fills.append({
            "submission_idx": str(next(self._n)), "product_id": pid, "product_name": NAMES[pid], "digest": digest,
            "base_filled": str(round(base * 1e9) * 10 ** 9), "quote_filled": str(round((-base * price - fee) * 1e9) * 10 ** 9),
            "fee": str(round(fee * X18)), "timestamp": int(time.time()), "isolated": False,
            "order": {"digest": digest, "amount": str(round(base * 1e9) * 10 ** 9), "appendix": "1"}})
        self.last = {"digest": digest, "fill_size": abs(base), "fill_price": price, "price": price, "fee": fee,
                     "fill_fee": fee, "original_amount": base, "product_id": pid, "is_filled": True, "builder_fee": 0.0}
        return digest

    def order(self, digest):
        for f in self.fills:
            if f["digest"] == digest:
                base, fee = int(f["base_filled"]) / X18, int(f["fee"]) / X18
                price = abs((int(f["quote_filled"]) / X18 + fee) / base)
                return {**self.last, "digest": digest, "fill_size": abs(base), "fill_price": price, "price": price,
                        "fee": fee, "fill_fee": fee, "original_amount": base, "product_id": f["product_id"]}
        return None

    # -- what the client is asked ----------------------------------------------
    def get_balance(self, *_a, **_k):
        self._up()
        return {"exists": True, "balances": dict(self.coins)}

    def get_market_price(self, pid, **_k):
        self._up()
        return {"bid": self.price[int(pid)], "ask": self.price[int(pid)], "mid": self.price[int(pid)]}

    def get_all_market_prices(self, *_a, **_k):
        return {NAMES[p].removesuffix("-PERP"): {"bid": x, "ask": x, "mid": x} for p, x in self.price.items() if p in (2, 4)}

    def get_funding_rate(self, *_a, **_k):
        return {"funding_rate": 0.0003}

    def get_all_funding_rates(self, *_a, **_k):
        return {2: {"funding_rate": 0.0003}, 4: {"funding_rate": 0.0002}}

    def get_product_min_notional_usd(self, *_a, **_k):
        return 100.0

    def get_all_positions(self, *_a, **_k):
        self._up()
        return [{"product_id": p, "product_name": NAMES[p], "amount": abs(b), "signed_amount": b,
                 "side": "LONG" if b > 0 else "SHORT", "price": abs(self.paid[p] / b), "v_quote_balance": self.paid[p]}
                for p, b in self.pos.items()]

    def get_open_orders(self, *_a, **_k):
        self._up()
        return [dict(o) for o in self.resting]

    get_all_open_orders = get_open_orders

    async def get_trigger_orders(self, *_a, **_k):
        self._up()
        return []

    list_trigger_orders = get_trigger_orders

    def verify_linked_signer(self, *_a, **_k):
        return {"verified": True}

    def cancel_product_orders(self, pids, *_a, **_k):
        self._up()
        gone = {int(p) for p in (pids if isinstance(pids, (list, tuple, set)) else [pids])}
        self.resting = [o for o in self.resting if o["product_id"] not in gone]
        return {"success": True}

    def place_market_order(self, pid, size, is_buy, **k):
        self._up()
        base = float(size) if is_buy else -float(size)
        if k.get("reduce_only"):
            held = self.pos.get(pid, 0.0)
            base = max(-abs(held), min(abs(held), base))
        self.sent.append((pid, base))
        return {"success": True, "digest": self.fill(pid, base), "price": self.price[pid]}

    def place_limit_order(self, pid, size, price, is_buy=True, **k):
        if price >= self.price[pid] if is_buy else price <= self.price[pid]:
            return self.place_market_order(pid, size, is_buy, **k)
        self._up()
        digest = f"0x{next(self._n):064x}"
        self.resting.append({"product_id": pid, "digest": digest, "amount": size if is_buy else -size, "price": price,
                             "side": "LONG" if is_buy else "SHORT", "product_name": NAMES[pid]})
        return {"success": True, "digest": digest, "price": price}

    place_order = place_limit_order

    def cancel_order(self, _pid, digest, **_k):
        self._up()
        self.resting = [o for o in self.resting if o["digest"] != digest]
        return {"success": True}


class Chat:
    def __init__(self, mp):
        self.log: list[tuple[str, str, dict]] = []       # how, words, {button: callback}
        self.bot = SimpleNamespace(send_message=self._sent("new"), send_photo=self._sent("photo"),
                                   delete_message=self._done)
        self.context = SimpleNamespace(user_data={}, bot=self.bot, args=[], application=SimpleNamespace(bot_data={}))
        self.nado = Nado()

    @staticmethod
    async def _done(**_k):
        return True

    def _sent(self, how):
        async def send(chat_id=None, text="", photo=None, caption="", reply_markup=None, **_k):
            assert chat_id == UID
            return self.draw(how, text or caption, reply_markup)
        return send

    def draw(self, how, text, markup):
        keys = {b.text: b.callback_data or b.url for row in getattr(markup, "inline_keyboard", ()) or () for b in row}
        self.log.append((how, unescape(re.sub(r"<[^>]+>", "", text or "")), keys))
        return Message(self, photo=how == "photo")


class Message:
    chat_id, message_id = UID, 5

    def __init__(self, chat, text=None, photo=None):
        self._chat, self.text = chat, text
        self.photo = [SimpleNamespace(file_id="picture")] if photo else None
        self.chat = SimpleNamespace(id=UID, type="private", send_action=self._nothing)

    async def _nothing(self, *_a, **_k):
        return True

    delete = _nothing

    async def edit_text(self, text, reply_markup=None, **_k):
        return self._chat.draw("edit", text, reply_markup)

    async def reply_text(self, text, reply_markup=None, **_k):
        return self._chat.draw("new", text, reply_markup)

    async def reply_photo(self, photo=None, caption="", reply_markup=None, **_k):
        return self._chat.draw("photo", caption, reply_markup)


class Journey(Chat):
    def __init__(self, mp, *, connected=True, language="en"):
        super().__init__(mp)
        _load_everything()
        from src.nadobro import config
        from src.nadobro.db import execute
        from src.nadobro.handlers import account
        from src.nadobro.handlers.taps import bots, copying, endings, market_maker, stopping
        from src.nadobro.quant import liquidation  # noqa: F401 - loaded before the catalog is replaced
        from src.nadobro.strategy import bot_runtime, engine_runtime, run_endings
        from src.nadobro.portfolio import pnl_card_type_a, pnl_card_type_b
        from src.nadobro.trading import copy_service, trade_service
        from src.nadobro.users import user_service
        from src.nadobro.venue import nado_archive, nado_sync, product_catalog

        self.br, self.sync, self.execute, self.mp = bot_runtime, nado_sync, execute, mp
        self.copies, self.trader = copy_service, {}      # what the copied trader holds: {product id: signed size}
        self.wipe()
        execute("INSERT INTO users (telegram_id, telegram_username, main_address, linked_signer_address, "
                "encrypted_linked_signer_pk, language, network_mode) VALUES (%s, 'journey', %s, %s, %s, %s, 'mainnet')",
                (UID, *((WALLET, SIGNER, "sealed") if connected else (None, None, None)), language))
        if connected:
            execute("INSERT INTO bot_state (key, value) VALUES (%s, %s)",
                    (f"onboarding_v2:{UID}", json.dumps({"tos_accepted": True, "language": language})))
        user_service.invalidate_user_cache(UID)
        nado_sync.clear_cache(UID)
        for held in (bots._quotes, bots._starting, account._figures, account._jobs, copying._starting,
                     copying._stopping, copying._paused_here, stopping._stopping, stopping._last_all,
                     stopping._progress, market_maker._prices, market_maker._looking, bot_runtime._last_start_facts,
                     bot_runtime._job_locks):
            held.clear()

        p = mp.setattr
        for name in ("get_user_nado_client", "get_user_readonly_client"):
            swap(mp, user_service, name, lambda *_a, **_k: self.nado)
        swap(mp, user_service, "has_mode_private_key", lambda *_a: True)
        p(product_catalog, "get_catalog", lambda *a, **k: product_catalog._build_static_catalog())
        p(product_catalog, "get_spot_catalog", lambda *a, **k: product_catalog._build_static_spot_catalog())
        for name in ("get_spot_min_notional_usd", "get_product_min_quote_notional_usd"):
            swap(mp, product_catalog, name, lambda *a, **k: 100.0)
        for name in ("get_spot_taker_fee_rate", "get_product_taker_fee_rate"):
            swap(mp, product_catalog, name, lambda *a, **k: 0.00035)
        for name in ("get_spot_maker_fee_rate", "get_product_maker_fee_rate"):
            swap(mp, product_catalog, name, lambda *a, **k: 0.00008)
        for name in ("get_product_metadata", "get_spot_metadata"):
            row = getattr(product_catalog, name)
            swap(mp, product_catalog, name, lambda *a, row=row, **k: {
                **(row(*a, **k) or {}), "size_increment_x18": X18 // 10_000, "price_increment_x18": X18 // 10})
        swap(mp, config, "get_nado_builder_routing_config", lambda *_a: (1, 10))
        swap(mp, config, "list_volume_spot_product_names", lambda **_k: ["KBTC", "WETH"])
        swap(mp, config, "get_dn_products", lambda **_k: ["BTC", "ETH"])
        pairs = {"BTC": BTC, "ETH": {**BTC, "spot_product_id": 3, "perp_product_id": 4, "spot_symbol": "WETH",
                                     "perp_symbol": "ETH-PERP"}}
        swap(mp, product_catalog, "get_dn_pair", lambda product, **_k: dict(pairs.get(str(product).upper(), {})))
        swap(mp, config, "get_dn_pair", lambda product, **_k: dict(pairs.get(str(product).upper(), {})))
        swap(mp, config, "get_spot_product_id", lambda product, **_k: 3 if str(product).upper() in ("WETH", "ETH") else 1)
        swap(mp, nado_archive, "query_order_by_digest", lambda _n, digest, *_a, **_k: self.nado.order(digest))
        swap(mp, nado_archive, "query_orders_by_digests",
             lambda _n, digests, **_k: {d: self.nado.order(d) for d in digests if self.nado.order(d)})
        p(trade_service, "_POSITION_SETTLE_SECONDS", 0.0, raising=False)
        p(trade_service, "_enqueue_fill_sync", lambda *_a, **_k: None)
        p(nado_sync, "sync_user", self._sync)
        p(nado_sync, "mark_user_active", lambda *_a: None)
        p(nado_sync, "record_new_fills", lambda *_a, **_k: bool(self._write()) or True)

        async def cycle(*_a, **_k):
            return {"success": True, "action": "engine_ticked"}

        async def quiet(*_a, **_k):
            return True

        p(engine_runtime, "run_engine_cycle", cycle)
        p(bot_runtime, "_ensure_task", lambda *_a: None)
        p(bot_runtime, "_sweep_bot_trigger_orders_sync", lambda *a, **k: {"success": True, "cancelled": 0})
        p(bot_runtime, "_sweep_session_triggers_async", quiet)
        p(bot_runtime, "_notify", self._notice)
        p(endings, "_FILLS_WAIT", (0,))
        p(bots, "READ_SECONDS", 120.0)
        mp.setenv("NADO_VENUE_STOP_ENABLED", "0")
        mp.setattr("src.nadobro.core.user_rate_limit.check_rate_limit", lambda *_a, **_k: (True, 0.0))
        run_endings.set_sender(functools.partial(endings.report, self.bot))
        copy_service.set_ending_sender(functools.partial(copying.report, self.bot))
        p(copy_service, "_load_leader_position_map", self._trader)
        p(copy_service, "_leader_read_is_trustworthy", lambda *_a: True)
        self.cards = []                                  # the figures of every PnL card that was drawn
        for kind, draw in (("a", pnl_card_type_a), ("b", pnl_card_type_b)):
            real = getattr(draw, f"generate_type_{kind}_card")
            p(draw, f"generate_type_{kind}_card", lambda data, real=real: (self.cards.append(data), real(data))[1])
        self.endings = run_endings

    def wipe(self):
        for held in (self.copies._PENDING_MAKER_OPENS, self.copies._ROW_ORDERS, self.copies._EXTERNAL_CLOSE_SUSPECTS,
                     self.copies._TP_BREACH_FIRST_SEEN, self.copies._OPEN_PNL, self.copies._NOTICES):
            held.clear()
        self.execute("DELETE FROM bot_state WHERE key IN ('copy_pending_maker_opens', 'copy_row_orders')")
        for table in ("trades_mainnet", "strategy_sessions", "positions", "copy_positions", "copy_mirrors"):
            self.execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        self.execute("DELETE FROM users WHERE telegram_id = %s", (UID,))
        self.execute("DELETE FROM bot_state WHERE key LIKE %s", (f"%{UID}%",))

    async def _notice(self, _uid, text, **fmt):
        self.log.append(("notice", text.format(**fmt) if fmt else text, {}))

    # -- the account read --------------------------------------------------------
    def _write(self):
        return self.sync._write_matches(UID, "mainnet", [dict(f) for f in self.nado.fills])

    def _gain(self, pid):
        """Of an open position, by the price alone."""
        n = self.nado
        return n.pos[pid] * n.price[pid] + n.paid[pid] + n.fees[pid]

    async def _sync(self, *_a, **_k):
        from datetime import datetime, timezone

        from src.nadobro.quant.portfolio_calculator import positions_from_account_summary

        self.nado._up()
        n = self.nado
        await asyncio.to_thread(self._write)
        found = positions_from_account_summary({"cross_positions": [{
            "product_id": pid, "symbol": NAMES[pid], "position_size": str(b), "notional_value": str(abs(b) * n.price[pid]),
            "avg_entry_price": str(abs((n.paid[pid] + n.fees[pid]) / b)), "est_pnl": str(self._gain(pid)),
            "unsettled": str(b * n.price[pid] + n.paid[pid]), "margin_used": "200", "leverage": "5"}
            for pid, b in n.pos.items()]})
        await asyncio.to_thread(self.sync._write_positions, UID, "mainnet", [x.to_dict() for x in found])
        rows = [{"product_id": pid, "symbol": NAMES[pid], "amount": b, "is_long": b > 0,
                 "notional_value": abs(b) * n.price[pid], "est_pnl": self._gain(pid)} for pid, b in n.pos.items()]
        total = sum(v * n.price.get(p, 1.0) for p, v in n.coins.items()) + sum(
            b * n.price[pid] + n.paid[pid] for pid, b in n.pos.items())
        snapshot = {
            "user_id": UID, "network": "mainnet", "summary": {"x": 1}, "positions": rows, "positions_unknown": False,
            "open_orders": [], "open_orders_unknown": False, "trigger_orders_unknown": False, "equity": {"total": total},
            "spot_balances": dict(n.coins), "last_sync": datetime.now(timezone.utc), "monotonic_ts": time.time()}
        self.sync.set_cached_snapshot(UID, "mainnet", snapshot)
        return snapshot

    # -- the bot -------------------------------------------------------------------
    @property
    def state(self):
        return self.br._load_state(UID, "mainnet")

    @property
    def run_id(self):
        return int(self.state["strategy_session_id"])

    def bot_buys(self, pid, base):
        """The engine's own order, tagged as it tags them."""
        digest = self.nado.fill(pid, base)
        self.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s, 'filled', %s::jsonb, %s)",
                     (f"t:{digest}", json.dumps({"source": "strategy", "strategy_session_id": self.run_id,
                                                 "product_id": pid}), digest))
        self._write()

    def look(self, **payload):
        """The scheduler's look at the stop loss and the take profit."""
        async def go():
            await self.br.handle_strategy_job({"telegram_id": UID, "network": "mainnet",
                                               "strategy": self.state["strategy"], "safety_only": True, **payload})
        return self._run(go)

    def poll(self):
        """One look of copy trading at the trader."""
        return self._run(self.copies._poll_all_mirrors)

    def _trader(self, *_a):
        return {pid: {"product_id": pid, "side": "LONG" if b > 0 else "SHORT", "size": abs(b), "leverage": 5.0,
                      "entry_price": self.nado.price[pid], "unrealized_pnl": 0.0, "tp_price": None, "sl_price": None}
                for pid, b in self.trader.items()}

    def later(self):
        """Some time passes: what was read is no longer fresh."""
        from src.nadobro.handlers import account

        account._figures.clear()
        account._jobs.clear()
        self.sync.clear_cache(UID)

    # -- the user --------------------------------------------------------------------
    def _run(self, action):
        seen = len(self.log)

        async def everything():
            self.br._runtime_loop = asyncio.get_running_loop()
            await action()
            while rest := asyncio.all_tasks() - {asyncio.current_task()}:
                await asyncio.gather(*rest)

        asyncio.run(everything())
        return self.log[seen:]

    def tap(self, label):
        """The button of the newest message with this label, or this callback."""
        from src.nadobro.handlers import callbacks

        keys = self.log[-1][2] if self.log else {}
        data = keys.get(label) or next((d for text, d in keys.items() if text.startswith(label)), None) or label
        assert ":" in data, f"no button {label!r}: {keys}"
        message = Message(self, photo=bool(self.log and self.log[-1][0] == "photo"))

        async def answer(*_a, **_k):
            return True

        query = SimpleNamespace(id="q", data=data, message=message, answer=answer, edit_message_text=message.edit_text,
                                edit_message_reply_markup=answer, from_user=SimpleNamespace(id=UID, username="journey"))
        return self._run(lambda: callbacks.handle_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user, effective_chat=message.chat), self.context))

    def say(self, text):
        from src.nadobro.handlers import commands, messages

        update = SimpleNamespace(
            message=Message(self, text), callback_query=None, effective_chat=SimpleNamespace(id=UID),
            effective_user=SimpleNamespace(id=UID, username="journey", first_name="J", language_code="en"))
        if text.startswith("/"):
            return self._run(lambda: getattr(commands, "cmd_" + text[1:])(update, self.context))
        return self._run(lambda: messages.handle_message(update, self.context))

    @property
    def text(self):
        return self.log[-1][1]

    @property
    def keys(self):
        return self.log[-1][2]


@pytest.fixture
def journey(monkeypatch):
    from src.nadobro.db import init_db

    init_db()
    made = []

    def start(**how):
        made.append(Journey(monkeypatch, **how))
        return made[-1]

    yield start
    for one in made:
        one.endings.set_sender(None)
        one.copies.set_ending_sender(None)
        one.wipe()
