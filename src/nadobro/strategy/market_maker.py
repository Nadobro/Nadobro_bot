"""The Market Maker's settings: one record per user and network for all four modes.

Grid, Mid, Reverse Grid and Dynamic Grid read their settings under different names.
``engine_settings`` is the only place that turns the record into those names. What the
record does not hold runs at the defaults of ``strategy_registry``.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, fields, replace
from typing import Mapping, Optional

from src.nadobro.strategy.strategy_registry import (
    DEFAULT_MM_LEVERAGE,
    MARKET_MAKING_STRATEGIES,
    SL_LIMITS,
    TP_LIMITS,
    effective_sl_tp_pct,
    settings_strategy_defaults,
    sl_tp_field,
)

# Marks engine settings that come from the record: a live run then follows its stop loss
# and take profit only.
FROM_RECORD = "market_maker_record"
# Tells the engine that the user chose the gap, so nothing may move it.
GAP_FIXED = "order_gap_fixed"

_GAP_KEYS = {"grid": "spread_bp", "mid": "spread_bp", "rgrid": "rgrid_spread_bp", "dgrid": "dgrid_spread_bp"}


@dataclass(frozen=True, kw_only=True)
class MarketMaker:
    coin: str = "BTC"
    mode: str = "grid"
    margin: float = float(settings_strategy_defaults()["grid"]["notional_usd"])
    leverage: float = DEFAULT_MM_LEVERAGE
    stop_pct: float = float(settings_strategy_defaults()["grid"]["sl_pct"])  # of margin, 0 = off
    orders: int = 0            # 0 = as many as the mode uses by default
    gap_pct: float = 0.0       # of price, 0 = automatic
    profit_pct: float = 0.0    # of margin, 0 = off
    minutes: int = 0           # 0 = no time limit
    moved: bool = False        # filled from the old settings and not looked at yet


# What a user may set. 0 also means off or automatic, except for margin and leverage.
LIMITS: Mapping[str, tuple[float, float]] = {
    "margin": (1, 1_000_000), "leverage": (1, 100), "stop_pct": SL_LIMITS, "orders": (1, 20),
    "gap_pct": (0.01, 2), "profit_pct": TP_LIMITS, "minutes": (1, 14_400),
}


def change(record: MarketMaker, **changes) -> MarketMaker:
    """The record with ``changes``. ``ValueError`` when a value may not be set."""
    clean: dict = {}
    for name, value in changes.items():
        if name == "mode":
            if value not in MARKET_MAKING_STRATEGIES:
                raise ValueError(f"unknown mode {value!r}")
        elif name == "coin":
            value = _coin(value)
            if not value:
                raise ValueError("no coin")
        elif name == "moved":
            value = bool(value)
        else:
            value = float(value)
            low, high = LIMITS[name]
            may_be_off = value == 0 and name not in ("margin", "leverage")
            if not may_be_off and not low <= value <= high:      # NaN lands here too
                raise ValueError(f"{name} must be from {low} to {high}")
            if name in ("leverage", "orders", "minutes"):
                if value != int(value):
                    raise ValueError(f"{name} must be a whole number")
                value = int(value)
        clean[name] = value
    return replace(record, **clean)


def to_saved(record: MarketMaker) -> dict:
    return asdict(record)


def from_saved(saved: object) -> Optional[MarketMaker]:
    """The saved record, or None when there is none."""
    if not isinstance(saved, dict) or saved.get("mode") not in MARKET_MAKING_STRATEGIES:
        return None
    known = {f.name for f in fields(MarketMaker)}
    return MarketMaker(**{k: v for k, v in saved.items() if k in known})


def from_mode_settings(mode: str, conf: Mapping, coin: str = "") -> MarketMaker:
    """The record of a user who last used ``mode`` with ``conf``, defaults included.

    Settings were saved together with the defaults, so a value that equals the default
    counts as not chosen: the gap and the number of orders then stay automatic."""
    defaults = settings_strategy_defaults()[mode]
    gap_key = _GAP_KEYS[mode]
    gap = _number(conf.get(gap_key)) or _number(conf.get("spread_bp"))
    orders = int(_number(conf.get("levels")))
    stop, profit = effective_sl_tp_pct(mode, conf)
    return MarketMaker(
        coin=_coin(coin) or MarketMaker.coin,
        mode=mode,
        # The engine deploys the cycle size first (bot_runtime._fix_run_margin).
        margin=_number(conf.get("cycle_notional_usd")) or _number(conf.get("notional_usd"))
        or float(defaults["notional_usd"]),
        leverage=_number(conf.get("mm_leverage_override")) or DEFAULT_MM_LEVERAGE,
        stop_pct=_number(stop),
        orders=0 if orders == defaults["levels"] else orders,
        gap_pct=0.0 if gap == defaults[gap_key] else round(gap / 100, 6),
        profit_pct=_number(profit),
        minutes=int(_number(conf.get("mm_duration_minutes"))),
        moved=True,
    )


def engine_settings(record: MarketMaker, mode: Optional[str] = None) -> dict:
    """What the engine of ``mode`` (the record's own by default) reads."""
    mode = mode or record.mode
    conf = settings_strategy_defaults()[mode]
    conf.update({
        "notional_usd": record.margin,
        "cycle_notional_usd": record.margin,
        "mm_leverage_override": record.leverage,
        "mm_duration_minutes": record.minutes,
        "sl_pct": record.stop_pct,
        "tp_pct": record.profit_pct,
        sl_tp_field(mode, "sl_pct"): record.stop_pct,
        sl_tp_field(mode, "tp_pct"): record.profit_pct,
        GAP_FIXED: 1.0 if record.gap_pct > 0 else 0.0,
        FROM_RECORD: 1.0,
    })
    if record.orders:
        conf["levels"] = record.orders
    if record.gap_pct > 0:
        conf["spread_bp"] = conf[_GAP_KEYS[mode]] = round(record.gap_pct * 100, 4)
    return conf


def running_settings(conf: Mapping) -> dict:
    """The part of ``engine_settings`` that a live run follows. The rest waits for the next start."""
    keys = ("sl_pct", "tp_pct", "rgrid_stop_loss_pct", "rgrid_take_profit_pct")
    return {k: conf[k] for k in keys if k in conf}


def _coin(value: object) -> str:
    return str(value or "").strip().upper().removesuffix("-PERP")


def _number(value: object) -> float:
    """A saved number, 0 when it is missing, broken or below zero."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0
