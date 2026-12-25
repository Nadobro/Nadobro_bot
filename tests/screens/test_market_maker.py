"""The Market Maker screens: short, word for word, and honest when the facts differ from the samples."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import market_maker as mm
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
SETUP = mm.Setup(network="mainnet", coin="BTC", mode="grid", margin=100, leverage=5, stop_pct=5, safety_pct=10,
                 orders=500, stop_limits_orders=False, count=2, order_size=250, count_chosen=0, gap_pct=0,
                 profit_pct=0, minutes=0, trigger_orders=True)
MID = replace(SETUP, mode="mid")
REVERSE = replace(SETUP, mode="rgrid", orders=483, stop_limits_orders=True, count=4, order_size=120.75)
DYNAMIC = replace(SETUP, mode="dgrid", count=4, order_size=125, trend_count=4, trend_order_size=120.75)


def at(hhmm: str) -> float:
    return datetime.strptime(f"2026-12-24 {hhmm} +0000", "%Y-%m-%d %H:%M %z").astimezone(timezone.utc).timestamp()


def card(s=SETUP, **changed):
    return mm.start_card(s, **{"needs": 132, "free": 1240.5, "price": 100000, "updated_at": at("11:12"), **changed})


def margin(s=SETUP, **changed):
    return mm.margin(s, **{"free": 1240.5, "smallest": 40, "largest": 939.77, **changed})


def advanced(s=SETUP, **changed):
    return mm.advanced(s, **{"smallest_gap": 0.068, "stops_adding_at": 150, "holds_at_most": 500, **changed})


def review(s=SETUP, **changed):
    return mm.review(s, **{"fee_low": 0.02, "fee_high": 0.04, "nadobro_fee": 0.01, "smallest_gap": 0.068,
                           "updated_at": at("11:20"), **changed})


def refusal(s=SETUP, **changed):
    return mm.refuse_balance(s, **{"needs": 132, "free": 60, "fits": mm.Fit(45, 225), **changed})


def actions(screen) -> dict[str, str]:
    return {b.text: b.callback_data or b.url for row in screen.keyboard.inline_keyboard for b in row}


# ── word for word ───────────────────────────────────────────────
# The text and the button rows of each screen for the samples above, as design.text_of and
# design.buttons_of read them. mm, mm_sl and review are the owner's approved short examples.

EXPECTED = {
    "mm": ("**BTC Grid**\n$500 in orders, stop loss −$5.00\nUses $132 of your $1,240.50",
           ["Market: BTC|Mode: Grid", "Margin: $100|Leverage: 5x", "Stop loss: 5%|Advanced", "Review {blue}", "Home"]),
    "mode": ("**What is BTC doing?**\n\nGrid  sideways\nMid  hardly moving\nReverse Grid  one direction\n"
             "Dynamic Grid  not sure",
             ["✓ Grid|Mid", "Reverse Grid|Dynamic Grid", "Back"]),
    "margin": ("**How much of your $1,240.50 may the bot use?**\n$100 at 5x  up to $500 in orders\nStop loss  −$5.00\n\n"
               "Tap one, or type $40 to $939.",
               ["$50|✓ $100", "$250|$500", "Back"]),
    "leverage": ("**How much leverage on BTC?**\n$100 at 5x trades as $500\n\nTap one, or type 1 to 50.",
                 ["1x|2x|3x|✓ 5x", "10x|20x|50x", "Back"]),
    "mm_sl": ("**Stop loss**\n5% of your $100 margin is −$5.00\n\nTap one, or type 1 to 100.",
              ["2%|✓ 5%|10%", "No stop loss", "Back"]),
    "advanced": ("**Advanced**\n\nOrders  automatic, 2 of $250\nOrder gap  automatic, 0.068% or wider\nNo take profit\n"
                 "Time limit  off\nStops adding at  about $150\nIf every order fills first  up to $500",
                 ["Orders: Auto|Order gap: Auto", "Take profit: Off|Time limit: Off", "Back"]),
    "orders": ("**How many orders should the bot place?**\nOrders  automatic, 2 of $250\n\nTap one, or type 1 to 5.",
               ["✓ Auto", "2|4", "Back"]),
    "gap": ("**How far apart should the orders be?**\nOrder gap  automatic, 0.15% or wider\n\nTap one, or type 0.15 to 2.",
            ["✓ Auto", "0.2%|0.5%|1%", "Back"]),
    "profit": ("**Take profit**\n20% of your $100 margin is +$20.00\n\nTap one, or type 0.1 to 100.",
               ["No take profit", "5%|10%|✓ 20%|50%", "Back"]),
    "time": ("**How long may the bot run?**\nTime limit  4h\nAt the limit it closes its position at the market price.\n\n"
             "Tap one, or type the hours, up to 240.",
             ["Off", "1h|✓ 4h|12h|1d", "Back"]),
    "review": ("**Start Grid on BTC?**\n\nMargin  $100 at 5x\nOrders  up to $500\nStop loss  −$5.00 after fees\n"
               "Fees  0.02% to 0.04% per trade\n\nA fast market can pass the stop loss.",
               ["Start with real money {green}", "Change"]),
    "starting": ("🟡 **Starting Grid on BTC**", ["Home"]),
    "refusal": ("**Not enough free for this setup**\nNothing was started.\n\nNeeds  $132\nFree  $60.00\n\n"
                "With $45 margin: up to $225 in orders, stop loss −$2.25",
                ["Use $45 margin {blue}", "Add funds on Nado", "Back"]),
}
BUILD = {
    "mm": card, "mode": lambda: mm.modes(SETUP), "margin": margin, "leverage": lambda: mm.leverage(SETUP, highest=50),
    "mm_sl": lambda: mm.stop_loss(SETUP, lowest=1), "advanced": advanced,
    "orders": lambda: mm.order_count(SETUP, most=5), "gap": lambda: mm.order_gap(SETUP, smallest=0.15),
    "profit": lambda: mm.take_profit(replace(SETUP, profit_pct=20)),
    "time": lambda: mm.time_limit(replace(SETUP, minutes=240)), "review": review,
    "starting": lambda: mm.starting(SETUP), "refusal": refusal,
}


@pytest.mark.parametrize("sid", EXPECTED)
def test_the_screens_come_out_word_for_word(sid):
    screen = BUILD[sid]()
    assert (text_of(screen), buttons_of(screen)) == EXPECTED[sid]


def test_the_owners_short_examples_are_met_to_the_letter():
    assert card().text == "<b>BTC Grid</b>\n$500 in orders, stop loss −$5.00\nUses $132 of your $1,240.50"
    # The stop loss example is the page of a setup. For a bot that runs, one line more says that it applies now.
    example = "<b>Stop loss</b>\n5% of your $100 margin is −$5.00\n\nTap one, or type 1 to 100."
    assert BUILD["mm_sl"]().text == mm.stop_loss(SETUP, lowest=1, running=False).text == example
    assert mm.stop_loss(SETUP, lowest=1, running=True).text == example.replace(
        "\n\n", "\nApplies to your running bot now.\n\n")
    assert review().text == ("<b>Start Grid on BTC?</b>\n\nMargin  $100 at 5x\nOrders  up to $500\n"
                             "Stop loss  −$5.00 after fees\nFees  0.02% to 0.04% per trade\n\n"
                             "A fast market can pass the stop loss.")


# ── the start card ──────────────────────────────────────────────

def first_line(screen) -> str:
    return text_of(screen).split("\n")[0]


def plan_line(screen) -> str:
    """The line under the name of the bot: what it places and what ends a losing run."""
    return text_of(screen).split("\n")[1]


@pytest.mark.parametrize("s, line", [
    (MID, "$500 in orders each way, stop loss −$5.00"),
    (REVERSE, "$483 in orders each way, stop loss −$5.00"),
    (replace(SETUP, stop_pct=0), "$500 in orders, stops at about −$10.00"),
    (replace(MID, stop_pct=0), "$500 in orders each way, stops at about −$10.00"),
    (replace(SETUP, stop_pct=20), "$500 in orders, stop loss −$20.00"),
    (replace(SETUP, stop_pct=20, safety_pct=0), "$500 in orders, stop loss −$20.00"),
    (replace(SETUP, stop_pct=0, safety_pct=0), "$500 in orders, no stop loss"),
    (replace(MID, stop_pct=0, safety_pct=0), "$500 in orders each way, no stop loss"),
    (replace(SETUP, orders=None), "The figures are loading"),
    (replace(SETUP, stop_pct=None), "The figures are loading"),
    (replace(SETUP, safety_pct=None), "The figures are loading"),
])
def test_the_card_says_what_really_ends_the_run(s, line):
    assert plan_line(card(s)) == line and first_line(card(s)) == f"**BTC {mm.MODES[s.mode]}**"


def test_a_dynamic_grid_that_cannot_run_its_reverse_grid_says_so():
    # The name promises two grids. Where only one runs, the card and the review say it.
    for build in (card, review):
        assert "Runs only as Grid on BTC." in text_of(build(replace(DYNAMIC, trigger_orders=False)))
        assert "Margin too small for Reverse Grid. It waits while the price runs one way." in text_of(
            build(replace(DYNAMIC, trend_waits=True)))
        assert "Runs only" not in text_of(build(DYNAMIC)) and "too small" not in text_of(build(DYNAMIC))
        assert "Runs only" not in text_of(build(replace(SETUP, trigger_orders=False)))


def test_no_screen_explains_what_a_mode_is():
    for s in (SETUP, MID, REVERSE, DYNAMIC):
        for screen in (card(s), review(s), mm.modes(s)):
            assert "It loses when" not in text_of(screen) and "Buys " not in text_of(screen)


def test_reverse_grid_says_that_the_stop_loss_limits_the_orders():
    assert text_of(card(REVERSE)).endswith("\n\nOrders limited by your stop loss.")
    assert "limited" not in text_of(card(replace(REVERSE, stop_limits_orders=False)))


def test_the_users_own_stop_loss_replaces_the_safety_limit():
    wide = replace(SETUP, stop_pct=20)
    for screen in (card(wide), margin(wide), review(wide), mm.stop_loss(wide)):
        assert "−$20.00" in text_of(screen) and "−$10.00" not in text_of(screen)
        assert "safety limit" not in text_of(screen)


def test_the_moved_numbers_are_announced_above_the_card():
    notice = "Your last numbers were kept. Check them."
    assert text_of(card(moved=True)).split("\n\n")[1] == notice and notice not in text_of(card())


def test_unknown_figures_on_the_card_are_loading_never_zero():
    text = text_of(card(replace(SETUP, margin=None, orders=None), needs=None, free=None, price=None))
    assert "$0" not in text and text.endswith("The figures are loading\nNeeds  loading\nFree  loading")
    assert text_of(card(free=None)).endswith("\nNeeds  $132\nFree  loading")
    assert text_of(card(needs=None)).endswith("\nNeeds  loading\nFree  $1,240.50")


def test_the_card_shows_no_time_and_no_price():
    assert text_of(card()) == text_of(card(updated_at=None, price=None)) and "11:12" not in text_of(card())


def test_long_names_and_long_modes_stay_readable():
    s = replace(REVERSE, coin="1000SHIBINU", network="testnet")
    screen = card(s, price=0.00001234)
    assert text_of(screen).startswith("**1000SHIBINU Reverse Grid**\nTestnet\n$483 in orders each way")
    assert buttons_of(screen)[:2] == ["Market: 1000SHIBINU", "Mode: Reverse Grid"]


def test_the_stop_button_says_off_and_never_zero():
    assert "Stop loss: Off|Advanced" in buttons_of(card(replace(SETUP, stop_pct=0)))
    assert "Stop loss: loading|Advanced" in buttons_of(card(replace(SETUP, stop_pct=None)))


# ── market, mode, margin, leverage, stop loss ───────────────────

def test_markets_are_paged_and_the_chosen_one_is_ticked():
    coins = ["BTC", "ETH", "SOL"] + [f"C{i}" for i in range(27)]
    first, last = mm.markets(SETUP, coins=coins), mm.markets(SETUP, coins=coins, page_number=99)
    assert buttons_of(first)[0] == "✓ BTC|ETH|SOL" and buttons_of(first)[-2:] == ["More coins", "Back"]
    assert "Page 1 of 3" in text_of(first) and "Page 3 of 3" in text_of(last)
    assert buttons_of(last)[-2:] == ["Previous coins", "Back"]
    seen = [c for p in range(3) for c in actions(mm.markets(SETUP, coins=coins, page_number=p)).values()]
    assert {f"x:mm:coin:{c}" for c in coins} <= set(seen)
    assert "Page" not in text_of(mm.markets(SETUP, coins=coins[:3]))


def test_a_missing_list_of_markets_is_not_an_empty_one():
    assert "loading" in text_of(mm.markets(SETUP, coins=None))
    assert "lists no markets" in text_of(mm.markets(SETUP, coins=[]))
    assert buttons_of(mm.markets(SETUP, coins=None)) == ["Refresh", "Back"]


def test_reverse_grid_is_not_offered_where_it_cannot_run():
    screen = mm.modes(replace(SETUP, coin="WTI", trigger_orders=False))
    assert buttons_of(screen) == ["✓ Grid|Mid", "Dynamic Grid", "Back"]
    assert text_of(screen).endswith("Reverse Grid  not on WTI\nDynamic Grid  only as Grid on WTI")


def test_margin_offers_only_amounts_that_can_start():
    assert buttons_of(margin(largest=260)) == ["$50|✓ $100", "$250", "Back"]
    assert buttons_of(margin(smallest=60, largest=100.4)) == ["✓ $100", "Back"]
    assert text_of(margin(smallest=60, largest=100.4)).endswith("Tap one, or type $60 to $100.")


def test_margin_without_enough_free_leads_to_adding_funds():
    screen = margin(free=30, smallest=40, largest=22.7)
    assert text_of(screen).endswith("The smallest margin on BTC is $40. You have less free.")
    assert buttons_of(screen) == ["Add funds on Nado {blue}", "Back"]


def test_margin_with_unknown_figures():
    text = text_of(margin(replace(SETUP, orders=None), free=None, smallest=None, largest=None))
    assert text.startswith("**How much may the bot use?**") and "up to loading in orders" in text
    assert text.endswith("Tap one, or type an amount.") and "$0" not in text


def test_margin_in_reverse_grid_names_the_limit():
    assert "\n$100 at 5x  up to $483 each way, limited by your stop loss\n" in text_of(margin(REVERSE))
    assert "\n$100 at 5x  up to $500 in orders each way\n" in text_of(margin(MID))


def test_leverage():
    screen = mm.leverage(SETUP, highest=50)
    text = text_of(screen)
    assert "\n$100 at 5x trades as $500\n" in text and text.endswith("Tap one, or type 1 to 50.")
    assert buttons_of(screen) == ["1x|2x|3x|✓ 5x", "10x|20x|50x", "Back"]
    assert buttons_of(mm.leverage(SETUP, highest=25))[1] == "10x|20x|25x"
    assert "\nOrders stay at $483 each way, limited by your stop loss\n" in text_of(mm.leverage(REVERSE, highest=50))
    assert "trades as" not in text_of(mm.leverage(REVERSE, highest=50))
    unknown = mm.leverage(SETUP, highest=None)
    assert text_of(unknown).endswith("The limit for BTC is loading.") and "10x" not in buttons_of(unknown)[0]


def test_a_saved_leverage_above_the_limit_says_which_figure_is_used():
    line = "\nBTC allows up to 20x. 20x is used.\n"
    # The handler passes the leverage that runs (the limit) and the one that was saved.
    capped = mm.leverage(replace(SETUP, leverage=20), highest=20, saved=50)
    assert text_of(capped) == ("**How much leverage on BTC?**\n$100 at 20x trades as $2,000\nBTC allows up to 20x. 20x is used."
                               "\n\nTap one, or type 1 to 20.")
    assert buttons_of(capped) == ["1x|2x|3x|5x", "10x|✓ 20x", "Back"]
    # A setup that still carries the saved figure never shows it as the one that trades.
    raw = text_of(mm.leverage(replace(SETUP, leverage=50), highest=20))
    assert line in raw and "\n$100 at 20x trades as $2,000\n" in raw and "50x" not in raw
    for fits in (mm.leverage(SETUP, highest=20), mm.leverage(SETUP, highest=20, saved=5),
                 mm.leverage(replace(SETUP, leverage=20), highest=20, saved=20), mm.leverage(SETUP, highest=None, saved=50)):
        assert "allows up to" not in text_of(fits) and "is used" not in text_of(fits)


def test_stop_loss():
    screen = mm.stop_loss(SETUP)
    assert text_of(screen) == "**Stop loss**\n5% of your $100 margin is −$5.00\n\nTap one, or type 0.1 to 100."
    assert buttons_of(screen) == ["2%|✓ 5%|10%", "No stop loss", "Back"]
    assert actions(screen)["No stop loss"] == "x:mm:stop:0"


def test_a_stop_loss_that_is_off_names_the_safety_limit():
    screen = mm.stop_loss(replace(SETUP, stop_pct=0))
    text = text_of(screen)
    assert text.split("\n")[1] == "No stop loss. The safety limit stops the bot at about −$10.00"
    assert "✓ No stop loss" in buttons_of(screen)
    bare = text_of(mm.stop_loss(replace(SETUP, stop_pct=0, safety_pct=0)))
    assert "safety limit" not in bare and bare.split("\n")[1] == "No stop loss. Nothing stops the bot at a loss"
    assert bare.endswith("to 100.")
    for unknown in (replace(SETUP, stop_pct=None), replace(SETUP, margin=None), replace(SETUP, safety_pct=None)):
        text = text_of(mm.stop_loss(unknown))
        assert text.split("\n")[1] == "loading" and "$0" not in text and "No stop loss." not in text


# ── Advanced ────────────────────────────────────────────────────

def test_advanced_shows_what_was_changed():
    s = replace(DYNAMIC, gap_pct=0.2, profit_pct=5, minutes=1440)
    text = text_of(advanced(s))
    assert "\nOrder gap  0.2%\n" in text and "\nTake profit  +$5.00 after fees\n" in text
    assert "\nTime limit  1d\n" in text
    assert buttons_of(advanced(s)) == ["Orders: Auto|Order gap: 0.2%", "Take profit: 5%|Time limit: 1d", "Back"]


def test_a_gap_below_the_smallest_shows_the_one_that_runs():
    s = replace(SETUP, gap_pct=0.05)
    for screen in (advanced(s), review(s), mm.order_gap(s, smallest=0.068)):
        assert "\nOrder gap  0.068%, the smallest here. You set 0.05%\n" in text_of(screen)
    wider = replace(DYNAMIC, gap_pct=0.2, trend_gap_pct=0.5)
    assert "\nOrder gap  0.2%, 0.5% while the price runs one way\n" in text_of(advanced(wider))
    assert "\nOrder gap  0.2%\n" in text_of(advanced(replace(wider, trend_waits=True)))


@pytest.mark.parametrize("s, adding, holds, lines", [
    (SETUP, 150, 500, ["Stops adding at  about $150", "If every order fills first  up to $500"]),
    (MID, 150, 500, ["Stops adding at  about $150", "If every order fills first  up to $500"]),
    (REVERSE, 0, 483, ["Holds at most  about $483"]),          # it adds as long as the move goes on
    (DYNAMIC, 150, 500, ["Stops adding at  about $150, except while the price runs one way",
                         "If every order fills first  up to $500"]),
    (replace(DYNAMIC, trend_waits=True), 150, 500, ["Stops adding at  about $150",
                                                    "If every order fills first  up to $500"]),
    (SETUP, 150, 150, ["Holds at most  about $150"]),
    (SETUP, None, 500, ["Holds at most  loading"]),
])
def test_what_the_bot_holds_at_most_is_never_less_than_it_can(s, adding, holds, lines):
    text = text_of(advanced(s, stops_adding_at=adding, holds_at_most=holds))
    assert text.split("Time limit  off\n")[-1].split("\n") == lines


def test_the_number_of_orders():
    page = mm.order_count(SETUP, most=5)
    assert text_of(page) == "**How many orders should the bot place?**\nOrders  automatic, 2 of $250\n\nTap one, or type 1 to 5."
    assert buttons_of(page) == ["✓ Auto", "2|4", "Back"]
    assert actions(page)["4"] == "x:mm:orders:4" and actions(page)["✓ Auto"] == "x:mm:orders:0"
    chosen = mm.order_count(replace(REVERSE, count_chosen=4), most=12)
    assert "\nOrders  4 of $120.75 each way\n" in text_of(chosen)
    assert buttons_of(chosen) == ["Auto", "2|✓ 4|6|8", "10|12", "Back"]
    assert text_of(mm.order_count(SETUP, most=None)).endswith("Tap one, or type a number.")
    one = mm.order_count(SETUP, most=1)
    assert text_of(one).endswith("Enough for one order only.") and buttons_of(one) == ["✓ Auto", "1", "Back"]
    assert actions(one)["1"] == "x:mm:orders:1"


@pytest.mark.parametrize("s, line", [
    (replace(REVERSE, count=12, order_size=41.67, count_chosen=20), "Orders  12 of $41.67 each way, too small. Nado takes $100 or more"),
    (replace(REVERSE, count=4, order_size=31.25), "Orders  4 of $31.25 each way, too small. Nado takes $100 or more"),
    (replace(SETUP, count=1, order_size=50), "Orders  1 of $50, too small. Nado takes $100 or more"),
])
def test_orders_that_nado_refuses_are_never_shown_as_running(s, line):
    s = replace(s, smallest_order=100)
    for screen in (mm.order_count(s, most=0), advanced(s)):
        assert line in text_of(screen).split("\n")
    page = mm.order_count(s, most=0)
    assert text_of(page).endswith("Too small for one order. Raise the margin or the leverage.")
    assert buttons_of(page) in (["✓ Auto", "Back"], ["Auto", "Back"])
    assert "too small" not in text_of(advanced(replace(s, order_size=100)))


def test_a_refused_margin_leads_to_the_number_of_orders_that_was_chosen():
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=120))[1] == "Leverage: 5x|Back"
    chosen = mm.refuse_small_margin(replace(SETUP, count_chosen=20), smallest=120)
    assert buttons_of(chosen)[1:] == ["Leverage: 5x|Orders: 20", "Back"] and actions(chosen)["Orders: 20"] == "x:mm:orders"


def test_more_orders_than_the_mode_runs_are_never_shown_as_running():
    line = "Orders  12 of $41.67 each way, the most here. You set 20"
    s = replace(REVERSE, count=12, order_size=41.67, count_chosen=20)
    for screen in (mm.order_count(s, most=12), advanced(s), review(s)):
        assert line in text_of(screen).split("\n") and text_of(screen).count("Orders  ") == 1


def test_dynamic_grid_says_what_it_places_in_each_phase():
    chosen = text_of(review(replace(DYNAMIC, count=20, order_size=25, count_chosen=20, trend_count=12, trend_order_size=40)))
    assert "\nOrders  20 of $25\nWhile the price runs one way  12 of $40 each way\n" in chosen
    assert "\nWhile the price runs one way  4 of $120.75 each way\n" in text_of(mm.order_count(DYNAMIC, most=12))
    waits = text_of(mm.order_count(replace(DYNAMIC, trend_waits=True), most=12))
    assert "\nWhile the price runs one way  none, too small\n" in waits and "$120.75" not in waits
    assert "one way" not in text_of(mm.order_count(replace(DYNAMIC, trend_count=0), most=12))


@pytest.mark.parametrize("page", [mm.stop_loss, mm.take_profit])
def test_the_page_of_a_running_bot_shows_the_figure_of_its_own_margin(page):
    # The handler passes the margin the run started with, so the dollar figure is the one that applies.
    started_with = replace(SETUP, margin=200, profit_pct=5)
    text = text_of(page(started_with, running=True))
    assert "5% of your $200 margin is" in text and ("−$10.00" if page is mm.stop_loss else "+$10.00") in text
    # A change made here reaches the bot at once, and the page says so under the figure. A setup page does not.
    line = "Applies to your running bot now."
    assert text.split("\n")[2] == line and text.count(line) == 1
    assert text.replace(f"\n{line}", "") == text_of(page(started_with)) and line not in text_of(page(started_with))


@pytest.mark.parametrize("page", [mm.stop_loss, mm.take_profit])
def test_a_running_bot_without_the_limit_still_says_a_change_applies_now(page):
    off = replace(SETUP, stop_pct=0, profit_pct=0)
    lines = text_of(page(off, running=True)).split("\n")
    assert lines[2] == "Applies to your running bot now." and lines[1].startswith(("No stop loss.", "No take profit"))
    on_testnet = text_of(page(replace(SETUP, network="testnet", profit_pct=5), running=True)).split("\n")
    assert on_testnet[1] == "Testnet" and on_testnet[3] == "Applies to your running bot now."


def test_advanced_with_unknown_figures():
    s = replace(SETUP, count=None, order_size=None, count_chosen=None, gap_pct=None, profit_pct=None, minutes=None)
    text = text_of(advanced(s, smallest_gap=None, stops_adding_at=None, holds_at_most=None))
    assert text.count("  loading") == 5 and "off" not in text and "$0" not in text
    assert buttons_of(advanced(s)) == ["Orders: loading|Order gap: loading",
                                       "Take profit: loading", "Time limit: loading", "Back"]


def test_the_time_limit_ends_the_run_in_every_mode():
    # tests/strategy/test_rail_product_scope.py proves that the bot does what this says.
    for s in (SETUP, REVERSE, MID, DYNAMIC):
        assert "\nAt the limit it closes its position at the market price.\n" in text_of(mm.time_limit(replace(s, minutes=60)))


def test_the_safety_limit_and_the_mode_names_match_the_bot():
    from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, OVERLAY_STRATEGIES
    from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES

    assert SETUP.safety_pct == OVERLAY_DRAWDOWN_CAP_PCT and set(OVERLAY_STRATEGIES) == set(mm.MODES)
    assert set(MARKET_MAKING_STRATEGIES) == set(mm.MODES)


def test_the_pages_behind_advanced():
    gap = mm.order_gap(SETUP, smallest=0.15)
    assert buttons_of(gap) == ["✓ Auto", "0.2%|0.5%|1%", "Back"] and text_of(gap).endswith("type 0.15 to 2.")
    assert text_of(mm.order_gap(SETUP, smallest=None)).endswith("Order gap  loading\n\nTap one, or type a number.")
    profit = mm.take_profit(replace(SETUP, profit_pct=20))
    assert buttons_of(profit) == ["No take profit", "5%|10%|✓ 20%|50%", "Back"] and "is +$20.00\n" in text_of(profit)
    assert actions(profit)["No take profit"] == "x:mm:profit:0"
    assert text_of(mm.take_profit(SETUP)).split("\n")[1] == "No take profit"
    assert buttons_of(mm.take_profit(SETUP))[0] == "✓ No take profit"
    for unknown in (replace(SETUP, profit_pct=None), replace(SETUP, profit_pct=5, margin=None)):
        assert text_of(mm.take_profit(unknown)).split("\n")[1] == "loading"
    limit = mm.time_limit(replace(SETUP, minutes=240))
    assert buttons_of(limit) == ["Off", "1h|✓ 4h|12h|1d", "Back"]


# ── review ──────────────────────────────────────────────────────

def test_testnet_is_test_money_with_its_own_button_and_no_nadobro_fee():
    screen = review(replace(SETUP, network="testnet"), nadobro_fee=0)
    text = text_of(screen)
    assert text.startswith("**Start Grid on BTC?**\nTestnet\n\n") and "eal money" not in text and "Mainnet" not in text
    assert "\nFees  0.02% to 0.04% per trade\n" in text
    assert buttons_of(screen) == ["Start on Testnet {green}", "Change"]
    assert actions(screen)["Start on Testnet"].startswith("x:mm:go:t:")


@pytest.mark.parametrize("s, title, orders", [
    (MID, "**Start Mid on BTC?**", "up to $500 each way"),
    (REVERSE, "**Start Reverse Grid on BTC?**", "up to $483 each way, limited by your stop loss"),
    (DYNAMIC, "**Start Dynamic Grid on BTC?**", "up to $500"),
])
def test_the_review_of_the_other_modes(s, title, orders):
    text = text_of(review(s))
    assert text.startswith(title) and f"\nMargin  $100 at 5x\nOrders  {orders}\nStop loss  −$5.00 after fees\n" in text


def test_the_review_shows_every_choice_that_is_on():
    text = text_of(review(replace(MID, gap_pct=0.2, profit_pct=3, minutes=120, count_chosen=2)))
    for line in ("Orders  2 of $250 each way", "Order gap  0.2%", "Take profit  +$3.00 after fees",
                 "Time limit  2h, then it closes"):
        assert line in text.split("\n")
    # A chosen number of orders stands for the money in orders, and still says what limits it.
    limited = text_of(review(replace(REVERSE, count_chosen=4))).split("\n")
    assert "Orders  4 of $120.75 each way, limited by your stop loss" in limited
    assert "Orders  4 of $120.75 each way" in text_of(advanced(replace(REVERSE, count_chosen=4))).split("\n")
    assert "Orders  2 of $250 each way" in text_of(review(replace(MID, count_chosen=2))).split("\n")
    plain = text_of(review()).split("\n")
    assert not [line for line in plain if line.startswith(("Take profit", "Time limit", "Order gap"))]
    assert "Take profit  loading" in text_of(review(replace(SETUP, profit_pct=None))).split("\n")


def test_the_review_without_a_stop_loss():
    off = text_of(review(replace(SETUP, stop_pct=0)))
    assert "\nNo stop loss, safety limit about −$10.00\n" in off
    assert off.endswith("\n\nA fast market can pass the safety limit.") and "pass the stop loss" not in off
    bare = text_of(review(replace(SETUP, stop_pct=0, safety_pct=0)))
    assert "\nNo stop loss\n" in bare and bare.endswith("\n\nWithout a stop loss you can lose more than your $100 margin.")


@pytest.mark.parametrize("s", [SETUP, MID, REVERSE, DYNAMIC, replace(SETUP, stop_pct=0), replace(SETUP, stop_pct=0, safety_pct=0),
                               replace(DYNAMIC, trend_waits=True, count_chosen=4), replace(SETUP, network="testnet")])
def test_a_review_ends_with_exactly_one_risk_line(s):
    risks = ("A fast market can pass", "Without a stop loss you can lose more")
    text = text_of(review(s))
    assert sum(text.count(r) for r in risks) == 1 and text.split("\n\n")[-1].startswith(risks)
    assert "\n" not in text.split("\n\n")[-1] and "restarts" not in text and "Updated" not in text


@pytest.mark.parametrize("missing", ["margin", "leverage", "stop_pct", "safety_pct", "orders", "count", "order_size",
                                     "count_chosen", "gap_pct", "profit_pct", "minutes"])
def test_no_green_button_while_a_choice_is_unknown(missing):
    screen = review(replace(SETUP, **{missing: None}))
    assert buttons_of(screen) == ["Refresh", "Change"] and "$0" not in text_of(screen)


@pytest.mark.parametrize("missing", ["fee_low", "fee_high", "nadobro_fee", "updated_at"])
def test_no_green_button_while_a_figure_is_unknown(missing):
    assert buttons_of(review(**{missing: None})) == ["Refresh", "Change"]


def test_the_smallest_gap_matters_only_when_a_gap_was_chosen():
    assert buttons_of(review(replace(SETUP, gap_pct=0.2), smallest_gap=None)) == ["Refresh", "Change"]
    assert buttons_of(review(smallest_gap=None))[0] == "Start with real money {green}"


def test_a_card_that_is_no_longer_true_says_so():
    assert text_of(review(changed=True)).split("\n\n")[1] == "The numbers changed. Nothing was started."
    assert "changed" not in text_of(review())


@pytest.mark.parametrize("change", [
    {"network": "testnet"}, {"coin": "ETH"}, {"mode": "mid"}, {"margin": 101}, {"leverage": 6}, {"stop_pct": 0},
    {"count_chosen": 4}, {"gap_pct": 0.1}, {"profit_pct": 1}, {"minutes": 60},
])
def test_the_start_button_notices_every_changed_choice(change):
    assert mm.setup_code(replace(SETUP, **change)) != mm.setup_code(SETUP)


def test_the_start_button_ignores_how_a_number_is_written_and_fits_telegram():
    assert mm.setup_code(replace(SETUP, margin=100.0, stop_pct=5.0)) == mm.setup_code(SETUP)
    action = mm.start_action(replace(SETUP, coin="1000SHIBINU", margin=123456.78), at("11:20"))
    assert action.startswith("x:mm:go:m:") and action.endswith(f":{int(at('11:20'))}") and len(action) <= 64


# ── refusals ────────────────────────────────────────────────────

def test_a_balance_refusal_when_nothing_fits_or_there_is_no_stop():
    none = refusal(fits=None)
    assert "The smallest setup on BTC does not fit either." in text_of(none)
    assert buttons_of(none) == ["Add funds on Nado {blue}", "Back"]
    off = text_of(refusal(replace(MID, stop_pct=0)))
    assert off.endswith("With $45 margin: up to $225 in orders each way") and "stop loss" not in off
    assert text_of(refusal(MID)).endswith("each way, stop loss −$2.25")


def test_funds_are_added_on_the_right_network():
    assert actions(refusal())["Add funds on Nado"] == "https://app.nado.xyz"
    assert "testnet" in actions(refusal(replace(SETUP, network="testnet")))["Add funds on Nado"]


def test_a_position_refusal_follows_the_side():
    long = text_of(mm.refuse_position(SETUP, is_long=True, size=0.01, value=1000))
    short = text_of(mm.refuse_position(SETUP, is_long=False, size=-0.01, value=-1000))
    assert long.endswith("\n\nOpen now  0.01 BTC long, $1,000.00") and short.endswith("\n\nOpen now  0.01 BTC short, $1,000.00")
    assert text_of(mm.refuse_position(SETUP, is_long=False, size=None, value=None)).endswith(
        "\n\nOpen now  loading short, loading")


def test_a_running_bot_and_one_that_is_still_stopping():
    running = mm.refuse_running(network="mainnet", bot="Volume", coin="BTC")
    stopping = mm.refuse_running(network="mainnet", bot="Volume", coin="BTC", stopping=True)
    assert text_of(running) == "**Volume is already running on BTC**\nNothing was started."
    assert text_of(stopping) == "**Volume on BTC is still stopping**\nNothing was started."
    assert buttons_of(running)[0] == "Open bot {blue}" and buttons_of(stopping)[0] == "Check again {blue}"


def test_the_other_refusals_offer_a_fix():
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=120))[0] == "Use $120 margin {blue}"
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=None))[0] == "Margin: $100 {blue}"
    assert buttons_of(mm.refuse_tight_stop(SETUP, first_fees=0.3, works_from_pct=0.5))[0] == "Set stop loss to 0.5% {blue}"
    assert first_line(mm.refuse_leverage(replace(SETUP, stop_pct=0), safe_leverage=20)) == "**5x needs a stop loss**"
    assert "too much for this stop loss" in first_line(mm.refuse_leverage(SETUP, safe_leverage=20))
    assert "Orders on Nado" not in text_of(mm.refuse_orders(SETUP, count=None))


@pytest.mark.parametrize("build, reason, figures", [
    (lambda: mm.refuse_small_margin(SETUP, smallest=120, smallest_order=100), None,
     "Smallest margin at 5x  $120\nSmallest order on Nado  $100"),
    (lambda: mm.refuse_position(SETUP, is_long=True, size=0.01, value=1000), None, "Open now  0.01 BTC long, $1,000.00"),
    (lambda: mm.refuse_orders(SETUP, count=3), None, "Orders on Nado  3"),
    (lambda: mm.refuse_leverage(SETUP, safe_leverage=3, safe_stop_pct=2.5),
     "Nado could liquidate the position before the bot closes it.", "Works at  3x or less\nOr with a stop loss of  2.5% or less"),
    (lambda: mm.refuse_tight_stop(SETUP, first_fees=6, works_from_pct=7), None,
     "Your stop loss  −$5.00\nFees of the first order, in and out  about $6.00"),
    (lambda: mm.refuse_reverse_grid(SETUP), "Nado takes no trigger orders on this market.", None),
    (lambda: mm.refuse_unread(SETUP), None, None),
    (lambda: mm.refuse_balance(SETUP, needs=132, free=60, fits=None), "The smallest setup on BTC does not fit either.",
     "Needs  $132\nFree  $60.00"),
    (lambda: mm.refuse_running(network="mainnet", bot="Volume", coin="BTC"), None, None),
    (lambda: mm.refuse_running(network="mainnet", bot="Volume", coin="BTC", stopping=True), None, None),
])
def test_a_refusal_is_its_reason_in_one_line_and_its_figures(build, reason, figures):
    title, *blocks = text_of(build()).split("\n\n")
    headline, *under = title.split("\n")
    assert headline.startswith("**") and headline.endswith("**")
    # Every refusal says that nothing runs: in its headline, or in the one line under it.
    assert under == ([] if "cannot run" in headline else ["Nothing was started."])
    assert blocks == [b for b in (figures, reason) if b]
    assert text_of(build()).count("Nothing was started.") == len(under)


def test_a_refusal_on_testnet_keeps_the_testnet_line_under_the_headline():
    test = replace(SETUP, network="testnet")
    assert text_of(mm.refuse_orders(test, count=3)).split("\n")[:3] == [
        "**You have open BTC orders**", "Testnet", "Nothing was started."]
    assert text_of(mm.refuse_reverse_grid(test)).split("\n")[:2] == ["**Reverse Grid cannot run on BTC**", "Testnet"]


def test_the_explainers_of_the_refusals_are_gone_and_each_keeps_its_fixing_button():
    position = mm.refuse_position(SETUP, is_long=True, size=0.01, value=1000)
    orders = mm.refuse_orders(SETUP, count=3)
    running = mm.refuse_running(network="mainnet", bot="Volume", coin="BTC")
    for screen in (position, orders, running):
        assert not [x for x in ("would trade with it", "A fill would", "Only one bot") if x in text_of(screen)]
    assert buttons_of(position) == ["Pick another market {blue}", "View position|Back"]
    assert buttons_of(orders) == ["Pick another market {blue}", "See my orders|Back"]
    assert buttons_of(running) == ["Open bot {blue}", "Back"]


# ── every function, every language ──────────────────────────────

FULL = replace(REVERSE, network="testnet", coin="PEPE", margin=45, leverage=7, stop_pct=4, orders=211, gap_pct=0.3,
               profit_pct=8, minutes=300)
EVERY = {
    "start_card": (lambda: card(FULL, price=0.0000123), ["PEPE", "Reverse Grid", "Testnet", "$211", "−$1.80", "$132", "$1,240.50"]),
    "start_card moved": (lambda: card(moved=True), ["$500"]),
    "with_note": (lambda: mm.with_note(margin(FULL), mm.outside("$7")), ["$7", "$45"]),
    "with_note not listed": (lambda: mm.with_note(mm.markets(FULL, coins=["BTC"]), mm.not_listed(FULL)), ["PEPE", "Testnet"]),
    "unread": (mm.unread, []),
    "start_card off": (lambda: card(replace(SETUP, stop_pct=0)), ["$500", "−$10.00"]),
    "start_card loading": (lambda: card(replace(SETUP, orders=None), needs=None), ["BTC"]),
    "start_card dynamic": (lambda: card(replace(DYNAMIC, trend_waits=True)), ["Dynamic Grid", "Reverse Grid"]),
    "start_card dynamic, no triggers": (lambda: card(replace(DYNAMIC, trigger_orders=False)), ["BTC"]),
    "markets": (lambda: mm.markets(FULL, coins=["PEPE"] * 30, page_number=1), ["PEPE", "2", "3"]),
    "markets loading": (lambda: mm.markets(FULL, coins=None), ["Testnet"]),
    "modes": (lambda: mm.modes(FULL), ["PEPE", *mm.MODES.values()]),
    "modes, no triggers": (lambda: mm.modes(replace(FULL, trigger_orders=False)), ["PEPE", "Reverse Grid"]),
    "margin": (lambda: margin(FULL), ["$1,240.50", "$45", "7x", "$211", "−$1.80", "$40", "$939"]),
    "margin too little": (lambda: margin(free=1, largest=1), ["$1.00", "$40", "BTC"]),
    "leverage": (lambda: mm.leverage(SETUP, highest=40), ["5x", "$100", "$500", "40"]),
    "leverage limited": (lambda: mm.leverage(FULL, highest=None), ["PEPE", "$211"]),
    "stop_loss": (lambda: mm.stop_loss(FULL), ["4%", "$45", "−$1.80", "0.1", "100"]),
    "stop_loss off": (lambda: mm.stop_loss(replace(SETUP, stop_pct=0)), ["−$10.00"]),
    "stop_loss bare": (lambda: mm.stop_loss(replace(FULL, stop_pct=0, safety_pct=0)), ["100"]),
    "advanced": (lambda: advanced(FULL), ["0.3%", "+$3.60", "5h", "$150"]),
    "advanced dynamic": (lambda: advanced(DYNAMIC), ["4", "$125", "$150", "$500"]),
    "order_count": (lambda: mm.order_count(replace(FULL, count=5, order_size=42.2, count_chosen=5), most=12),
                    ["5", "$42.20", "12"]),
    "order_count capped": (lambda: mm.order_count(replace(REVERSE, count=12, order_size=40.25, count_chosen=20), most=12),
                           ["12", "$40.25", "20"]),
    "order_count dynamic": (lambda: mm.order_count(replace(DYNAMIC, trend_waits=True), most=None), ["4", "$125"]),
    "order_count one": (lambda: mm.order_count(SETUP, most=1), ["$250"]),
    "order_count too small": (lambda: mm.order_count(replace(SETUP, order_size=50, smallest_order=100), most=0), ["$50", "$100"]),
    "order_count too small each way": (lambda: mm.order_count(replace(REVERSE, order_size=50, smallest_order=100), most=0),
                                       ["$50", "$100"]),
    "stop_loss running": (lambda: mm.stop_loss(FULL, running=True), ["4%", "$45", "−$1.80"]),
    "take_profit running": (lambda: mm.take_profit(FULL, running=True), ["8%", "$45", "+$3.60"]),
    "take_profit off": (lambda: mm.take_profit(SETUP), ["100"]),
    "order_gap": (lambda: mm.order_gap(FULL, smallest=0.15), ["0.3%", "0.15", "2"]),
    "take_profit": (lambda: mm.take_profit(FULL), ["8%", "$45", "+$3.60", "0.1", "100"]),
    "time_limit": (lambda: mm.time_limit(FULL), ["5h", "240"]),
    "review": (lambda: review(FULL, changed=True),
               ["Reverse Grid", "PEPE", "Testnet", "$45", "7x", "$211", "−$1.80", "+$3.60", "5h", "0.3%", "0.02%", "0.04%"]),
    "review dynamic": (lambda: review(replace(DYNAMIC, count_chosen=4, gap_pct=0.2, trend_gap_pct=0.5)),
                       ["4", "$125", "$120.75", "0.2%", "0.5%"]),
    "review limited": (lambda: review(replace(REVERSE, count_chosen=4)), ["4", "$120.75"]),
    "review waits": (lambda: review(replace(DYNAMIC, trend_waits=True, count_chosen=4)), ["4", "$125", "Reverse Grid"]),
    "review safety": (lambda: review(replace(SETUP, stop_pct=0)), ["−$10.00"]),
    "review bare": (lambda: review(replace(SETUP, stop_pct=0, safety_pct=0)), ["$100"]),
    "starting": (lambda: mm.starting(FULL), ["Reverse Grid", "PEPE", "Testnet", "🟡"]),
    "refuse_balance": (refusal, ["$132", "$60.00", "$45", "$225", "−$2.25"]),
    "refuse_balance each way": (lambda: refusal(replace(FULL, stop_pct=0)), ["$132", "$60.00", "$45", "$225", "Testnet"]),
    "refuse_balance none": (lambda: refusal(fits=None), ["BTC"]),
    "refuse_small_margin": (lambda: mm.refuse_small_margin(FULL, smallest=60, smallest_order=100), ["$45", "7x", "$60", "$100"]),
    "refuse_running": (lambda: mm.refuse_running(network="testnet", bot="Volume", coin="PEPE"), ["Volume", "PEPE", "Testnet"]),
    "refuse_running stopping": (lambda: mm.refuse_running(network="testnet", bot="Volume", coin="PEPE", stopping=True), ["Volume", "PEPE"]),
    "refuse_position": (lambda: mm.refuse_position(FULL, is_long=False, size=12, value=34), ["12 PEPE", "$34.00"]),
    "refuse_orders": (lambda: mm.refuse_orders(FULL, count=3), ["PEPE", "3"]),
    "refuse_leverage": (lambda: mm.refuse_leverage(FULL, safe_leverage=3, safe_stop_pct=2.5), ["7x", "3x", "2.5%"]),
    "refuse_leverage no stop": (lambda: mm.refuse_leverage(replace(FULL, stop_pct=0), safe_leverage=3), ["7x", "3x"]),
    "refuse_tight_stop": (lambda: mm.refuse_tight_stop(FULL, first_fees=2, works_from_pct=6), ["−$1.80", "$2.00", "6%"]),
    "refuse_reverse_grid": (lambda: mm.refuse_reverse_grid(FULL), ["PEPE", "Reverse Grid"]),
    "refuse_unread": (lambda: mm.refuse_unread(FULL), ["Testnet"]),
}


def _everything(screen) -> str:
    return screen.plain + "\n" + "\n".join(b.text for row in screen.keyboard.inline_keyboard for b in row)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", EVERY)
def test_every_screen_keeps_its_values_in_every_language(name, lang):
    build, values = EVERY[name]
    with language_context(lang):
        shown = _everything(build())
    assert not [v for v in values if v not in shown]
    assert "{" not in shown and "**" not in shown


FORBIDDEN = ("·", "|", "<blockquote", "🟢", "⚪", "Mainnet")


def _on(network: str, build):
    """The same screen drawn for ``network``, whatever network the sample was written for."""
    import inspect
    from unittest import mock

    def moved(function):
        def call(*args, **named):
            args = tuple(replace(a, network=network) if isinstance(a, mm.Setup) else a for a in args)
            return function(*args, **({**named, "network": network} if "network" in named else named))
        return call

    drawn = {n: moved(f) for n, f in vars(mm).items()
             if inspect.isfunction(f) and f.__module__ == mm.__name__ and not n.startswith("_")}
    with mock.patch.multiple(mm, **drawn):
        return build()


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
@pytest.mark.parametrize("name", EVERY)
def test_no_screen_carries_a_separator_a_quote_block_a_status_dot_or_the_word_mainnet(name, network, lang):
    with language_context(lang):
        screen = _on(network, EVERY[name][0])
    labels = [b.text for row in screen.keyboard.inline_keyboard for b in row]
    for shown in (screen.text, screen.plain, *labels):
        assert not [bad for bad in FORBIDDEN if bad in shown], shown
    if name == "unread":  # drawn when the network itself could not be read
        return
    lines = screen.text.split("\n")
    if name.startswith("with_note"):
        lines = lines[2:]  # the note and an empty line stand above the screen
    if network == "testnet":
        assert lines[1] == "Testnet", screen.text
    else:
        assert "Testnet" not in screen.text and not [label for label in labels if "Testnet" in label]
        with language_context(lang):
            real = mm.kit.word("Start with real money")
        if name.startswith("review"):  # real money is said on the green button, by its exact action
            assert actions(screen)[real].startswith("x:mm:go:m:") and f"{real} {{green}}" in buttons_of(screen)


@pytest.mark.parametrize("name", EVERY)
def test_one_bold_element_per_screen_and_it_is_the_first_line(name):
    screen = EVERY[name][0]()
    lines = screen.text.split("\n")
    if name.startswith("with_note"):
        lines = lines[2:]
    assert screen.text.count("<b>") == 1 and "<b>" in lines[0] and lines[0].endswith("</b>")


def test_every_screen_is_covered_and_every_button_leads_somewhere():
    import inspect

    screens = {n for n, f in vars(mm).items() if inspect.isfunction(f) and f.__module__ == mm.__name__
               and f.__annotations__.get("return") == "Screen"}
    assert screens == {n.split()[0].rstrip(",") for n in EVERY}
    known = {mm.HOME, mm.OPEN_BOT, mm.ORDERS}
    for build, _ in EVERY.values():
        for action in actions(build()).values():
            assert action in known or action.startswith(("x:mm", "x:tr:pos:", "https://")), action


def test_no_sentence_is_left_unused():
    import ast
    from pathlib import Path

    from src.nadobro.screens.words.market_maker import WORDS

    used = {n.value for n in ast.walk(ast.parse(Path(mm.__file__).read_text(encoding="utf-8")))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert not set(WORDS) - used


def test_the_margin_range_never_runs_backwards():
    assert text_of(margin(smallest=40.5, largest=40.7)).endswith("Tap one, or type $40.50 to $40.70.")


def test_view_position_opens_the_market_and_network_of_the_refusal():
    screen = mm.refuse_position(replace(SETUP, network="testnet"), is_long=False, size=-0.5, value=-3)
    assert actions(screen)["View position"] == "x:tr:pos:t:BTC"


@pytest.mark.parametrize("minutes, shown", [(1530, "25h 30m"), (1500, "1d 1h"), (1440, "1d"), (90, "1h 30m")])
def test_a_time_limit_is_shown_exactly(minutes, shown):
    assert f"Time limit: {shown}" in " ".join(buttons_of(advanced(replace(MID, minutes=minutes))))
    assert f"Time limit  {shown}" in text_of(advanced(replace(MID, minutes=minutes))).split("\n")
    # On the review, where it is agreed to, the limit says what it does.
    assert f"Time limit  {shown}, then it closes" in text_of(review(replace(MID, minutes=minutes))).split("\n")
