"""Bot-side stop-loss rules for manual positions.

A rule protects ONE position: it is judged on its own network's price, closes only its
own side and at most its own size, and is retired when that position is gone, when the
stop is moved, or when a different wallet is linked.
"""
import json
import logging
import math
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

from src.nadobro.utils.visual import price_text
from src.nadobro.db import execute_returning, query_all, query_one
from src.nadobro.models.database import set_bot_state

logger = logging.getLogger(__name__)


def _loc(text: str, lang: str = "en") -> str:
    from src.nadobro.i18n import localize_text
    return localize_text(text, lang)

_SL_KEY_PREFIX = "stop_loss:"
_ERROR_NOTIFY_COOLDOWN_SECONDS = 300
# A close whose reply was lost may still go through; it is only sent again after this.
_CLOSE_SETTLE_SECONDS = 25.0
# How long a position must have been gone before a rule set earlier counts as stale. One
# portfolio read that briefly missed an open position must not remove its stop.
_POSITION_GONE_SECONDS = 120
_SIZE_EPS = 1e-9
_RETRY_SECONDS = 15.0
# One scan at a time: a second one would close the same rule twice.
_scan_lock = threading.Lock()


def _now_iso() -> str:
    # AUDIT-FIX-DT-1: utcnow() is deprecated in Py 3.12+ and returns a naive
    # datetime that compares poorly with aware ones. Use aware UTC.
    return datetime.now(timezone.utc).isoformat()


def _rule_key(telegram_id: int, network: str, product: str, rule_id: str) -> str:
    return f"{_SL_KEY_PREFIX}{telegram_id}:{network}:{product}:{rule_id}"


def _should_trigger_stop_loss(side: str, mark_price: float, target_price: float) -> bool:
    side_upper = (side or "").upper()
    if side_upper == "LONG":
        return mark_price <= target_price
    if side_upper == "SHORT":
        return mark_price >= target_price
    return False


def register_stop_loss_rule(
    telegram_id: int,
    network: str,
    product: str,
    side: str,
    stop_price: float,
    size: float,
) -> dict:
    try:
        stop_price_f = float(stop_price)
    except (TypeError, ValueError):
        return {"success": False, "error": "Invalid SL price."}
    if not math.isfinite(stop_price_f) or stop_price_f <= 0:
        return {"success": False, "error": "SL price must be greater than 0."}

    rule_id = uuid.uuid4().hex[:10]
    payload = {
        "active": True,
        "rule_id": rule_id,
        "user_id": int(telegram_id),
        "network": str(network or "mainnet"),
        "product": str(product).upper(),
        "side": str(side).upper(),
        "size": float(size or 0),
        "stop_price": stop_price_f,
        "wallet_address": _linked_wallet(int(telegram_id)),
        "created_at": _now_iso(),
        "triggered_at": None,
        "last_error": None,
        "last_error_notified_at": 0.0,
    }
    key = _rule_key(payload["user_id"], payload["network"], payload["product"], rule_id)
    set_bot_state(key, payload)
    return {"success": True, "rule_id": rule_id, "stop_price": stop_price_f}


def list_active_stop_loss_rules(telegram_id: int, network: str) -> list[dict]:
    """The user's ACTIVE stop-loss rules on one network (read-only). Rules are
    keyed by their own network and keep protecting that network's position when
    the user switches the active one. Raises on a DB error."""
    rows = query_all(
        "SELECT key, value FROM bot_state WHERE key LIKE %s",
        (f"{_SL_KEY_PREFIX}{int(telegram_id)}:{network}:%",),
    )
    rules = []
    for row in rows or []:
        raw = row.get("value")
        try:
            rule = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:  # policy: degrade-ok(a corrupt rule is inert — process_stop_losses skips it too)
            continue
        if isinstance(rule, dict) and rule.get("active"):
            rules.append(rule)
    return rules


def _base_product(product) -> str:
    return str(product or "").upper().replace("-PERP", "")


def _linked_wallet(telegram_id: int) -> str:
    """The main address linked now ("" when none). RAISES when it cannot be read."""
    from src.nadobro.users.user_service import get_user

    return str(getattr(get_user(int(telegram_id)), "main_address", None) or "").lower()


def _save_if_active(key: str, rule: dict) -> bool:
    """Save a scan's copy of a rule, but only while the rule is still active: one that was
    replaced or cleared meanwhile must not come back. Returns whether it was."""
    return execute_returning(
        """UPDATE bot_state SET value = %s, updated_at = %s
           WHERE key = %s AND value::jsonb ->> 'active' = 'true' RETURNING key""",
        (json.dumps(rule), _now_iso(), key),
    ) is not None


def _retire(key: str, rule: dict, reason: str) -> bool:
    rule.update(active=False, retired_reason=reason, closing=None, last_error=None)
    return _save_if_active(key, rule)


def clear_stop_loss_rules(
    telegram_id: int, network: str, product: str, *, reason: str,
    keep_rule_id: str | None = None, created_before: str | None = None,
) -> int:
    """Retire the user's active rules for one market. ``keep_rule_id`` is the stop that
    replaces them; ``created_before`` spares one set after the close began. RAISES on a
    DB error, so the caller can say that an old stop may still be armed."""
    cleared = 0
    for rule in list_active_stop_loss_rules(telegram_id, network):
        if _base_product(rule.get("product")) != _base_product(product) or rule.get("rule_id") == keep_rule_id:
            continue
        if created_before and str(rule.get("created_at") or "") > created_before:
            continue
        key = _rule_key(int(telegram_id), str(network), str(rule.get("product")), str(rule.get("rule_id")))
        cleared += bool(_retire(key, rule, reason))
    return cleared


def _position_closed_since(rule: dict, product_id: int) -> bool:
    """Whether the position the rule was set for is known to have been closed since, so
    that what is open now is a newer one. The portfolio sync keeps when each position was
    last seen; nothing else notices a take profit, a liquidation or a close on Nado.
    Only a row of the rule's own wallet proves it, and not one that ended because another
    wallet was linked: that position stayed open. In doubt the stop stays."""
    try:
        row = query_one(
            """
            SELECT 1 FROM positions c
             WHERE c.user_id = %(u)s AND c.network = %(n)s AND c.product_id = %(p)s
               AND left(lower(c.subaccount), 42) = %(w)s
               AND c.metadata ->> 'closed_by' IS DISTINCT FROM 'wallet_switch'
               AND c.closed_at > %(t)s::timestamptz + interval '60 seconds'
               AND c.closed_at < now() - make_interval(secs => %(gone)s)
               AND NOT EXISTS (
                   SELECT 1 FROM positions o
                    WHERE o.user_id = c.user_id AND o.network = c.network AND o.product_id = c.product_id
                      AND o.id <> c.id AND o.opened_at < c.closed_at + make_interval(secs => %(gone)s)
                      AND (o.closed_at IS NULL OR o.closed_at > c.closed_at))
             LIMIT 1
            """,
            {"u": int(rule["user_id"]), "n": rule["network"], "p": int(product_id),
             "w": str(rule.get("wallet_address") or "").lower(), "t": rule.get("created_at"), "gone": _POSITION_GONE_SECONDS},
        )
    except Exception:  # noqa: BLE001 - unknown: the side and size checks still hold, so the stop goes on
        logger.warning("stop-loss: position history unreadable user=%s", rule.get("user_id"), exc_info=True)
        return False
    return row is not None


def _notice(rule: dict, text: str, **fmt) -> dict:
    return {"user_id": int(rule["user_id"]), "text": _user_loc(rule, text).format(**fmt)}


STOP_REMOVED_CLOSED = (
    "ℹ️ Your old stop-loss on {product} at ${price} ({network}) was removed: the position it was set "
    "for is no longer open. Nothing was traded. If you hold a newer position there, set a new stop for it."
)
STOP_REMOVED_WALLET = (
    "ℹ️ Your stop-loss on {product} at ${price} ({network}) was removed: it was set for a wallet that is "
    "no longer linked. Nothing was traded. Check that wallet's position on Nado."
)
STOP_GREW = (
    "The exchange's minimum order size is larger than this stop, so {closed} {product} was closed "
    "instead of {size}."
)
STOP_PARTLY_CLOSED = (
    "The stop covered {closed} {product}. {left} is still open and this stop does not protect it."
)


def _join_triggered(key: str, rule: dict, mark: float, product_id: int) -> bool:
    """Take over the user's other triggered stops on this side of the market, so that they
    close as one order: apart, each may be under the exchange's minimum (infra-05). False
    when this rule must wait: another one's close is not settled yet, and the position
    could not tell the two apart, or this rule was moved meanwhile."""
    user_id, network, side = rule["user_id"], rule["network"], str(rule["side"]).upper()
    others = [
        o for o in list_active_stop_loss_rules(user_id, network)
        if o.get("rule_id") != rule.get("rule_id") and str(o.get("side") or "").upper() == side
        and _base_product(o.get("product")) == _base_product(rule.get("product"))
        and o.get("wallet_address") == rule.get("wallet_address")
    ]
    if any(isinstance(o.get("closing"), dict) for o in others):
        return False
    for other in others:
        if not _should_trigger_stop_loss(side, mark, float(other.get("stop_price") or 0)) \
                or _position_closed_since({**other, "user_id": user_id, "network": network}, product_id):
            continue
        own, more = float(rule.get("size") or 0), float(other.get("size") or 0)
        rule["size"] = own + more if own > 0 and more > 0 else 0.0      # 0 = the whole position
        # Saved before the other one ends: a crash in between must not lose protection.
        if not _save_if_active(key, rule):
            return False
        if not _retire(_rule_key(user_id, network, str(other.get("product")), str(other.get("rule_id"))),
                       other, "joined"):
            rule["size"] = own                                           # moved or cleared meanwhile
    return True


def _process_rule(key: str, rule: dict, price_source: Callable[[str], dict], now: float) -> list[dict]:
    from src.nadobro.trading import trade_service as ts

    product, side = _base_product(rule.get("product")), str(rule.get("side") or "").upper()
    user_id, network = int(rule.get("user_id") or 0), str(rule.get("network") or "mainnet")
    target = float(rule.get("stop_price") or 0)
    if not product or side not in ("LONG", "SHORT") or not user_id or target <= 0:
        return []
    rule.update(user_id=user_id, network=network)
    if not rule.get("wallet_address"):
        # A rule from before wallets were recorded belongs to the wallet linked now.
        wallet = _linked_wallet(user_id)
        if wallet:
            rule["wallet_address"] = wallet
            _save_if_active(key, rule)

    closing = rule.get("closing") if isinstance(rule.get("closing"), dict) else None
    if closing and now - float(closing.get("since") or 0) < _CLOSE_SETTLE_SECONDS:
        return []
    # Only this network's own price: the other one says nothing about this position.
    mark = float((((price_source(network) or {}).get(product) or {}).get("mid", 0)) or 0)
    triggered = mark > 0 and _should_trigger_stop_loss(side, mark, target)
    if not (triggered or closing) or now < float(rule.get("retry_at") or 0):
        return []

    fmt = {"product": f"{product}-PERP", "price": price_text(target, exact=True), "network": network}
    if str(rule.get("wallet_address") or "") != _linked_wallet(user_id):
        return [_notice(rule, STOP_REMOVED_WALLET, **fmt)] if _retire(key, rule, "other_wallet") else []

    size = float(rule.get("size") or 0)
    if closing and size <= 0:
        size = float(closing["size"])
    closed_before = 0.0
    try:
        held = ts.open_size_on_side(user_id, product, network, side)
        if held <= _SIZE_EPS:
            # Never drop a stop on a cached picture that may miss an isolated position.
            held = ts.open_size_on_side(user_id, product, network, side, refresh=True)
        if closing:
            # The last close was not confirmed. The position tells how much of it filled.
            closed_before = min(max(0.0, float(closing["open_before"]) - held), float(closing["size"]))
            rule["closing"] = None
            size = max(0.0, size - closed_before)
            if closed_before > _SIZE_EPS and (held <= _SIZE_EPS or size <= _SIZE_EPS):
                return _finish(key, rule, fmt, mark or target, closed_before, held, closed_before)
            if closed_before > _SIZE_EPS:
                rule["size"] = size
            if not triggered:
                _save_if_active(key, rule)
                return []
        product_id = ts.get_product_id(product, network=network)
        if held <= _SIZE_EPS or _position_closed_since(rule, int(product_id or 0)):
            return [_notice(rule, STOP_REMOVED_CLOSED, **fmt)] if _retire(key, rule, "position_closed") else []
        rule["size"] = size
        if not _join_triggered(key, rule, mark, int(product_id or 0)):
            _save_if_active(key, rule)                 # what its own last close did is settled
            return []
        size = float(rule["size"])
        want = min(size, held) if size > 0 else held
        # Recorded first: a crash or a lost reply must not lead to a second close.
        rule["closing"] = {"since": now, "open_before": held, "size": want}
        if not _save_if_active(key, rule):
            return []                                  # moved or cleared meanwhile
        result = ts.close_position(
            user_id, product, size=want, network=network, side=side, cancel_open_orders=False,
            protective=True)
    except Exception as exc:  # noqa: BLE001 - unread or interrupted is not closed: kept armed, retried and reported
        # An exception out of the close itself leaves the marker: it may have been sent.
        logger.warning("stop-loss close failed user=%s %s %s: %s", user_id, network, product, exc)
        if rule.get("closing"):
            rule["closing"]["since"] = time.time()
        return _keep_and_report(key, rule, fmt, mark, str(exc), now)

    filled = float(result.get("cancelled") or 0)
    if result.get("success"):
        rule["closing"] = None
        closed = filled or want
        return _finish(
            key, rule, fmt, mark, closed_before + closed, max(0.0, held - closed), closed_before + want)
    if not result.get("outcome_unknown"):
        rule["closing"] = None
    else:
        rule["closing"] = {"since": time.time(), "open_before": held - filled, "size": want - filled}
    if filled > 0 and size > 0:
        rule["size"] = max(0.0, size - filled)
        if rule["size"] <= _SIZE_EPS:
            return _finish(key, rule, fmt, mark, closed_before + filled, max(0.0, held - filled),
                           closed_before + want)
    return _keep_and_report(key, rule, fmt, mark, str(result.get("error") or "unknown error"), now)


def _keep_and_report(key: str, rule: dict, fmt: dict, mark: float, error: str, now: float) -> list[dict]:
    """The stop could not close: it stays armed and the user hears about it, but not on
    every scan."""
    rule.update(last_error=error[:250], retry_at=now + _RETRY_SECONDS)
    due = now - float(rule.get("last_error_notified_at") or 0) >= _ERROR_NOTIFY_COOLDOWN_SECONDS
    if due:
        rule["last_error_notified_at"] = now
    if not _save_if_active(key, rule) or not due:
        return []
    return [{"user_id": rule["user_id"], "text": (
        f"{_user_loc(rule, '⚠️ Stop-loss trigger failed for')} {fmt['product']} ${price_text(mark)}.\n"
        f"{_user_loc(rule, 'Reason')}: {error}"
    )}]


def _user_loc(rule: dict, text: str) -> str:
    from src.nadobro.i18n import get_user_language

    return _loc(text, get_user_language(int(rule["user_id"])))


def _finish(key: str, rule: dict, fmt: dict, mark: float, closed: float, left: float, asked: float) -> list[dict]:
    from src.nadobro.trading import trade_service as ts

    rule["triggered_at"] = _now_iso()
    _retire(key, rule, "triggered")
    lines = [
        f"{_user_loc(rule, '🛑 Stop-loss executed for')} {fmt['product']}.",
        f"{_user_loc(rule, 'Trigger')}: ${fmt['price']} | {_user_loc(rule, 'Mark')}: ${price_text(mark)}",
    ]
    if closed > asked + _SIZE_EPS:
        lines.append(_notice(rule, STOP_GREW, closed=f"{closed:g}", size=f"{asked:g}",
                             product=fmt["product"])["text"])
    if left > _SIZE_EPS:
        lines.append(_notice(rule, STOP_PARTLY_CLOSED, closed=f"{closed:g}", left=f"{left:g}",
                             product=fmt["product"])["text"])
    else:
        from src.nadobro.i18n import get_user_language, language_context

        with language_context(get_user_language(rule["user_id"])):
            lines += ts.after_position_closed(
                rule["user_id"], fmt["product"], rule["network"], cancel_take_profit=True)
    return [{"user_id": rule["user_id"], "text": "\n".join(lines)}]


def process_stop_losses(price_source: Callable[[str], dict]) -> list[dict]:
    """Close what each crossed rule protects; returns the notices to send.

    ``price_source(network)`` returns that network's fresh prices, or nothing when there
    are none: its rules then wait. It is asked once per network that has a rule."""
    if not _scan_lock.acquire(blocking=False):
        return []
    try:
        prices: dict[str, dict] = {}

        def _prices(network: str) -> dict:
            if network not in prices:
                try:
                    # Rules store the name in capitals; the venue also lists names like kBONK.
                    prices[network] = {str(k).upper(): v for k, v in (price_source(network) or {}).items()}
                except Exception:  # noqa: BLE001 - no price for one network must not stop the other's stops
                    logger.warning("stop-loss scan: no %s prices", network, exc_info=True)
                    prices[network] = {}
                if not prices[network]:
                    logger.warning("stop-loss scan: no fresh %s prices, its stops wait", network)
            return prices[network]

        notices: list[dict] = []
        for row in query_all("SELECT key, value FROM bot_state WHERE key LIKE %s", (f"{_SL_KEY_PREFIX}%",)) or []:
            key, raw = row.get("key"), row.get("value")
            if not key or not raw or not str(key).startswith(_SL_KEY_PREFIX):
                continue
            try:
                rule = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(rule, dict) and rule.get("active"):
                    notices += _process_rule(str(key), rule, _prices, time.time())
            except Exception:  # noqa: BLE001 - one broken rule must not disarm the others
                logger.warning("stop-loss rule %s not processed", key, exc_info=True)
        return notices
    finally:
        _scan_lock.release()
