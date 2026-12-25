"""Copy trading against a small fake venue. Everything between the poll and the order
functions is real; only the database rows, the venue client and the two order functions
are faked."""

from __future__ import annotations

import asyncio
import copy
import itertools
import time
from types import SimpleNamespace

from src.nadobro.strategy import bot_runtime
from src.nadobro.trading import copy_service as cs

USER = 4242
WALLET_A = "0x" + "a" * 40
WALLET_B = "0x" + "b" * 40
MIN_NOTIONAL = 100.0


class Venue:
    """One wallet: positions, resting orders, and a market with a $100 minimum that
    raises a smaller order to it, as the real client does."""

    def __init__(self):
        self.mid = {1: 100.0, 2: 100.0, 3: 100.0}
        self.pos: dict[int, float] = {}
        self.resting: list[dict] = []
        self.cancels: list[str] = []
        self.cancel_result: dict = {"success": True}
        self.entry = None               # the account's entry price, for its unrealized PnL

    def get_market_price(self, pid, **_k):
        m = self.mid[int(pid)]
        return {"mid": m, "bid": m, "ask": m}

    def get_all_positions(self, **_k):
        return [
            {"product_id": p, "amount": abs(s), "signed_amount": s, "price": self.mid[p],
             "side": "LONG" if s > 0 else "SHORT",
             "unrealized_pnl": (self.mid[p] - self.entry) * s if self.entry else 0.0}
            for p, s in self.pos.items() if s
        ]

    def get_open_orders(self, pid, refresh=False, **_k):
        return [dict(o) for o in self.resting if o["product_id"] == int(pid)]

    def cancel_order(self, _pid, digest, **_k):
        self.cancels.append(digest)
        if self.cancel_result.get("success"):
            self.resting = [o for o in self.resting if o["digest"] != digest]
        return dict(self.cancel_result)


class Killed(BaseException):
    """The process ends here."""


class Rig:
    def __init__(self, mp):
        self.mp = mp
        self.venue = Venue()
        self.linked = WALLET_A
        self.mirror = {
            "id": 5, "user_id": USER, "trader_id": 9, "network": "mainnet", "active": True,
            "paused": False, "stop_requested": False, "margin_per_trade": 500.0,
            "max_leverage": 1.0, "cumulative_stop_loss_pct": 0.0,
            "cumulative_take_profit_pct": 0.0, "total_allocated_usd": 500.0,
            "cumulative_pnl": 0.0, "follower_address": WALLET_A,
        }
        self.rows: list[dict] = []
        self.market: list[dict] = []
        self.maker: list[dict] = []
        self.notes: list[str] = []
        self.endings: list[tuple] = []  # results: (closed by, position), None for the whole copy
        self.draws_results = False      # False: the service sends its short text
        self.saved: dict[str, dict] = {}   # bot_state
        self.blocks: set[tuple[int, str]] = set()
        self.archive: dict[str, dict] = {}
        self.fill_ratio = 1.0           # share of a market order that fills
        self.maker_reply = None         # overrides the maker order's answer
        self.lose = None                # market orders without a reply: "filled" or "dropped"
        self.archive_silent = False     # market orders are answered without what they filled
        self.killed = False             # the process dies before a market order's reply
        self.reject_flat = False        # the venue refuses a reduce-only order on a flat account
        self.strategy = {"running": False}
        self._ids = itertools.count(1)

        async def inline(fn, *a, **k):
            return fn(*a, **k)

        async def note(_uid, text, reply_markup=None):
            self.notes.append(text)

        async def ending(mirror, closed_by, position_id=None):
            self.endings.append((closed_by, position_id))
            return self.draws_results

        def p(name, value):
            mp.setattr(cs, name, value, raising=False)

        p("run_blocking", inline)
        p("_notify_user", note)
        p("_tell_ending", ending)
        p("get_user", lambda _u: SimpleNamespace(
            main_address=self.linked, linked_signer_address="0xsigner", language="en"))
        p("get_user_nado_client", lambda _u, network=None: self.venue)
        p("is_trading_paused", lambda: False)
        p("_archive_reads_unreliable", lambda _n: False)
        p("get_product_name", lambda pid, network=None: f"P{pid}-PERP")
        p("get_product_max_leverage", lambda *_a, **_k: 20.0)
        p("get_product_min_quote_notional_usd", lambda *_a, **_k: MIN_NOTIONAL)
        p("get_copy_mirror", lambda _m: dict(self.mirror))
        p("get_open_copy_positions", lambda _m: [dict(r) for r in self.rows if r["status"] == "open"])
        p("insert_copy_position", self._insert)
        p("close_copy_position", self._close)
        p("reduce_copy_position", self._reduce)
        p("grow_copy_position", self._grow)
        p("update_mirror_accounting", lambda *_a, **_k: None)
        p("set_mirror_unrealized", lambda *_a: None)
        p("_finalize_mirror_session", lambda *_a: None)
        p("auto_stop_mirror", lambda _m, _why: self.mirror.update(active=False, stop_requested=False))
        p("get_user_active_mirrors_v2", lambda _u, network=None: [dict(self.mirror)] if self.mirror["active"] else [])
        p("stop_copy_mirror", lambda _m: self.mirror.update(active=False, stop_requested=False))
        p("request_copy_mirror_stop", lambda _m, why=None: self.mirror.update(
            active=True, stop_requested=True, paused=False, auto_stopped_reason=why))
        p("resume_copy_mirror", lambda _m: self.mirror.update(paused=False))
        p("set_mirror_follower", lambda _m, a: self.mirror.update(follower_address=a))
        p("get_reentry_blocks", lambda _m: [{"product_id": a, "side": b} for a, b in self.blocks])
        p("clear_reentry_block", lambda _m, pid: self.blocks.difference_update(
            {b for b in self.blocks if b[0] == pid}))
        p("set_bot_state", lambda k, v: self.saved.update({k: copy.deepcopy(v)}))
        p("get_bot_state", lambda k: copy.deepcopy(self.saved.get(k)))
        p("execute_market_order", self._market_order)
        p("execute_limit_order", self._limit_order)
        p("query_orders_by_digests", lambda _n, ds, **_k: {d: self.archive[d] for d in ds if d in self.archive})
        p("query_order_by_digest", lambda _n, d, *_a: self.archive.get(d))
        mp.setattr(bot_runtime, "_load_state", lambda _u, _n: dict(self.strategy))
        p("MAKER_FILL_WAIT_SECONDS", 0.0)
        p("EXTERNAL_CLOSE_CONFIRM_SECONDS", 0.0)

    # -- database -------------------------------------------------------------
    def row(self, pid, size, *, entry=100.0, side="long", leader=10.0, leverage=1.0):
        r = {"id": next(self._ids), "product_id": pid, "product_name": f"P{pid}-PERP",
             "side": side, "size": size, "entry_price": entry, "leverage": leverage,
             "leader_size": leader, "status": "open"}
        self.rows.append(r)
        self.venue.pos[pid] = self.venue.pos.get(pid, 0.0) + (size if side == "long" else -size)
        return r

    def _find(self, rid):
        return next(r for r in self.rows if r["id"] == rid)

    def _insert(self, data):
        r = {**data, "id": next(self._ids), "status": "open"}
        self.rows.append(r)
        return r["id"]

    def _close(self, rid, pnl=0.0, reason="", block_reentry=False):
        r = self._find(rid)
        r.update(status="closed", reason=reason)
        if block_reentry:
            self.blocks.add((r["product_id"], r["side"]))

    def _reduce(self, rid, size, leader, pnl=0.0):
        self._find(rid).update(size=size, leader_size=leader)

    def _grow(self, rid, size, entry, leader):
        self._find(rid).update(size=size, entry_price=entry, leader_size=leader)

    # -- orders ---------------------------------------------------------------
    def _market_order(self, **k):
        self.market.append(k)
        pid = int(k["product"].removeprefix("P"))
        price = self.venue.mid[pid]
        sent = max(k["size"], MIN_NOTIONAL / price)
        held = self.venue.pos.get(pid, 0.0)
        fill = sent * self.fill_ratio if self.lose != "dropped" else 0.0
        if k.get("reduce_only"):
            fill = min(fill, abs(held))
            if self.reject_flat and not held:
                return {"success": False, "error": "reduce only would increase position"}
        self.venue.pos[pid] = held + (fill if k["is_long"] else -fill)
        if self.killed:
            raise Killed
        if self.lose:
            return {"success": False, "outcome_unknown": True, "digest": "0xlostioc", "size": sent,
                    "accepts_until": time.time() + 60, "error": "timed out"}
        return {"success": True, "price": price, "fee": 0.01, "digest": "0xioc",
                "size": k["size"], "sent_size": sent, **({} if self.archive_silent else {"fill_size": fill})}

    def _limit_order(self, **k):
        self.maker.append(k)
        if self.maker_reply is not None:
            return self.maker_reply(k)
        pid = int(k["product"].removeprefix("P"))
        size = max(k["size"], MIN_NOTIONAL / k["price"])
        digest = f"0xm{len(self.maker)}"
        self.fill(digest, size, size, k["price"])
        self.venue.pos[pid] = self.venue.pos.get(pid, 0.0) + (size if k["is_long"] else -size)
        return {"success": True, "digest": digest}

    def fill(self, digest, filled, original, price=100.0):
        self.archive[digest] = {"fill_size": filled, "original_amount": original, "digest": digest,
                                "fill_price": price, "fee": 0.0, "builder_fee": 0.0, "is_filled": True}

    # -- driving --------------------------------------------------------------
    def poll(self, leader=None, **k):
        """One poll. ``leader``: product -> signed size, entered at 100, 1x."""
        book = {
            pid: {"product_id": pid, "side": "LONG" if s > 0 else "SHORT", "size": abs(s),
                  "entry_price": 100.0, "leverage": 1.0, "tp_price": None, "sl_price": None}
            for pid, s in (leader or {}).items()
        }
        asyncio.run(cs._sync_mirror_positions(dict(self.mirror), book, **k))

    def restart(self):
        """A new process: only what was saved is left."""
        for name in ("_PENDING_MAKER_OPENS", "_ROW_ORDERS", "_ROW_ORDERS_IN_HAND", "_NOTICES",
                     "_EXTERNAL_CLOSE_SUSPECTS"):
            getattr(cs, name).clear()
        self.mp.setattr(cs, "_orders_restored", False)
        assert cs._restore_saved_orders()

    def nothing_can_arrive_anymore(self):
        for order in [*cs._ROW_ORDERS.values(), *cs._PENDING_MAKER_OPENS.values()]:
            order["accepts_until"] = time.time() - 1

    @property
    def sent(self):
        """The market orders sent so far, as (size, reduce_only)."""
        return [(k["size"], k["reduce_only"]) for k in self.market]

    @property
    def open_rows(self):
        return [r for r in self.rows if r["status"] == "open"]
