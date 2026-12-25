"""Results: captions under the card, unconfirmed endings, the restart notice and /stop_all."""
from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit, results as r
from src.nadobro.strategy.run_endings import ENDINGS as REASONS
from tests.screens.approved import APPROVED
from tests.screens.design import buttons_of, text_of

ENDINGS = sorted({*REASONS.values(), "liquidated"})
LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
TRADER = "0x4b1d2c3e4f5a6b7c8d9e0f1a2b3c4d5e6f7077e0"
WALLET = "0x7a3f00000000000000000000000000000000" + "91c2"


def at(hour, minute, day=24):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp()


BOT = dict(strategy="grid", coin="BTC", network="mainnet", run=812, before_fees=2.06, fees=0.69, ended="user")
SL = {**BOT, "before_fees": -4.57, "fees": 0.51, "ended": "stop_loss", "stop_loss": 5}
TRADE = dict(coin="ETH", side="long", network="mainnet", before_fees=10, fees=0.86, stop_loss_cancelled=True)
COPIED = dict(coin="SOL", trader=TRADER, network="mainnet", before_fees=6.39, fees=0.29)
VOL = dict(coin="BTC", network="mainnet", run=7, traded=10080, before_fees=-1.10, fees=2.02)
DN = dict(coin="SOL", network="mainnet", run=9, before_fees=1.21, fees=0.86, funding=1.5)
OLD = dict(coin="BTC", side="short", network="mainnet", before_fees=-1.99, fees=0.42, opened_at=at(8, 53),
           closed_at=at(9, 41), now=at(11, 0), newer=41, older=39)
RUN = dict(strategy="grid", coin="BTC", network="mainnet", run=61, before_fees=-3.88, fees=1.20,
           started_at=at(8, 53), stopped_at=at(9, 41), now=at(11, 0), ended="stop_loss")
OPEN = dict(strategy="grid", coin="BTC", network="mainnet", run=812, size=0.0012, closed=None, cancelled=True)
RESTART = dict(strategy="grid", coin="BTC", network="mainnet", run=812, position="open", cancelled=True,
               side="long", size=0.0012, value=120)
MM, CP = r.StoppedBot("grid", "mainnet", "BTC"), r.StoppedBot("copy", "testnet")

APPROVED_CALLS = {
    "r_bot": lambda: r.bot_result(**BOT, others=("ETH", "SOL")),
    "r_sl": lambda: r.bot_result(**SL),
    "r_trade": lambda: r.trade_result(**TRADE),
    "r_copy": lambda: r.copy_result(**COPIED),
    "r_volume": lambda: r.volume_result(**VOL),
    "r_history": lambda: r.history_card(**OLD),
    "r_test": lambda: r.trade_result(**{**TRADE, "network": "testnet"}),
    "n_restart": lambda: r.restart_notice(**RESTART),
    "stop_open": lambda: r.stop_unconfirmed(**OPEN),
}

# Every other state, with the figures and names that must survive in every language.
STATES = {
    **{f"bot_{e}": (lambda e=e: r.bot_result(**{**BOT, "ended": e}), ["+$1.37", "$0.69", "BTC Grid", "Market Maker"])
       for e in ("take_profit", "time_limit", "liquidated", "near_liquidation", "safety_limit", "network", "restart")},
    "bot_tp": (lambda: r.bot_result(**{**BOT, "ended": "take_profit", "take_profit": 1.2}), ["+$1.20"]),
    "bot_flat": (lambda: r.bot_result(**BOT, held=False), ["+$1.37"]),
    "bot_one_other": (lambda: r.bot_result(**BOT, others=("ETH",)), ["ETH"]),
    "bot_many_others": (lambda: r.bot_result(**BOT, others=tuple("ABCDE")), ["+$1.37"]),
    "bot_yours": (lambda: r.bot_result(**BOT, yours=0.01), ["0.01 BTC"]),
    "bot_unsure": (lambda: r.bot_result(**BOT, yours=0.01, unsure=True), ["0.01 BTC", "Nadobro"]),
    "bot_sl_better": (lambda: r.bot_result(**{**SL, "before_fees": -4.4}), ["−$4.91", "−$5.00"]),
    "bot_no_fees": (lambda: r.bot_result(**{**SL, "fees": None}), ["−$4.57", "−$5.00"]),
    "bot_loading": (lambda: r.bot_result(**{**BOT, "before_fees": None}), ["BTC Grid"]),
    **{f"vol_{e}": (lambda e=e: r.volume_result(**VOL, ended=e), ["$10,080", "$3.12"])
       for e in ("target", "user", "time_limit", "order_failed", "stop_loss")},
    "vol_gain": (lambda: r.volume_result(**{**VOL, "before_fees": 2.5}), ["$10,080", "+$0.48"]),
    "vol_no_cost": (lambda: r.volume_result(**{**VOL, "fees": None}), ["$10,080"]),
    "vol_no_volume": (lambda: r.volume_result(**{**VOL, "traded": None}), ["−$3.12", "$2.02"]),
    **{f"dn_{e}": (lambda e=e: r.delta_neutral_result(**DN, ended=e), ["+$0.35", "$0.86", "+$1.50", "SOL Delta Neutral"])
       for e in ("time_limit", "user", "funding", "uneven", "early")},
    "nothing": (lambda: r.nothing_traded(strategy="rgrid", coin="BTC", network="testnet", ended="user"),
                ["BTC Reverse Grid", "Testnet"]),
    "nothing_vol": (lambda: r.nothing_traded(strategy="vol", coin="BTC", network="mainnet", ended="order_failed"),
                    ["BTC", "Mainnet"]),
    "unlinked": (lambda: r.wallet_unlinked(strategy="mid", network="mainnet", wallet=WALLET, coin_names=("BTC",)),
                 ["0x7a3f…91c2", "BTC", "Mainnet"]),
    "unlinked_copy": (lambda: r.wallet_unlinked(strategy="copy", network="mainnet", wallet=WALLET), ["0x7a3f…91c2"]),
    **{f"ended_{e}": (lambda e=e: r.bot_result(**{**BOT, "ended": e}), ["Market Maker", "BTC Grid"]) for e in ENDINGS},
    "vol_own_orders": (lambda: r.volume_result(**VOL, own_orders=True), ["BTC"]),
    "dn_stop_loss": (lambda: r.delta_neutral_result(**DN, ended="stop_loss", stop_loss=5), ["−$5.00"]),
    "close_both": (lambda: r.close_both(coin="SOL", network="mainnet", run=9, bought=2.5, bought_value=500, short=2.4,
                                        short_value=480), ["2.5 SOL", "2.4 SOL", "$500.00", "$480.00", "Mainnet"]),
    **{f"close_{e}": (lambda e=e, b=b, s=s: r.close_both(coin="SOL", network="mainnet", run=9, bought=b, bought_value=500,
                                                         short=s, short_value=480), [size, value, "Mainnet"])
       for e, b, s, size, value in (("bought", 2.5, 0, "2.5 SOL", "$500.00"), ("short", 0, 2.4, "2.4 SOL", "$480.00"))},
    "closing_one": (lambda: r.closing_both(coin="SOL", network="mainnet", both=False), ["SOL", "Mainnet"]),
    "closing_both": (lambda: r.closing_both(coin="SOL", network="testnet"), ["SOL", "Testnet"]),
    "on_tap": (lambda: r.card_on_tap(r.bot_result(**BOT), run=7), ["BTC Grid"]),
    "trade_both": (lambda: r.trade_result(**TRADE, take_profit_cancelled=True), ["+$9.14", "ETH"]),
    "trade_tp_off": (lambda: r.trade_result(**{**TRADE, "stop_loss_cancelled": False}, take_profit_cancelled=True), ["ETH"]),
    **{f"trade_{e}": (lambda e=e: r.trade_result(**{**TRADE, "side": "short", "before_fees": -20}, closed_by=e),
                      ["−$20.86", "$0.86", "ETH"]) for e in ("stop_loss", "take_profit", "liquidated")},
    **{f"copy_{e}": (lambda e=e: r.copy_result(**COPIED, closed_by=e), ["+$6.10", "$0.29", "SOL", "0x4b1d…77e0"])
       for e in ("trader_mostly", "trade_stop_loss", "trade_take_profit", "nado")},
    "copy_over": (lambda: r.copy_result(**COPIED, copying=False), ["SOL", "0x4b1d…77e0"]),
    "history_run": (lambda: r.run_card(**RUN), ["−$5.08", "$1.20", "BTC Grid", "08:53", "09:41"]),
    "history_long": (lambda: r.history_card(**{**OLD, "side": "long"}), ["−$2.41", "08:53", "09:41"]),
    **{f"open_{e}": (lambda e=e: r.stop_unconfirmed(**{**OPEN, "cancelled": None}, ended=e, result=-5.08),
                     ["−$5.08", "0.0012 BTC", "Market Maker", "Mainnet"])
       for e in ("stop_loss", "take_profit", "time_limit", "near_liquidation", "target")},
    "open_sl_known": (lambda: r.stop_unconfirmed(**{**OPEN, "closed": False}, ended="stop_loss", result=-5.08), ["0.0012 BTC"]),
    "open_known": (lambda: r.stop_unconfirmed(**{**OPEN, "closed": False}), ["0.0012 BTC"]),
    "open_known_no_size": (lambda: r.stop_unconfirmed(**{**OPEN, "closed": False, "size": None}), ["BTC"]),
    "open_no_size": (lambda: r.stop_unconfirmed(**{**OPEN, "size": None}), ["BTC"]),
    "open_orders": (lambda: r.stop_unconfirmed(**{**OPEN, "closed": True, "cancelled": None}), ["BTC"]),
    "open_orders_known": (lambda: r.stop_unconfirmed(**{**OPEN, "closed": True, "cancelled": False}), ["BTC"]),
    "open_vol": (lambda: r.stop_unconfirmed(**{**OPEN, "strategy": "vol"}), ["0.0012 BTC"]),
    "open_dn": (lambda: r.stop_unconfirmed(**{**OPEN, "strategy": "dn", "size": None}), ["BTC", "Delta Neutral"]),
    "restart_short": (lambda: r.restart_notice(**{**RESTART, "side": "short"}), ["0.0012 BTC", "$120.00"]),
    "restart_orders": (lambda: r.restart_notice(**{**RESTART, "cancelled": False}), ["0.0012 BTC"]),
    "restart_kept": (lambda: r.restart_notice(**RESTART, stop_kept=True), ["0.0012 BTC"]),
    "restart_kept_price": (lambda: r.restart_notice(**RESTART, stop_kept=True, stop_price=95833), ["$95,833.00"]),
    "restart_stop_unread": (lambda: r.restart_notice(**RESTART, stop_kept=None), ["0.0012 BTC"]),
    "restart_unknown": (lambda: r.restart_notice(**{**RESTART, "position": "unknown"}, stop_kept=True), ["BTC"]),
    "restart_flat": (lambda: r.restart_notice(**{**RESTART, "position": "flat"}), ["BTC", "Market Maker"]),
    "restart_flat_orders": (lambda: r.restart_notice(**{**RESTART, "position": "flat", "cancelled": False}), ["BTC"]),
    "restart_vol": (lambda: r.restart_notice(**{**RESTART, "strategy": "vol"}), ["0.0012 BTC", "$120.00"]),
    **{f"restart_dn_{s}": (lambda s=s: r.restart_notice(
        **{**RESTART, "strategy": "dn", "coin": "SOL", "value": 500}, sides=s), ["SOL", "$500.00"])
       for s in ("both", "bought", "short")},
    "stopping_all": (r.stopping_all, ["Mainnet", "Testnet"]),
    "all_ok": (lambda: r.stop_all_result(bots=[MM, CP], network="mainnet", plans="none",
                                         own_positions=[("ETH", "long"), ("SOL", "short")]),
               ["Market Maker", "Mainnet", "Testnet", "ETH", "SOL"]),
    "all_none": (lambda: r.stop_all_result(bots=[], network="mainnet", plans="cancelled", own_positions=None), ["Mainnet"]),
    "all_mixed": (lambda: r.stop_all_result(
        bots=[r.StoppedBot("grid", "mainnet", "BTC", closed=c, cancelled=o) for c, o in
              ((None, True), (False, True), (True, None))]
        + [r.StoppedBot("copy", "testnet", None, closed=c) for c in (None, False)]
        + [r.StoppedBot("vol", "testnet", "BTC", held=False)], network="mainnet", plans="unconfirmed"),
        ["BTC", "Mainnet", "Testnet"]),
}


# ── the approved design ─────────────────────────────────────────

@pytest.mark.parametrize("sid", APPROVED_CALLS)
def test_the_screen_is_the_approved_one(sid):
    screen = APPROVED_CALLS[sid]()
    assert text_of(screen) == APPROVED[sid][0]
    assert buttons_of(screen) == APPROVED[sid][1]


# ── every state, every language ─────────────────────────────────

def _visible(screen):
    return re.sub("[\u2066-\u2069]", "", screen.plain)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", STATES)
def test_every_state_keeps_its_values_in_every_language(name, lang):
    build, values = STATES[name]
    with language_context(lang):
        screen = build()
    text = _visible(screen)
    assert not [v for v in values if v not in text], text
    assert "{" not in text and "**" not in text and "None" not in text
    assert screen.keyboard.inline_keyboard


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("sid", APPROVED_CALLS)
def test_the_approved_screens_keep_their_figures_in_every_language(sid, lang):
    figures = set(re.findall(r"[+−]?\$[\d,.]*\d|0x\w+…\w+|\d\d:\d\d|0\.0012 BTC", APPROVED[sid][0]))
    with language_context(lang):
        text = _visible(APPROVED_CALLS[sid]())
    assert not [f for f in figures if f not in text], text


def test_every_function_of_the_module_is_covered():
    public = {n for n, f in inspect.getmembers(r, inspect.isfunction) if f.__module__ == r.__name__ and n[0] != "_"}
    source = inspect.getsource(inspect.getmodule(test_every_function_of_the_module_is_covered))
    assert not {n for n in public - {"word"} if f"r.{n}" not in source}


@pytest.mark.parametrize("lang", LANGS)
def test_a_caption_fits_under_a_picture(lang):
    long = dict(coin="WWWWWWWWWWWWWWWWWWWW", network="testnet")
    with language_context(lang):
        screens = [
            r.bot_result(**{**SL, **long, "strategy": "rgrid", "before_fees": -1234567.89, "stop_loss": 1000000},
                         others=("WWWWWWWWWWWWWWWWWWWA", "WWWWWWWWWWWWWWWWWWWB", "WWWWWWWWWWWWWWWWWWWC", "WWWWWWWWWWWWWWWWWWWD"),
                         yours=123456.12345678),
            r.volume_result(**{**VOL, **long}, ended="stop_loss", stop_loss=1),
            r.delta_neutral_result(**{**DN, **long}, ended="uneven"),
            r.trade_result(**{**TRADE, **long}, take_profit_cancelled=True, closed_by="liquidated"),
            r.copy_result(**{**COPIED, **long}, closed_by="trade_stop_loss"),
            r.history_card(**{**OLD, **long}),
            *(call() for sid, call in APPROVED_CALLS.items() if sid.startswith("r_")),
        ]
    assert max(len(s.plain.encode("utf-16-le")) // 2 for s in screens) <= 1024


# ── figures that could mislead ──────────────────────────────────

def test_unknown_fees_are_said_and_never_guessed():
    text = text_of(r.trade_result(**{**TRADE, "fees": None}))
    assert text.startswith("**+$10.00 before fees** · ETH long closed") and "after" not in text


def test_an_unknown_result_is_loading_and_never_zero():
    for screen in (r.bot_result(**{**BOT, "before_fees": None}), r.trade_result(**{**TRADE, "before_fees": None}),
                   r.volume_result(**{**VOL, "traded": None, "before_fees": None})):
        assert "loading" in text_of(screen).split("\n")[0] and "$0.00" not in text_of(screen)
    assert text_of(r.volume_result(**{**VOL, "fees": None})).startswith("**$10,080 traded, cost loading** · BTC spot")
    assert "|Funding included  **loading**" in text_of(r.delta_neutral_result(**{**DN, "funding": None}))
    assert "about **loading**" in text_of(r.stop_unconfirmed(**OPEN, ended="stop_loss"))
    assert "long, loading" in text_of(r.restart_notice(**{**RESTART, "value": None}))


def test_a_result_of_exactly_zero_has_no_sign():
    assert text_of(r.trade_result(**{**TRADE, "before_fees": 0.86})).startswith("**$0.00 after $0.86 in fees**")


def test_a_small_coin_keeps_its_decimals():
    text = text_of(r.restart_notice(**{**RESTART, "coin": "kPEPE", "size": 1250000.5}, stop_kept=True, stop_price=0.00001234))
    assert "**1,250,000.5 kPEPE** long" in text and "**$0.00001234**, still on Nado" in text


def test_a_small_profit_can_be_a_loss_after_fees():
    screen = r.bot_result(**{**BOT, "before_fees": 0.5})
    assert text_of(screen).startswith("**−$0.19 after $0.69 in fees** · BTC Grid")
    assert buttons_of(screen) == ["See the trades", "Set up again|Home"]


def test_the_caption_adds_up_with_the_rounded_figures_on_the_card():
    # The card would print $2.06 and $0.69.
    assert text_of(r.bot_result(**{**BOT, "before_fees": 2.064, "fees": 0.686})).startswith("**+$1.37 after $0.69")


def test_the_sign_of_the_fees_does_not_matter():
    assert text_of(r.trade_result(**{**TRADE, "fees": -0.86})) == text_of(r.trade_result(**TRADE))


@pytest.mark.parametrize("before, more", [(-4.57, "$0.08 further down"), (-4.49, None), (-4.0, None), (3, None)])
def test_the_distance_past_the_stop_is_only_said_when_there_is_one(before, more):
    text = text_of(r.bot_result(**{**SL, "before_fees": before}))
    assert "Your stop loss was −$5.00. The position closed at the market price" in text
    assert (more in text) if more else ("further" not in text)


def test_the_distance_past_the_stop_is_not_guessed_without_fees():
    assert "further" not in text_of(r.bot_result(**{**SL, "before_fees": -9, "fees": None}))


def test_no_stop_loss_is_not_named_when_its_figure_is_missing():
    assert "Your stop loss was" not in text_of(r.bot_result(**{**SL, "stop_loss": None}))


def test_a_position_that_was_never_held_is_not_called_closed():
    text = text_of(r.bot_result(**BOT, held=False))
    assert "held no position" in text and "is closed" not in text


def test_the_users_own_part_stays_open_and_its_orders_are_mentioned():
    text = text_of(r.bot_result(**BOT, yours=0.01))
    assert "Your own 0.01 BTC position is still open. All BTC orders were cancelled, yours too." in text


@pytest.mark.parametrize("held", [True, False])
def test_a_position_nobody_can_place_is_not_called_the_users(held):
    screen = r.bot_result(**BOT, yours=0.01, unsure=True, held=held)
    text = text_of(screen)
    assert "**0.01 BTC is still open.** Nadobro could not confirm that the bot opened it" in text
    assert "Your own" not in text and "held no position" not in text
    assert screen.keyboard.inline_keyboard[0][0].callback_data == "portfolio:view"


def test_a_short_is_called_a_short():
    assert "ETH short closed" in text_of(r.trade_result(**{**TRADE, "side": "short"}))
    assert "|Still open  **0.0012 BTC** short, $120.00" in text_of(r.restart_notice(**{**RESTART, "side": "short"}))
    with pytest.raises(KeyError):
        r.trade_result(**{**TRADE, "side": "sell"})


def test_an_exit_is_only_called_cancelled_when_it_was():
    assert "cancelled" not in text_of(r.trade_result(**{**TRADE, "stop_loss_cancelled": False}))
    assert "cancelled" not in text_of(r.trade_result(**TRADE, closed_by="stop_loss"))


def test_a_copy_that_goes_on_says_so_and_one_that_ended_does_not():
    assert "Still copying." in text_of(r.copy_result(**COPIED))
    assert "Still copying." not in text_of(r.copy_result(**COPIED, copying=False))


def test_volume_that_ended_with_a_gain_is_not_shown_as_a_cost():
    assert text_of(r.volume_result(**{**VOL, "before_fees": 2.5})).startswith(
        "**$10,080 traded, +$0.48 after fees** · BTC spot")


def test_testnet_is_named_on_every_caption_and_mainnet_adds_nothing():
    def both(build, args):
        return text_of(build(**{**args, "network": "testnet"})), text_of(build(**{**args, "network": "mainnet"}))

    for build, args in ((r.bot_result, SL), (r.volume_result, VOL), (r.delta_neutral_result, DN),
                        (r.trade_result, TRADE), (r.copy_result, COPIED), (r.history_card, OLD)):
        test, main = both(build, args)
        assert test.replace("\nTestnet, not real money", "") == main and test != main


def test_an_older_trade_shows_its_date():
    text = r.history_card(**{**OLD, "now": at(9, 0, day=26)}).text
    assert text.count('format="dt"') == 2 and "2026-12-24 08:53 UTC" in text
    overnight = r.history_card(**{**OLD, "opened_at": at(8, 0, day=22)}).text
    assert overnight.count('format="dt"') == 2
    assert "Opened loading, closed 09:41" in text_of(r.history_card(**{**OLD, "opened_at": None}))


def test_a_run_from_history_says_when_it_ran_and_how_it_ended():
    text = text_of(r.run_card(**RUN))
    assert "**−$5.08 after $1.20 in fees** · BTC Grid\n⚪ Market Maker stopped, stop loss reached\n" in text
    assert "Started 08:53 UTC, stopped 09:41 UTC" in text or "Started 08:53, stopped 09:41" in text
    running = text_of(r.run_card(**{**RUN, "stopped_at": None, "ended": None, "fees": None}))
    assert "**−$3.88 before fees**" in running and "stopped" not in running
    assert buttons_of(r.run_card(**RUN)) == ["Trades", "Close this card"]


def test_a_run_of_a_kind_that_no_longer_exists_has_a_name():
    assert [r.run_title(s, "BTC") for s in ("vol", "dn", "copy", "old_kind")] == [
        "BTC spot", "BTC Delta Neutral", "BTC Copy trading", "BTC Old Kind"]


def test_history_has_no_button_past_its_ends():
    assert buttons_of(r.history_card(**{**OLD, "newer": None})) == ["Older", "Close this card"]
    assert buttons_of(r.history_card(**{**OLD, "newer": None, "older": None})) == ["Close this card"]


def test_nothing_traded_shows_no_figure():
    text = text_of(r.nothing_traded(strategy="mid", coin="BTC", network="testnet", ended="time_limit"))
    assert "$" not in text and "⚪ Market Maker finished, time limit reached · Testnet" in text


# ── endings that need the user ──────────────────────────────────

def test_a_stop_loss_that_is_not_confirmed_never_says_closed():
    screen = r.stop_unconfirmed(**{**OPEN, "cancelled": None}, ended="stop_loss", result=-5.08)
    assert text_of(screen) == """**Stop loss reached, close not confirmed** · Mainnet
🔴 Needs you · Market Maker has stopped

|Result after fees  about **−$5.08**
|Position  **0.0012 BTC**
|Position closed  **not confirmed**
|Orders cancelled  **not confirmed**

Nado did not answer in time. Checking again is safe: it only reads."""
    assert buttons_of(screen) == ["Check again {blue}", "Close position {red}|Open Nado", "Home"]


def test_a_position_known_to_be_open_is_not_called_unconfirmed():
    screen = r.stop_unconfirmed(**{**OPEN, "closed": False})
    assert text_of(screen).startswith("**0.0012 BTC is still open** · Mainnet")
    assert "|Position closed  **no**" in text_of(screen) and "did not answer" not in text_of(screen)
    assert buttons_of(screen) == ["Close position {red}|Open Nado", "Home"]


def test_leftover_orders_get_a_cancel_and_no_close():
    screen = r.stop_unconfirmed(**{**OPEN, "closed": True, "cancelled": None})
    assert text_of(screen).startswith("**BTC orders may still be open** · Mainnet")
    assert buttons_of(screen) == ["Check again {blue}", "Cancel its orders {red}|Open Nado", "Home"]


def test_a_confirmed_stop_has_no_warning_screen():
    with pytest.raises(ValueError):
        r.stop_unconfirmed(**{**OPEN, "closed": True})


def test_volume_is_never_offered_a_position_close():
    for screen in (r.stop_unconfirmed(**{**OPEN, "strategy": "vol"}), r.restart_notice(**{**RESTART, "strategy": "vol"}),
                   r.restart_notice(**{**RESTART, "strategy": "vol", "position": "unknown"})):
        assert not [b for b in buttons_of(screen) if "Close" in b or "stop loss" in b]


def test_a_kept_stop_order_is_not_called_none():
    screen = r.restart_notice(**RESTART, stop_kept=True)
    assert "|Stop loss  **still on Nado**" in text_of(screen) and "**none**" not in text_of(screen)
    assert buttons_of(screen) == ["Close position {red}", "View position|Home"]


def test_restart_orders_that_are_not_confirmed_can_be_checked():
    screen = r.restart_notice(**{**RESTART, "cancelled": False})
    assert "|Bot orders  **not confirmed**" in text_of(screen)
    assert buttons_of(screen) == ["Set a stop loss {blue}|Close position {red}", "Check again", "View position|Home"]


def test_a_restart_nado_did_not_answer_claims_nothing():
    screen = r.restart_notice(**{**RESTART, "position": "unknown", "cancelled": False})
    text = text_of(screen)
    assert text.startswith("**Your BTC position may still be open** · Mainnet") and "0.0012" not in text
    assert "**none**" not in text and "Set up again" not in " ".join(buttons_of(screen))


def test_set_up_again_after_a_restart_only_when_nothing_is_open():
    flat = r.restart_notice(**{**RESTART, "position": "flat"})
    assert text_of(flat).startswith("**No BTC position is open** · Mainnet\n⚪ Market Maker stopped by a restart")
    assert buttons_of(flat) == ["Set up again {blue}|Home"]
    assert "Set up again" not in " ".join(buttons_of(r.restart_notice(**{**RESTART, "position": "flat", "cancelled": False})))
    with pytest.raises(ValueError):
        r.restart_notice(**{**RESTART, "position": ""})


def test_delta_neutral_after_a_restart():
    args = {**RESTART, "strategy": "dn", "coin": "SOL", "value": 500}
    both, lone = r.restart_notice(**args), r.restart_notice(**args, sides="short")
    assert "|Still open  **SOL bought and SOL short**, about $500.00 each" in text_of(both)
    assert buttons_of(both) == ["Close both sides {red}", "Portfolio|Home"]
    assert "counts in full" in text_of(lone) and buttons_of(lone)[0] == "Close position {red}"


# ── /stop_all ───────────────────────────────────────────────────

def test_stop_all_names_each_bot():
    screen = r.stop_all_result(bots=[MM, CP], network="mainnet", plans="none",
                               own_positions=[("ETH", "long"), ("SOL", "short")])
    assert text_of(screen) == """**All bots stopped**
⚪ Stopped · Mainnet and Testnet

|Market Maker, Mainnet  **stopped**, position closed
|Copy trading, Testnet  **stopped**, its copies are closed
|Typed plans  **none**

Your own positions stay open on Mainnet: **ETH long, SOL short**."""
    assert buttons_of(screen) == ["Portfolio|Home"]


def test_one_unconfirmed_bot_makes_stop_all_unconfirmed():
    screen = r.stop_all_result(bots=[r.StoppedBot("grid", "mainnet", "BTC", closed=None), CP], network="mainnet")
    text = text_of(screen)
    assert text.startswith("**Not everything is confirmed stopped**\n🔴 Needs you") and "All bots stopped" not in text
    assert "|Market Maker, Mainnet  **not confirmed**, BTC may still be open" in text
    assert buttons_of(screen) == ["Check again {blue}", "Close position {red}|Open Nado", "Portfolio|Home"]


def test_stop_all_says_nothing_about_plans_it_did_not_touch():
    screen = r.stop_all_result(bots=[], network="mainnet")
    assert text_of(screen) == "**No bot was running**\n⚪ Stopped · Mainnet and Testnet"
    assert text_of(r.stop_all_result(bots=[], network="mainnet", plans="cancelled")).startswith("**No bot was running**")
    assert "All bots stopped" not in text_of(r.stop_all_result(bots=[MM], network="mainnet", plans="unconfirmed"))


# ── buttons ─────────────────────────────────────────────────────

def _buttons(screen):
    return [b for row in screen.keyboard.inline_keyboard for b in row]


def test_no_result_highlights_trading_again():
    for build in (*(c for s, c in APPROVED_CALLS.items() if s.startswith("r_")),
                  *(c for n, (c, _) in STATES.items() if n.startswith(("bot_", "vol_", "dn_", "trade_", "copy_", "nothing")))):
        assert not [b.text for b in _buttons(build()) if (b.api_kwargs or {}).get("style")]


def test_actions_carry_the_network_and_fit_a_long_market():
    coin = "WWWWWWWWWWWWWWWWWWWWWWWW"
    for network, tag in (("mainnet", "m"), ("testnet", "t")):
        args = {**RESTART, "coin": coin, "network": network, "run": 2**31, "cancelled": False}
        dn = {**OPEN, "strategy": "dn", "network": network}
        screens = [r.restart_notice(**args), r.stop_unconfirmed(**{**OPEN, "coin": coin, "network": network}),
                   r.stop_unconfirmed(**{**OPEN, "network": network, "closed": True, "cancelled": None}),
                   r.stop_unconfirmed(**dn)]
        acts = [b.callback_data for s in screens for b in _buttons(s) if (b.callback_data or "").startswith("x:")]
        assert acts and all(a.split(":")[3] == tag for a in acts)
        assert all(len(a.encode()) <= kit.CALLBACK_LIMIT for a in acts)


def test_open_nado_goes_to_the_network_of_the_message():
    def link(network):
        return next(b.url for b in _buttons(r.stop_unconfirmed(**{**OPEN, "network": network})) if b.url)

    assert link("mainnet") == "https://app.nado.xyz" and link("testnet") == "https://testnet.nado.xyz"


def test_the_card_buttons_use_the_callbacks_that_exist():
    data = {b.text: b.callback_data for b in _buttons(r.bot_result(**BOT)) + _buttons(r.history_card(**OLD))}
    assert data == {"Trades": "portfolio:session_trades:812:0", "Set up again": "strategy:preview:grid", "Home": "nav:main",
                    "Newer": "portfolio:share_pnl:vp:41", "Older": "portfolio:share_pnl:vp:39", "Close this card": r.HIDE}


def test_a_name_from_outside_cannot_add_formatting():
    text = r.trade_result(**{**TRADE, "coin": "<b>X</b>**"}).text
    assert "&lt;b&gt;X&lt;/b&gt;**" in text


@pytest.mark.parametrize("ended, limit, line", [
    ("stop_loss", {"stop_loss": 5}, "Your stop loss was −$5.00."),
    ("take_profit", {"take_profit": 1.2}, "Your take profit was +$1.20."),
])
def test_a_bot_that_held_nothing_is_not_said_to_have_closed_a_position(ended, limit, line):
    text = text_of(r.bot_result(**{**BOT, "ended": ended}, **limit, held=False))
    assert line in text and "It held no position when it stopped. It stays off" in text
    assert "position closed" not in text


def test_a_short_that_comes_with_a_minus_is_worth_a_plain_amount():
    text = text_of(r.restart_notice(**{**RESTART, "side": "short", "size": -0.0012, "value": -120}))
    assert "**0.0012 BTC** short, $120.00" in text


def test_volume_orders_that_are_still_open_can_be_cancelled():
    screen = r.stop_unconfirmed(**{**OPEN, "strategy": "vol", "closed": False, "cancelled": False})
    assert "Cancel its orders {red}|Open Nado" in buttons_of(screen)
    # A position goes through the close review, which cancels its orders too.
    assert "Close position {red}|Open Nado" in buttons_of(r.stop_unconfirmed(**{**OPEN, "closed": False, "cancelled": False}))


def test_a_run_of_no_known_kind_is_not_called_delta_neutral():
    with pytest.raises(KeyError):
        r.nothing_traded(strategy="copy", coin="BTC", network="mainnet", ended="user")
