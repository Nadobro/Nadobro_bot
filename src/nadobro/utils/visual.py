import html as _html
from decimal import Decimal, ROUND_HALF_UP

DIVIDER = "──────────────────"


def _d(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value or "0"))


def divider() -> str:
    return DIVIDER


def esc(value) -> str:
    """Escape a dynamic value for Telegram HTML parse mode."""
    return _html.escape(str(value), quote=False)


def b(text) -> str:
    """Bold a (dynamic, escaped) value for Telegram HTML parse mode."""
    return f"<b>{esc(text)}</b>"


def header(emoji: str, label: str) -> str:
    # Telegram HTML parse mode (portfolio views are sent with
    # parse_mode=HTML; the old Markdown ``*...*`` rendered as literal
    # asterisks because these screens never set a parse mode).
    return f"<b>{emoji} {esc(label)}</b>"


def kv(label: str, value: str) -> str:
    return f"{label} {value}"


def pnl_dot(value: Decimal) -> str:
    return "🟢" if _d(value) >= 0 else "🔴"


def _quantize(value: Decimal, decimals: int) -> Decimal:
    quantum = Decimal(1).scaleb(-max(0, int(decimals)))
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def qty(value, max_decimals: int = 8) -> str:
    """Format a base/token quantity as a plain, complete decimal — never
    exponent notation, never a 28-digit division tail.

    A size derived from ``quote / price`` is a Decimal with full context
    precision (e.g. ``0.0006024096385542168674698795181``); ``:g`` on it prints
    every digit (the "6^4 blaa blaa" the user saw on the Desk card). Round to
    ``max_decimals`` and strip trailing zeros so ``0.01535000000000003`` → ``0.01535``
    and ``0.7`` stays ``0.7``."""
    d = _d(value)
    try:
        q = d.quantize(Decimal(1).scaleb(-max(0, int(max_decimals))), rounding=ROUND_HALF_UP)
        # normalize() can yield exponent form for integers (7 -> 7E+0); format
        # with :f to force plain notation, then trim the fractional zeros.
        text = f"{q:f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"
    except Exception:
        return str(d)


def price(value, ccy: str = "USD") -> str:
    """Format a price with thousands separators and NO exponent — showing the
    complete figure (``$61,988.84``), not ``.4g``'s ``6.199e+04`` which both
    goes exponential AND drops the cents. Sub-dollar prices keep more decimals."""
    d = _d(value)
    a = abs(d)
    decimals = 2 if a >= 1 else (6 if a > 0 else 2)
    return money(d, ccy, decimals=decimals)


def signed(amount: Decimal, decimals: int = 2) -> str:
    value = _quantize(_d(amount), decimals)
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(value):,.{max(0, int(decimals))}f}"


def signed_money(amount: Decimal, decimals: int = 2) -> str:
    """Signed dollar amount: +$12.30 / -$19.19 (PnL, funding, fees deltas)."""
    value = _quantize(_d(amount), decimals)
    sign = "+" if value >= 0 else "-"
    return f"{sign}${abs(value):,.{max(0, int(decimals))}f}"


def pct(value: Decimal) -> str:
    return f"{signed(_d(value), 2)}%"


def position_badges(isolated: bool, is_long: bool) -> str:
    margin = "🔒 ISO" if isolated else "⚖️ CROSS"
    direction = "📈 LONG" if is_long else "📉 SHORT"
    return f"{margin} {direction}"


def money(value: Decimal, ccy: str = "USDT", decimals: int = 2) -> str:
    amount = _quantize(_d(value), decimals)
    prefix = "$" if ccy.upper() in {"USD", "USDT", "USDC"} else ""
    suffix = "" if prefix else f" {ccy.upper()}"
    return f"{prefix}{amount:,.{max(0, int(decimals))}f}{suffix}"


def price_text(value, *, exact: bool = False) -> str:
    """A market price without its ``$``: cents from $1 up, about four significant
    digits below it. ``money`` printed KPEPE at 0.003712 as $0.00.

    ``exact``: a level someone typed (an alert), shown to eight digits at any size."""
    amount = _d(value)
    if not amount.is_finite():
        return str(amount)
    decimals = 2
    if amount and (exact or abs(amount) < 1):
        decimals = max(2, (7 if exact else 3) - amount.adjusted())
    text = f"{_quantize(amount, decimals):,.{decimals}f}"
    whole, _, fraction = text.partition(".")
    return f"{whole}.{fraction.rstrip('0').ljust(2, '0')}"
