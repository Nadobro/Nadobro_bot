"""The user's own position on a running strategy's market is never sold by the strategy.

ownership-P1: Stop and the session stop-loss sold the run's size twice.
ownership-P2: a Grid beside an opposite position wrote its ladder off and bought it again.
ownership-P6: D-Grid's phase flip took the user's position for a leftover of its own.
ownership-P9: a position closed by hand and opened again by the user was sold by the run.
ownership-P10: R-Grid adopted a position opened in the cycle in which its stop fired.
"""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from tests.strategy._shared_market_rig import NET, UID, SharedMarket


def _db_reachable() -> bool:
    if not os.environ.get("DATABASE_URL"):
        return False
    try:
        import psycopg2

        psycopg2.connect(os.environ["DATABASE_URL"]).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")


@pytest.fixture(params=["in the bot", "on the site"])
def market(monkeypatch, request):
    """The user's own orders are placed in the bot, or on the Nado site."""
    made = []

    def make(strategy, **settings):
        made.append(SharedMarket(monkeypatch, strategy, **settings))
        made[-1].on_the_site = request.param == "on the site"
        return made[-1]

    yield make
    for m in made:
        m.wipe()


@pytest.mark.parametrize("ratio", [0.5, 1, 3])
@pytest.mark.parametrize("strategy", ["grid", "dgrid", "mid"])
def test_stop_sells_the_runs_size_once(market, strategy, ratio):
    async def body():
        m = market(strategy)
        run = await m.go_long()
        user = round(run * ratio, 3)
        m.user_order(user)
        await m.cycle()
        ok, msg = await m.stop()
        assert ok and "left open" in msg, msg
        assert m.pos == pytest.approx(user), m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_the_session_stop_loss_sells_it_once_too(market, strategy):
    async def body():
        m = market(strategy)
        run = await m.go_long()
        m.user_order(run)
        await m.cycle()
        m.state.update(sl_pct=1.0, rgrid_stop_loss_pct=1.0)
        m.v.move(m.v.mid * 0.99)
        m.sync()
        await m.rail()
        assert any("session SL hit" in n for n in m.notes), m.notes
        assert m.pos == pytest.approx(run), m.v.log
    asyncio.run(body())


def test_a_close_that_cannot_be_confirmed_is_not_sent_again(market, monkeypatch):
    """The archive does not list the stop's own close: the user's position is not touched."""
    async def body():
        from src.nadobro.engine.adapter import nado
        from src.nadobro.strategy import engine_runtime as er, strategy_lifecycle as sl
        from src.nadobro.venue import nado_archive

        m = market("grid")
        run = await m.go_long()
        m.user_order(run)
        await m.cycle()
        monkeypatch.setattr(er, "_STOP_SETTLE_SECONDS", 0.5)
        monkeypatch.setattr(er, "_CLOSE_SETTLE_SECONDS", 0.5)
        monkeypatch.setattr(sl, "_FILL_CONFIRM_SECONDS", 0.0)
        real_fills = nado.NadoAdapter._fills_for

        async def behind(self, pid, order_id):
            return None if m.v.log[seen:] else await real_fills(self, pid, order_id)

        def unavailable(*_a, **_kw):
            raise nado_archive.ArchiveReadUnavailable("behind")

        seen = len(m.v.log)
        monkeypatch.setattr(nado.NadoAdapter, "_fills_for", behind)
        monkeypatch.setattr(nado_archive, "query_orders_by_digests", unavailable)
        ok, msg = await m.stop()
        assert m.pos == pytest.approx(run), m.v.log
        assert not ok and "nothing more was closed" in msg, msg
    asyncio.run(body())


def test_a_stop_with_nobody_else_on_the_market_does_not_wait(market):
    async def body():
        m = market("grid")
        await m.go_long()
        began = time.monotonic()
        ok, _msg = await m.stop()
        assert ok and m.pos == 0
        assert time.monotonic() - began < 5
    asyncio.run(body())


@pytest.mark.parametrize("strategy,ratio", [("grid", 0.5), ("grid", 2), ("dgrid", 2)])
def test_a_ladder_beside_an_opposite_position_keeps_its_size(market, strategy, ratio):
    async def body():
        m = market(strategy)
        run = await m.go_long(fills=4)
        user = -round(run * ratio, 3)
        m.user_order(user)
        for i in range(10):
            m.v.move(m.v.mid * (1.006 if i % 2 == 0 else 0.994))
            await m.cycle()
            assert abs(m.run_own) <= run * 1.05, "the ladder bought its size again"
        ok, msg = await m.stop()
        assert ok, msg
        # What of the run was netted away is the user's gain; nothing is sold on top of it.
        assert m.pos <= 0 and abs(m.pos) <= abs(user) + 1e-6, m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("ratio", [0.4, 1, 2])
def test_a_phase_flip_leaves_the_users_position(market, ratio):
    async def body():
        m = market("dgrid")
        user = round(await m.go_long() * ratio, 3)
        m.user_order(user)
        await m.cycle()
        start = int(time.time()) - 300 * 60
        m.v.get_candlesticks = lambda *_a, **_kw: [
            {"time": start + 300 * i, "timestamp": start + 300 * i, "open": 103 - i * .05, "high": 103.1 - i * .05,
             "low": 102.9 - i * .05, "close": 103 - i * .05, "volume": 1} for i in range(60)]
        await m.cycle(8)
        assert m.run_own == pytest.approx(0, abs=1e-6), "the ladder was not closed: no flip to test"
        assert m.pos == pytest.approx(user), m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("then", ["rise", "stop"])
@pytest.mark.parametrize("strategy", ["grid", "dgrid", "mid"])
def test_a_position_opened_after_a_hand_close_is_the_users(market, strategy, then):
    async def body():
        m = market(strategy)
        run = await m.go_long()
        m.shift = 0.0
        await m.close_by_hand()
        assert m.pos == 0
        await m.cycle()
        m.user_order(run)
        await m.cycle()
        if then == "stop":
            assert (await m.stop())[0]
        else:
            for _ in range(4):
                m.v.move(m.v.mid * 1.004)
                await m.cycle()
        assert m.pos == pytest.approx(run), m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("ratio", [0.5, 1])
def test_reverse_grid_does_not_adopt_a_position_opened_as_its_stop_fires(market, ratio):
    async def body():
        m = market("rgrid")
        user = round(await m.go_long() * ratio, 3)
        m.user_order(user)
        await m.cycle()
        m.v.move(min(t["px"] for t in m.v.triggers.values() if t["ro"]))
        await m.cycle(3)
        assert m.run_own == pytest.approx(0, abs=1e-6)
        m.v.move(m.v.mid * 0.99)
        await m.cycle(2)
        assert m.pos == pytest.approx(user), m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("ratio", [2, -2])
@pytest.mark.parametrize("strategy", ["grid", "dgrid", "mid", "rgrid"])
def test_a_rebuilt_run_still_knows_whose_the_position_is(market, strategy, ratio):
    async def body():
        m = market(strategy)
        run = await m.go_long()
        user = round(run * ratio, 3)
        m.user_order(user)
        await m.cycle()
        m.er.RUNTIME = m.er._default_runtime()              # the controller is built anew
        for mid in (1.002, 0.998, 1.002):
            m.v.move(m.v.mid * mid)
            await m.cycle()
        others = m.ls.foreign_ledger(UID, NET, m._session())[0]
        assert others == pytest.approx(user)
        assert m.pos == pytest.approx(user + m.run_own, abs=1e-6)
        ok, msg = await m.stop()
        assert ok, msg
        assert m.pos == pytest.approx(user) if user > 0 else user - 1e-6 <= m.pos <= 0, m.v.log
    asyncio.run(body())


@pytest.mark.parametrize("strategy", ["grid", "dgrid", "mid", "rgrid"])
def test_a_position_opened_the_moment_before_stop_is_left(market, strategy):
    """The sync has not stored it: Stop reads the newest fills itself."""
    async def body():
        m = market(strategy)
        run = await m.go_long()
        m.sync, sync = lambda: None, m.sync
        m.user_order(3 * run)
        m.sync = sync
        ok, msg = await m.stop()
        assert ok and "was not opened by" in msg, msg
        assert m.pos == pytest.approx(3 * run), m.v.log
    asyncio.run(body())
