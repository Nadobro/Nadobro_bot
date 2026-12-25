"""Home, the running bot and stopping it: the short text, and the states that were not drawn."""
from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import daily, kit
from src.nadobro.screens.daily import Alert, CopyRun, Position, Run
from src.nadobro.screens.words import daily as words
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
NETWORKS = ("mainnet", "testnet")
AT = 1798122720  # 14:32 UTC
FRESH = {"updated_at": AT, "now": AT + 30}
M = {"network": "mainnet"}
T = {"network": "testnet"}

GRID = Run("Market Maker", "BTC", "Grid", run_id=312, result=1.42, stop_loss=5, stop_pct=5, size=0.0012,
           value=120, orders=4, volume=2560, fees=0.64, seconds=3 * 3600 + 720)
REVERSE = Run("Market Maker", "BTC", "Reverse Grid", run_id=313, state="waiting", result=0, stop_loss=5,
              stop_pct=5, size=0, value=0, orders=0, volume=0, fees=0, seconds=24 * 60)
SHORT = replace(GRID, size=-0.0012, result=-2.5)
OWN = (Position("ETH", True, 10, True), Position("SOL", False, -4, False))
REASONS = ("revgrid_chop", "trending_up", "trending_down", "breakout", "expansion", "venue_unreadable",
           "venue_residual", "venue_foreign_position", "venue_min_notional", "stop_budget_too_tight",
           "venue_position_changed", "venue_rejected_triggers", "venue_cancel_pending", "", "something_new")
REFUSALS = (daily.POSITION_OPEN, daily.ORDERS_OPEN, daily.BOT_RUNNING, daily.START_IN_PROGRESS,
            daily.RESTARTING, daily.NADO_SILENT, daily.PAUSED, "")

RUN_BUTTONS = ["Stop loss: 5%|Trades", "Stop bot {red}", "Refresh|Home"]
HOME_BUTTONS = ["Open bot {blue}|Stop bot {red}", "ETH +$10.00|SOL: set stop loss", "Trade|Portfolio",
                "Other bots|More", "Refresh"]

# The exact text and button rows, in the notation of tests/screens/design.py.
EXPECTED = {
    "home_running": ("""**$1,247.32**

Market Maker, BTC Grid  **+$1.42** after fees

ETH long  +$10.00
SOL short  −$4.00, no stop loss""", HOME_BUTTONS),
    "home_testnet": ("""**$1,247.32**
Testnet

Market Maker, BTC Grid  **+$1.42** after fees

ETH long  +$10.00
SOL short  −$4.00, no stop loss""", HOME_BUTTONS),
    "home_old": ("""**$1,247.32**
🟡 Waiting for Nado, figures from 14:28

Market Maker, BTC Grid  **+$1.42** after fees

ETH long  +$10.00
SOL short  −$4.00, no stop loss""", HOME_BUTTONS),
    "running": ("""**+$1.42** after fees
BTC Grid, running 3h 12m

−$5.00 ──────────┼──●

Holding  0.0012 BTC long
Open orders  4""", RUN_BUTTONS),
    "running_testnet": ("""**−$2.50** after fees
Testnet
BTC Grid, running 3h 12m

−$5.00 ────●─────┼

Holding  0.0012 BTC short
Open orders  4""", RUN_BUTTONS),
    "slow": ("""**+$1.42** after fees
BTC Grid
🟡 Waiting for Nado, figures from 14:28

Stop loss  −$5.00
Holding  0.0012 BTC long
Open orders  4""", RUN_BUTTONS),
    "waiting": ("""**$0.00** after fees
BTC Reverse Grid, waiting 24m
🟡 No trend, so no orders yet

Stop loss  −$5.00
Holding  nothing""", RUN_BUTTONS),
    "starting": ("""**Placing the first orders**
Testnet
🟡 BTC Grid is starting""", ["Home"]),
    "refused": ("""**Nothing was started**
A BTC position is already open. Close it first.""", ["View position {blue}", "Change|Home"]),
    "stop": ("""**Stop Market Maker?**

Cancels  all its BTC orders
Closes  0.0012 BTC, about $120.00
You end at  about **+$1.37** after fees""", ["Stop and close {red}", "Keep running"]),
    "stopping": ("""**Closing 0.0012 BTC**
🟡 BTC Grid is stopping""", ["Home"]),
    "still_running": ("""**Market Maker is still running**
The stop failed. Nothing was cancelled or closed.""", ["Stop bot {red}", "Refresh|Home"]),
    "not_read": ("""**Your account could not be read**
Nothing was changed. A bot may still be running.""", ["Refresh"]),
    "stop_all_unread": ("""**It is not confirmed that your bots have stopped**
🔴 Check your positions on Mainnet and Testnet, or send /stop_all again.""", ["Portfolio|Home"]),
}


def running(run=GRID, **kw):
    return daily.running(run, **{**M, **FRESH, **kw})


def waiting(run=REVERSE, reason="revgrid_chop", **kw):
    return daily.waiting(run, reason, **{**M, **FRESH, **kw})


def review(run=GRID, **kw):
    return daily.stop_review(run, **{**M, **FRESH, "end_result": 1.37, "others": ("ETH", "SOL"), **kw})


def home(**kw):
    return daily.home(**{**M, **FRESH, "balance": 1247.32, "bot": GRID, "positions": OWN, **kw})


def refused(reason=daily.POSITION_OPEN, **kw):
    return daily.start_refused(GRID, reason, **{**M, "setup": "x:mm", "running_bot": "Volume", **kw})


def actions(screen):
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row}


# ── the exact screens ───────────────────────────────────────────

@pytest.mark.parametrize("sid, screen", [
    ("home_running", home),
    ("home_testnet", lambda: home(**T)),
    ("home_old", lambda: home(updated_at=AT - 240, now=AT)),
    ("running", running),
    ("running_testnet", lambda: running(SHORT, **T)),
    ("slow", lambda: running(updated_at=AT - 240, now=AT)),
    ("waiting", waiting),
    ("starting", lambda: daily.starting(GRID, **T)),
    ("refused", refused),
    ("stop", review),
    ("stopping", lambda: daily.stopping(GRID, **M)),
    ("still_running", lambda: daily.still_running(GRID, **M)),
    ("not_read", daily.not_read),
    ("stop_all_unread", daily.stop_all_unread),
])
def test_the_screen_is_the_expected_one(sid, screen):
    s = screen()
    assert text_of(s) == EXPECTED[sid][0]
    assert buttons_of(s) == EXPECTED[sid][1]


# ── the running bot ─────────────────────────────────────────────

def test_a_loss_and_a_short_are_shown_as_such():
    text = text_of(running(SHORT))
    assert text.startswith("**−$2.50** after fees\nBTC Grid, running 3h 12m")
    assert "\n\n−$5.00 ────●─────┼\n\n" in text
    assert "Holding  0.0012 BTC short" in text


def test_the_distance_to_the_stop_loss_is_drawn_once_and_not_repeated_in_words():
    text = text_of(running())
    assert text.count("−$5.00") == 1 and "away" not in text and "Stop loss" not in text


def test_a_run_past_its_stop_loss_says_it_is_reached():
    text = text_of(running(replace(GRID, result=-5.3)))
    assert "−$5.00 ●─────────┼\nStop loss reached" in text and "away" not in text
    assert "**−$5.30** after fees, stop loss reached" in text_of(home(bot=replace(GRID, result=-5.3)))


def test_the_stop_loss_is_reached_by_the_figures_as_they_are_shown():
    assert "reached" not in text_of(running(replace(GRID, result=-4.994, stop_loss=5.004)))
    assert "Stop loss reached" in text_of(running(replace(GRID, result=-4.996, stop_loss=5.004)))


def test_a_run_without_a_stop_loss_says_so_and_offers_one():
    s = running(replace(GRID, stop_loss=0, stop_pct=None))
    assert "\n\nNo stop loss\n\n" in text_of(s) and "┼" not in text_of(s)
    assert buttons_of(s)[0] == "Set a stop loss|Trades"
    assert "**+$1.42** after fees, no stop loss" in text_of(home(bot=replace(GRID, stop_loss=0)))


def test_a_bot_that_holds_nothing():
    assert "Holding  nothing" in text_of(running(replace(GRID, size=0, value=0)))


def test_unknown_figures_are_loading_and_never_zero_or_missing_protection():
    unknown = Run("Market Maker", "BTC", "Grid")
    for s in (running(unknown), waiting(unknown), running(unknown, updated_at=None)):
        text = text_of(s)
        assert "**Result loading**" in text and "Stop loss  loading" in text and "Holding  loading" in text
        assert "$" not in text and not re.search(r"\b0\b", text) and "nothing" not in text
        assert "No stop loss" not in text and "no stop loss" not in text and "┼" not in text
        assert "Stop loss: loading" in " ".join(buttons_of(s))
    assert text_of(running(unknown)).startswith("**Result loading**\nBTC Grid, running\n\n")
    assert "Open orders  loading" in text_of(running(unknown))


def test_a_stop_loss_whose_distance_is_not_known_is_still_named():
    text = text_of(running(replace(GRID, result=None)))
    assert "Stop loss  −$5.00" in text and "┼" not in text and "reached" not in text


def test_the_stop_loss_button_falls_back_to_dollars():
    assert buttons_of(running(replace(GRID, stop_pct=None)))[0] == "Stop loss: $5|Trades"


@pytest.mark.parametrize("age, old", [(120, False), (121, True)])
def test_only_figures_older_than_two_minutes_name_their_time(age, old):
    for s in (running(updated_at=AT, now=AT + age), waiting(updated_at=AT, now=AT + age),
              home(updated_at=AT, now=AT + age), review(updated_at=AT, now=AT + age)):
        assert ("🟡 Waiting for Nado, figures from 14:32" in text_of(s)) is old
        assert ("14:32" in text_of(s)) is old and "Updated" not in text_of(s)


def test_a_bot_whose_figures_were_never_read():
    text = text_of(running(updated_at=None))
    assert "BTC Grid\n🟡 Waiting for Nado, no figures yet" in text and "14:" not in text
    assert "running" not in text


def test_a_small_coin_with_a_long_name():
    run = replace(GRID, coin="1000000MOGCOIN", size=1234567.5, value=0.31, result=0.004)
    text = text_of(running(run))
    assert "Holding  1,234,567.5 1000000MOGCOIN long" in text and text.startswith("**$0.00** after fees")
    assert "Closes  1,234,567.5 1000000MOGCOIN, about $0.31" in text_of(review(run))
    s = home(bot=run, positions=(Position("1000000MOGCOIN", True, 0.02, False),))
    assert "1000000MOGCOIN: set stop loss" in buttons_of(s)


# ── waiting and starting ────────────────────────────────────────

@pytest.mark.parametrize("reason", REASONS)
def test_every_wait_has_its_reason_in_one_line_with_the_right_dot(reason):
    lines = text_of(waiting(reason=reason)).split("\n")
    assert lines[:2] == ["**$0.00** after fees", "BTC Reverse Grid, waiting 24m"]
    needs_user = reason in daily._NEEDS_USER
    assert lines[2].startswith("🔴 " if needs_user else "🟡 ") and len(lines[2]) > 12 and lines[3] == ""
    assert [line for line in lines if "🔴" in line or "🟡" in line] == [lines[2]]


def test_every_reason_the_user_must_act_on_names_the_action():
    for reason, verb in (("venue_foreign_position", "Close it, or stop the bot."), ("venue_min_notional", "Start again"),
                         ("stop_budget_too_tight", "Set a larger one."), ("venue_position_changed", "Start again")):
        assert verb in text_of(waiting(reason=reason))


def test_known_reasons_have_words_of_their_own():
    said = [text_of(waiting(reason=r)).split("\n")[2] for r in REASONS if r not in ("", "something_new")]
    assert len(set(said)) == len(said) and text_of(waiting(reason="")).split("\n")[2] not in said


def test_the_engine_has_no_waiting_reason_without_words():
    from src.nadobro.engine.routines.regime_gate import GATE_REASON_HUMAN

    fallback = text_of(waiting(reason="something_new"))
    assert not [r for r in GATE_REASON_HUMAN if text_of(waiting(reason=r)) == fallback]


def test_a_waiting_bot_that_holds_a_losing_position_shows_its_stop_loss():
    text = text_of(waiting(replace(REVERSE, size=-0.0012, value=120, result=-2.5)))
    assert text.startswith("**−$2.50** after fees\nBTC Reverse Grid, waiting 24m\n🟡 No trend, so no new orders\n\n")
    assert "\n\n−$5.00 ────●─────┼\n\n" in text and "Holding  0.0012 BTC short" in text


def test_a_waiting_bot_without_a_stop_loss_says_so():
    text = text_of(waiting(replace(REVERSE, stop_loss=0)))
    assert "No stop loss\nHolding  nothing" in text


def test_dynamic_grid_is_not_said_to_trade_only_in_a_trend():
    text = text_of(waiting(replace(REVERSE, mode="Dynamic Grid")))
    assert "only when" not in text and "BTC Dynamic Grid, waiting 24m\n🟡 No trend, so no orders yet" in text


def test_a_position_in_the_way_can_be_opened_from_the_card():
    assert buttons_of(waiting(reason="venue_foreign_position"))[0] == "View position {blue}"
    assert actions(waiting(reason="venue_foreign_position", **T))["View position"] == "x:tr:pos:t:BTC"


def test_a_bot_without_modes_is_named_by_its_market_and_itself():
    volume = Run("Volume", "SOL", result=1, stop_loss=5, size=0, seconds=60)
    assert "SOL Volume, running 1m" in text_of(running(volume))
    assert "🟡 SOL Volume is starting" in text_of(daily.starting(volume, **M))


@pytest.mark.parametrize("reason", REFUSALS)
def test_a_refused_start_says_why_in_one_line_and_has_a_button_for_it(reason):
    s = refused(reason)
    lines = text_of(s).split("\n")
    assert lines[0] == "**Nothing was started**" and len(lines) == 2 and len(lines[1]) > 20
    assert len(buttons_of(s)) >= 1 and "Home" in buttons_of(s)[-1]
    assert "x:mm" in actions(s).values()


def test_every_refusal_has_words_of_its_own_and_its_fixing_button():
    said = [text_of(refused(r)).split("\n")[1] for r in REFUSALS]
    assert len(set(said)) == len(said)
    assert actions(refused(daily.POSITION_OPEN, **T))["View position"] == "x:tr:pos:t:BTC"
    assert actions(refused(daily.ORDERS_OPEN))["See open orders"] == kit.ORDERS
    assert actions(refused(daily.BOT_RUNNING))["Open bot"] == kit.OPEN_BOT
    assert actions(refused(daily.START_IN_PROGRESS))["Open bot"] == kit.OPEN_BOT
    for reason in (daily.RESTARTING, daily.NADO_SILENT, daily.PAUSED):
        assert buttons_of(refused(reason)) == ["Try the start again {blue}", "Home"]
    assert buttons_of(refused("")) == ["Change|Home"]


def test_a_refused_start_passes_on_a_reason_it_does_not_know_as_plain_text():
    text = daily.start_refused(GRID, "", setup="x:mm", detail="Max <b>5x</b> & no more.", **M).text
    assert "Max &lt;b&gt;5x&lt;/b&gt; &amp; no more." in text


def test_a_bot_already_running_is_named():
    s = refused(daily.BOT_RUNNING)
    assert "Volume is still running." in text_of(s) and buttons_of(s) == ["Open bot {blue}", "Change|Home"]


# ── stopping ────────────────────────────────────────────────────

def test_a_stop_at_a_loss_on_testnet():
    text = text_of(review(SHORT, end_result=-2.55, **T))
    assert text.startswith("**Stop Market Maker?**\nTestnet\n\n") and "about **−$2.55** after fees" in text


def test_a_stop_without_figures_promises_none_and_still_works():
    for s in (review(replace(GRID, size=None, value=None)), review(updated_at=None)):
        text = text_of(s)
        assert text.endswith("\n\n🟡 Nado is not answering. The size and the result are not known.")
        assert "$" not in text and "0.0012" not in text and "You end at" not in text
        assert "\nCloses  all the BTC it holds" in text
        assert buttons_of(s) == ["Stop and close {red}", "Keep running"]


def test_a_result_that_is_not_known_yet_is_loading():
    assert "\nYou end at  about **loading** after fees" in text_of(review(end_result=None))


def test_a_bot_that_holds_nothing_closes_nothing():
    text = text_of(review(replace(GRID, size=0, value=0), end_result=-0.12))
    assert text.endswith("\nCloses  nothing\nYou end at  **−$0.12** after fees")


def test_the_users_own_part_on_the_same_market_stays_open():
    text = text_of(review(own_size=0.01))
    # Its orders go with the bot's, so the position is left without its stop order, and the review says so.
    assert "\nCancels  all BTC orders, yours too\n" in text
    assert "\nStays open  your 0.01 BTC long, without its stop order\n" in text
    assert "\nStays open  your 0.01 BTC short, without its stop order\n" in text_of(review(own_size=-0.01))
    assert "Stays open  your 0.01 BTC long, without its stop order" in text_of(review(own_size=0.01, updated_at=None))
    assert "\nStays open  your 0.01 BTC long, without its stop order\n" in text_of(review(own_size=0.01, own_orders=True))


def test_a_bot_that_cancels_only_its_own_orders_does_not_say_yours_too():
    text = text_of(review(own_size=0.01, own_orders=False))
    assert "\nCancels  all its BTC orders\n" in text and "yours too" not in text
    # Its own orders are left alone, so nothing is said about its stop order.
    assert "\nStays open  your 0.01 BTC long\n" in text and "stop order" not in text
    assert "\nStays open  your 0.01 BTC short\n" in text_of(review(own_size=-0.01, own_orders=False))
    assert "yours too" in text_of(review(own_orders=True)) and "stop order" not in text_of(review(own_orders=True))


@pytest.mark.parametrize("others", [(), ("ETH",), ("ETH", "SOL", "XRP")])
def test_the_review_says_only_what_the_stop_touches(others):
    text = text_of(review(others=others))
    assert text == EXPECTED["stop"][0] and "ETH" not in text


def test_stopping_says_only_what_is_known():
    assert text_of(daily.stopping(replace(GRID, size=0), **M)) == "**Cancelling its BTC orders**\n🟡 BTC Grid is stopping"
    unknown = text_of(daily.stopping(replace(GRID, size=None), **T))
    # In progress, so in the present tense: nothing is called cancelled or closed before Nado confirms it.
    assert unknown == "**Stopping Market Maker**\nTestnet\n🟡 Cancelling its orders, then closing any position it holds"
    assert "are cancelled" not in unknown and "is closed" not in unknown
    assert "$" not in unknown and "BTC" not in unknown


# ── Home ────────────────────────────────────────────────────────

def test_home_with_the_bot_waiting():
    text = text_of(home(bot=REVERSE))
    assert "\n\n🟡 Market Maker, BTC Reverse Grid, waiting  **$0.00** after fees\n\n" in text


def test_home_while_the_bot_starts_or_stops():
    s = home(bot=replace(GRID, state="starting"))
    assert "\n\n🟡 Market Maker, BTC Grid, starting\n\n" in text_of(s)
    s = home(bot=replace(GRID, state="stopping"))
    assert "\n\n🟡 Market Maker, BTC Grid, stopping\n\n" in text_of(s)
    assert "Stop bot" not in actions(s)


def test_home_with_a_running_copy():
    copy = CopyRun("0x4b1d00000000000000000000000000000000" "77e0", 12.8, 100)
    s = home(copies=(copy,))
    assert ("Market Maker, BTC Grid  **+$1.42** after fees\n"
            "Copy trading, 0x4b1d…77e0  **+$12.80** after fees\n\n") in text_of(s)
    assert "See your copies" in buttons_of(s)
    alone = home(bot=None, copies=(copy,), positions=())
    assert "No bot running." not in text_of(alone) and "Stop bot" not in actions(alone)
    assert text_of(alone).endswith("\n\nNo positions.")


def test_a_copy_says_what_is_known_about_its_stop_loss():
    line = lambda copy: text_of(home(bot=None, copies=(copy,))).split("\n\n")[1]
    assert line(CopyRun("0xab", -3, 0)) == "Copy trading, 0xab  **−$3.00** after fees, no stop loss"
    assert line(CopyRun("0xab", -101, 100)) == "Copy trading, 0xab  **−$101.00** after fees, stop loss reached"
    assert line(CopyRun("0xab", None, None)) == "Copy trading, 0xab  **loading** after fees"


def test_home_with_positions_and_no_bot():
    s = home(bot=None)
    assert "\n\nNo bot running.\n\nETH long  +$10.00\n" in text_of(s)
    assert buttons_of(s)[0] == "Set up Market Maker {blue}"


def test_home_with_nothing_open():
    assert text_of(home(bot=None, positions=())) == "**$1,247.32**\n\nNo positions. No bot running."


def test_home_with_old_figures():
    s = home(updated_at=AT - 240, now=AT)
    assert text_of(s).startswith("**$1,247.32**\n🟡 Waiting for Nado, figures from 14:28\n\n")
    assert buttons_of(s) == HOME_BUTTONS


def test_home_with_nothing_read_yet():
    text = text_of(home(balance=None, bot=replace(GRID, result=None, stop_loss=None), positions=None, updated_at=None))
    assert text.startswith("**Balance loading**\n🟡 Waiting for Nado, no figures yet\n\n")
    assert "**loading** after fees" in text and text.endswith("\n\nPositions  loading")
    assert "$" not in text and "No positions" not in text and "stop loss" not in text.lower()
    assert not re.search(r"\b0\b", text)


def test_a_position_says_what_is_known_about_its_stop_loss():
    s = home(positions=(Position("ETH", True, None, None), Position("SOL", False, -4, None)))
    assert "\nETH long  loading, stop loss not checked\nSOL short  −$4.00, stop loss not checked" in text_of(s)
    assert "ETH loading|SOL −$4.00" in buttons_of(s)


@pytest.mark.parametrize("alert, said", [
    (Alert("stop", "Market Maker", "BTC", 0.0012, 120),
     "🔴 Stop of Market Maker not confirmed\n0.0012 BTC may still be open"),
    (Alert("stop", "Market Maker", "BTC"),
     "🔴 Stop of Market Maker not confirmed\nA BTC position may still be open"),
    (Alert("stop", "Market Maker", "BTC", 0),
     "🔴 Stop of Market Maker not confirmed\nSome BTC orders may still be open"),
    (Alert("restart", "Market Maker", "BTC", -0.0012, 120),
     "🔴 No bot is watching your BTC\nStill open  0.0012 BTC short, $120.00"),
    (Alert("restart", "Market Maker", "BTC", 0.0012, -120),
     "🔴 No bot is watching your BTC\nStill open  0.0012 BTC long, $120.00"),
    (Alert("restart", "Volume", "BTC", 0.002),
     "🔴 No bot is watching your BTC\nStill open  0.002 BTC bought"),
    (Alert("copy", copies=2, has_stop=False),
     "🔴 Copy trading is paused\nOpen copies  2, no stop loss, not following the trader's closes"),
    (Alert("copy", copies=2, has_stop=True),
     "🔴 Copy trading is paused\nOpen copies  2, not following the trader's closes"),
    (Alert("copy"),
     "🔴 Copy trading is paused\nOpen copies  loading, not following the trader's closes"),
])
def test_what_needs_the_user_comes_first_on_home(alert, said):
    s = home(bot=None, alerts=(alert,))
    assert text_of(s).split("\n\n")[1] == said
    assert buttons_of(s)[0] == "See what is open {blue}" and "Set up Market Maker" not in actions(s)


def test_a_take_profit_and_a_time_limit_are_plain_lines_only_when_set():
    ends = "Take profit  +$100.00\nTime limit  2h\nHolding"
    run = replace(GRID, take_profit=100, time_limit=7200)
    assert ends in text_of(running(run)) and ends in text_of(running(run, updated_at=AT - 240, now=AT))
    assert ends in text_of(waiting(replace(REVERSE, take_profit=100, time_limit=7200)))
    assert "<b>" not in running(run).text.split("\n\n")[-1]
    for none in (running(), waiting(), running(replace(GRID, take_profit=0, time_limit=0))):
        assert "Take profit" not in text_of(none) and "Time limit" not in text_of(none)


def test_several_problems_have_one_button_and_each_its_own_line():
    s = home(alerts=(Alert("stop", "Volume", "SOL"), Alert("copy", copies=1)), **T)
    assert text_of(s).count("🔴") == 2
    assert [d for d in actions(s).values() if "issue" in d] == ["x:home:issue:t"]


def test_with_many_positions_the_one_without_a_stop_loss_is_shown():
    many = [Position(f"C{i}", True, i, True) for i in range(11)] + [Position("SOL", False, -4, False)]
    s = home(positions=many)
    assert "\nSOL short  −$4.00, no stop loss\n" in text_of(s) and text_of(s).endswith("\n4 more in Portfolio")
    assert "SOL: set stop loss" in actions(s)


def test_a_copy_left_on_the_other_network_names_real_money_without_the_word_mainnet():
    assert "Copy trading is still running with real money." in text_of(home(bot=None, copy_on_other_network=True, **T))
    assert "Copy trading is still running on Testnet." in text_of(home(copy_on_other_network=True))
    for network in (M, T):
        assert "See your copies" in actions(home(copy_on_other_network=True, **network))


# ── buttons ─────────────────────────────────────────────────────

def test_stopping_carries_the_network_the_run_and_the_size():
    assert actions(review())["Stop and close"] == "x:run:stopnow:m:312:0.0012"
    assert actions(review(SHORT, **T))["Stop and close"] == "x:run:stopnow:t:312:-0.0012"
    assert actions(review(replace(GRID, size=None)))["Stop and close"] == "x:run:stopnow:m:312:?"
    assert actions(running(**T))["Stop bot"] == "x:run:stop:t"


def test_position_buttons_carry_the_network():
    s = home(**T)
    assert actions(s)["ETH +$10.00"] == "x:tr:pos:t:ETH" and actions(s)["SOL: set stop loss"] == "x:tr:exit:t:SOL:sl"


def test_the_longest_stop_fits():
    run = replace(GRID, run_id=2**63, size=-123456789012.12345678)
    assert len(daily.stop_now("mainnet", run).encode()) <= 64


def test_the_buttons_and_what_they_do_are_the_ones_from_before_the_text_was_cut():
    assert actions(running()) == {"Stop loss: 5%": "x:run:sl:m:312", "Trades": "mm:fills", "Stop bot": "x:run:stop:m",
                                  "Refresh": "strategy:status", "Home": "nav:main"}
    assert actions(home()) == {
        "Open bot": "strategy:status", "Stop bot": "x:run:stop:m", "ETH +$10.00": "x:tr:pos:m:ETH",
        "SOL: set stop loss": "x:tr:exit:m:SOL:sl", "Trade": "nav:trade", "Portfolio": "portfolio:view",
        "Other bots": "nav:strategy_hub", "More": "x:home:more", "Refresh": "nav:refresh"}
    assert actions(review()) == {"Stop and close": "x:run:stopnow:m:312:0.0012", "Keep running": "strategy:status"}
    assert actions(daily.still_running(GRID, **T))["Stop bot"] == "x:run:stop:t"
    assert actions(daily.not_read()) == {"Refresh": "nav:refresh"}


# ── six languages, both networks ────────────────────────────────

COPY = CopyRun("0x4b1d0000000000000000000000000000000077e0", -12.8, 100)
# name: (the screen for a network, what it must show in every language)
ALL = {
    "not read": (lambda n: daily.not_read(), ()),
    "still running": (lambda n: daily.still_running(GRID, **n), ("Market Maker",)),
    "stop all unread": (lambda n: daily.stop_all_unread(), ("/stop_all",)),
    "running": (lambda n: running(**n), ("+$1.42", "BTC Grid", "3h 12m", "−$5.00", "0.0012 BTC", "4")),
    "short": (lambda n: running(SHORT, **n), ("−$2.50", "0.0012 BTC")),
    "slow": (lambda n: running(updated_at=AT - 240, now=AT, **n), ("+$1.42", "BTC Grid", "14:28", "−$5.00", "0.0012 BTC")),
    "unread": (lambda n: running(Run("Market Maker", "BTC", "Grid"), updated_at=None, **n), ("BTC Grid", "Nado")),
    "past": (lambda n: running(replace(GRID, result=-5.3), **n), ("−$5.30", "−$5.00")),
    "no stop": (lambda n: running(replace(GRID, stop_loss=0), **n), ("+$1.42",)),
    "no result": (lambda n: running(replace(GRID, result=None, seconds=None), **n), ("−$5.00", "BTC Grid")),
    "stop": (lambda n: review(**n), ("Market Maker", "BTC", "0.0012 BTC", "$120.00", "+$1.37")),
    "stop own": (lambda n: review(own_size=-0.01, others=("ETH", "SOL", "XRP"), **n), ("0.01 BTC", "+$1.37")),
    "stop own long": (lambda n: review(own_size=0.01, **n), ("0.01 BTC",)),
    "stop own long kept": (lambda n: review(own_size=0.01, own_orders=False, **n), ("0.01 BTC",)),
    "stop own short kept": (lambda n: review(own_size=-0.01, own_orders=False, **n), ("0.01 BTC",)),
    "stop old": (lambda n: review(updated_at=AT - 240, now=AT, **n), ("14:28", "+$1.37")),
    "stop blind": (lambda n: review(updated_at=None, others=("ETH",), **n), ("Market Maker", "BTC", "Nado")),
    "stop flat": (lambda n: review(replace(GRID, size=0), **n), ("+$1.37",)),
    "stopping": (lambda n: daily.stopping(GRID, **n), ("0.0012 BTC", "BTC Grid")),
    "stopping flat": (lambda n: daily.stopping(replace(GRID, size=0), **n), ("BTC", "BTC Grid")),
    "stopping blind": (lambda n: daily.stopping(replace(GRID, size=None), **n), ("Market Maker",)),
    "starting": (lambda n: daily.starting(GRID, **n), ("BTC Grid",)),
    "home": (lambda n: home(copies=(COPY,), copy_on_other_network=True, **n),
             ("$1,247.32", "Market Maker", "BTC Grid", "+$1.42", "0x4b1d…77e0", "−$12.80", "ETH", "+$10.00", "SOL", "−$4.00")),
    "home old": (lambda n: home(bot=REVERSE, positions=[Position(f"C{i}", i % 2 == 0, i, None) for i in range(12)],
                                updated_at=AT - 240, now=AT, **n), ("14:28", "C7", "+$7.00", "4", "BTC Reverse Grid", "$0.00")),
    "home blind": (lambda n: home(balance=None, bot=None, positions=None, updated_at=None, **n), ("Nado",)),
    "home idle": (lambda n: home(bot=None, positions=(), **n), ("$1,247.32",)),
    "home bots": (lambda n: home(bot=replace(GRID, state="starting"), positions=(), **n), ("BTC Grid",)),
    "home stopping": (lambda n: home(bot=replace(GRID, state="stopping"), positions=(Position("ETH", False, 3, True),), **n),
                      ("+$3.00",)),
    "home no stops": (lambda n: home(bot=replace(GRID, stop_loss=0), copies=(replace(COPY, stop_loss=0),), **n),
                      ("+$1.42", "−$12.80")),
    "home reached": (lambda n: home(bot=replace(GRID, result=-6), copies=(replace(COPY, result=-100),), **n),
                     ("−$6.00", "−$100.00")),
    "home waiting": (lambda n: home(bot=replace(REVERSE, stop_loss=0), **n), ("$0.00",)),
    "home waiting reached": (lambda n: home(bot=replace(REVERSE, result=-5), **n), ("−$5.00",)),
    "home alerts": (lambda n: home(bot=None, alerts=(
        Alert("stop", "Market Maker", "BTC", 0.0012, 120), Alert("stop", "Volume", "SOL"), Alert("stop", "Volume", "XRP", 0),
        Alert("restart", "Market Maker", "ETH", 0.25, 1010), Alert("restart", "Market Maker", "LINK", -7, 90),
        Alert("restart", "Volume", "BNB", 0.5), Alert("copy", copies=2), Alert("copy", copies=3, has_stop=False)), **n),
        ("0.0012 BTC", "Volume", "SOL", "XRP", "0.25 ETH", "$1,010.00", "7 LINK", "$90.00", "0.5 BNB", "2", "3")),
    "running with ends": (lambda n: running(replace(GRID, take_profit=100, time_limit=7200), **n), ("+$100.00", "2")),
    "waiting with ends": (lambda n: waiting(replace(REVERSE, take_profit=100, time_limit=7200), **n), ("+$100.00", "2")),
    **{f"wait {r}": (lambda n, r=r: waiting(reason=r, **n), ("$0.00", "−$5.00", "BTC Reverse Grid", "24m")) for r in REASONS},
    "wait dynamic": (lambda n: waiting(replace(REVERSE, mode="Dynamic Grid", stop_loss=0, seconds=None), **n),
                     ("BTC Dynamic Grid",)),
    "wait holding": (lambda n: waiting(replace(SHORT, stop_loss=None, seconds=None), "venue_min_notional", **n),
                     ("−$2.50", "0.0012 BTC")),
    "wait long": (lambda n: waiting(replace(REVERSE, size=1), **n), ("1 BTC", "−$5.00")),
    **{f"refused {r}": (lambda n, r=r: refused(r, **n), ("BTC",) if r in (daily.POSITION_OPEN, daily.ORDERS_OPEN) else ())
       for r in REFUSALS},
    **{f"positions {a} {b}": (lambda n, a=a, b=b: home(positions=(Position("AVAX", a, 1, b),), **n), ("AVAX", "+$1.00"))
       for a in (True, False) for b in (True, False, None)},
}
BANNED = ("·", "|", "<blockquote", "🟢", "⚪", "Mainnet")
NO_NETWORK = ("not read", "stop all unread")  # they are not about one network
BOTH_NETWORKS = ("stop all unread",)  # /stop_all stops the bots of both, so what is left to check is on both


def _missing(lang, monkeypatch):
    missed = []
    monkeypatch.setattr(kit.i18n, "_record_missing", lambda *a: missed.append(a))
    return missed


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ALL)
def test_every_screen_in_every_language_keeps_its_values(name, lang, monkeypatch):
    make, values = ALL[name]
    missed = _missing(lang, monkeypatch)
    for network in NETWORKS:
        with language_context(lang):
            s = make({"network": network})
            text = re.sub("[\u2066\u2068\u2069]", "", text_of(s))
        assert not missed
        assert not [v for v in values if v not in text], text
        assert not re.search(r"\{\w+\}", text + "".join(actions(s))) and "**" not in s.text
        assert s.keyboard.inline_keyboard and all(len(a.encode()) <= 64 for a in actions(s).values())


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ALL)
def test_no_screen_has_a_separator_a_quote_block_a_calm_dot_or_the_word_mainnet(name, lang):
    make, _ = ALL[name]
    for network in NETWORKS:
        with language_context(lang):
            s = make({"network": network})
        labels = [b.text for row in s.keyboard.inline_keyboard for b in row]
        for where in (s.text, s.plain, *labels):
            assert not [bad for bad in BANNED if bad in where and name not in BOTH_NETWORKS], where
        if name in BOTH_NETWORKS:
            assert s.text.count("Mainnet") == s.text.count("Testnet") == 1 and not [x for x in BANNED[:-1] if x in s.text]
        elif name in NO_NETWORK:
            assert "Testnet" not in s.text
        elif network == "testnet":
            assert s.plain.split("\n")[1] == "Testnet" and s.text.count("Testnet") == 1, s.plain
        else:
            # Only the copy left on Testnet is named from a real-money Home.
            assert s.text.count("Testnet") == (1 if name == "home" else 0), s.plain


@pytest.mark.parametrize("name", ALL)
def test_every_screen_opens_in_bold_and_has_one_blue_button_and_one_red_at_most(name):
    s = ALL[name][0](M)
    # Home: the balance, and the result of the bot and of each copy. Elsewhere: the news and one figure.
    assert s.text.startswith("<b>") and s.text.count("<b>") <= (3 if name.startswith(("home", "positions")) else 2)
    styles = [(b.api_kwargs or {}).get("style") for row in s.keyboard.inline_keyboard for b in row]
    assert styles.count(kit.BLUE) <= 1 and styles.count(kit.RED) <= 1 and kit.GREEN not in styles


def test_every_sentence_of_this_area_is_rendered_by_a_test(monkeypatch):
    """A branch nobody renders is a branch nobody has read."""
    used, real = set(), kit._translated
    monkeypatch.setattr(kit, "_translated", lambda key, lang: used.add(key) or real(key, lang))
    for make, _ in ALL.values():
        for network in NETWORKS:
            make({"network": network})
    assert set(words.WORDS) <= used


def test_no_translation_is_left_over():
    source = Path(daily.__file__).read_text(encoding="utf-8")
    written = {n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant)}
    assert not set(words.WORDS) - written


@pytest.mark.parametrize("lang", LANGS[1:])
def test_every_translation_keeps_the_slots_the_bold_and_the_dot_of_its_sentence(lang):
    for key, entry in words.WORDS.items():
        said = entry[lang]
        assert sorted(re.findall(r"\{\w+\}", said)) == sorted(re.findall(r"\{\w+\}", key)), key
        assert said.count("**") == key.count("**"), key
        assert said[0] == key[0] or key[0] not in "🔴🟡", key
        assert not [bad for bad in BANNED if bad in said and bad not in key], key


def test_a_short_with_a_negative_value_is_worth_a_plain_amount():
    text = text_of(review(replace(SHORT, value=-120)))
    assert "$120.00" in text and "−$120.00" not in text


def test_exactly_at_the_stop_loss_is_reached():
    at_stop = replace(GRID, result=-5)
    assert "Stop loss reached" in text_of(running(at_stop))
    assert "**−$5.00** after fees, stop loss reached" in text_of(home(bot=at_stop))


def test_market_maker_on_home_opens_its_start_card():
    assert actions(home(bot=None))["Set up Market Maker"] == "x:mm"


def test_old_figures_never_draw_the_distance_to_the_stop_loss():
    # The drawing would place the dot from a result that may be minutes old. Only the amount is known.
    for old in (running(updated_at=AT - 240, now=AT), waiting(replace(REVERSE, size=1, result=-4), updated_at=AT - 240, now=AT),
                running(updated_at=None)):
        text = text_of(old)
        assert "\n\nStop loss  −$5.00\nHolding  " in text and "┼" not in text and "●" not in text
        assert "Stop loss reached" not in text
    past = text_of(running(replace(GRID, result=-9), updated_at=AT - 240, now=AT))
    assert "Stop loss reached" not in past and "\nStop loss  −$5.00\n" in past
    assert "\nNo stop loss\n" in text_of(running(replace(GRID, stop_loss=0), updated_at=AT - 240, now=AT))
    assert "┼" in text_of(running())


def test_stop_all_that_could_not_be_read_names_both_networks():
    assert text_of(daily.stop_all_unread()).endswith(
        "\n🔴 Check your positions on Mainnet and Testnet, or send /stop_all again.")


def test_paused_copies_on_home_say_that_the_traders_closes_are_not_followed():
    for alert in (Alert("copy", copies=2, has_stop=False), Alert("copy", copies=2, has_stop=True), Alert("copy")):
        line = text_of(home(bot=None, alerts=(alert,))).split("\n\n")[1].split("\n")[1]
        assert line.startswith("Open copies  ") and line.endswith(", not following the trader's closes")
