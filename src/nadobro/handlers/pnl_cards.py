"""Send one PnL card: the picture as it is, with the facts it does not say as the text under it.

``portfolio:share_pnl:vp:<id>``   a closed trade of History
``portfolio:share_pnl:<run>``     a bot run (without an id: the last one)
``portfolio:share_pnl:rt:<key>``, ``copy:<id>``   a trade or a copy, from older messages"""
from __future__ import annotations

import io
import logging
import time
from decimal import Decimal
from typing import Optional

from telegram.error import TimedOut

from src.nadobro.core.async_utils import run_blocking, run_blocking_db
from src.nadobro.handlers.taps import show
from src.nadobro.screens import portfolio as screens
from src.nadobro.screens import results
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy.strategy_registry import normalize_strategy_id

logger = logging.getLogger(__name__)

# stop_reason of a run -> the ending screens.results has words for.
ENDED = {
    "user_stop": "user", "user_stop_all": "user", "sl_hit": "stop_loss", "session_loss_limit": "stop_loss",
    "tp_hit": "take_profit", "duration_reached": "time_limit", "cycles_complete": "time_limit",
    "liq_guard": "near_liquidation", "overlay_drawdown": "safety_limit", "target_volume_hit": "target",
    "buy_spawn_failed": "order_failed", "sell_spawn_failed": "order_failed", "hedge_broken": "uneven",
    "stopped_early": "early", "network_switch": "network", "redeploy_stand_down": "restart",
}


def run_title(strategy, product_name) -> str:
    from src.nadobro.portfolio.pnl_card_builder import _type_b_product

    return results.run_title(normalize_strategy_id(strategy), _type_b_product(product_name)[0] or "MULTI")


def _epoch(value) -> Optional[float]:
    return None if value is None else value.timestamp()


def _printed(value: float) -> str:
    """The amount as the picture prints it."""
    return f"{value:.2f}"


def _trade_text(data: dict, network: str, newer, older) -> Screen:
    return results.history_card(
        coin=data["base_symbol"], side=data["side"], network=network, before_fees=_printed(data["pnl"]),
        fees=data["fees"], opened_at=_epoch(data["opened_at"]), closed_at=_epoch(data["closed_at"]),
        now=time.time(), newer=newer, older=older)


def _run_text(data: dict, network: str) -> Screen:
    strategy, fees = normalize_strategy_id(data["strategy"]), data["fees"]
    before = Decimal(_printed(data["pnl"]))
    if strategy == "dn":  # its card prints the result after fees
        before += Decimal(_printed(data["net_fees"]))
    ended = ENDED.get(str(data["stop_reason"] or "")) if data["closed_at"] is not None else None
    return results.run_card(
        strategy=strategy, coin=data["base_symbol"] or "MULTI", network=network, run=data["run"],
        before_fees=before, fees=None if fees is None else _printed(fees), started_at=_epoch(data["opened_at"]),
        stopped_at=_epoch(data["closed_at"]), now=time.time(),
        ended=ended if strategy in ("grid", "mid", "rgrid", "dgrid", "dn", "vol") else None)


async def _build(telegram_id: int, network: str, what: tuple[str, ...]):
    """(png, the text under it), or None when there is no such card."""
    from src.nadobro.portfolio import ledger
    from src.nadobro.portfolio import pnl_card_builder as builder
    from src.nadobro.portfolio.pnl_card_type_a import generate_type_a_card
    from src.nadobro.portfolio.pnl_card_type_b import generate_type_b_card

    kind = what[0] if what else ""
    trades = {"vp": builder.build_venue_position_card_data, "rt": builder.build_round_trip_card_data,
              "copy": builder.build_copy_trade_card_data}
    if kind in trades:
        key = what[1] if len(what) > 1 else ""
        if not key.isdigit():
            return None
        data = await run_blocking_db(trades[kind], telegram_id, network, int(key))
        if data.get("unsupported"):
            return None
        newer = older = None
        if kind == "vp":
            try:
                newer, older = await run_blocking_db(ledger.neighbours, telegram_id, network, int(key))
            except Exception:  # noqa: BLE001 - only the two buttons are missing then
                logger.warning("neighbours not read user=%s", telegram_id, exc_info=True)
        return await run_blocking(generate_type_a_card, data), _trade_text(data, network, newer, older)
    if kind and not kind.isdigit():
        return None
    data = await run_blocking_db(builder.build_type_b_card_data, telegram_id, network, int(kind) if kind else None)
    if data["run"] is None:
        return None
    return await run_blocking(generate_type_b_card, data), _run_text(data, network)


async def send(query, telegram_id: int, network: str, what: tuple[str, ...]) -> None:
    try:
        card = await _build(telegram_id, network, what)
    except Exception:  # noqa: BLE001 - said to the user below
        logger.warning("PnL card failed user=%s", telegram_id, exc_info=True)
        card = None
    if card is None:
        await show.send(query.message, screens.no_card(network=network))
        return
    png, text = card
    # The picture is about 1.5 MB: the default timeouts are too short for the upload.
    try:
        await query.message.reply_photo(
            photo=io.BytesIO(png), caption=text.text, parse_mode=text.parse_mode, reply_markup=text.keyboard,
            read_timeout=60, write_timeout=120, connect_timeout=30, pool_timeout=30)
    except TimedOut:  # it may have arrived all the same
        logger.warning("PnL card upload timed out user=%s", telegram_id)
