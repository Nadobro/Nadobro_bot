import enum
import json
import logging
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional, TypeAlias

from psycopg2 import sql as pgsql
from src.nadobro.db import query_one, query_all, execute, execute_returning, query_count, run_transaction

logger = logging.getLogger(__name__)

# JSON-compatible values for bot_state (serialized with json.dumps unless value is str).
JsonSerializable: TypeAlias = (
    str | int | float | bool | None | list["JsonSerializable"] | dict[str, "JsonSerializable"]
)


class NetworkMode(enum.Enum):
    TESTNET = "testnet"
    MAINNET = "mainnet"


class OrderSide(enum.Enum):
    LONG = "long"
    SHORT = "short"


class OrderTypeEnum(enum.Enum):
    MARKET = "market"
    LIMIT = "limit"
    TAKE_PROFIT = "take_profit"
    STOP_LOSS = "stop_loss"


class TradeStatus(enum.Enum):
    PENDING = "pending"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    FAILED = "failed"
    CLOSED = "closed"


class AlertCondition(enum.Enum):
    ABOVE = "above"
    BELOW = "below"
    FUNDING_ABOVE = "funding_above"
    FUNDING_BELOW = "funding_below"
    PNL_ABOVE = "pnl_above"
    PNL_BELOW = "pnl_below"


_VALID_NETWORKS = frozenset({"testnet", "mainnet"})


def _trades_table(network: str) -> str:
    if network not in _VALID_NETWORKS:
        raise ValueError(f"Invalid network: {network}")
    return f"trades_{network}"


def _alerts_table(network: str) -> str:
    if network not in _VALID_NETWORKS:
        raise ValueError(f"Invalid network: {network}")
    return f"alerts_{network}"


def _linked_wallet_only(col: str, user_id: int) -> str:
    """SQL condition: the row belongs to the wallet the user has linked now.

    A user can unlink one wallet and link another; their totals and history are
    the linked wallet's. ``col`` holds a subaccount hex or an owner address, so
    only the owner part (0x + 40) is compared: isolated children share it. Rows
    without a recorded wallet stay visible, and so does everything while no
    wallet is linked."""
    return (
        f"(COALESCE({col}, '') = '' OR left(lower({col}), 42) = COALESCE("
        f"(SELECT NULLIF(lower(main_address), '') FROM users WHERE telegram_id = {int(user_id)}), "
        f"left(lower({col}), 42)))"
    )


def init_db():
    from src.nadobro.db import init_db as _init
    _init()


def get_bot_state(key: str) -> Optional[dict]:
    row = query_one("SELECT value FROM bot_state WHERE key = %s", (key,))
    if not row:
        return None
    raw = row.get("value")
    if not raw:
        return None
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None


def set_bot_state(key: str, value: JsonSerializable):
    payload = json.dumps(value) if not isinstance(value, str) else value
    now = datetime.now(timezone.utc).isoformat()
    execute(
        """INSERT INTO bot_state (key, value, updated_at) VALUES (%s, %s, %s)
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at""",
        (key, payload, now),
    )


def get_bot_state_raw(key: str) -> Optional[str]:
    row = query_one("SELECT value FROM bot_state WHERE key = %s", (key,))
    if not row:
        return None
    return row.get("value")


_TRADE_INSERT_ALLOWED_COLS = frozenset({
    "user_id", "product_id", "product_name", "order_type", "side",
    "size", "price", "leverage", "status", "order_digest", "pnl",
    "fees", "error_message", "created_at", "filled_at",
    "close_price", "closed_at",
    "fill_price", "fill_size", "fill_fee", "builder_fee", "slippage_bps",
    "source", "strategy_session_id", "open_trade_id", "realized_pnl", "is_taker",
    "funding_paid", "via_nadobro",
})


def insert_trade(data: dict, network: str = "mainnet") -> Optional[int]:
    filtered = {k: v for k, v in data.items() if k != "network"}
    disallowed = set(filtered.keys()) - _TRADE_INSERT_ALLOWED_COLS
    if disallowed:
        raise ValueError(f"insert_trade: disallowed column(s): {disallowed}")
    table = _trades_table(network)
    cols = list(filtered.keys())
    vals = [filtered[c] for c in cols]
    query = pgsql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
        pgsql.Identifier(table),
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(cols)),
    )
    row = execute_returning(query, vals)
    return row["id"] if row else None


_TRADE_UPDATE_ALLOWED_COLS = frozenset({
    "status", "order_digest", "price", "filled_at", "error_message",
    "pnl", "fees", "close_price", "closed_at",
    "fill_price", "fill_size", "fill_fee", "builder_fee", "slippage_bps",
    "source", "strategy_session_id", "open_trade_id", "realized_pnl", "is_taker",
    "funding_paid", "via_nadobro",
})


def update_trade(trade_id: int, data: dict, network: str = "mainnet"):
    disallowed = set(data.keys()) - _TRADE_UPDATE_ALLOWED_COLS
    if disallowed:
        raise ValueError(f"update_trade: disallowed column(s): {disallowed}")
    table = _trades_table(network)
    set_clause = pgsql.SQL(", ").join(
        pgsql.SQL("{} = %s").format(pgsql.Identifier(k)) for k in data.keys()
    )
    query = pgsql.SQL("UPDATE {} SET {} WHERE id = %s").format(
        pgsql.Identifier(table), set_clause
    )
    vals = list(data.values()) + [trade_id]
    execute(query, vals)


def get_last_trade_for_rate_limit(telegram_id: int, network: str = "mainnet") -> Optional[dict]:
    table = _trades_table(network)
    return query_one(
        f"SELECT created_at FROM {table} WHERE user_id = %s AND status = 'filled' ORDER BY created_at DESC LIMIT 1",
        (telegram_id,),
    )


def find_open_trade(
    telegram_id: int,
    product_id: int,
    network: str = "mainnet",
    side: str | None = None,
    ) -> Optional[dict]:
    """Most recent open (not-yet-closed) row a MANUAL close should pair with.

    Session-tagged fills are excluded: this matcher used to take the most
    recent row regardless of source, so a manual close could grab a live
    strategy session's fill, mark it closed, and stamp the venue's close
    price/PnL onto it — corrupting that session's realized PnL and win/loss
    counts (observed on prod 2026-07-09: four manual closes each stamped a
    different session's fill). ``side`` narrows to the position side being
    closed (a close ORDER's side is the opposite of the position's).
    """
    table = _trades_table(network)
    conds = [
        "user_id = %s",
        "product_id = %s",
        "status IN ('filled', 'partially_filled')",
        "COALESCE(open_trade_id, 0) = 0",
        "order_type NOT ILIKE '%%close%%'",
        "strategy_session_id IS NULL",
    ]
    params: list = [telegram_id, product_id]
    if side:
        conds.append("side = %s")
        params.append(str(side))
    where_sql = "\n          AND ".join(conds)
    return query_one(
        f"""
        SELECT *
        FROM {table}
        WHERE {where_sql}
        ORDER BY COALESCE(filled_at, created_at) DESC
        LIMIT 1
        """,
        tuple(params),
    )


def get_trades_by_user(
    telegram_id: int,
    limit: int | None = 50,
    network: str = "mainnet",
    strategy_session_id: int | None = None,
    since_created_at=None,
    since_filled_at=None,
) -> list:
    table = _trades_table(network)
    where = ["user_id = %s"]
    params: list = [telegram_id]
    if strategy_session_id is not None:
        where.append("strategy_session_id = %s")
        params.append(int(strategy_session_id))
    if since_created_at is not None:
        where.append("created_at >= %s")
        params.append(since_created_at)
    # Window on the actual FILL time (not sync/record time) so surfaces that pair
    # this with the fill-time-bucketed realized PnL replay describe the SAME 24h
    # set (Night HOWL). ``created_at`` for venue-only fills is the sync time.
    if since_filled_at is not None:
        where.append("COALESCE(filled_at, created_at) >= %s")
        params.append(since_filled_at)
    where_sql = " AND ".join(where)
    if limit is None or int(limit) <= 0:
        return query_all(
            f"SELECT * FROM {table} WHERE {where_sql} ORDER BY created_at DESC",
            tuple(params),
        )
    params.append(int(limit))
    return query_all(
        f"SELECT * FROM {table} WHERE {where_sql} ORDER BY created_at DESC LIMIT %s",
        tuple(params),
    )


def get_trade_by_id(trade_id: int, network: str = "mainnet") -> Optional[dict]:
    table = _trades_table(network)
    return query_one(f"SELECT * FROM {table} WHERE id = %s LIMIT 1", (trade_id,))


_ALERT_INSERT_ALLOWED_COLS = frozenset({
    "user_id", "product_id", "product_name", "condition",
    "target_value", "is_active", "created_at",
})


def insert_alert(data: dict, network: str = "mainnet") -> Optional[int]:
    filtered = {k: v for k, v in data.items() if k != "network"}
    disallowed = set(filtered.keys()) - _ALERT_INSERT_ALLOWED_COLS
    if disallowed:
        raise ValueError(f"insert_alert: disallowed column(s): {disallowed}")
    table = _alerts_table(network)
    cols = list(filtered.keys())
    vals = [filtered[c] for c in cols]
    query = pgsql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
        pgsql.Identifier(table),
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(cols)),
    )
    row = execute_returning(query, vals)
    return row["id"] if row else None


def get_alerts_by_user(telegram_id: int, active_only: bool = True, network: str = "mainnet") -> list:
    table = _alerts_table(network)
    if active_only:
        return query_all(
            f"SELECT * FROM {table} WHERE user_id = %s AND is_active = true ORDER BY created_at DESC",
            (telegram_id,),
        )
    return query_all(
        f"SELECT * FROM {table} WHERE user_id = %s ORDER BY created_at DESC",
        (telegram_id,),
    )


def update_alert(alert_id: int, is_active: bool, network: str = "mainnet"):
    table = _alerts_table(network)
    execute(
        f"UPDATE {table} SET is_active = %s WHERE id = %s",
        (is_active, alert_id),
    )


def get_alert_by_id_and_user(alert_id: int, telegram_id: int, network: str = "mainnet") -> Optional[dict]:
    table = _alerts_table(network)
    return query_one(
        f"SELECT * FROM {table} WHERE id = %s AND user_id = %s",
        (alert_id, telegram_id),
    )


def get_all_active_alerts(network: str = None) -> list:
    if network:
        table = _alerts_table(network)
        return query_all(f"SELECT * FROM {table} WHERE is_active = true")
    testnet_alerts = query_all("SELECT *, 'testnet' AS network FROM alerts_testnet WHERE is_active = true")
    mainnet_alerts = query_all("SELECT *, 'mainnet' AS network FROM alerts_mainnet WHERE is_active = true")
    return testnet_alerts + mainnet_alerts


def update_alert_triggered(alert_id: int, network: str = "mainnet"):
    table = _alerts_table(network)
    execute(
        f"UPDATE {table} SET is_active = false, triggered_at = %s WHERE id = %s",
        (datetime.now(timezone.utc).isoformat(), alert_id),
    )


def insert_admin_log(data: dict):
    execute(
        "INSERT INTO admin_logs (admin_id, action, details) VALUES (%s, %s, %s)",
        (data.get("admin_id"), data.get("action"), data.get("details")),
    )


def get_trades_count(network: str = None) -> int:
    if network:
        return query_count(f"SELECT COUNT(*) FROM {_trades_table(network)}")
    t = query_count("SELECT COUNT(*) FROM trades_testnet")
    m = query_count("SELECT COUNT(*) FROM trades_mainnet")
    return t + m


def get_trades_count_filled(network: str = None) -> int:
    if network:
        return query_count(f"SELECT COUNT(*) FROM {_trades_table(network)} WHERE status = 'filled'")
    t = query_count("SELECT COUNT(*) FROM trades_testnet WHERE status = 'filled'")
    m = query_count("SELECT COUNT(*) FROM trades_mainnet WHERE status = 'filled'")
    return t + m


def get_trades_count_failed(network: str = None) -> int:
    if network:
        return query_count(f"SELECT COUNT(*) FROM {_trades_table(network)} WHERE status = 'failed'")
    t = query_count("SELECT COUNT(*) FROM trades_testnet WHERE status = 'failed'")
    m = query_count("SELECT COUNT(*) FROM trades_mainnet WHERE status = 'failed'")
    return t + m


def get_total_volume_filled(network: str = None) -> float:
    if network:
        table = _trades_table(network)
        row = query_one(f"SELECT COALESCE(SUM(size * price), 0) AS total FROM {table} WHERE status = 'filled'")
        return float(row["total"]) if row else 0.0
    t = query_one("SELECT COALESCE(SUM(size * price), 0) AS total FROM trades_testnet WHERE status = 'filled'")
    m = query_one("SELECT COALESCE(SUM(size * price), 0) AS total FROM trades_mainnet WHERE status = 'filled'")
    return float(t["total"] if t else 0) + float(m["total"] if m else 0)


def get_recent_trades(limit: int = 20, network: str = None) -> list:
    if network:
        table = _trades_table(network)
        return query_all(
            f"SELECT *, '{network}' AS network FROM {table} ORDER BY created_at DESC LIMIT %s",
            (limit,),
        )
    t = query_all(
        "SELECT *, 'testnet' AS network FROM trades_testnet ORDER BY created_at DESC LIMIT %s",
        (limit,),
    )
    m = query_all(
        "SELECT *, 'mainnet' AS network FROM trades_mainnet ORDER BY created_at DESC LIMIT %s",
        (limit,),
    )
    combined = t + m
    combined.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return combined[:limit]


def get_recent_admin_logs(limit: int = 20) -> list:
    return query_all(
        "SELECT * FROM admin_logs ORDER BY created_at DESC LIMIT %s",
        (limit,),
    )


def upsert_copy_trader(
    wallet_address: str,
    label: str = "",
    is_curated: bool = False,
    owner_user_id: Optional[int] = None,
) -> Optional[int]:
    """Insert/update a copy trader entry.

    Privacy contract:
      * Curated entries (is_curated=True) MUST have owner_user_id=None and
        are visible to everyone.
      * Personal entries MUST have owner_user_id set; they are visible only
        to that telegram user. Two different users may add the same wallet
        and each gets their own private row.
    """
    wallet = wallet_address.strip()
    if is_curated:
        owner_user_id = None
        row = execute_returning(
            """INSERT INTO copy_traders
                   (wallet_address, label, is_curated, active, owner_user_id)
               VALUES (%s, %s, true, true, NULL)
               ON CONFLICT (wallet_address) WHERE owner_user_id IS NULL
               DO UPDATE
                   SET label = EXCLUDED.label,
                       is_curated = true,
                       active = true
               RETURNING id""",
            (wallet, label),
        )
    else:
        if owner_user_id is None:
            return None
        row = execute_returning(
            """INSERT INTO copy_traders
                   (wallet_address, label, is_curated, active, owner_user_id)
               VALUES (%s, %s, false, true, %s)
               ON CONFLICT (owner_user_id, wallet_address) WHERE owner_user_id IS NOT NULL
               DO UPDATE
                   SET label = EXCLUDED.label,
                       is_curated = false,
                       active = true
               RETURNING id""",
            (wallet, label, int(owner_user_id)),
        )
    return row["id"] if row else None


def get_copy_trader(trader_id: int) -> Optional[dict]:
    return query_one("SELECT * FROM copy_traders WHERE id = %s", (trader_id,))


def get_copy_trader_by_wallet(
    wallet: str,
    owner_user_id: Optional[int] = None,
) -> Optional[dict]:
    if owner_user_id is None:
        return query_one(
            "SELECT * FROM copy_traders WHERE wallet_address = %s AND owner_user_id IS NULL",
            (wallet.strip(),),
        )
    return query_one(
        """SELECT * FROM copy_traders
           WHERE wallet_address = %s
             AND (owner_user_id IS NULL OR owner_user_id = %s)""",
        (wallet.strip(), int(owner_user_id)),
    )


def get_active_copy_traders(user_id: Optional[int] = None) -> list:
    """Return active copy traders visible to `user_id`.

    A NULL `user_id` returns only curated (public) entries (used by
    background pollers that don't have a specific viewer context but still
    must respect privacy). A bot user always sees curated + their own
    personal entries — never any other user's custom wallets.
    """
    if user_id is None:
        return query_all(
            """SELECT * FROM copy_traders
               WHERE active = true AND owner_user_id IS NULL
               ORDER BY id"""
        )
    return query_all(
        """SELECT * FROM copy_traders
           WHERE active = true
             AND (owner_user_id IS NULL OR owner_user_id = %s)
           ORDER BY (owner_user_id IS NULL) DESC, id""",
        (int(user_id),),
    )


def get_curated_copy_traders() -> list:
    return query_all(
        """SELECT * FROM copy_traders
           WHERE active = true AND is_curated = true AND owner_user_id IS NULL
           ORDER BY id"""
    )


def update_copy_trader_stats(
    trader_id: int,
    *,
    total_pnl_usd: float = 0.0,
    total_volume_usd: float = 0.0,
    nado_points: float = 0.0,
    win_rate: Optional[float] = None,
    leader_roi: Optional[float] = None,
    leader_active_days: Optional[int] = None,
    leader_period_days: Optional[int] = None,
    leader_last_activity_at: Optional[object] = None,
    leader_closed_trades: Optional[int] = None,
    leader_max_drawdown_pct: Optional[float] = None,
) -> None:
    """Stamp leaderboard performance stats onto a copy_traders row.

    Fills the stat columns (added with idx_copy_traders_leaderboard) that had
    no writer until the NadoExplorer discovery flow. Display-only data —
    sizing/mirroring never read these.
    """
    execute(
        """UPDATE copy_traders
           SET total_pnl_usd = %s, total_volume_usd = %s, nado_points = %s,
               win_rate = %s, leader_roi = %s, leader_active_days = %s,
               leader_period_days = %s, leader_last_activity_at = %s,
               leader_closed_trades = %s, leader_max_drawdown_pct = %s,
               last_updated_at = NOW()
           WHERE id = %s""",
        (
            float(total_pnl_usd),
            float(total_volume_usd),
            float(nado_points),
            None if win_rate is None else float(win_rate),
            None if leader_roi is None else float(leader_roi),
            None if leader_active_days is None else int(leader_active_days),
            None if leader_period_days is None else int(leader_period_days),
            leader_last_activity_at,
            None if leader_closed_trades is None else int(leader_closed_trades),
            None if leader_max_drawdown_pct is None else float(leader_max_drawdown_pct),
            int(trader_id),
        ),
    )


def deactivate_copy_trader(trader_id: int):
    execute("UPDATE copy_traders SET active = false WHERE id = %s", (trader_id,))


def clear_saved_copy_trader_selections(user_id: int) -> tuple[int, int]:
    """Hide only safe-to-clear personal trader selections for one user.

    A selection is intentionally distinct from an active copy mirror. The
    statement is ownership-scoped and protects every network plus any tracked
    open position, so a stale/crafted callback cannot deactivate a row whose
    exposure is still being monitored. Rows are soft-deactivated rather than
    deleted because mirrors, snapshots, and trade history reference them.
    """
    def _clear(cur):
        # Lock selection rows before checking mirrors. ``create_copy_mirror_v2``
        # takes the same lock, so Clear cannot deactivate a trader between a
        # start's validation and its mirror insert.
        cur.execute(
            """SELECT t.id FROM copy_traders t
               WHERE t.owner_user_id = %s
                 AND t.is_curated = false
                 AND t.active = true
               FOR UPDATE""",
            (int(user_id),),
        )
        owned = cur.fetchall() or []
        cleared = 0
        protected = 0
        for selection in owned:
            trader_id = int(selection["id"])
            cur.execute(
                """SELECT (
                       EXISTS (
                         SELECT 1 FROM copy_mirrors m
                         WHERE m.trader_id = %s AND m.active = true
                       )
                       OR EXISTS (
                         SELECT 1
                         FROM copy_positions p
                         JOIN copy_mirrors m ON m.id = p.mirror_id
                         WHERE m.trader_id = %s AND p.status = 'open'
                       )
                     ) AS protected""",
                (trader_id, trader_id),
            )
            state = cur.fetchone() or {}
            if state.get("protected"):
                protected += 1
                continue
            cur.execute(
                "UPDATE copy_traders SET active = false WHERE id = %s AND active = true",
                (trader_id,),
            )
            cleared += max(0, int(cur.rowcount or 0))
        return cleared, protected

    return run_transaction(_clear)


def create_copy_mirror(user_id: int, trader_id: int, budget_usd: float = 100.0,
                        risk_factor: float = 1.0, max_leverage: float = 10.0) -> Optional[int]:
    row = execute_returning(
        """INSERT INTO copy_mirrors (user_id, trader_id, budget_usd, risk_factor, max_leverage, active)
           VALUES (%s, %s, %s, %s, %s, true)
           ON CONFLICT (user_id, trader_id) DO UPDATE
               SET budget_usd = EXCLUDED.budget_usd,
                   risk_factor = EXCLUDED.risk_factor,
                   max_leverage = EXCLUDED.max_leverage,
                   active = true,
                   stopped_at = NULL
           RETURNING id""",
        (user_id, trader_id, budget_usd, risk_factor, max_leverage),
    )
    return row["id"] if row else None


def get_copy_mirror(mirror_id: int) -> Optional[dict]:
    return query_one("SELECT * FROM copy_mirrors WHERE id = %s", (mirror_id,))


def get_user_active_mirrors(user_id: int) -> list:
    return query_all(
        """SELECT m.*, t.wallet_address, t.label
           FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
           WHERE m.user_id = %s AND m.active = true
           ORDER BY m.created_at""",
        (user_id,),
    )


def get_mirrors_for_trader(trader_id: int) -> list:
    return query_all(
        """SELECT m.* FROM copy_mirrors m
           WHERE m.trader_id = %s
             AND (
               m.active = true
               OR EXISTS (
                 SELECT 1 FROM copy_positions p
                 WHERE p.mirror_id = m.id AND p.status = 'open'
               )
             )""",
        (trader_id,),
    )


def get_all_active_mirrors() -> list:
    return query_all(
        """SELECT m.*, t.wallet_address, t.label
           FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
           WHERE m.active = true AND t.active = true"""
    )


def stop_copy_mirror(mirror_id: int):
    execute(
        "UPDATE copy_mirrors SET active = false, stop_requested = false, stopped_at = %s WHERE id = %s",
        (datetime.now(timezone.utc).isoformat(), mirror_id),
    )


def request_copy_mirror_stop(mirror_id: int):
    """Keep a mirror monitored while its requested flatten is retried.

    A paused mirror is normally excluded from the poller. Clearing that flag,
    and reactivating a legacy inactive mirror with tracked exposure, is safe
    because ``stop_requested`` makes the sync path flatten-only; it cannot
    resume copying new leader positions.
    """
    execute(
        """UPDATE copy_mirrors
           SET active = true, stop_requested = true, paused = false, stopped_at = NULL
           WHERE id = %s""",
        (int(mirror_id),),
    )


def pause_copy_mirror(mirror_id: int):
    execute(
        "UPDATE copy_mirrors SET paused = true WHERE id = %s AND active = true AND NOT stop_requested",
        (mirror_id,),
    )


def pause_copy_mirrors(mirror_ids: list[int]) -> list[int]:
    """Pause these mirrors in one statement and return the ones that are paused now. Safe
    to repeat after a lost connection."""
    def _pause(cur):
        cur.execute(
            """UPDATE copy_mirrors SET paused = true
               WHERE id = ANY(%s) AND active = true AND NOT stop_requested
               RETURNING id""",
            ([int(i) for i in mirror_ids],),
        )
        return [int(r["id"]) for r in cur.fetchall()]

    return run_transaction(_pause)


def resume_copy_mirror(mirror_id: int):
    execute(
        "UPDATE copy_mirrors SET paused = false WHERE id = %s AND active = true",
        (mirror_id,),
    )


def update_mirror_last_synced(mirror_id: int, fill_tid: int):
    execute(
        "UPDATE copy_mirrors SET last_synced_fill_tid = %s WHERE id = %s",
        (fill_tid, mirror_id),
    )


def count_user_active_mirrors(user_id: int) -> int:
    return query_count(
        "SELECT COUNT(*) FROM copy_mirrors WHERE user_id = %s AND active = true",
        (user_id,),
    )


def insert_copy_trade(data: dict) -> Optional[int]:
    cols = [
        "user_id", "mirror_id", "hl_fill_tid", "hl_coin",
        "nado_product_id", "side", "hl_size", "hl_price",
        "nado_size", "nado_price", "nado_trade_id", "status",
        "error_message", "created_at", "filled_at",
    ]
    filtered = {k: v for k, v in data.items() if k in cols and v is not None}
    if "created_at" not in filtered:
        filtered["created_at"] = datetime.now(timezone.utc).isoformat()
    col_names = list(filtered.keys())
    vals = [filtered[c] for c in col_names]
    placeholders = ", ".join(["%s"] * len(col_names))
    col_str = ", ".join(col_names)
    row = execute_returning(
        f"INSERT INTO copy_trades ({col_str}) VALUES ({placeholders}) RETURNING id",
        vals,
    )
    return row["id"] if row else None


def get_copy_trades_by_user(user_id: int, limit: int = 50) -> list:
    return query_all(
        "SELECT * FROM copy_trades WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
        (user_id, limit),
    )


def get_copy_trades_by_mirror(mirror_id: int, limit: int = 50) -> list:
    return query_all(
        "SELECT * FROM copy_trades WHERE mirror_id = %s ORDER BY created_at DESC LIMIT %s",
        (mirror_id, limit),
    )


def copy_trade_exists(hl_fill_tid: int, user_id: int, mirror_id: int) -> bool:
    return query_count(
        "SELECT COUNT(*) FROM copy_trades WHERE hl_fill_tid = %s AND user_id = %s AND mirror_id = %s",
        (hl_fill_tid, user_id, mirror_id),
    ) > 0


def get_active_trader_wallets() -> list[str]:
    rows = query_all(
        """SELECT DISTINCT t.wallet_address
           FROM copy_traders t JOIN copy_mirrors m ON t.id = m.trader_id
           WHERE t.active = true AND m.active = true"""
    )
    return [r["wallet_address"] for r in rows]


class UserRow:
    def __init__(self, data: dict):
        self._data = data or {}
        tid = self._data.get("telegram_id")
        self.telegram_id = int(tid) if tid is not None else None
        self.telegram_username = self._data.get("telegram_username")
        self.main_address = self._data.get("main_address")
        self.linked_signer_address = self._data.get("linked_signer_address")
        self.encrypted_linked_signer_pk = self._data.get("encrypted_linked_signer_pk")
        self.salt = self._data.get("salt")
        self.language = self._data.get("language") or "en"
        self.strategy_settings = self._data.get("strategy_settings") or {}
        nm = self._data.get("network_mode") or "mainnet"
        self.network_mode = NetworkMode.MAINNET if nm == "mainnet" else NetworkMode.TESTNET
        self.created_at = self._data.get("created_at")
        self.last_active = self._data.get("last_active")
        self.last_trade_at = self._data.get("last_trade_at")
        self.total_trades = int(self._data.get("total_trades") or 0)
        self.total_volume_usd = float(self._data.get("total_volume_usd") or 0)
        self.mainnet_volume_usd = float(self._data.get("mainnet_volume_usd") or 0)
        self.testnet_volume_usd = float(self._data.get("testnet_volume_usd") or 0)
        self.private_access_granted = bool(self._data.get("private_access_granted"))
        self.private_access_code_id = self._data.get("private_access_code_id")
        self.private_access_granted_at = self._data.get("private_access_granted_at")
        self.private_access_granted_by = self._data.get("private_access_granted_by")


# --- New copy trading ORM functions (Nado-native v2) ---

def create_copy_mirror_v2(user_id: int, trader_id: int, network: str,
                          margin_per_trade: float = 50.0, max_leverage: float = 10.0,
                          cumulative_stop_loss_pct: float = 50.0,
                          cumulative_take_profit_pct: float = 100.0,
                          total_allocated_usd: float = 500.0,
                          follower_address: Optional[str] = None) -> Optional[int]:
    # UNIQUE(user_id, trader_id, network) routes every restart through this
    # upsert, so the DO UPDATE must reset the WHOLE accounting spine — a
    # restart that kept the previous run's cumulative_fees_usd started the
    # new run at net = -fees and could trip the stop-loss rail with zero
    # trades. strategy_session_id is cleared too: start_copy assigns a fresh
    # session right after, and a failure there must degrade to "no session",
    # never to tagging new fills onto the old stopped session.
    def _create(cur):
        # Serialize against Clear on this selection. The active predicate is
        # deliberately read under the lock rather than trusting start_copy's
        # earlier display/permission read.
        cur.execute(
            "SELECT id FROM copy_traders WHERE id = %s AND active = true FOR UPDATE",
            (int(trader_id),),
        )
        if not cur.fetchone():
            return None

        # A failed stop — including the pre-upgrade inactive orphan shape —
        # owns this mirror until it has flattened. A restart must never reset
        # accounting and resume new opens over a tracked copy position.
        cur.execute(
            """SELECT id, active, stop_requested FROM copy_mirrors
               WHERE user_id = %s AND trader_id = %s AND network = %s
                 AND (
                   active = true
                   OR stop_requested = true
                   OR EXISTS (
                     SELECT 1 FROM copy_positions p
                     WHERE p.mirror_id = copy_mirrors.id AND p.status = 'open'
                   )
                 )
               FOR UPDATE""",
            (int(user_id), int(trader_id), network),
        )
        pending = cur.fetchone()
        if pending and pending.get("active") and not pending.get("stop_requested"):
            # A healthy copy, running or paused. Stopping it is the user's decision, and
            # the upsert below would reset its accounting under the open positions.
            return None
        if pending:
            # Rehydrate a legacy inactive orphan into the same flatten-only
            # retry path as a current failed stop. This query is under the
            # trader lock, so Clear cannot hide the selection meanwhile.
            cur.execute(
                """UPDATE copy_mirrors
                   SET active = true, stop_requested = true, paused = false, stopped_at = NULL
                   WHERE id = %s""",
                (int(pending["id"]),),
            )
            return None

        cur.execute(
            """INSERT INTO copy_mirrors
               (user_id, trader_id, network, margin_per_trade, max_leverage,
                cumulative_stop_loss_pct, cumulative_take_profit_pct, total_allocated_usd,
                follower_address, active)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, true)
               ON CONFLICT (user_id, trader_id, network) DO UPDATE
                   SET margin_per_trade = EXCLUDED.margin_per_trade,
                       max_leverage = EXCLUDED.max_leverage,
                       cumulative_stop_loss_pct = EXCLUDED.cumulative_stop_loss_pct,
                       cumulative_take_profit_pct = EXCLUDED.cumulative_take_profit_pct,
                       total_allocated_usd = EXCLUDED.total_allocated_usd,
                       follower_address = EXCLUDED.follower_address,
                       active = true,
                       paused = false,
                       auto_stopped_reason = NULL,
                       cumulative_pnl = 0.0,
                       cumulative_fees_usd = 0.0,
                       cumulative_volume_usd = 0.0,
                       last_unrealized_pnl_usd = 0.0,
                       last_rail_checked_at = NULL,
                       strategy_session_id = NULL,
                       stop_requested = false,
                       created_at = now(),
                       stopped_at = NULL
               RETURNING id""",
            (user_id, trader_id, network, margin_per_trade, max_leverage,
             cumulative_stop_loss_pct, cumulative_take_profit_pct, total_allocated_usd,
             follower_address),
        )
        row = cur.fetchone()
        return row["id"] if row else None

    return run_transaction(_create)


def get_user_active_mirrors_v2(user_id: int, network: str = None) -> list:
    if network:
        return query_all(
            """SELECT m.*, t.wallet_address, t.label
               FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
               WHERE m.user_id = %s AND m.active = true AND m.network = %s
               ORDER BY m.created_at""",
            (user_id, network),
        )
    return query_all(
        """SELECT m.*, t.wallet_address, t.label
           FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
           WHERE m.user_id = %s AND m.active = true
           ORDER BY m.created_at""",
        (user_id,),
    )


def get_all_active_mirrors_v2(network: str = None) -> list:
    # A stop_requested mirror is flatten-only and MUST stay pollable even when
    # its trader was deactivated (remove_trader): a failed stop-race unwind
    # re-arms stop_requested on a mirror whose trader is now inactive, and the
    # old `t.active = true` filter hid it forever with the position still open.
    # Copying mirrors still require an active trader (no new opens off a
    # removed trader).
    if network:
        return query_all(
            """SELECT m.*, t.wallet_address, t.label
               FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
               WHERE m.active = true AND (NOT m.paused OR m.stop_requested = true)
                 AND (t.active = true OR m.stop_requested = true) AND m.network = %s""",
            (network,),
        )
    return query_all(
        """SELECT m.*, t.wallet_address, t.label
           FROM copy_mirrors m JOIN copy_traders t ON m.trader_id = t.id
           WHERE m.active = true AND (NOT m.paused OR m.stop_requested = true)
             AND (t.active = true OR m.stop_requested = true)"""
    )


def update_mirror_cumulative_pnl(mirror_id: int, pnl_delta: float):
    execute(
        "UPDATE copy_mirrors SET cumulative_pnl = cumulative_pnl + %s WHERE id = %s",
        (pnl_delta, mirror_id),
    )


def auto_stop_mirror(mirror_id: int, reason: str):
    execute(
        "UPDATE copy_mirrors SET active = false, paused = false, stop_requested = false, auto_stopped_reason = %s, stopped_at = %s WHERE id = %s",
        (reason, datetime.now(timezone.utc).isoformat(), mirror_id),
    )


def insert_copy_position(data: dict) -> Optional[int]:
    cols = [
        "mirror_id", "user_id", "product_id", "product_name", "side",
        "entry_price", "size", "leverage", "tp_price", "sl_price",
        "tp_order_digest", "sl_order_digest", "leader_entry_price",
        "leader_size", "status", "opened_at",
    ]
    filtered = {k: v for k, v in data.items() if k in cols and v is not None}
    if "opened_at" not in filtered:
        filtered["opened_at"] = datetime.now(timezone.utc).isoformat()
    if "status" not in filtered:
        filtered["status"] = "open"
    col_names = list(filtered.keys())
    vals = [filtered[c] for c in col_names]
    placeholders = ", ".join(["%s"] * len(col_names))
    col_str = ", ".join(col_names)
    row = execute_returning(
        f"INSERT INTO copy_positions ({col_str}) VALUES ({placeholders}) RETURNING id",
        vals,
    )
    return row["id"] if row else None


def get_open_copy_positions(mirror_id: int) -> list:
    return query_all(
        "SELECT * FROM copy_positions WHERE mirror_id = %s AND status = 'open' ORDER BY opened_at",
        (mirror_id,),
    )


def get_closed_copy_position(position_id: int) -> Optional[dict]:
    """A single CLOSED copy position by id (Type A PnL card source)."""
    return query_one(
        "SELECT * FROM copy_positions WHERE id = %s AND status = 'closed'",
        (int(position_id),),
    )


def get_closed_copy_positions(user_id: int, network: str, limit: int = 100) -> list:
    """Closed copy positions for a user on a network, newest close first.

    Display-only source for the History tab (Type A copy cards). Joins
    copy_mirrors for the network scope; these rows are NEVER fed into the
    manual round-trip PnL/volume aggregation — copy stays tracked solely in
    copy accounting, so History shows them without double-counting.
    """
    return query_all(
        """SELECT p.* FROM copy_positions p
           JOIN copy_mirrors m ON p.mirror_id = m.id
           WHERE p.user_id = %s AND p.status = 'closed' AND m.network = %s
           ORDER BY p.closed_at DESC NULLS LAST, p.id DESC
           LIMIT %s""",
        (int(user_id), network, int(limit)),
    )


def get_manual_closed_round_trips(user_id: int, network: str, limit: int = 200) -> list:
    """Closed MANUAL (non-strategy, non-copy) round-trips for the History tab,
    sourced from the venue-synced ``positions`` table — the authoritative record
    of what positions actually existed, with correct leverage.

    Why not FIFO-reconstruct from ``trades_<network>`` fills: the venue's match
    feed only syncs the newest ~200 fills, so old CLOSE fills age out. A FIFO over
    that holey stream never returns to flat and pairs new fills against stale lots,
    fabricating phantom round-trips (wrong entry/leverage/PnL, multi-day holds) —
    the "history is wrong" report (2026-08-29). The positions table has no such
    drift and carries the true leverage (the fills record it as 0/1).

    We show ONLY positions whose exit + realized PnL are REAL (``close_realized_pnl``
    populated — by the sync-time recording or the one-time fill-FIFO backfill), never
    fabricated: a closed position whose close fills aged out before we could settle
    it is omitted rather than shown with a guessed exit.
    """
    return query_all(
        f"""SELECT id, product_id, pair, side, size, avg_entry_price, close_price,
                   close_realized_pnl, leverage, isolated, opened_at, closed_at, metadata
            FROM positions
            WHERE user_id = %s AND network = %s AND status = 'closed'
              AND strategy_session_id IS NULL AND strategy_id IS NULL
              AND close_realized_pnl IS NOT NULL AND close_price IS NOT NULL
            ORDER BY closed_at DESC NULLS LAST, id DESC
            LIMIT %s""",
        (int(user_id), network, int(limit)),
    )


def settle_closed_manual_positions(user_id: int, network: str) -> None:
    """Populate close_price / close_realized_pnl (+ fees/funding in metadata) for
    the user's CLOSED manual positions that aren't settled yet, deriving the exit
    from the venue-synced closing fills (FIFO-capped at the position size).

    Called from the position sync right after fills are written, so a just-closed
    position is settled while its close fills are still fresh in the match feed
    (they age out of the venue's ~200-fill window later). The SAME query is the
    one-time backfill for pre-fix rows.

    Only COMPLETE matches (>= 98% of the size found on the closing side within the
    position's [opened_at, next-same-product-open) window) are settled — a position
    whose close fills already aged out stays NULL and is simply omitted from History
    rather than shown with a guessed exit.
    """
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    execute(
        f"""
        WITH pos AS (
          SELECT id, product_id, isolated, subaccount, side, size AS psize, avg_entry_price, opened_at,
                 LEAD(opened_at) OVER (PARTITION BY product_id, isolated ORDER BY opened_at) AS next_open
          FROM positions
          WHERE user_id = %s AND network = %s AND status = 'closed'
            AND strategy_session_id IS NULL AND strategy_id IS NULL
            AND size > 0 AND close_realized_pnl IS NULL
        ),
        cand AS (
          SELECT p.id AS pos_id, p.psize, p.side, p.avg_entry_price,
                 COALESCE(t.fill_size, t.size, 0) AS fsz,
                 COALESCE(NULLIF(t.fill_price, 0), t.price, 0) AS fpx,
                 COALESCE(t.fill_fee, t.fees, 0) + COALESCE(t.builder_fee, 0) AS ffee,
                 COALESCE(t.funding_paid, 0) AS ffund,
                 SUM(COALESCE(t.fill_size, t.size, 0)) OVER (
                   PARTITION BY p.id ORDER BY COALESCE(t.filled_at, t.created_at), t.id) AS cum
          FROM pos p
          JOIN {table} t ON t.user_id = %s AND t.product_id = p.product_id
            AND t.strategy_session_id IS NULL AND COALESCE(t.source, 'manual') = 'manual'
            AND t.submission_idx IS NOT NULL
            AND t.status IN ('filled', 'closed', 'partially_filled')
            AND (p.subaccount IS NULL OR t.subaccount IS NULL
                 OR left(lower(p.subaccount), 42) = left(lower(t.subaccount), 42))
            AND (CASE WHEN p.side = 'long' THEN lower(t.side) IN ('short', 'sell')
                      ELSE lower(t.side) IN ('long', 'buy') END)
            AND COALESCE(t.filled_at, t.created_at) > p.opened_at
            AND COALESCE(t.filled_at, t.created_at) < COALESCE(p.next_open, now())
        ),
        capped AS (
          SELECT pos_id, psize, side, avg_entry_price, fpx,
                 LEAST(fsz, GREATEST(psize - (cum - fsz), 0)) AS used, fsz, ffee, ffund
          FROM cand WHERE (cum - fsz) < psize
        ),
        agg AS (
          SELECT pos_id, MAX(psize) AS psize, MAX(side) AS side, MAX(avg_entry_price) AS entry,
                 SUM(used) AS matched,
                 SUM(used * fpx) / NULLIF(SUM(used), 0) AS close_px,
                 SUM(ffee * (used / NULLIF(fsz, 0))) AS fees,
                 SUM(ffund * (used / NULLIF(fsz, 0))) AS funding
          FROM capped GROUP BY pos_id
        )
        UPDATE positions p SET
          close_price = a.close_px,
          close_realized_pnl = CASE WHEN a.side = 'long' THEN (a.close_px - a.entry)
                                    ELSE (a.entry - a.close_px) END * a.psize,
          metadata = COALESCE(p.metadata, '{{}}'::jsonb) || jsonb_build_object(
             'close_fees', ROUND(a.fees::numeric, 6),
             'close_funding', ROUND(a.funding::numeric, 6),
             'close_source', 'fills_fifo')
        FROM agg a
        WHERE p.id = a.pos_id AND a.matched >= a.psize * 0.98
        """,
        (int(user_id), network, int(user_id)),
    )


def get_manual_closed_round_trip(user_id: int, network: str, position_id: int) -> Optional[dict]:
    """One settled manual round-trip (positions row) for the Share PnL card.

    Scoped to the user + a real exit/PnL so a stale/foreign id can never mint a
    card; mirrors :func:`get_manual_closed_round_trips`.
    """
    return query_one(
        """SELECT id, product_id, pair, side, size, avg_entry_price, close_price,
                  close_realized_pnl, leverage, isolated, opened_at, closed_at, metadata
           FROM positions
           WHERE id = %s AND user_id = %s AND network = %s AND status = 'closed'
             AND strategy_session_id IS NULL AND strategy_id IS NULL
             AND close_realized_pnl IS NOT NULL AND close_price IS NOT NULL""",
        (int(position_id), int(user_id), network),
    )


def get_open_copy_position_for_product(mirror_id: int, product_id: int) -> Optional[dict]:
    return query_one(
        "SELECT * FROM copy_positions WHERE mirror_id = %s AND product_id = %s AND status = 'open' ORDER BY opened_at DESC LIMIT 1",
        (mirror_id, product_id),
    )


def update_mirror_accounting(
    mirror_id: int,
    *,
    pnl_delta: float = 0.0,
    fees_delta: float = 0.0,
    volume_delta: float = 0.0,
) -> None:
    """Additive accounting update for a copy mirror.

    ``pnl_delta`` is DERIVED gross realized PnL (price pairing — the venue's
    per-fill realized_pnl is always 0 and must never be trusted); fees and
    volume accumulate separately so the rail can judge NET of fees.
    """
    execute(
        """UPDATE copy_mirrors
           SET cumulative_pnl = cumulative_pnl + %s,
               cumulative_fees_usd = COALESCE(cumulative_fees_usd, 0) + %s,
               cumulative_volume_usd = COALESCE(cumulative_volume_usd, 0) + %s
           WHERE id = %s""",
        (float(pnl_delta), float(fees_delta), float(volume_delta), int(mirror_id)),
    )


def set_mirror_unrealized(mirror_id: int, upnl_usd: float) -> None:
    execute(
        """UPDATE copy_mirrors
           SET last_unrealized_pnl_usd = %s, last_rail_checked_at = NOW()
           WHERE id = %s""",
        (float(upnl_usd), int(mirror_id)),
    )


def get_mirror_funding_paid(mirror_id: int, network: str) -> float:
    """Funding the copied positions of this run have paid so far, in USD (received is
    negative). RAISES when it cannot be read: unknown is not zero.

    The venue charges the account's whole position, so a copy bears its share of it, which
    leaves out what the user holds of the same coin. When that holding is the bigger one on
    the other side, the copy paid what the account received, and the other way round: the
    account's side follows from the payment and its rate (above zero, a long pays). The
    share is taken on everything the copy opened: a later partial close does not change what
    was already paid. A payment without a position size counts in full, because dropping it
    would hide a cost."""
    table = "funding_payments_testnet" if str(network).lower() == "testnet" else "funding_payments_mainnet"
    row = query_one(
        f"""SELECT COALESCE(SUM(f.amount_x18 / 1e18 * COALESCE(
                       CASE WHEN c.dir * SIGN(f.amount_x18) * SIGN(COALESCE(f.rate_x18, 0)) < 0
                            THEN -c.held * 1e18 / NULLIF(ABS(f.balance_amount_x18), 0)
                            ELSE LEAST(1, c.held * 1e18 / NULLIF(ABS(f.balance_amount_x18), 0)) END, 1)), 0) AS paid
            FROM (SELECT p.user_id, p.product_id, p.opened_at, p.closed_at,
                         CASE WHEN LOWER(p.side) IN ('long', 'buy') THEN 1 ELSE -1 END AS dir,
                         (CASE WHEN p.status = 'open' THEN COALESCE(p.size, 0) ELSE 0 END
                          + COALESCE(p.closed_size, 0))::numeric AS held
                  FROM copy_positions p JOIN copy_mirrors m ON m.id = p.mirror_id
                  WHERE p.mirror_id = %s AND p.opened_at >= m.created_at) c
            JOIN {table} f ON f.user_id = c.user_id AND f.product_id = c.product_id
                 AND f.paid_at >= c.opened_at AND (c.closed_at IS NULL OR f.paid_at <= c.closed_at)""",
        (int(mirror_id),),
    )
    return float((row or {}).get("paid") or 0.0)


def set_mirror_exit(mirror_id: int, user_id: int, field: str, pct: float) -> bool:
    """Save the stop loss ("sl") or take profit ("tp") of a copy, in % of its budget, and
    nothing else. False when it is not this user's, has stopped or is stopping."""
    column = {"sl": "cumulative_stop_loss_pct", "tp": "cumulative_take_profit_pct"}[field]
    return bool(execute_returning(
        f"""UPDATE copy_mirrors SET {column} = %s
            WHERE id = %s AND user_id = %s AND active = true AND NOT stop_requested
            RETURNING id""",
        (float(pct), int(mirror_id), int(user_id)),
    ))


def set_mirror_session(mirror_id: int, session_id: int) -> None:
    execute(
        "UPDATE copy_mirrors SET strategy_session_id = %s WHERE id = %s",
        (int(session_id), int(mirror_id)),
    )


def set_mirror_follower(mirror_id: int, address: str) -> None:
    """Record the wallet of a mirror that predates ``follower_address``."""
    execute(
        "UPDATE copy_mirrors SET follower_address = %s WHERE id = %s AND follower_address IS NULL",
        (str(address).lower(), int(mirror_id)),
    )


def get_reentry_blocks(mirror_id: int) -> list:
    """``{product_id, side}`` the user left on the venue during THIS run of the
    mirror (starting a copy again resets ``created_at``, so it begins clean)."""
    return query_all(
        """SELECT DISTINCT p.product_id, p.side
           FROM copy_positions p JOIN copy_mirrors m ON m.id = p.mirror_id
           WHERE p.mirror_id = %s AND p.status = 'closed'
             AND p.reentry_blocked AND p.closed_at >= m.created_at""",
        (int(mirror_id),),
    )


def clear_reentry_block(mirror_id: int, product_id: int) -> None:
    execute(
        """UPDATE copy_positions SET reentry_blocked = false
           WHERE mirror_id = %s AND product_id = %s AND reentry_blocked""",
        (int(mirror_id), int(product_id)),
    )


def reduce_copy_position(
    position_id: int, new_size: float, new_leader_size: float, pnl_delta: float = 0.0
) -> None:
    """Shrink an open copy position after mirroring a leader's partial close.

    ``size`` is the follower's remaining base size, ``leader_size`` becomes the
    new baseline the next partial-close comparison measures against, the closed
    slice's realized PnL accumulates on the row, and ``closed_size`` accumulates
    the base just closed (old ``size`` − ``new_size``). Both accumulators are
    read back by the card + History for the WHOLE trade; ``close_copy_position``
    adds the final slice to them at close. All right-hand ``size`` references
    evaluate the OLD row value (Postgres UPDATE semantics), so the slice size is
    correct regardless of SET order.
    """
    execute(
        """UPDATE copy_positions
           SET size = %s,
               leader_size = %s,
               pnl = COALESCE(pnl, 0) + %s,
               closed_size = COALESCE(closed_size, 0) + (size - %s)
           WHERE id = %s AND status = 'open'""",
        (float(new_size), float(new_leader_size), float(pnl_delta),
         float(new_size), int(position_id)),
    )


def grow_copy_position(
    position_id: int, new_size: float, new_entry_price: float, new_leader_size: float
) -> None:
    """Scale an open copy position UP after mirroring a leader's add.

    Counterpart to :func:`reduce_copy_position`. ``size`` becomes the
    follower's new total base size, ``entry_price`` the size-weighted average
    across the original entry and the add (so PnL stays correct), and
    ``leader_size`` the new baseline the next partial-close comparison measures
    against — without moving that baseline, a later trim would be computed off
    the pre-add size and close far too little.
    """
    execute(
        """UPDATE copy_positions
           SET size = %s, entry_price = %s, leader_size = %s
           WHERE id = %s AND status = 'open'""",
        (float(new_size), float(new_entry_price), float(new_leader_size), int(position_id)),
    )


def close_copy_position(
    position_id: int, pnl: float = 0.0, reason: str = "leader_closed", block_reentry: bool = False
):
    """Close a copy position, folding the final slice into the whole-trade
    accumulators.

    ``pnl`` (the final slice's realized PnL) ADDS to the row's accumulated pnl
    from any prior partial closes — it does NOT overwrite (the old overwrite
    discarded earlier slices, so partially-closed positions showed last-slice
    PnL). ``closed_size`` likewise adds the final remaining ``size``. The
    ``status = 'open'`` guard makes the close idempotent: a re-close (e.g. two
    racing sync paths) matches 0 rows instead of double-counting. The separate
    mirror ledger (``copy_mirrors.cumulative_pnl``) already booked this slice via
    ``_settle_copy_close`` and is untouched here.

    ``block_reentry``: see :func:`get_reentry_blocks`.
    """
    execute(
        """UPDATE copy_positions
           SET status = 'closed',
               pnl = COALESCE(pnl, 0) + %s,
               closed_size = COALESCE(closed_size, 0) + COALESCE(size, 0),
               closed_at = %s,
               close_reason = %s,
               reentry_blocked = %s
           WHERE id = %s AND status = 'open'""",
        (pnl, datetime.now(timezone.utc).isoformat(), reason, bool(block_reentry), position_id),
    )


def save_copy_snapshot(trader_id: int, network: str, positions_json: str):
    execute(
        """INSERT INTO copy_snapshots (trader_id, network, positions_json)
           VALUES (%s, %s, %s)""",
        (trader_id, network, positions_json),
    )


def get_latest_copy_snapshot(trader_id: int, network: str) -> Optional[dict]:
    return query_one(
        "SELECT * FROM copy_snapshots WHERE trader_id = %s AND network = %s ORDER BY captured_at DESC LIMIT 1",
        (trader_id, network),
    )


# ---------------------------------------------------------------------------
# Strategy Sessions ORM
# ---------------------------------------------------------------------------

_STRATEGY_SESSION_INSERT_COLS = frozenset({
    "user_id", "strategy", "product_id", "product_name", "network",
    "started_at", "status", "config_snapshot", "subaccount",
})


def insert_strategy_session(data: dict) -> Optional[int]:
    filtered = {k: v for k, v in data.items() if k in _STRATEGY_SESSION_INSERT_COLS and v is not None}
    if "started_at" not in filtered:
        filtered["started_at"] = datetime.now(timezone.utc).isoformat()
    if "status" not in filtered:
        filtered["status"] = "running"
    if "subaccount" not in filtered and filtered.get("user_id") is not None:
        try:
            owner = query_one("SELECT main_address FROM users WHERE telegram_id = %s", (filtered["user_id"],))
            if owner and owner.get("main_address"):
                filtered["subaccount"] = str(owner["main_address"]).lower()
        except Exception:  # policy: degrade-ok(NULL = wallet unknown; learned later from the run's own orders)
            pass
    cols = list(filtered.keys())
    vals = [filtered[c] for c in cols]
    query = pgsql.SQL("INSERT INTO strategy_sessions ({}) VALUES ({}) RETURNING id").format(
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in cols),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(cols)),
    )
    row = execute_returning(
        query,
        vals,
    )
    return row["id"] if row else None


def stamp_session_wallets(user_id: int, network: str) -> None:
    """Record the wallet of sessions started before it was stored, learned from
    fills of orders the run itself placed (never from a time-window guess)."""
    execute(
        f"""
        UPDATE strategy_sessions s
           SET subaccount = o.subaccount
          FROM (
            SELECT DISTINCT ON (t.strategy_session_id) t.strategy_session_id AS sid, t.subaccount
              FROM {_trades_table(network)} t
              JOIN strategy_sessions unknown ON unknown.id = t.strategy_session_id AND unknown.subaccount IS NULL
              JOIN order_intents oi ON oi.order_digest = t.order_digest
               AND (oi.value->>'strategy_session_id') = t.strategy_session_id::text
             WHERE t.user_id = %s AND t.subaccount IS NOT NULL AND t.strategy_session_id IS NOT NULL
             ORDER BY t.strategy_session_id, t.id
          ) o
         WHERE s.id = o.sid AND s.user_id = %s AND s.network = %s AND s.subaccount IS NULL
        """,
        (int(user_id), int(user_id), network),
    )


_STRATEGY_SESSION_UPDATE_COLS = frozenset({
    "stopped_at", "status", "total_cycles", "total_orders_placed",
    "total_orders_filled", "total_orders_cancelled", "realized_pnl",
    "total_fees_paid", "total_volume_usd", "total_funding_paid",
    "stop_reason", "error_message",
    # Portfolio workflow (migration 0010): persisted win/loss counters so
    # per-session performance cards can render trustworthy stats.
    "win_count", "loss_count",
})


def update_strategy_session(session_id: int, data: dict):
    filtered = {k: v for k, v in data.items() if k in _STRATEGY_SESSION_UPDATE_COLS}
    if not filtered:
        return
    set_clause = pgsql.SQL(", ").join(
        pgsql.SQL("{} = %s").format(pgsql.Identifier(k)) for k in filtered.keys()
    )
    query = pgsql.SQL("UPDATE strategy_sessions SET {} WHERE id = %s").format(set_clause)
    vals = list(filtered.values()) + [session_id]
    execute(query, vals)


def increment_session_metrics(
    session_id: int,
    cycles: int = 0,
    orders_placed: int = 0,
    orders_filled: int = 0,
    orders_cancelled: int = 0,
    pnl: float = 0.0,
    fees: float = 0.0,
    volume: float = 0.0,
    funding: float = 0.0,
):
    execute(
        """UPDATE strategy_sessions SET
            total_cycles = total_cycles + %s,
            total_orders_placed = total_orders_placed + %s,
            total_orders_filled = total_orders_filled + %s,
            total_orders_cancelled = total_orders_cancelled + %s,
            realized_pnl = realized_pnl + %s,
            total_fees_paid = total_fees_paid + %s,
            total_volume_usd = total_volume_usd + %s,
            total_funding_paid = total_funding_paid + %s
        WHERE id = %s""",
        (cycles, orders_placed, orders_filled, orders_cancelled,
         pnl, fees, volume, funding, session_id),
    )


def get_strategy_session_by_id(
    session_id: int,
    *,
    user_id: int | None = None,
    network: str | None = None,
    strategy: str | None = None,
) -> Optional[dict]:
    """Load one strategy session, optionally pinned to its owner/network/strategy."""
    conditions = ["id = %s"]
    params: list = [int(session_id)]
    if user_id is not None:
        conditions.append("user_id = %s")
        params.append(int(user_id))
    if network:
        conditions.append("network = %s")
        params.append(str(network))
    if strategy:
        conditions.append("strategy = %s")
        params.append(str(strategy))
    return query_one(
        f"SELECT * FROM strategy_sessions WHERE {' AND '.join(conditions)} LIMIT 1",
        tuple(params),
    )


def get_active_strategy_session_for_strategy(
    user_id: int,
    network: str,
    strategy: str,
) -> Optional[dict]:
    return query_one(
        "SELECT * FROM strategy_sessions "
        "WHERE user_id = %s AND network = %s AND strategy = %s AND status = 'running' "
        "ORDER BY started_at DESC LIMIT 1",
        (int(user_id), str(network), str(strategy)),
    )


def rollup_session_from_trades(session_id: int, network: str) -> dict:
    """Recompute session totals from ``trades_<network>``.

    Belt-and-suspenders rollup for the workflow plan: at session end we
    re-aggregate every trade tagged with ``strategy_session_id`` so the
    persisted card numbers match the actual fills (and don't drift when
    venue-sync fills arrive late or when cycle increments missed a fee).

    Returns the recomputed totals dict (always returns; on DB error returns
    an empty dict so callers can decide what to do). Note its
    ``total_orders_cancelled`` is the cancelled-ROW count; the stored column is
    merged with GREATEST and may be higher (engine-accumulated cancels).
    """
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    try:
        row = query_one(
            f"""
            SELECT
              COUNT(*) FILTER (WHERE status IN ('filled', 'closed', 'partially_filled')) AS filled,
              COUNT(*) FILTER (WHERE status = 'cancelled') AS cancelled,
              COALESCE(SUM(COALESCE(realized_pnl, pnl, 0)), 0) AS realized_pnl,
              -- Volume/fees prefer the venue-authoritative x18 columns (set by
              -- nado_sync per match), falling back to human columns — IDENTICAL to
              -- get_session_live_metrics so the finalize card and the live /mm_status
              -- can never disagree, and a fill counts even if one column set is
              -- missing (the human/x18 split was a source of $0-volume undercounts).
              COALESCE(SUM(COALESCE(
                NULLIF(fee_x18, 0) / 1e18,
                COALESCE(fill_fee, fees, 0) + COALESCE(builder_fee, 0)
              )), 0) AS fees,
              COALESCE(SUM(COALESCE(
                -- quote_filled_x18 is SIGNED (negative for buys); ABS it so the
                -- volume is gross turnover (opens + closes), not net cash flow —
                -- summing the signed value made a flattened run collapse to ~$0.
                ABS(NULLIF(quote_filled_x18, 0)) / 1e18,
                ABS(COALESCE(fill_size, size, 0)) * COALESCE(NULLIF(fill_price, 0), price, 0)
              )), 0) AS volume,
              COALESCE(SUM(COALESCE(funding_paid, 0)), 0) AS funding,
              COUNT(*) FILTER (
                WHERE status IN ('filled', 'closed') AND COALESCE(realized_pnl, pnl, 0) > 1e-9
              ) AS wins,
              COUNT(*) FILTER (
                WHERE status IN ('filled', 'closed') AND COALESCE(realized_pnl, pnl, 0) < -1e-9
              ) AS losses
            FROM {table}
            WHERE strategy_session_id = %s
              AND COALESCE(source, '') <> 'manual'
            """,
            (int(session_id),),
        )
    except Exception:
        return {}
    if not row:
        return {}
    totals = {
        "total_orders_filled": int(row.get("filled") or 0),
        "total_orders_cancelled": int(row.get("cancelled") or 0),
        "realized_pnl": float(row.get("realized_pnl") or 0),
        "total_fees_paid": float(row.get("fees") or 0),
        "total_volume_usd": float(row.get("volume") or 0),
        "total_funding_paid": float(row.get("funding") or 0),
        "win_count": int(row.get("wins") or 0),
        "loss_count": int(row.get("losses") or 0),
    }
    # total_orders_cancelled is ACCUMULATED by the engine (increment_session_metrics
    # adds each cycle's cancel delta); engine quotes never write status='cancelled'
    # trade rows, so overwriting it with the row count zeroed it on every rollup —
    # every session read 0 cancels (audit 2026-09-27, A5). Merge instead: the row
    # count may RAISE the counter (non-engine paths record cancel rows), never
    # lower it. GREATEST in SQL so a concurrent increment is never lost.
    # The fills carry no funding: a run's comes from the venue's payments, which other
    # code adds up. Their zero erased it, until that was read again or for good.
    stored = {k: v for k, v in totals.items() if k != "total_orders_cancelled"
              and (k != "total_funding_paid" or v)}
    try:
        update_strategy_session(int(session_id), stored)
    except Exception:
        pass
    try:
        execute(
            "UPDATE strategy_sessions SET total_orders_cancelled = "
            "GREATEST(COALESCE(total_orders_cancelled, 0), %s) WHERE id = %s",
            (int(totals["total_orders_cancelled"]), int(session_id)),
        )
    except Exception:
        pass
    return totals


def _resolve_session_user_id(session_id: int) -> Optional[int]:
    """Owner of a session (``strategy_sessions.user_id``). Used to force every
    session query to be scoped to the owning user, even when a caller forgot to
    pass ``user_id`` — a session belongs to exactly one user, so this is the
    authoritative cross-user guard."""
    try:
        row = query_one(
            "SELECT user_id FROM strategy_sessions WHERE id = %s", (int(session_id),)
        )
    except Exception:
        return None
    return int(row["user_id"]) if row and row.get("user_id") is not None else None


def _session_match_where(session_id: int, user_id: Optional[int] = None) -> tuple[str, list]:
    """WHERE clause + params selecting a session's fills in ``trades_<network>``.

    Scoped by ``strategy_session_id`` AND ``user_id`` (per-user, per-run). The
    session id is a global ``strategy_sessions.id`` (unique across users), so it
    alone identifies one run — but we ALSO pin ``user_id`` as defense in depth so
    a mis-tagged or future venue-synced row can never leak another user's fills
    into this user's PnL/SL. (The previous product+time-window fallback that
    pulled untagged fills on the product into the session is gone — that was the
    false-SL contamination.)

    ALSO excludes synthetic ``source='manual'`` rows: the account-wide stop
    flatten (``close_all_positions`` -> ``_record_close_in_db``) writes ONE
    close row sized to the whole venue position (not the session's own size) and
    inherits a session id from a matched open trade. Counting it corrupted the
    run — e.g. a session that opened 0.0032 BTC booked a 0.02785 "close",
    inflating signed cash flow far past the run's real volume. Engine fills are
    ``source='strategy'``; DN/vol closes use their own sources, so only the
    mis-sized flatten placeholder is dropped here.
    """
    if user_id is None:
        return "strategy_session_id = %s AND COALESCE(source, '') <> 'manual'", [int(session_id)]
    return (
        "strategy_session_id = %s AND user_id = %s AND COALESCE(source, '') <> 'manual'",
        [int(session_id), int(user_id)],
    )


# One fill row as signed base. Rows spell the side long/short, a limit close BUY/SELL.
_SIDE_SIGN = "(CASE WHEN lower(side) IN ('long', 'buy') THEN 1 WHEN lower(side) IN ('short', 'sell') THEN -1 ELSE 0 END)"
_FILL_BASE = "ABS(COALESCE(NULLIF(base_filled_x18, 0) / 1e18, fill_size, size, 0))"


def get_run_and_other_base_at(
    session_id: int, user_id: int, network: str, product_id: int, *, at=None,
) -> tuple[Decimal, Decimal]:
    """``(run, other)``: the signed base a run held on one product from its own
    counted fills, and what the account held beside it there (the position the run
    started on top of, plus every venue fill since that is not counted in the run).
    Up to ``at`` (``None`` = all fills). Raises when it cannot be read."""
    row = query_one(
        f"""
        WITH run AS (
          SELECT started_at, COALESCE((config_snapshot->>'baseline_size')::numeric, 0) AS baseline
            FROM strategy_sessions WHERE id = %s
        ), fills AS (
          SELECT {_SIDE_SIGN} * {_FILL_BASE} AS base, submission_idx,
                 COALESCE(filled_at, created_at) AS ts,
                 (strategy_session_id = %s AND COALESCE(source, '') <> 'manual') IS TRUE AS counted
            FROM {_trades_table(network)}
           WHERE user_id = %s AND product_id = %s
             AND status IN ('filled', 'closed', 'partially_filled')
        )
        SELECT COALESCE(SUM(base) FILTER (WHERE counted), 0) AS run,
               COALESCE(SUM(base) FILTER (WHERE NOT counted AND submission_idx IS NOT NULL
                                            AND ts >= (SELECT started_at FROM run)), 0)
                 + COALESCE((SELECT baseline FROM run), 0) AS other
          FROM fills
         WHERE %s::timestamptz IS NULL OR ts <= %s
        """,
        (int(session_id), int(session_id), int(user_id), int(product_id), at, at),
    ) or {}
    return Decimal(str(row.get("run") or 0)), Decimal(str(row.get("other") or 0))


def _session_realized_pnl(
    session_id: int, table: str, user_id: Optional[int] = None
) -> float:
    """Session realized PnL — position-aware and DERIVED from session fills.

    This venue reports NO per-fill realized PnL, so realized is replayed from the
    run's own fills. Delegates to ``get_session_live_metrics`` so the finalize
    rollup and the live dashboard compute realized PnL identically and can never
    disagree. ``table`` selects the network; ``user_id`` auto-resolves from the
    session when not supplied."""
    network = "testnet" if str(table).lower().endswith("testnet") else "mainnet"
    metrics = get_session_live_metrics(int(session_id), network, user_id=user_id)
    return float(metrics.get("realized_pnl") or 0.0)


def _own_lots(rows: list[dict], realized: float) -> dict[int, tuple[float, float]]:
    """What a run's own fills leave open: ``{product_id: (signed base, entry cost)}`` at
    their match prices, so its PnL is ``base * mark - cost`` with no fee and no funding
    in it. ``realized`` is what the same rows booked."""
    from src.nadobro.quant.portfolio_calculator import _fill_signed_base_price_ts

    paid: dict[int, list[Decimal]] = {}
    for row in rows:
        fill = _fill_signed_base_price_ts(row, gross_of_fees=True)
        if fill:
            lot = paid.setdefault(fill[0], [Decimal(0), Decimal(0)])
            lot[0] += fill[1]
            lot[1] += fill[1] * fill[2]
    return {
        # A closed part cost ``paid`` and booked ``realized``: together, what is still open.
        pid: (float(base), float(cost) + (
            realized if len(paid) == 1
            else _gross_realized([r for r in rows if int(r.get("product_id") or 0) == pid])))
        for pid, (base, cost) in paid.items()
    }


def get_session_open_legs(session_id: int, network: str, user_id: int) -> dict[int, tuple[Decimal, Decimal]]:
    """``{product_id: (signed base, average entry)}`` of what a run holds now, replayed from
    its own fills. The entry is the match price, without fees. A leg that is closed is not
    listed. RAISES when the fills cannot be read."""
    from src.nadobro.quant.portfolio_calculator import _fill_signed_base_price_ts

    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    where, params = _session_match_where(session_id, user_id)
    legs: dict[int, tuple[Decimal, Decimal]] = {}
    for row in _session_fill_rows(table, where, params, int(session_id)):
        fill = _fill_signed_base_price_ts(row, gross_of_fees=True)
        if fill is None:
            continue
        pid, base, price, _at = fill
        held, entry = legs.get(pid, (Decimal(0), Decimal(0)))
        now = held + base
        if held * base >= 0:
            entry = (entry * abs(held) + price * abs(base)) / abs(now)
        elif held * now < 0:      # turned around: the rest was opened at this price
            entry = price
        legs[pid] = (now, entry)
    return {pid: leg for pid, leg in legs.items() if abs(leg[0]) > Decimal("1e-9")}


def _session_fill_rows(table: str, where: str, params: list, session_id: int) -> list[dict]:
    """A session's own counted fills in time order, as its PnL replay reads them.

    SESSION-PNL-CONTAMINATION (2026-07-27): a run reported realized +$205.72 when
    its own fills were worth ~$1.56. The replay had closed 0.03256 BTC against a
    blended entry of $58,912.60 — 1.7x the session's own closed size (0.01910),
    at a price from long before the run started. Fills that PREDATE the session
    had been tagged into it, so the replay built its entry basis from another
    era's inventory and the inflated PnL tripped the take-profit rail, stopping
    a bot that was actually ~$1 up.

    A session's own fills can never predate ``started_at``, so the window is
    pinned here. This is the same class of leak the product+time-window fallback
    caused (see ``_session_match_where``), from the opposite direction.
    """
    return query_all(
        f"""
        SELECT
          COALESCE(NULLIF(product_id, 0), (
            SELECT product_id FROM strategy_sessions WHERE id = %s
          )) AS product_id,
          side, fill_size, size, fill_price, price, isolated, source,
          submission_idx, base_filled_x18, quote_filled_x18, fee_x18,
          COALESCE(filled_at, created_at) AS filled_at
        FROM {table}
        WHERE {where}
          AND status IN ('filled', 'closed', 'partially_filled')
          -- A session's fills cannot predate the run. Without this, fills
          -- tagged in from an earlier era set the entry basis and inflated
          -- realized PnL ~130x, firing the TP rail on a ~$1 run.
          AND COALESCE(filled_at, created_at) >= COALESCE(
                (SELECT started_at FROM strategy_sessions WHERE id = %s),
                '-infinity'::timestamptz)
        ORDER BY COALESCE(filled_at, created_at), id
        """,
        (int(session_id), *tuple(params), int(session_id)),
    )


# An order the bot tagged for one run (its own id is the parameter). The tag is the proof:
# the venue sync marks a fill it saw before the tag ``via_nadobro`` FALSE.
_TAGGED_FOR_RUN = ("EXISTS (SELECT 1 FROM order_intents oi WHERE oi.order_digest = t.order_digest "
                   "AND oi.value->>'strategy_session_id' = %s)")


def get_run_fills_of_both_legs(session_id: int, user_id: int, network: str) -> list[dict]:
    """The fills a Delta Neutral run made on its spot and its perp market, oldest first.

    ``_session_fill_rows`` books a row without a product under the run's perp and leaves
    the user's own trades from the Nado site in (the sync gives a run every untagged fill
    of its time window, marked ``via_nadobro`` FALSE). Both would put one leg out of
    balance here, so the product is read as stored and those rows are left out. An order
    tagged for the run counts whoever recorded it: the close of its perp is a 'manual' row
    until the venue sync has seen it.
    RAISES when unreadable, and while an order the run just placed has no fill on record:
    every order of this bot takes, so one leg would stand alone. An older order without a
    fill never filled: the venue sync records any it finds well within ten minutes."""
    table, sid = _trades_table(network), str(int(session_id))
    unseen = query_one(
        f"""
        SELECT oi.order_digest FROM order_intents oi
         WHERE oi.status = 'filled' AND oi.updated_at > now() - interval '10 minutes'
           AND oi.order_digest IS NOT NULL AND oi.value->>'strategy_session_id' = %s
           AND NOT EXISTS (SELECT 1 FROM {table} t
                            WHERE t.user_id = %s AND t.order_digest = oi.order_digest
                              AND t.status IN ('filled', 'closed', 'partially_filled') AND t.fill_size > 0)
        UNION ALL
        SELECT t.order_digest FROM {table} t
         WHERE t.strategy_session_id = %s AND t.user_id = %s AND t.status IN ('filled', 'pending')
           AND COALESCE(t.fill_size, 0) = 0 AND t.created_at > now() - interval '10 minutes'
         LIMIT 1
        """,
        (sid, int(user_id), int(session_id), int(user_id)),
    )
    if unseen:
        raise RuntimeError(f"order {unseen['order_digest']} of the run has no fill on record yet")
    rows = query_all(
        f"""
        SELECT product_id, side, order_type, order_digest, submission_idx,
               fill_size, size, fill_price, price, base_filled_x18, quote_filled_x18, fee_x18,
               COALESCE(NULLIF(fee_x18, 0) / 1e18,
                        COALESCE(fill_fee, fees, 0) + COALESCE(builder_fee, 0)) AS fee,
               COALESCE(filled_at, created_at) AS filled_at
          FROM {table} t
         WHERE strategy_session_id = %s AND user_id = %s
           AND status IN ('filled', 'closed', 'partially_filled')
           AND ({_TAGGED_FOR_RUN}
                OR (COALESCE(source, '') <> 'manual' AND via_nadobro IS DISTINCT FROM FALSE
                    AND COALESCE(filled_at, created_at) >= COALESCE(
                          (SELECT started_at FROM strategy_sessions WHERE id = %s), '-infinity'::timestamptz)))
         ORDER BY COALESCE(filled_at, created_at), id
        """,
        (int(session_id), int(user_id), sid, int(session_id)),
    ) or []
    # A close leaves a row of its own; once the venue's fill of that order is here too,
    # the same close must not count twice.
    synced = {str(r["order_digest"]).lower() for r in rows if r["submission_idx"] is not None and r["order_digest"]}
    return [r for r in rows if r["submission_idx"] is not None or str(r["order_digest"]).lower() not in synced
            or "close" not in str(r["order_type"] or "").lower()]


def _gross_realized(rows: list[dict]) -> float:
    # GROSS of fees (GRIDFAM-2026-09-27-RAIL-FEE-2X): the venue quote_filled is
    # net of fee, so pricing fills at |quote|/base baked the round-tripped fees
    # into realized PnL — and every consumer ALSO subtracts ``fees`` (the SL/TP
    # rail's session_pnl_net, the stored (realized - total_fees)/volume Cost/$1M).
    # Replay at the real match price; fees stay the standalone metric.
    from src.nadobro.quant.portfolio_calculator import realized_pnl_windows_from_rows

    return float(realized_pnl_windows_from_rows(rows, gross_of_fees=True).get("total_pnl") or 0)


def _gross_cash_spent(rows: list[dict]) -> float:
    """Bought minus sold, at the match prices (see ``_gross_realized``)."""
    from src.nadobro.quant.portfolio_calculator import _fill_signed_base_price_ts

    fills = (_fill_signed_base_price_ts(r, gross_of_fees=True) for r in rows)
    return float(sum(f[1] * f[2] for f in fills if f))


# How far a fill's recorded time may sit from the venue read that first showed it:
# the engine stamps a fill when its poll sees it, minutes late in a throttled cycle.
FILL_TIME_SKEW_SECONDS = 300.0


def get_run_fills_missing_from_position(
    session_id: int, user_id: int, network: str, product_id: int, *, run_size: float, synced_ts: float,
) -> dict | None:
    """What a run's own fills changed since a stored position row was read, or
    ``None`` when the row already reflects them all. ``run_size`` is the run's
    signed size in that row.

    Returns the signed ``base`` they added, their ``cost`` (sum of base x price)
    and the ``realized`` PnL they booked. The missing fills are the newest ones
    whose removal gives ``run_size``; the recorded times pick between several
    such points (a close and re-entry of the same size) and decide alone when
    none matches. Raises when the fills cannot be read."""
    from src.nadobro.quant.portfolio_calculator import _fill_signed_base_price_ts

    where, params = _session_match_where(session_id, user_id)
    rows = [r for r in _session_fill_rows(_trades_table(network), where, params, int(session_id))
            if int(r.get("product_id") or 0) == int(product_id)]
    fills = [_fill_signed_base_price_ts(r, gross_of_fees=True) for r in rows]
    size = Decimal(str(run_size))
    held = sum((f[1] for f in fills if f), Decimal(0))
    by_time, matches = 0, []
    for k in range(len(rows) + 1):
        if abs(held - size) <= Decimal("0.01") * max(abs(held), abs(size)):
            matches.append(k)
        if k == len(rows):
            break
        # +1: venue fill times are whole seconds, rounded down.
        age = rows[-1 - k]["filled_at"].timestamp() + 1 - float(synced_ts)
        if age <= -FILL_TIME_SKEW_SECONDS:
            break
        by_time += age > 0
        fill = fills[-1 - k]
        held -= fill[1] if fill else 0
    missing = min(matches, key=lambda k: abs(k - by_time), default=by_time)
    if not missing:
        return None
    newest = [f for f in fills[-missing:] if f]
    return {
        "base": float(sum(f[1] for f in newest)),
        "cost": float(sum(f[1] * f[2] for f in newest)),
        "realized": _gross_realized(rows) - _gross_realized(rows[:-missing]),
    }


# Realized PnL beyond this multiple of the session's own price range x traded
# base is mathematically impossible from its own fills — it means foreign rows
# are in the replay. Logged (never silently swallowed) so the contaminating row
# is identifiable in production.
_SESSION_PNL_SANITY_SLACK = 1.5


def _log_session_replay_diagnostics(session_id: int, rows: list, realized: float) -> None:
    """Dump the exact rows a session replay consumed when its realized PnL is
    not achievable from those rows' own price range.

    Upper bound: |realized| <= (max_price - min_price) * total_base_traded.
    Exceeding it proves the entry basis came from outside this row set.
    """
    try:
        if not rows:
            return
        prices, base = [], 0.0
        for r in rows:
            px = float(r.get("fill_price") or r.get("price") or 0)
            sz = abs(float(r.get("fill_size") or r.get("size") or 0))
            if px > 0:
                prices.append(px)
            base += sz
        if len(prices) < 2 or base <= 0:
            return
        bound = (max(prices) - min(prices)) * base * _SESSION_PNL_SANITY_SLACK
        if abs(realized) <= bound + 1e-9:
            return
        logger.error(
            "SESSION-PNL-CONTAMINATION session=%s realized=%.4f exceeds bound=%.4f "
            "(price range %.2f-%.2f, base %.6f over %d fills) — dumping rows",
            session_id, realized, bound, min(prices), max(prices), base, len(rows),
        )
        for r in rows:
            logger.error(
                "  session=%s fill side=%s size=%s price=%s source=%s isolated=%s "
                "submission_idx=%s filled_at=%s",
                session_id, r.get("side"),
                r.get("fill_size") or r.get("size"),
                r.get("fill_price") or r.get("price"),
                r.get("source"), r.get("isolated"),
                r.get("submission_idx"), r.get("filled_at"),
            )
    except Exception:  # noqa: BLE001 - diagnostics must never break the read path
        logger.debug("session replay diagnostics failed session=%s", session_id, exc_info=True)


def get_session_live_metrics(
    session_id: int, network: str, user_id: Optional[int] = None
) -> dict:
    """Live session totals computed straight from ``trades_<network>`` for the
    active session — restart-safe and cross-process, used by /mm_status so the
    dashboard reflects engine fills the moment DbTradeRecorder writes them
    (rather than the in-memory ``state`` the engine never populates).

    Scoped per ``user_id`` + ``strategy_session_id`` so the numbers are unique
    per user AND per run — one user's fills can never leak into another's PnL/SL
    (see _session_match_where). ``user_id`` is auto-resolved from the session
    when not supplied; an unresolvable owner yields empty rather than an
    account-wide query.

    A row that holds figures nobody could work out carries ``unreadable: True``, and a
    failed read is ``{}``: neither is a run without a loss.

    ``net_base`` is what the run still holds and ``open_cost`` what that cost it, before
    fees: valued at a price p the open part is worth ``net_base * p - open_cost``."""
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    if user_id is None:
        user_id = _resolve_session_user_id(session_id)
        if user_id is None:
            return {}
    where, params = _session_match_where(session_id, user_id)
    try:
        row = query_one(
            f"""
            SELECT
              COUNT(*) FILTER (WHERE status IN ('filled', 'closed', 'partially_filled')) AS fills,
              -- Per-fill volume/fees prefer the venue-authoritative x18 columns
              -- (set by nado_sync on each match) so the run's totals grow as
              -- orders fill/close, even before the recorder columns are present.
              COALESCE(SUM(COALESCE(
                -- quote_filled_x18 is SIGNED (negative for buys); ABS it so the
                -- volume is gross turnover (opens + closes), not net cash flow —
                -- summing the signed value made a flattened run collapse to ~$0.
                ABS(NULLIF(quote_filled_x18, 0)) / 1e18,
                ABS(COALESCE(fill_size, size, 0)) * COALESCE(NULLIF(fill_price, 0), price, 0)
              )), 0) AS volume,
              COALESCE(SUM(COALESCE(
                NULLIF(fee_x18, 0) / 1e18,
                COALESCE(fill_fee, fees, 0) + COALESCE(builder_fee, 0)
              )), 0) AS fees,
              -- The session's OWN net open base and signed cash flow, so PnL can
              -- be marked to the live mid against THIS run's position only (no
              -- account-aggregate contamination). base/quote prefer venue x18.
              COALESCE(SUM({_SIDE_SIGN} * {_FILL_BASE}), 0) AS net_base,
              COALESCE(SUM(-{_SIDE_SIGN} * ABS(COALESCE(
                NULLIF(quote_filled_x18, 0) / 1e18,
                ABS(COALESCE(fill_size, size, 0)) * COALESCE(NULLIF(fill_price, 0), price, 0)
              ))), 0) AS signed_cash,
              EXTRACT(EPOCH FROM MAX(COALESCE(filled_at, created_at))) AS last_fill_ts,
              -- Realized PnL building blocks (flat-aware decision below). The
              -- venue per-match realized_pnl_x18 is authoritative; the recorder
              -- buy/sell cash-flow is ONLY equal to realized PnL when the run is
              -- flat — for an OPEN position it is just net cash spent and must
              -- NEVER be shown as "realized" (that produced the bogus -$506).
              COALESCE(SUM(realized_pnl_x18) FILTER (WHERE realized_pnl_x18 IS NOT NULL), 0) / 1e18
                AS venue_pnl,
              COUNT(*) FILTER (WHERE realized_pnl_x18 IS NOT NULL) AS venue_rows,
              COUNT(*) FILTER (
                WHERE source = 'strategy' AND fill_price IS NOT NULL AND submission_idx IS NULL
              ) AS pending_sync,
              COALESCE(SUM(
                -{_SIDE_SIGN} * ABS(COALESCE(fill_size, size, 0)) * COALESCE(NULLIF(fill_price, 0), price, 0)
              ) FILTER (WHERE fill_price IS NOT NULL), 0) AS recorder_gross
            FROM {table}
            WHERE {where}
            """,
            tuple(params),
        )
    except Exception:
        return {}
    if not row:
        return {}
    net_base = float(row.get("net_base") or 0)
    is_flat = abs(net_base) <= 1e-9
    # Realized PnL is DERIVED from session fills, NOT read from a venue field.
    # Replay fills position-aware so partial closes count even while the run has
    # residual inventory; open-only buys/sells still realize 0. If the replay read
    # fails, keep the previous safe flat-only fallback rather than surfacing raw
    # cash spent as realized PnL; with a position open the figure is then unknown.
    unreadable, open_cost, own_lots = False, 0.0, {}
    try:
        rows = _session_fill_rows(table, where, params, int(session_id))
        realized = _gross_realized(rows)
        _log_session_replay_diagnostics(session_id, rows, realized)
        own_lots = _own_lots(rows, realized)
        open_cost = 0.0 if is_flat else _gross_cash_spent(rows) + realized
    except Exception:
        realized, unreadable = (float(row.get("signed_cash") or 0) if is_flat else 0.0), not is_flat
    return {
        "unreadable": unreadable,
        "fills": int(row.get("fills") or 0),
        "volume": float(row.get("volume") or 0),
        "fees": float(row.get("fees") or 0),
        "net_base": net_base,
        "open_cost": open_cost,
        "signed_cash": float(row.get("signed_cash") or 0),
        "realized_pnl": realized,
        "last_fill_ts": float(row.get("last_fill_ts") or 0),
        "own_lots": own_lots,
    }


def get_session_turnover(
    user_id: int, network: str, product_id: int, started_at, stopped_at=None
) -> dict:
    """Real traded turnover for THIS user on THIS product since the run started —
    the "accumulated position value" the user expects as Session Volume. Unlike
    the strict session-tagged volume (which undercounts because position closes
    flow through a separate archive path and not every fill is tagged), this
    reflects what Nado shows: every fill on the product in the run's window, but
    those of orders tagged as somebody else's (the user's own, a copy's, the Desk's).

    Scoped to user_id + product_id + the session time window, so it never mixes
    in another user or another product. Returns {volume, fills}."""
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    if product_id is None or started_at is None:
        return {"volume": 0.0, "fills": 0}
    try:
        row = query_one(
            f"""
            SELECT
              COUNT(*) FILTER (WHERE status IN ('filled', 'closed', 'partially_filled')) AS fills,
              COALESCE(SUM(COALESCE(
                -- signed x18 → ABS for gross turnover (see rollup note above).
                ABS(NULLIF(quote_filled_x18, 0)) / 1e18,
                ABS(COALESCE(fill_size, size, 0)) * COALESCE(NULLIF(fill_price, 0), price, 0)
              )), 0) AS volume
            FROM {table} t
            WHERE user_id = %s AND product_id = %s
              AND COALESCE(filled_at, created_at) >= %s
              AND (%s IS NULL OR COALESCE(filled_at, created_at) <= %s)
              AND (strategy_session_id IS NOT NULL OR NOT EXISTS (
                    SELECT 1 FROM order_intents oi WHERE oi.order_digest = t.order_digest
                       AND oi.value->>'source' IN ('manual', 'copy', 'desk')))
            """,
            (int(user_id), int(product_id), started_at, stopped_at, stopped_at),
        )
    except Exception:
        return {"volume": 0.0, "fills": 0}
    if not row:
        return {"volume": 0.0, "fills": 0}
    return {"volume": float(row.get("volume") or 0), "fills": int(row.get("fills") or 0)}


def get_account_realized_pnl_windows(user_id: int, network: str, now=None) -> dict:
    """Account-level realized PnL (24h/7d/30d/all), DERIVED position-aware from the
    user's COMPLETE venue-confirmed fill history in ``trades_<network>``.

    This venue reports no per-fill realized PnL, so the per-fill sum that powered
    the portfolio deck was always 0. Here we replay every real fill per product in
    time order and realize PnL on position reductions (see
    ``portfolio_calculator.realized_pnl_windows_from_rows``). Synthetic flatten
    rows are excluded by ``submission_idx IS NOT NULL`` — they can never acquire
    one (nado_sync's enrich skips ``order_type ILIKE '%close%'`` recorder rows).
    The old ``source <> 'manual'`` filter targeted those same synthetic rows but
    ALSO dropped every REAL manual fill (unlinked venue fills default to
    source='manual'), so a manual trader's account PnL read ~0 — removed.
    Returns an empty dict on any error so the display path never raises."""
    from src.nadobro.quant.portfolio_calculator import realized_pnl_windows_from_rows

    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    try:
        rows = query_all(
            f"""
            SELECT DISTINCT ON (submission_idx, COALESCE(order_digest, ''))
                   product_id, side, fill_size, size, fill_price, price, isolated,
                   base_filled_x18, quote_filled_x18,
                   COALESCE(filled_at, created_at) AS filled_at
            FROM {table}
            WHERE user_id = %s
              AND submission_idx IS NOT NULL
              AND {_linked_wallet_only('subaccount', user_id)}
              AND COALESCE(product_id, 0) <> 0
              AND status IN ('filled', 'closed', 'partially_filled')
            ORDER BY submission_idx, COALESCE(order_digest, ''), COALESCE(filled_at, created_at), id
            """,
            (int(user_id),),
        )
    except Exception:
        return {}
    return realized_pnl_windows_from_rows(rows, now=now)


# ---------------------------------------------------------------------------
# Venue position windows (archive ``positions``): realized PnL, history and
# per-session results straight from the venue's own ledger (2026-09-16).
# ---------------------------------------------------------------------------

def _book_venue_pnl(user_id: int, network: str, rows: list[dict]) -> None:
    """Pin what each stored window has realized so far to its last change, before
    ``rows`` move that change forward. Safe on its own: it only splits a stored
    figure by time, the window's total stays ``venue_positions.realized_pnl``."""
    newest: dict[tuple[int, bool, int], int] = {}
    for r in rows or []:
        try:
            key = (int(r.get("product_id") or 0), bool(r.get("isolated")), int(r.get("open_id") or 0))
            newest[key] = max(newest.get(key, 0), int(r.get("update_ts") or 0))
        except (TypeError, ValueError):
            continue
    if not newest:
        return
    keys = list(newest)
    execute(
        """
        INSERT INTO venue_pnl_bookings (venue_position_id, hour, booked_at, pnl)
        SELECT v.id, date_trunc('hour', v.update_ts), v.update_ts, v.realized_pnl - b.total
          FROM unnest(%s::int[], %s::boolean[], %s::numeric[], %s::bigint[])
               AS n (product_id, isolated, open_id, update_ts)
          JOIN venue_positions v
            ON v.user_id = %s AND v.network = %s AND v.product_id = n.product_id
           AND v.isolated = n.isolated AND v.open_id = n.open_id
         CROSS JOIN LATERAL (SELECT COALESCE(SUM(pnl), 0) AS total FROM venue_pnl_bookings
                              WHERE venue_position_id = v.id) b
         WHERE v.update_ts < to_timestamp(n.update_ts) AND v.realized_pnl <> b.total
        ON CONFLICT (venue_position_id, hour) DO UPDATE
           SET pnl = venue_pnl_bookings.pnl + EXCLUDED.pnl,
               booked_at = GREATEST(venue_pnl_bookings.booked_at, EXCLUDED.booked_at)
        """,
        ([k[0] for k in keys], [k[1] for k in keys], [k[2] for k in keys], [newest[k] for k in keys],
         int(user_id), network),
    )


def upsert_venue_positions(user_id: int, network: str, rows: list[dict]) -> int:
    """Insert or refresh venue position windows (keyed by product/isolated/open_id).
    Windows are venue facts: an existing row is updated in place (an OPEN window
    keeps changing until it closes), attribution columns are preserved."""
    try:
        _book_venue_pnl(user_id, network, rows)
    except Exception:  # policy: degrade-ok(only the 24h/7d/30d split loses precision; the ledger write must go on)
        logger.warning("venue pnl booking failed user=%s network=%s", user_id, network, exc_info=True)
    n = 0
    for r in rows or []:
        try:
            pid = int(r.get("product_id") or 0)
            open_id = int(r.get("open_id") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or open_id <= 0:
            continue

        def _ts(v):
            try:
                v = int(v or 0)
            except (TypeError, ValueError):
                return None
            return datetime.fromtimestamp(v, tz=timezone.utc) if v > 0 else None

        try:
            execute(
                """
                INSERT INTO venue_positions (
                  user_id, network, subaccount, product_id, product_name, isolated, is_long,
                  open_id, close_id, submission_idx, amount, max_amount, total_open_amount,
                  total_close_amount, avg_entry_price, avg_exit_price, liquidated_amount,
                  open_fee, close_fee, realized_pnl, net_funding, net_interest,
                  open_ts, update_ts, open_reason, close_reason, open_digest, close_digest,
                  is_open, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id, network, product_id, isolated, open_id) DO UPDATE SET
                  close_id = EXCLUDED.close_id, submission_idx = EXCLUDED.submission_idx,
                  amount = EXCLUDED.amount, max_amount = EXCLUDED.max_amount,
                  total_open_amount = EXCLUDED.total_open_amount,
                  total_close_amount = EXCLUDED.total_close_amount,
                  avg_entry_price = EXCLUDED.avg_entry_price, avg_exit_price = EXCLUDED.avg_exit_price,
                  liquidated_amount = EXCLUDED.liquidated_amount,
                  open_fee = EXCLUDED.open_fee, close_fee = EXCLUDED.close_fee,
                  realized_pnl = EXCLUDED.realized_pnl, net_funding = EXCLUDED.net_funding,
                  net_interest = EXCLUDED.net_interest, update_ts = EXCLUDED.update_ts,
                  close_reason = EXCLUDED.close_reason, close_digest = EXCLUDED.close_digest,
                  subaccount = COALESCE(NULLIF(EXCLUDED.subaccount, ''), venue_positions.subaccount),
                  is_open = EXCLUDED.is_open, product_name = COALESCE(EXCLUDED.product_name, venue_positions.product_name),
                  synced_at = now()
                """,
                (
                    int(user_id), network, r.get("subaccount"), pid, r.get("product_name"),
                    bool(r.get("isolated")), r.get("is_long"),
                    open_id, r.get("close_id"), r.get("submission_idx"),
                    str(r.get("amount") or 0), str(r.get("max_amount") or 0),
                    str(r.get("total_open_amount") or 0), str(r.get("total_close_amount") or 0),
                    str(r.get("avg_entry_price") or 0), str(r.get("avg_exit_price") or 0),
                    str(r.get("liquidated_amount") or 0),
                    str(r.get("open_fee") or 0), str(r.get("close_fee") or 0),
                    str(r.get("realized_pnl") or 0), str(r.get("net_funding") or 0),
                    str(r.get("net_interest") or 0),
                    _ts(r.get("open_ts")), _ts(r.get("update_ts")),
                    r.get("open_reason"), r.get("close_reason"),
                    r.get("open_digest"), r.get("close_digest"),
                    bool(r.get("is_open")),
                ),
            )
            n += 1
        except Exception:  # policy: degrade-ok(one bad window must not stop the ledger write; logged by execute)
            continue
    return n


def attribute_venue_positions(user_id: int, network: str) -> None:
    """Attribute unattributed windows to the strategy session that OPENED them
    (the opening order's digest is a fill of that session), then to the single
    session active on that product when the window opened, else 'manual'
    (only once the window is closed and old enough for late fills to have
    synced). The time match needs the session to have run on the window's own
    wallet; a session whose wallet is unknown only takes windows of the last day
    (otherwise a newly linked wallet's history lands on past runs). Then refresh each touched session's venue totals.

    A Delta Neutral run gets a venue PnL only when every product it traded has a
    window of the run: one leg alone is a directional result its hedge cancelled.
    Without it the cards use the fill-derived PnL, which covers both legs."""
    table = _trades_table(network)
    execute(
        f"""
        UPDATE venue_positions v
           SET strategy_session_id = t.strategy_session_id,
               source = COALESCE(t.source, 'strategy'),
               attributed_by = 'open_digest'
          FROM (
            SELECT DISTINCT ON (lower(order_digest)) lower(order_digest) AS d, strategy_session_id, source
              FROM {table}
             WHERE user_id = %s AND order_digest IS NOT NULL AND strategy_session_id IS NOT NULL
             ORDER BY lower(order_digest), id
          ) t
         WHERE v.user_id = %s AND v.network = %s AND v.strategy_session_id IS NULL
           AND v.open_digest IS NOT NULL AND t.d = v.open_digest
        """,
        (int(user_id), int(user_id), network),
    )
    execute(
        f"""
        UPDATE venue_positions v
           SET source = COALESCE(t.source, 'manual'), attributed_by = 'open_digest'
          FROM (
            SELECT DISTINCT ON (lower(order_digest)) lower(order_digest) AS d, source
              FROM {table}
             WHERE user_id = %s AND order_digest IS NOT NULL AND strategy_session_id IS NULL
             ORDER BY lower(order_digest), id
          ) t
         WHERE v.user_id = %s AND v.network = %s AND v.strategy_session_id IS NULL AND v.source IS NULL
           AND v.open_digest IS NOT NULL AND t.d = v.open_digest
        """,
        (int(user_id), int(user_id), network),
    )
    execute(
        """
        UPDATE venue_positions v
           SET strategy_session_id = m.sid, source = 'strategy', attributed_by = 'session_window'
          FROM (
            SELECT v2.id AS vid,
                   (SELECT s.id FROM strategy_sessions s
                     WHERE s.user_id = v2.user_id AND s.network = v2.network
                       AND s.product_id = v2.product_id
                       AND s.started_at <= v2.open_ts
                       AND COALESCE(s.stopped_at, now()) >= v2.open_ts
                       AND (COALESCE(v2.subaccount, '') = ''
                            OR left(lower(s.subaccount), 42) = left(lower(v2.subaccount), 42)
                            OR (s.subaccount IS NULL AND v2.open_ts > now() - interval '1 day'))
                     ORDER BY s.started_at DESC LIMIT 1) AS sid,
                   (SELECT count(*) FROM strategy_sessions s
                     WHERE s.user_id = v2.user_id AND s.network = v2.network
                       AND s.product_id = v2.product_id
                       AND s.started_at <= v2.open_ts
                       AND COALESCE(s.stopped_at, now()) >= v2.open_ts
                       AND (COALESCE(v2.subaccount, '') = ''
                            OR left(lower(s.subaccount), 42) = left(lower(v2.subaccount), 42)
                            OR (s.subaccount IS NULL AND v2.open_ts > now() - interval '1 day'))) AS n
              FROM venue_positions v2
             WHERE v2.user_id = %s AND v2.network = %s AND v2.strategy_session_id IS NULL
               AND v2.source IS NULL AND v2.open_ts IS NOT NULL
          ) m
         WHERE v.id = m.vid AND m.n = 1 AND m.sid IS NOT NULL
        """,
        (int(user_id), network),
    )
    execute(
        """
        UPDATE venue_positions
           SET source = 'manual', attributed_by = 'default'
         WHERE user_id = %s AND network = %s AND strategy_session_id IS NULL AND source IS NULL
           AND is_open = false AND update_ts < now() - interval '10 minutes'
        """,
        (int(user_id), network),
    )
    execute(
        f"""
        UPDATE strategy_sessions s
           SET venue_realized_pnl = CASE WHEN s.strategy = 'dn' AND EXISTS (
                 SELECT 1 FROM {table} t
                  WHERE t.strategy_session_id = s.id AND t.user_id = s.user_id
                    AND COALESCE(t.product_id, 0) <> 0
                    AND t.status IN ('filled', 'closed', 'partially_filled')
                    AND NOT EXISTS (SELECT 1 FROM venue_positions w
                                     WHERE w.strategy_session_id = s.id AND w.product_id = t.product_id)
               ) THEN NULL ELSE agg.pnl END,
               venue_trade_count = agg.n
          FROM (
            SELECT strategy_session_id AS sid, SUM(realized_pnl) AS pnl, COUNT(*) AS n
              FROM venue_positions
             WHERE user_id = %s AND network = %s AND strategy_session_id IS NOT NULL
             GROUP BY strategy_session_id
          ) agg
         WHERE s.id = agg.sid AND s.user_id = %s
        """,
        (int(user_id), network, int(user_id)),
    )
    # What a stopped run left open (a restart, a close that failed) is closed by an order that is
    # not the run's. The window has the PnL of that close, so its fee belongs to the result too.
    execute(
        f"""
        UPDATE strategy_sessions s
           SET total_fees_paid = w.fees
          FROM (
            SELECT strategy_session_id AS sid, SUM(open_fee + close_fee) AS fees, MAX(update_ts) AS closed_at,
                   MAX(avg_entry_price) AS price
              FROM venue_positions
             WHERE user_id = %s AND network = %s AND strategy_session_id IS NOT NULL
             GROUP BY strategy_session_id
            HAVING bool_and(NOT is_open)
          ) w
         WHERE s.id = w.sid AND s.user_id = %s AND s.status <> 'running'
           AND s.strategy IN ('grid', 'rgrid', 'dgrid', 'mid')
           AND w.closed_at > s.stopped_at AND w.fees > s.total_fees_paid
           AND abs(COALESCE((
                 SELECT SUM(CASE WHEN lower(t.side) IN ('long', 'buy') THEN 1 ELSE -1 END
                            * abs(COALESCE(NULLIF(t.base_filled_x18, 0) / 1e18, NULLIF(t.fill_size, 0), t.size, 0)))
                   FROM {table} t
                  WHERE t.strategy_session_id = s.id AND t.user_id = s.user_id
                    AND t.status IN ('filled', 'closed', 'partially_filled')
                    AND COALESCE(t.filled_at, t.created_at) >= s.started_at), 0)) * w.price >= 1
        """,
        (int(user_id), network, int(user_id)),
    )


def get_venue_positions(
    user_id: int, network: str, *, limit: int = 200, offset: int = 0,
    session_id: int | None = None, include_open: bool = True,
) -> list[dict]:
    """Venue position windows of the linked wallet, newest first (by last
    change), joined with the owning session's strategy label. One session's
    windows are returned whichever wallet it ran on. ``[]`` on any error."""
    where = "v.user_id = %s AND v.network = %s"
    params: list = [int(user_id), network]
    if session_id is not None:
        where += " AND v.strategy_session_id = %s"
        params.append(int(session_id))
    else:
        where += f" AND {_linked_wallet_only('v.subaccount', user_id)}"
    if not include_open:
        where += " AND v.is_open = false"
    params.extend([int(limit), int(offset)])
    try:
        return query_all(
            f"""
            SELECT v.*, s.strategy AS session_strategy, s.product_name AS session_product
              FROM venue_positions v
              LEFT JOIN strategy_sessions s ON s.id = v.strategy_session_id
             WHERE {where}
             ORDER BY v.update_ts DESC NULLS LAST, v.open_id DESC
             LIMIT %s OFFSET %s
            """,
            tuple(params),
        )
    except Exception:
        return []


def get_venue_position(user_id: int, network: str, row_id: int) -> Optional[dict]:
    try:
        return query_one(
            """
            SELECT v.*, s.strategy AS session_strategy
              FROM venue_positions v
              LEFT JOIN strategy_sessions s ON s.id = v.strategy_session_id
             WHERE v.id = %s AND v.user_id = %s AND v.network = %s
            """,
            (int(row_id), int(user_id), network),
        )
    except Exception:
        return None


def count_venue_positions(user_id: int, network: str, *, session_id: int | None = None) -> int:
    where = "user_id = %s AND network = %s"
    params: list = [int(user_id), network]
    if session_id is not None:
        where += " AND strategy_session_id = %s"
        params.append(int(session_id))
    else:
        where += f" AND {_linked_wallet_only('subaccount', user_id)}"
    try:
        row = query_one(f"SELECT count(*) AS n FROM venue_positions WHERE {where}", tuple(params))
        return int((row or {}).get("n") or 0)
    except Exception:
        return 0


def get_stale_open_venue_windows(
    user_id: int, network: str, subaccount: str, returned: list[int], limit: int,
) -> list[dict]:
    """Windows of this wallet the ledger holds as open and the venue's newest
    page (``returned`` open ids) did not include, least recently read first."""
    return query_all(
        """
        SELECT id, open_id, product_id FROM venue_positions
         WHERE user_id = %s AND network = %s AND is_open = true
           AND (COALESCE(subaccount, '') = '' OR left(lower(subaccount), 42) = left(lower(%s), 42))
           AND NOT (open_id = ANY(%s::numeric[]))
         ORDER BY synced_at ASC NULLS FIRST, id
         LIMIT %s
        """,
        (int(user_id), network, str(subaccount), [int(i) for i in returned], int(limit)),
    )


def touch_venue_window(row_id: int) -> None:
    execute("UPDATE venue_positions SET synced_at = now() WHERE id = %s", (int(row_id),))


def get_venue_pnl_windows(user_id: int, network: str) -> dict:
    """Realized PnL per period from the venue position ledger. What a window
    realized before its last change counts when it happened
    (``venue_pnl_bookings``), the rest at the last change (its close for a
    closed window). Wins/losses count
    CLOSED windows. ``{}`` when the user has no windows yet (so the caller can
    show 'syncing' instead of a fabricated number) or on error."""
    try:
        row = query_one(
            f"""
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(realized_pnl - b.total) FILTER (WHERE update_ts > now() - interval '24 hours'), 0)
                     + COALESCE(SUM(b.p24), 0) AS p24,
                   COALESCE(SUM(realized_pnl - b.total) FILTER (WHERE update_ts > now() - interval '7 days'), 0)
                     + COALESCE(SUM(b.p7), 0) AS p7,
                   COALESCE(SUM(realized_pnl - b.total) FILTER (WHERE update_ts > now() - interval '30 days'), 0)
                     + COALESCE(SUM(b.p30), 0) AS p30,
                   COALESCE(SUM(realized_pnl), 0) AS pall,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl > 0) AS wins,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl < 0) AS losses,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl > 0 AND update_ts > now() - interval '24 hours') AS wins_24h,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl < 0 AND update_ts > now() - interval '24 hours') AS losses_24h,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl > 0 AND update_ts > now() - interval '7 days') AS wins_7d,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl < 0 AND update_ts > now() - interval '7 days') AS losses_7d,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl > 0 AND update_ts > now() - interval '30 days') AS wins_30d,
                   COUNT(*) FILTER (WHERE is_open = false AND realized_pnl < 0 AND update_ts > now() - interval '30 days') AS losses_30d
              FROM venue_positions
             CROSS JOIN LATERAL (
               SELECT COALESCE(SUM(pnl), 0) AS total,
                      SUM(pnl) FILTER (WHERE booked_at > now() - interval '24 hours') AS p24,
                      SUM(pnl) FILTER (WHERE booked_at > now() - interval '7 days') AS p7,
                      SUM(pnl) FILTER (WHERE booked_at > now() - interval '30 days') AS p30
                 FROM venue_pnl_bookings WHERE venue_position_id = venue_positions.id
             ) b
             WHERE user_id = %s AND network = %s
               AND {_linked_wallet_only('subaccount', user_id)}
            """,
            (int(user_id), network),
        )
    except Exception:
        return {}
    if not row or int(row.get("n") or 0) == 0:
        return {}
    dec = lambda v: Decimal(str(v or 0))  # noqa: E731
    return {
        "count": int(row.get("n") or 0),
        "pnl_windows": {"24h": dec(row.get("p24")), "7d": dec(row.get("p7")), "30d": dec(row.get("p30")), "all": dec(row.get("pall"))},
        "wins": int(row.get("wins") or 0),
        "losses": int(row.get("losses") or 0),
        "wins_windows": {"24h": int(row.get("wins_24h") or 0), "7d": int(row.get("wins_7d") or 0), "30d": int(row.get("wins_30d") or 0), "all": int(row.get("wins") or 0)},
        "losses_windows": {"24h": int(row.get("losses_24h") or 0), "7d": int(row.get("losses_7d") or 0), "30d": int(row.get("losses_30d") or 0), "all": int(row.get("losses") or 0)},
    }


def stamp_fill_venue_fields(
    network: str, row_id: int, *, product_id: int | None, builder_id: int | None,
    builder_fee_x18: str | int | None, filled_at=None,
) -> None:
    """Write the venue-authoritative fields the SDK match model used to drop
    onto an existing fill row: the product (was 0 for every Nado-UI fill),
    the builder id from the order appendix, the venue builder fee, and the
    venue fill time. Only fills in missing values — never overwrites real ones."""
    table = _trades_table(network)
    try:
        execute(
            f"""
            UPDATE {table}
               SET product_id = CASE WHEN COALESCE(product_id, 0) = 0 AND %s IS NOT NULL THEN %s ELSE product_id END,
                   builder_id = COALESCE(builder_id, %s),
                   builder_fee_x18 = COALESCE(builder_fee_x18, %s),
                   filled_at = CASE WHEN %s IS NOT NULL AND (filled_at IS NULL OR filled_at = created_at) THEN %s ELSE filled_at END
             WHERE id = %s
            """,
            (product_id, product_id, builder_id, builder_fee_x18, filled_at, filled_at, int(row_id)),
        )
    except Exception:  # policy: degrade-ok(stamping is best-effort; the next sync retries)
        pass


def get_analytics_fills(user_id: int, network: str) -> list[dict]:
    """Every venue-confirmed fill for a user — the COMPLETE ledger behind the
    portfolio analytics (volume / fees / realized PnL).

    The card previously aggregated volume from a transient
    ``client.get_matches(limit=200)`` list while PnL came from this table, so
    the two disagreed (Volume $0.00 next to Realized +$16.73) and "All" volume
    was capped at 200 fills. One source now feeds both.

    Deduped per ``submission_idx`` + order (unique per match — verified on
    mainnet; both sides of a self-match share the idx), so
    the bot's synthetic close rows and duplicate recorder rows never
    double-count. ``[]`` on any error so the deck never raises.

    Product-less fills (``product_id = 0``) are INCLUDED: they are real venue
    fills (every Nado-UI trade synced through the SDK match model landed
    without a product, 1,700+ rows on one account) and excluding them
    under-counted Nado volume and fees on every window (2026-09-16).
    """
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    try:
        return query_all(
            f"""
            SELECT DISTINCT ON (submission_idx, COALESCE(order_digest, ''))
                   product_id, product_name, side,
                   fill_size, size, fill_price, price,
                   base_filled_x18, quote_filled_x18, fee_x18,
                   fill_fee, fees, builder_fee, via_nadobro,
                   builder_id, builder_fee_x18, strategy_session_id, source,
                   COALESCE(filled_at, created_at) AS filled_at
            FROM {table}
            WHERE user_id = %s
              AND submission_idx IS NOT NULL
              AND {_linked_wallet_only('subaccount', user_id)}
              AND status IN ('filled', 'closed', 'partially_filled')
            ORDER BY submission_idx, COALESCE(order_digest, ''), COALESCE(filled_at, created_at), id
            """,
            (int(user_id),),
        )
    except Exception:
        return []


def backfill_via_nadobro(network: str, limit: int = 5000) -> int:
    """Stamp ``via_nadobro`` on historical fills by matching their
    ``order_digest`` against ``order_intents`` (the registry every bot-placed
    order writes). Rows with no intent are stamped FALSE = traded on the Nado
    UI. Idempotent; returns the number of rows updated."""
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    try:
        row = execute_returning(
            f"""
            WITH target AS (
                SELECT id FROM {table}
                WHERE via_nadobro IS NULL
                  AND submission_idx IS NOT NULL
                LIMIT %s
            )
            UPDATE {table} t
               SET via_nadobro = (
                     t.order_digest IS NOT NULL
                     AND EXISTS (SELECT 1 FROM order_intents oi
                                  WHERE oi.order_digest = t.order_digest)
                   )
              FROM target
             WHERE t.id = target.id
            RETURNING (SELECT COUNT(*) FROM target) AS n
            """,
            (int(limit),),
        )
        return int((row or {}).get("n") or 0)
    except Exception:
        return 0


def get_paired_trades(
    user_id: int,
    network: str,
    *,
    product_id: int | None = None,
    closed_only: bool = False,
    limit: int | None = None,
) -> list[dict]:
    """Per-position round-trips for a user's NORMAL + engine trades, paired from
    the authoritative venue fill ledger so each open is matched to its close and a
    per-trade PnL card (entry/exit/PnL/fees) can be built.

    Source = venue-confirmed fills only (``submission_idx IS NOT NULL``), deduped
    per ``submission_idx`` so the bot's synthetic ``MARKET_CLOSE`` rows and any
    duplicate recorder/match pair can never double-count. Pairing is position-
    aware (see ``portfolio_calculator.pair_fills_into_trades``). Returns newest
    closed trades first, with any still-open position last. ``[]`` on any error."""
    from src.nadobro.quant.portfolio_calculator import pair_fills_into_trades

    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    # product_id 0 = product-less venue fills (this indexer's match feed carries no
    # product_id); excluded so per-product pairing never mixes BTC with ETH.
    where = ["user_id = %s", "submission_idx IS NOT NULL", "COALESCE(product_id, 0) <> 0",
             _linked_wallet_only("subaccount", user_id)]
    params: list = [int(user_id)]
    if product_id is not None:
        where.append("product_id = %s")
        params.append(int(product_id))
    try:
        rows = query_all(
            f"""
            SELECT DISTINCT ON (submission_idx, COALESCE(order_digest, ''))
                   product_id, side, fill_size, size, fill_price, price,
                   base_filled_x18, quote_filled_x18, fee_x18, fill_fee, fees, builder_fee,
                   submission_idx, COALESCE(filled_at, created_at) AS filled_at
            FROM {table}
            WHERE {" AND ".join(where)}
            ORDER BY submission_idx, COALESCE(order_digest, ''), COALESCE(filled_at, created_at)
            """,
            tuple(params),
        )
    except Exception:
        return []
    trades = [t.to_dict() for t in pair_fills_into_trades(rows)]
    if closed_only:
        trades = [t for t in trades if t.get("closed")]
    # Newest first (open trade, with no closed_at, sorts to the top).
    trades.sort(key=lambda t: (t.get("closed_at") is not None, t.get("closed_at") or ""), reverse=True)
    if limit is not None and int(limit) > 0:
        trades = trades[: int(limit)]
    return trades


def get_session_recent_fills(
    session_id: int, network: str, limit: int = 10, user_id: Optional[int] = None
) -> list:
    """Most recent recorded fills for a session, newest first — powers
    /mm_fills for engine strategies. Scoped per ``user_id`` + ``strategy_session_id``
    (see _session_match_where); ``user_id`` auto-resolves from the session and an
    unresolvable owner yields [] rather than an account-wide query."""
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    if user_id is None:
        user_id = _resolve_session_user_id(session_id)
        if user_id is None:
            return []
    where, params = _session_match_where(session_id, user_id)
    try:
        return query_all(
            f"""
            SELECT side, COALESCE(fill_size, size) AS size,
                   COALESCE(NULLIF(fill_price, 0), price) AS price,
                   EXTRACT(EPOCH FROM COALESCE(filled_at, created_at)) AS ts
            FROM {table}
            WHERE ({where})
              AND status IN ('filled', 'closed', 'partially_filled')
            ORDER BY COALESCE(filled_at, created_at) DESC
            LIMIT %s
            """,
            (*params, int(max(1, limit))),
        )
    except Exception:
        return []


def get_open_position_rows_for_product(user_id: int, network: str, product_id: int) -> list:
    """Open ``positions`` rows for one product (cross + each isolated child),
    kept fresh by ``nado_sync``. Carries the venue-authoritative unrealized PnL
    (``est_pnl``), entry, liq price, margin and leverage that Nado shows.
    Returns [] on any error (read-only display path must never raise)."""
    try:
        return query_all(
            """
            SELECT side, size, avg_entry_price, est_liq_price, est_pnl, notional_value,
                   margin_used, leverage, isolated,
                   EXTRACT(EPOCH FROM synced_at) AS synced_ts
            FROM positions
            WHERE user_id = %s AND network = %s AND product_id = %s
              AND status = 'open' AND closed_at IS NULL
            """,
            (int(user_id), str(network), int(product_id)),
        )
    except Exception:
        return []


def get_open_order_product_ids(user_id: int, network: str) -> list[int]:
    """Products that hold an open/pending/armed order row for this user — the
    products a cancel sweep must at least look at when the whole-account read
    cannot be made (2026-09-03). Read-only, [] on any error."""
    try:
        rows = query_all(
            """
            SELECT DISTINCT product_id FROM open_orders
            WHERE user_id = %s AND network = %s
              AND status IN ('open', 'pending', 'armed') AND product_id IS NOT NULL
            """,
            (user_id, network),
        )
        return [int(r["product_id"]) for r in rows if r.get("product_id") is not None]
    except Exception:  # policy: degrade-ok(best-effort scope hint; the caller fails loud when the book stays unknown)
        return []


def get_recent_trade_product_ids(user_id: int, network: str, *, hours: int = 24) -> list[int]:
    """Products this user traded in the last ``hours`` — the scope hint for the
    portfolio poll's open-orders read (a running strategy's product shows up
    here from its first fill even before the sync has written an order row)."""
    try:
        rows = query_all(
            f"""
            SELECT DISTINCT product_id FROM {_trades_table(network)}
            WHERE user_id = %s AND product_id IS NOT NULL
              AND created_at > now() - (%s * interval '1 hour')
            """,
            (user_id, int(hours)),
        )
        return [int(r["product_id"]) for r in rows if r.get("product_id") is not None]
    except Exception:  # policy: degrade-ok(scope hint only; the heavy pass still sweeps the whole catalog)
        return []


def get_open_position_product_ids(user_id: int, network: str) -> list[int]:
    """Products with an open position row for this user (cross + isolated)."""
    try:
        rows = query_all(
            """
            SELECT DISTINCT product_id FROM positions
            WHERE user_id = %s AND network = %s AND status = 'open' AND closed_at IS NULL
            """,
            (user_id, network),
        )
        return [int(r["product_id"]) for r in rows if r.get("product_id") is not None]
    except Exception:  # policy: degrade-ok(best-effort scope hint; the caller fails loud when the book stays unknown)
        return []


def count_open_orders_for_product(user_id: int, network: str, product_id: int) -> int:
    """Resting order count for one product from the nado_sync-maintained
    ``open_orders`` table. Returns 0 on any error."""
    try:
        row = query_one(
            """
            SELECT COUNT(*) AS n FROM open_orders
            WHERE user_id = %s AND network = %s AND product_id = %s
              AND status IN ('open', 'pending', 'armed')
            """,
            (int(user_id), str(network), int(product_id)),
        )
        return int(row.get("n") or 0) if row else 0
    except Exception:
        return 0


def _run_funding(session_id: int, user_id: int, network: str, product_id: int, started_at, stopped_at) -> float:
    """The funding a run paid (negative: received) in its time window. Raises when unreadable.

    The venue charges the account's one netted position, which can hold more than the
    run: a position of the user's own, a copy or a Desk plan. Each payment is size x
    rate, so the run's part is its own signed size over the size charged; against an
    opposite position that is more than the payment, or a payment the other way."""
    suffix = "testnet" if str(network).lower() == "testnet" else "mainnet"
    rows = query_all(
        f"""
        WITH fills AS (
          SELECT COALESCE(filled_at, created_at) AS at, {_SIDE_SIGN} * {_FILL_BASE} AS base, submission_idx,
                 (strategy_session_id = %s AND COALESCE(source, '') <> 'manual') IS TRUE AS counted
            FROM {_trades_table(network)}
           WHERE user_id = %s AND product_id = %s AND status IN ('filled', 'closed', 'partially_filled')
        ), book AS (
          SELECT at, 0 AS seq, CASE WHEN counted THEN base ELSE 0 END AS run,
                 CASE WHEN counted THEN 0 ELSE base END AS other,
                 NULL::numeric AS amount, NULL::numeric AS charged
            FROM fills WHERE counted OR (submission_idx IS NOT NULL AND at >= %s)
          UNION ALL
          SELECT paid_at, 1, 0, 0, amount_x18 / 1e18, balance_amount_x18 / 1e18
            FROM funding_payments_{suffix}
           WHERE user_id = %s AND product_id = %s AND paid_at >= %s AND (%s IS NULL OR paid_at <= %s)
        ), held AS (
          SELECT seq, at, amount, charged, SUM(run) OVER (ORDER BY at, seq) AS run,
                 SUM(other) OVER (ORDER BY at, seq) + COALESCE((
                   SELECT (config_snapshot->>'baseline_size')::numeric FROM strategy_sessions WHERE id = %s), 0) AS other
            FROM book
        )
        SELECT at, amount, charged, run, other FROM held WHERE seq = 1 ORDER BY at
        """,
        (int(session_id), int(user_id), int(product_id), started_at,
         int(user_id), int(product_id), started_at, stopped_at, stopped_at, int(session_id)),
    )
    total = Decimal(0)
    for r in rows:
        amount, run, other = (Decimal(str(r[k])) for k in ("amount", "run", "other"))
        charged = abs(Decimal(str(r["charged"] or 0)))
        if abs(other) <= Decimal("1e-9") and charged <= abs(run) * Decimal("1.01"):
            total += amount                     # nobody else held any
        elif charged and abs(abs(run + other) - charged) <= Decimal("0.01") * charged:
            total += amount * run / (run + other)
        else:
            # Whose it is cannot be told. A cost is kept, so it is never hidden; money
            # received is not credited to the run.
            logger.warning(
                "funding share unknown session=%s at=%s amount=%s charged=%s run=%s other=%s: %s",
                session_id, r["at"], amount, charged, run, other,
                "counted in full" if amount > 0 else "not credited",
            )
            total += max(amount, Decimal(0))
    return float(total)


def rollup_engine_session_pnl_funding(session_id: int, network: str) -> dict:
    """Engine-strategy finalize: source realized PnL + funding that the legacy
    human-column rollup can't see, and write them onto the session.

    Engine fills are bridged into ``trades_<network>`` by ``DbTradeRecorder``
    (human volume/fees, ``realized_pnl`` left NULL — grid PnL is not per-fill).
    The authoritative realized PnL comes from the venue's per-match
    ``realized_pnl_x18`` (back-linked to the session once the engine writes
    ``order_intents``); when the venue sync hasn't caught up we fall back to the
    recorder rows' buy/sell/fee decomposition (the same math the engine's
    ``engine_position_hold`` would give). Funding is the run's share of the venue's
    ``funding_payments_<network>`` feed for the session's product/window (``_run_funding``).

    Must run AFTER ``rollup_session_from_trades`` (which zeroes ``realized_pnl``
    for engine sessions); this overwrites with the correct value. Gated by the
    caller to engine strategies so legacy sessions are never touched.

    Returns the resolved ``{realized_pnl, total_funding_paid}`` (empty on error).
    """
    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    try:
        sess = query_one(
            "SELECT user_id, product_id, started_at, stopped_at FROM strategy_sessions WHERE id = %s",
            (int(session_id),),
        )
    except Exception:
        return {}
    if not sess:
        return {}

    # 1) Venue-authoritative realized PnL (per-match), with recorder-row
    #    buy/sell/fee fallback when the venue sync hasn't tagged matches yet.
    #    Shared with /mm_status's live read so both surfaces agree. Scoped to
    #    the session owner so finalize never mixes in another user's fills.
    product_id = sess.get("product_id")
    started_at = sess.get("started_at")
    stopped_at = sess.get("stopped_at")
    realized_pnl = _session_realized_pnl(
        int(session_id), table, int(sess["user_id"]) if sess.get("user_id") is not None else None
    )

    # 2) Funding: realized funding payments on the session's product within the
    #    session window (paid-positive, matching total_funding_paid convention).
    funding: Optional[float] = 0.0
    if product_id is not None and started_at is not None:
        try:
            funding = _run_funding(
                int(session_id), int(sess["user_id"]), network, int(product_id), started_at, stopped_at)
        except Exception:  # a failed read must not erase the funding already paid
            logger.warning("funding of session %s unreadable", session_id, exc_info=True)
            funding = None

    totals = {"realized_pnl": realized_pnl}
    if funding is not None:
        totals["total_funding_paid"] = funding
    try:
        update_strategy_session(int(session_id), totals)
    except Exception:
        pass
    return totals


def get_strategy_sessions_by_user(
    user_id: int,
    strategy: str = None,
    network: str = None,
    limit: int = 50,
) -> list:
    conditions = ["user_id = %s"]
    params: list = [user_id]
    if strategy:
        conditions.append("strategy = %s")
        params.append(strategy)
    if network:
        conditions.append("network = %s")
        params.append(network)
    params.append(limit)
    where = " AND ".join(conditions)
    return query_all(
        f"SELECT * FROM strategy_sessions WHERE {where} ORDER BY started_at DESC LIMIT %s",
        params,
    )


def get_active_strategy_session(user_id: int, network: str) -> Optional[dict]:
    return query_one(
        "SELECT * FROM strategy_sessions WHERE user_id = %s AND network = %s AND status = 'running' ORDER BY started_at DESC LIMIT 1",
        (user_id, network),
    )


def get_running_strategy_sessions(user_id: int, network: str | None = None) -> list:
    """All sessions still marked running (used for status display and supersede on new start)."""
    conditions = ["user_id = %s", "status = 'running'"]
    params: list = [user_id]
    if network:
        conditions.append("network = %s")
        params.append(network)
    where = " AND ".join(conditions)
    return query_all(
        f"SELECT * FROM strategy_sessions WHERE {where} ORDER BY started_at DESC",
        tuple(params),
    )


# ---------------------------------------------------------------------------
# Fill Sync Queue ORM
# ---------------------------------------------------------------------------

def insert_overlay_signal(data: dict) -> Optional[int]:
    """Persist one financial-overlay signal + the bounded action it applied.
    Best-effort — the caller wraps this so a log failure never breaks a tick."""
    cols = [
        "user_id", "network", "strategy", "product_id", "product_name",
        "strategy_session_id", "bias", "regime", "confidence", "entry_ok",
        "scale", "spread_mult", "sl_pct", "tp_pct",
    ]
    json_cols = {"action_json", "reasons_json", "risks_json"}
    filtered = {k: v for k, v in data.items() if k in cols and v is not None}
    payload = dict(filtered)
    for jc in json_cols:
        if data.get(jc) is not None:
            payload[jc] = json.dumps(data[jc])
    col_names = list(payload.keys())
    if not col_names:
        return None
    vals = [payload[c] for c in col_names]
    query = pgsql.SQL("INSERT INTO overlay_signals ({}) VALUES ({}) RETURNING id").format(
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in col_names),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(col_names)),
    )
    row = execute_returning(query, vals)
    return row["id"] if row else None


def get_overlay_signals(user_id: int, network: str, since=None, limit: int = 500) -> list:
    """Recent financial-overlay signals for a user/network (newest first). Used
    for audit. ``[]`` on any error."""
    try:
        clauses = ["user_id = %s", "network = %s"]
        params: list = [int(user_id), str(network)]
        if since is not None:
            clauses.append("ts >= %s")
            params.append(since)
        params.append(int(limit))
        return query_all(
            f"SELECT strategy, product_name, bias, regime, confidence, entry_ok, "
            f"scale, spread_mult, action_json, reasons_json, risks_json, ts "
            f"FROM overlay_signals WHERE {' AND '.join(clauses)} "
            f"ORDER BY ts DESC LIMIT %s",
            tuple(params),
        ) or []
    except Exception:
        return []


def insert_signal_outcome(data: dict) -> Optional[int]:
    """Persist one graded outcome for an overlay signal at one horizon.

    Idempotent by ``(signal_id, horizon)`` — a re-run of the scorer over the same
    window is a no-op and returns ``None`` rather than duplicating the row. Like
    ``insert_overlay_signal`` this filters against an explicit column allowlist,
    so a new column means editing the migration, ``db.py``'s startup DDL, AND
    this list.
    """
    cols = [
        "signal_id", "user_id", "network", "strategy", "product_id",
        "product_name", "ts_signal", "mid_at_signal", "bias", "regime",
        "confidence", "horizon", "fwd_return", "excursion_up",
        "excursion_down", "directional_hit", "bars_used",
    ]
    # ``directional_hit`` is deliberately nullable (a neutral call cannot be
    # right or wrong), so filter on presence, not truthiness.
    payload = {k: v for k, v in data.items() if k in cols and v is not None}
    col_names = list(payload.keys())
    if not col_names:
        return None
    vals = [payload[c] for c in col_names]
    query = pgsql.SQL(
        "INSERT INTO signal_outcomes ({}) VALUES ({}) "
        "ON CONFLICT (signal_id, horizon) DO NOTHING RETURNING id"
    ).format(
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in col_names),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(col_names)),
    )
    row = execute_returning(query, vals)
    return row["id"] if row else None


def get_ungraded_signals(
    horizon: str,
    *,
    ready_before,
    not_older_than,
    limit: int = 500,
) -> list:
    """Overlay signals old enough for ``horizon`` to be knowable but not yet graded.

    ``ready_before`` is ``now - horizon`` (the outcome exists) and
    ``not_older_than`` bounds the backlog so a long outage doesn't make the
    scorer chew through months of history on one pass. Oldest first, so repeated
    runs drain the queue in order. ``[]`` on any error — grading is best-effort
    and must never break the scheduler.
    """
    try:
        return query_all(
            "SELECT s.id, s.user_id, s.network, s.strategy, s.product_id, "
            "s.product_name, s.ts, s.bias, s.regime, s.confidence "
            "FROM overlay_signals s "
            "LEFT JOIN signal_outcomes o "
            "  ON o.signal_id = s.id AND o.horizon = %s "
            "WHERE o.id IS NULL AND s.ts <= %s AND s.ts >= %s "
            "ORDER BY s.ts ASC LIMIT %s",
            (str(horizon), ready_before, not_older_than, int(limit)),
        ) or []
    except Exception:
        return []


def get_signal_outcomes(
    *,
    user_id: Optional[int] = None,
    network: Optional[str] = None,
    horizon: Optional[str] = None,
    since=None,
    limit: int = 5000,
    across_users: bool = False,
) -> list:
    """Graded signal outcomes for metrics (newest first).

    Two intended readers: the ``/structure`` card reads ONE user's slice, while
    the nightly weight fit reads across users to get a sample large enough to be
    worth anything. ``[]`` on any error.

    Cross-user reads must be asked for: pass ``across_users=True``. A bare call
    with no ``user_id`` raises rather than quietly returning every user's rows,
    so a handler that forgets to scope the query fails closed instead of leaking.
    ``user_id`` still wins when both are supplied — ``across_users`` only unlocks
    the unscoped read, it does not widen a scoped one.
    """
    if user_id is None and not across_users:
        raise ValueError(
            "get_signal_outcomes requires user_id, or across_users=True for the "
            "aggregate (cross-user) read"
        )
    try:
        clauses: list = []
        params: list = []
        if user_id is not None:
            clauses.append("user_id = %s")
            params.append(int(user_id))
        if network is not None:
            clauses.append("network = %s")
            params.append(str(network))
        if horizon is not None:
            clauses.append("horizon = %s")
            params.append(str(horizon))
        if since is not None:
            clauses.append("ts_signal >= %s")
            params.append(since)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(int(limit))
        return query_all(
            "SELECT signal_id, user_id, network, strategy, product_id, "
            "product_name, ts_signal, mid_at_signal, bias, regime, confidence, "
            "horizon, fwd_return, excursion_up, excursion_down, "
            "directional_hit, bars_used "
            f"FROM signal_outcomes {where}"
            "ORDER BY ts_signal DESC LIMIT %s",
            tuple(params),
        ) or []
    except Exception:
        return []


def insert_fill_sync(data: dict) -> Optional[int]:
    cols = ["trade_id", "network", "user_id", "subaccount_hex", "order_digest", "product_id", "placed_at_ts"]
    filtered = {k: v for k, v in data.items() if k in cols and v is not None}
    filtered["credited_fill_size"] = 0
    col_names = list(filtered.keys())
    vals = [filtered[c] for c in col_names]
    query = pgsql.SQL("INSERT INTO fill_sync_queue ({}) VALUES ({}) RETURNING id").format(
        pgsql.SQL(", ").join(pgsql.Identifier(c) for c in col_names),
        pgsql.SQL(", ").join(pgsql.Placeholder() * len(col_names)),
    )
    row = execute_returning(
        query,
        vals,
    )
    return row["id"] if row else None


def get_pending_fill_syncs(limit: int = 100) -> list:
    return query_all(
        "SELECT * FROM fill_sync_queue WHERE status = 'pending' ORDER BY created_at ASC LIMIT %s",
        (limit,),
    )


def claim_pending_fill_syncs(limit: int = 100, stale_after_minutes: int = 10) -> list:
    """Atomically claim pending fill-sync rows for one worker/process.

    Rows ROTATE: never-tried first, then least recently tried. Ordering by age
    alone handed every tick the same oldest rows, so ten resting limit orders
    blocked every other user's fill. A row is re-tried no sooner than 1/30 of
    its age, capped at 2 minutes: a young order is checked on every tick, one
    that has been resting for hours costs a venue read every couple of minutes.
    """
    return query_all(
        """
        WITH claim AS (
            SELECT id
            FROM fill_sync_queue
            WHERE (status = 'pending'
                   AND (last_attempt_at IS NULL
                        OR last_attempt_at <= now() - LEAST((now() - created_at) / 30, interval '2 minutes')))
               OR (status = 'processing' AND claimed_at < now() - (%s * interval '1 minute'))
            ORDER BY last_attempt_at ASC NULLS FIRST, created_at ASC
            FOR UPDATE SKIP LOCKED
            LIMIT %s
        )
        UPDATE fill_sync_queue q
        SET status = 'processing',
            claimed_at = now(),
            last_attempt_at = now(),
            attempts = attempts + 1
        FROM claim
        WHERE q.id = claim.id
        RETURNING q.*
        """,
        (int(stale_after_minutes), int(limit)),
    )


def release_fill_sync(sync_id: int):
    execute(
        "UPDATE fill_sync_queue SET status = 'pending', claimed_at = NULL WHERE id = %s AND status = 'processing'",
        (sync_id,),
    )


def resolve_fill_sync(sync_id: int):
    execute(
        "UPDATE fill_sync_queue SET status = 'resolved', claimed_at = NULL, resolved_at = %s WHERE id = %s",
        (datetime.now(timezone.utc).isoformat(), sync_id),
    )


def claim_fill_sync_credit(sync_id: int, filled_size: float, *, legacy_credited: float = 0.0) -> float:
    """Base size of this order not yet credited to the user's volume; marks it
    credited in the same statement, so no fill is ever credited twice. The
    amount lives on the queue row because nado_sync writes the trade row's
    ``fill_size`` too. ``legacy_credited`` stands in for a row queued before the
    column existed."""
    row = execute_returning(
        """
        UPDATE fill_sync_queue q
           SET credited_fill_size = GREATEST(p.credited, %s)
          FROM (SELECT id, COALESCE(credited_fill_size, %s) AS credited
                  FROM fill_sync_queue WHERE id = %s FOR UPDATE) p
         WHERE q.id = p.id
        RETURNING GREATEST(%s - p.credited, 0) AS uncredited
        """,
        (float(filled_size), float(legacy_credited), int(sync_id), float(filled_size)),
    )
    return float((row or {}).get("uncredited") or 0.0)


def expire_fill_sync(sync_id: int):
    execute(
        "UPDATE fill_sync_queue SET status = 'expired', claimed_at = NULL, resolved_at = %s WHERE id = %s",
        (datetime.now(timezone.utc).isoformat(), sync_id),
    )


def increment_fill_sync_attempts(sync_id: int):
    execute(
        "UPDATE fill_sync_queue SET attempts = attempts + 1 WHERE id = %s",
        (sync_id,),
    )


# ---------------------------------------------------------------------------
# Order Intent ORM
# ---------------------------------------------------------------------------

def get_order_intent_row(intent_id: str) -> Optional[dict]:
    row = query_one(
        "SELECT intent_id, status, value, trade_id, order_digest, created_at, updated_at FROM order_intents WHERE intent_id = %s",
        (str(intent_id),),
    )
    if not row:
        return None
    value = row.get("value") or {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            value = {}
    payload = dict(value)
    payload.setdefault("intent_id", row.get("intent_id"))
    payload["status"] = row.get("status") or payload.get("status")
    if row.get("trade_id") is not None:
        payload["trade_id"] = row.get("trade_id")
    if row.get("order_digest"):
        payload["order_digest"] = row.get("order_digest")
    if row.get("created_at") is not None:
        payload.setdefault("created_at", row.get("created_at"))
    if row.get("updated_at") is not None:
        payload.setdefault("updated_at", row.get("updated_at"))
    return payload


def reserve_order_intent_row(intent_id: str, payload: dict, stale_after_seconds: int = 120) -> Optional[dict]:
    stored = json.dumps(payload)
    return execute_returning(
        """
        INSERT INTO order_intents (intent_id, status, value, trade_id, order_digest)
        VALUES (%s, %s, %s::jsonb, %s, %s)
        ON CONFLICT (intent_id) DO UPDATE
        SET status = EXCLUDED.status,
            value = EXCLUDED.value,
            trade_id = EXCLUDED.trade_id,
            order_digest = EXCLUDED.order_digest,
            updated_at = now()
        WHERE order_intents.status NOT IN ('pending', 'recorded', 'submitted', 'filled')
           OR order_intents.updated_at < now() - (%s * interval '1 second')
        RETURNING intent_id, status, value, trade_id, order_digest, created_at, updated_at
        """,
        (
            str(intent_id),
            str(payload.get("status") or "pending"),
            stored,
            payload.get("trade_id"),
            payload.get("order_digest"),
            int(stale_after_seconds),
        ),
    )


def update_order_intent_row(intent_id: str, payload: dict) -> Optional[dict]:
    # A payload that was read from the row carries its two time columns, which are not JSON.
    value = {k: v for k, v in payload.items() if k not in ("created_at", "updated_at")}
    return execute_returning(
        """
        UPDATE order_intents
        SET status = %s,
            value = %s::jsonb,
            trade_id = %s,
            order_digest = %s,
            updated_at = now()
        WHERE intent_id = %s
        RETURNING intent_id, status, value, trade_id, order_digest, created_at, updated_at
        """,
        (
            str(payload.get("status") or "pending"),
            json.dumps(value),
            payload.get("trade_id"),
            payload.get("order_digest"),
            str(intent_id),
        ),
    )


def _vault_watch_table(network: str) -> str:
    if network not in _VALID_NETWORKS:
        raise ValueError(f"Invalid network: {network}")
    return f"vault_deposit_watch_{network}"


def _vault_lp_events_table(network: str) -> str:
    if network not in _VALID_NETWORKS:
        raise ValueError(f"Invalid network: {network}")
    return f"vault_lp_events_{network}"


def get_vault_deposit_watch(telegram_id: int, network: str = "mainnet") -> dict | None:
    table = _vault_watch_table(network)
    return query_one(f"SELECT * FROM {table} WHERE user_id = %s", (telegram_id,))


def set_vault_deposit_watch(
    telegram_id: int,
    *,
    enabled: bool,
    network: str = "mainnet",
    last_seen_mintable_usdt0: float | None = None,
) -> None:
    table = _vault_watch_table(network)
    existing = get_vault_deposit_watch(telegram_id, network)
    if existing:
        if last_seen_mintable_usdt0 is not None:
            execute(
                f"""UPDATE {table}
                    SET enabled = %s, last_seen_mintable_usdt0 = %s, updated_at = now()
                    WHERE user_id = %s""",
                (enabled, last_seen_mintable_usdt0, telegram_id),
            )
        else:
            execute(
                f"UPDATE {table} SET enabled = %s, updated_at = now() WHERE user_id = %s",
                (enabled, telegram_id),
            )
        return
    execute(
        f"""INSERT INTO {table} (user_id, enabled, last_seen_mintable_usdt0)
            VALUES (%s, %s, %s)""",
        (telegram_id, enabled, float(last_seen_mintable_usdt0 or 0.0)),
    )


def update_vault_watch_last_mintable(
    telegram_id: int,
    mintable_usdt0: float,
    network: str = "mainnet",
) -> None:
    table = _vault_watch_table(network)
    execute(
        f"""UPDATE {table}
            SET last_seen_mintable_usdt0 = %s, updated_at = now()
            WHERE user_id = %s""",
        (mintable_usdt0, telegram_id),
    )


def get_enabled_vault_deposit_watches(network: str = "mainnet") -> list:
    table = _vault_watch_table(network)
    return query_all(
        f"SELECT * FROM {table} WHERE enabled = true ORDER BY user_id",
    )


def insert_vault_lp_event(
    telegram_id: int,
    *,
    event_type: str,
    quote_usdt0: float | None = None,
    nlp_amount: float | None = None,
    submission_idx: str | None = None,
    tx_digest: str | None = None,
    event_ts=None,
    network: str = "mainnet",
    subaccount: str | None = None,
) -> None:
    table = _vault_lp_events_table(network)
    # Archive rows (submission_idx NOT NULL) UPSERT so a corrected re-sync can
    # self-heal a previously mis-sized nlp_amount (e.g. rows written while the NLP
    # product id resolved to the wrong spot). Bot-audit rows (submission_idx NULL)
    # never match the partial unique index, so they always insert as before.
    execute(
        f"""INSERT INTO {table}
            (user_id, event_type, quote_usdt0, nlp_amount, submission_idx, tx_digest, event_ts, subaccount)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id, event_type, submission_idx) WHERE submission_idx IS NOT NULL
            DO UPDATE SET
                quote_usdt0 = COALESCE(EXCLUDED.quote_usdt0, {table}.quote_usdt0),
                nlp_amount  = COALESCE(EXCLUDED.nlp_amount, {table}.nlp_amount),
                tx_digest   = COALESCE(EXCLUDED.tx_digest, {table}.tx_digest),
                event_ts    = COALESCE(EXCLUDED.event_ts, {table}.event_ts),
                subaccount  = COALESCE(EXCLUDED.subaccount, {table}.subaccount)""",
        (
            telegram_id,
            event_type,
            quote_usdt0,
            nlp_amount,
            submission_idx,
            tx_digest,
            event_ts,
            subaccount.lower() if subaccount else None,
        ),
    )


def get_vault_lp_events(
    telegram_id: int, network: str = "mainnet", limit: int = 500, *, subaccount: str,
) -> list:
    """One wallet's vault events: a user may have linked several over time."""
    table = _vault_lp_events_table(network)
    return query_all(
        f"""SELECT event_type, quote_usdt0, nlp_amount, submission_idx, tx_digest, event_ts
            FROM {table}
            WHERE user_id = %s AND subaccount = %s
            ORDER BY event_ts ASC NULLS LAST, id ASC
            LIMIT %s""",
        (telegram_id, str(subaccount).lower(), limit),
    )


def get_session_net_base_by_product(session_id: int, network: str) -> dict[int, Decimal]:
    """Net BASE this strategy session holds per product_id, from PERSISTED fills.

    DN-ATTRIBUTION. The engine's in-memory ``engine_position_hold`` cannot answer
    "what did THIS session buy?" reliably: ``EngineRuntime.start`` clears it for the
    controller id on every build, and prod session 167 showed it disagreeing with
    the venue outright (it recorded BTC-USDT0 as 0.00155 bought / 0.00155 sold —
    net flat — while the venue had filled 0.0031 and the user was left holding ~$99
    of unhedged spot).

    ``trades_<network>`` is the durable record of what actually filled, stamped with
    ``strategy_session_id``. For session 167 it correctly shows spot buys 0.0031 vs
    sells 0.00155, i.e. net +0.00155 — so a residual sweep sourced from here can
    close a genuine orphan while still never reaching a balance the session did not
    buy. It also survives a process restart, a worker handoff and a controller
    rebuild, which the in-memory hold does not.

    A trade the user made on the Nado site meanwhile is booked to the run too (the sync
    does so for every untagged fill of its time window). It may lower what the run holds
    (they closed part of it) but never add to it: a stop sold the user's own coins.

    Keyed by product_id on purpose: the DN controller's pair strings are
    ``BASE-USDT0`` / ``BASE-PERP`` while the fill rows carry venue product names
    (``KBTC``), so names do not join.
    """
    rows = query_all(
        f"""
        SELECT product_id,
               COALESCE(SUM(base) FILTER (WHERE NOT by_user), 0) AS own,
               COALESCE(SUM(base) FILTER (WHERE by_user), 0) AS by_user
          FROM (SELECT t.product_id, {_SIDE_SIGN} * {_FILL_BASE} AS base,
                       (t.via_nadobro IS FALSE AND NOT {_TAGGED_FOR_RUN}) AS by_user
                  FROM {_trades_table(network)} t
                 WHERE t.strategy_session_id = %s AND COALESCE(t.fill_size, 0) > 0) fills
         GROUP BY product_id
        """,
        (str(int(session_id)), int(session_id)),
    )
    out: dict[int, Decimal] = {}
    for r in (rows or []):
        try:
            pid = int(r["product_id"])
        except (TypeError, ValueError, KeyError):
            continue
        own, by_user = Decimal(str(r["own"] or 0)), Decimal(str(r["by_user"] or 0))
        if own * by_user < 0:
            own = own + by_user if abs(by_user) < abs(own) else Decimal(0)
        out[pid] = own
    return out


def get_bot_linked_digests(
    network: str, digests: list[str] | tuple[str, ...], *, session_id: int | None = None,
) -> set[str]:
    """Which of ``digests`` were placed BY THE BOT — i.e. carry an ``order_intents``
    row (every engine placement links its digest at placement time, every bot
    close tags its digest). Optionally narrowed to one strategy session.

    Used by the venue-trigger sweep on stop / restart: a Reverse Grid's entry
    rungs and its trailing stop are venue TRIGGER orders that the resting-order
    cancel never touches, so a stood-down session would leave them armed (a
    non-reduce-only rung firing later opens an unmanaged position). Cancelling
    every trigger on the product would also wipe a user's own manual TP/SL
    triggers, so the sweep cancels ONLY the digests this registry vouches for.
    Case-insensitive on the digest hex. Read-only; ``set()`` on any error.
    """
    wanted = sorted({str(d).strip().lower() for d in (digests or []) if str(d).strip()})
    if not wanted:
        return set()
    net = str(network or "").strip().lower()
    sql = """
        SELECT lower(order_digest) AS digest
        FROM order_intents
        WHERE order_digest IS NOT NULL
          AND lower(order_digest) = ANY(%s)
          AND (intent_id LIKE %s OR intent_id LIKE %s)
    """
    params: list = [wanted, f"engine:{net}:%", f"close:{net}:%"]
    if session_id is not None:
        sql += " AND (value->>'strategy_session_id') = %s"
        params.append(str(int(session_id)))
    try:
        rows = query_all(sql, tuple(params))
        return {str(r["digest"]) for r in rows if r.get("digest")}
    except Exception:  # policy: degrade-ok(the sweep then cancels nothing — never more than the bot owns)
        logger.warning("get_bot_linked_digests failed network=%s", network, exc_info=True)
        return set()
