"""What the trade screens read, and the figures they show. Nothing here sends an order.

Synchronous: call it off the event loop. None means "could not be read". A position book that
cannot be read RAISES, because None already means "nothing is open"."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Optional

from src.nadobro.config import (
    get_nado_builder_routing_config, get_perp_products, get_product_id, get_spot_product_id,
    list_volume_spot_product_names, normalize_volume_spot_symbol,
)
from src.nadobro.quant.vol_fee_estimator import (
    DEFAULT_BUILDER_FEE_RATE, DEFAULT_MAKER_FEE_RATE, DEFAULT_SPOT_TAKER_FEE_RATE,
)
from src.nadobro.trading import trade_service
from src.nadobro.users.user_service import get_user_nado_client, get_user_readonly_client
from src.nadobro.venue import product_catalog as catalog

logger = logging.getLogger(__name__)

# The part of the free balance validate_trade lets an order use.
USABLE = Decimal("0.95")
OFF = "off"


# ── markets ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Rules:
    """What Nado accepts and charges on one market. None: not known."""
    product_id: int
    coin: str
    size_step: Optional[float]
    price_step: Optional[float]
    smallest: Optional[float]      # order value in dollars
    highest_leverage: int = 1
    isolated: bool = False
    taker: float = 0.0             # fee rates, Nadobro's own part not included
    maker: float = 0.0
    nadobro: float = 0.0


def markets(network: str, spot: bool) -> list[str]:
    return list(list_volume_spot_product_names(network=network) if spot else get_perp_products(network=network))


def find_market(name: str, network: str, spot: bool) -> Optional[str]:
    """The market a typed or tapped name means, spelled as the catalog spells it."""
    wanted = str(name or "").strip().upper().removesuffix("-PERP").removesuffix("-SPOT")
    names = markets(network, spot)
    found = next((n for n in names if n.upper() == wanted), None)
    if found is None and spot and wanted:
        alias = normalize_volume_spot_symbol(wanted)
        found = next((n for n in names if n.upper() == alias.upper()), None)
    return found


def rules(coin: str, network: str, spot: bool = False) -> Optional[Rules]:
    """None when the market is unknown."""
    product_id = (get_spot_product_id if spot else get_product_id)(coin, network=network)
    if product_id is None:
        return None
    if spot:
        row = catalog.get_spot_metadata(coin, network=network)
        smallest = catalog.get_spot_min_notional_usd(coin, network=network)
        taker, maker = (f(coin, network=network) for f in (catalog.get_spot_taker_fee_rate, catalog.get_spot_maker_fee_rate))
    else:
        row = catalog.get_product_metadata(coin, network=network)
        smallest = catalog.get_product_min_quote_notional_usd(coin, network=network)
        taker, maker = (f(coin, network=network) for f in (catalog.get_product_taker_fee_rate, catalog.get_product_maker_fee_rate))
    # get_nado_builder_routing_config also refuses a wrong setup; the order itself reports that.
    try:
        charged = get_nado_builder_routing_config(network)[0] != 0
    except ValueError:
        charged = True
    return Rules(
        product_id=int(product_id), coin=coin,
        size_step=catalog._x18_to_float(row.get("size_increment_x18")) or None,
        price_step=catalog._x18_to_float(row.get("price_increment_x18")) or None,
        smallest=smallest,
        highest_leverage=1 if spot else catalog.get_product_max_leverage(coin, network=network),
        isolated=False if spot else catalog.is_product_isolated_only(coin, network=network),
        taker=float(DEFAULT_SPOT_TAKER_FEE_RATE) if taker is None else taker,
        # A rebate is not promised: an order at a chosen price can still fill as a taker.
        maker=float(DEFAULT_MAKER_FEE_RATE) if maker is None else max(0.0, maker),
        nadobro=float(DEFAULT_BUILDER_FEE_RATE) if charged else 0.0,
    )


# ── figures ─────────────────────────────────────────────────────

def _d(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def whole_steps(size, step) -> Optional[Decimal]:
    """``size`` cut down to what the market takes. None when the step is unknown."""
    if size is None or not step:
        return None
    return (_d(size) / _d(step)).to_integral_value(rounding=ROUND_FLOOR) * _d(step)


def on_tick(price, price_step, rounding=ROUND_HALF_UP) -> Optional[Decimal]:
    """``price`` as both the market and the screen can write it (five figures, at least cents),
    so the number shown is the number sent. None when the market's step is unknown."""
    if price is None or not price_step:
        return None
    d = _d(price)
    shown = Decimal(1).scaleb(-min(12, max(2, 4 - d.adjusted()))) if d else Decimal("0.01")
    step = max(shown, _d(price_step))
    return (d / step).to_integral_value(rounding=rounding) * step


def worst_price(price, long: bool, slippage_pct, price_step) -> Optional[Decimal]:
    """The limit sent with a market order. Rounded towards the market, never past the slippage."""
    if price is None:
        return None
    room = _d(slippage_pct) / 100
    return on_tick(_d(price) * (1 + room if long else 1 - room), price_step, ROUND_FLOOR if long else ROUND_CEILING)


def exit_price(entry, long: bool, stop: bool, *, percent=None, leverage=None, dollars=None, size=None,
               price_step=None) -> Optional[Decimal]:
    """Where a share of the margin, or an amount in dollars, is lost (``stop``) or made."""
    if entry is None:
        return None
    entry = _d(entry)
    if percent is not None and leverage:
        move = entry * _d(percent) / 100 / _d(leverage)
    elif dollars is not None and size:
        move = _d(dollars) / abs(_d(size))
    else:
        return None
    price = entry + (move if long != stop else -move)
    return on_tick(price, price_step) if price > 0 else None


def result_at(price, entry, size, long: bool, rate) -> Optional[Decimal]:
    """What a position ends at when it closes at ``price``, after the fees of both sides."""
    if None in (price, entry, size, rate):
        return None
    price, entry, size = _d(price), _d(entry), abs(_d(size))
    return (price - entry) * size * (1 if long else -1) - _d(rate) * size * (price + entry)


# ── the account ─────────────────────────────────────────────────

@dataclass(frozen=True)
class Position:
    size: float                    # negative for a short
    entry: Optional[float]
    liquidation: Optional[float] = None

    @property
    def long(self) -> bool:
        return self.size > 0


def market_price(telegram_id: int, network: str, product_id: int) -> Optional[dict]:
    client = get_user_readonly_client(telegram_id, network=network)
    book = client.get_market_price(int(product_id)) if client else None
    return book if book and float(book.get("mid") or 0) > 0 else None


def balance(telegram_id: int, network: str, *, fresh: bool = False) -> Optional[dict]:
    """``{product id: amount}``, 0 is USDT0. An account that does not exist yet is empty."""
    client = get_user_readonly_client(telegram_id, network=network)
    answer = client.get_balance(force=fresh) if client else None
    if trade_service._balance_unread(answer):
        return None
    return {int(k): float(v) for k, v in (answer.get("balances") or {}).items()} if answer.get("exists") else {}


def position(telegram_id: int, network: str, product_id: int, *, fresh: bool = False) -> Optional[Position]:
    """The account's net position on one market, None when there is none. RAISES when unread."""
    client = get_user_readonly_client(telegram_id, network=network)
    if not client:
        raise RuntimeError("no wallet")
    rows = client.get_all_positions(refresh=True) if fresh else client.get_all_positions()
    rows = [r for r in rows or [] if int(r.get("product_id", -1)) == int(product_id)]
    net = trade_service._normalize_net_positions(rows).get(int(product_id))
    size = float((net or {}).get("signed_amount") or 0)
    if not size:
        return None
    entries = [(abs(float(r.get("amount") or r.get("signed_amount") or 0)), float(r.get("entry_price") or r.get("price") or 0))
               for r in rows]
    held = sum(s for s, _ in entries)
    entry = sum(s * p for s, p in entries) / held if held and all(p > 0 for _, p in entries) else None
    liquidations = [float(r["liquidation_price"]) for r in rows if r.get("liquidation_price")]
    return Position(size, entry, liquidations[0] if len(liquidations) == 1 else None)


def leverage_of(telegram_id: int, network: str, product_id: int, long: bool) -> Optional[float]:
    """The leverage the user opened the position with, None when no trade of theirs says it."""
    from src.nadobro.models.database import find_open_trade

    try:
        row = find_open_trade(telegram_id, int(product_id), network=network, side="long" if long else "short")
    except Exception:  # policy: degrade-ok(display only: the pages then speak in dollars)
        logger.warning("leverage of product %s not read", product_id, exc_info=True)
        return None
    return float((row or {}).get("leverage") or 0) or None


def exits(telegram_id: int, network: str, market: Rules, long: bool) -> tuple:
    """``(stop loss price, take profit price)``. OFF: there is none. None: could not be read."""
    from src.nadobro.trading.order_intents import take_profit_digests
    from src.nadobro.trading.stop_loss_service import _base_product, list_active_stop_loss_rules

    try:
        # The first one to fire is the one that counts.
        stops = [float(r["stop_price"]) for r in list_active_stop_loss_rules(telegram_id, network)
                 if _base_product(r.get("product")) == _base_product(market.coin)
                 and str(r.get("side")).upper() == ("LONG" if long else "SHORT")]
        stop = (max if long else min)(stops) if stops else OFF
    except Exception:  # policy: degrade-ok(None is shown as "not checked")
        logger.warning("stop losses of user %s not read", telegram_id, exc_info=True)
        stop = None
    try:
        client = get_user_readonly_client(telegram_id, network=network)
        orders = {}
        children = [iso for iso, pid in client._isolated_subaccounts() or [] if pid in (None, market.product_id)]
        for sender in [None, *children]:
            # Only a refresh tells "could not be read" (None) from "no orders".
            rows = client.get_open_orders(market.product_id, refresh=True, sender=sender)
            if rows is None:
                raise RuntimeError("open orders not read")
            orders |= {str(o["digest"]).lower(): float(o.get("price") or 0) for o in rows if o.get("digest")}
        ours = take_profit_digests(network, list(orders)) if orders else set()
        prices = [orders[d] for d in ours if orders.get(d)]
        profit = (min if long else max)(prices) if prices else OFF
    except Exception:  # policy: degrade-ok(None is shown as "not checked")
        logger.warning("take profits of user %s not read", telegram_id, exc_info=True)
        profit = None
    try:
        for level in _desk_exits(telegram_id, network, market.coin, long):
            if stop == OFF:
                stop = level[0]
            elif stop is not None and level[0] not in (OFF, None):
                stop = (max if long else min)(stop, level[0])
            if profit == OFF:
                profit = level[1]
            elif profit is not None and level[1] not in (OFF, None):
                profit = (min if long else max)(profit, level[1])
    except Exception:  # policy: degrade-ok(None is shown as "not checked")
        logger.warning("Desk exits of user %s not read", telegram_id, exc_info=True)
        stop, profit = (None if level == OFF else level for level in (stop, profit))
    return stop, profit


def _desk_exits(telegram_id: int, network: str, coin: str, long: bool) -> list[tuple]:
    """``(stop loss, take profit)`` of each Desk order that watches this position. None: it has
    one, at a price that follows the fill or the market."""
    from src.nadobro.trading.desk_store import list_active_plans

    found = []
    for record in list_active_plans(telegram_id, network):
        plan, ends = record["plan"], record["plan"].exits
        if (ends is None or plan.market != "perp" or plan.is_long != long or not record["state"].get("entry_done")
                or str(plan.product or "").upper() != coin.upper()):
            continue
        found.append((ends.sl_price or (None if ends.sl_pct or ends.trailing_pct else OFF),
                      ends.tp_price or (None if ends.tp_pct else OFF)))
    return found


def remove_exit(telegram_id: int, network: str, market: Rules, kind: str) -> bool:
    """Take the stop loss ("sl") or take profit ("tp") off a market. False: not confirmed."""
    from src.nadobro.trading.stop_loss_service import clear_stop_loss_rules

    try:
        if kind == "sl":
            clear_stop_loss_rules(telegram_id, network, market.coin, reason="removed by the user")
            return True
        client = get_user_nado_client(telegram_id, network=network)
        return bool(client) and trade_service._cancel_bot_take_profits(client, network, market.product_id)
    except Exception:  # noqa: BLE001 - reported to the user as not confirmed
        logger.warning("%s of user %s on %s not removed", kind, telegram_id, market.coin, exc_info=True)
        return False


# ── who else trades there ───────────────────────────────────────

def bot_on_market(telegram_id: int, network: str, product_id: int) -> Optional[str]:
    """The strategy of the user that trades this market now ("grid", "vol", "dn", "copy"), or
    None. RAISES when it cannot be read: a manual order beside a bot changes what it holds."""
    from src.nadobro.models.database import (
        get_open_copy_position_for_product, get_running_strategy_sessions, get_user_active_mirrors_v2,
    )
    from src.nadobro.trading.live_session import _session_product_ids_for_turnover

    for run in get_running_strategy_sessions(int(telegram_id), network) or []:
        if int(product_id) in _session_product_ids_for_turnover(run, None, network):
            return str(run.get("strategy") or "").lower()
    for mirror in get_user_active_mirrors_v2(int(telegram_id), network) or []:
        if get_open_copy_position_for_product(int(mirror["id"]), int(product_id)):
            return "copy"
    return None


# ── what came of it ─────────────────────────────────────────────

def closed_window(telegram_id: int, network: str, product_id: int, long: bool, since: datetime) -> Optional[dict]:
    """Nado's own record of the position that closed after ``since``, None until it is there. Also
    stores it, as the portfolio sync would later."""
    from src.nadobro.models.database import get_venue_positions, upsert_venue_positions
    from src.nadobro.venue.nado_sync import _fetch_venue_positions

    newest = _fetch_venue_positions(get_user_readonly_client(telegram_id, network=network), network, False)
    if newest:
        upsert_venue_positions(int(telegram_id), network, newest)
    for row in get_venue_positions(int(telegram_id), network, limit=20, include_open=False):
        ended = row.get("update_ts")
        if (int(row.get("product_id") or 0) == int(product_id) and bool(row.get("is_long")) == long
                and isinstance(ended, datetime) and ended >= since):
            return row
    return None


def last_order(telegram_id: int, network: str, product_id: int, long: bool, size: float) -> Optional[int]:
    """The trade row of an order that was just sent and ended in an error, None when there is none."""
    from src.nadobro.models.database import get_trades_by_user

    for row in get_trades_by_user(telegram_id, limit=10, network=network) or []:
        sent = trade_service._parse_trade_timestamp(row.get("created_at"))
        if (int(row.get("product_id") or 0) == int(product_id) and abs(float(row.get("size") or 0) - size) < 1e-10
                and str(row.get("side")).lower() == ("long" if long else "short")
                and sent and time.time() - sent < 300):
            return int(row["id"])
    return None


def order_outcome(telegram_id: int, network: str, trade_id: int, *, reduces: bool = False) -> tuple[str, dict]:
    """``("filled" | "waits" | "failed" | "unknown", trade row)`` of an order Nado did not answer
    for. Reads only. ``reduces``: it made a position smaller, so nothing open does not mean it failed."""
    from src.nadobro.models.database import get_trade_by_id

    row = get_trade_by_id(int(trade_id), network=network)
    if not row or int(row.get("user_id") or 0) != int(telegram_id):
        return "unknown", {}
    status, waits = str(row.get("status") or "").lower(), "limit" in str(row.get("order_type") or "").lower()
    if float(row.get("fill_size") or 0) > 0:
        return "filled", row
    if status in ("failed", "cancelled"):
        return "failed", row
    client, digest = get_user_readonly_client(telegram_id, network=network), str(row.get("order_digest") or "")
    fill = trade_service._resolve_fill_data(client, digest, network) if client and digest else None
    if fill and float(fill.get("fill_size") or 0) > 0:
        return "filled", {**row, "fill_size": fill["fill_size"], "fill_price": fill.get("fill_price")}
    if waits and client and digest:
        orders = client.get_open_orders(int(row["product_id"]), refresh=True)
        if any(str(o.get("digest") or "").lower() == digest.lower() for o in orders or []):
            return "waits", row
    # A market order lives ten seconds on Nado. Well after that, with nothing open there, it did nothing.
    sent = trade_service._parse_trade_timestamp(row.get("created_at"))
    perps = {get_product_id(c, network=network) for c in markets(network, False)}
    if not waits and not reduces and sent and time.time() - sent > 60 and int(row["product_id"]) in perps:
        try:
            if position(telegram_id, network, int(row["product_id"]), fresh=True) is None:
                return "failed", row
        except Exception:  # policy: degrade-ok(unread stays unknown)
            logger.info("position after order %s not read", trade_id, exc_info=True)
    return "unknown", row


def bought(before: float, after: Optional[Position], asked: float) -> bool:
    """The position changed by exactly the order, so all of it filled."""
    return abs((after.size if after else 0.0) - before - asked) <= abs(asked) * 1e-6
