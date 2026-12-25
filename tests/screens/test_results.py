"""Results: captions under the card, unconfirmed endings, the restart notice and /stop_all."""
from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.nadobro.i18n import language_context
from src.nadobro.screens import kit, results as r
from src.nadobro.strategy.run_endings import ENDINGS as REASONS
from tests.screens.design import buttons_of, text_of

ENDINGS = sorted({*REASONS.values(), "liquidated"})
LANGS = ("en", "zh", "fr", "ar", "ru", "ko")
TRADER = "0x4b1d2c3e4f5a6b7c8d9e0f1a2b3c4d5e6f7077e0"
WALLET = "0x7a3f00000000000000000000000000000000" + "91c2"
RUN_BUTTONS = ["Trades|Set up again", "Home"]

# The exact words and buttons of the main screens, in the notation of tests/screens/design.py.
# The card prints the fees, so a caption under it says "after fees" without the amount.
EXPECTED = {
    "r_bot": ("**+$1.37** after fees\nBTC Grid stopped by you\nYour ETH and SOL positions are still open.", RUN_BUTTONS),
    "r_sl": ("**−$5.08** after fees\nBTC Grid stopped at your stop loss of −$5.00", ["See the trades", "Set up again|Home"]),
    "r_trade": ("**+$9.14** after fees\nETH long closed", ["History|Trade", "Home"]),
    "r_copy": ("**+$6.10** after fees\n0x4b1d…77e0 closed SOL, so yours closed too.", ["Copy trading|History", "Home"]),
    "r_volume": ("**$10,080 traded for $3.12**\nBTC spot reached its target", RUN_BUTTONS),
    "r_dn": ("**+$0.35** after fees\nSOL Delta Neutral reached its time limit, funding +$1.50", RUN_BUTTONS),
    "r_history": ("**−$2.41** after fees\nBTC short, 08:53 to 09:41", ["Newer|Older", "Close this card"]),
    "r_run": ("**−$5.08** after fees\nBTC Grid stopped at your stop loss, 08:53 to 09:41", ["Trades", "Close this card"]),
    "r_test": ("**+$9.14** after fees\nTestnet\nETH long closed", ["History|Trade", "Home"]),
    "r_no_card": ("**+$1.37** after $0.69 in fees\nBTC Grid stopped by you", ["See the card", *RUN_BUTTONS]),
    "r_nothing": ("**Nothing was traded**\nBTC Reverse Grid stopped by you", ["Set up again|Home"]),
    "r_unlinked": ("**Market Maker stopped, its wallet is no longer linked**\n🔴 Nothing was closed or cancelled\n"
                   "Open Nado with 0x7a3f…91c2 and check BTC", ["Open Nado {blue}", "Home"]),
    "close_both": ("**Close both sides of your SOL Delta Neutral?**\n\nSells  2.5 SOL, about $500.00\n"
                   "Closes the short of  2.4 SOL, about $480.00\n\nBoth close at the market price.",
                   ["Close both now {red}", "Check again", "Home"]),
    "closing_both": ("**Closing both sides of your SOL Delta Neutral**", ["Home"]),
    "n_restart": ("**0.0012 BTC long is still open, about $120.00**\nBTC Grid stopped by a restart\n🔴 No stop loss",
                  ["Set a stop loss {blue}|Close position {red}", "View position|Home"]),
    "stop_open": ("**0.0012 BTC may still be open**\nBTC Grid stopped by you",
                  ["Check again {blue}", "Close position {red}|Open Nado", "Home"]),
    "stopping_all": ("**Stopping all bots on Mainnet and Testnet**", ["Home"]),
    "all_ok": ("**All bots stopped**\nMarket Maker, Mainnet  stopped, position closed\n"
               "Copy trading, Testnet  stopped, its copies are closed\nTyped plans  none\n"
               "Your own positions stay open on Mainnet: ETH long, SOL short.", ["Portfolio|Home"]),
}


def at(hour, minute, day=24):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp()


def _samples(network):
    bot = dict(strategy="grid", coin="BTC", network=network, run=812, before_fees=2.06, fees=0.69, ended="user")
    return SimpleNamespace(
        network=network, BOT=bot,
        SL={**bot, "before_fees": -4.57, "fees": 0.51, "ended": "stop_loss", "stop_loss": 5},
        TRADE=dict(coin="ETH", side="long", network=network, before_fees=10, fees=0.86, stop_loss_cancelled=True),
        COPIED=dict(coin="SOL", trader=TRADER, network=network, before_fees=6.39, fees=0.29),
        VOL=dict(coin="BTC", network=network, run=7, traded=10080, before_fees=-1.10, fees=2.02),
        DN=dict(coin="SOL", network=network, run=9, before_fees=1.21, fees=0.86, funding=1.5),
        OLD=dict(coin="BTC", side="short", network=network, before_fees=-1.99, fees=0.42, opened_at=at(8, 53),
                 closed_at=at(9, 41), now=at(11, 0), newer=41, older=39),
        RUN=dict(strategy="grid", coin="BTC", network=network, run=61, before_fees=-3.88, fees=1.20,
                 started_at=at(8, 53), stopped_at=at(9, 41), now=at(11, 0), ended="stop_loss"),
        OPEN=dict(strategy="grid", coin="BTC", network=network, run=812, size=0.0012, closed=None, cancelled=True),
        RESTART=dict(strategy="grid", coin="BTC", network=network, run=812, position="open", cancelled=True,
                     side="long", size=0.0012, value=120),
        SIDES=dict(coin="SOL", network=network, run=9, bought_value=500, short_value=480),
    )


MAIN = _samples("mainnet")
BOT, SL, TRADE, COPIED, VOL, DN, OLD, RUN, OPEN, RESTART = (
    MAIN.BOT, MAIN.SL, MAIN.TRADE, MAIN.COPIED, MAIN.VOL, MAIN.DN, MAIN.OLD, MAIN.RUN, MAIN.OPEN, MAIN.RESTART)
MM, CP = r.StoppedBot("grid", "mainnet", "BTC"), r.StoppedBot("copy", "testnet")


def _calls(s):
    """The screens of EXPECTED, drawn for the network of ``s``."""
    return {
        "r_bot": lambda: r.bot_result(**s.BOT, others=("ETH", "SOL")),
        "r_sl": lambda: r.bot_result(**s.SL),
        "r_trade": lambda: r.trade_result(**s.TRADE),
        "r_copy": lambda: r.copy_result(**s.COPIED),
        "r_volume": lambda: r.volume_result(**s.VOL),
        "r_dn": lambda: r.delta_neutral_result(**s.DN),
        "r_history": lambda: r.history_card(**s.OLD),
        "r_run": lambda: r.run_card(**s.RUN),
        "r_test": lambda: r.trade_result(**{**s.TRADE, "network": "testnet"}),
        "r_no_card": lambda: r.card_on_tap(r.bot_result(**s.BOT), run=7),
        "r_nothing": lambda: r.nothing_traded(strategy="rgrid", coin="BTC", network=s.network, ended="user"),
        "r_unlinked": lambda: r.wallet_unlinked(strategy="mid", network=s.network, wallet=WALLET, coin_names=("BTC",)),
        "close_both": lambda: r.close_both(**s.SIDES, bought=2.5, short=2.4),
        "closing_both": lambda: r.closing_both(coin="SOL", network=s.network),
        "n_restart": lambda: r.restart_notice(**s.RESTART),
        "stop_open": lambda: r.stop_unconfirmed(**s.OPEN),
        "stopping_all": r.stopping_all,
        "all_ok": lambda: r.stop_all_result(bots=[MM, CP], network=s.network, plans="none",
                                            own_positions=[("ETH", "long"), ("SOL", "short")]),
    }


def _states(s):
    """Every other state, with the figures and names that must survive in every language. A fee amount is
    expected only where there is no card to print it."""
    return {
        **{f"bot_{e}": (lambda e=e: r.bot_result(**{**s.BOT, "ended": e}), ["+$1.37", "BTC Grid"])
           for e in ("take_profit", "time_limit", "liquidated", "near_liquidation", "safety_limit", "network", "restart")},
        "bot_tp": (lambda: r.bot_result(**{**s.BOT, "ended": "take_profit", "take_profit": 1.2}), ["+$1.37", "+$1.20"]),
        "bot_flat": (lambda: r.bot_result(**s.BOT, held=False), ["+$1.37"]),
        "bot_one_other": (lambda: r.bot_result(**s.BOT, others=("ETH",)), ["ETH"]),
        "bot_many_others": (lambda: r.bot_result(**s.BOT, others=tuple("ABCDE")), ["+$1.37"]),
        "bot_yours": (lambda: r.bot_result(**s.BOT, yours=0.01), ["0.01 BTC", "🔴"]),
        "bot_unsure": (lambda: r.bot_result(**s.BOT, yours=0.01, unsure=True), ["0.01 BTC", "Nadobro", "🔴"]),
        "bot_sl_better": (lambda: r.bot_result(**{**s.SL, "before_fees": -4.4}), ["−$4.91", "−$5.00"]),
        "bot_no_fees": (lambda: r.bot_result(**{**s.SL, "fees": None}), ["−$4.57", "−$5.00"]),
        "bot_loading": (lambda: r.bot_result(**{**s.BOT, "before_fees": None}), ["BTC Grid"]),
        **{f"vol_{e}": (lambda e=e: r.volume_result(**s.VOL, ended=e), ["$10,080", "$3.12"])
           for e in ("target", "user", "time_limit", "order_failed", "stop_loss")},
        "vol_gain": (lambda: r.volume_result(**{**s.VOL, "before_fees": 2.5}), ["$10,080", "+$0.48"]),
        "vol_no_cost": (lambda: r.volume_result(**{**s.VOL, "fees": None}), ["$10,080"]),
        "vol_no_volume": (lambda: r.volume_result(**{**s.VOL, "traded": None}), ["−$3.12"]),
        "vol_no_volume_no_card": (lambda: r.card_on_tap(r.volume_result(**{**s.VOL, "traded": None}), run=7),
                                  ["−$3.12", "$2.02"]),
        "vol_own_orders": (lambda: r.volume_result(**s.VOL, own_orders=True), ["BTC"]),
        **{f"dn_{e}": (lambda e=e: r.delta_neutral_result(**s.DN, ended=e), ["+$0.35", "+$1.50", "SOL Delta Neutral"])
           for e in ("time_limit", "user", "funding", "uneven", "early")},
        "dn_stop_loss": (lambda: r.delta_neutral_result(**s.DN, ended="stop_loss", stop_loss=5), ["−$5.00"]),
        "dn_no_card": (lambda: r.card_on_tap(r.delta_neutral_result(**s.DN), run=9), ["+$0.35", "$0.86", "+$1.50"]),
        "nothing_vol": (lambda: r.nothing_traded(strategy="vol", coin="BTC", network=s.network, ended="order_failed"),
                        ["BTC"]),
        "unlinked_copy": (lambda: r.wallet_unlinked(strategy="copy", network=s.network, wallet=WALLET),
                          ["0x7a3f…91c2", "🔴"]),
        **{f"ended_{e}": (lambda e=e: r.bot_result(**{**s.BOT, "ended": e}), ["+$1.37", "BTC Grid"]) for e in ENDINGS},
        **{f"close_{e}": (lambda b=b, sh=sh: r.close_both(**s.SIDES, bought=b, short=sh), [size, value])
           for e, b, sh, size, value in (("bought", 2.5, 0, "2.5 SOL", "$500.00"), ("short", 0, 2.4, "2.4 SOL", "$480.00"))},
        "closing_one": (lambda: r.closing_both(coin="SOL", network=s.network, both=False), ["SOL"]),
        "trade_both": (lambda: r.trade_result(**s.TRADE, take_profit_cancelled=True), ["+$9.14", "ETH"]),
        **{f"trade_{e}": (lambda e=e: r.trade_result(**{**s.TRADE, "side": "short", "before_fees": -20}, closed_by=e),
                          ["−$20.86", "ETH"]) for e in ("stop_loss", "take_profit", "liquidated")},
        "trade_no_card": (lambda: r.card_on_tap(r.trade_result(**s.TRADE), trade=5), ["+$9.14", "$0.86", "ETH"]),
        "copy_trader_mostly": (lambda: r.copy_result(**s.COPIED, closed_by="trader_mostly"),
                               ["+$6.10", "SOL", "0x4b1d…77e0"]),
        **{f"copy_{e}": (lambda e=e: r.copy_result(**s.COPIED, closed_by=e), ["+$6.10", "SOL"])
           for e in ("trade_stop_loss", "trade_take_profit", "nado")},
        "copy_over": (lambda: r.copy_result(**s.COPIED, copying=False), ["SOL", "0x4b1d…77e0"]),
        "copy_no_card": (lambda: r.card_on_tap(r.copy_result(**s.COPIED), copied=3), ["+$6.10", "$0.29"]),
        "history_long": (lambda: r.history_card(**{**s.OLD, "side": "long"}), ["−$2.41", "08:53", "09:41"]),
        "history_no_card": (lambda: r.card_on_tap(r.run_card(**s.RUN), run=61), ["−$5.08", "$1.20", "BTC Grid"]),
        "running": (lambda: r.run_card(**{**s.RUN, "stopped_at": None, "ended": None}), ["−$5.08", "BTC Grid", "08:53"]),
        **{f"open_{e}": (lambda e=e: r.stop_unconfirmed(**{**s.OPEN, "cancelled": None}, ended=e, result=-5.08),
                         ["−$5.08", "0.0012 BTC", "BTC Grid", "🔴"])
           for e in ("stop_loss", "take_profit", "time_limit", "near_liquidation", "target")},
        **{f"open_after_{e}": (lambda e=e: r.stop_unconfirmed(**s.OPEN, ended=e), ["0.0012 BTC", "BTC Grid"])
           for e in (*ENDINGS, "a reason without words")},
        "open_sl_known": (lambda: r.stop_unconfirmed(**{**s.OPEN, "closed": False}, ended="stop_loss", result=-5.08),
                          ["0.0012 BTC", "−$5.08"]),
        "open_known": (lambda: r.stop_unconfirmed(**{**s.OPEN, "closed": False}), ["0.0012 BTC"]),
        "open_known_no_size": (lambda: r.stop_unconfirmed(**{**s.OPEN, "closed": False, "size": None}), ["BTC"]),
        "open_no_size": (lambda: r.stop_unconfirmed(**{**s.OPEN, "size": None}), ["BTC"]),
        "open_orders": (lambda: r.stop_unconfirmed(**{**s.OPEN, "closed": True, "cancelled": None}), ["BTC"]),
        "open_orders_known": (lambda: r.stop_unconfirmed(**{**s.OPEN, "closed": True, "cancelled": False}), ["BTC"]),
        "open_vol": (lambda: r.stop_unconfirmed(**{**s.OPEN, "strategy": "vol"}), ["0.0012 BTC"]),
        "open_dn": (lambda: r.stop_unconfirmed(**{**s.OPEN, "strategy": "dn", "size": None}), ["BTC Delta Neutral"]),
        "restart_short": (lambda: r.restart_notice(**{**s.RESTART, "side": "short"}), ["0.0012 BTC", "$120.00", "🔴"]),
        "restart_orders": (lambda: r.restart_notice(**{**s.RESTART, "cancelled": False}), ["0.0012 BTC", "$120.00"]),
        "restart_kept": (lambda: r.restart_notice(**s.RESTART, stop_kept=True), ["0.0012 BTC", "$120.00"]),
        "restart_kept_price": (lambda: r.restart_notice(**s.RESTART, stop_kept=True, stop_price=95833),
                               ["0.0012 BTC", "$120.00", "$95,833.00"]),
        "restart_stop_unread": (lambda: r.restart_notice(**s.RESTART, stop_kept=None), ["0.0012 BTC", "$120.00"]),
        "restart_unknown": (lambda: r.restart_notice(**{**s.RESTART, "position": "unknown"}, stop_kept=True), ["BTC"]),
        "restart_flat": (lambda: r.restart_notice(**{**s.RESTART, "position": "flat"}), ["BTC Grid"]),
        "restart_flat_orders": (lambda: r.restart_notice(**{**s.RESTART, "position": "flat", "cancelled": False}),
                                ["BTC"]),
        "restart_vol": (lambda: r.restart_notice(**{**s.RESTART, "strategy": "vol"}), ["0.0012 BTC", "$120.00"]),
        **{f"restart_dn_{side}": (lambda side=side: r.restart_notice(
            **{**s.RESTART, "strategy": "dn", "coin": "SOL", "value": 500}, sides=side), ["SOL", "$500.00", "🔴"])
           for side in ("both", "bought", "short")},
        "all_none": (lambda: r.stop_all_result(bots=[], network=s.network, plans="cancelled", own_positions=None), []),
        "all_mixed": (lambda: r.stop_all_result(
            bots=[r.StoppedBot("grid", "mainnet", "BTC", closed=c, cancelled=o) for c, o in
                  ((None, True), (False, True), (True, None))]
            + [r.StoppedBot("copy", "testnet", None, closed=c) for c in (None, False)]
            + [r.StoppedBot("vol", "testnet", "BTC", held=False)], network=s.network, plans="unconfirmed"),
            ["BTC", "Mainnet", "Testnet", "🔴"]),
    }


EXPECTED_CALLS = _calls(MAIN)
STATES = _states(MAIN)
# Every screen of the module, for each network.
EVERY = {n: {**{k: c for k, c in _calls(s).items() if k != "r_test"}, **{k: c for k, (c, _) in _states(s).items()}}
         for n, s in (("mainnet", MAIN), ("testnet", _samples("testnet")))}
# /stop_all stops the bots of both networks at once, so it names both and belongs to neither.
BOTH_NETWORKS = ("stopping_all", "all_ok", "all_none", "all_mixed")


# ── the exact words ─────────────────────────────────────────────

@pytest.mark.parametrize("sid", EXPECTED)
def test_the_screen_has_exactly_these_words_and_buttons(sid):
    screen = EXPECTED_CALLS[sid]()
    assert text_of(screen) == EXPECTED[sid][0]
    assert buttons_of(screen) == EXPECTED[sid][1]


def test_the_stop_loss_caption_is_the_approved_one():
    assert r.bot_result(**SL).text == "<b>−$5.08</b> after fees\nBTC Grid stopped at your stop loss of −$5.00"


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
@pytest.mark.parametrize("sid", EXPECTED)
def test_the_main_screens_keep_their_figures_in_every_language(sid, lang):
    figures = set(re.findall(r"[+−]?\$[\d,.]*\d|0x\w+…\w+|\d\d:\d\d|[\d.]+ (?:BTC|SOL)|🔴|Mainnet|Testnet", EXPECTED[sid][0]))
    with language_context(lang):
        text = _visible(EXPECTED_CALLS[sid]())
    assert not [f for f in figures if f not in text], text
    assert "{" not in text and "**" not in text and "None" not in text


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("network", EVERY)
def test_no_screen_has_a_separator_a_quote_block_a_plain_status_dot_or_the_word_mainnet(network, lang):
    for name, build in EVERY[network].items():
        with language_context(lang):
            screen = build()
        labels = [b.text for row in screen.keyboard.inline_keyboard for b in row]
        for written in (screen.text, *labels):
            assert not [x for x in ("·", "|", "<blockquote", "🟢", "⚪") if x in written], (name, written)
        lines = _visible(screen).split("\n")
        assert screen.text.count("<b>") == 1 and "<b>" in screen.text.split("\n")[0], (name, screen.text)
        if name in BOTH_NETWORKS:
            continue
        assert "Mainnet" not in " ".join((screen.text, *labels)), (name, screen.text)
        if network == "testnet":
            assert lines[1] == "Testnet" and screen.text.count("Testnet") == 1, (name, screen.text)
        else:
            assert "Testnet" not in screen.text, (name, screen.text)


def test_stop_all_names_the_network_of_each_bot():
    text = text_of(EVERY["testnet"]["all_mixed"]())
    assert text.count("Market Maker, Mainnet  ") == 3 and text.count(", Testnet  ") == 3


@pytest.mark.parametrize("ended", ENDINGS)
def test_every_ending_has_its_own_words(ended):
    lines = {e: text_of(r.bot_result(**{**BOT, "ended": e})).split("\n")[1] for e in ENDINGS}
    assert lines[ended].startswith("BTC Grid ") and list(lines.values()).count(lines[ended]) == 1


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
                         yours=123456.12345678, unsure=True),
            r.volume_result(**{**VOL, **long}, ended="stop_loss", stop_loss=1, own_orders=True),
            r.delta_neutral_result(**{**DN, **long}, ended="uneven"),
            r.trade_result(**{**TRADE, **long}, take_profit_cancelled=True, closed_by="liquidated"),
            r.copy_result(**{**COPIED, **long}, closed_by="trader_mostly"),
            r.history_card(**{**OLD, **long, "now": at(9, 0, day=26)}),
            r.run_card(**{**RUN, **long, "strategy": "rgrid", "ended": "order_failed", "now": at(9, 0, day=26)}),
            *(call() for sid, call in EXPECTED_CALLS.items() if sid.startswith("r_")),
        ]
    assert max(len(s.plain.encode("utf-16-le")) // 2 for s in screens) <= 1024


@pytest.mark.parametrize("name", [n for n in EXPECTED if n.startswith("r_") and n not in ("r_no_card", "r_unlinked")])
def test_a_caption_is_the_result_and_at_most_two_more_lines(name):
    # One line for what ended and why. A third only for a figure the card does not print (funding)
    # or for something of the user's that is still open.
    lines = text_of(EVERY["mainnet"][name]() if name != "r_test" else EXPECTED_CALLS[name]()).split("\n")
    assert len(lines) <= 3 and lines[0].startswith("**")


# ── figures that could mislead ──────────────────────────────────

def test_unknown_fees_are_said_and_never_guessed():
    text = text_of(r.trade_result(**{**TRADE, "fees": None}))
    assert text == "**+$10.00** before fees\nETH long closed"
    assert text_of(r.card_on_tap(r.trade_result(**{**TRADE, "fees": None}), trade=5)) == text


def test_an_unknown_result_is_loading_and_never_zero():
    for screen in (r.bot_result(**{**BOT, "before_fees": None}), r.trade_result(**{**TRADE, "before_fees": None}),
                   r.volume_result(**{**VOL, "traded": None, "before_fees": None}),
                   r.card_on_tap(r.bot_result(**{**BOT, "before_fees": None}), run=7)):
        assert "loading" in text_of(screen).split("\n")[0] and "$0.00" not in text_of(screen)
    assert text_of(r.volume_result(**{**VOL, "fees": None})).startswith("**$10,080 traded, cost loading**\nBTC spot")
    assert text_of(r.delta_neutral_result(**{**DN, "funding": None})).endswith("time limit, funding loading")
    assert text_of(r.stop_unconfirmed(**OPEN, ended="stop_loss")).endswith("\n\nResult  loading")
    assert "long is still open, about loading**" in text_of(r.restart_notice(**{**RESTART, "value": None}))
    assert "BTC short, loading to 09:41" in text_of(r.history_card(**{**OLD, "opened_at": None}))


def test_a_result_of_exactly_zero_has_no_sign():
    assert text_of(r.trade_result(**{**TRADE, "before_fees": 0.86})).startswith("**$0.00** after fees")


def test_a_small_coin_keeps_its_decimals():
    text = text_of(r.restart_notice(**{**RESTART, "coin": "kPEPE", "size": 1250000.5}, stop_kept=True, stop_price=0.00001234))
    assert text.startswith("**1,250,000.5 kPEPE long is still open") and "\nStop loss  $0.00001234, still on Nado" in text


def test_a_small_profit_can_be_a_loss_after_fees():
    screen = r.bot_result(**{**BOT, "before_fees": 0.5})
    assert text_of(screen).startswith("**−$0.19** after fees\nBTC Grid")
    assert buttons_of(screen) == ["See the trades", "Set up again|Home"]


def test_the_caption_adds_up_with_the_rounded_figures_on_the_card():
    # The card would print $2.06 and $0.69.
    screen = r.bot_result(**{**BOT, "before_fees": 2.064, "fees": 0.686})
    assert text_of(screen).startswith("**+$1.37** after fees\n")
    assert text_of(r.card_on_tap(screen, run=7)).startswith("**+$1.37** after $0.69 in fees\n")


def test_without_the_card_only_the_first_line_changes():
    for screen in (r.bot_result(**SL, yours=0.01), r.trade_result(**TRADE), r.copy_result(**COPIED),
                   r.delta_neutral_result(**DN), r.history_card(**OLD), r.run_card(**RUN)):
        with_card, bare = text_of(screen).split("\n"), text_of(r.card_on_tap(screen, run=7)).split("\n")
        assert with_card[1:] == bare[1:] and " in fees" in bare[0] and " in fees" not in with_card[0]
    volume = r.volume_result(**VOL)
    assert text_of(r.card_on_tap(volume, run=7)) == text_of(volume)


def test_the_sign_of_the_fees_does_not_matter():
    assert text_of(r.trade_result(**{**TRADE, "fees": -0.86})) == text_of(r.trade_result(**TRADE))


@pytest.mark.parametrize("before, result", [(-4.57, "−$5.08"), (-4.49, "−$5.00"), (-4.0, "−$4.51"), (3, "+$2.49")])
def test_a_stop_loss_ending_shows_the_result_and_the_stop_loss_once_each(before, result):
    text = text_of(r.bot_result(**{**SL, "before_fees": before}))
    assert text == f"**{result}** after fees\nBTC Grid stopped at your stop loss of −$5.00"


def test_no_stop_loss_figure_is_invented_when_it_is_missing():
    assert text_of(r.bot_result(**{**SL, "stop_loss": None})) == "**−$5.08** after fees\nBTC Grid stopped at your stop loss"
    assert text_of(r.bot_result(**{**BOT, "ended": "take_profit"})).endswith("\nBTC Grid stopped at your take profit")
    assert text_of(r.bot_result(**{**SL, "before_fees": -9, "fees": None})) == (
        "**−$9.00** before fees\nBTC Grid stopped at your stop loss of −$5.00")


def test_a_position_that_was_never_held_is_not_called_closed():
    for ended in ENDINGS:
        assert "closed" not in text_of(r.bot_result(**{**BOT, "ended": ended}, stop_loss=5, take_profit=1.2, held=False))


def test_the_users_own_part_stays_open_and_its_orders_are_mentioned():
    text = text_of(r.bot_result(**BOT, yours=0.01))
    assert text.endswith("\n\n🔴 Your own 0.01 BTC position is still open. All BTC orders were cancelled, yours too.")


@pytest.mark.parametrize("held", [True, False])
def test_a_position_nobody_can_place_is_not_called_the_users(held):
    screen = r.bot_result(**BOT, yours=0.01, unsure=True, held=held)
    text = text_of(screen)
    assert text.endswith("\n\n🔴 0.01 BTC is still open, Nadobro could not confirm that the bot opened it\n"
                         "All BTC orders were cancelled, yours too.")
    assert "Your own" not in text and "closed" not in text
    assert screen.keyboard.inline_keyboard[0][0].callback_data == "portfolio:view"


def test_a_short_is_called_a_short():
    assert "ETH short closed" in text_of(r.trade_result(**{**TRADE, "side": "short"}))
    assert text_of(r.restart_notice(**{**RESTART, "side": "short"})).startswith(
        "**0.0012 BTC short is still open, about $120.00**\nBTC Grid stopped by a restart\n")
    with pytest.raises(KeyError):
        r.trade_result(**{**TRADE, "side": "sell"})


@pytest.mark.parametrize("closed_by, line", [
    ("you", "ETH long closed"), ("stop_loss", "ETH long closed at your stop loss"),
    ("take_profit", "ETH long closed at your take profit"), ("liquidated", "ETH long liquidated by Nado")])
def test_a_trade_says_what_closed_it_and_never_claims_a_cancel(closed_by, line):
    for flags in ({}, {"stop_loss_cancelled": True, "take_profit_cancelled": True}):
        text = text_of(r.trade_result(**{**TRADE, **flags}, closed_by=closed_by))
        assert text == f"**+$9.14** after fees\n{line}" and "cancelled" not in text


@pytest.mark.parametrize("closed_by, line", [
    ("trader", "0x4b1d…77e0 closed SOL, so yours closed too."),
    ("trader_mostly", "0x4b1d…77e0 closed almost all of their SOL, so yours closed too."),
    ("trade_stop_loss", "SOL copy of 0x4b1d…77e0 closed at its stop loss"), ("trade_take_profit", "SOL copy of 0x4b1d…77e0 closed at its take profit"),
    ("nado", "SOL copy of 0x4b1d…77e0 closed on Nado")])
def test_a_copy_says_what_closed_it_and_nothing_about_what_comes_next(closed_by, line):
    for copying in (True, False):
        assert text_of(r.copy_result(**COPIED, closed_by=closed_by, copying=copying)) == f"**+$6.10** after fees\n{line}"


def test_volume_that_ended_with_a_gain_is_not_shown_as_a_cost():
    assert text_of(r.volume_result(**{**VOL, "before_fees": 2.5})).startswith(
        "**$10,080 traded, +$0.48 after fees**\nBTC spot")


def test_testnet_is_one_line_under_the_first_and_mainnet_adds_nothing():
    def both(build, args):
        return text_of(build(**{**args, "network": "testnet"})), text_of(build(**{**args, "network": "mainnet"}))

    for build, args in ((r.bot_result, SL), (r.volume_result, VOL), (r.delta_neutral_result, DN),
                        (r.trade_result, TRADE), (r.copy_result, COPIED), (r.history_card, OLD), (r.run_card, RUN),
                        (r.stop_unconfirmed, OPEN), (r.restart_notice, RESTART)):
        test, main = both(build, args)
        assert test.replace("\nTestnet", "", 1) == main and test.split("\n")[1] == "Testnet"
    assert text_of(r.card_on_tap(r.bot_result(**{**BOT, "network": "testnet"}), run=7)).split("\n")[1] == "Testnet"


def test_an_older_trade_shows_its_date():
    text = r.history_card(**{**OLD, "now": at(9, 0, day=26)}).text
    assert text.count('format="dt"') == 2 and "2026-12-24 08:53 UTC" in text
    overnight = r.history_card(**{**OLD, "opened_at": at(8, 0, day=22)}).text
    assert overnight.count('format="dt"') == 2
    assert r.history_card(**OLD).text.count('format="t"') == 2
    assert r.run_card(**{**RUN, "now": at(9, 0, day=26)}).text.count('format="dt"') == 2


def test_a_run_from_history_says_when_it_ran_and_how_it_ended():
    assert text_of(r.run_card(**RUN)) == "**−$5.08** after fees\nBTC Grid stopped at your stop loss, 08:53 to 09:41"
    running = text_of(r.run_card(**{**RUN, "stopped_at": None, "ended": None, "fees": None}))
    assert running == "**−$3.88** before fees\nBTC Grid, started 08:53"
    unworded = text_of(r.run_card(**{**RUN, "ended": None}))
    assert unworded == "**−$5.08** after fees\nBTC Grid, 08:53 to 09:41"
    assert buttons_of(r.run_card(**RUN)) == ["Trades", "Close this card"]


def test_a_run_of_a_kind_that_no_longer_exists_has_a_name():
    assert [r.run_title(s, "BTC") for s in ("vol", "dn", "copy", "old_kind")] == [
        "BTC spot", "BTC Delta Neutral", "BTC Copy trading", "BTC Old Kind"]
    assert "\nBTC Old Kind stopped by you, " in text_of(r.run_card(**{**RUN, "strategy": "old_kind", "ended": "user"}))


def test_history_has_no_button_past_its_ends():
    assert buttons_of(r.history_card(**{**OLD, "newer": None})) == ["Older", "Close this card"]
    assert buttons_of(r.history_card(**{**OLD, "newer": None, "older": None})) == ["Close this card"]


def test_nothing_traded_shows_no_figure():
    text = text_of(r.nothing_traded(strategy="mid", coin="BTC", network="testnet", ended="time_limit"))
    assert text == "**Nothing was traded**\nTestnet\nBTC Mid reached its time limit"


# ── endings that need the user ──────────────────────────────────

def test_a_stop_loss_that_is_not_confirmed_never_says_closed():
    screen = r.stop_unconfirmed(**{**OPEN, "cancelled": None}, ended="stop_loss", result=-5.08)
    assert text_of(screen) == """**0.0012 BTC may still be open**
BTC Grid stopped at your stop loss
🔴 BTC orders may still be open

Result  about −$5.08 after fees"""
    assert buttons_of(screen) == ["Check again {blue}", "Close position {red}|Open Nado", "Home"]


@pytest.mark.parametrize("ended", [*ENDINGS, "a reason without words"])
@pytest.mark.parametrize("closed", [None, False])
def test_a_close_that_is_not_confirmed_is_never_called_closed(ended, closed):
    for strategy in ("grid", "vol", "dn"):
        text = text_of(r.stop_unconfirmed(**{**OPEN, "strategy": strategy, "closed": closed}, ended=ended, result=-5.08))
        assert "closed" not in text and "sold" not in text
        # What is open is the news. That the bot stopped comes after it, in plain words.
        first, second = text.split("\n")[:2]
        assert first == ("**0.0012 BTC may still be open**" if closed is None else "**0.0012 BTC is still open**")
        assert second.startswith("BTC ") and "**" not in second and "🔴" not in second


def test_a_stop_for_a_reason_without_words_still_says_the_bot_stopped():
    assert text_of(r.stop_unconfirmed(**OPEN, ended="a reason without words")) == (
        "**0.0012 BTC may still be open**\nBTC Grid has stopped")


def test_the_estimate_is_shown_only_when_the_bot_stopped_by_itself():
    assert "Result" not in text_of(r.stop_unconfirmed(**OPEN, result=-5.08))
    assert "−$5.08" in text_of(r.stop_unconfirmed(**OPEN, ended="target", result=-5.08))


def test_a_position_known_to_be_open_is_not_called_unconfirmed():
    screen = r.stop_unconfirmed(**{**OPEN, "closed": False})
    assert text_of(screen) == "**0.0012 BTC is still open**\nBTC Grid stopped by you"
    assert buttons_of(screen) == ["Close position {red}|Open Nado", "Home"]
    no_size = r.stop_unconfirmed(**{**OPEN, "closed": False, "size": None, "cancelled": False})
    assert text_of(no_size) == "**Your BTC position is still open**\nBTC Grid stopped by you\n🔴 BTC orders are still open"


def test_leftover_orders_get_a_cancel_and_no_close():
    screen = r.stop_unconfirmed(**{**OPEN, "closed": True, "cancelled": None})
    assert text_of(screen) == "**BTC orders may still be open**\nBTC Grid stopped by you"
    assert buttons_of(screen) == ["Check again {blue}", "Cancel its orders {red}|Open Nado", "Home"]


def test_a_confirmed_stop_has_no_warning_screen():
    with pytest.raises(ValueError):
        r.stop_unconfirmed(**{**OPEN, "closed": True})


def test_volume_is_never_offered_a_position_close():
    for screen in (r.stop_unconfirmed(**{**OPEN, "strategy": "vol"}), r.restart_notice(**{**RESTART, "strategy": "vol"}),
                   r.restart_notice(**{**RESTART, "strategy": "vol", "position": "unknown"})):
        assert not [b for b in buttons_of(screen) if "Close" in b or "stop loss" in b]


def test_a_restart_notice_says_what_is_open_and_whether_a_stop_loss_protects_it():
    head = "**0.0012 BTC long is still open, about $120.00**\nBTC Grid stopped by a restart\n"
    assert text_of(r.restart_notice(**RESTART)) == head + "🔴 No stop loss"
    assert text_of(r.restart_notice(**RESTART, stop_kept=None)) == head + "🔴 Stop loss  not confirmed"
    assert text_of(r.restart_notice(**RESTART, stop_kept=True)) == head + "Stop loss  still on Nado"
    assert text_of(r.restart_notice(**RESTART, stop_kept=True, stop_price=95833)) == (
        head + "Stop loss  $95,833.00, still on Nado")
    assert text_of(r.restart_notice(**{**RESTART, "strategy": "vol"})) == (
        "**You still hold 0.0012 BTC, worth $120.00**\nBTC spot stopped by a restart")


def test_no_restart_notice_explains_what_a_restart_does():
    for name, build in EVERY["mainnet"].items():
        if name.startswith(("restart_", "n_restart", "bot_restart")):
            assert "never" not in text_of(build()) and "Nadobro restarted" not in text_of(build())


def test_a_kept_stop_order_is_not_called_none():
    screen = r.restart_notice(**RESTART, stop_kept=True)
    assert "\nStop loss  still on Nado" in text_of(screen) and "No stop loss" not in text_of(screen)
    assert buttons_of(screen) == ["Close position {red}", "View position|Home"]


def test_restart_orders_that_are_not_confirmed_can_be_checked():
    screen = r.restart_notice(**{**RESTART, "cancelled": False})
    assert text_of(screen) == ("**0.0012 BTC long is still open, about $120.00**\nBTC Grid stopped by a restart\n"
                               "🔴 BTC orders may still be open\n🔴 No stop loss")
    assert buttons_of(screen) == ["Set a stop loss {blue}|Close position {red}", "Check again", "View position|Home"]
    assert "orders" not in text_of(r.restart_notice(**RESTART))


def test_a_restart_nado_did_not_answer_claims_nothing():
    screen = r.restart_notice(**{**RESTART, "position": "unknown", "cancelled": False})
    text = text_of(screen)
    assert text == ("**Your BTC position may still be open**\nBTC Grid stopped by a restart\n"
                    "🔴 BTC orders may still be open")
    assert "Set up again" not in " ".join(buttons_of(screen))
    kept = text_of(r.restart_notice(**{**RESTART, "position": "unknown"}, stop_kept=True))
    assert kept.endswith("\nStop loss  still on Nado") and "No stop loss" not in kept


def test_set_up_again_after_a_restart_only_when_nothing_is_open():
    flat = r.restart_notice(**{**RESTART, "position": "flat"})
    assert text_of(flat) == "**BTC Grid stopped by a restart**\nNo BTC position is open"
    assert buttons_of(flat) == ["Set up again {blue}|Home"]
    orders = r.restart_notice(**{**RESTART, "position": "flat", "cancelled": False})
    assert text_of(orders) == "**BTC orders may still be open**\nBTC Grid stopped by a restart"
    assert buttons_of(orders) == ["Check again {blue}", "Cancel its orders {red}|Open Nado", "Home"]
    with pytest.raises(ValueError):
        r.restart_notice(**{**RESTART, "position": ""})


def test_delta_neutral_after_a_restart():
    args = {**RESTART, "strategy": "dn", "coin": "SOL", "value": 500}
    both, lone = r.restart_notice(**args), r.restart_notice(**args, sides="short")
    assert text_of(both) == ("**SOL bought and SOL short are still open, about $500.00 each**\n"
                             "SOL Delta Neutral stopped by a restart\n🔴 No stop loss")
    assert buttons_of(both) == ["Close both sides {red}", "Portfolio|Home"]
    assert text_of(lone) == ("**SOL short is still open, about $500.00**\nSOL Delta Neutral stopped by a restart\n"
                             "The other side is closed.\n🔴 No stop loss")
    assert buttons_of(lone)[0] == "Close position {red}"


def test_the_wallet_that_is_no_longer_linked_is_named_with_what_to_check():
    screen = r.wallet_unlinked(strategy="copy", network="testnet", wallet=WALLET)
    assert text_of(screen) == ("**Copy trading stopped, its wallet is no longer linked**\nTestnet\n"
                               "🔴 Nothing was closed or cancelled\nOpen Nado with 0x7a3f…91c2 and check what is open")
    assert next(b.url for b in _buttons(screen) if b.url) == "https://testnet.nado.xyz"


def test_the_close_review_says_what_the_tap_does():
    one = r.close_both(coin="SOL", network="testnet", run=9, bought=0, bought_value=0, short=2.4, short_value=480)
    assert text_of(one) == ("**Close the open side of your SOL Delta Neutral?**\nTestnet\n\n"
                            "Closes the short of  2.4 SOL, about $480.00\n\nIt closes at the market price.")
    assert buttons_of(one) == ["Close now {red}", "Check again", "Home"]
    assert _buttons(one)[0].callback_data == "x:res:bothok:t:9:0:2.4"
    assert text_of(r.closing_both(coin="SOL", network="mainnet", both=False)) == (
        "**Closing the open side of your SOL Delta Neutral**")


# ── /stop_all ───────────────────────────────────────────────────

def test_one_unconfirmed_bot_makes_stop_all_unconfirmed():
    screen = r.stop_all_result(bots=[r.StoppedBot("grid", "mainnet", "BTC", closed=None), CP], network="mainnet")
    assert text_of(screen) == ("**Not everything is confirmed stopped**\n"
                               "🔴 Market Maker, Mainnet  not confirmed, BTC may still be open\n"
                               "Copy trading, Testnet  stopped, its copies are closed")
    assert buttons_of(screen) == ["Check again {blue}", "Close position {red}|Open Nado", "Portfolio|Home"]


def test_stop_all_has_one_line_for_each_bot_with_what_happened():
    assert text_of(EVERY["mainnet"]["all_mixed"]()) == """**Not everything is confirmed stopped**
🔴 Market Maker, Mainnet  not confirmed, BTC may still be open
🔴 Market Maker, Mainnet  stopped, BTC still open
🔴 Market Maker, Mainnet  not confirmed, orders may still be open
🔴 Copy trading, Testnet  not confirmed, a position may still be open
🔴 Copy trading, Testnet  stopped, a position is still open
Volume, Testnet  stopped, no position open
🔴 Typed plans  not confirmed"""


def test_stop_all_says_nothing_about_plans_it_did_not_touch():
    screen = r.stop_all_result(bots=[], network="mainnet")
    assert text_of(screen) == "**No bot was running**"
    assert text_of(r.stop_all_result(bots=[], network="mainnet", plans="cancelled", own_positions=None)) == (
        "**No bot was running**\nTyped plans  cancelled\nPositions you opened yourself stay open.")
    assert "All bots stopped" not in text_of(r.stop_all_result(bots=[MM], network="mainnet", plans="unconfirmed"))


# ── buttons ─────────────────────────────────────────────────────

def _buttons(screen):
    return [b for row in screen.keyboard.inline_keyboard for b in row]


def test_no_result_highlights_trading_again():
    for build in (*(c for s, c in EXPECTED_CALLS.items() if s.startswith("r_") and s != "r_unlinked"),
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
    cards = [_buttons(r.card_on_tap(r.bot_result(**BOT), **of))[0].callback_data
             for of in ({"run": 7}, {"trade": 5}, {"copied": 3})]
    assert cards == ["portfolio:share_pnl:7", "portfolio:share_pnl:vp:5", "portfolio:share_pnl:copy:3"]


def test_a_name_from_outside_cannot_add_formatting():
    text = r.trade_result(**{**TRADE, "coin": "<b>X</b>**"}).text
    assert "&lt;b&gt;X&lt;/b&gt;**" in text and text.count("<b>") == 1


@pytest.mark.parametrize("ended, limit, line", [
    ("stop_loss", {"stop_loss": 5}, "BTC Grid stopped at your stop loss of −$5.00"),
    ("take_profit", {"take_profit": 1.2}, "BTC Grid stopped at your take profit of +$1.20"),
])
def test_a_bot_that_held_nothing_is_not_said_to_have_closed_a_position(ended, limit, line):
    text = text_of(r.bot_result(**{**BOT, "ended": ended}, **limit, held=False))
    assert text == f"**+$1.37** after fees\n{line}"


def test_a_short_that_comes_with_a_minus_is_worth_a_plain_amount():
    text = text_of(r.restart_notice(**{**RESTART, "side": "short", "size": -0.0012, "value": -120}))
    assert "**0.0012 BTC short is still open, about $120.00**" in text


def test_volume_orders_that_are_still_open_can_be_cancelled():
    screen = r.stop_unconfirmed(**{**OPEN, "strategy": "vol", "closed": False, "cancelled": False})
    assert "Cancel its orders {red}|Open Nado" in buttons_of(screen)
    # A position goes through the close review, which cancels its orders too.
    assert "Close position {red}|Open Nado" in buttons_of(r.stop_unconfirmed(**{**OPEN, "closed": False, "cancelled": False}))


def test_a_run_of_no_known_kind_is_not_called_delta_neutral():
    with pytest.raises(KeyError):
        r.nothing_traded(strategy="copy", coin="BTC", network="mainnet", ended="user")
