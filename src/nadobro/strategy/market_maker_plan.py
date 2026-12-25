"""What a Market Maker run will really do with its settings, and what it needs to start.

Everything here comes from ``map_strategy_config``, the function that configures the
engine, so a screen that shows a ``Plan`` shows what runs. Pure: no database, no venue.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Mapping, Optional

from src.nadobro.quant.mm_quote_math import DEFAULT_MIN_ORDER_NOTIONAL_USD
from src.nadobro.strategy.engine_runtime import _cap_grid_levels, _dec, _effective_leverage, map_strategy_config
from src.nadobro.strategy.market_maker import GAP_FIXED, LIMITS, MarketMaker, engine_settings


@dataclass(frozen=True)
class Market:
    """What the plan has to know about a market, all from the product catalog."""

    coin: str
    max_leverage: float
    min_order: float              # dollars
    trigger_orders: bool          # False: Nado takes no trigger orders here
    maintenance: float = 0.0      # maintenance margin as a fraction of the position; 0 = unknown


@dataclass(frozen=True)
class Plan:
    leverage: float               # the one that runs: the user's, at most the market's
    orders: float                 # dollars in orders; each way in Mid and Reverse Grid
    count: int                    # how many orders that is
    order_size: float
    stop_limits_orders: bool      # the stop loss made the orders smaller
    gap_pct: float                # percent of price. An automatic gap starts here and may widen
    smallest_gap_pct: float       # the least the engine can run in this mode
    holds_at_most: float          # every order on one side filled
    stops_adding_at: float        # above this the bot only reduces; 0 = no such limit
    smallest_margin: float
    stop_too_tight: bool          # Reverse Grid would hold: its fees alone reach the stop loss
    trend_gap_pct: float = 0.0    # Dynamic Grid while the price runs one way; 0 = it has no such phase
    trend_waits: bool = False     # its orders would be too small then, so it places none
    trend_count: int = 0          # its orders each way then, and the size of one
    trend_order_size: float = 0.0


def read_market(coin: str, network: str) -> Market:
    """From the cached catalog. Blocks when the catalog is not loaded yet, so call it off the loop."""
    from src.nadobro.config import get_product_maintenance_margin_fraction, get_product_max_leverage
    from src.nadobro.strategy.venue_triggers import triggers_refused_on
    from src.nadobro.venue.product_catalog import get_product_min_quote_notional_usd

    return Market(
        coin=coin,
        max_leverage=float(get_product_max_leverage(coin, network=network)),
        min_order=float(get_product_min_quote_notional_usd(coin, network=network) or DEFAULT_MIN_ORDER_NOTIONAL_USD),
        trigger_orders=not triggers_refused_on(coin, network),
        maintenance=float(get_product_maintenance_margin_fraction(coin, network=network)),
    )


def plan(mode: str, conf: Mapping, market: Market) -> Plan:
    """``conf``: what the engine of ``mode`` reads (``market_maker.engine_settings`` or a run's state)."""
    from src.nadobro.quant.ladder import max_levels

    conf = {**conf, "pair_max_leverage": market.max_leverage, "triggers_refused": not market.trigger_orders}
    leverage = _effective_leverage(conf)
    price = Decimal(1)            # no figure below depends on it
    cfg = map_strategy_config(mode, conf, price, product=market.coin, leverage=int(leverage))
    margin = deployed_margin(conf)
    trend: dict = cfg["trend_rgrid"] if cfg.get("trend_uses_trigger") else {}  # type: ignore[assignment]
    adding = float(_dec(cfg.get("margin_quote") or 0) * _dec(cfg.get("max_net_exposure_pct") or 0) / 100)

    if mode in ("grid", "dgrid") and "total_amount_quote" in cfg:
        _cap_grid_levels(mode, cfg, market.min_order, price)
        orders, count = float(_dec(cfg["total_amount_quote"])), int(cfg["max_open_orders"])  # type: ignore[call-overload]
        gap, limited, tight = _dec(cfg["min_spread_between_orders"]), False, False
        smallest, holds, at_least = _dec(cfg["step_floor_pct"]), orders, market.min_order
    elif mode == "rgrid":
        count = int(cfg.get("levels") or cfg["ladder_levels"])  # type: ignore[call-overload]
        size = float(_dec(cfg["order_amount_quote"]))
        orders, gap = size * count, _dec(cfg.get("step_pct") or cfg["spread_bid_pct"])
        limited = size < margin * leverage / count * (1 - 1e-9)
        tight = bool(cfg.get("stop_budget_unfundable"))
        smallest = _dec(map_strategy_config(mode, {**conf, "rgrid_spread_bp": 0.01}, price, product=market.coin,
                                            leverage=int(leverage)).get("step_pct") or gap)
        holds = max(orders, adding)       # the older maker version adds one order at a time
        # Every rung is an order of its own and cannot be merged with the next one.
        at_least = market.min_order * count
    else:                                 # Mid, and Grid on its older quoting engine
        orders = min(float(_dec(cfg["order_amount_quote"])), margin * leverage)   # _cap_mid_order_to_deployment
        count = min(int(cfg["ladder_levels"]), max_levels(orders, market.min_order))  # type: ignore[call-overload]
        gap, limited, tight = _dec(cfg["spread_bid_pct"]), False, False
        smallest, holds, at_least = _smallest_quoted_gap(gap, bool(conf.get(GAP_FIXED))), orders, market.min_order

    return Plan(
        leverage=leverage, orders=orders, count=count, order_size=orders / count if count else 0.0,
        stop_limits_orders=limited, gap_pct=float(gap * 100), smallest_gap_pct=float(smallest * 100),
        holds_at_most=holds, stops_adding_at=adding, stop_too_tight=tight,
        smallest_margin=_cents_up(at_least / leverage),
        trend_gap_pct=float(_dec(trend.get("step_pct") or 0) * 100),
        trend_waits=bool(trend) and (bool(trend.get("stop_budget_unfundable"))
                                     or float(_dec(trend["order_amount_quote"])) < market.min_order),
        trend_count=int(trend.get("levels") or 0),
        trend_order_size=float(_dec(trend.get("order_amount_quote") or 0)),
    )


def most_orders(record: MarketMaker, market: Market) -> int:
    """The largest number of orders this setup really places, each large enough for Nado.
    0 when not even one is."""
    for count in range(int(LIMITS["orders"][1]), 0, -1):
        what = plan(record.mode, engine_settings(replace(record, orders=count)), market)
        if what.count == count and what.order_size >= market.min_order * (1 - 1e-9):
            return count
    return 0


def deployed_margin(conf: Mapping) -> float:
    """The margin a maker run puts to work: its cycle size first, like the engine."""
    return float(_dec(conf.get("cycle_notional_usd") or conf.get("notional_usd") or 0))


def _smallest_quoted_gap(gap: Decimal, fixed: bool) -> Decimal:
    """Mid moves an automatic gap: the market signal, a lean and held inventory each make
    it smaller at most this much. A gap the user chose does not move."""
    from src.nadobro.engine.controllers.market_making import _BIAS_SKEW_STRENGTH, REDUCING_SIDE_MULT
    from src.nadobro.strategy.overlay_actuator import _SPREAD_LO

    return gap if fixed else gap * _dec(_SPREAD_LO) * (1 - _dec(_BIAS_SKEW_STRENGTH)) * REDUCING_SIDE_MULT


def needed_balance(margin: float, leverage: float, inventory_limit: Optional[float] = None) -> float:
    """What must be free before a run may start: its margin, room to work off what it holds
    (60% of the margin unless the user set a limit) and a reserve."""
    lev = max(1.0, float(leverage or 1.0))
    return margin + (inventory_limit or margin * 0.60) / lev + max(5.0, margin * 0.20)


def largest_margin(free: float, leverage: float) -> float:
    """The largest margin whose ``needed_balance`` is covered by ``free``; 0 when none is."""
    room = 0.60 / max(1.0, float(leverage or 1.0))
    margin = free / (1.20 + room)
    if margin < 25.0:             # below it the reserve is the fixed $5
        margin = (free - 5.0) / (1.0 + room)
    return max(0.0, math.floor(margin * 100 + 1e-6) / 100)


def _cents_up(amount: float) -> float:
    return math.ceil(amount * 100 - 1e-6) / 100
