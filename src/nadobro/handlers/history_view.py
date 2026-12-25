"""The lines of one trade in the list of a bot run (``performance_view``). A trade is a venue
position window: one open to close cycle, with the entry, exit, fees and PnL that Nado reports."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from src.nadobro.utils.visual import b, esc, money, pnl_dot, price_text, signed_money


def window_lines(row: dict[str, Any], network: str) -> list[str]:
    """Three display lines for one venue position window (shared with the
    per-session trades view)."""
    pair = _resolve_pair_name(row.get("product_id"), str(row.get("product_name") or ""), network)
    is_long = row.get("is_long")
    side = "📈 long" if is_long else ("📉 short" if is_long is not None else "trade")
    margin = "iso" if bool(row.get("isolated")) else "cross"
    is_open = bool(row.get("is_open"))
    entry = _dec(row.get("avg_entry_price"))
    exit_px = _dec(row.get("avg_exit_price"))
    size = _dec(row.get("total_close_amount")) if not is_open else _dec(row.get("amount"))
    if size <= 0:
        size = _dec(row.get("max_amount"))
    pnl = _dec(row.get("realized_pnl"))
    fees = _dec(row.get("open_fee")) + _dec(row.get("close_fee"))
    when = _fmt_ts(row.get("update_ts")) if not is_open else "open"
    tag = _source_tag(row)
    head = f"{b(pair)}  {side} · {margin} · {tag}" + (f" · {when}" if when else "")
    if is_open:
        detail = f"    {_fmt_size(size)} @ ${price_text(entry)} · OPEN · held {_hold_duration(row.get('open_ts'), None)}"
    else:
        detail = (
            f"    {_fmt_size(size)} @ ${price_text(entry)} → ${price_text(exit_px)} · "
            f"held {_hold_duration(row.get('open_ts'), row.get('update_ts'))}"
        )
    result = f"    Realized {pnl_dot(pnl)} {signed_money(pnl)} · Fees -{money(abs(fees))}"
    if _dec(row.get("liquidated_amount")) > 0:
        result += " · ⚠ liquidated"
    return [head, detail, result]


def window_share_callback(row: dict[str, Any]) -> str | None:
    """Share-card callback for a CLOSED window (an open one has no exit yet)."""
    if bool(row.get("is_open")) or row.get("id") is None:
        return None
    return f"portfolio:share_pnl:vp:{int(row['id'])}"


def _source_tag(row: dict[str, Any]) -> str:
    strategy = str(row.get("session_strategy") or "").strip().lower()
    sid = row.get("strategy_session_id")
    if strategy and sid:
        return f"{esc(strategy)} #{int(sid)}"
    if sid:
        return f"session #{int(sid)}"
    source = str(row.get("source") or "").strip().lower()
    if source in ("", "manual", "default"):
        return "manual"
    return esc(source)


def _resolve_pair_name(product_id: Any, stored: str, network: str) -> str:
    """Resolve a display pair name from the product id, falling back to the
    stored name — never surface a raw ``ID:0`` / ``ID:5`` to the user."""
    stored = (stored or "").strip()
    if stored and not stored.startswith("ID:"):
        return stored
    try:
        pid = int(product_id) if product_id is not None else 0
    except (TypeError, ValueError):
        pid = 0
    if pid > 0:
        try:
            from src.nadobro.config import get_product_name

            name = get_product_name(pid, network=network)
            if name and not str(name).startswith("ID:"):
                return name
        except Exception:
            pass
    return stored or "—"


def _dec(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal("0")


def _fmt_size(value: Decimal) -> str:
    text = f"{value:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _fmt_ts(value: Any) -> str:
    dt = _as_dt(value)
    return dt.strftime("%b %d %H:%M") if dt else ""


def _hold_duration(opened: Any, closed: Any) -> str:
    start = _as_dt(opened)
    end = _as_dt(closed) or datetime.now(timezone.utc)
    if not start:
        return "—"
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    return f"{seconds // 86400}d {(seconds % 86400) // 3600}h"
