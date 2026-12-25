"""Executable SL/TP & strategy-config invariants — the self-review guardrails.

This file is the machine-checkable expression of the 2026-06-20 strategy audit
(``docs/audit/STRATEGY_SLTP_AUDIT_2026-06-20.md``). Each test encodes ONE
invariant the trading strategies must satisfy so a user's configured SL/TP and
sizing are actually honored and the bot does not bleed money.

Two kinds of tests live here:

* **Green invariants** — properties that hold today. They guard against
  regression (e.g. the rgrid/dgrid SL/TP key resolution that was already fixed).
* **xfail invariants** — known-broken properties from the audit, marked
  ``@pytest.mark.xfail(strict=True)`` with the audit ID in the reason. When the
  underlying bug is fixed the test XPASSes and ``strict=True`` turns that into a
  CI failure — your signal to delete the xfail marker and lock the fix in.

Run just these::

    python -m pytest tests/engine/test_sltp_invariants.py -v

No DB or network required — these exercise pure config/resolution logic.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.nadobro.strategy.engine_runtime import (
    ENGINE_MAPPED_STRATEGIES,
    map_risk_limits, map_strategy_config,
)

from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

MID = Decimal("100")

PRODUCT = "BTC-PERP"


# --------------------------------------------------------------------------- #
# Green invariants — must always hold (guard against regression)              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "strategy,conf,expected",
    [
        ("grid", {"sl_pct": 0.5, "tp_pct": 1.0}, (0.5, 1.0)),
        ("mid", {"sl_pct": 0.3, "tp_pct": 0.7}, (0.3, 0.7)),
        # rgrid/dgrid store SL/TP under the rgrid_* keys the UI writes.
        ("rgrid", {"rgrid_stop_loss_pct": 0.8, "rgrid_take_profit_pct": 1.2}, (0.8, 1.2)),
        ("dgrid", {"rgrid_stop_loss_pct": 0.8, "rgrid_take_profit_pct": 1.2}, (0.8, 1.2)),
        ("dn", {"sl_pct": 0.6, "tp_pct": 0.8}, (0.6, 0.8)),
    ],
)
def test_user_sltp_is_resolved_to_the_field_the_user_actually_wrote(strategy, conf, expected):
    """A user's configured SL/TP must resolve back out, per strategy.

    Guards the rgrid/dgrid key-name fix (audit: 'clean / not a bug').
    """
    assert effective_sl_tp_pct(strategy, conf) == expected


def test_dgrid_falls_back_to_sl_pct_when_rgrid_keys_absent():
    """dgrid/rgrid must fall back to sl_pct/tp_pct if the rgrid_* keys are unset."""
    assert effective_sl_tp_pct("dgrid", {"sl_pct": 0.4, "tp_pct": 0.9}) == (0.4, 0.9)


def test_every_engine_strategy_resolves_some_sltp_without_crashing():
    """effective_sl_tp_pct must be total over the supported strategy set."""
    for strategy in ENGINE_MAPPED_STRATEGIES:
        sl, tp = effective_sl_tp_pct(strategy, {"sl_pct": 1.0, "tp_pct": 2.0})
        assert isinstance(sl, float) and isinstance(tp, float)


# --------------------------------------------------------------------------- #
# xfail invariants — known bugs from the audit. Fix the code, then delete the  #
# marker (strict=True makes an unexpected pass fail CI).                       #
# --------------------------------------------------------------------------- #


def test_vol_uses_user_session_margin():
    """A user's vol 'Session margin' must size the run. (VOL-MARGIN fixed:
    map_strategy_config now prefers session_margin_usd over the legacy keys.)"""
    cfg = map_strategy_config("vol", {"session_margin_usd": 500}, MID, product=PRODUCT)
    assert float(cfg["total_amount_quote"]) == pytest.approx(500.0)


def test_vol_falls_back_to_legacy_notional_keys():
    """When session_margin_usd is unset, vol still honors cycle_notional_usd /
    notional_usd and finally the $100 default."""
    assert float(map_strategy_config("vol", {"cycle_notional_usd": 250}, MID, product=PRODUCT)["total_amount_quote"]) == pytest.approx(250.0)
    assert float(map_strategy_config("vol", {}, MID, product=PRODUCT)["total_amount_quote"]) == pytest.approx(100.0)


def test_vol_stop_loss_is_enforced_by_the_session_rail():
    """VOL-DEAD-SL (reframed): the vol controller intentionally carries no SL
    barrier — the user's vol stop-loss is enforced by the session SL/TP rail,
    which reads it via effective_sl_tp_pct('vol', state). So a user-set sl_pct
    is NOT dead; it resolves and the rail (now fee-aware) acts on it."""
    sl, tp = effective_sl_tp_pct("vol", {"sl_pct": 2.0, "tp_pct": 5.0})
    assert sl == 2.0 and tp == 5.0


def test_vol_target_volume_and_cap_reach_the_controller():
    """VOL-LOOP / VOL-NO-CAP: the volume target and the safety cycle cap are
    plumbed into the controller config so the bot can loop to target and stop."""
    cfg = map_strategy_config(
        "vol", {"session_margin_usd": 100, "target_volume_usd": 5000, "vol_max_cycles": 25},
        MID, product=PRODUCT,
    )
    assert float(cfg["target_volume_usd"]) == pytest.approx(5000.0)
    assert int(cfg["max_cycles"]) == 25


# --------------------------------------------------------------------------- #
# Per-asset strategy leverage — maintenance-margin liquidation guard          #
# (2026-08). Higher leverage is only safe with a maintenance-margin-aware      #
# distance check; these pin that the guard blocks the dangerous configs and    #
# leaves normal ones alone.                                                     #
# --------------------------------------------------------------------------- #


def test_liq_guard_blocks_loose_and_disarmed_high_lev_but_not_tight():
    """LIQ-GUARD-SAFE-SL-MATH + LIQ-GUARD-DISARMED-SL-HIGH-LEV: at pair-max
    leverage a loose or disarmed session stop must be rejected (with an
    actionable safe-SL / safe-leverage), while a tight armed stop passes."""
    from src.nadobro.quant.liquidation import fallback_mmf, liquidation_safety

    mmf = fallback_mmf(1 / 50)
    tight = liquidation_safety(leverage=50, mmf=mmf, sl_pct=5.0, sl_armed=True)
    loose = liquidation_safety(leverage=50, mmf=mmf, sl_pct=40.0, sl_armed=True)
    disarmed = liquidation_safety(leverage=50, mmf=mmf, sl_pct=0.0, sl_armed=False)
    assert tight.ok
    assert not loose.ok and loose.reason == "sl_too_loose"
    assert 0 < loose.safe_max_sl_pct < 40.0 and 1.0 <= loose.max_safe_leverage < 50.0
    assert not disarmed.ok and disarmed.reason == "disarmed_sl_high_lev"


def test_liq_guard_leaves_default_configs_untouched():
    """Regression: default grid/rgrid/dgrid ship an armed 5% session stop
    (GRID_FAMILY_DEFAULT_SL_PCT) and Mid 0.5%. At pair-max leverage that must stay
    safe, or enabling per-asset leverage would block every default strategy start."""
    from src.nadobro.quant.liquidation import fallback_mmf, liquidation_safety
    from src.nadobro.strategy.strategy_registry import (
        GRID_FAMILY_DEFAULT_SL_PCT,
        SETTINGS_STRATEGY_DEFAULTS,
    )

    defaults = {GRID_FAMILY_DEFAULT_SL_PCT, float(SETTINGS_STRATEGY_DEFAULTS["mid"]["sl_pct"])}
    for max_lev in (50, 40, 20):
        for default_sl in sorted(defaults):
            mmf = fallback_mmf(1 / max_lev)
            v = liquidation_safety(leverage=max_lev, mmf=mmf, sl_pct=default_sl, sl_armed=True)
            assert v.ok, (max_lev, default_sl, v.reason)


def test_grid_family_default_session_sl_is_five_percent():
    """GRIDFAM-2026-09-27-DEFAULT-SL-5: a user who never set an SL gets exactly
    GRID_FAMILY_DEFAULT_SL_PCT (5%) on grid, rgrid and dgrid through the same
    composition start_user_bot uses (_default_state ∪ runtime ∪ settings defaults).
    MID-DEFAULT-SL-BELOW-FEES (2026-12-23): Mid follows the same 5%."""
    # bot_runtime pulls in the DB driver; the pytest-only gate has none.
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy.bot_runtime import _default_state
    from src.nadobro.strategy.strategy_registry import (
        GRID_FAMILY_DEFAULT_SL_PCT,
        RUNTIME_STRATEGY_DEFAULTS,
        SETTINGS_STRATEGY_DEFAULTS,
        effective_sl_tp_pct,
    )

    assert GRID_FAMILY_DEFAULT_SL_PCT == 5.0
    for sid in ("grid", "rgrid", "dgrid"):
        state = _default_state()
        state.update(RUNTIME_STRATEGY_DEFAULTS.get(sid, {}))
        state.update(SETTINGS_STRATEGY_DEFAULTS[sid])
        sl, _tp = effective_sl_tp_pct(sid, state)
        assert sl == GRID_FAMILY_DEFAULT_SL_PCT, (sid, sl)
    mid = _default_state()
    mid.update(RUNTIME_STRATEGY_DEFAULTS.get("mid", {}))
    mid.update(SETTINGS_STRATEGY_DEFAULTS["mid"])
    assert effective_sl_tp_pct("mid", mid)[0] == 5.0


def test_a_stop_smaller_than_the_first_orders_fees_is_refused_at_start():
    """SL-BELOW-FIRST-FILL-FEES: a 0.5%-of-$100 stop is $0.50; one $5,000 order
    at 50x costs ~$4.30 in and out. The rail would fire on fees before price
    moved, so Start refuses it and says why. The same stop at 5x is fine."""
    from src.nadobro.strategy.market_maker_plan import Market
    from src.nadobro.strategy.start_guards import settings_refusal
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    btc = Market(coin="BTC", max_leverage=50, min_order=100, trigger_orders=True)
    state = dict(runtime_strategy_default("mid"))
    state.update({"notional_usd": 100.0, "cycle_notional_usd": 100.0, "sl_pct": 0.5})
    refusal = settings_refusal("mid", dict(state, leverage=50), btc)
    assert refusal.reason == "tight_stop" and refusal.values["first_fees"] > 0.5
    # The stop loss it offers instead does start.
    works = refusal.values["works_from_pct"]
    assert works > 0.5 and settings_refusal("mid", dict(state, leverage=50, sl_pct=works), btc) is None
    assert settings_refusal("mid", dict(state, leverage=5), btc) is None
    # A disarmed stop has nothing to trip.
    assert settings_refusal("mid", dict(state, sl_pct=0, leverage=50), btc) is None


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_every_default_config_clears_its_own_fee_floor(monkeypatch, strategy):
    """The shipped defaults must start: default stop vs default size, at the 5x
    default leverage AND at the pair maximum a user may still pick."""
    from src.nadobro.strategy.market_maker_plan import Market
    from src.nadobro.strategy.start_guards import settings_refusal
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    btc = Market(coin="BTC", max_leverage=50, min_order=100, trigger_orders=True)
    for lev in (5, 50):
        assert settings_refusal(strategy, dict(runtime_strategy_default(strategy), leverage=lev), btc) is None, lev


@pytest.mark.parametrize("margin,lev", [(100.0, 5), (100.0, 50), (2000.0, 10)])
def test_mid_default_inventory_limit_scales_with_the_position(margin, lev):
    """MID-FIXED-DOLLAR-LIMITS: at defaults the inventory ceiling must be at
    least the side's own deployment — a fixed $75 cap under a $500+ quote muted
    that side after one fill — and the dollar budget latch is off (the session
    stop-loss is the loss limit)."""
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    state = dict(runtime_strategy_default("mid"))
    state.update({"notional_usd": margin, "cycle_notional_usd": margin, "leverage": lev})
    cfg = map_strategy_config("mid", state, Decimal("60000"), product="BTC", leverage=lev)
    assert cfg["inventory_soft_limit_quote"] >= cfg["order_amount_quote"]
    assert cfg["max_base_quote"] >= cfg["order_amount_quote"]
    assert cfg["expected_budget_usd"] == 0


def test_an_explicit_mid_inventory_limit_is_what_runs():
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    state = dict(runtime_strategy_default("mid"))
    state.update({"notional_usd": 100.0, "leverage": 5,
                  "inventory_soft_limit_usd": 120.0, "inventory_hard_limit_usd": 200.0})
    cfg = map_strategy_config("mid", state, Decimal("60000"), product="BTC", leverage=5)
    assert cfg["inventory_soft_limit_quote"] == Decimal("120.0")
    assert cfg["max_base_quote"] == Decimal("200.0")


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
@pytest.mark.parametrize("spread_factor", [0.75, 1.5, 2.0, 3.0])
def test_the_overlay_never_changes_level_count_or_order_size(strategy, spread_factor):
    """OVERLAY-REWRITES-LADDER: the grid derives its level count from
    band / spacing and its per-level size from total / count. The overlay scaled
    the spacing alone, so 4 x $1,250 became 3 x $1,667 and 2 levels became ONE
    order of the whole side. Widening must keep the user's levels and size."""
    from src.nadobro.engine.controllers.grid_trading import build_grid_config
    from src.nadobro.engine.executors.grid_executor import generate_grid_levels
    from src.nadobro.engine.types import TradeType
    from src.nadobro.strategy.overlay_actuator import apply_overrides_to_configs
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    for levels in (2, 4, 8):
        state = dict(runtime_strategy_default(strategy), leverage=5, levels=levels)
        cfg = map_strategy_config(strategy, state, Decimal("60000"), product="BTC", leverage=5)
        before = generate_grid_levels(build_grid_config(cfg, TradeType.BUY))
        total_before = cfg["total_amount_quote"]

        apply_overrides_to_configs(
            strategy, cfg, {"spread_factor": spread_factor, "size_factor": 1.25},
        )
        after = generate_grid_levels(build_grid_config(cfg, TradeType.BUY))

        assert len(after) == len(before) == levels, (strategy, levels, spread_factor)
        assert cfg["total_amount_quote"] == total_before
        assert cfg["step_pct"] == cfg["min_spread_between_orders"]
        # The near-mid edge does not move: a wider ladder steps AWAY from price.
        assert max(l.open_price for l in after) == max(l.open_price for l in before)


def test_default_mm_leverage_is_five_not_the_pair_maximum():
    """MM-DEFAULT-LEVERAGE-PAIR-MAX: with no leverage chosen the grid/MM family
    runs at 5x (capped by the pair); an explicit choice is honoured up to the
    pair maximum and never above it."""
    from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage

    assert resolve_mm_session_leverage({}, 50) == 5.0
    assert resolve_mm_session_leverage({}, 3) == 3.0
    assert resolve_mm_session_leverage({}, None) == 5.0
    assert resolve_mm_session_leverage({"mm_leverage_override": 20}, 50) == 20.0
    assert resolve_mm_session_leverage({"mm_leverage_override": 50}, 20) == 20.0
    assert resolve_mm_session_leverage({"mm_leverage_override": "bad"}, 50) == 5.0


def test_grid_does_not_set_fill_blind_limit_price_stop():
    """GRID-DUAL-UNIT fix: the grid config must NOT derive a hard ``limit_price``
    stop from sl_pct. That stop is mid-referenced and fill-blind, firing on a
    wick before the grid has filled — a premature stop-out on top of the
    margin-% rail. SL is the avg-entry barrier + the fee-aware session rail."""
    for strat in ("grid", "rgrid", "dgrid"):
        cfg = map_strategy_config(strat, {"sl_pct": 0.5, "tp_pct": 1.0}, MID, product=PRODUCT)
        assert float(cfg.get("limit_price") or 0) == 0.0


def test_classic_ladder_does_not_turn_a_margin_percent_into_a_level_barrier():
    """The classic ladder used to copy the user's %-of-margin sl/tp onto the
    executor's avg-entry barrier. That is a different quantity twice over — per
    LEVEL rather than per session, and leverage-blind — so it stopped out roughly
    ``levels`` times early and paid taker fees to do it. The ladder still takes
    profit per level the way a grid does (a filled BUY is closed by its paired
    SELL one step up); the SESSION stop is the rail's job."""
    cfg = map_strategy_config(
        "grid", {"sl_pct": 0.5, "tp_pct": 1.0, "fill_anchored": 0}, MID, product=PRODUCT
    )
    assert "triple_barrier_config" not in cfg
    assert float(cfg.get("limit_price") or 0) == 0.0
    # The user's numbers still reach the rail unchanged.
    assert effective_sl_tp_pct("grid", {"sl_pct": 0.5, "tp_pct": 1.0}) == (0.5, 1.0)


# --------------------------------------------------------------------------- #
# SLTP-EXACT (owner spec, 2026-08-28, from prod GRID #253: a 10%-of-$100 stop at  #
# 49x). The session SL/TP is a TOTAL-LOSS contract on the user's own money: "SL   #
# 10%" must REALIZE exactly -$10 — no more, no less; not before, not after.       #
#   * BASIS = NET %-of-margin (price - fees - funding = the user's real loss). #244 #
#     (5% SL, $4.56 fees, 40x) and #253 (10% SL, $7.34 fees, 49x) both fired near  #
#     the user's number on NET; the "stopped at $3.56" was a DISPLAY artifact —    #
#     the message showed GROSS price PnL, not the -10.90% NET that tripped it. The #
#     message now shows NET so the displayed loss matches the SL.                  #
#   * Nothing moves the number: a reserve for a fast market used to fire it at as  #
#     little as half (removed 2026-12-24, owner rule). Only the closing fee counts.#
# --------------------------------------------------------------------------- #


def test_the_stop_is_the_users_number_less_only_the_closing_fee():
    """Behaviour through the real rail: tests/strategy/test_sltp_rule_perp.py."""
    from src.nadobro.quant.sltp_overshoot import sl_trigger_pct

    assert sl_trigger_pct(10.0) == 10.0
    assert sl_trigger_pct(10.0, 2.0) == pytest.approx(8.0)
    assert sl_trigger_pct(0.0, 2.0) == 0.0            # disarmed stays disarmed


def test_sl_and_tp_judge_the_users_net_total_loss():
    """SLTP-EXACT: the SL and TP fire on the NET %-of-margin basis (pct_net = the
    user's REAL loss/gain, price - fees - funding), so "SL 10%" realizes exactly
    -10% of margin. Read as source (no import) so it runs in the pytest-only CI job."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    src = (repo / "src" / "nadobro" / "strategy" / "bot_runtime.py").read_text()
    assert "pct_net = pct" in src                          # rail judges the net basis
    assert "pct_net - 1e-9 <= -sl_trigger" in src          # SL on net total loss, buffered
    assert "pct_net - close_cost + 1e-9 >= tp_pct" in src  # TP on net total gain, after the close fee
    assert "pct_drawdown" not in src                       # no gross-only stop basis


def test_sltp_fast_poll_is_wired_into_the_cycle_and_scheduler():
    """SLTP-FAST-POLL: a decoupled safety poll enqueues rails-only "safety"
    cycles so a drawdown is caught between the strategy's slower trading ticks.
    Verified by reading source (no import) so it runs in the pytest-only CI job:
    the cycle honours safety_only (bypasses the interval gate, runs only the
    rails via _run_sltp_safety_rails, threads the flag to the worker), and the
    scheduler registers the poll, gates it, and skips bro and vol. A DN run with a
    limit is polled too: tests/strategy/test_sltp_rule_dn.py."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    br = (repo / "src" / "nadobro" / "strategy" / "bot_runtime.py").read_text()
    sched = (repo / "src" / "nadobro" / "runtime" / "scheduler.py").read_text()
    # Cycle: safety_only bypasses the trading interval gate and runs only rails.
    assert "safety_only: bool = False" in br
    assert "not safety_only and last_run > 0" in br
    assert "_run_sltp_safety_rails(" in br
    assert '"safety_only": _safety' in br            # threaded to the worker path
    # Scheduler: the poll is registered, kill-switchable, and skips bro/vol.
    assert "tick_sltp_safety" in sched
    assert "NADO_SLTP_FAST_POLL_ENABLED" in sched
    assert '"safety_only": True' in sched
    # vol is SPOT (no leverage overshoot) and its high-cadence poll amplified the
    # flat-in-cycle_gap spot-sweep risk — it must be skipped by the fast poll.
    assert '{"bro", "vol", ""}' in sched


def test_sltp_safety_poll_is_gated_behind_boot_standdown():
    """AUDIT-BOOT-2026-09-04-POLL-FLATTEN-RACE: the fast SL/TP safety poll can FLATTEN
    a position on a breach cycle, and start_scheduler() arms it early in boot —
    ~100 lines before boot_stand_down_strategies() clears orphaned 'running'
    sessions. It must stay parked until stand-down signals complete, so it cannot
    flatten an orphaned session during the boot window (session 312). Verified by
    reading source (no import) so it runs in the pytest-only CI job; the runtime
    behaviour is proven in tests/strategy/test_boot_stand_down_strategies.py."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    sched = (repo / "src" / "nadobro" / "runtime" / "scheduler.py").read_text()
    main_py = (repo / "main.py").read_text()
    # The poll checks the boot gate before enqueuing, plus a hard grace-ceiling fallback.
    assert "if not _sltp_safety_poll_armed():" in sched
    assert "def mark_boot_standdown_complete()" in sched
    assert "def note_boot_standdown_started()" in sched
    assert "NADO_BOOT_STANDDOWN_GRACE_SECONDS" in sched
    # main.py re-anchors the grace BEFORE the stand-down and re-arms the poll AFTER it.
    assert "mark_boot_standdown_complete()" in main_py
    i_standdown = main_py.index("boot_stand_down_strategies()")
    i_mark = main_py.index("mark_boot_standdown_complete()")
    i_note = main_py.index("note_boot_standdown_started()")
    assert i_note < i_standdown, "the grace timer must be re-anchored before boot stand-down runs"
    assert i_mark > i_standdown, "the poll must be re-armed only AFTER boot stand-down runs"


def test_vol_open_base_reaches_state_so_the_spot_sweep_guard_is_live():
    """VOL-OPEN-BASE-MERGE: the vol controller publishes ``vol_open_base``
    (still-held base; 0 when flat) so the spot-sweep sizer sells the exact held
    amount and 0 when flat. If it never reaches ``state`` the guard is dead and a
    stop firing while vol is flat can market-sell the user's OWN spot. Pin that
    the merge whitelist carries it (source read; no import for the pytest-only
    CI job)."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    br = (repo / "src" / "nadobro" / "strategy" / "bot_runtime.py").read_text()
    # It must be inside the _merge_vol_order_counters whitelist.
    start = br.index("def _merge_vol_order_counters")
    end = br.index("def ", start + 1)
    assert '"vol_open_base"' in br[start:end], "vol_open_base missing from the merge whitelist"


def test_venue_stop_is_gated_off_and_wired_as_a_reduce_only_backstop():
    """VENUE-STOP: an exchange-enforced reduce-only trigger order backstops the
    software rail (fires even if the bot lags/disconnects). Verified by reading
    source (no import) so it runs in the pytest-only CI job: the feature defaults
    OFF, the client wrapper is reduce-only with the correct per-side trigger, the
    price geometry puts a long stop below entry / short above, and the rail syncs
    it on the no-stop path and cancels it on the fired path."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    vs = (repo / "src" / "nadobro" / "strategy" / "venue_stop.py").read_text()
    nc = (repo / "src" / "nadobro" / "venue" / "nado_client.py").read_text()
    br = (repo / "src" / "nadobro" / "strategy" / "bot_runtime.py").read_text()
    geo = (repo / "src" / "nadobro" / "quant" / "stop_geometry.py").read_text()
    # Default OFF until testnet-validated.
    assert 'env_bool("NADO_VENUE_STOP_ENABLED", False)' in vs
    # Wrapper: reduce-only order + per-side trigger direction (long below, short above).
    assert "reduce_only=True" in nc
    assert '"mid_price_below" if position_is_long else "mid_price_above"' in nc
    # Geometry: long stop below entry, short above.
    assert "e * (1.0 - move) if is_long else e * (1.0 + move)" in geo
    # Rail wiring: sync on the no-stop path, cancel on the fired path.
    assert "sync_session_venue_stop(" in br
    assert "cancel_session_venue_stop(" in br
    # Lifecycle hardening (self-review 2026-08-25):
    #  - prices off the run's own result (rail margin basis) so a venue-stop fire
    #    lands where the rail also stands down (VENUE-STOP-REENTRY);
    #  - reconciles orphaned reduce-only stops by product (VENUE-STOP-ORPHAN);
    #  - min-reprice interval bounds churn (VENUE-STOP-CHURN);
    #  - cancelled on the fired + duration-cap + stale-session exits, which all
    #    end through _stop_session_steps -> _clear_stopped_run_triggers.
    assert "_stop_price(snap" in vs
    assert "reconcile_venue_stops(" in vs
    assert "NADO_VENUE_STOP_MIN_REPRICE_SECONDS" in vs
    steps = br[br.index("async def _stop_session_steps("):]
    assert "_clear_stopped_run_triggers(" in steps[:steps.index("\nasync def ", 1)]
    assert br.count("await _stop_session(") >= 3


# Note on DN-RAIL (Critical) and SLTP-GROSS / GRID-TP-DEAD:
# These live in bot_runtime/live_session/grid_executor and need a running
# session to assert directly. They are tracked as checklist items in
# docs/audit/SELF_REVIEW_WORKFLOW.md and should get dedicated integration tests
# when the fixes land. The cheapest structural guard ships below.


def test_dn_is_an_engine_mapped_strategy_so_a_rail_can_target_it():
    """DN must be a recognized engine strategy (precondition for a session rail).

    This does NOT prove the rail exists (audit DN-RAIL: it does not). It guards
    the precondition; see SELF_REVIEW_WORKFLOW.md checklist item DN-RAIL for the
    integration test to add alongside the fix.
    """
    assert "dn" in ENGINE_MAPPED_STRATEGIES


# ── ISO-UPNL-BLIND (VERIFIED 2026-07-26, fixed in this PR) ──────────────
# Nado's IsolatedPositionMetrics carries no est_pnl and no avg_entry_price
# (nado_protocol/utils/margin_manager.py:97-110) — only CROSS positions get
# them. live_session summed `est_pnl`, so every isolated position contributed
# 0.0 and the session SL/TP rail could not see an open isolated loss at all.
# Delta Neutral and copy trading BOTH run isolated, so their stop-loss was
# effectively disarmed against unrealized moves.
#
# The live fallback was worse: get_all_positions() rows have no
# `unrealized_pnl` key at all (they carry amount / signed_amount /
# entry_price / v_quote_balance), so that path returned 0.0 for CROSS
# positions too whenever the DB row was stale.


def test_isolated_position_upnl_is_derived_not_dropped():
    """An isolated position with no venue est_pnl must still yield real uPnL."""
    from src.nadobro.quant.portfolio_calculator import derive_unrealized_pnl

    # Venue identity: uPnL = signed_size * mark + v_quote_balance.
    # Short 0.3062 BTC opened at 65475.7, mark 65485.5 -> a LOSS.
    iso = {
        "product_id": 2, "side": "short", "amount": "0.3062",
        "signed_amount": "-0.3062", "entry_price": "65475.7",
        "v_quote_balance": "20048.659340000002",
        # no est_pnl — exactly what the venue returns for isolated
    }
    upnl = derive_unrealized_pnl(iso, mark_price="65485.5")
    assert upnl is not None, "isolated uPnL must not be dropped"
    assert float(upnl) < 0, "a short below entry must report a LOSS, not 0.0"
    assert abs(float(upnl) - (-3.0)) < 0.01


# What get_open_position_rows_for_product returns for an isolated row: the venue's
# IsolatedPositionMetrics has no entry, liquidation price or PnL, so they are NULL.
def _isolated_db_row() -> dict:
    import time

    return {"side": "long", "size": 1.0, "avg_entry_price": None, "est_liq_price": None, "est_pnl": None,
            "margin_used": 100.0, "leverage": 30.0, "isolated": True, "synced_ts": time.time()}


class _IsolatedVenue:
    """Long 1 opened at 3000, now 2700, as NadoClient reports an isolated child."""

    denied = False

    def get_market_price(self, _pid):
        return {"mid": 2700.0}

    def get_all_positions(self):
        if self.denied:
            raise RuntimeError("rate limited")
        return [{"product_id": 4, "amount": 1.0, "signed_amount": 1.0, "side": "LONG", "price": 0.0,
                 "v_quote_balance": -3000.0}]


def _isolated_position(venue) -> dict:
    from unittest import mock

    pytest.importorskip("psycopg2")
    from src.nadobro.trading import live_session

    with mock.patch("src.nadobro.models.database.get_open_position_rows_for_product",
                    lambda *_a, **_k: [_isolated_db_row()]):
        return live_session._venue_position(1, "mainnet", 4, venue)


def test_isolated_upnl_reaches_the_session_rail():
    """unknownoutcomesiblings-03: a FRESH stored isolated row cannot be priced, and
    adding it as $0 blinded the stop to the whole loss. The venue read prices it."""
    view = _isolated_position(_IsolatedVenue())
    assert abs(view["upnl"] - (-300.0)) < 1e-6
    assert not view.get("unknown")


def test_an_isolated_position_nobody_can_price_is_unknown_not_flat_pnl():
    venue = _IsolatedVenue()
    venue.denied = True
    view = _isolated_position(venue)
    assert view["unknown"] is True and view["size_signed"] == 1.0


def test_cross_position_with_explicit_est_pnl_is_unchanged():
    """Regression guard: the venue's own cross est_pnl still wins."""
    from src.nadobro.quant.portfolio_calculator import derive_unrealized_pnl

    cross = {"side": "short", "amount": "10", "signed_amount": "-10",
             "avg_entry_price": "1933.9", "est_pnl": "-315.55"}
    assert float(derive_unrealized_pnl(cross)) == -315.55


# ==========================================================================
# R-Grid SL/TP coverage (2026-08-06)
# ==========================================================================
# R-Grid moved to its own controller + taker executor. Its SL/TP must still be
# the %-of-margin SESSION rail (live PnL incl. uPnL, judged net of fees) — and
# must NOT ALSO become a price-move barrier on the same user number.
def test_rgrid_sltp_is_the_session_rail_only_never_also_a_price_barrier():
    cfg = map_strategy_config(
        "rgrid",
        {"sl_pct": 0.5, "tp_pct": 1.0,
         "rgrid_stop_loss_pct": 2.0, "rgrid_take_profit_pct": 5.0},
        MID, product=PRODUCT,
    )
    assert cfg.get("triple_barrier_config") is None, (
        "the same user number must be either a barrier or a rail, never both"
    )
    assert float(cfg.get("limit_price") or 0) == 0.0
    assert effective_sl_tp_pct(
        "rgrid", {"rgrid_stop_loss_pct": 2.0, "rgrid_take_profit_pct": 5.0}
    ) == (2.0, 5.0)


def test_rgrid_is_on_the_session_rail_branch_in_the_cycle():
    """Structural guard: the rail only runs for the strategies named in
    bot_runtime._run_cycle. If rgrid ever drops out of that tuple its stop stops
    existing — silently, because nothing else enforces it for this controller."""
    from pathlib import Path

    # Read the SOURCE rather than importing bot_runtime. This is a structural
    # guard, so it must not need the module to be importable: the Strategy
    # Self-Review CI job installs only pytest, and importing bot_runtime pulls in
    # psycopg2 (models/database.py), which fails there and nowhere else.
    text = Path("src/nadobro/strategy/bot_runtime.py").read_text()
    start = text.index("async def _run_cycle")
    end = text.find("\nasync def ", start + 1)
    source = text[start:end if end != -1 else len(text)]
    assert 'if strategy in ("grid", "rgrid", "dgrid", "mid"):' in source, (
        "rgrid must stay on the session SL/TP rail branch"
    )
    assert "_evaluate_session_pnl_rail" in source


def test_rgrid_and_dgrid_are_engine_mapped_so_a_rail_can_target_them():
    from src.nadobro.strategy.engine_runtime import ENGINE_MAPPED_STRATEGIES

    assert "rgrid" in ENGINE_MAPPED_STRATEGIES
    assert "dgrid" in ENGINE_MAPPED_STRATEGIES


# ==========================================================================
# Pre-existing [VERIFIED] findings — self-review audit 2026-08-06
# ==========================================================================
# Recorded as strict xfails per the triage protocol: they were found by the
# audit, they are NOT regressions from the R-Grid/D-Grid work, and fixing either
# changes live stop behaviour for real grid/dgrid sessions — a product call, not
# a silent one. When each is fixed the marker must be deleted in the same PR
# (strict mode turns an XPASS into a failure, which is the cue).
def test_dgrid_sltp_is_not_applied_as_both_a_barrier_and_a_rail():
    """DGRID-DUAL-UNIT-SLTP — FIXED. The user's %-of-margin SL/TP no longer become
    a per-level price barrier: the session rail is the single enforcement point,
    as it already was for rgrid and mid."""
    cfg = map_strategy_config(
        "dgrid", {"notional_usd": 100.0, "rgrid_stop_loss_pct": 0.8,
                  "rgrid_take_profit_pct": 1.2},
        MID, product=PRODUCT,
    )
    rail_sl, _ = effective_sl_tp_pct("dgrid", {"rgrid_stop_loss_pct": 0.8,
                                               "rgrid_take_profit_pct": 1.2})
    barrier = cfg.get("triple_barrier_config")
    barrier_sl = float(getattr(barrier, "stop_loss", 0) or 0)
    assert not (rail_sl > 0 and barrier_sl > 0), (
        f"the same 0.8% is a {barrier_sl} price-move barrier AND a {rail_sl}% "
        "of-margin rail"
    )
    nested = cfg.get("trend_rgrid") or {}
    assert "triple_barrier_config" not in nested, (
        "the nested R-Grid mapping reintroduced a price barrier on dgrid's trend leg"
    )


def test_overlay_cannot_touch_the_executor_barrier_at_all():
    """OVERLAY-BARRIER-UNITS. The overlay's sl_pct/tp_pct are % of MARGIN; the
    executor barrier is a PRICE-return fraction. The overlay used to convert one
    into the other with a bare /100, which both mixed units (off by ``leverage``)
    and overwrote the user's configured barrier. It must leave the barrier alone."""
    from src.nadobro.llm.signal_engine import Signal
    from src.nadobro.strategy.overlay_actuator import (
        apply_overrides_to_configs, compute_overrides,
    )

    from src.nadobro.engine.types import TripleBarrierConfig

    user_tp_pct, user_sl_pct = 1.2, 0.8
    chop = Signal(regime="chop", sl_pct=0.64, tp_pct=0.96, confidence=0.5)
    cfg = map_strategy_config(
        "dgrid", {"notional_usd": 100.0, "rgrid_stop_loss_pct": user_sl_pct,
                  "rgrid_take_profit_pct": user_tp_pct},
        MID, product=PRODUCT,
    )
    # The mapping emits none at all now; a hand-set one must survive untouched too.
    assert "triple_barrier_config" not in cfg
    before = TripleBarrierConfig(take_profit=Decimal("0.01"), stop_loss=Decimal("0.005"))
    cfg["triple_barrier_config"] = before
    apply_overrides_to_configs("dgrid", cfg, compute_overrides("dgrid", chop))
    assert cfg["triple_barrier_config"] is before, "the overlay rewrote the barrier"


def test_no_engine_strategy_emits_a_session_sltp_as_a_price_barrier():
    """One number, one unit, one enforcement point — for every MM strategy."""
    for strategy in ("grid", "rgrid", "dgrid", "mid"):
        cfg = map_strategy_config(
            strategy,
            {"notional_usd": 100.0, "rgrid_stop_loss_pct": 0.8,
             "rgrid_take_profit_pct": 1.2, "sl_pct": 0.8, "tp_pct": 1.2,
             "mm_leverage_override": 49},
            MID, product=PRODUCT,
        )
        barrier = cfg.get("triple_barrier_config")
        assert barrier is None or (
            getattr(barrier, "stop_loss", None) is None
            and getattr(barrier, "take_profit", None) is None
        ), f"{strategy} still carries a price-move barrier for a %-of-margin number"
        assert float(cfg.get("limit_price") or 0) == 0.0, strategy


def test_dgrid_tp_tiers_receive_a_percent_not_a_fraction():
    """DGRID-TP-TIER-UNITS. ``DynamicGridController._tp_tier_ladder`` reads
    ``cfg["tp_pct"]`` as a PERCENT and compares the ladder against ``upnl_pct``,
    also a percent. The mapping handed it the /100 fraction, making every tier
    100x too small: with the shipped 1.2% TP the tiers landed at 0.004/0.008/0.012
    % of margin, so D-Grid scaled out a third of the position on the first
    favourable tick and never let a winner run."""
    cfg = map_strategy_config(
        "dgrid", {"notional_usd": 100.0, "rgrid_stop_loss_pct": 0.8,
                  "rgrid_take_profit_pct": 1.2},
        MID, product=PRODUCT,
    )
    assert float(cfg["tp_pct"]) == 1.2, "tier ladder needs a percent"
    assert float(cfg["sl_pct"]) == 0.8
    # And the ladder it produces tops out AT the user's TP, in % of margin.
    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    c = DynamicGridController(
        user_id=1, orchestrator=ExecutorOrchestrator(),
        adapter=MockNadoAdapter(mid=MID), inventory=InventoryRepository(),
        configs={**cfg, "trading_pair": PRODUCT, "tp_margin_basis": Decimal(100)},
    )
    tiers, basis = c._tp_tier_ladder()
    assert max(tiers) == pytest.approx(1.2), tiers
    assert basis == Decimal(100)


# ==========================================================================
# Self-audit 2026-08-08 (pre-merge, whole branch). These were recorded as strict
# xfails and then FIXED, so the markers are gone and they are live regressions
# tests now — the step cap bounds the PYRAMID (levels * step) on both the fee and
# the adverse-price axis, and a disarmed TP no longer arms a phantom tier ladder.
# ==========================================================================
def test_the_rgrid_step_cap_budgets_the_exit_it_will_actually_pay():
    """R-Grid pyramids: each break adds a step, so exposure grows to
    ``levels * step`` (bounded by the net-exposure cap). The trailing stop then
    crosses ``abs(net)`` — the whole pyramid — while
    ``rgrid_sizing.resolve_step_quote`` bounds the budget against
    ``taker_round_trip_cost(step)``, a SINGLE step.

    At the shipped defaults on a 50x pair ($100 margin, 4 levels, 0.8% SL) the cap
    certifies "~3 round trips fit" while one exit on the full pyramid eats a large
    share of the whole $0.80 budget. The user sees R-Grid stop out on its own exit.
    """
    from src.nadobro.quant.rgrid_sizing import (
        TAKER_ROUND_TRIP_RATE, resolve_step_quote,
    )

    deployed, levels = Decimal(5000), 4          # $100 at 50x
    plan = resolve_step_quote(
        deployed_quote=deployed, levels=levels,
        stop_budget_usd=Decimal("0.80"),          # 0.8% of $100
        band_frac=Decimal("0.001"),
    )
    pyramid = plan.step * Decimal(levels)
    exit_fee = pyramid * (Decimal(str(TAKER_ROUND_TRIP_RATE)) / Decimal(2))
    assert exit_fee <= plan.stop_budget_usd / Decimal(2), (
        f"one exit on the {pyramid} pyramid costs {exit_fee}, over half the "
        f"{plan.stop_budget_usd} stop budget the cap sized against one "
        f"{plan.step} step"
    )


def test_the_rgrid_pyramid_can_move_a_band_before_the_rail_fires():
    """R-Grid's own exit needs a full ``band`` pullback to become postable. If the
    pyramid is large enough that ``band`` of adverse move exceeds the stop budget,
    the rail always wins and the strategy can never exit on its own terms — "the
    user never sees a losing trade, just a strategy that keeps stopping"."""
    from src.nadobro.quant.rgrid_sizing import (
        TAKER_ROUND_TRIP_RATE, resolve_step_quote,
    )

    band, budget = Decimal("0.001"), Decimal("0.80")     # 10bp band, $0.80 stop
    plan = resolve_step_quote(deployed_quote=Decimal(5000), levels=4,
                              stop_budget_usd=budget, band_frac=band)
    pyramid = plan.step * Decimal(4)
    loss_at_one_band = pyramid * (band + Decimal(str(TAKER_ROUND_TRIP_RATE)))
    assert loss_at_one_band <= budget, (
        f"a single band of adverse move on the {pyramid} pyramid loses "
        f"{loss_at_one_band}, past the {budget} rail — the exit leg can never "
        f"become postable first"
    )


def test_a_disarmed_dgrid_tp_does_not_arm_a_phantom_tier_ladder():
    """``map_strategy_config`` substitutes ``_tp_pct = _f(settings, "tp_pct", 0.6)``
    whenever the strategy's own key resolves to <= 0. For dgrid the key is
    ``rgrid_take_profit_pct``, so an explicit 0 (user disarmed TP) becomes 0.6 and
    the tier ladder scales out at a fifth of a percent of margin — while the rail's
    TP stays disarmed. It also makes dynamic_grid's documented "no TP set keeps the
    legacy tiers" branch unreachable from the mapper."""
    cfg = map_strategy_config(
        "dgrid",
        {"notional_usd": 100.0, "rgrid_take_profit_pct": 0.0,
         "rgrid_stop_loss_pct": 0.8},
        MID, product=PRODUCT,
    )
    rail_sl, rail_tp = effective_sl_tp_pct(
        "dgrid", {"rgrid_take_profit_pct": 0.0, "rgrid_stop_loss_pct": 0.8})
    assert rail_tp == 0.0, "premise: the user's TP is disarmed"
    assert float(cfg.get("tp_pct") or 0) == 0.0, (
        f"the rail is disarmed but the tier ladder got tp_pct="
        f"{cfg.get('tp_pct')}, arming a scale-out the user switched off"
    )


def test_the_dgrid_tier_denominator_is_the_margin_the_rail_measures():
    """DGRID-TIER-BASIS. The tier ladder is anchored to the user's TP, so its
    denominator must be the rail's margin. It used to be the DEPLOYMENT basis,
    which resolves cycle-first while the rail resolves notional-first: with
    cycle 250 / margin 100 the tiers demanded $1/$2/$3 while the rail took profit
    at $1.20 (ladder dead above rung one); with cycle 50 they fired at HALF the
    user's TP. Same hazard the R-Grid step cap already fixed."""
    from src.nadobro.trading.live_session import _resolve_margin

    for conf in (
        {"notional_usd": 100.0, "rgrid_take_profit_pct": 1.2},
        {"notional_usd": 100.0, "cycle_notional_usd": 250.0,
         "rgrid_take_profit_pct": 1.2},
        {"notional_usd": 100.0, "cycle_notional_usd": 50.0,
         "rgrid_take_profit_pct": 1.2},
    ):
        cfg = map_strategy_config("dgrid", conf, MID, product=PRODUCT)
        basis = float(cfg["tp_margin_basis"])
        rail = float(_resolve_margin(conf, None) or 0)
        assert basis == rail, (
            f"tier basis {basis} != rail margin {rail} for {conf} — the scale-out "
            f"and the stop measure the same percent against different dollars"
        )


# ==========================================================================
# Self-review audit 2026-08-12 — [VERIFIED] findings, recorded not fixed
# ==========================================================================
# Strict xfails per the triage protocol. These came out of the audit fan-out on
# the signal-advisor / copy-pause branch. None is fixed here: each changes live
# order sizing or live stop behaviour for real sessions, which is a product call.
# When one is fixed, strict mode turns the XPASS into a failure — delete the
# marker in the same PR as the fix.


@pytest.mark.xfail(strict=True, reason="ADVISOR-SIZE-SIGN: confidence is a magnitude "
                                      "multiplier on a SIGNED scale, so LOWERING it "
                                      "weakens a trim instead of deepening it")
def test_lowering_advisor_confidence_never_increases_the_overlay_size_factor():
    """ADVISOR-SIZE-SIGN — pre-existing, on the risk-REDUCING path.

    ``signal_advisor`` promises "Nothing here can raise size". But
    ``overlay_actuator`` computes ``size_factor = 1 + 0.25 * scale * confidence``
    where ``scale`` carries the DIRECTION. So when the engine wants to reduce
    (``scale < 0``), lowering confidence moves the factor back toward 1.0 — a
    SHALLOWER cut, i.e. MORE notional. The tier increases risk precisely when it
    is trying to reduce it.

    This is the disagree / negative-delta path, which the 2026-08 conviction clamp
    did not touch: ``min(confidence, signal.confidence)`` already discarded
    positive deltas there. Bounded by the 0.05 dead-band in ``stabilize_overrides``
    and by the downstream ``max_single_order_quote`` clamp.

    Invariant that should hold: a LOWER advisory confidence never yields a larger
    ``size_factor``. Fix: derive size from ``abs(scale)`` so confidence is an
    unambiguous risk dial, or floor the factor at its pre-advisor value.
    """
    from src.nadobro.llm.signal_advisor import _apply
    from src.nadobro.llm.signal_engine import Signal
    from src.nadobro.strategy.overlay_actuator import compute_overrides

    # Engine reads a downtrend and wants to TRIM: bias < 0 => scale < 0.
    base = Signal(bias=-0.8, regime="trend_down", entry_ok=True, scale=-0.48,
                  confidence=0.60)
    shaded = _apply(base, {"agree": False, "confidence_delta": -0.15,
                           "provider": "test"})
    assert shaded.confidence < base.confidence, "precondition: confidence dropped"

    before = float(compute_overrides("grid", base)["size_factor"])
    after = float(compute_overrides("grid", shaded)["size_factor"])
    assert after <= before, (
        f"lowering confidence raised size_factor {before:.4f} -> {after:.4f}"
    )


# ── Moved out, deliberately ─────────────────────────────────────────────────
# Two guardrails from the 2026-08-12 audit are BEHAVIOURAL — they drive the real
# _maybe_apply_overlay and _evaluate_session_pnl_rail — so they transitively import
# models.database and need psycopg2. This file is run by .github/workflows/
# self-review.yml with `pip install pytest` and NOTHING else, on purpose: the
# invariants must stay runnable with zero project dependencies. Guarding them with
# importorskip would silently skip them in the very job meant to enforce them, so
# they live next to the harnesses they use instead:
#
#   GRID-TOTALQUOTE-UNCAPPED / DGRID-TOTALQUOTE-UNCAPPED (FIXED)
#     -> tests/services/test_overlay_wiring.py
#        test_no_overlay_scaled_size_key_can_exceed_the_risk_cap[grid|dgrid]
#   OVERLAY-DISARMED-BARRIER-ARMS (FIXED)
#     -> tests/services/test_session_safety_rails.py
#        test_a_disarmed_user_barrier_is_never_armed_by_a_stale_overlay_value
#
# Both run in the full pytest job. Keep this pointer in step with them.


def test_rgrid_band_exit_always_sits_outside_the_trail_arm_point():
    """RGRID-EXITBAND-INVERT — FIXED.

    rgrid's docstring states the invariant that makes it profitable: the band exit
    fires at ``avg_entry x (1 - exit_band)`` and is LOSS-ONLY by construction, so the
    trail must arm strictly INSIDE it. Shipped the other way round, "the loss-only
    exit always won" — the configuration that measured -85.27.

    ``exit_band_cap`` is computed once in ``map_strategy_config`` from the UNSCALED
    band, while the overlay rescales ``spread_ask_pct`` live by up to 3x and pushes
    it onto the controller. The exit was ceilinged by that stale cap and the arm was
    not, so they crossed — and because the overlay only widens the spread BECAUSE the
    tape is volatile, the inversion armed itself exactly when noise was largest.

    The two are now derived jointly (``_exit_geometry``). Per the 2026-08-13 product
    ruling ("when the strategy is in profit, the wins shouldn't be capped"), the
    reconciliation WIDENS THE EXIT to arm + band and leaves the arm where the
    geometry derives it — the user's %-of-margin session rail is the backstop when
    that exceeds the stop budget. The arm is never shrunk to fit the cap.
    """
    from src.nadobro.engine.controllers.rgrid import RGridController
    from src.nadobro.quant.rgrid_sizing import TAKER_ROUND_TRIP_RATE, arm_pct

    def _ctrl(band_bp, reset_pct, cap_bp):
        c = object.__new__(RGridController)
        c.spread_ask_pct = Decimal(str(band_bp)) / Decimal(10000)
        c.spread_floor_half_pct = Decimal("0.00015")
        c.reset_threshold_pct = Decimal(str(reset_pct))
        c._cfg = {"exit_band_cap": str(Decimal(str(cap_bp)) / Decimal(10000)),
                  "exit_band_mult": "0"}
        c.cfg = lambda k, d=None: c._cfg.get(k, d)
        c.user_id = 1
        c.trading_pair = "BTC-PERP"
        return c

    # Sweep the overlay's full scaling range against a cap sized from the UNSCALED
    # band — the exact seam that produced the inversion.
    violations = []
    for base_bp in (5.0, 10.0, 20.0):
        for reset in (0.002, 0.005, 0.01):
            for cap_bp in (15.0, 30.0, 60.0):
                for mult in (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0):
                    c = _ctrl(base_bp * mult, reset, cap_bp)
                    exit_band, arm = c._exit_geometry()
                    if not exit_band > arm:
                        violations.append((base_bp, reset, cap_bp, mult, exit_band, arm))
                    assert arm >= TAKER_ROUND_TRIP_RATE, (
                        "an arm under the round-trip cost books a 'profit' smaller "
                        "than the cost of taking it"
                    )
                    # The ruling: the arm is the profit-taking trigger and is NEVER
                    # pulled inward to fit the cap — that is what capped winners.
                    assert arm == arm_pct(c._band(), c.reset_threshold_pct), (
                        "the arm was shrunk to fit the cap instead of widening exit"
                    )
    assert not violations, f"exit_band <= arm at {len(violations)} points: {violations[:3]}"


def test_the_exit_geometry_fix_is_a_no_op_where_the_invariant_already_held():
    """The +487 measurement from commit #222 must still describe live code.

    Whenever the cap does not bind, the derived pair is returned UNMODIFIED — so the
    fix cannot have moved the geometry that measurement was taken on. Pinned rather
    than argued: with A = arm_pct and D = exit_band_frac = A + band, D > A always,
    so cap <= 0 or cap >= D takes the identity branch.
    """
    from src.nadobro.engine.controllers.rgrid import RGridController
    from src.nadobro.quant.rgrid_sizing import arm_pct, exit_band_frac

    c = object.__new__(RGridController)
    c.spread_ask_pct = Decimal("0.0010")          # 10bp, the measured config
    c.spread_floor_half_pct = Decimal("0.00015")
    c.reset_threshold_pct = Decimal("0.002")
    c._cfg = {"exit_band_cap": "0.003", "exit_band_mult": "0"}   # 30bp, does not bind
    c.cfg = lambda k, d=None: c._cfg.get(k, d)
    c.user_id = 1
    c.trading_pair = "BTC-PERP"

    band = c._band()
    exit_band, arm = c._exit_geometry()
    assert arm == arm_pct(band, c.reset_threshold_pct), "arm was altered at x1.0"
    assert exit_band == exit_band_frac(band, c.reset_threshold_pct), "exit altered at x1.0"


def test_the_trail_giveback_tracks_the_clamped_arm():
    """Give-back == arm is what puts the armed stop at breakeven. It used to be a
    second INDEPENDENT derivation, so once the arm could be clamped the two would
    diverge and the stop would sit below entry."""
    from src.nadobro.engine.controllers.rgrid import RGridController

    c = object.__new__(RGridController)
    c.spread_ask_pct = Decimal("0.0030")          # 30bp: overlay-scaled 3x
    c.spread_floor_half_pct = Decimal("0.00015")
    c.reset_threshold_pct = Decimal("0.002")
    c._cfg = {"exit_band_cap": "0.003", "exit_band_mult": "0", "trail_giveback_mult": "0"}
    c.cfg = lambda k, d=None: c._cfg.get(k, d)
    c.user_id = 1
    c.trading_pair = "BTC-PERP"

    assert c._trail_giveback() == c._arm_pct()


def test_dgrid_reversal_flip_respects_the_classifier_hysteresis():
    """DGRID-REVERSAL-FLIPFLOP — FIXED.

    ``variance_regime`` carries hysteresis and a directional release added
    specifically to stop side-flapping. The reversal path used to ignore
    ``last_direction`` / ``last_is_trend`` and arm a counter-trend ladder
    inside a declared trend (0.4% retrace → SHORT inside a 1.46-VR uptrend,
    classifier flipped it back ~60s later). It now consults that state and
    stays. Behavioural pin:
    ``test_dgrid_reversal_does_not_arm_a_short_inside_an_uptrend``.
    """
    import inspect

    from src.nadobro.engine.controllers import dynamic_grid

    src = inspect.getsource(dynamic_grid.DynamicGridController._maybe_reversal_flip)
    assert ("last_direction" in src) and ("last_is_trend" in src), (
        "_maybe_reversal_flip changes side without consulting the classifier's "
        "hysteresis, so it can arm a counter-trend ladder inside a declared trend"
    )


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
@pytest.mark.parametrize("spread_bp", [0.0, 0.1, 2.0, 3.0])
def test_a_grid_level_round_trip_can_never_complete_at_a_loss(strategy, spread_bp):
    """DGRID-FEE-FLOOR — FIXED.

    Each level's close leg sits exactly one step from its open leg, so a completed
    level earns ``step`` GROSS while paying a resting round trip: 1.5bp maker per
    side plus the 1bp builder routing policy locks on to both legs = 5bp. The
    mapper floored the step only when it was ZERO, so any positive value passed
    through raw — and the UI shipped a "Spread 2bp" preset button (plus a 3bp Turbo
    preset) with a settable range down to 0.1bp. Every completed level at those
    settings was a guaranteed net loss: the bot paid to trade.
    ``dgrid_min_spread_bp`` looked like the floor but only reaches
    ``spread_floor_half_pct``, which this path never reads.

    The invariant is "no level can complete at a LOSS", i.e. step >= fee round
    trip. Break-even is the boundary; how far ABOVE it a level should sit is a
    profit target and therefore a tuning decision for the operator, not something
    this floor should invent. ``dgrid_min_spread_bp`` still raises the floor when
    the user sets it higher.
    """
    from src.nadobro.quant.vol_fee_estimator import MIXED_ROUND_TRIP_RATE

    cfg = map_strategy_config(
        strategy, {"dgrid_spread_bp": spread_bp, "spread_bp": spread_bp},
        MID, product=PRODUCT,
    )
    step = Decimal(str(cfg.get("step_pct") or cfg.get("min_spread_between_orders") or 0))
    assert step >= MIXED_ROUND_TRIP_RATE, (
        f"{strategy} level round trip {step * 10000:.2f}bp is under the "
        f"{MIXED_ROUND_TRIP_RATE * 10000:.2f}bp worst-case round trip — a completed "
        "level loses money"
    )


def test_a_user_spread_above_the_fee_floor_is_left_alone():
    """The floor must not flatten a deliberate wider spread into itself."""
    cfg = map_strategy_config("dgrid", {"dgrid_spread_bp": 25.0}, MID, product=PRODUCT)
    step = Decimal(str(cfg.get("step_pct") or cfg.get("min_spread_between_orders") or 0))
    assert step == Decimal("0.0025"), f"25bp spread was altered to {step}"


def test_dgrid_min_spread_bp_now_raises_the_step_floor():
    """``dgrid_min_spread_bp`` had its own button and card row but only reached
    ``spread_floor_half_pct``, which the manual-step path never read — a dead
    input. It must now bind when it is above the fee floor."""
    cfg = map_strategy_config(
        "dgrid", {"dgrid_spread_bp": 1.0, "dgrid_min_spread_bp": 12.0},
        MID, product=PRODUCT,
    )
    step = Decimal(str(cfg.get("step_pct") or cfg.get("min_spread_between_orders") or 0))
    assert step == Decimal("0.0012"), f"dgrid_min_spread_bp ignored (step={step})"


# ==========================================================================
# OVERLAY-UNDOES-STEP-FLOOR (audit 2026-08-13, FIXED)
# ==========================================================================
@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
def test_the_overlay_can_never_shrink_a_level_step_below_the_round_trip(strategy):
    """The mapper floors the per-level step at the worst-case round trip (6.8bp),
    but the overlay then scales spread keys by as little as 0.75x and clamped the
    result against a stale 1.5bp PER-SIDE constant — so a floored 6.8bp step became
    5.1bp, under the very cost the floor exists to clear. The mapped floor now
    travels in ``step_floor_pct`` and the step is clamped against ITS OWN quantity
    (a whole round trip) rather than a half-spread.
    """
    from src.nadobro.quant.vol_fee_estimator import MIXED_ROUND_TRIP_RATE
    from src.nadobro.strategy.overlay_actuator import apply_overrides_to_configs

    cfg = map_strategy_config(
        strategy, {"notional_usd": 100, "leverage": 5, "spread_bp": 2.0,
                   "dgrid_spread_bp": 2.0, "levels": 4, "fill_anchored": 0},
        MID, product=PRODUCT,
    )
    apply_overrides_to_configs(strategy, cfg, {"spread_factor": 0.75})

    step = cfg.get("min_spread_between_orders")
    assert step is not None
    assert Decimal(str(step)) >= MIXED_ROUND_TRIP_RATE, (
        f"{strategy}: overlay shrank the level step to {Decimal(str(step)) * 10000:.2f}bp, "
        f"under the {MIXED_ROUND_TRIP_RATE * 10000:.2f}bp round trip it must clear"
    )


def test_the_overlay_respects_a_user_raised_step_floor():
    """dgrid_min_spread_bp can raise the floor above the fee minimum; the overlay
    must honour that too, which is why the mapper ships the resolved value."""
    from src.nadobro.strategy.overlay_actuator import apply_overrides_to_configs

    cfg = map_strategy_config(
        "dgrid", {"notional_usd": 100, "leverage": 5, "dgrid_spread_bp": 20.0,
                  "dgrid_min_spread_bp": 18.0, "levels": 4},
        MID, product=PRODUCT,
    )
    apply_overrides_to_configs("dgrid", cfg, {"spread_factor": 0.75})
    assert Decimal(str(cfg["min_spread_between_orders"])) >= Decimal("0.0018")


def test_the_overlay_can_never_quote_a_side_through_the_fee_floor():
    """The per-SIDE floor was also stale: 1.5bp predated the mandatory 1bp builder
    leg, so the overlay could quote a 3bp round trip against a 5bp cost."""
    from src.nadobro.quant.vol_fee_estimator import MAKER_ROUND_TRIP_RATE
    from src.nadobro.strategy.overlay_actuator import apply_overrides_to_configs

    cfg = map_strategy_config(
        "mid", {"notional_usd": 100, "spread_bp": 2.0}, MID, product=PRODUCT,
    )
    apply_overrides_to_configs("mid", cfg, {"spread_factor": 0.75})
    half = MAKER_ROUND_TRIP_RATE / Decimal(2)
    for key in ("spread_bid_pct", "spread_ask_pct"):
        assert Decimal(str(cfg[key])) >= half, (
            f"{key} quoted through the per-side fee floor"
        )


def test_an_armed_rgrid_trail_latches_its_giveback():
    """RGRID-TRAIL-LOOSENS — FIXED.

    ``_trail_price`` used to re-derive give-back from the LIVE band, so an
    overlay/ATR widening moved an already-armed stop further from the peak.
    The give-back is now latched at arm. Behavioural pin:
    ``test_an_armed_trail_does_not_loosen_when_the_band_widens``.
    """
    import inspect

    from src.nadobro.engine.controllers import rgrid

    track = inspect.getsource(rgrid.RGridController._track_trail)
    price = inspect.getsource(rgrid.RGridController._trail_price)
    reset = inspect.getsource(rgrid.RGridController._reset_exposure_window)
    assert "_latched_giveback" in track and "_latched_giveback" in price, (
        "the trailing stop still re-derives give-back from the live band after arm"
    )
    assert "_latched_giveback" in reset, (
        "going flat must clear the latched give-back with the rest of the window"
    )


def test_dgrid_trend_phase_delegates_to_the_rgrid_follower():
    """D-Grid trend phase is R-Grid (add with the move), not ReverseGridExecutor."""
    import inspect

    from src.nadobro.engine.controllers import dynamic_grid

    src = inspect.getsource(dynamic_grid)
    assert "from src.nadobro.engine.controllers.rgrid import RGridController" in src
    assert "reverse_grid_executor" not in src
    assert "flatten_now" in inspect.getsource(
        dynamic_grid.DynamicGridController._flip_to
    )


def test_dgrid_stop_in_trend_phase_cancels_the_delegates_venue_triggers():
    """SLTP-TRACER / DGRID-AUDIT 2026-08-28 (CRITICAL): D-Grid's trend delegate is a
    trigger ReverseGridController holding its entry rungs + stop as VENUE TRIGGER
    orders — off the resting-order path the orchestrator's executor batch-cancel and
    close_all_positions use. Before the fix D-Grid had no on_stop, so a session-rail
    stop (or user stop / redeploy stand-down) left the entry rungs (NOT reduce-only)
    ARMED — a later cross would RE-OPEN an unmonitored position with no rail running.
    on_stop must tear the delegate down on EVERY stop path."""
    import asyncio

    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    async def body():
        a = MockNadoAdapter(mid=Decimal("100"), venue_held={"P": Decimal(0)})
        trend_cfg = {"trading_pair": "P", "levels": 2, "step_pct": Decimal("0.01"),
                     "order_amount_quote": Decimal("100"), "revgrid_chop_stand_down": False}
        cfg = {"trading_pair": "P", "total_amount_quote": "100", "levels_count": 2,
               "dgrid_trend_follow": 1, "trend_uses_trigger": True, "trend_rgrid": trend_cfg}
        dg = DynamicGridController(user_id=1, orchestrator=ExecutorOrchestrator(),
                                   adapter=a, inventory=InventoryRepository(), configs=cfg)
        assert await dg._spawn_trend(Decimal("100")) is True
        # the delegate armed entry rungs as live venue triggers
        assert len(a.placed_triggers) > 0
        assert len(a._triggers) > 0                       # noqa: SLF001 - venue-armed set

        await dg.on_stop("sl_hit")

        assert dg._trend is None
        # every armed trigger the delegate placed is now cancelled at the venue —
        # nothing left watching the mid to re-open a naked position after the stop.
        assert len(a._triggers) == 0, (                   # noqa: SLF001
            "delegate venue triggers orphaned after D-Grid stop — a cross would "
            "re-open an unmonitored position"
        )

    asyncio.run(body())


def test_dgrid_candle_outage_degrades_to_grid_not_trapped_in_rgrid():
    """DGRID-AUDIT 2026-08-28 (Medium): a candle outage (cold cache / gateway
    throttle) must degrade D-Grid to the SAFE mean-reversion GRID, not HOLD the
    current phase. Holding RGRID through an outage would keep the trend delegate —
    its chop gate is disabled for the D-Grid path — arming/pyramiding BLIND with no
    regime protection for the whole outage (an unbounded-duration chop premium,
    newly reachable now that the trend phase defaults ON). Pins _classify: no
    candles => GRID even when the live phase is RGRID."""
    import asyncio

    from src.nadobro.engine.controllers import dynamic_grid as _dg
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    async def body():
        c = _dg.DynamicGridController(
            user_id=1, orchestrator=ExecutorOrchestrator(),
            adapter=MockNadoAdapter(mid=Decimal("100")), inventory=InventoryRepository(),
            configs={"trading_pair": "P", "candle_provider": lambda _p: []},
        )
        # parked in the trend phase, a candle-less classify must NOT hold RGRID
        c.current_phase = _dg.variance_regime.RGRID
        assert await c._classify() == _dg.variance_regime.GRID
        # and a GRID session simply stays GRID
        c.current_phase = _dg.variance_regime.GRID
        assert await c._classify() == _dg.variance_regime.GRID

    asyncio.run(body())


def test_dgrid_trend_spawn_closes_a_venue_residual_before_the_delegate_baselines_it():
    """DGRID-GRIDRGRID-RESIDUAL 2026-08-28: the GRID phase books via inventory, but
    the trigger delegate BASELINES OUT whatever the VENUE holds on its first read. If
    inventory reads flat while the venue still holds a grid-close residual, arming the
    delegate would baseline that residual out and hide it for the whole RGRID cycle
    (invisible to the exposure cap / tier booking / status). _spawn_trend must confirm
    the venue is flat — closing any residual reduce-only — before the delegate arms,
    symmetric with the RGRID->GRID flatten_now venue check."""
    import asyncio

    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    async def body():
        # inventory is EMPTY (net 0) but the VENUE holds a 0.5-base residual
        a = MockNadoAdapter(mid=Decimal("100"), venue_held={"P": Decimal("0.5")})
        trend_cfg = {"trading_pair": "P", "levels": 2, "step_pct": Decimal("0.01"),
                     "order_amount_quote": Decimal("100"), "revgrid_chop_stand_down": False}
        cfg = {"trading_pair": "P", "total_amount_quote": "100", "levels_count": 2,
               "dgrid_trend_follow": 1, "trend_uses_trigger": True, "trend_rgrid": trend_cfg}
        dg = DynamicGridController(user_id=1, orchestrator=ExecutorOrchestrator(),
                                   adapter=a, inventory=InventoryRepository(), configs=cfg)
        dg._phase_net = Decimal("0.5")                # what the grid phase last held
        assert dg._inventory_net_base() == 0          # the inventory gate would pass...
        assert a.venue_held["P"] == Decimal("0.5")    # ...but the venue is NOT flat

        assert await dg._spawn_trend(Decimal("100")) is True

        # the residual was CLOSED before the delegate armed (a SELL to flatten the
        # long residual), so the delegate baselined a flat book and manages ONLY its
        # own new exposure.
        assert a.venue_held["P"] == 0, "grid residual not closed before trend spawn"
        assert any(o.side is TradeType.SELL for o in a.placed), "no residual close order placed"
        assert dg._trend is not None
        assert dg._trend._baseline_net == 0            # delegate started from true flat

    asyncio.run(body())


def test_dgrid_order_counts_include_the_trend_delegate_across_a_flip():
    """DB-TRACKING audit 2026-08-28: the RGRID trend delegate is a trigger controller
    with NO executor, so the base order_counts (which sums executors) undercounts its
    trigger activity — the /status figure and strategy_sessions.total_orders_* read 0
    for the whole RGRID phase (while the FILLS still reach trades_<network> via
    nado_sync). order_counts must include the live delegate AND bank a completed
    phase's counts when the delegate is dropped on a flip."""
    import asyncio

    from src.nadobro.engine.routines import variance_regime as _vr
    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    async def body():
        a = MockNadoAdapter(mid=Decimal("100"), venue_held={"P": Decimal(0)},
                            tick=Decimal("0.01"), lot=Decimal("0.0001"),
                            min_notional=Decimal("1"))
        trend_cfg = {"trading_pair": "P", "levels": 2, "step_pct": Decimal("0.01"),
                     "order_amount_quote": Decimal("100"), "revgrid_chop_stand_down": False}
        cfg = {"trading_pair": "P", "start_price": "98", "end_price": "102",
               "total_amount_quote": "100", "min_spread_between_orders": "0.002",
               "max_open_orders": 4, "step_pct": "0.01", "levels_count": 2,
               "dgrid_trend_follow": 1, "trend_uses_trigger": True, "trend_rgrid": trend_cfg}
        dg = DynamicGridController(user_id=1, orchestrator=ExecutorOrchestrator(),
                                   adapter=a, inventory=InventoryRepository(), configs=cfg)
        await dg._spawn_trend(Decimal("100"))
        live = dg.order_counts()
        placed_in_rgrid = int(live["orders_placed"])
        assert placed_in_rgrid > 0, "RGRID-phase trigger orders missing from order_counts"
        assert placed_in_rgrid == dg._trend.order_counts()["orders_placed"]

        # flip RGRID->GRID drops the delegate; its counts must survive (banked)
        await dg._flip_to(_vr.GRID, Decimal("100"), reason="flip")
        assert dg._trend is None
        after = dg.order_counts()
        assert int(after["orders_placed"]) >= placed_in_rgrid, (
            "trend delegate's order counts were lost when it was dropped on the flip"
        )

    asyncio.run(body())


# ---------------------------------------------------------------------------
# AUDIT-DENY-2026-09-02 (sltp-tracer F1) — exit-integrity invariant.
# A venue-budget-DENIED open-orders read must never HIDE a venue fill from the
# executor: a hidden fill leaves the grid barrier inert (avg entry None), skips
# the close leg, and sizes the stop-out flatten from executor inventory (0)
# while the venue holds the position. The adapter must consult the fills feed
# (a separate budget) and report positive evidence with real amounts.
# ---------------------------------------------------------------------------
def test_denied_book_read_never_hides_a_venue_fill_from_the_executor():
    # This invariant exercises the LIVE adapter, which imports the venue client
    # (requests, psycopg2). The pytest-only CI job for this file installs no
    # project deps, so skip there (visibly) and enforce it in the full pytest
    # job + dev venv, where it runs. The same behaviour is also pinned in
    # tests/engine/test_nado_adapter_logic.py.
    pytest.importorskip("requests")
    import asyncio

    from src.nadobro.engine.adapter.base import OrderState
    from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta, _OrderRef
    from src.nadobro.engine.types import OrderType, TradeType

    class _Client:
        def __init__(self):
            self.matches = []

        def get_open_orders(self, product_id, refresh=False, sender=None):
            return None                                     # budget DENIED

        async def get_matches(self, *, product_ids=None, limit=200, idx=None, max_time=None):
            return list(self.matches)

        def get_market_price(self, product_id):
            return {"bid": 99.0, "ask": 101.0}

    meta = {"BTC-PERP": ProductMeta(product_id=2, tick_size=Decimal("0.01"),
                                    lot_size=Decimal("0.001"), min_notional=Decimal(1),
                                    is_perp=True)}

    async def body():
        c = _Client()
        a = NadoAdapter(c, meta)
        oid = "filled-while-book-read-denied"
        a._orders[oid] = _OrderRef("BTC-PERP", 2, TradeType.BUY, OrderType.LIMIT_MAKER,
                                   Decimal("1"), Decimal("100"))
        c.matches = [{"digest": oid, "amount": 1, "price": 100, "fee": "0.05"}]
        a.begin_cycle()
        st = await a.order_status(oid)
        assert st.state is OrderState.FILLED                # the fill is NOT hidden
        assert st.filled_base == Decimal("1")

    asyncio.run(body())


def test_a_failed_stop_never_frees_the_mid_slot_until_its_order_is_terminal():
    """AUDIT-DENY-2026-09-02-F2b (MID audit of 27e0926, finding 3).

    #274's F2 guard keeps the slot bound when a requote's stop ends FAILED with
    the order still resting — for ONE cycle. The executor is TERMINATED, so the
    next cycle's "forget a terminated quote" check cleared the slot and spawned
    a fresh quote OVER the still-resting one: the orphan door, one cycle later.
    A level may be reused only once its order is confirmed terminal; until then
    every cycle retries the stop (cancel + confirm + fill ingest).
    """
    import asyncio
    from decimal import Decimal

    from tests.engine._mock_nado import MockNadoAdapter

    from src.nadobro.engine.controllers.market_making import MarketMakingController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType

    async def body():
        # Every cancel is rejected (venue rate-limited); status reads still answer.
        adapter = MockNadoAdapter(mid=Decimal(100), fail_on=["cancel_order"], fail_times=999)
        orch = ExecutorOrchestrator()
        c = MarketMakingController(
            user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
            configs={"trading_pair": "BTC", "spread_bp": "10", "order_amount_quote": "10",
                     "levels": "1", "leverage": "1", "price_distance_tolerance": "0.0001",
                     "min_quote_lifetime_s": "0", "max_quote_lifetime_s": "0"},
        )
        await orch.spawn_controller(c)
        await c._reconcile(TradeType.BUY, Decimal("99"), True, Decimal("100"))
        first = c._slot(True, 0).ex_id
        # cycle 1: requote -> the stop FAILS (cancel rejected), order still OPEN -> slot bound (F2)
        await c._reconcile(TradeType.BUY, Decimal("95"), True, Decimal("100"))
        assert len(adapter.placed) == 1 and c._slot(True, 0).ex_id == first
        # cycle 2: the executor is TERMINATED — the slot must STILL not be freed while the order rests
        await c._reconcile(TradeType.BUY, Decimal("95"), True, Decimal("100"))
        assert len(adapter.placed) == 1, "a second quote was spawned over the still-resting one"
        assert c._slot(True, 0).ex_id == first
        # the venue accepts cancels again: the retried stop confirms terminal and the level is reused
        adapter.fail_remaining = 0
        await c._reconcile(TradeType.BUY, Decimal("95"), True, Decimal("100"))
        assert len(adapter.placed) == 2
        assert adapter._orders[adapter.placed[0].id].state.is_terminal

    asyncio.run(body())


def test_a_not_allowed_stop_that_fails_keeps_the_mid_slot_bound():
    """AUDIT-PERSIST-2026-09-03-MM4 (Mid audit of a555e0e, finding 4; pre-existing).

    Three Mid paths clear a slot unconditionally right after ``orchestrator.stop``:
    the not-allowed branch of ``_reconcile``, ``_retire_levels_beyond`` and
    ``stop_all_quotes``. When that stop ends FAILED with the order still resting
    (cancel rejected + confirm read denied), nothing references the resting
    order any more, and the next cycle spawns a fresh quote OVER it — 2x notional
    on that level, invisible to the exposure projection. A slot whose stop left
    an order resting must stay bound (and be retried), on all three paths.
    """
    import asyncio
    from decimal import Decimal

    from tests.engine._mock_nado import MockNadoAdapter

    from src.nadobro.engine.controllers.market_making import MarketMakingController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType

    cfg = {"trading_pair": "BTC", "spread_bp": "10", "order_amount_quote": "10",
           "levels": "1", "leverage": "1", "price_distance_tolerance": "0.0001",
           "min_quote_lifetime_s": "0", "max_quote_lifetime_s": "0"}

    async def body():
        adapter = MockNadoAdapter(mid=Decimal(100))
        orch = ExecutorOrchestrator()
        c = MarketMakingController(user_id=1, orchestrator=orch, adapter=adapter,
                                   inventory=InventoryRepository(), configs=dict(cfg))
        await orch.spawn_controller(c)
        await c._reconcile(TradeType.BUY, Decimal("99"), True, Decimal("100"))
        first = c._slot(True, 0).ex_id
        assert first is not None and len(adapter.placed) == 1
        # The venue rejects every cancel from here on (rate-limited).
        adapter.fail_on = {"cancel_order"}
        adapter.fail_remaining = 999
        # --- path 1: the not-allowed branch (gate PAUSE / exposure cap) ---
        await c._reconcile(TradeType.BUY, Decimal("99"), False, Decimal("100"))
        assert c._slot(True, 0).ex_id == first, "slot freed while the order still rests"
        # Next cycle the side is allowed again: no second quote over the first.
        await c._reconcile(TradeType.BUY, Decimal("99"), True, Decimal("100"))
        assert len(adapter.placed) == 1
        # --- path 2: retiring a level that the plan no longer contains ---
        await c._retire_levels_beyond(True, 0)
        assert c._slot(True, 0).ex_id == first
        # --- path 3: the live-config resize stop ---
        await c.stop_all_quotes()
        assert c._slot(True, 0).ex_id == first
        # The venue accepts cancels again: the retried stop confirms, the slot frees.
        adapter.fail_remaining = 0
        await c.stop_all_quotes()
        assert c._slot(True, 0).ex_id is None
        assert adapter._orders[adapter.placed[0].id].state.is_terminal

    asyncio.run(body())


# --------------------------------------------------------------------------- #
# AUDIT-SLTP-2026-09-03-PHANTOM-ENTRY — a cross position's unrealized PnL must  #
# be reconciled against the ON-CHAIN ``unsettled`` before it can drive the      #
# session SL/TP rail. Prod session 312 fired a +195%-of-margin phantom TP off a #
# positions row whose indexer ``est_pnl`` (+$295.65, from a fabricated          #
# avg_entry 105,635 vs mark 78,260) disagreed with the on-chain ``unsettled``   #
# (~-$6). The rail reads the persisted est_pnl; correcting it at the source     #
# (normalize_position) fixes every downstream consumer, leverage-agnostically.  #
# Pure — no DB/network; runs in the deps-free CI job.                           #
# --------------------------------------------------------------------------- #
def test_a_phantom_indexer_est_pnl_is_corrected_to_the_onchain_unsettled():
    from src.nadobro.quant.portfolio_calculator import normalize_position
    phantom = {
        "product_id": 2, "symbol": "BTC-PERP", "position_size": "-0.0108",
        "notional_value": "845", "avg_entry_price": "105635", "est_pnl": "295.65",
        "unsettled": "-6.0", "margin_used": "17", "leverage": "50",
    }
    pos = normalize_position(dict(phantom), isolated=False)
    assert pos.est_pnl == Decimal("-6.0"), "phantom indexer est_pnl was not corrected to the on-chain unsettled"


def test_a_normal_funding_sized_difference_keeps_the_indexer_est_pnl():
    from src.nadobro.quant.portfolio_calculator import normalize_position
    normal = {
        "product_id": 2, "symbol": "BTC-PERP", "position_size": "-0.0428",
        "notional_value": "3462.52", "avg_entry_price": "78973", "est_pnl": "-82.47",
        "unsettled": "-90.61", "margin_used": "69", "leverage": "50",
    }
    pos = normalize_position(dict(normal), isolated=False)
    assert pos.est_pnl == Decimal("-82.47"), "a normal funding-sized est_pnl/unsettled diff must be preserved"


def test_an_isolated_position_without_unsettled_is_unchanged():
    from src.nadobro.quant.portfolio_calculator import normalize_position
    iso = {"product_id": 3, "symbol": "SOL-PERP", "position_size": "1", "est_pnl": "5.0"}
    assert normalize_position(dict(iso), isolated=True).est_pnl == Decimal("5.0")


# --------------------------------------------------------------------------- #
# GRIDFAM-2026-09-27-RAIL-FEE-2X — the session SL/TP rail must count trading    #
# fees EXACTLY ONCE. The venue's signed quote_filled is NET of fee              #
# (quote = -price*base - fee; prod_ground_truth.md verified 100% of rows), and  #
# the session realized replay priced every fill at |quote_filled|/base — so     #
# realized PnL already carried the round-tripped fees — and then                #
# live_session subtracted ``fees`` AGAIN for ``session_pnl_net``. A zero-move   #
# round trip read -2 x fees on the rail (prod: 15 of 23 sl_hit sessions fired   #
# with a true net loss smaller than the user's SL; s305 fees 10.5% of margin).  #
# The same replay feeds the stored ``strategy_sessions.realized_pnl``, so the   #
# stored (realized - fees)/volume Cost/$1M double-subtracted fees too.          #
# FIXED (2026-09-27): the session replay prices fills gross of the venue fee    #
# (portfolio_calculator gross_of_fees=True); strict-xfail markers removed.      #
# Pure — the DB reads are stubbed.                                              #
# --------------------------------------------------------------------------- #
def _flat_zero_move_round_trip_snapshot(monkeypatch):
    # The pytest-only CI job (self-review.yml) has no psycopg2; the repo's test
    # stubs satisfy the DB layer's import (every DB read below is stubbed anyway).
    from _stubs import install_test_stubs

    install_test_stubs()
    from src.nadobro.models import database as dbm
    from src.nadobro.trading import live_session

    x18 = 10 ** 18
    fee = Decimal("0.045")                       # per leg, venue fee_x18 (incl. builder)
    notional = Decimal("100")                    # 0.001 BTC @ 100,000 — no price move
    buy = {"product_id": 2, "side": "long", "fill_size": 0.001, "size": 0.001,
           "fill_price": 100000.0, "price": 100000.0, "isolated": False, "source": "strategy",
           "submission_idx": 1, "base_filled_x18": int(Decimal("0.001") * x18),
           "quote_filled_x18": int(-(notional + fee) * x18), "fee_x18": int(fee * x18),
           "filled_at": None}
    sell = dict(buy, side="short", submission_idx=2,
                base_filled_x18=int(Decimal("-0.001") * x18),
                quote_filled_x18=int((notional - fee) * x18))
    agg = {"fills": 2, "volume": float(2 * notional), "fees": float(2 * fee),
           "net_base": 0.0, "signed_cash": -float(2 * fee), "venue_pnl": 0.0,
           "venue_rows": 0, "pending_sync": 0, "recorder_gross": 0.0}
    monkeypatch.setattr(dbm, "query_one", lambda *_a, **_k: dict(agg))
    replay_sql: list = []

    def _query_all(sql, *_a, **_k):
        replay_sql.append(str(sql))
        return [dict(buy), dict(sell)]

    monkeypatch.setattr(dbm, "query_all", _query_all)
    monkeypatch.setattr(dbm, "get_open_position_rows_for_product", lambda *_a, **_k: [])
    monkeypatch.setattr(dbm, "get_session_turnover", lambda *_a, **_k: {"volume": 0.0, "fills": 0})
    monkeypatch.setattr(dbm, "count_open_orders_for_product", lambda *_a, **_k: 0)
    session = {"id": 991, "product_id": 2, "status": "running", "notional_usd": 100.0,
               "started_at": None}
    snap = live_session.get_live_session_snapshot(
        7, "mainnet", session, state={"notional_usd": 100.0}, client=None, mark=100000.0,
    )
    # The stub hands back fee_x18, so also pin that the REAL replay query selects it:
    # dropping the column would silently restore the fee-inclusive (2x) pricing.
    fill_reads = [q for q in replay_sql if "quote_filled_x18" in q]
    assert fill_reads, "the session realized replay no longer reads venue fills"
    assert all("fee_x18" in q for q in fill_reads), fill_reads
    return snap


def test_the_session_rail_counts_fees_exactly_once(monkeypatch):
    """GRIDFAM-2026-09-27-RAIL-FEE-2X: a flat round trip with zero price move
    must read -fees/margin on the rail, not -2 x fees/margin."""
    snap = _flat_zero_move_round_trip_snapshot(monkeypatch)
    assert snap["fees"] == pytest.approx(0.09)
    assert snap["session_pnl_net"] == pytest.approx(-0.09), snap["session_pnl_net"]
    assert snap["session_pnl_pct_net"] == pytest.approx(-0.09), snap["session_pnl_pct_net"]


def test_session_realized_pnl_is_gross_of_the_fees_reported_beside_it(monkeypatch):
    """GRIDFAM-2026-09-27-RAIL-FEE-2X (display/stored side): the documented
    convention is realized GROSS of fees with fees a standalone metric — the
    status card shows them side by side and the stored Cost/$1M subtracts
    ``total_fees_paid`` from the stored ``realized_pnl``. A zero-move round trip
    realizes 0, not -fees."""
    snap = _flat_zero_move_round_trip_snapshot(monkeypatch)
    assert snap["realized_pnl"] == pytest.approx(0.0), snap["realized_pnl"]
    assert snap["session_pnl"] == pytest.approx(0.0)


# --------------------------------------------------------------------------- #
# GRIDFAM-2026-09-27-SL-CLOSE-FEE — the rail fires on live PnL NET of the fees  #
# already paid, but the flatten it fires pays one more TAKER fee on the whole   #
# open notional, which nothing reserved. A calm stop at exactly -SL therefore   #
# REALIZED -SL - close fee (49x on $100 margin: 4.3bp x ~$4,900 = $2.1, so a    #
# 10% stop realized ~-12.1%; R-Grid defaults: ~24% past a $0.80 stop). The old  #
# double fee count (RAIL-FEE-2X) used to hide this by firing early. The rail    #
# must reserve the projected close fee (SL) and only take profit once the gain  #
# clears the TP AFTER paying it. FIXED (2026-09-27): quant/sltp_overshoot       #
# close_cost_pct reserved in the rail; strict-xfail markers removed.            #
# Pure — the snapshot is stubbed.                                               #
# --------------------------------------------------------------------------- #
def _run_rail_once(snap, *, sl, tp):
    import asyncio
    from unittest.mock import AsyncMock, patch

    from _stubs import install_test_stubs

    install_test_stubs()
    from src.nadobro.strategy import bot_runtime, engine_runtime

    async def _inline(fn, *a, **k):
        return fn(*a, **k)

    closed = {}

    async def close_coro():
        closed["called"] = True
        return {"success": True}

    state = {"sl_pct": sl, "tp_pct": tp, "strategy": "rgrid",
             "strategy_session_id": 77, "running": True}
    sess = {"id": 77, "product_id": 2, "status": "running", "started_at": None, "stopped_at": None}
    with patch.object(bot_runtime, "run_blocking", _inline), \
         patch("src.nadobro.models.database.get_strategy_session_by_id", return_value=sess), \
         patch("src.nadobro.models.database.get_active_strategy_session_for_strategy"), \
         patch("src.nadobro.trading.live_session.get_live_session_snapshot", return_value=dict(snap)), \
         patch.object(engine_runtime.RUNTIME, "stop", new=AsyncMock()), \
         patch.object(bot_runtime, "_finalize_session") as fin, \
         patch.object(bot_runtime, "_save_state"), \
         patch.object(bot_runtime, "_save_state_if_live", return_value=True), \
         patch.object(bot_runtime, "_notify", new=AsyncMock()), \
         patch.object(bot_runtime, "_strategy_display_name", return_value="RGRID"):
        res = asyncio.run(bot_runtime._evaluate_session_pnl_rail(
            42, "mainnet", state, "rgrid", "BTC", client=None, close_coro=close_coro,
        ))
    reason = fin.call_args.kwargs.get("stop_reason") if fin.called else None
    return res, reason


def _calm_snap(pct_net, *, position_value=4900.0, margin=100.0):
    return {"session_pnl": pct_net, "session_pnl_pct": pct_net,
            "session_pnl_net": pct_net, "session_pnl_pct_net": pct_net,
            "margin": margin, "leverage": position_value / margin,
            "position_value": position_value, "mark": 110000.0}


def test_a_calm_stop_realizes_the_users_sl_after_paying_the_close_fee():
    """GRIDFAM-2026-09-27-SL-CLOSE-FEE: at 49x ($4,900 open on $100) the flatten
    costs ~2.1% of margin. A net -8.2% already realizes ~-10.3% after the close,
    past a 10% SL, so the rail must fire now — and must NOT fire while the
    post-close loss is still inside the SL."""
    from src.nadobro.quant.sltp_overshoot import close_cost_pct

    cc = close_cost_pct(4900.0, 100.0)
    assert cc == pytest.approx(2.107, abs=1e-3)
    res, reason = _run_rail_once(_calm_snap(-8.2), sl=10.0, tp=0.0)
    assert (res, reason) == ((True, None), "sl_hit"), "stop waited until the close fee overshot the SL"
    res2, reason2 = _run_rail_once(_calm_snap(-7.5), sl=10.0, tp=0.0)   # ~-9.6% after close
    assert res2 is None and reason2 is None


def test_the_take_profit_clears_the_target_after_paying_the_close_fee():
    """GRIDFAM-2026-09-27-SL-CLOSE-FEE (TP side): +5.5% net at 49x keeps only
    ~+3.4% after the flatten fee — below a 5% TP, so the rail must keep running;
    +7.5% (~+5.4% kept) takes profit."""
    res, reason = _run_rail_once(_calm_snap(5.5), sl=0.0, tp=5.0)
    assert res is None and reason is None, "TP fired on a gain the close fee eats"
    res2, reason2 = _run_rail_once(_calm_snap(7.5), sl=0.0, tp=5.0)
    assert (res2, reason2) == ((True, None), "tp_hit")


def test_the_close_fee_reserve_never_turns_a_stop_into_a_hair_trigger():
    """The close-fee reserve is at most half of the stop: a 2% SL at 49x
    (close fee ~2.1% > the whole SL) still fires no earlier than half its SL, and a
    flat session (no open notional) reserves nothing. The rate mirrors the measured
    all-in taker fee the rest of the codebase prices with."""
    from src.nadobro.quant.sltp_overshoot import (
        DEFAULT_CLOSE_FEE_BP, close_cost_pct, sl_trigger_pct,
    )
    from src.nadobro.quant.vol_fee_estimator import (
        DEFAULT_BUILDER_FEE_RATE, DEFAULT_SPOT_TAKER_FEE_RATE,
    )

    assert Decimal(str(DEFAULT_CLOSE_FEE_BP)) / Decimal(10000) == (
        DEFAULT_SPOT_TAKER_FEE_RATE + DEFAULT_BUILDER_FEE_RATE)
    assert close_cost_pct(0.0, 100.0) == 0.0
    tight = sl_trigger_pct(2.0, close_cost_pct(4900.0, 100.0))
    assert tight == pytest.approx(1.0)
    calm = sl_trigger_pct(10.0, close_cost_pct(4900.0, 100.0))
    assert calm + close_cost_pct(4900.0, 100.0) == pytest.approx(10.0)


def test_the_pair_leverage_cap_binds_on_the_engine():
    """LEVERAGE-CAP-NOT-ON-ENGINE: a 50x choice made on BTC must not size the
    engine at 50x on a pair that allows 20x."""
    from src.nadobro.strategy.engine_runtime import _effective_leverage

    state = {"mm_leverage_override": 50.0, "leverage": 20.0, "pair_max_leverage": 20.0}
    assert _effective_leverage(state, 20.0) == 20.0
    assert _effective_leverage({"mm_leverage_override": 10.0, "pair_max_leverage": 20.0}, 5.0) == 10.0
    # No recorded ceiling (older session state) leaves the value alone.
    assert _effective_leverage({"mm_leverage_override": 50.0}, 5.0) == 50.0


def test_the_fee_floor_judges_one_order_not_one_side():
    """A laddered side is split over its rungs: 10 rungs of $500 must not be
    refused as if the first order were $5,000."""
    from src.nadobro.strategy.market_maker_plan import Market, plan

    btc = Market(coin="BTC", max_leverage=50, min_order=100, trigger_orders=True)
    conf = {"notional_usd": 100.0, "leverage": 50, "levels": 10}
    for mode in ("mid", "grid"):
        assert plan(mode, conf, btc).order_size == 500


def test_an_explicit_mid_hard_limit_is_not_raised_by_the_auto_soft_limit():
    """MID-FIXED-DOLLAR-LIMITS review: soft=auto resolved to the deployed size
    and then lifted an explicit $100 hard limit to match it."""
    from src.nadobro.strategy.strategy_registry import runtime_strategy_default

    state = dict(runtime_strategy_default("mid"))
    state.update({"notional_usd": 100.0, "leverage": 5,
                  "inventory_soft_limit_usd": 0.0, "inventory_hard_limit_usd": 100.0})
    cfg = map_strategy_config("mid", state, Decimal("60000"), product="BTC", leverage=5)
    assert cfg["max_base_quote"] == Decimal("100.0")
    assert cfg["inventory_soft_limit_quote"] <= Decimal("100.0")


@pytest.mark.parametrize("builder_set", [True, False])
@pytest.mark.parametrize("is_long", [True, False])
def test_a_minimum_size_position_can_always_arm_its_venue_stop(is_long, builder_set, monkeypatch):
    """gridengine-8: a long opened by one $100 rung has a stop worth ~$99. Our own
    client applied the RESTING-order minimum to it and refused it on every tick,
    so the position had no venue stop. It must be sent, at the size asked, and it
    may not be grown to reach the minimum either.

    TRIGGER-BUILDER-ID: it carries the builder id of the other orders, and a missing or bad
    builder setting refused it. Behaviour: tests/test_trigger_builder_id.py."""
    pytest.importorskip("nado_protocol")
    import asyncio
    from types import SimpleNamespace

    from src.nadobro.venue import nado_client as nc
    from tests._trigger_capture import trigger_call

    sent: dict = {}

    class _Triggers:
        def place_trigger_order(self, params):
            sent.update(trigger_call(params))
            return SimpleNamespace(digest="0xstop")

    client = nc.NadoClient.from_address("0x" + "9f3c" * 10, "testnet")
    client._initialized = True
    client.client = SimpleNamespace(context=SimpleNamespace(trigger_client=_Triggers()))
    monkeypatch.setattr(client, "_gateway_allowed", lambda **_k: True)
    monkeypatch.setattr(client, "_warm_product_increment_cache", lambda _pid: None)

    def routing(_network):
        if not builder_set:
            raise ValueError("NADO_BUILDER_ID is required for order placement.")
        return 1, 10

    monkeypatch.setattr(nc, "get_nado_builder_routing_config", routing)
    for cache, value in (
        (nc._size_increment_cache, 0.00005), (nc._size_increment_x18_cache, 5 * 10 ** 13),
        (nc._price_increment_cache, 1.0), (nc._price_increment_x18_cache, 10 ** 18),
        (nc._min_size_x18_cache, 100 * 10 ** 18),
    ):
        monkeypatch.setitem(cache, ("testnet", 2), value)

    res = asyncio.run(client.place_reduce_only_stop(
        product_id=2, close_size=0.001, stop_price=99200.0 if is_long else 100800.0,
        position_is_long=is_long))
    assert res["success"] is True, res
    assert sent["reduce_only"] is True and sent["builder"] == ((1, 10) if builder_set else None)
    assert abs(int(sent["amount_x18"])) == 10 ** 15, "a protective stop never changes size"


def test_a_fill_the_archive_has_not_listed_never_escapes_the_stop():
    """gridengine-10 / mmengine-offbook-unindexed-fill-cancelled: SL/TP can only act
    on a position the engine knows. A filled entry that left the book before the
    archive listed it must stay tracked, never be booked CANCELLED with zero."""
    pytest.importorskip("nado_protocol")
    import asyncio
    from types import SimpleNamespace

    from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
    from src.nadobro.engine.types import OrderType, TradeType

    listed: list = []

    async def get_matches(**_k):
        return list(listed)

    client = SimpleNamespace(
        place_limit_order=lambda *_a, **_k: {"success": True, "digest": "0xsltp-lag"},
        get_open_orders=lambda *_a, **_k: [], get_matches=get_matches)
    adapter = NadoAdapter(client, {PRODUCT: ProductMeta(2, Decimal(1), Decimal("0.001"), Decimal(1), True)})

    async def run():
        order = await adapter.place_order(
            PRODUCT, TradeType.BUY, OrderType.LIMIT_MAKER, Decimal(1), Decimal(99))
        first = await adapter.order_status(order.id)
        assert not first.state.is_terminal, "the position was written off"
        listed.append({"digest": order.id, "base_filled": "1", "quote_filled": "99", "fee": "0"})
        assert (await adapter.order_status(order.id)).filled_base == Decimal(1)

    asyncio.run(run())


def test_the_grid_stop_never_ends_with_an_unlisted_fill_open():
    """gridengine-10: price falls through the ladder and the stop at once. The stop
    must stay active until every rung's fill is known, then close all of it, once."""
    pytest.importorskip("nado_protocol")
    import asyncio

    from src.nadobro.engine.adapter import nado
    from src.nadobro.engine.adapter.nado import NadoAdapter
    from tests.engine.test_adapter_fill_index_lag import FINE, LotVenue, _fine_grid

    venue = LotVenue()
    adapter = NadoAdapter(venue, FINE)
    grid = _fine_grid(adapter, None, limit_price=Decimal(97500))

    async def run():
        async def no_wait(_s):
            return None
        saved, nado._late_fill_pause = nado._late_fill_pause, no_wait
        try:
            await grid.on_create()
            for digest in list(venue.book):
                venue.fill(digest)
            venue.mid = 97000.0
            await grid.on_tick()
            assert not grid.is_terminated, "stopped out with the position open and no close sent"
            venue.index()
            for _ in range(2):
                adapter.begin_cycle()
                await grid.on_tick()
                for digest in list(venue.book):
                    venue.fill(digest)
                venue.index()
            assert grid.is_terminated and abs(venue.position) < 1e-9
        finally:
            nado._late_fill_pause = saved

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["throttled", "rejected"])
def test_an_interrupted_ladder_leaves_no_rung_outside_the_stop(failure):
    """gridengine-3: every resting rung must belong to a live executor. A ladder cut
    short by a throttle or a rejection was dropped with its rungs still resting:
    their fills were invisible to SL/TP and a second full ladder was laid on top."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled
    from src.nadobro.engine.executors.grid_executor import GridExecutor, GridExecutorConfig
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    class Adapter(MockNadoAdapter):
        async def place_order(self, *a, **k):
            if len(self.placed) == 3:
                raise (AdapterThrottled if failure == "throttled" else AdapterError)("no")
            return await super().place_order(*a, **k)

    async def run():
        adapter, orch = Adapter(mid=MID, auto_fill_market=False), ExecutorOrchestrator()
        ex = GridExecutor(
            GridExecutorConfig(PRODUCT, TradeType.BUY, Decimal(95), Decimal(99), Decimal(0),
                               Decimal(400), Decimal("0.01"), max_open_orders=4),
            user_id=1, controller_id="G", adapter=adapter)
        ex.BASE_BACKOFF = 0.0
        assert await orch.spawn(ex)
        assert orch.list("G", active_only=True) == [ex]
        assert {lv.open_order_id for lv in ex.levels} - {None} == set(adapter._orders)

    asyncio.run(run())


def test_nothing_opens_after_stop_and_exits_still_pass():
    """lifecycle-tick-places-after-stop: once a strategy is stopping no rail watches
    it, so no entry may reach the venue from the tick in progress; an exit must."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterThrottled
    from src.nadobro.engine.controllers.grid_trading import GridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import OrderType, TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    class Slow(MockNadoAdapter):
        async def place_order(self, *a, **k):
            await asyncio.sleep(0.01)
            return await super().place_order(*a, **k)

    async def run():
        adapter, orch = Slow(mid=MID, auto_fill_market=False), ExecutorOrchestrator()
        controller = GridController(
            user_id=1, orchestrator=orch, adapter=adapter, inventory=InventoryRepository(),
            configs=dict(trading_pair=PRODUCT, start_price=95, end_price=99, limit_price=0,
                         total_amount_quote=600, min_spread_between_orders="0.005",
                         step_pct="0.005", levels_count=6, max_open_orders=6, side="BUY"))
        start = asyncio.create_task(orch.spawn_controller(controller))
        while not adapter.placed:
            await asyncio.sleep(0.001)
        await orch.stop_controller(controller.id)
        await start
        assert [o for o in adapter._orders.values() if not o.state.is_terminal] == []
        with pytest.raises(AdapterThrottled):
            await adapter.place_order(PRODUCT, TradeType.BUY, OrderType.MARKET, Decimal(1))
        await adapter.place_order(PRODUCT, TradeType.SELL, OrderType.MARKET, Decimal(1), None, 1, True)

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# unknownoutcomesiblings-01 / -02 — a DENIED venue position read is unknown,    #
# never flat. The rail subtracted the run's baseline from an unreadable         #
# position, invented a -baseline loss and flattened a user-owned long that was  #
# in profit; and it trusted a frozen uPnL while the price kept moving.          #
# --------------------------------------------------------------------------- #
class _PositionsDenied:
    def __init__(self, mark):
        self.mark = mark

    def get_all_positions(self):
        raise RuntimeError("positions read budget-denied")

    def get_market_price(self, _pid):
        return {"mid": self.mark}

    def get_open_orders(self, _pid):
        return None


def _snapshot_with_denied_positions(monkeypatch, *, rows, mark, session=None, metrics=None):
    pytest.importorskip("psycopg2")
    from src.nadobro.models import database as dbm
    from src.nadobro.trading import live_session

    monkeypatch.setattr(dbm, "get_open_position_rows_for_product", lambda *_a, **_k: rows)
    monkeypatch.setattr(dbm, "get_session_live_metrics", lambda *_a, **_k: metrics or {"fills": 0})
    monkeypatch.setattr(dbm, "get_session_turnover", lambda *_a, **_k: {})
    monkeypatch.setattr(dbm, "count_open_orders_for_product", lambda *_a, **_k: 1)
    return live_session.get_live_session_snapshot(
        7, "mainnet", {"id": 77, "product_id": 2, "status": "running", **(session or {})},
        state={"notional_usd": 100.0}, client=_PositionsDenied(mark),
    )


def _stale_row(**over):
    return {"side": "long", "size": "0.02", "avg_entry_price": "60000", "est_liq_price": None,
            "est_pnl": "0", "margin_used": "30", "leverage": 12, "isolated": False,
            "synced_ts": 1.0, **over}


def test_an_unreadable_position_is_not_a_loss_and_stops_nothing(monkeypatch):
    """unknownoutcomesiblings-01: the user's own 1 ETH long is the baseline, the
    run traded nothing and price ROSE. Nothing is stored and the read is denied."""
    snap = _snapshot_with_denied_positions(
        monkeypatch, rows=[], mark=3050.0,
        session={"config_snapshot": {"baseline_size": 1.0, "baseline_entry": 3000.0}},
    )
    assert snap["net_base"] == 0 and snap["session_pnl_net"] == 0
    assert snap["position_known"] is False
    assert _run_rail_once(snap, sl=10.0, tp=20.0) == (None, None)
    # and the rail itself refuses any figure read off an unknown position
    bad = {**_calm_snap(-50.0), "position_known": False}
    assert _run_rail_once(bad, sl=10.0, tp=20.0) == (None, None)


def test_a_stale_position_is_revalued_at_the_live_mark_when_the_venue_read_fails(monkeypatch):
    """unknownoutcomesiblings-02: 0.02 BTC @60000 with BTC at 57000 is -$60, not
    the $0 the last sync stored; a 10% SL on $100 must fire."""
    snap = _snapshot_with_denied_positions(monkeypatch, rows=[_stale_row()], mark=57000.0)
    assert snap["session_pnl_net"] == pytest.approx(-60.0)
    assert snap["position_known"] is True and snap["position_estimated"] is True
    assert snap["entry_price"] == pytest.approx(60000.0)
    assert _run_rail_once(snap, sl=10.0, tp=0.0) == ((True, None), "sl_hit")


def test_a_take_profit_never_fires_on_an_estimated_position(monkeypatch):
    """unknownoutcomesiblings-02: profit is only taken on a position actually read."""
    snap = _snapshot_with_denied_positions(monkeypatch, rows=[_stale_row()], mark=63000.0)
    assert snap["session_pnl_net"] == pytest.approx(60.0)
    assert _run_rail_once(snap, sl=10.0, tp=20.0) == (None, None)


def test_a_loss_closed_by_hand_is_booked_to_the_run_that_held_it(monkeypatch):
    """sameproductcontention-8: the user closes a live run's position by hand. That
    close was tagged 'manual' and left out of the session, so the SL rail gave the
    run its whole loss budget back. It is the run's, in parts too, and never when it
    is a larger, whole-account close or may be the user's own position: booked to the
    run, a close of that hands the run's position to the user, out of the SL's sight."""
    pytest.importorskip("psycopg2")
    from datetime import datetime, timezone
    from decimal import Decimal as D

    from src.nadobro.models import database as dbm
    from src.nadobro.trading import live_session, order_intents
    from src.nadobro.venue import nado_sync as ns

    account = {}
    monkeypatch.setattr(live_session, "foreign_base_before", lambda *_a, **_k: float(account["lot"]))
    monkeypatch.setattr(ns, "_resolve_session_by_window", lambda *_a, **_k: 77)
    monkeypatch.setattr(order_intents, "link_digest_intent", lambda *_a, **_k: True)
    monkeypatch.setattr(dbm, "get_run_and_other_base_at", lambda *_a, **_k: (account["run"], account["other"]))

    def booked(order, *, run="0.01", other="0", lot="0", filled=None, tagged=None, source="manual"):
        account.update(run=D(run), other=D(other), lot=D(lot))
        return ns._session_of_close(1, "mainnet", 2, "0xd", order_base=order and D(order), filled_base=filled and D(filled),
                                    tagged_session=tagged, source=source, intent_found=True,
                                    ts=datetime.now(timezone.utc), subaccount=None)

    assert booked("-0.01") == 77                                   # exactly the run's long
    assert booked("0.01", run="-0.01") == 77                       # ... or its short
    assert booked("-0.004") == 77                                  # a part of it, nothing else to close
    assert booked("0.01") is None                                  # not a close of a long
    assert booked("-0.01", run="0") is None
    assert booked("-0.02785", run="0.0032") is None                # whole-account flatten
    # The user opened 0.01 of their own beside the run: a close goes to that first.
    assert booked("-0.004", other="0.01", lot="0.01") is None
    assert booked("-0.02", other="0.01", lot="0.01") is None
    assert booked("-0.01", other="0.01", lot="0.01") is None
    assert booked("-0.01", lot="0.01") is None                     # ... its own fill not synced yet
    # Too small to explain the close, or a position from before the run (its baseline).
    assert booked("-0.01", other="0.004", lot="0.004") == 77
    assert booked("-0.01", other="0.01") == 77
    # A take profit: the size of the whole order is not known.
    assert booked(None, filled="-0.01") == 77
    assert booked(None, filled="-0.01", other="0.004", lot="0.004") is None
    # A larger close left manual took the run's first 0.01 too; it bought 0.01 again.
    assert booked("-0.01", run="0.02", other="-0.01") == 77
    assert booked("-0.015", run="0.02", other="-0.01") is None
    # A limit close for 0.01 filled after the run was down to 0.005.
    assert booked("-0.01", run="0.005", filled="-0.005") == 77
    # the run's own stop
    assert booked("-0.02785", run="0.0032", tagged=5, source="strategy") is None
    assert booked("-0.0032", run="0.0032", tagged=5, source="strategy") == 5


def test_a_position_closed_since_the_last_read_loses_its_money_once(monkeypatch):
    """unknownoutcomesiblings-02: 0.01 BTC bought @60000 on $100 and closed @59400
    is -6%. With the position read throttled, the stored row still shows the lot:
    realized -6 plus the row's -6 fired a 10% SL at 6%."""
    pytest.importorskip("psycopg2")
    from datetime import datetime, timezone

    from src.nadobro.models import database as dbm

    def fill(side, price, ts):
        return {"product_id": 2, "side": side, "fill_size": 0.01, "fill_price": price, "isolated": False,
                "filled_at": datetime.fromtimestamp(ts, timezone.utc)}

    def snapshot(fills, *, mark, realized):
        monkeypatch.setattr(dbm, "_session_fill_rows", lambda *_a, **_k: fills)
        metrics = {"realized_pnl": realized, "last_fill_ts": fills[-1]["filled_at"].timestamp()}
        return _snapshot_with_denied_positions(
            monkeypatch, rows=[_stale_row(size="0.01", synced_ts=1000.0)], mark=mark, metrics=metrics)

    opened, closed = fill("long", 60000, 500), fill("short", 59400, 1100)
    snap = snapshot([opened, closed], mark=59400.0, realized=-6.0)
    assert snap["session_pnl_net"] == pytest.approx(-6.0) and snap["net_base"] == 0
    assert _run_rail_once(snap, sl=10.0, tp=0.0) == (None, None)
    # The run bought back at 59400: from there on, only the new lot moves.
    again = [opened, closed, fill("long", 59400, 1200)]
    assert snapshot(again, mark=59400.0, realized=-6.0)["session_pnl_net"] == pytest.approx(-6.0)
    snap = snapshot(again, mark=59000.0, realized=-6.0)
    assert snap["session_pnl_net"] == pytest.approx(-10.0) and snap["net_base"] == pytest.approx(0.01)
    assert _run_rail_once(snap, sl=10.0, tp=0.0) == ((True, None), "sl_hit")
    # The engine noticed the opening fill only after the sync that already showed it.
    late = [fill("long", 60000, 1100)]
    assert snapshot(late, mark=59400.0, realized=0.0)["session_pnl_net"] == pytest.approx(-6.0)


def _bot_runtime_tree():
    import ast
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    return ast.parse((repo / "src" / "nadobro" / "strategy" / "bot_runtime.py").read_text())


def test_session_rails_never_close_the_whole_account():
    """lifecycle-rail-flattens-whole-account / orders-rail-closes-whole-account:
    every close_all_positions the runtime makes for a strategy names the run's own
    product. An unscoped call market-closes every position on the account.
    Behaviour is proven in tests/strategy/test_rail_product_scope.py; this reads
    the source so it runs in the pytest-only CI job."""
    import ast

    calls = [
        node for node in ast.walk(_bot_runtime_tree()) if isinstance(node, ast.Call)
        and any(
            isinstance(ref, ast.Name) and ref.id == "close_all_positions"
            for ref in (node.func, *node.args)
        )
    ]
    assert calls, "the rails' close call moved - point this guardrail at it"
    for call in calls:
        assert "only_product" in {kw.arg for kw in call.keywords}, (
            f"bot_runtime.py:{call.lineno} closes the whole account"
        )


def test_a_position_closed_before_start_is_never_the_runs_pnl(monkeypatch):
    """accounting-stale-baseline-phantom-pnl: the positions table still shows a
    position the user closed just before Start. It is neither a baseline nor this
    run's PnL, and when the venue cannot be read the position is unknown - not
    the old row, not flat."""
    pytest.importorskip("psycopg2")
    import time

    from src.nadobro.models import database as dbm
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.trading import live_session

    stale = {"side": "long", "size": 0.01, "avg_entry_price": 70000.0, "est_pnl": -100.0,
             "synced_ts": time.time() - 40}
    monkeypatch.setattr(dbm, "get_open_position_rows_for_product", lambda *_a: [dict(stale)])
    created = []
    monkeypatch.setattr(bot_runtime, "insert_strategy_session", lambda d: created.append(d) or 1)
    for strategy in ("grid", "rgrid", "dgrid", "mid"):
        bot_runtime._create_session(1, strategy, "BTC", "mainnet", {})
        assert "baseline_size" not in created[-1]["config_snapshot"], strategy

    class _Venue:
        denied = False

        def get_all_positions(self):
            if self.denied:
                raise RuntimeError("denied")
            return []

        def get_market_price(self, _pid):
            return {"mid": 60000.0}

    venue = _Venue()
    now = time.time()
    flat = live_session._venue_position(1, "mainnet", 2, venue, started_ts=now)
    assert flat["size_signed"] == 0.0 and not flat.get("unknown")
    venue.denied = True
    unread = live_session._venue_position(1, "mainnet", 2, venue, started_ts=now)
    assert unread["upnl"] == 0.0 and unread["unknown"] is True


def test_the_volume_rail_is_measured_against_the_users_margin(monkeypatch):
    """config-vol-rail-margin-100: the per-cycle settings merge puts the $100
    defaults back into the keys the rail reads first; a $500 run must still be
    judged against $500."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.trading.live_session import _resolve_margin
    from src.nadobro.users import settings_service

    cfg = dict(bot_runtime._strategy_defaults("vol"), session_margin_usd=500.0)
    assert cfg["notional_usd"] == cfg["fixed_margin_usd"] == 100.0  # why this can go wrong
    monkeypatch.setattr(settings_service, "get_strategy_settings", lambda *_a: ("mainnet", cfg))
    state = {"strategy": "vol", "session_margin_usd": 500.0, "fixed_margin_usd": 500.0,
             "notional_usd": 500.0}
    bot_runtime._merge_saved_settings(1, state)
    assert _resolve_margin(state, None) == 500.0


def test_a_cycle_can_never_bring_a_stopped_run_back():
    """lifecycle-stop-undone-by-inflight-cycle: Stop does not wait for a cycle
    that is working, so nothing inside a cycle may save its copy of the run
    unconditionally - it would write running=True over the Stop. Behaviour:
    tests/strategy/test_stop_during_cycle.py."""
    import ast

    cycle = {
        "_run_cycle", "_run_sltp_safety_rails", "_evaluate_session_pnl_rail",
        "_evaluate_mm_duration_rail", "_mark_cycle_error", "handle_strategy_job",
    }
    seen = set()
    for fn in ast.walk(_bot_runtime_tree()):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in cycle:
            seen.add(fn.name)
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            assert not names & {"_save_state", "_save_state_async"}, f"{fn.name} saves unconditionally"
    assert seen == cycle


def test_every_automatic_stop_runs_as_the_protected_sequence():
    """lifecycle-cycle-timeout-aborts-stoploss / bootshutdownwindow-01: a stop that
    clears ``running`` and then closes inside the cycle is cut in half by the
    cycle timeout or a shutdown. Behaviour: tests/strategy/test_protected_stop.py."""
    import ast

    for fn in ast.walk(_bot_runtime_tree()):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in {
            "_evaluate_session_pnl_rail", "_evaluate_mm_duration_rail",
        }:
            called = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
            assert "_stop_session" in called, fn.name
            assert "close_coro" not in called, f"{fn.name} closes inside the cycle"


def test_a_run_from_an_older_process_is_refused_before_any_rail_or_trade():
    """bootshutdownwindow-02: a redeploy never trades or flattens a leftover run,
    even when the boot stand-down could not reach its row. Behaviour:
    tests/strategy/test_boot_database_error.py."""
    from pathlib import Path

    text = Path("src/nadobro/strategy/bot_runtime.py").read_text()
    job = text[text.index("async def handle_strategy_job("):]
    assert job.index("_is_from_older_process(") < job.index("_run_cycle(")
    assert '"boot_id": BOOT_ID' in text[text.index("def start_user_bot("):]


def test_a_run_never_acts_on_a_wallet_linked_after_it_started():
    """walletrelinkstalestate-rail-flattens-new-wallet: the venue client is resolved
    by user, so a cycle must compare the run's wallet with the linked one before
    any rail reads a position or closes one. Behaviour:
    tests/strategy/test_wallet_change.py."""
    from pathlib import Path

    text = Path("src/nadobro/strategy/bot_runtime.py").read_text()
    cycle = text[text.index("async def _run_cycle("):]
    guard = cycle.index("_is_other_wallet")
    for later in ("close_delta_neutral_legs", "get_user_nado_client", "_run_sltp_safety_rails("):
        assert guard < cycle.index(later), later


def test_no_strategy_cleanup_cancels_orders_on_other_markets():
    """bootshutdownwindow-06: every cancel sweep the runtime makes names a product;
    unscoped it also takes the user's take-profits on every other market.
    Behaviour: tests/strategy/test_boot_cancel_scope.py."""
    import ast

    calls = [
        n for n in ast.walk(_bot_runtime_tree()) if isinstance(n, ast.Call)
        and any(isinstance(r, ast.Name) and r.id == "cancel_resting_orders_for_user" for r in (n.func, *n.args))
    ]
    assert calls
    for call in calls:
        assert "only_pid" in {kw.arg for kw in call.keywords}, call.lineno


def test_a_trading_pause_never_skips_the_stop_loss():
    """lifecycle-pause-disables-stoploss: the admin pause used to return from the
    cycle before any SL/TP rail. Every pause exit after the Delta Neutral auto-close
    goes through the rails. Behaviour: tests/strategy/test_pause_keeps_stops.py."""
    from pathlib import Path

    text = Path("src/nadobro/strategy/bot_runtime.py").read_text()
    cycle = text[text.index("async def _run_cycle("):]
    pause = cycle[cycle.index("is_trading_paused"):cycle.index("run_engine_cycle(")]
    before_rails = pause[:pause.index("_run_sltp_safety_rails(")]
    assert before_rails.count('return True, "maintenance_pause"') == 1
    assert '"maintenance_pause"' in pause[pause.rindex("_run_sltp_safety_rails("):]


def test_the_start_guard_never_reads_a_denied_book_as_empty():
    """sameproductcontention-9: get_open_orders returns None when the read was
    denied; only a refresh read says so. Behaviour: tests/strategy/test_start_guard_orders.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime

    class _Denied:
        def get_open_orders(self, _pid, refresh=False, sender=None):
            return None if refresh else []

    with pytest.raises(RuntimeError):
        bot_runtime._open_orders_before_start(_Denied(), "mainnet", 2)


def test_the_venue_stop_survives_an_unread_position_and_a_denied_cancel():
    """unknownoutcomesiblings-13 / -14: the exchange-side stop is dropped only when
    the position is KNOWN flat and the venue CONFIRMED the cancel."""
    import asyncio
    import os
    from unittest import mock

    from src.nadobro.strategy.venue_stop import sync_session_venue_stop

    class _Denied:
        async def cancel_trigger_orders(self, **_k):
            return {"success": False, "rate_limited": True}

        async def get_trigger_orders(self, **_k):
            return None

    flat = {"product_id": 2, "has_position": False, "position_size": 0.0}
    with mock.patch.dict(os.environ, {"NADO_VENUE_STOP_ENABLED": "1"}):
        for snap in (dict(flat, position_unknown=True), dict(flat, position_known=False), flat):
            state = {"_venue_stop": {"product_id": 2, "digests": ["0x1"]}}
            assert asyncio.run(sync_session_venue_stop(_Denied(), snap, 10.0, state)) is False
            assert state["_venue_stop"]["digests"] == ["0x1"], snap


def test_a_foreign_position_is_neither_judged_nor_closed_by_the_rail():
    """sameproductcontention-1: the user's own trade on the run's product tripped the
    run's stop and was market-closed with it. Behaviour, including the closes:
    tests/strategy/test_foreign_position.py."""
    import inspect
    from pathlib import Path

    from src.nadobro.trading import live_session as ls

    foreign, entry, _taken = ls._replay_foreign_fills(
        [{"order_digest": "0x1", "side": "long", "base": 0.1, "price": 60000.0}])
    assert abs(ls.foreign_part(0.105, (foreign, entry, 0.005)) - 0.1) < 1e-12
    # The run's own exposure always stays the rail's, also when the user's position was
    # closed by an order the bot has no tag for and only the run's size is left. That
    # held for every size but one: a run as large as the user's position.
    assert ls.foreign_part(0.005, (foreign, entry, 0.005)) == 0.0
    assert ls.foreign_part(0.1, (foreign, entry, 0.1)) == 0.0
    assert ls.foreign_part(0.105, (0.0, 0.0, 0.0)) == 0.0
    assert "foreign_part(" in inspect.getsource(ls.get_live_session_snapshot)
    # What the run holds comes from its order tags, never from the session's rows:
    # an untagged fill lands there by time window.
    assert "order_intents" in inspect.getsource(ls._load_own_base)
    assert "net_base" not in inspect.getsource(ls.foreign_ledger)

    root = Path("src/nadobro/strategy")
    for name, func, whole in (
        ("bot_runtime.py", "async def _close_session_product(", "close_all_positions, telegram_id"),
        ("strategy_lifecycle.py", "def cleanup_strategy_positions(", "return close_all_positions("),
    ):
        body = (root / name).read_text()
        body = body[body.index(func):]
        assert body.index("close_own_part_only") < body.index(whole), name


def test_a_stopped_controller_cannot_open_another_leg():
    """lifecycle-stop-undone-by-inflight-cycle: Stop landed while Delta Neutral waited
    for its long leg, and the controller then opened the short on top of a confirmed
    Stop. Behaviour: tests/strategy/test_stop_during_open.py."""
    import asyncio
    from types import SimpleNamespace

    from src.nadobro.engine.orchestrator import ExecutorOrchestrator

    async def body():
        orch, states = ExecutorOrchestrator(), []

        async def _stops_midway():
            await orch.stop_controller("dn:1:mainnet")

        async def _on_stop(_reason):
            return None

        controller = SimpleNamespace(
            id="dn:1:mainnet", on_start=_stops_midway, on_stop=_on_stop,
            _set_active=lambda: states.append("ACTIVE"), _set_stopped=lambda: states.append("STOPPED"),
            _set_failed=lambda: states.append("FAILED"))
        assert await orch.spawn_controller(controller) is False
        assert states == ["STOPPED"]
        leg = SimpleNamespace(id="leg", controller_id="dn:1:mainnet", is_terminated=False)
        assert await orch.spawn(leg) is False and orch.list() == []

    asyncio.run(body())


def test_an_unread_position_after_a_stopped_cycle_is_not_flat():
    """lifecycle-stop-undone-by-inflight-cycle: a failed read left no record and no
    warning. Behaviour: tests/strategy/test_stop_during_cycle.py."""
    import inspect

    import pytest

    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime as br

    src = inspect.getsource(br._settle_stopped_cycle)
    read = src.index("_active_position_size_for_product")
    assert "if position is None:" in src[read:] and "errors.append" in src[src.index("if position is None:"):]


def test_the_users_own_lot_is_not_taken_for_a_missing_run_fill(monkeypatch):
    """unknownoutcomesiblings-02 x sameproductcontention-1: the run holds two 0.01 lots
    and the user is short 0.01 beside it, so the stored row nets to 0.01. That is not a
    row that misses the run's newest lot: counting the lot again put its loss in twice."""
    pytest.importorskip("psycopg2")
    from datetime import datetime, timezone

    from src.nadobro.models import database as dbm
    from src.nadobro.trading import live_session

    def fill(ts):
        return {"product_id": 2, "side": "long", "fill_size": 0.01, "fill_price": 60000, "isolated": False,
                "filled_at": datetime.fromtimestamp(ts, timezone.utc)}

    monkeypatch.setattr(dbm, "_session_fill_rows", lambda *_a, **_k: [fill(500), fill(900)])
    monkeypatch.setattr(live_session, "foreign_ledger", lambda *_a, **_k: (-0.01, 59800.0, 0.02))
    snap = _snapshot_with_denied_positions(
        monkeypatch, mark=59700.0,
        # 0.02 bought @60000 less 0.01 sold @59800 = 0.01 at a cost of 602.
        rows=[_stale_row(size="0.01", avg_entry_price="60200", synced_ts=1000.0)],
        metrics={"realized_pnl": 0.0, "last_fill_ts": 900.0})
    # The run's own 0.02 @60000, now 59700: -$6 on $100. Not -$8.
    assert snap["net_base"] == pytest.approx(0.02) and snap["session_pnl_net"] == pytest.approx(-6.0)
    assert _run_rail_once(snap, sl=7.5, tp=0.0) == (None, None)


# --------------------------------------------------------------------------- #
# Desk plan exits. Behaviour in full: tests/engine/controllers/test_desk_exit_safety.py
# --------------------------------------------------------------------------- #


def test_the_copy_budget_caps_all_copied_positions_together():
    """copydesk-08-copy-budget-not-a-cap: the stop is a percentage of the budget, so margin
    beyond the budget made every loss larger than the percentage the user set.
    Behaviour: tests/trading/test_copy_money_guards.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading import copy_service as cs

    # $500 budget, one $400 position open: $100 is left, whatever the trade size asks for.
    held = [{"size": 8.0, "entry_price": 100.0, "leverage": 2.0}]
    left = 500.0 - cs._committed_margin(990_001, held, 250.0)
    assert left == pytest.approx(100.0)
    assert cs._fit_to_budget(5.0, 100.0, 2.0, left, 100.0) * 100.0 / 2.0 == pytest.approx(100.0)
    # A sub-minimum rest is not raised to the minimum past the budget: nothing is opened.
    assert cs._fit_to_budget(5.0, 100.0, 1.0, 50.0, 100.0) == 0.0


def test_a_copy_never_acts_on_a_wallet_it_was_not_started_on(monkeypatch):
    """walletrelinkstalestate-copy-acts-on-new-wallet: the flatten (user stop, SL/TP rail)
    sold positions of the wallet linked later. Behaviour: tests/trading/test_copy_money_guards.py."""
    pytest.importorskip("psycopg2")
    from types import SimpleNamespace

    from src.nadobro.trading import copy_service as cs

    sent = []
    monkeypatch.setattr(cs, "get_user", lambda _u: SimpleNamespace(main_address="0xBBBB"))
    monkeypatch.setattr(cs, "get_copy_mirror", lambda _m: {"id": 5, "follower_address": "0xaaaa"})
    monkeypatch.setattr(cs, "get_open_copy_positions", lambda _m: [
        {"id": 1, "product_id": 2, "product_name": "BTC-PERP", "side": "long", "size": 1.0}])
    monkeypatch.setattr(cs, "execute_market_order", lambda **k: sent.append(k) or {"success": True})
    closed, _pnl, _notional, errors = cs._flatten_mirror_positions(5, 42, "mainnet")
    assert sent == [] and closed == 0 and errors


def _row_order(monkeypatch, cs, replies, **over):
    """cs._trade_row on one $100 position against scripted venue replies."""
    sent = []
    row = {"id": 990_007, "product_id": 2, "product_name": "BTC-PERP", "side": "long",
           "size": 1.0, "entry_price": 100.0, "leverage": 1.0, "leader_size": 10.0}
    monkeypatch.setattr(cs, "_orders_restored", True)
    monkeypatch.setattr(cs, "set_bot_state", lambda *_a: None)
    monkeypatch.setattr(cs, "_ROW_ORDERS", {})
    monkeypatch.setattr(cs, "execute_market_order", lambda **k: sent.append(k) or replies.pop(0))
    order = {**dict(user_id=42, network="mainnet", session_id=None, kind="close",
                    reason="user_stop", size=1.0, held=1.0), **over}
    return sent, row, lambda: cs._trade_row(5, row, **order)


def test_an_unconfirmed_copy_add_is_not_repeated_past_the_budget(monkeypatch):
    """unknownoutcomesiblings-09: a leader add whose reply was lost was sent again on every
    poll, so the copy outgrew the budget the stop is a percentage of. Behaviour:
    tests/trading/test_copy_unconfirmed_orders.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading import copy_service as cs

    lost = {"success": False, "outcome_unknown": True, "digest": "0xlost", "size": 2.0, "error": "timeout"}
    sent, row, add = _row_order(monkeypatch, cs, [lost], kind="add", size=2.0, price=100.0, target=3.0)
    assert not add()["ok"] and not add()["ok"]
    assert len(sent) == 1
    assert cs._committed_margin(5, [row], 100.0) == pytest.approx(300.0), "it may have filled"


def test_an_unconfirmed_copy_close_is_not_sent_twice(monkeypatch):
    """unknownoutcomesiblings-10, -16: a trim or SL/TP close whose reply was lost was sent
    again. Behaviour: tests/trading/test_copy_unconfirmed_orders.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading import copy_service as cs

    lost = {"success": False, "outcome_unknown": True, "digest": "0xlost", "error": "timeout"}
    sent, _row, close = _row_order(monkeypatch, cs, [lost])
    assert not close()["ok"] and not close()["ok"]
    assert len(sent) == 1 and sent[0]["reduce_only"] is True
    # A refusal is an answer: the stop goes on at once.
    sent, _row, close = _row_order(monkeypatch, cs, [{"success": False, "error": "rejected"}] * 2)
    close(), close()
    assert len(sent) == 2


def test_an_unconfirmed_copy_add_does_not_block_the_exit(monkeypatch):
    """unknownoutcomesiblings-09: the copy stop-loss, take-profit and leader close waited for
    an add whose reply was lost, without limit while the account was unreadable. Behaviour:
    tests/trading/test_copy_unconfirmed_orders.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading import copy_service as cs

    monkeypatch.setattr(cs, "_PENDING_MAKER_OPENS", {})
    monkeypatch.setattr(cs, "update_mirror_accounting", lambda *_a, **_k: None)
    monkeypatch.setattr(cs, "close_copy_position", lambda *_a, **_k: None)
    lost = {"success": False, "outcome_unknown": True, "digest": "0xlost", "size": 2.0, "error": "timeout"}
    done = {"success": True, "digest": "0xioc", "price": 50.0, "fee": 0.01, "fill_size": 1.0}
    sent, row, add = _row_order(monkeypatch, cs, [lost, done], kind="add", size=2.0, price=100.0, target=3.0)
    assert not add()["ok"]
    res = cs._trade_row(5, row, user_id=42, network="mainnet", session_id=None, kind="close",
                        reason="auto_stop_loss", size=1.0, held=None)
    assert res["ok"] and res["rest"] == 0
    assert (sent[1]["size"], sent[1]["reduce_only"]) == (1.0, True)
    assert cs._PENDING_MAKER_OPENS[(5, 2)]["digest"] == "0xlost", "it may still fill: followed until known"


def test_the_copy_stop_is_not_judged_on_another_positions_pnl():
    """sameproductcontention-6: the account's net short of a strategy lent its profit to a copied
    long, so the copy stop slept through a loss and fired on a gain."""
    pytest.importorskip("psycopg2")
    import asyncio
    from types import SimpleNamespace

    from src.nadobro.trading import copy_service as cs

    row = {"id": 1, "product_id": 2, "side": "long", "size": 10.0, "entry_price": 100.0}
    client = SimpleNamespace(get_market_price=lambda _p: {"mid": 80.0})
    for net in ({"side": "SHORT", "amount": 10.0, "unrealized_pnl": 200.0},
                {"side": "LONG", "amount": 4.0, "unrealized_pnl": -20.0}):
        primary, *_ = asyncio.run(cs._compute_open_upnl({2: row}, {2: net}, client))
        assert primary == pytest.approx(-200.0)
    own = {"side": "LONG", "amount": 10.0, "unrealized_pnl": -201.0}
    assert asyncio.run(cs._compute_open_upnl({2: row}, {2: own}, client))[0] == pytest.approx(-201.0)


def _desk_stop(market="perp", refuse=(), held=None, finish_fails=0, others=None):
    """Fill a 1 ETH Desk buy at 100 with a 5% stop, then trade at 94 for one tick
    and at 99 after it. ``refuse``: what the next closes meet, an exception (an
    unknown outcome lands first) or "empty" for a book with no bids. ``others``: what the
    user's strategies hold of the net. Returns (sells as (size, reduce_only), statuses written)."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterOutcomeUnknown, NadoOrder, OrderState
    from src.nadobro.engine.controllers.desk import DeskController
    from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    sells, finished = [], []
    refuse, left = list(refuse), {"n": finish_fails}

    class Venue(MockNadoAdapter):
        async def place_order(self, pair, side, order_type, amount, price=None, leverage=1, reduce_only=False):
            if side is TradeType.SELL:
                bad = refuse.pop(0) if refuse else None
                if bad == "empty":
                    return NadoOrder("e", pair, side, order_type, amount, state=OrderState.CANCELLED)
                if bad is not None and not isinstance(bad, AdapterOutcomeUnknown):
                    raise bad
                sells.append((amount, reduce_only))
                if bad is not None:
                    await super().place_order(pair, side, order_type, amount, price, leverage, reduce_only)
                    raise bad
            return await super().place_order(pair, side, order_type, amount, price, leverage, reduce_only)

    async def body():
        plan = ExecutionPlan(algo="market", market=market, product="ETH", side="buy", size_base=1.0,
                             leverage=2 if market == "perp" else None, exits=ExitPlan(sl_pct=5.0))
        rows = [{"plan": plan, "plan_id": plan.plan_id, "status": "awaiting_trigger", "state": {}}]

        async def provider():
            return list(rows)

        async def claim(_pid):
            rows[0]["status"] = "running"
            return True

        async def finish(_pid, status, _error):
            if left["n"]:
                left["n"] -= 1
                raise RuntimeError("db down")
            finished.append(status)
            rows.clear()

        async def checkpoint(_pid, state):
            for row in rows:
                row["state"] = dict(state)

        venue = Venue(mid=MID, venue_held={plan.venue_pair(): others or 0} if held is not None else None)
        orch = ExecutorOrchestrator()
        desk = DeskController(
            user_id=1, orchestrator=orch, adapter=venue, inventory=InventoryRepository(), controller_id="DESK",
            configs={"trading_pair": "DESK", "plans_provider": provider, "claim_trigger": claim,
                     "finish": finish, "checkpoint": checkpoint})
        if others is not None:
            async def others_base(_pair):
                return others

            desk._others_base = others_base
        await orch.spawn_controller(desk)
        for _ in range(3):
            await orch.tick_controller(desk.id)
        if held is not None:
            venue.venue_held[plan.venue_pair()] = held
        venue.set_mid(94)
        await orch.tick_controller(desk.id)
        venue.set_mid(99)
        for _ in range(4 + 2 * len(refuse)):
            for run in desk._runs.values():
                run.next_exit_ts = 0.0
            await orch.tick_controller(desk.id)

    asyncio.run(body())
    return sells, finished


def test_a_desk_stop_that_was_throttled_still_fires():
    """copydesk-09-desk-exit-abandoned-on-throttle: one throttled close ended the plan
    as failed, and the position stayed open with no stop."""
    from src.nadobro.engine.adapter.base import AdapterThrottled

    assert _desk_stop(refuse=[AdapterThrottled("budget")]) == ([(Decimal(1), True)], ["completed"])


def test_a_desk_stop_outlasts_an_empty_book():
    """copydesk-09-desk-exit-abandoned-on-throttle: closes that found nothing to trade
    against were counted like refusals, and after 20 the stop was gone for good."""
    assert _desk_stop(refuse=["empty"] * 60) == ([(Decimal(1), True)], ["completed"])


def test_a_desk_close_whose_reply_was_lost_does_not_sell_the_users_own_position():
    """copydesk-09-desk-exit-abandoned-on-throttle: the user holds 5, 1 of them from the
    plan. The close landed without a reply and was sent again."""
    from src.nadobro.engine.adapter.base import AdapterOutcomeUnknown

    assert _desk_stop(refuse=[AdapterOutcomeUnknown("lost")], held=Decimal(5)) == (
        [(Decimal(1), True)], ["completed"])


def test_a_desk_spot_exit_reduces():
    """copydesk-10-desk-spot-exit-grown: sent as an opening order, the venue minimum
    could grow the sell into the user's own tokens."""
    assert _desk_stop("spot") == ([(Decimal(1), True)], ["completed"])


def test_a_desk_exit_is_not_repeated_when_its_result_could_not_be_written():
    """copydesk-20-desk-double-exit-on-finish-error: the plan was re-armed and sold again."""
    assert _desk_stop("spot", finish_fails=2) == ([(Decimal(1), True)], ["completed"])


def test_a_desk_stop_does_not_close_a_position_it_does_not_own():
    """sameproductcontention-7-desk-exit-sells-someone-elses-position: the user had
    closed it, or is short by now."""
    assert _desk_stop(held=Decimal(0)) == ([], ["cancelled"])
    assert _desk_stop(held=Decimal("0.4"))[0] == [(Decimal("0.4"), True)]


def test_a_desk_stop_survives_a_strategy_that_nets_the_market_to_zero():
    """ownership-P3: the flat net passed for "closed outside the Desk" and the stop was
    dropped. Behaviour: tests/engine/controllers/test_desk_shared_market.py."""
    assert _desk_stop(held=Decimal(0), others=Decimal(-1)) == ([], [])
    assert _desk_stop(held=Decimal("0.6"), others=Decimal("-0.4")) == ([(Decimal("0.6"), True)], [])


def test_a_desk_stop_never_sells_a_strategys_position():
    """ownership-P4: the user had closed the Desk's 1 by hand; the 1 left is the
    strategy's. The fills behind it: tests/trading/test_desk_ownership_db.py."""
    assert _desk_stop(held=Decimal(1), others=Decimal(1))[0] == []
    assert _desk_stop(held=Decimal("1.3"), others=Decimal(1))[0] == [(Decimal("0.3"), True)]


# --------------------------------------------------------------------------- #
# PositionExecutor exits. In full: tests/engine/executors/test_position_executor_exits.py
# --------------------------------------------------------------------------- #


def _held_long(venue, **barriers):
    from src.nadobro.engine.executors.order_executor import OrderExecutorConfig
    from src.nadobro.engine.executors.position_executor import PositionExecutor, PositionExecutorConfig
    from src.nadobro.engine.types import ExecutionStrategy, TradeType, TripleBarrierConfig

    return PositionExecutor(
        PositionExecutorConfig(OrderExecutorConfig("L", TradeType.BUY, Decimal(1), ExecutionStrategy.MARKET),
                               TripleBarrierConfig(**barriers)),
        user_id=1, controller_id="c", adapter=venue)


def test_exits_in_several_orders_never_sell_more_than_was_bought():
    """mmengine-position-exit-double-count: the counters of one exit order were used
    for the next, so the last order was too large. A spot sell is not reduce-only."""
    import asyncio

    from tests.engine._late_venue import LateVenue

    async def body():
        v = LateVenue(mid=100)
        ex = _held_long(v)
        await ex.on_create()
        await ex.reduce_position(Decimal("0.1"))
        v.fills = [Decimal("0.5"), Decimal("0.5")]
        await ex.on_stop()
        for _ in range(5):
            await ex.on_tick()
        assert v.sold() == Decimal(1) and ex.exit_base == Decimal(1)

    asyncio.run(body())


def test_a_price_outage_does_not_end_a_leg_and_its_stop_still_fires():
    """unknownoutcomesiblings-12: three failed price reads ended the leg as FAILED."""
    import asyncio

    from src.nadobro.engine.types import CloseType
    from tests.engine._late_venue import LateVenue

    async def body():
        v = LateVenue(mid=100)
        ex = _held_long(v, stop_loss=Decimal("0.05"))
        await ex.on_create()
        v.price_down = True
        for _ in range(3):
            await ex.on_tick()
        assert not ex.is_terminated
        v.price_down = False
        v.set_mid(94)
        await ex.on_tick()
        assert ex.close_type is CloseType.STOP_LOSS

    asyncio.run(body())


# --------------------------------------------------------------------------- #
# Desk TWAPs and exit prices. In full: tests/engine/controllers/test_desk_slices.py
# --------------------------------------------------------------------------- #


def _run_twap(venue, quote, n, mode="TAKER", during=None):
    """Work ``quote`` USD in ``n`` slices, calling ``during(slot)`` before each."""
    import asyncio

    from src.nadobro.engine.executors.twap_executor import TWAPExecutor, TWAPExecutorConfig
    from src.nadobro.engine.types import TradeType

    async def body():
        ex = TWAPExecutor(
            TWAPExecutorConfig("ETH-PERP", TradeType.BUY, Decimal(quote), n * 20, 20, mode=mode),
            user_id=1, controller_id="c", adapter=venue)
        await ex.on_create()
        for slot in range(1, n + 2):
            if during is not None:
                during(slot)
            ex.start_ts -= 20
            await ex.on_tick()
        return ex

    return asyncio.run(body())


def test_a_twap_is_never_grown_past_the_confirmed_size():
    """copydesk-01-twap-slice-min-notional: $500 in 120 slices sent 120 x the $100
    minimum. Every order must clear the minimum, and all of them add up to $500."""
    from tests.engine._late_venue import LateVenue

    v = LateVenue(mid=100, min_notional=100)
    _run_twap(v, 500, 120)
    sent = [o.amount_base * 100 for o in v.placed]
    assert sum(sent) == 500 and min(sent) >= 100


def test_a_twap_books_fills_that_are_listed_late():
    """copydesk-11-twap-taker-fills-lost / mmengine-twap-taker-fills-lost: a taker slice
    was read once, at its placement. The stop then covered less than was bought."""
    from tests.engine._late_venue import LateVenue

    v = LateVenue(mid=100)
    v.hide_next = 4
    ex = _run_twap(v, 500, 5, during=lambda slot: slot == 5 and v.unlisted.clear())
    assert v.bought() == Decimal(5) and ex.filled_base == Decimal(5)


def test_a_twap_places_no_maker_slice_over_one_that_may_rest(monkeypatch):
    """mmengine-twap-places-after-failed-cancel."""
    from unittest.mock import AsyncMock

    from src.nadobro.engine.adapter.base import AdapterError
    from tests.engine._late_venue import LateVenue

    v = LateVenue(mid=100)
    monkeypatch.setattr(v, "cancel_order", AsyncMock(side_effect=AdapterError("cancel down")))
    _run_twap(v, 500, 5, mode="MAKER")
    assert len(v.placed) == 1


def test_a_desk_stop_on_the_wrong_side_of_the_entry_is_refused():
    """copydesk-21-desk-tpsl-side-unchecked: it closed the position as soon as it opened."""
    from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan, validate_plan

    def problems(side, **exits):
        return validate_plan(
            ExecutionPlan(algo="market", market="perp", product="ETH", side=side, size_base=1.0,
                          exits=ExitPlan(**exits)),
            perp_symbols={"ETH"}, spot_symbols=set(), mid_price=100.0)

    assert problems("buy", sl_price=110.0) and problems("sell", sl_price=90.0)
    assert problems("buy", tp_price=90.0) and problems("sell", tp_price=110.0)
    assert not problems("buy", sl_price=90.0, tp_price=110.0)


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_a_cleared_leverage_override_leaves_the_running_engine_too(strategy, monkeypatch):
    """config-standard-preset-keeps-turbo-leverage: the merge only assigned keys that
    were present, so Standard during a 50x Turbo run showed 5x and kept 50x live."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.strategy.engine_runtime import _effective_leverage
    from src.nadobro.strategy.strategy_registry import DEFAULT_MM_LEVERAGE, SETTINGS_STRATEGY_DEFAULTS
    from src.nadobro.users import settings_service

    saved = dict(SETTINGS_STRATEGY_DEFAULTS[strategy], mm_preset="standard")
    monkeypatch.setattr(settings_service, "get_strategy_settings", lambda *_a: ("mainnet", saved))
    state = {**saved, "strategy": strategy, "leverage": 50.0, "pair_max_leverage": 50.0,
             "mm_leverage_override": 50, "mm_quote_mode": "touch", "max_net_exposure_pct": 100.0}
    bot_runtime._merge_saved_settings(1, state)
    assert _effective_leverage(state) == DEFAULT_MM_LEVERAGE
    assert "mm_quote_mode" not in state and "max_net_exposure_pct" not in state


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_a_paced_run_never_orders_more_than_its_current_deployed_size(strategy):
    """config-standard-preset-keeps-turbo-leverage: POV pacing freezes the cycle size
    at start. When the leverage falls during the run, the per-order risk cap follows
    it at once; the frozen size did not, so every new order was refused."""
    settings = {"notional_usd": 100.0, "leverage": 5.0, "levels": 1, "mm_cycle_notional_usd": 5000.0}
    cfg = map_strategy_config(strategy, settings, Decimal(100), product="BTC-PERP", leverage=5)
    cap = map_risk_limits(settings, strategy, leverage=5).max_single_order_quote
    assert cap == Decimal(500)
    assert Decimal(str(cfg.get("total_amount_quote") or cfg["order_amount_quote"])) <= cap


def _needs_the_handlers():
    """Skip in the pytest-only CI job. psycopg2 alone does not tell: an earlier test in
    this file may have put a stub of it in sys.modules. cryptography is never stubbed."""
    pytest.importorskip("psycopg2")
    pytest.importorskip("cryptography")


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_the_margin_the_user_chose_is_the_one_deployed_and_measured(strategy):
    """config-cycle-size-sl-basis: "Cycle $250" on a $75 margin deployed $1,250 behind
    a $3.75 stop while the card said 5% of $250. One margin feeds both now."""
    pytest.importorskip("psycopg2")
    from src.nadobro.strategy import market_maker as mm
    from src.nadobro.trading.live_session import _resolve_margin

    conf = mm.engine_settings(mm.MarketMaker(coin="BTC", mode=strategy, margin=250.0, leverage=5, stop_pct=5))
    assert _resolve_margin(conf, None) == 250.0
    assert map_risk_limits(conf, strategy, leverage=5).max_single_order_quote == Decimal(1250)
    assert effective_sl_tp_pct(strategy, conf)[0] == 5.0


def test_only_dn_and_a_volume_take_profit_turn_off_with_a_typed_or_tapped_zero(monkeypatch):
    """Exactly 0 is "off" on Delta Neutral and on Volume's take profit (both off by
    default); everything else keeps its minimum. A Volume run always has a stop loss.
    The Market Maker's own pages: tests/handlers/test_market_maker_taps.py."""
    import asyncio
    from types import SimpleNamespace

    _needs_the_handlers()
    from src.nadobro.handlers.taps import bots

    saved, asked = [], []

    async def _open(_t, _strategy, **_k):
        return SimpleNamespace(margin=200.0)

    async def _save(_t, _s, **values):
        saved.append(values)

    async def _shown(*_a, **_k):
        return None

    async def _ask(_t, strategy, what):
        asked.append((strategy, what))

    for name, fake in (("_open", _open), ("_save", _save), ("open_setup", _shown), ("ask", _ask)):
        monkeypatch.setattr(bots, name, fake)

    def answer(strategy, what, value):
        saved.clear(), asked.clear()
        asyncio.run(bots.set_exit(None, strategy, what, value, percent=True))
        assert bool(saved) != bool(asked)
        return saved[0] if saved else None

    for what, field in (("sl", "sl_pct"), ("tp", "tp_pct")):
        assert answer("dn", what, 0.0) == {field: 0.0}
        assert answer("dn", what, 0.01) is None
    assert answer("vol", "tp", 0.0) == {"tp_pct": 0.0} and answer("vol", "sl", 0.0) is None
    assert effective_sl_tp_pct("mid", {"sl_pct": 0.0, "tp_pct": 0.0}) == (0.0, 0.0)


def test_a_stop_that_cannot_name_its_market_closes_nothing(monkeypatch):
    """orders-unresolved-product-closes-all: a rail handing over a name the catalog could
    not resolve market-closed the whole account. Behaviour of the other close paths:
    tests/services/test_orders_close_paths.py."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading import trade_service as ts

    class _NoTouch:
        def __getattr__(self, name):
            raise AssertionError(f"touched the venue: {name}")

    monkeypatch.setattr(ts, "get_user", lambda _u: None)
    monkeypatch.setattr(ts, "get_user_nado_client", lambda *a, **k: _NoTouch())
    monkeypatch.setattr(ts, "get_product_id", lambda *a, **k: None)
    for name in ("HYPE", ""):
        assert ts.close_all_positions(1, "mainnet", only_product=name)["success"] is False


def test_a_level_that_would_fire_at_once_is_refused():
    """orders-tpsl-side-not-validated: a stop above a long's market price closed the new
    position on the next scan, a take profit below it rested as an immediate close."""
    pytest.importorskip("psycopg2")
    from src.nadobro.trading.trade_service import _tp_sl_error

    for is_long, tp, sl, ok in (
        (True, 65.0, 55.0, True), (True, 55.0, None, False), (True, None, 65.0, False),
        (False, 55.0, 65.0, True), (False, 65.0, None, False), (False, None, 55.0, False),
        (True, None, 60.0, False), (True, None, None, True),
    ):
        assert (_tp_sl_error(is_long, 60.0, tp, sl) is None) is ok, (is_long, tp, sl)
    assert _tp_sl_error(True, 0.0, None, 55.0) is not None      # an unread price judges nothing


def _armed_stop(monkeypatch, *, live, side="LONG", network="mainnet", size=0.1):
    """One bot-side stop at 59000 for ``size`` BTC; ``live`` = what is open on the rule's side."""
    from src.nadobro.trading import stop_loss_service as sl
    from src.nadobro.trading import trade_service as ts

    rule = {"active": True, "rule_id": "r", "user_id": 1, "network": network, "product": "BTC-PERP", "side": side,
            "size": size, "stop_price": 59_000.0, "wallet_address": "0xa", "created_at": "2026-01-01T00:00:00+00:00"}
    closes, saved = [], []
    p = monkeypatch.setattr
    p(sl, "query_all", lambda *_a: [{"key": "stop_loss:1:mainnet:BTC-PERP:r", "value": rule}])
    p(sl, "query_one", lambda *_a: None)
    p(sl, "execute_returning", lambda _q, params: saved.append(params[0]) or {"key": params[2]})
    p(sl, "_linked_wallet", lambda _u: "0xa")
    p("src.nadobro.i18n.get_user_language", lambda _u: "en")
    p(ts, "get_product_id", lambda *a, **k: 2)
    p("src.nadobro.trading.live_session.run_on_market", lambda *_a: None, raising=False)
    p(ts, "open_size_on_side", lambda *a, **k: live)
    p(ts, "after_position_closed", lambda *a, **k: [])
    p(ts, "close_position", lambda _u, _p, **k: closes.append(k) or {"success": True, "cancelled": k["size"]})
    return sl, closes, saved


def test_a_stop_is_judged_on_the_price_of_its_own_network(monkeypatch):
    """orders-sl-wrong-network-price / copydesk-02 / infra-04: one price map, testnet by
    default, judged every rule, so a testnet print closed a healthy mainnet position."""
    pytest.importorskip("psycopg2")
    sl, closes, _ = _armed_stop(monkeypatch, live=0.1)
    book = {"testnet": {"BTC": {"mid": 57_000.0}}, "mainnet": {"BTC": {"mid": 60_000.0}}}
    assert sl.process_stop_losses(book.get) == [] and closes == []
    book["mainnet"] = {}                                      # unread: wait, never use the other one
    assert sl.process_stop_losses(book.get) == [] and closes == []
    book["mainnet"] = {"BTC": {"mid": 58_900.0}}
    assert len(sl.process_stop_losses(book.get)) == 1 and len(closes) == 1


@pytest.mark.parametrize("live,closed", [(0.0, None), (0.04, 0.04), (0.5, 0.1)])
def test_a_stop_closes_only_the_position_it_was_set_for(monkeypatch, live, closed):
    """orders-stale-sl-rule / copydesk-03 / infra-05: a leftover long stop bought back a
    later short, whatever its size, and cancelled every order on the market."""
    pytest.importorskip("psycopg2")
    sl, closes, saved = _armed_stop(monkeypatch, live=live)
    sl.process_stop_losses({"mainnet": {"BTC": {"mid": 58_900.0}}}.get)
    assert [(c["size"], c["side"], c["cancel_open_orders"]) for c in closes] == (
        [(closed, "LONG", False)] if closed else [])
    assert '"active": false' in saved[-1]


def test_a_moved_stop_replaces_the_old_one():
    """orders-sl-move-not-replaced: both stayed armed, so the tighter, abandoned one fired.
    Behaviour: tests/services/test_stop_loss_rules.py."""
    pytest.importorskip("psycopg2")
    import inspect

    from src.nadobro.trading import trade_service as ts

    src = inspect.getsource(ts.apply_tp_sl_to_open_position)
    assert src.index("_arm_stop_loss_rule(") < src.index("clear_stop_loss_rules(\n")   # never without a stop


def test_two_small_stops_at_the_same_level_still_close(monkeypatch):
    """infra-05 / orders-close-grown-to-min: each stop's own size had fallen under the
    exchange's minimum, so both were refused on every scan while the price kept falling.
    Behaviour: tests/services/test_stop_loss_rules.py."""
    pytest.importorskip("psycopg2")
    import json

    sl, closes, _ = _armed_stop(monkeypatch, live=0.0034)
    base = {"active": True, "user_id": 1, "network": "mainnet", "product": "BTC-PERP", "side": "LONG", "size": 0.0017,
            "stop_price": 59_000.0, "wallet_address": "0xa", "created_at": "2026-01-01T00:00:00+00:00"}
    rows = {f"stop_loss:1:mainnet:BTC-PERP:{r}": json.dumps({**base, "rule_id": r}) for r in "ab"}

    def _cas(_q, params):
        if not json.loads(rows[params[2]])["active"]:
            return None
        rows[params[2]] = params[0]
        return {"key": params[2]}

    monkeypatch.setattr(sl, "query_all", lambda *_a: [{"key": k, "value": v} for k, v in rows.items()])
    monkeypatch.setattr(sl, "execute_returning", _cas)
    sl.process_stop_losses({"mainnet": {"BTC": {"mid": 58_800.0}}}.get)
    assert [(c["size"], c["protective"]) for c in closes] == [(0.0034, True)]
    assert not any(json.loads(v)["active"] for v in rows.values())


def test_a_wallet_switch_does_not_end_a_stop():
    """orders-stale-sl-rule: relinking the first wallet read its old position row as closed
    and dropped the stop. Behaviour: tests/services/test_stop_loss_rules_db.py."""
    pytest.importorskip("psycopg2")
    import inspect

    from src.nadobro.trading import stop_loss_service as sl
    from src.nadobro.venue import nado_sync

    assert "wallet_switch" in inspect.getsource(nado_sync._write_positions)
    src = inspect.getsource(sl._position_closed_since)
    assert "IS DISTINCT FROM 'wallet_switch'" in src and "c.subaccount" in src


def test_a_lost_requote_reply_never_leaves_an_unowned_quote():
    """unknownoutcomesiblings-05: Mid read a timed-out cancel_and_place as "nothing
    happened" and placed again over a quote that had landed.
    Behaviour: tests/engine/controllers/test_mm_cancel_and_place.py."""
    import inspect

    from src.nadobro.engine.controllers.market_making import MarketMakingController as MM

    src = inspect.getsource(MM._replace_quote)
    unknown = src.index("except AdapterOutcomeUnknown")
    assert unknown < src.index("except Exception")
    assert "return True" in src[unknown:src.index("except Exception")]


def test_reweighting_the_ladder_never_pulls_a_quote_or_adds_size():
    """midhlsignalpath-sr-shaping-cancels-quotes: a rung planned larger was judged
    against the other rungs' old sizes and cancelled. It takes what is left instead,
    and filled inventory over the cap still refuses it."""
    from types import SimpleNamespace

    from src.nadobro.engine.controllers.market_making import MarketMakingController as MM
    from src.nadobro.engine.types import TradeType

    def rung(inventory):
        c = SimpleNamespace(
            order_amount_quote=Decimal(500), trading_pair="P",
            adapter=SimpleNamespace(min_notional=lambda _p: Decimal(10)),
            _quoting_cap_quote=lambda _m: Decimal(500), _base_value=lambda _m: Decimal(inventory),
            _resting_side_notional=lambda *_a: Decimal(250), _slot_order_live=lambda _s: True)
        return MM._clamped_rung_quote(
            c, TradeType.BUY, Decimal(100), Decimal(259), SimpleNamespace(size_quote=Decimal(250)), 0)

    assert rung(0) == Decimal(250)
    assert rung(400) == 0


def test_a_rebuilt_mid_run_keeps_the_position_it_holds():
    """mmengine-mid-rebuild-resets-exposure: the rebuild after a venue outage cleared
    the run's inventory and Mid quoted a fresh full deployment on top of it.
    Behaviour: tests/strategy/test_mm_run_continuity.py."""
    import inspect

    from src.nadobro.strategy import engine_runtime as er

    start = inspect.getsource(er.EngineRuntime.start)
    assert "if callable(clear_inv) and not keep_inventory:" in start
    cycle = inspect.getsource(er._run_engine_cycle_locked)
    assert 'keep_inventory=strategy == "mid" and int(_f(state, "runs", 0)) > 0' in cycle


def test_mid_never_quotes_more_than_the_deployed_size_per_side():
    """mmengine-mid-aggressive-over-cap: Aggressive maps 1.25x and only a live overlay
    signal clamped it, so without one the risk engine refused every order."""
    from src.nadobro.strategy import engine_runtime as er

    settings = {"notional_usd": 100.0, "cycle_notional_usd": 100.0, "mid_execution_mode": "aggressive"}
    cfg = er.map_strategy_config("mid", settings, Decimal(100), product="BTC-PERP", leverage=5)
    limits = er.map_risk_limits(settings, "mid", leverage=5)
    er._cap_mid_order_to_deployment(cfg, limits)
    assert cfg["order_amount_quote"] == limits.max_single_order_quote == Decimal("500.0")


def test_a_live_edit_never_drops_mids_fee_floor():
    """mmengine-mid-fee-floor-lost: re-applying the config put the half-spread floor
    back to the unprofiled one, so a SPREAD session quoted inside its own fees."""
    from src.nadobro.engine.controllers.market_making import MarketMakingController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.strategy import engine_runtime as er

    cfg = er.map_strategy_config(
        "mid", {"notional_usd": 100.0, "spread_bp": 1.0}, Decimal(100), product="BTC-PERP")
    c = MarketMakingController(
        user_id=1, orchestrator=ExecutorOrchestrator(), adapter=None,
        inventory=InventoryRepository(), configs=dict(cfg))
    c.profile = "spread"
    c.apply_profile_floor()
    floor = c.spread_floor_half_pct
    er._apply_mid_controller_config(c, dict(cfg))
    assert floor > Decimal(str(cfg["spread_floor_half_pct"]))
    assert min(c.spread_floor_half_pct, c.spread_bid_pct, c.spread_ask_pct) >= floor


def test_a_hedge_never_opens_over_an_account_it_could_not_read():
    """unknownoutcomesiblings-11: a denied position read fell back to the book, which a
    rebuild has just cleared, so a second hedge opened on top of the first.
    Behaviour: tests/engine/controllers/test_dn_double_open.py."""
    import inspect

    from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController as DN

    admission = inspect.getsource(DN._open_cycle)
    assert admission.index("_wait_for_a_readable_account(_unread)") < admission.index("_spawn_leg(")
    read = inspect.getsource(DN._account_net_base)
    assert "if self.adapter.balance_not_listed(pair) else None" in read


def test_an_edit_never_loosens_a_running_volume_stop():
    """config-vol-dn-midrun-edits-ignored: the fee card is a consent to the fees of a
    volume target, so an edit during the run may lower it, never raise it. The stop loss
    is the user's own number at any time, higher or lower (owner rule 2026-12-24), and
    no edit but the user's moves it. Behaviour: tests/strategy/test_mm_run_continuity.py."""
    from src.nadobro.strategy import engine_runtime as er

    state = {"target_volume_usd": 10_000.0, "sl_pct": 5.0}
    er._hold_vol_run_terms(state)
    for sl, target, want in ((10.0, 100_000.0, (10.0, 10_000.0)), (10.0, 0.0, (10.0, 0.0)),
                             (2.0, 2_000.0, (2.0, 2_000.0)), (5.0, 10_000.0, (5.0, 10_000.0))):
        state.update(sl_pct=sl, target_volume_usd=target)      # the per-cycle settings merge
        er._hold_vol_run_terms(state)
        assert (state["sl_pct"], state["target_volume_usd"]) == want


def test_mid_never_opens_against_a_position_the_user_already_closed():
    """sameproductcontention-5-manual-close-desyncs-inventory: Mid knows only its own
    fills, so after a hand close it rested ordinary asks against nothing and built a real
    short up to twice its cap. Behaviour: tests/strategy/test_mm_run_continuity.py."""
    import asyncio
    import time

    from src.nadobro.engine.controllers.market_making import MarketMakingController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    adapter, hold = MockNadoAdapter(mid=Decimal(100), auto_fill_market=False), InventoryRepository()
    orch = ExecutorOrchestrator()
    c = MarketMakingController(
        controller_id="m", user_id=1, adapter=adapter, inventory=hold, orchestrator=orch,
        configs={"trading_pair": "BTC-PERP", "order_amount_quote": "100", "spread_pct": "0.001"},
    )

    def asks():
        return [o for o in adapter._orders.values()
                if o.side is TradeType.SELL and not o.state.is_terminal]

    async def go():
        await orch.spawn_controller(c)
        hold.apply_fill(1, "BTC-PERP", "m", TradeType.BUY, 1, 100)
        await orch.tick_controller(c.id)
        assert asks()
        for i in range(2):
            c.note_venue_base("0", time.time() + 60 + i)
            await orch.tick_controller(c.id)
        assert not asks()
        # The run is flat and the user opened a long of their own: not ours to sell.
        hold.apply_fill(1, "BTC-PERP", "m", TradeType.SELL, 1, 100)
        await orch.tick_controller(c.id)
        for i in range(3):
            c.note_venue_base("3", time.time() + 120 + i)
            await orch.tick_controller(c.id)
        assert c._venue_offset == 3 and not asks()
    asyncio.run(go())


def _volume_bot(adapter, **cfg):
    from src.nadobro.engine.controllers.volume_bot import VolumeBotController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator

    orch = ExecutorOrchestrator()
    return orch, VolumeBotController(
        controller_id="v", user_id=1, adapter=adapter, inventory=InventoryRepository(),
        orchestrator=orch, configs={
            "trading_pair": "KBTC", "total_amount_quote": "100", "target_volume_usd": "1000",
            **cfg})


def test_a_volume_run_does_not_walk_away_from_what_it_bought():
    """mmengine-vol-one-reject-ends-session: one refused sell ended the run with the
    base still held. Behaviour: tests/engine/controllers/test_volume_bot_recovery.py."""
    import asyncio

    from tests.engine._mock_nado import MockNadoAdapter

    adapter = MockNadoAdapter(mid=Decimal(100), auto_fill_market=False)
    orch, c = _volume_bot(adapter)

    async def go():
        await orch.spawn_controller(c)
        adapter.fill_order(adapter.placed[0].id)
        adapter.fail_on, adapter.fail_remaining = {"place_order"}, 3
        await orch.tick_controller(c.id)
        assert not c.completed and c.volume_metrics()["vol_open_base"] > 0
        c._retry_at = 0.0
        await orch.tick_controller(c.id)
        assert adapter.placed[-1].amount_base == c.entry_base
    asyncio.run(go())


def test_a_volume_leg_never_has_two_orders_out():
    """mmengine-vol-cross-remainder-stall and the late-fill follow-up: a cancel that
    failed, or whose fill is not listed yet, is not a free slot. The next order would
    trade the same amount again."""
    import asyncio

    from tests.engine._mock_nado import MockNadoAdapter

    adapter = MockNadoAdapter(mid=Decimal(100), auto_fill_market=False)
    adapter.fill_is_final = lambda _oid: False
    orch, c = _volume_bot(adapter)

    async def go():
        await orch.spawn_controller(c)
        for _ in range(3):
            c.leg_quoted_ts = 1.0                              # long due for a requote
            await orch.tick_controller(c.id)
        assert len(adapter.placed) == 1
        adapter.fill_is_final = lambda _oid: True
        await orch.tick_controller(c.id)
        assert len(adapter.placed) == 2
    asyncio.run(go())


def test_a_hedge_open_that_was_cut_short_is_always_served():
    """Follow-up of the unknown-outcome work: no tick handled OPENING, so a leg whose
    placement outlived its cycle stayed open alone.
    Behaviour: tests/engine/controllers/test_dn_interrupted_open.py."""
    import inspect

    from src.nadobro.engine.controllers.delta_neutral import DeltaNeutralController as DN

    assert "self.phase is DNPhase.OPENING" in inspect.getsource(DN.on_tick)
    leg = inspect.getsource(DN._spawn_leg)
    assert leg.index("self.long_id = ex.id") < leg.index("self.spawn_executor(")
    assert leg.index("finish_when_interrupted = True") < leg.index("self.spawn_executor(")


def test_the_markout_defence_reads_the_rows_that_were_written(monkeypatch):
    """midhlsignalpath-markout-defense-dead: a session knows "BTC", its fills are stored
    as "BTC-PERP", so Mid's protection against toxic fills never saw one. It may only
    widen. Behaviour: tests/services/test_markout_defense.py."""
    import inspect

    from src.nadobro.strategy import engine_runtime as er
    from src.nadobro.trading import markout_defense as md
    from src.nadobro.venue import product_catalog

    catalog = {"by_id": {2: "BTC"}, "perps": {"BTC": {"symbol": "BTC-PERP"}}}
    monkeypatch.setattr(product_catalog, "get_catalog", lambda *a, **k: catalog)
    assert md._stored_name("BTC", 2, "mainnet") == "BTC-PERP"
    cycle = inspect.getsource(er)
    call = cycle[cycle.index("markout_defense.widen_factor("):][:300]
    assert "product_id=int(product_id)" in call
    assert "strategy = 'mid'" in inspect.getsource(md._load_samples)
    assert "max(1.0, min(float(MAX_FACTOR)" in inspect.getsource(md._refresh)


@pytest.mark.parametrize("failure", ["throttled", "refused"])
def test_a_filled_rung_is_never_left_without_an_owner_or_an_exit(failure):
    """gridengine-2/-4/-5: a close that could not be placed was never tried again, or
    ended the executor with the position open. Behaviour:
    tests/engine/controllers/test_grid_close_leg.py, tests/strategy/test_grid_recovery.py."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterError, AdapterThrottled
    from src.nadobro.engine.executors.grid_executor import (
        GridExecutor, GridExecutorConfig, GridLevelState,
    )
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    class Adapter(MockNadoAdapter):
        broken = True

        async def place_order(self, pair, side, *a, **k):
            if side is TradeType.SELL and self.broken:
                raise (AdapterThrottled if failure == "throttled" else AdapterError)("no")
            return await super().place_order(pair, side, *a, **k)

    async def run():
        adapter = Adapter(mid=MID, auto_fill_market=False)
        ex = GridExecutor(
            GridExecutorConfig(PRODUCT, TradeType.BUY, Decimal(95), Decimal(99), Decimal(0),
                               Decimal(400), Decimal("0.01"), max_open_orders=4),
            user_id=1, controller_id="G", adapter=adapter)
        ex.BASE_BACKOFF = 0.0
        await ex.on_create()
        level = ex.levels[-1]
        adapter.fill_order(level.open_order_id)
        await ex.on_tick()
        assert ex.is_active and level.state is GridLevelState.OPEN_ORDER_FILLED
        adapter.broken = False
        await ex.on_tick()
        assert level.state is GridLevelState.CLOSE_ORDER_PLACED and level.close_order_id

    asyncio.run(run())


def test_a_profit_tier_is_not_sold_twice_while_its_fill_is_unknown():
    """gridengine-1: the venue's reply to a marketable limit does not say what it
    filled. Read as "nothing", the tier sold the same slice again every tick until the
    position was gone. Behaviour: tests/engine/controllers/test_dgrid_tier_settles.py."""
    import asyncio

    from src.nadobro.engine.executors.grid_executor import GridExecutor, GridExecutorConfig
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    async def run():
        adapter = MockNadoAdapter(mid=MID, auto_fill_market=False, fill_marketable_limits=False)
        ex = GridExecutor(
            GridExecutorConfig(PRODUCT, TradeType.BUY, Decimal(95), Decimal(99), Decimal(0),
                               Decimal(400), Decimal("0.02"), max_open_orders=1),
            user_id=1, controller_id="G", adapter=adapter)
        await ex.on_create()
        adapter.fill_order(ex.levels[0].open_order_id)
        await ex.on_tick()
        before = len(adapter.placed)
        assert await ex.reduce_position(Decimal(1)) == 0
        assert ex.exit_pending and len(adapter.placed) == before + 1
        assert await ex.reduce_position(Decimal(1)) == 0
        assert len(adapter.placed) == before + 1, "the same slice was sent again"
        adapter.fill_order(ex._exit_id)
        await ex.on_tick()
        assert ex.take_settled_exit() == Decimal(1) and not ex.exit_pending

    asyncio.run(run())


@pytest.mark.parametrize("strategy", ["grid", "dgrid"])
@pytest.mark.parametrize("levels", [2, 4, 10, 20])
def test_every_rung_of_the_ladder_is_worth_the_venue_minimum(strategy, levels):
    """gridengine-6 (DGRID-/GRID-MINNOTIONAL-CAP-LOST): the client grows a rung under
    the venue minimum up to it, so rungs x minimum must stay within the approved size,
    and a fresh map of the same settings must give the same ladder every cycle.
    The real two-cycle run: tests/strategy/test_grid_level_cap.py."""
    from src.nadobro.strategy import engine_runtime as er

    def cycle():
        settings = {"notional_usd": 100.0, "levels": levels, "mm_leverage_override": 3.0}
        cfg = er.map_strategy_config(strategy, settings, Decimal(100), product="BTC", leverage=3)
        er._cap_grid_levels(strategy, cfg, Decimal(100), Decimal(100))
        return cfg, er.map_risk_limits(settings, strategy, leverage=3)

    (cfg, limits), again = cycle(), cycle()
    rungs = int(cfg["max_open_orders"])
    assert rungs == cfg["levels_count"] == min(levels, 3)
    assert rungs * 100 <= cfg["total_amount_quote"]
    assert er._live_config_signature(cfg, limits) == er._live_config_signature(*again)


def _reverse_grid_rig():
    from src.nadobro.engine.controllers.reverse_grid import ReverseGridController
    from tests.engine._mock_nado import MockNadoAdapter

    adapter = MockNadoAdapter(mid=MID, lot=Decimal("0.0001"), venue_held={PRODUCT: Decimal(0)})
    return adapter, ReverseGridController(
        user_id=1, orchestrator=object(), adapter=adapter, inventory=None,
        configs={"trading_pair": PRODUCT, "levels": 2, "step_pct": Decimal("0.01"),
                 "order_amount_quote": Decimal(100), "revgrid_chop_stand_down": False})


def test_the_reverse_grid_never_stacks_a_ladder_over_one_it_could_not_cancel():
    """gridengine-7, sameproductcontention-3: a rung whose cancel failed was forgotten and
    a second ladder armed over it, so a breakout filled twice the size the user set.
    Behaviour: tests/engine/test_reverse_grid_lost_cancels.py."""
    import asyncio

    async def run():
        adapter, ctrl = _reverse_grid_rig()
        await ctrl.on_tick()
        first = set(adapter._triggers)
        adapter.fail_on, adapter.fail_remaining = {"cancel_trigger_order"}, 10 ** 6
        adapter.set_mid(MID * Decimal("1.03"))
        await ctrl.on_tick()
        assert set(adapter._triggers) == first
        assert first <= set(ctrl.grid_metrics()["grid_trigger_digests"])

    asyncio.run(run())


def test_the_reverse_grid_never_stops_out_a_position_it_did_not_open():
    """sameproductcontention-2: a position opened by hand mid-run got the run's tight
    reduce-only stop. Behaviour: tests/engine/test_reverse_grid_foreign_fills.py."""
    import asyncio

    async def run():
        adapter, ctrl = _reverse_grid_rig()
        await ctrl.on_tick()
        adapter.venue_held[PRODUCT] = Decimal(50)
        for _ in range(3):
            await ctrl.on_tick()
        assert not [t for t in adapter._triggers.values() if t.get("kind") == "reduce"]
        assert ctrl.gate_reason == "venue_foreign_position"

    asyncio.run(run())


@pytest.mark.parametrize("manual", ["-50", "50"])
def test_dgrid_never_closes_a_position_it_did_not_open(manual):
    """sameproductcontention-4: at a phase change D-Grid market-closed whatever the venue
    held beyond its baseline, the user's own mid-run trade included.
    Behaviour: tests/engine/test_dgrid_phase_handoff.py."""
    import asyncio

    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    async def run():
        adapter = MockNadoAdapter(mid=MID, venue_held={PRODUCT: Decimal(0)})
        ctrl = DynamicGridController(
            user_id=1, orchestrator=ExecutorOrchestrator(), adapter=adapter,
            inventory=InventoryRepository(),
            configs={"trading_pair": PRODUCT, "total_amount_quote": "100", "levels_count": 2,
                     "dgrid_trend_follow": 1, "trend_uses_trigger": True})
        assert await ctrl._capture_venue_baseline()
        adapter.venue_held[PRODUCT] = Decimal(manual)
        for phase in ("rgrid", "grid"):
            assert await ctrl._spawn_phase(phase, MID) is False
        assert adapter.placed == [] and adapter.venue_held[PRODUCT] == Decimal(manual)
        assert ctrl.gate_reason == "venue_foreign_position"

    asyncio.run(run())


def test_the_orphan_sweep_reads_the_venues_real_rows():
    """Handover (d), VENUE-STOP-ORPHAN: a trigger row nests its digest and never says it
    is reduce-only, so a sweep keyed on either cancelled nothing. The tag written when the
    stop is placed says it is ours. Behaviour: tests/services/test_venue_stop.py."""
    import asyncio
    from unittest import mock

    from src.nadobro.core import async_utils
    from src.nadobro.strategy import venue_stop

    row = {"status": "waiting_price", "order": {
        "product_id": 2, "digest": "0xLEFT", "trigger": {
            "price_trigger": {"price_requirement": {"mid_price_below": "1"}}}}}
    manual = {**row, "order": {**row["order"], "digest": "0xmanual"}}
    client = mock.AsyncMock(network="mainnet")
    client.get_trigger_orders.return_value = [row, manual]
    client.cancel_trigger_orders.return_value = {"success": True}

    async def inline(fn, *args, **kw):
        return fn(*args, **kw)

    with mock.patch.dict("os.environ", {"NADO_VENUE_STOP_ENABLED": "1"}), \
         mock.patch.object(async_utils, "run_blocking_db", inline), \
         mock.patch.object(venue_stop, "_load_rail_stops", lambda _net, ds: {"0xleft"} & set(ds)):
        assert asyncio.run(venue_stop.reconcile_venue_stops(client, 2)) == 1
    client.cancel_trigger_orders.assert_awaited_once_with(product_id=2, digests=["0xleft"])


def test_grid_min_spread_raises_the_step_like_dgrids_does():
    """config-grid-spread-band-dead: Grid's Min Spread button moved nothing, the ladder
    ran at the fee floor. The overlay may not go under it either. A spread above the
    saved Max is the user's own number and is never cut."""
    from src.nadobro.quant.vol_fee_estimator import MIXED_ROUND_TRIP_RATE
    from src.nadobro.strategy.overlay_actuator import apply_overrides_to_configs

    base = {"notional_usd": 100, "leverage": 5, "levels": 4, "fill_anchored": 0}
    cfg = map_strategy_config("grid", {**base, "spread_bp": 5.0, "min_spread_bp": 10.0}, MID, product=PRODUCT)
    assert cfg["step_pct"] == cfg["min_spread_between_orders"] == cfg["step_floor_pct"] == Decimal("0.001")
    apply_overrides_to_configs("grid", cfg, {"spread_factor": 0.75})
    assert Decimal(str(cfg["min_spread_between_orders"])) >= Decimal("0.001")
    # The shipped default (2bp) is under the fee floor: nobody else's step moves.
    default = map_strategy_config("grid", {**base, "spread_bp": 5.0, "min_spread_bp": 2.0}, MID, product=PRODUCT)
    assert default["step_pct"] == MIXED_ROUND_TRIP_RATE
    wide = map_strategy_config("grid", {**base, "spread_bp": 50.0, "max_spread_bp": 10.0}, MID, product=PRODUCT)
    assert wide["step_pct"] == Decimal("0.005")


def test_no_trend_phase_where_the_exchange_takes_no_triggers(monkeypatch):
    """Handover (a): the trend phase is a trigger ladder with a trigger stop. On an
    isolated-margin-only market all of it is refused, so D-Grid sat in a phase that could
    neither open nor protect anything. Starts: tests/strategy/test_isolated_only_triggers.py."""
    monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
    settings = {"notional_usd": 100.0, "levels": 4, "dgrid_trend_follow": 1}
    follow = lambda **kw: map_strategy_config(  # noqa: E731
        "dgrid", {**settings, **kw}, MID, product=PRODUCT)["dgrid_trend_follow"]
    assert follow(triggers_refused=True) is False
    assert follow(triggers_refused=False) is True and follow() is True


def test_a_grid_stop_out_ends_when_its_position_is_already_gone():
    """gridengine-2/-4/-5 (review): a position closed by hand left the stop asking for a
    reduce-only close for ever, and the next position the user opened was sold by it.
    Behaviour: tests/engine/controllers/test_grid_closed_outside.py."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterError
    from src.nadobro.engine.executors import grid_executor as ge
    from src.nadobro.engine.types import TradeType
    from tests.engine._mock_nado import MockNadoAdapter

    class Adapter(MockNadoAdapter):
        held, closes = Decimal(0), 0

        async def held_base(self, _pair):
            return self.held

        async def place_order(self, pair, side, *a, **k):
            if side is TradeType.SELL:
                self.closes += 1
                if self.held <= 0:
                    raise AdapterError("reduce only")
            return await super().place_order(pair, side, *a, **k)

    async def run():
        adapter = Adapter(mid=MID, auto_fill_market=False)
        ex = ge.GridExecutor(
            ge.GridExecutorConfig(PRODUCT, TradeType.BUY, Decimal(95), Decimal(99), Decimal(0),
                                  Decimal(400), Decimal("0.01"), max_open_orders=4),
            user_id=1, controller_id="G", adapter=adapter)
        ex.BASE_BACKOFF = 0.0
        await ex.on_create()
        adapter.fill_order(ex.levels[-1].open_order_id)
        await ex.on_tick()                                  # the venue is flat: refused
        ex.config.limit_price = MID
        for _ in range(4):
            if getattr(ex, "_missing", None) is not None:   # the two reads are seconds apart
                ex._missing = (ex._missing[0] - 60, ex._missing[1])
            try:
                await ex.on_tick()
            except ge.ExecutorFailed:
                pass
        assert ex.is_terminated and ex._net_base() == 0
        sent, adapter.held = adapter.closes, Decimal(50)    # the user's next position
        await ex.on_tick()
        assert adapter.closes == sent

    asyncio.run(run())


@pytest.mark.parametrize("when", ["opened_after_a_flat_rebuild", "close_reply_lost"])
def test_the_reverse_grid_never_closes_the_users_part(when):
    """sameproductcontention-2 (review): a controller rebuilt while flat adopted the next
    position the user opened, and a close whose reply was lost was sent a second time,
    out of the user's position. Behaviour: tests/engine/test_reverse_grid_foreign_fills.py."""
    import asyncio

    from src.nadobro.engine.adapter.base import AdapterOutcomeUnknown
    from tests.engine.test_reverse_grid_controller import PAIR, _adapter, _controller

    async def run():
        a = _adapter()
        if when == "opened_after_a_flat_rebuild":
            c = _controller(a, venue_baseline=Decimal(0))
            await c.on_tick()
        else:
            c = _controller(a)
            await c.on_tick()
            a.set_mid(Decimal("101.5"))
            a.cross_triggers(Decimal("101.5"))
            await c.on_tick()
        a.venue_held[PAIR] += Decimal(50)
        for _ in range(2):
            await c.on_tick()
        real = a.place_order

        async def lost(*args, **kw):
            raise AdapterOutcomeUnknown("timeout", order=await real(*args, **kw))
        a.place_order = lost
        for _ in range(4):
            if await c.flatten_now(Decimal("101.5")):
                break
        assert a.venue_held[PAIR] == 50 and c._pos_base == 0

    asyncio.run(run())


def test_a_retried_stop_never_cancels_the_stop_of_an_open_position():
    """Handover (d), review: the rail's stop is tagged as the session's, so the retry of a
    stop whose close had failed cancelled the position's last protection. Behaviour:
    tests/strategy/test_stop_cancels_venue_stop.py, tests/strategy/test_venue_triggers.py."""
    import asyncio
    from unittest import mock

    from src.nadobro.core import async_utils
    from src.nadobro.strategy import venue_stop, venue_triggers

    pytest.importorskip("psycopg2")
    client = mock.AsyncMock(network="mainnet")
    client.get_trigger_orders.return_value = [
        {"status": "waiting_price", "order": {"digest": d}} for d in ("0xrung", "0xstop")]
    client.cancel_trigger_orders.return_value = {"success": True}

    async def inline(fn, *args, **kw):
        return fn(*args, **kw)

    with mock.patch.object(async_utils, "run_blocking_db", inline), \
         mock.patch("src.nadobro.config.get_product_id", lambda *_a, **_k: 2), \
         mock.patch("src.nadobro.models.database.get_bot_linked_digests", lambda _n, ds, **_k: set(ds)), \
         mock.patch.object(venue_stop, "_load_rail_stops", lambda _n, ds: {"0xstop"} & set(ds)):
        asyncio.run(venue_triggers.cancel_session_trigger_orders_for_state(
            client, "mainnet", {"strategy": "grid", "product": "BTC"}, keep_protective=True))
    client.cancel_trigger_orders.assert_awaited_once_with(product_id=2, digests=["0xrung"])


@pytest.mark.parametrize("recorded,left", [("2", "0"), ("1", "2")])
def test_a_rebuilt_dgrid_closes_its_own_late_fill_and_nothing_else(recorded, left):
    """sameproductcontention-4, review: a fill between the last save and the rebuild was
    held as somebody else's position, with no exit.
    Behaviour: tests/strategy/test_dgrid_rebuild_own_size.py."""
    import asyncio

    from src.nadobro.engine.controllers.dynamic_grid import DynamicGridController
    from src.nadobro.engine.inventory import InventoryRepository
    from src.nadobro.engine.orchestrator import ExecutorOrchestrator
    from tests.engine._mock_nado import MockNadoAdapter

    async def net_of_session(_pair):
        return Decimal(recorded)

    async def run():
        adapter = MockNadoAdapter(mid=MID, venue_held={PRODUCT: Decimal(2)})
        ctrl = DynamicGridController(
            user_id=1, orchestrator=ExecutorOrchestrator(), adapter=adapter,
            inventory=InventoryRepository(),
            configs={"trading_pair": PRODUCT, "total_amount_quote": "100", "levels_count": 2,
                     "venue_baseline": "0", "venue_own_base": "0",
                     "session_fill_provider": net_of_session})
        await ctrl._ensure_venue_flat_for_trend(MID)
        assert adapter.venue_held[PRODUCT] == Decimal(left)

    asyncio.run(run())


class _SharedLadder:
    """A filled Grid ladder whose account also holds ``user`` base of the user's own."""

    def __init__(self, monkeypatch, user):
        from src.nadobro.engine import order_lifecycle
        from src.nadobro.engine.adapter import nado
        from tests.engine.controllers.test_grid_close_leg import Rig

        self.now, self.user = [1_800_000_000.0], Decimal(user)
        monkeypatch.setattr(nado.time, "time", lambda: self.now[0])
        monkeypatch.setattr(nado, "_OPEN_ORDERS_SNAP_TTL_S", 0.0)
        order_lifecycle.clear()
        self.rig = Rig(self.now)

    async def fill(self):
        await self.rig.start()
        self.rig.v.move(98.9)
        await self.rig.tick(2)
        self.run = self.rig.v.pos
        assert self.run > 0
        self.rig.v.pos += self.user

        async def own_part(read_held):
            held = await read_held()
            return held - self.user, held

        self.rig.a.own_part = own_part


def test_a_stop_beside_the_users_position_knows_what_its_close_filled(monkeypatch):
    """ownership-P1: one stop pass never learned what its crossing close filled, so the
    close that follows a stop sold the run's size again, out of the user's position.
    Behaviour: tests/strategy/test_run_beside_user_position.py."""
    import asyncio

    from src.nadobro.strategy.engine_runtime import EngineRuntime

    async def run():
        m = _SharedLadder(monkeypatch, 50)
        await m.fill()
        runtime, key = EngineRuntime(), (1, "mainnet", "grid")
        runtime._controllers[key], runtime._orchestrators[key] = m.rig.c, m.rig.orch
        await runtime.stop(*key)
        assert m.rig.v.pos == 50 and m.rig.net == 0
        assert not runtime.close_unsettled(*key)

    asyncio.run(run())


def test_a_ladder_is_not_written_off_for_the_users_opposite_position(monkeypatch):
    """ownership-P2: the account's net was read as "our position is gone"; the ladder was
    written off and bought again, up to three times the configured size."""
    import asyncio

    async def run():
        m = _SharedLadder(monkeypatch, -500)
        await m.fill()
        for _ in range(6):
            for digest in [d for d, o in m.rig.v.orders.items() if o["ro"]]:
                m.rig.v.orders.pop(digest)          # the venue drops what has nothing to reduce
            await m.rig.tick()
        assert m.rig.net == m.run and m.rig.v.pos == m.run - 500

    asyncio.run(run())


def test_a_stop_out_never_closes_more_than_the_runs_own_part(monkeypatch):
    """ownership-P9: the run's position was closed by hand and the user opened a new one of
    the same size. The stop sold that one."""
    import asyncio

    async def run():
        m = _SharedLadder(monkeypatch, 0)
        await m.fill()
        m.user = m.run                      # the same account size, all of it the user's now
        ladder = m.rig.orch.list(m.rig.c.id)[0]
        m.rig.v.orders.clear()
        for _ in range(3):
            await m.rig.orch.stop(ladder.id)
            m.now[0] += 30
        assert m.rig.v.pos == m.run and ladder.is_terminated

    asyncio.run(run())


def test_a_phase_flip_does_not_sell_the_users_position():
    """ownership-P6: D-Grid kept the ladder's size from before its stop-out, so up to that
    much of the user's position passed for a leftover of its own and was sold."""
    import asyncio

    from src.nadobro.engine.types import OrderType
    from tests.engine.test_dgrid_phase_handoff import PAIR, _rig

    async def run():
        adapter, orch, ctrl, phase = await _rig()
        adapter.fill_marketable_limits = True
        await orch.tick_controller(ctrl.id)
        adapter.fill_order(adapter.placed[0].id)
        await orch.tick_controller(ctrl.id)
        user = Decimal("0.3")
        adapter.venue_held[PAIR] += user

        async def own_part(read_held):
            held = await read_held()
            return held - user, held

        adapter.own_part = own_part
        phase["want"] = "rgrid"
        for _ in range(3):
            await orch.tick_controller(ctrl.id)
        assert adapter.venue_held[PAIR] == user
        assert not [o for o in adapter.placed if o.order_type is OrderType.MARKET]

    asyncio.run(run())


def _stop_beside_run(monkeypatch, *, run, user, stop_size):
    """An armed long stop while a run and the user hold these on one netted account."""
    from datetime import datetime, timezone

    from src.nadobro.trading import live_session as ls
    from src.nadobro.trading import trade_service as ts

    net = run + user
    sl, closes, saved = _armed_stop(monkeypatch, live=max(net, 0.0), size=stop_size)
    fill = {"order_digest": "0xuser", "source": "manual", "side": "long", "base": user, "price": 60_000.0,
            "synced": True, "at": datetime(2025, 12, 31, tzinfo=timezone.utc)}
    p = monkeypatch.setattr
    p(ls, "run_on_market", lambda *_a: {"id": 5, "product_id": 2, "started_at": "x"}, raising=False)
    p(ls, "_load_foreign_fills", lambda *_a: [fill] if user else [])
    p(ls, "_load_own_base", lambda *_a: run)
    p(ts, "open_sizes", lambda *_a: (max(net, 0.0), max(-net, 0.0)), raising=False)
    notices = sl.process_stop_losses({"mainnet": {"BTC": {"mid": 58_900.0}}}.get)
    return closes, saved, notices


@pytest.mark.parametrize("user,sold", [(0.1, 0.0), (0.15, 0.05)])
def test_a_stop_is_not_dropped_while_an_opposite_run_hides_the_position(monkeypatch, user, sold):
    """ownership-P7: the size came from the account's net, so a run short as much as the
    user was long removed the user's stop, or closed a third of it and removed it.
    Behaviour: tests/services/test_stop_loss_rules.py."""
    pytest.importorskip("psycopg2")
    closes, saved, notices = _stop_beside_run(monkeypatch, run=-0.1, user=user, stop_size=user)
    assert [round(c["size"], 9) for c in closes] == ([sold] if sold else [])
    assert '"active": true' in saved[-1] and "stays armed" in notices[0]["text"]


@pytest.mark.parametrize("user", [0.0, 0.04, 0.1])
def test_a_stop_never_sells_more_than_the_users_part_beside_a_run(monkeypatch, user):
    """ownership-P8: the user closed their part by hand, the stop stayed armed because the
    account was not flat, and then sold the run's position.
    Behaviour: tests/services/test_stop_loss_rules.py."""
    pytest.importorskip("psycopg2")
    closes, _saved, _notices = _stop_beside_run(monkeypatch, run=0.1, user=user, stop_size=0.1)
    assert [round(c["size"], 9) for c in closes] == ([user] if user else [])
    assert all(c["never_grow"] for c in closes)


@pytest.mark.parametrize("strategy", ["grid", "mid", "rgrid", "dgrid"])
def test_a_maker_run_has_no_take_profit_until_the_user_sets_one(strategy):
    """MM-TP-NOBODY-CHOSE: a default take profit ended runs of users who never asked for one,
    and Dynamic Grid sold in parts even with it off.
    Behaviour: tests/engine/controllers/test_dgrid_tier_settles.py."""
    from src.nadobro.strategy.strategy_registry import (
        RUNTIME_STRATEGY_DEFAULTS, SETTINGS_STRATEGY_DEFAULTS, effective_sl_tp_pct,
    )

    for defaults in (SETTINGS_STRATEGY_DEFAULTS, RUNTIME_STRATEGY_DEFAULTS):
        assert effective_sl_tp_pct(strategy, defaults[strategy])[1] == 0
    for settings in (SETTINGS_STRATEGY_DEFAULTS[strategy], {"notional_usd": 100.0}):
        cfg = map_strategy_config(strategy, dict(settings), MID, product=PRODUCT)
        assert float(cfg.get("tp_pct") or 0) == 0


@pytest.mark.parametrize("strategy", ["grid", "mid", "rgrid", "dgrid"])
def test_the_time_limit_ends_a_run_in_every_mode(monkeypatch, strategy):
    """MM-TIME-LIMIT-ONLY-A-MESSAGE: Grid and Reverse Grid only sent a message and ran on.
    Behaviour: tests/strategy/test_rail_product_scope.py."""
    pytest.importorskip("psycopg2")
    import asyncio
    from datetime import datetime, timedelta, timezone

    from src.nadobro.strategy import bot_runtime

    stops = []

    async def _stop(*_a, reason, **_kw):
        stops.append(reason)

    state = {"mm_run_duration_minutes": 30,
             "started_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(bot_runtime, "_stop_session", _stop)
    done = asyncio.run(bot_runtime._evaluate_mm_duration_rail(
        1, "mainnet", state, strategy, PRODUCT, client=None))
    assert done == (True, None) and stops == ["duration_reached"]


def test_an_order_from_the_nado_site_is_never_the_runs_to_close(monkeypatch):
    """ownership-P11: the user opened 0.5 on the Nado site beside a run of 0.08. The bot had
    no tag for that order, booked it to the run, stopped the run on the user's loss and
    closed all of it. Behaviour: tests/strategy/test_site_orders.py."""
    from src.nadobro.quant import user_analytics
    from src.nadobro.trading import live_session as ls
    from src.nadobro.venue import nado_sync as ns

    def outside(appendix):
        return ns._placed_outside({"order": {"appendix": appendix}}, "mainnet")

    monkeypatch.setattr(user_analytics, "our_builder_id", lambda *_a: 77)
    ours, trigger = 77 << 48, 1 << 12
    assert outside("1") and outside(str(5 << 48 | 1)) and outside(str(5 << 48 | trigger | 1))
    # A price trigger without one can be a rung of an older version; without flags nothing is known.
    assert not any(outside(a) for a in (str(ours | 1), str(trigger | 1), None, "", "x"))
    monkeypatch.setattr(user_analytics, "our_builder_id", lambda *_a: None)
    assert not outside("1")

    # Whatever the venue shows, a stop closes no more than what the run's orders filled.
    for net in (0.58, 0.5, 0.08, 0.05, 0.0, -0.42):
        part = ls.proven_part(net, (0.0, 0.0, 0.08))
        assert abs(part) <= 0.08 and part >= 0
    assert ls.proven_part(0.58, (0.5, 60000.0, 0.08)) == pytest.approx(0.08)

