"""Portfolio, orders, history, close all, More and the network switch: the short screens of 2026-12-25."""
from __future__ import annotations

import html
import re
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit
from src.nadobro.screens import portfolio as pf
from src.nadobro.screens.portfolio import Bot, Closed, Holding, Order, Part, Position
from tests.screens.design import buttons_of, text_of

# The exact screens, in the notation of tests/screens/design.py: (text, button rows).
EXPECTED = {
    "portfolio": ("""**$1,247.32**
Free  $1,023.32

Market Maker  +$1.42 after fees
ETH long  +$10.00, stop loss $3,920
SOL short  −$4.00, no stop loss

Closed in 24 hours  +$16.19 after $2.11 in fees""",
                  ["✓ 24h|7d|30d|All", "ETH +$10.00|SOL −$4.00", "History|Orders", "Close all positions {red}",
                   "Refresh|Home"]),
    "portfolio_testnet": ("""**$1,247.32**
Testnet
Free  $1,023.32

No positions. No bot running.

Closed in 24 hours  nothing""",
                          ["✓ 24h|7d|30d|All", "Trade {blue}", "History|Orders", "Refresh|Home"]),
    "history": ("""**+$16.19** after fees, last 24 hours

1  ETH long  +$12.50, held 6h 30m
2  BTC short  −$2.41, held 48m
3  SOL long  +$6.10, held 2h 5m""",
                ["✓ Trades|Bots", "1  ETH|2  BTC|3  SOL", "Older", "Back"]),
    "close_all": ("""**Close all your positions?**

Market Maker  stops at about +$1.37
ETH long  closes at about +$9.14
SOL short  closes at about −$4.35
Cancels  all open orders

Closes at the market price. Spot coins are not sold.""",
                  ["Close all now {red}", "Keep them"]),
    "more": ("**0x7a3f…91c2 is connected**",
             ["Wallet|Alerts: 2", "Vault|Invite friends", "Network: Mainnet|Language: English",
              "Result cards: All|Price limit: 1%", "Help|Home"]),
    "network": ("""**Switch from Mainnet to Testnet, test money?**

Stops  Market Maker
Closes  0.0012 BTC, about $120.00

Your ETH and SOL positions stay open on Mainnet.
Your ETH stop loss keeps working there.""",
                ["Stop and switch {red}", "Stay on Mainnet"]),
}

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
AT = datetime(2026, 12, 24, 14, 32, tzinfo=timezone.utc).timestamp()
WALLET = "0x7a3f00000000000000000000000000000000" + "91c2"
NADO = "https://app.nado.xyz"

ETH = Position("ETH", "long", 10, Decimal("9.14"), 3920, size=0.25)
SOL = Position("SOL", "short", -4, Decimal("-4.35"), size=2)
MM = Bot("Market Maker", 1.42)


def _portfolio(**change):
    return pf.portfolio(**{**dict(
        network="mainnet", total=1247.32, free=1023.32, positions=[ETH, SOL], bots=[MM],
        closed_result=16.19, closed_fees=2.11, closed_count=3, updated=AT), **change})


def _history(**change):
    return pf.history(**{**dict(network="mainnet", result=16.19, has_older=True, items=[
        Closed("ETH", 12.5, 6.5 * 3600, "long", 11), Closed("BTC", -2.41, 48 * 60, "short", 12),
        Closed("SOL", 6.1, 7500, "long", 13)]), **change})


def _close_all(**change):
    return pf.close_all(**{**dict(network="mainnet", positions=[ETH, SOL], bots=[Bot("Market Maker", 1.37)],
                                  updated=AT), **change})


def _more(**change):
    return pf.more(**{**dict(network="mainnet", address=WALLET, price_limit=1, alerts=2, language="en"), **change})


def _network(**change):
    return pf.network(**{**dict(
        network="mainnet", bots=[Bot("Market Maker", holding=[Holding("BTC", 0.0012, 120)])],
        positions=["ETH", "SOL"], stop_markets=["ETH"]), **change})


def _orders(**change):
    return pf.orders(**{**dict(network="mainnet", updated=AT, orders=[
        Order("ETH", True, 0.075, 3900, "0x" + "Ab" * 32), Order("SOL", False, 2, 210.5, "0x" + "cd" * 32),
        Order("ETH", False, 0.25, 3920, "0x" + "ef" * 32, "stop")]), **change})


def _wallet(**change):
    return pf.wallet(**{**dict(network="mainnet", address=WALLET, free=1240.5, key_ok=True), **change})


def _result(parts, **change):
    return pf.close_all_result(**{**dict(network="mainnet", parts=parts, orders_cancelled=True), **change})


def callbacks(screen) -> list[str]:
    return [b.callback_data for row in screen.keyboard.inline_keyboard for b in row if b.callback_data]


def action(screen, label: str) -> str:
    return next(b.callback_data for row in screen.keyboard.inline_keyboard for b in row if b.text == label)


# ── the exact screens ───────────────────────────────────────────

@pytest.mark.parametrize("sid, build", [
    ("portfolio", _portfolio),
    ("portfolio_testnet", lambda: _portfolio(network="testnet", positions=[], bots=[], closed_count=0)),
    ("history", _history), ("close_all", _close_all), ("more", _more), ("network", _network)])
def test_the_screens_are_exact(sid, build):
    screen = build()
    assert text_of(screen) == EXPECTED[sid][0]
    assert buttons_of(screen) == EXPECTED[sid][1]


# ── portfolio ───────────────────────────────────────────────────

def test_portfolio_with_nothing_open_offers_a_trade_and_no_close():
    s = _portfolio(positions=[], bots=[], closed_result=0, closed_fees=0, closed_count=0)
    assert "No positions. No bot running." in text_of(s)
    assert text_of(s).endswith("\nClosed in 24 hours  nothing") and "$0.00" not in text_of(s)
    assert "Trade {blue}" in buttons_of(s) and "Close all positions {red}" not in buttons_of(s)


def test_orders_that_wait_are_said_when_nothing_is_open():
    assert "\nOpen orders  3\n" in text_of(_portfolio(positions=[], bots=[], open_orders=3))


def test_unknown_figures_are_loading_and_closing_stays_possible():
    s = _portfolio(total=None, free=None, positions=None, bots=None, closed_result=None, closed_fees=None,
                   closed_count=None, updated=None)
    text = text_of(s)
    assert "$" not in text and "No position" not in text and "nothing" not in text
    assert text.startswith("**Account  loading**\nFree  loading\n")
    assert "\nBots  loading\nPositions  loading\n" in text and text.endswith("\nClosed in 24 hours  loading")
    assert "Close all positions {red}" in buttons_of(s) and "Trade {blue}" not in buttons_of(s)


def test_one_unknown_part_never_reads_as_nothing_open():
    text = text_of(_portfolio(positions=[], bots=None))
    assert "\nBots  loading\n" in text and "No positions" not in text and "No bot" not in text


def test_a_position_with_an_unknown_result_or_stop():
    s = _portfolio(positions=[Position("ETH", "long", stop_known=False)])
    assert "\nETH long  loading, stop loss not checked\n" in text_of(s)
    assert "ETH" in buttons_of(s)


def test_many_positions_are_paged_and_the_rest_is_counted():
    many = [Position(f"C{i}", "short", -i) for i in range(20)]
    first, last = _portfolio(positions=many), _portfolio(positions=many, page=9)
    assert "Positions not shown here  12" in text_of(first) and "C8 short" not in text_of(first)
    assert action(first, "More positions") == "x:pf:page:24h:1"
    assert "Positions not shown here  16" in text_of(last) and "C19 short" in text_of(last)
    assert action(last, "Previous positions") == "x:pf:page:24h:1" and "More positions" not in str(buttons_of(last))
    assert action(last, "Refresh") == "x:pf:page:24h:2"


@pytest.mark.parametrize("window, title", [("7d", "7 days"), ("30d", "30 days"), ("all", "Closed, all time")])
def test_the_period_is_named_and_kept(window, title):
    s = _portfolio(window=window)
    assert title in text_of(s) and "24 hours" not in text_of(s)
    assert action(s, "Refresh") == f"portfolio:refresh:{window}"
    assert sum(cell.startswith("✓") for cell in buttons_of(s)[0].split("|")) == 1


def test_a_losing_day_and_a_tiny_price():
    s = _portfolio(positions=[Position("kPEPE", "long", -0.5, stop=0.00001234)], closed_result=-16.19)
    assert text_of(s).endswith("\nClosed in 24 hours  −$16.19 after $2.11 in fees")
    assert "\nkPEPE long  −$0.50, stop loss $0.00001234\n" in text_of(s)


def test_a_stop_price_keeps_its_cents():
    assert "stop loss $210.55" in text_of(_portfolio(positions=[Position("SOL", "short", 1, stop=210.55)]))


def test_old_figures_say_so_and_fresh_ones_show_no_time():
    text = text_of(_portfolio(stale_since=AT - 240))
    # The same warning as on Home and on the bot card.
    assert "\n🟡 Waiting for Nado, figures from 14:28\n" in text and "Updated" not in text
    fresh = text_of(_portfolio())
    assert "Updated" not in fresh and "14:32" not in fresh and "🟡" not in fresh


def test_an_unknown_network_never_becomes_a_button():
    for bad in ("", "devnet", None):
        with pytest.raises(ValueError):
            _portfolio(network=bad)


# ── orders ──────────────────────────────────────────────────────

def test_open_orders_with_cancel():
    s = _orders()
    assert text_of(s) == """**Open orders: 3**

1  Buy 0.075 ETH at $3,900
2  Sell 2 SOL at $210.50
3  ETH stop loss at $3,920"""
    assert buttons_of(s) == ["Cancel 1  ETH|Cancel 2  SOL", "Cancel 3  ETH", "Cancel all orders {red}", "Refresh|Back"]
    assert action(s, "Cancel 1  ETH") == "portfolio:cancel_order:d:abababababababab:mainnet"
    assert action(_orders(network="testnet"), "Cancel all orders") == "portfolio:cancel_all_confirm:testnet"


def test_the_other_kinds_of_order():
    text = text_of(_orders(orders=[
        Order("SOL", True, 2, 180, "a1", "target"), Order("BTC", True, 0.01, 101000, "b2", "trigger"),
        Order("BTC", False, None, None, "", "trigger")]))
    assert text.endswith("\n1  SOL take profit at $180\n2  Buys 0.01 BTC if the price reaches $101,000\n"
                         "3  Sells BTC if the price reaches loading")


def test_an_order_without_a_digest_has_no_cancel_button():
    assert not [c for c in callbacks(_orders(orders=[Order("ETH", True, 1, 1)])) if "cancel" in c]


def test_the_orders_of_a_bot_are_counted_not_cancelled_one_by_one():
    s = _orders(orders=[], others=[("Market Maker", 4), ("Your plan", 1)])
    assert text_of(s) == ("**No open orders**\n\nMarket Maker orders  4, cancelled when it stops\n"
                          "Your plan orders  1, cancelled when it stops")
    assert not [c for c in callbacks(s) if "cancel" in c]


def test_unknown_orders_are_not_no_orders():
    s = _orders(orders=None)
    assert text_of(s) == "**Open orders: loading**" and "Trade" not in str(buttons_of(s))


def test_orders_are_numbered_through_the_pages():
    many = [Order("ETH", True, 1, 3000 + i, f"{i:064x}") for i in range(8)]
    s = _orders(orders=many, page=1)
    assert "\n7  Buy" in text_of(s) and "\n6  Buy" not in text_of(s) and action(s, "Newer") == "portfolio:orders:0"


def test_a_cancel_that_was_not_confirmed_needs_you():
    s = _orders(cancel_unconfirmed=True)
    assert text_of(s).startswith("**Open orders: 3**\n🔴 Nado did not confirm the cancel. The order may still be open.")
    assert "Refresh" in str(buttons_of(s))


def test_cancel_all_says_when_stop_losses_go_too():
    given = [Order("ETH", True, 1, 1, "aa"), Order("ETH", False, 1, 1, "bb", "stop")]
    s = pf.cancel_all(network="testnet", orders=given, others=["Market Maker"])
    assert text_of(s).startswith("**Cancel all your open orders?**\nTestnet\n\nOpen orders  2\n"
                                 "Stop losses among them  1\n")
    assert "without those stop losses" in text_of(s) and "Market Maker keeps its own orders." in text_of(s)
    assert action(s, "Cancel them all") == f"x:pf:cancelall:t:{pf.order_code(given)}"
    assert "Stop losses" not in text_of(pf.cancel_all(network="mainnet", orders=given[:1]))


# ── history ─────────────────────────────────────────────────────

def test_history_opens_the_existing_cards():
    s = _history()
    assert action(s, "1  ETH") == "portfolio:share_pnl:vp:11" and action(s, "Older") == "portfolio:history:1"


def test_history_of_bots():
    s = _history(bots=True, result=-3.71, items=[Closed("BTC Grid", -5.08, 11520, card=61),
                                                 Closed("BTC Volume", 1.37, 60 * 24, card=62)])
    assert text_of(s).startswith("**−$3.71** after fees, last 24 hours\n")
    assert "\n1  BTC Grid  −$5.08, ran 3h 12m\n" in text_of(s) and "held" not in text_of(s)
    assert buttons_of(s)[0] == "Trades|✓ Bots"
    assert action(s, "1  BTC Grid") == "portfolio:share_pnl:61" and action(s, "Older") == "portfolio:performance:1"


def test_history_empty_quiet_and_unknown_are_three_different_things():
    empty = _history(items=[], result=0, has_older=False)
    quiet = _history(items=[], result=0)
    unknown = _history(items=None, result=None, has_older=False)
    assert text_of(empty) == "**You have not closed a trade yet**" and "Trade {blue}" in buttons_of(empty)
    assert text_of(quiet) == "**Nothing closed in the last 24 hours**" and "Older" in buttons_of(quiet)
    assert text_of(unknown) == "**Your history is loading**" and "Refresh" in buttons_of(unknown)
    bots = _history(items=[], result=0, has_older=False, bots=True)
    assert text_of(bots) == "**No bot run has finished yet**" and "Market Maker {blue}" in buttons_of(bots)
    for screen in (empty, quiet, unknown, bots):
        assert "$" not in text_of(screen)


def test_an_older_page_does_not_claim_the_last_24_hours():
    s = _history(page=2, result=-1)
    assert text_of(s).startswith("**−$1.00** after fees, this page\n") and "24 hours" not in text_of(s)
    assert "Newer|Older" in buttons_of(s) and action(s, "Newer") == "portfolio:history:1"


def test_history_lines_with_missing_facts():
    s = _history(result=None, items=[Closed("ETH", None, None, "short", None), Closed("BTC", -80, 60, "long", 5, True)])
    assert text_of(s) == "**Last 24 hours: loading**\n\n1  ETH short  loading\n2  BTC long  −$80.00, liquidated"
    assert "2  BTC" in buttons_of(s) and "1  ETH" not in str(buttons_of(s))


# ── close all ───────────────────────────────────────────────────

def test_close_all_with_unknown_results():
    text = text_of(_close_all(positions=[Position("ETH", "short", 5)], bots=[Bot("Copy trading")]))
    assert "\nCopy trading  stops, result loading\nETH short  closes, result loading\n" in text and "$" not in text


def test_close_all_without_a_list_still_closes_and_says_so():
    s = _close_all(positions=None, bots=None, stale_since=AT - 240)
    assert ("🟡 This list may not be complete. Every bot is stopped and every position is closed, "
            "also those not listed.") in text_of(s)
    assert "\n🟡 Waiting for Nado, figures from 14:28\n" in text_of(s) and "Cancels  all open orders" in text_of(s)
    assert action(s, "Close all now") == "x:pf:closeall:m:unknown"


def test_close_all_counts_what_it_does_not_list_and_the_plans():
    text = text_of(_close_all(positions=[Position(f"C{i}", "long", 1, 1) for i in range(15)], plans=2))
    assert "\nAlso closes, not listed here  3\nCancels plans  2\nCancels  all open orders\n" in text


def test_nothing_to_close_has_no_red_button():
    s = _close_all(positions=[], bots=[])
    assert text_of(s) == "**There is nothing to close**" and "{red}" not in str(buttons_of(s))


def test_the_code_follows_what_is_listed_not_its_price():
    code = pf.open_code([ETH, SOL], [MM])
    moved = Position("ETH", "long", 99, 98, 3000, size=Decimal("0.2500"))
    assert pf.open_code([SOL, moved], [Bot("Market Maker", -3)]) == code
    assert code not in {pf.open_code([ETH], [MM]), pf.open_code([ETH, SOL], []), pf.open_code([ETH, SOL], [MM], 1),
                        pf.open_code([ETH, SOL], [replace(MM, run="2 BTC")]),
                        pf.open_code([Position("ETH", "short", size=0.25), SOL], [MM]),
                        pf.open_code([Position("ETH", "long", size=0.5), SOL], [MM])}
    assert action(_close_all(), "Close all now") == f"x:pf:closeall:m:{pf.open_code([ETH, SOL], [MM])}"
    assert action(_close_all(network="testnet"), "Close all now").startswith("x:pf:closeall:t:")


def test_closing_in_progress_shows_each_market():
    s = pf.close_all_working(network="mainnet", parts=[
        Part("done", bot="Market Maker", result=1.37), Part("done", "ETH", "long"), Part("working", "SOL", "short")])
    assert text_of(s) == ("**Closing all your positions**\n🟡 2 of 3 done\n\n"
                          "Market Maker  stopped, +$1.37 after fees\nETH long  closed\nSOL short  closing")
    assert buttons_of(s) == ["Home"]


def test_everything_closed_gives_the_sum():
    s = _result([Part("done", "ETH", "long", result=9.14), Part("done", "SOL", "short", result=-14.35)])
    assert text_of(s) == ("**−$5.21** after fees, all closed\n\nETH long  closed, +$9.14 after fees\n"
                          "SOL short  closed, −$14.35 after fees\nOpen orders  cancelled")


def test_one_closed_position_gives_its_result_once():
    s = _result([Part("done", "ETH", "long", result=9.14)])
    assert text_of(s) == "**+$9.14** after fees, all closed\n\nETH long  closed\nOpen orders  cancelled"


def test_a_missing_result_is_never_summed_as_zero():
    s = _result([Part("done", "ETH", "long", result=9.14), Part("done", "SOL", "short")])
    assert text_of(s).startswith("**All your positions are closed**\n") and "$5" not in text_of(s)
    assert "\nETH long  closed, +$9.14 after fees\nSOL short  closed\n" in text_of(s)


def test_a_close_that_is_not_confirmed_needs_you():
    s = _result([Part("done", "ETH", "long", result=9.14), Part("working", "SOL", "short", result=1)])
    assert text_of(s) == ("**SOL short may still be open**\n\nETH long  closed, +$9.14 after fees\n"
                          "🔴 SOL short  not confirmed\nOpen orders  cancelled")
    assert buttons_of(s) == ["Check again {blue}", "Close all positions {red}", "Open Nado|Home"]
    assert action(s, "Check again") == "x:pf:closecheck:m"


def test_the_other_unconfirmed_results():
    bot, eth = Part("unconfirmed", bot="Market Maker"), Part("unconfirmed", "ETH", "long")
    assert text_of(_result([bot])).startswith("**Market Maker may still have a position open**")
    assert text_of(_result([bot, eth])).startswith("**Some positions may still be open**")
    orders = _result([Part("done", "ETH", "long", result=1)], orders_cancelled=False)
    assert text_of(orders).startswith("**Your positions are closed, but orders may still be open**")
    assert text_of(orders).endswith("\n🔴 Open orders  not confirmed") and "{red}" not in str(buttons_of(orders))
    assert "Check again {blue}" in buttons_of(orders) and "Orders" in buttons_of(orders)


# ── More and its pages ──────────────────────────────────────────

def test_more_follows_the_account():
    s = _more(network="testnet", alerts=None, language="fr", every_card=False, price_limit=0.5)
    assert text_of(s) == "**0x7a3f…91c2 is connected**\nTestnet"
    flat = "|".join(buttons_of(s))
    for label in ("Alerts: loading", "Network: Testnet", "Language: Français", "Result cards: Ask", "Price limit: 0.5%"):
        assert label in flat
    assert "Alerts: 0" in str(buttons_of(_more(alerts=0)))


def test_more_without_an_account_or_a_limit():
    s = _more(address=None, price_limit=None)
    assert text_of(s) == "**No Nado account is connected**"
    assert "Connect my Nado account {blue}" in buttons_of(s) and "Price limit: loading" in str(buttons_of(s))


def test_the_wallet_page():
    s = _wallet()
    assert text_of(s) == f"**Nado accepts the trading key**\n\nAccount  `{WALLET}`\nFree  $1,240.50"
    assert buttons_of(s) == ["Copy address|Open Nado", "Disconnect {red}", "Back"]
    assert s.keyboard.inline_keyboard[0][0].copy_text.text == WALLET


def test_an_unknown_key_is_not_a_refused_key():
    unknown, refused = _wallet(key_ok=None, free=None), _wallet(key_ok=False)
    assert "Check again" in buttons_of(unknown), "loading can be asked again"
    assert text_of(unknown) == f"**Trading key: loading**\n\nAccount  `{WALLET}`\nFree  loading"
    assert "accept" not in text_of(unknown) and "🔴" not in text_of(unknown) and "$" not in text_of(unknown)
    assert text_of(refused).startswith("**Nado does not accept this trading key**\n"
                                       "🔴 Disconnect, then connect again to get a new key.\n")
    assert "Check again {blue}" in buttons_of(refused) and "Disconnect {red}" in buttons_of(refused)


def test_disconnect_names_the_stop_losses_that_end():
    s = pf.disconnect(network="testnet", address=WALLET, stop_markets=["ETH", "SOL", "ETH"])
    assert text_of(s) == ("**Disconnect 0x7a3f…91c2?**\nTestnet\n\nRemoves  Nadobro's trading key, on both networks\n"
                          "Stays open  every position and order on Nado\n"
                          "Nadobro no longer watches these stop losses: ETH, SOL.")
    assert action(s, "Disconnect now") == f"x:pf:disconnect:t:{WALLET[-6:]}:{pf.stops_code(['SOL', 'ETH'])}"
    assert "stop loss" not in text_of(pf.disconnect(network="mainnet", address=WALLET, stop_markets=[]))
    assert "stop losses." in text_of(pf.disconnect(network="mainnet", address=WALLET, stop_markets=None))


def test_disconnect_is_not_offered_while_a_bot_runs():
    s = pf.disconnect(network="mainnet", address=WALLET, stop_markets=[], bot="Market Maker")
    assert text_of(s) == "**Market Maker is still running**\nStop it first, then disconnect."
    assert buttons_of(s) == ["Open bot {blue}", "Back"]


def test_each_language_has_its_own_name():
    s = pf.language(current="ru")
    assert text_of(s) == "**Nadobro writes to you in Русский**"
    assert buttons_of(s) == ["English|中文", "Français|العربية", "✓ Русский|한국어", "Back"]
    assert action(s, "✓ Русский") == "settings:language:ru"


def test_the_price_limit_page():
    s = pf.price_limit(current=1.0)
    assert text_of(s) == "**Price limit**\nA trade is not sent if the price has moved more than 1% since you saw it."
    assert buttons_of(s)[0] == "0.5%|✓ 1%|2%|3%|5%" and action(s, "0.5%") == "settings:slippage:0.5"
    unknown = pf.price_limit(current=None)
    assert text_of(unknown) == "**Price limit: loading**" and "✓" not in str(buttons_of(unknown))


def test_the_result_card_choice():
    every = pf.result_cards(every_card=True)
    assert text_of(every) == "**You get a card for every result**"
    assert buttons_of(every) == ["✓ Every result|Only when I ask", "Back"]
    asked = pf.result_cards(every_card=False)
    assert text_of(asked) == "**You get a card only when you ask**"
    assert buttons_of(asked)[0] == "Every result|✓ Only when I ask"


# ── network ─────────────────────────────────────────────────────

def test_switching_to_real_money_reads_the_other_way():
    s = _network(network="testnet")
    assert text_of(s).startswith("**Switch from Testnet to Mainnet, real money?**\n\nStops  Market Maker\n")
    assert "stay open on Testnet" in text_of(s) and buttons_of(s)[-1] == "Stay on Testnet"
    assert action(s, "Stop and switch").startswith("x:pf:switch:t:")


def test_switching_with_nothing_running_stops_nothing():
    s = _network(bots=[], positions=[], stop_markets=[])
    assert text_of(s) == "**Switch from Mainnet to Testnet, test money?**\n\nNothing is stopped or closed."
    assert buttons_of(s) == ["Switch to Testnet {blue}", "Stay on Mainnet"]
    assert action(s, "Switch to Testnet") == f"x:pf:switch:m:{pf.run_code([])}" != "x:pf:switch:m:unknown"


def test_a_switch_with_unknown_facts():
    s = _network(bots=None, positions=None, stop_markets=None)
    assert "\nStops  every bot that runs, and closes what it holds\n" in text_of(s)
    assert "Your own positions and stop losses on Mainnet stay as they are." in text_of(s)
    assert "Stop and switch {red}" in buttons_of(s) and action(s, "Stop and switch") == "x:pf:switch:m:unknown"


@pytest.mark.parametrize("holding, line", [
    (None, "Closes  its position, size loading"), ([], "Closes  nothing, it holds no position"),
    ([Holding("BTC", 0.0012)], "Closes  0.0012 BTC"), ([Holding("BTC")], "Closes  BTC"),
    ([Holding("BTC", -0.0012, -120)], "Closes  0.0012 BTC, about $120.00")])
def test_what_the_bot_holds(holding, line):
    assert f"\nStops  Market Maker\n{line}\n" in text_of(_network(bots=[Bot("Market Maker", holding=holding)]))


def test_the_positions_that_stay_read_right_for_one_and_many():
    one = text_of(_network(positions=["ETH"], stop_markets=["ETH", "SOL", "BTC"]))
    assert one.endswith("\nYour ETH position stays open on Mainnet.\nYour ETH, SOL and BTC stop losses keep working there.")
    many = text_of(_network(positions=list("ABCDE"), stop_markets=list("ABCDE")))
    assert many.endswith("\nYour positions that stay open on Mainnet: 5.\nYour stop losses that keep working there: 5.")


def test_copy_trading_that_goes_on_is_said():
    s = _network(bots=[], copying=True, plans=1)
    assert "Copy trading keeps running on Mainnet and can open trades there." in text_of(s)
    assert "\nCancels plans  1\n" in text_of(s) and "Stop and switch {red}" in buttons_of(s)


def test_a_switch_that_was_refused():
    s = pf.network_refused(network="mainnet", bot="Market Maker")
    assert text_of(s) == "**Still on Mainnet**\n🔴 Nado did not confirm that Market Maker has stopped."
    assert buttons_of(s) == ["Try again {blue}", "Open bot|Home"]
    assert action(s, "Try again") == "x:pf:switchretry:m"
    assert "every order is cancelled" in text_of(pf.network_refused(network="mainnet"))
    assert "Everything has stopped" in text_of(pf.network_refused(network="mainnet", stopped=True))


def test_a_switch_in_progress():
    text = text_of(pf.network_working(network="mainnet"))
    assert text == "**Switching to Testnet**\n🟡 Stopping what runs on Mainnet"


# ── every language ──────────────────────────────────────────────

LONG = "WLDFI-SUPERLONGNAME"
EVERY = {
    "portfolio": (_portfolio, ["$1,247.32", "$1,023.32", "Market Maker", "+$1.42", "ETH", "+$10.00", "$3,920", "SOL",
                               "−$4.00", "+$16.19", "$2.11"]),
    "portfolio_empty": (lambda: _portfolio(positions=[], bots=[], open_orders=3, closed_count=0), ["$1,247.32", "3"]),
    "portfolio_unknown": (lambda: _portfolio(total=None, free=None, positions=None, bots=None, closed_result=None,
                                             closed_fees=None, closed_count=None), []),
    "portfolio_many": (lambda: _portfolio(positions=[Position(LONG, "short", -12345.67, stop_known=False)] * 20,
                                          page=1, window="all", stale_since=AT), [LONG, "−$12,345.67", "14:32", "12"]),
    "portfolio_7d": (lambda: _portfolio(window="7d"), ["+$16.19"]),
    "portfolio_30d": (lambda: _portfolio(window="30d"), ["+$16.19"]),
    "orders": (lambda: _orders(cancel_unconfirmed=True, others=[("Market Maker", 4)]),
               ["0.075 ETH", "$3,900", "2 SOL", "$210.50", "$3,920", "Market Maker", "4"]),
    "orders_kinds": (lambda: _orders(orders=[Order(LONG, True, 2, 180, "a1", "target"),
                                             Order("BTC", True, 0.01, 101000, "b2", "trigger"),
                                             Order("BTC", False, 0.02, 99000, "c3", "trigger")]),
                     [LONG, "$180", "0.01 BTC", "$101,000", "0.02 BTC", "$99,000"]),
    "orders_empty": (lambda: _orders(orders=[], network="testnet"), ["Testnet"]),
    "orders_unknown": (lambda: _orders(orders=None), []),
    "cancel_all": (lambda: pf.cancel_all(network="mainnet", others=["Market Maker"], orders=[
        Order("ETH", True, 1, 1, "a"), Order("ETH", True, 1, 1, "b", "stop")]), ["2", "1", "Market Maker"]),
    "orders_of_a_plan": (lambda: _orders(others=[("Your plan", 3)]), ["3"]),
    "cancelling": (lambda: pf.cancelling(network="testnet"), ["Testnet"]),
    "no_card": (lambda: pf.no_card(network="testnet"), ["Testnet"]),
    "close_all_kept_list": (lambda: pf.close_all(network="mainnet", positions=[Position("ETH", "long", 1, 1)], bots=[],
                                                 complete=False), ["ETH"]),
    "cancel_all_plain": (lambda: pf.cancel_all(network="mainnet", orders=[Order("ETH", True, 1, 1, "a")]), ["1"]),
    "history": (_history, ["+$16.19", "ETH", "+$12.50", "6h 30m", "BTC", "−$2.41", "48m", "SOL", "+$6.10", "2h 5m"]),
    "history_bots": (lambda: _history(bots=True, page=1, items=[Closed("BTC Grid", -5.08, 11520, card=61)]),
                     ["BTC Grid", "−$5.08", "3h 12m", "+$16.19"]),
    "history_odd": (lambda: _history(result=None, items=[Closed("ETH", 1), Closed("BTC", -80, 1, "long", 5, True)]),
                    ["ETH", "+$1.00", "BTC", "−$80.00"]),
    "history_page_unknown": (lambda: _history(result=None, page=1), ["+$12.50"]),
    "history_empty": (lambda: _history(items=[], has_older=False, network="testnet"), ["Testnet"]),
    "history_quiet": (lambda: _history(items=[], network="testnet"), ["Testnet"]),
    "history_bots_empty": (lambda: _history(items=[], has_older=False, bots=True, network="testnet"), ["Testnet"]),
    "history_unknown": (lambda: _history(items=None, network="testnet"), ["Testnet"]),
    "close_all": (_close_all, ["Market Maker", "+$1.37", "ETH", "+$9.14", "SOL", "−$4.35"]),
    "close_all_unknown": (lambda: _close_all(positions=None, bots=None, stale_since=AT), ["14:32"]),
    "close_all_many": (lambda: _close_all(positions=[Position(LONG, "long")] * 15, bots=[Bot("Volume")], plans=2),
                       [LONG, "3", "2"]),
    "close_all_nothing": (lambda: _close_all(positions=[], bots=[], network="testnet"), ["Testnet"]),
    "close_all_working": (lambda: pf.close_all_working(network="mainnet", parts=[
        Part("done", bot="Market Maker", result=1.37), Part("done", "ETH", "long", result=9.14),
        Part("done", bot="Copy trading"), Part("done", "BTC", "long"), Part("working", bot="Volume"),
        Part("working", "SOL", "short")]), ["Market Maker", "+$1.37", "ETH", "+$9.14", "BTC", "SOL", "4", "6"]),
    "close_all_working_blank": (lambda: pf.close_all_working(network="testnet", parts=[]), ["Testnet"]),
    "close_all_two_done": (lambda: _result([Part("done", "ETH", "long", result=9.14),
                                            Part("done", bot="Market Maker", result=1.37)]),
                           ["+$10.51", "ETH", "+$9.14", "Market Maker", "+$1.37"]),
    "close_all_done": (lambda: _result([Part("done", "ETH", "long", result=9.14)]), ["ETH", "+$9.14"]),
    "close_all_done_unknown": (lambda: _result([Part("done", "ETH", "long")]), ["ETH"]),
    "close_all_one_left": (lambda: _result([Part("unconfirmed", "SOL", "short")]), ["SOL"]),
    "close_all_bot_left": (lambda: _result([Part("unconfirmed", bot="Market Maker")]), ["Market Maker"]),
    "close_all_two_left": (lambda: _result([Part("unconfirmed", "SOL", "short"), Part("unconfirmed", "ETH", "long")]),
                           ["SOL", "ETH"]),
    "close_all_orders_left": (lambda: _result([Part("done", "ETH", "long")], orders_cancelled=False), ["ETH"]),
    "more": (_more, ["0x7a3f…91c2"]),
    "more_none": (lambda: _more(address=None, every_card=False, network="testnet"), ["Testnet"]),
    "wallet": (_wallet, [WALLET, "$1,240.50"]),
    "wallet_refused": (lambda: _wallet(key_ok=False), [WALLET]),
    "wallet_unknown": (lambda: _wallet(key_ok=None), [WALLET]),
    "disconnect": (lambda: pf.disconnect(network="mainnet", address=WALLET, stop_markets=["ETH"]), ["0x7a3f…91c2", "ETH"]),
    "disconnect_unknown": (lambda: pf.disconnect(network="mainnet", address=WALLET, stop_markets=None), ["0x7a3f…91c2"]),
    "disconnect_running": (lambda: pf.disconnect(network="mainnet", address=WALLET, stop_markets=[], bot="Market Maker"),
                           ["Market Maker"]),
    "language": (lambda: pf.language(current="ko"), ["한국어"]),
    "price_limit": (lambda: pf.price_limit(current=0.5), ["0.5%"]),
    "price_limit_unknown": (lambda: pf.price_limit(current=None), []),
    "cards": (lambda: pf.result_cards(every_card=True), []),
    "cards_ask": (lambda: pf.result_cards(every_card=False), []),
    "network": (_network, ["Market Maker", "0.0012 BTC", "$120.00", "ETH", "SOL", "Mainnet", "Testnet"]),
    "network_back": (lambda: _network(network="testnet", positions=["ETH"], stop_markets=["ETH", "SOL"], copying=True,
                                      plans=2, bots=[Bot("Volume", holding=[])]), ["ETH", "SOL", "2", "Testnet"]),
    "network_many": (lambda: _network(positions=list("ABCDE"), stop_markets=list("ABCDEF"),
                                      bots=[Bot("Delta Neutral")]), ["5", "6", "Delta Neutral"]),
    "network_idle": (lambda: _network(bots=[], positions=[], stop_markets=[]), ["Mainnet", "Testnet"]),
    "network_unknown": (lambda: _network(bots=None, positions=None, stop_markets=None), ["Mainnet"]),
    "network_working": (lambda: pf.network_working(network="mainnet"), ["Mainnet", "Testnet"]),
    "network_refused": (lambda: pf.network_refused(network="mainnet", bot="Market Maker"), ["Market Maker", "Mainnet"]),
    "network_refused_orders": (lambda: pf.network_refused(network="mainnet"), ["Mainnet"]),
    "network_refused_flip": (lambda: pf.network_refused(network="mainnet", stopped=True), ["Mainnet"]),
    "position_may_be_open": (lambda: pf.position_may_be_open(left="mainnet", markets=["BTC", "", "BTC", "ETH"]),
                             ["Mainnet", "Testnet", "BTC", "ETH"]),
    "position_may_be_open_where": (lambda: pf.position_may_be_open(left="testnet", markets=[""]), ["Mainnet", "Testnet"]),
    "switch_unknown": (lambda: pf.switch_unknown(network="mainnet"), ["Mainnet"]),
    "wallet_in_use": (lambda: pf.wallet_in_use(network="testnet", reason="GRID <BTC>", again="wallet:revoke_steps"),
                      ["Testnet", "🔴 GRID <BTC>"]),
    "disconnecting": (lambda: pf.disconnecting(network="mainnet", address=WALLET), ["0x7a3f…91c2"]),
    "disconnected": (lambda: pf.disconnected(network="testnet", address=WALLET, still_live="ETH <open>"),
                     ["Testnet", "0x7a3f…91c2", "ETH"]),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", EVERY)
def test_every_screen_in_every_language(lang, name):
    build, values = EVERY[name]
    with language_context(lang):
        screen = build()
    plain = re.sub("[\u2066-\u2069]", "", screen.plain)
    assert not [v for v in values if v not in plain], plain
    assert "{" not in plain and "**" not in plain and len(html.unescape(screen.text)) < 4096
    assert screen.text.count("<b>") == 1 and "<b>" in screen.text.split("\n")[0], "one bold, in the first line"
    for row in screen.keyboard.inline_keyboard:
        for b in row:
            assert b.text and "{" not in b.text
            assert b.url or b.copy_text or 0 < len(b.callback_data.encode()) <= kit.CALLBACK_LIMIT
            assert len(row) == 1 or kit._wide(b.text) <= kit._ROOM.get(len(row), 6)


def test_every_function_is_in_the_language_test():
    screens = {"portfolio", "orders", "cancel_all", "history", "close_all", "close_all_working", "close_all_result", "more",
               "wallet", "disconnect", "language", "price_limit", "result_cards", "network", "network_working",
               "network_refused", "switch_unknown", "position_may_be_open", "disconnecting", "disconnected", "wallet_in_use",
               "cancelling", "no_card"}
    public = {n for n, f in vars(pf).items() if callable(f) and getattr(f, "__module__", "") == pf.__name__
              and str(getattr(f, "__annotations__", {}).get("return")) == "Screen"}
    assert public == screens


def test_the_stop_of_a_small_coin_keeps_its_decimals():
    text = text_of(_portfolio(positions=[Position("SUI", "long", 1, stop=2.1234)]))
    assert "stop loss $2.1234" in text


def test_a_card_is_only_promised_when_there_is_one():
    without = _history(items=[Closed("ETH", 1, 60, "long")])
    assert "after fees" in text_of(without) and buttons_of(without) == ["✓ Trades|Bots", "Older", "Back"]
    assert "1  ETH|2  BTC|3  SOL" in buttons_of(_history()) and "Tap" not in text_of(_history())


def test_no_finished_bot_leads_to_the_market_maker():
    screen = pf.history(network="mainnet", items=[], result=0, bots=True)
    assert {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row}["Market Maker"] == "x:mm"


def test_no_order_left_means_nothing_to_cancel():
    screen = pf.cancel_all(network="mainnet", orders=[])
    assert text_of(screen) == "**No open orders**" and buttons_of(screen) == ["Trade {blue}", "Back"]


def test_the_wallet_opens_the_nado_app_of_its_network():
    links = [b.url for row in _wallet(network="testnet").keyboard.inline_keyboard for b in row if b.url]
    assert links == ["https://testnet.nado.xyz"]


# ── the short rules ─────────────────────────────────────────────

BOTH_NETWORKS = {"network", "network_working", "network_refused", "switch_unknown", "position_may_be_open"}
NO_NETWORK = {"language", "price_limit", "result_cards"}
A_BOT = Bot("Market Maker", 1.42, [Holding("BTC", 0.0012, 120)], "1 BTC")
ONE_ORDER = Order("ETH", False, 0.25, 3920, "0x" + "ef" * 32, "stop")
PARTS = [Part("done", "ETH", "long", result=9.14), Part("working", bot="Market Maker"), Part("unconfirmed", "SOL", "short")]


def _states(n: str) -> dict[str, list]:
    """Every public screen, in each of its states, on network ``n``."""
    return {
        "portfolio": [
            pf.portfolio(network=n, total=1247.32, free=1023.32, positions=[ETH, SOL, Position("BTC", "long", stop_known=False)],
                         bots=[MM], closed_result=16.19, closed_fees=2.11, closed_count=3, updated=AT),
            pf.portfolio(network=n, total=1, free=1, positions=[], bots=[], closed_result=0, closed_fees=0, closed_count=0,
                         open_orders=2),
            pf.portfolio(network=n, total=None, free=None, positions=None, bots=None, closed_result=None,
                         closed_fees=None, stale_since=AT),
            pf.portfolio(network=n, total=1, free=None, positions=[SOL] * 20, bots=[], closed_result=1, closed_fees=None,
                         window="all", page=1)],
        "orders": [pf.orders(network=n, orders=[ONE_ORDER, Order("BTC", True, 1, 2, "aa", "trigger")],
                             others=[("Market Maker", 4)], cancel_unconfirmed=True, updated=AT),
                   pf.orders(network=n, orders=[]), pf.orders(network=n, orders=None)],
        "cancel_all": [pf.cancel_all(network=n, orders=[ONE_ORDER], others=["Volume"], updated=AT),
                       pf.cancel_all(network=n, orders=[])],
        "cancelling": [pf.cancelling(network=n)],
        "no_card": [pf.no_card(network=n)],
        "history": [pf.history(network=n, items=[Closed("ETH", 12.5, 3600, "long", 11), Closed("BTC", -80, 60, "long", 5, True)],
                               result=16.19, has_older=True),
                    pf.history(network=n, items=[Closed("BTC Grid", -5.08, 11520, card=61)], result=None, page=1, bots=True),
                    pf.history(network=n, items=[], result=0), pf.history(network=n, items=[], result=0, has_older=True),
                    pf.history(network=n, items=[], result=0, bots=True), pf.history(network=n, items=None, result=None)],
        "close_all": [pf.close_all(network=n, positions=[ETH, SOL], bots=[A_BOT], plans=2, updated=AT),
                      pf.close_all(network=n, positions=None, bots=None, stale_since=AT),
                      pf.close_all(network=n, positions=[ETH], bots=[], complete=False),
                      pf.close_all(network=n, positions=[], bots=[])],
        "close_all_working": [pf.close_all_working(network=n, parts=PARTS), pf.close_all_working(network=n, parts=[])],
        "close_all_result": [pf.close_all_result(network=n, parts=PARTS[:1], orders_cancelled=True),
                             pf.close_all_result(network=n, parts=PARTS, orders_cancelled=True),
                             pf.close_all_result(network=n, parts=PARTS[:1], orders_cancelled=False),
                             pf.close_all_result(network=n, parts=[Part("unconfirmed", bot="Volume")], orders_cancelled=False)],
        "more": [pf.more(network=n, address=WALLET, price_limit=1, alerts=2, language="en"),
                 pf.more(network=n, address=None, price_limit=None, alerts=None, language="ko", every_card=False)],
        "wallet": [pf.wallet(network=n, address=WALLET, free=1240.5, key_ok=ok) for ok in (True, False, None)],
        "disconnect": [pf.disconnect(network=n, address=WALLET, stop_markets=["ETH"]),
                       pf.disconnect(network=n, address=WALLET, stop_markets=None),
                       pf.disconnect(network=n, address=WALLET, stop_markets=[], bot="Market Maker")],
        "wallet_in_use": [pf.wallet_in_use(network=n, reason="GRID", again="wallet:view")],
        "disconnecting": [pf.disconnecting(network=n, address=WALLET)],
        "disconnected": [pf.disconnected(network=n, address=WALLET, still_live="ETH"),
                         pf.disconnected(network=n, address=WALLET)],
        "language": [pf.language(current="en")],
        "price_limit": [pf.price_limit(current=1), pf.price_limit(current=None)],
        "result_cards": [pf.result_cards(every_card=True), pf.result_cards(every_card=False)],
        "network": [pf.network(network=n, bots=[A_BOT], positions=["ETH"], stop_markets=["ETH"], plans=1, copying=True),
                    pf.network(network=n, bots=[], positions=[], stop_markets=[]),
                    pf.network(network=n, bots=None, positions=None, stop_markets=None)],
        "network_working": [pf.network_working(network=n)],
        "network_refused": [pf.network_refused(network=n, bot="Market Maker"), pf.network_refused(network=n),
                            pf.network_refused(network=n, stopped=True)],
        "switch_unknown": [pf.switch_unknown(network=n)],
        "position_may_be_open": [pf.position_may_be_open(left=n, markets=["BTC"]),
                                 pf.position_may_be_open(left=n, markets=[])],
    }


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_no_screen_breaks_the_short_rules(lang, network):
    with language_context(lang):
        states = _states(network)
    assert set(states) == {n for n, f in vars(pf).items() if callable(f) and getattr(f, "__module__", "") == pf.__name__
                           and str(getattr(f, "__annotations__", {}).get("return")) == "Screen"}
    for name, screens in states.items():
        for screen in screens:
            labels = [b.text for row in screen.keyboard.inline_keyboard for b in row]
            for written in [screen.text, *labels]:
                for banned in ("·", "|", "<blockquote", "🟢", "⚪", "Updated"):
                    assert banned not in written, (name, banned, written)
            if name not in BOTH_NETWORKS:
                assert "Mainnet" not in screen.text, (name, screen.text)
                assert not [x for x in labels if "Mainnet" in x and not (name == "more" and network == "mainnet")]
            if network == "testnet" and name not in NO_NETWORK:
                assert "Testnet" in screen.plain, (name, screen.plain)
                if name not in BOTH_NETWORKS:
                    assert screen.plain.split("\n")[1] == "Testnet", (name, screen.plain)
