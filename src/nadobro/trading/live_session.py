"""Authoritative live snapshot of a strategy session, sourced from Nado.

This is the single place that defines "what Nado shows for this session". It is
consumed by:

* the safety rails in ``bot_runtime._run_cycle`` — which fire SL/TP off the real
  session PnL (realized + **unrealized**), as a percentage of the configured
  margin;
* the ``/mm_status`` and ``/mm_fills`` dashboards.

PnL convention
--------------
``session_pnl = realized_pnl + unrealized_pnl - funding_paid``

**The SIZE is always the LIVE VENUE POSITION** for the product, **baseline-adjusted**:
we take out any position that already existed when the run started, so the figure
reflects only what THIS run did. This is the fix for the SL that failed to fire —
reconstructing the position from recorded fills undercounted it badly (0.008 vs 0.08
on Nado), so the session PnL read ~0 while the real position was past the stop.

**The unrealized PnL is price-only**, because fees and funding are subtracted once, here.
It is priced from the run's own fills at the current mark whenever they add up to exactly
the size the venue shows. The venue's own figures cover the ACCOUNT's position, and are
used only when the fills do not add up (a fill not recorded yet):

* a stored cross row carries the indexer's ``est_pnl`` = size x oracle - entry cost, as of
  its sync, with the entry blended or netted with whatever else the account holds there;
* ``v_quote_balance`` (every live read, ``unsettled``) is the account's whole running
  balance on the market: entry cost, fees, settled funding, and PnL already realized
  that the venue has not moved out of it yet, also from before the run. What part is
  which cannot be read from the venue. So the lower of it and of what the recorded
  fills say is used, and ``unrealized_estimated`` says so;
* a position smaller than the recorded fills (or none) has a close that is not recorded
  yet, and what that booked is unknown: also the lower of the two, and said;
* a position larger than the recorded fills, or on the other side (``beyond_fills``), holds
  a new fill of the run's or something the user just opened. Whoever asks reads the newest
  fills first; what those do not show is then not the run's (``fills_read``).

* ``unrealized_pnl`` — the run's part of the position, price-only (see above).
* ``realized_pnl`` — replayed from this run's fills at the real match price
  (gross of fees: the venue fee is stripped back out of the fee-inclusive
  ``quote_filled``); the recorder cash-flow fallback is used ONLY when the run is
  flat (see ``get_session_live_metrics``). Fees are a standalone metric, never in
  PnL, and ``session_pnl_net`` subtracts them exactly once.
* ``volume`` — real traded turnover on the product since the run started
  (``get_session_turnover``), to match Nado.
* ``funding_paid`` — paid-positive; reduces PnL. The run's share of each payment
  (``database._run_funding``).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple, Optional

from src.nadobro.quant.portfolio_calculator import derive_unrealized_pnl

logger = logging.getLogger(__name__)

# A positions row older than this (vs its ``synced_at``) is treated as stale and
# the snapshot prefers a direct venue read instead. ~2 portfolio-sync ticks.
_POSITION_STALE_SECONDS = 90.0

# A positions row synced before the run started describes the account BEFORE the
# run: a position the user closed just before Start stays "open" there until the
# next sync (accounting-stale-baseline-phantom-pnl). The margin covers a sync
# already in flight at Start, which stamps a pre-close read with a later time.
_PRE_START_SYNC_MARGIN_SECONDS = 30.0


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _epoch(value: Any) -> Optional[float]:
    """Epoch seconds of a DB timestamp (datetime or ISO text), None when unknown."""
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    except ValueError:
        return None


def _resolve_margin(state: Optional[dict], session: Optional[dict]) -> float:
    """Allocated margin the SL/TP percentage is measured against. The user sets
    SL/TP as a % of this (SL 1% of $100 margin => stop at -$1)."""
    from src.nadobro.strategy.strategy_registry import session_margin_usd

    margin = session_margin_usd(state or {}, _session_strategy(session or {}, state))
    if margin > 0:
        return margin
    if session:
        for key in ("notional_usd", "margin_usd", "target_quote"):
            v = _f(session.get(key), 0.0)
            if v > 0:
                return v
    return 0.0


def _session_baseline(session: Optional[dict]) -> tuple[float, float]:
    """Signed position size + avg entry that existed when the run started, so the
    run's PnL excludes a pre-existing/manual position on the same product. Stored
    in ``config_snapshot`` at session creation. (0, 0) when the run began flat."""
    if not session:
        return 0.0, 0.0
    snap = session.get("config_snapshot")
    if isinstance(snap, str):
        try:
            snap = json.loads(snap)
        except Exception:  # noqa: BLE001
            snap = None
    if not isinstance(snap, dict):
        return 0.0, 0.0
    return _f(snap.get("baseline_size")), _f(snap.get("baseline_entry"))


def _is_price_only(row: dict, signed: float, entry: float) -> bool:
    """Whether a stored row's PnL is the indexer's price-only one. The sync replaces it
    with the on-chain ``unsettled`` when the two are far apart or the indexer has none
    (``reconcile_unrealized_pnl``); then it is not what the row's own entry gives."""
    if entry <= 0:
        return False
    notional = _f(row.get("notional_value"))
    if notional <= 0 or row.get("est_pnl") is None:
        return True
    at_oracle = (notional if signed > 0 else -notional) - signed * entry
    return abs(_f(row.get("est_pnl")) - at_oracle) <= 0.01 + 1e-6 * notional


def _mid(quote: Optional[dict]) -> float:
    """The mid of a quote; 0 (unknown) when a side of the book is missing: the SDK then
    halves the price that is left, or averages it with a placeholder."""
    quote = quote or {}
    sides = [_f(quote[k]) for k in ("bid", "ask") if quote.get(k) is not None]
    if sides and not 0 < max(sides) <= 2 * min(sides):
        return 0.0
    return _f(quote.get("mid"))


def _aggregate_position_rows(rows: list) -> dict:
    """Net an open product's cross + isolated ``positions`` rows into a single
    venue view (signed size, blended entry from the dominant lot, summed uPnL)."""
    net_signed = 0.0
    upnl = 0.0
    margin_used = 0.0
    dominant = None
    dominant_abs = -1.0
    newest_sync = 0.0
    # Signed entry cost (sum of signed size x entry), so a stale view can be
    # re-valued at a live mark. ``None`` as soon as one lot has no known entry
    # (isolated rows never carry one).
    entry_cost: Optional[float] = 0.0
    oldest_sync: Optional[float] = None
    unpriced = False
    price_only = True
    for r in rows:
        size = abs(_f(r.get("size")))
        side = str(r.get("side") or "").lower()
        signed = size if side == "long" else -size
        net_signed += signed
        row_entry = _f(r.get("avg_entry_price"))
        entry_cost = entry_cost + signed * row_entry if (entry_cost is not None and row_entry > 0) else None
        # Isolated rows carry est_pnl NULL (the venue's IsolatedPositionMetrics
        # has no PnL field), so this used to add 0.0 and the SL/TP rail was
        # blind to open isolated losses — DN and copy trading both run isolated.
        # The stored isolated row has no entry, notional or mark either: its uPnL
        # cannot be computed from here, which is not a uPnL of zero.
        row_upnl = derive_unrealized_pnl(r)
        unpriced = unpriced or (row_upnl is None and size > 0)
        upnl += float(row_upnl) if row_upnl is not None else 0.0
        price_only = price_only and (size <= 0 or _is_price_only(r, signed, row_entry))
        margin_used += _f(r.get("margin_used"))
        synced = _f(r.get("synced_ts"))
        newest_sync = max(newest_sync, synced)
        oldest_sync = synced if oldest_sync is None else min(oldest_sync, synced)
        if size > dominant_abs:
            dominant_abs = size
            dominant = r
    return {
        "size_signed": net_signed,
        # An entry that does not explain the row's PnL says nothing about its cost or mark.
        "entry": _f(dominant.get("avg_entry_price")) if dominant and price_only else 0.0,
        "mark": _f(dominant.get("notional_value")) / dominant_abs if dominant and dominant_abs > 0 else 0.0,
        "liq": _f(dominant.get("est_liq_price")) if dominant else 0.0,
        "leverage": _f(dominant.get("leverage")) if dominant else 0.0,
        "margin_used": margin_used,
        "upnl": upnl,
        "synced_ts": newest_sync,
        "entry_cost": entry_cost if price_only else None,
        "price_only": price_only,
        "oldest_synced_ts": oldest_sync or 0.0,
        "unknown": unpriced,
    }


def _live_position_from_client(client, product_id: int) -> Optional[dict]:
    """Fresh venue position read straight from Nado for one product (best-effort)."""
    if client is None:
        return None
    try:
        positions = client.get_all_positions() or []
    except Exception:  # noqa: BLE001 - display/guard path must never raise
        logger.debug("live position read failed pid=%s", product_id, exc_info=True)
        return None
    net_signed = 0.0
    upnl = 0.0
    dominant = None
    dominant_abs = -1.0
    matched = False
    unknown = False
    # get_all_positions() rows carry NO ``unrealized_pnl`` key (they hold
    # amount / signed_amount / entry_price / v_quote_balance), so reading it
    # yielded 0.0 for EVERY position — cross included — whenever the DB row was
    # stale and this fallback drove the SL/TP rail. Derive it from the venue
    # identity instead, pricing at the live mark.
    mark = None
    try:
        quote = client.get_market_price(int(product_id)) or {}
        mark = _mid(quote) or quote.get("mark") or quote.get("price")
    except Exception:  # noqa: BLE001 - guard path must never raise
        logger.debug("mark price read failed pid=%s", product_id, exc_info=True)
    for p in positions:
        if int(p.get("product_id") or 0) != int(product_id):
            continue
        matched = True
        size = abs(_f(p.get("amount")))
        signed = _f(p.get("signed_amount"), size if str(p.get("side")).upper() == "LONG" else -size)
        net_signed += signed
        row_upnl = derive_unrealized_pnl(p, mark_price=mark)
        unknown = unknown or (row_upnl is None and abs(signed) > 0)
        upnl += float(row_upnl) if row_upnl is not None else 0.0
        if size > dominant_abs:
            dominant_abs = size
            dominant = p
    if not matched:
        # Nado authoritatively reports no position on this product → flat.
        return {"size_signed": 0.0, "entry": 0.0, "liq": 0.0, "leverage": 0.0,
                "margin_used": 0.0, "upnl": 0.0, "synced_ts": time.time()}
    return {
        "size_signed": net_signed,
        "entry": _f(dominant.get("price")) if dominant else 0.0,
        "liq": _f(dominant.get("liquidation_price")) if dominant else 0.0,
        "leverage": 0.0,
        "margin_used": 0.0,
        "upnl": upnl,
        "synced_ts": time.time(),
        "unknown": unknown,
        # From ``v_quote_balance``: fees, funding and realized PnL are in it.
        "price_only": False,
    }


def _venue_position(
    telegram_id: int, network: str, product_id, client, *, started_ts: Optional[float] = None,
) -> dict:
    """The live venue position for ``product_id`` — the SAME source Portfolio
    uses (the nado_sync-maintained ``positions`` table), with a direct client
    read when the DB row is stale, missing, older than the run, or cannot be
    priced (an isolated row, unknownoutcomesiblings-03). Never raises.

    A venue read that FAILED is never reported as flat (DENIED-vs-EMPTY):

    * ``known`` is False when nothing usable could be read — the size/uPnL zeros
      are placeholders, not a flat account;
    * ``estimated`` is True when the live read failed but an old DB row exists —
      the last known size/entry, to be re-valued at a live mark by the caller;
    * ``unknown`` is True when the PnL cannot be judged: nothing was read, or a
      position was read that cannot be priced."""
    flat = {"size_signed": 0.0, "entry": 0.0, "liq": 0.0, "leverage": 0.0,
            "margin_used": 0.0, "upnl": 0.0, "synced_ts": 0.0}
    if product_id is None:
        return flat
    from src.nadobro.models.database import get_open_position_rows_for_product

    db_view = None
    try:
        rows = get_open_position_rows_for_product(int(telegram_id), network, int(product_id))
        if rows:
            db_view = _aggregate_position_rows(rows)
    except Exception:  # noqa: BLE001
        logger.debug("db position read failed pid=%s", product_id, exc_info=True)
    if (
        db_view is not None and started_ts is not None
        and _f(db_view.get("oldest_synced_ts")) < started_ts + _PRE_START_SYNC_MARGIN_SECONDS
    ):
        db_view, pre_start = None, True
    else:
        pre_start = False
    stale = (db_view is None) or ((time.time() - _f(db_view.get("synced_ts"))) > _POSITION_STALE_SECONDS)
    if (stale or db_view["unknown"]) and client is not None:
        live = _live_position_from_client(client, int(product_id))
        if live is not None:
            return live
        if db_view is not None:
            return {**db_view, "estimated": True}
    if db_view is None and (client is not None or pre_start):
        return {**flat, "known": False, "unknown": True}
    return db_view or flat


# Strategies that trade ONE perp product, and the order tags of everything else
# this bot can open on it (order_intents.source).
SINGLE_PERP_STRATEGIES = ("grid", "rgrid", "dgrid", "mid")
_FOREIGN_SOURCES = ("manual", "copy", "desk")
_BASE_EPS = 1e-9
# The bot stamps an order it placed a moment after the venue filled it.
_OWN_CLOCK_SLACK_SECONDS = 5.0


def _load_foreign_fills(session_id: int, telegram_id: int, network: str, product_id: int, started_at) -> list:
    """Fills on the run's product since it started whose ORDER is tagged as somebody
    else's: opened by hand, by a copy mirror or by the Desk. The row's own ``source``
    is no proof ('manual' is its default); an untagged fill, or one linked to this
    run, is never returned. RAISES when unreadable."""
    from src.nadobro.db import query_all

    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    return query_all(
        f"""
        SELECT t.order_digest, i.source, i.reduce_only, COALESCE(t.filled_at, t.created_at) AS at,
               -- A hand limit close stores BUY/SELL.
               CASE WHEN LOWER(t.side) IN ('long', 'buy') THEN 'long' ELSE 'short' END AS side,
               COALESCE(t.order_type, '') ILIKE '%%close%%' AS close_row,
               t.submission_idx IS NOT NULL AS synced,
               ABS(COALESCE(NULLIF(t.base_filled_x18, 0) / 1e18, NULLIF(t.fill_size, 0), t.size, 0)) AS base,
               COALESCE(NULLIF(t.fill_price, 0), t.price, 0) AS price
          FROM {table} t
          JOIN LATERAL (
                SELECT oi.value->>'source' AS source,
                       oi.value->>'strategy_session_id' AS session_id,
                       oi.value->>'product_id' AS product_id,
                       COALESCE(oi.value->>'reduce_only', 'false') = 'true' AS reduce_only
                  FROM order_intents oi
                 WHERE oi.order_digest = t.order_digest
                 ORDER BY (oi.value->>'strategy_session_id' = %s) DESC NULLS LAST, oi.updated_at
                 LIMIT 1
               ) i ON TRUE
         WHERE t.user_id = %s
           AND t.order_digest IS NOT NULL
           AND (t.status IN ('filled', 'closed', 'partially_filled') OR t.submission_idx IS NOT NULL)
           AND COALESCE(t.filled_at, t.created_at) >= %s
           AND COALESCE(t.strategy_session_id, 0) <> %s
           AND (t.product_id = %s OR (COALESCE(t.product_id, 0) = 0 AND i.product_id = %s))
           AND i.source = ANY(%s) AND i.session_id IS DISTINCT FROM %s
         ORDER BY COALESCE(t.filled_at, t.created_at), t.id
        """,
        (str(session_id), int(telegram_id), started_at, int(session_id), int(product_id), str(product_id),
         list(_FOREIGN_SOURCES), str(session_id)),
    ) or []


def _load_own_base(session_id: int, telegram_id: int, network: str, product_id: int) -> float:
    """Signed base of the fills whose ORDER is tagged with this run, or that the bot is
    known to have placed for it although the tag was lost (``via_nadobro``: its own record
    of the fill, or its builder id). The row's own session is no proof: the sync also gives
    a run the untagged fills that merely fell into its time window, and a tag that says
    somebody else's decides alone. RAISES when unreadable."""
    from src.nadobro.db import query_one

    table = "trades_testnet" if str(network).lower() == "testnet" else "trades_mainnet"
    row = query_one(
        f"""
        SELECT COALESCE(SUM(COALESCE(o.filled, o.recorded)), 0) AS base
          FROM (
                -- Until the venue's fill arrives a close is one synthetic row; with
                -- it, the same digest must not count twice.
                SELECT SUM(f.signed) FILTER (WHERE NOT f.synthetic) AS filled,
                       SUM(f.signed) FILTER (WHERE f.synthetic) AS recorded
                  FROM (
                        SELECT t.order_digest,
                               t.submission_idx IS NULL
                                 AND COALESCE(t.order_type, '') ILIKE '%%close%%' AS synthetic,
                               CASE WHEN LOWER(t.side) IN ('long', 'buy') THEN 1 ELSE -1 END
                                 * ABS(COALESCE(NULLIF(t.base_filled_x18, 0) / 1e18,
                                                NULLIF(t.fill_size, 0), t.size, 0)) AS signed
                          FROM {table} t
                         WHERE t.user_id = %s
                           AND (t.status IN ('filled', 'closed', 'partially_filled')
                                OR t.submission_idx IS NOT NULL)
                           AND COALESCE(t.product_id, 0) IN (0, %s)
                           -- Spares every rail pass a look at the user's whole history. Nado
                           -- gives the time of a fill in whole seconds.
                           AND COALESCE(t.filled_at, t.created_at) >= COALESCE(
                                (SELECT date_trunc('second', started_at) FROM strategy_sessions WHERE id = %s),
                                '-infinity'::timestamptz)
                           AND (EXISTS (
                                SELECT 1 FROM order_intents oi
                                 WHERE oi.order_digest = t.order_digest
                                   AND oi.value->>'strategy_session_id' = %s)
                                OR (t.strategy_session_id = %s AND t.via_nadobro
                                    AND COALESCE(t.source, 'manual') NOT IN ('manual', 'copy', 'desk')
                                    AND NOT EXISTS (SELECT 1 FROM order_intents oi
                                                     WHERE oi.order_digest = t.order_digest)))
                       ) f
                 GROUP BY f.order_digest
               ) o
        """,
        (int(telegram_id), int(product_id), int(session_id), str(session_id), int(session_id)),
    )
    return _f((row or {}).get("base"))


def _replay_foreign_fills(rows: list, taken_fills: Optional[list] = None) -> tuple[float, float, float]:
    """``(net, average entry, taken)`` of the tagged foreign position. A close only
    ever reduces it; what a hand close takes beyond it (``taken``, signed) came out
    of the run's own position (and goes into ``taken_fills`` as ``(base, price)``)."""
    orders: dict[str, dict] = {}
    for r in rows:
        o = orders.setdefault(str(r.get("order_digest")).lower(), {"fills": [], "closes": [], "close": False})
        # A close leaves a synthetic row, until its first venue fill takes that row over.
        o["closes" if r.get("close_row") and not r.get("synced") else "fills"].append(r)
        o["close"] = o["close"] or bool(r.get("close_row")) or bool(r.get("reduce_only"))
    net = cost = taken = 0.0
    for o in orders.values():
        for r in o["fills"] or o["closes"][:1]:
            base, price = abs(_f(r.get("base"))), _f(r.get("price"))
            signed = base if r.get("side") == "long" else -base
            if net * signed >= 0:
                if o["close"]:                              # nothing of theirs to close
                    taken += signed
                    if taken_fills is not None:
                        taken_fills.append((signed, price))
                else:
                    net, cost = net + signed, cost + signed * price
                continue
            entry, left = cost / net, net + signed
            if net * left >= 0:
                net = left
            elif o["close"]:
                taken, net = taken + left, 0.0
                if taken_fills is not None:
                    taken_fills.append((left, price))
            else:
                net, entry = left, price
            cost = net * entry
    if abs(net) <= _BASE_EPS:
        net = cost = 0.0
    return net, (cost / net if net else 0.0), taken


def _same_base(a: float, b: float) -> bool:
    return abs(a - b) <= max(_BASE_EPS, 1e-6 * abs(b))


def run_ledger(
    telegram_id: int, network: str, session: Optional[dict], *, taken_fills: Optional[list] = None,
) -> Optional[tuple[float, float, float]]:
    """What the order tags say about the run's product since it started: ``(net,
    average entry)`` of what other owners hold there, and the run's own net. None when the
    strategy sizes its close from its own fills anyway. ``taken_fills`` receives what a hand
    close took from the run. RAISES when unreadable."""
    session = session or {}
    if (
        str(session.get("strategy") or "").lower() not in SINGLE_PERP_STRATEGIES
        or session.get("product_id") is None or not session.get("id") or not session.get("started_at")
    ):
        return None
    sid, pid = int(session["id"]), int(session["product_id"])
    foreign, entry, taken = _replay_foreign_fills(
        _load_foreign_fills(sid, telegram_id, network, pid, session["started_at"]), taken_fills)
    return foreign, entry, _load_own_base(sid, telegram_id, network, pid) + taken


def foreign_ledger(
    telegram_id: int, network: str, session: Optional[dict], *, taken_fills: Optional[list] = None,
) -> tuple[float, float, float]:
    """``run_ledger`` while somebody else holds a part of the market, else all zero.
    RAISES when unreadable."""
    ledger = run_ledger(telegram_id, network, session, taken_fills=taken_fills)
    return ledger if ledger and ledger[0] else (0.0, 0.0, 0.0)


def _beyond(size: float, own: float) -> bool:
    """Whether ``size`` holds something that fills adding up to ``own`` do not explain: more
    than that, or the other side. (Less is a close, and no more than ``own`` was at stake.)"""
    return abs(size) > _BASE_EPS and not _same_base(size, own) and (size * own <= 0 or abs(size) > abs(own))


def proven_part(net: float, ledger: tuple[float, float, float]) -> float:
    """The signed part of the product's ``net`` venue position that the run may close: what
    is not somebody else's, and never more than its own orders filled."""
    part = net - foreign_part(net, ledger)
    return ledger[2] if _beyond(part, ledger[2]) else part


def holds_unexplained(telegram_id: int, network: str, session: Optional[dict], net: float) -> bool:
    """Whether the product's ``net`` venue position holds something that neither this run's
    fills nor the user's tagged ones explain, so nobody can say whose it is. RAISES when
    unreadable."""
    ledger = run_ledger(telegram_id, network, session)
    if ledger is None:
        return False
    ledger = (ledger[0] + _session_baseline(session)[0], *ledger[1:])
    return _beyond(net - foreign_part(net, ledger), ledger[2])


def foreign_base_before(
    session_id: int, telegram_id: int, network: str, product_id: int, digest: str, *, at: datetime,
) -> float:
    """Signed base of what others held on the product (see ``foreign_ledger``) when
    the order ``digest`` filled ``at``. RAISES when unreadable."""
    from src.nadobro.models.database import get_strategy_session_by_id

    started_at = (get_strategy_session_by_id(int(session_id)) or {})["started_at"]
    until = at + timedelta(seconds=_OWN_CLOCK_SLACK_SECONDS)
    return _replay_foreign_fills([
        r for r in _load_foreign_fills(int(session_id), telegram_id, network, int(product_id), started_at)
        if str(r["order_digest"]).lower() != str(digest).lower() and r["at"] <= until
    ])[0]


def others_base(telegram_id: int, network: str, product_id: int) -> float:
    """Signed base that the user's running strategies and copies hold on a perp: the part
    of the one netted position that a Desk plan must not take for its own, nor read a flat
    net without. RAISES when unreadable."""
    from src.nadobro.db import query_all, query_one

    pid = int(product_id)
    base = _f((query_one(
        """
        SELECT COALESCE(SUM(CASE WHEN LOWER(p.side) IN ('long', 'buy') THEN p.size ELSE -p.size END), 0) AS base
          FROM copy_positions p JOIN copy_mirrors m ON m.id = p.mirror_id
         WHERE p.user_id = %s AND m.network = %s AND p.product_id = %s AND p.status = 'open'
        """,
        (int(telegram_id), str(network), pid),
    ) or {}).get("base"))
    for run in query_all(
        "SELECT id, started_at FROM strategy_sessions "
        "WHERE user_id = %s AND network = %s AND product_id = %s AND status = 'running'",
        (int(telegram_id), str(network), pid),
    ) or []:
        sid = int(run["id"])
        taken = _replay_foreign_fills(_load_foreign_fills(sid, telegram_id, network, pid, run["started_at"]))[2]
        base += _load_own_base(sid, telegram_id, network, pid) + taken
    return base


def foreign_part(net: float, ledger: tuple[float, float, float]) -> float:
    """The signed part of the product's ``net`` venue position that is provably NOT
    this run's (sameproductcontention-1); 0 when none is.

    It is what the run's own tagged orders do not explain, and never more than the
    tagged foreign fills do. So a position its owner closed with an order the bot knows
    nothing about, or a run fill that is not recorded yet, never hides the run's own
    exposure, and the run's close never takes more than the run's own size."""
    foreign, _entry, own = ledger
    rest = net - own
    if rest * foreign <= 0 or _same_base(net, own):
        return 0.0
    size = min(abs(rest), abs(foreign))
    return size if foreign > 0 else -size


def run_on_market(telegram_id: int, network: str, product_id: int) -> Optional[dict]:
    """The session of the strategy run that is live on this perp, or None. RAISES when
    unreadable."""
    from src.nadobro.models.database import get_running_strategy_sessions

    return next((
        s for s in get_running_strategy_sessions(int(telegram_id), str(network)) or []
        if str(s.get("strategy") or "").lower() in SINGLE_PERP_STRATEGIES
        and s.get("product_id") is not None and int(s["product_id"]) == int(product_id)
    ), None)


class UserLot(NamedTuple):
    """What the order tags say about a market since a run started there."""
    net: float          # signed base the user holds by hand
    others: float       # signed base of the run, copy trading and the Desk together
    fills: list         # the fills of the user's own orders

    def on(self, side: str) -> float:
        return max(0.0, self.net if side == "LONG" else -self.net)

    def proven(self, net: float, side: str) -> float:
        """The size on ``side`` that the venue's ``net`` position confirms as the user's."""
        return abs(foreign_part(net, (self.net, 0.0, self.others))) if self.on(side) else 0.0

    def closed_since(self, side: str, since: datetime) -> bool:
        """Whether a position of the user's on ``side`` ended after ``since``."""
        held = False
        for i, fill in enumerate(self.fills):
            before, held = held, UserLot(_replay_foreign_fills(self.fills[:i + 1])[0], 0.0, []).on(side) > 0
            if before and not held and fill["at"] > since:
                return True
        return False


def user_lot(telegram_id: int, network: str, session: dict) -> UserLot:
    """The user's own part of a run's market, apart from copied and Desk positions (see
    ``foreign_ledger``, which counts those as the user's side). RAISES when unreadable."""
    sid, pid = int(session["id"]), int(session["product_id"])
    rows = _load_foreign_fills(sid, telegram_id, network, pid, session["started_at"])
    mine = [r for r in rows if r["source"] == "manual"]
    net, _entry, taken = _replay_foreign_fills(mine)
    theirs, _entry, theirs_taken = _replay_foreign_fills([r for r in rows if r["source"] != "manual"])
    own = _load_own_base(sid, telegram_id, network, pid)
    return UserLot(net, own + theirs + taken + theirs_taken, mine)


def _session_strategy(session: dict, state: Optional[dict]) -> str:
    return str(session.get("strategy") or (state or {}).get("strategy") or "").lower()


def _spot_run_position(session: dict, state: Optional[dict], network: str, metrics: dict, client) -> dict:
    """What a Volume run holds, in the shape of ``_venue_position``. Its coins are spot, so
    no position on the venue shows them and the wallet also holds the user's own: the size
    and the cost come from the run's own fills, the value from the best bid."""
    base = _f(metrics.get("net_base"))
    flat = {"size_signed": 0.0, "upnl": 0.0, "mark": 0.0}
    if base <= 1e-9:
        return flat
    if client is None:
        return {**flat, "unknown": True}
    from src.nadobro.config import get_spot_product_id, normalize_volume_spot_symbol

    product = str(session.get("product_name") or (state or {}).get("product") or "")
    try:
        pid = get_spot_product_id(normalize_volume_spot_symbol(product), network=network)
        price = client.get_market_price(int(pid)) or {}
    except Exception:  # noqa: BLE001 - no price is unknown, not a run without a loss
        logger.warning("spot bid unreadable session=%s", session.get("id"), exc_info=True)
        price = {}
    bid = _f(price.get("bid"))
    if not 0 < bid <= _f(price.get("ask")):     # no live book, or a crossed one: not a price
        return {**flat, "unknown": True}
    cost = _f(metrics.get("open_cost"))
    return {"size_signed": base, "entry": cost / base, "upnl": base * bid - cost, "mark": bid,
            "estimated": bool(price.get("stale"))}


_DN_NAMES = {"dn", "delta_neutral", "delta-neutral"}


def _dn_pair_of(session: dict, state: Optional[dict], network: str) -> dict:
    """The spot and perp market of a Delta Neutral run, {} when it cannot be resolved."""
    from src.nadobro.venue.product_catalog import get_dn_pair

    product = str(session.get("product_name") or (state or {}).get("product") or "").strip()
    for candidate in dict.fromkeys((product, product.split("-", 1)[0])):
        if candidate and (pair := get_dn_pair(candidate, network=network)):
            return pair
    return {}


def _session_product_ids_for_turnover(session: dict, state: Optional[dict], network: str) -> list[int]:
    """Product ids whose venue turnover belongs to this session.

    Most strategies own one product, stored on ``strategy_sessions.product_id``.
    Delta Neutral is explicitly two-product: spot long + perp short. Its normal
    session-tagged metrics count both legs, but the venue-turnover fallback must
    also scan both product ids or missed executor/back-link fills on the spot leg
    disappear from live volume.
    """
    product_ids: list[int] = []
    seen: set[int] = set()

    def _add(pid) -> None:
        try:
            pid_int = int(pid)
        except (TypeError, ValueError):
            return
        if pid_int in seen:
            return
        seen.add(pid_int)
        product_ids.append(pid_int)

    _add(session.get("product_id"))
    if _session_strategy(session, state) not in _DN_NAMES:
        return product_ids

    try:
        dn_pair = _dn_pair_of(session, state, network)
        for key in ("spot_product_id", "perp_product_id"):
            _add(dn_pair.get(key))
    except Exception:  # noqa: BLE001
        logger.debug("dn turnover product-id resolution failed", exc_info=True)
    return product_ids


def _live_mid(client, product_id: int) -> Decimal:
    """The mid price of one leg. RAISES when there is none to trust: an old quote for one
    leg beside a fresh one for the other shows a loss or a profit nobody has."""
    quote = client.get_market_price(int(product_id)) or {}
    mid, bid, ask = (_f(quote.get(k)) for k in ("mid", "bid", "ask"))
    one_sided = "bid" in quote and not (bid > 0 and 0 < ask < 2 * bid)
    if mid <= 0 or one_sided or quote.get("stale"):
        raise RuntimeError(f"no live price for product {product_id}")
    return Decimal(str(mid))


def get_dn_run_result(
    telegram_id: int, network: str, session: dict, *, state: Optional[dict] = None, client=None,
) -> Optional[dict]:
    """What a Delta Neutral run has made on BOTH legs over all its cycles, or None when any
    part of it cannot be read (never a zero). Blocking — call via ``run_blocking``.

    Each leg is what its fills paid and brought in, plus what is still held at the live
    price. That is realized + unrealized, and about zero for a hedge whose price merely
    moved. It comes from the recorded fills, so it survives a controller rebuild.
    ``funding_paid`` is positive when the run paid, as in the session row. ``legs`` is
    ``(signed size, signed value)`` of the spot and of the perp side."""
    from src.nadobro.models.database import get_run_fills_of_both_legs
    from src.nadobro.quant.portfolio_calculator import (
        _fill_signed_base_price_ts, realized_pnl_windows_from_rows,
    )

    try:
        pair = _dn_pair_of(session, state, network)
        held = {int(pair["spot_product_id"]): Decimal(0), int(pair["perp_product_id"]): Decimal(0)}
        legs = []
        rows = get_run_fills_of_both_legs(int(session["id"]), int(telegram_id), network)
        total = fees = volume = position_value = Decimal(0)
        for row in rows:
            fill = _fill_signed_base_price_ts(row, gross_of_fees=True)
            if fill is None or fill[0] not in held:
                raise RuntimeError(f"a fill of the run has no size, price or known market: {row}")
            product_id, base, price, _ts = fill
            held[product_id] += base
            total -= base * price
            volume += abs(base) * price
            fees += Decimal(str(row["fee"]))
        for product_id, base in held.items():
            value = base * _live_mid(client, product_id) if base else Decimal(0)
            total += value
            position_value += abs(value)
            legs.append((float(base), float(value)))
    except Exception:  # noqa: BLE001 - unknown is not zero: the caller judges nothing
        logger.warning("delta neutral result unreadable session=%s", session.get("id"), exc_info=True)
        return None
    realized = Decimal(str(realized_pnl_windows_from_rows(rows, gross_of_fees=True).get("total_pnl") or 0))
    pnl = total - Decimal(str(_f(session.get("total_funding_paid"))))
    margin = _resolve_margin(state, session)
    return {
        "realized_pnl": float(realized),
        "unrealized_pnl": float(total - realized),
        "session_pnl": float(pnl),
        "session_pnl_net": float(pnl - fees),
        "session_pnl_pct": float(pnl) / margin * 100.0 if margin > 0 else 0.0,
        "session_pnl_pct_net": float(pnl - fees) / margin * 100.0 if margin > 0 else 0.0,
        "fees": float(fees),
        "volume": float(volume),
        "margin": margin,
        "position_value": float(position_value),
        "legs": legs,
        "last_fill_at": rows[-1]["filled_at"] if rows else None,
    }


def get_live_session_snapshot(
    telegram_id: int,
    network: str,
    session: dict,
    *,
    state: Optional[dict] = None,
    client=None,
    mark: Optional[float] = None,
    fills_read: bool = False,
) -> dict:
    """Live figures for ``session`` (a ``strategy_sessions`` row), scoped to THIS
    run only. Read-only, best-effort, never raises. Blocking — call via
    ``run_blocking``.

    Unrealized PnL + the open position come from the live VENUE position for the
    product (baseline-adjusted to exclude any pre-existing position), so the
    strategy SL/PnL agrees with Portfolio. Realized/fees come from this run's
    own tagged fills (per user + per session); volume is the real turnover on
    the product since the run started. ``fills_read``: the newest fills were just asked for,
    so a part of the position that the recorded ones do not show is not counted as the run's.
    """
    from src.nadobro.models.database import (
        FILL_TIME_SKEW_SECONDS,
        count_open_orders_for_product,
        get_run_fills_missing_from_position,
        get_session_live_metrics,
        get_session_turnover,
    )

    session = session or {}
    spot_run = _session_strategy(session, state) == "vol"
    if spot_run:
        # Coins pay no funding and are measured on the run's own fills alone. A perp on
        # the row is the user's: neither what was held there before nor its funding counts.
        session = {**session, "product_id": None, "config_snapshot": None, "total_funding_paid": 0.0}
    product_id = session.get("product_id")
    session_id = int(session.get("id") or 0)

    # Per-user + per-session realized/fees (never another user's/run's fills).
    metrics = (
        get_session_live_metrics(session_id, network, user_id=int(telegram_id))
        if session_id else {}
    )
    realized = _f(metrics.get("realized_pnl"))
    fees = _f(metrics.get("fees"))
    funding_paid = _f(session.get("total_funding_paid"))

    # Live venue position (authoritative uPnL) + the run's starting baseline.
    if spot_run:
        pos = _spot_run_position(session, state, network, metrics, client)
        mark = pos["mark"]
    else:
        pos = _venue_position(
            telegram_id, network, product_id, client, started_ts=_epoch(session.get("started_at")),
        )
    total_size = _f(pos.get("size_signed"))
    total_upnl = _f(pos.get("upnl"))
    position_known = bool(pos.get("known", True))
    position_estimated = bool(pos.get("estimated"))
    # An unreadable position is not a flat one: subtracting the baseline from it
    # invented a -baseline position and its phantom PnL.
    baseline_size, baseline_entry = _session_baseline(session) if position_known else (0.0, 0.0)

    # Live mark for valuing the position / deriving entry.
    mark_f = _f(mark, 0.0)
    if mark_f <= 0 and client is not None and product_id is not None:
        try:
            mark_f = _mid(client.get_market_price(int(product_id)))
        except Exception:  # noqa: BLE001 - display/guard path must never raise
            logger.debug("live mark read failed pid=%s", product_id, exc_info=True)
    # Whose position is it? Read before the stored row is brought up to date below:
    # that step compares the row with the run's OWN fills, so another owner's size on
    # the product must not be taken for the run's.
    position_unknown = bool(pos.get("unknown"))
    ledger, taken_fills = (0.0, 0.0, 0.0), []
    if not position_unknown:
        try:
            ledger = foreign_ledger(telegram_id, network, session, taken_fills=taken_fills)
        except Exception:  # noqa: BLE001 - unreadable ownership: judge nothing this pass
            logger.warning("foreign position unreadable session=%s", session_id, exc_info=True)
            position_unknown = True

    # A stored row (``entry_cost`` marks one) is older than the run's newest fills:
    # ``realized`` has them, the row does not, and a position closed since would
    # lose the same money twice (unknownoutcomesiblings-02).
    missing = None
    last_fill_ts = _f(metrics.get("last_fill_ts"))
    row_ts = _f(pos.get("synced_ts"))
    if "entry_cost" in pos and mark_f > 0 and last_fill_ts > row_ts - FILL_TIME_SKEW_SECONDS:
        try:
            missing = get_run_fills_missing_from_position(
                session_id, int(telegram_id), network, int(product_id),
                run_size=total_size - baseline_size - ledger[0] - sum(b for b, _p in taken_fills),
                synced_ts=row_ts,
            )
        except Exception:  # noqa: BLE001 - keep the stored row: the stop stays armed
            logger.warning("fills since the stored position unreadable session=%s", session_id, exc_info=True)
    if (position_estimated or missing) and mark_f > 0 and pos.get("entry_cost") is not None:
        # The venue position could not be read but the price could: value the last
        # known size/entry at the live mark instead of trusting a frozen uPnL.
        total_upnl = total_size * mark_f - _f(pos.get("entry_cost"))
    if mark_f <= 0:
        mark_f = _f(pos.get("mark"))        # the oracle price the stored row was valued at
    if mark_f <= 0 and abs(total_size) > 1e-12 and _f(pos.get("entry")) > 0:
        # Derive mark from the venue position: uPnL = size*(mark - entry).
        mark_f = _f(pos.get("entry")) + total_upnl / total_size

    # Baseline-adjusted, run-only position + unrealized. uPnL is additive across
    # lots: run_uPnL = total_uPnL - baseline_uPnL (signed: size*(mark-entry)).
    run_size = total_size - baseline_size
    baseline_upnl = baseline_size * (mark_f - baseline_entry) if (baseline_size and mark_f > 0) else 0.0
    unrealized = total_upnl - baseline_upnl
    if missing:
        # Each missing fill is worth base x (mark - price); take out what
        # ``realized`` already counts of it.
        run_size += missing["base"]
        unrealized += missing["base"] * mark_f - missing["cost"] - missing["realized"]
        if abs(run_size) <= 1e-9:
            run_size = unrealized = 0.0

    # A position the user (by hand, by copy or on the Desk) opened on this product
    # while the run was live is not the run's PnL, and must not fire its SL/TP.
    foreign_size = 0.0
    if not position_unknown:
        try:
            foreign_size, foreign_entry = foreign_part(run_size, ledger), ledger[1]
            if foreign_size and mark_f <= 0:
                raise RuntimeError("no mark to value the foreign position at")
            if foreign_size:
                if foreign_entry <= 0:      # no fill price recorded: the venue's blended one
                    foreign_entry = mark_f - unrealized / run_size
                run_size -= foreign_size
                unrealized -= foreign_size * (mark_f - foreign_entry)
        except Exception:  # noqa: BLE001 - it cannot be valued: judge nothing this pass
            logger.warning("foreign position cannot be valued session=%s", session_id, exc_info=True)
            position_unknown = True

    unrealized_estimated = False
    own_base, own_cost = (metrics.get("own_lots") or {}).get(int(product_id or 0), (0.0, 0.0))
    # One order of the user's that closed their position and the run's stays one trade of
    # theirs, but the run's part ended at its price: it no longer moves with the market.
    own_base += sum(base for base, _price in taken_fills)
    own_cost += sum(base * price for base, price in taken_fills)
    by_fills = own_base * mark_f - own_cost if mark_f > 0 else None
    beyond_fills = (
        not position_unknown and bool(metrics) and not metrics.get("unreadable")
        and _session_strategy(session, state) in SINGLE_PERP_STRATEGIES and _beyond(run_size, own_base)
    )
    if position_unknown:
        pass
    elif beyond_fills and fills_read and by_fills is not None:
        run_size, unrealized, unrealized_estimated = own_base, by_fills, True
    elif by_fills is not None and _same_base(run_size, own_base):
        unrealized = by_fills
    elif not pos.get("price_only", True):
        # The balance as it stands is the run's whole result: take out what is added
        # and subtracted below (the ``missing`` fills' part is out already). What the
        # recorded fills say is the other reading; neither may hide a loss that the
        # other one shows.
        unrealized -= realized - (missing["realized"] if missing else 0.0) - fees - funding_paid
        unrealized = unrealized if by_fills is None else min(unrealized, by_fills)
        unrealized_estimated = True
        logger.warning(
            "unrealized PnL estimated session=%s: venue size %s, own fills %s", session_id, run_size, own_base)
    elif (
        own_base * (own_base - run_size) > 0 and not _same_base(run_size, own_base)
        and _session_strategy(session, state) in SINGLE_PERP_STRATEGIES
    ):
        # The venue holds less than the run's fills say: a close is not recorded yet, and
        # what it booked is in neither figure. At the mark the fills still show it.
        unrealized = unrealized if by_fills is None else min(unrealized, by_fills)
        unrealized_estimated = True

    session_pnl = realized + unrealized - funding_paid
    margin = _resolve_margin(state, session)
    session_pnl_pct = (session_pnl / margin * 100.0) if margin > 0 else 0.0
    # SLTP-GROSS fix: ``session_pnl`` is intentionally GROSS of fees (it is the
    # number rendered on the status / share cards). The SL/TP rail, however, must
    # judge the user's stop on the *net* economics — otherwise a -1% stop only
    # trips at -1% gross, i.e. the true loss is -1% minus accumulated fees, so the
    # stop fires late by the fee drag (worst on high-turnover grid/vol/DN). Expose
    # a net basis for the rail without changing the displayed gross PnL.
    # EXACTLY ONCE (GRIDFAM-2026-09-27-RAIL-FEE-2X): ``realized`` is replayed at
    # the real match price (the venue quote_filled is net of fee, so the replay
    # strips fee_x18 back out — database._gross_realized) and
    # ``unrealized`` is price-only on every path, so ``fees`` is subtracted
    # here and nowhere else. Before the fix the replay was fee-inclusive and a
    # zero-move round trip read -2 x fees on the rail.
    session_pnl_net = session_pnl - fees
    session_pnl_pct_net = (session_pnl_net / margin * 100.0) if margin > 0 else 0.0

    # Volume = real turnover for THIS run (matches Nado), not the under-counted
    # session-tagged sum. DN owns two products (spot+perp), so aggregate both.
    turnover_volume = 0.0
    turnover_fills = 0
    turnover_product_ids = _session_product_ids_for_turnover(session, state, network)
    for turnover_pid in turnover_product_ids:
        turnover = get_session_turnover(
            int(telegram_id), network, int(turnover_pid),
            session.get("started_at"), session.get("stopped_at"),
        )
        turnover_volume += _f(turnover.get("volume"))
        turnover_fills += int(turnover.get("fills") or 0)
    volume = max(_f(metrics.get("volume")), turnover_volume)
    fills = max(int(metrics.get("fills") or 0), turnover_fills)

    # Position view = the run's own net position (baseline-excluded).
    has_position = abs(run_size) > 1e-12
    position_side = "long" if run_size > 0 else "short" if run_size < 0 else ""
    entry_price = (mark_f - unrealized / run_size) if (run_size and mark_f > 0) else _f(pos.get("entry"))
    position_value = abs(run_size) * mark_f

    # --- open orders for the product (session owns the product during a run) ---
    open_orders = 0
    for open_pid in turnover_product_ids:
        product_open_orders = count_open_orders_for_product(int(telegram_id), network, int(open_pid))
        if product_open_orders == 0 and client is not None:
            try:
                product_open_orders = len(client.get_open_orders(int(open_pid)) or [])
            except Exception:  # noqa: BLE001
                logger.debug("live open-orders read failed pid=%s", open_pid, exc_info=True)
        open_orders += int(product_open_orders or 0)

    snapshot = {
        "product_id": product_id,
        "fills": fills,
        "volume": volume,
        "fees": fees,
        "realized_pnl": realized,
        "unrealized_pnl": unrealized,
        "funding_paid": funding_paid,
        "open_orders": open_orders,
        "session_pnl": session_pnl,
        "session_pnl_net": session_pnl_net,
        "margin": margin,
        "session_pnl_pct": session_pnl_pct,
        "session_pnl_pct_net": session_pnl_pct_net,
        "mark": mark_f,
        "has_position": has_position,
        "position_size": abs(run_size),
        "position_side": position_side,
        "position_value": position_value,
        "entry_price": entry_price,
        "liq_price": _f(pos.get("liq")),
        "leverage": _f(pos.get("leverage")) or _f((state or {}).get("leverage"), 0.0),
        "margin_used": _f(pos.get("margin_used")),
        "net_base": run_size,
        # False: the venue position could not be read and nothing is stored, so
        # every position/uPnL figure above is a placeholder (never "flat").
        "position_known": position_known,
        # Epoch seconds of the position read behind ``net_base``; 0 when undated.
        "position_synced_ts": _f(pos.get("synced_ts")),
        # True: the figures come from an old stored row (brought up to date with
        # the run's own fills since), not a current read.
        "position_estimated": position_estimated,
        # True: the size is a real read, but the PnL of it is the lower of two readings
        # (see the module docstring). Good enough for a stop, never for a profit.
        "unrealized_estimated": unrealized_estimated,
        # True: the position holds something the recorded fills do not explain.
        "beyond_fills": beyond_fills,
        # True: this run's own fills could not be read, so its realized PnL and fees
        # above are placeholders. The position and its liquidation price are good.
        "result_unknown": bool(session_id) and (not metrics or bool(metrics.get("unreadable"))),
        # True: the run's PnL cannot be judged this pass (unread, unpriced, or whose
        # position it is could not be read). Never act on the figures.
        "position_unknown": position_unknown,
        # Signed size on the product that another owner opened (excluded above).
        "foreign_size": foreign_size,
    }
    if _session_strategy(session, state) in _DN_NAMES:
        # The figures above value one of its two legs.
        both = get_dn_run_result(telegram_id, network, session, state=state, client=client)
        snapshot.update(both or dict.fromkeys(
            ("realized_pnl", "unrealized_pnl", "session_pnl", "session_pnl_net",
             "session_pnl_pct", "session_pnl_pct_net"), 0.0))
        snapshot.update(volume=volume, result_unknown=both is None)
    return snapshot
