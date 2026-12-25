import re
from typing import Optional

from src.nadobro.config import PRODUCTS, get_perp_products

TRADE_KEYWORDS = ("buy", "sell", "long", "short", "market", "limit")


def _extract_product(text_lower: str, network: str = "mainnet", client=None) -> Optional[str]:
    for symbol in get_perp_products(network=network, client=client):
        checks = (symbol.lower(), f"{symbol.lower()}-perp")
        if any(token and re.search(rf"\b{re.escape(token)}\b", text_lower) for token in checks):
            return symbol
    # Live catalog lists can omit static perps; fall back to PRODUCTS so NL closes still resolve.
    for name, info in sorted(PRODUCTS.items(), key=lambda kv: -len(kv[0])):
        if info.get("type") != "perp":
            continue
        token = (name or "").strip().lower()
        if token and re.search(rf"\b{re.escape(token)}\b", text_lower):
            return name.strip()
    return None


def _extract_direction(text_lower: str) -> Optional[str]:
    if re.search(r"\b(buy|long)\b", text_lower):
        return "long"
    if re.search(r"\b(sell|short)\b", text_lower):
        return "short"
    return None


from src.nadobro.utils.text_intent import command_text, plain_numbers  # noqa: E402,F401  (re-exported)

_CLOSE_VERB = r"\b(?:close|exit|flatten|square|reduce|liquidate)\b"
_USD_WORD = r"(?:usdt0?|usdc|usd|dollars?|bucks)"


def normalize_numbers(text_lower: str) -> str:
    """``plain_numbers``, and without the "$" of a PRICE ("at $4,200" -> "at 4200").

    The "$" of an AMOUNT stays: the caller must see that it is dollars, not coins."""
    return re.sub(
        r"((?:\b(?:tp|sl|take\s*-?profit|stop\s*-?loss|limit|price|at)\b\s*[:=@]?|@)\s*)\$\s*(?=\d)",
        r"\1", plain_numbers(text_lower),
    )


def _is_percent(text_lower: str, end: int) -> bool:
    return bool(re.match(r"\s*(?:%|percent\b|pct\b)", text_lower[end:]))


def _is_dollars(text_lower: str, span: tuple[int, int]) -> bool:
    return bool(
        re.search(r"\$\s*$", text_lower[: span[0]])
        or re.match(rf"\s*{_USD_WORD}\b", text_lower[span[1]:])
    )


def parse_trade_intent(text: str, network: str = "mainnet", client=None) -> Optional[dict]:
    raw = command_text(text) or ""
    if not raw:
        return None
    text_lower = normalize_numbers(raw.lower())
    if not any(word in text_lower for word in TRADE_KEYWORDS):
        return None
    # "close my long 2 ETH" ends a position. It must never open another one.
    if re.search(_CLOSE_VERB + r".*\b(?:buy|sell|long|short)\b", text_lower):
        return None

    direction = _extract_direction(text_lower)
    product = _extract_product(text_lower, network=network, client=client)
    order_type = "limit" if re.search(r"\blimit\b", text_lower) else "market"

    leverage = None
    lev_match = re.search(r"\b(\d+(?:\.\d+)?)\s*x\b", text_lower)
    if lev_match:
        try:
            leverage = int(float(lev_match.group(1)))
        except (TypeError, ValueError):
            leverage = None

    tp = None
    sl = None
    limit_price = None
    consumed = []

    unreadable = []
    _at = r"\s*(?:price\s*)?(?:at\b|[:=@])?\s*(\d+(?:\.\d+)?)\b"
    tp_match = re.search(r"\b(?:tp|take\s*-?profit)\b" + _at, text_lower)
    if tp_match:
        consumed.append(tp_match.span(1))
        if _is_percent(text_lower, tp_match.end(1)):
            unreadable.append("tp (as a price)")
        else:
            tp = float(tp_match.group(1))

    sl_match = re.search(r"\b(?:sl|stop\s*-?loss)\b" + _at, text_lower)
    if sl_match:
        consumed.append(sl_match.span(1))
        if _is_percent(text_lower, sl_match.end(1)):
            unreadable.append("sl (as a price)")
        else:
            sl = float(sl_match.group(1))

    limit_match = re.search(r"\blimit(?:\s+at|\s+price|@)?\s*(\d+(?:\.\d+)?)\b", text_lower)
    if limit_match:
        try:
            limit_price = float(limit_match.group(1))
            consumed.append(limit_match.span(1))
        except (TypeError, ValueError):
            limit_price = None

    # "Long 2 SOL 5x at 83.0" — treat explicit "at <price>" as a limit order (not a market quote).
    at_price_match = next(
        (m for m in re.finditer(r"(?:\bat\s+|@\s*)(\d+(?:\.\d+)?)\b", text_lower)
         if m.span(1) not in consumed), None)
    if at_price_match:
        try:
            at_px = float(at_price_match.group(1))
            consumed.append(at_price_match.span(1))
            if order_type == "market":
                order_type = "limit"
            if limit_price is None:
                limit_price = at_px
        except (TypeError, ValueError):
            pass

    if lev_match:
        consumed.append(lev_match.span(1))

    numeric_tokens = []
    for m in re.finditer(r"\b\d+(?:\.\d+)?\b", text_lower):
        span = m.span(0)
        if any(span[0] >= c[0] and span[1] <= c[1] for c in consumed):
            continue
        if _is_percent(text_lower, span[1]):
            continue
        try:
            numeric_tokens.append((float(m.group(0)), span))
        except ValueError:
            pass

    size = numeric_tokens[0][0] if numeric_tokens else None
    size_usd = None
    if order_type == "limit" and limit_price is None and len(numeric_tokens) >= 2:
        size = numeric_tokens[0][0]
        limit_price = numeric_tokens[1][0]
    # This parser orders in coins. "$100 of ETH" must never become 100 ETH.
    if numeric_tokens and _is_dollars(text_lower, numeric_tokens[0][1]):
        size_usd, size = size, None

    # A side word is what makes text an order. Without one, only an explicit
    # limit instruction counts — "top 5 news in the ETH market today" used to
    # read as size 5 on ETH and get "I need a bit more info".
    looks_like_trade = bool(
        direction or (product and re.search(r"\blimit\b", text_lower))
    )
    if not looks_like_trade:
        return None

    missing = []
    if not direction:
        missing.append("side")
    if not product:
        missing.append("product")
    if size is None and size_usd is None:
        missing.append("size")
    if order_type == "limit" and limit_price is None:
        missing.append("limit_price")
    missing.extend(unreadable)

    return {
        "kind": "trade",
        "direction": direction,
        "product": product,
        "order_type": order_type,
        "size": size,
        "size_usd": size_usd,
        "leverage": leverage,
        "limit_price": limit_price,
        "tp": tp,
        "sl": sl,
        "missing": missing,
        "raw": raw,
    }


def _looks_like_question(text_lower: str) -> bool:
    if "?" in text_lower:
        return True
    return bool(
        re.match(
            r"^\s*(what|why|how|when|where|who|can|could|would|should|is|are|do|does|did)\b",
            text_lower,
        )
    )


def parse_interaction_intent(text: str, network: str = "mainnet", client=None) -> Optional[dict]:
    raw = (text or "").strip()
    if not raw:
        return None

    text_lower = raw.lower()
    words = re.findall(r"[a-z0-9]+", text_lower)
    if not words:
        return None
    is_short_command = len(words) <= 5

    # PnL/account-profit checks should route to live portfolio data, even when
    # phrased as a question.
    if re.search(r"\b(pnl|profit|unrealized|realized)\b", text_lower) and re.search(
        r"\b(my|current|now|account|portfolio|positions?|am i|how much)\b",
        text_lower,
    ):
        return {"kind": "interaction", "action": "open_view", "target": "portfolio:view", "raw": raw}

    # Position-closing intents — instructions only, never questions.
    _cmd = command_text(raw)
    if _cmd is not None and re.search(r"\b(close|exit)\b", _cmd.lower()):
        text_lower = _cmd.lower()
        product = _extract_product(text_lower, network=network, client=client)
        if not product and re.search(r"\b(all|everything)\b", text_lower) and re.search(
            r"\b(position|positions|order|orders|trade|trades)\b",
            text_lower,
        ):
            return {"kind": "interaction", "action": "close_all", "raw": raw}

        if product:
            return {
                "kind": "interaction",
                "action": "close_product",
                "product": product,
                "raw": raw,
            }

        if re.search(r"\b(position|positions|order|orders|trade|trades)\b", text_lower):
            return {"kind": "interaction", "action": "close_menu", "raw": raw}

    # Home/navigation intents (only for short command-like text to avoid hijacking Q&A).
    if is_short_command and not _looks_like_question(text_lower):
        if re.search(r"\b(portfolio|portofolio|pnl|profit)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "portfolio:view", "raw": raw}
        if re.search(r"\b(strategy|strategies)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "nav:strategy_hub", "raw": raw}
        if re.search(r"\b(settings?|config)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "settings:view", "raw": raw}
        if re.search(r"\b(alert|alerts)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "alert:menu", "raw": raw}
        if re.search(r"\b(wallet|balance|funds?)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "wallet:view", "raw": raw}
        if re.search(r"\b(position|positions|portfolio)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "pos:view", "raw": raw}
        if re.search(r"\b(points?|rewards?|radar)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "points:view", "raw": raw}
        if re.search(r"\b(mode|network|testnet|mainnet)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "nav:mode", "raw": raw}
        if re.search(r"\b(trade|long|short|buy|sell)\b", text_lower):
            return {"kind": "interaction", "action": "open_view", "target": "nav:trade", "raw": raw}

    return None


def _looks_like_bracket_command(text_lower: str) -> bool:
    """NL TP/SL: avoid hijacking generic questions like \"what is tp?\"."""
    if re.search(r"\b(?:set|place|put|add|create)\b", text_lower):
        return True
    if re.search(r"\b(?:for|on)\s+(?:my|the|an)\b", text_lower):
        return True
    if re.search(r"\border\b", text_lower):
        return True
    if re.match(r"^\s*(?:tp|sl|take\s*profit|stop\s*loss)\s+\d", text_lower):
        return True
    if re.match(r"^\s*\w+\s+(?:tp|sl)\s+\d", text_lower):
        return True
    if re.search(r"\b(?:tp|take\s*-?profit|sl|stop\s*-?loss)\b", text_lower) and re.search(
        r"(?:at|@)\s*\d", text_lower
    ):
        return True
    return False


def _extract_tp_sl_prices(text_lower: str) -> tuple[Optional[float], Optional[float]]:
    tp = None
    sl = None
    if re.search(r"\b(?:tp|take\s*-?profit)\b", text_lower):
        m = re.search(r"\b(?:tp|take\s*-?profit)\b.*?(?:at|@)\s*(\d+(?:\.\d+)?)\b", text_lower)
        if m:
            tp = float(m.group(1))
        else:
            m2 = re.search(
                r"\b(?:tp|take\s*-?profit)\b\D{0,40}?(\d+(?:\.\d+)?)\b",
                text_lower,
            )
            if m2:
                tp = float(m2.group(1))
    if re.search(r"\b(?:sl|stop\s*-?loss)\b", text_lower):
        m = re.search(r"\b(?:sl|stop\s*-?loss)\b.*?(?:at|@)\s*(\d+(?:\.\d+)?)\b", text_lower)
        if m:
            sl = float(m.group(1))
        else:
            m2 = re.search(
                r"\b(?:sl|stop\s*-?loss)\b\D{0,40}?(\d+(?:\.\d+)?)\b",
                text_lower,
            )
            if m2:
                sl = float(m2.group(1))
    return tp, sl


def _parse_close_all_nl(text_lower: str) -> bool:
    if re.search(r"\b(close|exit|flatten|square|liquidate)\s+(all|everything)\b", text_lower):
        return True
    if re.search(r"\b(close|exit)\s+all\s+(positions|open\s+positions|my\s+positions)\b", text_lower):
        return True
    if re.search(r"\bmarket\s+close\s+(all|everything)\b", text_lower):
        return True
    if re.search(r"\b(close|exit)\s+everything\b", text_lower):
        return True
    if re.search(r"\b(all|everything)\s+(positions|open\s+positions)\b", text_lower) and re.search(
        r"\b(close|exit|flatten)\b", text_lower
    ):
        return True
    return False


def _close_size(text_lower: str, product: str, price_span=None) -> tuple[Optional[float], bool]:
    """``(size in coins, unclear)`` for a typed close.

    No amount means the whole position. An amount that cannot be read as coins
    ("half", "50%", "$100", "in 10 minutes") is unclear, and unclear must never
    turn into the whole position."""
    if re.search(r"\b(?:half|quarter|third|part|partial|partially|some)\b", text_lower):
        return None, True
    size = None
    for m in re.finditer(r"\b\d+(?:\.\d+)?\b", text_lower):
        if price_span and m.span(0) == price_span:
            continue
        if _is_percent(text_lower, m.end()):
            if float(m.group(0)) == 100:
                continue
            return None, True
        if _is_dollars(text_lower, m.span(0)) or size is not None:
            return None, True
        if not (
            re.search(r"\b(?:close|exit|reduce|flatten|market\s+close)\s+$", text_lower[: m.start()])
            and re.match(rf"\s+{re.escape(product.lower())}\b", text_lower[m.end():])
        ):
            return None, True
        size = float(m.group(0))
    return size, False


def _unclear_close(product: str) -> dict:
    return {"kind": "position", "action": "close_unclear", "product": product}


def _parse_limit_close_nl(text_lower: str, network: str, client) -> Optional[dict]:
    has_close = bool(
        re.search(r"\b(close|exit|flatten|reduce)\b", text_lower)
        or re.search(r"\blimit\s+close\b", text_lower)
    )
    if not has_close:
        return None
    product = _extract_product(text_lower, network=network, client=client)
    if not product:
        return None
    m = re.search(r"(?:\bat|@)\s*(\d+(?:\.\d+)?)\b", text_lower) or re.search(
        rf"\b{re.escape(product.lower())}\s+(\d+(?:\.\d+)?)\b", text_lower
    )
    if not m or _is_percent(text_lower, m.end(1)):
        return None
    price = float(m.group(1))
    if price <= 0:
        return None
    size, unclear = _close_size(text_lower, product, m.span(1))
    if unclear:
        return _unclear_close(product)
    return {
        "kind": "position",
        "action": "limit_close",
        "product": product,
        "limit_price": price,
        "size": size,
    }


def _is_half(text_lower: str) -> bool:
    """"close half of my ETH", "close 50% ETH", and nothing else that could be an amount."""
    rest = re.sub(r"\bhalf\b|\b50(?:\.0+)?\s*(?:%|percent\b)", "", text_lower, count=1)
    return rest != text_lower and not re.search(
        r"\d|%|\b(?:half|quarter|third|part|partial|partially|some|and|but|except)\b", rest)


def _parse_market_close_nl(text_lower: str, network: str, client) -> Optional[dict]:
    has_close = bool(
        re.search(r"\b(close|exit|flatten|square|reduce|liquidate)\b", text_lower)
        or re.search(r"\bmarket\s+close\b", text_lower)
    )
    if not has_close:
        return None
    product = _extract_product(text_lower, network=network, client=client)
    if not product:
        return None
    size, unclear = _close_size(text_lower, product)
    if unclear:
        return {**_unclear_close(product), "half": _is_half(text_lower)}
    return {
        "kind": "position",
        "action": "close_market",
        "product": product,
        "size": size,
    }


def parse_position_management_intent(text: str, network: str = "mainnet", client=None) -> Optional[dict]:
    """
    Natural-language position management: TP/SL, market close, limit close, close all.
    Does not run when parse_trade_intent is a complete open-order intent.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    text_lower = raw.lower()

    # Do not hijack Q&A ("how do I close all positions?", "did ETH close green
    # today") — with or without a question mark.
    raw = command_text(raw) or ""
    if not raw:
        return None
    text = raw
    text_lower = normalize_numbers(raw.lower())

    trade = parse_trade_intent(text, network=network, client=client)
    if trade and (not trade.get("missing") or trade.get("size_usd") is not None):
        return None

    # TP / SL on open position
    has_tp = bool(re.search(r"\b(?:tp|take\s*-?profit)\b", text_lower))
    has_sl = bool(re.search(r"\b(?:sl|stop\s*-?loss)\b", text_lower))
    if (has_tp or has_sl) and _looks_like_bracket_command(text_lower):
        # A percent is not a price: ask for the price, never set a stop at 20.
        percent = bool(re.search(r"\d\s*(?:%|percent\b|pct\b)", text_lower))
        tp, sl = (None, None) if percent else _extract_tp_sl_prices(text_lower)
        if tp is None and sl is None and not percent:
            return None
        # No market named: the handler asks. It used to be read as BTC.
        product = _extract_product(text_lower, network=network, client=client)
        return {
            "kind": "position",
            "action": "set_tp_sl",
            "product": product,
            "tp_price": tp,
            "sl_price": sl,
            "raw": raw,
        }

    # "close all my ETH" names one market: it is that position, not every position.
    if _parse_close_all_nl(text_lower) and not _extract_product(
        text_lower, network=network, client=client
    ):
        return {"kind": "position", "action": "close_all", "raw": raw}

    lim = _parse_limit_close_nl(text_lower, network, client)
    if lim:
        lim["raw"] = raw
        return lim

    mc = _parse_market_close_nl(text_lower, network, client)
    if mc:
        mc["raw"] = raw
        return mc

    return None
