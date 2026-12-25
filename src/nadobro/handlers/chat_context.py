"""What the chat is told about the trader it is talking to.

Built from the same summary Home shows (``handlers/account.py``): the user's own records
and what is already in memory. It never waits for Nado, and a part that was not read is
written as "not known right now", never as zero.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from src.nadobro.core.async_utils import run_blocking_db
from src.nadobro.handlers import account as accounts

logger = logging.getLogger(__name__)

UNKNOWN = "not known right now"
_MAX_ALERTS = 12


def _usd(value: Optional[float], signed: bool = False) -> str:
    if value is None:
        return UNKNOWN
    if signed:
        return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"
    return f"${value:,.2f}"


def _span(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    minutes = int(seconds // 60)
    return f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"


def _bot_lines(run) -> list[str]:
    line = [f"Bot: {run.bot} {run.setup}".rstrip(), f"state: {run.state}"]
    if run.seconds is not None:
        line.append(f"in this state for {_span(run.seconds)}")
    line.append(f"result after fees: {_usd(run.result, signed=True)}")
    if run.stop_loss is not None:
        line.append("no stop loss" if not run.stop_loss else f"stops at a loss of ${abs(run.stop_loss):,.2f}")
    if run.take_profit:
        line.append(f"takes profit at +${run.take_profit:,.2f}")
    if run.time_limit:
        line.append(f"time limit {_span(run.time_limit)}")
    if run.size is not None:
        held = "holds nothing" if not run.size else (
            f"holds {abs(run.size):g} {'long' if run.size > 0 else 'short'}"
            + (f" (${run.value:,.2f})" if run.value is not None else ""))
        line.append(held)
    if run.orders is not None:
        line.append(f"{run.orders} open orders")
    if run.volume is not None:
        line.append(f"volume {_usd(run.volume)}")
    if run.fees is not None:
        line.append(f"fees paid {_usd(run.fees)}")
    return ["; ".join(line)]


def describe(account, price_alerts: Optional[list], now: Optional[float] = None) -> str:
    """The ACCOUNT block of a chat prompt. Pure: the same summary always reads the same."""
    now = now or time.time()
    facts = account.facts
    lines = ["Network: " + ("Testnet (practice money)" if facts.network == "testnet" else "real money")]
    if not facts.connected:
        lines.append("Wallet: not connected to Nadobro yet, so there is nothing to trade with.")
    if account.account_at is not None:
        lines.append(f"Balance and positions were read {int(max(0, now - account.account_at))}s ago.")
    lines.append(f"Account value: {_usd(account.balance)}")

    if account.positions is None:
        lines.append(f"Their own positions: {UNKNOWN}")
    elif not account.positions:
        lines.append("Their own positions: none")
    else:
        for position in account.positions:
            size = account.sizes.get(position.coin)
            stop = {True: "has a stop loss", False: "NO stop loss", None: "stop loss not checked"}[position.has_stop]
            lines.append(
                f"Position: {position.coin} {'long' if position.long else 'short'}"
                + (f" {abs(size):g}" if size else "")
                + f", unrealized before fees {_usd(position.result, signed=True)}, {stop}")

    if account.bot is None:
        lines.append("Bot: none running")
    else:
        lines.extend(_bot_lines(account.bot))

    for copy in account.copies:
        stop = "no stop loss" if not copy.stop_loss else f"stops at a loss of ${abs(copy.stop_loss):,.2f}"
        lines.append(f"Copying trader {copy.trader}: result {_usd(copy.result, signed=True)}, {stop}")
    if account.copy_on_other_network:
        lines.append("They also have a copy on the other network.")

    for item in account.alerts:
        about = " ".join(part for part in (item.bot, item.coin) if part)
        lines.append(f"Needs their attention: {item.kind}" + (f" ({about})" if about else ""))

    if price_alerts is None:
        lines.append(f"Price alerts: {UNKNOWN}")
    elif not price_alerts:
        lines.append("Price alerts: none")
    else:
        shown = [f"{a.get('product')} {str(a.get('condition')).replace('_', ' ')} {a.get('target')}"
                 for a in price_alerts[:_MAX_ALERTS]]
        more = len(price_alerts) - len(shown)
        lines.append("Price alerts: " + "; ".join(shown) + (f"; and {more} more" if more > 0 else ""))
    return "\n".join(lines)


async def account_for_chat(telegram_id: int) -> str:
    """The ACCOUNT block for this user, or "" when nothing about them could be read."""
    try:
        account = await accounts.load(telegram_id)
    except Exception:  # policy: degrade-ok(the chat answers without the account and says so)
        logger.warning("chat: the account of user %s could not be read", telegram_id, exc_info=True)
        return ""
    try:
        from src.nadobro.notify.alert_service import get_user_alerts

        price_alerts = await run_blocking_db(get_user_alerts, telegram_id)
    except Exception:  # policy: degrade-ok(the alerts line reads "not known right now")
        logger.warning("chat: the alerts of user %s could not be read", telegram_id, exc_info=True)
        price_alerts = None
    try:
        return describe(account, price_alerts)
    except Exception:  # policy: degrade-ok(the chat answers without the account and says so)
        logger.warning("chat: the account of user %s could not be described", telegram_id, exc_info=True)
        return ""
