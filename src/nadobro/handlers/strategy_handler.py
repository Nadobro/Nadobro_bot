"""Strategy-domain callback handlers (extracted from callbacks.py, 2026-06).

Owns the strategy menu, per-strategy config sections, previews, and the
start/stop flow dispatched from ``strategy:*`` callback data. Shared UI
utilities (``_edit_loc``, ``_get_user_settings``) and cross-domain
navigation (``_handle_nav``) remain in ``callbacks.py``; this module may
import from callbacks at module level because callbacks only imports this
module lazily (inside its ``_handle_strategy`` shim), so there is no cycle.
"""
from __future__ import annotations

import logging

from src.nadobro.config import get_dn_pair, get_dn_products, get_perp_products, get_product_id, get_product_max_leverage, get_spot_product_id, list_volume_spot_product_names, normalize_volume_spot_symbol
from src.nadobro.handlers.commands import build_status_dashboard_parts
from src.nadobro.handlers.formatters import escape_md, fmt_price
from src.nadobro.utils.visual import money
from src.nadobro.handlers.keyboards import back_kb, dn_funding_rates_kb, strategy_action_kb, strategy_product_picker_kb
from src.nadobro.core.async_utils import run_blocking
from src.nadobro.core.cadence import effective_interval_seconds
from src.nadobro.handlers.network_guard import (
    active_network,
    bind_cb,
    refuse_query,
    same_network,
    unbind_cb,
)
from src.nadobro.strategy.bot_runtime import stop_user_bot, get_user_bot_status
from src.nadobro.users.onboarding_service import is_new_onboarding_complete
from src.nadobro.core.perf import timed_metric
from src.nadobro.users.settings_service import (
    get_strategy_settings,
    get_user_settings,
    update_user_settings,
)
from src.nadobro.strategy.strategy_pending_input import persist_strategy_pending_input
from src.nadobro.strategy.strategy_registry import SL_LIMITS, TP_LIMITS, sl_tp_field
from src.nadobro.users.user_service import get_user_readonly_client, get_user_wallet_info, get_user, ensure_active_wallet_ready
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
import time

from src.nadobro.handlers.callbacks import (  # noqa: E402
    _edit_loc,
    _get_user_settings,
    _handle_nav,
)

logger = logging.getLogger(__name__)


# Turbo Volume preset: one tap writes the leverage and inventory allowance plus fast
# cadence and tight/touch quoting. Written per strategy; the user can still tune any
# field after.
#
# Turbo deploys at per-asset PAIR MAX (product-owner directive 2026-08).


def _turbo_preset_settings(strategy_id: str, product_max_leverage: float) -> dict:
    """Settings the Turbo Volume preset writes for ``strategy_id``. Pure (unit-tested).

    Leverage = per-asset PAIR MAX. Only ``mid`` gets touch quoting, the auto inventory
    cap (0 = deployed) and a 100% net-exposure allowance (one full-size fill). grid gets
    the validated VOLUME levers (a deeper ladder + aggressive recenter). No strategy gets
    a stop loss or a take profit: those are the user's own numbers (owner rule
    2026-12-24), and the start check refuses a stop the leverage makes unsafe.
    """
    lev = max(1.0, float(product_max_leverage or 1.0))
    base = {
        "mm_leverage_override": int(lev),
        "interval_seconds": 5,
        "mm_preset": "turbo",
    }
    sid = str(strategy_id or "").lower()
    if sid == "mid":
        base.update({
            "spread_bp": 2.0,
            "mm_quote_mode": "touch",
            "inventory_soft_limit_usd": 0.0,   # 0 = auto (deployed size)
            "max_net_exposure_pct": 100.0,     # allow one full-size fill
        })
    elif sid == "grid":
        base.update({
            "spread_bp": 3.0,
            # VOLUME ENGINE (2026-08-24, validated on real Aug BTC+ETH). The old
            # Turbo grid barely raised volume: it left ``levels`` at the sparse
            # default (2) and the recenter at the band-width auto-follow, which for
            # a deep ladder waits ``step x (levels-1)`` (~70bp at 8 levels) before
            # re-quoting, so the grid goes stale and stops harvesting. A DEEPER
            # ladder plus an AGGRESSIVE recenter (0.15% of price) tracks price and
            # harvested ~3x more fills at LOWER drawdown on both pairs, still net
            # profitable. The recenter is the load-bearing lever — without it more
            # levels only widen the stale band and cut fills.
            "levels": 8,
            "grid_reset_threshold_pct": 0.15,
        })
    elif sid == "rgrid":
        # The trigger Reverse Grid floors its rung spacing at REVGRID_STEP_FLOOR
        # (15bp — the real-tape viable zone); writing 3bp here showed a spread the
        # engine silently replaced. Write the value that actually runs.
        base.update({
            "spread_bp": 15.0, "rgrid_spread_bp": 15.0,
        })
    elif sid == "dgrid":
        base.update({
            "spread_bp": 3.0, "dgrid_spread_bp": 3.0,
        })
    return base


_TINY_PRESET_KEYS = frozenset({
    "mm_leverage_override",
    "min_order_notional_usd",
    "mm_collateral_safety_factor",
})


def _replace_mm_preset(
    cfg: dict, strategy_id: str, preset_name: str, values: dict | None = None
) -> None:
    """Replace one MM preset atomically, removing the prior preset's keys.

    Presets share a settings dict and are user-switchable. Leaving the previous
    preset's owned keys behind creates hybrid modes (for example Tiny leverage
    with Turbo touch quotes and TP disabled), so transitions must be explicit.
    Unrelated/manual settings remain untouched.

    Presets also overwrite values the user owns (leverage, stop, spread, levels,
    cadence). ``mm_preset_undo`` remembers what was written and what was there
    before, so leaving a preset keeps a value the user changed since and puts the
    rest back (ui-turbo-exit-resets-user-sl). A preset saved before that record
    existed falls back to the defaults, as it always did. "standard" is only that:
    no preset. It never removes a leverage the user chose.
    """
    current = str(cfg.get("mm_preset") or "").lower()
    undo = cfg.pop("mm_preset_undo", None)
    undo = undo if isinstance(undo, dict) else {}
    wrote, before = undo.get("wrote") or {}, undo.get("before") or {}
    # A Tiny saved before the ``mm_preset`` marker is known by the keys only it writes.
    if current == "turbo":
        # A Turbo saved before 2026-12-24 also set the stop, and Mid's take profit.
        exits = {"mid": {"sl_pct", "tp_pct"}, "grid": {"sl_pct"}}.get(strategy_id, {"rgrid_stop_loss_pct"})
        owned = set(_turbo_preset_settings(strategy_id, 1.0)) | (set(wrote) if undo else exits)
        owned.discard("mm_preset")
    elif current == "tiny" or (not current and cfg.keys() & (_TINY_PRESET_KEYS - {"mm_leverage_override"})):
        owned = set(_TINY_PRESET_KEYS)
    else:
        owned = set()
    for key in owned:
        if key in wrote and cfg.get(key) != wrote[key]:
            continue
        cfg.pop(key, None)
        if key in before:
            cfg[key] = before[key]

    if preset_name != "standard":
        new = {k: v for k, v in (values or {}).items() if k != "mm_preset"}
        cfg["mm_preset_undo"] = {"wrote": new, "before": {k: cfg[k] for k in new if k in cfg}}
        cfg.update(new)
    cfg["mm_preset"] = preset_name


def _loc_fmt(template: str, **values: object) -> str:
    """A MarkdownV2 template in the user's language, its values escaped."""
    from src.nadobro.i18n import localize_text

    return localize_text(template).format(**{k: escape_md(str(v)) for k, v in values.items()})


def _zero_turns_it_off(strategy_id: str, field: str, value: float) -> bool:
    """The TP and SL of Mid and Delta Neutral, and Volume's TP, take exactly 0 as "off", below
    their normal minimum. Shared by the tapped and the typed path
    (config-mid-typed-zero-sltp-rejected). A Mid run whose leverage makes a missing stop
    unsafe is still refused by the start guard."""
    return value == 0 and (strategy_id in ("mid", "dn") and field in ("tp_pct", "sl_pct")
                           or (strategy_id, field) == ("vol", "tp_pct"))


def _align_session_size(strategies: dict, strategy_id: str, field: str) -> None:
    """Keep the margin and the cycle size one number for the maker family.

    The engine deploys on ``cycle_notional_usd`` while the stop, the take profit
    and the start check measure against ``notional_usd``. A Cycle button moved
    only the first, so a $250 cycle kept the $3.75 stop of a $75 margin
    (config-cycle-size-sl-basis). Shared by the tapped and the typed path.
    """
    from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES
    from src.nadobro.users.settings_service import sync_cycle_notional_with_margin

    cfg = strategies.get(strategy_id)
    if field == "cycle_notional_usd" and strategy_id in MARKET_MAKING_STRATEGIES and isinstance(cfg, dict):
        cfg["notional_usd"] = cfg["cycle_notional_usd"]
    if field in ("notional_usd", "cycle_notional_usd"):
        sync_cycle_notional_with_margin(strategies, strategy_id)


def _size_mismatch_note(conf: dict) -> str:
    """Said only for settings saved with two different sizes (the old Cycle button)."""
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    cycle, margin = _effective_margin_usd(conf), session_margin_usd(conf)
    if margin <= 0 or abs(cycle - margin) < 0.005:
        return ""
    return _loc_fmt(
        "⚠️ Cycle size *{cycle}* opens up to *{position}*, but the stop, take profit and start "
        "check use your *{margin}* margin\\. Set the margin again to make them match\\.",
        cycle=f"${cycle:,.0f}", position=f"${cycle * _mm_effective_leverage(conf):,.0f}",
        margin=f"${margin:,.0f}",
    ) + "\n"


def _stop_money_line(strategy_id: str, conf: dict) -> str:
    """The session stop in dollars, on the margin the rail measures."""
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, session_margin_usd

    sl, margin = effective_sl_tp_pct(strategy_id, conf)[0], session_margin_usd(conf)
    if sl <= 0 or margin <= 0:
        return _size_mismatch_note(conf)
    return _loc_fmt(
        "Stops at a net loss of *{loss}* \\({pct} of {margin} margin\\)",
        loss=f"${margin * sl / 100.0:,.2f}", pct=f"{sl:.2f}%", margin=f"${margin:,.0f}",
    ) + "\n" + _size_mismatch_note(conf)


def dn_limits_line(conf: dict) -> str:
    """Delta Neutral's stop loss and take profit, in percent and in dollars of its Size."""
    from src.nadobro.i18n import localize_text
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, session_margin_usd

    size = session_margin_usd(conf, "dn")
    sl, tp = effective_sl_tp_pct("dn", conf)
    return _loc_fmt(
        "Stop loss: *{sl}* · Take profit: *{tp}*",
        sl=f"{sl:g}% (-${size * sl / 100.0:,.2f})" if sl > 0 else localize_text("off"),
        tp=f"{tp:g}% (+${size * tp / 100.0:,.2f})" if tp > 0 else localize_text("off"),
    )


def _turbo_exits_note(strategy_id: str, conf: dict) -> str:
    """Turbo leaves the user's stop loss and take profit alone. Say what they are."""
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct, session_margin_usd

    margin = session_margin_usd(conf)
    sl, tp = (f"{p:g}% (${margin * p / 100.0:,.2f})" if p > 0 else "off" for p in effective_sl_tp_pct(strategy_id, conf))
    return "\n" + _loc_fmt("Your exits stay as they are: stop loss *{sl}*, take profit *{tp}*\\.", sl=sl, tp=tp)


def _running_step_bp(strategy_id: str, conf: dict) -> float:
    """The distance between ladder levels the run will use, in bp (0 = unknown).

    Read back from the engine's own mapping, so the fee floor, the user's own
    D-Grid minimum and the fill-anchored mode (which quotes the raw spread) can
    never be described differently here (config-grid-spread-floor-undisclosed).
    """
    from decimal import Decimal

    try:
        from src.nadobro.strategy.engine_runtime import map_strategy_config

        cfg = map_strategy_config(
            strategy_id, dict(conf), Decimal(100), product=str(conf.get("product") or "BTC"))
        step = float(cfg.get("ladder_step_bp") or float(cfg.get("step_pct") or 0.0) * 10000.0)
        if cfg.get("controller_override") == "fill_anchored":
            # Its rungs keep the user's step, but no quote comes nearer the anchor than this.
            step = max(step, float(cfg.get("spread_floor_half_pct") or 0.0) * 10000.0)
        return step
    except Exception:  # noqa: BLE001  # policy: degrade-ok(display only: show the setting itself)
        logger.warning("effective step unavailable for the %s card", strategy_id, exc_info=True)
        return 0.0


def _ladder_spread_text(strategy_id: str, conf: dict) -> str:
    """A ladder's spread as set and, when the engine raises it, the step that runs."""
    key = {"dgrid": "dgrid_spread_bp", "rgrid": "rgrid_spread_bp"}.get(strategy_id, "spread_bp")
    raw, step = float(conf.get(key, conf.get("spread_bp", 5.0)) or 0.0), _running_step_bp(strategy_id, conf)
    if step <= raw + 0.05:
        return f"{raw:.1f} bp"
    from src.nadobro.i18n import localize_text

    # Plain text: every caller escapes it.
    return localize_text("{spread} bp (runs at {step} bp, the minimum step)").format(
        spread=f"{raw:.1f}", step=f"{step:.1f}")


def _interval_text(strategy_id: str, seconds: int) -> str:
    """The cycle interval as set and, when the scheduler runs it faster, its real pace."""
    from src.nadobro.core.cadence import effective_interval_seconds
    from src.nadobro.i18n import localize_text

    pace = effective_interval_seconds(strategy_id, seconds)
    if abs(pace - seconds) < 0.5:
        return f"{seconds}s"
    # Plain text: every caller escapes it.
    return localize_text("{interval} (runs every {pace})").format(interval=f"{seconds}s", pace=f"{pace:g}s")


def _pause_line(conf: dict) -> str:
    """The Grid / D-Grid fast-move pause (bot_runtime._twap_should_pause)."""
    move_bp = float(conf.get("twap_pause_move_bp") or 0.0)
    if move_bp <= 0:
        return _loc_fmt("Fast\\-move pause: *off*") + "\n"
    return _loc_fmt("Fast\\-move pause: *{move}* in one cycle", move=f"{move_bp / 100.0:.2f}%") + "\n"


def _preset_values_line(strategy_id: str, conf: dict) -> str:
    """The stop, target, levels and spread that are in force after a preset change."""
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct

    sl, tp = effective_sl_tp_pct(strategy_id, conf)
    if strategy_id in ("grid", "dgrid"):
        spread = _ladder_spread_text(strategy_id, conf)
    else:
        spread = f"{float(conf.get('rgrid_spread_bp' if strategy_id == 'rgrid' else 'spread_bp') or 0.0):.1f} bp"
    return _loc_fmt(
        "Now in force: stop *{sl}* and take profit *{tp}* of margin, levels *{levels}*, "
        "spread *{spread}*\\.",
        sl=f"{sl:.2f}%", tp=f"{tp:.2f}%", levels=int(float(conf.get("levels") or 0)),
        spread=spread,
    )


def _strategy_available_products(strategy_id: str, network: str, vol_market: str | None = None) -> tuple[str, ...]:
    sid = str(strategy_id or "").lower().strip()
    if sid == "dn":
        return tuple(get_dn_products(network=network) or ("BTC", "ETH"))
    if sid == "vol" and str(vol_market or "perp").strip().lower() == "spot":
        names = list_volume_spot_product_names(network=network)
        return tuple(names) if names else tuple()
    return tuple(get_perp_products(network=network) or ("BTC", "ETH", "SOL"))


# F6 (Phase 5 audit): tiny per-process TTL cache for ``client.get_balance()``.
# Preview + MM breakdown share this so they don't each hit the SDK. Click-path
# reads are cache_only; a miss warms the cache off-thread.
_BALANCE_CACHE_TTL_SECONDS = 3.0
# Moved from callbacks.py with _cached_user_balance: the extraction's AST
# mover collected Assign nodes but not AnnAssign, so this annotated dict
# was left behind while its consumer moved (prod NameError 2026-06-11).
_balance_cache: dict[int, tuple[float, dict]] = {}


def _cached_user_balance(telegram_id: int) -> dict:
    now = time.time()
    cached = _balance_cache.get(int(telegram_id))
    if cached and (now - cached[0]) < _BALANCE_CACHE_TTL_SECONDS:
        return cached[1]
    client = get_user_readonly_client(telegram_id)
    bal: dict = {}
    if client:
        try:
            # Click path: never block a preview tap on get_subaccount_info.
            # Warm the cache off-thread so the next render is fresh.
            bal = client.get_balance(cache_only=True) or {}
            if bal.get("pending"):
                from src.nadobro.handlers.home_card import _warm_balance_async

                _warm_balance_async(client)
                return {}
        except Exception:
            bal = {}
    _balance_cache[int(telegram_id)] = (now, bal)
    return bal


def _wallet_collateral_usd_from_balance(bal: dict) -> float:
    if not isinstance(bal, dict) or not bal.get("exists"):
        return 0.0
    bals = bal.get("balances") or {}
    try:
        v = float(bals.get(0, 0) or 0.0)
    except (TypeError, ValueError):
        v = 0.0
    if v == 0.0:
        try:
            v = float(bals.get("0", 0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
    return v


def _vol_market_pref(context) -> str:
    # Volume strategy is spot-only as of 2026-05. The user_data slot and
    # ``strategy:volmarket`` callback are retained as no-ops only so cached
    # menus / deep links don't crash; we always return "spot".
    return "spot"


def _vol_fee_estimate(telegram_id: int, product: str, network: str):
    """Build the Volume Bot fee estimate the agreement card renders.

    Sync (catalog + settings reads) — call via run_blocking. Rates resolve
    venue-first with the production-measured fallback; see
    src/nadobro/quant/vol_fee_estimator.py for the provenance.
    """
    from src.nadobro.quant.vol_fee_estimator import estimate_vol_fees
    from src.nadobro.strategy.engine_runtime import resolve_vol_fee_rates

    _, conf = get_strategy_settings(telegram_id, "vol")
    # SAME resolver the engine uses (normalized symbol, same fallbacks), so the
    # rate on this card is provably the rate the run trades at.
    taker, builder = resolve_vol_fee_rates(product, network)
    margin = conf.get("session_margin_usd", conf.get("notional_usd", 100.0))
    # AUDIT-VOL-2026-07-31 F7: run_engine_cycle raises the per-cycle size to
    # min_closeable_entry_notional(venue_min) when the configured size would
    # leave an unclosable position — on a $100-min pair a $100 cycle actually
    # trades $115. Quote the size the engine will really use; a consent card
    # that understates the money at risk is not consent.
    try:
        from src.nadobro.quant.mm_quote_math import min_closeable_entry_notional
        from src.nadobro.venue.product_catalog import get_spot_min_notional_usd

        # SPOT accessor: get_product_min_quote_notional_usd resolves a PERP row
        # and returns None for every spot Volume pair (KBTC, WETH, …), so this
        # floor was dead exactly where it applies (self-review 2026-07-31).
        venue_min = get_spot_min_notional_usd(product, network=network) or 0.0
        floor = float(min_closeable_entry_notional(float(venue_min)) or 0.0)
        if floor > float(margin or 0):
            margin = floor
    except Exception:  # noqa: BLE001  # policy: degrade-ok(configured size is still quoted)
        pass
    return estimate_vol_fees(
        margin_usd=margin,
        target_volume_usd=conf.get("target_volume_usd", 0.0),
        taker_fee_rate=taker,
        builder_fee_rate=builder,
    )


def _vol_run_margin_usd(conf: dict | None) -> float:
    """The margin a Volume run starts with: what its stop and target are a percentage of."""
    from src.nadobro.quant.vol_fee_estimator import clamp_margin_usd

    conf = conf or {}
    return float(clamp_margin_usd(conf.get("session_margin_usd") or conf.get("notional_usd") or 100.0))


def _pct_text(value: float) -> str:
    return f"{round(float(value), 2):g}%"


def _vol_exits_usd(margin: float, sl_pct: float, tp_pct: float) -> str:
    """A Volume run's stop and target in dollars, for a MarkdownV2 card."""
    stop = f"-${margin * sl_pct / 100.0:,.2f} ({_pct_text(sl_pct)})"
    if tp_pct <= 0:
        return _loc_fmt("Stop at *{stop}*, no take profit\\.", stop=stop)
    return _loc_fmt("Stop at *{stop}*, take profit at *{target}*\\.", stop=stop,
                    target=f"+${margin * tp_pct / 100.0:,.2f} ({_pct_text(tp_pct)})")


def _vol_live_exits_note(field: str, conf: dict, running: dict | None) -> str:
    """A live run keeps the margin it started with, so when that is not the saved one, a
    changed stop or target is another amount for it than the card shows."""
    margin = (running or {}).get("run_margin_usd")
    if field not in ("sl_pct", "tp_pct") or not margin or margin == _vol_run_margin_usd(conf):
        return ""
    return "\n\n" + _loc_fmt("Current run, margin {margin}:", margin=f"${margin:,.0f}") + " " + _vol_exits_usd(
        margin, float(conf["sl_pct"]), float(conf.get("tp_pct") or 0.0))


def _vol_fee_quote_key(
    est, sl_pct: float, *, network: str, margin_usd: float | None = None, tp_pct: float = 0.0,
) -> tuple:
    """Identity of the charges a fee card quoted.

    Compared at ack time so consent can only start a run on the numbers the
    user actually saw. Every field here is one the user is agreeing to —
    including the network: consent given for testnet charges is not consent
    for a mainnet run with the same numbers (PREVIEW-NETWORK-BIND).
    """
    return (
        str(network),
        str(est.margin_usd),
        str(est.target_volume_usd),
        str(est.total_rate),
        f"{float(sl_pct):.4f}",
        f"{float(tp_pct):.4f}",
        str(margin_usd),
    )


def _vol_fee_agreement_text(
    est, product: str, network: str, sl_pct: float = 0.0, *,
    margin_usd: float | None = None, tp_pct: float = 0.0,
) -> str:
    """The charges the user is agreeing to. Every charge here is quoted from
    the same estimate object that gets persisted on consent.

    ``margin_usd`` is the user's own margin. ``est`` is quoted on the order size, which
    is larger when the venue minimum asks for it; the stop and target never are."""
    order_usd = float(est.margin_usd)
    margin = order_usd if margin_usd is None else float(margin_usd)
    fee_pct = float(est.estimated_fee_usd) / margin * 100.0
    basis = (
        "venue rate" if est.rate_source == "venue"
        else "measured avg (venue does not publish this pair's rate)"
    )
    # AUDIT-VOL-2026-07-31 F6: the session stop is judged NET OF FEES, so if
    # the fees for the whole run exceed the stop budget the rail must trip
    # before the target can complete. Say so here rather than let the user
    # consent to a run that provably cannot finish.
    warning = ""
    if sl_pct > 0:
        # Each round trip costs fees (plus spread) by construction and the loss
        # accumulates toward the stop. Volume reachable before the stop trips
        # ~= budget / rate.
        budget = margin * sl_pct / 100.0
        rate = float(est.total_rate)
        reachable = (budget / rate) if rate > 0 else 0.0
        stop_line = "\n\n" + _loc_fmt(
            "🛑 *Session stop: {pct} of margin \\({usd}\\)*\nEvery round trip costs fees and spread\\. "
            "The bot stops and closes everything once the result of the run, net of fees and with the "
            "coins it holds, reaches *\\-{usd}*\\.",
            pct=_pct_text(sl_pct), usd=f"${budget:,.2f}")
        if reachable > 0 and reachable < float(est.target_volume_usd):
            stop_line += (
                f"\n⚠️ On fees alone that is about "
                f"*{escape_md(f'${reachable:,.0f}')}* of volume — **less than your "
                f"{escape_md(f'${float(est.target_volume_usd):,.0f}')} target**, and "
                f"spread will bring it lower\\. Raise the stop or lower the target "
                f"to finish the run\\."
            )
        warning = stop_line
    if tp_pct > 0:
        warning += "\n\n" + _loc_fmt(
            "🎯 *Take profit: {pct} of margin \\({usd}\\)*\nThe run also ends once its result, "
            "net of fees, reaches *\\+{usd}*\\.",
            pct=_pct_text(tp_pct), usd=f"${margin * tp_pct / 100.0:,.2f}")
    else:
        warning += "\n\n" + _loc_fmt("There is no take profit: the run goes on to its volume target\\.")
    raised = "" if order_usd <= margin else _loc_fmt(
        "Order size: *{size}*, raised from your margin so that it can be sold again above the "
        "exchange minimum\\. Fees are on this size\\.", size=f"${order_usd:,.0f}") + "\n"
    return (
        "💳 *Volume Bot — confirm charges*\n\n"
        f"Market: *{escape_md(str(product).upper())} SPOT* \\({escape_md(network.upper())}\\)\n"
        f"Margin per cycle: *{escape_md(f'${margin:,.0f}')}*\n"
        f"{raised}"
        f"Volume target: *{escape_md(f'${float(est.target_volume_usd):,.0f}')}*\n"
        f"Estimated round trips: *{escape_md(str(est.estimated_cycles))}*\n\n"
        "*Fees*\n"
        f"Taker fee: *{escape_md(f'{float(est.taker_fee_rate) * 10000:.2f} bp')}* "
        f"\\({escape_md(basis)}\\)\n"
        f"Builder fee: *{escape_md(f'{float(est.builder_fee_rate) * 10000:.2f} bp')}*\n"
        f"Total: *{escape_md(f'{float(est.total_rate_bp):.2f} bp')}* of traded volume\n\n"
        f"➡️ *Estimated total fee: {escape_md(f'${float(est.estimated_fee_usd):,.2f}')}* "
        f"\\({escape_md(f'{fee_pct:.1f}%')} of your margin\\)\n\n"
        "⚠️ *Spot slippage:* both legs take liquidity at market\\. They fill at "
        "the best available price, which can be worse than the quoted touch — "
        "so your *actual total cost can exceed this estimate*\\. The estimate "
        "prices fees only, not the price you fill at\\."
        f"{warning}\n\n"
        "Starting the bot means you *agree to these charges*\\."
    )


def _vol_record_fee_ack(telegram_id: int, est) -> None:
    """Persist what the user agreed to (rate, estimate, size) for audit.

    Per start, not once-ever: the estimate depends on the margin, target and
    rates in force at that moment, so each run re-quotes and re-consents.
    """
    import time as _time

    def _mutate(s):
        cfg = s.setdefault("strategies", {}).setdefault("vol", {})
        cfg["vol_fee_ack_ts"] = _time.time()
        cfg["vol_fee_ack_margin_usd"] = float(est.margin_usd)
        cfg["vol_fee_ack_volume_usd"] = float(est.target_volume_usd)
        cfg["vol_fee_ack_rate_bp"] = float(est.total_rate_bp)
        cfg["vol_fee_ack_estimate_usd"] = float(est.estimated_fee_usd)

    update_user_settings(telegram_id, _mutate)


def _mid_bias_value(telegram_id: int) -> float:
    """Current Mid Mode directional bias as a float in [-1, 1] (sync DB read —
    call via run_blocking). Tolerates the legacy text values via the shared
    resolver so "long_bias"/"neutral" render the same ✅ as their numbers."""
    from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value

    _, conf = get_strategy_settings(telegram_id, "mid")
    try:
        return float(_resolve_directional_bias_value(conf.get("directional_bias")))
    except Exception:  # noqa: BLE001 - unreadable bias renders as neutral
        return 0.0


def _build_dn_funding_ranking(telegram_id: int) -> tuple[str, list[tuple[str, float | None, bool]]]:
    """Rank DN underlyings by their perp's current funding rate.

    Funding is a signed daily rate (positive ⇒ longs pay shorts ⇒ favorable for
    the DN short leg), settled hourly. Most-positive first = best short carry.
    Pulls every DN perp's rate in one batched indexer call
    (``client.get_perp_funding_rates``). Returns ``(markdown_text, rows)`` where
    each row is ``(product, daily_rate_or_None, entry_allowed)`` in display order.
    """
    user = get_user(telegram_id)
    network = user.network_mode.value if user else "mainnet"
    client = get_user_readonly_client(telegram_id)

    products = list(_strategy_available_products("dn", network))
    pid_by_product: dict[str, int] = {}
    entry_allowed_by_product: dict[str, bool] = {}
    for product in products:
        pair = get_dn_pair(product, network=network, client=client) or {}
        entry_allowed_by_product[product] = bool(pair.get("entry_allowed", True))
        pid = pair.get("perp_product_id")
        if pid is not None:
            try:
                pid_by_product[product] = int(pid)
            except (TypeError, ValueError):
                pass

    rates_by_pid: dict = {}
    if client and pid_by_product:
        try:
            rates_by_pid = client.get_perp_funding_rates(list(pid_by_product.values())) or {}
        except Exception:  # degrade-ok: funding screen still renders without rates
            rates_by_pid = {}

    rows: list[tuple[str, float | None, bool]] = []
    for product in products:
        rate: float | None = None
        pid = pid_by_product.get(product)
        if pid is not None:
            entry = rates_by_pid.get(pid) or {}
            raw = entry.get("funding_rate")
            if raw is not None:
                try:
                    rate = float(raw)
                except (TypeError, ValueError):
                    rate = None
        rows.append((product, rate, entry_allowed_by_product.get(product, True)))

    # Most-positive funding first; unknown rates sink to the bottom.
    rows.sort(key=lambda t: (t[1] is None, -(t[1] if t[1] is not None else 0.0)))

    lines = [
        "💹 *Delta Neutral — Funding Rates*",
        "Highest funding first \\(best carry for the DN *short* leg\\)\\.",
        "",
    ]
    have_rates = any(r is not None for _p, r, _e in rows)
    if not have_rates:
        lines.append("_Funding rates are unavailable right now — try Refresh in a moment\\._")
    else:
        for idx, (product, rate, entry_allowed) in enumerate(rows[:8], start=1):
            prod = escape_md(str(product).upper())
            if rate is None:
                detail = "n/a"
            else:
                bias = "short earns" if rate > 0 else ("short pays" if rate < 0 else "flat")
                detail = escape_md(f"{rate * 100:+.4f}%/day ({bias})")
            lock = "" if entry_allowed else "🔒 "
            lines.append(f"{idx}\\. {lock}*{prod}* — {detail}")
    lines.append("")
    lines.append("_Daily rate, settled hourly \\(about rate/24 per hour\\)\\. Tap a market to select it,_")
    lines.append("_then set your margin and start\\. Short hold/size can be fee\\-dominated\\._")
    return "\n".join(lines), rows


async def _handle_strategy(query, data, context, telegram_id):
    supported = ("grid", "rgrid", "dgrid", "mid", "dn", "vol", "bro")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    strategy_id = parts[2] if len(parts) > 2 else ""

    if action == "volmarket" and len(parts) >= 4:
        # Volume is now spot-only — coerce any legacy ``perp`` selection to spot
        # and refresh the preview so cached menus reconverge.
        sid = parts[2]
        if sid != "vol":
            return
        context.user_data["vol_market:vol"] = "spot"
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        names = list_volume_spot_product_names(network=network)
        if names:
            context.user_data["strategy_pair:vol"] = names[0]
        await _handle_strategy(query, f"strategy:preview:{sid}", context, telegram_id)
        return

    if action == "preview":
        if strategy_id not in supported:
            return
        if strategy_id == "bro":
            # Legacy Alpha Agent dashboard remains reachable only when the operator
            # has explicitly re-enabled the legacy autoloop via env var.
            from src.nadobro.core.feature_flags import legacy_bro_autoloop_enabled
            if not legacy_bro_autoloop_enabled():
                # Alpha Agent has been retired; route back to the strategy hub.
                await _handle_nav(query, "nav:strategy_hub", telegram_id, context)
                return
            from src.nadobro.handlers.keyboards import bro_action_kb
            with timed_metric("cb.strategy.preview.bro"):
                preview_text = await run_blocking(_build_bro_preview_text, telegram_id)
            bot_status = get_user_bot_status(telegram_id) or {}
            is_running = bool(bot_status.get("running") and bot_status.get("strategy") == "bro")
            await _edit_loc(query,
                preview_text,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=bro_action_kb(is_running=is_running),
            )
            return
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        vm = _vol_market_pref(context) if strategy_id == "vol" else None
        available_pairs = _strategy_available_products(strategy_id, network, vm)
        if strategy_id == "vol" and vm == "spot" and not available_pairs:
            # Distinguish "catalog returned but nothing listed for {network}" vs
            # "catalog endpoint is failing/Cloudflare-blocked right now" so the
            # user gets accurate guidance for the active mode.
            try:
                from src.nadobro.venue.product_catalog import is_spot_catalog_dynamic

                catalog_live = is_spot_catalog_dynamic(network)
            except Exception:
                catalog_live = False
            network_label = "Testnet" if str(network).lower() == "testnet" else "Mainnet"
            if catalog_live:
                body = (
                    f"⚠️ *Volume Spot*\n\nNo spot books are listed for {network_label} right now\\. "
                    "Pick *Perp* or come back when Nado lists a spot pair on this network\\."
                )
            else:
                body = (
                    f"⚠️ *Volume Spot*\n\nSpot catalog temporarily unavailable on {network_label} "
                    "\\(upstream is being challenged by Cloudflare\\)\\. Please retry in ~30s\\."
                )
            await _edit_loc(
                query,
                body,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=strategy_action_kb("vol", "BTC", ["BTC"], vol_market=vm, network=network),
            )
            return
        selected_product = str(context.user_data.get(f"strategy_pair:{strategy_id}", available_pairs[0]) or available_pairs[0]).upper()
        if selected_product not in available_pairs:
            selected_product = available_pairs[0]
        # Always remembered (and re-checked above on every open), so the config
        # cards price the pair this card offers to start.
        context.user_data[f"strategy_pair:{strategy_id}"] = selected_product
        vkb_prev = _vol_market_pref(context) if strategy_id == "vol" else None
        with timed_metric("cb.strategy.preview"):
            preview_text, mid_bias = await run_blocking(
                _render_strategy_preview_card,
                telegram_id,
                strategy_id,
                selected_product,
                vkb_prev,
            )
        bot_status = get_user_bot_status(telegram_id) or {}
        is_running = bool(
            bot_status.get("running")
            and str(bot_status.get("strategy") or "").lower() == strategy_id
        )
        vkb = _vol_market_pref(context) if strategy_id == "vol" else "perp"
        await _edit_loc(query,
            preview_text,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=strategy_action_kb(
                strategy_id,
                selected_product,
                list(available_pairs),
                is_running=is_running,
                vol_market=vkb,
                mid_bias=mid_bias,
                network=network,
            ),
        )
    elif action == "custom" and len(parts) >= 4:
        strategy_id = parts[2]
        if strategy_id not in supported:
            return
        try:
            page = int(parts[3])
        except (TypeError, ValueError):
            page = 0
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        vm = _vol_market_pref(context) if strategy_id == "vol" else None
        available_pairs = _strategy_available_products(strategy_id, network, vm)
        if not available_pairs:
            await _edit_loc(query, "⚠️ No assets available for this mode\\.", parse_mode=ParseMode.MARKDOWN_V2)
            return
        selected_product = str(context.user_data.get(f"strategy_pair:{strategy_id}", available_pairs[0]) or available_pairs[0]).upper()
        if selected_product not in available_pairs:
            selected_product = available_pairs[0]
        await _edit_loc(
            query,
            f"🎯 *Select Asset for {escape_md(strategy_id.upper())}*",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=strategy_product_picker_kb(
                strategy_id=strategy_id,
                selected_product=selected_product,
                available_products=list(available_pairs),
                page=page,
            ),
        )
    elif action == "pair" and len(parts) >= 4:
        strategy_id = parts[2]
        selected_product = parts[3].upper()
        if strategy_id not in supported:
            return
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        vm = _vol_market_pref(context) if strategy_id == "vol" else None
        allowed_pairs = _strategy_available_products(strategy_id, network, vm)
        if selected_product not in allowed_pairs:
            return
        context.user_data[f"strategy_pair:{strategy_id}"] = selected_product
        vkb_pair = _vol_market_pref(context) if strategy_id == "vol" else None
        with timed_metric("cb.strategy.preview"):
            preview_text, mid_bias = await run_blocking(
                _render_strategy_preview_card,
                telegram_id,
                strategy_id,
                selected_product,
                vkb_pair,
            )
        bot_status = get_user_bot_status(telegram_id) or {}
        is_running = bool(
            bot_status.get("running")
            and str(bot_status.get("strategy") or "").lower() == strategy_id
        )
        vkb = _vol_market_pref(context) if strategy_id == "vol" else "perp"
        await _edit_loc(query,
            preview_text,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=strategy_action_kb(
                strategy_id,
                selected_product,
                list(allowed_pairs),
                is_running=is_running,
                vol_market=vkb,
                mid_bias=mid_bias,
                network=network,
            ),
        )
    elif action == "bias" and len(parts) >= 4:
        # BIAS-ON-CARD (2026-07-31): one-tap Long/Neutral/Short from the Mid
        # start card. Persists directional_bias and re-renders the SAME card
        # (the Advanced → Core path with the fine-grained ±/custom values is
        # unchanged). Mid-only: other strategies keep their set_text path.
        if strategy_id != "mid":
            return
        try:
            bias_value = float(parts[3])
        except (TypeError, ValueError):
            return
        bias_value = max(-1.0, min(1.0, bias_value))

        def _mutate_bias(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault("mid", {})
            cfg["directional_bias"] = bias_value

        await run_blocking(update_user_settings, telegram_id, _mutate_bias)
        label = (
            "Long" if bias_value > 0 else "Short" if bias_value < 0 else "Neutral"
        )
        try:
            await query.answer(f"Bias: {label} ({bias_value:+.1f})")
        except Exception:  # noqa: BLE001 - toast is best-effort
            pass
        await _handle_strategy(query, f"strategy:preview:{strategy_id}", context, telegram_id)
    elif action == "funding":
        # DN-only: rank the corresponding-spot perps by funding so the user picks
        # the best short carry before sizing margin. Tapping a row routes through
        # the normal pair selection and lands back on the DN dashboard.
        if strategy_id != "dn":
            return
        with timed_metric("cb.strategy.funding.dn"):
            text, ranked = await run_blocking(_build_dn_funding_ranking, telegram_id)
        await _edit_loc(
            query,
            text,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=dn_funding_rates_kb(ranked),
        )
    elif action == "config":
        if strategy_id not in supported:
            return
        network, settings = get_user_settings(telegram_id)
        conf = _conf_for_card(settings, strategy_id, context, network)
        context.user_data.pop(f"strategy_config_section:{strategy_id}", None)
        await _edit_loc(query, 
            _strategy_config_menu_text(strategy_id, conf, network),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_strategy_config_menu_kb(strategy_id),
        )
    elif action == "config_section" and len(parts) >= 4:
        section = parts[3]
        if strategy_id not in supported:
            return
        valid_sections = {name for name, _label in _strategy_config_sections(strategy_id)}
        if section not in valid_sections:
            return
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        network, settings = get_user_settings(telegram_id)
        conf = _conf_for_card(settings, strategy_id, context, network)
        await _edit_loc(
            query,
            _strategy_config_section_text(strategy_id, conf, network, section),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_section_kb(strategy_id, section, context, telegram_id),
        )
    elif action == "preset" and len(parts) >= 4:
        # MM Tiny Budget / Standard preset.
        # Tiny Budget Preset auto-derives the leverage required to clear the venue
        # min_size floor for the selected pair and pins a tight safety factor so a
        # small wallet (e.g. $50) can quote on pairs that would otherwise reject.
        # Standard Preset removes what the active preset wrote and puts back the
        # user's own values (default leverage when they never chose one).
        strategy_id = parts[2]
        preset_name = parts[3]
        if strategy_id not in {"grid", "rgrid", "dgrid", "mid"} or preset_name not in {"tiny", "standard", "turbo"}:
            return
        network, settings = get_user_settings(telegram_id)
        cfg_now = settings.get("strategies", {}).get(strategy_id, {}) or {}
        # Selected product for the strategy was set during preview; default to BTC.
        selected_product = str(
            context.user_data.get(f"strategy_pair:{strategy_id}", "BTC") or "BTC"
        ).upper()
        if preset_name == "turbo":
            # Turbo Volume: coherent high-throughput quoting at per-asset PAIR MAX
            # leverage; margin is whatever the user configured. The session stop
            # scales with leverage and is clamped to the pair's liquidation-safe
            # ceiling (mmf), so a max-leverage Turbo passes the pre-start guard.
            try:
                lev_cap_t = float(get_product_max_leverage(selected_product, network=network))
            except Exception:  # noqa: BLE001 - unknown pair -> conservative 1x cap
                lev_cap_t = 1.0
            turbo_cfg = _turbo_preset_settings(strategy_id, lev_cap_t)

            def _mutate_turbo(s):
                strategies = s.setdefault("strategies", {})
                cfg = strategies.setdefault(strategy_id, {})
                _replace_mm_preset(cfg, strategy_id, "turbo", turbo_cfg)

            network, settings = update_user_settings(telegram_id, _mutate_turbo)
            conf = _conf_for_card(settings, strategy_id, context, network)
            section = "setup"
            context.user_data[f"strategy_config_section:{strategy_id}"] = section
            margin_t = _effective_margin_usd(conf)
            lev_t = int(turbo_cfg["mm_leverage_override"])
            deployed_t = margin_t * lev_t
            if strategy_id == "mid":
                mode_note = "touch\\-joined quotes \\(fills at organic flow\\)"
            else:
                # The step that runs, not the 3bp the preset writes: Grid and
                # D-Grid are floored at the round-trip fee, R-Grid at 15bp.
                step_t = _running_step_bp(strategy_id, conf) or turbo_cfg["spread_bp"]
                mode_note = f"{escape_md(f'{step_t:.1f} bp')} steps"
            turbo_note = (
                f"*🚀 Turbo Volume preset applied for {escape_md(selected_product)}*\n"
                f"⚡ {lev_t}x leverage \\(pair max\\): \\${escape_md(f'{margin_t:,.0f}')} margin quotes "
                f"*\\${escape_md(f'{deployed_t:,.0f}')}* per side, {mode_note}, 5s cycles\\.\n"
                f"⚠️ Volume mode trades per\\-fill edge for turnover — expect fees "
                f"\\(\\~\\$180\\+ per \\$1M net of maker rebates\\) and watch Cost/\\$1M in Performance\\."
            ) + _turbo_exits_note(strategy_id, conf)
            body_t = _strategy_config_section_text(strategy_id, conf, network, section)
            await _edit_loc(
                query,
                f"{body_t}\n\n{turbo_note}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=_section_kb(strategy_id, section, context, telegram_id),
            )
            return
        if preset_name == "standard":
            def _mutate_std(s):
                strategies = s.setdefault("strategies", {})
                cfg = strategies.setdefault(strategy_id, {})
                _replace_mm_preset(cfg, strategy_id, "standard")

            network, settings = update_user_settings(telegram_id, _mutate_std)
            conf = _conf_for_card(settings, strategy_id, context, network)
            section = "setup"
            context.user_data[f"strategy_config_section:{strategy_id}"] = section
            # Confirmation note so Standard is no longer a silent no-op. The leverage
            # is read through _mm_effective_leverage so the number shown is the
            # engine's, for a run that is live now as well as for the next one.
            deployed_std = _effective_margin_usd(conf) * _mm_effective_leverage(conf)
            std_note = _loc_fmt(
                "*Standard preset applied*\n"
                "✅ Preset overrides cleared, leverage is now *{lev}*\\. "
                "Position \\= *{position}* \\(margin × leverage\\)\\. Pick a Lev button to change it\\.",
                lev=f"{_mm_effective_leverage(conf):.0f}x", position=f"${deployed_std:,.0f}",
            ) + "\n" + _preset_values_line(strategy_id, conf)
            body_std = _strategy_config_section_text(strategy_id, conf, network, section)
            await _edit_loc(
                query,
                f"{body_std}\n\n{std_note}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=_section_kb(strategy_id, section, context, telegram_id),
            )
            return

        # Tiny Budget — resolve venue minimum and required leverage.
        try:
            from src.nadobro.venue.product_catalog import (
                get_product_min_quote_notional_usd,
            )
            venue_min = get_product_min_quote_notional_usd(selected_product, network=network)
            lev_cap = float(get_product_max_leverage(selected_product, network=network))
        except Exception:
            venue_min = None
            lev_cap = 1.0
        try:
            collateral = float(cfg_now.get("notional_usd") or 0.0)
        except (TypeError, ValueError):
            collateral = 0.0
        if not venue_min or venue_min <= 0:
            await _edit_loc(
                query,
                "⚠️ *Tiny Budget Preset*\n\nVenue minimum could not be resolved for "
                f"`{escape_md(selected_product)}` from Nado catalog\\. Try again in a moment\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=_section_kb(strategy_id, "setup", context, telegram_id),
            )
            return
        if collateral <= 0:
            await _edit_loc(
                query,
                "⚠️ *Tiny Budget Preset*\n\nSet your margin first \\(Custom Margin\\), "
                "then press Tiny Budget Preset to fit leverage to the venue floor\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=_section_kb(strategy_id, "setup", context, telegram_id),
            )
            return
        import math as _math
        required_lev = max(1.0, _math.ceil(venue_min / collateral))
        # 1.1× cushion to absorb the 1.10 safety factor without overshooting cap.
        target_lev = min(_math.ceil(required_lev * 1.1), int(lev_cap))
        target_lev = max(int(required_lev), int(target_lev))
        target_lev = min(int(target_lev), int(lev_cap))

        def _mutate_tiny(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault(strategy_id, {})
            _replace_mm_preset(
                cfg,
                strategy_id,
                "tiny",
                {
                    "mm_leverage_override": int(target_lev),
                    "min_order_notional_usd": float(venue_min),
                    "mm_collateral_safety_factor": 1.10,
                },
            )

        network, settings = update_user_settings(telegram_id, _mutate_tiny)
        conf = _conf_for_card(settings, strategy_id, context, network)
        section = "setup"
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        notional_after = collateral * float(target_lev)
        if notional_after >= venue_min:
            preflight_note = (
                f"✅ {money(collateral, decimals=0)} × {int(target_lev)}× \\= "
                f"{money(notional_after, decimals=0)} notional "
                f"≥ pair minimum {money(venue_min, decimals=0)} \\(USDT0\\)\\. Cleared to quote\\."
            )
        else:
            preflight_note = (
                f"⚠️ {money(collateral, decimals=0)} × {int(target_lev)}× \\= "
                f"{money(notional_after, decimals=0)} notional "
                f"< pair minimum {money(venue_min, decimals=0)}\\. Add collateral or pick a smaller-min pair\\."
            )
        body = _strategy_config_section_text(strategy_id, conf, network, section)
        await _edit_loc(
            query,
            f"{body}\n\n*Tiny Budget Preset applied for {escape_md(selected_product)}*\n{preflight_note}\n"
            f"{_preset_values_line(strategy_id, conf)}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_section_kb(strategy_id, section, context, telegram_id),
        )
        return
    elif action == "set" and len(parts) >= 5:
        strategy_id = parts[2]
        field = sl_tp_field(strategy_id, parts[3])
        raw_value = parts[4]
        if strategy_id not in supported:
            return
        if strategy_id == "vol" and field not in {"tp_pct", "sl_pct", "session_margin_usd", "target_volume_usd"}:
            return
        if (strategy_id, field) in _REMOVED_FIELDS:
            await _handle_strategy(
                query, f"strategy:config_section:{strategy_id}:{_REMOVED_FIELDS[strategy_id, field]}",
                context, telegram_id)
            return
        allowed_numeric_fields = {
            "notional_usd", "spread_bp", "interval_seconds", "tp_pct", "sl_pct",
            "levels", "min_range_pct", "max_range_pct", "threshold_bp", "close_offset_bp",
            "cycle_notional_usd", "session_notional_cap_usd", "inventory_soft_limit_usd",
            "inventory_hard_limit_usd", "expected_budget_usd",
            "quote_ttl_seconds", "min_spread_bp", "max_spread_bp", "vol_sensitivity",
            "grid_reset_threshold_pct", "grid_reset_timeout_seconds",
            "rgrid_spread_bp", "rgrid_stop_loss_pct", "rgrid_take_profit_pct",
            "rgrid_reset_threshold_pct", "rgrid_reset_timeout_seconds", "rgrid_discretion",
            # Reverse Grid chop protection (1 = stand down until a trend confirms —
            # the default; 0 = quote in every regime, at the user's own risk). The
            # engine reads it live (engine_runtime maps rgrid_chop_stand_down ->
            # revgrid_chop_stand_down and _apply_live_controller_update pushes it),
            # so a running session picks the change up without a restart.
            "rgrid_chop_stand_down",
            # Trigger Reverse Grid exits: protective stop / trailing-stop distance as
            # % of price (0 = auto = 2 x step). Read by engine_runtime._map_revgrid_config
            # (rgrid standalone AND D-Grid's trend phase) and re-read live.
            "rgrid_stop_pct", "rgrid_trail_pct",
            "dgrid_trend_on_variance_ratio", "dgrid_range_on_variance_ratio",
            "dgrid_spread_bp", "dgrid_min_spread_bp", "dgrid_max_spread_bp",
            "dgrid_short_window_points", "dgrid_long_window_points",
            # D-Grid regime knobs the engine already reads (and refreshes live via
            # _apply_dgrid_controller_config): sustained-drift trend filter (% over
            # the long window, 0 = off) and the flip debounce (ticks).
            "dgrid_trend_drift_pct", "dgrid_flip_confirm_ticks",
            # D-Grid auto-switch: 1 (the default, under the trigger flag) = also run
            # the RGRID trend-follow phase so the bot switches GRID<->RGRID with the
            # regime and stays in-market; 0 = mean-reversion GRID ladder only. Routes
            # to the rebuilt trigger ReverseGridController, validated on the real Aug
            # tapes (+207bp trend / -107bp chop; see engine_runtime dgrid branch).
            "dgrid_trend_follow",
            "auto_close_on_maintenance", "is_long_bias",
            # GRID quoting mode (1 = fill-anchored maker with no-cross + soft reset,
            # 0 = classic static ladder). Ignored for rgrid: Reverse Grid has one
            # engine, and letting this route it elsewhere is what made R-Grid
            # sessions announce D-Grid phase flips.
            "fill_anchored",
            # Mid Mode accepts directional_bias as a continuous float in [-1, +1].
            "directional_bias",
            # Volume Bot (spot, 2026-05) accepts session margin + target volume.
            "session_margin_usd", "target_volume_usd",
            # Delta Neutral (engine v2) — the controller reads these directly:
            # per-leg size, hold duration, cycle count + gap, hedge drift gate.
            "fixed_margin_usd", "dn_hold_seconds", "dn_cycles",
            "dn_cycle_gap_seconds", "dn_max_drift_pct", "dn_hedge_ratio",
            # MM/grid leverage: turns margin into deployed notional (margin x lev).
            "mm_leverage_override",
            # MM run duration in minutes (participation/TWAP). Hard cap for
            # Mid/D-Grid; soft target for Grid/R-Grid.
            "mm_duration_minutes",
            # TWAP fast-move pause threshold (bp/cycle); 0 = off.
            "twap_pause_move_bp",
        }
        if field not in allowed_numeric_fields:
            return
        # Mid Mode: directional_bias is only valid as a number for the mid strategy
        # (other strategies still use the set_text path with neutral/long/short).
        if field == "directional_bias" and strategy_id != "mid":
            return
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            return
        # Mid Mode spread is capped at 0: a post-only LIMIT_MAKER can't cross the
        # book, so a negative spread is impossible to honor (it was previously
        # accepted but silently floored). 0 = quote as tight as the fee floor
        # allows (the speed end). Other strategies stay positive-only.
        if field == "spread_bp" and strategy_id == "mid":
            spread_lo, spread_hi = 0.0, 100.0
        else:
            spread_lo, spread_hi = 0.1, 200.0
        limits = {
            "notional_usd": (1, 1000000),
            "spread_bp": (spread_lo, spread_hi),
            "directional_bias": (-1.0, 1.0),
            # Floor 5 so Turbo's 5s cadence can be re-entered manually
            # (effective_interval_seconds hard-floors everything at 3s anyway).
            "interval_seconds": (5, 3600),
            "tp_pct": TP_LIMITS,
            "sl_pct": SL_LIMITS,
            # Volume Bot per-cycle size band (docs/volume_bot_taker_v4.md).
            "session_margin_usd": (100, 500),
            "target_volume_usd": (100, 100000000),
            "levels": (1, 20),
            "min_range_pct": (0.1, 20),
            "max_range_pct": (0.1, 40),
            "threshold_bp": (0, 500),
            "close_offset_bp": (1, 1000),
            "cycle_notional_usd": (1, 1000000),
            "session_notional_cap_usd": (0, 10000000),
            "inventory_soft_limit_usd": (0, 1000000),
            "inventory_hard_limit_usd": (0, 1000000),
            "expected_budget_usd": (0, 1000000),
            "quote_ttl_seconds": (5, 86400),
            "min_spread_bp": (0.1, 200),
            "max_spread_bp": (0.1, 500),
            "vol_sensitivity": (0.0, 1.0),
            # Soft-reset drift band. Grid re-anchors on SMALL drifts (it is a
            # spread-capture book that must stay near the last fill), so 1% is
            # the ceiling; RGrid follows trends and needs a much wider band.
            "grid_reset_threshold_pct": (0.05, 1.0),
            "grid_reset_timeout_seconds": (15, 86400),
            "rgrid_spread_bp": (0.1, 200),
            "rgrid_stop_loss_pct": SL_LIMITS,
            "rgrid_take_profit_pct": TP_LIMITS,
            "rgrid_reset_threshold_pct": (0.1, 10.0),
            "rgrid_reset_timeout_seconds": (15, 86400),
            "rgrid_discretion": (0.01, 0.5),
            "rgrid_chop_stand_down": (0, 1),
            "dgrid_trend_on_variance_ratio": (1.0, 5.0),
            "dgrid_range_on_variance_ratio": (0.1, 2.0),
            "dgrid_spread_bp": (0.1, 200.0),
            "dgrid_min_spread_bp": (0.0, 50.0),
            "dgrid_max_spread_bp": (1.0, 200.0),
            "dgrid_short_window_points": (2, 50),
            "dgrid_long_window_points": (4, 200),
            "dgrid_trend_follow": (0, 1),
            "rgrid_stop_pct": (0, 10.0),
            "rgrid_trail_pct": (0, 10.0),
            "dgrid_trend_drift_pct": (0, 5.0),
            "dgrid_flip_confirm_ticks": (1, 20),
            "auto_close_on_maintenance": (0, 1),
            "is_long_bias": (0, 1),
            "fill_anchored": (0, 1),
            # Delta Neutral (engine v2).
            "fixed_margin_usd": (1, 1000000),
            "dn_hold_seconds": (60, 86400),        # 1 minute .. 24 hours
            "dn_cycles": (1, 100),
            "dn_cycle_gap_seconds": (0, 86400),
            "dn_max_drift_pct": (0.5, 50),
            "dn_hedge_ratio": (0.1, 5.0),
            "mm_leverage_override": (1, 50),
            "mm_duration_minutes": (0, 14400),   # 0 = until stopped, else 1 min .. 240h
            "twap_pause_move_bp": (0, 5000),     # 0 = off .. 50% per-cycle move
        }
        # A whitelisted field with no limits entry is a wiring bug — reject
        # loudly in logs instead of crashing the callback with a KeyError.
        _bounds = limits.get(field)
        if _bounds is None:
            logger.error("strategy set: field %r whitelisted but has no limits entry", field)
            return
        lo, hi = _bounds
        if field == "levels" and strategy_id == "rgrid":
            # The trigger Reverse Grid arms ``levels`` rungs on EACH side and Nado
            # holds at most 25 pending triggers per product, so 12 is the ceiling
            # (the engine caps regardless; the card must not promise more).
            hi = min(hi, 12)
        if field == "mm_leverage_override":
            # Per-asset ceiling: the static (1, 50) bound accepted values above a
            # pair's max (e.g. 45x on a 40x SOL) that the start guard then rejected.
            _lev_product = str(
                context.user_data.get(f"strategy_pair:{strategy_id}", "BTC") or "BTC"
            ).upper()
            _lev_user = get_user(telegram_id)
            _lev_net = _lev_user.network_mode.value if _lev_user else "mainnet"
            lo, hi = _leverage_bound(_lev_product, _lev_net)
        if not _zero_turns_it_off(strategy_id, field, value) and (value < lo or value > hi):
            return
        if field == "mm_duration_minutes" and 0 < value < 1:
            return      # neither "until stopped" nor a whole minute
        int_fields = {
            "interval_seconds", "levels", "max_open_orders",
            "auto_close_on_maintenance", "is_long_bias", "rgrid_reset_timeout_seconds",
            "dn_hold_seconds", "dn_cycles", "dn_cycle_gap_seconds", "mm_leverage_override",
            "fill_anchored", "mm_duration_minutes", "twap_pause_move_bp",
            "rgrid_chop_stand_down", "dgrid_trend_follow", "dgrid_flip_confirm_ticks",
        }

        def _mutate(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault(strategy_id, {})
            if field in int_fields:
                cfg[field] = int(value)
            else:
                cfg[field] = value
            _align_session_size(strategies, strategy_id, field)

        from src.nadobro.strategy.engine_runtime import running_terms

        network, settings = update_user_settings(telegram_id, _mutate)
        conf = _conf_for_card(settings, strategy_id, context, network)
        section = context.user_data.get(f"strategy_config_section:{strategy_id}") or _strategy_section_for_field(strategy_id, field)
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        running = await run_blocking(running_terms, telegram_id, network, strategy_id)
        await _edit_loc(query, 
            _strategy_config_section_text(strategy_id, conf, network, section)
            + (_vol_live_exits_note(field, conf, running) if strategy_id == "vol" else "")
            + _next_start_note(field, value, running),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_section_kb(strategy_id, section, context, telegram_id),
        )
    elif action == "set_text" and len(parts) >= 5:
        strategy_id = parts[2]
        field = parts[3]
        raw_value = parts[4]
        if strategy_id not in supported:
            return
        allowed_text = {
            "reference_mode": {"mid", "ema_fast", "ema_slow"},
            "directional_bias": {"neutral", "long_bias", "short_bias"},
            "vol_direction": {"long", "short"},
            "funding_entry_mode": {"wait", "enter_anyway"},
            # Phase 2: Tread Fi POV / participation preset.
            "participation_preset": {"aggressive", "normal", "passive", "off"},
            "mid_execution_mode": {"aggressive", "normal", "passive"},
            # Volume Bot execution algo (maker TWAP default / chase / taker).
            "vol_execution_algo": {"twap", "chase", "taker"},
            # Ladder size curve (Mid + fill-anchored Grid): how the side's
            # deployment is distributed across levels. flat = equal size;
            # linear/geometric put progressively more size on the deeper
            # levels, i.e. scale harder into an adverse move.
            "size_curve": {"flat", "linear", "geometric"},
        }
        allowed_vals = allowed_text.get(field, set())
        if raw_value not in allowed_vals:
            return
        # participation_preset is only meaningful for the MM family.
        if field == "participation_preset" and strategy_id not in ("grid", "rgrid", "dgrid", "mid"):
            return
        # size_curve only drives the laddered quoters (Mid + fill-anchored Grid).
        if field == "size_curve" and strategy_id not in ("grid", "mid"):
            return
        if field == "mid_execution_mode" and strategy_id != "mid":
            return

        def _mutate(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault(strategy_id, {})
            if field == "participation_preset" and raw_value == "off":
                cfg.pop("participation_preset", None)
            else:
                cfg[field] = raw_value

        network, settings = update_user_settings(telegram_id, _mutate)
        conf = _conf_for_card(settings, strategy_id, context, network)
        section = context.user_data.get(f"strategy_config_section:{strategy_id}") or _strategy_section_for_field(strategy_id, field)
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        await _edit_loc(query, 
            _strategy_config_section_text(strategy_id, conf, network, section) + _next_start_note(field),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_section_kb(strategy_id, section, context, telegram_id),
        )
    elif action == "input" and len(parts) >= 4:
        strategy_id = parts[2]
        field = parts[3]
        if strategy_id not in supported:
            return
        allowed_inputs = (
            "notional_usd", "spread_bp", "interval_seconds", "tp_pct", "sl_pct",
            "levels", "min_range_pct", "max_range_pct", "threshold_bp", "close_offset_bp",
            "cycle_notional_usd", "inventory_soft_limit_usd",
            "inventory_hard_limit_usd", "expected_budget_usd",
            "quote_ttl_seconds", "min_spread_bp", "max_spread_bp", "vol_sensitivity",
            "rgrid_spread_bp", "rgrid_stop_loss_pct", "rgrid_take_profit_pct",
            "rgrid_reset_threshold_pct", "rgrid_reset_timeout_seconds", "rgrid_discretion",
            "rgrid_stop_pct", "rgrid_trail_pct",
            "dgrid_trend_on_variance_ratio", "dgrid_range_on_variance_ratio",
            "dgrid_spread_bp", "dgrid_min_spread_bp", "dgrid_max_spread_bp",
            "dgrid_short_window_points", "dgrid_long_window_points",
            "dgrid_trend_drift_pct", "dgrid_flip_confirm_ticks",
            "grid_reset_threshold_pct", "grid_reset_timeout_seconds",
            "directional_bias", "mm_leverage_override", "mm_duration_minutes",
            "twap_pause_move_bp",
            # Volume Bot (spot) custom inputs.
            "session_margin_usd", "target_volume_usd",
            # Delta Neutral (engine v2) custom inputs.
            "fixed_margin_usd", "dn_hold_seconds", "dn_cycles",
        )
        if strategy_id == "vol" and field not in {"tp_pct", "sl_pct", "session_margin_usd", "target_volume_usd"}:
            return
        if field == "session_notional_cap_usd" or (strategy_id, field) in _REMOVED_FIELDS:
            # config-grid-session-cap-inert: a card sent before the button went away.
            # Nothing enforced the number, so redraw the card without the button.
            _tab = _REMOVED_FIELDS.get((strategy_id, field), "risk")
            await _handle_strategy(
                query, f"strategy:config_section:{strategy_id}:{_tab}", context, telegram_id)
            return
        if field not in allowed_inputs:
            return
        section = context.user_data.get(f"strategy_config_section:{strategy_id}") or _strategy_section_for_field(strategy_id, field)
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        context.user_data["pending_strategy_input"] = {
            "strategy": strategy_id,
            "field": field,
            "section": section,
        }
        await run_blocking(
            persist_strategy_pending_input,
            int(telegram_id),
            {"strategy": strategy_id, "field": field, "section": section},
        )
        help_text = {
            "notional_usd": "Enter margin in USD \\(example: `150`\\)",
            "spread_bp": "Enter spread in bps \\(example: `6`\\)",
            "interval_seconds": "Enter loop interval seconds \\(example: `45`\\)",
            "tp_pct": "Enter take profit % \\(example: `1\\.2`\\)",
            "sl_pct": "Enter stop loss % \\(example: `0\\.7`\\)",
            "levels": "Enter grid levels \\(example: `4`\\)",
            "min_range_pct": "Enter min range % \\(example: `1\\.0`\\)",
            "max_range_pct": "Enter max range % \\(example: `2\\.0`\\)",
            "threshold_bp": "Enter threshold in bps \\(example: `0` to disable, or `12`\\)",
            "close_offset_bp": "Enter close offset in bps \\(example: `25`\\)",
            "cycle_notional_usd": "Enter per\\-cycle budget in USD \\(usually same as margin\\)",
            "inventory_soft_limit_usd": "Enter inventory soft limit in USD \\(example: `45`\\)",
            "inventory_hard_limit_usd": "Enter inventory hard limit in USD \\(example: `60`\\)",
            "expected_budget_usd": "Enter expected loss\\-and\\-cost budget in USD \\(example: `10`, or `0` to disable\\)",
            "quote_ttl_seconds": "Enter quote TTL seconds \\(example: `90`\\)",
            "min_spread_bp": "Enter minimum spread in bps \\(example: `2`\\)",
            "max_spread_bp": "Enter maximum spread in bps \\(example: `20`\\)",
            "vol_sensitivity": "Enter volatility sensitivity \\(example: `0\\.02`\\)",
            "grid_reset_threshold_pct": "Enter GRID reset threshold % \\(example: `0\\.8`\\)",
            "grid_reset_timeout_seconds": "Enter GRID reset timeout seconds \\(example: `120`\\)",
            "rgrid_spread_bp": "Enter RGRID spread in bps \\(example: `10`\\)",
            "rgrid_stop_loss_pct": "Enter RGRID PnL stop loss % of margin \\(example: `0\\.8`\\)",
            "rgrid_take_profit_pct": "Enter RGRID PnL take profit % of margin \\(example: `1\\.2`\\)",
            "rgrid_reset_threshold_pct": "Enter RGRID reset threshold % \\(example: `1\\.0`\\)",
            "rgrid_reset_timeout_seconds": "Enter RGRID reset timeout seconds \\(example: `120`\\)",
            "rgrid_discretion": "Enter RGRID discretion \\(example: `0\\.06`\\)",
            "dgrid_trend_on_variance_ratio": "Enter DGRID trend switch variance ratio \\(example: `1\\.25`\\)",
            "dgrid_range_on_variance_ratio": "Enter DGRID range switch variance ratio \\(example: `1\\.15`\\)",
            "dgrid_spread_bp": "Enter DGRID spread in bps \\(example: `8`\\)",
            "dgrid_min_spread_bp": "Enter DGRID minimum spread in bps \\(example: `2`\\)",
            "dgrid_max_spread_bp": "Enter DGRID maximum spread in bps \\(example: `50`\\)",
            "dgrid_short_window_points": "Enter DGRID short volatility window points \\(example: `4`\\)",
            "dgrid_long_window_points": "Enter DGRID long volatility window points \\(example: `12`\\)",
            "rgrid_stop_pct": "Enter RGRID stop distance % of price \\(`0` \\= auto, 2 × step; example: `0\\.5`\\)",
            "rgrid_trail_pct": "Enter RGRID trailing\\-stop distance % of price \\(`0` \\= auto, 2 × step; example: `0\\.5`\\)",
            "dgrid_trend_drift_pct": "Enter DGRID trend drift % over the long window \\(`0` \\= off; example: `0\\.3`\\)",
            "dgrid_flip_confirm_ticks": "Enter DGRID flip confirm ticks \\(example: `2`\\)",
            "session_margin_usd": "Enter session margin in USD \\(per\\-cycle notional, example: `500`\\)",
            "target_volume_usd": "Enter target cumulative volume in USD \\(example: `25000`\\)",
            "mm_leverage_override": "Enter leverage \\(1 – pair max; position size \\= margin × leverage, example: `5`\\)",
            "mm_duration_minutes": "Enter run duration in minutes \\(hard cap for Mid/D\\-Grid; a target for Grid/R\\-Grid, example: `60`; `0` runs until you stop it\\)",
            "twap_pause_move_bp": "Enter fast\\-move pause threshold in bp per cycle \\(0 \\= off; pauses re\\-quoting when price jumps more, example: `200` \\= 2%\\)",
            "fixed_margin_usd": "Enter per\\-leg size in USD \\(example: `100`\\)",
            "dn_hold_seconds": "Enter *minimum* hold in seconds \\(60 – 86400; example: `3600` for 1h\\)\\. After this, the hedge stays open while funding is favorable and closes on a funding flip\\.",
            "dn_cycles": "Enter how many open→hold→close cycles to run \\(example: `3`\\)",
        }
        if field == "mm_leverage_override":
            _lev_product = str(
                context.user_data.get(f"strategy_pair:{strategy_id}", "BTC") or "BTC"
            ).upper()
            _lev_user = get_user(telegram_id)
            _lev_net = _lev_user.network_mode.value if _lev_user else "mainnet"
            _lo, _hi = _leverage_bound(_lev_product, _lev_net)
            help_text["mm_leverage_override"] = (
                f"Enter leverage for {escape_md(_lev_product)} "
                f"\\(1 – {_hi}; position size \\= margin × leverage, example: `5`\\)"
            )
        if strategy_id in ("mid", "dn", "vol") and field == "tp_pct":
            help_text[field] = "Enter take profit % \\(example: `1\\.2`, or `0` to disable\\)"
        if strategy_id in ("mid", "dn") and field == "sl_pct":
            help_text[field] = "Enter stop loss % \\(example: `0\\.7`, or `0` to disable\\)"
        await _edit_loc(query,
            f"✏️ *Custom {escape_md(field)}*\n\n"
            f"{help_text.get(field, 'Enter value')}\n\n"
            "Your next message will be used as this value\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=back_kb(f"strategy:config_section:{strategy_id}:{section}"),
        )
    elif action == "activate":
        context.user_data["active_setup"] = strategy_id
        await _edit_loc(query, 
            f"✅ Active setup is now *{escape_md(strategy_id.upper())}*\\.\n\n"
            "Next: open Buy/Long or Sell/Short and execute with preview\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
        )
    elif action in ("start", "startok") and len(parts) >= 4:
        # PREVIEW-NETWORK-BIND: Start / "Agree & Start" carry the network their
        # card was rendered on (settings are per network, so a card from the
        # other network showed settings this run would not use).
        start_data, card_network = unbind_cb(data)
        parts = start_data.split(":")
        if len(parts) < 4:
            return  # malformed: no product once the network tag is removed
        strategy_id = parts[2]
        product = str(parts[3] or "").upper()
        # VOL-FEE-AGREEMENT (2026-07-31): "startok" is the same start path,
        # re-entered after the user accepted the fee estimate. Sharing this
        # branch means the agreement gate sits BEHIND every existing preflight
        # (onboarding, wallet, collateral) instead of duplicating it.
        fee_agreed = action == "startok"
        start_direction = "long"
        if strategy_id == "vol" and len(parts) >= 5:
            start_direction = "short" if str(parts[4]).lower() == "short" else "long"
        if strategy_id not in supported:
            return
        current_network = await active_network(telegram_id)
        # The retired Alpha Agent ("bro") has nothing to bind: start_user_bot
        # refuses "bro" unconditionally, so this branch can never start a run
        # on any network. Its dashboard (bro_action_kb) still renders an
        # untagged "strategy:start:bro:MULTI"; answer it as before, on the
        # current network, rather than with an "out of date" refusal that a
        # re-tap of the same dashboard could never clear.
        bro_retired = strategy_id == "bro" and current_network is not None
        if not bro_retired and not same_network(card_network, current_network):
            await refuse_query(
                query,
                kind=f"strategy_{action}",
                built=card_network,
                current=current_network,
                telegram_id=telegram_id,
                reply_markup=back_kb(f"strategy:preview:{strategy_id}"),
            )
            return
        network = current_network if bro_retired else card_network
        vm = _vol_market_pref(context) if strategy_id == "vol" else None
        available_pairs = _strategy_available_products(strategy_id, network, vm)
        allowed_pairs = set(available_pairs)
        if product not in allowed_pairs:
            vkb_err = _vol_market_pref(context) if strategy_id == "vol" else "perp"
            await _edit_loc(
                query,
                f"⚠️ {escape_md(product)} is not currently available on {escape_md(network)}\\.\nPlease pick another asset\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=strategy_action_kb(
                    strategy_id,
                    available_pairs[0],
                    list(available_pairs),
                    vol_market=vkb_err,
                    network=network,
                ),
            )
            return
        if not is_new_onboarding_complete(telegram_id):
            await _edit_loc(query, 
                "⚠️ Complete setup first \\(language \\+ accept terms\\)\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("▶ Complete setup", callback_data="onboarding:resume")],
                    [InlineKeyboardButton("Exit", callback_data="nav:main")],
                ]),
            )
            return
        wallet_ready, wallet_msg = ensure_active_wallet_ready(telegram_id)
        if not wallet_ready:
            await _edit_loc(query, 
                f"⚠️ {escape_md(wallet_msg)}",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=back_kb(),
            )
            return
        settings = _get_user_settings(telegram_id, context)
        from src.nadobro.handlers.messages import execute_action_directly
        strategy_conf = (settings.get("strategies", {}) or {}).get(strategy_id, {}) or {}
        strategy_leverage = 1 if strategy_id == "vol" else settings.get("default_leverage", 3)
        if strategy_id == "dn":
            strategy_leverage = max(1, min(float(strategy_leverage), 5))
        if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
            # The user's own leverage when they picked one (capped at the live
            # pair maximum — a saved value may predate an asset change), else the
            # 5x default. No longer the pair maximum.
            from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage
            try:
                from src.nadobro.config import get_product_max_leverage as _gpml
                _pair_max = float(_gpml(product, network=network))
            except Exception:
                _pair_max = None
            strategy_leverage = resolve_mm_session_leverage(strategy_conf, _pair_max)
        wallet_usdt_pf = None
        ro = get_user_readonly_client(telegram_id)
        if ro:
            try:
                b = ro.get_balance() or {}
                if b.get("exists"):
                    wallet_usdt_pf = float((b.get("balances") or {}).get(0, 0) or 0.0)
                    if wallet_usdt_pf == 0:
                        wallet_usdt_pf = float((b.get("balances") or {}).get("0", 0) or 0.0)
            except Exception:
                pass
        mm_budget_ok, mm_collateral_budget, mm_required_min_collateral, mm_min_order_notional, mm_max_quotes_est, mm_margin_per_quote_est = _mm_cycle_budget_preflight(
            strategy_id, strategy_conf, float(strategy_leverage or 1.0), wallet_usdt=wallet_usdt_pf
        )
        if not mm_budget_ok:
            vkb_block = _vol_market_pref(context) if strategy_id == "vol" else "perp"
            await _edit_loc(
                query,
                "⚠️ *Cannot start strategy*\n\n"
                "Collateral is below the estimated minimum for one venue\\-sized resting quote\\.\n"
                f"Each quote still carries roughly *{escape_md(f'${mm_min_order_notional:,.2f}')}* notional \\(exchange floor\\)\\.\n"
                f"Configured collateral cap: *{escape_md(f'${mm_collateral_budget:,.2f}')}*\n"
                f"Estimated margin per quote \\(\\~{escape_md(f'{strategy_leverage:.0f}x')}\\): "
                f"*{escape_md(f'${mm_margin_per_quote_est:,.2f}')}* \\(incl\\. safety buffer\\)\n"
                f"Need at least: *{escape_md(f'${mm_required_min_collateral:,.2f}')}*\n\n"
                "Deposit USDT, raise configured margin, or pick a product with a lower minimum order size\\.",
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=strategy_action_kb(
                    strategy_id,
                    product,
                    list(available_pairs),
                    vol_market=vkb_block,
                    network=network,
                ),
            )
            return
        vol_m = _vol_market_pref(context) if strategy_id == "vol" else "perp"
        if strategy_id == "vol" and vol_m == "spot":
            start_direction = "long"
        # What the stop and target on the Volume card are worked out from.
        _vol_exits = {"margin_usd": _vol_run_margin_usd(strategy_conf),
                      "tp_pct": float((strategy_conf or {}).get("tp_pct") or 0.0)}
        # Charges gate: the Volume Bot trades taker on both legs, so fees are
        # a real, quantifiable cost the user must see and accept BEFORE any
        # order is placed. Everything above (onboarding, wallet, collateral)
        # has already passed, so this card is the last thing before the start.
        if strategy_id == "vol" and not fee_agreed:
            vol_est = await run_blocking(
                _vol_fee_estimate, telegram_id, product, network
            )
            _vol_sl = float((strategy_conf or {}).get("sl_pct") or 0.0)
            # CONSENT INTEGRITY: remember exactly what this card quoted. The
            # callback carries only the product, so without this a settings
            # change between rendering and tapping would start the run on
            # numbers the user never saw — and the ack record would rewrite
            # itself to match, destroying the audit trail too.
            context.user_data["vol_fee_quote"] = _vol_fee_quote_key(
                vol_est, _vol_sl, network=network, **_vol_exits)
            await _edit_loc(
                query,
                _vol_fee_agreement_text(vol_est, product, network, sl_pct=_vol_sl, **_vol_exits),
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        "✅ Agree & Start",
                        callback_data=bind_cb(f"strategy:startok:vol:{product}", network),
                    )],
                    [InlineKeyboardButton(
                        "◀ Back", callback_data="strategy:preview:vol",
                    )],
                ]),
            )
            return
        if strategy_id == "vol" and fee_agreed:
            # Re-quote and compare against what the card actually showed. Any
            # drift (margin, target, rate, stop) means this consent was given
            # for different charges — re-render and make the user agree again
            # rather than trade on numbers they never saw.
            _live_est = await run_blocking(
                _vol_fee_estimate, telegram_id, product, network
            )
            _live_sl = float((strategy_conf or {}).get("sl_pct") or 0.0)
            _live_key = _vol_fee_quote_key(_live_est, _live_sl, network=network, **_vol_exits)
            if context.user_data.get("vol_fee_quote") != _live_key:
                context.user_data["vol_fee_quote"] = _live_key
                await _edit_loc(
                    query,
                    "⚠️ *Your settings changed since this quote\\.*\n\n"
                    + _vol_fee_agreement_text(
                        _live_est, product, network, sl_pct=_live_sl, **_vol_exits
                    ),
                    parse_mode=ParseMode.MARKDOWN_V2,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(
                            "✅ Agree & Start",
                            callback_data=bind_cb(f"strategy:startok:vol:{product}", network),
                        )],
                        [InlineKeyboardButton(
                            "◀ Back", callback_data="strategy:preview:vol",
                        )],
                    ]),
                )
                return
            # AUDIT-VOL-2026-07-31 F8: the start result arrives as a NEW
            # message, so the fee card and its "Agree & Start" button stay
            # live. Re-tapping later re-reads settings and could start with a
            # margin/target the user never saw quoted. Strip the keyboard so
            # the consent is single-use.
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001  # policy: degrade-ok(cosmetic; consent already captured)
                pass
            # Record what was agreed to, against the SAME inputs the run uses.
            try:
                _ack_est = await run_blocking(
                    _vol_fee_estimate, telegram_id, product, network
                )
                await run_blocking(_vol_record_fee_ack, telegram_id, _ack_est)
            except Exception:  # noqa: BLE001  # policy: degrade-ok(audit stamp only; never block a consented start)
                logger.warning("vol fee-ack persist failed", exc_info=True)
        start_payload = {
            "type": "start_strategy",
            "strategy": strategy_id,
            "product": product,
            "leverage": strategy_leverage,
            "slippage_pct": settings.get("slippage", 1),
            "direction": start_direction,
        }
        if strategy_id == "vol":
            start_payload["vol_market"] = vol_m
        await execute_action_directly(query, context, telegram_id, start_payload)
    elif action == "status":
        # Same merged dashboard as /status (Refresh/Stop) whether opened from
        # strategy cards (GRID/RGRID/DGRID/MID/DN/VOL/BRO) or commands.
        body, merged_kb = await build_status_dashboard_parts(telegram_id)
        await _edit_loc(
            query,
            body,
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=merged_kb,
        )
    elif action == "stop":
        ok, msg = await run_blocking(stop_user_bot, telegram_id, True)
        body, merged_kb = await build_status_dashboard_parts(telegram_id)
        prefix = "🛑" if ok else "⚠️"
        await _edit_loc(
            query,
            "{body}\n\n{prefix} {msg}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=merged_kb,
            body=body,
            prefix=prefix,
            msg=escape_md(msg),
        )


def _mm_cycle_budget_preflight(
    strategy_id: str,
    strategy_conf: dict,
    leverage: float,
    *,
    wallet_usdt: float | None = None,
) -> tuple[bool, float, float, float, int, float]:
    """MM grid family: collateral vs estimated margin per venue-sized quote.

    Returns
        ok, collateral_budget, required_min_collateral_1q, min_order_notional,
        max_resting_quotes_est, margin_per_quote_est
    """
    if strategy_id not in ("grid", "rgrid", "dgrid", "mid"):
        return True, 0.0, 0.0, 0.0, 0, 0.0

    from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD, estimate_mm_quote_capacity

    margin_usd = max(0.0, float(strategy_conf.get("notional_usd", 100.0) or 0.0))
    cycle_cfg = max(0.0, float(strategy_conf.get("cycle_notional_usd", margin_usd) or 0.0))
    collateral_cfg = max(cycle_cfg, margin_usd)
    if wallet_usdt is not None and float(wallet_usdt) > 0:
        collateral_budget = min(collateral_cfg, float(wallet_usdt))
    else:
        collateral_budget = collateral_cfg

    min_order_notional = max(
        1.0,
        float(strategy_conf.get("min_order_notional_usd") or DEFAULT_MIN_ORDER_NOTIONAL_USD),
    )
    try:
        max_open_orders = int(strategy_conf.get("max_open_orders", 6) or 6)
    except (TypeError, ValueError):
        max_open_orders = 6
    max_open_orders = max(1, max_open_orders)

    lev = max(1.0, float(leverage or 1.0))
    cap = estimate_mm_quote_capacity(
        collateral_budget,
        min_order_notional,
        lev,
        max_open_orders=max_open_orders,
    )
    max_q = int(cap["max_resting_quotes"])
    margin_per = float(cap["margin_per_quote_est_usd"])
    required_min = float(cap["min_collateral_1_quote_usd"])
    ok = max_q >= 1
    return ok, collateral_budget, required_min, min_order_notional, max_q, margin_per


def _default_sl_pct(strategy: str) -> float:
    """The strategy's own registry default session SL (% of margin) — the card's
    fallback when a conf lacks the key, so a card never shows a different default
    than the engine starts with (grid family 5%, Mid 0.5%)."""
    from src.nadobro.strategy.strategy_registry import SETTINGS_STRATEGY_DEFAULTS

    try:
        return float(SETTINGS_STRATEGY_DEFAULTS.get(str(strategy or "").lower(), {}).get("sl_pct", 0.5))
    except (TypeError, ValueError):
        return 0.5


def _fmt_strategy_config_text(strategy: str, conf: dict, network: str) -> str:
    if strategy == "vol":
        tp_pct = float(conf.get("tp_pct", 0.0))
        sl_pct = float(conf.get("sl_pct", 1.0))
        direction = "SHORT" if str(conf.get("vol_direction", "long")).lower() == "short" else "LONG"
        return (
            "⚙️ *VOL*\n\n"
            f"Mode: *{escape_md(network.upper())}*\n"
            f"Fixed margin: *{escape_md('$100.00')}* · Fixed leverage: *{escape_md('1x')}*\n"
            f"Direction: *{escape_md(direction)}*\n"
            "Entry: *Limit @ mid* · Exit: *Market close after 60s from fill*\n"
            f"Session TP/SL: *{escape_md(f'{tp_pct:.2f}%/{sl_pct:.2f}%')}* of fixed margin\n\n"
            "Use controls below to change direction or TP/SL only\\."
        )

    notional = float(conf.get("notional_usd", 100.0))
    spread_bp = float(conf.get("spread_bp", 5.0))
    if strategy == "rgrid":
        spread_bp = float(conf.get("rgrid_spread_bp", conf.get("grid_spread_bp", spread_bp)))
    interval_seconds = int(conf.get("interval_seconds", 60))
    tp_pct = float(conf.get("tp_pct", 1.0))
    sl_pct = float(conf.get("sl_pct", _default_sl_pct(strategy)))
    base = (
        f"⚙️ *{escape_md(strategy.upper())}*\n\n"
        f"Mode: *{escape_md(network.upper())}*\n"
        f"Margin: *{escape_md(f'${notional:,.2f}')}* · Spread: *{escape_md(f'{spread_bp:.1f} bp')}*\n"
        f"Interval: *{escape_md(f'{interval_seconds}s')}*"
    )
    if strategy != "rgrid":
        base += f" · TP/SL: *{escape_md(f'{tp_pct:.2f}%/{sl_pct:.2f}%')}*"
    base += "\n\n"
    extra = ""
    if strategy == "rgrid":
        grid_sl = float(conf.get("rgrid_stop_loss_pct", conf.get("grid_stop_loss_pct", sl_pct)))
        grid_tp = float(conf.get("rgrid_take_profit_pct", conf.get("grid_take_profit_pct", tp_pct)))
        grid_discretion = float(conf.get("rgrid_discretion", conf.get("grid_discretion", 0.06)))
        reset_threshold = float(conf.get("rgrid_reset_threshold_pct", conf.get("grid_reset_threshold_pct", 0.2)))
        reset_timeout = int(conf.get("rgrid_reset_timeout_seconds", conf.get("grid_reset_timeout_seconds", 120)))
        spread_hint = "Reverse breakout width"
        extra = (
            f"Reverse Levels: *{escape_md(str(int(conf.get('levels', 4))))}* \\| "
            f"Spread mode: *{escape_md(spread_hint)}*\n"
            f"PnL SL/TP: *{escape_md(f'{grid_sl:.2f}% / {grid_tp:.2f}%')}* \\| "
            f"Reset: *{escape_md(f'{reset_threshold:.2f}% / {reset_timeout}s')}*\n"
            f"Discretion: *{escape_md(f'{grid_discretion:.2f}')}*\n\n"
        )
    elif strategy == "dgrid":
        trend_on = float(conf.get("dgrid_trend_on_variance_ratio", 1.25))
        range_on = float(conf.get("dgrid_range_on_variance_ratio", 1.15))
        dgrid_spread = float(conf.get("dgrid_spread_bp", conf.get("spread_bp", 8.0)))
        extra = (
            f"Auto phase: *GRID ⇄ RGRID* \\| Variance: *{escape_md(f'{range_on:.2f} / {trend_on:.2f}')}*\n"
            f"Spread: *{escape_md(f'{dgrid_spread:.1f} bp')}*\n\n"
        )
    elif strategy == "grid":
        threshold = f"{float(conf.get('threshold_bp', 12.0)):.1f} bp"
        close_offset = f"{float(conf.get('close_offset_bp', 24.0)):.1f} bp"
        ref_mode = str(conf.get("reference_mode", "ema_fast")).upper()
        bias = str(conf.get("directional_bias", "neutral")).upper()
        cycle_notional = float(conf.get("cycle_notional_usd", notional))
        inv_soft = float(conf.get("inventory_soft_limit_usd", notional * 0.6))
        quote_ttl = int(conf.get("quote_ttl_seconds", 90))
        min_spread = float(conf.get("min_spread_bp", 2.0))
        vol_sensitivity = float(conf.get("vol_sensitivity", 0.02))
        extra = (
            f"Move to quote: *{escape_md(threshold)}* · Close offset: *{escape_md(close_offset)}*\n"
            f"Ref: *{escape_md(ref_mode)}* · Bias: *{escape_md(bias)}*\n"
            f"Per\\-cycle budget: *{escape_md(f'${cycle_notional:,.0f}')}*\n"
            f"Inventory limit: *{escape_md(f'${inv_soft:,.0f}')}* · Quote TTL: *{escape_md(f'{quote_ttl}s')}*\n"
            f"Min spread: *{escape_md(f'{min_spread:.1f} bp')}* · Vol: *{escape_md(f'{vol_sensitivity:.3f}')}*\n\n"
        )
    elif strategy == "dn":
        auto_close = "ON" if float(conf.get("auto_close_on_maintenance", 1) or 0) >= 0.5 else "OFF"
        leg_size = float(conf.get("fixed_margin_usd", conf.get("notional_usd", 100.0)) or 100.0)
        hold_s = int(conf.get("dn_hold_seconds", 3600) or 3600)
        cycles = int(conf.get("dn_cycles", 1) or 1)
        drift_pct = float(conf.get("dn_max_drift_pct", 5.0) or 5.0)
        extra = (
            "Hedge model: *Spot long \\+ 1x perp short* \\(BTC, ETH, QQQ, SPY…\\)\n"
            f"Size \\(per leg\\): {_leg_size_display(leg_size, str(conf.get('product') or ''), network)} · "
            f"Hold: *{escape_md(_fmt_hold_duration(hold_s))}* · Cycles: *{escape_md(str(cycles))}*\n"
            f"Hedge drift gate: *{escape_md(f'{drift_pct:.1f}%')}*\n"
            f"Auto\\-close on maintenance: *{escape_md(auto_close)}*\n\n"
        )
    return base + extra + "Use presets or set custom values below\\."


def _strategy_config_default_section(strategy: str) -> str:
    return "risk" if strategy == "vol" else "setup"


# Buttons an old card may still carry -> the tab to redraw. The Max Spread bounded an
# auto-spread no Grid or D-Grid run can reach (config-grid-spread-band-dead).
_REMOVED_FIELDS = {("grid", "max_spread_bp"): "execution", ("dgrid", "dgrid_max_spread_bp"): "regime"}


_NO_TREND_NOTE = (
    "⚠️ No trend phase on this market: it needs trigger orders, which are not available on "
    "isolated margin\\. The ranging ladder runs throughout\\.\n"
)


def _dgrid_no_triggers(conf: dict, network: str) -> bool:
    """The rule the start applies (bot_runtime records it on the run)."""
    from src.nadobro.strategy.venue_triggers import triggers_refused_on

    try:
        return bool(conf.get("product")) and triggers_refused_on(str(conf["product"]), network)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(no catalog -> the start says it)
        return False


def _strategy_config_sections(strategy: str) -> list[tuple[str, str]]:
    if strategy == "vol":
        # NO Direction tab. Vol is spot-only, and bot_runtime FORCE-SETS
        # vol_direction="long" for a spot market (bot_runtime.py:1089), so a
        # SHORT the user picked could never be honoured — the card would have
        # claimed SHORT while every run bought spot. Audit round 3: an
        # unhonourable control is worse than no control. Re-add this tab only
        # together with a vol market that can actually run short.
        return [("risk", "🛡 TP / SL")]
    if strategy == "grid":
        return [("setup", "⚙️ Core"), ("execution", "📐 Spread"), ("risk", "🛡 Risk")]
    if strategy == "rgrid":
        # Exits = the trigger Reverse Grid's protective stop + trailing stop (the
        # one venue reduce-only order that is both its stop-loss and take-profit).
        # The old "Soft Reset" tab (reset threshold / discretion) drove the retired
        # maker controller only — the live trigger engine never read those keys.
        return [("setup", "⚙️ Core"), ("risk", "🛡 Risk"), ("exits", "🎯 Exits")]
    if strategy == "dgrid":
        return [("setup", "⚙️ Core"), ("regime", "⚡ Regime"), ("risk", "🛡 Risk")]
    if strategy == "mid":
        # Mid Mode is intentionally lean (Tread parity): Core (margin/spread/levels)
        # + Risk (TP/SL). No regime, no momentum, no soft-reset, no anchor.
        return [("setup", "⚙️ Core"), ("risk", "🛡 Risk")]
    if strategy == "dn":
        return [("setup", "⚙️ Core"), ("safety", "🛡 Safety")]
    return [("setup", "⚙️ Core")]


def _strategy_section_for_field(strategy: str, field: str) -> str:
    if strategy == "vol":
        return "risk"
    if strategy == "grid":
        if field in {"min_spread_bp", "max_spread_bp", "grid_reset_threshold_pct"}:
            return "execution"
        if field in {"cycle_notional_usd", "inventory_soft_limit_usd", "session_notional_cap_usd"}:
            return "risk"
        return "setup"
    if strategy == "rgrid":
        if field in {"rgrid_stop_pct", "rgrid_trail_pct",
                     "rgrid_reset_threshold_pct", "rgrid_reset_timeout_seconds", "rgrid_discretion"}:
            return "exits"
        if field in {"rgrid_stop_loss_pct", "rgrid_take_profit_pct"}:
            return "risk"
        return "setup"
    if strategy == "dgrid":
        if field.startswith("dgrid_"):
            return "regime"
        if field in {"rgrid_stop_loss_pct", "rgrid_take_profit_pct", "tp_pct", "sl_pct",
                     "rgrid_stop_pct", "rgrid_trail_pct"}:
            return "risk"
        return "setup"
    if strategy == "mid":
        if field in {
            "tp_pct", "sl_pct", "rgrid_stop_loss_pct", "rgrid_take_profit_pct",
            "inventory_soft_limit_usd", "inventory_hard_limit_usd",
            "expected_budget_usd",
        }:
            return "risk"
        return "setup"
    if strategy == "dn":
        return "safety" if field in {"auto_close_on_maintenance", "dn_max_drift_pct", "sl_pct", "tp_pct"} else "setup"
    return "setup"


def _fmt_hold_duration(seconds: int) -> str:
    """Human-friendly hold duration: 3600 -> '1h', 21600 -> '6h', 5400 -> '90m'."""
    s = max(0, int(seconds or 0))
    if s and s % 3600 == 0:
        return f"{s // 3600}h"
    if s and s % 60 == 0:
        return f"{s // 60}m"
    return f"{s}s"


def _strategy_config_menu_text(strategy: str, conf: dict, network: str) -> str:
    titles = {
        "grid": "GRID",
        "rgrid": "Reverse GRID",
        "dgrid": "Dynamic GRID",
        "mid": "Mid Mode",
        "dn": "Delta Neutral",
        "vol": "Volume Bot",
    }
    return (
        f"⚙️ *{escape_md(titles.get(strategy, strategy.upper()))} Advanced*\n\n"
        f"Mode: *{escape_md(network.upper())}*\n\n"
        "Choose one section below to edit\\. This keeps the setup clean and focused\\."
    )


def _strategy_config_menu_kb(strategy: str):
    rows = []
    section_buttons = [
        InlineKeyboardButton(label, callback_data=f"strategy:config_section:{strategy}:{section}")
        for section, label in _strategy_config_sections(strategy)
    ]
    for i in range(0, len(section_buttons), 2):
        rows.append(section_buttons[i:i + 2])
    rows.append([InlineKeyboardButton("◀ Back", callback_data=f"strategy:preview:{strategy}")])
    return InlineKeyboardMarkup(rows)


def _mm_effective_leverage(conf: dict) -> float:
    """The leverage the ENGINE will deploy at — resolved by the engine's own
    helper rather than mirrored, so the card cannot drift from it.

    This used to be a hand-written "override wins, else 3x" copy, and it was
    wrong in both directions (CARD-LEV-DIVERGE, self-review 2026-08-07). The
    engine resolves ``mm_leverage_override`` -> session ``leverage`` -> 1x, and
    for grid/rgrid/dgrid the start path sets that session ``leverage`` to the
    PAIR MAX. On BTC (50x) the card therefore priced every size at 3x: it showed
    a $75 step where the engine deployed $306.98, and — because the step cap is
    computed from the same number — it reported "not capped" on a run the engine
    was capping. The whole stop-headroom warning was blind to the real size.

    ``_conf_for_card`` injects ``leverage`` with the value the start path will
    resolve, so a card rendered BEFORE the run agrees with the run.
    """
    from src.nadobro.strategy.engine_runtime import _effective_leverage

    return _effective_leverage(conf, 1.0)


def _next_start_note(field: str, value: object = None, running: dict | None = None) -> str:
    """Say so when the change just made is one the current run does not take.

    ``running`` is ``engine_runtime.running_terms``: the terms of the live run, or None."""
    from src.nadobro.strategy.engine_runtime import edit_waits_for_next_start

    if field not in ("mm_duration_minutes", "participation_preset") and not edit_waits_for_next_start(
            field, value, running):
        return ""
    return "\n\n" + _loc_fmt("ℹ️ This change applies from the next Start\\.")


def _pair_max_leverage(product: str | None, network: str | None) -> float | None:
    """The pair's leverage ceiling, or None when there is no pair or no answer.
    Never asked for a missing pair: the lookup answers 1x for an unknown name."""
    if not product:
        return None
    try:
        from src.nadobro.config import get_product_max_leverage as _gpml

        return max(1.0, float(_gpml(str(product), network=network)))
    except Exception:  # noqa: BLE001  # policy: degrade-ok(unknown cap -> no cap shown)
        return None


def _start_leverage_for_card(
    settings: dict, strategy_id: str, product: str | None, network: str | None,
) -> float:
    """The session leverage the START path will hand the engine.

    Mirrors the resolution in the ``preview`` branch (the value that becomes
    ``state["leverage"]``, which is what ``_effective_leverage`` reads): vol is
    always 1x, dn is clamped to 5x, grid/rgrid/dgrid/mid deploy at the user's own
    ``mm_leverage_override`` when selected and otherwise at the 5x default
    (``strategy_registry.resolve_mm_session_leverage``); everything else takes
    the user's ``default_leverage``. Kept next to
    ``_mm_effective_leverage`` so the two stay in step.

    Cache-first: ``get_product_max_leverage`` reads the product catalog, the same
    synchronous call the start branch already makes on a tap, and any failure
    degrades to ``default_leverage`` rather than blocking the card.
    """
    if strategy_id == "vol":
        return 1.0
    try:
        default_lev = float(settings.get("default_leverage", 3) or 3)
    except (TypeError, ValueError):
        default_lev = 3.0
    if strategy_id == "dn":
        return max(1.0, min(default_lev, 5.0))
    if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
        from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage

        strategy_cfg = settings.get("strategies", {}).get(strategy_id, {}) or {}
        return resolve_mm_session_leverage(strategy_cfg, _pair_max_leverage(product, network))
    return max(1.0, default_lev)


def rgrid_trigger_plan(conf: dict, sl_pct_val: float, *, spread_key: str = "rgrid_spread_bp"):
    """The trigger Reverse Grid's WHOLE plan (step / rungs per side / stop /
    trail / per-rung size) for ``conf`` — from ``engine_runtime.
    revgrid_plan_from_settings``, the very function ``_map_revgrid_config`` uses,
    so the card and the engine derive one plan. ``spread_key`` lets D-Grid's card
    describe its trend phase from ``dgrid_spread_bp`` the way the mapper does.
    """
    from decimal import Decimal

    from src.nadobro.strategy.engine_runtime import revgrid_plan_from_settings

    deploy_margin = _effective_margin_usd(conf)
    lev = max(1.0, float(_mm_effective_leverage(conf)))
    levels = max(1, int(float(conf.get("levels", 4) or 4)))
    band_bp = float(conf.get(spread_key, conf.get("spread_bp", 10.0)) or 10.0)
    return revgrid_plan_from_settings(
        dict(conf),
        levels=levels,
        deployed=deploy_margin * lev,
        spread_frac=Decimal(str(band_bp / 10000.0)) if band_bp > 0 else Decimal("0.001"),
        sl_pct=max(0.0, float(sl_pct_val)),
        leverage=int(lev),
    )


def rgrid_step_plan(conf: dict, sl_pct_val: float):
    """The per-break size R-Grid will actually trade, and why.

    Uses the SAME pure math the engine mapping uses
    (:mod:`src.nadobro.quant.rgrid_sizing`), so the card can never quote a size
    the strategy does not place. Lazy import: handlers/ has no module-level edge
    to quant/ (tests/lint/test_architecture_layers.py).

    Routed like the engine: under the trigger flag the size is the trigger
    ladder's (15bp step floor, 12-rung cap, exits derived from the step) — the
    legacy maker geometry below quoted $186.57/rung where the engine placed
    $119.62 on the 2026-08-30 prod config.
    """
    from decimal import Decimal

    from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
    from src.nadobro.quant.rgrid_sizing import resolve_step_quote, step_band_frac
    from src.nadobro.strategy.engine_runtime import revgrid_trigger_enabled
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    if revgrid_trigger_enabled():
        plan = rgrid_trigger_plan(conf, sl_pct_val)
        rail_margin = session_margin_usd(conf) or _effective_margin_usd(conf)
        return rail_margin, plan.sizing

    # TWO different bases, on purpose — mixing them is what the 2026-08-06 audit
    # caught. Deployment is cycle-first (what the engine actually trades); the stop
    # budget is notional-first (what the session rail measures its % against).
    deploy_margin = _effective_margin_usd(conf)
    rail_margin = session_margin_usd(conf) or deploy_margin
    levels = max(1, int(float(conf.get("levels", 4) or 4)))
    # The same band engine_runtime derives (spread_bp -> fraction, 10bp default),
    # so the card's cap matches the engine's on the price bound too.
    _band_bp = float(conf.get("rgrid_spread_bp", conf.get("spread_bp", 10.0)) or 10.0)
    _band = Decimal(str((_band_bp / 10000.0) if _band_bp > 0 else 0.001))
    # The PRICE bound must use the distance to R-Grid's own exit, not the entry
    # band — the same `exit_band_frac` the engine mapping passes. This is what the
    # docstring's "can never quote a size the strategy does not place" promise
    # rests on: with the raw band the card quoted $319.77 where the engine placed
    # $215.89, and suppressed the "stop too tight" warning exactly when it applied.
    # Reset mirrors the mapper's own default, max(0.2%, 2 x spread).
    _reset_pct = float(conf.get(
        "rgrid_reset_threshold_pct",
        conf.get("grid_reset_threshold_pct",
                 conf.get("reset_threshold_pct", max(0.2, 2.0 * float(_band) * 100))),
    ) or 0.0)
    return rail_margin, resolve_step_quote(
        deployed_quote=deploy_margin * _mm_effective_leverage(conf),
        levels=levels,
        stop_budget_usd=rail_margin * max(0.0, sl_pct_val) / 100.0,
        min_step_usd=DEFAULT_MIN_ORDER_NOTIONAL_USD,
        band_frac=step_band_frac(_band, Decimal(str(_reset_pct)) / Decimal(100)),
    )


def rgrid_stop_headroom(conf: dict, sl_pct_val: float) -> dict:
    """How much room the session stop leaves R-Grid to trade, AFTER the step cap.

    SL/TP are % of MARGIN and the rail judges live PnL NET of fees, so the real
    question is not "is 1% a sensible stop" but "how many round trips fit inside 1%
    of my margin before the stop fires on costs alone". The engine caps the step so
    at least ~3 do; this reports the resulting numbers and flags the one case the
    cap cannot fix.

    Costed at the TAKER round trip on purpose. R-Grid rests post-only quotes, so its
    real cost is lower — pricing the bound conservatively means the displayed
    headroom is a floor, never an overstatement.
    """
    from src.nadobro.strategy.engine_runtime import revgrid_trigger_enabled

    margin, plan = rgrid_step_plan(conf, sl_pct_val)
    budget = float(plan.stop_budget_usd)
    fee = float(plan.round_trip_cost)
    # Trigger ladder only: the worst-case cost of a FULL pyramid reaching the
    # ladder's own stop (move + fees) — what the stop-budget cap sizes against.
    # A floored plan can exceed the budget; the card must say so, not promise it fits.
    trig = rgrid_trigger_plan(conf, sl_pct_val) if revgrid_trigger_enabled() else None
    return {
        "margin": margin,
        "budget_usd": budget,
        "step_usd": float(plan.step),
        "uncapped_step_usd": float(plan.uncapped),
        "round_trip_usd": fee,
        "ratio": (fee / budget) if budget > 0 else 0.0,
        "round_trips": (budget / fee) if fee > 0 else float("inf"),
        "capped": bool(plan.capped),
        "floored": bool(plan.floored),
        "fees_exceed_budget": bool(plan.fees_exceed_budget),
        "levels": int(trig.levels) if trig is not None else 0,
        "pyramid_stop_usd": float(trig.pyramid_stop_cost) if trig is not None else 0.0,
        "pyramid_fits": bool(trig.pyramid_fits_budget) if trig is not None else True,
    }


def rgrid_rung_usd_text(rung_usd: float) -> str:
    """Per-rung notional as the card shows it. A rung at/near the venue minimum is
    rounded UP to a whole lot by the engine (RGRID-B1) — at most
    ``REVGRID_RUNG_ROUND_UP_MAX_FRAC`` over the plan, else refused — so label it
    instead of quoting a number the engine will not place exactly."""
    from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
    from src.nadobro.quant.rgrid_sizing import REVGRID_RUNG_ROUND_UP_MAX_FRAC

    frac = float(REVGRID_RUNG_ROUND_UP_MAX_FRAC)
    if 0 < rung_usd < float(DEFAULT_MIN_ORDER_NOTIONAL_USD) * (1.0 + frac):
        return f"${rung_usd:,.0f} (+≤{frac * 100:.0f}% lot rounding)"
    return f"${rung_usd:,.0f}"


def _rgrid_step_cap_note(conf: dict, sl_pct_val: float) -> str:
    """Explain a step that is smaller than margin x leverage / levels, or warn when
    even the venue-minimum step cannot fit inside the stop."""
    room = rgrid_stop_headroom(conf, sl_pct_val)
    if room["budget_usd"] <= 0:
        return (
            "\n\n⚠️ PnL stop disarmed — the step is NOT capped against a stop "
            "budget; only the net\\-exposure cap and take profit remain\\."
        )
    step = escape_md(f"${room['step_usd']:,.0f}")
    fee = escape_md(f"${room['round_trip_usd']:,.2f}")
    budget = escape_md(f"${room['budget_usd']:,.2f}")
    if room["floored"]:
        # The budget wanted a step SMALLER than the venue accepts, so the cap could
        # not finish the job. How bad that is depends on what is actually left.
        if room.get("fees_exceed_budget", room["ratio"] >= 1.0):
            return (
                f"\n\n🚨 *Stop too tight to trade\\.* The smallest step the venue "
                f"accepts \\({step}\\) costs {fee} per round trip — more than "
                f"your whole {budget} stop budget, so the session would stop out on "
                "fees alone whichever way price goes\\. The ladder *holds* \\(arms "
                "nothing\\) until you raise the PnL stop or add margin\\."
            )
        trips = escape_md(f"{room['round_trips']:.1f}")
        note = (
            f"\n\n⚠️ *Thin\\.* The step is already at the venue minimum \\({step}\\) "
            f"so it cannot be capped further: {fee} per round trip leaves only about "
            f"{trips} inside your {budget} stop budget\\. Raise the PnL stop or add "
            "margin for more room\\."
        )
        if not room.get("pyramid_fits", True):
            # The ladder's OWN stop no longer fits inside the session budget: the
            # PnL rail (the user's SL) is what ends a failed pyramid.
            cost = escape_md(f"${room['pyramid_stop_usd']:,.2f}")
            note += (
                f" A full {int(room.get('levels') or 0)}\\-rung pyramid stopped at the "
                f"ladder's own stop can cost up to {cost} \\(worst case\\), more than "
                "that budget — so your PnL stop, not the ladder's stop, will usually "
                "end a failed breakout, and the run stops there\\."
            )
        return note
    if room["capped"]:
        uncapped = escape_md(f"${room['uncapped_step_usd']:,.0f}")
        trips = escape_md(f"{room['round_trips']:.0f}")
        return (
            f"\n\n🛡 Step capped to *{step}* per break \\(from {uncapped}\\) so your "
            f"stop budget covers about {trips} round trips\\. Raise the PnL "
            "stop or lower leverage to trade larger steps\\."
        )
    return ""


def _mm_sizing_line(conf: dict) -> str:
    """'Leverage Nx -> Position $X (margin x lev)' + preset label for the Core
    card, so picking Tiny/Standard or a leverage button VISIBLY changes the card
    and the resulting position size (the #4 'nothing changes' fix)."""
    margin = _effective_margin_usd(conf)
    override = float(conf.get("mm_leverage_override", 0) or 0)
    eff_lev = _mm_effective_leverage(conf)
    deployed = margin * eff_lev
    preset = str(conf.get("mm_preset") or "").lower()
    preset_label = {"tiny": "Tiny Budget", "standard": "Standard", "turbo": "Turbo Volume"}.get(preset, "—")
    src = "preset/custom" if override >= 1 else "default"
    return (
        f"Leverage: *{escape_md(f'{eff_lev:.0f}x')}* \\({escape_md(src)}\\) \\| "
        f"Position: *{escape_md(f'${deployed:,.0f}')}* \\(margin×lev\\)\n"
        f"Preset: *{escape_md(preset_label)}*"
        + (f"\n{mismatch}" if (mismatch := _size_mismatch_note(conf).rstrip()) else "")
    )


def _effective_margin_usd(conf: dict) -> float:
    """The margin the ENGINE will actually use.

    map_strategy_config resolves ``cycle_notional_usd`` FIRST and only falls
    back to ``notional_usd``, so a user who taps a "Cycle $250" button gets $250
    deployed while every card kept printing the old Margin value. Same
    resolution order here keeps the card and the engine telling one story.
    """
    for key in ("cycle_notional_usd", "notional_usd"):
        try:
            value = float(conf.get(key) or 0.0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 100.0


def _fmt_run_duration(minutes: float) -> str:
    """Human run-duration label: 45 -> '45m', 120 -> '2h', 6000 -> '100h',
    90 -> '1h30m'."""
    try:
        total = int(round(float(minutes)))
    except (TypeError, ValueError):
        return "0m"
    if total <= 0:
        return "0m"
    hours, mins = divmod(total, 60)
    if hours and mins:
        return f"{hours}h{mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


def _run_duration_line(conf: dict, strategy: str) -> str:
    """Core-card line confirming the user's run duration and how it is enforced,
    so the setting is VISIBLE and honest: a HARD stop for Mid / D-Grid, a soft
    TARGET (keeps running) for Grid / R-Grid. 0/unset = runs until stopped.

    (The duration used to be silently clamped to the participation window — a
    100h request became ~30 min — so showing the real, honored value matters.)"""
    try:
        mins = float(conf.get("mm_duration_minutes") or 0.0)
    except (TypeError, ValueError):
        mins = 0.0
    if mins <= 0:
        return "Run: *until stopped*"
    # Source of truth for hard-cap vs soft-target lives in bot_runtime; lazy
    # import keeps the handler free of a load-time domain dependency.
    from src.nadobro.strategy.bot_runtime import _mm_duration_is_hard_cap

    kind = "hard stop" if _mm_duration_is_hard_cap(strategy) else "target, keeps running"
    return f"Run: *{escape_md(_fmt_run_duration(mins))}* \\({escape_md(kind)}\\)"


def _level_cap_note(fits: int, wanted: int, min_notional: float) -> str:
    """The card line for a ladder that has fewer rungs than the user asked for."""
    if fits >= wanted:
        return ""
    return (
        f"\n⚠️ Capped at *{escape_md(str(fits))}* of {escape_md(str(wanted))} levels "
        f"by the {escape_md(f'${min_notional:,.0f}')} venue minimum\\."
    )


def _band_cap_note(conf: dict, network: str, levels: int) -> str:
    """The same count ``engine_runtime._cap_grid_levels`` gives the classic ladder."""
    from src.nadobro.quant.ladder import max_levels

    try:
        from src.nadobro.venue.product_catalog import get_product_min_quote_notional_usd

        floor = float(get_product_min_quote_notional_usd(str(conf.get("product") or ""), network=network) or 0.0)
    except Exception:  # noqa: BLE001  # policy: degrade-ok(no catalog -> no cap preview)
        return ""
    fits = max_levels(_effective_margin_usd(conf) * _mm_effective_leverage(conf), floor)
    return _level_cap_note(max(1, fits), levels, floor) + _pov_size_note(conf)


def _pov_size_note(conf: dict) -> str:
    """POV sizes the ladder from market volume, which is only read at Start."""
    if str(conf.get("participation_preset") or "").lower() not in ("aggressive", "normal", "passive"):
        return ""
    return "\n" + _loc_fmt("ℹ️ POV is on: the run may use less than this size, and fewer levels\\.")


def _mid_spread_text(conf: dict, spread_bp: float) -> str:
    """Mid's spread as set and, when Aggressive or Passive changes it, as it runs."""
    from src.nadobro.quant.mid_market_making import resolve_mid_execution_profile

    runs = spread_bp * resolve_mid_execution_profile(conf.get("mid_execution_mode")).spread_multiplier
    if abs(runs - spread_bp) < 0.05:
        return f"{spread_bp:+.1f} bp"
    from src.nadobro.i18n import localize_text

    return localize_text("{spread} bp (runs at {step} bp in this mode)").format(
        spread=f"{spread_bp:+.1f}", step=f"{runs:+.1f}")


def _mid_size_share(conf: dict) -> float:
    """The part of the deployed size Mid quotes per side: Passive uses less, and
    ``engine_runtime._cap_mid_order_to_deployment`` never lets a mode use more."""
    from src.nadobro.quant.mid_market_making import resolve_mid_execution_profile

    return min(1.0, resolve_mid_execution_profile(conf.get("mid_execution_mode")).size_multiplier)


def _ladder_line(conf: dict, size_share: float = 1.0) -> str:
    """'Levels: N x $S each | Curve: FLAT' for the laddered quoters.

    Shows the PER-LEVEL size because that is the number the venue minimum acts
    on: the planner drops levels whose size falls under the product floor, so a
    user picking 8 levels on a small margin needs to see each rung shrink. The
    total never changes — levels redistribute the same deployment.

    AUDIT-F11: this used to print ``deployed / levels`` — the FLAT size — for
    every curve. On geometric/4 at $100 it claimed "4 × $25 each" when the plan
    is $6.67 / $13.33 / $26.67 / $53.33, and it could not show the level count
    being cut by the venue minimum at all. Ask the planner instead of dividing.
    """
    from decimal import Decimal as _D

    from src.nadobro.quant.ladder import plan_ladder

    levels = max(1, int(conf.get("levels", 2) or 2))
    deployed = _effective_margin_usd(conf) * _mm_effective_leverage(conf) * size_share
    curve = str(conf.get("size_curve") or "flat").lower()
    min_notional = 0.0
    product = str(conf.get("product") or "")
    if product:
        try:
            from src.nadobro.venue.product_catalog import get_product_min_quote_notional_usd

            min_notional = float(get_product_min_quote_notional_usd(product) or 0.0)
        except Exception:  # noqa: BLE001  # policy: degrade-ok(no catalog -> no clamp preview)
            min_notional = 0.0
    plan = plan_ladder(
        _D(str(deployed)), levels=levels, step_bp=1, curve=curve,
        min_notional=_D(str(min_notional)),
    )
    if not plan:
        return f"Levels: *{escape_md(str(levels))}* \\| Curve: *{escape_md(curve.upper())}*"
    sizes = [float(lv.size_quote) for lv in plan]
    if len({f"{s:.2f}" for s in sizes}) == 1:
        size_str = f"*{escape_md(f'${sizes[0]:,.0f}')}* each"
    else:
        size_str = f"*{escape_md(f'${sizes[0]:,.0f}')}*→*{escape_md(f'${sizes[-1]:,.0f}')}* \\(near→deep\\)"
    clamped = _level_cap_note(len(plan), levels, min_notional)
    return (
        f"Levels: *{escape_md(str(len(plan)))}* × {size_str} "
        f"\\| Curve: *{escape_md(curve.upper())}*{clamped}"
    )


def _conf_for_card(
    settings: dict, strategy_id: str, context, network: str | None = None,
) -> dict:
    """The strategy's stored config PLUS the product the user has selected.

    ``settings["strategies"][sid]`` has no "product" key — the chosen asset lives
    in ``context.user_data["strategy_pair:<sid>"]``, set during preview. The cards
    were passing ``conf.get('product')`` to ``_leg_size_display``, which always hit
    its `if not spot_base` early return, so the effective-size disclosure (the
    venue exit floor raising a $100 leg to $115) was DEAD in every config card.
    Audit round 3. This is a display-only overlay; it never mutates the stored dict.
    """
    from src.nadobro.strategy.strategy_registry import (
        MARKET_MAKING_STRATEGIES, SETTINGS_STRATEGY_DEFAULTS,
    )

    conf = dict(settings.get("strategies", {}).get(strategy_id, {}) or {})
    if strategy_id in MARKET_MAKING_STRATEGIES:
        # A key a preset has just cleared is missing from the settings in hand, and
        # the engine will run the registry default, not this card's own fallback.
        conf = {**SETTINGS_STRATEGY_DEFAULTS[strategy_id], **conf}
    try:
        sel = context.user_data.get(f"strategy_pair:{strategy_id}")
    except Exception:  # noqa: BLE001  # policy: degrade-ok(no context -> card falls back to the plain size)
        sel = None
    if sel:
        conf.setdefault("product", str(sel).upper())
    # ...and the leverage the run will actually deploy at. The stored per-strategy
    # config has no ``leverage`` key — the session value is resolved at START from
    # the pair max — so every size the card renders (step, deployed notional, the
    # stop-budget cap and its four warning tiers) was computed at a hardcoded 3x
    # while the engine ran at up to 50x. setdefault, so a stored value or an
    # explicit mm_leverage_override still wins, exactly as in the engine.
    product = conf.get("product")
    if strategy_id in MARKET_MAKING_STRATEGIES:
        # BTC is what every other reader of an unset pair assumes. Not for vol/dn:
        # their product feeds a spot-book lookup, where BTC is not a listed name.
        product = product or "BTC"
        pair_max = _pair_max_leverage(product, network)
        if pair_max:
            conf["pair_max_leverage"] = pair_max     # the engine caps an override with it
    conf.setdefault("leverage", _start_leverage_for_card(settings, strategy_id, product, network))
    return conf


def _effective_leg_usd(user_leg_usd: float, spot_base: str | None, network: str) -> tuple[float, float]:
    """``(size that will be bought, venue minimum behind it)`` for one spot leg."""
    if not spot_base or user_leg_usd <= 0:
        return user_leg_usd, 0.0
    try:
        from src.nadobro.quant.mm_quote_math import min_closeable_entry_notional
        from src.nadobro.venue.product_catalog import spot_min_notional_cached

        floor = float(spot_min_notional_cached(spot_base, network) or 0.0)
        return max(float(user_leg_usd), float(min_closeable_entry_notional(floor))), floor
    except Exception:  # noqa: BLE001  # policy: degrade-ok(display only: show the size as typed)
        return user_leg_usd, 0.0


def _leg_size_display(user_leg_usd: float, spot_base: str | None, network: str) -> str:
    """Render the leg size, showing the EFFECTIVE size when the venue's exit
    floor raises it.

    SPOT-EXIT-GUARANTEE: a venue min NOTIONAL applies to the EXIT as well as the
    entry, so a leg sized at the floor cannot be closed by a resting limit — fees
    plus any adverse tick put the exit under it and the leg strands naked (kBTC's
    $100 minimum against a ~$99 leg, prod 2026-07-28). engine_runtime raises such
    a leg to min_notional x 1.15, so the card must not keep claiming the smaller
    number the user typed. Cache-only lookup: a miss falls back to the plain
    value rather than blocking the tap on a venue read.
    """
    plain = f"${user_leg_usd:,.0f}"
    effective, floor = _effective_leg_usd(user_leg_usd, spot_base, network)
    if effective <= user_leg_usd:
        return escape_md(plain)
    return (
        f"{escape_md(plain)} → *{escape_md(f'${effective:,.0f}')}*"
        f" {escape_md(f'(venue exit floor ${floor:,.0f})')}"
    )


def _strategy_config_section_text(strategy: str, conf: dict, network: str, section: str) -> str:
    if strategy == "vol":
        direction = "SHORT" if str(conf.get("vol_direction", "long")).lower() == "short" else "LONG"
        tp_pct = float(conf.get("tp_pct", 0.0))
        sl_pct = float(conf.get("sl_pct", 1.0))
        _vol_margin = float(conf.get("session_margin_usd", conf.get("notional_usd", 100.0)) or 100.0)
        _algo = str(conf.get("vol_execution_algo") or "twap").lower()
        _algo_label = {
            "twap": "Maker TWAP (rests, ~4x cheaper)",
            "chase": "Chase (maker, fills faster)",
            "taker": "Taker (crosses, most expensive)",
        }.get(_algo, _algo)
        return (
            "⚙️ *Vol Bot · TP / SL*\n\n"
            f"Execution: *{escape_md(_algo_label)}*\n"
            f"Margin per cycle: {_leg_size_display(_vol_margin, str(conf.get('product') or ''), network)}\n"
            + _vol_exits_usd(_vol_run_margin_usd(conf), sl_pct, tp_pct) + "\n"
            + _loc_fmt("Target volume: *{target}*", target=f"${float(conf.get('target_volume_usd') or 0.0):,.0f}")
            + "\n\n"
            "Choose quick presets or set custom values\\."
        )

    notional = _effective_margin_usd(conf)
    spread_bp = float(conf.get("spread_bp", 5.0))
    interval_seconds = int(conf.get("interval_seconds", 60))
    tp_pct = float(conf.get("tp_pct", 1.0))
    sl_pct = float(conf.get("sl_pct", _default_sl_pct(strategy)))

    if strategy == "grid":
        # Fill-anchored Grid reads NONE of threshold_bp / close_offset_bp /
        # reference_mode / quote_ttl_seconds / inventory_soft_limit_usd /
        # cycle_notional_usd — yet all of them were rendered here, and the
        # Execution tab's text described knobs its own keyboard had already
        # replaced with the spread band. Only live values appear now.
        from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value

        try:
            g_bias = float(_resolve_directional_bias_value(conf.get("directional_bias")))
        except (TypeError, ValueError):
            g_bias = 0.0
        g_bias_str = (
            f"LONG {g_bias:+.2f}" if g_bias > 0
            else (f"SHORT {g_bias:+.2f}" if g_bias < 0 else "NEUTRAL")
        )
        if section == "execution":
            min_spread = float(conf.get("min_spread_bp", 2.0))
            _step_txt = f"{_running_step_bp('grid', conf):.1f} bp"
            _floor_txt = (
                "Quotes stay at least the min spread away from the anchor\\."
                if float(conf.get("fill_anchored", 0) or 0) else
                "Levels are never closer than the min spread or the fees of a round trip\\."
            )
            reset_pct = float(conf.get("grid_reset_threshold_pct", 0.2) or 0.2)
            return (
                "⚙️ *GRID · Spread*\n\n"
                f"Min spread: *{escape_md(f'{min_spread:.1f} bp')}* \\| "
                f"Runs at: *{escape_md(_step_txt)}*\n"
                f"Soft reset: *{escape_md(f'{reset_pct:.2f}%')}* drift from the anchor\n\n"
                f"{_floor_txt} Soft reset re\\-anchors both "
                "legs to mid when price runs away from the last fill\\."
            )
        if section == "risk":
            return (
                "⚙️ *GRID · Risk*\n\n"
                f"PnL TP/SL: *{escape_md(f'{tp_pct:.2f}% / {sl_pct:.2f}%')}* of margin\n"
                f"{_stop_money_line(strategy, conf)}\n"
                "Judged NET of fees on live PnL including unrealised\\.\n\n"
                "The net\\-exposure cap governs FILLED inventory: once a side is "
                "over the cap only the reducing side keeps quoting\\. Resting "
                "orders are not capped below one full deployment — a bid and an "
                "ask net to zero, and refusing the first quote would leave a flat "
                "book unable to start\\. Your margin is the hard ceiling\\."
            )
        pov_label = str(conf.get("participation_preset") or "OFF").upper()
        # Grid runs one of TWO controllers and the card must not describe the
        # wrong one. fill_anchored=0 (the default) is the classic static band;
        # =1 is the fill-anchored ladder the Levels/Curve controls drive.
        _fa = bool(float(conf.get("fill_anchored", 0) or 0))
        _band_levels = int(conf.get("levels", 2) or 2)
        _mode_line = (
            f"Mode: *Fill\\-anchored ladder*\n{_ladder_line(conf)}\n" if _fa
            else f"Mode: *Classic band* \\({escape_md(str(_band_levels))} levels\\)"
            f"{_band_cap_note(conf, network, _band_levels)}\n"
            + _loc_fmt("Curve: *{curve}* \\(used in Fill\\-anchored mode only\\)",
                       curve=str(conf.get("size_curve") or "flat").upper()) + "\n"
        )
        _mode_help = (
            "Quotes step away from the LAST FILL, never buying above the last sell "
            "or selling below the last buy\\. Levels split the same margin into rungs "
            "so the book scales in and out of a move — they never add exposure\\."
            if _fa else
            "A static ladder centred on mid, rebuilt each cycle\\. Levels set the "
            "band width\\. Tap *Fill\\-anchored* to anchor on your last fill instead "
            "and enable per\\-rung sizing\\."
        )
        return (
            "⚙️ *GRID · Core*\n\n"
            f"Margin: *{escape_md(f'${notional:,.0f}')}* \\| Interval: *{escape_md(_interval_text(strategy, interval_seconds))}*\n"
            f"Spread: *{escape_md(_ladder_spread_text('grid', conf))}* \\| Bias: *{escape_md(g_bias_str)}*\n"
            f"{_mode_line}"
            f"POV: *{escape_md(pov_label)}* \\(per\\-cycle pacing from Nado 24h volume\\)\n"
            f"{_mm_sizing_line(conf)}\n"
            f"{_pause_line(conf)}"
            f"{_run_duration_line(conf, 'grid')}\n\n"
            f"{_mode_help}"
        )

    if strategy == "rgrid":
        if section == "risk":
            _sl_val = float(conf.get("rgrid_stop_loss_pct", sl_pct) or 0.0)
            pnl_sl = f"{_sl_val:.2f}%"
            pnl_tp = f"{float(conf.get('rgrid_take_profit_pct', tp_pct)):.2f}%"
            _room = rgrid_stop_headroom(conf, _sl_val)
            _budget_txt = escape_md(f"${_room['budget_usd']:,.2f}")
            _margin_txt = escape_md(f"${_room['margin']:,.0f}")
            _rt_txt = escape_md(f"${_room['round_trip_usd']:,.2f}")
            _step_txt = escape_md(rgrid_rung_usd_text(float(_room['step_usd'])))
            _budget_line = (
                f"Stop budget: *{_budget_txt}* "
                f"\\({escape_md(pnl_sl)} of {_margin_txt} margin\\)\n"
                f"Step: *{_step_txt}* per break \\| Round trip \\(worst case\\): *{_rt_txt}*\n"
                if _room["budget_usd"] > 0 else ""
            )
            return (
                "⚙️ *Reverse GRID · Risk*\n\n"
                f"PnL stop: *{escape_md(pnl_sl)}* \\| "
                f"PnL take profit: *{escape_md(pnl_tp)}*\n"
                f"{_budget_line}{_size_mismatch_note(conf)}\n"
                "Both are % of MARGIN, measured on live PnL \\(realized \\+ open\\) "
                "NET of fees — the session rail behind every position\\. Every rung "
                "fills as a TAKER when its trigger fires and the trailing stop crosses "
                "to exit, so the size per rung is capped so a full pyramid reaching its "
                "own stop, fees included, fits inside that budget"
                + (
                    # The caveat is only true when the rung really is floored at
                    # the venue minimum; otherwise the cap does fit the budget.
                    " — except when the rung is already at the venue minimum \\(see "
                    "below\\)\\. "
                    if (not _room.get("pyramid_fits", True) and _room.get("floored"))
                    else "\\. "
                )
                + "The per\\-position stop and trail live on the Exits tab\\."
                f"{_rgrid_step_cap_note(conf, _sl_val)}"
            )
        if section in ("exits", "reset"):
            _sl_val = float(conf.get("rgrid_stop_loss_pct", sl_pct) or 0.0)
            _plan = rgrid_trigger_plan(conf, _sl_val)
            _step_bp = float(_plan.step_pct) * 10000.0
            _stop_pct = float(_plan.stop_pct) * 100.0
            _trail_pct = float(_plan.trail_arm_pct) * 100.0
            _stop_lbl = f"{_stop_pct:.2f}%" + (" (auto: 2 × step)" if _plan.stop_is_auto else "")
            _trail_lbl = f"{_trail_pct:.2f}%" + (" (auto: 2 × step)" if _plan.trail_is_auto else "")
            return (
                "⚙️ *Reverse GRID · Exits*\n\n"
                f"Stop: *{escape_md(_stop_lbl)}* below/above the average entry\n"
                f"Trail: arms at *{escape_md(_trail_lbl)}* in profit, then follows the best "
                f"price by the same distance\n"
                f"Step: *{escape_md(f'{_step_bp:.0f} bp')}*\n\n"
                "ONE venue reduce\\-only stop is both the stop\\-loss and the take\\-profit\\. "
                "It starts at the stop distance from your average entry; once the move "
                "has gone the trail distance your way it moves to \\~breakeven and then "
                "ratchets behind the best price — never loosening — so a winner keeps "
                "running and a reversal closes the whole position in profit\\. Auto "
                "keeps both at 2 × step \\(the real\\-tape\\-validated geometry\\); a "
                "custom value is a % of price and is floored at the taker round trip\\. "
                "The session PnL rail on the Risk tab is the backstop behind it\\."
            )
        levels_req = int(conf.get("levels", 4) or 4)
        _sl_val = float(conf.get("rgrid_stop_loss_pct", sl_pct) or 0.0)
        _plan = rgrid_trigger_plan(conf, _sl_val)
        rgrid_spread = f"{float(conf.get('rgrid_spread_bp', spread_bp)):.1f} bp"
        _step_bp = float(_plan.step_pct) * 10000.0
        _step_note = (
            f" \\(step floored to *{escape_md(f'{_step_bp:.0f} bp')}*\\)" if _plan.step_floored else ""
        )
        _levels_lbl = str(_plan.levels) + (
            f" (of {levels_req} requested — 12 max per side)" if _plan.levels_capped else " per side"
        )
        pov_label = str(conf.get("participation_preset") or "OFF").upper()
        _chop = "On" if float(conf.get("rgrid_chop_stand_down", 1) or 0) >= 0.5 else "Off"
        return (
            "⚙️ *Reverse GRID · Core*\n\n"
            f"Margin: *{escape_md(f'${notional:,.0f}')}* \\| Interval: *{escape_md(_interval_text(strategy, interval_seconds))}*\n"
            f"Rungs: *{escape_md(_levels_lbl)}* \\| Spread: *{escape_md(rgrid_spread)}*{_step_note}\n"
            f"Per rung: *{escape_md(rgrid_rung_usd_text(float(_plan.rung_quote)))}* \\| "
            f"Chop guard: *{escape_md(_chop)}* \\| POV: *{escape_md(pov_label)}*\n"
            f"{_mm_sizing_line(conf)}\n"
            f"{_run_duration_line(conf, 'rgrid')}\n\n"
            "A ladder of venue *price triggers*: BUY rungs one step apart ABOVE the "
            "mid, SELL rungs BELOW it\\. Whichever side price breaks first fires and "
            "fills as a taker, the other side is cancelled, and the same\\-side rungs "
            "above/below keep adding as the move extends \\(a pyramid, capped at the rung "
            "count\\)\\. One trailing venue stop exits the whole position\\. Profits in "
            "trends, gives back a little in chop — the mirror of GRID\\. The first ladder "
            "always arms; with the chop guard on, a re\\-arm after a stop\\-out waits "
            "for a confirmed trend\\. *Position size \\= margin × leverage*\\."
        )

    if strategy == "dgrid":
        _dg_sl = float(conf.get("rgrid_stop_loss_pct", sl_pct) or 0.0)
        _dg_spread_key = "rgrid_spread_bp" if float(conf.get("rgrid_spread_bp", 0) or 0) > 0 else "dgrid_spread_bp"
        _trend_plan = rgrid_trigger_plan(conf, _dg_sl, spread_key=_dg_spread_key)
        _trend_step_bp = float(_trend_plan.step_pct) * 10000.0
        _no_triggers = _dgrid_no_triggers(conf, network)
        _auto_switch = float(conf.get("dgrid_trend_follow", 1) or 0) >= 0.5 and not _no_triggers
        if section == "regime":
            trend_on = float(conf.get("dgrid_trend_on_variance_ratio", 1.25))
            range_on = float(conf.get("dgrid_range_on_variance_ratio", 1.15))
            min_spread = float(conf.get("dgrid_min_spread_bp", 2.0))
            _step_txt = f"{_running_step_bp('dgrid', conf):.1f} bp"
            drift = float(conf.get("dgrid_trend_drift_pct", 0.30) or 0.0)
            confirm = int(float(conf.get("dgrid_flip_confirm_ticks", 2) or 2))
            _inverted = (
                f"\n⚠️ Range {escape_md(f'{range_on:.2f}')} is above Trend "
                f"{escape_md(f'{trend_on:.2f}')} — the engine clamps Range down to Trend\\."
                if range_on > trend_on else ""
            )
            _drift_lbl = f"{drift:.2f}%" if drift > 0 else "off"
            return (
                "⚡ *Dynamic GRID · Regime*\n\n"
                f"Switch to RGRID: *{escape_md(f'{trend_on:.2f}')}* variance ratio\n"
                f"Switch to GRID: *{escape_md(f'{range_on:.2f}')}* variance ratio{_inverted}\n"
                f"Trend drift: *{escape_md(_drift_lbl)}* over the long window \\| "
                f"Confirm: *{escape_md(str(confirm))}* ticks\n"
                + _loc_fmt("Starting spread: *{spread}*", spread=_ladder_spread_text("dgrid", conf)) + "\n"
                f"Min spread: *{escape_md(f'{min_spread:.1f} bp')}*\n"
                + (_NO_TREND_NOTE if _no_triggers else
                   f"Trend phase: *{escape_md(f'{_trend_plan.levels} rungs/side x {_trend_step_bp:.0f} bp')}* "
                   f"trigger ladder\n")
                + "\n"
                "The variance ratio compares long\\- vs short\\-horizon moves: above the "
                "RGRID threshold \\(or a sustained drift past the trend drift %\\) the "
                "trend\\-following trigger ladder runs; back below the GRID threshold "
                "the ranging ladder returns\\. Hysteresis plus the confirm ticks stop "
                "it flip\\-flopping in mixed regimes\\."
            )
        if section == "risk":
            pnl_sl = f"{_dg_sl:.2f}%"
            pnl_tp = f"{float(conf.get('rgrid_take_profit_pct', tp_pct)):.2f}%"
            _stop_lbl = f"{float(_trend_plan.stop_pct) * 100.0:.2f}%" + (" (auto)" if _trend_plan.stop_is_auto else "")
            _trail_lbl = f"{float(_trend_plan.trail_arm_pct) * 100.0:.2f}%" + (" (auto)" if _trend_plan.trail_is_auto else "")
            return (
                "⚡ *Dynamic GRID · Risk*\n\n"
                f"PnL stop: *{escape_md(pnl_sl)}* \\| PnL take profit: *{escape_md(pnl_tp)}*\n"
                f"Trend stop: *{escape_md(_stop_lbl)}* \\| Trend trail: *{escape_md(_trail_lbl)}*\n"
                f"{_stop_money_line(strategy, conf)}\n"
                "PnL stop/TP are % of MARGIN on live PnL \\(realized \\+ open\\) NET of "
                "fees, and run in BOTH phases\\. On top: the GRID phase scales out in tiers "
                "up to the take profit, and the RGRID phase runs the trigger ladder's "
                "venue stop — protective at the trend stop distance, trailing once the move "
                "is the trail distance in profit \\(auto \\= 2 × step\\)\\."
            )
        levels = str(int(conf.get("levels", 4)))
        pov_label = str(conf.get("participation_preset") or "OFF").upper()
        _mode = "Auto-switch" if _auto_switch else "Grid only"
        return (
            "⚡ *Dynamic GRID · Core*\n\n"
            f"Margin: *{escape_md(f'${notional:,.0f}')}* \\| Interval: *{escape_md(_interval_text(strategy, interval_seconds))}*\n"
            f"Levels: *{escape_md(levels)}* \\| Starting spread: *{escape_md(_ladder_spread_text('dgrid', conf))}*"
            f"{_band_cap_note(conf, network, int(levels))}\n"
            f"Mode: *{escape_md(_mode)}* \\| POV: *{escape_md(pov_label)}*\n"
            f"{_mm_sizing_line(conf)}\n"
            f"{_pause_line(conf)}"
            f"{_run_duration_line(conf, 'dgrid')}\n"
            f"{_NO_TREND_NOTE if _no_triggers else ''}\n"
            "In ranges DGRID rests a maker ladder below the mid and sells each fill "
            "one step up; when the regime turns to a trend it flips to the Reverse "
            "GRID trigger ladder \\(buys above / sells below the mid, pyramiding with "
            "the move, one trailing venue stop\\) and back again when the trend "
            "stalls\\. *Position size \\= margin × leverage*\\."
        )

    if strategy == "mid":
        # Mid Mode: pure mid ± spread. Keep this card focused on the controls a
        # normal user needs; legacy fields remain accepted by the handler and
        # engine but are intentionally not exposed here.
        try:
            bias_val = float(conf.get("directional_bias", 0.0) or 0.0)
        except (TypeError, ValueError):
            bias_val = 0.0
        if bias_val > 0:
            bias_str = f"LONG {bias_val:+.2f}"
        elif bias_val < 0:
            bias_str = f"SHORT {bias_val:+.2f}"
        else:
            bias_str = "NEUTRAL"
        if section == "risk":
            # 0 = auto: resolved exactly as the engine mapping does (soft = the
            # deployed position size, hard = soft x 1.25).
            _deployed_card = notional * _mm_effective_leverage(conf)
            soft_limit = float(conf.get("inventory_soft_limit_usd") or 0.0)
            _soft_auto = soft_limit <= 0
            if _soft_auto:
                soft_limit = _deployed_card
            hard_limit = float(conf.get("inventory_hard_limit_usd") or 0.0)
            _hard_auto = hard_limit <= 0
            hard_limit = max(soft_limit, soft_limit * 1.25 if _hard_auto else hard_limit)
            _inv_auto_tag = " (auto)" if (_soft_auto and _hard_auto) else ""
            expected_budget = float(conf.get("expected_budget_usd", 0.0) or 0.0)
            _budget_str = f"${expected_budget:,.0f}" if expected_budget > 0 else "OFF"
            return (
                "⚙️ *MID MODE · Risk*\n\n"
                f"Take profit: *{escape_md(f'{tp_pct:.2f}%')}* of margin\n"
                f"Stop loss: *{escape_md(f'{sl_pct:.2f}%')}* of margin\n"
                f"{_stop_money_line(strategy, conf)}\n"
                f"Inventory protection: *{escape_md(f'${soft_limit:,.0f} soft / ${hard_limit:,.0f} hard{_inv_auto_tag}')}*\n"
                f"Expected budget: *{escape_md(_budget_str)}*\n\n"
                "Soft inventory widens and rebalances both sides\\. Hard inventory leaves only "
                "the reducing quote\\. Expected budget stops new exposure after cumulative "
                "loss and costs reach the limit\\."
            )
        execution_mode = str(conf.get("mid_execution_mode") or "normal").upper()
        return (
            "⚙️ *MID MODE · Core*\n\n"
            f"Margin: *{escape_md(f'${notional:,.0f}')}*\n"
            f"{_mm_sizing_line(conf)}\n"
            f"Spread: *{escape_md(_mid_spread_text(conf, spread_bp))}*\n"
            f"{_ladder_line(conf, _mid_size_share(conf))}\n"
            f"Execution: *{escape_md(execution_mode)}*\n"
            + _loc_fmt("Interval: *{interval}*", interval=_interval_text("mid", interval_seconds)) + "\n"
            f"Bias: *{escape_md(bias_str)}*\n"
            f"{_run_duration_line(conf, 'mid')}\n\n"
            "Mid Mode keeps two\\-sided post\\-only quotes around the market mid\\. "
            "Levels split the same margin into rungs stepping away from mid — more "
            "rungs scale in and out of a move without adding exposure\\. "
            "Execution controls quote cadence, width, size, and quote life\\. "
            "Bias adjusts inventory while both buy and sell quotes remain active\\."
        )

    if strategy == "dn":
        leg_size = float(conf.get("fixed_margin_usd", conf.get("notional_usd", 100.0)) or 100.0)
        hold_s = int(conf.get("dn_hold_seconds", 3600) or 3600)
        cycles = int(conf.get("dn_cycles", 1) or 1)
        drift_pct = float(conf.get("dn_max_drift_pct", 5.0) or 5.0)
        if section == "safety":
            auto_close = "ON" if float(conf.get("auto_close_on_maintenance", 1) or 0) >= 0.5 else "OFF"
            return (
                "⚙️ *Delta Neutral · Safety*\n\n"
                f"{dn_limits_line(conf)}\n"
                f"Hedge drift gate: *{escape_md(f'{drift_pct:.1f}%')}*\n"
                f"Auto\\-close on maintenance: *{escape_md(auto_close)}*\n\n"
                "If the two legs drift apart by more than the gate, both are closed immediately\\.\n\n"
                + _loc_fmt(
                    "Stop loss and take profit are a percentage of the size of one leg\\. They count the "
                    "result of both legs with funding and all fees, over every cycle\\. When one is "
                    "reached, both legs are closed\\."
                )
            )
        return (
            "⚙️ *Delta Neutral · Core*\n\n"
            f"Size \\(per leg\\): {_leg_size_display(leg_size, str(conf.get('product') or ''), network)}"
            f" \\| Short: *1x*\n"
            f"Hold: *{escape_md(_fmt_hold_duration(hold_s))}* \\| Cycles: *{escape_md(str(cycles))}*\n\n"
            "Buys spot \\+ 1x\\-shorts the perp, holds, then exits both legs together, repeated per cycle\\."
        )

    return _fmt_strategy_config_text(strategy, conf, network)


def _leverage_bound(product: str, network: str | None = None) -> tuple[int, int]:
    """Per-asset ``(min, max)`` leverage bound for validating a tapped or typed
    ``mm_leverage_override``. Max is the pair's catalog max (BTC 50x, SOL 40x,
    QQQ 20x); degrades to the global 50 on lookup failure. Shared by the button
    ``set`` path (this module) and the typed-input path (``messages``) so the two
    can never disagree."""
    try:
        hi = int(get_product_max_leverage(product, network=network))
    except Exception:  # noqa: BLE001 - degrade to the global cap, never crash the tap
        hi = 50
    return 1, max(1, hi)


def _leverage_button_rows(strategy: str, product_max_leverage: int) -> list[list[InlineKeyboardButton]]:
    """Per-asset leverage ladder for a strategy config card. Mirrors the manual
    leverage keyboard (``keyboards.trade_leverage_reply_kb``): a fixed ladder
    filtered by the pair's max, with the exact pair max always appended so it is
    reachable (e.g. BTC 50x, SOL 40x, QQQ 20x). Buttons write
    ``mm_leverage_override``; chunked to <=4 per row for Telegram."""
    max_lev = max(1, int(product_max_leverage or 1))
    ladder = (1, 2, 3, 5, 10, 20, 40, 50) if strategy == "mid" else (1, 3, 5, 10, 20, 40, 50)
    choices = [lev for lev in ladder if lev <= max_lev]
    if max_lev not in choices:
        choices.append(max_lev)
    buttons = [
        InlineKeyboardButton(
            (f"Lev {lev}x" if i == 0 else f"{lev}x"),
            callback_data=f"strategy:set:{strategy}:mm_leverage_override:{lev}",
        )
        for i, lev in enumerate(choices)
    ]
    return [buttons[i:i + 4] for i in range(0, len(buttons), 4)]


def _section_kb(strategy_id: str, section: str, context, telegram_id: int):
    """Resolve the selected pair's per-asset max leverage and build the config
    section keyboard whose leverage ladder reaches that max. Thin wrapper over
    ``_strategy_config_section_kb`` so the ~8 call sites don't each repeat the
    product/network/max resolution. Resolves the user's network itself (network
    is not defined at function scope in ``_handle_strategy``)."""
    product = str(context.user_data.get(f"strategy_pair:{strategy_id}", "BTC") or "BTC").upper()
    try:
        user = get_user(telegram_id)
        network = user.network_mode.value if user else "mainnet"
        max_lev = int(get_product_max_leverage(product, network=network))
    except Exception:  # noqa: BLE001 - card must render; degrade to a safe global max
        max_lev = 50
    return _strategy_config_section_kb(strategy_id, section, max_lev)


def _strategy_config_section_kb(strategy: str, section: str, product_max_leverage: int = 50):
    if strategy == "vol":
        # VOL-DIRECTION-TAB: this branch used to IGNORE `section` and return the
        # margin/TP/SL/target keyboard for BOTH tabs. Tapping "🎯 Direction"
        # showed the Direction *heading* over the TP/SL *controls*, and
        # vol_direction had no button anywhere in the codebase — the value was
        # validated ({"long","short"}) and consumed by bot_runtime, but nothing
        # could ever set it from the UI. Reported 2026-07-28.
        # Volume is spot-only as of 2026-05. The user-tunable params are:
        # session margin (per-cycle notional), stop loss %, target volume.
        rows = [
            [
                # Band $100-$500 (docs/volume_bot_taker_v4.md). The old $1000
                # button wrote a value the mapping now clamps back to 500 —
                # a control that silently disagreed with the engine.
                InlineKeyboardButton("Margin $100", callback_data="strategy:set:vol:session_margin_usd:100"),
                InlineKeyboardButton("Margin $250", callback_data="strategy:set:vol:session_margin_usd:250"),
                InlineKeyboardButton("Margin $500", callback_data="strategy:set:vol:session_margin_usd:500"),
            ],
            [
                InlineKeyboardButton("✍️ Custom Margin", callback_data="strategy:input:vol:session_margin_usd"),
            ],
            [
                InlineKeyboardButton("TP 0.5%", callback_data="strategy:set:vol:tp_pct:0.5"),
                InlineKeyboardButton("TP 1.0%", callback_data="strategy:set:vol:tp_pct:1.0"),
                InlineKeyboardButton("TP 2.0%", callback_data="strategy:set:vol:tp_pct:2.0"),
            ],
            [
                InlineKeyboardButton("TP Off", callback_data="strategy:set:vol:tp_pct:0"),
                InlineKeyboardButton("✍️ Custom TP", callback_data="strategy:input:vol:tp_pct"),
            ],
            [
                # EXECUTION ALGO. Maker TWAP is the default: measured on KBTC
                # spot a taker round trip costs 14.3bp vs 3.6bp resting, i.e.
                # ~4x the volume for the same stop budget.
                InlineKeyboardButton("⏱ Maker TWAP", callback_data="strategy:set_text:vol:vol_execution_algo:twap"),
                InlineKeyboardButton("🏃 Chase", callback_data="strategy:set_text:vol:vol_execution_algo:chase"),
                InlineKeyboardButton("⚡ Taker", callback_data="strategy:set_text:vol:vol_execution_algo:taker"),
            ],
            [
                # Every taker round trip costs spread + both legs' fees, so
                # the session stop is the binding limit on how much volume a
                # run completes. 5% of margin (-$5 on $100) is the default;
                # sub-1% stops trip almost immediately and are not offered.
                InlineKeyboardButton("SL 2%", callback_data="strategy:set:vol:sl_pct:2"),
                InlineKeyboardButton("SL 5%", callback_data="strategy:set:vol:sl_pct:5"),
                InlineKeyboardButton("SL 10%", callback_data="strategy:set:vol:sl_pct:10"),
            ],
            [
                InlineKeyboardButton("✍️ Custom SL", callback_data="strategy:input:vol:sl_pct"),
            ],
            [
                InlineKeyboardButton("Target $10k", callback_data="strategy:set:vol:target_volume_usd:10000"),
                InlineKeyboardButton("Target $25k", callback_data="strategy:set:vol:target_volume_usd:25000"),
                InlineKeyboardButton("Target $100k", callback_data="strategy:set:vol:target_volume_usd:100000"),
            ],
            [
                InlineKeyboardButton("✍️ Custom Target", callback_data="strategy:input:vol:target_volume_usd"),
            ],
        ]
        rows.append([InlineKeyboardButton("◀ Back", callback_data="strategy:config:vol")])
        return InlineKeyboardMarkup(rows)

    rows: list[list[InlineKeyboardButton]] = []
    if strategy == "grid":
        if section == "setup":
            rows = [
                [
                    InlineKeyboardButton("🎯 Tiny Budget Preset", callback_data="strategy:preset:grid:tiny"),
                    InlineKeyboardButton("Standard", callback_data="strategy:preset:grid:standard"),
                ],
                [
                    InlineKeyboardButton("🚀 Turbo Volume", callback_data="strategy:preset:grid:turbo"),
                ],
                [
                    InlineKeyboardButton("Margin $50", callback_data="strategy:set:grid:notional_usd:50"),
                    InlineKeyboardButton("Margin $100", callback_data="strategy:set:grid:notional_usd:100"),
                    InlineKeyboardButton("Margin $250", callback_data="strategy:set:grid:notional_usd:250"),
                ],
                *_leverage_button_rows("grid", product_max_leverage),
                [
                    InlineKeyboardButton("Spread 2bp", callback_data="strategy:set:grid:spread_bp:2"),
                    InlineKeyboardButton("Spread 5bp", callback_data="strategy:set:grid:spread_bp:5"),
                    InlineKeyboardButton("Spread 10bp", callback_data="strategy:set:grid:spread_bp:10"),
                ],
                # AUDIT-F10: the Levels/Curve controls below drive the
                # FILL-ANCHORED quoter, which grid could not reach — fill_anchored
                # defaults to 0 and only rgrid had a toggle, so the buttons and the
                # card copy described a controller that never ran. Grid gets the
                # same opt-in rgrid has.
                [
                    InlineKeyboardButton("🪜 Fill-anchored (ladder)", callback_data="strategy:set:grid:fill_anchored:1"),
                    InlineKeyboardButton("📊 Classic band (default)", callback_data="strategy:set:grid:fill_anchored:0"),
                ],
                # LADDER: how many rungs the side's margin is split across, and
                # how size is distributed over them. The same total either way.
                [
                    InlineKeyboardButton("Levels 1", callback_data="strategy:set:grid:levels:1"),
                    InlineKeyboardButton("2", callback_data="strategy:set:grid:levels:2"),
                    InlineKeyboardButton("4", callback_data="strategy:set:grid:levels:4"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:grid:levels"),
                ],
                [
                    InlineKeyboardButton("Curve Flat", callback_data="strategy:set_text:grid:size_curve:flat"),
                    InlineKeyboardButton("Linear", callback_data="strategy:set_text:grid:size_curve:linear"),
                    InlineKeyboardButton("Geometric", callback_data="strategy:set_text:grid:size_curve:geometric"),
                ],
                [
                    InlineKeyboardButton("30s", callback_data="strategy:set:grid:interval_seconds:30"),
                    InlineKeyboardButton("60s", callback_data="strategy:set:grid:interval_seconds:60"),
                    InlineKeyboardButton("120s", callback_data="strategy:set:grid:interval_seconds:120"),
                ],
                [
                    InlineKeyboardButton("⚡ Aggressive", callback_data="strategy:set_text:grid:participation_preset:aggressive"),
                    InlineKeyboardButton("Normal", callback_data="strategy:set_text:grid:participation_preset:normal"),
                    InlineKeyboardButton("Passive", callback_data="strategy:set_text:grid:participation_preset:passive"),
                    InlineKeyboardButton("POV Off", callback_data="strategy:set_text:grid:participation_preset:off"),
                ],
                [
                    InlineKeyboardButton("Duration 30m", callback_data="strategy:set:grid:mm_duration_minutes:30"),
                    InlineKeyboardButton("2h", callback_data="strategy:set:grid:mm_duration_minutes:120"),
                    InlineKeyboardButton("Until stopped", callback_data="strategy:set:grid:mm_duration_minutes:0"),
                    InlineKeyboardButton("✍️ Custom Duration", callback_data="strategy:input:grid:mm_duration_minutes"),
                ],
                [
                    InlineKeyboardButton("Pause: Off", callback_data="strategy:set:grid:twap_pause_move_bp:0"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:grid:twap_pause_move_bp:100"),
                    InlineKeyboardButton("2%", callback_data="strategy:set:grid:twap_pause_move_bp:200"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:grid:twap_pause_move_bp"),
                ],
                [
                    InlineKeyboardButton("Custom Margin", callback_data="strategy:input:grid:notional_usd"),
                    InlineKeyboardButton("Custom Lev", callback_data="strategy:input:grid:mm_leverage_override"),
                    InlineKeyboardButton("Custom Interval", callback_data="strategy:input:grid:interval_seconds"),
                ],
            ]
        elif section == "execution":
            # The floor under the ladder's spacing. Replaces the previous dead controls
            # (threshold/close-offset/reference-mode/bias/POV — none were wired).
            rows = [
                [
                    InlineKeyboardButton("Min Spread 2bp", callback_data="strategy:set:grid:min_spread_bp:2"),
                    InlineKeyboardButton("5bp", callback_data="strategy:set:grid:min_spread_bp:5"),
                    InlineKeyboardButton("10bp", callback_data="strategy:set:grid:min_spread_bp:10"),
                ],
                # Soft-reset threshold: fully validated and prompt-ready in the
                # backend since it shipped, but no button existed anywhere, so
                # the value could never be changed from the UI.
                [
                    InlineKeyboardButton("Reset 0.05%", callback_data="strategy:set:grid:grid_reset_threshold_pct:0.05"),
                    InlineKeyboardButton("0.25%", callback_data="strategy:set:grid:grid_reset_threshold_pct:0.25"),
                    InlineKeyboardButton("1.0%", callback_data="strategy:set:grid:grid_reset_threshold_pct:1.0"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:grid:grid_reset_threshold_pct"),
                ],
                [
                    InlineKeyboardButton("Custom Min Spread", callback_data="strategy:input:grid:min_spread_bp"),
                ],
            ]
        else:
            rows = [
                [
                    InlineKeyboardButton("TP 0.5%", callback_data="strategy:set:grid:tp_pct:0.5"),
                    InlineKeyboardButton("TP 1.0%", callback_data="strategy:set:grid:tp_pct:1.0"),
                    InlineKeyboardButton("TP 2.0%", callback_data="strategy:set:grid:tp_pct:2.0"),
                ],
                [
                    InlineKeyboardButton("SL 2%", callback_data="strategy:set:grid:sl_pct:2.0"),
                    InlineKeyboardButton("SL 5%", callback_data="strategy:set:grid:sl_pct:5.0"),
                    InlineKeyboardButton("SL 10%", callback_data="strategy:set:grid:sl_pct:10.0"),
                ],
                [
                    InlineKeyboardButton("Cycle $50", callback_data="strategy:set:grid:cycle_notional_usd:50"),
                    InlineKeyboardButton("Cycle $100", callback_data="strategy:set:grid:cycle_notional_usd:100"),
                    InlineKeyboardButton("Cycle $250", callback_data="strategy:set:grid:cycle_notional_usd:250"),
                ],
                # inventory_soft_limit_usd is read ONLY by the mid mapping, so
                # the old "Inv $30 / $60" buttons did nothing on grid. The reset
                # presets that sat here duplicated the Spread tab and one of
                # them (1.5%) is now above the 1% ceiling, i.e. a tap the
                # validator would silently swallow.
                [
                    InlineKeyboardButton("Custom TP", callback_data="strategy:input:grid:tp_pct"),
                    InlineKeyboardButton("Custom SL", callback_data="strategy:input:grid:sl_pct"),
                ],
            ]
    elif strategy == "dgrid":
        if section == "setup":
            rows = [
                [
                    InlineKeyboardButton("🎯 Tiny Budget Preset", callback_data="strategy:preset:dgrid:tiny"),
                    InlineKeyboardButton("Standard", callback_data="strategy:preset:dgrid:standard"),
                ],
                [
                    InlineKeyboardButton("🚀 Turbo Volume", callback_data="strategy:preset:dgrid:turbo"),
                ],
                [
                    InlineKeyboardButton("Margin $50", callback_data="strategy:set:dgrid:notional_usd:50"),
                    InlineKeyboardButton("Margin $100", callback_data="strategy:set:dgrid:notional_usd:100"),
                    InlineKeyboardButton("Margin $250", callback_data="strategy:set:dgrid:notional_usd:250"),
                ],
                *_leverage_button_rows("dgrid", product_max_leverage),
                [
                    InlineKeyboardButton("Levels 3", callback_data="strategy:set:dgrid:levels:3"),
                    InlineKeyboardButton("Levels 4", callback_data="strategy:set:dgrid:levels:4"),
                    InlineKeyboardButton("Levels 6", callback_data="strategy:set:dgrid:levels:6"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:dgrid:levels"),
                ],
                # Trend phase (default ON): D-Grid also runs the RGRID trend-follow
                # phase (rebuilt trigger controller) so it switches GRID<->RGRID with
                # the regime and stays in-market instead of holding a single-side
                # ladder. Validated +207bp trend / -107bp chop. "Grid only" opts out
                # to the pure mean-reversion ladder (no trend capture, no chop premium).
                [
                    InlineKeyboardButton("🔀 Auto-switch (default)", callback_data="strategy:set:dgrid:dgrid_trend_follow:1"),
                    InlineKeyboardButton("Grid only", callback_data="strategy:set:dgrid:dgrid_trend_follow:0"),
                ],
                [
                    InlineKeyboardButton("30s", callback_data="strategy:set:dgrid:interval_seconds:30"),
                    InlineKeyboardButton("60s", callback_data="strategy:set:dgrid:interval_seconds:60"),
                ],
                [
                    InlineKeyboardButton("⚡ Aggressive", callback_data="strategy:set_text:dgrid:participation_preset:aggressive"),
                    InlineKeyboardButton("Normal", callback_data="strategy:set_text:dgrid:participation_preset:normal"),
                    InlineKeyboardButton("Passive", callback_data="strategy:set_text:dgrid:participation_preset:passive"),
                    InlineKeyboardButton("POV Off", callback_data="strategy:set_text:dgrid:participation_preset:off"),
                ],
                [
                    InlineKeyboardButton("Duration 30m", callback_data="strategy:set:dgrid:mm_duration_minutes:30"),
                    InlineKeyboardButton("2h", callback_data="strategy:set:dgrid:mm_duration_minutes:120"),
                    InlineKeyboardButton("Until stopped", callback_data="strategy:set:dgrid:mm_duration_minutes:0"),
                    InlineKeyboardButton("✍️ Custom Duration", callback_data="strategy:input:dgrid:mm_duration_minutes"),
                ],
                [
                    InlineKeyboardButton("Pause: Off", callback_data="strategy:set:dgrid:twap_pause_move_bp:0"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:dgrid:twap_pause_move_bp:100"),
                    InlineKeyboardButton("2%", callback_data="strategy:set:dgrid:twap_pause_move_bp:200"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:dgrid:twap_pause_move_bp"),
                ],
                [
                    InlineKeyboardButton("Custom Margin", callback_data="strategy:input:dgrid:notional_usd"),
                    InlineKeyboardButton("Custom Interval", callback_data="strategy:input:dgrid:interval_seconds"),
                ],
            ]
        elif section == "regime":
            rows = [
                [
                    InlineKeyboardButton("Trend 1.25", callback_data="strategy:set:dgrid:dgrid_trend_on_variance_ratio:1.25"),
                    InlineKeyboardButton("Trend 1.50", callback_data="strategy:set:dgrid:dgrid_trend_on_variance_ratio:1.50"),
                ],
                [
                    InlineKeyboardButton("Range 1.15", callback_data="strategy:set:dgrid:dgrid_range_on_variance_ratio:1.15"),
                    InlineKeyboardButton("Range 1.05", callback_data="strategy:set:dgrid:dgrid_range_on_variance_ratio:1.05"),
                ],
                [
                    InlineKeyboardButton("Spread 2bp", callback_data="strategy:set:dgrid:dgrid_spread_bp:2"),
                    InlineKeyboardButton("Spread 8bp", callback_data="strategy:set:dgrid:dgrid_spread_bp:8"),
                    InlineKeyboardButton("Spread 15bp", callback_data="strategy:set:dgrid:dgrid_spread_bp:15"),
                ],
                [
                    InlineKeyboardButton("Min Spread 2bp", callback_data="strategy:set:dgrid:dgrid_min_spread_bp:2"),
                    InlineKeyboardButton("5bp", callback_data="strategy:set:dgrid:dgrid_min_spread_bp:5"),
                    InlineKeyboardButton("10bp", callback_data="strategy:set:dgrid:dgrid_min_spread_bp:10"),
                ],
                [
                    InlineKeyboardButton("Custom Trend", callback_data="strategy:input:dgrid:dgrid_trend_on_variance_ratio"),
                    InlineKeyboardButton("Custom Range", callback_data="strategy:input:dgrid:dgrid_range_on_variance_ratio"),
                ],
                # Sustained-drift trend filter (% over the long window) — the slow
                # one-way grind the variance ratio misses; 0 turns it off.
                [
                    InlineKeyboardButton("Drift 0.3%", callback_data="strategy:set:dgrid:dgrid_trend_drift_pct:0.3"),
                    InlineKeyboardButton("0.5%", callback_data="strategy:set:dgrid:dgrid_trend_drift_pct:0.5"),
                    InlineKeyboardButton("Off", callback_data="strategy:set:dgrid:dgrid_trend_drift_pct:0"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:dgrid:dgrid_trend_drift_pct"),
                ],
                # Flip debounce: consecutive ticks that must agree before a phase flip.
                [
                    InlineKeyboardButton("Confirm 2 ticks", callback_data="strategy:set:dgrid:dgrid_flip_confirm_ticks:2"),
                    InlineKeyboardButton("3", callback_data="strategy:set:dgrid:dgrid_flip_confirm_ticks:3"),
                    InlineKeyboardButton("5", callback_data="strategy:set:dgrid:dgrid_flip_confirm_ticks:5"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:dgrid:dgrid_flip_confirm_ticks"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Spread", callback_data="strategy:input:dgrid:dgrid_spread_bp"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Min Spread", callback_data="strategy:input:dgrid:dgrid_min_spread_bp"),
                ],
            ]
        else:
            rows = [
                [
                    InlineKeyboardButton("PnL SL 0.5%", callback_data="strategy:set:dgrid:rgrid_stop_loss_pct:0.5"),
                    InlineKeyboardButton("1.0%", callback_data="strategy:set:dgrid:rgrid_stop_loss_pct:1.0"),
                ],
                [
                    InlineKeyboardButton("PnL TP 1.5%", callback_data="strategy:set:dgrid:rgrid_take_profit_pct:1.5"),
                    InlineKeyboardButton("2.0%", callback_data="strategy:set:dgrid:rgrid_take_profit_pct:2.0"),
                ],
                [
                    InlineKeyboardButton("Custom PnL SL", callback_data="strategy:input:dgrid:rgrid_stop_loss_pct"),
                    InlineKeyboardButton("Custom PnL TP", callback_data="strategy:input:dgrid:rgrid_take_profit_pct"),
                ],
                # Trend-phase exits (the trigger ladder's protective stop / trail, % of
                # price; 0 = Auto = 2 x step) — the same keys R-Grid's Exits tab writes,
                # read by the D-Grid trend sub-config (engine_runtime dgrid branch).
                [
                    InlineKeyboardButton("Trend stop: Auto", callback_data="strategy:set:dgrid:rgrid_stop_pct:0"),
                    InlineKeyboardButton("0.3%", callback_data="strategy:set:dgrid:rgrid_stop_pct:0.3"),
                    InlineKeyboardButton("0.5%", callback_data="strategy:set:dgrid:rgrid_stop_pct:0.5"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:dgrid:rgrid_stop_pct:1"),
                ],
                [
                    InlineKeyboardButton("Trend trail: Auto", callback_data="strategy:set:dgrid:rgrid_trail_pct:0"),
                    InlineKeyboardButton("0.3%", callback_data="strategy:set:dgrid:rgrid_trail_pct:0.3"),
                    InlineKeyboardButton("0.5%", callback_data="strategy:set:dgrid:rgrid_trail_pct:0.5"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:dgrid:rgrid_trail_pct:1"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Trend Stop", callback_data="strategy:input:dgrid:rgrid_stop_pct"),
                    InlineKeyboardButton("✍️ Custom Trend Trail", callback_data="strategy:input:dgrid:rgrid_trail_pct"),
                ],
            ]
    elif strategy == "rgrid":
        if section == "setup":
            rows = [
                [
                    InlineKeyboardButton("🎯 Tiny Budget Preset", callback_data="strategy:preset:rgrid:tiny"),
                    InlineKeyboardButton("Standard", callback_data="strategy:preset:rgrid:standard"),
                ],
                [
                    InlineKeyboardButton("🚀 Turbo Volume", callback_data="strategy:preset:rgrid:turbo"),
                ],
                [
                    InlineKeyboardButton("Margin $50", callback_data="strategy:set:rgrid:notional_usd:50"),
                    InlineKeyboardButton("Margin $100", callback_data="strategy:set:rgrid:notional_usd:100"),
                    InlineKeyboardButton("Margin $250", callback_data="strategy:set:rgrid:notional_usd:250"),
                ],
                *_leverage_button_rows("rgrid", product_max_leverage),
                [
                    InlineKeyboardButton("Levels 3", callback_data="strategy:set:rgrid:levels:3"),
                    InlineKeyboardButton("Levels 5", callback_data="strategy:set:rgrid:levels:5"),
                    InlineKeyboardButton("Levels 7", callback_data="strategy:set:rgrid:levels:7"),
                ],
                [
                    InlineKeyboardButton("Spread 5bp", callback_data="strategy:set:rgrid:rgrid_spread_bp:5"),
                    InlineKeyboardButton("10bp", callback_data="strategy:set:rgrid:rgrid_spread_bp:10"),
                    InlineKeyboardButton("20bp", callback_data="strategy:set:rgrid:rgrid_spread_bp:20"),
                ],
                [
                    # R-Grid never runs slower than the fast cadence, so nothing above
                    # it is offered (config-interval-buttons-capped-8s).
                    InlineKeyboardButton("Interval 5s" if sec == 5 else f"{sec}s",
                                         callback_data=f"strategy:set:rgrid:interval_seconds:{sec}")
                    for sec in sorted({5, max(5, int(effective_interval_seconds("rgrid", 3600)))})
                ],
                # No mode toggle: Reverse Grid has exactly one engine (the venue
                # price-trigger ladder). The old "Discretion" row drove the retired
                # maker controller's exposure-VWAP window — the trigger engine never
                # read it, so the buttons were dead and are gone.
                #
                # Chop guard (default ON): the FIRST ladder always arms (presence
                # first); after a stop-out the RE-arm waits for a confirmed trend so a
                # whipsaw does not re-enter the same chop. OFF re-arms in every regime.
                [
                    InlineKeyboardButton("🛡️ Chop guard: On", callback_data="strategy:set:rgrid:rgrid_chop_stand_down:1"),
                    InlineKeyboardButton("Off (re-arm always)", callback_data="strategy:set:rgrid:rgrid_chop_stand_down:0"),
                ],
                [
                    InlineKeyboardButton("Custom Levels", callback_data="strategy:input:rgrid:levels"),
                    InlineKeyboardButton("Custom Spread", callback_data="strategy:input:rgrid:rgrid_spread_bp"),
                ],
                [
                    InlineKeyboardButton("⚡ Aggressive", callback_data="strategy:set_text:rgrid:participation_preset:aggressive"),
                    InlineKeyboardButton("Normal", callback_data="strategy:set_text:rgrid:participation_preset:normal"),
                    InlineKeyboardButton("Passive", callback_data="strategy:set_text:rgrid:participation_preset:passive"),
                    InlineKeyboardButton("POV Off", callback_data="strategy:set_text:rgrid:participation_preset:off"),
                ],
                [
                    InlineKeyboardButton("Duration 30m (target)", callback_data="strategy:set:rgrid:mm_duration_minutes:30"),
                    InlineKeyboardButton("Until stopped", callback_data="strategy:set:rgrid:mm_duration_minutes:0"),
                    InlineKeyboardButton("✍️ Custom Duration", callback_data="strategy:input:rgrid:mm_duration_minutes"),
                ],
                [
                    InlineKeyboardButton("Custom Margin", callback_data="strategy:input:rgrid:notional_usd"),
                    InlineKeyboardButton("Custom Interval", callback_data="strategy:input:rgrid:interval_seconds"),
                ],
            ]
        elif section == "risk":
            rows = [
                [
                    InlineKeyboardButton("PnL SL 0.5%", callback_data="strategy:set:rgrid:rgrid_stop_loss_pct:0.5"),
                    InlineKeyboardButton("1.0%", callback_data="strategy:set:rgrid:rgrid_stop_loss_pct:1.0"),
                ],
                [
                    InlineKeyboardButton("PnL TP 1.5%", callback_data="strategy:set:rgrid:rgrid_take_profit_pct:1.5"),
                    InlineKeyboardButton("2.0%", callback_data="strategy:set:rgrid:rgrid_take_profit_pct:2.0"),
                ],
                [
                    InlineKeyboardButton("Custom PnL SL", callback_data="strategy:input:rgrid:rgrid_stop_loss_pct"),
                    InlineKeyboardButton("Custom PnL TP", callback_data="strategy:input:rgrid:rgrid_take_profit_pct"),
                ],
            ]
        else:
            # Exits: the trigger ladder's protective stop and trailing stop, as a
            # % of PRICE. 0 = Auto (2 x step, the real-tape-validated geometry).
            # Read by engine_runtime._map_revgrid_config for standalone R-Grid AND
            # D-Grid's trend phase, and re-read live on edit.
            rows = [
                [
                    InlineKeyboardButton("Stop: Auto", callback_data="strategy:set:rgrid:rgrid_stop_pct:0"),
                    InlineKeyboardButton("0.3%", callback_data="strategy:set:rgrid:rgrid_stop_pct:0.3"),
                    InlineKeyboardButton("0.5%", callback_data="strategy:set:rgrid:rgrid_stop_pct:0.5"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:rgrid:rgrid_stop_pct:1"),
                ],
                [
                    InlineKeyboardButton("Trail: Auto", callback_data="strategy:set:rgrid:rgrid_trail_pct:0"),
                    InlineKeyboardButton("0.3%", callback_data="strategy:set:rgrid:rgrid_trail_pct:0.3"),
                    InlineKeyboardButton("0.5%", callback_data="strategy:set:rgrid:rgrid_trail_pct:0.5"),
                    InlineKeyboardButton("1%", callback_data="strategy:set:rgrid:rgrid_trail_pct:1"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Stop", callback_data="strategy:input:rgrid:rgrid_stop_pct"),
                    InlineKeyboardButton("✍️ Custom Trail", callback_data="strategy:input:rgrid:rgrid_trail_pct"),
                ],
            ]
    elif strategy == "mid":
        if section == "risk":
            rows = [
                [
                    InlineKeyboardButton("TP 0.5%", callback_data="strategy:set:mid:tp_pct:0.5"),
                    InlineKeyboardButton("TP 1.0%", callback_data="strategy:set:mid:tp_pct:1.0"),
                    InlineKeyboardButton("TP 2.0%", callback_data="strategy:set:mid:tp_pct:2.0"),
                ],
                [
                    InlineKeyboardButton("TP Off", callback_data="strategy:set:mid:tp_pct:0"),
                ],
                [
                    InlineKeyboardButton("SL 2%", callback_data="strategy:set:mid:sl_pct:2.0"),
                    InlineKeyboardButton("SL 5%", callback_data="strategy:set:mid:sl_pct:5.0"),
                    InlineKeyboardButton("SL 10%", callback_data="strategy:set:mid:sl_pct:10.0"),
                ],
                [
                    InlineKeyboardButton("SL Off", callback_data="strategy:set:mid:sl_pct:0"),
                ],
                [
                    InlineKeyboardButton("Custom TP", callback_data="strategy:input:mid:tp_pct"),
                    InlineKeyboardButton("Custom SL", callback_data="strategy:input:mid:sl_pct"),
                ],
                [
                    InlineKeyboardButton("Soft Auto", callback_data="strategy:set:mid:inventory_soft_limit_usd:0"),
                    InlineKeyboardButton("Hard Auto", callback_data="strategy:set:mid:inventory_hard_limit_usd:0"),
                    InlineKeyboardButton("Budget Off", callback_data="strategy:set:mid:expected_budget_usd:0"),
                ],
                [
                    InlineKeyboardButton("Custom Soft", callback_data="strategy:input:mid:inventory_soft_limit_usd"),
                    InlineKeyboardButton("Custom Hard", callback_data="strategy:input:mid:inventory_hard_limit_usd"),
                    InlineKeyboardButton("Custom Budget", callback_data="strategy:input:mid:expected_budget_usd"),
                ],
            ]
        else:
            # Mid setup exposes the core controls plus the wired ladder knobs.
            # Levels/size_curve stay on the card because the mid mapping
            # consumes them (engine_runtime maps levels->ladder_levels and
            # size_curve->ladder_curve): removing the buttons would orphan a
            # live feature, so they ship alongside the leverage controls.
            rows = [
                [
                    InlineKeyboardButton("Margin $50", callback_data="strategy:set:mid:notional_usd:50"),
                    InlineKeyboardButton("Margin $100", callback_data="strategy:set:mid:notional_usd:100"),
                    InlineKeyboardButton("Margin $250", callback_data="strategy:set:mid:notional_usd:250"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Margin", callback_data="strategy:input:mid:notional_usd"),
                ],
                *_leverage_button_rows("mid", product_max_leverage),
                [
                    InlineKeyboardButton(
                        "✍️ Custom Leverage",
                        callback_data="strategy:input:mid:mm_leverage_override",
                    ),
                ],
                [
                    InlineKeyboardButton("Tight 2bp", callback_data="strategy:set:mid:spread_bp:2"),
                    InlineKeyboardButton("Spread 5bp", callback_data="strategy:set:mid:spread_bp:5"),
                    InlineKeyboardButton("Spread 25bp", callback_data="strategy:set:mid:spread_bp:25"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Spread", callback_data="strategy:input:mid:spread_bp"),
                ],
                # LADDER: levels split the side's margin into rungs stepping away
                # from mid (same total deployment); size_curve shapes how the
                # per-level size is distributed. Both are read by the mid mapping.
                [
                    InlineKeyboardButton("Levels 1", callback_data="strategy:set:mid:levels:1"),
                    InlineKeyboardButton("2", callback_data="strategy:set:mid:levels:2"),
                    InlineKeyboardButton("4", callback_data="strategy:set:mid:levels:4"),
                    InlineKeyboardButton("✍️", callback_data="strategy:input:mid:levels"),
                ],
                [
                    InlineKeyboardButton("Curve Flat", callback_data="strategy:set_text:mid:size_curve:flat"),
                    InlineKeyboardButton("Linear", callback_data="strategy:set_text:mid:size_curve:linear"),
                    InlineKeyboardButton("Geometric", callback_data="strategy:set_text:mid:size_curve:geometric"),
                ],
                [
                    InlineKeyboardButton("⚡ Aggressive", callback_data="strategy:set_text:mid:mid_execution_mode:aggressive"),
                    InlineKeyboardButton("Normal", callback_data="strategy:set_text:mid:mid_execution_mode:normal"),
                    InlineKeyboardButton("Passive", callback_data="strategy:set_text:mid:mid_execution_mode:passive"),
                ],
                # RUN DURATION: a hard cap for Mid — the session stops itself after
                # this many minutes (0/unset = runs until you stop it). Custom lets
                # you type any value. mm_duration_minutes is honored by the engine.
                [
                    InlineKeyboardButton("Duration 30m", callback_data="strategy:set:mid:mm_duration_minutes:30"),
                    InlineKeyboardButton("2h", callback_data="strategy:set:mid:mm_duration_minutes:120"),
                    InlineKeyboardButton("Until stopped", callback_data="strategy:set:mid:mm_duration_minutes:0"),
                    InlineKeyboardButton("✍️ Custom Duration", callback_data="strategy:input:mid:mm_duration_minutes"),
                ],
                # CADENCE: Mid runs on a fast cycle (capped at ~8s); Custom Interval
                # sets interval_seconds (faster is honored down to the ~3s venue
                # floor). The Execution buttons above are the primary cadence/quote-
                # life control (Aggressive/Normal/Passive).
                [
                    InlineKeyboardButton("Interval 5s", callback_data="strategy:set:mid:interval_seconds:5"),
                    InlineKeyboardButton("8s", callback_data="strategy:set:mid:interval_seconds:8"),
                    InlineKeyboardButton("✍️ Custom Interval", callback_data="strategy:input:mid:interval_seconds"),
                ],
                [
                    InlineKeyboardButton("Short −0.5", callback_data="strategy:set:mid:directional_bias:-0.5"),
                    InlineKeyboardButton("Neutral", callback_data="strategy:set:mid:directional_bias:0"),
                    InlineKeyboardButton("Long +0.5", callback_data="strategy:set:mid:directional_bias:0.5"),
                ],
            ]
    elif strategy == "dn":
        if section == "setup":
            # Engine-v2 Delta Neutral knobs: per-leg size, hold duration, and how
            # many open→hold→close cycles to run. The short is strictly 1x, so
            # there is no leverage control here.
            rows = [
                [
                    InlineKeyboardButton("Size $50", callback_data="strategy:set:dn:fixed_margin_usd:50"),
                    InlineKeyboardButton("Size $100", callback_data="strategy:set:dn:fixed_margin_usd:100"),
                    InlineKeyboardButton("Size $250", callback_data="strategy:set:dn:fixed_margin_usd:250"),
                ],
                [
                    InlineKeyboardButton("Min hold 1h", callback_data="strategy:set:dn:dn_hold_seconds:3600"),
                    InlineKeyboardButton("Min hold 6h", callback_data="strategy:set:dn:dn_hold_seconds:21600"),
                    InlineKeyboardButton("Min hold 24h", callback_data="strategy:set:dn:dn_hold_seconds:86400"),
                ],
                [
                    InlineKeyboardButton("1 Cycle", callback_data="strategy:set:dn:dn_cycles:1"),
                    InlineKeyboardButton("5 Cycles", callback_data="strategy:set:dn:dn_cycles:5"),
                    InlineKeyboardButton("10 Cycles", callback_data="strategy:set:dn:dn_cycles:10"),
                ],
                [
                    InlineKeyboardButton("✍️ Custom Size", callback_data="strategy:input:dn:fixed_margin_usd"),
                    InlineKeyboardButton("✍️ Custom Hold (s)", callback_data="strategy:input:dn:dn_hold_seconds"),
                ],
            ]
        else:
            rows = [
                [
                    InlineKeyboardButton("SL 2%", callback_data="strategy:set:dn:sl_pct:2"),
                    InlineKeyboardButton("SL 5%", callback_data="strategy:set:dn:sl_pct:5"),
                    InlineKeyboardButton("SL 10%", callback_data="strategy:set:dn:sl_pct:10"),
                    InlineKeyboardButton("SL Off", callback_data="strategy:set:dn:sl_pct:0"),
                ],
                [
                    InlineKeyboardButton("TP 2%", callback_data="strategy:set:dn:tp_pct:2"),
                    InlineKeyboardButton("TP 5%", callback_data="strategy:set:dn:tp_pct:5"),
                    InlineKeyboardButton("TP 10%", callback_data="strategy:set:dn:tp_pct:10"),
                    InlineKeyboardButton("TP Off", callback_data="strategy:set:dn:tp_pct:0"),
                ],
                [
                    InlineKeyboardButton("Custom TP", callback_data="strategy:input:dn:tp_pct"),
                    InlineKeyboardButton("Custom SL", callback_data="strategy:input:dn:sl_pct"),
                ],
                [
                    InlineKeyboardButton("Drift 3%", callback_data="strategy:set:dn:dn_max_drift_pct:3"),
                    InlineKeyboardButton("Drift 5%", callback_data="strategy:set:dn:dn_max_drift_pct:5"),
                    InlineKeyboardButton("Drift 10%", callback_data="strategy:set:dn:dn_max_drift_pct:10"),
                ],
                [
                    InlineKeyboardButton("Auto-Close ON", callback_data="strategy:set:dn:auto_close_on_maintenance:1"),
                    InlineKeyboardButton("Auto-Close OFF", callback_data="strategy:set:dn:auto_close_on_maintenance:0"),
                ],
            ]

    rows.append([InlineKeyboardButton("◀ Back", callback_data=f"strategy:config:{strategy}")])
    return InlineKeyboardMarkup(rows)


def _build_bro_preview_text(telegram_id: int) -> str:
    network, settings = get_user_settings(telegram_id)
    conf = settings.get("strategies", {}).get("bro", {})
    budget = float(conf.get("budget_usd", 500))
    risk_level = conf.get("risk_level", "balanced")
    max_positions = int(conf.get("max_positions", 3))
    leverage_cap = int(conf.get("leverage_cap", 5))
    tp_pct = float(conf.get("tp_pct", 2.0))
    sl_pct = float(conf.get("sl_pct", 1.5))
    min_confidence = float(conf.get("min_confidence", 0.65))
    products = conf.get("products", get_perp_products()[:6] or ["BTC", "ETH", "SOL"])
    max_loss = float(conf.get("max_loss_pct", 15))
    cycle_seconds = int(conf.get("cycle_seconds", 300))

    available_margin = 0.0
    client = get_user_readonly_client(telegram_id)
    if client:
        try:
            bal = _cached_user_balance(telegram_id)
            available_margin = _wallet_collateral_usd_from_balance(bal)
        except Exception:
            pass

    from src.nadobro.strategy.bot_runtime import get_user_bot_status
    bot_status = get_user_bot_status(telegram_id)
    is_running = bool(bot_status.get("running") and bot_status.get("strategy") == "bro")
    if is_running:
        status_emoji = "⏸️" if bool(bot_status.get("is_paused")) else "🟢"
        status_label = "PAUSED" if bool(bot_status.get("is_paused")) else "LIVE"
    else:
        status_emoji = "🟠"
        status_label = "READY"

    wallet_ready, _wallet_msg = ensure_active_wallet_ready(telegram_id, verify_on_chain=False)
    wallet_info = get_user_wallet_info(telegram_id, verify_signer=False) or {}
    wallet_addr = str(wallet_info.get("active_address") or "")
    wallet_short = "N/A"
    if wallet_addr:
        wallet_short = f"{wallet_addr[:6]}...{wallet_addr[-4:]}" if len(wallet_addr) >= 10 else wallet_addr
    account_status = "✅ Connected" if wallet_ready else "⚠️ Setup Needed"

    risk_emoji = {"conservative": "🛡️", "balanced": "⚖️", "aggressive": "🔥"}.get(risk_level, "⚖️")
    products_str = ", ".join(products)
    session_volume = float(bot_status.get("session_volume_usd") or 0.0)
    session_pnl = float((bot_status.get("bro_state") or {}).get("total_pnl") or 0.0)
    trade_count = int((bot_status.get("bro_state") or {}).get("trade_count") or 0)
    active_positions = len((bot_status.get("bro_state") or {}).get("active_positions") or [])
    warning = ""
    if not wallet_ready:
        warning = "⚠️ Open Wallet to link your 1CT signer and fund this mode\\."
    elif available_margin < budget * 0.2:
        warning = f"⚠️ Keep at least {escape_md(f'${budget * 0.2:,.2f}')} available for BRO allocations\\."

    return (
        "🧠 *Alpha Agent Dashboard*\n"
        f"Status: {status_emoji} *{escape_md(status_label)}*\n\n"
        "🔑 *Account*\n"
        f"• Status: *{escape_md(account_status)}*\n"
        f"• Wallet: `{escape_md(wallet_short)}`\n"
        f"• Balance: *{escape_md(f'${available_margin:,.2f}')}*\n\n"
        "⚙️ *Configuration*\n"
        f"• Budget: *{escape_md(f'${budget:,.0f}')}*\n"
        f"• Risk: {escape_md(risk_emoji)} *{escape_md(risk_level.upper())}*\n"
        f"• Assets: *{escape_md(products_str)}*\n"
        f"• Max Positions: *{escape_md(str(max_positions))}*\n"
        f"• Max Leverage: *{escape_md(f'{leverage_cap}x')}*\n"
        f"• TP/SL: *{escape_md(f'{tp_pct:.1f}% / {sl_pct:.1f}%')}*\n"
        f"• Min Confidence: *{escape_md(f'{min_confidence:.0%}')}*\n"
        f"• Cycle: *{escape_md(f'{cycle_seconds}s')}*\n"
        f"• Max Loss: *{escape_md(f'{max_loss:.0f}%')}*\n\n"
        "📊 *Statistics*\n"
        f"• Total Volume: *{escape_md(f'${session_volume:,.2f}')}*\n"
        f"• Trades: *{escape_md(str(trade_count))}*\n"
        f"• Open Positions: *{escape_md(str(active_positions))}*\n"
        f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n\n"
        "ℹ️ *How it works*\n"
        "Scans supported markets, scores setups with AI and sentiment, then opens only high\\-confidence trades under risk guardrails\\."
        + (f"\n\n{warning}" if warning else "")
    )


def _render_strategy_preview_card(
    telegram_id: int,
    strategy_id: str,
    product: str,
    vol_market: str | None = None,
) -> tuple[str, float | None]:
    """One worker hop for the whole preview card (text + MM breakdown + mid bias).

    Previously this was two or three sequential ``run_blocking`` calls, each
    paying thread-pool queue time on a starved event loop.
    """
    text = _build_strategy_preview_text(telegram_id, strategy_id, product, vol_market)
    if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
        text = _append_mm_pretrade_breakdown(telegram_id, strategy_id, product, text)
    mid_bias = _mid_bias_value(telegram_id) if strategy_id == "mid" else None
    return text, mid_bias


def _append_mm_pretrade_breakdown(
    telegram_id: int,
    strategy_id: str,
    product: str,
    base_preview: str,
) -> str:
    """Phase 3 pre-trade card: appends a sizing/fee breakdown for MM strategies.

    Numbers come from ``mm_dashboard.build_pretrade_breakdown`` so the preview
    and the live ``/mm_status`` command stay in sync.
    """
    try:
        from src.nadobro.strategy import mm_dashboard
        from src.nadobro.venue.nado_archive import get_pair_24h_volume_usd

        network, settings = get_user_settings(telegram_id)
        conf = settings.get("strategies", {}).get(strategy_id, {})
        from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage
        try:
            from src.nadobro.config import get_product_max_leverage as _gpml
            _pair_max = float(_gpml(product, network=network))
        except Exception:
            _pair_max = None
        leverage = resolve_mm_session_leverage(conf, _pair_max)
        wallet_collateral = None
        try:
            # F6: read from the per-process TTL cache so we don't double-fetch
            # the balance after _build_strategy_preview_text just fetched it.
            v = _wallet_collateral_usd_from_balance(_cached_user_balance(telegram_id))
            wallet_collateral = v if v > 0 else None
        except Exception:
            wallet_collateral = None
        pair_volume = None
        if conf.get("participation_preset"):
            try:
                pid = get_product_id(product, network=network)
                if pid is not None:
                    pair_volume = get_pair_24h_volume_usd(
                        network=network, product_id=int(pid), cache_only=True
                    )
            except Exception:
                pair_volume = None
        breakdown = mm_dashboard.build_pretrade_breakdown(
            strategy_id=strategy_id,
            conf=conf,
            network=network,
            product=product,
            leverage=leverage,
            wallet_collateral_usd=wallet_collateral,
            pair_24h_volume_usd=pair_volume,
        )
        lines = mm_dashboard.render_pretrade_card_lines(breakdown)
    except Exception:
        logger.warning("Failed to render pre-trade breakdown for user=%s strategy=%s", telegram_id, strategy_id, exc_info=True)
        return base_preview

    body = "\n".join(f"• {escape_md(line)}" for line in lines)
    return f"{base_preview}\n\n📐 *Pre\\-Trade Breakdown*\n{body}"


def _build_strategy_preview_text(
    telegram_id: int,
    strategy_id: str,
    product: str,
    vol_market: str | None = None,
) -> str:
    names = {
        "grid": "GRID",
        "rgrid": "Reverse GRID",
        "dgrid": "Dynamic GRID",
        "mid": "Mid Mode",
        "dn": "Delta Neutral",
        "vol": "Volume Bot",
    }
    network, settings = get_user_settings(telegram_id)
    conf = settings.get("strategies", {}).get(strategy_id, {})
    margin_usd = float(conf.get("notional_usd", 100.0))
    cycle_notional_cfg = float(conf.get("cycle_notional_usd", margin_usd))
    spread_bp = float(conf.get("spread_bp", 5.0))
    if strategy_id == "rgrid":
        spread_bp = float(conf.get("rgrid_spread_bp", conf.get("grid_spread_bp", spread_bp)))
    interval_seconds = int(conf.get("interval_seconds", 60))
    tp_pct = float(conf.get("tp_pct", 1.0))
    sl_pct = float(conf.get("sl_pct", _default_sl_pct(strategy_id)))
    available_margin = 0.0
    mid = 0.0
    funding_rate = 0.0
    # F6: route through the per-process TTL balance cache so the immediate
    # follow-up call from _append_mm_pretrade_breakdown reuses this fetch.
    bal = _cached_user_balance(telegram_id)
    available_margin = _wallet_collateral_usd_from_balance(bal)
    # {} = no answer yet (the cache is warming): unknown, never "$0.00".
    balance_txt = escape_md(f"${available_margin:,.2f}" if bal else "updating…")
    client = get_user_readonly_client(telegram_id)

    # CEO directive (2026-05): MM family and Volume Perp run at per-asset MAX
    # leverage at runtime (mm_bot.py / volume_bot.py overwrite state["leverage"]
    # at cycle start). Reflect that in the preview so the dashboard shows what
    # the bot will actually use, and so the budget preflight uses the real value.
    if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
        from src.nadobro.strategy.strategy_registry import resolve_mm_session_leverage
        try:
            from src.nadobro.config import get_product_max_leverage as _gpml
            _pair_max = float(_gpml(product, network=network))
        except Exception:
            _pair_max = None
        leverage = resolve_mm_session_leverage(conf, _pair_max)
        # What the run will hand the engine. A copy: ``conf`` is the stored settings
        # and also goes to the session snapshot below.
        run_conf = {**conf, "product": product, "leverage": leverage, "pair_max_leverage": _pair_max or 0.0}
        size_note = _size_mismatch_note(run_conf)
        size_note = f"• {size_note}" if size_note else ""
    elif strategy_id == "vol":
        if (vol_market or "perp").lower() == "spot":
            leverage = 1.0
        else:
            try:
                from src.nadobro.config import get_product_max_leverage as _gpml
                leverage = float(_gpml(product, network=network))
            except Exception:
                leverage = 1.0
    else:
        leverage = float(settings.get("default_leverage", 3))
    if strategy_id == "dn":
        leverage = max(1.0, min(leverage, 5.0))
    wallet_for_preflight = available_margin if available_margin > 0 else None
    mm_budget_ok, mm_collateral_budget, mm_required_min_collateral, mm_min_order_notional, mm_max_quotes_est, mm_margin_per_quote_est = _mm_cycle_budget_preflight(
        strategy_id, conf, leverage, wallet_usdt=wallet_for_preflight
    )

    def _fmt_usd(value: float) -> str:
        return f"${value:,.2f}"

    # Don't pass the SDK client into catalog lookups — a cold catalog would
    # fetch on this tap. Cached/static is enough for the preview card.
    dn_pair = get_dn_pair(product, network=network) if strategy_id == "dn" else {}
    if client:
        try:
            user = get_user(telegram_id)
            network = user.network_mode.value if user else "mainnet"
            vm_prev = str(vol_market or "perp").strip().lower() if strategy_id == "vol" else "perp"
            if strategy_id == "vol" and vm_prev == "spot":
                sym = normalize_volume_spot_symbol(product)
                pid = get_spot_product_id(sym, network=network)
            else:
                pid = get_product_id(product, network=network)
            if pid is not None:
                mp = client.get_market_price(pid, cache_only=True)
                mid = float(mp.get("mid", 0) or 0.0)
                if strategy_id == "vol" and vm_prev == "spot":
                    funding_rate = 0.0
                else:
                    fr = client.get_funding_rate(pid, cache_only=True) or {}
                    funding_rate = float(fr.get("funding_rate", 0) or 0.0)
        except Exception:
            pass

    bot_status = get_user_bot_status(telegram_id) or {}
    active_same_strategy = (
        str(bot_status.get("strategy") or "").lower() == strategy_id
        and str(bot_status.get("product") or "").upper() == str(product or "").upper()
    )
    if strategy_id == "vol":
        vm_prev = str(vol_market or "perp").strip().lower()
        st_vm = str(bot_status.get("vol_market") or "perp").strip().lower()
        active_same_strategy = active_same_strategy and st_vm == vm_prev
    if active_same_strategy and bool(bot_status.get("running")):
        status_emoji = "⏸️" if bool(bot_status.get("is_paused")) else "🟢"
        status_label = "PAUSED" if bool(bot_status.get("is_paused")) else "LIVE"
    elif active_same_strategy:
        status_emoji = "⚪"
        status_label = "STOPPED"
    else:
        status_emoji = "🟠"
        status_label = "READY"

    wallet_ready, _wallet_msg = ensure_active_wallet_ready(telegram_id, verify_on_chain=False)
    wallet_info = get_user_wallet_info(telegram_id, verify_signer=False) or {}
    wallet_addr = str(wallet_info.get("active_address") or "")
    wallet_short = "N/A"
    if wallet_addr:
        wallet_short = f"{wallet_addr[:6]}...{wallet_addr[-4:]}" if len(wallet_addr) >= 10 else wallet_addr
    account_status = "✅ Connected" if wallet_ready else "⚠️ Setup Needed"

    warning = ""
    if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
        # The start guard's own sum (bot_runtime._run_mm_start_guard refuses below
        # it), for all four: D-Grid used to divide its margin by the leverage and
        # say $37 where the start wanted $132, and the others warned only below the
        # margin itself (ui-dgrid-required-margin-understated).
        # tests/handlers/test_start_card_margin_and_markup.py holds the two together.
        required_margin = margin_usd if margin_usd > 0 else cycle_notional_cfg / max(1.0, leverage)
        inventory_soft_limit = float(conf.get("inventory_soft_limit_usd") or margin_usd * 0.6)
        recommended_available = (
            required_margin + inventory_soft_limit / max(leverage, 1.0) + max(5.0, required_margin * 0.20)
        )
        if not wallet_ready:
            warning = "⚠️ Open Wallet to link your 1CT signer and fund this mode\\."
        elif available_margin + 1e-9 < recommended_available:
            warning = _loc_fmt(
                "⚠️ Start needs about *{total}* available \\({margin} margin \\+ {buffer} buffer\\)\\.",
                total=_fmt_usd(recommended_available), margin=_fmt_usd(required_margin),
                buffer=_fmt_usd(recommended_available - required_margin),
            )
        if not mm_budget_ok:
            warning += ("\n" if warning else "") + (
                f"⚠️ Collateral looks tight for MM quoting \\(each resting order \\~*{escape_md(_fmt_usd(mm_min_order_notional))}* notional\\)\\.\n"
                f"Budget after wallet cap: *{escape_md(_fmt_usd(mm_collateral_budget))}* · Need \\~*{escape_md(_fmt_usd(mm_required_min_collateral))}* for one quote "
                f"\\(\\~*{escape_md(_fmt_usd(mm_margin_per_quote_est))}* est\\. margin at *{escape_md(f'{leverage:.0f}x')}*\\)\\."
            )
    mid_str = f"${fmt_price(mid, product)}" if mid > 0 else "N/A"

    # Stats belong to the ONE strategy currently held in bot_status. Only show
    # them on that strategy's dashboard — otherwise the last run (e.g. D-Grid)
    # leaks its volume/PnL onto every other mode's dashboard. Each mode is
    # unique and shows only its own session.
    _stats_owner = str(bot_status.get("strategy") or "").lower() == strategy_id
    trades_count = int(bot_status.get("session_trade_count") or 0) if _stats_owner else 0
    session_volume = float(bot_status.get("session_volume_usd") or 0.0) if _stats_owner else 0.0
    session_fees = float(bot_status.get("session_fees_usd") or 0.0) if _stats_owner else 0.0
    session_pnl = float(bot_status.get("session_analytics_pnl_usd") or 0.0) if _stats_owner else 0.0

    # Route the MM dashboards through the SAME venue-authoritative, per-run
    # source as /status (get_live_session_snapshot) for THIS strategy's latest
    # run. PnL is per-SESSION = realized (this run, gross) + current open uPnL,
    # updated in real time — not a per-position figure. Falls back to the
    # bot_status values above when no session exists or the read fails.
    _snapshot_applied = False
    if strategy_id in ("grid", "rgrid", "dgrid", "mid"):
        try:
            from src.nadobro.models.database import get_strategy_sessions_by_user
            from src.nadobro.trading.live_session import get_live_session_snapshot

            _runs = get_strategy_sessions_by_user(
                telegram_id, strategy=strategy_id, network=network, limit=1
            )
            if _runs:
                # client=None: use the DB position row. A live venue read on
                # a stale row is what made opening a strategy hang the tap.
                _snap = get_live_session_snapshot(
                    telegram_id, network, _runs[0], state=conf, client=None
                )
                session_volume = float(_snap.get("volume") or 0.0)
                session_fees = float(_snap.get("fees") or 0.0)
                trades_count = int(_snap.get("fills") or 0)
                session_pnl = float(_snap.get("session_pnl") or 0.0)
                _snapshot_applied = True
        except Exception:  # pragma: no cover - dashboard must always render
            logger.debug("live-session snapshot for dashboard failed", exc_info=True)

    if strategy_id == "vol":
        # Volume is spot-only as of 2026-05. "Session margin" doubles as the
        # per-cycle notional; the bot rotates that amount through one
        # post-only buy → wait fill → post-only sell loop per cycle.
        session_margin = float(conf.get("session_margin_usd") or conf.get("fixed_margin_usd") or 100.0)
        target_volume = float(conf.get("target_volume_usd") or 10000.0)
        tp_pct_vol = float(conf.get("tp_pct") or 0.0)
        tp_txt_vol = f"{tp_pct_vol:.2f}%" if tp_pct_vol > 0 else "off"
        sl_pct_vol = float(conf.get("sl_pct") or 0.5)
        from src.nadobro.config import EST_FEE_RATE as _SPOT_FEE_RATE_EST
        maker_fee_rate = conf.get("vol_maker_fee_rate")
        if maker_fee_rate is None:
            try:
                from src.nadobro.venue.product_catalog import get_spot_maker_fee_rate

                maker_fee_rate = get_spot_maker_fee_rate(product, network=network)
            except Exception:
                maker_fee_rate = None
        if maker_fee_rate is None and conf.get("vol_maker_fee_bp") is not None:
            maker_fee_rate = float(conf.get("vol_maker_fee_bp") or 0.0) / 10_000.0
        if maker_fee_rate is None:
            maker_fee_rate = _SPOT_FEE_RATE_EST
        maker_fee_bp = float(maker_fee_rate) * 10_000.0
        volume_done = float(bot_status.get("volume_done_usd") or 0.0)
        volume_remaining = float(
            bot_status.get("volume_remaining_usd") or max(0.0, target_volume - volume_done)
        )
        if _stats_owner:
            session_fees = float(bot_status.get("session_fees_usd") or session_fees)
            session_pnl = float(bot_status.get("session_realized_pnl_usd") or session_pnl)
        # Each cycle pushes 2× session_margin of volume (buy leg + sell leg).
        est_cycles = max(1, int((target_volume + (2 * session_margin) - 1) // (2 * session_margin))) if session_margin > 0 else 0
        est_fees_usd = target_volume * float(maker_fee_rate)
        est_pnl_at_sl_usd = -session_margin * (sl_pct_vol / 100.0) if sl_pct_vol > 0 else 0.0
        market_label = f"{str(product).upper()} SPOT"
        phase = str(bot_status.get("vol_phase") or "idle").upper()
        warning = ""
        if not wallet_ready:
            warning = "⚠️ Open Wallet to link your 1CT signer and fund this mode\\."
        elif bal and available_margin < session_margin:
            warning = (
                f"⚠️ Add margin before starting "
                f"\\(need {escape_md(_fmt_usd(session_margin))}\\)\\."
            )
        return (
            "🔁 *Volume Bot Dashboard*\n"
            f"Status: {status_emoji} *{status_label}*\n\n"
            "🔑 *Account*\n"
            f"• Status: *{escape_md(account_status)}*\n"
            f"• Wallet: `{escape_md(wallet_short)}`\n"
            f"• Balance: *{balance_txt}*\n\n"
            "⚙️ *Configuration*\n"
            f"• Market: *{escape_md(market_label)}*\n"
            f"• Session margin: *{escape_md(_fmt_usd(session_margin))}*\n"
            f"• Take profit: *{escape_md(tp_txt_vol)}*\n"
            f"• Stop loss: *{escape_md(f'{sl_pct_vol:.2f}%')}*\n"
            f"• Target volume: *{escape_md(_fmt_usd(target_volume))}*\n\n"
            "🧮 *Pre\\-flight analytics*\n"
            f"• Est\\. cycles to target: *{escape_md(str(est_cycles))}*\n"
            f"• Est\\. fees \\(maker {escape_md(f'{maker_fee_bp:.1f}bp')}\\): *{escape_md(_fmt_usd(est_fees_usd))}*\n"
            f"• Est\\. PnL if SL hits: *{escape_md(f'{est_pnl_at_sl_usd:+,.2f} USD')}*\n"
            f"• Slippage: *post\\-only \\(maker fills only\\)*\n\n"
            "📊 *Live statistics*\n"
            f"• Volume done: *{escape_md(_fmt_usd(volume_done))}* / *{escape_md(_fmt_usd(target_volume))}*\n"
            f"• Volume remaining: *{escape_md(_fmt_usd(volume_remaining))}*\n"
            f"• Fees paid: *{escape_md(_fmt_usd(session_fees))}*\n"
            f"• Realized PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n"
            f"• Phase: *{escape_md(phase)}*\n\n"
            "ℹ️ *How it works*\n"
            "Post\\-only spot buy at the bid → wait for fill → post\\-only sell at the ask\\. "
            "Loop repeats until target volume is reached, or the session TP/SL halts the bot at "
            f"*{escape_md(f'{tp_txt_vol} / {sl_pct_vol:.2f}%')}* of margin\\."
            + (f"\n\n{warning}" if warning else "")
        )

    if strategy_id == "dgrid":
        levels = int(conf.get("levels", 4) or 4)
        trend_on = float(conf.get("dgrid_trend_on_variance_ratio", 1.25))
        range_on = float(conf.get("dgrid_range_on_variance_ratio", 1.15))
        _step_txt = f"{_running_step_bp('dgrid', conf):.1f}bp"
        _dg_sl = float(conf.get("rgrid_stop_loss_pct", conf.get("sl_pct", _default_sl_pct("dgrid"))) or 0.0)
        _dg_spread_key = "rgrid_spread_bp" if float(conf.get("rgrid_spread_bp", 0) or 0) > 0 else "dgrid_spread_bp"
        _dg_plan = rgrid_trigger_plan(run_conf, _dg_sl, spread_key=_dg_spread_key)
        _dg_trend_lbl = (
            f"{_dg_plan.levels} rungs/side x {float(_dg_plan.step_pct) * 10000.0:.0f}bp"
            if float(conf.get("dgrid_trend_follow", 1) or 0) >= 0.5
            and not _dgrid_no_triggers({**conf, "product": product}, network) else "off (Grid only)"
        )
        phase = str(bot_status.get("dgrid_phase") or "grid").upper()
        variance = float(bot_status.get("dgrid_variance_ratio") or 0.0)
        realized_move = float(bot_status.get("dgrid_realized_move_bp") or 0.0)
        reset_bp = float(bot_status.get("dgrid_reset_threshold_bp") or 0.0)
        if _stats_owner and not _snapshot_applied:
            session_volume = float(bot_status.get("session_notional_done_usd") or session_volume)
            session_pnl = float(bot_status.get("rgrid_last_cycle_pnl_usd") or session_pnl)
        return (
            "⚡ *Dynamic GRID Dashboard*\n"
            f"Status: {status_emoji} *{status_label}*\n\n"
            "🔑 *Account*\n"
            f"• Status: *{escape_md(account_status)}*\n"
            f"• Wallet: `{escape_md(wallet_short)}`\n"
            f"• Balance: *{balance_txt}*\n\n"
            "⚙️ *Configuration*\n"
            f"• Market: *{escape_md(product)}\\-PERP*\n"
            f"• Margin \\(collateral cap\\): *{escape_md(_fmt_usd(margin_usd))}*\n"
            f"{size_note}"
            f"• Est\\. max resting quotes: *{escape_md(str(mm_max_quotes_est))}* \\| "
            f"*\\~{escape_md(_fmt_usd(mm_margin_per_quote_est))}* margin/quote \\(est\\.\\)\n"
            f"• Levels: *{escape_md(str(levels))}* \\| "
            f"Starting spread: *{escape_md(_ladder_spread_text('dgrid', run_conf))}*"
            f"{_band_cap_note(run_conf, network, levels)}\n"
            f"• Phase: *{escape_md(phase)}* \\| Variance: *{escape_md(f'{variance:.2f}')}*\n"
            f"• Realized move: *{escape_md(f'{realized_move:.1f}bp')}* \\| Reset: *{escape_md(f'{reset_bp:.1f}bp')}*\n"
            f"• Hysteresis: *{escape_md(f'{range_on:.2f} / {trend_on:.2f}')}* \\| Spread: *{escape_md(_step_txt)}*\n"
            f"• Trend phase: *{escape_md(_dg_trend_lbl)}*\n\n"
            "📊 *Statistics*\n"
            f"• Total Volume: *{escape_md(_fmt_usd(session_volume))}*\n"
            f"• Total Trades: *{escape_md(str(trades_count))}*\n"
            f"• Fees Paid: *{escape_md(_fmt_usd(session_fees))}*\n"
            f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n\n"
            "ℹ️ *How it works*\n"
            "Rests a maker ladder in ranging regimes and switches to the Reverse GRID "
            "trigger ladder \\(pyramids with the move, one trailing venue stop\\) when "
            "the variance ratio or a sustained drift says trend — and back when it stalls\\."
            + (f"\n\n{warning}" if warning else "")
        )

    if strategy_id == "grid":
        levels = int(conf.get("levels", 2) or 2)
        _step_txt = f"{_running_step_bp('grid', conf):.1f}bp"
        reset_threshold = float(conf.get("grid_reset_threshold_pct", 0.8))
        reset_timeout = int(conf.get("grid_reset_timeout_seconds", 120))
        if _stats_owner and not _snapshot_applied:
            session_volume = float(bot_status.get("session_notional_done_usd") or session_volume)
        return (
            "📊 *GRID Dashboard*\n"
            f"Status: {status_emoji} *{status_label}*\n\n"
            "🔑 *Account*\n"
            f"• Status: *{escape_md(account_status)}*\n"
            f"• Wallet: `{escape_md(wallet_short)}`\n"
            f"• Balance: *{balance_txt}*\n\n"
            "⚙️ *Configuration*\n"
            f"• Market: *{escape_md(product)}\\-PERP*\n"
            f"• Margin \\(collateral cap\\): *{escape_md(_fmt_usd(margin_usd))}*\n"
            f"{size_note}"
            f"• Est\\. max resting quotes: *{escape_md(str(mm_max_quotes_est))}* \\| "
            f"*\\~{escape_md(_fmt_usd(mm_margin_per_quote_est))}* margin/quote \\(est\\.\\)\n"
            f"• Levels: *{escape_md(str(levels))}*{_band_cap_note(run_conf, network, levels)}\n"
            f"• Spread: *{escape_md(_ladder_spread_text('grid', run_conf))}*\n"
            f"• Timing: *{escape_md(_interval_text(strategy_id, interval_seconds))}*\n"
            f"• Leverage: *{escape_md(f'MAX ({leverage:.0f}x per-asset)')}*\n"
            f"• Reset: *{escape_md(f'{reset_threshold:.2f}% / {reset_timeout}s')}*\n"
            f"• TP/SL: *{escape_md(f'{tp_pct:.1f}% / {sl_pct:.1f}%')}*\n\n"
            "📊 *Statistics*\n"
            f"• Total Volume: *{escape_md(_fmt_usd(session_volume))}*\n"
            f"• Total Trades: *{escape_md(str(trades_count))}*\n"
            f"• Fees Paid: *{escape_md(_fmt_usd(session_fees))}*\n"
            f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n"
            f"• Est\\. quote depth cap: *{escape_md(str(mm_max_quotes_est))}* resting \\(wallet \\& collateral limited\\)\n\n"
            "ℹ️ *How it works*\n"
            "Places maker\\-only bids and asks around the market to harvest spread\\."
            + (f"\n\n{warning}" if warning else "")
        )

    if strategy_id == "rgrid":
        levels = int(conf.get("levels", 4) or 4)
        grid_tp = float(conf.get("rgrid_take_profit_pct", conf.get("grid_take_profit_pct", tp_pct)))
        max_loss_pct = float(conf.get("rgrid_stop_loss_pct", conf.get("grid_stop_loss_pct", sl_pct)))
        # What the trigger engine will actually run (one plan with the mapper).
        _rg_plan = rgrid_trigger_plan(run_conf, max_loss_pct)
        _rg_step_bp = float(_rg_plan.step_pct) * 10000.0
        _rg_stop_pct = float(_rg_plan.stop_pct) * 100.0
        _rg_trail_pct = float(_rg_plan.trail_arm_pct) * 100.0
        _rg_chop = "On" if float(conf.get("rgrid_chop_stand_down", 1) or 0) >= 0.5 else "Off"
        _rg_rungs = f"{_rg_plan.levels}/side" + (
            f" (requested {levels}; 12 max)" if _rg_plan.levels_capped else ""
        )
        if _stats_owner and not _snapshot_applied:
            session_volume = float(bot_status.get("session_notional_done_usd") or session_volume)
            session_pnl = float(bot_status.get("rgrid_last_cycle_pnl_usd") or session_pnl)
        return (
            "🧮 *Reverse GRID Dashboard*\n"
            f"Status: {status_emoji} *{status_label}*\n\n"
            "🔑 *Account*\n"
            f"• Status: *{escape_md(account_status)}*\n"
            f"• Wallet: `{escape_md(wallet_short)}`\n"
            f"• Balance: *{balance_txt}*\n\n"
            "⚙️ *Configuration*\n"
            f"• Market: *{escape_md(product)}\\-PERP*\n"
            f"• Margin \\(collateral cap\\): *{escape_md(_fmt_usd(margin_usd))}*\n"
            f"{size_note}"
            f"• Est\\. max resting quotes: *{escape_md(str(mm_max_quotes_est))}* \\| "
            f"*\\~{escape_md(_fmt_usd(mm_margin_per_quote_est))}* margin/quote \\(est\\.\\)\n"
            f"• Rungs: *{escape_md(_rg_rungs)}* \\| Step: *{escape_md(f'{_rg_step_bp:.0f}bp')}*"
            + (f" \\(spread {escape_md(f'{spread_bp:.0f}bp')} floored\\)" if _rg_plan.step_floored else "")
            + "\n"
            f"• Per rung: *{escape_md(rgrid_rung_usd_text(float(_rg_plan.rung_quote)))}*\n"
            f"• Timing: *{escape_md(_interval_text(strategy_id, interval_seconds))}*\n"
            f"• Leverage: *{escape_md(f'MAX ({leverage:.0f}x per-asset)')}*\n"
            f"• Stop / Trail: *{escape_md(f'{_rg_stop_pct:.2f}% / {_rg_trail_pct:.2f}%')}*"
            + (" \\(auto\\)" if (_rg_plan.stop_is_auto and _rg_plan.trail_is_auto) else "")
            + "\n"
            f"• Chop guard: *{escape_md(_rg_chop)}*\n"
            f"• PnL SL/TP: *{escape_md(f'{max_loss_pct:.2f}% / {grid_tp:.2f}%')}*\n\n"
            "📊 *Statistics*\n"
            f"• Total Volume: *{escape_md(_fmt_usd(session_volume))}*\n"
            f"• Total Trades: *{escape_md(str(trades_count))}*\n"
            f"• Fees Paid: *{escape_md(_fmt_usd(session_fees))}*\n"
            f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n\n"
            "ℹ️ *How it works*\n"
            "A ladder of venue price triggers — buys one step apart ABOVE the mid, sells "
            "BELOW\\. The first break fires and fills as a taker, the other side is "
            "cancelled, same\\-side rungs keep adding as the move extends, and one "
            "trailing venue stop exits the whole position\\. Profits in trends\\."
            + (f"\n\n{warning}" if warning else "")
        )

    if strategy_id == "mid":
        # Tolerates legacy TEXT bias values ("long_bias"/"neutral"/...) — a bare
        # float() would raise and break the dashboard render.
        from src.nadobro.quant.mm_quote_math import _resolve_directional_bias_value
        directional_bias = _resolve_directional_bias_value(conf.get("directional_bias"))
        if directional_bias > 0:
            bias_label = f"LONG {directional_bias:+.2f}"
        elif directional_bias < 0:
            bias_label = f"SHORT {directional_bias:+.2f}"
        else:
            bias_label = "NEUTRAL"
        return (
            "📈 *Mid Mode Dashboard*\n"
            f"Status: {status_emoji} *{status_label}*\n\n"
            "🔑 *Account*\n"
            f"• Status: *{escape_md(account_status)}*\n"
            f"• Wallet: `{escape_md(wallet_short)}`\n"
            f"• Balance: *{balance_txt}*\n\n"
            "⚙️ *Configuration*\n"
            f"• Market: *{escape_md(product)}\\-PERP*\n"
            f"• Margin \\(collateral cap\\): *{escape_md(_fmt_usd(margin_usd))}*\n"
            f"{size_note}"
            f"• Est\\. max resting quotes: *{escape_md(str(mm_max_quotes_est))}* \\| "
            f"*\\~{escape_md(_fmt_usd(mm_margin_per_quote_est))}* margin/quote \\(est\\.\\)\n"
            f"• Spread: *{escape_md(_mid_spread_text(run_conf, spread_bp))}*\n"
            f"• Directional bias: *{escape_md(bias_label)}*\n"
            f"• Timing: *{escape_md(_interval_text(strategy_id, interval_seconds))}*\n"
            f"• Leverage: *{escape_md(f'MAX ({leverage:.0f}x per-asset)')}*\n"
            f"• TP/SL: *{escape_md(f'{tp_pct:.2f}% / {sl_pct:.2f}%')}*\n\n"
            "📊 *Statistics*\n"
            f"• Total Volume: *{escape_md(_fmt_usd(session_volume))}*\n"
            f"• Total Trades: *{escape_md(str(trades_count))}*\n"
            f"• Fees Paid: *{escape_md(_fmt_usd(session_fees))}*\n"
            f"• PnL: *{escape_md(f'{session_pnl:+,.2f} USD')}*\n\n"
            "ℹ️ *How it works*\n"
            "Quotes a two\\-sided market around mid \\(maker\\-only\\) to capture the "
            "spread; optional directional bias skews the quotes\\."
            + (f"\n\n{warning}" if warning else "")
        )

    funding_bias = "FAVORABLE" if funding_rate > 0.000001 else "UNFAVORABLE"
    auto_close = "ON" if float(conf.get("auto_close_on_maintenance", 1) or 0) >= 0.5 else "OFF"
    # Engine-v2 DN settings (what the controller actually runs).
    dn_leg_size = float(conf.get("fixed_margin_usd", margin_usd) or margin_usd)
    dn_hold_label = _fmt_hold_duration(int(conf.get("dn_hold_seconds", 3600) or 3600))
    dn_cycles = int(conf.get("dn_cycles", 1) or 1)
    dn_cycles_label = str(dn_cycles) + (
        "" if dn_cycles == 1 else f" · {int(conf.get('dn_cycle_gap_seconds', 30) or 0)}s gap"
    )
    dn_spot_symbol = str(dn_pair.get("spot_symbol") or product).upper()
    dn_perp_symbol = str(dn_pair.get("perp_symbol") or f"{product}-PERP").upper()
    dn_market_label = f"{dn_spot_symbol} spot / {dn_perp_symbol}"
    # Economics over the configured hold × cycles. The short earns funding when
    # the daily rate is positive; it accrues on the perp notional (≈ per-leg size
    # at 1x) pro-rated over the hold, summed across cycles. Sign is preserved, so
    # an unfavorable rate shows as a negative contribution, not a phantom gain.
    # (The old preview multiplied |rate| × margin × 3 — wrong magnitude AND it
    # hid the sign; funding is a daily rate, not a 3-interval one.)
    from src.nadobro.config import EST_FEE_RATE
    dn_hold_seconds = int(conf.get("dn_hold_seconds", 3600) or 3600)
    dn_est_funding = funding_rate * (dn_hold_seconds / 86400.0) * dn_leg_size * dn_cycles
    # Round-trip taker fees: open + close on BOTH legs each cycle (4 fills × per-leg notional).
    dn_est_fees = 4.0 * dn_leg_size * EST_FEE_RATE * dn_cycles
    dn_est_net = dn_est_funding - dn_est_fees
    dn_net_dot = "🟢" if dn_est_net >= 0 else "🟠"
    # Full spot cost plus the 1x short's margin, at the size that will be bought.
    # The generic figure above is built from the maker settings and the user's
    # default leverage: it said $16.67 for any leg (ui-dn-required-margin-understated).
    # A recommendation, not a block: the venue may accept less under cross margin.
    dn_leg_run = _effective_leg_usd(dn_leg_size, dn_spot_symbol, network)[0]
    dn_recommended = 2.0 * dn_leg_run
    warning = ""
    if not wallet_ready:
        warning = "⚠️ Open Wallet to link your 1CT signer and fund this mode\\."
    elif strategy_id == "dn" and dn_pair and not bool(dn_pair.get("entry_allowed", True)):
        warning = f"⚠️ {escape_md(str(dn_pair.get('entry_block_reason') or 'This DN pair is not currently tradable.'))}"
    elif strategy_id == "dn" and not dn_pair:
        warning = "⚠️ This DN pair is not currently available\\."
    elif available_margin < dn_recommended:
        warning = _loc_fmt(
            "⚠️ Recommended balance: about *{total}* \\({leg} to buy the spot leg plus {leg} margin "
            "for the 1x short\\)\\. With less, one of the legs may not open\\.",
            total=_fmt_usd(dn_recommended), leg=_fmt_usd(dn_leg_run),
        )
    return (
        "⚖️ *Delta Neutral Dashboard*\n"
        f"Strategy Status: {status_emoji} *{status_label}*\n\n"
        "📊 *Your Stats*\n"
        f"• Volume Traded: *{escape_md(_fmt_usd(session_volume))}*\n"
        f"• Positions Created: *{escape_md(str(trades_count))}*\n"
        f"• Fees Paid: *{escape_md(_fmt_usd(session_fees))}*\n"
        f"• Funding: *{escape_md(f'{funding_rate:.6f}')}*\n\n"
        "🔑 *Exchange Account*\n"
        f"• Status: *{escape_md(account_status)}*\n"
        f"• Wallet: `{escape_md(wallet_short)}`\n"
        f"• Balance: *{balance_txt}*\n\n"
        "⚙️ *Current Settings*\n"
        f"• Market: *{escape_md(dn_market_label)}*\n"
        # Last screen before capital is committed — it must show the size that
        # will ACTUALLY be deployed, not the one the user typed. See
        # _leg_size_display / SPOT-EXIT-GUARANTEE.
        f"• Size \\(per leg\\): {_leg_size_display(dn_leg_size, dn_spot_symbol, network)}\n"
        f"• Short Leverage: *1x* \\(fixed\\)\n"
        f"• Min hold: *{escape_md(dn_hold_label)}*\n"
        f"• Cycles: *{escape_md(dn_cycles_label)}*\n"
        f"• {dn_limits_line(conf)}\n"
        f"• Auto\\-close on maintenance: *{escape_md(auto_close)}*\n\n"
        "ℹ️ *How it works*\n"
        "Buys spot \\+ 1x\\-shorts the same perp, holds for *at least* the min hold, then keeps the "
        "hedge open while funding stays favorable and closes BOTH legs the moment funding flips "
        "\\(or you close it\\)\\. Farms spot \\+ perp volume and funding while staying delta neutral\\.\n"
        f"Funding now: *{escape_md(funding_bias)}* \\({escape_md(f'{funding_rate * 100:+.4f}')}%/day\\)\n"
        f"Est\\. over {escape_md(dn_hold_label)} × {escape_md(str(dn_cycles))}: "
        f"funding *{escape_md(_fmt_usd(dn_est_funding))}* · fees *{escape_md(_fmt_usd(dn_est_fees))}* · "
        f"net {dn_net_dot} *{escape_md(_fmt_usd(dn_est_net))}*"
        + (f"\n\n{warning}" if warning else "")
    )
