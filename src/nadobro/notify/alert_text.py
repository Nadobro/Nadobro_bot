"""What typed text asks of the alerts. Nothing is read here: the caller names the markets.

``typed_value`` reads the one number typed on the page that asks for it.
``parse`` reads a whole sentence ("alert me when BTC hits 70k"). It claims only what starts
as an order to set, show or remove an alert: a question about alerts and a trade order are
left to the chat and to the trade parsers.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Iterable, Optional

KINDS = ("above", "below", "funding_above", "funding_below", "pnl_above", "pnl_below")
PRICE, FUNDING, PNL = "price", "funding", "pnl"
ABOVE, BELOW = "above", "below"
SET, LIST = "set", "list"


def metric_of(kind: str) -> str:
    return FUNDING if kind.startswith("funding") else PNL if kind.startswith("pnl") else PRICE


def side_of(kind: str) -> str:
    return ABOVE if kind.endswith("above") else BELOW


def kind_of(metric: str, side: str) -> str:
    return side if metric == PRICE else f"{metric}_{side}"


# ── one number ──────────────────────────────────────────────────

# Digits with an optional decimal point and exponent; commas only as exact thousands
# groups, so a decimal comma ("0,0215") is asked for again and never misread.
_AMOUNT = re.compile(r"(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d+)?(?:e[+-]?\d{1,2})?|\.\d+", re.IGNORECASE)
_SHORT = {"k": 1_000.0, "m": 1_000_000.0}


def typed_value(text: str, kind: str) -> Optional[float]:
    """The alert level in ``text``, or None when it is not clearly one number.

    A price or PnL may carry ``$`` and end in ``k`` or ``m`` ("95k", "1.2m"); a funding
    rate may end in ``%``. A price must be above 0."""
    text = str(text or "").replace("−", "-")
    raw = "".join(text.split()) if re.fullmatch(r"\s*[-+$\s]*\S+\s*%?\s*", text) else ""
    funding = metric_of(kind) == FUNDING
    sign, body = re.fullmatch(r"([-+]?\$?[-+]?)(.*)", raw).groups()
    times = 1.0
    if funding:
        body = body.removesuffix("%")
    elif body[-1:].lower() in _SHORT and "e" not in body.lower():
        times, body = _SHORT[body[-1].lower()], body[:-1]
    if (funding and "$" in sign) or len(sign.replace("$", "")) > 1 or not _AMOUNT.fullmatch(body):
        return None
    value = float(body.replace(",", "")) * times * (-1.0 if "-" in sign else 1.0)
    if not math.isfinite(value) or (value <= 0 and metric_of(kind) == PRICE):
        return None
    return value


# ── a sentence ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Asked:
    action: str                     # SET or LIST
    coin: Optional[str] = None      # a market, spelled as the caller's list spells it
    unknown: Optional[str] = None   # a name that is no market
    metric: str = PRICE
    side: Optional[str] = None      # None: not said, so it follows from the value now
    value: Optional[float] = None

    @property
    def kind(self) -> Optional[str]:
        return None if self.side is None else kind_of(self.metric, self.side)


_GREETING = re.compile(r"^(?:(?:hey|hi|yo|ok|okay|please|pls|bro|nadobro|nado)[,!]?\s+)+")
_POLITE = re.compile(r"^(?:can|could|would|will) (?:you|u) (?:please |pls )?")
_WISH = re.compile(r"^(?:i want to|i wanna|i need to|i would like to|i'd like to|i want you to|i need you to) ")
_QUESTION = re.compile(
    r"^(?:how|what|whats|what's|why|when|where|which|who|do|does|did|is|are|am|can|could|should|will|would|has|have)\b")
_SHOW = re.compile(
    r"^(?:(?:what are|what's|whats|show|show me|list|view|see|open|check|do i have)\s+)?"
    r"(?:all |any )?(?:my |the )?(?:active |price )?alerts?(?: list)?$")
_REMOVE = re.compile(
    r"^(?:remove|delete|cancel|clear|drop|turn off|disable|stop)\s+(?:(?:all my|all the|all|my|the|that|this)\s+)?"
    r"(?:[a-z0-9.\-]+\s+)?(?:price |funding |pnl )?alerts?$")
_MAKE = re.compile(
    r"^(?:set up|setup|set|create|add|make|put|place|new)(?: me)?(?: up)?(?: an?| a new| the)?(?: new)?"
    r"(?: price| funding| pnl)? alerts?\b")
_ALERT = re.compile(r"^(?:price |funding |pnl )?alert(?: me)?\b")
_TELL = re.compile(r"^(?:(?:notify|tell|ping|warn|message|text|dm|remind) me|let me know)\b")
_WHEN = re.compile(r"^(?:when|if|once|as soon as|whenever)\b")
_TRADE = re.compile(r"\b(?:buy|sell|long|short|close|open|market order|limit order|tp|sl|stop loss|take profit)\b")
_FUNDING = re.compile(r"\bfunding\b")
_PNL = re.compile(r"\b(?:pnl|p&l|upnl|profit|loss)\b")
_ABOVE = re.compile(r"(?:\b(?:above|over|exceeds?|greater than|more than|higher than|rises?|climbs?|pumps?|up to|goes up|moons?)\b|>)")
_BELOW = re.compile(r"(?:\b(?:below|under|less than|lower than|drops?|falls?|dips?|dumps?|down to|goes down|sinks?|crashes)\b|<)")

_NAMES = {"bitcoin": "BTC", "ethereum": "ETH", "ether": "ETH", "solana": "SOL", "ripple": "XRP", "dogecoin": "DOGE"}
# Words of an alert sentence that are never taken for the name of a coin nobody lists.
_WORDS = frozenset("""
a an the my me i it its is are be been was to for on of at in by with from into than then that this there and or as
when if once soon whenever price prices hits hit reaches reach touches touch gets get goes go trades trading crosses
cross breaks break equals equal becomes turns above below over under exceeds exceed greater more less higher lower
up down drops drop falls fall rises rise dips dip pumps pump dumps dump climbs climb sinks sink moons crashes funding
rate pnl upnl profit loss unrealized alert alerts position positions value level mark back again please pls thanks
usd usdt dollars dollar percent daily now today just some any all out past perp coin token
""".split())


def parse(text: str, coins: Iterable[str]) -> Optional[Asked]:
    """What the sentence asks, or None when it is not an order about alerts.

    ``coins``: the markets that exist. A coin named in the sentence that is not one of them
    comes back as ``unknown``."""
    low = " ".join(str(text or "").lower().replace("−", "-").split()).rstrip(".! ")
    if not low or len(low) > 160:
        return None
    asks = low.endswith("?")
    low = _GREETING.sub("", low.rstrip("? ").strip())
    if _SHOW.fullmatch(low):
        return Asked(LIST)
    polite = _POLITE.match(low)
    if polite:
        low, asks = low[polite.end():], True
    low = _WISH.sub("", low)
    if _QUESTION.match(low):
        return None
    if _REMOVE.fullmatch(low):
        return Asked(LIST)
    start = _MAKE.match(low) or _ALERT.match(low)
    told = None if start else _TELL.match(low)
    if not (start or told):
        return None
    rest = low[(start or told).end():].strip(" ,:")
    if told and not _WHEN.match(rest):
        return None
    if _TRADE.search(rest):
        return None

    metric = FUNDING if _FUNDING.search(low) else PNL if _PNL.search(low) else PRICE
    above, below = bool(_ABOVE.search(rest)), bool(_BELOW.search(rest))
    side = ABOVE if above and not below else BELOW if below and not above else None
    words = [w.strip(".,;:!()") for w in re.sub(r"[<>]=?|=", " ", rest).split()]
    words = [w for w in words if w]
    coin, at = _coin(words, str(text or ""), coins)
    if at is not None:
        del words[at]
    figures = [w for w in words if any(ch.isdigit() for ch in w)]
    values = [typed_value(re.sub(r"(?:usd[tc]?0?|dollars?)$", "", w), kind_of(metric, ABOVE)) for w in figures]
    value = values[0] if len(values) == 1 else None
    unknown = None if coin else next(
        (w.upper() for w in words if re.fullmatch(r"[a-z][a-z0-9]{1,9}", w) and w not in _WORDS), None)

    if asks and (coin is None or value is None):
        return None             # "can you alert me?" is a question
    if coin is None and value is None and (unknown or told):
        return None             # "alert me when something big happens"
    return Asked(SET, coin, unknown, metric, side, value)


def _coin(words: list[str], typed: str, coins: Iterable[str]) -> tuple[Optional[str], Optional[int]]:
    """The market named in ``words`` and where. A market whose name is also a plain word
    ("ME", "OP") counts only when it was typed in capitals."""
    listed = {str(c).upper(): str(c) for c in coins}
    capitals = set(re.findall(r"[A-Z0-9][A-Z0-9.\-]+", typed))
    weak = None
    for i, word in enumerate(words):
        name = _NAMES.get(word, word).upper().removesuffix("-PERP")
        if name not in listed:
            continue
        if word not in _WORDS:
            return listed[name], i
        if weak is None and word.upper() in capitals:
            weak = (listed[name], i)
    return weak or (None, None)


_MENTION = re.compile(r"\balerts?\b|\b(?:notify|tell|ping|warn|message|text|dm|remind) me\b|\blet me know\b")


def mentions(text: str) -> bool:
    """Cheap first look: can ``parse`` claim this at all?"""
    return bool(_MENTION.search(str(text or "").lower()))
