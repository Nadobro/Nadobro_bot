"""infra-10: the trade screens read the wallet and the price off the event loop.

A slow gateway used to hold every other user's buttons, Stop included."""
from __future__ import annotations

import asyncio
import threading

import pytest

from tests.handlers.test_preview_network_binding import TESTNET, UID, _ticket_to, h  # noqa: F401
from src.nadobro.handlers import intent_handlers as ih
from src.nadobro.trading import manual_trade, trade_service

READS = ("markets", "find_market", "rules", "market_price", "balance", "position", "leverage_of", "exits", "bot_on_market")


@pytest.fixture
def seen(h, monkeypatch):  # noqa: F811
    threads: dict[str, set] = {}

    def watch(owner, name):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            threads.setdefault(name, set()).add(threading.current_thread())
            return real(*args, **kwargs)
        monkeypatch.setattr(owner, name, call)

    for name in READS:
        watch(manual_trade, name)
    for name in ("execute_market_order", "close_position", "apply_tp_sl_to_open_position"):
        watch(trade_service, name)
    return threads


def test_no_venue_call_runs_on_the_event_loop(h, seen):  # noqa: F811
    async def go():
        await h.tap(await _ticket_to(h))
        await h.tap("x:tr:pos:t:BTC")
        await h.tap("x:tr:esave:t:BTC:L:sl:59000")
        await h.tap("x:tr:shut:t:BTC:all:any")

    asyncio.run(go())
    assert set(seen) >= {*READS, "execute_market_order", "close_position", "apply_tp_sl_to_open_position"} - {"markets"}
    assert not [name for name, threads in seen.items() if threading.main_thread() in threads]


def test_the_wallet_check_of_a_typed_close_runs_off_the_loop(h, monkeypatch):  # noqa: F811
    threads = []
    monkeypatch.setattr(ih, "ensure_active_wallet_ready",
                        lambda _uid: threads.append(threading.current_thread()) or (False, "no wallet"))
    asyncio.run(h.say("close all positions"))
    assert threads and threading.main_thread() not in threads and h.network == TESTNET and UID
