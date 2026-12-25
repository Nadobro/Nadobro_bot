"""Account loss limits: a daily loss limit and a total-drop (drawdown) limit.

What they measure
-----------------
Both judge the WHOLE account on one network, not one strategy. The figure is the
venue's own account value (``portfolio_value``: every balance and open position,
cross and isolated), minus money the owner moved in or out since tracking began.
What is left is the trading result, and it already contains realized and
unrealized profit, fees and funding for every strategy, copy, Desk plan and manual
trade on the account — so nothing has to be attributed, and several strategies
sharing an account share one limit.

* **Daily loss** — the drop since 00:00 UTC. Ends at the next 00:00 UTC.
* **Total drop** — the drop from the account's highest value since tracking began,
  as a percentage of it. Stays until the owner resets it.

What a hit does
---------------
No new or larger position, anywhere in the bot. Orders that reduce or close a
position always pass. With ``action="close"`` the bot also stops its automation
and closes what is open (``strategy/loss_limit_guard.py``).

Money moved in or out changes neither figure: the daily result subtracts it, and the
highest value is rescaled with it, so a withdrawal leaves the percentage below the
peak where trading put it.

Two readings, not one
---------------------
A withdrawal leaves the account value a moment before the archive lists it, and in
that moment it looks exactly like a loss. So the first bad reading only pauses new
orders; the limit is recorded as hit once the loss is still there
``CONFIRM_SECONDS`` later. A new high has to hold for ``SETTLE_SECONDS``, or a
deposit would raise the peak and later read as a drop, and a movement listed that
soon after tracking or a day began restarts that baseline.

Everything is persisted in ``bot_state``, so a restart or redeploy neither forgets
a hit limit nor restarts the day. Limits are OFF until an amount is set.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Optional

from src.nadobro.engine.types import RiskState
from src.nadobro.models.database import get_bot_state, set_bot_state
from src.nadobro.utils.env import env_float, env_str

logger = logging.getLogger(__name__)

ACTION_PAUSE = "pause"     # no new exposure; open positions keep their exits
ACTION_CLOSE = "close"     # also stop automation and close what is open
ACTIONS = (ACTION_PAUSE, ACTION_CLOSE)

DAILY = "daily_pnl_floor"          # same names as the engine's gate reasons
DRAWDOWN = "max_drawdown"
UNREADABLE = "loss_limits_unreadable"

CONFIRM_SECONDS = 40.0
# How long a deposit or withdrawal may take to be listed after it moved the value.
SETTLE_SECONDS = 120.0
# Figures older than this cannot vouch for the account: no new orders until a
# fresh reading arrives. Exits are unaffected.
STALE_SECONDS = 180.0
# A gap longer than this between two readings is an outage, not a normal poll.
_CONTIGUOUS_SECONDS = 900.0

# observe / mark_closed / reset each read, change and write the same row.
_record_lock = threading.Lock()

CONFIG_PREFIX = "loss_limits_cfg:"
RECORD_PREFIX = "loss_limits:"


@dataclass(frozen=True)
class LossLimitConfig:
    daily_loss_usd: float = 0.0        # 0 = off
    daily_loss_pct: float = 0.0        # % of the account value at 00:00 UTC
    max_drawdown_pct: float = 0.0      # % below the highest account value
    action: str = ACTION_PAUSE

    @property
    def daily_on(self) -> bool:
        return self.daily_loss_usd > 0 or self.daily_loss_pct > 0

    @property
    def drawdown_on(self) -> bool:
        return self.max_drawdown_pct > 0

    @property
    def enabled(self) -> bool:
        return self.daily_on or self.drawdown_on


@dataclass(frozen=True)
class LossLimitStatus:
    config: LossLimitConfig
    record: Optional[dict]
    reason: Optional[str]              # why new exposure is blocked, or None
    daily_pnl_usd: Optional[float] = None
    drawdown_pct: Optional[float] = None
    daily_limit_usd: Optional[float] = None


# -- configuration -----------------------------------------------------------
def _key(prefix: str, telegram_id: int, network: str) -> str:
    return f"{prefix}{int(telegram_id)}:{network}"


def _amount(value: Any, *, percent: bool = False) -> float:
    """A usable limit, else 0 (off). Percentages stop at 100."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number) or number <= 0:
        return 0.0
    return min(number, 100.0) if percent else number


def _config_from(row: Optional[dict]) -> LossLimitConfig:
    """The user's own values, each falling back to the deployment default. A saved
    0 is a choice ("off"), not a gap."""
    row = row if isinstance(row, dict) else {}

    def pick(key: str, env: str) -> Any:
        return row[key] if row.get(key) is not None else env_float(env, 0.0)

    action = str(row.get("action") or env_str("NADO_LOSS_LIMIT_ACTION", ACTION_PAUSE)).lower()
    return LossLimitConfig(
        daily_loss_usd=_amount(pick("daily_loss_usd", "NADO_DAILY_LOSS_LIMIT_USD")),
        daily_loss_pct=_amount(pick("daily_loss_pct", "NADO_DAILY_LOSS_LIMIT_PCT"), percent=True),
        max_drawdown_pct=_amount(pick("max_drawdown_pct", "NADO_MAX_DRAWDOWN_PCT"), percent=True),
        action=action if action in ACTIONS else ACTION_PAUSE,
    )


def default_config() -> LossLimitConfig:
    return _config_from(None)


# Whether limits were on at the last successful read — what decides when the
# settings store itself cannot be read.
_last_enabled: dict[tuple[int, str], bool] = {}


def get_config(telegram_id: int, network: str) -> LossLimitConfig:
    config = _config_from(get_bot_state(_key(CONFIG_PREFIX, telegram_id, network)))
    _last_enabled[(int(telegram_id), network)] = config.enabled
    return config


def set_config(telegram_id: int, network: str, **changes: Any) -> LossLimitConfig:
    """Save the given fields; the others keep their value."""
    unknown = set(changes) - {"daily_loss_usd", "daily_loss_pct", "max_drawdown_pct", "action"}
    if unknown:
        raise ValueError(f"unknown loss-limit setting(s): {sorted(unknown)}")
    key = _key(CONFIG_PREFIX, telegram_id, network)
    row = get_bot_state(key)
    row = dict(row) if isinstance(row, dict) else {}
    row.update(changes)
    set_bot_state(key, row)
    return _config_from(row)


# -- the arithmetic (pure) ---------------------------------------------------
def _utc_day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def daily_pnl(record: dict) -> float:
    """Trading result since 00:00 UTC, deposits and withdrawals excluded."""
    return float(record["adj"]) - float(record["day_start_adj"])


def drawdown_pct(record: dict) -> float:
    """How far the account is below its peak, in percent. ``peak`` is rescaled
    whenever money moves (see ``advance``), so only trading changes this."""
    peak, value = float(record["peak"]), float(record["value"])
    return max(0.0, (peak - value) / peak * 100.0) if peak > 0 else 0.0


def daily_limit_usd(record: Optional[dict], config: LossLimitConfig) -> Optional[float]:
    """The daily limit in dollars; with both a $ and a % set, the smaller one."""
    limits = [config.daily_loss_usd] if config.daily_loss_usd > 0 else []
    if config.daily_loss_pct > 0 and record:
        base = float(record["day_start_value"])
        if base > 0:
            limits.append(base * config.daily_loss_pct / 100.0)
    return min(limits) if limits else None


def _breaches(record: dict, config: LossLimitConfig) -> list[str]:
    out = []
    limit = daily_limit_usd(record, config)
    if config.daily_on and limit is not None and daily_pnl(record) <= -limit:
        out.append(DAILY)
    if config.drawdown_on and drawdown_pct(record) >= config.max_drawdown_pct:
        out.append(DRAWDOWN)
    return out


def advance(
    record: Optional[dict], config: LossLimitConfig, *,
    equity: float, flows: Iterable[dict], now: float,
) -> tuple[dict, list[str]]:
    """Fold one account reading into ``record``. Returns the new record and the
    limits that became HIT with this reading.

    ``flows`` is ``nado_archive.query_collateral_flows`` output; rows already
    counted are recognised by their index."""
    rows = sorted(flows, key=lambda f: f["idx"])
    value, day = float(equity), _utc_day(now)

    def start(flow_idx: int, started: float) -> dict:
        # Earlier deposits are part of the starting value.
        return {
            "flow_idx": flow_idx, "flows": 0.0, "value": value, "adj": value, "ts": now,
            "started": started, "day": day, "day_ts": 0.0, "day_start_adj": value,
            "day_start_value": value, "peak": value, "high": None, "pending": {}, "hits": {},
            "close_due": [],
        }

    if not record:
        return start(rows[-1]["idx"] if rows else -1, now), []

    fresh = [f for f in rows if f["idx"] > record["flow_idx"]]
    if fresh and now - float(record["started"]) <= SETTLE_SECONDS:
        # The money had moved before tracking began and is only being listed now,
        # so it is already inside the starting value.
        return start(fresh[-1]["idx"], float(record["started"])), []

    rec = {
        **record, "pending": dict(record["pending"]), "hits": dict(record["hits"]),
        "close_due": list(record["close_due"]) if config.action == ACTION_CLOSE else [],
    }
    previous, previous_value, gap = float(rec["adj"]), float(rec["value"]), now - float(rec["ts"])
    if fresh:
        moved = sum(float(f["usd"]) for f in fresh)
        rec["flows"], rec["flow_idx"] = float(rec["flows"]) + moved, fresh[-1]["idx"]
        before = value - moved
        rec["peak"] = float(rec["peak"]) * max(value, 0.0) / before if before > 0 else max(value, 0.0)
        rec["high"] = None
    adj = value - float(rec["flows"])
    rec["value"], rec["adj"], rec["ts"] = value, adj, now

    if rec["day"] != day:
        # The day starts from the last reading before midnight. After an outage that
        # reading is old, and using it charges the unseen hours to today: the safe
        # direction for a loss limit.
        rec["day"], rec["day_start_adj"], rec["day_start_value"] = day, previous, previous_value
        rec["day_ts"] = now if gap <= _CONTIGUOUS_SECONDS else 0.0
        rec["hits"].pop(DAILY, None)
        rec["pending"].pop(DAILY, None)
    elif fresh and now - float(rec["day_ts"]) <= SETTLE_SECONDS:
        # Moved around midnight, listed only now: the day's start had it wrong.
        rec["day_start_adj"], rec["day_start_value"] = adj, value

    if value > float(rec["peak"]):
        high = rec["high"] or {"since": now, "low": value}
        high = {**high, "low": min(float(high["low"]), value)}
        if now - float(high["since"]) >= SETTLE_SECONDS:
            rec["peak"], high = high["low"], None
        rec["high"] = high
    else:
        rec["high"] = None

    breached = _breaches(rec, config)
    new_hits = []
    for name in (DAILY, DRAWDOWN):
        if name in rec["hits"] or name not in breached:
            rec["pending"].pop(name, None)
            continue
        since = rec["pending"].setdefault(name, now)
        if now - since >= CONFIRM_SECONDS:
            rec["pending"].pop(name)
            rec["hits"][name] = {
                "ts": now, "action": config.action,
                "daily_pnl_usd": round(daily_pnl(rec), 2),
                "drawdown_pct": round(drawdown_pct(rec), 2),
                "limit": (
                    round(daily_limit_usd(rec, config) or 0.0, 2) if name == DAILY
                    else config.max_drawdown_pct
                ),
            }
            new_hits.append(name)
            if config.action == ACTION_CLOSE:
                rec["close_due"].append(name)
    return rec, new_hits


def block_reason(record: Optional[dict], config: LossLimitConfig, now: float) -> Optional[str]:
    """Why a new or larger position must not be opened right now (None = it may)."""
    if not config.enabled:
        return None
    hits = (record or {}).get("hits") or {}
    if config.drawdown_on and DRAWDOWN in hits:
        return DRAWDOWN
    if config.daily_on and DAILY in hits and record and record["day"] == _utc_day(now):
        return DAILY
    if not record or now - float(record["ts"]) > STALE_SECONDS:
        return UNREADABLE
    if config.action == ACTION_CLOSE and record["close_due"]:
        return str(record["close_due"][0])      # still closing: a new day must not reopen
    # Not recorded as hit yet, but the last reading is past the limit.
    return next(iter(_breaches(record, config)), None) if record["day"] == _utc_day(now) else None


# -- persisted state ---------------------------------------------------------
def get_status(telegram_id: int, network: str, *, now: Optional[float] = None) -> LossLimitStatus:
    """Settings, latest figures and the verdict. Two small DB reads at most."""
    now = time.time() if now is None else now
    config = get_config(telegram_id, network)
    if not config.enabled:
        return LossLimitStatus(config, None, None)
    record = get_bot_state(_key(RECORD_PREFIX, telegram_id, network))
    record = record if isinstance(record, dict) and record else None
    reason = block_reason(record, config, now)
    if record is None:
        return LossLimitStatus(config, None, reason)
    return LossLimitStatus(
        config, record, reason,
        daily_pnl_usd=daily_pnl(record) if record["day"] == _utc_day(now) else 0.0,
        drawdown_pct=drawdown_pct(record),
        daily_limit_usd=daily_limit_usd(record, config),
    )


def observe(
    telegram_id: int, network: str, *, equity: float, flows: Iterable[dict],
    now: Optional[float] = None,
) -> tuple[Optional[dict], list[str]]:
    """Record one account reading. Returns ``(record, limits newly hit)``."""
    now = time.time() if now is None else now
    if not math.isfinite(float(equity)):
        raise ValueError("account value is not a number")
    config = get_config(telegram_id, network)
    if not config.enabled:
        return None, []
    key = _key(RECORD_PREFIX, telegram_id, network)
    with _record_lock:
        record = get_bot_state(key)
        record = record if isinstance(record, dict) and record else None
        record, hits = advance(record, config, equity=float(equity), flows=flows, now=now)
        set_bot_state(key, record)
    return record, hits


def mark_closed(telegram_id: int, network: str) -> None:
    """Everything is closed; do not repeat it."""
    key = _key(RECORD_PREFIX, telegram_id, network)
    with _record_lock:
        record = get_bot_state(key)
        if isinstance(record, dict) and record.get("close_due"):
            record["close_due"] = []
            set_bot_state(key, record)


def reset(telegram_id: int, network: str) -> None:
    """Forget hits, peak and day start: tracking begins again at the next reading."""
    with _record_lock:
        set_bot_state(_key(RECORD_PREFIX, telegram_id, network), {})


# -- what the rest of the bot asks -------------------------------------------
MESSAGES = {
    DAILY: "Daily loss limit reached. New trades are blocked until 00:00 UTC. You can still close positions.",
    DRAWDOWN: (
        "Total drop limit reached. New trades are blocked until you reset it with /limits reset. "
        "You can still close positions."
    ),
    UNREADABLE: (
        "Your loss limits are on, but the account value can't be read right now, so new trades are "
        "blocked. You can still close positions. Try again in a minute."
    ),
}


def blocked_reason(telegram_id: int, network: str) -> Optional[str]:
    """Gate reason that forbids new exposure on this account now, or None.

    If the database cannot be read, an account known to have limits is treated as
    blocked — "could not check the limit" is not "there is no limit" — and one
    never seen with limits is left alone."""
    try:
        return get_status(telegram_id, network).reason
    except Exception:  # noqa: BLE001 - decided from the last known setting; exits never ask
        known_on = _last_enabled.get((int(telegram_id), network), default_config().enabled)
        logger.warning(
            "loss limits could not be read user=%s network=%s — new exposure %s",
            telegram_id, network, "blocked" if known_on else "allowed (no limits known)",
            exc_info=True,
        )
        return UNREADABLE if known_on else None


def opening_block(telegram_id: int, network: str) -> Optional[str]:
    """User-facing reason a new or larger position may not be opened, else None."""
    reason = blocked_reason(telegram_id, network)
    return MESSAGES[reason] if reason else None


def risk_state(telegram_id: int, network: str) -> tuple[Optional[Decimal], Optional[Decimal], RiskState]:
    """``(daily floor, max drawdown fraction, state)`` for the engine's risk gate."""
    try:
        status = get_status(telegram_id, network)
    except Exception:  # noqa: BLE001 - blocked_reason logs and decides
        reason = blocked_reason(telegram_id, network)
        return None, None, RiskState(
            is_blocked=reason is not None, block_reason=reason, daily_anchor_utc=_utc_day(time.time()),
        )
    state = RiskState(
        daily_pnl_quote=Decimal(str(round(status.daily_pnl_usd or 0.0, 6))),
        drawdown_pct=Decimal(str(round((status.drawdown_pct or 0.0) / 100.0, 8))),
        is_blocked=status.reason is not None,
        block_reason=status.reason,
        daily_anchor_utc=_utc_day(time.time()),
    )
    floor = None if status.daily_limit_usd is None else -Decimal(str(round(status.daily_limit_usd, 6)))
    drawdown = (
        Decimal(str(status.config.max_drawdown_pct)) / Decimal(100) if status.config.drawdown_on else None
    )
    return floor, drawdown, state
