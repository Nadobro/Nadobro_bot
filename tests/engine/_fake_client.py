"""A venue behind the REAL NadoAdapter, with the real client's reply shapes.

A limit order's reply carries no fill fields (``place_order`` returns digest, size
and price only), sizes are rounded to the lot, a post-only order that would cross is refused, and an opening
order under the venue minimum is grown to it.
"""
from __future__ import annotations

import itertools
from decimal import Decimal as D

from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta

PAIR, PID = "BTC-PERP", 2
_X = D(10) ** 18


class FakeClient:
    def __init__(self, mid=100.0, min_notional=1.0, half_spread=0.0):
        self.mid, self.min_notional, self.half = mid, min_notional, half_spread
        self.pos = D(0)
        self.orders: dict[str, dict] = {}
        self.matches: list[dict] = []
        self.sent: list[tuple] = []         # accepted placements: (side, size, price, post_only)
        self.refused: list[tuple] = []
        self.calls = 0
        self.throttle: set[int] = set()     # placement numbers the execute budget denies
        self.lose_reply: set[int] = set()   # placed, but the reply never comes back
        self._n = itertools.count(1)

    # -- test controls ----------------------------------------------------
    @property
    def bid(self):
        return self.mid - self.half

    @property
    def ask(self):
        return self.mid + self.half

    def move(self, mid):
        """Trade through to ``mid``, filling the resting orders it reaches."""
        self.mid = mid
        for dg, o in list(self.orders.items()):
            if (mid <= o["price"]) if o["buy"] else (mid >= o["price"]):
                self.orders.pop(dg)
                self._fill(dg, o["buy"], self._capped(o["size"], o["ro"]), o["price"])

    def resting(self, side):
        return [o for o in self.orders.values() if o["buy"] is (side == "BUY")]

    def _capped(self, size, reduce_only):
        return min(size, float(abs(self.pos))) if reduce_only else size

    def _fill(self, dg, buy, size, px):
        if size <= 0:
            return
        size = D(str(size))
        self.pos += size if buy else -size
        self.matches.append({"digest": dg, "base_filled": str(int(size * _X)),
                             "quote_filled": str(int(size * D(str(px)) * _X)), "fee": "0"})

    # -- NadoClient surface -----------------------------------------------
    def place_limit_order(self, _pid, size, price, is_buy, *, post_only=False, reduce_only=False,
                          never_grow=False, client_id=None, **_k):
        self.calls += 1
        side = "BUY" if is_buy else "SELL"
        size = int(D(str(size)) * 1000) / 1000                  # the client rounds to the lot
        if self.calls in self.throttle:
            return {"success": False, "error": "Rate limited", "rate_limited": True}
        if reduce_only and (self.pos >= 0 if is_buy else self.pos <= 0):
            self.refused.append((side, size, price, "reduce-only"))
            return {"success": False, "error": "reduce only"}
        crosses = price >= self.ask if is_buy else price <= self.bid
        if post_only and crosses:
            self.refused.append((side, size, price, "post-only"))
            return {"success": False, "error": "post-only order crosses book"}
        if not never_grow and size * price < self.min_notional:
            size = -(-self.min_notional / price * 1000 // 1) / 1000
        dg = "0x%064x" % next(self._n)
        size = self._capped(size, reduce_only)
        self.sent.append((side, size, price, post_only))
        if crosses:
            self._fill(dg, is_buy, size, self.ask if is_buy else self.bid)
        else:
            self.orders[dg] = {"buy": is_buy, "size": size, "price": price, "ro": reduce_only}
        if self.calls in self.lose_reply:
            return {"success": False, "outcome_unknown": True, "error": "timeout", "digest": dg}
        return {"success": True, "digest": dg, "product_id": PID, "size": size, "price": price,
                "side": "LONG" if is_buy else "SHORT", "client_id": client_id}

    def place_market_order(self, _pid, size, is_buy, *, reduce_only=False, client_id=None, **_k):
        self.calls += 1
        dg = "0x%064x" % next(self._n)
        self.sent.append(("BUY" if is_buy else "SELL", size, None, False))
        self._fill(dg, is_buy, self._capped(size, reduce_only), self.mid)
        return {"success": True, "digest": dg, "product_id": PID, "size": size, "price": self.mid,
                "side": "", "client_id": client_id}

    def get_open_orders(self, _pid, refresh=False, sender=None):
        return [{"digest": d, "amount": o["size"], "price": o["price"]} for d, o in self.orders.items()]

    async def get_matches(self, *, product_ids=None, **_k):
        return list(self.matches)

    async def cancel_orders(self, *, product_id, digests):
        rows = {d: self.orders.pop(d, None) for d in digests}
        if None in rows.values():
            return {"success": False, "error": "order not found"}
        return {"success": True, "response": {"data": {"cancelled_orders": [
            {"digest": d, "amount": str(int(D(str(o["size"])) * _X)),
             "unfilled_amount": str(int(D(str(o["size"])) * _X))} for d, o in rows.items()]}}}

    def get_market_price(self, _pid, **_k):
        return {"bid": self.bid, "ask": self.ask, "mid": self.mid}

    def get_all_positions(self, **_k):
        return [{"product_id": PID, "signed_amount": float(self.pos)}] if self.pos else []


def adapter_for(client: FakeClient) -> NadoAdapter:
    return NadoAdapter(client, {PAIR: ProductMeta(
        PID, D("0.01"), D("0.001"), D(str(client.min_notional)), is_perp=True)})
