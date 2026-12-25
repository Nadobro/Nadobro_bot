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

from src.nadobro.config import get_dn_pair, get_dn_products, get_perp_products, get_product_id, get_spot_product_id, list_volume_spot_product_names, normalize_volume_spot_symbol
from src.nadobro.handlers.commands import build_status_dashboard_parts
from src.nadobro.handlers.formatters import escape_md
from src.nadobro.handlers.keyboards import back_kb, dn_funding_rates_kb, strategy_action_kb, strategy_product_picker_kb
from src.nadobro.core.async_utils import run_blocking
from src.nadobro.handlers.network_guard import (
    active_network,
    bind_cb,
    refuse_query,
    same_network,
    unbind_cb,
)
from src.nadobro.handlers.taps import market_maker
from src.nadobro.handlers.taps.router import Tap
from src.nadobro.strategy.bot_runtime import stop_user_bot, get_user_bot_status
from src.nadobro.users.onboarding_service import is_new_onboarding_complete
from src.nadobro.core.perf import timed_metric
from src.nadobro.users.settings_service import (
    get_strategy_settings,
    get_user_settings,
    update_user_settings,
)
from src.nadobro.strategy.strategy_pending_input import persist_strategy_pending_input
from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES, SL_LIMITS, TP_LIMITS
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

# What a button may set, and what can be typed (messages.py), with the bounds of both.
_LIMITS = {
    "vol": {
        "tp_pct": TP_LIMITS,
        "sl_pct": SL_LIMITS,
        "session_margin_usd": (100, 500),       # per cycle, docs/volume_bot_taker_v4.md
        "target_volume_usd": (100, 100000000),
    },
    "dn": {
        "tp_pct": TP_LIMITS,
        "sl_pct": SL_LIMITS,
        "fixed_margin_usd": (1, 1000000),
        "dn_hold_seconds": (60, 86400),         # 1 minute to 24 hours
        "dn_cycles": (1, 100),
        "dn_cycle_gap_seconds": (0, 86400),
        "dn_max_drift_pct": (0.5, 50),
        "dn_hedge_ratio": (0.1, 5.0),
        "auto_close_on_maintenance": (0, 1),
    },
}
_WHOLE = frozenset({"auto_close_on_maintenance", "dn_hold_seconds", "dn_cycles", "dn_cycle_gap_seconds"})

_QUESTIONS = {
    "vol": {
        "tp_pct": "Enter take profit % \\(example: `1\\.2`, or `0` to disable\\)",
        "sl_pct": "Enter stop loss % \\(example: `0\\.7`\\)",
        "session_margin_usd": "Enter session margin in USD \\(per\\-cycle notional, example: `500`\\)",
        "target_volume_usd": "Enter target cumulative volume in USD \\(example: `25000`\\)",
    },
    "dn": {
        "tp_pct": "Enter take profit % \\(example: `1\\.2`, or `0` to disable\\)",
        "sl_pct": "Enter stop loss % \\(example: `0\\.7`, or `0` to disable\\)",
        "fixed_margin_usd": "Enter per\\-leg size in USD \\(example: `100`\\)",
        "dn_hold_seconds": "Enter *minimum* hold in seconds \\(60 – 86400; example: `3600` for 1h\\)\\. After this, the hedge stays open while funding is favorable and closes on a funding flip\\.",
        "dn_cycles": "Enter how many open→hold→close cycles to run \\(example: `3`\\)",
    },
}


def _loc_fmt(template: str, **values: object) -> str:
    """A MarkdownV2 template in the user's language, its values escaped."""
    from src.nadobro.i18n import localize_text

    return localize_text(template).format(**{k: escape_md(str(v)) for k, v in values.items()})


def _zero_turns_it_off(strategy_id: str, field: str, value: float) -> bool:
    """The TP and SL of Delta Neutral, and Volume's TP, take exactly 0 as "off", below their
    normal minimum. Shared by the tapped and the typed path."""
    return value == 0 and (strategy_id, field) in (("dn", "tp_pct"), ("dn", "sl_pct"), ("vol", "tp_pct"))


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
    supported = ("dn", "vol", "bro")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    strategy_id = parts[2] if len(parts) > 2 else ""

    if strategy_id in MARKET_MAKING_STRATEGIES:
        # The four former start cards are one now. Their buttons still arrive from old messages.
        named = unbind_cb(data)[0].split(":")
        coin = named[3] if action in ("pair", "start", "startok") and len(named) > 3 else ""
        await market_maker.old_button(
            Tap(telegram_id, context, "mm", query=query, message=query.message), action, strategy_id, coin)
        return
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
            preview_text = await run_blocking(
                _build_strategy_preview_text,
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
            preview_text = await run_blocking(
                _build_strategy_preview_text,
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
                network=network,
            ),
        )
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
        if strategy_id not in ("vol", "dn"):
            return
        network, settings = get_user_settings(telegram_id)
        conf = _conf_for_card(settings, strategy_id, context)
        context.user_data.pop(f"strategy_config_section:{strategy_id}", None)
        await _edit_loc(query, 
            _strategy_config_menu_text(strategy_id, conf, network),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_strategy_config_menu_kb(strategy_id),
        )
    elif action == "config_section" and len(parts) >= 4:
        section = parts[3]
        if strategy_id not in ("vol", "dn"):
            return
        valid_sections = {name for name, _label in _strategy_config_sections(strategy_id)}
        if section not in valid_sections:
            return
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        network, settings = get_user_settings(telegram_id)
        conf = _conf_for_card(settings, strategy_id, context)
        await _edit_loc(
            query,
            _strategy_config_section_text(strategy_id, conf, network, section),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_strategy_config_section_kb(strategy_id, section),
        )
    elif action == "set" and len(parts) >= 5:
        strategy_id = parts[2]
        field = parts[3]
        limits = _LIMITS.get(strategy_id, {})
        if field not in limits:
            return
        try:
            value = float(parts[4])
        except (TypeError, ValueError):
            return
        lo, hi = limits[field]
        if not lo <= value <= hi and not _zero_turns_it_off(strategy_id, field, value):
            return

        def _mutate(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault(strategy_id, {})
            cfg[field] = int(value) if field in _WHOLE else value

        from src.nadobro.strategy.engine_runtime import running_terms

        network, settings = update_user_settings(telegram_id, _mutate)
        conf = _conf_for_card(settings, strategy_id, context)
        section = context.user_data.get(f"strategy_config_section:{strategy_id}") or _strategy_section_for_field(strategy_id, field)
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        running = await run_blocking(running_terms, telegram_id, network, strategy_id)
        await _edit_loc(query, 
            _strategy_config_section_text(strategy_id, conf, network, section)
            + (_vol_live_exits_note(field, conf, running) if strategy_id == "vol" else "")
            + _next_start_note(field, value, running),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_strategy_config_section_kb(strategy_id, section),
        )
    elif action == "set_text" and len(parts) >= 5:
        strategy_id = parts[2]
        field = parts[3]
        raw_value = parts[4]
        if strategy_id not in ("vol", "dn"):
            return
        allowed_text = {
            "vol_direction": {"long", "short"},
            "funding_entry_mode": {"wait", "enter_anyway"},
            # Volume Bot execution algo (maker TWAP default / chase / taker).
            "vol_execution_algo": {"twap", "chase", "taker"},
        }
        allowed_vals = allowed_text.get(field, set())
        if raw_value not in allowed_vals:
            return

        def _mutate(s):
            strategies = s.setdefault("strategies", {})
            cfg = strategies.setdefault(strategy_id, {})
            cfg[field] = raw_value

        network, settings = update_user_settings(telegram_id, _mutate)
        conf = _conf_for_card(settings, strategy_id, context)
        section = context.user_data.get(f"strategy_config_section:{strategy_id}") or _strategy_section_for_field(strategy_id, field)
        context.user_data[f"strategy_config_section:{strategy_id}"] = section
        await _edit_loc(query, 
            _strategy_config_section_text(strategy_id, conf, network, section) + _next_start_note(field),
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=_strategy_config_section_kb(strategy_id, section),
        )
    elif action == "input" and len(parts) >= 4:
        strategy_id = parts[2]
        field = parts[3]
        question = _QUESTIONS.get(strategy_id, {}).get(field)
        if question is None:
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
        await _edit_loc(query,
            f"✏️ *Custom {escape_md(field)}*\n\n"
            f"{question}\n\n"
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


def _strategy_config_sections(strategy: str) -> list[tuple[str, str]]:
    if strategy == "vol":
        # NO Direction tab. Vol is spot-only, and bot_runtime FORCE-SETS
        # vol_direction="long" for a spot market (bot_runtime.py:1089), so a
        # SHORT the user picked could never be honoured — the card would have
        # claimed SHORT while every run bought spot. Audit round 3: an
        # unhonourable control is worse than no control. Re-add this tab only
        # together with a vol market that can actually run short.
        return [("risk", "🛡 TP / SL")]
    return [("setup", "⚙️ Core"), ("safety", "🛡 Safety")]


def _strategy_section_for_field(strategy: str, field: str) -> str:
    if strategy == "vol":
        return "risk"
    return "safety" if field in {"auto_close_on_maintenance", "dn_max_drift_pct", "sl_pct", "tp_pct"} else "setup"


def _fmt_hold_duration(seconds: int) -> str:
    """Human-friendly hold duration: 3600 -> '1h', 21600 -> '6h', 5400 -> '90m'."""
    s = max(0, int(seconds or 0))
    if s and s % 3600 == 0:
        return f"{s // 3600}h"
    if s and s % 60 == 0:
        return f"{s // 60}m"
    return f"{s}s"


def _strategy_config_menu_text(strategy: str, conf: dict, network: str) -> str:
    title = "Volume Bot" if strategy == "vol" else "Delta Neutral"
    return (
        f"⚙️ *{title} Advanced*\n\n"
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


def _next_start_note(field: str, value: object = None, running: dict | None = None) -> str:
    """Say so when the change just made is one the current run does not take.

    ``running`` is ``engine_runtime.running_terms``: the terms of the live run, or None."""
    from src.nadobro.strategy.engine_runtime import edit_waits_for_next_start

    if not edit_waits_for_next_start(field, value, running):
        return ""
    return "\n\n" + _loc_fmt("ℹ️ This change applies from the next Start\\.")


def _conf_for_card(settings: dict, strategy_id: str, context) -> dict:
    """The strategy's stored config PLUS the product the user has selected.

    ``settings["strategies"][sid]`` has no "product" key — the chosen asset lives
    in ``context.user_data["strategy_pair:<sid>"]``, set during preview. The cards
    were passing ``conf.get('product')`` to ``_leg_size_display``, which always hit
    its `if not spot_base` early return, so the effective-size disclosure (the
    venue exit floor raising a $100 leg to $115) was DEAD in every config card.
    Audit round 3. This is a display-only overlay; it never mutates the stored dict.
    """
    conf = dict(settings.get("strategies", {}).get(strategy_id, {}) or {})
    try:
        sel = context.user_data.get(f"strategy_pair:{strategy_id}")
    except Exception:  # noqa: BLE001  # policy: degrade-ok(no context -> card falls back to the plain size)
        sel = None
    if sel:
        conf.setdefault("product", str(sel).upper())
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


def _strategy_config_section_kb(strategy: str, section: str):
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


def _build_strategy_preview_text(
    telegram_id: int,
    strategy_id: str,
    product: str,
    vol_market: str | None = None,
) -> str:
    network, settings = get_user_settings(telegram_id)
    conf = settings.get("strategies", {}).get(strategy_id, {})
    margin_usd = float(conf.get("notional_usd", 100.0))
    available_margin = 0.0
    funding_rate = 0.0
    bal = _cached_user_balance(telegram_id)
    available_margin = _wallet_collateral_usd_from_balance(bal)
    # {} = no answer yet (the cache is warming): unknown, never "$0.00".
    balance_txt = escape_md(f"${available_margin:,.2f}" if bal else "updating…")
    client = get_user_readonly_client(telegram_id)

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


    # Stats belong to the ONE strategy currently held in bot_status. Only show
    # them on that strategy's dashboard — otherwise the last run (e.g. D-Grid)
    # leaks its volume/PnL onto every other mode's dashboard. Each mode is
    # unique and shows only its own session.
    _stats_owner = str(bot_status.get("strategy") or "").lower() == strategy_id
    trades_count = int(bot_status.get("session_trade_count") or 0) if _stats_owner else 0
    session_volume = float(bot_status.get("session_volume_usd") or 0.0) if _stats_owner else 0.0
    session_fees = float(bot_status.get("session_fees_usd") or 0.0) if _stats_owner else 0.0
    session_pnl = float(bot_status.get("session_analytics_pnl_usd") or 0.0) if _stats_owner else 0.0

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
