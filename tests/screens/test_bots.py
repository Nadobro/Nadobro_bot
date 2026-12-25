"""Volume, Delta Neutral and Copy trading: the approved screens and their other states."""
from __future__ import annotations

from dataclasses import replace

import pytest

from src.nadobro import i18n
from src.nadobro.i18n import language_context
from src.nadobro.screens import bots, kit
from src.nadobro.screens.bots import CopySetup, DnSetup, TopTrader, VolumeSetup
from tests.screens.design import buttons_of, text_of

AT_1120 = 1798111200
AT_0830 = 1798101000
TRADER = "0x4b1d" + "a" * 32 + "77e0"
OTHER = "0x9c2e" + "b" * 32 + "41aa"

VOL = VolumeSetup(market="BTC", product="KBTC", per_order=120, target=10000, stop_loss=10, fast=False,
                  cost_waiting=1.8, cost_at_once=7.2)
DN = DnSetup(market="ETH", per_side=500, hold_seconds=86400, funding=1.5, costs=1.15)
COPY = CopySetup(trader=TRADER, total=500, per_trade=50, leverage=10, stop_loss=100)
VOL_RUN = dict(market="BTC", traded=4600, target=10000, result=-3.12, stop_loss=10, take_profit=0, held=0.0012, held_value=120,
               open_orders=1, seconds=3900, run_id=77, network="mainnet", updated_at=AT_1120)
DN_RUN = dict(market="ETH", result=0.42, stop_loss=0, take_profit=0, funding=0.31, bought=0.125, bought_value=500, shorted=0.125,
              shorted_value=500.5, closes_in=74880, seconds=11520, run_id=78, network="mainnet", updated_at=AT_1120)
COPY_RUN = dict(trader=TRADER, result=12.8, stop_loss=100, take_profit=0, open_positions=1, seconds=187200, copy_id=9,
                network="mainnet", updated_at=AT_0830)
WAIT_RUN = {k: v for k, v in VOL_RUN.items() if k != "open_orders"}
DN_STOP = {k: v for k, v in DN_RUN.items() if k not in ("closes_in", "seconds", "stop_loss", "take_profit")}
VOL_STOP = {k: v for k, v in VOL_RUN.items() if k not in ("stop_loss", "take_profit", "open_orders", "seconds")}
TRADERS = [TopTrader(TRADER, 42.14, 24), TopTrader(OTHER, 18.0, 11)]


def actions(screen) -> dict[str, str]:
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row}


def green(screen) -> list[str]:
    return [label for row in buttons_of(screen) for label in row.split("|") if "{green}" in label]


# The texts and button rows of the main screens, as tests.screens.design reads them back.
EXPECTED = {
    "bots": ("""**Which bot?**
Volume  trades back and forth for volume
Delta Neutral  buys and shorts for funding
Copy trading  repeats another trader's trades""",
             ["Volume|Delta Neutral", "Copy trading", "Home"]),
    "volume": ("""**BTC Volume**
$10,000 of volume costs about **$1.80 to $7.20**
Stop loss  −$10.00
Free  $1,240.50""",
               ["Market: BTC|Speed: Slow", "Per order: $120|Target: $10,000", "Stop loss: $10|Take profit: Off",
                "Review {blue}", "Home"]),
    "consent": ("""**Pay about $1.80 to $7.20 for this?**

Volume  $10,000 on BTC spot
If orders wait to fill  about $1.80
If they trade at once  about $7.20
Nadobro's part  $1.00, included
Stop loss  −$10.00

The real cost can be higher.""",
                ["Agree and start {green}", "Change"]),
    "dn": ("""**ETH Delta Neutral**
Expected after 24h  about **+$0.35**
Funding +$1.50, costs −$1.15""",
           ["Market: ETH|Per side: $500", "Time limit: 24h|Repeat: Off", "Stop loss: Off|Take profit: Off",
            "Review {blue}", "Home"]),
    "dn_review": ("""**Start Delta Neutral on ETH?**

Buys  $500 of ETH
Shorts  $500 of ETH at 1x
Funding  +$1.50
Costs  −$1.15
Expected  about +$0.35 after 24h

No stop loss""",
                  ["Start with real money {green}", "Change"]),
    "copy_who": ("""**Whose trades do you want to copy?**
Pick a trader, or send a Nado wallet address.""",
                 ["Top traders {blue}", "Back"]),
    "copy": ("""**Copy 0x4b1d…77e0?**

Total  up to $500
Per trade  up to $50 margin, 10x at most
Stop loss  −$100.00

It opens and closes trades without asking you.""",
             ["Total: $500|Per trade: $50", "Leverage: 10x|Stop loss: $100", "Take profit: Off",
              "Start with real money {green}", "Back"]),
    "copy_running": ("""**+$12.80** after fees
Copying 0x4b1d…77e0, running 2d 4h

−$100.00 ──────────┼─●

Open positions  1""",
                     ["Trades|Settings", "Stop copying {red}", "Refresh|Home"]),
    "copy_paused": ("""**Copying is paused**
🔴 2 copies are still open

Stop loss  −$100.00
Take profit  +$50.00

The trader's closes are not followed while paused.""",
                    ["Resume copying {green}|Stop copying {red}", "Settings", "Portfolio|Home"]),
    "volume_running": ("""**$4,600 traded for $3.12**
BTC Volume, running 1h 5m

−$10.00 ──────●───┼

Target  $10,000
Holding  0.0012 BTC, $120.00
Open orders  1""",
                       ["Stop loss: $10|Take profit: Off", "Trades", "Stop bot {red}", "Refresh|Home"]),
    "dn_running": ("""**+$0.42** after fees
ETH Delta Neutral, running 3h 12m

Bought  0.125 ETH, $500.00
Shorted  0.125 ETH, $500.50
Funding so far  +$0.31
No stop loss
Closes in  20h 48m""",
                   ["Stop loss: Off|Take profit: Off", "Trades", "Stop bot {red}", "Refresh|Home"]),
    "dn_one_side": ("""**Only one side of ETH Delta Neutral is open**
🔴 0.125 ETH bought is still open, about $500.00
If ETH falls, you lose money.""",
                    ["Close the other side {red}", "Portfolio|Home"]),
}


@pytest.mark.parametrize("sid, screen", [
    ("bots", lambda: bots.other_bots(network="mainnet")),
    ("volume", lambda: bots.volume(VOL, free=1240.5, network="mainnet")),
    ("consent", lambda: bots.volume_consent(VOL, nadobro_part=1, network="mainnet", updated_at=AT_1120)),
    ("dn", lambda: bots.dn(DN, network="mainnet")),
    ("dn_review", lambda: bots.dn_review(DN, free=1240.5, network="mainnet", updated_at=AT_1120)),
    ("copy_who", lambda: bots.copy_who(network="mainnet")),
    ("copy", lambda: bots.copy_setup(COPY, network="mainnet")),
    ("copy_running", lambda: bots.copy_running(**COPY_RUN)),
    ("copy_paused", lambda: bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=100, take_profit=50,
                                             copy_id=9, network="mainnet", restarted=False)),
    ("volume_running", lambda: bots.volume_running(**VOL_RUN)),
    ("dn_running", lambda: bots.dn_running(**DN_RUN)),
    ("dn_one_side", lambda: bots.dn_one_side(market="ETH", side="long", size=0.125, value=500, run_id=7,
                                             network="mainnet")),
])
def test_the_main_screens(sid, screen):
    text, buttons = EXPECTED[sid]
    assert text_of(screen()) == text
    assert buttons_of(screen()) == buttons


def test_the_two_owner_examples_are_reproduced_exactly():
    assert bots.dn(DN, network="mainnet").text == (
        "<b>ETH Delta Neutral</b>\nExpected after 24h  about <b>+$0.35</b>\nFunding +$1.50, costs −$1.15")
    # The owner's example is the copy the user paused. One that a restart paused says so (see below).
    assert bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=100, take_profit=50, copy_id=9,
                            network="mainnet", restarted=False).text == (
        "<b>Copying is paused</b>\n🔴 2 copies are still open\n\nStop loss  −$100.00\nTake profit  +$50.00\n\n"
        "The trader's closes are not followed while paused.")


def test_a_copy_that_a_restart_paused_says_so():
    args = dict(trader=TRADER, stop_loss=100, take_profit=50, copy_id=9, network="mainnet")
    by_restart = text_of(bots.copy_paused(open_positions=2, restarted=True, **args))
    assert by_restart.startswith("**Copying is paused**\nPaused by a restart.\n🔴 2 copies are still open\n")
    assert text_of(bots.copy_paused(open_positions=0, restarted=True, **args)) == (
        "**Copying is paused**\nPaused by a restart.\nNothing is open.")
    assert "restart" not in text_of(bots.copy_paused(open_positions=2, restarted=False, **args))
    # Not told who paused it, the page does not say the user did.
    assert "Paused by a restart." in text_of(bots.copy_paused(open_positions=2, **args))
    on_testnet = text_of(bots.copy_paused(open_positions=2, **{**args, "network": "testnet"}))
    assert on_testnet.split("\n")[:3] == ["**Copying is paused**", "Testnet", "Paused by a restart."]


def test_testnet_is_the_line_under_the_first_line():
    for screen in (bots.dn(DN, network="testnet"), bots.volume_running(**{**VOL_RUN, "network": "testnet"}),
                   bots.copy_setup(COPY, network="testnet", changed=True)):
        assert text_of(screen).split("\n")[1] == "Testnet"


# ── Volume ──────────────────────────────────────────────────────

def test_fast_volume_shows_one_cost_the_higher_one():
    fast = replace(VOL, fast=True)
    page = bots.volume(fast, free=1240.5, network="mainnet")
    assert "$10,000 of volume costs about **$7.20**" in text_of(page)
    assert buttons_of(page)[0] == "Market: BTC|Speed: Fast"
    review = text_of(bots.volume_consent(fast, nadobro_part=1, network="mainnet", updated_at=None))
    assert "**Pay about $7.20 for this?**" in review and "\nEvery order trades at once  about $7.20" in review
    assert "$1.80" not in review


def test_the_speed_button_carries_the_speed_it_switches_to():
    slow, fast = bots.volume(VOL, free=1, network="mainnet"), bots.volume(replace(VOL, fast=True), free=1, network="mainnet")
    assert actions(slow)["Speed: Slow"].endswith(":taker") and actions(fast)["Speed: Fast"].endswith(":twap")


@pytest.mark.parametrize("setup", [replace(VOL, cost_at_once=None), replace(VOL, cost_waiting=None),
                                   replace(VOL, fast=True, cost_at_once=None)])
def test_volume_cannot_go_on_to_a_start_while_its_cost_is_unknown(setup):
    page = bots.volume(setup, free=None, network="mainnet")
    assert "costs about **loading**" in text_of(page) and "$0.00" not in text_of(page)
    assert "Review" not in actions(page)
    review = bots.volume_consent(setup, nadobro_part=None, network="mainnet", updated_at=None)
    assert not green(review) and "Refresh {blue}" in buttons_of(review)


def test_every_volume_page_on_the_way_to_a_start_shows_the_cost():
    args = dict(low=115, high=500, network="mainnet")
    pages = [bots.volume(VOL, free=1, network="mainnet"),
             bots.volume_consent(VOL, nadobro_part=1, network="mainnet", updated_at=None),
             bots.volume_per_order(VOL, **args), bots.volume_target(VOL, **args), bots.volume_stop_loss(VOL, **args)]
    assert all("$1.80 to $7.20" in text_of(p) for p in pages)


def test_volume_says_when_the_costs_reach_the_stop_loss_before_the_target():
    line = "The costs can reach the stop loss after about $6,944 of volume."
    tight = replace(VOL, stop_loss=5)
    assert line in text_of(bots.volume(tight, free=1, network="mainnet"))
    assert line in text_of(bots.volume_consent(tight, nadobro_part=1, network="mainnet", updated_at=None))
    assert "reach the stop loss" not in text_of(bots.volume(VOL, free=1, network="mainnet"))


def test_volume_without_a_stop_loss_never_shows_a_zero_limit():
    page = bots.volume(replace(VOL, stop_loss=0), free=1, network="mainnet")
    assert "\nNo stop loss\n" in text_of(page) and "Stop loss: Off|Take profit: Off" in buttons_of(page)
    assert "$0" not in text_of(page).split("Free")[0].split("costs")[1].split("\n", 1)[1]
    assert not green(bots.volume_consent(replace(VOL, stop_loss=None), nadobro_part=1, network="mainnet",
                                         updated_at=None))


def test_volume_on_testnet_is_test_money():
    review = bots.volume_consent(VOL, nadobro_part=0, network="testnet", updated_at=None)
    assert text_of(review).split("\n")[1] == "Testnet" and "Real money" not in text_of(review)
    assert "Nadobro's part" not in text_of(review)
    assert green(review) == ["Start on Testnet {green}"]


@pytest.mark.parametrize("result, head", [
    (0.4, "**$4,600 traded, +$0.40 after fees**"), (0, "**$4,600 traded, $0.00 after fees**"),
    (None, "**$4,600 traded, loading after fees**"),
])
def test_volume_running_without_a_loss(result, head):
    text = text_of(bots.volume_running(**{**VOL_RUN, "result": result, "held": 0}))
    assert text.startswith(head) and "\nHolding  nothing" in text


def test_a_run_past_its_stop_loss_never_shows_a_distance():
    text = text_of(bots.volume_running(**{**VOL_RUN, "result": -10.4}))
    assert "Stop loss reached" in text and "−$10.00 ●─────────┼" in text
    assert "Stop loss reached" not in text_of(bots.volume_running(**VOL_RUN))


def test_volume_waiting_says_what_the_stop_loss_cannot_do():
    text = text_of(bots.volume_waiting(**WAIT_RUN))
    assert text.startswith("**No live BTC price, so no orders now**\n🟡 BTC Volume, waiting 1h 5m\n")
    assert "\nTraded  $4,600 of $10,000\nResult  −$3.12 after fees\nStop loss  −$10.00\n" in text
    line = "Until prices are back the stop loss cannot sell what it holds."
    assert text.endswith("\n\n" + line)
    assert line in text_of(bots.volume_waiting(**{**WAIT_RUN, "held": None}))
    assert "cannot sell" not in text_of(bots.volume_waiting(**{**WAIT_RUN, "held": 0}))


@pytest.mark.parametrize("held, line", [
    (0.0012, "\nSells  0.0012 BTC, about $120.00\n"), (0, "\nSells  nothing\n"), (None, "\nSells  loading\n"),
])
def test_stop_volume_says_what_is_sold(held, line):
    screen = bots.volume_stop(**{**VOL_STOP, "held": held})
    assert line in text_of(screen) and "Ends at  about −$3.12 after fees" in text_of(screen)
    assert "Cancels  its BTC orders" in text_of(screen) and "$0.00" not in text_of(screen)
    assert buttons_of(screen) == ["Stop Volume {red}", "Let it run"]


# ── Delta Neutral ───────────────────────────────────────────────

def test_delta_neutral_expected_to_lose_says_so():
    text = text_of(bots.dn(replace(DN, funding=0.5), network="mainnet"))
    assert "Expected after 24h  about **−$0.65**" in text
    assert text.count("At today's rate this is expected to lose money.") == 1
    assert "expected to lose money" not in text_of(bots.dn(DN, network="mainnet"))


def test_delta_neutral_that_pays_funding_says_so():
    text = text_of(bots.dn_review(replace(DN, funding=-0.8), free=1240.5, network="mainnet", updated_at=None))
    assert "\nFunding  −$0.80\nCosts  −$1.15\nExpected  about −$1.95 after 24h\n" in text
    assert text.count("At today's rate this is expected to lose money.") == 1


def test_a_start_review_has_one_risk_line():
    risks = ("A fast market can pass the stop loss.", "No stop loss")
    for setup, risk in ((replace(DN, stop_loss=25), risks[0]), (DN, risks[1])):
        text = text_of(bots.dn_review(setup, free=1240.5, network="mainnet", updated_at=AT_1120))
        assert text.endswith(risk) and sum(text.count(r) for r in risks) == 1
    assert "Stop loss  −$25.00" in text_of(bots.dn_review(replace(DN, stop_loss=25), free=1, network="mainnet",
                                                           updated_at=None))
    # An unknown stop loss is neither of the two.
    unknown = text_of(bots.dn_review(replace(DN, stop_loss=None), free=1, network="mainnet", updated_at=None))
    assert "Stop loss  loading" in unknown and not any(r in unknown for r in risks)


def test_delta_neutral_review_on_testnet_and_without_figures():
    test = bots.dn_review(DN, free=1, network="testnet", updated_at=None)
    assert text_of(test).split("\n")[1] == "Testnet" and green(test) == ["Start on Testnet {green}"]
    unknown = bots.dn_review(replace(DN, funding=None), free=None, network="mainnet", updated_at=None)
    assert not green(unknown) and "Expected  about loading" in text_of(unknown)
    assert "$0.00" not in text_of(unknown)


def test_more_rounds_show_the_result_of_all_of_them():
    three = replace(DN, rounds=3)
    screen = bots.dn(three, network="mainnet")
    assert "\nRounds  3, about +$1.05 in all" in text_of(screen)
    assert "Time limit: 24h|Rounds: 3" in buttons_of(screen)
    assert "✓ Once|Rounds: 2" in buttons_of(bots.dn_repeat(DN, network="mainnet"))


def test_delta_neutral_between_two_rounds_holds_nothing():
    text = text_of(bots.dn_running(**{**DN_RUN, "bought": 0, "shorted": 0, "closes_in": None}))
    assert "\nHolding  nothing" in text and "Closes in" not in text


@pytest.mark.parametrize("side, still, risk", [
    ("long", "🔴 0.125 ETH bought is still open, about $500.00", "If ETH falls, you lose money."),
    ("short", "🔴 0.125 ETH short is still open, about $500.00", "If ETH rises, you lose money."),
])
def test_one_side_open_names_the_risk_of_that_side(side, still, risk):
    screen = bots.dn_one_side(market="ETH", side=side, size=0.125, value=500, run_id=7, network="mainnet")
    text = text_of(screen)
    assert text == f"**Only one side of ETH Delta Neutral is open**\n{still}\n{risk}"
    # Bought coins are not a position, so there is none to view.
    look = "Portfolio" if side == "long" else "View position"
    assert buttons_of(screen) == ["Close the other side {red}", f"{look}|Home"]
    assert actions(screen)[look] == ("portfolio:view" if side == "long" else "x:tr:pos:m:ETH")
    assert actions(screen)["Close the other side"] == "x:res:both:m:7"


def test_one_side_refuses_a_side_it_does_not_know():
    with pytest.raises(ValueError):
        bots.dn_one_side(market="ETH", side="buy", size=1, value=1, run_id=7, network="mainnet")


def test_stop_delta_neutral_sells_one_side_and_buys_back_the_other():
    text = text_of(bots.dn_stop(**DN_STOP))
    assert "\nSells  0.125 ETH, about $500.00\nBuys back  0.125 ETH, about $500.50\n" in text
    assert "\nCloses  nothing\n" in text_of(bots.dn_stop(**{**DN_STOP, "bought": 0, "shorted": 0}))
    one = text_of(bots.dn_stop(**{**DN_STOP, "bought": 0}))
    assert "Sells" not in one and "Buys back  0.125 ETH" in one


# ── Copy trading ────────────────────────────────────────────────

def test_copy_without_a_stop_loss_says_what_can_be_lost():
    screen = bots.copy_setup(replace(COPY, stop_loss=0), network="mainnet")
    text = text_of(screen)
    # Exactly one closing line, with or without a stop loss.
    assert text.endswith("10x at most\n\nIt trades without asking you. No stop loss: it can lose your whole account.")
    assert text.count("without asking you") == 1 and "opens and closes" not in text
    with_stop = text_of(bots.copy_setup(COPY, network="mainnet"))
    assert with_stop.endswith("Stop loss  −$100.00\n\nIt opens and closes trades without asking you.")
    assert "whole account" not in with_stop and with_stop.count("without asking you") == 1
    assert "Leverage: 10x|Stop loss: Off" in buttons_of(screen)
    assert "x:copy:sl:0" in actions(bots.copy_stop_loss(COPY, low=5, high=500, network="mainnet")).values()


def test_copy_on_testnet_and_with_an_unknown_limit():
    test = bots.copy_setup(COPY, network="testnet")
    assert text_of(test).split("\n")[1] == "Testnet" and green(test) == ["Start on Testnet {green}"]
    unknown = bots.copy_setup(replace(COPY, stop_loss=None), network="mainnet")
    assert not green(unknown) and "\nStop loss  loading" in text_of(unknown)


def test_copy_running_at_a_loss_and_without_a_stop_loss():
    loss = text_of(bots.copy_running(**{**COPY_RUN, "result": -40}))
    assert loss.startswith("**−$40.00** after fees") and "−$100.00 ─────●────┼" in loss
    bare = text_of(bots.copy_running(**{**COPY_RUN, "stop_loss": 0}))
    assert "\nNo stop loss\n" in bare and "┼" not in bare and "$0" not in bare
    unknown = text_of(bots.copy_running(**{**COPY_RUN, "result": None, "open_positions": None}))
    assert "**loading** after fees" in unknown and "Stop loss  −$100.00\n" in unknown and "┼" not in unknown
    assert "\nOpen positions  loading" in unknown and "$0" not in unknown


def test_copy_paused_without_a_stop_loss():
    def page(stop_loss, take_profit, open_positions=2):
        return text_of(bots.copy_paused(trader=TRADER, open_positions=open_positions, stop_loss=stop_loss,
                                        take_profit=take_profit, copy_id=9, network="mainnet"))

    bare = page(0, 0)
    assert "🔴 2 copies are still open" in bare and "\nNo stop loss\n" in bare and "$0" not in bare
    assert "The trader's closes are not followed while paused." in bare
    only_profit = page(0, 50)
    assert "No stop loss\nTake profit  +$50.00" in only_profit
    assert "🔴 Copies may still be open" in page(0, 0, None)
    assert "🔴 1 copy is still open" in page(100, 0, 1)


def test_copy_paused_only_claims_what_is_known():
    limits = dict(stop_loss=100, take_profit=0)
    empty = text_of(bots.copy_paused(trader=TRADER, open_positions=0, copy_id=9, network="mainnet", restarted=False,
                                     **limits))
    assert empty == "**Copying is paused**\nNothing is open."
    unknown = text_of(bots.copy_paused(trader=TRADER, open_positions=None, copy_id=9, network="mainnet", **limits))
    assert "Copies may still be open" in unknown and "Nothing is open" not in unknown and "0 copies" not in unknown
    mine = bots.copy_paused(trader=TRADER, open_positions=1, copy_id=9, network="mainnet", restarted=False, **limits)
    assert actions(mine)["Resume copying"] == "x:copy:resume:m:9" and actions(mine)["Stop copying"] == "x:copy:stop:m:9"


def test_limits_that_do_not_work_are_never_shown_as_working():
    line = "Your stop loss and take profit work again only after you resume."
    args = dict(trader=TRADER, open_positions=2, copy_id=9, network="mainnet")
    waits = text_of(bots.copy_paused(stop_loss=100, take_profit=50, exits_work=False, **args))
    assert "Stop loss  −$100.00" in waits and waits.endswith(line)
    assert line not in text_of(bots.copy_paused(stop_loss=100, take_profit=50, **args))
    # Nothing was set, so nothing is claimed either way.
    assert line not in text_of(bots.copy_paused(stop_loss=0, take_profit=0, exits_work=False, **args))
    settings = text_of(bots.copy_settings(COPY, copy_id=9, network="mainnet", paused=True, exits_work=False))
    assert line in settings
    assert line not in text_of(bots.copy_settings(COPY, copy_id=9, network="mainnet", paused=True))


def test_stop_copying_review():
    args = dict(trader=TRADER, result=-4.2, copy_id=9, updated_at=None)
    screen = bots.copy_stop(open_positions=2, network="mainnet", **args)
    assert text_of(screen) == ("**Stop copying 0x4b1d…77e0?**\n\n"
                               "Open copies to close  2\nEnds at  about −$4.20 after fees")
    assert actions(screen)["Stop copying"] == "x:copy:stopok:m:9"
    nothing = text_of(bots.copy_stop(open_positions=0, network="testnet", **args))
    assert "\nCloses  nothing\n" in nothing and nothing.split("\n")[1] == "Testnet"
    unknown = text_of(bots.copy_stop(open_positions=None, network="mainnet", **args))
    assert "Open copies to close  loading" in unknown and "nothing" not in unknown


def test_top_traders():
    screen = bots.top_traders(TRADERS, page=0, has_more=True, network="mainnet")
    text = text_of(screen)
    assert text == ("**Top traders, last 30 days**\n\n"
                    "1  0x4b1d…77e0  +42.1%, active days 24\n2  0x9c2e…41aa  +18%, active days 11")
    assert buttons_of(screen) == ["1  0x4b1d…77e0|2  0x9c2e…41aa", "Lower ranks", "Back"]
    assert actions(screen)["2  0x9c2e…41aa"] == f"copy:lb:follow:{OTHER}"
    second = bots.top_traders([TopTrader(OTHER, -3, None)], page=1, has_more=False, first_number=9, network="testnet")
    assert "−3%, active days loading" in text_of(second)
    assert text_of(second).startswith("**Top traders, last 30 days**\nTestnet\nThese results are from real money.")
    assert buttons_of(second) == ["9  0x9c2e…41aa", "Higher ranks", "Back"]


def test_no_top_traders_and_a_list_that_did_not_load_are_two_things():
    failed = text_of(bots.top_traders(None, page=0, has_more=False, network="mainnet"))
    empty = text_of(bots.top_traders([], page=0, has_more=False, network="mainnet"))
    assert "did not load" in failed and "No trader qualifies" in empty


@pytest.mark.parametrize("sent, why", [
    ("hello <b>", "An address starts with 0x."), ("0x1234", "Yours has 6."), ("0x" + "g" * 40, "only digits"),
    ("a" * 64, "private key"), ("0x" + "1" * 64, "private key"),
])
def test_a_bad_address_says_what_is_wrong_and_is_not_repeated(sent, why):
    text = text_of(bots.copy_bad_address(sent, network="mainnet"))
    assert why in text and sent not in text


# ── value pages ─────────────────────────────────────────────────

def test_value_pages_offer_only_amounts_that_can_be_used():
    screen = bots.volume_per_order(VOL, low=115, high=250, network="mainnet")
    assert buttons_of(screen) == ["✓ $120|$200", "Back"]
    assert "\nEach order  $120, about 42 rounds\n" in text_of(screen) and "Tap one, or type $115 to $250." in text_of(screen)
    poor = bots.volume_per_order(VOL, low=115, high=60, network="mainnet")
    assert "The smallest amount is $115. You can use $60 now." in text_of(poor)
    assert buttons_of(poor) == ["Back"]


def test_value_pages_send_what_they_show():
    assert actions(bots.volume_target(VOL, low=300, high=10**8, network="mainnet"))["$25,000"] == \
        "strategy:set:vol:target_volume_usd:25000"
    assert actions(bots.volume_stop_loss(VOL, low=1, high=120, network="mainnet"))["✓ $10"] == "x:vol:sl:10"
    assert actions(bots.dn_per_side(DN, free=1, low=115, high=600, network="mainnet"))["✓ $500"] == \
        "strategy:set:dn:fixed_margin_usd:500"
    assert actions(bots.dn_time_limit(DN, network="mainnet"))["8h"] == "strategy:set:dn:dn_hold_seconds:28800"
    assert actions(bots.copy_total(COPY, free=1, low=50, high=5000, network="mainnet"))["✓ $500"] == "x:copy:total:500"
    assert actions(bots.copy_per_trade(replace(COPY, per_trade=100), low=100, high=500,
                                       network="mainnet"))["✓ $100"] == "x:copy:trade:100"
    assert actions(bots.copy_leverage(COPY, highest=20, network="mainnet"))["✓ 10x"] == "x:copy:lev:10"


def test_value_page_facts():
    assert "\nEach side  $500, both need about $1,000\nFree  $1,240.50\n" in text_of(
        bots.dn_per_side(DN, free=1240.5, low=115, high=600, network="mainnet"))
    assert "\n$50 at 10x  up to a $500 position\n" in text_of(
        bots.copy_per_trade(COPY, low=50, high=500, network="mainnet"))
    assert "\nTotal  up to $500\nCopies open at once  up to 10\n" in text_of(
        bots.copy_total(COPY, free=1, low=50, high=5000, network="mainnet"))


# ── buttons that act ────────────────────────────────────────────

def test_a_start_button_changes_with_everything_the_card_showed():
    seen = {bots.volume_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        VOL, replace(VOL, product="WETH"), replace(VOL, per_order=121), replace(VOL, target=1), replace(VOL, fast=True),
        replace(VOL, stop_loss=11), replace(VOL, cost_at_once=8), replace(VOL, take_profit=5))}
    assert len(seen) == 16
    assert len({bots.dn_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        DN, replace(DN, market="BTC"), replace(DN, per_side=501), replace(DN, hold_seconds=3600), replace(DN, rounds=2),
        replace(DN, funding=1), replace(DN, stop_loss=25), replace(DN, take_profit=25))}) == 16
    assert len({bots.copy_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        COPY, replace(COPY, trader=OTHER), replace(COPY, total=501), replace(COPY, per_trade=51),
        replace(COPY, leverage=9), replace(COPY, stop_loss=0), replace(COPY, take_profit=50))}) == 14


def test_the_longest_start_buttons_fit():
    longest = VolumeSetup("FARTCOIN", "FARTCOINUSDT0", 499.99, 100_000_000, 499.99, False, 1, 143000.55, 999.99)
    bots.volume_consent(longest, nadobro_part=1, network="mainnet", updated_at=None)
    bots.dn_review(DnSetup("FARTCOINFARTCOIN", 1_000_000, 86400, -12345.67, 99999.99, 100, 33_333, 1_999_900), free=1,
                   network="mainnet", updated_at=None)
    bots.copy_setup(CopySetup(TRADER, 1_000_000, 4999.99, 50, 999_999.99, 1_999_999.99), network="mainnet")


@pytest.mark.parametrize("network", ["", None, "devnet"])
def test_an_unknown_network_is_never_drawn_as_testnet(network):
    with pytest.raises(ValueError):
        bots.volume_consent(VOL, nadobro_part=1, network=network, updated_at=None)
    with pytest.raises(ValueError):
        bots.other_bots(network=network)


# ── every screen in every language ──────────────────────────────

def _all(net: str) -> dict[str, tuple]:
    """name -> (screen, the values it must show)."""
    value = dict(low=115, high=5000, network=net)
    run = lambda d: {**d, "network": net}  # noqa: E731
    pepe = dict(market="kPEPE", bought=1234567.5, bought_value=0.5, shorted=1234567.5, shorted_value=0.5)
    return {
        "other_bots": (bots.other_bots(network=net), []),
        "volume": (bots.volume(VOL, free=1240.5, network=net), ["$10,000", "$1.80", "$7.20", "−$10.00", "$1,240.50"]),
        "volume_fast": (bots.volume(replace(VOL, fast=True, stop_loss=5), free=None, network=net), ["$7.20", "$6,944"]),
        "volume_consent": (bots.volume_consent(VOL, nadobro_part=1, network=net, updated_at=AT_1120),
                           ["$10,000", "$1.80", "$7.20", "$1.00", "−$10.00"]),
        "volume_consent_fast": (bots.volume_consent(replace(VOL, fast=True), nadobro_part=0, network=net,
                                                    updated_at=None), ["$7.20"]),
        "volume_per_order": (bots.volume_per_order(VOL, **value), ["$120", "42", "$115", "$5,000"]),
        "volume_target": (bots.volume_target(VOL, **value), ["$10,000", "$7.20"]),
        "volume_stop_loss": (bots.volume_stop_loss(VOL, low=60, high=5, network=net), ["−$10.00", "$60", "$5"]),
        "volume_take_profit": (bots.volume_take_profit(replace(VOL, take_profit=20), **value), ["+$20.00", "$7.20"]),
        "volume_take_profit_off": (bots.volume_take_profit(VOL, **value), []),
        "volume_stop_loss_live": (bots.volume_stop_loss(VOL, live=True, **value), ["−$10.00"]),
        "volume_take_profit_live": (bots.volume_take_profit(replace(VOL, take_profit=20), live=True, **value), ["+$20.00"]),
        "dn_stop_loss_live": (bots.dn_stop_loss(DN, live=True, **value), ["$500"]),
        "dn_take_profit_live": (bots.dn_take_profit(DN, live=True, **value), ["$500"]),
        "volume_market": (bots.volume_market(VOL, [("BTC", "KBTC"), ("ETH", "WETH")], network=net), []),
        "volume_market_none": (bots.volume_market(VOL, [], network=net), []),
        "volume_raised": (bots.volume(replace(VOL, per_order=100, smallest=115), free=1, network=net),
                          ["$115", "$100"]),
        "volume_changed": (bots.volume_consent(replace(VOL, take_profit=20), nadobro_part=1, network=net,
                                               updated_at=None, changed=True), ["+$20.00"]),
        "volume_with_target": (bots.volume_running(**{**run(VOL_RUN), "take_profit": 20}), ["+$20.00"]),
        "volume_running": (bots.volume_running(**run(VOL_RUN)), ["$4,600", "$3.12", "−$10.00", "0.0012 BTC", "1h 5m"]),
        "volume_won": (bots.volume_running(**{**run(VOL_RUN), "result": 2, "held": None}), ["+$2.00"]),
        "volume_over": (bots.volume_running(**{**run(VOL_RUN), "result": -11, "held": 0}), ["$11.00"]),
        "volume_waiting": (bots.volume_waiting(**run(WAIT_RUN)), ["$4,600", "−$3.12", "−$10.00", "1h 5m"]),
        "volume_stop": (bots.volume_stop(**run(VOL_STOP)), ["0.0012 BTC", "$120.00", "$4,600", "−$3.12"]),
        "volume_stop_flat": (bots.volume_stop(**{**run(VOL_STOP), "held": 0}), []),
        "volume_stop_unknown": (bots.volume_stop(**{**run(VOL_STOP), "held": None}), []),
        "dn": (bots.dn(DN, network=net), ["+$0.35", "+$1.50", "−$1.15", "24h", "ETH"]),
        "dn_loss": (bots.dn(replace(DN, funding=-2, rounds=3), network=net), ["−$3.15", "−$9.45"]),
        "dn_review": (bots.dn_review(DN, free=1240.5, network=net, updated_at=AT_1120),
                      ["$500", "+$0.35", "+$1.50", "−$1.15", "24h"]),
        "dn_review_short": (bots.dn_review(DN, free=20, network=net, updated_at=None), ["$1,000", "$20.00"]),
        "dn_per_side": (bots.dn_per_side(DN, free=1240.5, **value), ["$1,000", "$500", "$1,240.50"]),
        "dn_time_limit": (bots.dn_time_limit(DN, network=net), ["+$1.50"]),
        "dn_repeat": (bots.dn_repeat(replace(DN, rounds=2), network=net), ["+$0.70"]),
        "not_read": (bots.not_read("strategy:preview:vol"), []),
        "volume_short": (bots.volume(VOL, free=20, network=net), ["$120", "$20.00"]),
        "dn_too_small": (bots.dn(replace(DN, per_side=50, minimum=100, smallest=115), network=net), ["$100", "$50"]),
        "dn_exits": (bots.dn(replace(DN, stop_loss=25, take_profit=50), network=net), ["−$25.00", "+$50.00"]),
        "dn_raised": (bots.dn_review(replace(DN, per_side=100, smallest=115, stop_loss=5), free=1, network=net,
                                     updated_at=None, changed=True), ["$115", "$100", "−$5.00"]),
        "dn_stop_loss": (bots.dn_stop_loss(replace(DN, stop_loss=25), **value), ["−$25.00", "$500"]),
        "dn_stop_loss_off": (bots.dn_stop_loss(DN, **value), ["$500"]),
        "dn_take_profit": (bots.dn_take_profit(replace(DN, take_profit=25), **value), ["+$25.00", "$500"]),
        "dn_market": (bots.dn_market(DN, [bots.DnMarket("ETH", 0.03), bots.DnMarket("BTC", -0.01),
                                          bots.DnMarket("SOL", None)], network=net), ["+0.03%", "−0.01%", "SOL"]),
        "dn_market_none": (bots.dn_market(DN, [], network=net), []),
        "dn_running_exits": (bots.dn_running(**{**run(DN_RUN), "stop_loss": 25, "take_profit": 50}),
                             ["−$25.00", "+$0.42", "+$50.00"]),
        "dn_running": (bots.dn_running(**run(DN_RUN)), ["+$0.42", "0.125 ETH", "$500.50", "+$0.31", "20h 48m"]),
        "dn_small_coin": (bots.dn_running(**{**run(DN_RUN), **pepe}), ["1,234,567.5 kPEPE", "$0.50"]),
        "dn_flat": (bots.dn_running(**{**run(DN_RUN), "bought": 0, "shorted": 0}), []),
        "dn_long_left": (bots.dn_one_side(market="ETH", side="long", size=0.125, value=500, run_id=7, network=net), ["0.125 ETH"]),
        "dn_short_left": (bots.dn_one_side(market="ETH", side="short", size=None, value=None, run_id=7, network=net), ["ETH"]),
        "dn_stop": (bots.dn_stop(**run(DN_STOP)), ["0.125 ETH", "$500.50", "+$0.42"]),
        "dn_stop_flat": (bots.dn_stop(**{**run(DN_STOP), "bought": 0, "shorted": 0}), []),
        "copy_who": (bots.copy_who(network=net), []),
        "bad_word": (bots.copy_bad_address("hi", network=net), []),
        "bad_length": (bots.copy_bad_address("0x12", network=net), ["42", "4"]),
        "bad_letters": (bots.copy_bad_address("0x" + "z" * 40, network=net), []),
        "bad_key": (bots.copy_bad_address("f" * 64, network=net), []),
        "top_traders": (bots.top_traders(TRADERS, page=1, has_more=True, network=net), ["+42.1%", "+18%", "24"]),
        "top_none": (bots.top_traders(None, page=0, has_more=False, network=net), []),
        "top_empty": (bots.top_traders([], page=0, has_more=False, network=net), []),
        "copy_setup": (bots.copy_setup(COPY, network=net), ["$500", "$50", "10x", "−$100.00", "0x4b1d…77e0"]),
        "copy_no_stop": (bots.copy_setup(replace(COPY, stop_loss=0), network=net), ["$500"]),
        "copy_total": (bots.copy_total(COPY, free=1240.5, **value), ["$500", "10", "$1,240.50"]),
        "copy_per_trade": (bots.copy_per_trade(COPY, **value), ["$50", "10x", "$500"]),
        "copy_leverage": (bots.copy_leverage(COPY, highest=20, network=net), ["10x", "20"]),
        "copy_stop_loss": (bots.copy_stop_loss(COPY, **value), ["−$100.00"]),
        "copy_stop_off": (bots.copy_stop_loss(replace(COPY, stop_loss=0), **value), ["$115", "$5,000"]),
        "copy_running": (bots.copy_running(**run(COPY_RUN)), ["+$12.80", "2d 4h", "−$100.00", "0x4b1d…77e0"]),
        "copy_unknown": (bots.copy_running(**{**run(COPY_RUN), "result": None, "open_positions": None}), ["−$100.00"]),
        "copy_no_limit": (bots.copy_running(**{**run(COPY_RUN), "stop_loss": 0}), ["+$12.80"]),
        "copy_limit_unknown": (bots.copy_running(**{**run(COPY_RUN), "stop_loss": None}), ["+$12.80"]),
        "copy_list": (bots.copy_list([
            bots.CopyLine(TRADER, 9, 12.8, 1), bots.CopyLine(OTHER, 10, -2.3, 2, "paused"),
            bots.CopyLine("0x7a11" + "c" * 32 + "9f03", 11, 0, 0, "paused"),
            bots.CopyLine("0x8b22" + "d" * 32 + "1c04", 12, 1, 3, "stopping")], most=5, network=net),
            ["+$11.50", "+$12.80", "−$2.30", "0x4b1d…77e0"]),
        "copy_list_full": (bots.copy_list([bots.CopyLine(TRADER, 9, None, None)], most=1, network=net), ["1"]),
        "copy_take_profit": (bots.copy_take_profit(replace(COPY, take_profit=250), **value), ["+$250.00"]),
        "copy_exit_running": (bots.copy_stop_loss(COPY, copy_id=9, **value), ["−$100.00"]),
        "copy_settings_paused": (bots.copy_settings(replace(COPY, take_profit=50), copy_id=9, network=net, paused=True),
                                 ["$500", "+$50.00"]),
        "copy_stopping": (bots.copy_stopping(trader=TRADER, open_positions=2, copy_id=9, network=net), ["2"]),
        "copy_stopping_flat": (bots.copy_stopping(trader=TRADER, open_positions=0, copy_id=9, network=net), []),
        "copy_stopped": (bots.copy_stopped(trader=TRADER, result=-4.2, network=net), ["−$4.20", "0x4b1d…77e0"]),
        **{f"copy_stopped_{e}": (bots.copy_stopped(trader=TRADER, result=-4.2, network=net, ended=e),
                                 ["−$4.20", "0x4b1d…77e0"]) for e in ("stop_loss", "take_profit")},
        "copy_who_admin": (bots.copy_who(network=net, admin=True), []),
        "copy_changed": (bots.copy_setup(COPY, network=net, changed=True), ["$500"]),
        "copy_settings": (bots.copy_settings(COPY, copy_id=9, network=net), ["$500", "$50", "10x"]),
        "copy_paused": (bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=100, take_profit=50, copy_id=9,
                                         network=net), ["2", "−$100.00", "+$50.00"]),
        "copy_paused_bare": (bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=0, take_profit=0, copy_id=9,
                                              network=net), ["2"]),
        "copy_paused_waits": (bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=100, take_profit=0, copy_id=9,
                                               network=net, exits_work=False), ["2", "−$100.00"]),
        "copy_settings_waits": (bots.copy_settings(COPY, copy_id=9, network=net, paused=True, exits_work=False),
                                ["$500", "$50", "10x"]),
        "copy_paused_flat": (bots.copy_paused(trader=TRADER, open_positions=0, stop_loss=100, take_profit=0, copy_id=9,
                                              network=net), []),
        "copy_paused_unknown": (bots.copy_paused(trader=TRADER, open_positions=None, stop_loss=100, take_profit=0,
                                                 copy_id=9, network=net, restarted=False), ["−$100.00"]),
        "copy_stop": (bots.copy_stop(trader=TRADER, open_positions=2, result=-4.2, copy_id=9, network=net,
                                     updated_at=AT_1120), ["2", "−$4.20"]),
        "copy_stop_flat": (bots.copy_stop(trader=TRADER, open_positions=0, result=1, copy_id=9, network=net,
                                          updated_at=None), ["+$1.00"]),
    }


@pytest.mark.parametrize("network", ["mainnet", "testnet"])
@pytest.mark.parametrize("lang", ["en", "zh", "fr", "ar", "ru", "ko"])
def test_every_screen_in_every_language(lang, network, monkeypatch):
    missing = []
    monkeypatch.setattr(i18n, "_record_missing", lambda *a: missing.append(a))
    with language_context(lang):
        screens = _all(network)
    assert not missing
    for name, (screen, values) in screens.items():
        text = text_of(screen)
        assert all(v in text for v in values), (name, text)
        assert "{" not in text and "None" not in text, (name, text)
        # One bold first line, and at most the one figure that matters besides it.
        assert text.count("**") in (2, 4) and (lang != "en" or text.startswith("**")), (name, text)
        # Rules of the short screens: no joined trail lines, no quote blocks, dots only for an exception.
        shown = screen.text + "\n" + "\n".join(b.text for row in screen.keyboard.inline_keyboard for b in row)
        for banned in ("·", "|", "<blockquote", "🟢", "⚪", "Mainnet", "Updated"):
            assert banned not in shown, (name, banned, shown)
        # Real money is the normal case and is not labelled. The network itself can be what was not read.
        on_testnet = text.split("\n")[1:2] == ["Testnet"]
        assert on_testnet == (network == "testnet" and name != "not_read"), (name, text)
        assert text.count("**") % 2 == 0 and len(screen.text) < 4096
        labels = [b.text for row in screen.keyboard.inline_keyboard for b in row]
        assert len(labels) == len(set(labels)), name


def test_every_function_of_the_module_is_rendered_above():
    public = {n for n, f in vars(bots).items() if callable(f) and getattr(f, "__module__", "") == bots.__name__
              and not n.startswith("_") and n[0].islower() and not n.endswith("_action")}
    drawn = set(_all("mainnet")) | {"dn_one_side", "copy_bad_address"}
    assert public <= drawn


def test_volume_waiting_without_a_stop_loss_does_not_name_one():
    text = text_of(bots.volume_waiting(**{**WAIT_RUN, "stop_loss": 0}))
    assert "\nResult  −$3.12 after fees\nNo stop loss\n" in text and "$0.00" not in text
    assert "Until prices are back it cannot sell what it holds." in text and "at the stop loss" not in text


def test_nothing_is_agreed_to_while_nadobros_part_is_unknown():
    assert not green(bots.volume_consent(VOL, nadobro_part=None, network="mainnet", updated_at=None))
    assert green(bots.volume_consent(VOL, nadobro_part=1, network="mainnet", updated_at=None))


def test_stopping_delta_neutral_with_one_side_left_does_not_speak_of_both():
    one = text_of(bots.dn_stop(**{**DN_STOP, "bought": 0, "shorted_value": -500.5}))
    assert "Sells" not in one and "Buys back  0.125 ETH, about $500.50" in one
    assert "Sells  0.125 ETH" in text_of(bots.dn_stop(**DN_STOP))


def test_a_recovery_phrase_sent_as_an_address_is_a_warning():
    screen = bots.copy_bad_address("apple " * 12, network="mainnet")
    assert "apple" not in text_of(screen)
    assert text_of(screen) == ("**That looks like a private key or a recovery phrase**\n"
                               "🔴 Delete your message now. If it was one, move your money to a new wallet.")


def test_the_other_side_is_closed_by_the_run_it_belongs_to():
    screen = bots.dn_one_side(market="VERYLONGMARKETNAME", side="short", size=1.5, value=1, run_id=7, network="mainnet")
    assert actions(screen)["Close the other side"] == "x:res:both:m:7"


# ── limits that can be changed ──────────────────────────────────

def test_the_exits_of_a_running_copy_can_be_changed_from_its_settings():
    screen = bots.copy_settings(replace(COPY, take_profit=50), copy_id=9, network="mainnet")
    assert buttons_of(screen) == ["Stop loss: $100|Take profit: $50", "Pause copying", "Back"]
    assert actions(screen)["Stop loss: $100"] == "x:copy:exit:m:9:sl"
    assert text_of(screen) == ("**Your limits for 0x4b1d…77e0**\n\nTotal  up to $500\n"
                               "Per trade  up to $50 margin, 10x at most\nStop loss  −$100.00\nTake profit  +$50.00")
    page = bots.copy_stop_loss(COPY, copy_id=9, low=0.25, high=500, network="mainnet")
    assert actions(page)["No stop loss"] == "x:copy:exit:m:9:sl:0"
    assert actions(page)["✓ $100"] == "x:copy:exit:m:9:sl:100" and actions(page)["Back"] == "x:copy:set:9"
    off = bots.copy_take_profit(COPY, copy_id=9, low=0.25, high=1000, network="testnet")
    assert actions(off)["✓ No take profit"] == "x:copy:exit:t:9:tp:0"
    assert "\nNo take profit\n" in text_of(off)


def test_an_order_below_the_minimum_says_what_will_be_traded():
    small = replace(VOL, per_order=100, smallest=115)
    line = "Every order is raised from $100 to $115, the smallest allowed."
    assert line in text_of(bots.volume(small, free=1, network="mainnet"))
    assert line in text_of(bots.volume_consent(small, nadobro_part=1, network="mainnet", updated_at=None))
    assert "raised" not in text_of(bots.volume(replace(VOL, smallest=115), free=1, network="mainnet"))
    review = text_of(bots.dn_review(replace(DN, per_side=100, smallest=115), free=1, network="mainnet", updated_at=None))
    assert "\nBuys  $115 of ETH\nShorts  $115 of ETH at 1x\n" in review
    assert review.count("Each side is raised from $100 to $115, the smallest allowed.") == 1


def test_delta_neutral_says_no_stop_loss_only_while_there_is_none():
    with_stop = replace(DN, stop_loss=25)
    for screen in (bots.dn(with_stop, network="mainnet"), bots.dn_review(with_stop, free=1, network="mainnet", updated_at=None),
                   bots.dn_running(**{**DN_RUN, "stop_loss": 25})):
        assert "No stop loss" not in text_of(screen) and "not set" not in text_of(screen)
        assert "−$25.00" in text_of(screen)
    assert "\nNo stop loss\n" in text_of(bots.dn_running(**DN_RUN))
    assert text_of(bots.dn_review(DN, free=1, network="mainnet", updated_at=None)).endswith("\nNo stop loss")
    page = bots.dn_stop_loss(with_stop, low=0.25, high=500, network="mainnet")
    assert buttons_of(page) == ["$10|✓ $25", "$50|$100", "No stop loss", "Back"]
    assert text_of(bots.dn_stop_loss(DN, low=0.25, high=500, network="mainnet")).split("\n")[1] == "No stop loss"


@pytest.mark.parametrize("words", ["Stop loss  off", "Stop loss  not set", "Stop loss  none", "is set.", "Not set",
                                   "Take profit  off", "Without stop loss", "Without take profit"])
def test_a_missing_stop_loss_or_take_profit_has_one_wording(words):
    net, value = "mainnet", dict(low=0.25, high=500, network="mainnet")
    bare_vol, bare_dn, bare_copy = replace(VOL, stop_loss=0), DN, replace(COPY, stop_loss=0)
    for screen in (
        bots.volume(bare_vol, free=1, network=net), bots.volume_consent(bare_vol, nadobro_part=1, network=net, updated_at=None),
        bots.volume_stop_loss(bare_vol, **value), bots.volume_take_profit(bare_vol, **value),
        bots.volume_running(**{**VOL_RUN, "stop_loss": 0}), bots.volume_waiting(**{**WAIT_RUN, "stop_loss": 0}),
        bots.dn(bare_dn, network=net), bots.dn_review(bare_dn, free=1, network=net, updated_at=None),
        bots.dn_stop_loss(bare_dn, **value), bots.dn_take_profit(bare_dn, **value), bots.dn_running(**DN_RUN),
        bots.copy_setup(bare_copy, network=net), bots.copy_stop_loss(bare_copy, **value),
        bots.copy_take_profit(bare_copy, **value), bots.copy_running(**{**COPY_RUN, "stop_loss": 0}),
        bots.copy_settings(bare_copy, copy_id=9, network=net),
        bots.copy_paused(trader=TRADER, open_positions=2, stop_loss=0, take_profit=0, copy_id=9, network=net),
    ):
        assert words not in text_of(screen) and words not in " ".join(buttons_of(screen))


def test_a_stop_loss_or_take_profit_changed_while_the_bot_runs_says_it_applies_now():
    line, value = "Applies to your running bot now.", dict(low=0.25, high=500, network="mainnet")
    pages = ((bots.volume_stop_loss, VOL), (bots.volume_take_profit, replace(VOL, take_profit=20)),
             (bots.dn_stop_loss, replace(DN, stop_loss=25)), (bots.dn_take_profit, replace(DN, take_profit=25)),
             (bots.dn_stop_loss, DN), (bots.dn_take_profit, DN))
    for page, setup in pages:
        live = text_of(page(setup, live=True, **value)).split("\n")
        # Directly under the figure it is about, and only once.
        assert live[2] == line and live.count(line) == 1, live
        assert line not in text_of(page(setup, **value))
        assert actions(page(setup, live=True, **value))["Back"] == bots.OPEN_BOT
    assert text_of(bots.volume_stop_loss(VOL, live=True, **value)) == (
        "**Stop loss**\nStops at  −$10.00 after fees\nApplies to your running bot now.\n\nTap one, or type $0.25 to $500.")
    on_testnet = text_of(bots.dn_stop_loss(replace(DN, stop_loss=25), live=True, **{**value, "network": "testnet"}))
    assert on_testnet.split("\n")[:4] == ["**Stop loss**", "Testnet", "Stops at  −$25.00 after fees", line]


def test_an_unknown_target_is_called_loading():
    waiting = text_of(bots.volume_waiting(**{**WAIT_RUN, "target": None}))
    assert "\nTraded  $4,600, target loading\n" in waiting and "of loading" not in waiting
    review = text_of(bots.volume_stop(market="BTC", held=0.0012, held_value=120, traded=0, target=None, result=-3.12,
                                      run_id=7, network="mainnet", updated_at=None))
    assert "\nTraded  $0, target loading\n" in review and "of loading" not in review


def test_copies_start_at_one_hundred_dollars_a_trade():
    assert min(bots.COPY_TRADES) == 100


def test_the_list_of_copies_opens_each_and_starts_another():
    lines = [bots.CopyLine(TRADER, 9, 12.8, 1), bots.CopyLine(OTHER, 10, None, 2, "paused")]
    screen = bots.copy_list(lines, most=5, network="mainnet")
    assert actions(screen)["0x9c2e…41aa"] == "x:copy:run:10" and actions(screen)["Copy another trader"] == "x:copy:who"
    text = text_of(screen)
    assert text.startswith("**loading** after fees, all copies\n")
    assert "\n0x4b1d…77e0  +$12.80, 1 open\n🔴 0x9c2e…41aa  loading, paused, 2 open" in text
    full = bots.copy_list(lines, most=2, network="mainnet")
    assert "Copy another trader" not in actions(full) and "Stop one to start another." in text_of(full)


def test_a_side_below_the_minimum_of_nado_has_no_start():
    small = replace(DN, per_side=50, minimum=100, smallest=115)
    screen = bots.dn(small, network="mainnet")
    assert actions(screen)["Choose a larger size"] == bots.DN_PER_SIDE and "Review" not in actions(screen)
    review = bots.dn_review(small, free=1, network="mainnet", updated_at=None)
    assert not green(review) and "\nBuys  $50 of ETH\n" in text_of(review)
    assert "Nado takes $100 or more per side here. $50 cannot start." in text_of(review)
