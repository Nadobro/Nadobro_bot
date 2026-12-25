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
from typing import Iterable, Optional, Sequence

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.nadobro import i18n
from src.nadobro.screens.words import WORDS

RUNNING, WAITING, NEEDS_YOU, STOPPED = "🟢", "🟡", "🔴", "⚪"
MINUS = "−"
BLUE, GREEN, RED = "primary", "success", "danger"
CALLBACK_LIMIT = 64  # bytes, Telegram's own limit

# Where a button leads when more than one area has it. One callback always means one thing.
HOME, OPEN_BOT, OTHER_BOTS, MORE = "nav:main", "strategy:status", "nav:strategy_hub", "x:home:more"
PORTFOLIO, HISTORY, ORDERS = "portfolio:view", "portfolio:history", "portfolio:orders"
MARKET_MAKER = "x:mm"  # its start card, with the mode the user chose last
NADO = {"mainnet": "https://app.nado.xyz", "testnet": "https://testnet.nado.xyz"}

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


def word(key: str) -> str:
    """One translated word that goes into a slot or a label."""
    return _translated(key, i18n.get_active_language())


def _fill(template: str, values: dict, lang: str) -> str:
    def value(match):
        v = values[match.group(1)]
        out = v if isinstance(v, Html) else html.escape(str(v), quote=False)
        before = template[:match.start()]
        # Figures and addresses read left to right inside an Arabic sentence. Not in text that a
        # tap copies: the marks cannot be seen and would be copied too.
        marks = lang == "ar" and before.count("<code>") == before.count("</code>")
        return f"\u2068{out}\u2069" if marks else out

    return _SLOT.sub(value, template)


def say(key: str, **values) -> Html:
    """One translated sentence or line as HTML."""
    lang = i18n.get_active_language()
    text = html.escape(_translated(key, lang), quote=False)
    text = _CODE.sub(r"<code>\1</code>", _BOLD.sub(r"<b>\1</b>", text))
    return Html(_fill(text, values, lang))


def quote(*lines: Optional[str]) -> Html:
    """Facts, one per line. Empty lines (a fact that does not apply) are left out."""
    return Html("\n".join(x for x in lines if x))


def block(*lines: Optional[str]) -> Html:
    """Lines that belong together."""
    return Html("\n".join(x for x in lines if x))


def sentences(*parts: Optional[str]) -> Html:
    """Sentences of one paragraph. Chinese puts no space between them."""
    gap = "" if i18n.get_active_language() == "zh" else " "
    return Html(gap.join(x for x in parts if x))


def page(*blocks: Optional[str]) -> str:
    """Blocks with an empty line between them."""
    return "\n\n".join(x for x in blocks if x)


# ── buttons ─────────────────────────────────────────────────────

def button(key: str, action: str = "", color: str | None = None, *, chosen: bool = False,
           url: str | None = None, copy: str | None = None, **values) -> InlineKeyboardButton:
    """A button. ``key`` is translated; its value goes in a slot: ``"Stop loss: {value}"``."""
    lang = i18n.get_active_language()
    label = _SLOT.sub(lambda m: str(values[m.group(1)]), _translated(key, lang))
    return _button(label, action, color, chosen, url, copy)


def _button(label: str, action: str, color: str | None, chosen: bool, url: str | None = None,
            copy: str | None = None) -> InlineKeyboardButton:
    if not url and copy is None and not 0 < len(action.encode()) <= CALLBACK_LIMIT:
        raise ValueError(f"button {label!r}: callback data must be 1 to {CALLBACK_LIMIT} bytes, got {action!r}")
    return InlineKeyboardButton(
        text=f"✓ {label}" if chosen else label,
        callback_data=None if url or copy is not None else action,
        url=url,
        copy_text=_copy(copy),
        api_kwargs={"style": color} if color else None,
    )


def pick(label: str, action: str, color: str | None = None, *, chosen: bool = False) -> InlineKeyboardButton:
    """A button that is only a name or a figure, so there is nothing to translate."""
    return _button(label, action, color, chosen)


def _copy(value: str | None):
    if value is None:
        return None
    from telegram import CopyTextButton

    return CopyTextButton(value)


# A phone shows about this many characters of a label before it cuts it off.
_ROOM = {1: 34, 2: 18, 3: 11, 4: 8}


def _wide(label: str) -> int:
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in label)


def rows(buttons: Sequence[InlineKeyboardButton], width: int) -> list[Sequence[InlineKeyboardButton]]:
    return [buttons[i:i + width] for i in range(0, len(buttons), width)]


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


def open_nado(network: str, color: str | None = None) -> InlineKeyboardButton:
    """Mainnet and Testnet are two apps: the wrong one would show another account."""
    return button("Open Nado", color=color, url=NADO[_known(network)])


# ── callbacks ───────────────────────────────────────────────────

def net(network: str) -> str:
    """"m" or "t": the network a card was drawn for."""
    return _known(network)[0]


def plain(value) -> str:
    """A number inside a callback: 500, 7.2, and "?" when it is not known. 12.50 and 12.5 are the same."""
    if value is None:
        return "?"
    d = _dec(value).quantize(Decimal("1e-12"), rounding=ROUND_HALF_UP)
    return f"{d.normalize():f}" if d else "0"


def short_digest(digest: Optional[str]) -> str:
    """The part of an order digest that fits in a callback."""
    return (digest or "").lower().removeprefix("0x")[:16]


def close_sides_action(network: str, run: int) -> str:
    """The review for closing what a Delta Neutral run left open."""
    return f"x:res:both:{net(network)}:{int(run)}"


def position_action(network: str, coin: str) -> str:
    return f"x:tr:pos:{net(network)}:{coin}"


def exit_action(network: str, coin: str, kind: str) -> str:
    """``kind``: "sl" or "tp", of an open position."""
    return f"x:tr:exit:{net(network)}:{coin}:{kind}"


def close_action(network: str, coin: str, part: str) -> str:
    """The close review of ``part``, "all" or "half". It closes nothing by itself."""
    return f"x:tr:close:{net(network)}:{coin}:{part}"


# ── figures ─────────────────────────────────────────────────────
# ``None`` always means "not known yet". It is never shown as zero.

def loading() -> str:
    return word("loading")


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


def cents(value, rounding=ROUND_HALF_UP) -> Decimal:
    """The amount as it is shown, so figures on one card add up."""
    return _dec(value).quantize(Decimal("0.01"), rounding=rounding)


def worth(value) -> str:
    """An amount whose sign is said in words: a short may come with a minus, and so may fees."""
    return usd(None if value is None else abs(_dec(value)))


def signed(value) -> str:
    """A result: always with its sign, except an exact zero."""
    text = usd(value)
    return text if value is None or text.startswith(MINUS) or text == "$0.00" else f"+{text}"


def tick(value) -> Decimal:
    """Five figures, and never less than cents: a $2.1234 coin is not a $2.12 coin."""
    d = _dec(value)
    places = min(12, max(2, 4 - d.adjusted())) if d else 2
    return d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def price(value) -> str:
    """A market price, with as many decimals as a small coin needs."""
    if value is None:
        return loading()
    whole, _, rest = f"{tick(value):,f}".partition(".")
    return f"${whole}.{rest.rstrip('0').ljust(2, '0')}"


def level(value) -> str:
    """A price somebody chose: "$3,920", with decimals only when it has them."""
    return price(value).removesuffix(".00")


def times(leverage) -> str:
    return loading() if leverage is None else f"{plain(leverage)}x"


def coins(value, name: str) -> str:
    if value is None:
        return loading()
    d = abs(_dec(value)).quantize(Decimal("1e-8"), rounding=ROUND_HALF_UP)
    text = f"{d:,f}"
    return f"{text.rstrip('0').rstrip('.') if '.' in text else text} {name}"


def percent(value) -> str:
    if value is None:
        return loading()
    # A float such as 7.000000000000001 is 7%.
    text = f"{_dec(value).quantize(Decimal('1e-6'), rounding=ROUND_HALF_UP):f}"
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


def maybe_key(sent: str) -> bool:
    """What was sent has the shape of a private key: 64 hex characters. Never repeat it."""
    return bool(re.fullmatch(r"(0[xX])?[0-9a-fA-F]{64}", sent.strip()))


def maybe_secret(sent: str) -> bool:
    """What was sent has the shape of a private key or of a recovery phrase. Never repeat it.

    The words of a phrase have 3 to 8 letters. Ordinary sentences have shorter ones."""
    text = sent.strip()
    return maybe_key(text) or bool(re.fullmatch(r"[A-Za-z]{3,8}(\s+[A-Za-z]{3,8}){11,23}", text))


def clock(ts: float | None) -> Html:
    """A time of day that each phone shows in its own time zone."""
    if ts is None:
        return Html(html.escape(loading()))
    utc = datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M")
    return Html(f'<tg-time unix="{int(ts)}" format="t">{utc} UTC</tg-time>')


def updated(ts: float | None) -> Optional[Html]:
    return None if ts is None else Html(f"<i>{say('Updated {time}', time=clock(ts))}</i>")


def _known(network: str) -> str:
    """An unknown network is never drawn as test money, and never becomes a button."""
    name = str(network).strip().lower()
    if name not in NADO:
        raise ValueError(f"unknown network {network!r}")
    return name


def network_name(network: str) -> str:
    """"Mainnet" / "Testnet": names, the same in every language."""
    return _known(network).capitalize()


def test_note(network: str) -> Optional[Html]:
    """The one line that marks test money. Real money is the normal case and is not labelled."""
    return None if is_real(network) else Html(network_name(network))


def is_real(network: str) -> bool:
    return _known(network) == "mainnet"


def money_kind(network: str) -> str:
    """Goes in the ``{money}`` slot of a review: real money or test money."""
    return word("Real money" if is_real(network) else "Test money")


def left_to_stop(result, limit) -> Decimal:
    """What is left before the stop loss, from the figures as they are shown. Zero or less: reached."""
    return cents(result) + abs(cents(limit))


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
