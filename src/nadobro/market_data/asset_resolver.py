"""Resolve a ticker from free text without requiring a Nado product id.

Nado is the execution venue when the name is listed. Analysis still proceeds
for equities, unlisted crypto, and commodities. Ordinary words are never guessed
to be tickers: a text that names no asset resolves to an empty symbol.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

# Never tickers unless written $LIKE or LIKE-PERP: words people type in capitals
# for emphasis, trading shorthand, and Nadobro's own vocabulary.
_NOT_TICKERS = frozenset(
    """
    a about after all am an and any app are ask at be beat best bid bot bro but buy
    big by call can cancel chart check close copy could daily day deposit did do does down
    explain fee fees for from get give go good had has have help hey high hours how i if
    in into is it just keep last latest let live long low make many margin market
    may me min max miss month more move much must my need new news next no not now of
    off ok okay on one open or order orders our out over paid pay perp perps please
    points price put puts read rsi run safe say see sell set share short should show
    so some start still stop take team tell than thanks that the their them then
    there these they this those time to today total trade trader trades trading up us use
    user users vault volume vs wallet want was we week weekly were what when where
    which who why will with work would year yes yet you your
    nado nadobro ink grid rgrid dgrid mid vol dn howl
    pnl tp sl usd usdt usdt0 usdc api nlp ta oi pm am hr eps ohlc ohlcv macd atr ema
    sma vwap roi apr apy ath atl dca twap pov ai ui id faq nft lp mm ct dex cex clob
    etf etfs sec fed cpi fomc gdp uk eu utc gmt est asap imo lol wtf gm gn wen ser
    adl ioc fok gtc gtd rfq otc kyc kyb aml vip tvl fdv iso mcp mev dao tge rpc sdk
    invite refer ref refs bonus promo reward friend team staked copied maker taker
    daily weekly yearly annual gross stock stocks tech before during until since
    """.split()
)

_COMMODITIES = {"WTI", "XAG", "XAU", "CL", "GC", "SI", "BRENT", "NG", "HG"}
_KNOWN_EQUITIES = {
    "AAPL", "MSFT", "AMZN", "NVDA", "GOOG", "GOOGL", "META", "TSLA", "NFLX", "AMD",
    "INTC", "MU", "ORCL", "PLTR", "COIN", "HOOD", "MSTR", "CRCL", "CBRS", "SPY", "QQQ",
}
_CRYPTO_NAMES = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
    "solana": "SOL",
    "dogecoin": "DOGE",
    "ripple": "XRP",
    "binance": "BNB",
}
_KNOWN_CRYPTO = {
    "BTC", "ETH", "SOL", "XRP", "BNB", "LINK", "DOGE", "AVAX", "SUI", "APT",
    "NEAR", "ADA", "DOT", "ATOM", "OP", "ARB", "PEPE", "WIF", "TAO", "HYPE",
    "INK",
}
# Tickers that are also ordinary words. In lower case they count only where a
# ticker would stand ("link price", "price of near"), and rank last, so "is the
# BTC price near 100k" is about BTC.
_WORDLIKE = {
    "ARB", "APT", "ATOM", "BASE", "CL", "COIN", "DOT", "GC", "HG", "HOOD", "HYPE",
    "INK", "LINK", "MEME", "META", "MON", "MU", "NEAR", "NG", "OP", "PUMP", "SI",
    "SPY", "TRUMP",
}
_QUOTE_CURRENCIES = {"USD", "USDT", "USDC"}

_TICKER_RE = re.compile(r"\$([A-Za-z]{1,6})\b")
_PERP_RE = re.compile(r"\b([A-Za-z]{1,6})-PERP\b", re.IGNORECASE)
_TOKEN_RE = re.compile(r"\b([A-Za-z]{2,6})\b(?!['’][tT]\b)")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_BEFORE_TICKER_RE = re.compile(
    r"(?:^|\b(?:of|for|on|is|does|did|will|can|buy|sell|long|short|read|predict|"
    r"current|what['’]?s|how['’]?s)\s)$",
    re.IGNORECASE,
)
_AFTER_TICKER_RE = re.compile(
    r"-perp\b|['’]s\b|\s(?:perps?|price|quote|funding|(?:24h\s)?volume|spread|charts?|candles?|"
    r"rsi|macd|earnings|eps|up or down|trading at|\d+\s?(?:m|h|d|min|hr)\w*)\b",
    re.IGNORECASE,
)
# Longest text _BEFORE_TICKER_RE and _BEFORE_QUOTED_RE need to see, with the
# character before it. Searching the whole prefix for every word is quadratic.
_BEFORE_WINDOW = 16
# What stands before a ticker nobody lists when a price is asked for. "Does ADL
# use mark price?" asks about a word in capitals, not for its price.
_BEFORE_QUOTED_RE = re.compile(
    r"\b(?:(?:price|quote|volume|stats)\s(?:of|for|on)|how much (?:is|does))\s$", re.IGNORECASE
)
# A message that is only market words and then the ticker: "funding rate hype".
# Other words make it a phrase: "send me the chart link", "why the price pump".
_MARKET_WORDS_THEN_TICKER_RE = re.compile(
    r"(?:(?:show|get|check|what['’]?s|current|live|latest|mark|price|quote|funding|rate|"
    r"spread|volume|open interest|oi|charts?|candles?|rsi|macd|\d+\s?(?:m|h|d|min|hr))\s)+"
    r"([a-z]{2,6})(?:\s(?:now|today|please|pls|rn))?\W*",
    re.IGNORECASE,
)
# A lower-case ticker nobody lists is still clear when it is the subject of an
# earnings question: "cbrs earnings", "will cbrs beat". Not when people ask about
# their own income: "when do I get my invite earnings".
_EARNINGS_SUBJECT_RE = re.compile(
    r"\b([a-z]{2,6})(?:['’]s)?\s+(?:earnings|eps|beat\s+or\s+miss|miss\s+or\s+beat)\b"
    r"|\b(?:earnings|eps)\s+(?:(?:report|call|print|date)\s+)?(?:for|of)\s+([a-z]{2,6})\b"
    r"|\b(?:will|does|did|can)\s+([a-z]{2,6})\s+(?:beat|miss)\b",
    re.IGNORECASE,
)
_OWN_INCOME_RE = re.compile(r"\b(?:i|we|my|our)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ResolvedAsset:
    symbol: str
    asset_class: str  # nado_perp | crypto | equity | commodity | unknown
    nado_product_id: Optional[int] = None
    tradeable_on_nado: bool = False


def _nado_lookup(symbol: str, network: str) -> tuple[Optional[int], bool]:
    try:
        from src.nadobro.config import get_product_id, get_perp_products

        pid = get_product_id(symbol, network=network)
        if pid is not None:
            return int(pid), True
        listed = {p.upper() for p in (get_perp_products(network=network) or [])}
        return None, symbol.upper() in listed
    except Exception:
        return None, False


def _classify(symbol: str, *, nado_pid: Optional[int], nado_listed: bool) -> str:
    if nado_listed or nado_pid is not None:
        return "nado_perp"
    up = symbol.upper()
    if up in _COMMODITIES:
        return "commodity"
    if up in _KNOWN_CRYPTO:
        return "crypto"
    return "equity"


def _known_symbols() -> set[str]:
    """Every symbol recognised in any letter case. Memory only, never fetches."""
    # Bare "INK" means the chain unless Nado lists it; $INK always works.
    known = (_KNOWN_CRYPTO | _KNOWN_EQUITIES | _COMMODITIES) - {"INK"}
    try:
        from src.nadobro.config import PRODUCTS
        from src.nadobro.venue.product_catalog import cached_perp_names

        known |= {n.upper() for n, info in PRODUCTS.items() if info.get("type") == "perp"}
        known |= {n.upper() for n in cached_perp_names()}
    except Exception:
        pass
    return known


def _capital_tokens(raw: str) -> list[re.Match[str]]:
    """Tokens typed in capitals, as opposed to a message typed in capitals."""
    words = list(_TOKEN_RE.finditer(raw))
    tokens = [m for m in words if m[0].isupper() and m[0].lower() not in _NOT_TICKERS]
    if raw == raw.upper() and len(words) > 1 and len({m[0] for m in tokens}) != 1:
        return []
    return tokens


def named_symbols(text: str, extra: Iterable[str] = (), *, for_quote: bool = False) -> list[str]:
    """Assets the text actually names, best first; an ordinary word is never one.

    ``for_quote``: a word in capitals that nobody lists counts only where the
    text asks for its price. Memory only, so it is safe inside a coroutine.
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        return []
    known = _known_symbols() | {s.upper() for s in extra}
    shouting = raw == raw.upper()
    lead = _MARKET_WORDS_THEN_TICKER_RE.fullmatch(raw)

    def stands_as_ticker(m: re.Match[str], before: re.Pattern[str]) -> bool:
        return bool(
            (lead and lead.start(1) == m.start())
            or before.search(raw, max(0, m.start() - _BEFORE_WINDOW), m.start())
            or _AFTER_TICKER_RE.match(raw, m.end())
        )

    names = [m.group(1).upper() for m in _TICKER_RE.finditer(raw)]
    names = [n for n in names if n not in _QUOTE_CURRENCIES]
    names += [m.group(1).upper() for m in _PERP_RE.finditer(raw)]
    q = raw.lower()
    names += [sym for name, sym in _CRYPTO_NAMES.items() if re.search(rf"\b{name}\b", q)]

    wordlike: list[str] = []
    for m in _WORD_RE.finditer(raw):
        word, sym = m.group(0), m.group(0).upper()
        if sym not in known:
            continue
        typed_as_ticker = word.isupper() and not shouting
        if sym == "COIN" and not typed_as_ticker:
            continue
        if typed_as_ticker or (sym not in _WORDLIKE and word.lower() not in _NOT_TICKERS):
            names.append(sym)
        elif stands_as_ticker(m, _BEFORE_TICKER_RE):
            wordlike.append(sym)

    names += [
        sym for sym in known
        if not sym.isalnum() and re.search(rf"\b{re.escape(sym.lower())}\b", q)
    ]

    if not _OWN_INCOME_RE.search(raw):
        for m in _EARNINGS_SUBJECT_RE.finditer(raw):
            subject = next(g for g in m.groups() if g)
            if subject.lower() not in _NOT_TICKERS:
                names.append(subject.upper())
    names += [
        m[0] for m in _capital_tokens(raw)
        if not for_quote or m[0] in known or stands_as_ticker(m, _BEFORE_QUOTED_RE)
    ]
    return list(dict.fromkeys(names + wordlike))


def is_known_crypto(symbol: str) -> bool:
    return str(symbol or "").upper() in _KNOWN_CRYPTO


def is_non_crypto(symbol: str) -> bool:
    """Known stocks and commodities, whose ticker on a coin site is another asset."""
    return str(symbol or "").upper() in (_KNOWN_EQUITIES | _COMMODITIES)


def resolve_asset(
    text: str, *, network: str = "mainnet", for_quote: bool = False
) -> ResolvedAsset:
    """The asset ``text`` names, or an empty symbol when it names none."""
    try:
        from src.nadobro.config import get_perp_products

        products = get_perp_products(network=network) or []
    except Exception:
        products = []

    # Prefer a Nado-listed name when present, else the first one named.
    first: Optional[ResolvedAsset] = None
    for sym in named_symbols(text, products, for_quote=for_quote):
        pid, listed = _nado_lookup(sym, network)
        asset = ResolvedAsset(
            symbol=sym,
            asset_class=_classify(sym, nado_pid=pid, nado_listed=listed),
            nado_product_id=pid,
            tradeable_on_nado=bool(listed or pid is not None),
        )
        if asset.tradeable_on_nado:
            return asset
        first = first or asset
    return first or ResolvedAsset("", "unknown")
