"""What is finished: closed trades, finished bot runs, and their totals.

One counting rule, so nothing counts twice: a position opened by a bot run belongs to that
run (Bots), every other position, copies included, is a trade (Trades). The closed total of
the portfolio is both together. A result is after fees and built from rounded cents, so it
adds up with the figures printed on the PnL card.

Everything here RAISES when the database cannot be read: "could not read" is not "nothing"."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from src.nadobro.db import query_all, query_one

DAY = "interval '24 hours'"
WINDOWS = {"24h": DAY, "7d": "interval '7 days'", "30d": "interval '30 days'", "all": None}
FIRST_PAGE = 24  # the last 24 hours have one page; the message must stay below Telegram's limit
PAGE = 12


def _ours(alias: str, user_id: int) -> str:
    from src.nadobro.models.database import _linked_wallet_only

    return _linked_wallet_only(f"{alias}.subaccount", user_id)


def _trades_from(user_id: int) -> str:
    return (f"venue_positions v WHERE v.user_id = %s AND v.network = %s AND v.is_open = false "
            f"AND (v.strategy_session_id IS NULL OR v.source = 'copy') AND {_ours('v', user_id)}")


_TRADE_NET = "(round(v.realized_pnl, 2) - round(v.open_fee, 2) - round(v.close_fee, 2))"
_TRADE_FEES = "(round(v.open_fee, 2) + round(v.close_fee, 2))"


def incomplete_runs(user_id: int, network: str) -> list[int]:
    """Runs of the last 24 hours that stopped while their own fills still show a position: its
    close failed, or its closing fills have not arrived. What they made is not known yet, and the
    message about their end says the same. A run whose venue positions are all closed is complete."""
    from src.nadobro.models.database import get_session_open_legs

    rows = query_all(
        f"""
        SELECT s.id FROM strategy_sessions s
         WHERE s.user_id = %s AND s.network = %s AND s.status <> 'running' AND s.strategy <> 'copy'
           AND COALESCE(s.stopped_at, s.started_at) >= now() - {DAY}
           AND (s.strategy IN ('dn', 'delta_neutral')
                OR (SELECT COALESCE(bool_or(w.is_open), true) FROM venue_positions w
                     WHERE w.strategy_session_id = s.id))
        """, (int(user_id), network)) or []
    # Less than a dollar is what rounding to the market's step leaves.
    return [int(r["id"]) for r in rows
            if any(abs(size * entry) >= 1 for size, entry in get_session_open_legs(r["id"], network, user_id).values())]


def _runs_from(user_id: int, network: str) -> str:
    """Finished runs with ``net`` and ``fees``, as ``pnl_card_builder.build_type_b_card_data`` has
    them: the card of Delta Neutral prints the result after fees with funding, the others the
    PnL before fees. Unknown for a run that is not complete."""
    unknown = incomplete_runs(user_id, network)
    skip = f"WHEN s.id IN ({', '.join(map(str, unknown))}) THEN NULL " if unknown else ""
    funding = f"funding_payments_{'testnet' if network == 'testnet' else 'mainnet'}"
    pnl, fees = "COALESCE(s.venue_realized_pnl, s.realized_pnl)::numeric", "abs(s.total_fees_paid::numeric)"
    return f"""(
        SELECT s.id, s.strategy, s.product_name, s.started_at, s.total_volume_usd,
               COALESCE(s.stopped_at, s.started_at) AS ended_at, round({fees}, 2) AS fees,
               CASE {skip}WHEN lower(s.strategy) IN ('dn', 'delta_neutral')
                    THEN round({pnl} - {fees} + COALESCE((
                         SELECT -SUM(f.amount_x18) / 1e18 FROM {funding} f
                          WHERE f.user_id = s.user_id AND f.product_id = s.product_id
                            AND f.paid_at >= s.started_at AND f.paid_at <= COALESCE(s.stopped_at, now())), 0), 2)
                    ELSE round({pnl}, 2) - round({fees}, 2) END AS net
          FROM strategy_sessions s
         WHERE s.user_id = %s AND s.network = %s AND s.status <> 'running' AND s.strategy <> 'copy'
           AND {_ours('s', user_id)}
    ) r"""


def _figures(row: Optional[dict]) -> tuple[int, Optional[Decimal], Optional[Decimal]]:
    """(count, result, fees). A sum with one unknown part is unknown."""
    row = row or {}
    count = int(row.get("n") or 0)
    if not count:
        return 0, Decimal(0), Decimal(0)
    if int(row.get("unknown") or 0):
        return count, None, None
    return count, Decimal(row["net"]), Decimal(row["fees"])


def _trades_total(user_id: int, network: str, since: Optional[str]) -> tuple:
    return _figures(query_one(
        f"SELECT count(*) AS n, SUM({_TRADE_NET}) AS net, SUM({_TRADE_FEES}) AS fees, 0 AS unknown "
        f"FROM {_trades_from(user_id)}" + (f" AND v.update_ts >= now() - {since}" if since else ""),
        (int(user_id), network)))


def _runs_total(user_id: int, network: str, since: Optional[str]) -> tuple:
    return _figures(query_one(
        "SELECT count(*) AS n, SUM(r.net) AS net, SUM(r.fees) AS fees, "
        "count(*) FILTER (WHERE r.net IS NULL OR r.fees IS NULL) AS unknown "
        f"FROM {_runs_from(user_id, network)}" + (f" WHERE r.ended_at >= now() - {since}" if since else ""),
        (int(user_id), network)))


def closed_total(user_id: int, network: str, window: str = "24h") -> dict[str, Any]:
    """Everything closed in ``window``: {count, result, fees}, after fees."""
    n1, net1, fees1 = _trades_total(user_id, network, WINDOWS[window])
    n2, net2, fees2 = _runs_total(user_id, network, WINDOWS[window])
    known = net1 is not None and net2 is not None
    return {"count": n1 + n2, "result": net1 + net2 if known else None, "fees": fees1 + fees2 if known else None}


def _page(rows_of, total, page: int) -> dict[str, Any]:
    """Page 0: the last 24 hours and their total. Later pages: what is older, and the page's sum."""
    first = rows_of(f">= now() - {DAY}", FIRST_PAGE, 0)
    if page <= 0:
        rows, (_n, result, _fees) = first, total()
        older = bool(rows_of("IS NOT NULL", 1, len(first)))
    else:
        rows = rows_of("IS NOT NULL", PAGE + 1, len(first) + (page - 1) * PAGE)
        older, rows = len(rows) > PAGE, rows[:PAGE]
        nets = [r["net"] for r in rows]
        result = None if any(n is None for n in nets) else sum(nets, Decimal(0))
    return {"rows": [dict(r) for r in rows], "result": result, "older": older}


def closed_trades(user_id: int, network: str, page: int = 0) -> dict[str, Any]:
    def rows_of(when: str, limit: int, offset: int) -> list[dict]:
        return query_all(
            f"SELECT v.id, v.product_id, v.product_name, v.is_long, v.open_ts, v.update_ts, v.liquidated_amount, "
            f"{_TRADE_NET} AS net FROM {_trades_from(user_id)} AND v.update_ts {when} "
            "ORDER BY v.update_ts DESC, v.id DESC LIMIT %s OFFSET %s",
            (int(user_id), network, limit, offset)) or []

    return _page(rows_of, lambda: _trades_total(user_id, network, DAY), page)


def finished_runs(user_id: int, network: str, page: int = 0) -> dict[str, Any]:
    def rows_of(when: str, limit: int, offset: int) -> list[dict]:
        return query_all(
            f"SELECT r.* FROM {_runs_from(user_id, network)} "
            f"WHERE r.ended_at {when} ORDER BY r.ended_at DESC, r.id DESC LIMIT %s OFFSET %s",
            (int(user_id), network, limit, offset)) or []

    return _page(rows_of, lambda: _runs_total(user_id, network, DAY), page)


def neighbours(user_id: int, network: str, trade_id: int) -> tuple[Optional[int], Optional[int]]:
    """(newer, older) trade that has a card. (None, None) for a trade of a bot run."""
    who = (int(user_id), network)
    here = query_one(f"SELECT v.update_ts, v.id FROM {_trades_from(user_id)} AND v.id = %s", (*who, int(trade_id)))
    if not here or here["update_ts"] is None:
        return None, None

    def next_to(sign: str, order: str) -> Optional[int]:
        row = query_one(
            f"SELECT v.id FROM {_trades_from(user_id)} AND v.product_name ILIKE %s "
            f"AND (v.update_ts, v.id) {sign} (%s, %s) ORDER BY v.update_ts {order}, v.id {order} LIMIT 1",
            (*who, "%PERP%", here["update_ts"], here["id"]))
        return int(row["id"]) if row else None

    return next_to(">", "ASC"), next_to("<", "DESC")


def open_fees(user_id: int, network: str) -> dict[int, Optional[Decimal]]:
    """Fees paid to open what is still open, per product. Without the part already closed."""
    return {int(r["product_id"]): None if r["fee"] is None else Decimal(r["fee"]) for r in query_all(
        "SELECT v.product_id, SUM(v.open_fee * abs(v.amount) / NULLIF(v.total_open_amount, 0)) AS fee "
        "FROM venue_positions v "
        f"WHERE v.user_id = %s AND v.network = %s AND v.is_open AND {_ours('v', user_id)} GROUP BY v.product_id",
        (int(user_id), network)) or []}
