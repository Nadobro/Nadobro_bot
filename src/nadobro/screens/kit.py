"""The one place that turns a sentence and its values into a Telegram message.

Sentences are written the way the design shows them: ``**bold**``, `` `tap to copy` ``,
``{name}`` for a value. The whole sentence is the translation key, so word order can
change per language. Values are escaped here and can never add formatting.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.nadobro import i18n
from src.nadobro.screens.words import WORDS

RUNNING, WAITING, NEEDS_YOU, STOPPED = "🟢", "🟡", "🔴", "⚪"
MINUS = "−"
BLUE, GREEN, RED = "primary", "success", "danger"
CALLBACK_LIMIT = 64  # bytes, Telegram's own limit

_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_CODE = re.compile(r"`(.+?)`", re.S)
_SLOT = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_TAG = re.compile(r"<[^>]+>")


class Html(str):
    """Text that is already safe HTML, such as a time tag. Everything else is escaped."""


@dataclass(frozen=True)
class Screen:
    text: str
    keyboard: Optional[InlineKeyboardMarkup] = None
    parse_mode: str = "HTML"

    @property
    def plain(self) -> str:
        """The same words without formatting, for when Telegram refuses the HTML."""
        return html.unescape(_TAG.sub("", self.text))


# ── words ───────────────────────────────────────────────────────

def _translated(key: str, lang: str) -> str:
    if lang == "en":
        return key
    entry = WORDS.get(key)
    if entry and lang in entry:
        return entry[lang]
    i18n._record_missing(lang, key)
    return key


def _fill(template: str, values: dict, lang: str) -> str:
    def value(match):
        v = values[match.group(1)]
        out = v if isinstance(v, Html) else html.escape(str(v), quote=False)
        # Figures and addresses read left to right inside an Arabic sentence.
        return f"\u2068{out}\u2069" if lang == "ar" else out

    return _SLOT.sub(value, template)


def say(key: str, **values) -> Html:
    """One translated sentence or line as HTML."""
    lang = i18n.get_active_language()
    text = html.escape(_translated(key, lang), quote=False)
    text = _CODE.sub(r"<code>\1</code>", _BOLD.sub(r"<b>\1</b>", text))
    return Html(_fill(text, values, lang))


def quote(*lines: Optional[str]) -> Html:
    """The indented block of facts. Empty lines (a fact that does not apply) are left out."""
    return Html("<blockquote>" + "\n".join(x for x in lines if x) + "</blockquote>")


def block(*lines: Optional[str]) -> Html:
    """Lines that belong together."""
    return Html("\n".join(x for x in lines if x))


def page(*blocks: Optional[str]) -> str:
    """Blocks with an empty line between them."""
    return "\n\n".join(x for x in blocks if x)


# ── buttons ─────────────────────────────────────────────────────

def button(key: str, action: str = "", color: str | None = None, *, chosen: bool = False,
           url: str | None = None, copy: str | None = None, **values) -> InlineKeyboardButton:
    """A button. ``key`` is translated; its value goes in a slot: ``"Stop loss: {value}"``."""
    lang = i18n.get_active_language()
    label = _SLOT.sub(lambda m: str(values[m.group(1)]), _translated(key, lang))
    extra: dict = {"style": color} if color else {}
    if not url and copy is None and not 0 < len(action.encode()) <= CALLBACK_LIMIT:
        raise ValueError(f"button {key!r}: callback data must be 1 to {CALLBACK_LIMIT} bytes, got {action!r}")
    return InlineKeyboardButton(
        text=f"✓ {label}" if chosen else label,
        callback_data=None if url or copy is not None else action,
        url=url,
        copy_text=_copy(copy),
        api_kwargs=extra or None,
    )


def _copy(value: str | None):
    if value is None:
        return None
    from telegram import CopyTextButton

    return CopyTextButton(value)


# A phone shows about this many characters of a label before it cuts it off.
_ROOM = {1: 34, 2: 17, 3: 11, 4: 8}


def _wide(label: str) -> int:
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in label)


def keyboard(*rows: Iterable[Optional[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    """Rows of buttons. A row whose labels do not fit is given one row per button, because
    the part Telegram cuts off is usually the value."""
    out = []
    for row in rows:
        row = [b for b in row if b is not None]
        if not row:
            continue
        room = _ROOM.get(len(row), 6)
        if len(row) > 1 and any(_wide(b.text) > room for b in row):
            out.extend([b] for b in row)
        else:
            out.append(row)
    return InlineKeyboardMarkup(out)


# ── figures ─────────────────────────────────────────────────────
# ``None`` always means "not known yet". It is never shown as zero.

def loading() -> str:
    return _translated("loading", i18n.get_active_language())


def _dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def usd(value, decimals: int = 2) -> str:
    if value is None:
        return loading()
    d = _dec(value).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return f"{MINUS if d < 0 else ''}${abs(d):,.{decimals}f}"


def dollars(value) -> str:
    """An amount somebody chose: "$100", and cents only when it has them."""
    if value is None:
        return loading()
    return usd(value, 0 if _dec(value) == _dec(value).to_integral_value() else 2)


def signed(value) -> str:
    """A result: always with its sign, except an exact zero."""
    text = usd(value)
    return text if value is None or text.startswith(MINUS) or text == "$0.00" else f"+{text}"


def price(value) -> str:
    """A market price, with as many decimals as a small coin needs."""
    if value is None:
        return loading()
    a = abs(_dec(value))
    if a >= 1 or a == 0:
        return usd(value)
    return usd(value, min(12, 3 - a.adjusted()))


def coins(value, name: str) -> str:
    if value is None:
        return loading()
    d = abs(_dec(value)).quantize(Decimal("1e-8"), rounding=ROUND_HALF_UP)
    text = f"{d:,f}"
    return f"{text.rstrip('0').rstrip('.') if '.' in text else text} {name}"


def percent(value) -> str:
    if value is None:
        return loading()
    text = f"{_dec(value):f}"
    return f"{text.rstrip('0').rstrip('.') if '.' in text else text}%"


def lasted(seconds) -> str:
    """"2d 4h", "3h 12m", "48m". Short forms need no plural rules."""
    if seconds is None:
        return loading()
    minutes = max(0, int(seconds)) // 60
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    pairs = [("d", days), ("h", hours)] if days else [("h", hours), ("m", minutes)] if hours else [("m", minutes)]
    return " ".join(f"{n}{unit}" for unit, n in pairs if n or len(pairs) == 1)


def address(value: str) -> str:
    return value if len(value) <= 12 else f"{value[:6]}…{value[-4:]}"


def clock(ts: float | None) -> Html:
    """A time of day that each phone shows in its own time zone."""
    if ts is None:
        return Html(html.escape(loading()))
    utc = datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M")
    return Html(f'<tg-time unix="{int(ts)}" format="t">{utc} UTC</tg-time>')


def updated(ts: float | None) -> Optional[Html]:
    return None if ts is None else Html(f"<i>{say('Updated {time}', time=clock(ts))}</i>")


def network_name(network: str) -> str:
    """"Mainnet" / "Testnet": names, the same in every language."""
    return "Mainnet" if str(network).lower() == "mainnet" else "Testnet"


def is_real(network: str) -> bool:
    return str(network).lower() == "mainnet"


def money_kind(network: str) -> str:
    """Goes in the ``{money}`` slot of a review: real money or test money."""
    return _translated("Real money" if is_real(network) else "Test money", i18n.get_active_language())


def stop_line(result, limit) -> Optional[Html]:
    """How far a run is from its stop loss: the stop on the left, zero at the tick, now at the dot."""
    if result is None or not limit:
        return None
    cells = 10
    limit = abs(_dec(limit))
    at = _dec(result) / limit * cells
    if at > 0:
        drawn = "─" * cells + "┼" + "─" * min(5, int(at)) + "●"
    elif at == 0:
        drawn = "─" * cells + "●"
    else:
        left = max(0, min(cells - 1, cells - 1 + int(at)))
        drawn = "─" * left + "●" + "─" * (cells - 1 - left) + "┼"
    # Kept left to right: mirrored, the drawing would say the opposite.
    return Html(f"\u2066{usd(-limit)} {drawn}\u2069" if i18n.get_active_language() == "ar" else f"{usd(-limit)} {drawn}")
