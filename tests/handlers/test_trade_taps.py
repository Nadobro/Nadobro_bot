"""Trading by hand, tap by tap and word by word, through the real routers."""
from __future__ import annotations

import asyncio
import re
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.handlers import test_preview_network_binding as rig
from tests.handlers.test_preview_network_binding import MAINNET, TESTNET, UID, h  # noqa: F401
from tests.handlers.trade_rig import OFF, settle
from src.nadobro.handlers import commands, desk_handler, intent_handlers
from src.nadobro.handlers.taps import daily
from src.nadobro.handlers.taps import trade as taps
from src.nadobro.trading import trade_service, trading_readiness
from src.nadobro.users import settings_service

FILLED = {"success": True, "size": 0.15, "filled_size": 0.15, "price": 2001.0, "trade_id": 9, "digest": "0xabc",
          "sl_requested": True, "sl_armed": True, "tp_set": False}


@pytest.fixture
def app(h, monkeypatch):  # noqa: F811
    """ETH ticket ground: nothing held, orders fill unless a test says otherwise."""
    h.market.positions = {TESTNET: {}, MAINNET: {}}
    h.answers = {}

    def service(name, answer):
        h.answers[name] = answer

        def call(*args, **kwargs):
            h.venue.calls.append((name, args, kwargs))
            now = h.answers[name]
            return now(*args, **kwargs) if callable(now) else dict(now)
        monkeypatch.setattr(trade_service, name, call)

    service("execute_market_order", FILLED)
    service("execute_limit_order", {"success": True, "digest": "0xlimit", "trade_id": 10, "status": "pending"})
    service("execute_spot_market_order", {"success": True, "size": 0.0033, "filled_size": 0.0033, "price": 60_000.0})
    service("execute_spot_limit_order", {"success": True, "digest": "0xspot"})
    service("close_position", {"success": True, "product": "ETH", "cancelled": 0.5})
    service("apply_tp_sl_to_open_position", {"success": True})
    return h


def _run(*steps):
    async def go():
        for step in steps:
            result = step()
            if asyncio.iscoroutine(result):
                await result
    asyncio.run(go())


def _last(app) -> str:
    return re.sub(r"<[^>]+>", "", (app.screen.texts() or [""])[-1])


def _buttons(app) -> dict:
    return {b.text: b.callback_data for row in app.screen.events[-1][1].inline_keyboard for b in row}


async def _press(app, label: str) -> None:
    await app.tap(_buttons(app)[label])


def _walk(app, *steps):
    """"say x" types, a callback is tapped, anything else is the label of a button on the screen."""
    async def go():
        for step in steps:
            if callable(step):
                step()
            elif step.startswith("say "):
                await app.say(step[4:])
            elif (":" in step or "_" in step) and " " not in step:
                await app.tap(step)
            else:
                await _press(app, step)
    asyncio.run(go())
    return _last(app)


START = "card:trade:start"
SENT = ("execute_market_order", "execute_limit_order", "execute_spot_market_order", "execute_spot_limit_order")


def _sent(app) -> list:
    return [c for c in app.venue.calls if c[0] in SENT]


# ── the ticket ──────────────────────────────────────────────────

@pytest.mark.parametrize("way_in", [START, "nav:trade", "say Trade", "say 🤖 Trade Console", "say trade"])
def test_every_way_in_opens_the_ticket(app, way_in):
    assert "ETH $2,000.00\nTestnet" in _walk(app, way_in)
    assert "Review" in _buttons(app) and not app.venue.calls


def test_the_trade_command_opens_the_ticket(app):
    message = rig._Message(app.screen, text="/trade")
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=UID), effective_chat=rig._Chat(UID))
    asyncio.run(commands.cmd_trade(update, app.ctx))
    assert "ETH $2,000.00\nTestnet" in _last(app)


def test_the_ticket_is_filled_in_page_by_page(app):
    text = _walk(app, START, "Short", "Market: ETH", "BTC", "Price: now", "$60,600", "Margin: $100", "$250",
                 "Leverage: 3x", "5x")
    d = app.ctx.user_data[taps.DRAFT]
    assert (d.coin, d.long, d.at, d.by, d.leverage) == ("BTC", False, 60600.0, ("margin", 250.0), 5.0)
    assert "Sells at  $60,600 or higher" in text
    assert "Price: now" in (_walk(app, "Price: $60,600", "Now") and _buttons(app))
    assert "Take profit" not in _walk(app, "Market: BTC", "Spot markets", "KBTC").replace("Take profit  off", "")
    d = app.ctx.user_data[taps.DRAFT]
    assert d.spot and d.by == ("position", 250.0), "$250 stays $250"


def test_changing_the_side_keeps_a_percent_and_drops_a_price(app):
    _walk(app, START, "Take profit: Off", "say 2200", "Save $2,200", "✓ Long")
    d = app.ctx.user_data[taps.DRAFT]
    assert d.tp == ("price", 2200.0), "the same side again changes nothing"
    assert "$2,133.30" in _walk(app, "Short")
    assert (d.sl, d.tp) == (("percent", 20), OFF)


def test_typed_answers_fill_the_open_page(app):
    _walk(app, START, "Market: ETH", "say btc", "Margin: $100", "say $75.50", "Leverage: 3x", "say 7x",
          "Price: now", "say 59,500", "Price: $59,500", "say now", "Stop loss: 20%", "say 12%", "Save $58,971",
          "Take profit: Off", "say 66000", "Save $66,000")
    d = app.ctx.user_data[taps.DRAFT]
    assert (d.coin, d.by, d.leverage, d.at) == ("BTC", ("margin", 75.5), 7.0, None)
    assert d.sl == ("percent", 12.0) and d.tp == ("price", 66000.0)


@pytest.mark.parametrize("page, text", [
    ("Market: ETH", "say close all positions"), ("Margin: $100", "say close all positions"),
    ("Leverage: 3x", "say close all positions"), ("Stop loss: 20%", "say close all positions"),
    ("Price: now", "say close all positions")])
def test_a_command_typed_on_a_page_is_still_a_command(app, page, text):
    rig._positions_on_both_networks(app)
    assert "Close all your positions?" in _walk(app, START, page, text)


def test_an_unknown_coin_and_a_leverage_out_of_range_are_asked_again(app):
    assert "no market called dogwif" in _walk(app, START, "Market: ETH", "say dogwif")
    assert app.ctx.user_data[taps.DRAFT].coin == "ETH"
    assert "type 1 to 20" in _walk(app, START, "Leverage: 3x", "say 50x")
    assert app.ctx.user_data[taps.DRAFT].leverage == 3


def test_a_number_typed_after_the_page_was_left_changes_nothing(app):
    _walk(app, START, "Margin: $100", "Back", "say 400")
    assert app.ctx.user_data[taps.DRAFT].by == ("margin", 100)


def test_buttons_of_a_ticket_that_is_gone_say_so(app):
    _walk(app, START)
    old = [b for b in _buttons(app).values() if b.startswith("x:tr:")]
    app.ctx.user_data.clear()
    for data in [*old, "x:tr:go:t:abcd:12345678", "x:tr:coin:abcd:p:BTC", "x:tr:at:abcd:now", "x:tr:put:abcd:margin:50",
                 "x:tr:set:abcd:margin:50", "x:tr:pick:abcd:sl:p10", "x:tr:save:abcd:sl:1900"]:
        assert "out of date" in _walk(app, data), data
    assert not app.venue.calls


@pytest.mark.parametrize("data", [
    "x:tr", "x:tr:", "x:tr:go", "x:tr:go:t", "x:tr:pos:t", "x:tr:exit:t:ETH", "x:tr:shut:t:ETH:all", "x:tr:shut:t:ETH:x:y",
    "x:tr:esave:t:ETH:L:sl:abc", "x:tr:esave:t:ETH:X:sl:5", "x:tr:nothing:t:ETH"])
def test_a_broken_button_does_nothing(app, data):
    app.market.positions[TESTNET] = {"ETH": 0.5}
    _walk(app, data)
    assert not app.venue.calls


# ── the order ───────────────────────────────────────────────────

def test_the_order_goes_out_as_the_review_showed_it(app):
    text = _walk(app, START, "Review")
    assert "Buy 0.15 ETH?" in text and "Price  about $2,000, at most $2,020\n" in text
    text = _walk(app, "Open ETH long")
    assert _sent(app) == [("execute_market_order", (UID, "ETH", 0.15, True, 3.0), {
        "limit_price": 2020.0, "sl_price": 1866.7, "network": TESTNET, "order_nonce": app.venue.calls[0][2]["order_nonce"]})]
    assert "Buying 0.15 ETH" in app.screen.texts()[-2] and "🟡 Sending your order to Nado" in app.screen.texts()[-2]
    assert "0.15 ETH" in text and "$1,866.70" in text
    assert taps.DRAFT not in app.ctx.user_data


def test_the_price_limit_chosen_on_more_is_the_one_of_the_next_trade(app, monkeypatch):
    kept = app.settings()[1]
    rig._swap(monkeypatch, settings_service, "get_user_settings", lambda *_a: (TESTNET, kept))
    rig._swap(monkeypatch, settings_service, "update_user_settings", lambda _uid, change: (change(kept), (TESTNET, kept))[1])
    for limit, most in ((0.5, 2010.0), (2, 2040.0)):
        app.venue.calls.clear()
        assert f"at most ${most:,.0f}\n" in _walk(app, f"settings:slippage:{limit}", START, "Review")
        _walk(app, "Open ETH long")
        assert _sent(app)[0][2]["limit_price"] == most


def test_a_short_never_sells_below_the_shown_price(app):
    assert "at least $1,980\n" in _walk(app, START, "Short", "Review")
    _walk(app, "Open ETH short")
    (_, args, kwargs), = _sent(app)
    assert args[3] is False and kwargs["limit_price"] == 1980.0


def test_an_order_with_its_own_price_waits_on_nado(app):
    text = _walk(app, START, "Price: now", "say 1900", "Review", "Place order")
    assert _sent(app) == [("execute_limit_order", (UID, "ETH", 0.1578, 1900.0, True, 3.0), {
        "network": TESTNET, "order_nonce": app.venue.calls[0][2]["order_nonce"]})]
    assert "$1,900" in text


@pytest.mark.parametrize("at", [None, "say 59000"])
def test_spot_orders_use_the_spot_service(app, at):
    steps = [START, "Market: ETH", "Spot markets", "KBTC", *(["Price: now", at] if at else []), "Review"]
    _walk(app, *steps)
    _walk(app, next(k for k, v in _buttons(app).items() if v.startswith("x:tr:go:")))
    (name, args, kwargs), = _sent(app)
    assert kwargs["network"] == TESTNET and args[1] == "KBTC"
    assert name == ("execute_spot_limit_order" if at else "execute_spot_market_order")
    assert args[3] == 59000.0 if at else kwargs["limit_price"] == 60600.0


def test_two_taps_send_one_order(app):
    gate, entered = threading.Event(), threading.Event()

    def slow(*_a, **_k):
        entered.set()
        gate.wait(5)
        return dict(FILLED)

    app.answers["execute_market_order"] = slow

    async def go():
        await app.tap(START)
        await _press(app, "Review")
        green = _buttons(app)["Open ETH long"]
        query = [rig._Query(app.screen, green, message_id=1) for _ in range(3)]
        from src.nadobro.handlers import callbacks
        first = [callbacks.handle_callback(SimpleNamespace(callback_query=q), app.ctx) for q in query]
        await asyncio.gather(*first)
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
        await callbacks.handle_callback(SimpleNamespace(callback_query=query[0]), app.ctx)
        gate.set()
        await settle()
        await app.tap(green)
    asyncio.run(go())
    assert len(_sent(app)) == 1


def test_a_price_beyond_the_shown_limit_asks_again(app):
    text = _walk(app, START, "Review", lambda: app.market.prices.update(ETH=2_021.0), "Open ETH long")
    assert not _sent(app) and "$2,021" in text
    app.market.prices["ETH"] = 2_010.0
    _walk(app, START, "Review", lambda: app.market.prices.update(ETH=2_015.0), "Open ETH long")
    assert _sent(app)[0][2]["limit_price"] == 2030.1, "a small move is what the limit is for"


@pytest.mark.parametrize("change", ["old", "held", "no price"])
def test_a_review_that_no_longer_holds_is_drawn_again(app, monkeypatch, change):
    def happens():
        if change == "old":
            real = time.time
            monkeypatch.setattr(taps.time, "time", lambda: real() + 400)
        elif change == "held":
            app.market.positions[TESTNET] = {"ETH": -1.0}
        else:
            app.market.prices["ETH"] = None
    text = _walk(app, START, "Review", happens, "Open ETH long")
    assert not _sent(app) and ("Buy" in text or "ETH" in text)
    if change == "held":
        assert "1 ETH" in text and "Open ETH long" not in _buttons(app)


def test_changing_the_ticket_ends_its_green_button(app):
    _walk(app, START, "Review")
    green = _buttons(app)["Open ETH long"]
    _walk(app, "Change", "Margin: $100", "$250")
    _walk(app, green)
    assert not _sent(app) and "0.375 ETH" in _last(app)


@pytest.mark.parametrize("when", ["review", "go"])
@pytest.mark.parametrize("bot, name", [("rgrid", "Market Maker"), ("vol", "Volume"), ("dn", "Delta Neutral"), ("copy", "Copy trading")])
def test_a_market_with_a_running_bot_takes_no_manual_order(app, when, bot, name):
    start = lambda: app.market.bots.update(ETH=bot)  # noqa: E731
    steps = [start, START, "Review"] if when == "review" else [START, "Review", start, "Open ETH long"]
    assert name in _walk(app, *steps)
    assert not _sent(app)


@pytest.mark.parametrize("what, when", [
    ("bot_on_market", "review"), ("position", "review"), ("balance", "review"), ("rules", "review"),
    ("bot_on_market", "go"), ("position", "go"), ("rules", "go")])
def test_what_cannot_be_read_stops_the_order(app, what, when):
    fails = lambda: app.market.down.add(what)  # noqa: E731
    steps = [START, fails, "Review"] if when == "review" else [START, "Review", fails, "Open ETH long"]
    text = _walk(app, *steps)
    assert not _sent(app) and "did not go through" in text and ("could not" in text)


def test_too_small_and_not_enough_offer_what_fits(app):
    text = _walk(app, START, "Margin: $100", "say 20", "Review")
    assert "Too small for ETH" in text and "$100.00" in text
    _walk(app, next(k for k in _buttons(app) if k.startswith("Trade with")))
    assert "Buy 0.0505 ETH?" in _last(app), "the button leads straight to the review"
    text = _walk(app, START, "Margin: $100", "say 5000", "Review")
    assert "Not enough free" in text and "$1,000.00" in text
    _walk(app, next(k for k in _buttons(app) if k.startswith("Trade with")))
    assert "Open ETH long" in _buttons(app)
    app.market.free = {0: 5.0}
    _walk(app, START, "Review")
    assert not [k for k in _buttons(app) if k.startswith("Trade with")], "nothing fits: nothing is offered"
    assert not _sent(app)


def test_the_least_order_typed_in_dollars_is_not_refused_for_rounding(app):
    app.market.prices["ETH"] = 1_999.0
    assert "Buy 0.0501 ETH?" in _walk(app, "say long eth 100 usdc 5x")


def test_a_stop_that_would_close_at_once_is_not_reviewed(app):
    text = _walk(app, START, "Stop loss: 20%", "say 1950", "Save $1,950", lambda: app.market.prices.update(ETH=1_940.0), "Review")
    assert "must be below $1,940.00" in text and not _sent(app)


def test_an_order_against_the_position_sends_no_exits(app):
    app.market.positions[TESTNET] = {"ETH": 1.0}
    app.answers["execute_market_order"] = {**FILLED, "sl_requested": False, "sl_armed": False}
    text = _walk(app, START, "Short", "Review")
    assert "Sell 0.15 ETH?" in text
    text = _walk(app, next(k for k, v in _buttons(app).items() if v.startswith("x:tr:go:")))
    assert not {"sl_price", "tp_price"} & set(_sent(app)[0][2])
    assert "0.85 ETH" in text, "what stays open is said"


def test_a_stop_loss_that_did_not_get_set_is_said(app):
    app.answers["execute_market_order"] = {**FILLED, "sl_armed": False}
    assert "stop loss not confirmed" in _walk(app, START, "Review", "Open ETH long")


def test_a_fill_not_on_record_yet_is_read_from_the_position(app):
    def order(*_a, **_k):
        app.market.positions[TESTNET] = {"ETH": 0.15}
        return {**FILLED, "filled_size": None}
    app.answers["execute_market_order"] = order
    assert "0.15 ETH" in _walk(app, START, "Review", "Open ETH long")
    assert not [v for v in _buttons(app).values() if v and v.startswith("x:tr:check")]


def _expect_errors(app) -> None:
    """The log line of a failing service is not a broken test."""
    app._error_log.emit = lambda _record: None


def _boom(*_a, **_k):
    raise TimeoutError("read timed out")


@pytest.mark.parametrize("answer", [
    _boom, None, {"success": False, "pending": True, "outcome_unknown": True, "trade_id": 9}, {"success": True, "duplicate": True, "trade_id": 9},
    {**FILLED, "filled_size": None}])
def test_no_clear_answer_is_unknown_never_failed(app, answer):
    _expect_errors(app)
    app.answers["execute_market_order"] = answer if callable(answer) else (lambda *_a, **_k: answer)
    text = _walk(app, START, "Review", "Open ETH long")
    assert "did not go through" not in text and "Nothing was sent" not in text
    assert any(v and v.startswith("x:tr:check:t:t") for v in _buttons(app).values())


def test_a_refused_order_gives_the_ticket_back(app):
    app.answers["execute_market_order"] = {"success": False, "error": "Not enough margin."}
    text = _walk(app, START, "Review", "Open ETH long")
    assert "did not go through" in text and "Not enough margin." in text
    app.answers["execute_market_order"] = FILLED
    _walk(app, "Review", "Open ETH long")
    calls = _sent(app)
    assert len(calls) == 2 and calls[0][2]["order_nonce"] != calls[1][2]["order_nonce"]


def test_the_result_never_replaces_another_screen(app):
    gate = threading.Event()
    app.answers["execute_market_order"] = lambda *_a, **_k: gate.wait(5) and dict(FILLED)

    async def go():
        await app.tap(START)
        await _press(app, "Review")
        from src.nadobro.handlers import callbacks
        q = rig._Query(app.screen, _buttons(app)["Open ETH long"], message_id=1)
        edits, real = [], q.edit_message_text

        async def edit(text, **k):
            edits.append(text)
            return await real(text, **k)
        q.edit_message_text = edit
        await callbacks.handle_callback(SimpleNamespace(callback_query=q), app.ctx)
        other = rig._Query(app.screen, "x:tr:pos:t:BTC", message_id=1)
        await callbacks.handle_callback(SimpleNamespace(callback_query=other), app.ctx)
        gate.set()
        await settle()
        assert len(edits) == 1, "only the progress screen"
    asyncio.run(go())
    assert "0.15 ETH" in _last(app)


@pytest.mark.parametrize("outcome, says", [("filled", "0.1 ETH"), ("waits", "$1,900"), ("failed", "did not go through"), ("unknown", "ETH")])
def test_checking_an_unknown_order(app, outcome, says):
    row = {"product_id": 4, "product_name": "ETH-PERP", "side": "long", "size": 0.1, "price": 1900.0, "fill_size": 0.1,
           "fill_price": 1999.0, "order_digest": "0x1"}
    app.market.outcome = (outcome, row)
    assert says in _walk(app, "x:tr:check:t:t9")
    assert "BTC" not in _last(app)


@pytest.mark.parametrize("why", ["no row", "not readable"])
def test_a_check_that_reads_nothing_says_so_and_can_be_repeated(app, why):
    if why == "not readable":
        app.market.down.add("order_outcome")
    text = _walk(app, "x:tr:check:t:t9")
    assert "could not be checked" in text and "Check before sending it again" in text
    assert _buttons(app)["Check again"] == "x:tr:check:t:t9"


def test_a_check_of_an_order_that_closed_the_position_is_told_so(app):
    asked = []
    app.market.outcome = lambda reduces: asked.append(reduces) or ("unknown", {})
    _walk(app, "x:tr:check:t:r9", "x:tr:check:t:t9")
    assert asked == [True, False]


def test_an_order_that_ended_in_an_error_can_be_checked(app):
    _expect_errors(app)
    app.answers["execute_market_order"], app.market.last_order = _boom, 41
    _walk(app, START, "Review", "Open ETH long")
    assert _buttons(app)["Check again"] == "x:tr:check:t:t41"


@pytest.mark.parametrize("outcome, says", [("filled", "0.0017 KBTC at $60,010.00"), ("unknown", "may have gone through")])
def test_a_spot_fill_not_on_record_yet_is_asked_for_again(app, outcome, says):
    app.answers["execute_spot_market_order"] = {"success": True, "filled_size": None, "price": 60_000.0, "trade_id": 12}
    app.market.outcome = (outcome, {"fill_size": 0.0017, "fill_price": 60_010.0})
    _walk(app, START, "Market: ETH", "Spot markets", "KBTC", "Review", "Buy KBTC")
    assert says in _last(app)
    assert outcome == "filled" or _buttons(app)["Check again"] == "x:tr:check:t:s12"


def test_save_on_an_older_page_saves_the_price_it_shows(app):
    _walk(app, START, "Stop loss: 20%")
    older = _buttons(app)["Save $1,866.70"]
    _walk(app, "say 10%", older)
    d = app.ctx.user_data[taps.DRAFT]
    assert d.sl == ("price", 1866.7) and "$1,866.70" in _last(app)


@pytest.mark.parametrize("at, fee", [("say 1900", "$0.06"), ("say 2100", "$0.13")])
def test_a_price_the_market_has_reached_costs_what_a_market_order_does(app, at, fee):
    assert f"Fee  about {fee}" in _walk(app, START, "Price: now", at, "Review")


def test_trading_paused_or_no_wallet_stops_before_the_review(app, monkeypatch):
    blocked = SimpleNamespace(ok=False, code="paused", reason="Trading is paused.")
    monkeypatch.setattr(taps, "check_trading_readiness", lambda *_a, block_when_paused=False, **_k:
                        blocked if block_when_paused else trading_readiness.check_trading_readiness(*_a, block_when_paused=False))
    assert "paused" in _walk(app, START, "Review") and not app.venue.calls


# ── one position ────────────────────────────────────────────────

@pytest.fixture
def held(app):
    app.market.positions = {TESTNET: {"ETH": 0.5}, MAINNET: {"ETH": -2.0}}
    app.market.exits["ETH"] = (1_900.0, OFF)
    return app


POSITION_BUTTONS = ("x:tr:pos:{}:ETH", "x:tr:exit:{}:ETH:sl", "x:tr:exit:{}:ETH:tp", "x:tr:epick:{}:ETH:sl:p10",
                    "x:tr:esave:{}:ETH:L:sl:1950", "x:tr:close:{}:ETH:all", "x:tr:close:{}:ETH:half",
                    "x:tr:shut:{}:ETH:all:any", "x:tr:check:{}:t9")


@pytest.mark.parametrize("data", POSITION_BUTTONS)
def test_position_buttons_only_work_on_their_network(held, data):
    mark = held.screen.mark()
    _walk(held, data.format("m"))
    rig._assert_nothing_executed(held)
    rig._assert_expired_notice(held, mark, names=False)


@pytest.mark.parametrize("data", POSITION_BUTTONS[:-1])
def test_a_position_that_cannot_be_read_is_never_none(held, data):
    held.market.down.add("position")
    text = _walk(held, data.format("t"))
    assert not held.venue.calls and "No ETH position" not in text and "ETH" in text


@pytest.mark.parametrize("data", POSITION_BUTTONS[:-1])
def test_a_position_that_is_gone_is_said(held, data):
    held.market.positions[TESTNET] = {}
    _walk(held, data.format("t"))
    assert not held.venue.calls


def test_a_position_opened_a_moment_ago_is_not_called_none(held, monkeypatch):
    # On a market with its own margin account the cached list does not have that account yet.
    monkeypatch.setattr(taps.manual_trade, "position", lambda *a, fresh=False: held.market.position(*a) if fresh else None)
    assert "ETH long" in _walk(held, "x:tr:pos:t:ETH")


def test_the_position_page_and_its_exits(held):
    text = _walk(held, "x:tr:pos:t:ETH")
    assert "ETH long" in text and "Stop loss  $1,900" in text and "Take profit" not in text
    assert "Stop loss  $1,900" in _walk(held, "Stop loss")
    _walk(held, "10%", "Save $1,960")
    _walk(held, "x:tr:exit:t:ETH:tp", "say 2100", "Save $2,100")
    assert [(c[1], c[2]) for c in held.venue.calls] == [
        ((UID, "ETH"), {"network": TESTNET, "sl_price": 1960.0}), ((UID, "ETH"), {"network": TESTNET, "tp_price": 2100.0})]
    assert "ETH long" in _last(held), "back on the position"


def test_an_exit_on_the_wrong_side_is_not_saved(held):
    _walk(held, "x:tr:esave:t:ETH:L:sl:2050")
    _walk(held, "x:tr:exit:t:ETH:tp", "say 1800")
    assert not held.venue.calls and not [b for b in _buttons(held) if b.startswith("Save")]


def test_an_exit_for_the_other_side_is_not_saved(held):
    held.market.positions[TESTNET] = {"ETH": -0.5}
    assert "ETH short" in _walk(held, "x:tr:esave:t:ETH:L:sl:1950")
    assert not held.venue.calls


def test_no_stop_loss_removes_it(held):
    _walk(held, "x:tr:exit:t:ETH:sl", "No stop loss", "Save without stop loss")
    assert held.venue.calls == [("remove_exit", ("ETH", "sl"), {"network": TESTNET})]


@pytest.mark.parametrize("answer, says", [
    ({"success": False, "error": "Nado said no."}, "Nado said no."), (_boom, None),
    ({"success": False, "outcome_unknown": True, "error": "timeout"}, None)])
def test_an_exit_that_was_not_saved_is_said(held, answer, says):
    _expect_errors(held)
    held.answers["apply_tp_sl_to_open_position"] = answer
    text = _walk(held, "x:tr:esave:t:ETH:L:sl:1950")
    assert "stop loss" in text.lower() and "ETH" in text
    assert says is None or says in text


def test_two_taps_save_one_exit_and_close_once(held):
    gate = threading.Event()
    held.answers["apply_tp_sl_to_open_position"] = lambda *_a, **_k: gate.wait(5) and {"success": True}
    held.answers["close_position"] = lambda *_a, **_k: gate.wait(5) and {"success": True, "cancelled": 0.5}
    from src.nadobro.handlers import callbacks

    async def go():
        for data in ("x:tr:esave:t:ETH:L:sl:1950", "x:tr:shut:t:ETH:all:any") * 2:
            q = rig._Query(held.screen, data, message_id=1)
            await callbacks.handle_callback(SimpleNamespace(callback_query=q), held.ctx)
        gate.set()
        await settle()
    asyncio.run(go())
    assert sorted(c[0] for c in held.venue.calls) == ["apply_tp_sl_to_open_position", "close_position"]


# ── closing ─────────────────────────────────────────────────────

def test_close_all_asks_then_closes_everything(held):
    text = _walk(held, "x:tr:close:t:ETH:all")
    assert "Closes  0.5 ETH" in text and not held.venue.calls
    text = _walk(held, "Close now")
    assert held.venue.calls == [("close_position", (UID, "ETH"), {"network": TESTNET})]
    assert "ETH long closed" in text and "has not reported the result" in text


def test_the_result_is_the_pnl_card_with_nados_figures(held, monkeypatch):
    from src.nadobro.portfolio import pnl_card_builder, pnl_card_type_a

    photo = AsyncMock()
    monkeypatch.setattr(rig._Message, "reply_photo", photo, raising=False)
    monkeypatch.setattr(pnl_card_builder, "build_venue_position_card_data", lambda uid, net, row_id: {"id": (uid, net, row_id)})
    monkeypatch.setattr(pnl_card_type_a, "generate_type_a_card", lambda data: b"png" if data["id"] == (UID, TESTNET, 77) else None)
    held.market.window = {"id": 77, "realized_pnl": 12.5, "open_fee": 0.5, "close_fee": 0.5}
    held.answers["close_position"] = lambda *_a, **_k: held.market.exits.clear() or {"success": True, "cancelled": 0.5}
    _walk(held, "x:tr:shut:t:ETH:all:any")
    sent, = [call.kwargs for call in photo.await_args_list]
    caption = re.sub(r"<[^>]+>", "", sent["caption"])
    assert "$11.50" in caption and "ETH" in caption and sent["photo"].read() == b"png"
    monkeypatch.setattr(pnl_card_type_a, "generate_type_a_card", _boom)
    held.market.positions[TESTNET] = {"ETH": 0.5}
    assert "$11.50" in _walk(held, "x:tr:shut:t:ETH:all:any"), "the figures come without the picture"
    assert photo.await_count == 1


def test_the_picture_waits_for_a_tap_when_the_user_chose_so(held, monkeypatch):
    from src.nadobro.portfolio import pnl_card_type_a

    monkeypatch.setattr("src.nadobro.handlers.taps.endings.every_result_card", lambda _u: False)
    monkeypatch.setattr(taps, "RECORD_WAITS", (0,))
    monkeypatch.setattr(rig._Message, "reply_photo", photo := AsyncMock(), raising=False)
    monkeypatch.setattr(pnl_card_type_a, "generate_type_a_card", _boom)
    held.market.window = {"id": 77, "realized_pnl": 12.5, "open_fee": 0.5, "close_fee": 0.5}
    held.answers["close_position"] = lambda *_a, **_k: held.market.exits.clear() or {"success": True, "cancelled": 0.5}
    assert "$11.50" in _walk(held, "x:tr:shut:t:ETH:all:any") and not photo.await_count
    assert _buttons(held)["See the card"] == "portfolio:share_pnl:vp:77"


def test_the_words_of_a_result_agree_with_the_card_and_with_history(held, monkeypatch):
    from decimal import Decimal

    monkeypatch.setattr("src.nadobro.handlers.taps.endings.every_result_card", lambda _u: False)
    monkeypatch.setattr(taps, "RECORD_WAITS", (0,))
    held.market.window = {"id": 77, "realized_pnl": Decimal("0.125"), "open_fee": Decimal("0.424"),
                          "close_fee": Decimal("0.424")}
    held.answers["close_position"] = lambda *_a, **_k: held.market.exits.clear() or {"success": True, "cancelled": 0.5}
    text = _walk(held, "x:tr:shut:t:ETH:all:any")
    assert "\u2212$0.72 after $0.84 in fees" in text, "the card prints $0.12, History lists $0.42 twice"
    from src.nadobro.portfolio.pnl_card_builder import position_fees

    assert position_fees({"open_fee": Decimal("0.105"), "close_fee": Decimal("0.105")}) == pytest.approx(0.22)


def test_close_half_keeps_the_other_orders_and_the_stop(held):
    held.answers["close_position"] = {"success": True, "cancelled": 0.25}
    text = _walk(held, "x:tr:close:t:ETH:half")
    assert "Closes  0.25 ETH" in text and "$1,900" in text
    text = _walk(held, "Close half now")
    assert held.venue.calls == [("close_position", (UID, "ETH"), {
        "network": TESTNET, "size": 0.25, "cancel_open_orders": False, "never_grow": True})]
    assert "0.25 ETH" in text and "$1,900" in text


def test_a_half_below_the_smallest_order_is_not_offered(held):
    held.market.positions[TESTNET] = {"ETH": 0.06}
    _walk(held, "x:tr:close:t:ETH:half")
    assert not [v for v in _buttons(held).values() if v.startswith("x:tr:shut:t:ETH:half")]


@pytest.mark.parametrize("part, green", [("all", "Close now"), ("half", "Close half now")])
def test_a_close_that_no_longer_matches_asks_again(held, part, green):
    text = _walk(held, f"x:tr:close:t:ETH:{part}", lambda: held.market.positions[TESTNET].update(ETH=0.8), green)
    assert not held.venue.calls and ("0.8 ETH" in text if part == "all" else "0.4 ETH" in text)


@pytest.mark.parametrize("part", ["all", "half"])
@pytest.mark.parametrize("answer, unknown", [
    (_boom, True), ({"success": False, "outcome_unknown": True}, True), ({"success": False, "unconfirmed": True, "error": "x"}, True),
    ({"success": False, "error": "Rate limited."}, False)])
def test_a_close_without_a_clear_answer_is_unknown(held, part, answer, unknown):
    _expect_errors(held)
    held.answers["close_position"] = answer
    text = _walk(held, f"x:tr:close:t:ETH:{part}", "Close now" if part == "all" else "Close half now")
    assert ("Rate limited." in text) is not unknown
    assert "is closed" not in text and "long closed" not in text


@pytest.mark.parametrize("answer, says, orders", [
    ({"success": False, "error": "No open positions on ETH."}, "No ETH position is open", False),
    ({"success": False, "cancelled": 0.0, "order_errors": ["x"], "error": "Could not confirm the order book is clear"}, "ETH long closed", True),
    ({"success": False, "unconfirmed": True, "error": "x"}, "ETH long closed", True), (_boom, "ETH long closed", True)])
def test_a_position_that_is_gone_is_never_called_open(held, answer, says, orders):
    _expect_errors(held)

    def close(*a, **k):
        held.market.positions[TESTNET] = {}
        return answer(*a, **k) if callable(answer) else dict(answer)
    held.answers["close_position"] = close
    text = _walk(held, "x:tr:close:t:ETH:all", "Close now")
    assert says in text and "still" not in text.replace("orders may still be open", "")
    assert ("Some ETH orders may still be open" in text) is orders


@pytest.mark.parametrize("part", ["all", "half"])
def test_a_close_says_when_the_bots_could_not_be_read(held, part):
    held.market.down.add("bot_on_market")
    text = _walk(held, f"x:tr:close:t:ETH:{part}")
    assert "could not check if a bot is trading ETH" in text
    assert [v for v in _buttons(held).values() if v.startswith("x:tr:shut:")], "a close is still possible"


def test_closing_on_a_market_with_a_bot_says_what_it_closes(held):
    held.market.bots["ETH"] = "grid"
    assert "Market Maker is trading ETH" in _walk(held, "x:tr:close:t:ETH:all")


# ── typed trades ────────────────────────────────────────────────

@pytest.fixture
def desk(app, monkeypatch):
    """The real Desk parser, without its language model and its database."""
    calls = []

    async def ask(update, context, telegram_id, text):
        monkeypatch.setattr(desk_handler.desk_store, "insert_draft", lambda _uid, plan, _net: calls.append(plan.algo) or 5)
        return await _REAL_DESK(update, context, telegram_id, text)

    real_parse = desk_handler.parse_desk_intent
    monkeypatch.setattr(desk_handler, "parse_desk_intent", lambda *a, **k: real_parse(*a, **{**k, "allow_llm": False}))
    monkeypatch.setattr(desk_handler, "handle_desk_text", ask)
    monkeypatch.setattr(desk_handler, "_balance_note", lambda *_a: None)
    app.staged = calls
    return app


_REAL_DESK = desk_handler.handle_desk_text


def test_a_typed_trade_gets_the_same_review(desk):
    text = _walk(desk, "say long btc 100 usdc at 5x")
    assert "Buy 0.0017 BTC?" in text and "Long at 5x, $20.40 margin" in text
    assert "No stop loss." in text, "none was typed, so none is added"
    _walk(desk, "Open BTC long")
    (_, args, kwargs), = _sent(desk)
    assert args == (UID, "BTC", 0.0017, True, 5.0) and "sl_price" not in kwargs and kwargs["limit_price"] == 60600.0


@pytest.mark.parametrize("text, says", [
    ("short 0.2 eth 5x", "Sell 0.2 ETH?"), ("long eth $300 limit 1900 3x", "Buys at  $1,900 or lower"),
    ("long eth 1000 usdc 5x sl 1950 tp 2100", "Stop loss  $1,950"), ("long eth 1000 usdc 5x sl 10%", "Stop loss  $1,960"),
    ("buy 200 usdc of btc spot", "KBTC?\nTestnet\n\nSpot, you pay about $198"), ("long eth", "Position  $300")])
def test_what_was_typed_is_what_the_review_shows(desk, text, says):
    assert says in _walk(desk, f"say {text}")
    assert not desk.venue.calls and not desk.staged


@pytest.mark.parametrize("text", ["long eth 500 usdc over 2h", "long eth 500 usdc when eth hits 1900"])
def test_desk_orders_keep_their_own_card(desk, text):
    _walk(desk, f"say {text}")
    assert desk.staged and taps.DRAFT not in desk.ctx.user_data


def test_the_older_parser_ends_in_the_same_review(app):
    # Desk declined (its catalog was down): dollars stay dollars, coins stay coins.
    assert "Buy 0.15 ETH?" in _walk(app, "say long eth $300 5x")
    assert "Sell 0.2 ETH?" in _walk(app, "say short 0.2 eth 5x")
    assert "Buy 0.01 KBTC?\nTestnet\n\nSpot, you pay about $600" in _walk(app, "say buy 0.01 btc spot")
    assert "more info" in _walk(app, "say long 0.2 eth tp 5%")
    assert not app.venue.calls


def test_a_typed_close_asks_with_the_close_screen(held):
    assert "Close your ETH long?" in _walk(held, "say close eth") and not held.venue.calls
    assert "Close your ETH long?" in _walk(held, "say market close eth")


def test_a_typed_half_asks_with_the_close_screen(held):
    for text in ("close half my eth", "close 50% eth"):
        assert "Close half of your ETH long?" in _walk(held, f"say {text}")
    assert not held.venue.calls


@pytest.mark.parametrize("answer, shown", [
    ({"success": True, "sl_requested": True, "sl_armed": True}, True),
    ({"success": True, "sl_requested": True, "sl_armed": True, "warnings": ["An old order may remain"]}, False),
    ({"success": True, "sl_requested": True, "sl_armed": False, "sl_error": "not armed"}, False),
    ({"success": False, "error": "no"}, False)])
def test_a_typed_stop_loss_ends_on_the_position(held, monkeypatch, answer, shown):
    asked = []
    monkeypatch.setattr(intent_handlers, "apply_tp_sl_to_open_position", lambda *a: asked.append(a) or answer)
    assert ("Bought  0.5 ETH" in _walk(held, "say set sl on eth at 1900")) is shown
    assert asked == [(UID, "ETH", None, 1900.0)]


# ── buttons of older versions ───────────────────────────────────

@pytest.mark.parametrize("data", [
    "card:trade:1a2b3c4d:confirm", "card:trade:1a2b3c4d:lev:5", "card:trade:1a2b3c4d:back", "exec_trade:pending:testnet", "exec_trade:pending"])
def test_an_old_trade_card_sends_nothing(app, data):
    _walk(app, START, "Review")
    assert "out of date" in _walk(app, data)
    assert taps.DRAFT in app.ctx.user_data and not app.venue.calls


@pytest.mark.parametrize("data", ["cancel_trade", "card:trade:1a2b3c4d:cancel", "card:trade:1a2b3c4d:home"])
def test_cancel_goes_home_and_drops_the_ticket(app, monkeypatch, data):
    home = AsyncMock()
    monkeypatch.setattr(daily, "home", home)
    _walk(app, START, data)
    assert taps.DRAFT not in app.ctx.user_data
    home.assert_awaited_once()


@pytest.mark.parametrize("data, coin, long", [
    ("trade:long", "ETH", True), ("trade:short", "ETH", False), ("trade:limit_short", "ETH", False), ("trade:limit_long", "ETH", True),
    ("product:short:BTC", "BTC", False), ("product:limit_long:BTC", "BTC", True), ("size:long:BTC:0.01", "BTC", True),
    ("size:short:BTC:custom", "BTC", False), ("leverage:short:BTC:0.01:5", "BTC", False)])
def test_the_old_steps_lead_to_the_ticket(app, data, coin, long):
    _walk(app, data)
    d = app.ctx.user_data[taps.DRAFT]
    assert (d.coin, d.long) == (coin, long) and not app.venue.calls
    if data.startswith("leverage:"):
        assert d.by == ("size", 0.01) and d.leverage == 5


@pytest.mark.parametrize("label, long", [("🟢 Long", True), ("🔴 Short", False), ("📈 Market", True), ("✅ Confirm Trade", True)])
def test_the_old_reply_keyboard_leads_to_the_ticket(app, label, long):
    _walk(app, f"say {label}")
    assert app.ctx.user_data[taps.DRAFT].long is long and not app.venue.calls


def test_a_market_nado_no_longer_has_is_said(app):
    assert "no market called DOGWIF" in _walk(app, "product:long:DOGWIF")


def test_the_old_one_tap_close_asks_first(held):
    assert "Close your ETH long?" in _walk(held, "pos:close:ETH:testnet") and not held.venue.calls
    _walk(held, "pos:close:ETH:mainnet")
    _walk(held, "pos:close:ETH")
    assert not held.venue.calls
