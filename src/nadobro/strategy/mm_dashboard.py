"""The figures of the check before a Market Maker start: fees, margin and participation.

Numbers come from Nado only: no CMC, no CoinGecko.
"""

from __future__ import annotations

from typing import Optional

from src.nadobro.config import NADO_BUILDER_FEE_RATE_1_BPS
from src.nadobro.quant import pov_engine
from src.nadobro.venue.product_catalog import (
    get_product_maker_fee_rate,
    get_product_min_quote_notional_usd,
    get_product_taker_fee_rate,
)
from src.nadobro.quant.mm_quote_math import (
    DEFAULT_MIN_ORDER_NOTIONAL_USD,
    MID_FULL_BIAS_MARGIN_UPLIFT,
    MM_COLLATERAL_SAFETY_FACTOR,
    _resolve_directional_bias_value,
    estimate_mm_quote_capacity,
)


# Documented per-quote margin multipliers per participation preset.
# These multiply the base (notional/leverage) margin requirement and combine
# with the bias uplift (1 + |bias|×0.20) to give the pre-trade card's required
# margin per quote.
PARTICIPATION_MARGIN_MULTIPLIERS = {
    "aggressive": 2.0,
    "normal": 1.0,
    "passive": 0.5,
}

# Builder fee — Nadobro is hard-coded at 1 bps. The pre-trade
# card renders the actual locked value.
BUILDER_FEE_BPS = float(NADO_BUILDER_FEE_RATE_1_BPS) / 10.0


def _bps(fraction: float) -> float:
    return float(fraction) * 10000.0


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def compute_pretrade_margin_per_quote_usd(
    *,
    min_order_notional_usd: float,
    leverage: float,
    safety_factor: float,
    participation_preset: Optional[str],
    directional_bias,
) -> dict:
    """Perp margin formula:

        Required margin per quote = (notional / leverage)
                                  × safety_factor
                                  × participation_multiplier
                                  × (1 + |bias| × 0.20)

    Returns the breakdown so the pre-trade card can show each component.
    """
    notional = max(1.0, float(min_order_notional_usd))
    lev = max(1.0, float(leverage or 1.0))
    sf = max(1.0, float(safety_factor or 1.0))
    base_margin = (notional / lev) * sf

    preset_multiplier = (
        PARTICIPATION_MARGIN_MULTIPLIERS.get(pov_engine.normalize_preset(participation_preset), 1.0)
        if participation_preset
        else 1.0
    )
    bias_value = _resolve_directional_bias_value(directional_bias)
    bias_uplift = 1.0 + (MID_FULL_BIAS_MARGIN_UPLIFT * abs(bias_value))

    required_margin = base_margin * preset_multiplier * bias_uplift

    return {
        "min_order_notional_usd": notional,
        "leverage": lev,
        "safety_factor": sf,
        "base_margin_usd": base_margin,
        "participation_preset": (
            pov_engine.normalize_preset(participation_preset) if participation_preset else None
        ),
        "participation_multiplier": preset_multiplier,
        "bias_value": bias_value,
        "bias_uplift": bias_uplift,
        "required_margin_per_quote_usd": required_margin,
    }


def compute_max_loss_usd(
    *,
    notional_usd: float,
    leverage: float,
    sl_pct: float,
) -> float:
    """Margin-denominated SL per the Phase 0 fix.

    ``Max Loss = (SL% / 100) × (Notional / Leverage)``  (perp margin formula).
    Returns 0.0 when SL is unset.
    """
    if sl_pct <= 0:
        return 0.0
    margin = max(0.0, float(notional_usd)) / max(1.0, float(leverage or 1.0))
    return (float(sl_pct) / 100.0) * margin


def estimate_pretrade_fees_usd(
    *,
    placed_notional_usd: float,
    maker_fee_fraction: Optional[float],
) -> dict:
    """Net per-cycle fee preview using the locked Nadobro builder rate (1 bps)
    plus the pair's maker rate from the Nado ``symbols`` payload.

    Maker rate is signed: negative on most majors (the venue rebates makers).
    Net fee can therefore go negative when the rebate beats the builder fee.
    """
    placed = max(0.0, float(placed_notional_usd))
    builder_fee_fraction = BUILDER_FEE_BPS / 10000.0
    maker_fraction = float(maker_fee_fraction) if maker_fee_fraction is not None else 0.0

    builder_fee_usd = placed * builder_fee_fraction
    maker_fee_usd = placed * maker_fraction
    net_fee_usd = builder_fee_usd + maker_fee_usd
    return {
        "placed_notional_usd": placed,
        "builder_fee_bps": BUILDER_FEE_BPS,
        "builder_fee_usd": builder_fee_usd,
        "maker_fee_bps": _bps(maker_fraction),
        "maker_fee_usd": maker_fee_usd,
        "net_fee_usd": net_fee_usd,
    }


def _cached_book_spread_bp(network: str, product: str) -> Optional[float]:
    """Live top-of-book spread (bp), cache-only so it never blocks the click path."""
    try:
        from src.nadobro.venue.market_feed import cached_spread_bps
        return cached_spread_bps(network, product)
    except Exception:
        return None


def _configured_spread_bp(strategy_id: str, conf: dict) -> Optional[float]:
    """The spread the user has set, read the SAME way the engine mapper does
    (rgrid_spread_bp / dgrid_spread_bp fall back to the generic spread_bp)."""
    keys = {
        "rgrid": ("rgrid_spread_bp", "spread_bp"),
        "dgrid": ("dgrid_spread_bp", "spread_bp"),
    }.get(strategy_id, ("spread_bp",))
    for k in keys:
        v = conf.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _spread_recommendation(
    book_spread_bp: Optional[float],
    configured_spread_bp: Optional[float],
    *,
    maker_bp: Optional[float] = None,
) -> Optional[dict]:
    """Advise a spread that is ECONOMICALLY HONEST about the maker round-trip cost.

    ``spread_bp`` is the half-offset from mid; a symmetric round trip captures ~the
    full quoted spread (2×half) and pays the maker round trip. On Nado that round
    trip is ~5 bp ((1.5 venue + 1.0 builder) × 2), so a round trip is only
    fee-positive when the CAPTURED spread exceeds it, i.e. half-offset ≳ 2.5 bp.

    The trap this corrects: on a liquid major the book spread is ~1 bp, far below
    the 5 bp round trip, so quoting AT the touch to "capture the spread" LOSES
    ~(5 − book) bp per round trip. There is no spread to capture there — it is a
    directional / volume play, not a market-making profit. Spread capture only
    clears fees on instruments whose book spread itself exceeds ~5-6 bp (thin
    alts). Returns None when the book is unavailable."""
    if book_spread_bp is None or book_spread_bp <= 0:
        return None
    from src.nadobro.quant.vol_fee_estimator import MAKER_ROUND_TRIP_RATE
    maker_rt_bp = float(MAKER_ROUND_TRIP_RATE) * 10000.0   # ~5.0 bp
    breakeven_half_bp = maker_rt_bp / 2.0                  # ~2.5 bp per side
    book_half = book_spread_bp / 2.0
    # Spread capture only clears fees when the book spread exceeds the round trip.
    spread_capture_viable = book_spread_bp >= maker_rt_bp
    if spread_capture_viable:
        recommended_half = round(book_half, 2)            # join the touch — capture works
    else:
        recommended_half = round(breakeven_half_bp, 2)    # nearest fee-positive half (fills rarely)
    behind = None
    verdict = "unknown"
    if configured_spread_bp is not None:
        behind = round(configured_spread_bp - book_half, 2)
        if configured_spread_bp <= book_half + 1e-9:
            verdict = "at_touch"       # joins/betters the touch (loses ~RT on a tight book)
        elif behind <= max(1.0, book_half):
            verdict = "near_touch"
        else:
            verdict = "far"            # parked well behind the book -> rare fills
    return {
        "book_spread_bp": round(book_spread_bp, 3),
        "book_half_bp": round(book_half, 3),
        "maker_round_trip_bp": round(maker_rt_bp, 2),
        "breakeven_half_bp": round(breakeven_half_bp, 2),
        "spread_capture_viable": spread_capture_viable,
        "recommended_half_bp": recommended_half,
        "behind_touch_bp": behind,
        "verdict": verdict,
    }


def build_pretrade_breakdown(
    *,
    strategy_id: str,
    conf: dict,
    network: str,
    product: str,
    leverage: float,
    wallet_collateral_usd: Optional[float] = None,
    pair_24h_volume_usd: Optional[float] = None,
) -> dict:
    """One-shot summary used by the pre-trade card and ``/mm_status`` header.

    Pulls in: catalog min_size + maker fee, the perp margin formula, POV pacing,
    estimated quote capacity, max loss. All numbers are returned both raw and
    pre-formatted so the renderer just splices them into the card text.
    """
    notional_usd = max(0.0, _safe_float(conf.get("notional_usd"), 100.0))
    cycle_cfg = max(0.0, _safe_float(conf.get("cycle_notional_usd"), notional_usd))
    # Honor the per-strategy SL field (rgrid/dgrid store it as rgrid_stop_loss_pct)
    # so the "max loss" preview matches the SL the engine actually enforces.
    from src.nadobro.strategy.strategy_registry import effective_sl_tp_pct
    sl_pct = max(0.0, effective_sl_tp_pct(strategy_id, conf)[0])
    # F8 (Phase 5 audit): mirror mm_bot.run_cycle's safety-factor logic exactly.
    # mm_bot only honors a state-set safety factor when it's >= 1.0; otherwise
    # it falls back to the constant default. Using ``max(1.0, …)`` here would
    # let a manually-set 0.5 silently become 1.0 in the dashboard while the
    # engine actually used 1.25 — numbers diverge.
    sf_raw = _safe_float(conf.get("mm_collateral_safety_factor"), 0.0)
    safety_factor = sf_raw if sf_raw >= 1.0 else MM_COLLATERAL_SAFETY_FACTOR
    participation_preset = conf.get("participation_preset")
    directional_bias = conf.get("directional_bias")

    # Catalog data — caller may pre-fetch network/client; we re-resolve cheaply
    # via the 60s TTL cache when omitted.
    min_order_notional = (
        get_product_min_quote_notional_usd(product, network=network)
        or DEFAULT_MIN_ORDER_NOTIONAL_USD
    )
    user_min = conf.get("min_order_notional_usd")
    if user_min:
        try:
            min_order_notional = max(1.0, float(user_min))
        except (TypeError, ValueError):
            pass
    maker_rate_fraction = get_product_maker_fee_rate(product, network=network)
    taker_rate_fraction = get_product_taker_fee_rate(product, network=network)

    margin_breakdown = compute_pretrade_margin_per_quote_usd(
        min_order_notional_usd=min_order_notional,
        leverage=leverage,
        safety_factor=safety_factor,
        participation_preset=participation_preset,
        directional_bias=directional_bias,
    )

    capacity = estimate_mm_quote_capacity(
        collateral_usd=(wallet_collateral_usd if wallet_collateral_usd is not None else notional_usd),
        min_order_notional_usd=min_order_notional,
        leverage=leverage,
        max_open_orders=int(conf.get("max_open_orders", 6) or 6),
        safety_factor=safety_factor,
    )

    pov_meta = None
    if participation_preset and pair_24h_volume_usd and pair_24h_volume_usd > 0:
        # Preview the DEPLOYED budget at the bot's REAL cadence — the card used
        # to pass raw margin and let pov_engine invent a 1200s cycle, so it
        # showed "$100 every 1200s" for a bot placing margin x leverage every
        # 60s. Same inputs as the live path now, INCLUDING the fast-cadence
        # resolution: rgrid/mid run at min(configured, 8s), so passing the raw
        # interval here would put a cadence on the card the bot never runs and
        # overstate the cycle slice by up to 7.5x.
        from src.nadobro.core.cadence import effective_interval_seconds

        pov_meta = pov_engine.compute_pov_duration(
            notional_usd=float(notional_usd) * max(1.0, float(leverage or 1.0)),
            preset=str(participation_preset),
            pair_24h_volume_usd=float(pair_24h_volume_usd),
            interval_seconds=effective_interval_seconds(
                str(strategy_id or "").lower().strip(),
                conf.get("interval_seconds") or 60,
            ),
        )

    # Per-cycle "expected placed notional" for the fee preview. When POV is on
    # we use the POV cycle slice; otherwise the user's cycle config (or notional).
    cycle_target = float(pov_meta["cycle_notional_usd"]) if pov_meta else max(cycle_cfg, notional_usd)
    fees = estimate_pretrade_fees_usd(
        placed_notional_usd=cycle_target,
        maker_fee_fraction=maker_rate_fraction,
    )

    # Max loss is SL% of the SESSION margin (the collateral the user committed),
    # matching the session-PnL rail's basis (_resolve_margin = notional). Do NOT
    # divide by leverage here — that produced a misleading per-quote figure
    # (e.g. $0.02 instead of $0.80 at 0.8% on $100).
    max_loss_usd = compute_max_loss_usd(
        notional_usd=notional_usd,
        leverage=1.0,
        sl_pct=sl_pct,
    )

    # Live orderbook spread vs the user's configured spread. The core MM job is to
    # rest near the touch and capture the spread as price moves; a quote parked far
    # beyond the book spread (e.g. 10-50 bp on a ~1 bp BTC book) rarely fills, which
    # is the low-volume complaint. Surface both so the user sets the spread wisely.
    book_spread_bp = _cached_book_spread_bp(network, product)
    configured_spread_bp = _configured_spread_bp(strategy_id, conf)

    return {
        "strategy_id": strategy_id,
        "network": network,
        "product": product,
        "book_spread_bp": book_spread_bp,
        "configured_spread_bp": configured_spread_bp,
        "spread_recommendation": _spread_recommendation(
            book_spread_bp, configured_spread_bp,
            maker_bp=(_bps(maker_rate_fraction) if maker_rate_fraction is not None else None),
        ),
        "notional_usd": notional_usd,
        "cycle_target_notional_usd": cycle_target,
        "leverage": leverage,
        "min_order_notional_usd": min_order_notional,
        "maker_rate_bps": _bps(maker_rate_fraction) if maker_rate_fraction is not None else None,
        "taker_rate_bps": _bps(taker_rate_fraction) if taker_rate_fraction is not None else None,
        "margin": margin_breakdown,
        "capacity": capacity,
        "pov": _annotate_pov(pov_meta, notional_usd, leverage, pair_24h_volume_usd),
        "fees": fees,
        "max_loss_usd": max_loss_usd,
        "sl_pct": sl_pct,
    }


def _annotate_pov(
    pov_meta: Optional[dict],
    notional_usd: float,
    leverage: float,
    pair_24h_volume_usd: Optional[float],
) -> Optional[dict]:
    """Attach a ``pacing_note`` saying WHY the cycle is the size it is.

    AUDIT-F7: below the throughput floor the participation preset is
    inoperative — every preset yields the same cycle, the whole deployed budget
    — so rendering "POV passive" on its own told the user a rate the bot is not
    running. Grid ships $75 margin and Mid $100, i.e. essentially every retail
    session lands here.
    """
    if not pov_meta:
        return pov_meta
    deployed = max(0.0, float(notional_usd or 0.0)) * max(1.0, float(leverage or 1.0))
    cycle = float(pov_meta.get("cycle_notional_usd") or 0.0)
    raw = (
        float(pov_meta.get("multiplier") or 0.0)
        * (max(0.0, float(pair_24h_volume_usd or 0.0)) / 1440.0)
        * (float(pov_meta.get("interval_seconds") or 60) / 60.0)
    )
    note = ""
    if deployed > 0 and cycle >= deployed - 1e-9:
        note = (
            f" — preset inoperative: capped at 100% of the ${deployed:,.0f} deployment "
            f"per cycle (raw rate would be ${raw:,.2f})"
        )
    elif cycle > raw + 1e-9:
        note = f" — floored up from ${raw:,.2f} for throughput"
    return {**pov_meta, "pacing_note": note, "raw_cycle_usd": raw, "deployed_usd": deployed}


def render_pretrade_card_lines(breakdown: dict) -> list[str]:
    """Plain (non-MarkdownV2) lines suitable for tests + plain-text fallback.

    Caller wraps in escape_md / fences for the actual Telegram message.
    """
    margin = breakdown["margin"]
    capacity = breakdown["capacity"]
    pov = breakdown.get("pov")
    fees = breakdown["fees"]
    lines: list[str] = []
    lines.append(
        f"Required margin per quote: ${margin['required_margin_per_quote_usd']:,.2f}  "
        f"(base ${margin['base_margin_usd']:,.2f} × "
        f"part {margin['participation_multiplier']:.2f} × "
        f"bias {margin['bias_uplift']:.2f})"
    )
    lines.append(
        f"Max resting quotes: {int(capacity['max_resting_quotes'])} "
        f"(per-quote margin est ${capacity['margin_per_quote_est_usd']:,.2f})"
    )
    if breakdown.get("max_loss_usd", 0.0) > 0:
        lines.append(
            f"Max loss at SL {breakdown['sl_pct']:.2f}%: "
            f"${breakdown['max_loss_usd']:,.2f} (margin-based)"
        )
    builder = fees["builder_fee_bps"]
    maker_label = (
        f"{breakdown['maker_rate_bps']:+.2f} bps"
        if breakdown.get("maker_rate_bps") is not None
        else "n/a"
    )
    lines.append(
        f"Fees per cycle: builder {builder:.2f} bps + maker {maker_label} = "
        f"net ${fees['net_fee_usd']:+,.4f} (on ${fees['placed_notional_usd']:,.2f})"
    )
    if pov:
        # NOTE: duration_minutes is a PACING estimate (how long to cycle the
        # notional through the book once at this participation rate), NOT a run
        # cap — the run length is the user's mm_duration_minutes, honored
        # verbatim. Framed accordingly so it isn't read as a stop time.
        lines.append(
            f"POV {pov['preset']}: {pov['multiplier'] * 100:.0f}%/min pace, "
            f"cycle ${pov['cycle_notional_usd']:,.2f} every {pov['interval_seconds']}s "
            f"(~{pov['duration_minutes']:.1f} min to cycle the notional once)"
            f"{pov.get('pacing_note', '')}"
        )
    # Live book spread vs the configured spread — so the user can set a spread that
    # actually rests near the touch (the core spread-capture job) rather than far
    # behind it, which is the low-volume failure mode.
    rec = breakdown.get("spread_recommendation")
    cfg_bp = breakdown.get("configured_spread_bp")
    if rec:
        line = f"Book spread now: {rec['book_spread_bp']:.2f} bp (±{rec['book_half_bp']:.2f} from mid)"
        if cfg_bp is not None:
            line += f"; your spread: {cfg_bp:.1f} bp"
        lines.append(line)
        if rec.get("spread_capture_viable"):
            # Book spread exceeds the maker round trip -> capture clears fees.
            verdict = rec.get("verdict")
            if verdict in ("at_touch", "near_touch"):
                lines.append("  Spread capture viable here — your quote is near the touch ✅")
            else:
                lines.append(
                    f"  Spread capture viable here (book > {rec['maker_round_trip_bp']:.1f} bp round trip); "
                    f"to rest at the touch set ~{rec['recommended_half_bp']:.1f} bp."
                )
        else:
            # The honest reality on a liquid major: no spread to capture.
            lines.append(
                f"  ⚠ Spread capture LOSES here: a maker round trip costs "
                f"~{rec['maker_round_trip_bp']:.1f} bp but the book is only {rec['book_spread_bp']:.2f} bp, "
                f"so quoting at the touch loses ~{rec['maker_round_trip_bp'] - rec['book_spread_bp']:.1f} bp per "
                f"round trip. To be fee-positive you must quote ≥ {rec['breakeven_half_bp']:.1f} bp/side "
                f"(fills rarely). On this pair MM pays as a DIRECTIONAL/volume play, not spread capture."
            )
    elif cfg_bp is not None:
        lines.append(
            f"Your spread: {cfg_bp:.1f} bp (live book spread unavailable — reopen in a moment)"
        )
    return lines
