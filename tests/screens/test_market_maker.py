"""The Market Maker screens: as approved, and honest when the facts differ from the samples."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import market_maker as mm
from tests.screens.approved import APPROVED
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


# ── as approved ─────────────────────────────────────────────────

@pytest.mark.parametrize("sid, build", [
    ("mm", card), ("mode", lambda: mm.modes(SETUP)), ("margin", margin), ("advanced", advanced),
    ("review", review), ("refusal", refusal),
])
def test_the_approved_screens_come_out_word_for_word(sid, build):
    screen = build()
    # Corrected: Reverse Grid sets its first orders at the start, it does not wait.
    approved = APPROVED[sid][0].replace("Waits until it does", "Sets its first orders at once")
    # Corrected: at $150 it adds no more orders, but the ones already on Nado can still fill.
    approved = approved.replace("|Holds at most  about **$150**", "|Stops adding at  about **$150**\n"
                                "|If every order fills first  up to **$500**")
    # The plan lists the number of orders here too; the drawing left it out.
    approved = approved.replace("|Order gap  **automatic**", "|Orders  **automatic**, 2 of $250\n|Order gap  **automatic**")
    assert text_of(screen) == approved
    assert buttons_of(screen) == [b.replace("Order gap: Auto", "Orders: Auto|Order gap: Auto") for b in APPROVED[sid][1]]


# ── the start card ──────────────────────────────────────────────

def first_line(screen) -> str:
    return text_of(screen).split("\n")[0]


@pytest.mark.parametrize("s, line", [
    (MID, "**$500 in orders each way, stop loss −$5.00**"),
    (REVERSE, "**$483 in orders each way, stop loss −$5.00**"),
    (replace(SETUP, stop_pct=0), "**$500 in orders, stops at about −$10.00**"),
    (replace(MID, stop_pct=0), "**$500 in orders each way, stops at about −$10.00**"),
    (replace(SETUP, stop_pct=20), "**$500 in orders, stop loss −$20.00**"),
    (replace(SETUP, stop_pct=20, safety_pct=0), "**$500 in orders, stop loss −$20.00**"),
    (replace(SETUP, stop_pct=0, safety_pct=0), "**$500 in orders, no stop loss**"),
    (replace(MID, stop_pct=0, safety_pct=0), "**$500 in orders each way, no stop loss**"),
    (replace(SETUP, orders=None), "**The figures for BTC are loading**"),
    (replace(SETUP, stop_pct=None), "**The figures for BTC are loading**"),
    (replace(SETUP, safety_pct=None), "**The figures for BTC are loading**"),
])
def test_the_first_line_says_what_really_ends_the_run(s, line):
    assert first_line(card(s)) == line


def test_each_mode_says_when_it_earns_and_when_it_loses():
    texts = {text_of(card(s)).split("\n\n")[1] for s in (SETUP, MID, REVERSE, DYNAMIC)}
    assert len(texts) == 4 and all("It loses when" in t for t in texts)
    assert "runs only as Grid" in text_of(card(replace(DYNAMIC, trigger_orders=False)))
    assert "Reverse Grid" not in text_of(card(replace(DYNAMIC, trigger_orders=False)))


def test_reverse_grid_says_that_the_stop_loss_limits_the_orders():
    assert "Your stop loss limits the order size" in text_of(card(REVERSE))
    assert "Your stop loss limits" not in text_of(card(replace(REVERSE, stop_limits_orders=False)))


def test_the_users_own_stop_loss_replaces_the_safety_limit():
    wide = replace(SETUP, stop_pct=20)
    for screen in (card(wide), margin(wide), review(wide), mm.stop_loss(wide)):
        assert "−$20.00" in text_of(screen) and "−$10.00" not in text_of(screen)
        assert "safety limit" not in text_of(screen)


def test_the_moved_numbers_are_announced_above_the_card():
    notice = "All modes now use one set of numbers. We kept your last ones. Please check them."
    assert text_of(card(moved=True)).split("\n\n")[1] == notice and notice not in text_of(card())


def test_unknown_figures_on_the_card_are_loading_never_zero():
    text = text_of(card(replace(SETUP, margin=None, orders=None), needs=None, free=None, price=None))
    assert "$0" not in text and "|Needs  **loading**" in text and "|Free to use  **loading**" in text
    assert text.endswith("_Updated 11:12_")
    assert "Updated" not in text_of(card(updated_at=None)) and "$100,000" not in text_of(card(updated_at=None))


def test_small_prices_long_names_and_long_modes_stay_readable():
    s = replace(REVERSE, coin="1000SHIBINU", network="testnet")
    screen = card(s, price=0.00001234)
    assert "_1000SHIBINU $0.00001234 · updated 11:12_" in text_of(screen)
    assert buttons_of(screen)[:2] == ["Market: 1000SHIBINU", "Mode: Reverse Grid"]
    assert "Testnet" in text_of(screen) and "Mainnet" not in text_of(screen)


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
    assert "cannot run on WTI" in text_of(screen) and "runs only as Grid on WTI" in text_of(screen)


def test_margin_offers_only_amounts_that_can_start():
    assert buttons_of(margin(largest=260)) == ["$50|✓ $100", "$250", "Back"]
    assert buttons_of(margin(smallest=60, largest=100.4)) == ["✓ $100", "Back"]
    assert "from $60 to $100." in text_of(margin(smallest=60, largest=100.4))


def test_margin_without_enough_free_leads_to_adding_funds():
    screen = margin(free=30, smallest=40, largest=22.7)
    assert "The smallest margin on BTC is $40. You have too little free for it." in text_of(screen)
    assert buttons_of(screen) == ["Add funds on Nado {blue}", "Back"]


def test_margin_with_unknown_figures():
    text = text_of(margin(replace(SETUP, orders=None), free=None, smallest=None, largest=None))
    assert text.startswith("**How much may the bot use?**") and "up to **loading** in orders" in text
    assert text.endswith("Tap an amount, or type one.") and "$0" not in text


def test_margin_in_reverse_grid_names_the_limit():
    assert "|$100 at 5x  up to **$483** each way, limited by your stop loss" in text_of(margin(REVERSE))
    assert "|$100 at 5x  up to **$500** in orders each way" in text_of(margin(MID))


def test_leverage():
    screen = mm.leverage(SETUP, highest=50)
    text = text_of(screen)
    assert "|At 5x, $100 trades as **$500**. Gains, losses and fees grow with it" in text
    assert "|Stop loss  **−$5.00**, the same at any leverage" in text and "from 1 to 50." in text
    assert buttons_of(screen) == ["1x|2x|3x|✓ 5x", "10x|20x|50x", "Back"]
    assert buttons_of(mm.leverage(SETUP, highest=25))[1] == "10x|20x|25x"
    assert "More leverage does not raise that" in text_of(mm.leverage(REVERSE, highest=50))
    assert "trades as" not in text_of(mm.leverage(REVERSE, highest=50))
    unknown = mm.leverage(SETUP, highest=None)
    assert "is loading" in text_of(unknown) and "10x" not in buttons_of(unknown)[0]


def test_stop_loss():
    screen = mm.stop_loss(SETUP)
    assert "|At 5% of your $100 margin  **−$5.00** after fees" in text_of(screen)
    assert "from 0.1% to 100%." in text_of(screen)
    assert buttons_of(screen) == ["2%|✓ 5%|10%", "Turn stop loss off", "Back"]


def test_a_stop_loss_that_is_off_names_the_safety_limit():
    screen = mm.stop_loss(replace(SETUP, stop_pct=0))
    text = text_of(screen)
    assert "|Stop loss  **off**. The safety limit stops the bot at about −$10.00" in text
    assert "The safety limit applies while your stop loss is off. At a loss of 10% of your margin" in text
    assert "✓ Turn stop loss off" in buttons_of(screen)
    bare = text_of(mm.stop_loss(replace(SETUP, stop_pct=0, safety_pct=0)))
    assert "safety limit" not in bare and "you can lose more than your $100 margin" in bare and "to 100%." in bare
    assert "**loading** now" in text_of(mm.stop_loss(replace(SETUP, stop_pct=None)))


# ── Advanced ────────────────────────────────────────────────────

def test_advanced_shows_what_was_changed():
    s = replace(DYNAMIC, gap_pct=0.2, profit_pct=5, minutes=1440)
    text = text_of(advanced(s))
    assert "|Order gap  **0.2%**, set by you" in text and "|Take profit  **+$5.00** after fees" in text
    assert "|Time limit  **1d**, then it closes its position" in text
    assert buttons_of(advanced(s)) == ["Orders: Auto|Order gap: 0.2%", "Take profit: 5%|Time limit: 1d", "Back"]


def test_a_gap_below_the_smallest_shows_the_one_that_runs():
    assert "**0.068%**, the smallest here. You set 0.05%" in text_of(advanced(replace(SETUP, gap_pct=0.05)))


@pytest.mark.parametrize("s, adding, holds, lines", [
    (SETUP, 150, 500, ["|Stops adding at  about **$150**", "|If every order fills first  up to **$500**"]),
    (MID, 150, 500, ["|Stops adding at  about **$150**", "|If every order fills first  up to **$500**"]),
    (REVERSE, 0, 483, ["|Holds at most  about **$483**"]),          # it adds as long as the move goes on
    (DYNAMIC, 150, 500, ["|Stops adding at  about **$150**, except while the price runs one way",
                         "|If every order fills first  up to **$500**"]),
    (replace(DYNAMIC, trend_waits=True), 150, 500, ["|Stops adding at  about **$150**",
                                                    "|If every order fills first  up to **$500**"]),
    (SETUP, 150, 150, ["|Holds at most  about **$150**"]),
    (SETUP, None, 500, ["|Holds at most  **loading**"]),
])
def test_what_the_bot_holds_at_most_is_never_less_than_it_can(s, adding, holds, lines):
    text = text_of(advanced(s, stops_adding_at=adding, holds_at_most=holds))
    assert text.split("**off**\n")[-1].split("\n") == lines


def test_the_number_of_orders():
    page = mm.order_count(SETUP, most=5)
    assert text_of(page).startswith("**How many orders should the bot place?**\nOrders · Market Maker, Grid · Mainnet")
    assert "|Orders  **automatic**, 2 of $250\n|$100 at 5x  up to **$500** in orders" in text_of(page)
    assert text_of(page).endswith("Tap one, or type a number from 1 to 5.")
    assert buttons_of(page) == ["✓ Auto", "2|4", "Back"]
    assert actions(page)["4"] == "x:mm:orders:4" and actions(page)["✓ Auto"] == "x:mm:orders:0"
    chosen = mm.order_count(replace(REVERSE, count_chosen=4), most=12)
    assert "|Orders  **4** of $120.75 each way, set by you" in text_of(chosen)
    assert buttons_of(chosen) == ["Auto", "2|✓ 4|6|8", "10|12", "Back"]
    assert text_of(mm.order_count(SETUP, most=None)).endswith("Tap one, or type a number.")
    one = mm.order_count(SETUP, most=1)
    assert text_of(one).endswith("Your margin is enough for one order only.") and buttons_of(one) == ["✓ Auto", "1", "Back"]
    assert actions(one)["1"] == "x:mm:orders:1"


@pytest.mark.parametrize("s, line", [
    (replace(REVERSE, count=12, order_size=41.67, count_chosen=20), "|Orders  **12** of $41.67 each way, too small. Nado takes $100 or more"),
    (replace(REVERSE, count=4, order_size=31.25), "|Orders  **4** of $31.25 each way, too small. Nado takes $100 or more"),
    (replace(SETUP, count=1, order_size=50), "|Orders  **1** of $50, too small. Nado takes $100 or more"),
])
def test_orders_that_nado_refuses_are_never_shown_as_running(s, line):
    s = replace(s, smallest_order=100)
    for screen in (mm.order_count(s, most=0), advanced(s)):
        assert line in text_of(screen)
    page = mm.order_count(s, most=0)
    assert text_of(page).endswith("Your margin is too small for one order. Raise the margin or the leverage first.")
    assert buttons_of(page) in (["✓ Auto", "Back"], ["Auto", "Back"])
    assert "too small" not in text_of(advanced(replace(s, order_size=100)))


def test_a_refused_margin_leads_to_the_number_of_orders_that_was_chosen():
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=120))[1] == "Leverage: 5x|Back"
    chosen = mm.refuse_small_margin(replace(SETUP, count_chosen=20), smallest=120)
    assert buttons_of(chosen)[1:] == ["Leverage: 5x|Orders: 20", "Back"] and actions(chosen)["Orders: 20"] == "x:mm:orders"


def test_more_orders_than_the_mode_runs_are_never_shown_as_running():
    line = "|Orders  **12** of $41.67 each way, the most here. You set 20"
    s = replace(REVERSE, count=12, order_size=41.67, count_chosen=20)
    for screen in (mm.order_count(s, most=12), advanced(s), review(s)):
        assert line in text_of(screen)


def test_dynamic_grid_says_what_it_places_in_each_phase():
    chosen = text_of(review(replace(DYNAMIC, count=20, order_size=25, count_chosen=20, trend_count=12, trend_order_size=40)))
    assert "|Orders  **20** of $25, set by you\n|While the price runs one way  **12** of $40 each way" in chosen
    assert "|While the price runs one way  **4** of $120.75 each way" in text_of(mm.order_count(DYNAMIC, most=12))
    waits = text_of(mm.order_count(replace(DYNAMIC, trend_waits=True), most=12))
    assert "|While the price runs one way  **none**. They would be too small" in waits and "$120.75" not in waits
    assert "one way" not in text_of(mm.order_count(replace(DYNAMIC, trend_count=0), most=12))


@pytest.mark.parametrize("page", [mm.stop_loss, mm.take_profit])
def test_a_change_for_the_running_bot_is_announced(page):
    note = "A change here also applies to your running Market Maker at once, as a percent of the margin it started with."
    assert note in text_of(page(SETUP, running=True)) and note not in text_of(page(SETUP))


def test_advanced_with_unknown_figures():
    s = replace(SETUP, count=None, order_size=None, count_chosen=None, gap_pct=None, profit_pct=None, minutes=None)
    text = text_of(advanced(s, smallest_gap=None, stops_adding_at=None, holds_at_most=None))
    assert text.count("**loading**") == 5 and "off" not in text
    assert buttons_of(advanced(s)) == ["Orders: loading|Order gap: loading",
                                       "Take profit: loading", "Time limit: loading", "Back"]


def test_the_time_limit_ends_the_run_in_every_mode():
    # tests/strategy/test_rail_product_scope.py proves that the bot does what this says.
    for s in (SETUP, REVERSE, MID, DYNAMIC):
        assert "closes its position at the market price" in text_of(mm.time_limit(replace(s, minutes=60)))


def test_the_safety_limit_and_the_mode_names_match_the_bot():
    from src.nadobro.strategy.overlay_actuator import OVERLAY_DRAWDOWN_CAP_PCT, OVERLAY_STRATEGIES
    from src.nadobro.strategy.strategy_registry import MARKET_MAKING_STRATEGIES

    assert SETUP.safety_pct == OVERLAY_DRAWDOWN_CAP_PCT and set(OVERLAY_STRATEGIES) == set(mm.MODES)
    assert set(MARKET_MAKING_STRATEGIES) == set(mm.MODES)


def test_the_pages_behind_advanced():
    gap = mm.order_gap(SETUP, smallest=0.15)
    assert buttons_of(gap) == ["✓ Auto", "0.2%|0.5%|1%", "Back"] and "from 0.15% to 2%." in text_of(gap)
    assert text_of(mm.order_gap(SETUP, smallest=None)).endswith("Tap one, or type a percent.")
    profit = mm.take_profit(replace(SETUP, profit_pct=20))
    assert buttons_of(profit) == ["Off", "5%|10%|✓ 20%|50%", "Back"] and "**+$20.00** after fees" in text_of(profit)
    limit = mm.time_limit(replace(SETUP, minutes=240))
    assert buttons_of(limit) == ["Off", "1h|✓ 4h|12h|1d", "Back"]


# ── review ──────────────────────────────────────────────────────

def test_testnet_is_test_money_with_its_own_button_and_no_nadobro_fee():
    screen = review(replace(SETUP, network="testnet"), nadobro_fee=0)
    text = text_of(screen)
    assert "· Testnet\nTest money" in text and "eal money" not in text and "Mainnet" not in text
    assert "|Fees  **0.02% to 0.04%** of each trade\n" in text
    assert buttons_of(screen) == ["Start on Testnet {green}", "Change"]
    assert actions(screen)["Start on Testnet"].startswith("x:mm:go:t:")


@pytest.mark.parametrize("s, title, orders", [
    (MID, "**Start a Mid on BTC?**", "up to $500 in orders each way"),
    (REVERSE, "**Start a Reverse Grid on BTC?**", "up to $483 each way, limited by your stop loss"),
    (DYNAMIC, "**Start a Dynamic Grid on BTC?**", "up to $500 in orders"),
])
def test_the_review_of_the_other_modes(s, title, orders):
    text = text_of(review(s))
    assert text.startswith(title) and f"|Margin  **$100** at 5x, {orders}\n" in text and "It loses when" in text


def test_the_review_shows_every_choice_that_is_on():
    text = text_of(review(replace(MID, gap_pct=0.2, profit_pct=3, minutes=120, count_chosen=2)))
    for line in ("|Orders  **2** of $250 each way, set by you", "|Order gap  **0.2%**, set by you", "|Take profit  **+$3.00** after fees",
                 "|Time limit  **2h**, then it closes its position"):
        assert line in text


def test_the_review_without_a_stop_loss():
    off = text_of(review(replace(SETUP, stop_pct=0)))
    assert "At the safety limit" in off and "lose more than $10.00" in off and "At the stop loss" not in off
    bare = text_of(review(replace(SETUP, stop_pct=0, safety_pct=0)))
    assert "Nothing stops the bot at a loss" in bare and "more than your $100 margin" in bare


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
    assert "The numbers changed, so nothing was started." in text_of(review(changed=True))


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
    assert "It fits with $45 margin: up to $225 in orders each way." in off and "stop loss" not in off
    assert "each way, stop loss −$2.25." in text_of(refusal(MID))


def test_funds_are_added_on_the_right_network():
    assert actions(refusal())["Add funds on Nado"] == "https://app.nado.xyz"
    assert "testnet" in actions(refusal(replace(SETUP, network="testnet")))["Add funds on Nado"]


def test_a_position_refusal_follows_the_side():
    long = text_of(mm.refuse_position(SETUP, is_long=True, size=0.01, value=1000))
    short = text_of(mm.refuse_position(SETUP, is_long=False, size=-0.01, value=-1000))
    assert "|Open now  **0.01 BTC** long, $1,000.00" in long and "|Open now  **0.01 BTC** short, $1,000.00" in short
    assert "**loading** short, loading" in text_of(mm.refuse_position(SETUP, is_long=False, size=None, value=None))


def test_a_running_bot_and_one_that_is_still_stopping():
    running = mm.refuse_running(network="mainnet", bot="Volume", coin="BTC")
    stopping = mm.refuse_running(network="mainnet", bot="Volume", coin="BTC", stopping=True)
    assert text_of(running).startswith("**Volume is already running on BTC** · Mainnet")
    assert text_of(stopping).startswith("**Volume on BTC is still stopping** · Mainnet")
    assert buttons_of(running)[0] == "Open bot {blue}" and buttons_of(stopping)[0] == "Check again {blue}"


def test_the_other_refusals_offer_a_fix():
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=120))[0] == "Use $120 margin {blue}"
    assert buttons_of(mm.refuse_small_margin(SETUP, smallest=None))[0] == "Margin: $100 {blue}"
    assert buttons_of(mm.refuse_tight_stop(SETUP, first_fees=0.3, works_from_pct=0.5))[0] == "Use a 0.5% stop loss {blue}"
    assert first_line(mm.refuse_leverage(replace(SETUP, stop_pct=0), safe_leverage=20)) == "**5x needs a stop loss** · Mainnet"
    assert "too much for this stop loss" in first_line(mm.refuse_leverage(SETUP, safe_leverage=20))
    assert "Orders on Nado" not in text_of(mm.refuse_orders(SETUP, count=None))


# ── every function, every language ──────────────────────────────

FULL = replace(REVERSE, network="testnet", coin="PEPE", margin=45, leverage=7, stop_pct=4, orders=211, gap_pct=0.3,
               profit_pct=8, minutes=300)
EVERY = {
    "start_card": (lambda: card(FULL, price=0.0000123), ["PEPE", "$211", "−$1.80", "$132", "$87", "$1,240.50", "$0.0000123", "11:12"]),
    "start_card moved": (lambda: card(moved=True), ["$500"]),
    "with_note": (lambda: mm.with_note(margin(FULL), mm.outside("$7")), ["$7", "$45"]),
    "with_note not listed": (lambda: mm.with_note(mm.markets(FULL, coins=["BTC"]), mm.not_listed(FULL)), ["PEPE", "Testnet"]),
    "unread": (mm.unread, []),
    "start_card off": (lambda: card(replace(SETUP, stop_pct=0)), ["$500", "−$10.00"]),
    "start_card loading": (lambda: card(replace(SETUP, orders=None), needs=None), ["BTC"]),
    "start_card dynamic": (lambda: card(DYNAMIC), ["Dynamic Grid", "Reverse Grid"]),
    "start_card dynamic, no triggers": (lambda: card(replace(DYNAMIC, trigger_orders=False)), ["BTC"]),
    "markets": (lambda: mm.markets(FULL, coins=["PEPE"] * 30, page_number=1), ["PEPE", "2", "3"]),
    "markets loading": (lambda: mm.markets(FULL, coins=None), ["Testnet"]),
    "modes": (lambda: mm.modes(FULL), ["PEPE", *mm.MODES.values()]),
    "modes, no triggers": (lambda: mm.modes(replace(FULL, trigger_orders=False)), ["PEPE", "Reverse Grid"]),
    "margin": (lambda: margin(FULL), ["$1,240.50", "$45", "7x", "$211", "4%", "−$1.80", "$40", "$939"]),
    "margin too little": (lambda: margin(free=1, largest=1), ["$1.00", "$40", "BTC"]),
    "leverage": (lambda: mm.leverage(SETUP, highest=40), ["5x", "$100", "$500", "−$5.00", "40"]),
    "leverage limited": (lambda: mm.leverage(FULL, highest=None), ["PEPE", "$211", "−$1.80"]),
    "stop_loss": (lambda: mm.stop_loss(FULL), ["4%", "$45", "−$1.80", "0.1%", "100%"]),
    "stop_loss off": (lambda: mm.stop_loss(replace(SETUP, stop_pct=0)), ["−$10.00", "10%"]),
    "advanced": (lambda: advanced(FULL), ["0.3%", "+$3.60", "5h", "$150"]),
    "advanced dynamic": (lambda: advanced(DYNAMIC), ["4", "$125", "$150", "$500"]),
    "order_count": (lambda: mm.order_count(replace(FULL, count=5, order_size=42.2, count_chosen=5), most=12),
                    ["5", "$42.20", "$45", "7x", "$211", "12"]),
    "order_count capped": (lambda: mm.order_count(replace(REVERSE, count=12, order_size=40.25, count_chosen=20), most=12),
                           ["12", "$40.25", "20"]),
    "order_count dynamic": (lambda: mm.order_count(replace(DYNAMIC, trend_waits=True), most=None), ["4", "$125"]),
    "order_count one": (lambda: mm.order_count(SETUP, most=1), ["$250"]),
    "order_count too small": (lambda: mm.order_count(replace(SETUP, order_size=50, smallest_order=100), most=0), ["$50", "$100"]),
    "order_count too small each way": (lambda: mm.order_count(replace(REVERSE, order_size=50, smallest_order=100), most=0),
                                       ["$50", "$100"]),
    "stop_loss running": (lambda: mm.stop_loss(FULL, running=True), ["4%"]),
    "take_profit running": (lambda: mm.take_profit(FULL, running=True), ["100%"]),
    "order_gap": (lambda: mm.order_gap(FULL, smallest=0.15), ["0.3%", "0.15%", "2%"]),
    "take_profit": (lambda: mm.take_profit(FULL), ["+$3.60", "100%"]),
    "time_limit": (lambda: mm.time_limit(FULL), ["5h", "240", "Reverse Grid"]),
    "review": (lambda: review(FULL, changed=True),
               ["PEPE", "Testnet", "$45", "7x", "$211", "−$1.80", "+$3.60", "5h", "0.3%", "0.02%", "0.04%", "0.01%", "$1.80", "11:20"]),
    "review safety": (lambda: review(replace(SETUP, stop_pct=0)), ["−$10.00", "$10.00"]),
    "review bare": (lambda: review(replace(SETUP, stop_pct=0, safety_pct=0)), ["$100"]),
    "starting": (lambda: mm.starting(FULL), ["Reverse Grid", "PEPE", "Testnet", "🟡"]),
    "refuse_balance": (refusal, ["$132", "$100", "$32", "$60.00", "$45", "$225", "−$2.25"]),
    "refuse_balance none": (lambda: refusal(fits=None), ["BTC"]),
    "refuse_small_margin": (lambda: mm.refuse_small_margin(FULL, smallest=60, smallest_order=100), ["$45", "7x", "$60", "$100"]),
    "refuse_running": (lambda: mm.refuse_running(network="testnet", bot="Volume", coin="PEPE"), ["Volume", "PEPE", "Testnet"]),
    "refuse_running stopping": (lambda: mm.refuse_running(network="testnet", bot="Volume", coin="PEPE", stopping=True), ["Volume", "PEPE"]),
    "refuse_position": (lambda: mm.refuse_position(FULL, is_long=False, size=12, value=34), ["12 PEPE", "$34.00"]),
    "refuse_orders": (lambda: mm.refuse_orders(FULL, count=3), ["PEPE", "3"]),
    "refuse_leverage": (lambda: mm.refuse_leverage(FULL, safe_leverage=3, safe_stop_pct=2.5), ["7x", "3x", "2.5%"]),
    "refuse_tight_stop": (lambda: mm.refuse_tight_stop(FULL, first_fees=2, works_from_pct=6), ["−$1.80", "$2.00", "6%"]),
    "refuse_reverse_grid": (lambda: mm.refuse_reverse_grid(FULL), ["PEPE", "Reverse Grid"]),
    "refuse_unread": (lambda: mm.refuse_unread(FULL), ["PEPE", "Testnet"]),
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


def test_the_price_of_a_small_coin_keeps_its_decimals():
    assert "BTC $2.1234 · updated" in text_of(card(price=2.1234)) and "BTC $0.5123 ·" in text_of(card(price=0.5123))


def test_the_margin_range_never_runs_backwards():
    assert "from $40.50 to $40.70." in text_of(margin(smallest=40.5, largest=40.7))


def test_view_position_opens_the_market_and_network_of_the_refusal():
    screen = mm.refuse_position(replace(SETUP, network="testnet"), is_long=False, size=-0.5, value=-3)
    assert actions(screen)["View position"] == "x:tr:pos:t:BTC"


@pytest.mark.parametrize("minutes, shown", [(1530, "25h 30m"), (1500, "1d 1h"), (1440, "1d"), (90, "1h 30m")])
def test_a_time_limit_is_shown_exactly(minutes, shown):
    assert f"Time limit: {shown}" in " ".join(buttons_of(advanced(replace(MID, minutes=minutes))))
    assert f"Time limit  **{shown}**" in text_of(advanced(replace(MID, minutes=minutes)))
