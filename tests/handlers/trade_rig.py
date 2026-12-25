"""What the trade screens read, faked: markets, prices, balance, positions, exits and bots.

``install`` puts it under the harness of test_preview_network_binding; ``h.market`` holds it."""
from __future__ import annotations

import asyncio

from src.nadobro.core import async_utils
from src.nadobro.handlers.taps import trade as taps
from src.nadobro.trading import manual_trade, trade_service

OFF = manual_trade.OFF


class Market:
    def __init__(self) -> None:
        self.prices = {"BTC": 60_000.0, "ETH": 2_000.0, "KBTC": 60_000.0}
        self.free: dict | None = {0: 1_000.0}
        # network -> coin -> size with sign; "?" cannot be read
        self.positions: dict[str, dict] = {"testnet": {"BTC": 0.01}, "mainnet": {"BTC": 0.01}}
        self.bots: dict[str, str] = {}
        self.exits: dict[str, tuple] = {}
        self.leverage: float | None = 5.0
        self.window: dict | None = None
        self.outcome: object = ("unknown", {})
        self.last_order: int | None = None
        self.down: set[str] = set()     # names of reads that raise

    def _read(self, name: str):
        if name in self.down:
            raise RuntimeError(f"{name} not readable")

    def rules(self, coin, network, spot=False):
        self._read("rules")
        ids = {"BTC": 2, "ETH": 4, "KBTC": 1}
        if coin not in ids or spot != (coin == "KBTC"):
            return None
        return manual_trade.Rules(ids[coin], coin, 0.0001, 0.1 if coin == "ETH" else 1.0,
                                  100.0, 20, False, 0.00035, 0.0001, 0.0001)

    def position(self, _uid, network, product_id, fresh=False):
        self._read("position")
        coin = {2: "BTC", 4: "ETH"}[product_id]
        size = self.positions[network].get(coin)
        return manual_trade.Position(size, self.prices[coin], None) if size else None


def install(mp, h) -> Market:
    m = h.market = Market()
    coin = {2: "BTC", 4: "ETH", 1: "KBTC"}.get

    def read(name, answer):
        def fake(*args, **kwargs):
            m._read(name)
            return answer(*args, **kwargs)
        mp.setattr(manual_trade, name, fake)

    read("markets", lambda _net, spot: ["KBTC"] if spot else ["BTC", "ETH"])
    read("find_market", lambda name, _net, spot: next(
        (c for c in (["KBTC"] if spot else ["BTC", "ETH"]) if c in (name.upper().removesuffix("-PERP"), "K" * spot + name.upper())), None))
    mp.setattr(manual_trade, "rules", m.rules)
    mp.setattr(manual_trade, "position", m.position)
    read("market_price", lambda _uid, _net, pid: {"mid": m.prices[coin(pid)]} if m.prices.get(coin(pid)) else None)
    read("balance", lambda _uid, _net, fresh=False: m.free)
    read("leverage_of", lambda *_a: m.leverage)
    read("exits", lambda _uid, _net, rules, _long: m.exits.get(rules.coin, (OFF, OFF)))
    read("bot_on_market", lambda _uid, _net, pid: m.bots.get(coin(pid)))
    read("closed_window", lambda *_a: m.window)
    read("order_outcome", lambda *_a, reduces=False: m.outcome(reduces) if callable(m.outcome) else m.outcome)
    read("last_order", lambda *_a: m.last_order)

    def remove(_uid, network, rules, kind):
        h.venue.calls.append(("remove_exit", (rules.coin, kind), {"network": network}))
        return True

    mp.setattr(manual_trade, "remove_exit", remove)
    mp.setattr(trade_service, "apply_tp_sl_to_open_position",
               h.venue.spy("apply_tp_sl_to_open_position", lambda: {"success": True}))
    mp.setattr(taps, "RECORD_WAITS", (0,))
    mp.setattr(taps, "FILL_WAITS", (0, 0))
    return m


async def settle() -> None:
    """Wait for what a tap left at work: the order, the close, the result."""
    for _ in range(50):
        me = asyncio.current_task()
        tasks = [t for t in async_utils._background_tasks if t is not me and not t.done()]
        if not tasks:
            return
        await asyncio.wait(tasks, timeout=5)
    raise RuntimeError(f"still at work: {tasks}")
