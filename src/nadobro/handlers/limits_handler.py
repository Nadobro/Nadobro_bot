"""``/limits`` — show and set the account loss limits (``trading/loss_limits.py``)."""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Optional

from src.nadobro.core.async_utils import run_blocking
from src.nadobro.i18n import get_active_language, get_user_language, language_context, localize_text
from src.nadobro.trading import loss_limits
from src.nadobro.users.user_service import get_user

logger = logging.getLogger(__name__)

_READING_SECONDS = 10.0
_USAGE = (
    "Set a limit:\n"
    "/limits daily 50 (stop after losing $50 in a day)\n"
    "/limits daily 5% (the same, as a share of the account)\n"
    "/limits drop 10% (stop when the account is 10% below its highest value)\n"
    "/limits daily off or /limits drop off\n"
    "/limits action pause (block new trades) or /limits action close (also stop automation and close perp positions)\n"
    "/limits reset (start counting again from now)"
)


def _amount(text: str) -> Optional[tuple[float, bool]]:
    """``"$50"`` -> (50.0, False), ``"5%"`` -> (5.0, True), "off" -> (0.0, False)."""
    raw = text.strip().lower().replace(",", "")
    if raw == "off":
        return 0.0, False
    percent = raw.endswith("%")
    try:
        value = float(raw.rstrip("%").lstrip("$"))
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0 or (percent and value >= 100):
        return None
    return value, percent


def parse_change(args: list[str]) -> Optional[dict]:
    """The settings one command changes, or None when it is not a valid command."""
    if len(args) != 2:
        return None
    what, value = args[0].lower(), args[1]
    if what == "action":
        return {"action": value.lower()} if value.lower() in loss_limits.ACTIONS else None
    parsed = _amount(value)
    if parsed is None:
        return None
    number, percent = parsed
    if what == "daily":     # one daily limit at a time: $ replaces % and the reverse
        return {"daily_loss_usd": 0.0 if percent else number, "daily_loss_pct": number if percent else 0.0}
    if what == "drop" and number < 100:
        return {"max_drawdown_pct": number}
    return None


def _apply(telegram_id: int, network: str, changes: dict) -> None:
    was_on = loss_limits.get_config(telegram_id, network).enabled
    config = loss_limits.set_config(telegram_id, network, **changes)
    if config.enabled and not was_on:
        # Nothing was being measured while limits were off; an old peak or an old
        # hit must not decide what happens now.
        loss_limits.reset(telegram_id, network)


def _status_text(telegram_id: int, network: str, lang: str) -> str:
    status = loss_limits.get_status(telegram_id, network)
    config = status.config

    def t(text: str, **values) -> str:
        return localize_text(text, lang).format(**values)

    lines = [t("🛡 Loss limits on {network}", network=network)]
    if config.daily_on:
        limits = [f"${config.daily_loss_usd:,.2f}"] if config.daily_loss_usd > 0 else []
        limits += [f"{config.daily_loss_pct:g}%"] if config.daily_loss_pct > 0 else []
        lines.append(t("Daily loss: {limit}", limit=" / ".join(limits)))
        if status.daily_pnl_usd is not None:
            sign = "-" if status.daily_pnl_usd < 0 else "+"
            lines.append(t("Today so far: {pnl}", pnl=f"{sign}${abs(status.daily_pnl_usd):,.2f}"))
    else:
        lines.append(t("Daily loss: off"))
    if config.drawdown_on:
        lines.append(t("Total drop: {limit}%", limit=f"{config.max_drawdown_pct:g}"))
        if status.drawdown_pct is not None:
            lines.append(t("Now below the highest value by: {drop}%", drop=f"{status.drawdown_pct:.1f}"))
    else:
        lines.append(t("Total drop: off"))
    lines.append(
        t("When hit: stop automation and close perp positions") if config.action == loss_limits.ACTION_CLOSE
        else t("When hit: block new trades, keep positions open")
    )
    if status.reason and status.record is None:
        lines.append(t("Reading your account value. New trades start once it is in, usually within a minute."))
    elif status.reason:
        lines.append("🛑 " + t(loss_limits.MESSAGES[status.reason]))
    return "\n".join(lines) + "\n\n" + localize_text(_USAGE, lang)


async def _first_reading(telegram_id: int, network: str) -> None:
    """Measure right away: until a reading exists new orders are held."""
    from src.nadobro.strategy.loss_limit_guard import check_account

    try:
        await asyncio.wait_for(check_account(telegram_id, network), timeout=_READING_SECONDS)
    except Exception:  # noqa: BLE001 - the scheduled check takes it within seconds
        logger.warning("loss limits: first reading failed user=%s", telegram_id, exc_info=True)


async def cmd_limits(update, context) -> None:
    telegram_id = update.effective_user.id
    args = list(getattr(context, "args", None) or [])
    user = await run_blocking(get_user, telegram_id)
    network = user.network_mode.value if user else "mainnet"
    with language_context(get_user_language(telegram_id)):
        lang = get_active_language()
        if args:
            changes = parse_change(args)
            if len(args) == 1 and args[0].lower() == "reset":
                await run_blocking(loss_limits.reset, telegram_id, network)
                await _first_reading(telegram_id, network)
            elif changes is not None:
                await run_blocking(_apply, telegram_id, network, changes)
                await _first_reading(telegram_id, network)
            else:
                await update.message.reply_text(localize_text(_USAGE, lang))
                return
        await update.message.reply_text(await run_blocking(_status_text, telegram_id, network, lang))
