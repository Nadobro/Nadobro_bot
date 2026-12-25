"""Volume Bot (spot, v4 taker) fee estimation — pure math, no venue calls.

The user agrees to real charges off this output. The rates come from the venue
with a measured fallback (``engine_runtime.resolve_vol_fee_rates``).

Volume accounting (the reason this is a clean product, not a 2x guess):
``VolumeBotController`` books BOTH legs into ``session_volume_usd`` — the buy
notional at fill and the sell notional at close. So the user's target volume
is exactly the fee-bearing notional::

    cost at once = target_volume_usd x (venue_taker_rate + builder_rate + price gap / 2)

Doubling that (once per leg) would double-count; using only the sell leg would
halve it. See docs/volume_bot_taker_v4.md.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Optional

# Venue BASE taker rate, i.e. EXCLUDING the builder share — the same basis the
# product catalog reports, because callers add the builder rate on top.
#
# Provenance (settled 2026-07-31 against production): the venue's charged fee
# (``order.fee_quote``) is ALL-IN — engine_persistence states it outright and
# splits the builder out purely for attribution
# (``fill_fee = venue_fee - notional*1bp``). Measured all-in taker is
# 4.30-4.44 bp, and the catalog quotes 3.50 bp for KBTC, so
# catalog_base + 1 bp builder == the charged all-in. This constant must
# therefore be a BASE rate too: 4.3 all-in - 1.0 builder = 3.3 bp. Using the
# all-in figure here counted the builder twice and over-quoted the card by
# ~20%.
DEFAULT_SPOT_TAKER_FEE_RATE = Decimal("0.00033")   # 3.3 bp base (4.3 bp all-in)

# Builder routing is locked to 1 bps by policy (config.get_nado_builder_routing_config;
# testnet routes without a builder and pays 0). Added on top of the CATALOG
# BASE rate to reach the charged all-in. (Do not cite trades_mainnet.builder_fee
# as evidence of the fee's structure: that column is COMPUTED as
# notional x 0.0001, so it reads 1.000 bp tautologically.)
DEFAULT_BUILDER_FEE_RATE = Decimal("0.0001")       # 1.0 bp
DEFAULT_MAKER_FEE_RATE = Decimal("0.00015")        # 1.5 bp (matches SimCosts.maker_fee)
# A resting-quote round trip: post-only in, post-only out, builder routing on both
# legs. This is the floor a grid level's step must clear — a level whose close leg
# sits closer than this to its open leg LOSES money every time it completes, which
# is DGRID-FEE-FLOOR (the shipped "Spread 2bp" preset was under it).
MAKER_ROUND_TRIP_RATE = (DEFAULT_MAKER_FEE_RATE + DEFAULT_BUILDER_FEE_RATE) * Decimal(2)  # 5.0 bp
# Worst REALISTIC round trip for a ladder level: rest the open (maker), but pay
# taker on the way out. Not pessimism — grid/rgrid exits escalate to a bounded
# CROSSING order on the risk path (_EXIT_CROSS_BP), and the venue can convert a
# post-only to a taker fill. This is the floor a per-level step must clear for a
# completed level to actually EARN something: flooring at MAKER_ROUND_TRIP_RATE
# only guarantees break-even, which the cost-aware backtester measures as net
# -0.0001 across trend/range/chop — a zero-edge grid that trades for nothing.
MIXED_ROUND_TRIP_RATE = (
    (DEFAULT_MAKER_FEE_RATE + DEFAULT_BUILDER_FEE_RATE)
    + (DEFAULT_SPOT_TAKER_FEE_RATE + DEFAULT_BUILDER_FEE_RATE)
)  # 6.8 bp

# Product decision (2026-07-31): the spot volume bot sizes each cycle inside
# this band. Enforced in the UI (buttons + custom input) and re-checked here so
# a stale/hand-edited config cannot start an out-of-band run.
MIN_MARGIN_USD = Decimal("100")
MAX_MARGIN_USD = Decimal("500")


def _dec(value: object, default: str = "0") -> Decimal:
    try:
        if value is None:
            return Decimal(default)
        return Decimal(str(value))
    except Exception:  # noqa: BLE001  # policy: degrade-ok(malformed rate falls back to the default)
        return Decimal(default)


def clamp_margin_usd(value: object) -> Decimal:
    """Clamp a requested per-cycle margin into the product's [100, 500] band."""
    margin = _dec(value, str(MIN_MARGIN_USD))
    if margin < MIN_MARGIN_USD:
        return MIN_MARGIN_USD
    if margin > MAX_MARGIN_USD:
        return MAX_MARGIN_USD
    return margin


@dataclass(frozen=True)
class VolumeCosts:
    """What a Volume run costs for its whole target, in dollars. The setup, the review the
    user agrees to and the stored agreement all show these numbers."""

    waiting: Decimal                 # every order rests and fills as maker
    at_once: Decimal                 # every order crosses: taker fee and half the price gap
    nadobro: Decimal                 # Nadobro's part of both


_CENT = Decimal("0.01")


def price_gap(quote: Optional[dict]) -> Optional[Decimal]:
    """(ask - bid) / mid of a ``{"bid", "ask"}`` quote. None without a live price."""
    bid, ask = _dec((quote or {}).get("bid")), _dec((quote or {}).get("ask"))
    if bid <= 0 or not bid <= ask < 2 * bid:
        return None
    return (ask - bid) * 2 / (ask + bid)


def volume_costs(target_usd: object, *, maker: object, taker: object, builder: object, gap: Decimal) -> VolumeCosts:
    """``target_usd`` is the traded amount of both legs, so no rate counts twice (module docstring)."""
    target, share = max(Decimal(0), _dec(target_usd)), max(Decimal(0), _dec(builder))
    taker_rate = _dec(taker)
    if taker_rate <= 0:
        taker_rate = DEFAULT_SPOT_TAKER_FEE_RATE     # never quote a free trade
    maker_rate = DEFAULT_MAKER_FEE_RATE if maker is None else _dec(maker)
    return VolumeCosts(
        waiting=max(Decimal(0), target * (maker_rate + share)).quantize(_CENT),
        at_once=(target * (taker_rate + share + gap / 2)).quantize(_CENT),
        nadobro=(target * share).quantize(_CENT),
    )


def hedge_round_costs(side_usd: object, *, spot_taker: object, perp_taker: object, builder: object,
                      spot_gap: Decimal, perp_gap: Decimal) -> Decimal:
    """Opening and closing both sides of a hedge of ``side_usd``: four market orders."""
    fees = 2 * (_dec(spot_taker) + _dec(perp_taker) + 2 * max(Decimal(0), _dec(builder)))
    return (_dec(side_usd) * (fees + spot_gap + perp_gap)).quantize(_CENT)


def round_trips(target_usd: object, order_usd: object) -> int:
    """Each one trades the order size twice. A last partial one still trades and still pays."""
    target, order = _dec(target_usd), _dec(order_usd)
    if target <= 0 or order <= 0:
        return 0
    return int((target / (2 * order)).to_integral_value(rounding=ROUND_CEILING))


def taker_breakeven_price(
    entry_price: object,
    *,
    taker_fee_rate: object,
    builder_fee_rate: object = DEFAULT_BUILDER_FEE_RATE,
) -> Decimal:
    """Sell price at which a taker round trip nets exactly zero.

    Buying pays ``entry_price x (1 + r)`` per unit and selling receives
    ``sell x (1 - r)``, where ``r`` is the all-in per-leg rate. Setting them
    equal gives ``sell = entry x (1 + r) / (1 - r)``.

    Returns 0 for a non-positive entry (nothing bought yet) so callers can
    treat 0 as "no breakeven known" rather than a tradable price.
    """
    entry = _dec(entry_price, "0")
    if entry <= 0:
        return Decimal(0)
    rate = _dec(taker_fee_rate, "0") + _dec(builder_fee_rate, "0")
    if rate < 0:
        rate = Decimal(0)
    # A malformed rate >= 100% would invert or explode the denominator.
    if rate >= Decimal("0.99"):
        rate = Decimal("0.99")
    return entry * (Decimal(1) + rate) / (Decimal(1) - rate)


def taker_sell_target(
    entry_price: object,
    *,
    taker_fee_rate: object,
    builder_fee_rate: object = DEFAULT_BUILDER_FEE_RATE,
    min_profit_bp: object = Decimal("1"),
) -> Decimal:
    """The price the patient-taker sell leg waits for.

    ``max(entry x (1 + min_profit), breakeven)`` satisfies BOTH product
    requirements at once: strictly above the buy price ("sell higher than it
    bought") and at least covering both legs' fees, so the gain is real rather
    than fee-funded. Returns 0 when there is no entry yet.
    """
    entry = _dec(entry_price, "0")
    if entry <= 0:
        return Decimal(0)
    edge_bp = _dec(min_profit_bp, "0")
    if edge_bp < 0:
        edge_bp = Decimal(0)
    above_entry = entry * (Decimal(1) + edge_bp / Decimal(10000))
    breakeven = taker_breakeven_price(
        entry, taker_fee_rate=taker_fee_rate, builder_fee_rate=builder_fee_rate
    )
    return max(above_entry, breakeven)
