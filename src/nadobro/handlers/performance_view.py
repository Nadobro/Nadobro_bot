from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.nadobro.db import query_all
from src.nadobro.utils.visual import b, divider, esc, money, pnl_dot, signed_money
from src.nadobro.handlers import ui


PAGE_SIZE = 5


def session_realized_pnl(session: dict[str, Any]) -> tuple[Decimal, str]:
    """``(realized_pnl, source)`` for a session card: the venue-attributed
    figure when the attribution has run (``venue_realized_pnl``), else the
    bot's fill-derived ``realized_pnl`` marked as an estimate."""
    venue = session.get("venue_realized_pnl")
    if venue is not None:
        return _dec(venue), "venue"
    return _dec(session.get("realized_pnl") or 0), "bot"


def render_session_trades_view(
    user_id: int,
    network: str,
    session_id: int,
    page: int = 0,
    page_size: int = PAGE_SIZE,
) -> tuple[str, InlineKeyboardMarkup]:
    """One session's trades — the venue position windows it opened — with
    the venue's entry/exit, fees and realized PnL per trade."""
    from src.nadobro.handlers.history_view import window_lines, window_share_callback
    from src.nadobro.models.database import get_venue_positions

    page = max(0, int(page))
    session = query_all(
        "SELECT * FROM strategy_sessions WHERE id = %s AND user_id = %s AND network = %s",
        (int(session_id), int(user_id), network),
    )
    session = session[0] if session else None
    rows = get_venue_positions(user_id, network, limit=500, session_id=int(session_id)) if session else []
    total_pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = min(page, total_pages - 1)
    visible = rows[page * page_size:(page + 1) * page_size]

    if session:
        strategy = str(session.get("strategy") or "—").upper()
        pair = str(session.get("product_name") or "—")
        pnl, src = session_realized_pnl(session)
        fees = abs(_dec(session.get("total_fees_paid") or 0))
        header = [
            f"🧾 <b>Session trades</b> · {esc(strategy)} · {esc(pair)} · #{int(session_id)}",
            f"{_fmt_dt(session.get('started_at'))} · ran {_duration(session)} · "
            f"{len(rows)} trade{'' if len(rows) == 1 else 's'}",
            f"Realized {pnl_dot(pnl)} {signed_money(pnl)}{'' if src == 'venue' else ' (bot est.)'} · "
            f"Fees -{money(fees)} · Net {signed_money(pnl - fees)}",
            divider(),
        ]
    else:
        header = ["🧾 <b>Session trades</b>", "Session not found.", divider()]
    lines = list(header)
    kb_rows: list[list[InlineKeyboardButton]] = []
    for idx, row in enumerate(visible, start=page * page_size + 1):
        body = window_lines(row, network)
        lines.append(f"{idx}. {body[0]}")
        lines.extend(body[1:])
        lines.append("")
        share = window_share_callback(row)
        if share:
            kb_rows.append([InlineKeyboardButton(f"📤 Share PnL · #{idx}", callback_data=share)])
    if session and not rows:
        lines.append("No venue trades attributed to this session yet.")
        lines.append("Windows appear once the portfolio sync has seen the session's fills.")
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(ui.NAV_NEWER, callback_data=f"portfolio:session_trades:{int(session_id)}:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton(ui.NAV_OLDER, callback_data=f"portfolio:session_trades:{int(session_id)}:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("📊 Performance", callback_data="portfolio:performance")])
    kb_rows.append([InlineKeyboardButton(ui.nav_back_to("Portfolio"), callback_data="portfolio:view")])
    return "\n".join(lines)[:3500], InlineKeyboardMarkup(kb_rows)


def _dec(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _fmt_dt(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M UTC")
    return str(value or "—")


def _duration(row: dict[str, Any]) -> str:
    start = row.get("started_at")
    end = row.get("ended_at") or row.get("stopped_at") or datetime.now(timezone.utc)
    if not isinstance(start, datetime):
        return "—"
    if isinstance(end, datetime):
        seconds = int((end - start).total_seconds())
        return f"{max(0, seconds) // 3600:02d}:{(max(0, seconds) % 3600) // 60:02d}"
    return "—"


# --------------------------------------------------------------------------
# Hour x day self-analytics ("verify, don't assume" — measure YOUR runs)
# --------------------------------------------------------------------------
_DOW = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_HOUR_BLOCKS = ((0, 4), (4, 8), (8, 12), (12, 16), (16, 20), (20, 24))


def render_hours_view(user_id: int, network: str) -> tuple[str, InlineKeyboardMarkup]:
    """Bucket the user's OWN finished sessions by day-of-week x 4h UTC block.

    The grid post-mortem lesson: don't memorize schedules — measure when
    your strategy's preferred condition appears in your own data. Net PnL
    (gross − fees) per bucket, with session counts so thin samples are
    visible instead of misleading.
    """
    sessions = query_all(
        """
        SELECT started_at, realized_pnl, venue_realized_pnl, total_fees_paid
        FROM strategy_sessions
        WHERE user_id = %s AND network = %s AND started_at IS NOT NULL
          AND status != 'running'
        ORDER BY started_at DESC
        LIMIT 500
        """,
        (int(user_id), network),
    )
    buckets: dict[tuple[int, int], dict[str, Decimal | int]] = {}
    for row in sessions:
        started = row.get("started_at")
        if not isinstance(started, datetime):
            continue
        started = started if started.tzinfo else started.replace(tzinfo=timezone.utc)
        started = started.astimezone(timezone.utc)
        block = next(i for i, (lo, hi) in enumerate(_HOUR_BLOCKS) if lo <= started.hour < hi)
        key = (started.weekday(), block)
        b = buckets.setdefault(key, {"net": Decimal(0), "n": 0})
        gross, _src = session_realized_pnl(row)
        net = gross - abs(_dec(row.get("total_fees_paid") or 0))
        b["net"] = _dec(b["net"]) + net
        b["n"] = int(b["n"]) + 1

    lines = [
        f"📅 <b>Your Hours</b> · {esc(network.upper())}",
        "Net session PnL (gross − fees) by day x 4h UTC block. Your data, not a schedule",
        divider(),
    ]
    if not buckets:
        lines.append("No finished sessions yet. Run a few strategies first.")
    else:
        ranked = sorted(buckets.items(), key=lambda kv: _dec(kv[1]["net"]), reverse=True)

        def _fmt(key: tuple[int, int], stats: dict) -> str:
            dow, block = key
            lo, hi = _HOUR_BLOCKS[block]
            net = _dec(stats["net"])
            n = int(stats["n"])
            thin = " ·⚠ thin sample" if n < 3 else ""
            return (f"{pnl_dot(net)} {_DOW[dow]} {lo:02d}–{hi:02d} UTC  "
                    f"{signed_money(net)} ({n} session{'' if n == 1 else 's'}{thin})")

        lines.append("<b>Best blocks</b>")
        lines.extend(_fmt(k, v) for k, v in ranked[:3])
        if len(ranked) > 3:
            lines.append("")
            lines.append("<b>Worst blocks</b>")
            lines.extend(_fmt(k, v) for k, v in ranked[-3:][::-1])
        total_n = sum(int(v["n"]) for v in buckets.values())
        lines.append("")
        lines.append(f"{total_n} finished sessions measured. Patterns drift, so re-check monthly.")
    rows = [
        [InlineKeyboardButton("📊 Performance", callback_data="portfolio:performance")],
        [InlineKeyboardButton(ui.nav_back_to("Portfolio"), callback_data="portfolio:view")],
    ]
    return "\n".join(lines)[:3500], InlineKeyboardMarkup(rows)
