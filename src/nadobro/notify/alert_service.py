"""Alerts: what may be set, what is active, what has been reached, and the outbox that sends it.

Everything here blocks (database, Nado). Call it off the event loop.
"""
import functools
import itertools
import logging
import time
from dataclasses import dataclass
from typing import Iterable, Optional

from src.nadobro.config import get_product_id, get_product_name
from src.nadobro.core.async_utils import run_blocking_db
from src.nadobro.models.database import (
    AlertCondition, get_alert_by_id_and_user, get_alerts_by_user, get_all_active_alerts, insert_alert, update_alert,
    update_alert_triggered,
)
from src.nadobro.notify.alert_text import FUNDING, KINDS, PNL, PRICE, metric_of, side_of
from src.nadobro.users.user_service import get_user

logger = logging.getLogger(__name__)

MOST = 20  # active alerts of one user on one network
# Why an alert was not set (``refused`` of the answer).
PASSED, DUPLICATE, LIMIT, NO_POSITION, UNKNOWN_COIN, UNKNOWN_KIND, NOT_SAVED = (
    "passed", "duplicate", "limit", "no_position", "unknown_coin", "unknown_kind", "not_saved")


@dataclass(frozen=True)
class Now:
    """What an alert on one coin is judged on, as read a moment ago. None: not known."""

    price: Optional[float] = None
    funding: Optional[float] = None     # percent per 24 hours
    pnl: Optional[float] = None         # of every open position in the coin together
    position: Optional[bool] = None     # whether the user holds the coin

    def of(self, kind: str) -> Optional[float]:
        return {PRICE: self.price, FUNDING: self.funding, PNL: self.pnl}[metric_of(kind)]


def _coin(name) -> str:
    return str(name or "").upper().removesuffix("-PERP")


def _network_of(telegram_id: int) -> str:
    user = get_user(telegram_id)
    return user.network_mode.value if user else "mainnet"


def position_pnl(positions: Optional[Iterable[dict]], coin: str) -> tuple[Optional[bool], Optional[float]]:
    """``(held, unrealized PnL)`` of every position in ``coin`` together: a coin can be held on
    the main account and on an isolated one. ``positions`` None: not read, so both unknown."""
    if positions is None:
        return None, None
    held = [p for p in positions if _coin(p.get("product_name")) == _coin(coin)
            and float(p.get("signed_amount", p.get("amount", 1)) or 0) != 0]
    known = [float(p["unrealized_pnl"]) for p in held if p.get("unrealized_pnl") is not None]
    # One part without a figure makes the sum unknown. It is never counted as zero.
    return bool(held), (sum(known) if held and len(known) == len(held) else None)


def read_now(telegram_id: int, network: str, coin: str, what: Iterable[str] = (PRICE,)) -> Now:
    """Blocking reads from Nado. Never raises: what cannot be read stays unknown."""
    from src.nadobro.users.user_service import get_user_readonly_client

    what = set(what)
    product_id = get_product_id(coin, network=network)
    if product_id is None:
        return Now()
    try:
        own = get_user_readonly_client(telegram_id, network=network)
    except Exception:  # noqa: BLE001 - unknown, the alert is judged later by the scan
        logger.warning("alerts: no client for user=%s on %s", telegram_id, network, exc_info=True)
        return Now()
    price = funding = pnl = held = None
    try:
        market = own or _public_client(network)
        if PRICE in what:
            mid = float((market.get_market_price(int(product_id)) or {}).get("mid") or 0)
            price = mid if mid > 0 else None
        if FUNDING in what:
            rate = market.get_funding_rate(int(product_id))
            if isinstance(rate, dict) and rate.get("funding_rate") is not None:
                funding = float(rate["funding_rate"]) * 100.0   # a fraction per day; levels are in percent
    except Exception:  # noqa: BLE001
        logger.warning("alerts: %s market read failed on %s", coin, network, exc_info=True)
    if PNL in what:
        if own is None:
            held = False                # no account is connected: nothing can be held
        else:
            try:
                held, pnl = position_pnl(own.get_all_positions(), coin)
            except Exception:  # noqa: BLE001 - not read is not "no position"
                logger.warning("alerts: positions of user=%s unread on %s", telegram_id, network, exc_info=True)
    return Now(price, funding, pnl, held)


def _public_client(network: str):
    from src.nadobro.venue.nado_client import get_or_create_readonly_client

    return get_or_create_readonly_client("0x" + "0" * 40, network)


def _refused(reason: str, error: str, **more) -> dict:
    return {"success": False, "refused": reason, "error": error, **more}


def create_alert(telegram_id: int, product: str, condition: str, target_value: float, *,
                 network: Optional[str] = None, now: Optional[Now] = None) -> dict:
    """Set one alert, on ``network`` (default: the one the user is on).

    ``now``: what was read for it; left out, it is read here. Refused, with ``refused`` naming
    why: a level the market has already passed, an alert the user already has, more than
    ``MOST`` alerts, a PnL alert without a position. What is not known refuses nothing."""
    network = network or _network_of(telegram_id)
    product_id = get_product_id(product, network=network)
    if product_id is None:
        return _refused(UNKNOWN_COIN, f"Unknown product '{product}'.")
    if condition not in KINDS:
        return _refused(UNKNOWN_KIND, f"Unknown condition '{condition}'.")
    name = get_product_name(product_id, network=network)
    target = float(target_value)
    try:
        active = get_alerts_by_user(telegram_id, active_only=True, network=network)
    except Exception:  # noqa: BLE001 - the user is told, and nothing is set
        logger.exception("create_alert: alerts of user=%s unread", telegram_id)
        return _refused(NOT_SAVED, "Database error. Please try again.")
    same = next((a for a in active if int(a.get("product_id") or -1) == int(product_id)
                 and a.get("condition") == condition and _same_level(a.get("target_value"), target)), None)
    if same:
        return _refused(DUPLICATE, "You already have this alert.", alert_id=same.get("id"))
    if len(active) >= MOST:
        return _refused(LIMIT, f"You already have {MOST} alerts.")
    if now is None:
        now = read_now(telegram_id, network, product, (metric_of(condition),))
    if metric_of(condition) == PNL and now.position is False:
        return _refused(NO_POSITION, f"You have no open {_coin(name)} position.")
    current = now.of(condition)
    if current is not None and (current >= target if side_of(condition) == "above" else current <= target):
        return _refused(PASSED, f"{_coin(name)} is already {side_of(condition)} this level.", current=current)
    # An insert that fails is answered, not raised: the user typed a number and must
    # hear what became of it. (Audit 2026-05.)
    try:
        alert_id = insert_alert({
            "user_id": telegram_id,
            "product_id": product_id,
            "product_name": name,
            "condition": AlertCondition(condition).value,
            "target_value": target,
        }, network=network)
    except Exception:  # noqa: BLE001
        logger.exception("create_alert insert failed user=%s product=%s condition=%s", telegram_id, product, condition)
        return _refused(NOT_SAVED, "Database error. Please try again.")
    if not alert_id:
        return _refused(NOT_SAVED, "Failed to create alert.")
    return {
        "success": True,
        "alert_id": alert_id,
        "product": name,
        "condition": condition,
        "target": target,
        "network": network,
        "current": current,
    }


def _same_level(saved, asked: float) -> bool:
    try:
        saved = float(saved)
    except (TypeError, ValueError):
        return False
    return abs(saved - asked) <= 1e-9 * max(1.0, abs(saved), abs(asked))


def get_user_alerts(telegram_id: int, network: Optional[str] = None) -> list:
    """The active alerts on ``network`` (default: the one the user is on), newest first."""
    network = network or _network_of(telegram_id)
    alerts = get_alerts_by_user(telegram_id, active_only=True, network=network)
    rows = [
        {
            "id": a.get("id"),
            "kind": "price",
            "product": a.get("product_name"),
            "condition": a.get("condition"),
            "target": a.get("target_value"),
            "network": network,
            # A timestamp from the table, not text: slicing it raised for every saved alert.
            "created_at": str(a["created_at"])[:19] if a.get("created_at") else "",
        }
        for a in alerts
    ]
    # The NLP Vault deposit watch is kept in its own table. It is listed here as a row
    # without a number: its own button (vault:watch:off) switches it off.
    rows.extend(_vault_deposit_watch_rows(telegram_id, network))
    return rows


def _vault_deposit_watch_rows(telegram_id: int, network: str) -> list:
    try:
        from src.nadobro.models.database import get_vault_deposit_watch
        watch = get_vault_deposit_watch(telegram_id, network=network)
    except Exception:  # noqa: BLE001 - a missing/locked watch table must not break the alert list
        logger.warning("vault deposit watch lookup failed for alert listing", exc_info=True)
        return []
    if not (watch and watch.get("enabled")):
        return []
    created = watch.get("created_at") or watch.get("updated_at") or ""
    return [{
        "id": "vault-deposit",
        "kind": "vault_deposit",
        "product": "NLP Vault",
        "condition": "deposit_capacity_open",
        "target": 0,
        "network": network,
        "created_at": str(created)[:19] if created else "",
    }]


def delete_alert(telegram_id: int, alert_id: int, network: Optional[str] = None) -> dict:
    """Remove one alert of ``network`` (default: the one the user is on). The numbers of the
    two networks are counted apart: a caller that drew a button passes the network it drew."""
    network = network or _network_of(telegram_id)
    alert = get_alert_by_id_and_user(alert_id, telegram_id, network=network)
    if not alert:
        return {"success": False, "error": "Alert not found."}
    update_alert(alert_id, is_active=False, network=network)
    waiting = _outbox.get((network, alert_id))
    if waiting is not None and not waiting["sent"]:
        _outbox.pop((network, alert_id), None)      # reached, not yet told: it is not told any more
    return {"success": True, "message": f"Alert #{alert_id} deleted.", "network": network}


def get_triggered_alerts(
    prices: dict,
    funding_rates: dict = None,
    positions_by_user: dict = None,
    network: str = None,
    alerts: list | None = None,
) -> list:
    """The alerts whose level is reached. They stay active until ``deliver_notices`` has
    sent them; one that already waits there is not returned again."""
    # When `network` is provided, evaluate only alerts in that network's
    # table and use it as the source-of-truth for `update_alert_triggered`.
    # Without this scope, alerts from BOTH networks are evaluated against
    # the caller's single price feed — a testnet alert can fire on mainnet
    # prices and vice versa. (Audit 2026-05.)
    triggered = []
    active_alerts = get_all_active_alerts(network=network) if alerts is None else alerts
    for alert in active_alerts:
        if network and (alert.get("network") or network) != network:
            # Belt-and-suspenders: drop any row whose network column
            # disagrees with the requested scope.
            continue
        if (network or alert.get("network") or "mainnet", alert.get("id")) in _outbox:
            continue
        product_name = (alert.get("product_name") or "").replace("-PERP", "")
        cond = alert.get("condition")
        target = float(alert.get("target_value") or 0)
        should_trigger = False
        current_value = 0

        if cond in (AlertCondition.ABOVE.value, AlertCondition.BELOW.value):
            if product_name not in prices:
                continue
            current_value = prices[product_name].get("mid", 0)
            if current_value == 0:
                continue
            if cond == AlertCondition.ABOVE.value and current_value >= target:
                should_trigger = True
            elif cond == AlertCondition.BELOW.value and current_value <= target:
                should_trigger = True

        elif cond in (AlertCondition.FUNDING_ABOVE.value, AlertCondition.FUNDING_BELOW.value):
            if not funding_rates or product_name not in funding_rates:
                continue
            current_value = funding_rates[product_name]
            if cond == AlertCondition.FUNDING_ABOVE.value and current_value >= target:
                should_trigger = True
            elif cond == AlertCondition.FUNDING_BELOW.value and current_value <= target:
                should_trigger = True

        elif cond in (AlertCondition.PNL_ABOVE.value, AlertCondition.PNL_BELOW.value):
            if not positions_by_user:
                continue
            user_id = alert.get("user_id")
            if user_id not in positions_by_user:
                continue
            pnl = position_pnl(positions_by_user[user_id], product_name)[1]
            if pnl is None:
                continue
            current_value = pnl
            if cond == AlertCondition.PNL_ABOVE.value and current_value >= target:
                should_trigger = True
            elif cond == AlertCondition.PNL_BELOW.value and current_value <= target:
                should_trigger = True

        if should_trigger:
            # When the caller scoped by network, rows came from a single
            # network table without a `network` column — use the param as
            # source-of-truth so we update the right table.
            alert_network = network or alert.get("network") or "mainnet"
            if cond in (AlertCondition.FUNDING_ABOVE.value, AlertCondition.FUNDING_BELOW.value):
                value_type = "funding_rate"
            elif cond in (AlertCondition.PNL_ABOVE.value, AlertCondition.PNL_BELOW.value):
                value_type = "pnl"
            else:
                value_type = "price"
            triggered.append({
                "id": alert.get("id"),
                "network": alert_network,
                "user_id": alert.get("user_id"),
                "product": alert.get("product_name"),
                "condition": cond,
                "target": target,
                "value_type": value_type,
                "current_value": current_value,
                # Backwards compatibility for older callers that still read this key.
                "current_price": current_value,
            })
    return triggered


# Messages that must reach the user, kept until Telegram takes them. An alert is marked
# triggered only then, so one that fails to send is not lost (infra-12); a restart finds it
# still active. Keyed by (network, alert id), or ("notice", n) for a stop-loss notice.
_outbox: dict[tuple, dict] = {}
_notice_ids = itertools.count()
_now = time.time
_DELIVERY_PASS_SECONDS = 10.0
_MAX_ATTEMPTS = 10
_MAX_TIMEOUTS = 3            # a timed-out message may have arrived: do not repeat it for long


def queue_notice(user_id: int, text: str, *, alert: tuple[str, int] | None = None,
                 parse_mode: str | None = None, plain: str | None = None) -> None:
    """Hand over a message for ``deliver_notices``. ``alert`` = (network, alert id).

    ``parse_mode``: how Telegram reads ``text``; left out, it is sent as it is. ``plain``: the
    same words without formatting, sent when Telegram cannot read the formatted ones."""
    _outbox.setdefault(alert or ("notice", next(_notice_ids)), {
        "user_id": user_id, "text": text, "alert": alert, "sent": False, "due": 0.0, "attempts": 0, "timeouts": 0,
        "parse_mode": parse_mode, "plain": plain,
    })


async def _send_notice(send, item: dict) -> None:
    """A notice without a parse mode is sent exactly as before: ``send(chat_id=, text=)``."""
    from telegram.error import BadRequest

    if not item.get("parse_mode"):
        await send(chat_id=item["user_id"], text=item["text"])
        return
    try:
        await send(chat_id=item["user_id"], text=item["text"], parse_mode=item["parse_mode"])
    except BadRequest as exc:
        if "can't parse entities" not in str(exc).lower() or not item.get("plain"):
            raise
        logger.error("Telegram could not read a notice: %s", exc)
        await send(chat_id=item["user_id"], text=item["plain"])


async def deliver_notices(send) -> None:
    """Send what is due with ``send(chat_id=, text=)``, and ``parse_mode=`` for a notice that
    has one. Never waits out a flood limit and works for a few seconds at most: the next
    stop-loss scan runs after it."""
    from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TimedOut

    started = time.monotonic()
    for key, item in list(_outbox.items()):
        if time.monotonic() - started > _DELIVERY_PASS_SECONDS:
            return
        if item["due"] > _now() or key not in _outbox:      # removed meanwhile: its alert was deleted
            continue
        if not item["sent"]:
            try:
                await _send_notice(send, item)
                item["sent"] = True
            except RetryAfter as exc:
                wait = exc.retry_after
                item["due"] = _now() + float(wait.total_seconds() if hasattr(wait, "total_seconds") else wait) + 1.0
                continue
            except (Forbidden, BadRequest, ChatMigrated) as exc:
                logger.warning("notice to %s cannot be delivered: %s", item["user_id"], exc)
                item["sent"] = True              # it never will be: use the alert up
            except Exception as exc:  # noqa: BLE001 - temporary: tried again later, a few times
                item["attempts"] += 1
                item["timeouts"] += isinstance(exc, TimedOut)
                if item["attempts"] < _MAX_ATTEMPTS and item["timeouts"] < _MAX_TIMEOUTS:
                    item["due"] = _now() + min(300.0, 5.0 * 2 ** item["attempts"])
                    logger.warning("notice to %s not sent yet: %s", item["user_id"], exc)
                    continue
                logger.error("notice to %s given up after %s attempts: %s", item["user_id"], item["attempts"], exc)
                item["sent"] = True
        if item["alert"]:
            network, alert_id = item["alert"]
            try:
                await run_blocking_db(functools.partial(update_alert_triggered, alert_id, network=network))
            except Exception:  # noqa: BLE001 - kept, so that it is marked later and not sent twice
                logger.warning("alert %s delivered but not marked", alert_id, exc_info=True)
                continue
        _outbox.pop(key, None)
