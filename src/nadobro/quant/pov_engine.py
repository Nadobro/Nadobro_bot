"""Percent-of-Volume (POV) participation engine.

Maps a target notional and a participation preset (Aggressive / Normal /
Passive) to a duration / cycle cadence / per-cycle notional, using the pair's
rolling 24h volume from the Nado archive ``/market_snapshots`` endpoint.

Multipliers are per-minute participation rates against the pair's 24h volume.
Higher multipliers complete a target faster; lower multipliers stretch it across
more cycles.

One formula, one answer
=======================
``cycle_notional_usd`` is what the BOT actually places each cycle, and both the
pre-trade card and the live sizing path go through it. They used to disagree:
the card rendered ``notional / cycles`` over a
``60 / multiplier`` second cycle — a cadence the bot never ran — while the live
path used the cadence-correct ``rate x volume_per_minute x cycle_minutes``. On a
$10M-volume pair the card promised "$4,900 every 1200s" against a real $347
every 60s.
"""

from __future__ import annotations

from typing import Mapping


# Per-minute participation rates documented by Tread Fi:
# Aggressive 10%, Normal 5%, Passive 1%.
PARTICIPATION_MULTIPLIERS: Mapping[str, float] = {
    "aggressive": 0.10,
    "normal": 0.05,
    "passive": 0.01,
}

DEFAULT_PRESET = "normal"
PRESET_NAMES: tuple[str, ...] = ("aggressive", "normal", "passive")

# Throughput floor for a participation cycle. Sizing purely off the participation
# rate produces cycles far too small to build meaningful volume on a venue as
# thin as Nado (5%/min of a $1M-a-day pair is ~$35 a minute). The floor is
# ALWAYS capped by the deployed budget, so it can never place money the user has
# not allocated — but on a thin pair it does mean participating well above the
# preset's nominal rate. That is the deliberate trade for a volume product.
MIN_CYCLE_NOTIONAL_USD = 1000.0

# Reference cadence for the throughput target: the floor above is meant to
# deliver >= MIN_CYCLE_NOTIONAL_USD per <= this many seconds. Every shipped MM
# cadence already clears it (grid 45s, mid 60s), so the target holds out of the
# box. It is NOT applied as a clamp: a POV rate is defined per unit time, so a
# user who deliberately picks a longer interval must get a proportionally
# LARGER cycle, not the same cycle stretched thinner. Clamping the sizing
# cadence did the opposite — it shrank the chunk on long intervals and made the
# pre-trade card print a cadence the bot never ran.
THROUGHPUT_REFERENCE_SECONDS = 200


def normalize_preset(preset: str | None) -> str:
    text = (preset or "").strip().lower()
    if text in PARTICIPATION_MULTIPLIERS:
        return text
    return DEFAULT_PRESET


def participation_rate(preset: str | None) -> float:
    """Per-minute participation fraction for the given preset."""
    return float(PARTICIPATION_MULTIPLIERS.get(normalize_preset(preset), PARTICIPATION_MULTIPLIERS[DEFAULT_PRESET]))


def effective_cycle_interval_seconds(raw_interval_seconds: object) -> int:
    """The bot's REAL cadence, normalised. Unset/invalid falls back to 60s.

    Deliberately not clamped — see ``THROUGHPUT_REFERENCE_SECONDS``. The card
    and the live sizing path both call this, so whatever it returns is what the
    user is shown AND what the bot places against.
    """
    try:
        raw = int(float(raw_interval_seconds or 0))
    except (TypeError, ValueError):
        raw = 0
    if raw <= 0:
        raw = 60
    return max(1, raw)


def cycle_notional_usd(
    preset: str,
    pair_24h_volume_usd: float,
    interval_seconds: object,
    deployed_usd: float,
    *,
    venue_min_notional_usd: float = 0.0,
) -> float:
    """Per-cycle notional the bot actually places.

    ``rate x volume_per_minute x cycle_minutes`` — the participation rate applied
    over the bot's REAL cadence — then floored at ``MIN_CYCLE_NOTIONAL_USD`` (and
    the venue minimum) and finally capped at the deployed budget. The cap is the
    invariant that matters: one cycle can never exceed the notional the user
    actually allocated, whatever the floor says.

    This is the single source of truth for both the pre-trade card and the live
    sizing path; they disagreed for as long as there were two formulas.
    """
    deployed = max(0.0, float(deployed_usd or 0.0))
    if deployed <= 0:
        return 0.0
    rate = participation_rate(preset)
    vol_per_minute = max(0.0, float(pair_24h_volume_usd or 0.0)) / 1440.0
    cycle_minutes = effective_cycle_interval_seconds(interval_seconds) / 60.0
    chunk = rate * vol_per_minute * cycle_minutes
    chunk = max(chunk, MIN_CYCLE_NOTIONAL_USD, max(0.0, float(venue_min_notional_usd or 0.0)))
    return min(chunk, deployed)
