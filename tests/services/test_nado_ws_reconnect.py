"""Fill-stream connection lifecycle.

infra-13: a NORMAL close (code 1000) ends ``_connect_once`` without raising, and
the loop reconnected at once with no delay: a gateway that accepts and closes got
a tight connect/subscribe/sync loop per user.
infra-15: the stream is registered per (user, network), so re-linking a different
wallet kept listening to the OLD subaccount until the next restart.
"""
from __future__ import annotations

import asyncio

import pytest

from src.nadobro.venue import nado_ws, ws_health
from src.nadobro.venue.nado_ws import NadoPortfolioWs, PortfolioWsSubscription

A, B = "0x" + "aa" * 32, "0x" + "bb" * 32
REAL_SLEEP = asyncio.sleep


class _StopLoop(BaseException):
    pass


def _drive(monkeypatch, connect, *, clock=None, rounds=5):
    """Run ``_run`` with a scripted connection; return the sleeps it took."""
    ws, slept, connects = NadoPortfolioWs(), [], []
    now = clock or [0.0]

    async def fake_sleep(delay, *_a, **_k):
        slept.append(delay)
        now[0] += delay
        await REAL_SLEEP(0)

    async def fake_connect(_sub):
        connects.append(now[0])
        if len(connects) > rounds:
            raise _StopLoop
        await connect(now)

    syncs = []

    async def fake_sync(_u, _n, *, force, reason):
        syncs.append(reason)

    monkeypatch.setattr(ws, "_connect_once", fake_connect)
    monkeypatch.setattr(ws, "_schedule_sync", fake_sync)
    monkeypatch.setattr(nado_ws.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(nado_ws.random, "uniform", lambda *_: 0.0)
    monkeypatch.setattr(nado_ws.time, "monotonic", lambda: now[0])
    with pytest.raises(_StopLoop):
        asyncio.run(ws._run(PortfolioWsSubscription(7, "mainnet", A)))
    return slept, syncs


def test_normal_close_backs_off_like_an_error(monkeypatch):
    async def closes_at_once(_now):
        return None

    slept, syncs = _drive(monkeypatch, closes_at_once)
    assert slept == [1.0, 2.0, 4.0, 8.0, 16.0], "a normal close reconnected without a delay"
    assert syncs == ["ws_reconnect"] * 5
    assert not ws_health.is_healthy(7, "mainnet")


def test_backoff_resets_only_after_a_connection_that_lasted(monkeypatch):
    lasted = iter([0, 0, 3600, 0, 0])

    async def closes_later(now):
        now[0] += next(lasted)
        raise RuntimeError("dropped")

    slept, _ = _drive(monkeypatch, closes_later)
    assert slept == [1.0, 2.0, 1.0, 2.0, 4.0]


def _live_sockets(monkeypatch, body):
    async def main():
        ws, live = NadoPortfolioWs(), []

        async def fake_connect(sub):
            live.append(sub.subaccount)
            ws_health.mark_connected(sub.user_id, sub.network)
            try:
                await asyncio.Event().wait()
            finally:
                live.remove(sub.subaccount)

        monkeypatch.setattr(ws, "_connect_once", fake_connect)
        try:
            await body(ws, live)
        finally:
            await ws.stop()
        assert live == []
    asyncio.run(main())


def test_relinked_wallet_moves_the_stream_to_the_new_subaccount(monkeypatch):
    async def body(ws, live):
        ws.subscribe(PortfolioWsSubscription(7, "mainnet", A))
        await REAL_SLEEP(0.01)
        ws.subscribe(PortfolioWsSubscription(7, "mainnet", B))
        await REAL_SLEEP(0.01)
        assert live == [B], f"still streaming {live}"
        # The replaced task's teardown must not mark the NEW connection down.
        assert ws_health.is_healthy(7, "mainnet")
    _live_sockets(monkeypatch, body)


def test_resubscribing_the_same_wallet_keeps_the_connection(monkeypatch):
    async def body(ws, live):
        ws.subscribe(PortfolioWsSubscription(7, "mainnet", A))
        await REAL_SLEEP(0.01)
        task = ws._tasks[(7, "mainnet")]
        ws.subscribe(PortfolioWsSubscription(7, "mainnet", A.upper().replace("0X", "0x")))
        await REAL_SLEEP(0.01)
        assert ws._tasks[(7, "mainnet")] is task and live == [A]
    _live_sockets(monkeypatch, body)
