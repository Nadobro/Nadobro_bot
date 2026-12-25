"""Home, the running bot and stopping it: the approved text, and the states that were not drawn."""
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
from tests.screens.approved import APPROVED
from tests.screens.design import buttons_of, text_of

LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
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


def running(run=GRID, **kw):
    return daily.running(run, **{**M, **FRESH, **kw})


def waiting(run=REVERSE, reason="revgrid_chop", **kw):
    return daily.waiting(run, reason, **{**M, **FRESH, **kw})


def review(run=GRID, **kw):
    return daily.stop_review(run, **{**M, **FRESH, "end_result": 1.37, "others": ("ETH", "SOL"), **kw})


def home(**kw):
    return daily.home(**{**M, **FRESH, "balance": 1247.32, "bot": GRID, "positions": OWN, **kw})


def actions(screen):
    return {b.text: b.callback_data for row in screen.keyboard.inline_keyboard for b in row}


# ── the approved screens ────────────────────────────────────────

@pytest.mark.parametrize("sid, screen", [
    ("home_running", home),
    ("running", running),
    ("waiting", waiting),
    ("stop", review),
    ("stopping", lambda: daily.stopping(GRID, **M)),
    ("slow", lambda: running(updated_at=AT - 240, now=AT)),
])
def test_the_screen_is_the_approved_one(sid, screen):
    s = screen()
    assert text_of(s) == APPROVED[sid][0]
    assert buttons_of(s) == APPROVED[sid][1]


# ── the running bot ─────────────────────────────────────────────

def test_a_loss_and_a_short_are_shown_as_such():
    text = text_of(running(SHORT))
    assert text.startswith("**−$2.50 after fees** · BTC Grid")
    assert "−$5.00 ────●─────┼\nStop loss −$5.00, about **$2.50** away." in text
    assert "|Holding  **0.0012 BTC** short, $120.00" in text


def test_a_run_past_its_stop_loss_never_says_it_is_away_from_it():
    text = text_of(running(replace(GRID, result=-5.3)))
    assert "Stop loss −$5.00 is reached, now **$0.30** past it." in text and "away" not in text
    assert "|Stop loss −$5.00 is reached, now **$0.30** past it" in text_of(home(bot=replace(GRID, result=-5.3)))


def test_the_distance_adds_up_with_the_figures_shown():
    assert "about **$6.42** away" in text_of(running(replace(GRID, result=1.415, stop_loss=5.004)))


def test_a_run_without_a_stop_loss_says_so_and_offers_one():
    s = running(replace(GRID, stop_loss=0, stop_pct=None))
    assert "No stop loss. A loss does not stop this bot." in text_of(s) and "┼" not in text_of(s)
    assert buttons_of(s)[0] == "Set a stop loss|Trades"
    assert "|**No stop loss**" in text_of(home(bot=replace(GRID, stop_loss=0)))


def test_a_bot_that_holds_nothing():
    assert "|Holding  **nothing**" in text_of(running(replace(GRID, size=0, value=0)))


def test_unknown_figures_are_loading_and_never_zero_or_missing_protection():
    unknown = Run("Market Maker", "BTC", "Grid")
    for s in (running(unknown), waiting(unknown), running(unknown, updated_at=None)):
        text = text_of(s)
        assert "loading" in text and "$0" not in text and "**0" not in text and "nothing**" not in text
        assert "No stop loss" not in text and "no stop loss" not in text and "┼" not in text
        assert "Stop loss: loading" in " ".join(buttons_of(s))
    assert text_of(running(unknown)).startswith("**Result loading** · BTC Grid\n🟢 Running · Mainnet")


def test_the_stop_loss_button_falls_back_to_dollars():
    assert buttons_of(running(replace(GRID, stop_pct=None)))[0] == "Stop loss: $5|Trades"


@pytest.mark.parametrize("age, old", [(120, False), (121, True)])
def test_figures_older_than_two_minutes_name_their_time(age, old):
    for s in (running(updated_at=AT, now=AT + age), waiting(updated_at=AT, now=AT + age),
              home(updated_at=AT, now=AT + age), review(updated_at=AT, now=AT + age)):
        assert ("These figures are from 14:32." in text_of(s)) is old
        assert ("_Updated 14:32_" in text_of(s)) is not old


def test_a_bot_whose_figures_were_never_read():
    text = text_of(running(updated_at=None))
    assert "Market Maker is on. The figures are not here yet." in text and "Updated" not in text


def test_a_small_coin_with_a_long_name():
    run = replace(GRID, coin="1000000MOGCOIN", size=1234567.5, value=0.31, result=0.004)
    text = text_of(running(run))
    assert "**1,234,567.5 1000000MOGCOIN** long, $0.31" in text and text.startswith("**$0.00 after fees**")
    s = home(bot=run, positions=(Position("1000000MOGCOIN", True, 0.02, False),))
    assert "1000000MOGCOIN: set stop loss" in buttons_of(s)


def test_a_tiny_volume_is_not_rounded_to_zero():
    assert "**$0.40**, fees $0.01" in text_of(running(replace(GRID, volume=0.4, fees=0.01)))


# ── waiting and starting ────────────────────────────────────────

@pytest.mark.parametrize("reason", REASONS)
def test_every_wait_has_a_reason_and_the_right_dot(reason):
    text = text_of(waiting(reason=reason))
    needs_user = reason in daily._NEEDS_USER
    assert ("🔴 Needs you · Waiting for 24m · Mainnet" in text) is needs_user
    assert ("🟡 Waiting for 24m · Mainnet" in text) is not needs_user
    assert not (needs_user and "nothing needs fixing" in text)


def test_the_engine_has_no_waiting_reason_without_words():
    from src.nadobro.engine.routines.regime_gate import GATE_REASON_HUMAN

    fallback = text_of(waiting(reason="something_new"))
    assert not [r for r in GATE_REASON_HUMAN if text_of(waiting(reason=r)) == fallback]


def test_a_waiting_bot_that_holds_a_losing_position_shows_its_stop_loss():
    text = text_of(waiting(replace(REVERSE, size=-0.0012, value=120, result=-2.5)))
    assert text.startswith("**No trend, so no new orders**")
    assert "Stop loss −$5.00, about **$2.50** away." in text and "short, $120.00" in text


def test_dynamic_grid_is_not_said_to_trade_only_in_a_trend():
    text = text_of(waiting(replace(REVERSE, mode="Dynamic Grid")))
    assert "places orders only when" not in text and "Dynamic Grid is set for a trend now" in text


def test_a_position_in_the_way_can_be_opened_from_the_card():
    assert buttons_of(waiting(reason="venue_foreign_position"))[0] == "View position {blue}"


def test_starting():
    s = daily.starting(GRID, **T)
    assert text_of(s).startswith("**Placing the first orders** · Testnet\n🟡 Market Maker starting · BTC Grid\n\n")
    assert buttons_of(s) == ["Home"]


@pytest.mark.parametrize("reason", REFUSALS)
def test_a_refused_start_says_why_and_has_a_button_for_it(reason):
    s = daily.start_refused(GRID, reason, setup="x:mm", running_bot="Volume", **M)
    text = text_of(s)
    assert text.startswith("**Nothing was started** · Mainnet\nMarket Maker · BTC Grid\n\n")
    assert len(text.split("\n\n")) == 2 and len(buttons_of(s)) >= 1 and "Home" in buttons_of(s)[-1]
    assert "x:mm" in actions(s).values()


def test_a_refused_start_passes_on_a_reason_it_does_not_know_as_plain_text():
    text = daily.start_refused(GRID, "", setup="x:mm", detail="Max <b>5x</b> & no more.", **M).text
    assert "Max &lt;b&gt;5x&lt;/b&gt; &amp; no more." in text


def test_a_bot_already_running_is_named():
    s = daily.start_refused(GRID, daily.BOT_RUNNING, setup="x:mm", running_bot="Volume", **M)
    assert "Volume is still running." in text_of(s) and buttons_of(s) == ["Open bot {blue}", "Change|Home"]


# ── stopping ────────────────────────────────────────────────────

def test_a_stop_at_a_loss_on_testnet():
    text = text_of(review(SHORT, end_result=-2.55, **T))
    assert text.startswith("**Stop Market Maker?** · Testnet") and "about **−$2.55** after fees" in text


def test_a_stop_without_figures_promises_none_and_still_works():
    for s in (review(replace(GRID, size=None, value=None)), review(updated_at=None)):
        text = text_of(s)
        assert "Nado is not answering, so the size and the result are not known." in text
        assert "$" not in text and "0.0012" not in text and "Updated" not in text
        assert "|Closes  all the BTC it holds" in text
        assert buttons_of(s) == ["Stop and close {red}", "Keep running"]


def test_a_result_that_is_not_known_yet_is_loading():
    assert "|You end at  about **loading** after fees" in text_of(review(end_result=None))


def test_a_bot_that_holds_nothing_closes_nothing():
    text = text_of(review(replace(GRID, size=0, value=0), end_result=-0.12))
    assert "|Closes  **nothing**, it holds no BTC\n|You end at  **−$0.12** after fees" in text
    assert "market price" not in text


def test_the_users_own_part_on_the_same_market_stays_open():
    text = text_of(review(own_size=0.01))
    assert "|Cancels  all BTC orders, **yours too**" in text and "|Stays open  your **0.01 BTC** long" in text
    assert "If your BTC position had a stop order on Nado, set it again afterwards." in text
    assert "|Stays open  your **0.01 BTC** short" in text_of(review(own_size=-0.01))
    assert "Stays open" in text_of(review(own_size=0.01, updated_at=None))


def test_a_bot_that_cancels_only_its_own_orders_does_not_say_yours_too():
    text = text_of(review(own_size=0.01, own_orders=False))
    assert "|Cancels  all its BTC orders" in text and "set it again" not in text
    assert "**yours too**" in text_of(review(own_orders=True))


@pytest.mark.parametrize("others, said", [
    ((), None), (("ETH",), "Your ETH position stays open."),
    (("ETH", "SOL", "XRP"), "Your other positions stay open: ETH, SOL, XRP."),
])
def test_the_positions_that_stay_are_named(others, said):
    text = text_of(review(others=others))
    assert said in text if said else "stay" not in text


def test_stopping_says_only_what_is_known():
    assert text_of(daily.stopping(replace(GRID, size=0), **M)).startswith("**Cancelling its BTC orders** · Mainnet")
    unknown = text_of(daily.stopping(replace(GRID, size=None), **T))
    assert unknown.startswith("**Stopping Market Maker** · Testnet") and "any position it holds" in unknown


# ── Home ────────────────────────────────────────────────────────

def test_home_with_the_bot_waiting():
    text = text_of(home(bot=REVERSE))
    assert ("🟡 **Market Maker waiting** · BTC Reverse Grid\n|**$0.00** after fees\n"
            "|Stop loss −$5.00, about **$5.00** away") in text


def test_home_while_the_bot_starts_or_stops():
    s = home(bot=replace(GRID, state="starting"))
    assert "🟡 **Market Maker starting** · BTC Grid\n\n" in text_of(s)
    s = home(bot=replace(GRID, state="stopping"))
    assert "🟡 **Market Maker stopping** · BTC Grid\n\n" in text_of(s)
    assert "Stop bot" not in actions(s)


def test_home_with_a_running_copy():
    copy = CopyRun("0x4b1d00000000000000000000000000000000" "77e0", 12.8, 100)
    s = home(copies=(copy,))
    assert ("🟢 **Copy trading running** · 0x4b1d…77e0\n|**+$12.80** after fees\n"
            "|Stop loss −$100.00, about **$112.80** away") in text_of(s)
    assert "See your copies" in buttons_of(s)
    alone = home(bot=None, copies=(copy,), positions=())
    assert "No bot is running." not in text_of(alone) and "Stop bot" not in actions(alone)
    assert "You have no open positions of your own." in text_of(alone)


def test_home_with_positions_and_no_bot():
    s = home(bot=None)
    assert "No bot is running." in text_of(s) and buttons_of(s)[0] == "Set up Market Maker {blue}"


def test_home_with_old_figures():
    s = home(updated_at=AT - 240, now=AT)
    assert text_of(s).startswith("**$1,247.32** in your account · Mainnet\n"
                                 "🟡 Waiting for Nado. These figures are from 14:28.\n\n")
    assert buttons_of(s) == APPROVED["home_running"][1]


def test_home_with_nothing_read_yet():
    text = text_of(home(balance=None, bot=replace(GRID, result=None, stop_loss=None), positions=None, updated_at=None))
    assert text.startswith("**Your balance is loading** · Mainnet\n🟡 Waiting for Nado. The figures are not here yet.")
    assert "**Your positions**  loading" in text and "Stop loss loading" in text
    assert "$" not in text and "no open positions" not in text and "No stop loss" not in text


def test_a_position_says_what_is_known_about_its_stop_loss():
    s = home(positions=(Position("ETH", True, None, None), Position("SOL", False, -4, None)))
    assert "|ETH long  **loading**, stop loss not checked\n|SOL short  **−$4.00**, stop loss not checked" in text_of(s)
    assert "ETH loading|SOL −$4.00" in buttons_of(s)


@pytest.mark.parametrize("alert, said", [
    (Alert("stop", "Market Maker", "BTC", 0.0012, 120),
     "🔴 **Needs you** · Stop of Market Maker not confirmed\n|**0.0012 BTC** may still be open"),
    (Alert("stop", "Market Maker", "BTC"),
     "🔴 **Needs you** · Stop of Market Maker not confirmed\n|A BTC position may still be open"),
    (Alert("stop", "Market Maker", "BTC", 0),
     "🔴 **Needs you** · Stop of Market Maker not confirmed\n|Some BTC orders may still be open"),
    (Alert("restart", "Market Maker", "BTC", -0.0012, 120),
     "🔴 **Needs you** · No bot is watching your BTC\n|Still open  **0.0012 BTC** short, $120.00"),
    (Alert("restart", "Volume", "BTC", 0.002),
     "🔴 **Needs you** · No bot is watching your BTC\n|Still open  **0.002 BTC** bought"),
    (Alert("copy", copies=2, has_stop=False),
     "🔴 **Needs you** · Copy trading is paused\n|Open copies  **2**, no stop loss"),
    (Alert("copy"),
     "🔴 **Needs you** · Copy trading is paused\n|Open copies  **loading**, the trader's closes are not followed"),
])
def test_what_needs_the_user_comes_first_on_home(alert, said):
    s = home(bot=None, alerts=(alert,))
    assert text_of(s).split("\n\n")[1] == said
    assert buttons_of(s)[0] == "See what is open {blue}" and "Set up Market Maker" not in actions(s)


def test_several_problems_have_one_button_and_each_its_own_line():
    s = home(alerts=(Alert("stop", "Volume", "SOL"), Alert("copy", copies=1)), **T)
    assert text_of(s).count("🔴 **Needs you**") == 2
    assert [d for d in actions(s).values() if "issue" in d] == ["x:home:issue:t"]


def test_with_many_positions_the_one_without_a_stop_loss_is_shown():
    many = [Position(f"C{i}", True, i, True) for i in range(11)] + [Position("SOL", False, -4, False)]
    s = home(positions=many)
    assert "|SOL short  **−$4.00**, no stop loss" in text_of(s) and "|Not shown here  **4**, see Portfolio" in text_of(s)
    assert "SOL: set stop loss" in actions(s)


def test_a_copy_left_on_the_other_network():
    assert "Copy trading is still running on Mainnet." in text_of(home(bot=None, copy_on_other_network=True, **T))
    assert "Copy trading is still running on Testnet." in text_of(home(copy_on_other_network=True))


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


# ── six languages ───────────────────────────────────────────────

COPY = CopyRun("0x4b1d0000000000000000000000000000000077e0", -12.8, 100)
ALL = {
    "not read": (daily.not_read, ()),
    "still running": (lambda: daily.still_running(GRID, network="mainnet"), ("Market Maker", "BTC Grid", "Mainnet")),
    "stop all unread": (daily.stop_all_unread, ()),
    "running": (running, ("+$1.42", "BTC Grid", "3h 12m", "Mainnet", "−$5.00", "$6.42", "0.0012 BTC", "$120.00", "4", "$2,560", "$0.64", "14:32")),
    "short": (lambda: running(SHORT, **T), ("−$2.50", "Testnet", "0.0012 BTC")),
    "slow": (lambda: running(updated_at=AT - 240, now=AT), ("+$1.42", "Market Maker", "14:28", "−$5.00", "0.0012 BTC")),
    "unread": (lambda: running(Run("Market Maker", "BTC", "Grid"), updated_at=None), ("BTC Grid", "Market Maker")),
    "past": (lambda: running(replace(GRID, result=-5.3)), ("−$5.30", "$0.30")),
    "no stop": (lambda: running(replace(GRID, stop_loss=0)), ("+$1.42",)),
    "stop": (review, ("Market Maker", "BTC", "0.0012 BTC", "$120.00", "+$1.37", "ETH", "SOL", "14:32")),
    "stop own": (lambda: review(own_size=-0.01, others=("ETH", "SOL", "XRP")), ("0.01 BTC", "ETH, SOL, XRP")),
    "stop blind": (lambda: review(updated_at=None, others=("ETH",)), ("Market Maker", "BTC", "ETH", "Nado")),
    "stop flat": (lambda: review(replace(GRID, size=0)), ("+$1.37",)),
    "stopping": (lambda: daily.stopping(GRID, **M), ("0.0012 BTC", "Market Maker", "Mainnet")),
    "stopping flat": (lambda: daily.stopping(replace(GRID, size=0), **M), ("BTC", "Market Maker")),
    "stopping blind": (lambda: daily.stopping(replace(GRID, size=None), **M), ("Market Maker",)),
    "starting": (lambda: daily.starting(GRID, **T), ("Testnet", "BTC Grid", "Market Maker")),
    "home": (lambda: home(copies=(COPY,), copy_on_other_network=True),
             ("$1,247.32", "Mainnet", "BTC Grid", "+$1.42", "$6.42", "0x4b1d…77e0", "−$12.80", "$87.20", "ETH", "+$10.00", "SOL", "−$4.00", "Testnet", "14:32")),
    "home old": (lambda: home(bot=REVERSE, positions=[Position(f"C{i}", i % 2 == 0, i, None) for i in range(12)],
                              updated_at=AT - 240, now=AT), ("14:28", "C7", "+$7.00", "4")),
    "home blind": (lambda: home(balance=None, bot=None, positions=None, updated_at=None), ("Mainnet",)),
    "home bots": (lambda: home(bot=replace(GRID, state="starting"), positions=()), ("BTC Grid",)),
    "home stopping": (lambda: home(bot=replace(GRID, state="stopping"), positions=(Position("ETH", False, 3, True),)), ("+$3.00",)),
    "home alerts": (lambda: home(bot=None, alerts=(
        Alert("stop", "Market Maker", "BTC", 0.0012, 120), Alert("stop", "Volume", "SOL"), Alert("stop", "Volume", "XRP", 0),
        Alert("restart", "Market Maker", "ETH", 0.25, 1010), Alert("restart", "Market Maker", "LINK", -7, 90),
        Alert("restart", "Volume", "BNB", 0.5), Alert("copy", copies=2), Alert("copy", copies=3, has_stop=False))),
        ("0.0012 BTC", "Volume", "SOL", "XRP", "0.25 ETH", "$1,010.00", "7 LINK", "0.5 BNB", "2", "3")),
    "running with ends": (lambda: running(replace(GRID, take_profit=100, time_limit=7200)), ("+$100.00", "2")),
    "waiting with ends": (lambda: waiting(replace(REVERSE, take_profit=100, time_limit=7200)), ("+$100.00", "2")),
    **{f"wait {r}": (lambda r=r: waiting(reason=r), ("$0.00", "−$5.00", "BTC Reverse Grid", "24m", "Mainnet")) for r in REASONS},
    "wait dynamic": (lambda: waiting(replace(REVERSE, mode="Dynamic Grid", stop_loss=0, seconds=None)), ("Dynamic Grid", "BTC")),
    "wait holding": (lambda: waiting(replace(SHORT, stop_loss=None, seconds=None), "venue_min_notional"), ("−$2.50", "0.0012 BTC")),
    **{f"refused {r}": (lambda r=r: daily.start_refused(GRID, r, setup="x:mm", running_bot="Volume", **M),
                        ("Mainnet", "Market Maker · BTC Grid")) for r in REFUSALS},
}


def _missing(lang, monkeypatch):
    missed = []
    monkeypatch.setattr(kit.i18n, "_record_missing", lambda *a: missed.append(a))
    return missed


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ALL)
def test_every_screen_in_every_language_keeps_its_values(name, lang, monkeypatch):
    make, values = ALL[name]
    missed = _missing(lang, monkeypatch)
    with language_context(lang):
        s = make()
        text = re.sub("[\u2066\u2068\u2069]", "", text_of(s))
    assert not missed
    assert not [v for v in values if v not in text], text
    assert not re.search(r"\{\w+\}", text + "".join(actions(s)))
    assert s.keyboard.inline_keyboard and all(len(a.encode()) <= 64 for a in actions(s).values())


def test_every_sentence_of_this_area_is_rendered_by_a_test(monkeypatch):
    """A branch nobody renders is a branch nobody has read."""
    used, real = set(), kit._translated
    monkeypatch.setattr(kit, "_translated", lambda key, lang: used.add(key) or real(key, lang))
    for make, _ in ALL.values():
        make()
    for own in ((Position("A", a, 1, b),) for a in (True, False) for b in (True, False, None)):
        home(positions=own)
    review(own_size=0.01), home(bot=replace(GRID, result=None)), home(bot=replace(GRID, result=-6))
    home(bot=replace(GRID, stop_loss=None)), home(bot=replace(GRID, stop_loss=0))
    running(replace(GRID, result=None)), running(replace(GRID, size=0)), running(replace(GRID, seconds=None))
    waiting(replace(REVERSE, size=1))
    waiting(replace(REVERSE, seconds=None))
    assert set(words.WORDS) <= used


def test_no_translation_is_left_over():
    source = Path(daily.__file__).read_text(encoding="utf-8")
    written = {n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant)}
    assert not set(words.WORDS) - written


def test_a_short_with_a_negative_value_is_worth_a_plain_amount():
    short = replace(SHORT, value=-120)
    for screen in (running(short), review(short)):
        assert "$120.00" in text_of(screen) and "−$120.00" not in text_of(screen)


def test_exactly_at_the_stop_loss_is_reached_without_a_zero_distance():
    at_stop = replace(GRID, result=-5)
    for screen in (running(at_stop), home(bot=at_stop)):
        assert "Stop loss −$5.00 is reached." in text_of(screen) and "$0.00 past" not in text_of(screen)


def test_market_maker_on_home_opens_its_start_card():
    assert actions(home(bot=None))["Set up Market Maker"] == "x:mm"
