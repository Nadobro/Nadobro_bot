"""mmengine-resting-partial-invisible: a partly filled order still on the book.

The venue reports ``unfilled_amount`` on every open order; the client dropped it,
so the engine saw a 90%-filled quote as untouched and kept quoting the same side.
Real client rows drive the real adapter here; hand-written rows hid the gap.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from src.nadobro.engine.adapter.base import OrderState
from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta, _OrderRef
from src.nadobro.engine.types import OrderType, TradeType
from src.nadobro.venue import nado_client as nc

PID, X = 2, 10 ** 18
META = {"BTC-PERP": ProductMeta(product_id=PID, tick_size=D(1), lot_size=D("0.001"),
                                min_notional=D(1), is_perp=True)}


def _row(amount: float, unfilled) -> SimpleNamespace:
    row = SimpleNamespace(digest="0xq", amount=str(int(amount * X)), price_x18=str(100 * X))
    if unfilled is not None:
        row.unfilled_amount = unfilled if isinstance(unfilled, str) else str(int(unfilled * X))
    return row


def _client(monkeypatch, row, path: str):
    c = nc.NadoClient.from_address("0x" + "9f3c" * 10, "testnet")
    monkeypatch.setattr(nc, "_open_orders_cache", {})
    monkeypatch.setattr(nc, "get_product_name", lambda *_a, **_k: "BTC-PERP")
    monkeypatch.setattr(c, "_gateway_allowed", lambda **_k: True)
    monkeypatch.setattr(c, "_gateway_release", lambda: None)
    if path == "rest":
        monkeypatch.setattr(c, "_query_rest", lambda *_a, **_k: {"status": "success", "data": {"orders": [vars(row)]}})
        return c
    engine = SimpleNamespace(
        get_subaccount_open_orders=lambda *_a: SimpleNamespace(orders=[row]),
        get_subaccount_multi_products_open_orders=lambda *_a: SimpleNamespace(
            product_orders=[SimpleNamespace(product_id=PID, orders=[row])]),
    )
    c.client = SimpleNamespace(context=SimpleNamespace(engine_client=engine))
    c._initialized = True
    return c


@pytest.mark.parametrize("path", ["sdk", "rest"])
@pytest.mark.parametrize("sign", [1, -1])
def test_partial_fill_reaches_the_engine(monkeypatch, path, sign):
    c = _client(monkeypatch, _row(sign * 1.0, sign * 0.1), path)

    async def matches(**_k):
        return [{"digest": "0xq", "base_filled": str(int(0.9 * X)), "quote_filled": str(90 * X), "fee": str(X // 100)}]

    c.get_matches = matches

    async def body():
        a = NadoAdapter(c, META)
        side = TradeType.BUY if sign > 0 else TradeType.SELL
        a._orders["0xq"] = _OrderRef("BTC-PERP", PID, side, OrderType.LIMIT_MAKER, D(1), D(100))
        return await a.order_status("0xq")

    st = asyncio.run(body())
    assert st.state is OrderState.PARTIALLY_FILLED
    assert (st.filled_base, st.filled_quote, st.fee_quote) == (D("0.9"), D(90), D("0.01"))


@pytest.mark.parametrize("unfilled,expected", [(0.1, 0.9), (1.0, 0.0), (None, None), ("junk", None)])
def test_filled_is_reported_only_when_known(monkeypatch, unfilled, expected):
    for path in ("sdk", "rest"):
        rows = _client(monkeypatch, _row(1.0, unfilled), path).get_open_orders(PID, refresh=True)
        assert rows[0].get("filled") == (pytest.approx(expected) if expected is not None else None)
        assert rows[0]["amount"] == 1.0, "the order's own size is unchanged"
    c = _client(monkeypatch, _row(1.0, unfilled), "sdk")
    rows = c._open_orders_for_sender_batched("0xs", [PID], refresh=True)
    assert rows[0].get("filled") == (pytest.approx(expected) if expected is not None else None)
