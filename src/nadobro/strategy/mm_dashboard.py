"""Text of /mm_status and /mm_fills: what a run is doing and what it filled."""

from __future__ import annotations

from typing import Optional

from src.nadobro.utils.visual import price_text


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_status_snapshot(
    *,
    state: dict,
    strategy_id: str,
    network: str,
    product: str,
    open_orders_count: int,
    positions: Optional[list] = None,
    live_metrics: Optional[dict] = None,
    live_snapshot: Optional[dict] = None,
) -> dict:
    """Live snapshot for ``/mm_status``.

    Most values are derived from ``state``. ``live_snapshot`` (from
    ``live_session.get_live_session_snapshot``) is the authoritative Nado-sourced
    view — open-position uPnL, realized PnL, volume, fees, fills and open-order
    count — and overrides the state estimates so the dashboard matches Nado.
    No external calls here — the caller fetches the snapshot.
    """
    is_volume = str(strategy_id or "").lower() == "vol"
    session_done = max(0.0, _safe_float(state.get("mm_session_notional_done_usd"), 0.0))
    session_target = max(0.0, _safe_float(state.get("session_notional_cap_usd"), 0.0))
    initial_equity = max(0.0, _safe_float(state.get("mm_initial_equity"), 0.0))
    cumulative_pnl = _safe_float(state.get("mm_cumulative_pnl"), 0.0)
    last_cycle_pnl = _safe_float(state.get("grid_last_cycle_pnl_usd"), 0.0)
    if live_metrics:
        # DB-sourced session volume / realized PnL override the (engine-empty)
        # state estimates so /mm_status shows real numbers.
        session_done = max(session_done, _safe_float(live_metrics.get("volume"), 0.0))
        cumulative_pnl = _safe_float(live_metrics.get("realized_pnl"), cumulative_pnl)

    # Authoritative live Nado figures (preferred over both state and live_metrics).
    live_snapshot = live_snapshot or {}
    unrealized_pnl = _safe_float(live_snapshot.get("unrealized_pnl"), 0.0)
    session_pnl = _safe_float(live_snapshot.get("session_pnl"), 0.0)
    session_pnl_pct = _safe_float(live_snapshot.get("session_pnl_pct"), 0.0)
    session_margin = _safe_float(live_snapshot.get("margin"), 0.0)
    if live_snapshot:
        session_done = max(session_done, _safe_float(live_snapshot.get("volume"), 0.0))
        cumulative_pnl = _safe_float(live_snapshot.get("realized_pnl"), cumulative_pnl)

    if is_volume:
        state_volume = max(
            _safe_float(state.get("volume_done_usd"), 0.0),
            _safe_float(state.get("session_volume_usd"), 0.0),
        )
        session_done = max(session_done, state_volume)
        volume_target = max(0.0, _safe_float(state.get("target_volume_usd"), 0.0))
        if volume_target > 0:
            session_target = volume_target
        if not live_snapshot:
            cumulative_pnl = _safe_float(
                state.get("session_realized_pnl_usd"),
                _safe_float(state.get("mm_cumulative_pnl"), cumulative_pnl),
            )

    # Fill rate: ratio of executed quotes vs tracked quotes over the session.
    tracked = state.get("mm_tracked_quotes") or {}
    grid_buy_fills = state.get("grid_buy_fills") or []
    grid_sell_fills = state.get("grid_sell_fills") or []
    fill_count = len(grid_buy_fills) + len(grid_sell_fills)
    # Engine strategies record fills to the DB, not ``state``. When the caller
    # supplies DB-sourced live metrics, they are authoritative for the
    # fill count / session volume / cumulative PnL the dashboard shows.
    if live_metrics:
        fill_count = int(live_metrics.get("fills") or fill_count)
    if live_snapshot:
        fill_count = int(live_snapshot.get("fills") or fill_count)
        open_orders_count = int(live_snapshot.get("open_orders") or open_orders_count)
    posted_count = max(fill_count, len(tracked))
    fill_rate = (fill_count / posted_count) if posted_count > 0 else 0.0

    inv_soft_limit = _safe_float(state.get("inventory_soft_limit_usd"), 0.0)
    inv_hard_limit = max(inv_soft_limit * 1.8, inv_soft_limit + 1.0) if inv_soft_limit > 0 else 0.0
    net_units = _safe_float(state.get("grid_prev_net_units"), 0.0)
    # Inventory USD value uses the latest mid history sample if available.
    mid_history = state.get("mm_mid_history") or []
    last_mid = float(mid_history[-1]) if mid_history else _safe_float(state.get("reference_price"), 0.0)
    inv_usd = abs(net_units) * last_mid

    pov_meta = state.get("mm_pov_engine") or {}
    pov_warning = state.get("mm_pov_engine_warning")

    # Phase 4 reliability surfaces.
    skipped_levels = list(state.get("mm_skipped_levels") or [])
    resume_reconciled_at = _safe_float(state.get("mm_resume_reconciled_at"), 0.0) or None
    resume_executed_count = int(_safe_float(state.get("mm_resume_executed_count"), 0))
    resume_tracked_count = int(_safe_float(state.get("mm_resume_tracked_count"), 0))
    market_price_retries = list(state.get("mm_market_price_retries") or [])
    open_orders_retries = list(state.get("mm_open_orders_retries") or [])
    order_observability = state.get("order_observability") or {}
    volume_remaining = _safe_float(
        state.get("volume_remaining_usd"),
        max(session_target - session_done, 0.0) if session_target > 0 else 0.0,
    )
    session_fees = _safe_float(state.get("session_fees_usd"), 0.0)
    if live_snapshot:
        session_fees = _safe_float(live_snapshot.get("fees"), session_fees)

    # Mid Mode v3 engine telemetry, written back by run_engine_cycle from
    # ``MarketMakingController.ladder_metrics()``. Absent for every other
    # strategy and for a Mid session that has not ticked yet, so every read
    # below defaults rather than assuming.
    engine_metrics = state.get("mm_engine_metrics") or {}

    return {
        "strategy_id": strategy_id,
        "network": network,
        "product": product,
        # --- Mid Mode v3 --------------------------------------------------
        "mm_profile": str(engine_metrics.get("profile") or ""),
        "half_spread_floor_bp": _safe_float(engine_metrics.get("half_spread_floor_bp"), 0.0),
        "reservation_offset_bp": _safe_float(engine_metrics.get("reservation_offset_bp"), 0.0),
        "alpha": _safe_float(engine_metrics.get("alpha"), 0.0),
        "alpha_confidence": _safe_float(engine_metrics.get("alpha_confidence"), 0.0),
        "alpha_offset_bp": _safe_float(engine_metrics.get("alpha_offset_bp"), 0.0),
        "signal_degraded": bool(engine_metrics.get("signal_degraded")),
        "markout_widen": _safe_float(engine_metrics.get("markout_widen"), 1.0),
        "self_trade_blocks": int(_safe_float(engine_metrics.get("self_trade_blocks"), 0)),
        "atomic_replaces": int(_safe_float(engine_metrics.get("atomic_replaces"), 0)),
        "ladder_live_bids": int(_safe_float(engine_metrics.get("ladder_live_bids"), 0)),
        "ladder_live_asks": int(_safe_float(engine_metrics.get("ladder_live_asks"), 0)),
        "has_engine_metrics": bool(engine_metrics),
        "running": bool(state.get("running")),
        "is_paused": bool(state.get("mm_paused")),
        "leverage": _safe_float(state.get("leverage"), 1.0),
        "leverage_mode": str(state.get("leverage_mode") or ""),
        "open_orders_count": int(open_orders_count or 0),
        "tracked_quotes_count": len(tracked),
        "fill_count": fill_count,
        "fill_rate": fill_rate,
        "session_done_usd": session_done,
        "session_target_usd": session_target,
        "session_progress_pct": (session_done / session_target * 100.0) if session_target > 0 else 0.0,
        "initial_equity_usd": initial_equity,
        "cumulative_pnl_usd": cumulative_pnl,
        "unrealized_pnl_usd": unrealized_pnl,
        "session_pnl_usd": session_pnl,
        "session_pnl_pct": session_pnl_pct,
        "session_margin_usd": session_margin,
        "session_fees_usd": session_fees,
        "has_position": bool(live_snapshot.get("has_position")),
        "position_known": live_snapshot.get("position_known") is not False,
        "position_size": _safe_float(live_snapshot.get("position_size"), 0.0),
        "position_side": str(live_snapshot.get("position_side") or ""),
        "position_value": _safe_float(live_snapshot.get("position_value"), 0.0),
        "entry_price": _safe_float(live_snapshot.get("entry_price"), 0.0),
        "liq_price": _safe_float(live_snapshot.get("liq_price"), 0.0),
        "has_live_snapshot": bool(live_snapshot),
        "last_cycle_pnl_usd": last_cycle_pnl,
        "drawdown_pct": (
            (abs(cumulative_pnl) / initial_equity * 100.0)
            if (initial_equity > 0 and cumulative_pnl < 0)
            else 0.0
        ),
        "spread_bp": _safe_float(state.get("spread_bp"), 0.0),
        "reference_price": _safe_float(state.get("reference_price"), 0.0) or last_mid,
        "dgrid_phase": state.get("dgrid_phase"),
        "dgrid_variance_ratio": _safe_float(state.get("dgrid_variance_ratio"), 0.0) or None,
        "inv_usd": inv_usd,
        "inv_soft_limit_usd": inv_soft_limit,
        "inv_hard_limit_usd": inv_hard_limit,
        "min_order_notional_usd": _safe_float(state.get("mm_min_order_notional_usd_resolved"), 0.0),
        "max_resting_quotes_cap": int(_safe_float(state.get("mm_max_resting_quotes_cap"), 0)),
        "margin_per_quote_est_usd": _safe_float(state.get("mm_margin_per_quote_est_usd"), 0.0),
        "pov_engine": pov_meta or None,
        "pov_warning": pov_warning,
        "last_error": state.get("last_error"),
        # Phase 4 reliability fields.
        "skipped_levels": skipped_levels,
        "skipped_levels_count": len(skipped_levels),
        "resume_reconciled_at": resume_reconciled_at,
        "resume_executed_count": resume_executed_count,
        "resume_tracked_count": resume_tracked_count,
        "market_price_retries": market_price_retries,
        "open_orders_retries": open_orders_retries,
        "orders_placed": int(_safe_float(order_observability.get("orders_placed"), 0)),
        "orders_filled": int(_safe_float(order_observability.get("orders_filled"), 0)),
        "orders_cancelled": int(_safe_float(order_observability.get("orders_cancelled"), 0)),
        "vol_market": str(state.get("vol_market") or "").lower(),
        "vol_phase": state.get("vol_phase"),
        "vol_last_order_kind": state.get("vol_last_order_kind"),
        "vol_last_order_digest": state.get("vol_last_order_digest"),
        "vol_cycles_completed": int(_safe_float(state.get("vol_cycles_completed"), 0)),
        "vol_closed_cycles": int(_safe_float(state.get("vol_closed_cycles"), 0)),
        "volume_remaining_usd": max(volume_remaining, 0.0),
    }


def _compact_digest(digest) -> str:
    text = str(digest or "").strip()
    if len(text) <= 14:
        return text
    return f"{text[:8]}…{text[-6:]}"


def _volume_product_label(snapshot: dict) -> str:
    product = str(snapshot.get("product") or "?").upper().replace("-PERP", "")
    market = str(snapshot.get("vol_market") or "").lower()
    if market == "spot":
        return f"{product} SPOT"
    return f"{product}-PERP" if product != "MULTI" else product


def _render_volume_status_lines(snapshot: dict) -> list[str]:
    state_label = "PAUSED" if snapshot.get("is_paused") else ("LIVE" if snapshot.get("running") else "STOPPED")
    done = float(snapshot.get("session_done_usd") or 0.0)
    target = float(snapshot.get("session_target_usd") or 0.0)
    progress = (done / target * 100.0) if target > 0 else 0.0
    remaining = float(snapshot.get("volume_remaining_usd") or 0.0)
    phase = str(snapshot.get("vol_phase") or "idle")
    cycles = int(snapshot.get("vol_cycles_completed") or snapshot.get("vol_closed_cycles") or 0)
    placed = int(snapshot.get("orders_placed") or 0)
    filled = max(int(snapshot.get("fill_count") or 0), int(snapshot.get("orders_filled") or 0))
    cancelled = int(snapshot.get("orders_cancelled") or 0)

    lines = [
        f"VOL {_volume_product_label(snapshot)} ({snapshot.get('network')}) — {state_label}",
        f"Phase: {phase} | Cycles: {cycles}",
        (
            f"Volume: ${done:,.2f}"
            + (f" / ${target:,.2f} ({progress:.1f}%)" if target > 0 else "")
        ),
    ]
    if target > 0:
        lines.append(f"Remaining: ${remaining:,.2f}")
    lines.append(
        f"PnL: realized ${snapshot['cumulative_pnl_usd']:+,.2f}"
        + (f" | fees ${snapshot['session_fees_usd']:,.2f}" if snapshot.get("session_fees_usd") else "")
    )
    lines.append(
        f"Orders: {snapshot['open_orders_count']} open / "
        f"{placed} placed / {filled} filled / {cancelled} cancelled"
    )
    last_kind = str(snapshot.get("vol_last_order_kind") or "").strip()
    last_digest = _compact_digest(snapshot.get("vol_last_order_digest"))
    if last_kind or last_digest:
        bits = [last_kind.upper()] if last_kind else []
        if last_digest:
            bits.append(last_digest)
        lines.append(f"Last order: {' '.join(bits)}")
    if snapshot.get("last_error"):
        lines.append(f"Last error: {str(snapshot['last_error'])[:160]}")
    return lines


def _render_mid_v3_lines(snapshot: dict) -> list[str]:
    """Mid Mode v3 block: which playbook is running, and what is defending it.

    Empty for every strategy other than Mid, and for a Mid session that has not
    ticked yet — showing "VOLUME / alpha 0.00" before the controller has
    resolved anything would read as fact rather than as absence.
    """
    if not snapshot.get("has_engine_metrics"):
        return []
    profile = snapshot.get("mm_profile") or ""
    if not profile:
        return []
    lines = [
        f"Profile: {profile.upper()} "
        f"(half-spread floor {snapshot.get('half_spread_floor_bp', 0.0):.1f} bp)"
    ]
    if snapshot.get("signal_degraded"):
        # The one state a user must be able to see: quoting continues off
        # Nado's own book, wider and shallower, with no forecast at all.
        lines.append("Signal feed: DEGRADED — anchor-only, quoting wider")
    else:
        lines.append(
            f"Alpha: {snapshot.get('alpha', 0.0):+.2f} "
            f"(confidence {snapshot.get('alpha_confidence', 0.0) * 100:.0f}%, "
            f"anchor {snapshot.get('alpha_offset_bp', 0.0):+.1f} bp)"
        )
    shifts = []
    if snapshot.get("reservation_offset_bp"):
        shifts.append(f"inventory {snapshot['reservation_offset_bp']:+.1f} bp")
    if (snapshot.get("markout_widen") or 1.0) > 1.0:
        shifts.append(f"mark-out widen {snapshot['markout_widen']:.2f}x")
    if snapshot.get("self_trade_blocks"):
        shifts.append(f"self-trade blocked {snapshot['self_trade_blocks']}")
    if snapshot.get("atomic_replaces"):
        shifts.append(f"atomic requotes {snapshot['atomic_replaces']}")
    if shifts:
        lines.append("Adjustments: " + " | ".join(shifts))
    return lines


def render_status_lines(snapshot: dict) -> list[str]:
    """Plain-text (non-MarkdownV2) lines for /mm_status output."""
    if str(snapshot.get("strategy_id") or "").lower() == "vol":
        return _render_volume_status_lines(snapshot)

    label = (snapshot.get("strategy_id") or "MM").upper()
    state_label = "PAUSED" if snapshot.get("is_paused") else ("LIVE" if snapshot.get("running") else "STOPPED")
    lines = [
        f"{label} {snapshot.get('product', '?')} ({snapshot.get('network')}) — {state_label}",
        f"Leverage: {snapshot['leverage']:.1f}x ({snapshot.get('leverage_mode') or '—'})",
        (
            f"Session volume: ${snapshot['session_done_usd']:,.2f}"
            + (
                f" / ${snapshot['session_target_usd']:,.2f} ({snapshot['session_progress_pct']:.1f}%)"
                if snapshot['session_target_usd'] > 0 else ""
            )
        ),
    ]
    # PnL is per-RUN and realized+unrealized when a live snapshot is present
    # (matches the strategy dashboards and the Nado UI). Lead with the session
    # PnL, then break it down; fall back to the realized-only cumulative line for
    # legacy/state-only callers with no snapshot.
    if snapshot.get("has_live_snapshot"):
        margin = snapshot.get("session_margin_usd") or 0.0
        margin_note = f" of ${margin:,.2f} margin" if margin > 0 else ""
        lines.append(
            f"PnL (realized+unrealized): ${snapshot['session_pnl_usd']:+,.2f} "
            f"({snapshot['session_pnl_pct']:+.2f}%{margin_note})"
        )
        lines.append(
            f"  realized ${snapshot['cumulative_pnl_usd']:+,.2f} | "
            f"unrealized ${snapshot['unrealized_pnl_usd']:+,.2f}"
            + (f" | last cycle ${snapshot['last_cycle_pnl_usd']:+,.2f}"
               if snapshot['last_cycle_pnl_usd'] else "")
        )
        if snapshot.get("has_position"):
            value = snapshot.get("position_value") or 0.0
            lines.append(
                f"Position: {snapshot['position_side'].upper()} {snapshot['position_size']:.4f} "
                f"@ ${price_text(snapshot['entry_price'])}"
                + (f" (${value:,.2f})" if value > 0 else "")
                + (f" / liq ${price_text(snapshot['liq_price'])}" if snapshot.get("liq_price") else "")
            )
        elif snapshot.get("position_known") is False:
            lines.append("Position: unavailable right now (Nado is busy); PnL above is realized only.")
    else:
        lines.append(
            f"PnL: cumulative ${snapshot['cumulative_pnl_usd']:+,.2f}"
            + (f", drawdown {snapshot['drawdown_pct']:.2f}%" if snapshot['drawdown_pct'] > 0 else "")
            + f", last cycle ${snapshot['last_cycle_pnl_usd']:+,.2f}"
        )
    lines += [
        (
            f"Quotes: {snapshot['open_orders_count']} open / "
            f"{snapshot['tracked_quotes_count']} tracked / "
            f"{snapshot['fill_count']} fills (fill rate {snapshot['fill_rate'] * 100:.1f}%)"
        ),
        f"Spread: {snapshot['spread_bp']:.1f} bp / Ref: {snapshot['reference_price']:,.4f}",
        *_render_mid_v3_lines(snapshot),
    ]
    # Dynamic Grid ONLY. R-Grid used to run the D-Grid engine, so R-Grid cards
    # showed a "DGRID phase" line for a strategy that has no phases; a stale
    # dgrid_phase can also survive in bot_state from before that split, so gate on
    # the strategy rather than on the key being present.
    if str(snapshot.get("strategy_id") or "").lower() == "dgrid" and snapshot.get("dgrid_phase"):
        var = snapshot.get("dgrid_variance_ratio")
        lines.append(
            f"DGRID phase: {snapshot['dgrid_phase']}"
            + (f" (var ratio {var:.2f})" if var else "")
        )
    if snapshot.get("inv_soft_limit_usd", 0) > 0:
        lines.append(
            f"Inventory: ${snapshot['inv_usd']:,.2f} / "
            f"soft ${snapshot['inv_soft_limit_usd']:,.2f} / "
            f"hard ${snapshot['inv_hard_limit_usd']:,.2f}"
        )
    if snapshot.get("pov_engine"):
        pov = snapshot["pov_engine"]
        lines.append(
            f"POV {pov['preset']}: cycle ${pov['cycle_notional_usd']:,.2f} every "
            f"{pov['interval_seconds']}s (~{pov['duration_minutes']:.1f} min to cycle the notional once)"
        )
    elif snapshot.get("pov_warning"):
        lines.append(f"POV: {snapshot['pov_warning']}")
    # Phase 4: reliability diagnostics.
    if snapshot.get("skipped_levels_count"):
        skips = snapshot["skipped_levels"][:3]
        skip_summary = "; ".join(
            f"L{s.get('level')} {s.get('side')} ({s.get('reason', 'skip')})"
            for s in skips
        )
        more = "" if len(snapshot["skipped_levels"]) <= 3 else f" +{len(snapshot['skipped_levels']) - 3} more"
        lines.append(f"Skipped this cycle: {snapshot['skipped_levels_count']} → {skip_summary}{more}")
    if snapshot.get("resume_reconciled_at"):
        lines.append(
            f"Resume reconcile: tracked={snapshot['resume_tracked_count']} "
            f"→ executed={snapshot['resume_executed_count']} "
            f"@ ts={int(snapshot['resume_reconciled_at'])}"
        )
    retries = (snapshot.get("market_price_retries") or []) + (snapshot.get("open_orders_retries") or [])
    if retries:
        lines.append(f"Gateway retries last cycle: {len(retries)} (latest: {retries[-1][:80]})")
    if snapshot.get("last_error"):
        lines.append(f"Last error: {str(snapshot['last_error'])[:160]}")
    return lines


def render_fills_lines(state: dict, limit: int = 10, db_fills: Optional[list] = None) -> list[str]:
    """Render the most recent N executions across both sides.

    ``db_fills`` (rows from ``get_session_recent_fills``) take precedence over
    the in-memory ``state`` fill lists: engine strategies record fills straight
    to the DB via DbTradeRecorder and never populate ``state``."""
    combined: list[dict] = []
    if db_fills:
        for r in db_fills:
            if not isinstance(r, dict):
                continue
            side = "BUY" if str(r.get("side") or "").lower() in ("long", "buy") else "SELL"
            combined.append({
                "side": side,
                "size": _safe_float(r.get("size")),
                "price": _safe_float(r.get("price")),
                "ts": _safe_float(r.get("ts")),
            })
    else:
        buys = list(state.get("grid_buy_fills") or [])
        sells = list(state.get("grid_sell_fills") or [])
        for f in buys:
            if isinstance(f, dict):
                combined.append({**f, "side": "BUY"})
        for f in sells:
            if isinstance(f, dict):
                combined.append({**f, "side": "SELL"})
    combined.sort(key=lambda f: float(f.get("ts") or 0.0), reverse=True)
    if not combined:
        return ["No fills recorded for this session yet."]
    lines = []
    for row in combined[: max(1, limit)]:
        ts = float(row.get("ts") or 0.0)
        price = float(row.get("price") or 0.0)
        size = float(row.get("size") or 0.0)
        notional = price * size
        lines.append(
            f"{row['side']:<4} {size:.6f} @ {price:,.4f} = ${notional:,.2f}  ts={int(ts)}"
        )
    return lines
