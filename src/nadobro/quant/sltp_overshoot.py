"""What closing costs, so a run's stop loss and take profit are judged on what is left after it.

Pure: no I/O, stdlib only (mirrors ``quant/liquidation.py`` and ``quant/margin.py``).

The rule (owner, 2026-12-24): a run's SL and TP are a percentage of the margin of THAT
run, judged on realized + unrealized PnL minus fees. $200 with SL 5% ends at -$10. The
order that ends the run pays a taker fee on everything still open, so that fee belongs to
the result: without it a calm 10% stop at 49x realized about -12% of margin
(GRIDFAM-2026-09-27-SL-CLOSE-FEE).

Nothing else moves the user's number. The former reserve for a fast market fired a stop at
as little as half of it and is gone: in a fast market the close fills at the price it finds.
"""
from __future__ import annotations

import os
from typing import Optional


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").split("#", 1)[0].strip()
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


# All-in TAKER rate the rail's flatten pays: the venue base taker rate (3.3bp) +
# the 1bp builder routing, as measured in prod (4.30-4.44bp). Mirrors
# ``quant/vol_fee_estimator`` DEFAULT_SPOT_TAKER_FEE_RATE + DEFAULT_BUILDER_FEE_RATE
# (kept as a literal so this module stays stdlib-only; a test pins the two equal).
DEFAULT_CLOSE_FEE_BP = 4.3


def close_fee_rate() -> float:
    """Fee rate (fraction) the SL/TP rail reserves for its own flatten order.
    ``NADO_SLTP_CLOSE_FEE_BP`` overrides the 4.3bp default; ``0`` disables the
    close-fee reserve (the rail then judges on fees already paid only)."""
    return max(0.0, _env_float("NADO_SLTP_CLOSE_FEE_BP", DEFAULT_CLOSE_FEE_BP)) / 10_000.0


def close_cost_pct(
    position_value: object, margin: object, rate: Optional[float] = None
) -> float:
    """Projected fee of flattening ``position_value`` of open notional as a TAKER,
    in %-of-``margin`` (the rail's basis). ``0`` when flat, when the margin basis
    is unknown, or when the reserve is disabled. Never negative."""
    try:
        pv = abs(float(position_value or 0.0))
        mg = float(margin or 0.0)
    except (TypeError, ValueError):
        return 0.0
    r = close_fee_rate() if rate is None else max(0.0, float(rate))
    if pv <= 0.0 or mg <= 0.0 or r <= 0.0:
        return 0.0
    return pv * r / mg * 100.0


def min_sl_pct_for_fees(
    order_notional: object, margin: object, rate: Optional[float] = None
) -> float:
    """Smallest session stop-loss (%-of-``margin``) that ONE order's own fees
    cannot reach: the entry fill plus the flatten the rail reserves for, both at
    the taker rate. A stop at or below this fires on fees from the first fill,
    before price has moved at all (SL-BELOW-FIRST-FILL-FEES). ``0`` when either
    input is unknown."""
    return 2.0 * close_cost_pct(order_notional, margin, rate)


def sl_trigger_pct(sl_pct: float, close_cost_pct: float = 0.0) -> float:
    """The running loss (%-of-margin, positive) at which closing now lands on ``sl_pct``.

    At most half of the stop is held back for the closing fee: a tiny stop at a high
    leverage, whose closing fee alone is larger, must not fire on its first fill.
    ``0`` when the stop is off."""
    sl = float(sl_pct or 0.0)
    if sl <= 0:
        return 0.0
    return sl - min(sl * 0.5, max(0.0, float(close_cost_pct or 0.0)))
