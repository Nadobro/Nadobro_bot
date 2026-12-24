"""Shared rig for the strategy-lifecycle tests: the REAL runtime / rail / stop /
close-all code over an in-memory bot_state, session table and venue."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

UID = 42
NET = "mainnet"
KEY = f"strategy_bot:{UID}:{NET}"
WALLET = "0x" + "a1" * 20
OTHER_WALLET = "0x" + "b2" * 20
PIDS = {"BTC": 2, "ETH": 4}
NAMES = {2: "BTC-PERP", 4: "ETH-PERP"}


class FakeVenue:
    def __init__(self, address: str = WALLET):
        self.main_address = address
        self.network = NET
        self.subaccount_hex = "0xparent"
        self.pos: dict[int, float] = {}
        self.orders: list[dict] = []
        self.closes: list[tuple] = []
        self.cancels: list[str] = []
        self.mid = 100.0
        self.positions_error: Exception | None = None

    def get_market_price(self, _pid, **_k):
        return {"mid": self.mid}

    def get_all_market_prices(self, *_a, **_k):
        return {}

    def get_balance(self):
        return {"exists": True, "balances": {0: 100000.0}}

    def get_all_open_orders(self, *_a, **_k):
        return [dict(o) for o in self.orders]

    def get_open_orders(self, pid, sender=None, refresh=False):
        return [o for o in self.orders if o["product_id"] == pid]

    def cancel_order(self, _pid, digest, sender=None):
        self.orders = [o for o in self.orders if o["digest"] != digest]
        self.cancels.append(digest)
        return {"success": True}

    def get_all_positions(self, **_k):
        if self.positions_error is not None:
            raise self.positions_error
        return [
            {"product_id": p, "signed_amount": a, "product_name": NAMES[p]}
            for p, a in self.pos.items() if a
        ]

    def place_market_order(self, pid, size, is_buy, **kwargs):
        self.closes.append((pid, size, bool(kwargs.get("reduce_only"))))
        left = self.pos.get(pid, 0.0) + (size if is_buy else -size)
        self.pos[pid] = left
        if abs(left) < 1e-12:
            self.pos.pop(pid)
        return {"success": True, "digest": f"0xclose{pid}"}


class Rig:
    def __init__(self, monkeypatch):
        from src.nadobro.models import database as mdb
        from src.nadobro.strategy import bot_runtime as br
        from src.nadobro.strategy import engine_runtime as er
        from src.nadobro.trading import live_session as ls
        from src.nadobro.trading import order_intents as oi
        from src.nadobro.trading import trade_service as ts
        from src.nadobro.users import settings_service as ss

        self.mp, self.br, self.er, self.ts, self.ls, self.mdb = monkeypatch, br, er, ts, ls, mdb
        self.kv: dict[str, str] = {}
        self.sessions: dict[int, dict] = {}
        self.notes: list[str] = []
        self.engine_stops: list[tuple] = []
        self.settings: dict = {}
        self.paused = False
        self.desk_plans: list[dict] = []
        self.foreign_fills: list[dict] = []
        self.own = 0.0          # the run's own tagged net, read only beside foreign fills
        self.venue = FakeVenue()
        self.user = SimpleNamespace(
            network_mode=SimpleNamespace(value=NET), main_address=WALLET, language="en",
        )
        self.snap = {
            "session_pnl": 0.0, "session_pnl_pct": 0.0, "session_pnl_net": 0.0,
            "session_pnl_pct_net": 0.0, "margin": 100.0,
        }
        p = monkeypatch.setattr
        p(br, "get_bot_state_raw", lambda k: self.kv.get(k))
        p(br, "set_bot_state", self._set)
        p(br, "query_all", self._query_all)
        p(br, "execute_returning", self._save_if_live, raising=False)
        p(br, "update_strategy_session", lambda sid, d: self.sessions[int(sid)].update(d))
        p(br, "insert_strategy_session", self._insert)
        p(br, "get_running_strategy_sessions", lambda u, n=None: [
            dict(r) for r in self.sessions.values() if r["status"] == "running"])
        p(br, "rollup_session_from_trades", lambda *a, **k: None)
        p(br, "increment_session_metrics", lambda *a, **k: None)
        p(mdb, "rollup_engine_session_pnl_funding", lambda *a, **k: None)
        p(mdb, "rollup_session_from_trades", lambda *a, **k: None)
        p(mdb, "get_strategy_session_by_id",
          lambda sid, **k: dict(self.sessions[int(sid)]) if int(sid) in self.sessions else None)
        p(mdb, "get_active_strategy_session_for_strategy", lambda u, n, s: next(
            (dict(r) for r in self.sessions.values()
             if r["strategy"] == s and r["status"] == "running"), None))
        p(mdb, "get_open_order_product_ids", lambda *a, **k: [])
        p(mdb, "get_open_position_product_ids", lambda *a, **k: [])
        p(mdb, "get_open_position_rows_for_product", lambda *a, **k: [])
        p(br, "is_trading_paused", lambda: self.paused)
        p("src.nadobro.trading.desk_store.list_active_plans", lambda *_a: list(self.desk_plans))
        p(br, "_notify", self._notify)
        p(ss, "get_strategy_settings", lambda u, s: (NET, dict(self.settings)))
        p(br, "get_strategy_settings", lambda u, s: (NET, dict(self.settings)))
        p(ss, "get_user_settings", lambda *a, **k: (NET, {"default_leverage": 3}))
        for m in (br, ts):
            p(m, "get_user", lambda u: self.user)
            p(m, "get_user_nado_client", lambda *a, **k: self.venue)
            p(m, "get_user_readonly_client", lambda *a, **k: self.venue)
            p(m, "get_product_id",
              lambda product, **k: PIDS.get(str(product).upper().replace("-PERP", "")))
        p(ts, "get_product_name", lambda pid, **k: NAMES.get(int(pid)))
        p(ts, "_order_sender_params", lambda *a, **k: [None])
        p(ts, "is_product_id_isolated_only", lambda *a, **k: False)
        p(ts, "_resolve_fill_data", lambda *a, **k: None)
        p(ts, "_get_post_fill_price", lambda *a, **k: 100.0)
        p(ts, "_record_close_in_db", lambda *a, **k: None)
        p(oi, "link_digest_intent", lambda *a, **k: True)
        p(ls, "_load_foreign_fills", lambda *a, **k: [dict(f) for f in self.foreign_fills])
        p(ls, "_load_own_base", lambda *a, **k: self.own)
        self.real_snapshot = ls.get_live_session_snapshot
        p(ls, "get_live_session_snapshot", lambda *a, **k: dict(self.snap))
        p(br, "_sweep_bot_trigger_orders_sync", lambda *a, **k: {"success": True, "cancelled": 0})

        async def _triggers(*_a, **_k):
            return True

        async def _engine_stop(*a, **_k):
            self.engine_stops.append(a)

        # Its database half is proven in tests/strategy/test_stop_during_open.py.
        p(br, "cleanup_after_late_cycle", lambda *a: br.cleanup_strategy_positions(*a), raising=False)
        p(br, "_sweep_session_triggers_async", _triggers)
        p(er.RUNTIME, "stop", _engine_stop)
        p(br, "get_product_max_leverage", lambda *a, **k: 50)
        p(br, "run_strategy_start_preflight", lambda *a, **k: (True, ""))
        monkeypatch.setenv("NADO_VENUE_STOP_ENABLED", "0")
        br._job_locks.clear()
        br._job_pending_payloads.clear()

    # -- storage -------------------------------------------------------------
    def _set(self, key, value):
        self.kv[key] = value if isinstance(value, str) else json.dumps(value)

    def _save_if_live(self, sql, params):
        """bot_runtime._save_state_if_live; the SQL itself is proven against real
        Postgres in tests/strategy/test_stop_during_cycle.py."""
        assert "UPDATE bot_state" in sql
        value, _now, key, session = params
        stored = json.loads(self.kv.get(key) or "{}")
        if stored.get("running") is not True or str(stored.get("strategy_session_id") or "") != session:
            return None
        self.kv[key] = value
        return {"key": key}

    def _query_all(self, _sql, params=()):
        prefix = str(params[0]).rstrip("%") if params else ""
        return [{"key": k, "value": v} for k, v in list(self.kv.items()) if k.startswith(prefix)]

    def _insert(self, data):
        sid = max(self.sessions, default=0) + 1
        self.sessions[sid] = {**data, "id": sid, "status": "running"}
        return sid

    async def _notify(self, _uid, text, **fmt):
        self.notes.append(text.format(**fmt) if fmt else text)

    # -- scenario ------------------------------------------------------------
    def state(self) -> dict:
        return json.loads(self.kv[KEY])

    def run_state(self, strategy="grid", product="BTC", *, session=1, session_status="running", **extra):
        self.sessions[session] = {
            "id": session, "user_id": UID, "network": NET, "strategy": strategy,
            "status": session_status, "product_id": PIDS.get(product), "product_name": product,
        }
        state = {
            "running": True, "boot_id": getattr(self.br, "BOOT_ID", None),
            "strategy": strategy, "product": product, "strategy_session_id": session, "sl_pct": 5.0, "tp_pct": 0.0,
            "notional_usd": 100.0, "interval_seconds": 60, **extra,
        }
        if strategy == "vol":
            state.setdefault("vol_market", "spot")
        self.kv[KEY] = json.dumps(state)
        return state

    def pnl(self, pct: float):
        self.snap.update(
            session_pnl=pct, session_pnl_pct=pct, session_pnl_net=pct, session_pnl_pct_net=pct,
        )

    async def job(self, **payload):
        return await self.br.handle_strategy_job(
            {"telegram_id": UID, "network": NET, "strategy": "grid", **payload})


@pytest.fixture
def rig(monkeypatch):
    return Rig(monkeypatch)
