"""Support and resistance are served from memory: a tick never waits for Hyperliquid,
and a failed request does not take the last levels away
(midhlsignalpath-levels-fetch-blocks-tick)."""
import asyncio
import threading

import pytest

from src.nadobro.trading import hl_levels as lv

GOOD = {"support": [99.0], "resistance": [101.0]}


@pytest.fixture(autouse=True)
def _clean():
    lv.reset_state()
    yield
    lv.reset_state()


async def _settled():
    while lv._inflight:
        await asyncio.sleep(0.01)


def test_a_slow_request_never_holds_the_tick(monkeypatch):
    go = threading.Event()

    def _slow(_coin):
        go.wait(5)
        return dict(GOOD)
    monkeypatch.setattr(lv, "_fetch", _slow)

    async def body():
        assert await asyncio.wait_for(lv.levels_for("BTC"), 1.0) == {"support": [], "resistance": []}
        go.set()
        await _settled()
        assert await lv.levels_for("btc") == GOOD
    asyncio.run(body())


@pytest.mark.parametrize("fails", ["empty", "raises"])
def test_a_failed_request_keeps_the_last_levels(monkeypatch, fails):
    calls = []

    def _fetch(_coin):
        calls.append(1)
        if len(calls) == 1:
            return dict(GOOD)
        if fails == "raises":
            raise RuntimeError("down")
        return {"support": [], "resistance": []}
    monkeypatch.setattr(lv, "_fetch", _fetch)

    async def body():
        await lv.levels_for("BTC")
        await _settled()
        ts, levels = lv._cache["BTC"]
        lv._cache["BTC"] = (ts - 2 * lv._TTL_S, levels)
        await lv.levels_for("BTC")
        await _settled()
        for _ in range(5):
            assert await lv.levels_for("BTC") == GOOD
        assert len(calls) == 2, "asked again before the entry expired"
    asyncio.run(body())
