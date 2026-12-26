"""A chat answer on Telegram: the answer itself, whole, and what the chat knows of the trader."""
from __future__ import annotations

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import chat_context
from src.nadobro.handlers.account import Account, Facts
from src.nadobro.handlers.formatters import chat_draft_text, chat_reply_parts
from src.nadobro.screens.daily import RUNNING, CopyRun, Position, Run


def test_an_answer_is_sent_without_a_title():
    assert chat_reply_parts("It hit your stop loss.") == ["It hit your stop loss\\."]


def test_the_prompt_tags_of_a_quote_are_not_shown():
    assert chat_reply_parts("[MARKET STAT]\nBTC-PERP on Nado\n**$1**") == ["BTC\\-PERP on Nado\n*$1*"]
    assert chat_draft_text("[MARKET STATS]\n**$1** `long BTC`") == "$1 long BTC"


def test_a_stray_star_cannot_break_the_message():
    assert chat_reply_parts("5*3 is 15\n* one\n*two*") == ["5\\*3 is 15\n\\- one\n\\*two\\*"]


def test_a_long_answer_goes_out_whole_in_several_messages():
    paragraph = "A sentence of the answer. " * 40
    parts = chat_reply_parts("\n\n".join([paragraph] * 12))
    assert len(parts) > 1 and all(len(part) <= 4096 for part in parts)
    assert sum(part.count("A sentence of the answer") for part in parts) == 480


def test_one_endless_line_is_still_cut():
    parts = chat_reply_parts("x" * 9000)
    assert [len(p) for p in parts] == [3000, 3000, 3000]


def _account(**parts) -> Account:
    return Account(facts=Facts(7, parts.pop("network", "mainnet"), connected=True), **parts)


def test_the_chat_is_told_what_the_trader_has():
    account = _account(
        balance=1234.5, account_at=1000.0,
        positions=(Position("ETH", long=False, result=-3.2, has_stop=False),), sizes={"ETH": -0.5},
        bot=Run("Market Maker", "BTC", "Grid", state=RUNNING, result=4.2, stop_loss=-10.0,
                take_profit=100.0, size=0.002, value=130.0, orders=14, volume=5200.0, fees=1.1,
                seconds=7800.0),
        copies=(CopyRun("0xabc", result=3.0, stop_loss=0),),
    )
    alerts = [{"product": "BTC-PERP", "condition": "above", "target": 95000.0}]
    assert chat_context.describe(account, alerts, now=1012.0).split("\n") == [
        "Network: real money",
        "Balance and positions were read 12s ago.",
        "Account value: $1,234.50",
        "Position: ETH short 0.5, unrealized before fees -$3.20, NO stop loss",
        "Bot: Market Maker BTC Grid; state: running; in this state for 2h 10m; "
        "result after fees: +$4.20; stops at a loss of $10.00; takes profit at +$100.00; "
        "holds 0.002 long ($130.00); 14 open orders; volume $5,200.00; fees paid $1.10",
        "Copying trader 0xabc: result +$3.00, no stop loss",
        "Price alerts: BTC-PERP above 95000.0",
    ]


def test_what_was_not_read_is_unknown_never_zero():
    text = chat_context.describe(_account(network="testnet"), None, now=5.0)
    assert text.split("\n") == [
        "Network: Testnet (practice money)",
        "Account value: not known right now",
        "Their own positions: not known right now",
        "Bot: none running",
        "Price alerts: not known right now",
    ]
