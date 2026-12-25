"""TYPED-NUMBERS: what the user typed is what the bot prepares.

"set sl on ETH at $3,410" used to set the stop at 3, "$100" of ETH became 100 ETH
in the fallback parser, and "close half my BTC" offered to close all of it.
"""
import pytest

from src.nadobro.handlers.intent_parser import (
    normalize_numbers,
    parse_position_management_intent as manage,
    parse_trade_intent as trade,
)


@pytest.mark.parametrize("typed, read", [
    ("3,410", "3410"), ("1,234,567.5", "1234567.5"), ("0,5", "0.5"), ("0,125", "0.125"),
    ("12,75", "12.75"), ("3.900,50", "3900.50"), ("1.2", "1.2"), ("5K", "5000"), ("3.4k", "3400"), ("100k", "100000"),
    ("at $4,200", "at 4200"),
    ("sl $80", "sl 80"), ("$100 of eth", "$100 of eth"), ("tp 4200, sl 3900", "tp 4200, sl 3900"),
    ("kpepe", "kpepe"),
])
def test_normalize_numbers(typed, read):
    assert normalize_numbers(typed) == read


@pytest.mark.parametrize("text, usd", [
    ("long ETH $100 10x", 100), ("buy $100 of ETH", 100), ("long $1,000 ETH 10x", 1000),
    ("long BTC 100 usdt 5x", 100), ("buy 50 dollars of ETH", 50), ("short ETH $ 250", 250),
])
def test_dollars_are_never_coins(text, usd):
    got = trade(text)
    assert got["size"] is None and got["size_usd"] == usd
    assert got["missing"] == [], "the ticket works out the coins"
    assert manage(text) is None  # and it never turns into a stop on an open position


def test_dollar_trade_with_a_stop_is_not_a_change_to_an_open_position():
    assert manage("long ETH $100 10x sl at 3900") is None


@pytest.mark.parametrize("text, want", [
    ("long 2 SOL at $83", dict(order_type="limit", size=2.0, limit_price=83.0, sl=None)),
    ("long 2 SOL 5x sl $80", dict(order_type="market", size=2.0, sl=80.0, leverage=5)),
    ("long 2 SOL sl at $80", dict(order_type="market", size=2.0, sl=80.0, limit_price=None)),
    ("long 0,5 ETH 5x", dict(size=0.5, leverage=5)),
    ("sell 0.2 ETH limit 3,200", dict(order_type="limit", size=0.2, limit_price=3200.0)),
    ("buy 0.01 BTC 5x market", dict(order_type="market", size=0.01, leverage=5)),
])
def test_trades_read_as_typed(text, want):
    got = trade(text)
    assert got["missing"] == []
    assert {k: got[k] for k in want} == want


def test_a_percent_stop_is_asked_for_as_a_price():
    got = trade("long 1 ETH tp 5%")
    assert got["tp"] is None and got["missing"] == ["tp (as a price)"]


def test_closing_never_opens():
    assert trade("close my long 2 ETH") is None


@pytest.mark.parametrize("text", [
    "close half my BTC", "close 50% of BTC", "close $100 of BTC", "close 0.5 of my BTC",
    "close BTC in 10 minutes", "close half my BTC at 70000", "close my long 2 BTC",
])
def test_an_unclear_amount_never_closes_everything(text):
    got = manage(text)
    assert got["action"] == "close_unclear" and got["product"] == "BTC"


@pytest.mark.parametrize("text, half", [
    ("close half my BTC", True), ("close 50% of BTC", True), ("close half of my BTC position", True),
    ("close half my BTC at 70000", False), ("close half my 5x BTC", False), ("close a third of BTC", False),
    ("close 25% of BTC", False), ("close BTC in 50 minutes", False), ("close 50% of half my BTC", False),
])
def test_only_a_plain_half_is_offered_as_a_half(text, half):
    got = manage(text)
    assert got["action"] == "close_unclear" and bool(got.get("half")) is half


@pytest.mark.parametrize("text, action, size, price", [
    ("close ETH", "close_market", None, None),
    ("close my ETH position", "close_market", None, None),
    ("close 100% of ETH", "close_market", None, None),
    ("close my 5x ETH long", "close_market", None, None),
    ("close 0,5 ETH", "close_market", 0.5, None),
    ("close ETH at $4,200", "limit_close", None, 4200.0),
    ("close 0.5 ETH at 4,200", "limit_close", 0.5, 4200.0),
    ("close ETH @ $4.2k", "limit_close", None, 4200.0),
])
def test_closes_read_as_typed(text, action, size, price):
    got = manage(text)
    assert (got["action"], got["size"], got.get("limit_price")) == (action, size, price)


@pytest.mark.parametrize("text, tp, sl", [
    ("set sl on ETH at $3,410", None, 3410.0),
    ("set sl on ETH at 3.4k", None, 3400.0),
    ("set tp on ETH at $4,200 and sl at $3,410", 4200.0, 3410.0),
])
def test_stop_prices_read_as_typed(text, tp, sl):
    got = manage(text)
    assert (got["product"], got["tp_price"], got["sl_price"]) == ("ETH", tp, sl)


def test_a_percent_is_not_a_stop_price():
    got = manage("set sl on ETH at 20%")
    assert got["tp_price"] is None and got["sl_price"] is None


def test_a_stop_without_a_market_is_not_guessed():
    assert manage("set sl at 3410")["product"] is None


@pytest.mark.parametrize("text, base, quote, extra", [
    ("long ETH 0,5 5x", 0.5, None, {"leverage": 5}),
    ("long 12,75 SOL", 12.75, None, {}),
    ("twap buy 1,5 ETH over 2 hours", 1.5, None, {}),
    ("buy $0,50 of ETH", None, 0.5, {}),
    ("long ETH $1,000 5x", None, 1000.0, {}),
    ("long ETH $1.5k 5x", None, 1500.0, {}),
    ("long ETH $100 at 3.900,50", None, 100.0, {"limit_price": 3900.5}),
])
def test_the_main_trade_parser_reads_the_same_numbers(text, base, quote, extra):
    from src.nadobro.trading.desk_parser import parse_desk_intent

    markets = {"ETH", "BTC", "SOL"}
    plan = parse_desk_intent(text, perp_symbols=markets, spot_symbols=markets, allow_llm=False).plan
    assert (plan.size_base, plan.size_quote) == (base, quote)
    assert {k: getattr(plan, k) for k in extra} == extra


def _reply_to(monkeypatch, text):
    """What the chat answers, with every venue call failing the test."""
    import asyncio
    from types import SimpleNamespace

    from src.nadobro.handlers import intent_handlers as ih

    sent = []

    async def reply(_message, body, reply_markup=None):
        sent.append(body)

    async def inline(fn, *a, **k):
        return fn(*a, **k)

    def never(*a, **k):
        raise AssertionError("a position was changed")

    async def inline_false(_tap):
        return False

    monkeypatch.setattr(ih, "_reply_md_safe", reply)
    monkeypatch.setattr(ih, "run_blocking", inline)
    monkeypatch.setattr(ih, "run_blocking_sdk", inline)
    monkeypatch.setattr(ih, "get_user", lambda _i: SimpleNamespace(network_mode=SimpleNamespace(value="testnet")))
    monkeypatch.setattr(ih, "get_user_readonly_client", lambda *_a, **_k: None)
    monkeypatch.setattr(ih.start, "not_connected", inline_false)
    monkeypatch.setattr(ih, "get_resume_step", lambda _i: "complete")
    monkeypatch.setattr(ih, "ensure_active_wallet_ready", lambda _i: (True, ""))
    monkeypatch.setattr(ih, "is_trading_paused", lambda: False)
    for name in ("apply_tp_sl_to_open_position", "close_position", "limit_close_position"):
        monkeypatch.setattr(ih, name, never)
    ctx = SimpleNamespace(user_data={})
    done = asyncio.run(ih.handle_position_management_intent(SimpleNamespace(message=None), ctx, 1, text))
    assert done and ctx.user_data == {}
    return sent


@pytest.mark.parametrize("text, says", [
    ("close a third of my BTC", "how much to close"),
    ("set sl at 3410", "Which market"),
    ("set sl on ETH at 20%", "TP and/or SL price"),
])
def test_the_chat_asks_and_changes_nothing(monkeypatch, text, says):
    assert says in _reply_to(monkeypatch, text)[0]


@pytest.mark.parametrize("text", ["close all my ETH", "close all ETH", "close all ETH positions"])
def test_close_all_of_one_market_is_that_market_only(text):
    from src.nadobro.handlers.intent_parser import parse_interaction_intent

    got = manage(text)
    assert (got["action"], got["product"], got["size"]) == ("close_market", "ETH", None)
    assert parse_interaction_intent(text)["action"] == "close_product"


@pytest.mark.parametrize("text", ["close all", "close all positions", "close everything", "exit all my positions"])
def test_close_all_without_a_market_is_everything(text):
    assert manage(text)["action"] == "close_all"
