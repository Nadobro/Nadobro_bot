"""Volume, Delta Neutral and Copy trading: the approved screens and their other states."""
from __future__ import annotations

from dataclasses import replace

import pytest

from src.nadobro import i18n
from src.nadobro.i18n import language_context
from src.nadobro.screens import bots, kit
from src.nadobro.screens.bots import CopySetup, DnSetup, TopTrader, VolumeSetup
from tests.screens.approved import APPROVED
from tests.screens.design import buttons_of, text_of

AT_1120 = 1798111200
AT_0830 = 1798101000
TRADER = "0x4b1d" + "a" * 32 + "77e0"
OTHER = "0x9c2e" + "b" * 32 + "41aa"

VOL = VolumeSetup(market="BTC", product="KBTC", per_order=120, target=10000, stop_loss=10, fast=False,
                  cost_waiting=1.8, cost_at_once=7.2)
DN = DnSetup(market="ETH", per_side=500, hold_seconds=86400, funding=1.5, costs=1.15)
COPY = CopySetup(trader=TRADER, total=500, per_trade=50, leverage=10, stop_loss=100)
VOL_RUN = dict(market="BTC", traded=4600, target=10000, result=-3.12, stop_loss=10, held=0.0012, held_value=120,
               open_orders=1, seconds=3900, run_id=77, network="mainnet", updated_at=AT_1120)
DN_RUN = dict(market="ETH", result=0.42, funding=0.31, bought=0.125, bought_value=500, shorted=0.125,
              shorted_value=500.5, closes_in=74880, seconds=11520, run_id=78, network="mainnet", updated_at=AT_1120)
COPY_RUN = dict(trader=TRADER, result=12.8, stop_loss=100, open_positions=1, seconds=187200, copy_id=9,
                network="mainnet", updated_at=AT_0830)
WAIT_RUN = {k: v for k, v in VOL_RUN.items() if k != "open_orders"}
DN_STOP = {k: v for k, v in DN_RUN.items() if k not in ("closes_in", "seconds")}
VOL_STOP = {k: v for k, v in VOL_RUN.items() if k not in ("stop_loss", "open_orders", "seconds")}
TRADERS = [TopTrader(TRADER, 42.14, 24), TopTrader(OTHER, 18.0, 11)]


def actions(screen) -> dict[str, str]:
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row}


def green(screen) -> list[str]:
    return [label for row in buttons_of(screen) for label in row.split("|") if "{green}" in label]


@pytest.mark.parametrize("sid, screen", [
    ("bots", lambda: bots.other_bots(network="mainnet")),
    ("volume", lambda: bots.volume(VOL, free=1240.5, network="mainnet")),
    ("consent", lambda: bots.volume_consent(VOL, nadobro_part=1, network="mainnet", updated_at=AT_1120)),
    ("dn", lambda: bots.dn(DN, network="mainnet")),
    ("copy_who", lambda: bots.copy_who(network="mainnet")),
    ("copy", lambda: bots.copy_setup(COPY, network="mainnet")),
    ("copy_running", lambda: bots.copy_running(**COPY_RUN)),
])
def test_the_approved_screens(sid, screen):
    text, buttons = APPROVED[sid]
    assert text_of(screen()) == text
    assert buttons_of(screen()) == buttons


# ── Volume ──────────────────────────────────────────────────────

def test_fast_volume_shows_one_cost_the_higher_one():
    fast = replace(VOL, fast=True)
    page = bots.volume(fast, free=1240.5, network="mainnet")
    assert text_of(page).startswith("**$10,000 of volume for $7.20**")
    assert buttons_of(page)[0] == "Market: BTC|Speed: Fast"
    review = text_of(bots.volume_consent(fast, nadobro_part=1, network="mainnet", updated_at=None))
    assert "**Pay about $7.20 for this?**" in review and "|Every order trades at once  about **$7.20**" in review
    assert "$1.80" not in review


def test_the_speed_button_carries_the_speed_it_switches_to():
    slow, fast = bots.volume(VOL, free=1, network="mainnet"), bots.volume(replace(VOL, fast=True), free=1, network="mainnet")
    assert actions(slow)["Speed: Slow"].endswith(":taker") and actions(fast)["Speed: Fast"].endswith(":twap")


@pytest.mark.parametrize("setup", [replace(VOL, cost_at_once=None), replace(VOL, cost_waiting=None),
                                   replace(VOL, fast=True, cost_at_once=None)])
def test_volume_cannot_go_on_to_a_start_while_its_cost_is_unknown(setup):
    page = bots.volume(setup, free=None, network="mainnet")
    assert "for loading" in text_of(page) and "$0.00" not in text_of(page)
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
    line = "The costs can reach your stop loss first, after about **$6,944** of volume."
    tight = replace(VOL, stop_loss=5)
    assert line in text_of(bots.volume(tight, free=1, network="mainnet"))
    assert line in text_of(bots.volume_consent(tight, nadobro_part=1, network="mainnet", updated_at=None))
    assert "reach your stop loss first" not in text_of(bots.volume(VOL, free=1, network="mainnet"))


def test_volume_without_a_stop_loss_never_shows_a_zero_limit():
    page = bots.volume(replace(VOL, stop_loss=0), free=1, network="mainnet")
    assert "|Stop loss  **not set**" in text_of(page) and "Stop loss: Off" in buttons_of(page)
    assert not green(bots.volume_consent(replace(VOL, stop_loss=None), nadobro_part=1, network="mainnet",
                                         updated_at=None))


def test_volume_on_testnet_is_test_money():
    review = bots.volume_consent(VOL, nadobro_part=0, network="testnet", updated_at=None)
    assert "Test money · Testnet" in text_of(review) and "Real money" not in text_of(review)
    assert "Nadobro's part" not in text_of(review)
    assert green(review) == ["Start on Testnet {green}"]


def test_volume_running():
    screen = bots.volume_running(**VOL_RUN)
    assert text_of(screen) == """**$4,600 traded for $3.12** · BTC spot
🟢 Running for 1h 5m · Mainnet

−$10.00 ──────●───┼
Stop loss −$10.00, about **$6.88** away.

|Target  **$10,000**
|Holds  **0.0012 BTC**, $120.00
|Orders waiting  **1**

_Updated 11:20_"""
    assert buttons_of(screen) == ["Trades", "Stop bot {red}", "Refresh|Home"]


@pytest.mark.parametrize("result, head", [
    (0.4, "**$4,600 traded, +$0.40 after fees**"), (0, "**$4,600 traded, $0.00 after fees**"),
    (None, "**$4,600 traded, loading after fees**"),
])
def test_volume_running_without_a_loss(result, head):
    text = text_of(bots.volume_running(**{**VOL_RUN, "result": result, "held": 0}))
    assert text.startswith(head) and "|Holds  **nothing**" in text


def test_a_run_past_its_stop_loss_never_shows_a_distance():
    text = text_of(bots.volume_running(**{**VOL_RUN, "result": -10.4}))
    assert "Stop loss −$10.00 is reached." in text and "away" not in text


def test_volume_waiting_says_what_the_stop_loss_cannot_do():
    text = text_of(bots.volume_waiting(**WAIT_RUN))
    assert text.startswith("**No live BTC price, so no orders now**\nVolume · BTC spot\n🟡 Waiting for 1h 5m · Mainnet")
    assert "|Traded  **$4,600** of $10,000" in text and "|Result  **−$3.12** after fees, stop loss −$10.00" in text
    assert "not even at the stop loss" in text
    assert "not even at the stop loss" in text_of(bots.volume_waiting(**{**WAIT_RUN, "held": None}))
    assert "not even at the stop loss" not in text_of(bots.volume_waiting(**{**WAIT_RUN, "held": 0}))


@pytest.mark.parametrize("held, line", [
    (0.0012, "|Sells  **0.0012 BTC**, about $120.00"), (0, "|Sells  **nothing**"), (None, "|Sells  **loading**"),
])
def test_stop_volume_says_what_is_sold(held, line):
    screen = bots.volume_stop(**{**VOL_STOP, "held": held})
    assert line in text_of(screen) and "about **−$3.12** after fees" in text_of(screen)
    assert ("market price" in text_of(screen)) == (held != 0)
    assert buttons_of(screen) == ["Stop Volume {red}", "Let it run"]


# ── Delta Neutral ───────────────────────────────────────────────

def test_delta_neutral_expected_to_lose_says_so():
    text = text_of(bots.dn(replace(DN, funding=0.5), network="mainnet"))
    assert text.startswith("**About −$0.65 after 24h") and "expected to lose money" in text
    assert "Funding is against you now" not in text


def test_delta_neutral_that_pays_funding_says_so():
    text = text_of(bots.dn_review(replace(DN, funding=-0.8), free=1240.5, network="mainnet", updated_at=None))
    assert "about **−$0.80** at today's rate" in text and "about **−$1.95** after 24h" in text
    assert "Funding is against you now" in text and "expected to lose money" in text


def test_delta_neutral_review():
    screen = bots.dn_review(DN, free=1240.5, network="mainnet", updated_at=AT_1120)
    assert text_of(screen) == """**Start Delta Neutral on ETH?** · Mainnet
Real money

|Buys  **$500** of ETH
|Shorts  **$500** of ETH, at 1x
|Stop loss  **none**, this bot does not have one
|Funding in 24h  about **+$1.50** at today's rate
|Fees and price gap  about **−$1.15**
|Expected  about **+$0.35** after 24h
|Free to use  **$1,240.50**

After 24h, or earlier if funding turns against you or the two sides stop matching, it closes both sides at the market price.

If Nadobro restarts, the bot stops and both sides stay open. You get a message.

_Updated 11:20_"""
    assert buttons_of(screen) == ["Start with real money {green}", "Change"]


def test_delta_neutral_review_on_testnet_and_without_figures():
    test = bots.dn_review(DN, free=1, network="testnet", updated_at=None)
    assert "Test money" in text_of(test) and green(test) == ["Start on Testnet {green}"]
    unknown = bots.dn_review(replace(DN, funding=None), free=None, network="mainnet", updated_at=None)
    assert not green(unknown) and "Expected  about **loading**" in text_of(unknown)
    assert "$0.00" not in text_of(unknown)


def test_more_rounds_show_the_result_of_all_of_them():
    three = replace(DN, rounds=3)
    screen = bots.dn(three, network="mainnet")
    assert "|Rounds  **3**, about **+$1.05** in all" in text_of(screen)
    assert "Time limit: 24h|Rounds: 3" in buttons_of(screen)
    assert "✓ Once|Rounds: 2" in buttons_of(bots.dn_repeat(DN, network="mainnet"))


def test_delta_neutral_running():
    assert text_of(bots.dn_running(**DN_RUN)) == """**+$0.42 after fees** · Delta Neutral ETH
🟢 Running for 3h 12m · Mainnet

|Bought  **0.125 ETH**, $500.00
|Shorted  **0.125 ETH**, $500.50
|Funding so far  **+$0.31**
|Closes in  **20h 48m**

No stop loss. It closes earlier if funding turns against you or the two sides stop matching.

_Updated 11:20_"""


def test_delta_neutral_between_two_rounds_holds_nothing():
    text = text_of(bots.dn_running(**{**DN_RUN, "bought": 0, "shorted": 0, "closes_in": None}))
    assert "|Holds  **nothing**" in text and "Closes in" not in text


@pytest.mark.parametrize("side, gone, still, risk", [
    ("long", "|ETH short  **not open**", "**0.125 ETH** bought, about $500.00", "If ETH falls, you lose money."),
    ("short", "|ETH bought  **not open**", "**0.125 ETH** short, about $500.00", "If ETH rises, you lose money."),
])
def test_one_side_open_names_the_risk_of_that_side(side, gone, still, risk):
    screen = bots.dn_one_side(market="ETH", side=side, size=0.125, value=500, network="mainnet")
    text = text_of(screen)
    assert text.startswith("**Only one side is open** · Mainnet\n🔴 Needs you · Delta Neutral ETH")
    assert gone in text and still in text and risk in text
    # Bought coins are not a position, so there is none to view.
    look = "Portfolio" if side == "long" else "View position"
    assert buttons_of(screen) == ["Close the other side {red}", f"{look}|Home"]
    assert actions(screen)[look] == ("portfolio:view" if side == "long" else "x:tr:pos:m:ETH")
    assert actions(screen)["Close the other side"] == f"x:dn:close:m:ETH:{side}:0.125"


def test_one_side_refuses_a_side_it_does_not_know():
    with pytest.raises(ValueError):
        bots.dn_one_side(market="ETH", side="buy", size=1, value=1, network="mainnet")


def test_stop_delta_neutral_sells_one_side_and_buys_back_the_other():
    text = text_of(bots.dn_stop(**DN_STOP))
    assert "|Sells  **0.125 ETH**, about $500.00\n|Buys back  **0.125 ETH**, about $500.50" in text
    assert "|Closes  **nothing**, nothing is open" in text_of(bots.dn_stop(**{**DN_STOP, "bought": 0, "shorted": 0}))
    one = text_of(bots.dn_stop(**{**DN_STOP, "bought": 0}))
    assert "Sells" not in one and "Buys back  **0.125 ETH**" in one


# ── Copy trading ────────────────────────────────────────────────

def test_copy_without_a_stop_loss_says_what_can_be_lost():
    screen = bots.copy_setup(replace(COPY, stop_loss=0), network="mainnet")
    text = text_of(screen)
    assert "|Stop loss  **not set**" in text and "more than the $500, up to your whole account" in text
    assert "Leverage: 10x|Stop loss: Off" in buttons_of(screen)
    assert "x:copy:sl:0" in actions(bots.copy_stop_loss(COPY, low=5, high=500, network="mainnet")).values()


def test_copy_on_testnet_and_with_an_unknown_limit():
    test = bots.copy_setup(COPY, network="testnet")
    assert "Test money" in text_of(test) and green(test) == ["Start on Testnet {green}"]
    unknown = bots.copy_setup(replace(COPY, stop_loss=None), network="mainnet")
    assert not green(unknown) and "|Stop loss  **loading**" in text_of(unknown)


def test_copy_running_at_a_loss_and_without_a_stop_loss():
    loss = text_of(bots.copy_running(**{**COPY_RUN, "result": -40}))
    assert loss.startswith("**−$40.00 after fees**") and "about **$60.00** away" in loss
    bare = text_of(bots.copy_running(**{**COPY_RUN, "stop_loss": 0}))
    assert "**No stop loss.**" in bare and "┼" not in bare
    unknown = text_of(bots.copy_running(**{**COPY_RUN, "result": None, "open_positions": None}))
    assert "**loading after fees**" in unknown and "Stop loss −$100.00.\n" in unknown and "away" not in unknown
    assert "|Open positions  **loading**" in unknown


def test_copy_paused_after_a_restart():
    screen = bots.copy_paused(trader=TRADER, open_positions=2, copy_id=9, network="mainnet")
    assert text_of(screen) == """**Your open copies have no stop loss now** · Mainnet
🔴 Needs you · Copy trading is paused

|Trader  0x4b1d…77e0
|Open positions  **2**
|Stop loss  **off** until you resume

Nadobro restarted, and a restart never resumes copying for you.
If the trader closes a position now, your copy of it stays open."""
    assert buttons_of(screen) == ["Resume copying {green}|Stop copying {red}", "Portfolio|Home"]


def test_copy_paused_only_claims_what_is_known():
    empty = text_of(bots.copy_paused(trader=TRADER, open_positions=0, copy_id=9, network="mainnet"))
    assert "nothing is open" in empty and "⚪ Stopped" in empty and "🔴" not in empty
    unknown = text_of(bots.copy_paused(trader=TRADER, open_positions=None, copy_id=9, network="mainnet"))
    assert "Copies may be open" in unknown and "|Open positions  **loading**" in unknown
    mine = text_of(bots.copy_paused(trader=TRADER, open_positions=1, copy_id=9, network="mainnet", restarted=False))
    assert "You paused copying." in mine and "restarted" not in mine


def test_stop_copying_review():
    args = dict(trader=TRADER, result=-4.2, copy_id=9, updated_at=None)
    screen = bots.copy_stop(open_positions=2, network="mainnet", **args)
    assert "**Stop copying 0x4b1d…77e0?** · Mainnet" in text_of(screen)
    assert "|Open copies to close  **2**\n|Ends at  about **−$4.20** after fees" in text_of(screen)
    assert actions(screen)["Stop copying"] == "x:copy:stopok:m:9:2"
    nothing = text_of(bots.copy_stop(open_positions=0, network="testnet", **args))
    assert "|Closes  **nothing**" in nothing and "Testnet" in nothing and "market price" not in nothing


def test_top_traders():
    screen = bots.top_traders(TRADERS, page=0, has_more=True, network="mainnet")
    text = text_of(screen)
    assert text.startswith("**+42.1% in 30 days** · 0x4b1d…77e0\nTop traders · Mainnet")
    assert "|2  0x9c2e…41aa  **+18%**, active days 11 of 30" in text and "from Mainnet" not in text
    assert buttons_of(screen) == ["1  0x4b1d…77e0|2  0x9c2e…41aa", "Lower ranks", "Back"]
    assert actions(screen)["2  0x9c2e…41aa"] == f"copy:lb:follow:{OTHER}"
    second = bots.top_traders([TopTrader(OTHER, -3, None)], page=1, has_more=False, first_number=9, network="testnet")
    assert "**−3%**, active days loading of 30" in text_of(second) and "These results are from Mainnet." in text_of(second)
    assert buttons_of(second) == ["9  0x9c2e…41aa", "Higher ranks", "Back"]


def test_no_top_traders_and_a_list_that_did_not_load_are_two_things():
    failed = text_of(bots.top_traders(None, page=0, has_more=False, network="mainnet"))
    empty = text_of(bots.top_traders([], page=0, has_more=False, network="mainnet"))
    assert "did not load" in failed and "No trader qualifies" in empty


@pytest.mark.parametrize("sent, why", [
    ("hello <b>", "What you sent does not."), ("0x1234", "Yours has 6."), ("0x" + "g" * 40, "only digits"),
    ("a" * 64, "private key"), ("0x" + "1" * 64, "private key"),
])
def test_a_bad_address_says_what_is_wrong_and_is_not_repeated(sent, why):
    text = text_of(bots.copy_bad_address(sent, network="mainnet"))
    assert why in text and sent not in text


# ── value pages ─────────────────────────────────────────────────

def test_value_pages_offer_only_amounts_that_can_be_used():
    screen = bots.volume_per_order(VOL, low=115, high=250, network="mainnet")
    assert buttons_of(screen) == ["✓ $120|$200", "Back"]
    assert "about **42**" in text_of(screen) and "from $115 to $250." in text_of(screen)
    poor = bots.volume_per_order(VOL, low=115, high=60, network="mainnet")
    assert "The smallest amount here is $115, and you can use $60 now." in text_of(poor)
    assert buttons_of(poor) == ["Back"]


def test_value_pages_send_what_they_show():
    assert actions(bots.volume_target(VOL, low=300, high=10**8, network="mainnet"))["$25,000"] == \
        "strategy:set:vol:target_volume_usd:25000"
    assert actions(bots.volume_stop_loss(VOL, low=1, high=120, network="mainnet"))["✓ $10"] == "x:vol:sl:10"
    assert actions(bots.dn_per_side(DN, free=1, low=115, high=600, network="mainnet"))["✓ $500"] == \
        "strategy:set:dn:fixed_margin_usd:500"
    assert actions(bots.dn_time_limit(DN, network="mainnet"))["8h"] == "strategy:set:dn:dn_hold_seconds:28800"
    assert actions(bots.copy_total(COPY, free=1, low=50, high=5000, network="mainnet"))["✓ $500"] == "x:copy:total:500"
    assert actions(bots.copy_per_trade(COPY, low=50, high=500, network="mainnet"))["✓ $50"] == "x:copy:trade:50"
    assert actions(bots.copy_leverage(COPY, highest=20, network="mainnet"))["✓ 10x"] == "x:copy:lev:10"


def test_value_page_facts():
    assert "|Needs  about **$1,000** free: $500 to buy ETH, $500 behind the short" in text_of(
        bots.dn_per_side(DN, free=1240.5, low=115, high=600, network="mainnet"))
    assert "|$50 at 10x  up to a **$500** position" in text_of(
        bots.copy_per_trade(COPY, low=50, high=500, network="mainnet"))
    assert "|Copies open at once  up to **10**" in text_of(
        bots.copy_total(COPY, free=1, low=50, high=5000, network="mainnet"))


# ── buttons that act ────────────────────────────────────────────

def test_a_start_button_changes_with_everything_the_card_showed():
    seen = {bots.volume_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        VOL, replace(VOL, product="WETH"), replace(VOL, per_order=121), replace(VOL, target=1), replace(VOL, fast=True),
        replace(VOL, stop_loss=11), replace(VOL, cost_at_once=8))}
    assert len(seen) == 14
    assert len({bots.dn_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        DN, replace(DN, market="BTC"), replace(DN, per_side=501), replace(DN, hold_seconds=3600), replace(DN, rounds=2),
        replace(DN, funding=1))}) == 12
    assert len({bots.copy_start_action(s, n) for n in ("mainnet", "testnet") for s in (
        COPY, replace(COPY, trader=OTHER), replace(COPY, total=501), replace(COPY, per_trade=51),
        replace(COPY, leverage=9), replace(COPY, stop_loss=0))}) == 12


def test_the_longest_start_buttons_fit():
    longest = VolumeSetup("FARTCOIN", "FARTCOINUSDT0", 500, 100_000_000, 499.99, False, 1, 143000.55)
    bots.volume_consent(longest, nadobro_part=1, network="mainnet", updated_at=None)
    bots.dn_review(DnSetup("FARTCOINFARTCOIN", 1_000_000, 86400, -12345.67, 99999.99, 100), free=1,
                   network="mainnet", updated_at=None)
    bots.copy_setup(CopySetup(TRADER, 1_000_000, 5000, 50, 1_000_000), network="mainnet")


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
                           ["$10,000", "$1.80", "$7.20", "$1.00", "−$10.00", "11:20"]),
        "volume_consent_fast": (bots.volume_consent(replace(VOL, fast=True), nadobro_part=0, network=net,
                                                    updated_at=None), ["$7.20"]),
        "volume_per_order": (bots.volume_per_order(VOL, **value), ["$120", "42", "$115", "$5,000"]),
        "volume_target": (bots.volume_target(VOL, **value), ["$10,000", "$7.20"]),
        "volume_stop_loss": (bots.volume_stop_loss(VOL, low=60, high=5, network=net), ["−$10.00", "$60", "$5"]),
        "volume_running": (bots.volume_running(**run(VOL_RUN)), ["$4,600", "$3.12", "$6.88", "0.0012 BTC", "1h 5m"]),
        "volume_won": (bots.volume_running(**{**run(VOL_RUN), "result": 2, "held": None}), ["+$2.00"]),
        "volume_over": (bots.volume_running(**{**run(VOL_RUN), "result": -11, "held": 0}), ["$11.00"]),
        "volume_waiting": (bots.volume_waiting(**run(WAIT_RUN)), ["$4,600", "−$3.12", "−$10.00", "1h 5m"]),
        "volume_stop": (bots.volume_stop(**run(VOL_STOP)), ["0.0012 BTC", "$120.00", "$4,600", "−$3.12"]),
        "volume_stop_flat": (bots.volume_stop(**{**run(VOL_STOP), "held": 0}), []),
        "volume_stop_unknown": (bots.volume_stop(**{**run(VOL_STOP), "held": None}), []),
        "dn": (bots.dn(DN, network=net), ["+$0.35", "+$1.50", "−$1.15", "24h", "ETH"]),
        "dn_loss": (bots.dn(replace(DN, funding=-2, rounds=3), network=net), ["−$3.15", "−$9.45"]),
        "dn_review": (bots.dn_review(DN, free=1240.5, network=net, updated_at=AT_1120), ["$500", "+$0.35", "$1,240.50"]),
        "dn_per_side": (bots.dn_per_side(DN, free=1240.5, **value), ["$1,000", "$500", "$1,240.50"]),
        "dn_time_limit": (bots.dn_time_limit(DN, network=net), ["+$1.50"]),
        "dn_repeat": (bots.dn_repeat(replace(DN, rounds=2), network=net), ["+$0.70"]),
        "dn_running": (bots.dn_running(**run(DN_RUN)), ["+$0.42", "0.125 ETH", "$500.50", "+$0.31", "20h 48m"]),
        "dn_small_coin": (bots.dn_running(**{**run(DN_RUN), **pepe}), ["1,234,567.5 kPEPE", "$0.50"]),
        "dn_flat": (bots.dn_running(**{**run(DN_RUN), "bought": 0, "shorted": 0}), []),
        "dn_long_left": (bots.dn_one_side(market="ETH", side="long", size=0.125, value=500, network=net), ["0.125 ETH"]),
        "dn_short_left": (bots.dn_one_side(market="ETH", side="short", size=None, value=None, network=net), ["ETH"]),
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
        "copy_stop_off": (bots.copy_stop_loss(replace(COPY, stop_loss=0), **value), ["$500"]),
        "copy_running": (bots.copy_running(**run(COPY_RUN)), ["+$12.80", "$112.80", "2d 4h", "−$100.00"]),
        "copy_unknown": (bots.copy_running(**{**run(COPY_RUN), "result": None, "open_positions": None}), ["−$100.00"]),
        "copy_no_limit": (bots.copy_running(**{**run(COPY_RUN), "stop_loss": 0}), ["+$12.80"]),
        "copy_limit_unknown": (bots.copy_running(**{**run(COPY_RUN), "stop_loss": None}), ["+$12.80"]),
        "copy_settings": (bots.copy_settings(COPY, copy_id=9, network=net), ["$500", "$50", "10x"]),
        "copy_paused": (bots.copy_paused(trader=TRADER, open_positions=2, copy_id=9, network=net), ["2"]),
        "copy_paused_flat": (bots.copy_paused(trader=TRADER, open_positions=0, copy_id=9, network=net), []),
        "copy_paused_unknown": (bots.copy_paused(trader=TRADER, open_positions=None, copy_id=9, network=net,
                                                 restarted=False), []),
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
        assert kit.network_name(network) in text, name
        assert "{" not in text and "None" not in text, (name, text)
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
    assert "|**−$3.12** after fees, no stop loss" in text and "$0.00" not in text
    assert "Until then it cannot sell what it holds." in text and "at the stop loss" not in text


def test_nothing_is_agreed_to_while_nadobros_part_is_unknown():
    assert not green(bots.volume_consent(VOL, nadobro_part=None, network="mainnet", updated_at=None))
    assert green(bots.volume_consent(VOL, nadobro_part=1, network="mainnet", updated_at=None))


def test_stopping_delta_neutral_with_one_side_left_does_not_speak_of_both():
    one = text_of(bots.dn_stop(**{**DN_STOP, "bought": 0, "shorted_value": -500.5}))
    assert "Both sides" not in one and "It closes at the market price" in one and "about $500.50" in one
    assert "Both sides close" in text_of(bots.dn_stop(**DN_STOP))


def test_a_recovery_phrase_sent_as_an_address_is_a_warning():
    screen = bots.copy_bad_address("apple " * 12, network="mainnet")
    assert "Delete your message from this chat now." in text_of(screen) and "apple" not in text_of(screen)
    assert text_of(screen).startswith("**That may be a private key or a recovery phrase**\n🔴 Needs you · Mainnet")


def test_the_close_review_gets_the_whole_market_name():
    screen = bots.dn_one_side(market="VERYLONGMARKETNAME", side="short", size=1.5, value=1, network="mainnet")
    assert actions(screen)["Close the other side"] == "x:dn:close:m:VERYLONGMARKETNAME:short:1.5"
