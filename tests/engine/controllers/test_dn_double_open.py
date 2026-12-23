"""DN-DOUBLE-OPEN — a hedge must never be opened twice, and never left naked.

Reported 2026-07-28: "a user started a session, within a few minutes orders were
placed and closed but the spot position remains, leaving the user exposed."
Root-caused on production (Fly, app nadobro-bot) against DN session 167 —
user 5776741680, BTC, mainnet, 20:39:47 -> 20:43:05 UTC, stop_reason
``hedge_broken``, 3m18s against a ``hold_seconds`` of 3600.

The venue fills (trades_mainnet, session 167):

    20:39:49  KBTC      long  0.00155     <- spot buy #1   (eager kickoff)
    20:39:50  KBTC      long  0.00155     <- spot buy #2   (scheduled cycle)
    20:39:51  BTC-PERP  short 0.00155
    20:39:52  BTC-PERP  short 0.00155
    20:39:55  KBTC      short 0.00155     <- ONE spot sell
    20:39:57  BTC-PERP  long  0.00155
    20:41:30  BTC-PERP  long  0.00155     <- residual sweep

    net spot  +0.00155  (~$99 UNHEDGED)      net perp  0  (flat)

Four executors existed for one session, including a spot BUY created at 20:39:47
and EARLY_STOPped two seconds later with ``volume_quote`` 99.03 — one buy, never
sold. ``engine_started ... active_executors=2`` was logged TWICE, 1.65s apart.

Two independent defects:

1. THE RACE. ``_should_build_controller`` is a read-then-act check with no mutual
   exclusion, and bot_runtime's eager kickoff calls ``run_engine_cycle``
   directly — outside the ``_job_locks`` that serialize scheduled cycles. Both
   callers saw ``is_running`` False and both ran ``on_start``.

2. THE SWEEP WAS BLIND. ``_residuals_flat`` sources truth from
   ``_net_base`` = controller-scoped engine inventory. ``engine_position_hold``
   recorded BTC-USDT0 as 0.00155 bought / 0.00155 sold — FLAT — because the
   orphaned executor's fill never reached the shared hold. So the sweep saw the
   perp residual (0.0031/0.0031 was recorded correctly there) and swept it, and
   never saw the spot residual at all.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from tests.engine._mock_nado import MockNadoAdapter

from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController, DNPhase
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import TradeType


_CFG = {
    # Session 167's shape: BTC spot long + BTC perp short, $99 a leg, 1h hold.
    "trading_pair_long": "BTC-USDT0",
    "trading_pair_short": "BTC-PERP",
    "trading_pair": "BTC-USDT0",
    "hedge_ratio": Decimal(1),
    "leg_amount_quote": Decimal(99),
    "hold_seconds": 3600,
    "cycles": 1,
    "leverage": 1,
}


def _controller(adapter, orch, inventory=None, **over):
    return DeltaNeutralController(
        user_id=1, orchestrator=orch, adapter=adapter,
        inventory=inventory if inventory is not None else InventoryRepository(),
        configs=dict(_CFG, **over), controller_id="dn:1:mainnet",
    )


def test_a_second_open_never_stacks_a_second_hedge():
    """The reported trigger: two on_start calls, one session.

    The second must NOT spawn a fresh pair — that is what orphaned the first
    spot leg and left the user holding unhedged BTC.
    """
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)
        await orch.spawn_controller(c)          # start #1 -> opens the pair
        assert len(adapter.placed) >= 2, "the first open must place both legs"

        def _opens(side, pair):
            # Count against the ADAPTER (venue truth), not the engine inventory —
            # inventory is the thing that was wrong in production, so asserting
            # on it would hide exactly this bug.
            return [o for o in adapter.placed
                    if o.side is side and o.trading_pair == pair]

        spot_buys_before = len(_opens(TradeType.BUY, "BTC-USDT0"))
        perp_sells_before = len(_opens(TradeType.SELL, "BTC-PERP"))

        await c._open_cycle()                   # start #2, racing

        assert len(_opens(TradeType.BUY, "BTC-USDT0")) == spot_buys_before, (
            "a SECOND spot long was opened on top of the live hedge — this is "
            "production session 167: two spot buys, one sell, ~$99 left naked"
        )
        assert len(_opens(TradeType.SELL, "BTC-PERP")) == perp_sells_before, (
            "a second perp short was opened on top of the live hedge"
        )

    asyncio.run(body())


def test_open_onto_a_non_flat_book_flattens_instead_of_stacking():
    """Residue from any source (crash, worker handoff, restart) must be cleared,
    never built on top of."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        # Pre-seed an orphaned spot long, exactly like b12f54e1 left behind.
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)
        assert c._net_base("BTC-USDT0") != 0

        placed_before = len(adapter.placed)
        await c._open_cycle()

        events = [e["kind"] for e in c.consume_dn_events()]
        assert "duplicate_open_blocked" in events, (
            "opening onto a non-flat book must be refused and surfaced"
        )
        # It must not have opened a fresh long on top of the orphan.
        new_buys = [o for o in adapter.placed[placed_before:]
                    if o.side is TradeType.BUY and o.trading_pair == "BTC-USDT0"]
        assert not new_buys, "stacked a second spot long on top of live exposure"

    asyncio.run(body())


def test_the_orphaned_spot_leg_gets_swept_not_left_naked():
    """The user-facing damage: perp flat, spot still long.

    Once the residue is visible to the controller the sweep must flatten BOTH
    legs — a naked spot remainder is the failure the strategy exists to avoid.
    """
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)

        flat = await c._residuals_flat()
        assert flat is False, "a $99 spot remainder must not read as flat"
        sweeps = [o for o in adapter.placed
                  if o.trading_pair == "BTC-USDT0" and o.side is TradeType.SELL]
        assert sweeps, (
            "no sell was issued for the orphaned spot leg — this is exactly the "
            "reported exposure (perp swept, spot left long)"
        )

    asyncio.run(body())


def test_a_perp_only_residual_still_sweeps_perp():
    """Guard the path that DID work in production, so the fix doesn't regress it."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-PERP", "dn:1:mainnet", TradeType.SELL,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)

        assert await c._residuals_flat() is False
        sweeps = [o for o in adapter.placed
                  if o.trading_pair == "BTC-PERP" and o.side is TradeType.BUY]
        assert sweeps, "perp residual sweep regressed"

    asyncio.run(body())


def test_dust_is_still_ignored():
    """The cap must not turn rounding dust into an order storm."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        # ~$0.06 — well under the max($1, 0.2% of leg) tolerance.
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.000001"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)
        assert await c._residuals_flat() is True
        assert not adapter.placed, "dust must not be swept"

    asyncio.run(body())


def test_a_clean_start_still_opens_both_legs():
    """The guard must not block the normal first open."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)
        await orch.spawn_controller(c)

        pairs = {o.trading_pair for o in adapter.placed}
        assert "BTC-USDT0" in pairs and "BTC-PERP" in pairs, (
            "a clean DN start must open both legs"
        )
        assert c.phase is DNPhase.HOLDING
        assert c.hedge_broken is False

    asyncio.run(body())


# ── SPOT-RECONCILE: the venue is the authority on exposure ──────
# Session 167's engine hold recorded BTC-USDT0 as 0.00155 bought / 0.00155 sold
# — FLAT — while the venue had filled 0.0031 and the user held ~$99 of unhedged
# spot. `_residuals_flat` trusted that hold, so it swept the perp (whose hold
# happened to be right) and never saw the spot leg at all.


def _session_167_inventory():
    """The REAL engine_position_hold row from prod session 167:

        BTC-USDT0  buy_amount_base 0.00155   sell_amount_base 0.00155

    Net reads FLAT (which is why the sweep was blind) but the gross BUY is
    recorded — so the venue-vs-book correction is allowed to act on it without
    ever reaching coins this controller did not buy.
    """
    inv = InventoryRepository()
    inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                   Decimal("0.00155"), Decimal("63890"), Decimal(0))
    inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.SELL,
                   Decimal("0.00155"), Decimal("63890"), Decimal(0))
    return inv





def test_a_venue_stranded_leg_blocks_a_fresh_open():
    """Residue from a previous run must be cleared before a new hedge, even when
    this controller's book knows nothing about it."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.00155")})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch, inventory=_session_167_inventory())
        await c._open_cycle()
        assert "duplicate_open_blocked" in [e["kind"] for e in c.consume_dn_events()]

    asyncio.run(body())




def test_a_duplicate_start_leaves_a_healthy_hedge_completely_alone():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)
        await orch.spawn_controller(c)
        assert c.phase is DNPhase.HOLDING
        placed_before = len(adapter.placed)

        await c.on_start()                       # the racing duplicate

        assert c.phase is DNPhase.HOLDING, (
            f"a duplicate start moved the controller to {c.phase} — it flattened a "
            f"working hedge instead of ignoring the duplicate"
        )
        assert len(adapter.placed) == placed_before, (
            "a duplicate start placed orders against a healthy hedge"
        )
        assert c.hedge_broken is False

    asyncio.run(body())


def test_a_refused_open_does_not_burn_a_cycle():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.00155")})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch, inventory=_session_167_inventory())
        assert c.cycles_completed == 0

        await c._open_cycle()                    # refused: residue on the book
        assert "duplicate_open_blocked" in [e["kind"] for e in c.consume_dn_events()]
        assert c._cycle_counts is False

        # Drive CLOSING to completion; the refused pass must not count.
        adapter.venue_held["BTC-USDT0"] = Decimal(0)
        for _ in range(6):
            if await c._residuals_flat():
                break
        await c._tick_closing() if hasattr(c, "_tick_closing") else None
        assert c.cycles_completed == 0, (
            "a refused open counted as a completed cycle — at the default cycles=1 "
            "that ends the run without ever hedging"
        )

    asyncio.run(body())

# ── audit round 4: the sweep must CONVERGE and never trade foreign coins ──
# The previous rule was max(|venue|, |book|) capped at GROSS buys. The sweep's own
# fills mutate the book, so every sweep flipped which side was larger: sell ->
# book net-short -> BUY back -> sell... 12 ticks / 14 taker orders in a probe, phase
# pinned in CLOSING, cycle never completing. And because the cap was gross buys, a
# balance the user held for their own reasons was claimed as DN residue and sold.

def test_the_sweep_converges_and_does_not_ping_pong():
    """THE oscillator regression. The mock's venue balance now tracks fills, so a
    non-converging rule shows up as an unbounded order stream."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.00155"),
                                              "BTC-PERP": Decimal(0)})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)

        for _ in range(12):
            if await c._residuals_flat():
                break
        assert len(adapter.placed) <= 2, (
            f"the sweep placed {len(adapter.placed)} orders for ONE residue — "
            f"sell/buy oscillation: {[(o.side.name, str(o.amount_base)) for o in adapter.placed]}"
        )
        assert await c._residuals_flat() is True, "the sweep never converged"

    asyncio.run(body())


def test_a_balance_the_controller_cannot_account_for_is_alerted_not_sold():
    """We never trade coins we cannot prove we opened — the user is told instead."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.5")})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)          # this controller bought NOTHING
        flat = await c._residuals_flat()

        sells = [o for o in adapter.placed if o.side is TradeType.SELL]
        assert not sells, f"market-sold {sells[0].amount_base} of someone else's coins"
        kinds = [e["kind"] for e in c.consume_dn_events()]
        assert "residual_exposure" in kinds, "unattributable exposure was silent"
        assert flat is True, "must finalize after alerting, not spin in CLOSING"

    asyncio.run(body())


def test_the_cap_is_NET_unsold_base_not_gross_buys():
    """Gross buys let the cap self-inflate: each sweep BUY raised it, so the
    'protection' grew until it covered the user's entire balance."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"),
                                  venue_held={"BTC-USDT0": Decimal("0.5")})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        # A COMPLETED round trip: gross buys 0.00155, net un-sold 0.
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.SELL,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)

        sweepable, orphan = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == 0, (
            f"claimed {sweepable} as sweepable after a completed round trip — "
            f"gross-buys accounting would have claimed a whole leg of the user's coins"
        )
        assert orphan == Decimal("0.5")

    asyncio.run(body())


def test_a_product_the_venue_does_not_list_falls_back_to_the_book():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), venue_held={})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)
        assert await c._account_net_base("BTC-USDT0") == Decimal("0.00155")
        sweepable, orphan = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == Decimal("0.00155") and orphan == 0
    asyncio.run(body())


def test_an_unreadable_venue_is_unknown_for_opening_and_the_book_for_sweeping():
    """unknownoutcomesiblings-11: "could not read" is not "flat". Opening waits; the
    sweep keeps the book, because refusing to sweep could strand a leg."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"))
        adapter.venue_unreadable = True
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, ExecutorOrchestrator(), inventory=inv)
        assert await c._account_net_base("BTC-USDT0") is None
        assert await c._sweepable_net_base("BTC-USDT0") == (Decimal("0.00155"), Decimal(0))
    asyncio.run(body())


@pytest.mark.parametrize("failure", ["returns_unknown", "raises"])
def test_no_hedge_is_opened_over_a_venue_that_cannot_be_read(failure, monkeypatch):
    """unknownoutcomesiblings-11: a hedge left by an earlier run is still open, the
    rebuilt controller's book is empty and both reads are throttled. It opened a
    second pair. It waits instead, says so once, and opens when the venue is flat."""
    from src.nadobro.engine.controllers import delta_neutral as dn

    clock = [1000.0]
    monkeypatch.setattr(dn.time, "time", lambda: clock[0])

    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)
        if failure == "raises":
            adapter.fail_on, adapter.fail_remaining = {"held_base"}, 10_000
        else:
            adapter.venue_unreadable = True
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)
        assert await orch.spawn_controller(c) is True, "an unread venue is not a failed start"
        kinds = []
        for _ in range(8):
            clock[0] += 10
            await orch.tick_controller(c.id)
            kinds += [e["kind"] for e in c.consume_dn_events()]
        assert adapter.placed == [], "opened a hedge without knowing what is held"
        assert kinds.count("open_waiting") == 1
        assert c.cycles_completed == 0 and not c.completed
        # The venue answers and it is flat: the run opens as it would have at Start.
        adapter.venue_unreadable, adapter.fail_remaining = False, 0
        adapter.venue_held = {"BTC-USDT0": Decimal(0), "BTC-PERP": Decimal(0)}
        clock[0] += 60
        await orch.tick_controller(c.id)
        assert len(adapter.placed) == 2 and c.phase is dn.DNPhase.HOLDING
    asyncio.run(body())


def test_one_unread_leg_beside_an_open_one_still_blocks_as_a_leftover():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True)

        async def _held(pair):
            return None if pair == "BTC-USDT0" else Decimal("-0.5")
        adapter.held_base = _held
        adapter.balance_not_listed = lambda _p: False
        c = _controller(adapter, ExecutorOrchestrator())
        await c._open_cycle()
        assert "duplicate_open_blocked" in [e["kind"] for e in c.consume_dn_events()]
        assert adapter.placed == []
    asyncio.run(body())


def test_the_admission_guard_sees_foreign_exposure_even_though_the_sweep_will_not_sell_it():
    """Refusing to OPEN is always safe, so the guard is uncapped: it must never
    stack a hedge on top of exposure the sweep is not allowed to clear."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.5")})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch)          # no recorded buys
        assert await c._account_net_base("BTC-USDT0") == Decimal("0.5")
        await c._open_cycle()
        assert "duplicate_open_blocked" in [e["kind"] for e in c.consume_dn_events()], (
            "opened a hedge on top of a non-flat account"
        )
    asyncio.run(body())


# ── DN-ATTRIBUTION: persisted per-session fills ─────────────────
# The architectural blocker behind four failed rounds: DN could not answer "what
# did THIS session buy?" The in-memory hold is not that answer —
# EngineRuntime.start CLEARS it for the controller id on every build, and in prod
# session 167 it recorded net-flat while the venue held ~$99 of spot. The
# trades_<network> rows for that session DO show it: 0.0031 bought / 0.00155 sold.

def _session_167_fills():
    """The persisted truth for session 167's spot leg: net +0.00155."""
    async def provider(pair):
        return Decimal("0.00155") if pair == "BTC-USDT0" else None
    return provider


def test_a_stranded_leg_is_swept_when_the_PERSISTED_fills_prove_it_is_ours():
    """Session 167, end to end — and with the in-memory hold EMPTY, which is what
    a rebuilt controller actually sees."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.00155"),
                                              "BTC-PERP": Decimal(0)})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch,                      # inventory: EMPTY
                        session_fill_provider=_session_167_fills())

        sweepable, orphan = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == Decimal("0.00155"), (
            f"sweepable={sweepable} — the persisted fills prove this leg is ours, "
            f"so it must be closeable even though the in-memory hold was wiped"
        )
        assert orphan == 0

        assert await c._residuals_flat() is False
        sells = [o for o in adapter.placed
                 if o.trading_pair == "BTC-USDT0" and o.side is TradeType.SELL]
        assert sells, "the stranded leg was still not swept"
        assert abs(float(sells[0].amount_base) - 0.00155) < 1e-9

    asyncio.run(body())


def test_the_persisted_source_survives_the_rebuild_that_defeated_the_book():
    """The exact failure of the previous rule: start() wipes the hold, the cap went
    to 0, and the guard declared a stranded leg FLAT."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"),
                                  venue_held={"BTC-USDT0": Decimal("0.00155")})
        orch = ExecutorOrchestrator()
        wiped = InventoryRepository()                       # exactly post-start()
        c = _controller(adapter, orch, inventory=wiped,
                        session_fill_provider=_session_167_fills())
        assert c._net_base("BTC-USDT0") == 0, "precondition: the book is wiped"
        sweepable, _ = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable != 0, (
            "a rebuilt controller still cannot see its own stranded leg — this is "
            "the defect the persisted source exists to remove"
        )
    asyncio.run(body())


def test_persisted_attribution_still_refuses_the_users_own_coins():
    """The other half of the invariant, which must not regress."""
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"), auto_fill_market=True,
                                  venue_held={"BTC-USDT0": Decimal("0.5")})
        orch = ExecutorOrchestrator()
        c = _controller(adapter, orch,
                        session_fill_provider=_session_167_fills())
        sweepable, orphan = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == Decimal("0.00155"), "must sweep only what it bought"
        assert orphan == Decimal("0.5") - Decimal("0.00155")

        await c._residuals_flat()
        sells = [o for o in adapter.placed if o.side is TradeType.SELL]
        assert all(abs(float(o.amount_base) - 0.00155) < 1e-9 for o in sells), (
            "sold more than this session bought — that is the user's own balance"
        )
    asyncio.run(body())


def test_a_failing_provider_falls_back_to_the_book_and_never_raises():
    async def body():
        async def broken(pair):
            raise RuntimeError("db down")

        adapter = MockNadoAdapter(mid=Decimal("63890"),
                                  venue_held={"BTC-USDT0": Decimal("0.00155")})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv, session_fill_provider=broken)
        sweepable, _ = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == Decimal("0.00155"), "must fall back to the book"
    asyncio.run(body())


def test_no_provider_configured_keeps_the_previous_book_behaviour():
    async def body():
        adapter = MockNadoAdapter(mid=Decimal("63890"),
                                  venue_held={"BTC-USDT0": Decimal("0.00155")})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        inv.apply_fill(1, "BTC-USDT0", "dn:1:mainnet", TradeType.BUY,
                       Decimal("0.00155"), Decimal("63890"), Decimal(0))
        c = _controller(adapter, orch, inventory=inv)       # no provider at all
        sweepable, _ = await c._sweepable_net_base("BTC-USDT0")
        assert sweepable == Decimal("0.00155")
    asyncio.run(body())


def test_the_perp_sweep_never_touches_a_position_the_session_did_not_open():
    """DN-SWEEP-CLOSES-USER-PERP: the perp leg returned the WHOLE venue position
    as sweepable, so a start over the user's own -2 short bought all of it back.
    The perp is capped at this session's own net short, on its own side only."""
    async def body():
        perp = "BTC-PERP"
        adapter = MockNadoAdapter(mid=Decimal("63890"), venue_held={perp: Decimal("-2")})
        orch = ExecutorOrchestrator()
        inv = InventoryRepository()
        c = _controller(adapter, orch, inventory=inv)
        perp = c.short_pair
        adapter.venue_held = {perp: Decimal("-2")}

        # The session opened nothing: all of it is the user's.
        assert await c._sweepable_net_base(perp) == (Decimal(0), Decimal("-2"))

        # The session shorted 0.5 of it: only that much is ours to buy back.
        inv.apply_fill(1, perp, c.id, TradeType.SELL, Decimal("0.5"), Decimal("63890"), Decimal(0))
        assert await c._sweepable_net_base(perp) == (Decimal("-0.5"), Decimal("-1.5"))

        # The account is net LONG there (our short is netted inside the user's
        # long): a reduce-only order would sell THEIR long. Leave it.
        adapter.venue_held = {perp: Decimal("3")}
        assert await c._sweepable_net_base(perp) == (Decimal(0), Decimal("3"))

    asyncio.run(body())
