"""Trading by hand: the short screens word for word, and every state that could mislead."""
from __future__ import annotations

import html
import re
from dataclasses import replace

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit, trade
from src.nadobro.screens.trade import ALL, HALF, OFF, Exit, Order
from src.nadobro.screens.words import WORDS
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
ID = "0a1b2c3d"
AT_1419, AT_1420, AT_1432 = 1798121940, 1798122000, 1798122720

STOP = Exit(3920, -20.85, 20)
ON = {"network": "mainnet", "coin": "ETH", "long": True}
DRAFT = Order(**ON, size=0.075, position=300, price=4000, margin=100, leverage=3, stop=Exit(3733, -20.26, 20))
LONG = Order(**ON, size=0.25, position=1000, price=4000, margin=100, leverage=10, stop=STOP, worst=4040, fee=0.43,
             nadobro_fee=0.10)
SHORT = replace(LONG, long=False, worst=3960, stop=Exit(4080, -20.86, 20))
LIMIT = replace(LONG, size=0.2564, at=3900, worst=None, stop=OFF)
SPOT = Order(**ON, size=0.025, position=100, price=4000, worst=4040, fee=0.04, nadobro_fee=0.01, spot=True)

POSITION = dict(**ON, size=0.25, entry=4000, price=4040, result=10, keep=9.14, stop=STOP, take_profit=OFF)
SL_PAGE = dict(**ON, price=4040, level=STOP, margin=100, choices=(10, 20), entry=4000)
TP_PAGE = dict(**ON, price=4040, level=Exit(4200, 49.11, 50), margin=100, choices=(20, 50))
CLOSE = dict(**ON, size=0.25, value=1010, result=9.14, stop=STOP)
CLOSE_HALF = dict(**ON, size=0.125, left=0.125, value=505, result=4.57, stop=STOP)
FILL = dict(**ON, size=0.25, price=4000, position=1000)
UNKNOWN = dict(**ON, size=0.25, ref=ID)


# The short screens, in the notation of tests/screens/design.py: (text, button rows).
EXPECTED = {
    "ticket": (
        "**ETH $4,000.00**\n\nPosition  $300\nStop loss  $3,733, about −$20.26\nFree  $1,217.92",
        ["✓ Long|Short", "Market: ETH|Price: now", "Margin: $100|Leverage: 3x", "Stop loss: 20%|Take profit: Off",
         "Review {blue}", "Home"]),
    "confirm": (
        "**Buy 0.25 ETH?**\n\nLong at 10x, $100 margin\nPrice  about $4,000, at most $4,040\n"
        "Stop loss  $3,920, about −$20.85\nFee  about $0.43",
        ["Open ETH long {green}", "Change|Cancel"]),
    "n_open": (
        "**Bought 0.25 ETH at $4,000.00**\nStop loss  $3,920, about −$20.85",
        ["View position {blue}", "Home"]),
    "n_fill": (
        "**Bought 0.25 ETH at $4,000.00**\nETH long  $1,000, no stop loss",
        ["Set a stop loss {blue}", "View position"]),
    "position": (
        "**ETH long, +$10.00**\nClosing now keeps about +$9.14 after fees\n\n"
        "Now  $4,040.00\nBought  0.25 ETH at $4,000.00\nStop loss  $3,920, about −$20.85",
        ["Stop loss|Take profit", "Close half {red}|Close all {red}", "Refresh|Portfolio|Home"]),
    "sl": (
        "**ETH long stop loss**\n\nNow  $4,040.00\nStop loss  $3,920, about −$20.85\n\n"
        "Tap one, or type a price like 3900 or a percent like 15%.",
        ["10%|✓ 20%", "At entry price|No stop loss", "Save $3,920 {blue}", "Back"]),
    "close": (
        "**Close your ETH long?**\n\nCloses  0.25 ETH, about $1,010.00\nYou end at  about +$9.14 after fees\n"
        "Also cancels  its stop loss and all ETH orders",
        ["Close now {red}", "Keep it"]),
    "order_unknown": (
        "**Your ETH order may have opened**\n🔴 Check before sending it again.\n\n"
        "Asked for  0.25 ETH long\nStop loss  not set yet",
        ["Check again {blue}", "Portfolio|Open Nado"]),
    "price_moved": (
        "**ETH moved, so nothing was bought**\n\nYour limit  $4,040.00\nETH now  $4,065.00",
        ["Review at the new price {blue}", "Cancel"]),
    "shared": (
        "**Market Maker is trading BTC**\nYour trade would change what the bot holds, so it was not sent.",
        ["Choose another market {blue}", "Open bot|Back"]),
}


def actions(screen) -> dict[str, str]:
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row if b.callback_data}


def is_green(screen) -> bool:
    return any("{green}" in row for row in buttons_of(screen))


# ── the short design ────────────────────────────────────────────

@pytest.mark.parametrize("sid, screen", [
    ("ticket", lambda: trade.ticket(DRAFT, ticket_id=ID, free=1217.92, updated_at=AT_1419)),
    ("confirm", lambda: trade.review(LONG, ticket_id=ID, updated_at=AT_1420)),
    ("n_open", lambda: trade.filled(**FILL, stop=STOP)),
    ("n_fill", lambda: trade.filled(**FILL, stop=OFF)),
    ("position", lambda: trade.position(**POSITION, updated_at=AT_1432)),
    ("sl", lambda: trade.stop_loss(**SL_PAGE)),
    ("close", lambda: trade.close_all(**CLOSE, updated_at=AT_1432)),
    ("order_unknown", lambda: trade.order_unknown(**UNKNOWN)),
    ("price_moved", lambda: trade.price_moved(replace(LONG, price=4065), ticket_id=ID)),
    ("shared", lambda: trade.shared(network="mainnet", coin="BTC", bot="Market Maker", ticket_id=ID)),
])
def test_the_short_screen_word_for_word(sid, screen):
    built = screen()
    assert text_of(built) == EXPECTED[sid][0]
    assert buttons_of(built) == EXPECTED[sid][1]


# ── ticket ──────────────────────────────────────────────────────

def test_a_short_ticket_marks_short_and_puts_its_stop_above():
    s = trade.ticket(replace(DRAFT, long=False, stop=Exit(4267, -20.28, 20)), ticket_id=ID, free=1217.92)
    assert buttons_of(s)[0] == "Long|✓ Short"
    assert "\nStop loss  $4,267, about −$20.28\n" in text_of(s)


def test_a_ticket_at_a_chosen_price_offers_no_exits():
    s = trade.ticket(replace(DRAFT, at=3900.5), ticket_id=ID, free=1217.92)
    assert "\nBuys at  $3,900.50 or lower\nStop loss  set it after the order fills\n" in text_of(s)
    assert "Take profit" not in s.plain
    assert buttons_of(s)[1:4] == ["Market: ETH|Price: $3,900.50", "Margin: $100|Leverage: 3x", "Review {blue}"]


def test_a_ticket_shows_the_exits_it_will_send():
    s = trade.ticket(replace(DRAFT, stop=OFF, take_profit=Exit(4400.5, 29.8)), ticket_id=ID, free=0)
    assert text_of(s).endswith("\nNo stop loss\nTake profit  $4,400.50, about +$29.80\nFree  $0.00")
    # Too wide for one row, so the value is not cut off.
    assert buttons_of(s)[3:5] == ["Stop loss: Off", "Take profit: $4,400.50"]


def test_a_spot_ticket_has_no_leverage_no_short_and_no_stop():
    buy = trade.ticket(SPOT, ticket_id=ID, free=1217.92)
    assert text_of(buy) == """**ETH $4,000.00**

You pay  about $100 for 0.025 ETH
Free  $1,217.92"""
    assert "everage" not in buy.plain and "Stop loss" not in buy.plain
    assert buttons_of(buy) == ["✓ Buy|Sell", "Market: ETH spot|Price: now", "Amount: $100", "Review {blue}", "Home"]
    sell = trade.ticket(replace(SPOT, long=False), ticket_id=ID, free=1217.92, held=0.5)
    assert text_of(sell).endswith("\nYou get  about $100 for 0.025 ETH\nYou have  0.5 ETH")
    assert buttons_of(sell)[0] == "Buy|✓ Sell"


# ── review ──────────────────────────────────────────────────────

def test_a_short_review_sells_and_names_its_lowest_price():
    s = trade.review(SHORT, ticket_id=ID, updated_at=AT_1420)
    assert text_of(s) == """**Sell 0.25 ETH?**

Short at 10x, $100 margin
Price  about $4,000, at least $3,960
Stop loss  $4,080, about −$20.86
Fee  about $0.43"""
    assert buttons_of(s) == ["Open ETH short {green}", "Change|Cancel"]


def test_a_testnet_review_says_testnet_under_its_first_line():
    s = trade.review(replace(LONG, network="testnet", nadobro_fee=0), ticket_id=ID)
    assert text_of(s).startswith("**Buy 0.25 ETH?**\nTestnet\n\nLong at 10x, $100 margin\n")
    assert "Testnet" not in trade.review(LONG, ticket_id=ID).plain
    assert actions(s)["Open ETH long"].startswith("x:tr:go:t:")


@pytest.mark.parametrize("isolated, warning", [
    (False, "\nNo stop loss. It can lose more than its $100 margin.\n"),
    (True, "\nNo stop loss. It can lose its whole $100 margin.\n"),
])
def test_a_review_without_a_stop_says_what_can_be_lost(isolated, warning):
    s = trade.review(replace(LONG, stop=OFF), ticket_id=ID, isolated=isolated)
    assert warning in text_of(s) and "Stop loss  " not in text_of(s) and is_green(s)


def test_a_review_shows_a_take_profit_only_when_there_is_one():
    assert "Take profit" not in trade.review(LONG, ticket_id=ID).plain
    s = trade.review(replace(LONG, take_profit=Exit(4200, 49.11)), ticket_id=ID)
    assert "\nTake profit  $4,200, about +$49.11\n" in text_of(s)


def test_an_order_at_a_chosen_price():
    s = trade.review(LIMIT, ticket_id=ID, expires_in=7 * 86400, updated_at=AT_1420)
    assert text_of(s) == """**Buy 0.2564 ETH?**

Long at 10x, $100 margin
Buys at  $3,900 or lower
ETH now  $4,000
Stop loss  set it after the order fills
Fee  about $0.43

If it does not fill, Nado cancels it after 7d."""
    assert buttons_of(s) == ["Place order {green}", "Change|Cancel"]


@pytest.mark.parametrize("long, at, at_once", [(True, 3900, False), (True, 4100, True), (False, 4100, False), (False, 3900, True)])
def test_a_price_the_market_has_reached_is_said_to_fill_at_once(long, at, at_once):
    text = trade.review(replace(LIMIT, long=long, at=at), ticket_id=ID).plain
    assert ("can fill at once" in text) is at_once
    assert ("or lower" in text) is long and ("or higher" in text) is not long


@pytest.mark.parametrize("held, says", [(0.5, "Adds to your 0.5 ETH long."), (-0.5, "This closes your 0.5 ETH short first.")])
def test_a_review_says_when_the_market_already_has_a_position(held, says):
    assert trade.review(replace(LONG, size=0.75), ticket_id=ID, held=held).plain.endswith("\n\n" + says)
    assert "0.5 ETH" not in trade.review(LONG, ticket_id=ID, held=0).plain


@pytest.mark.parametrize("missing", ["size", "position", "price", "margin", "leverage", "worst", "fee", "nadobro_fee"])
def test_nothing_unknown_can_be_confirmed(missing):
    s = trade.review(replace(LONG, **{missing: None}), ticket_id=ID)
    assert "loading" in s.plain or missing == "size"
    assert buttons_of(s) == ["Refresh {blue}", "Change|Cancel"]


@pytest.mark.parametrize("exits", [{"stop": None}, {"stop": Exit(3920)}, {"take_profit": None}, {"take_profit": Exit(4200)}])
def test_an_unknown_exit_result_cannot_be_confirmed(exits):
    s = trade.review(replace(LONG, **exits), ticket_id=ID)
    assert "loading" in s.plain and not is_green(s)


def test_an_unknown_figure_is_never_a_zero():
    empty = replace(LONG, size=None, position=None, price=None, margin=None, leverage=None, worst=None, fee=None,
                    nadobro_fee=None, stop=None, take_profit=None)
    for s in (trade.review(empty, ticket_id=ID), trade.ticket(empty, ticket_id=ID, free=None)):
        assert "$0" not in s.plain and "None" not in s.plain and "about loading" not in s.plain


def test_a_spot_review():
    buy = trade.review(SPOT, ticket_id=ID)
    assert text_of(buy) == """**Buy 0.025 ETH?**

Spot, you pay about $100
Price  about $4,000, at most $4,040
Fee  about $0.04"""
    assert buttons_of(buy) == ["Buy ETH {green}", "Change|Cancel"]
    sell = trade.review(replace(SPOT, long=False, worst=3960), ticket_id=ID)
    assert "**Sell 0.025 ETH?**" in text_of(sell) and "\nSpot, you get about $100\nPrice  about $4,000, at least $3,960\n" in text_of(sell)
    assert "short" not in sell.plain and buttons_of(sell)[0] == "Sell ETH {green}"


# ── refusals ────────────────────────────────────────────────────

def test_not_enough_free_offers_what_fits():
    s = trade.not_enough(LONG, ticket_id=ID, need=101.2, free=60, fits=55, fits_position=550)
    assert text_of(s) == """**Not enough free for this trade**
Nothing was sent.

Needs  $101.20, fees included
Free  $60.00"""
    assert buttons_of(s) == ["Trade with $55 margin {blue}", "Open Nado|Back"]
    assert actions(s)["Trade with $55 margin"] == f"x:tr:set:{ID}:margin:55"


def test_not_enough_free_for_anything_offers_no_amount():
    s = trade.not_enough(LONG, ticket_id=ID, need=101.2, free=0)
    assert s.plain.endswith("Free  $0.00\n\nAdd USDT0 to your Nado account.") and buttons_of(s) == ["Open Nado {blue}|Back"]


def test_not_enough_on_spot():
    s = trade.not_enough(SPOT, ticket_id=ID, need=100.04, free=60, fits=59)
    assert "Needs  $100.04, fees included\nFree  $60.00" in s.plain and "margin" not in s.plain
    assert buttons_of(s)[0] == "Trade with $59 {blue}"
    assert actions(s)["Trade with $59"] == f"x:tr:set:{ID}:amount:59"
    s = trade.not_enough_coins(replace(SPOT, long=False), ticket_id=ID, held=0.01, fits=40)
    assert text_of(s) == "**You have less ETH than that**\nNothing was sent.\n\nYour order  0.025 ETH\nYou have  0.01 ETH"
    assert buttons_of(s) == ["Trade with $40 {blue}", "Back"]


def test_too_small_names_the_smallest_order():
    small = replace(LONG, position=5, margin=1, leverage=5)
    s = trade.too_small(small, ticket_id=ID, smallest=10, fits=2, fits_position=10)
    assert text_of(s) == """**Too small for ETH**
Nothing was sent.

Your order  $5.00
Smallest order  $10.00"""
    assert buttons_of(s) == ["Trade with $2 margin {blue}", "Back"]
    s = trade.too_small(small, ticket_id=ID, smallest=None)
    assert text_of(s).endswith("\nSmallest order  loading") and buttons_of(s) == ["Margin: $1 {blue}", "Back"]
    assert buttons_of(trade.too_small(SPOT, ticket_id=ID, smallest=200))[0] == "Amount: $100 {blue}"


def test_the_price_moved_against_a_short():
    s = trade.price_moved(replace(SHORT, price=3930), ticket_id=ID)
    assert text_of(s) == """**ETH moved, so nothing was sold**

Your limit  $3,960.00
ETH now  $3,930.00"""


# ── after the tap ───────────────────────────────────────────────

@pytest.mark.parametrize("order, first", [
    (LONG, "**Buying 0.25 ETH**"), (SHORT, "**Selling 0.25 ETH**"), (LIMIT, "**Buying 0.2564 ETH**"),
    (replace(SPOT, long=False), "**Selling 0.025 ETH**"),
])
def test_opening(order, first):
    s = trade.opening(order)
    assert text_of(s) == first + "\n🟡 Sending your order to Nado" and buttons_of(s) == ["Home"]


def test_closing():
    s = trade.closing(network="testnet", coin="ETH", long=False, size=0.125)
    assert text_of(s) == "**Closing 0.125 ETH short**\nTestnet\n🟡 Sending your order to Nado"
    assert text_of(trade.closing(**ON, size=None)).startswith("**Closing ETH long**\n🟡")


def test_an_order_waiting_for_its_price():
    s = trade.order_placed(LIMIT, digest="0x" + "AB" * 32, expires_in=7 * 86400, updated_at=AT_1420)
    assert text_of(s) == """**Your order to buy 0.2564 ETH is placed**

Buys at  $3,900 or lower
ETH now  $4,000.00
Stop loss  set it after the order fills

If it does not fill, Nado cancels it after 7d."""
    assert buttons_of(s) == ["Cancel order|Portfolio", "Home"]


def test_the_cancel_button_is_the_one_the_orders_list_uses():
    digest = "0x" + "AB" * 32
    assert actions(trade.order_placed(LIMIT, digest=digest))["Cancel order"] == \
        "portfolio:cancel_order:d:" + "ab" * 8 + ":mainnet"
    assert "Cancel order" not in actions(trade.order_placed(LIMIT, digest=None))


def test_a_short_that_fills_was_sold():
    s = trade.filled(**{**FILL, "long": False}, stop=OFF)
    assert text_of(s) == "**Sold 0.25 ETH at $4,000.00**\nETH short  $1,000, no stop loss"
    assert buttons_of(s) == ["Set a stop loss {blue}", "View position"]


def test_a_partly_filled_order_says_what_happened_to_the_rest():
    part = {**FILL, "size": 0.1, "position": 400, "asked": 0.25}
    s = trade.filled(**part, stop=Exit(3920, -8.34))
    assert text_of(s) == """**Bought 0.1 ETH of 0.25 ETH at $4,000.00**
The other 0.15 ETH is cancelled.
Stop loss  $3,920, about −$8.34"""
    s = trade.filled(**{**part, "long": False}, stop=OFF, rest_at=4000)
    assert "**Sold 0.1 ETH of 0.25 ETH" in text_of(s) and "The other 0.15 ETH still waits at $4,000.00." in s.plain
    assert "other" not in trade.filled(**{**FILL, "asked": 0.25}, stop=OFF).plain


def test_a_stop_that_was_not_confirmed_is_not_called_set():
    s = trade.filled(**FILL, stop=None, take_profit=None)
    assert text_of(s) == """**Bought 0.25 ETH at $4,000.00**
🔴 ETH long  $1,000, stop loss not confirmed
Take profit not confirmed"""
    assert buttons_of(s) == ["Set a stop loss {blue}", "View position"]


def test_a_spot_fill_has_no_position_and_no_stop():
    s = trade.filled(network="mainnet", coin="ETH", long=True, size=0.025, price=4000, spot=True)
    assert text_of(s) == "**Bought 0.025 ETH at $4,000.00**"
    assert buttons_of(s) == ["Portfolio|Home"]
    s = trade.filled(network="mainnet", coin="ETH", long=False, size=0.025, price=4000, spot=True)
    assert s.plain == "Sold 0.025 ETH at $4,000.00"


def test_an_unconfirmed_order():
    s = trade.order_unknown(**{**UNKNOWN, "network": "testnet", "long": False}, stop_wanted=False)
    # Asked for without a stop loss: if it opened, it has none, and the screen says so.
    assert text_of(s) == ("**Your ETH order may have opened**\nTestnet\n🔴 Check before sending it again.\n\n"
                          "Asked for  0.25 ETH short\nNo stop loss")
    wanted = text_of(trade.order_unknown(**UNKNOWN))
    assert wanted.endswith("\nAsked for  0.25 ETH long\nStop loss  not set yet") and "No stop loss" not in wanted
    assert actions(s)["Check again"] == f"x:tr:check:t:{ID}"
    spot = trade.order_unknown(**UNKNOWN, spot=True)
    assert text_of(spot).endswith("🔴 Check before sending it again.\n\nAsked to buy  0.25 ETH")
    assert "Stop loss" not in spot.plain and "long" not in spot.plain


# ── one position ────────────────────────────────────────────────

def test_a_losing_short():
    s = trade.position(**{**POSITION, "network": "testnet", "long": False, "result": -10, "keep": -10.86,
                          "stop": Exit(4080, -20.86), "take_profit": Exit(3800, 49.15)}, liquidation=5200)
    assert text_of(s) == """**ETH short, −$10.00**
Testnet
Closing now loses about $10.86 after fees

Now  $4,040.00
Sold  0.25 ETH at $4,000.00
Stop loss  $4,080, about −$20.86
Take profit  $3,800, about +$49.15
Liquidation  $5,200.00"""


def test_a_small_profit_that_the_fees_eat_is_a_loss():
    s = trade.position(**{**POSITION, "result": 0.5, "keep": -0.36})
    assert "ETH long, +$0.50" in s.plain and "Closing now loses about $0.36 after fees" in s.plain and "keep" not in s.plain


def test_no_stop_and_an_unread_stop_are_not_the_same():
    off = trade.position(**{**POSITION, "stop": OFF})
    assert text_of(off).endswith("\nBought  0.25 ETH at $4,000.00\nNo stop loss")
    unread = trade.position(**{**POSITION, "stop": None, "take_profit": None})
    assert unread.plain.endswith("\nStop loss  not checked\nTake profit  not checked")
    assert "No stop loss" not in unread.plain and "not checked" not in off.plain


def test_a_position_that_could_not_be_read():
    s = trade.position(**{**POSITION, "size": None, "entry": None, "price": None, "result": None, "keep": None,
                          "stop": Exit(3920)})
    assert text_of(s) == """**ETH long, loading**
After fees  loading

Now  loading
Bought  loading
Stop loss  $3,920, result loading"""
    assert "$0" not in s.plain


# ── stop loss and take profit pages ─────────────────────────────

def test_the_stop_page_of_a_short():
    s = trade.stop_loss(**{**SL_PAGE, "long": False, "price": 3960, "level": Exit(4080, -20.86, 20)})
    assert text_of(s).startswith("**ETH short stop loss**\n\nNow  $3,960.00\nStop loss  $4,080, about −$20.86\n")
    assert "a price like 4100 or" in s.plain
    assert buttons_of(s) == ["10%|✓ 20%", "At entry price|No stop loss", "Save $4,080 {blue}", "Back"]
    assert actions(s)["Save $4,080"] == "x:tr:esave:m:ETH:S:sl:4080"


@pytest.mark.parametrize("long, price, offered", [(True, 4040, True), (True, 3990, False), (False, 3990, True),
                                                  (False, 4040, False), (True, 4000, False), (True, None, False)])
def test_the_entry_price_is_offered_only_in_profit(long, price, offered):
    s = trade.stop_loss(**{**SL_PAGE, "long": long, "price": price})
    assert any("At entry price" in label for label in actions(s)) is offered


def test_a_stop_that_keeps_a_profit_is_not_a_loss():
    s = trade.stop_loss(**{**SL_PAGE, "level": Exit(4020, 4.14)})
    assert "\nStop loss  $4,020, about +$4.14\n" in text_of(s)
    s = trade.stop_loss(**{**SL_PAGE, "level": Exit(4000, -0.86)})
    assert "\nStop loss  $4,000, about −$0.86\n" in text_of(s)
    assert "✓ At entry price|No stop loss" in buttons_of(s) and "10%|20%" in buttons_of(s)


def test_choosing_no_stop_loss_says_what_it_means():
    s = trade.stop_loss(**{**SL_PAGE, "level": OFF})
    assert "\nNo stop loss. It can lose more than its $100 margin.\n" in text_of(s)
    assert "its whole $100 margin" in trade.stop_loss(**{**SL_PAGE, "level": OFF}, isolated=True).plain
    assert buttons_of(s)[1:3] == ["At entry price|✓ No stop loss", "Save without stop loss {blue}"]
    assert actions(s)["Save without stop loss"] == "x:tr:esave:m:ETH:L:sl:off"


def test_nothing_chosen_means_nothing_to_save():
    s = trade.stop_loss(**{**SL_PAGE, "level": None})
    assert buttons_of(s) == ["10%|20%", "At entry price|No stop loss", "Back"]
    assert text_of(s) == "**ETH long stop loss**\n\nNow  $4,040.00\n\nTap one, or type a price like 3900 or a percent like 15%."


def test_an_unknown_margin_gives_dollars_and_no_percent():
    s = trade.stop_loss(**{**SL_PAGE, "margin": None, "choices": (10, 20, 50), "level": Exit(3920, -20.85, 20)})
    assert buttons_of(s)[0] == "−$10|✓ −$20|−$50" and "%" not in s.plain
    assert actions(s)["−$10"] == "x:tr:epick:m:ETH:sl:d10"


def test_the_take_profit_page():
    s = trade.take_profit(**TP_PAGE)
    assert text_of(s) == """**ETH long take profit**

Now  $4,040.00
Take profit  $4,200, about +$49.11

Tap one, or type a price like 4200 or a percent like 15%."""
    assert buttons_of(s) == ["20%|✓ 50%", "No take profit", "Save $4,200 {blue}", "Back"]
    near = trade.take_profit(**{**TP_PAGE, "level": Exit(4041, -0.61)})
    assert "\nTake profit  $4,041, about −$0.61\n" in text_of(near)
    off = trade.take_profit(**{**TP_PAGE, "level": OFF})
    assert "can lose" not in off.plain and "\nNo take profit\n" in off.plain


@pytest.mark.parametrize("page, long, says", [
    (trade.stop_loss, True, "A stop loss here must be below $4,040.00"),
    (trade.stop_loss, False, "A stop loss here must be above $4,040.00"),
    (trade.take_profit, True, "A take profit here must be above $4,040.00"),
    (trade.take_profit, False, "A take profit here must be below $4,040.00"),
])
def test_a_price_on_the_wrong_side_is_refused_with_the_right_side(page, long, says):
    s = page(**ON | {"long": long}, price=4040, level=None, margin=100, choices=(10,), wrong_side=True)
    assert says in s.plain


@pytest.mark.parametrize("price", [1.09, 1.03, 9.99, 95, 104, 4040, 100000, 0.00001234, 0.5])
@pytest.mark.parametrize("long", [True, False])
def test_the_example_price_is_one_that_would_be_taken(price, long):
    for page, below in ((trade.stop_loss, long), (trade.take_profit, not long)):
        s = page(**ON | {"long": long}, price=price, level=None, margin=100, choices=(10,))
        example = float(re.search(r"a price like (\S+) or", s.plain).group(1))
        assert example != price and (example < price) is below


def test_a_draft_keeps_its_exits_in_the_draft():
    s = trade.stop_loss(**{**SL_PAGE, "entry": None}, ticket_id=ID)
    assert actions(s) == {
        "10%": f"x:tr:pick:{ID}:sl:p10", "✓ 20%": f"x:tr:pick:{ID}:sl:p20", "No stop loss": f"x:tr:pick:{ID}:sl:off",
        "Save $3,920": f"x:tr:save:{ID}:sl:3920", "Back": f"x:tr:open:{ID}:ticket"}


# ── closing ─────────────────────────────────────────────────────

def test_closing_a_losing_short():
    s = trade.close_all(**{**CLOSE, "long": False, "result": -10.86, "stop": OFF})
    assert text_of(s) == """**Close your ETH short?**

Closes  0.25 ETH, about $1,010.00
You end at  about −$10.86 after fees
Also cancels  all ETH orders"""


@pytest.mark.parametrize("stop, profit, says", [
    (STOP, STOP, "its stop loss, its take profit and all ETH orders"), (None, OFF, "its stop loss and all ETH orders"),
    (OFF, STOP, "its take profit and all ETH orders"), (OFF, OFF, "Also cancels  all ETH orders"),
])
def test_a_close_names_what_it_cancels(stop, profit, says):
    assert says in trade.close_all(**{**CLOSE, "stop": stop}, take_profit=profit).plain


def test_closing_half_says_what_stays():
    s = trade.close_half(**CLOSE_HALF, take_profit=Exit(4200, 20), updated_at=AT_1432)
    assert text_of(s) == """**Close half of your ETH long?**

Closes  0.125 ETH, about $505.00
This half ends at  about +$4.57 after fees
Stays open  0.125 ETH long
Stop loss  $3,920 stays for the rest
Take profit  $4,200 stays for the rest"""
    assert buttons_of(s) == ["Close half now {red}", "Keep it"]
    assert text_of(trade.close_half(**{**CLOSE_HALF, "stop": OFF})).endswith("\nNo stop loss for the rest")
    assert text_of(trade.close_half(**{**CLOSE_HALF, "stop": None})).endswith("\nStop loss  not checked")


def test_a_close_is_possible_even_when_the_size_cannot_be_read():
    s = trade.close_all(**{**CLOSE, "size": None, "value": None, "result": None})
    assert "\nCloses  loading\nYou end at  loading\n" in text_of(s)
    assert actions(s)["Close now"] == "x:tr:shut:m:ETH:all:any"
    # Half of an unknown amount is not an amount.
    half = trade.close_half(**{**CLOSE_HALF, "size": None, "left": None, "value": None, "result": None})
    assert buttons_of(half) == ["Refresh {blue}", "Keep it"]


def test_half_of_a_small_position_can_only_be_closed_whole():
    s = trade.half_too_small(**ON, value=6, smallest=10)
    assert text_of(s) == "**Half of your ETH long is too small to close**\n\nHalf  $6.00\nSmallest order  $10.00"
    assert buttons_of(s) == ["Close all {red}", "Keep it"]
    assert actions(s)["Close all"] == "x:tr:close:m:ETH:all"  # opens the review, closes nothing


# ── stale buttons ───────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    {"network": "testnet"}, {"coin": "BTC"}, {"long": False}, {"size": 0.26}, {"leverage": 11}, {"worst": 4041},
    {"stop": OFF}, {"stop": Exit(3921, -20.85, 20)}, {"take_profit": Exit(4200)}, {"at": 3900}, {"spot": True},
])
def test_the_green_button_goes_stale_when_what_it_sends_changes(change):
    assert trade.order_code(replace(LONG, **change)) != trade.order_code(LONG)


def test_the_green_button_does_not_go_stale_by_the_market_moving_or_by_number_types():
    from decimal import Decimal

    same = replace(LONG, price=4001, fee=0.44, size=Decimal("0.250"), worst=Decimal("4040.00"), leverage=10.0)
    assert trade.order_code(same) == trade.order_code(LONG)
    assert actions(trade.review(LONG, ticket_id=ID))["Open ETH long"] == f"x:tr:go:m:{ID}:{trade.order_code(LONG)}"


def test_a_close_goes_stale_when_the_position_changes():
    code = trade.close_code("mainnet", "ETH", True, 0.25, ALL)
    assert actions(trade.close_all(**CLOSE))["Close now"] == f"x:tr:shut:m:ETH:all:{code}"
    others = {trade.close_code(*args) for args in (("testnet", "ETH", True, 0.25, ALL), ("mainnet", "BTC", True, 0.25, ALL),
              ("mainnet", "ETH", False, 0.25, ALL), ("mainnet", "ETH", True, 0.3, ALL), ("mainnet", "ETH", True, 0.25, HALF))}
    assert len(others) == 5 and code not in others


@pytest.mark.parametrize("network", [None, "", "devnet"])
def test_no_button_is_bound_to_a_guessed_network(network):
    for build in (lambda: trade.review(replace(LONG, network=network), ticket_id=ID),
                  lambda: trade.position(**{**POSITION, "network": network}),
                  lambda: trade.close_all(**{**CLOSE, "network": network})):
        with pytest.raises(ValueError):
            build()


# ── figures ─────────────────────────────────────────────────────

@pytest.mark.parametrize("value, shown, level", [
    (4000, "$4,000.00", "$4,000"), (3733.333333, "$3,733.33", "$3,733.33"), (2.1234, "$2.1234", "$2.1234"),
    (0.00001234, "$0.00001234", "$0.00001234"), (100000, "$100,000.00", "$100,000"), (83.5, "$83.50", "$83.50"),
    (None, "loading", "loading"),
])
def test_a_price_keeps_the_decimals_that_matter(value, shown, level):
    assert trade._price(value) == shown and trade._level(value) == level


def test_the_saved_price_is_the_price_on_the_button():
    s = trade.stop_loss(**{**SL_PAGE, "coin": "kPEPE", "price": 0.0125, "entry": 0.012, "level": Exit(0.0119873456, -9)})
    assert actions(s)["Save $0.011987"] == "x:tr:esave:m:kPEPE:L:sl:0.011987"
    assert "\nStop loss  $0.011987, about −$9.00\n" in text_of(s)


def test_a_fee_under_a_cent_is_not_shown_as_free():
    s = trade.review(replace(LONG, fee=0.0043, nadobro_fee=0.001), ticket_id=ID)
    assert text_of(s).endswith("\nFee  about $0.0043")


# ── every screen, every language ────────────────────────────────

def every_screen(network="mainnet", coin="ETH"):
    on = {"network": network, "coin": coin}
    for long in (True, False):
        side = {**on, "long": long}
        stop, profit = Exit(3921.5, -20.85, 20), Exit(4277.25, 49.11, 50)
        perp, limit, spot = (replace(o, **side) for o in (LONG, LIMIT, SPOT))
        for o in (perp, replace(perp, stop=OFF), replace(perp, stop=None, take_profit=None, fee=None, price=None),
                  replace(perp, stop=Exit(3921.5), take_profit=Exit(4277.25)), replace(perp, take_profit=profit),
                  replace(perp, nadobro_fee=0), limit, replace(limit, price=3000), replace(limit, price=5000), spot,
                  replace(spot, at=3900)):
            yield trade.ticket(o, ticket_id=ID, free=1217.92, held=0.5, updated_at=AT_1419)
            yield trade.review(o, ticket_id=ID, held=0.33, expires_in=604800, updated_at=AT_1420)
            yield trade.review(o, ticket_id=ID, held=-0.33, isolated=True)
            yield trade.opening(o)
            yield trade.opening(o, held=-50 if o.long else 50)
            yield trade.review(o, ticket_id=ID, held=-50 if o.long else 50)
            yield trade.price_moved(o, ticket_id=ID)
            for fits in (None, 55):
                yield trade.not_enough(o, ticket_id=ID, need=101.2, free=60, fits=fits, fits_position=550)
                yield trade.not_enough_coins(o, ticket_id=ID, held=0.01, fits=fits)
                yield trade.too_small(o, ticket_id=ID, smallest=10, fits=fits, fits_position=550)
        for o in (limit, replace(spot, at=3900)):
            yield trade.order_placed(o, digest="0x" + "ab" * 32, expires_in=604800, updated_at=AT_1420)
        fill = {**side, "size": 0.1, "price": 4000, "position": 400}
        for level in (stop, Exit(3921.5), OFF, None):
            for rest in ({}, {"asked": 0.25}, {"asked": 0.25, "rest_at": 4000}):
                yield trade.filled(**fill, stop=level, take_profit=level, **rest)
            yield trade.position(**{**POSITION, **side}, liquidation=3100) if level is stop else trade.position(
                **{**POSITION, **side, "stop": level, "take_profit": level, "keep": -4.35, "result": None})
            yield trade.position(**{**POSITION, **side, "stop": level, "take_profit": level, "keep": None})
            yield trade.close_all(**{**CLOSE, **side, "stop": level}, take_profit=level, updated_at=AT_1432)
            yield trade.close_all(**{**CLOSE, **side, "stop": level, "value": None, "result": None})
            yield trade.close_all(**{**CLOSE, **side, "stop": OFF}, take_profit=level)
            yield trade.close_half(**{**CLOSE_HALF, **side, "stop": level}, take_profit=level)
            yield trade.close_half(**{**CLOSE_HALF, **side, "stop": level, "result": None})
            for price, margin, wrong in ((4040, 100, False), (3990, None, True), (None, 100, False)):
                for ticket_id in (None, ID):
                    yield trade.stop_loss(**{**SL_PAGE, **side, "price": price, "margin": margin, "level": level},
                                          wrong_side=wrong, ticket_id=ticket_id)
                    yield trade.take_profit(**{**TP_PAGE, **side, "price": price, "margin": margin, "level": level},
                                            wrong_side=wrong, ticket_id=ticket_id)
        yield trade.stop_loss(**{**SL_PAGE, **side, "level": Exit(4020, 4.14)})
        yield trade.filled(**fill, spot=True)
        yield trade.closing(**side, size=0.25)
        yield trade.half_too_small(**side, value=6, smallest=10)
        for spot_order in (True, False):
            yield trade.order_unknown(**{**UNKNOWN, **side}, spot=spot_order)
        yield trade.order_unknown(**{**UNKNOWN, **side}, stop_wanted=False)
        for o in (perp, limit, spot, replace(spot, at=3900), replace(perp, price=None, margin=None, position=None)):
            for is_spot in (True, False):
                yield trade.market_page(o, ticket_id=ID, spot=is_spot, coins=("BTC", "ETH", "SOL"))
            yield trade.market_page(o, ticket_id=ID, spot=False, coins=("BTC",), missing="ABC")
            yield trade.price_page(o, ticket_id=ID, choices=(3950, 3900.5, 3800))
            yield trade.price_page(o, ticket_id=ID)
            yield trade.margin_page(o, ticket_id=ID, free=1217.92, smallest=4, largest=1100.5)
            yield trade.margin_page(o, ticket_id=ID, free=None)
            yield trade.leverage_page(o, ticket_id=ID, highest=25)
            yield trade.leverage_page(o, ticket_id=ID, highest=None)
        yield trade.close_all(**{**CLOSE, **side, "stop": stop}, bot="Market Maker")
        yield trade.close_half(**{**CLOSE_HALF, **side, "stop": stop}, bot="Market Maker")
        for level in (stop, OFF, None):
            yield trade.half_closed(**side, left=0.125, stop=level)
        yield trade.closed(**side)
        yield trade.closed(**side, reported=False)
        yield trade.not_closed(**side, part="all", reason="Below $10")
    yield trade.shared(**on, bot="Market Maker", ticket_id=ID)
    yield trade.outdated()
    yield trade.no_position(network, coin)
    yield trade.not_read(network, coin)
    yield trade.not_sent(network, ticket_id=ID, reason="Below $10")
    yield trade.not_sent(network, ticket_id=ID, reason=trade.too_soon(4))
    yield trade.not_sent(network)
    yield trade.not_checked(network, coin, ticket_id=ID)
    yield trade.not_checked(network, coin, ticket_id=ID, bots=True)
    yield trade.close_unknown(**on, size=0.25)
    yield trade.close_unknown(**on, size=None)
    yield trade.order_not_read(network, "t9")
    yield trade.closed(**on, long=True, orders_unsure=True)
    yield trade.close_all(**{**CLOSE, **on, "bot_unread": True})
    for kind in ("sl", "tp"):
        yield trade.exit_not_saved(kind, **on, reason="Below $10")
        yield trade.exit_not_saved(kind, **on, unsure=True)


# Signed amounts, prices, percents, sizes, times and names: the same in every language.
VALUES = re.compile(r"[+−]?\$[\d,.]*\d|\d[\d.]*%|\b\d[\d.]*(?= ETH)|\b\d+x\b|\bETH\b|Testnet|Market Maker|Nadobro|7d")


def values_of(text: str) -> list[str]:
    return sorted(set(VALUES.findall(text)))


@pytest.mark.parametrize("lang", LANGS)
def test_every_screen_keeps_its_values_in_every_language(lang):
    english = list(every_screen())
    with language_context(lang):
        built = list(every_screen())
    assert len(built) == len(english) > 200
    for en, other in zip(english, built):
        there = re.sub("[\u2066-\u2069]", "", other.plain)
        missing = [v for v in values_of(en.plain) if v not in there]
        assert not missing, (missing, en.plain, there)
        labels = [b.text for row in en.keyboard.inline_keyboard for b in row]
        shown = [b.text for row in other.keyboard.inline_keyboard for b in row]
        assert len(labels) == len(shown)
        for a, b in zip(labels, shown):
            assert all(v in b for v in values_of(a)), (a, b)
        assert "{" not in other.plain + "".join(shown) and "None" not in other.plain
        assert "**" not in other.text and html.unescape(other.text)
        assert actions(en).values() and sorted(actions(en).values()) == sorted(actions(other).values())


@pytest.mark.parametrize("lang", LANGS[1:])
def test_no_screen_falls_back_to_english(lang, monkeypatch):
    missed = []
    monkeypatch.setattr(kit.i18n, "_record_missing", lambda language, text: missed.append(text))
    with language_context(lang):
        list(every_screen())
    assert not missed


@pytest.mark.parametrize("network", ["mainnet", "testnet"])
@pytest.mark.parametrize("coin", ["ETH", "kPEPE", "FARTCOIN", "VERYLONGMARKETNAME"])
def test_every_button_fits_telegram_for_long_names_too(network, coin):
    for s in every_screen(network, coin):
        for row in s.keyboard.inline_keyboard:
            for b in row:
                assert b.url or 0 < len(b.callback_data.encode()) <= 64


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_no_screen_has_a_separator_a_quote_block_or_the_word_mainnet(lang, network):
    with language_context(lang):
        outdated = trade.outdated().text  # its ticket is gone, and with it the network
        built = list(every_screen(network))
    assert len(built) > 200
    for s in built:
        labels = [b.text for row in s.keyboard.inline_keyboard for b in row]
        for banned in ("·", "|", "<blockquote", "🟢", "⚪", "Mainnet", "Updated", "<i>"):
            assert banned not in s.text and not [x for x in labels if banned in x], (banned, s.text, labels)
        lines = re.sub("[\u2066-\u2069]", "", s.plain).split("\n")
        if s.text != outdated:
            # Test money is marked directly under the first line; real money is not labelled.
            assert (lines[1:2] == ["Testnet"]) is (network == "testnet"), s.plain
            assert ("Testnet" in s.plain) is (network == "testnet")
        assert s.text.startswith("<b>") and s.text.count("<b>") == 1, s.text
        assert sum(s.text.count(dot) for dot in "🔴🟡") <= 1, s.text


def test_every_sentence_of_this_area_is_used():
    from src.nadobro.screens.words import trade as own

    source = open(trade.__file__, encoding="utf-8").read()
    joined = re.sub(r'"\s*\n\s*"', "", source)
    assert not [k for k in own.WORDS if f'"{k}"' not in joined]
    assert set(own.WORDS) <= set(WORDS)


@pytest.mark.parametrize("order, held, green, says", [
    (SHORT, 0.5, "Sell ETH", "This makes your 0.5 ETH long smaller."),
    (LONG, -0.25, "Buy ETH", "This makes your 0.25 ETH short smaller."),
])
def test_an_order_against_the_position_does_not_promise_a_new_one(order, held, green, says):
    screen = trade.review(order, ticket_id=ID, held=held)
    text = text_of(screen)
    assert text.endswith("\n\n" + says) and "\nYour order  $1,000\n" in text
    assert "Stop loss" not in text and "stop loss" not in text and "Short at" not in text and "Long at" not in text
    assert "margin" not in text
    assert f"{green} {{green}}" in buttons_of(screen)
    opening = text_of(trade.opening(order, held=held))
    assert "Sending your order" in opening and "long" not in opening and "short" not in opening


def test_an_order_larger_than_the_position_still_opens_the_other_side():
    screen = trade.review(SHORT, ticket_id=ID, held=0.1)
    assert "Open ETH short {green}" in buttons_of(screen) and "\nStop loss  $4,080, about −$20.86\n" in text_of(screen)
    assert text_of(screen).endswith("\n\nThis closes your 0.1 ETH long first.") and "\nShort at 10x, $100 margin\n" in text_of(screen)


def test_the_green_button_goes_stale_when_the_position_it_reduced_is_gone():
    reducing = actions(trade.review(SHORT, ticket_id=ID, held=0.5))["Sell ETH"]
    assert reducing.endswith(trade.order_code(SHORT, 0.5)) and trade.order_code(SHORT, 0.5) != trade.order_code(SHORT, 0)
    assert trade.order_code(SHORT, 0.5) == trade.order_code(SHORT, 0.4)


@pytest.mark.parametrize("stays, says, view", [
    (0.25, "Stays open  0.25 ETH long", "View position"), (-0.25, "Stays open  0.25 ETH short", "View position"),
    (0, "Your ETH position is closed.", "Portfolio"),
])
def test_a_fill_that_reduced_a_position_says_what_is_left(stays, says, view):
    screen = trade.filled(**{**FILL, "long": False}, stop=OFF, stays=stays)
    assert text_of(screen) == "**Sold 0.25 ETH at $4,000.00**\n" + says
    assert "stop loss" not in text_of(screen) and view in actions(screen)


def test_open_nado_on_testnet_is_the_testnet_app():
    def link(screen):
        return next(b.url for row in screen.keyboard.inline_keyboard for b in row if b.url)

    assert link(trade.order_unknown(**{**UNKNOWN, "network": "testnet"})) == "https://testnet.nado.xyz"
    assert link(trade.not_enough(replace(LONG, network="testnet"), ticket_id=ID, need=9, free=1)) == "https://testnet.nado.xyz"


def test_a_whole_digest_can_name_the_order_to_check():
    screen = trade.order_unknown(**{**UNKNOWN, "ref": "0x" + "Ab" * 32})
    assert actions(screen)["Check again"] == "x:tr:check:m:" + "ab" * 8


def test_an_offered_amount_is_the_amount_on_the_button():
    less = trade.not_enough(LONG, ticket_id=ID, need=101, free=5, fits=4.999, fits_position=49.9)
    more = trade.too_small(LONG, ticket_id=ID, smallest=100, fits=3.3333, fits_position=100)
    assert actions(less)["Trade with $4.99 margin"].endswith(":margin:4.99")
    assert actions(more)["Trade with $3.34 margin"].endswith(":margin:3.34")


def test_a_sale_of_too_many_coins_always_has_a_way_on():
    screen = trade.not_enough_coins(replace(SPOT, long=False), ticket_id=ID, held=0)
    assert buttons_of(screen) == ["Amount: $100 {blue}", "Back"]


def test_a_ticket_with_an_unknown_figure_can_be_refreshed():
    assert actions(trade.ticket(DRAFT, ticket_id=ID, free=None))["Refresh"] == f"x:tr:refresh:{ID}"
    assert "Refresh" not in actions(trade.ticket(DRAFT, ticket_id=ID, free=5))


def test_a_waiting_order_says_nothing_about_the_stop_loss_of_a_position_that_is_there():
    order = trade.Order(network="mainnet", coin="ETH", long=True, spot=False, at="3900", price="4000", leverage=5,
                        margin="39", size="0.05", position="195", fee="0.05", nadobro_fee="0.02")
    alone, added = (trade.review(order, ticket_id="1a2b3c4d", held=held).text for held in (None, "0.05"))
    assert "no stop loss" not in added.lower()
    assert "set it after the order fills" in alone and "set it after the order fills" in added


def test_a_refusal_before_sending_says_that_nothing_was_sent():
    small = replace(LONG, position=5, margin=1, leverage=5)
    for refusal in (trade.not_enough(LONG, ticket_id=ID, need=101.2, free=60, fits=55),
                    trade.not_enough(LONG, ticket_id=ID, need=101.2, free=0),
                    trade.not_enough(replace(LONG, network="testnet"), ticket_id=ID, need=101.2, free=60),
                    trade.not_enough_coins(replace(SPOT, long=False), ticket_id=ID, held=0.01, fits=40),
                    trade.too_small(small, ticket_id=ID, smallest=10, fits=2), trade.outdated()):
        head = text_of(refusal).split("\n\n")[0].split("\n")
        assert head[-1] == "Nothing was sent." and text_of(refusal).count("Nothing was sent.") == 1
    # These say it in their headline or their one line, so the sentence is not repeated.
    said = (trade.price_moved(LONG, ticket_id=ID), trade.shared(network="mainnet", coin="ETH", bot="Market Maker", ticket_id=ID),
            trade.not_sent("mainnet", ticket_id=ID))
    for refusal, words in zip(said, ("so nothing was bought", "so it was not sent", "did not go through")):
        assert words in text_of(refusal) and "Nothing was sent." not in text_of(refusal)
