"""The real engine cycle, trade recorder, venue sync, ledger, rail and Stop over a local
Postgres. Only the venue is fake: one netted position per market, shared with the user."""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from tests.engine._fake_client import FakeClient

UID, NET, PID, PRODUCT = 990_556, "mainnet", 2, "BTC"
WALLET = "0x" + "a6" * 20
OURS = 77                           # our builder id
_X18 = D(10) ** 18


class Venue(FakeClient):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.main_address, self.network, self.subaccount_hex = WALLET, NET, WALLET + "0" * 24
        self._n = itertools.count(int(time.time() * 1000) << 20)       # digests never repeat
        self.cost, self.log, self.triggers = D(0), [], {}
        self.trigger_digests, self.site_digests = set(), set()

    def _appendix(self, digest):
        """The flags the order was signed with: the bot's builder id is in its plain orders,
        not in its price triggers, and not in an order placed on the Nado site."""
        if digest in self.trigger_digests:
            return 1 | 1 << 12
        return 1 if digest in self.site_digests else OURS << 48 | 1

    def _fill(self, digest, buy, size, price):
        if size <= 0:
            return
        size, price = D(str(size)), D(str(price))
        signed = size if buy else -size
        left = self.pos + signed
        if self.pos * signed >= 0:
            self.cost += signed * price
        else:
            self.cost = left * (self.cost / self.pos if self.pos * left >= 0 else price)
        self.pos = left
        self.matches.append({
            "digest": digest, "base_filled": str(int(signed * _X18)),
            "quote_filled": str(int(-signed * price * _X18)), "fee": "0", "product_id": PID,
            "product_name": "BTC-PERP", "submission_idx": str(int(time.time() * 1000) * 1000 + len(self.matches)),
            "timestamp": int(time.time()), "isolated": False,
            "order": {"amount": str(int(signed * _X18)), "appendix": str(self._appendix(digest))}})
        self.log.append(("BUY" if buy else "SELL", float(size)))

    def get_all_positions(self, **_kw):
        if not self.pos:
            return []
        return [{"product_id": PID, "product_name": "BTC-PERP", "signed_amount": float(self.pos),
                 "amount": abs(float(self.pos)), "side": "LONG" if self.pos > 0 else "SHORT",
                 "price": float(self.cost / self.pos), "v_quote_balance": float(-self.cost)}]

    def get_candlesticks(self, *_a, **_kw):
        return []

    def get_balance(self, *_a, **_kw):
        return {"exists": True, "balances": {0: 100000.0}}

    def get_all_open_orders(self, *_a, **_kw):
        return [{"digest": d, "product_id": PID, "amount": o["size"], "price": o["price"],
                 "side": "BUY" if o["buy"] else "SELL"} for d, o in self.orders.items()]

    def get_open_orders(self, pid, refresh=False, sender=None):
        return self.get_all_open_orders() if int(pid) == PID else []

    def cancel_order(self, _pid, digest, sender=None):
        return {"success": self.orders.pop(digest, None) is not None}

    def get_all_market_prices(self, *_a, **_kw):
        return {"BTC": {"mid": self.mid}}

    async def get_trigger_orders(self, **_kw):
        return [{"order": {"digest": d, "product_id": PID}, "status": "waiting_price"} for d in self.triggers]

    async def cancel_trigger_orders(self, *, product_id, digests):
        for digest in digests:
            self.triggers.pop(digest, None)
        return {"success": True, "status": "success"}

    def _trigger(self, buy, size, price, reduce_only):
        digest = "0x%064x" % next(self._n)
        self.trigger_digests.add(digest)
        self.triggers[digest] = {"buy": buy, "size": round(float(size), 3), "px": float(price), "ro": reduce_only}
        return {"success": True, "digest": digest}

    async def place_entry_trigger_order(self, *, product_id, size, trigger_price, direction_is_buy, **_kw):
        return self._trigger(direction_is_buy, size, trigger_price, False)

    async def place_reduce_only_stop(self, *, product_id, close_size=None, size=None, stop_price=None,
                                     position_is_long=True, **_kw):
        return self._trigger(not position_is_long, close_size or size, stop_price, True)

    def move(self, mid):
        super().move(mid)
        for digest, t in sorted(self.triggers.items(), key=lambda kv: -abs(kv[1]["px"] - mid)):
            if (mid < t["px"]) if t["buy"] else (mid > t["px"]):
                continue
            self.triggers.pop(digest)
            if not t["ro"] or (self.pos < 0 if t["buy"] else self.pos > 0):
                self._fill(digest, t["buy"], self._capped(t["size"], t["ro"]), t["px"])


class SharedMarket:
    """One run on BTC-PERP; ``user_order`` is a position the user opens there by hand."""

    def __init__(self, monkeypatch, strategy, **settings):
        import src.nadobro.config as cfg
        from src.nadobro.db import execute, execute_returning, init_db
        from src.nadobro.engine import order_lifecycle
        from src.nadobro.engine.adapter import nado
        from src.nadobro.engine.adapter.nado import ProductMeta
        from src.nadobro.engine.executor_base import Executor
        from src.nadobro.strategy import bot_runtime as br, engine_runtime as er
        from src.nadobro.quant import user_analytics
        from src.nadobro.strategy import strategy_lifecycle as sl, strategy_registry as reg
        from src.nadobro.trading import engine_persistence as ep, live_session as ls, trade_service as ts
        from src.nadobro.users import settings_service as ss, user_service as us
        from src.nadobro.venue import nado_sync

        self.br, self.er, self.ls, self.ts, self.ns, self.execute = br, er, ls, ts, nado_sync, execute
        self.strategy, self.v, self.notes = strategy, Venue(half_spread=0.01, min_notional=1.0), []
        init_db()
        self.wipe()
        order_lifecycle.clear()

        # One clock for the process: cycles are 45s apart, and what happens last is "now".
        self.shift, real = -45.0 * 14, time.time
        p = monkeypatch.setattr
        p(time, "time", lambda: real() + self.shift)

        async def none(*_a, **_kw):
            return None

        async def notify(_uid, text, **fmt):
            self.notes.append(text.format(**fmt) if fmt else text)

        def client(*_a, **_kw):
            return self.v

        def product_id(product, **_kw):
            return PID if str(product).upper().removesuffix("-PERP") == PRODUCT else None

        meta = ProductMeta(PID, D("0.01"), D("0.001"), D(1), is_perp=True)
        user = SimpleNamespace(network_mode=SimpleNamespace(value=NET), main_address=WALLET, language="en",
                               telegram_id=UID)
        monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
        p(user_analytics, "our_builder_id", lambda *_a: OURS)
        self.on_the_site = False
        p(er, "RUNTIME", er._default_runtime())
        p(er, "build_product_meta_from_catalog", lambda _c: {PRODUCT: meta, "BTC-PERP": meta})
        p(er, "_maybe_apply_overlay", none)
        p(br, "is_process_worker_mode", lambda: True)
        p(br, "_notify", notify)
        p(ep.DbKillSwitchStore, "is_engaged", lambda *_a, **_kw: False)
        p(ep, "_resolve_engine_fill_product", lambda *_a: (PID, "BTC-PERP"))
        p(nado, "_OPEN_ORDERS_SNAP_TTL_S", 0.0)
        p(Executor, "BASE_BACKOFF", 0.0)
        for module in (br, ts, us):
            p(module, "get_user", lambda _u: user)
            for name in ("get_user_nado_client", "get_user_readonly_client"):
                if hasattr(module, name):
                    p(module, name, client)
        for module in (br, ts, sl, cfg):
            if hasattr(module, "get_product_id"):
                p(module, "get_product_id", product_id)
            if hasattr(module, "get_product_name"):
                p(module, "get_product_name", lambda _p, **_kw: "BTC-PERP")
        p(ts, "_order_sender_params", lambda *_a, **_kw: [None])
        for name in ("is_product_id_isolated_only", "is_product_isolated_only"):
            p(ts, name, lambda *_a, **_kw: False)
        for name in ("_resolve_fill_data", "_enqueue_fill_sync", "update_trade_stats"):
            p(ts, name, lambda *_a, **_kw: None)
        p(ts, "_POSITION_SETTLE_SECONDS", 0.0)
        settings = {"notional_usd": 1000.0, "cycle_notional_usd": 1000.0, "levels": 4,
                    "rgrid_chop_stand_down": False, **settings}
        p(ss, "get_user_settings", lambda *_a, **_kw: (NET, {"default_leverage": 3}))
        for module in (ss, br):
            p(module, "get_strategy_settings", lambda *_a: (NET, dict(settings)))

        self.sid = execute_returning(
            "INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, status) "
            "VALUES (%s, %s, 2, 'BTC', 'mainnet', now() - interval '15 minutes', 'running') RETURNING id",
            (UID, strategy))["id"]
        self.state = {
            **br._default_state(), **reg.SETTINGS_STRATEGY_DEFAULTS[strategy], "strategy": strategy,
            "running": True, "product": PRODUCT, "leverage": 5.0, "pair_max_leverage": 50.0,
            "strategy_session_id": self.sid, "runs": 1, "wallet_address": WALLET, "sl_pct": 0.0, "tp_pct": 0.0,
            "rgrid_stop_loss_pct": 0.0, "rgrid_take_profit_pct": 0.0, "boot_id": br.BOOT_ID, **settings}
        br._save_state(UID, NET, self.state)

    def wipe(self):
        for table in ("trades_mainnet", "strategy_sessions", "positions", "engine_position_hold"):
            self.execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        self.execute("DELETE FROM bot_state WHERE key LIKE %s", (f"%{UID}%",))

    @property
    def pos(self) -> float:
        return round(float(self.v.pos), 6)

    @property
    def run_own(self) -> float:
        """The run's own position by the order tags."""
        ledger = self.ls.foreign_ledger(UID, NET, self._session())
        return round(ledger[2] if ledger[0] else self.ls._load_own_base(self.sid, UID, NET, PID), 6)

    def _session(self):
        from src.nadobro.db import query_one

        return dict(query_one("SELECT * FROM strategy_sessions WHERE id = %s", (self.sid,)))

    def sync(self):
        self.ns._write_matches(UID, NET, [dict(m) for m in self.v.matches])

    async def cycle(self, n=1):
        for _ in range(n):
            self.shift += 45
            out = await self.er.run_engine_cycle(UID, NET, self.state, self.v, self.v.mid, PRODUCT, PID)
            self.out = out
            self.state.update({k: out[k] for k in (
                "grid_net_base", "dgrid_venue_baseline", "grid_trigger_digests", "grid_stop_digest") if k in out})
            self.sync()
            await self.rail()

    async def rail(self):
        self.br._runtime_loop = asyncio.get_running_loop()
        return await self.br._run_sltp_safety_rails(UID, NET, self.state, self.strategy, PRODUCT, self.v)

    async def go_long(self, fills=2):
        await self.cycle(2)
        for _ in range(fills):
            entries = [o["price"] for o in self.v.resting("BUY")]
            self.v.move(max(entries) if entries else min(
                t["px"] for t in self.v.triggers.values() if t["buy"] and not t["ro"]))
            await self.cycle()
        assert self.pos > 0 and self.run_own == pytest.approx(self.pos), (self.pos, self.run_own, self.out)
        return self.pos

    def user_order(self, base):
        """A market order of the user's, recorded the way the bot records one; one placed
        ``on_the_site`` is only seen on the venue."""
        if self.on_the_site:
            digest = "0x%064x" % next(self.v._n)
            self.v.site_digests.add(digest)
            self.v._fill(digest, base > 0, abs(base), self.v.mid)
            return self.sync()
        digest = self.v.place_market_order(PID, abs(base), base > 0)["digest"]
        self.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s,'filled',%s::jsonb,%s)",
                     (f"t:{digest}", json.dumps({"source": "manual", "product_id": PID}), digest))
        self.execute(
            "INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
            "fill_price, status, order_digest, source, filled_at, created_at) VALUES "
            "(%s, 2, 'BTC-PERP', 'MARKET', %s, %s, %s, %s, %s, 'filled', %s, 'manual', to_timestamp(%s), to_timestamp(%s))",
            (UID, "long" if base > 0 else "short", abs(base), abs(base), self.v.mid, self.v.mid, digest,
             time.time(), time.time()))
        self.sync()

    async def close_by_hand(self, size=None):
        res = await asyncio.to_thread(self.ts.close_position, UID, PRODUCT, size, network=NET)
        assert res["success"], res
        self.sync()

    async def stop(self):
        self.br._runtime_loop = asyncio.get_running_loop()
        self.br._save_state(UID, NET, self.state)
        return await asyncio.to_thread(self.br.stop_user_bot, UID)
