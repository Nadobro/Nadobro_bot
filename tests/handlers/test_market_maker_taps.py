"""The Market Maker screens through the real button and text routers: what a tap saves,
what the review shows, and that only a true review starts a bot, once."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.handlers import test_preview_network_binding as preview_rig
from tests.handlers.test_preview_network_binding import (  # noqa: F401 - h is a fixture
    MAINNET, TESTNET, UID, _swap, h, messages,
)
from src.nadobro.core import async_utils
from src.nadobro.handlers.taps import market_maker as taps
from src.nadobro.i18n import language_context
from src.nadobro.screens import kit
from src.nadobro.screens import market_maker as mm
from src.nadobro.screens.kit import Screen
from src.nadobro.strategy import bot_runtime
from src.nadobro.strategy.market_maker import engine_settings
from src.nadobro.users import settings_service, user_service

MODES = ("grid", "mid", "rgrid", "dgrid")
CHAT = messages._handle_managed_agent_message       # the harness puts a stand-in there


class Nado:
    """One account on Nado. ``down``: nothing can be read."""

    def __init__(self):
        self.free, self.position, self.orders, self.price, self.down, self.reads = 1000.0, 0.0, [], 60_000.0, False, 0

    def _answer(self, value):
        if self.down:
            raise RuntimeError("throttled")
        return value

    def get_balance(self, *_a, **_k):
        self.reads += 1
        return self._answer({"exists": True, "balances": {0: self.free}})

    def get_all_positions(self, *_a, **_k):
        return self._answer([{"product_id": 2, "signed_amount": self.position}] if self.position else [])

    def get_open_orders(self, *_a, **_k):
        return self._answer(list(self.orders))

    def get_market_price(self, *_a, **_k):
        return self._answer({"mid": self.price, "bid": self.price, "ask": self.price})


class App:
    def __init__(self, h, monkeypatch):  # noqa: F811
        self.h, self.mp, self.nado, self.kv, self.desk = h, monkeypatch, Nado(), {}, []
        self.starts, self.answer, self.before_answer, self.hold = [], (True, "started"), None, None
        h.network, h.waits_for_the_rest = MAINNET, False
        p = monkeypatch.setattr
        p(settings_service, "get_bot_state_raw", self._read)
        p(settings_service, "set_bot_state", self._write)
        p(settings_service, "get_last_strategy_session", lambda *_a: None)
        p(bot_runtime, "get_bot_state_raw", self._read)
        _swap(monkeypatch, user_service, "get_user_readonly_client", lambda *_a, **_k: self.nado)
        p(bot_runtime, "_open_orders_before_start", lambda client, *_a: client.get_open_orders())
        p("src.nadobro.trading.desk_store.list_active_plans", lambda *_a: list(self.desk))
        _swap(monkeypatch, bot_runtime, "start_user_bot", self._start)

        async def _edit_text(message, text, **kwargs):
            message._screen.show(text, kwargs.get("reply_markup"))
            return message

        p(preview_rig._Message, "edit_text", _edit_text, raising=False)

        async def _bot_card(tap):
            await tap.show(Screen(kit.Html("THE BOT CARD"), kit.keyboard()))

        p("src.nadobro.handlers.taps.daily.bot", _bot_card)
        monkeypatch.setenv("NADO_REVGRID_TRIGGER_ENABLED", "1")
        p(taps, "get_nado_builder_routing_config", lambda network: (1, 10) if network == MAINNET else (0, 0))
        p(taps, "get_product_maker_fee_rate", lambda *_a, **_k: 0.0001)
        p(taps, "get_product_taker_fee_rate", lambda *_a, **_k: 0.0003)
        for remembered in (bot_runtime._last_start_facts, taps._prices, taps._looking):
            remembered.clear()
        self.broken = False

    def _read(self, key):
        if self.broken:
            raise RuntimeError("database down")
        return self.kv.get(key)

    def _write(self, key, value):
        self.kv[key] = value if isinstance(value, str) else json.dumps(value)

    def _start(self, uid, mode, coin, **kwargs):
        self.starts.append((mode, coin, kwargs))
        if self.before_answer:
            self.before_answer()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    # -- the user ----------------------------------------------------------
    async def _settle(self):
        while async_utils._background_tasks:
            await asyncio.gather(*list(async_utils._background_tasks), return_exceptions=True)

    def tap(self, *buttons, settle=True):
        async def go():
            for data in buttons:
                await self.h.tap(data)
                if settle:
                    await self._settle()
            await self._settle()
        asyncio.run(go())
        return self.text

    def say(self, text):
        async def go():
            await self.h.say(text)
            await self._settle()
        asyncio.run(go())
        return self.text

    # -- what is shown and saved -------------------------------------------
    @property
    def text(self):
        return self.h.screen.events[-1][0] if self.h.screen.events else ""

    @property
    def buttons(self):
        return {b.text: b.callback_data or b.url for row in self.h.screen.events[-1][1].inline_keyboard for b in row}

    @property
    def record(self):
        return settings_service.get_market_maker(UID)[1]

    def save(self, **changes):
        settings_service.get_market_maker(UID)
        settings_service.update_market_maker(UID, moved=False, **changes)

    def run(self, **state):
        self._write(f"strategy_bot:{UID}:{self.h.network}", {"running": True, **state})

    def review(self):
        self.tap("x:mm:review")
        return next((v for v in self.buttons.values() if v and v.startswith("x:mm:go:")), None)


@pytest.fixture
def app(h, monkeypatch):  # noqa: F811
    a = App(h, monkeypatch)
    a.save(margin=100, leverage=5, stop_pct=5)
    return a


# ── the card ────────────────────────────────────────────────────

def test_the_card_shows_the_saved_numbers_then_the_account(app):
    app.tap("x:mm")
    first, last = app.h.screen.texts()[0], app.text
    assert "$500 in orders, stop loss −$5.00" in first and "Free to use  <b>loading</b>" in first
    assert "Free to use  <b>$1,000.00</b>" in last and "BTC $60,000 · updated" in last
    assert "Needs  <b>$132</b> free: $100 margin, $32 kept aside" in last
    app.tap("x:mm")
    assert app.nado.reads == 1, "a second look within seconds reads nothing"


def test_the_card_never_waits_for_nado_and_never_turns_a_failed_read_into_zero(app):
    app.nado.down = True
    app.tap("x:mm")
    assert "Free to use  <b>loading</b>" in app.text and "$0" not in app.text and not app.starts


def test_figures_that_arrive_late_do_not_cover_another_screen(app):
    app.tap("x:mm", "x:mm:mode", settle=False)
    assert "What is BTC doing?" in app.text


def test_a_record_that_cannot_be_read_is_said_and_nothing_is_saved(app):
    before = dict(app.kv)
    app.broken = True
    for data in ("x:mm", "x:mm:margin:250", "x:mm:review", "x:mm:use:stop:5", "strategy:preview:grid"):
        app.tap(data)
        assert "Your setup could not be read" in app.text, data
    assert app.kv == before


def test_the_moved_numbers_are_announced_once(h, monkeypatch):  # noqa: F811
    app = App(h, monkeypatch)
    app._write(f"{settings_service.SETTINGS_PREFIX}{UID}:{MAINNET}", {"strategies": {"grid": {"cycle_notional_usd": 250.0}}})
    app.tap("x:mm")
    assert "We kept your last ones" in app.text and "Margin: $250" in app.buttons, "also after the account was read"
    app.tap("x:mm")
    assert "We kept your last ones" not in app.text and app.record.moved is False


# ── the pages ───────────────────────────────────────────────────

@pytest.mark.parametrize("data, saved, title", [
    ("x:mm:market:0", {}, "Which coin should the bot trade?"),
    ("x:mm:coin:ETH", {"coin": "ETH"}, "The figures|in orders, stop loss"),
    ("x:mm:mode", {}, "What is BTC doing?"),
    ("x:mm:mode:mid", {"mode": "mid"}, "What is BTC doing?"),
    ("x:mm:margin", {}, "may the bot use?"),
    ("x:mm:margin:250", {"margin": 250}, "may the bot use?"),
    ("x:mm:leverage", {}, "How much leverage on BTC?"),
    ("x:mm:leverage:10", {"leverage": 10}, "How much leverage on BTC?"),
    ("x:mm:stop", {}, "At what loss should the bot stop?"),
    ("x:mm:stop:2", {"stop_pct": 2}, "At what loss should the bot stop?"),
    ("x:mm:stop:0", {"stop_pct": 0}, "At what loss should the bot stop?"),
    ("x:mm:adv", {}, "You can skip this page"),
    ("x:mm:orders", {}, "How many orders should the bot place?"),
    ("x:mm:orders:4", {"orders": 4}, "How many orders should the bot place?"),
    ("x:mm:orders:0", {"orders": 0}, "How many orders should the bot place?"),
    ("x:mm:gap", {}, "How far apart should the orders be?"),
    ("x:mm:gap:0.5", {"gap_pct": 0.5}, "How far apart should the orders be?"),
    ("x:mm:profit", {}, "At what profit should the bot stop?"),
    ("x:mm:profit:20", {"profit_pct": 20}, "At what profit should the bot stop?"),
    ("x:mm:time", {}, "How long may the bot run?"),
    ("x:mm:time:240", {"minutes": 240}, "How long may the bot run?"),
    ("x:mm:use:margin:50", {"margin": 50}, "Start a Grid on BTC?"),
    ("x:mm:use:mode:dgrid", {"mode": "dgrid"}, "Start a Dynamic Grid on BTC?"),
])
def test_every_button_saves_its_one_value_and_shows_its_page(app, data, saved, title):
    before = app.record.__dict__
    app.tap(data)
    assert any(t in app.text for t in title.split("|")), app.text
    assert app.record.__dict__ == {**before, **saved} and not app.starts


@pytest.mark.parametrize("data", [
    "x:mm:coin:NOPE", "x:mm:coin", "x:mm:mode:turbo", "x:mm:margin:5", "x:mm:margin:abc", "x:mm:margin:nan",
    "x:mm:margin:999999", "x:mm:leverage:900", "x:mm:leverage:0", "x:mm:stop:101", "x:mm:orders:6", "x:mm:orders:2.5",
    "x:mm:orders:-1", "x:mm:gap:0.001", "x:mm:gap:9",
    "x:mm:profit:-5", "x:mm:time:999999", "x:mm:time:inf", "x:mm:use:margin", "x:mm:use:nothing:5", "x:mm:nothing:5",
    "x:mm:market:x", "x:mm:go", "x:mm:go:m:x:y", "x:mm:go:m:code:99999999999999999999",
])
def test_a_value_that_no_page_offers_changes_nothing(app, data):
    app.tap("x:mm")
    before = app.record
    app.tap(data)
    assert app.record == before and not app.starts and app.buttons


@pytest.mark.parametrize("page, text, saved", [
    ("margin", "$250", {"margin": 250}), ("margin", "$1,234.50", {"margin": 1234.5}),
    ("margin", "120,5", {"margin": 120.5}), ("margin", "200 usdt", {"margin": 200}),
    ("leverage", "10x", {"leverage": 10}), ("leverage", "3", {"leverage": 3}),
    ("stop", "50%", {"stop_pct": 50}), ("stop", "0,5", {"stop_pct": 0.5}), ("stop", "-5%", {"stop_pct": 5}),
    ("orders", "3", {"orders": 3}), ("orders", "5 orders", {"orders": 5}),
    ("gap", "0.4%", {"gap_pct": 0.4}), ("profit", "50", {"profit_pct": 50}),
    ("time", "1.5", {"minutes": 90}), ("time", "12h", {"minutes": 720}), ("time", "45 min", {"minutes": 45}),
    ("market:0", "eth", {"coin": "ETH"}), ("market:0", "SOL-PERP", {"coin": "SOL"}),
])
def test_a_typed_answer_counts_as_a_tap(app, page, text, saved):
    app.nado.free = 5000.0
    app.tap("x:mm", f"x:mm:{page}")
    before = app.record.__dict__
    app.say(text)
    assert app.record.__dict__ == {**before, **saved}
    assert not app.h.venue.calls and not app.starts


@pytest.mark.parametrize("page, text", [
    ("margin", "5"), ("margin", "50000"), ("margin", "0"), ("leverage", "500x"), ("leverage", "2.5"), ("stop", "0"),
    ("stop", "101%"), ("orders", "6"), ("orders", "2.5"), ("orders", "0"), ("gap", "7%"), ("profit", "0.01"), ("time", "1000"),
])
def test_a_typed_number_outside_the_range_is_named_and_not_saved(app, page, text):
    app.tap("x:mm", f"x:mm:{page}")
    before = app.record
    app.say(text)
    assert f"<b>{text}</b> is outside the range, so nothing was changed." in app.text
    assert app.record == before
    app.say({"margin": "200", "leverage": "7", "stop": "7", "orders": "3", "gap": "1", "profit": "7", "time": "7"}[page])
    assert app.record != before, "the page stays open for the next answer"


def test_a_margin_is_saved_as_it_is_shown(app):
    app.tap("x:mm:margin")
    app.say("100.129")
    assert app.record.margin == 100.12 and "$100.12" in app.text


def test_other_text_is_not_taken_by_an_open_page(app):
    app.tap("x:mm", "x:mm:margin")
    before = app.record
    for text in ("what is my margin?", "hello", "10x"):
        app.h.screen.events.clear()
        asyncio.run(app.h.say(text))
        assert not any("may the bot use" in t for t in app.h.screen.texts())
    assert app.record == before


def test_a_typed_answer_does_not_reach_the_other_network(app):
    app.tap("x:mm", "x:mm:margin")
    app.h.flip_elsewhere(TESTNET)
    before = app.record
    asyncio.run(app.h.say("250"))
    assert app.record == before and (app.h.flip_elsewhere(MAINNET), app.record.margin)[1] == 100


def test_the_stop_loss_page_names_the_dollars_of_any_percent(app):
    app.tap("x:mm:margin:200", "x:mm:stop:50")
    assert "At 50% of your $200 margin  <b>−$100.00</b> after fees" in app.text and "to 100%" in app.text
    assert "safety limit" not in app.text
    app.tap("x:mm:stop:0")
    assert "The safety limit stops the bot at about −$20.00" in app.text


@pytest.mark.parametrize("mode", MODES)
def test_the_number_of_orders_changes_only_their_size(app, mode):
    app.nado.free = 100_000.0
    app.save(mode=mode, margin=1000, leverage=5, stop_pct=50)
    top = 12 if mode == "rgrid" else 20
    before = taps._load(UID)
    text = app.tap("x:mm:orders")
    assert f"from 1 to {top}." in text and str(top) in app.buttons
    app.tap(f"x:mm:orders:{top}")
    now = taps._load(UID)
    assert (now.plan.count, now.plan.order_size) == (top, pytest.approx(5000 / top))
    assert f"<b>{top}</b> of {taps.kit.dollars(5000 / top)}" in app.text
    assert (now.plan.orders, now.plan.leverage, now.plan.gap_pct, now.needs) == (
        pytest.approx(before.plan.orders), before.plan.leverage, before.plan.gap_pct, before.needs)
    assert replace(now.record, orders=0) == before.record
    app.say("21")
    assert "is outside the range" in app.text and app.record.orders == top


def test_reverse_grid_shows_that_it_runs_twelve_of_twenty(app):
    app.nado.free = 100_000.0
    app.save(margin=1000, stop_pct=10, orders=20, mode="rgrid")
    for data in ("x:mm:orders", "x:mm:adv", "x:mm:review"):
        app.tap(data)
        assert "each way, the most here. You set 20" in app.text, data


def test_a_number_of_orders_that_makes_each_too_small_is_said_and_leads_to_a_start(app):
    app.save(mode="rgrid", margin=100, orders=20)       # twelve of $41.67, and Nado takes none below $100
    for data in ("x:mm:orders", "x:mm:adv"):
        app.tap(data)
        assert "each way, too small. Nado takes $100 or more" in app.text and "the most here" not in app.text
    assert app.review() is None and "is too little for BTC" in app.text
    app.tap(app.buttons["Orders: 20"])
    app.tap(app.buttons["4"])
    assert app.review() and app.record.orders == 4


@pytest.mark.parametrize("mode", MODES)
def test_a_margin_for_no_order_and_for_one(app, mode):
    app.save(mode=mode, margin=19)
    app.tap("x:mm:orders:1")
    assert "Your margin is too small for one order." in app.text and app.record.orders == 0
    app.save(margin=25)
    assert "enough for one order only" in app.tap("x:mm:orders")
    app.tap(app.buttons["1"])
    assert app.record.orders == 1 and app.review()


@pytest.mark.parametrize("page", ["stop", "profit"])
def test_a_running_market_maker_follows_the_change_and_the_page_says_so(app, page):
    note = "applies to your running Market Maker at once"
    assert note not in app.tap(f"x:mm:{page}")
    app.run(strategy="mid", product="ETH")
    assert note in app.tap(f"x:mm:{page}") and note in app.tap(f"x:mm:{page}:20")
    assert note not in app.tap("x:mm:time")
    app.run(strategy="vol", product="KBTC")
    assert note not in app.tap(f"x:mm:{page}")


def test_the_leverage_of_the_market_is_shown_when_the_saved_one_is_higher(app):
    app.save(leverage=100)
    app.tap("x:mm")
    most = taps._load(UID).market.max_leverage
    assert most < 100 and f"Leverage: {most:g}x" in app.buttons


# ── the review ──────────────────────────────────────────────────

def test_the_review_reads_the_account_and_has_a_green_button_only_after_that(app):
    assert app.review()
    first, last = app.h.screen.events[-2], app.h.screen.events[-1]
    assert "Refresh" in str([b.text for row in first[1].inline_keyboard for b in row])
    assert "Start a Grid on BTC?" in last[0] and "Start with real money" in app.buttons
    assert "<b>0.02% to 0.04%</b> of each trade, Nadobro's 0.01% included" in last[0] and "loading" not in last[0]


@pytest.mark.parametrize("name", ["get_product_maker_fee_rate", "get_product_taker_fee_rate"])
def test_unknown_fees_are_loading_and_nothing_can_be_started(app, name):
    app.mp.setattr(taps, name, lambda *_a, **_k: None)
    assert app.review() is None and "Fees  <b>loading</b>" in app.text and "Refresh" in app.buttons


@pytest.mark.parametrize("make, says, button", [
    (lambda a: setattr(a.nado, "down", True), "Your account could not be read", "Check again"),
    (lambda a: setattr(a.nado, "position", -0.5), "You already have a BTC position", "Pick another market"),
    (lambda a: a.nado.orders.append({"digest": "0x1"}), "You have open BTC orders", "Pick another market"),
    (lambda a: setattr(a.nado, "free", 60.0), "Not enough free for this setup", "Use $45 margin"),
    (lambda a: setattr(a.nado, "free", 6.0), "The smallest setup on BTC does not fit either", "Add funds on Nado"),
    (lambda a: a.desk.append({"plan": SimpleNamespace(market="perp", product="BTC")}), "A desk plan is active", "Home"),
    (lambda a: a.save(margin=2), "$2 is too little for BTC", "Leverage: 5x"),
    (lambda a: a.save(stop_pct=0.1, leverage=20), "Fees alone would reach this stop loss", "Back"),
    (lambda a: a.save(leverage=40, stop_pct=100), "is too much for this stop loss", "Back"),
    (lambda a: a.run(strategy="grid", product="BTC"), "Market Maker is already running on BTC", "Open bot"),
    (lambda a: a.run(strategy="vol", product="KBTC"), "Volume is already running on KBTC", "Open bot"),
    (lambda a: a.mp.setattr(bot_runtime, "is_stop_in_progress", lambda *_a: True), "is still stopping", "Check again"),
    (lambda a: a.mp.setattr("src.nadobro.trading.trading_readiness.is_trading_paused", lambda: True),
     "Nadobro has paused new trades", "Home"),
    (lambda a: a.mp.setattr("src.nadobro.trading.trading_readiness.is_new_onboarding_complete", lambda _u: False),
     "Complete onboarding", "Home"),
    (lambda a: a.mp.setattr(taps, "ensure_active_wallet_ready", lambda *_a, **_k: (False, "Wallet not linked.")),
     "Wallet not linked.", "Home"),
])
def test_every_refusal_says_why_and_offers_no_start(app, make, says, button):
    make(app)
    assert app.review() is None
    assert says in app.text and button in app.buttons, app.text
    assert not app.starts


def test_reverse_grid_is_refused_where_nado_takes_no_trigger_orders(app):
    app.mp.setattr("src.nadobro.strategy.venue_triggers.triggers_refused_on", lambda *_a: True)
    app.save(mode="rgrid")
    assert app.review() is None and "Reverse Grid cannot run on BTC" in app.text
    app.tap(app.buttons["Use Grid"])
    assert "Start a Grid on BTC?" in app.text and app.record.mode == "grid"


def test_a_coin_that_nado_does_not_list_leads_to_the_list(app):
    app.save(coin="GONE")
    assert app.review() is None and "Nado does not list GONE on Mainnet" in app.text
    app.say("eth")
    assert app.record.coin == "ETH"


def test_the_offered_margin_really_fits(app):
    app.nado.free = 60.0
    app.review()
    app.tap(app.buttons["Use $45 margin"])
    assert "Start a Grid on BTC?" in app.text and app.record.margin == 45


@pytest.mark.parametrize("mode", MODES)
def test_the_review_of_every_mode_shows_the_plan_of_the_engine(app, mode):
    app.save(mode=mode)
    assert app.review()
    orders = taps._load(UID).plan.orders
    assert taps.kit.dollars(orders) in app.text and mm.MODES[mode] in app.text


def test_dynamic_grid_says_what_its_trend_phase_really_runs(app):
    app.save(mode="dgrid", gap_pct=0.1)
    for data in ("x:mm:gap", "x:mm:adv", "x:mm:review"):
        app.tap(data)
        assert "<b>0.1%</b>, set by you. 0.15% while the price runs one way" in app.text
    app.tap("x:mm:gap:0.2")
    assert "<b>0.2%</b>, set by you" in app.text and "one way" not in app.text


def test_dynamic_grid_says_when_the_margin_is_too_small_for_its_trend_phase(app):
    app.save(mode="dgrid", margin=50)       # four orders of $62.50, and Nado takes none below $100
    assert app.review() and "too small for Reverse Grid" in app.text
    app.save(margin=100)
    app.tap("x:mm")
    assert "too small" not in app.text


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_the_late_figures_keep_the_users_language(app, lang):
    app.mp.setattr("src.nadobro.handlers.callbacks.get_user_language", lambda _u: lang)
    app.tap("x:mm")
    with language_context(lang):
        assert mm.kit.word("Home") in app.buttons and "1,000.00" in app.text


# ── the start ───────────────────────────────────────────────────

@pytest.mark.parametrize("network, label", [(MAINNET, "Start with real money"), (TESTNET, "Start on Testnet")])
def test_the_green_button_starts_what_the_review_showed(app, network, label):
    app.h.network = network
    app.save(mode="mid", margin=200, leverage=4, stop_pct=5, profit_pct=50, minutes=60)
    go = app.review()
    assert label in app.buttons
    app.tap(go)
    [(mode, coin, kwargs)] = app.starts
    assert (mode, coin, kwargs["network"], kwargs["leverage"]) == ("mid", "BTC", network, 4)
    assert kwargs["settings"] == engine_settings(app.record)
    assert any("Starting a Mid on BTC" in t for t in app.h.screen.texts()) and app.text == "THE BOT CARD"


def test_a_double_tap_starts_once_and_keeps_the_result(app):
    go = app.review()
    app.tap(go, go, settle=False)
    assert len(app.starts) == 1 and app.text == "THE BOT CARD"
    app.tap(go)
    assert len(app.starts) == 1


def test_after_a_refused_start_the_green_button_works_again(app):
    """The account is not read again within ten seconds, so the button is the very same one."""
    go = app.review()
    app.answer = (False, "The bot is restarting.")
    app.tap(go)
    app.answer = (True, "started")
    assert app.review() == go
    app.tap(go)
    assert len(app.starts) == 2 and app.text == "THE BOT CARD"


def _other_network(app):
    app.h.flip_elsewhere(TESTNET)


def _later(app):
    now = time.time() + taps.REVIEW_AGE + 5
    app.mp.setattr(taps.time, "time", lambda: now)


@pytest.mark.parametrize("change", [
    _other_network, _later, lambda a: a.save(margin=150), lambda a: a.save(stop_pct=0), lambda a: a.save(coin="ETH"),
    lambda a: a.save(mode="mid"), lambda a: a.save(leverage=6), lambda a: a.save(minutes=5),
    lambda a: a.save(orders=4),
])
def test_a_review_that_is_no_longer_true_is_drawn_again(app, change):
    go = app.review()
    change(app)
    app.tap(go)
    assert not app.starts and any("The numbers changed, so nothing was started" in t for t in app.h.screen.texts())


def test_a_setting_that_changes_during_the_start_draws_the_review_again(app):
    app.answer = (False, bot_runtime.SETUP_CHANGED)
    app.tap(app.review())
    assert "The numbers changed, so nothing was started" in app.text


def test_a_refused_start_says_the_reason_from_what_the_start_read(app):
    go = app.review()
    app.answer = (False, "whatever the engine said")

    def opened():
        app.nado.position = 0.25
        bot_runtime.read_start_facts(UID, MAINNET, "BTC")

    app.before_answer = opened
    app.tap(go)
    assert "You already have a BTC position" in app.text and "0.25 BTC" in app.text


def test_a_refusal_without_a_screen_of_its_own_shows_its_words(app):
    go = app.review()
    app.answer = (False, "Could not fetch market price for BTC <now>.")
    app.tap(go)
    assert "Nothing was started" in app.text and "BTC &lt;now&gt;." in app.text


@pytest.mark.parametrize("running", [True, False])
def test_a_start_that_breaks_never_claims_what_is_not_known(app, running):
    go = app.review()
    app.answer = RuntimeError("boom")
    app.before_answer = (lambda: app.run(strategy="grid", product="BTC")) if running else None
    app.tap(go)
    assert app.text == "THE BOT CARD" if running else "The reason is not known" in app.text


@pytest.mark.parametrize("ok", [True, False])
def test_someone_who_left_is_not_pulled_back_but_hears_of_a_refusal(app, ok):
    go = app.review()
    app.answer = (ok, "The market price is missing.")
    app.tap(go, "x:mm:mode", settle=False)
    assert ("What is BTC doing?" in app.text) if ok else ("The market price is missing." in app.text)


# ── buttons of the former screens ───────────────────────────────

OLD = [
    "strategy:preview:{m}", "strategy:config:{m}", "strategy:config_section:{m}:risk", "strategy:preset:{m}:turbo",
    "strategy:set:{m}:notional_usd:900", "strategy:set_text:{m}:size_curve:flat", "strategy:input:{m}:sl_pct",
    "strategy:activate:{m}", "strategy:bias:{m}:0.5", "strategy:custom:{m}:0", "strategy:funding:{m}",
    "nav:strategy:preview:{m}",
]


@pytest.mark.parametrize("mode", MODES)
def test_every_old_button_leads_to_the_card_with_its_mode_and_saves_nothing_else(app, mode):
    before = app.record.__dict__
    for data in OLD:
        app.h.screen.events.clear()
        app.tap(data.format(m=mode))
        assert f"Mode: {mm.MODES[mode]}" in app.buttons, data
        assert app.record.__dict__ == {**before, "mode": mode}
    assert not app.starts and "pending_strategy_input" not in app.h.ctx.user_data


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("data", ["strategy:start:{m}:ETH:mainnet", "strategy:start:{m}:ETH:testnet",
                                  "strategy:start:{m}:ETH", "strategy:startok:{m}:ETH:mainnet"])
def test_an_old_start_button_draws_the_new_review_and_starts_nothing(app, mode, data):
    app.tap(data.format(m=mode))
    assert f"Start a {mm.MODES[mode]} on ETH?" in app.text and not app.starts


def test_an_old_coin_button_chooses_the_coin_and_an_unknown_one_nothing(app):
    app.tap("strategy:pair:grid:ETH")
    assert "Market: ETH" in app.buttons
    app.tap("strategy:pair:grid:NOPE")
    assert "Market: ETH" in app.buttons


@pytest.mark.parametrize("mode", MODES)
def test_a_number_typed_for_an_old_setting_opens_the_new_card_and_is_not_saved(app, mode):
    """The harness keeps settings of its own, so a save would go there too."""
    app.mp.setattr(messages, "update_user_settings", lambda *_a: pytest.fail("saved"))
    before = replace(app.record, mode=mode)
    app.h.ctx.user_data["pending_strategy_input"] = {"strategy": mode, "field": "sl_pct", "section": "risk"}
    app.say("7")
    assert app.record == before and "pending_strategy_input" not in app.h.ctx.user_data
    assert f"Market Maker · {mm.MODES[mode]}" in app.text


def test_a_sentence_typed_for_an_old_setting_is_read_as_a_sentence(app):
    app.h.ctx.user_data["pending_strategy_input"] = {"strategy": "grid", "field": "sl_pct", "section": "risk"}
    before = dict(app.kv)
    app.say("how is btc today")
    assert app.kv == before and "pending_strategy_input" not in app.h.ctx.user_data
    assert "Market Maker" not in app.text


async def _dgrid_on_eth(**_k):
    return {"handled": True, "response": "Here is the start card.", "route": "strategy_start_card",
            "strategy": "dgrid", "product": "ETH"}


def test_the_card_offered_in_the_chat_opens_with_its_mode_and_coin(app):
    app.mp.setattr(messages, "_handle_managed_agent_message", CHAT)
    app.mp.setattr(messages, "is_managed_agent_enabled", lambda *_a: True)
    app.mp.setattr(messages, "handle_managed_agent_turn", _dgrid_on_eth)
    app.say("run dgrid ETH")
    app.tap(app.buttons["▶ Open start card"])
    assert (app.record.mode, app.record.coin) == ("dgrid", "ETH") and "Market Maker" in app.text
    assert app.starts == []


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
@pytest.mark.parametrize("why", [
    "A strategy start is already in progress. Give it a few seconds.",
    "Could not check whether a strategy is already running. Nothing was started - please try again.",
    "Could not create the strategy session record (database hiccup). Not starting without the SL/TP safety rail — please "
    "try again.",
    "Complete onboarding and accept Terms of Service first.",
    "Mainnet requires a linked signer hot key. Re-link wallet with a separate signer key.",
    "Your wallet key uses an old format. Please unlink and re-link your wallet.",
    "Linked signer on Nado does not match the bot key. Open Wallet and re-link your 1CT signer.",
    "Wallet signing client unavailable for active mode. Re-link signer in Wallet settings.",
    "Order routing is temporarily misconfigured. Please try again shortly.",
])
def test_the_reason_of_a_refused_start_is_in_the_users_language(app, lang, why):
    go = app.review()
    app.mp.setattr("src.nadobro.handlers.callbacks.get_user_language", lambda _u: lang)
    app.answer = (False, why)
    app.tap(go)
    assert app.starts and why[:25] not in app.text


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_a_desk_plan_in_the_way_is_said_in_the_users_language(app, lang):
    app.desk.append({"plan": SimpleNamespace(market="perp", product="BTC")})
    app.mp.setattr("src.nadobro.handlers.callbacks.get_user_language", lambda _u: lang)
    app.tap("x:mm:review")
    assert "/desk" in app.text and "A desk plan is active" not in app.text
