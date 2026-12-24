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
# How long the venue's fills may take to reach our tables.
_FILL_RECORD_SECONDS = 60.0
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
    only: Callable[[dict], bool] | None = None,
) -> int:
    """Retire the user's active rules for one market. ``keep_rule_id`` is the stop that
    replaces them; ``created_before`` spares one set after the close began; ``only`` picks
    the ones that are over. RAISES on a DB error, so the caller can say that an old stop
    may still be armed."""
    cleared = 0
    for rule in list_active_stop_loss_rules(telegram_id, network):
        if _base_product(rule.get("product")) != _base_product(product) or rule.get("rule_id") == keep_rule_id:
            continue
        if created_before and str(rule.get("created_at") or "") > created_before:
            continue
        if only and not only(rule):
            continue
        key = _rule_key(int(telegram_id), str(network), str(rule.get("product")), str(rule.get("rule_id")))
        cleared += bool(_retire(key, rule, reason))
    return cleared


def _position_closed_since(rule: dict, product_id: int) -> bool:
    """Whether the position the rule was set for is known to have been closed since, so
    that what is open now is a newer one. The portfolio sync keeps when each position was
    last seen; nothing else notices a take profit, a liquidation or a close on Nado.
    Only a row of the rule's own wallet proves it, and not one that ended because another
    wallet was linked: that position stayed open. In doubt the stop stays.

    While a strategy ran on the market a flat account may just be the run holding the
    opposite of the user's position (ownership-P7); there the order tags decide."""
    from src.nadobro.models.database import get_strategy_session_by_id
    from src.nadobro.trading import live_session

    try:
        row = query_one(
            """
            SELECT r.id AS run FROM positions c
              LEFT JOIN LATERAL (
                   SELECT s.id FROM strategy_sessions s
                    WHERE s.user_id = c.user_id AND s.network = c.network AND s.product_id = c.product_id
                      AND s.strategy = ANY(%(runs)s) AND s.started_at <= c.closed_at
                      -- The run lasted until the market was open again (or still runs): one
                      -- that ended on a flat market left nothing of the user's either.
                      AND (s.status = 'running' OR s.stopped_at + make_interval(secs => %(gone)s) >= (
                           SELECT min(n.opened_at) FROM positions n
                            WHERE n.user_id = c.user_id AND n.network = c.network AND n.product_id = c.product_id
                              AND n.id <> c.id AND n.opened_at >= c.closed_at))
                    ORDER BY s.started_at DESC LIMIT 1) r ON TRUE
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
             ORDER BY r.id NULLS FIRST LIMIT 1
            """,
            {"u": int(rule["user_id"]), "n": rule["network"], "p": int(product_id),
             "w": str(rule.get("wallet_address") or "").lower(), "t": rule.get("created_at"), "gone": _POSITION_GONE_SECONDS,
             "runs": list(live_session.SINGLE_PERP_STRATEGIES)},
        )
        if row and row.get("run"):
            lot = live_session.user_lot(int(rule["user_id"]), rule["network"], get_strategy_session_by_id(row["run"]))
            return lot_closed(rule, lot)
    except Exception:  # noqa: BLE001 - unknown: the side and size checks still hold, so the stop goes on
        logger.warning("stop-loss: position history unreadable user=%s", rule.get("user_id"), exc_info=True)
        return False
    return row is not None


def lot_closed(rule: dict, lot) -> bool:
    """Whether the order tags show that the user's position ended after the rule was set."""
    since = datetime.fromisoformat(str(rule["created_at"]))
    if since.tzinfo is None:                      # rules once stored a naive UTC time
        since = since.replace(tzinfo=timezone.utc)
    return lot.closed_since(str(rule.get("side") or "").upper(), since)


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
STOP_REST_WAITS = (
    "⚠️ Your stop-loss on {product} at ${price} ({network}) was reached. Closed: {closed}. Not closed yet: "
    "{left}. The stop stays armed and closes the rest as soon as it can."
)
WHY_NETTED = (
    "A strategy on this market holds the opposite side, and the exchange counts the two as one position."
)
WHY_UNSURE = (
    "A strategy trades this market too, and it is not certain which part of the open position is yours. "
    "Close your part by hand, or stop the strategy."
)
WHY_TOO_SMALL = (
    "This stop is below the exchange's minimum order, and a larger order would close part of your "
    "strategy's position. Stop the strategy, and the stop can close your part."
)


def _join_triggered(key: str, rule: dict, mark: float, gone: Callable[[dict], bool]) -> bool:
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
                or gone({**other, "user_id": user_id, "network": network}):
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

    try:
        run = _run_beside(rule, product, closing)
    except Exception as exc:  # noqa: BLE001 - a run may own part of the position: unknown is not "no run"
        logger.warning("stop-loss: running strategies unreadable user=%s", user_id, exc_info=True)
        return _keep_and_report(key, rule, fmt, mark, str(exc), now)
    if run:
        return _close_users_part(key, rule, fmt, mark, triggered, run, now)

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
        if not _join_triggered(key, rule, mark, lambda o: _position_closed_since(o, int(product_id or 0))):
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


def _run_beside(rule: dict, product: str, closing: dict | None) -> dict | None:
    """The strategy run that trades the rule's market now, or did when its last,
    unconfirmed close was sent. RAISES when unreadable."""
    from src.nadobro.models.database import get_strategy_session_by_id
    from src.nadobro.trading import live_session, trade_service as ts

    product_id = ts.get_product_id(product, network=rule["network"])
    run = live_session.run_on_market(rule["user_id"], rule["network"], product_id) if product_id is not None else None
    if run is None and closing and closing.get("run"):
        run = get_strategy_session_by_id(int(closing["run"]))
    return run


def _close_users_part(
    key: str, rule: dict, fmt: dict, mark: float, triggered: bool, run: dict, now: float,
) -> list[dict]:
    """The stop on a market a strategy trades too. The venue nets both into one position, so
    the order tags say what the user holds (ownership-P7, -P8). Only what the position also
    confirms as theirs is closed; the rest waits with the stop armed, and is retried.

    A copied or Desk position is not the user's part either: it has its own exits."""
    from src.nadobro.trading import live_session, trade_service as ts

    user_id, network, side = rule["user_id"], rule["network"], str(rule["side"]).upper()
    product_id, product = int(run["product_id"]), _base_product(rule["product"])
    closing, size, done, missing = rule.get("closing"), float(rule.get("size") or 0), 0.0, 0.0
    try:
        lot = live_session.user_lot(user_id, network, run)
        long, short = ts.open_sizes(user_id, product, network)
        own, held = lot.on(side), long if side == "LONG" else short
        proven = lot.proven(long - short, side)
        if closing:
            # The last close was not confirmed. The run moves the net too, so its recorded fill
            # tells what closed. (No ``lot``: sent before the run, which started flat.)
            sent, age = float(closing["size"]), now - float(closing.get("since") or 0)
            done = min(max(0.0, float(closing.get("lot", own + sent)) - own), sent)
            if done < sent - _SIZE_EPS and age < _FILL_RECORD_SECONDS:
                return []
            # Gone from the position but not on record: this close, or a sale of the run's that
            # is not recorded yet. It is not sent again, and counts as filled if it stays so.
            missing = min(sent - done, max(0.0, own - proven))
            gone_since = float(closing.get("gone_since") or now)
            if now - gone_since >= _FILL_RECORD_SECONDS:
                done, own, missing = done + missing, own - missing, 0.0
            cover = float(closing.get("cover") or 0) - done
            rule.update(retry_at=now + _RETRY_SECONDS, closing={
                **closing, "size": missing, "lot": own, "cover": cover, "gone_since": gone_since} if missing > _SIZE_EPS else None)
            if done > _SIZE_EPS and min(own, cover) <= _SIZE_EPS:
                return _finish(key, rule, fmt, mark or float(rule["stop_price"]), done, own, done)
            if size > 0:
                rule["size"] = size = max(0.0, size - done)
            if not triggered:
                _save_if_active(key, rule)
                return []

        def _gone(r: dict) -> bool:
            return lot_closed(r, lot) or _position_closed_since(r, product_id)

        if _gone(rule):
            return [_notice(rule, STOP_REMOVED_CLOSED, **fmt)] if _retire(key, rule, "position_closed") else []
    except Exception:  # noqa: BLE001 - whose position it is cannot be told: kept armed, retried and reported
        logger.warning("stop-loss: own part unreadable user=%s %s %s", user_id, network, product, exc_info=True)
        return _keep_and_report(key, rule, fmt, mark, _user_loc(rule, WHY_UNSURE), now)

    if min(held, proven) > _SIZE_EPS:
        if not _join_triggered(key, rule, mark, _gone):
            _save_if_active(key, rule)
            return []
        size = float(rule["size"])
    cover = round(min(size, own) if size > 0 else own, 10)
    closable = min(cover - missing, proven)
    want = round(min(closable, held), 10)
    if want <= _SIZE_EPS:
        return _wait_for_rest(key, rule, fmt, done, cover, closable > _SIZE_EPS, now)

    shared = proven < held - _SIZE_EPS                 # the rest of this side is somebody else's
    rule["closing"] = {"since": now, "open_before": held, "size": want, "lot": own, "cover": cover,
                       "run": int(run["id"])}
    if not _save_if_active(key, rule):
        return []
    try:
        result = ts.close_position(
            user_id, product, size=want, network=network, side=side, cancel_open_orders=False,
            protective=True, never_grow=shared)
    except Exception as exc:  # noqa: BLE001 - it may have been sent: the marker stays
        logger.warning("stop-loss close failed user=%s %s %s: %s", user_id, network, product, exc)
        rule["closing"]["since"] = time.time()
        return _keep_and_report(key, rule, fmt, mark, str(exc), now)

    closed = float(result.get("cancelled") or 0) or (want if result.get("success") else 0.0)
    rule["closing"] = {
        **rule["closing"], "since": time.time(), "open_before": held - closed, "size": max(0.0, want - closed),
        "lot": own - closed, "cover": cover - closed} if result.get("outcome_unknown") else None
    if size > 0:
        rule["size"] = max(0.0, size - closed)
    if cover - closed <= _SIZE_EPS or (result.get("success") and cover - want <= _SIZE_EPS):
        return _finish(key, rule, fmt, mark, done + closed, max(0.0, own - closed), done + want)
    if not result.get("success"):
        error = _user_loc(rule, WHY_TOO_SMALL) if shared and result.get("min_notional_block") else str(
            result.get("error") or "unknown error")
        return _keep_and_report(key, rule, fmt, mark, error, now)
    return _wait_for_rest(key, rule, fmt, done + closed, cover - closed, closable - want > _SIZE_EPS, now)


def _wait_for_rest(key: str, rule: dict, fmt: dict, closed: float, left: float, netted: bool, now: float) -> list[dict]:
    """Part of the user's position cannot be closed now. The stop stays armed; the user hears
    why once, and about every part that was closed."""
    why = "netted" if netted else "unsure"
    # Fills are recorded a little after they happen, so being unsure is usually over soon.
    since = rule["unsure_since"] = None if netted or closed else rule.get("unsure_since") or now
    tell = bool(closed) or (rule.get("told") != why and (netted or now - since >= _FILL_RECORD_SECONDS))
    rule.update(retry_at=now + _RETRY_SECONDS, last_error=why, **({"told": why} if tell else {}))
    if not _save_if_active(key, rule) or not tell:
        return []
    note = _notice(rule, STOP_REST_WAITS, closed=f"{closed:g}", left=f"{left:g}", **fmt)
    note["text"] += "\n" + _user_loc(rule, WHY_NETTED if netted else WHY_UNSURE)
    return [note]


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
