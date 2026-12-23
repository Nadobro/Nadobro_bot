"""Mock venue whose market orders can fill in part, and whose fills can be listed late."""
from __future__ import annotations

import copy
from decimal import Decimal

from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled, OrderState
from src.nadobro.engine.types import OrderType, TradeType
from tests.engine._mock_nado import MockNadoAdapter


class LateVenue(MockNadoAdapter):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.fills: list = []           # share of the next market orders that fills (default all)
        self.unlisted: set = set()      # orders whose fills the archive does not list yet
        self.hide_next = 0              # so many next market orders start unlisted
        self.price_down = False
        self.status_down = False
        self.throttle = 0               # so many next placements are throttled
        self.polls = 0

    async def place_order(self, pair, side, order_type, amount_base, price=None, leverage=1, reduce_only=False):
        if self.throttle:
            self.throttle -= 1
            raise AdapterThrottled("budget")
        market = order_type is OrderType.MARKET
        share = Decimal(str(self.fills.pop(0))) if market and self.fills else Decimal(1)
        self.auto_fill_market = not market
        order = self._orders[(await super().place_order(
            pair, side, order_type, amount_base, price, leverage, reduce_only)).id]
        if market:
            if share > 0:
                self._apply_fill(order, order.amount_base * share, self._current_mid(), Decimal(0), True)
            order.state = OrderState.FILLED if share == 1 else OrderState.CANCELLED
            if self.hide_next:
                self.hide_next -= 1
                self.unlisted.add(order.id)
        return self._seen(order)

    def _seen(self, order):
        out = copy.copy(order)
        if order.id in self.unlisted:
            out.state = OrderState.PARTIALLY_FILLED
            out.filled_base = out.filled_quote = out.fee_quote = Decimal(0)
        return out

    async def order_status(self, order_id):
        self.polls += 1
        if self.status_down:
            raise AdapterError("status down")
        await super().order_status(order_id)
        return self._seen(self._orders[order_id])

    async def mid_price(self, pair):
        if self.price_down:
            raise AdapterError(f"no mid price for {pair}")
        return await super().mid_price(pair)

    def bought(self):
        return sum((o.filled_base for o in self.placed if o.side is TradeType.BUY), Decimal(0))

    def sold(self):
        return sum((o.filled_base for o in self.placed if o.side is TradeType.SELL), Decimal(0))
