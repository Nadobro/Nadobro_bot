"""Portfolio, orders, history, cancel all and close all, through the real routers.

The rig is the one of ``test_preview_network_binding`` (the wrong-network cases of every button
are there); this file covers stale values, double taps, unknown data and failures."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from tests.handlers import test_preview_network_binding as rig
from tests.handlers.test_preview_network_binding import MAINNET, TESTNET, UID, h  # noqa: F401
from src.nadobro.handlers import commands
from src.nadobro.handlers.taps import portfolio as pages
from src.nadobro.portfolio import ledger, open_now, pnl_card_builder
from src.nadobro.strategy import bot_runtime, network_switch
from src.nadobro.trading import copy_service, desk_store, trade_service
from src.nadobro.venue import nado_sync

CLOSE, CANCEL, CHECK = "x:pf:closeall:", "x:pf:cancelall:", "x:pf:closecheck:"
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def _nothing_left_over():
    yield
    for kept in (pages._closing, pages._closed, pages._cancelling, pages._refreshing):
        assert kept is pages._closed or not kept, "a finished action left its lock behind"
        kept.clear()


@pytest.fixture
def app(h, monkeypatch):  # noqa: F811
    """The rig with one position, two orders of the user, and calls in the order they were made."""
    rig._positions_on_both_networks(h)
    rig._orders_on_both_networks(h)
    h.calls, h.monkeypatch = [], monkeypatch
    return h


async def _steps(*steps):
    """Taps one after the other. A step may be a function, for a button of the last screen."""
    for step in steps:
        await (step() if callable(step) else step)


def _last(app) -> str:
    return app.screen.texts()[-1]


def _codes(app) -> list[str]:
    markup = app.screen.events[-1][1]
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def _running(app, *, stops=True, copies=(), plans=()):
    """A Market Maker runs on BTC. ``stops``: whether its stop is confirmed."""
    state = {"running": True, "strategy": "grid", "product": "BTC"}

    def stop(*_a, **_k):
        app.calls.append("bot")
        if stops:
            state["running"] = False
        return stops, ""

    def stop_copy(_uid, mirror):
        app.calls.append(f"copy {mirror}")
        live.clear()
        return True, ""

    live, plan_rows = list(copies), list(plans)

    def cancel_plans(_uid, network, rows):
        app.calls.append(f"plans {network}")
        plan_rows.clear()
        return [NS(outcome=network_switch.STOPPED) for _ in rows]

    swap = lambda owner, name, new: rig._swap(app.monkeypatch, owner, name, new)  # noqa: E731
    swap(bot_runtime, "get_user_bot_state", lambda *_a, **_k: dict(state))
    swap(bot_runtime, "stop_user_bot", stop)
    swap(copy_service, "get_user_copies", lambda *_a, **_k: list(live))
    swap(copy_service, "stop_copy", stop_copy)
    swap(desk_store, "list_active_plans", lambda *_a, **_k: list(plan_rows))
    swap(network_switch, "_cancel_desk_plans", cancel_plans)
    app.monkeypatch.setattr(open_now, "_run_result", lambda *_a: Decimal("-1.5"))
    app.monkeypatch.setattr("src.nadobro.trading.live_session.others_base", lambda *_a, **_k: 0.0)
    app.monkeypatch.setattr(open_now, "_run_marks", lambda *_a: ({"9"}, set(), {4}))


def _closes(app, result):
    """What the close of the positions does. ``result`` may raise."""
    def close(*_a, **kwargs):
        app.calls.append(f"positions {kwargs['network']}")
        return result()

    rig._swap(app.monkeypatch, trade_service, "close_all_positions", close)


def _closed_all(app):
    def result():
        app.positions = {TESTNET: [], MAINNET: []}
        return {"success": True, "products": ["BTC"]}

    return result


# ── the pages ───────────────────────────────────────────────────

@pytest.mark.parametrize("way", ["portfolio:view", "portfolio:refresh", "portfolio:positions", "pos:view", "x:pf:page:7d:0",
                                 "/portfolio", "📁 Portfolio", "show my positions"])
def test_every_way_to_the_portfolio_shows_the_new_page(app, way):
    if way == "/portfolio":
        update = NS(message=rig._Message(app.screen), effective_user=NS(id=UID))
        asyncio.run(_steps(commands.cmd_portfolio(update, app.ctx)))
    else:
        asyncio.run(_steps(app.tap(way) if ":" in way else app.say(way)))
    assert "Testnet" in _last(app) and "$500" in _last(app) and "BTC" in _last(app)
    assert f"portfolio:close_all_confirm:{TESTNET}" in _codes(app)


def test_the_window_buttons_ask_for_their_own_total(app, monkeypatch):
    asked = []
    monkeypatch.setattr(ledger, "closed_total", lambda _u, _n, window: asked.append(window) or {
        "count": 1, "result": Decimal("4.2"), "fees": Decimal(1)})
    asyncio.run(_steps(app.tap("x:pf:page:30d:0"), app.tap("x:pf:page:nonsense:x")))
    assert set(asked) == {"30d", "24h"} and "+$4.20" in _last(app)


def test_unread_figures_are_not_zero_and_not_none_open(app, monkeypatch):
    def _down(*_a, **_k):
        raise RuntimeError("db down")

    async def _no_answer(*_a, **_k):
        raise RuntimeError("nado down")

    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: None)
    rig._swap(monkeypatch, nado_sync, "sync_user", _no_answer)
    monkeypatch.setattr(ledger, "closed_total", _down)
    asyncio.run(_steps(app.tap("portfolio:view")))
    assert "$0" not in _last(app) and "no open" not in _last(app).lower()
    asyncio.run(_steps(app.tap("portfolio:orders")))
    assert "no open orders" not in _last(app)


def test_an_old_snapshot_is_drawn_at_once_and_replaced_by_the_fresh_one(app, monkeypatch):
    old = {**app.snapshot(TESTNET), "monotonic_ts": 0, "last_sync": NOW - timedelta(minutes=9), "positions": []}
    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: old)
    asyncio.run(_steps(app.tap("portfolio:view")))
    first, second = app.screen.texts()[-2:]
    assert "BTC" not in first and "BTC" in second


def test_a_refresh_that_comes_late_does_not_replace_the_next_page(app, monkeypatch):
    waiting = asyncio.Event()

    async def _slow(_uid, *, network, **_k):
        await waiting.wait()
        return app.snapshot(network)

    old = {**app.snapshot(TESTNET), "monotonic_ts": 0}
    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: old)
    rig._swap(monkeypatch, nado_sync, "sync_user", _slow)
    monkeypatch.setattr(ledger, "closed_trades", lambda *_a: {"rows": [], "result": Decimal(0), "older": False})

    async def scenario():
        first = asyncio.ensure_future(app.tap("portfolio:view"))
        while not app.screen.events:
            await asyncio.sleep(0)
        second = asyncio.ensure_future(app.tap("portfolio:history"))
        while len(app.screen.events) < 2:
            await asyncio.sleep(0)
        waiting.set()
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert len(app.screen.events) == 2 and "You have not closed a trade yet" in _last(app)


def test_under_a_pnl_card_the_page_is_one_new_message(app, monkeypatch):
    monkeypatch.setattr(rig._Message, "photo", ["card"], raising=False)
    old = {**app.snapshot(TESTNET), "monotonic_ts": 0}
    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: old)
    monkeypatch.setattr(rig._Query, "edit_message_text", None)
    sent, edited = [], []

    async def reply_text(self, text, **_k):
        sent.append(text)
        return NS(message_id=900, chat_id=UID, edit_text=edit_text)

    async def edit_text(text, **_k):
        edited.append(text)

    monkeypatch.setattr(rig._Message, "reply_text", reply_text)
    asyncio.run(app.tap("portfolio:view"))
    assert len(sent) == len(edited) == 1


def test_the_page_is_not_guessed_when_the_network_cannot_be_read(app, monkeypatch):
    rig._network_unreadable(monkeypatch)
    for data in ("portfolio:view", "portfolio:orders", "portfolio:history", "portfolio:share_pnl:vp:7", "portfolio:hours"):
        mark = app.screen.mark()
        asyncio.run(_steps(app.tap(data)))
        assert "BTC" not in " ".join(app.screen.texts(mark)) and len(app.screen.texts(mark)) == 1


# ── history and cards ───────────────────────────────────────────

def _closed_rows():
    trade = {"id": 7, "product_id": 2, "product_name": "BTC-PERP", "is_long": True, "open_ts": NOW - timedelta(hours=2),
             "update_ts": NOW, "liquidated_amount": 0, "net": Decimal("12.4")}
    return [trade, {**trade, "id": 8, "product_name": "KBTC", "is_long": None, "net": Decimal(-1)}]


def test_trades_and_bots_are_two_pages(app, monkeypatch):
    run = {"id": 61, "strategy": "grid", "product_name": "BTC-PERP", "started_at": NOW - timedelta(hours=1), "ended_at": NOW,
           "total_volume_usd": 900, "fees": Decimal(1), "net": Decimal("-3.5")}
    idle = {**run, "id": 62, "strategy": "gone_kind", "total_volume_usd": 0, "fees": 0, "net": 0}
    monkeypatch.setattr(ledger, "closed_trades", lambda *_a: {"rows": _closed_rows(), "result": Decimal("11.4"), "older": True})
    monkeypatch.setattr(ledger, "finished_runs", lambda *_a: {"rows": [run, idle], "result": Decimal("-3.5"), "older": False})
    asyncio.run(_steps(app.tap("portfolio:history")))
    assert "+$12.40" in _last(app) and "KBTC" in _last(app)
    assert "portfolio:share_pnl:vp:7" in _codes(app) and "portfolio:share_pnl:vp:8" not in _codes(app)
    assert "portfolio:history:1" in _codes(app)
    for data in ("portfolio:performance", "portfolio:analytics"):
        asyncio.run(_steps(app.tap(data)))
        assert "BTC Grid" in _last(app) and "BTC Gone Kind" in _last(app)
        assert "portfolio:share_pnl:61" in _codes(app) and "portfolio:share_pnl:62" not in _codes(app)


def test_a_history_that_cannot_be_read_is_not_empty(app, monkeypatch):
    def _down(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(ledger, "closed_trades", _down)
    asyncio.run(_steps(app.tap("portfolio:history:not-a-number")))
    shown = _last(app).lower()
    assert "loading" in shown and "nothing" not in shown


CARD = {"badge": "TRADE", "product": "BTC-PERP", "base_symbol": "BTC", "side": "LONG", "leverage": 5, "pnl": 12.345,
        "entry_price": 1.0, "exit_price": 2.0, "size": 1.0, "referral_code": "", "fees": 0.3,
        "opened_at": NOW - timedelta(hours=1), "closed_at": NOW}
RUN = {"strategy": "grid", "product": "BTC-PERP", "base_symbol": "BTC", "volume": 9.0, "net_fees": 1.2, "pnl": -3.88,
       "referral_code": "", "run": 61, "fees": 1.2, "opened_at": NOW - timedelta(hours=1), "closed_at": NOW,
       "stop_reason": "sl_hit"}


@pytest.fixture
def cards(app, monkeypatch):
    """The pictures that were sent: (the figures the picture was drawn from, caption, buttons)."""
    app.cards, drawn = [], []

    async def reply_photo(self, photo, caption, reply_markup, **_k):
        app.cards.append((drawn[-1], caption, [b.callback_data for r in reply_markup.inline_keyboard for b in r]))

    monkeypatch.setattr(rig._Message, "reply_photo", reply_photo, raising=False)
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_type_a.generate_type_a_card", lambda d: drawn.append(d) or b"png")
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_type_b.generate_type_b_card", lambda d: drawn.append(d) or b"png")
    monkeypatch.setattr(ledger, "neighbours", lambda *_a: (8, None))
    monkeypatch.setattr(pnl_card_builder, "build_venue_position_card_data", lambda *_a: dict(CARD))
    monkeypatch.setattr(pnl_card_builder, "build_type_b_card_data", lambda *_a: dict(RUN))
    return app


def test_the_card_of_a_trade_says_the_figures_that_are_printed_on_it(cards):
    asyncio.run(_steps(cards.tap("portfolio:share_pnl:vp:7")))
    (data, caption, buttons), = cards.cards
    assert data == CARD, "the picture is drawn from the same facts as before"
    before = f"{CARD['pnl']:.2f}"  # as the renderer prints it
    assert f"+${Decimal(before) - Decimal('0.30')}" in caption and "$0.30" in caption
    assert "portfolio:share_pnl:vp:8" in buttons and "x:res:hide" in buttons


@pytest.mark.parametrize("kind", ["rt", "copy"])
def test_a_card_without_known_fees_says_before_fees(cards, monkeypatch, kind):
    name = {"rt": "build_round_trip_card_data", "copy": "build_copy_trade_card_data"}[kind]
    monkeypatch.setattr(pnl_card_builder, name, lambda *_a: {**CARD, "fees": None})
    asyncio.run(_steps(cards.tap(f"portfolio:share_pnl:{kind}:7")))
    (_data, caption, buttons), = cards.cards
    assert "before fees" in caption and "in fees" not in caption and "portfolio:share_pnl:vp:8" not in buttons


@pytest.mark.parametrize("data", ["portfolio:share_pnl:61", "portfolio:share_pnl"])
def test_the_card_of_a_run_says_how_it_ended(cards, data):
    asyncio.run(_steps(cards.tap(data)))
    (_data, caption, _buttons), = cards.cards
    assert "−$5.08" in caption and "$1.20" in caption and "stop loss reached" in caption


def test_the_result_of_delta_neutral_is_the_one_on_its_card(cards, monkeypatch):
    monkeypatch.setattr(pnl_card_builder, "build_type_b_card_data", lambda *_a: {**RUN, "strategy": "dn", "pnl": 7.5})
    asyncio.run(_steps(cards.tap("portfolio:share_pnl:61")))
    assert "+$7.50 after $1.20" in cards.cards[0][1]


@pytest.mark.parametrize("data, answer", [
    ("portfolio:share_pnl:vp:7", {"unsupported": True}), ("portfolio:share_pnl:vp:7", RuntimeError("db down")),
    ("portfolio:share_pnl:vp:x", None), ("portfolio:share_pnl:what", None), ("portfolio:share_pnl:61", {**RUN, "run": None})])
def test_a_card_that_cannot_be_made_is_said(cards, monkeypatch, data, answer):
    def build(*_a):
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    monkeypatch.setattr(pnl_card_builder, "build_venue_position_card_data", build)
    monkeypatch.setattr(pnl_card_builder, "build_type_b_card_data", build)
    asyncio.run(_steps(cards.tap(data)))
    assert not cards.cards and "not available" in _last(cards)


def test_close_this_card_takes_it_out_of_the_chat(app, monkeypatch):
    from telegram.error import BadRequest

    gone = []

    async def delete(self):
        gone.append(self.message_id)
        if len(gone) > 1:
            raise BadRequest("Message can't be deleted for everyone")

    monkeypatch.setattr(rig._Message, "delete", delete, raising=False)
    asyncio.run(_steps(app.tap("x:res:hide")))
    assert gone and not app.screen.events
    asyncio.run(_steps(app.tap("x:res:hide")))
    assert app.screen.events == [("", None)], "too old to delete: only its buttons go"


# ── cancel ──────────────────────────────────────────────────────

def _tag_orders(monkeypatch, **owners):
    """digest part -> source, as order_intents has them."""
    rows = [{"digest": "0x" + part[1:] * 32, "source": source,
             "session": "9" if source == "strategy" else None} for part, source in owners.items()]
    monkeypatch.setattr(open_now, "query_all", lambda *_a, **_k: rows)


def test_cancel_all_leaves_the_orders_of_the_bot(app, monkeypatch):
    app.orders[TESTNET].append({**app.orders[TESTNET][0], "digest": "0x" + "5e" * 32})
    _running(app)
    _tag_orders(monkeypatch, d1a="manual", d4d="manual", d5e="strategy")
    asyncio.run(_steps(app.tap("portfolio:orders")))
    assert "Market Maker has its own orders: 1." in _last(app).replace("<b>", "").replace("</b>", "")
    asyncio.run(_steps(lambda: app.tap(app.button("portfolio:cancel_all_confirm")), lambda: app.tap(app.button(CANCEL))))
    sent, = app.venue.calls
    assert sorted(d[2:4] for d in sent[2]["digests"]) == ["1a", "4d"]
    assert "You have no open orders" in _last(app)
    app.venue.calls.clear()
    asyncio.run(_steps(app.tap("portfolio:cancel_order:d:" + "5e" * 8 + ":testnet")))
    assert not app.venue.calls, "an order of the bot is not the user's to cancel here"


def test_cancel_all_shows_the_list_again_when_it_changed(app):
    asyncio.run(_steps(app.tap(f"portfolio:cancel_all_confirm:{TESTNET}")))
    old = app.button(CANCEL)
    app.orders[TESTNET].append({**app.orders[TESTNET][0], "digest": "0x" + "5e" * 32})
    asyncio.run(_steps(app.tap(old)))
    assert not app.venue.calls and app.button(CANCEL) != old


def test_a_double_tap_cancels_once(app):
    asyncio.run(_steps(app.tap(f"portfolio:cancel_all_confirm:{TESTNET}")))
    data = app.button(CANCEL)

    async def twice():
        await asyncio.gather(app.tap(data), app.tap(data))

    asyncio.run(_steps(twice()))
    assert len(app.venue.calls) == 1


@pytest.mark.parametrize("failure", ["refused", "lost"])
def test_a_cancel_that_is_not_confirmed_is_said_so(app, monkeypatch, failure):
    async def cancel(self, **_k):
        if failure == "lost":
            raise TimeoutError
        return {"success": False}

    monkeypatch.setattr(rig._SigningClient, "cancel_orders", cancel)
    asyncio.run(_steps(app.tap(f"portfolio:cancel_all_confirm:{TESTNET}"), lambda: app.tap(app.button(CANCEL))))
    assert "did not confirm the cancel" in _last(app) and "no open orders" not in _last(app).lower()


def test_nothing_is_cancelled_when_the_orders_cannot_be_read(app, monkeypatch):
    asyncio.run(_steps(app.tap(f"portfolio:cancel_all_confirm:{TESTNET}")))

    async def _no_answer(*_a, **_k):
        raise RuntimeError("nado down")

    rig._swap(monkeypatch, nado_sync, "sync_user", _no_answer)
    for data in (app.button(CANCEL), "portfolio:cancel_order:d:" + "1a" * 8 + ":testnet"):
        asyncio.run(_steps(app.tap(data)))
        assert not app.venue.calls and "no open orders" not in _last(app).lower()


# ── close all ───────────────────────────────────────────────────

def _review(app) -> str:
    asyncio.run(_steps(app.tap(f"portfolio:close_all_confirm:{TESTNET}")))
    return app.button(CLOSE)


def test_close_all_stops_what_trades_before_it_closes(app):
    _running(app, copies=[{"mirror_id": 5, "net_pnl": 2, "open_positions": 1, "paused": False}], plans=[{"plan": None}])
    _closes(app, _closed_all(app))
    yes = _review(app)
    assert "Market Maker" in _last(app) and "Copy trading" in _last(app)
    mark = app.screen.mark()
    asyncio.run(_steps(app.tap(yes)))
    assert app.calls == ["bot", "copy 5", f"plans {TESTNET}", f"positions {TESTNET}"]
    shown = app.screen.texts(mark)
    assert "Closing" in shown[0] and "Closing" not in shown[-1], shown
    assert not app.orders[TESTNET], "the orders that were left are cancelled too"


def test_what_is_not_confirmed_is_named(app):
    _running(app, stops=False)
    _closes(app, lambda: {"success": False, "error": "timeout"})
    asyncio.run(_steps(app.tap(_review(app))))
    assert "BTC" in _last(app) and "Market Maker" in _last(app) and "confirm" in _last(app).lower()
    assert CHECK + "t" in _codes(app)


def test_a_close_that_raises_ends_in_a_result_and_check_again_only_reads(app):
    def lost():
        raise TimeoutError

    _closes(app, lost)
    asyncio.run(_steps(app.tap(_review(app))))
    assert "confirm" in _last(app).lower()
    app.calls.clear()
    app.venue.calls.clear()
    app.positions[TESTNET] = []
    app.orders[TESTNET] = []
    asyncio.run(_steps(app.tap(CHECK + "t")))
    assert not app.calls and not app.venue.calls
    assert "confirm" not in _last(app).lower()


def test_the_fills_of_a_bot_on_the_same_market_do_not_make_the_button_old(app, monkeypatch):
    _running(app)
    _closes(app, _closed_all(app))
    others = iter([0.004, 0.004, 0.005, 0.005, 0.006, 0.006])
    monkeypatch.setattr("src.nadobro.trading.live_session.others_base", lambda *_a, **_k: next(others, 0.006))
    asyncio.run(app.tap(_review(app)))
    assert f"positions {TESTNET}" in app.calls


def test_plans_that_cannot_be_read_are_not_called_none(app, monkeypatch):
    def _down(*_a, **_k):
        raise RuntimeError("db down")

    rig._swap(monkeypatch, desk_store, "list_active_plans", _down)
    assert _review(app).endswith("unknown")


@pytest.mark.parametrize("change", ["position", "bot"])
def test_close_all_is_asked_again_when_something_else_is_open(app, change):
    _closes(app, _closed_all(app))
    yes = _review(app)
    if change == "position":
        app.positions[TESTNET].append(dict(app.positions[MAINNET][0]))
    else:
        _running(app)
    asyncio.run(_steps(app.tap(yes)))
    assert not app.calls and not app.venue.calls and app.button(CLOSE) != yes


def test_a_second_tap_shows_the_close_that_runs_and_sends_nothing(app):
    _closes(app, _closed_all(app))
    yes = _review(app)

    async def twice():
        await asyncio.gather(app.tap(yes), app.tap(yes, message_id=77))

    asyncio.run(_steps(twice()))
    assert app.calls == [f"positions {TESTNET}"]
    mark = app.screen.mark()
    asyncio.run(_steps(app.tap(yes)))
    assert app.calls == [f"positions {TESTNET}"], "nothing is open any more, so the old button closes nothing"
    assert "nothing to close" in " ".join(app.screen.texts(mark))


def test_what_cannot_be_read_can_still_be_closed(app, monkeypatch):
    """The review says that it closes everything, also what it cannot list."""
    async def _no_answer(*_a, **_k):
        raise RuntimeError("nado down")

    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: None)
    rig._swap(monkeypatch, nado_sync, "sync_user", _no_answer)
    _closes(app, lambda: {"success": False, "error": "nado down"})
    yes = _review(app)
    assert yes.endswith("unknown")
    asyncio.run(_steps(app.tap(yes)))
    assert app.calls == [f"positions {TESTNET}"]
    assert app.button(CLOSE) == yes, "nothing was read, so it is asked again and not called closed"


def test_the_result_finds_a_user_who_went_elsewhere(app, monkeypatch):
    sent = []

    async def reply_text(self, text, **kwargs):
        sent.append(text)
        return self

    async def scenario():
        started = asyncio.Event()

        async def _sync(_uid, *, network, **_k):
            started.set()
            await gate.wait()
            return app.snapshot(network)

        gate = asyncio.Event()
        rig._swap(monkeypatch, nado_sync, "sync_user", _sync)
        closing = asyncio.ensure_future(app.tap(yes))
        await started.wait()
        away = asyncio.ensure_future(app.tap("nav:main", message_id=909))
        while pages._tap_number(UID) == number:
            await asyncio.sleep(0)
        gate.set()
        monkeypatch.setattr(rig._Message, "reply_text", reply_text)
        await asyncio.gather(closing, away)

    _closes(app, _closed_all(app))
    yes = _review(app)
    number = pages._tap_number(UID) + 1
    asyncio.run(scenario())
    assert app.calls and any("BTC" in text for text in sent)


@pytest.mark.parametrize("data", ["x:pf:closecheck:m", "x:pf:closeall:m:unknown", "x:pf:cancelall:m:0", "x:pf:closeall:z:1"])
def test_a_button_of_another_network_reads_and_sends_nothing(app, monkeypatch, data):
    async def _read(*_a, **_k):
        pytest.fail("read for the wrong network")

    rig._swap(monkeypatch, nado_sync, "sync_user", _read)
    _closes(app, _closed_all(app))
    asyncio.run(app.tap(data))
    assert not app.calls and not app.venue.calls and "nothing was sent" in _last(app).lower()


def test_typed_close_all_opens_the_review_also_while_trading_is_paused(app, monkeypatch):
    from src.nadobro.users import admin_service

    rig._swap(monkeypatch, admin_service, "is_trading_paused", lambda *_a, **_k: True)
    _closes(app, _closed_all(app))
    asyncio.run(_steps(app.say("close all"), app.say("confirm")))
    assert not app.calls
    asyncio.run(_steps(app.tap(app.button(CLOSE))))
    assert app.calls == [f"positions {TESTNET}"]


def test_the_menu_keyboard_leaves_a_waiting_question(app):
    app.ctx.user_data["pending_trade"] = {"x": 1}
    asyncio.run(_steps(app.say("📁 Portfolio")))
    assert "pending_trade" not in app.ctx.user_data


# ── what a slow Nado must not do ────────────────────────────────

def _slow_sync(app, monkeypatch, gate):
    """Nado answers when ``gate`` opens; until then only what the bot remembers is there."""
    async def _slow(_uid, *, network, **_k):
        await gate.wait()
        return app.snapshot(network)

    rig._swap(monkeypatch, nado_sync, "sync_user", _slow)


async def _tap_only(app, data, message_id=rig.CARD_MSG):
    """A tap without waiting for what goes on after it."""
    query = rig._Query(app.screen, data, message_id=message_id)
    await rig.callbacks.handle_callback(NS(callback_query=query, effective_user=query.from_user), app.ctx)


async def _finish(gate):
    gate.set()
    while jobs := [t for t in asyncio.all_tasks() if t.get_name().startswith(("close-all", "portfolio-"))]:
        await asyncio.gather(*jobs)


@pytest.mark.parametrize("data", ["x:pf:closecheck:t", "portfolio:cancel_order:d:" + "1a" * 8 + ":testnet"])
def test_the_next_tap_does_not_wait_for_nado(app, monkeypatch, data):
    async def scenario():
        gate = asyncio.Event()
        _slow_sync(app, monkeypatch, gate)
        await asyncio.wait_for(_tap_only(app, data), 2)
        await _finish(gate)

    asyncio.run(scenario())


def test_a_refresh_of_the_other_network_does_not_answer_for_this_one(app, monkeypatch):
    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: None)

    async def scenario():
        gate = asyncio.Event()
        _slow_sync(app, monkeypatch, gate)
        await _tap_only(app, "portfolio:view")
        app.flip_elsewhere(MAINNET)
        await _tap_only(app, "portfolio:view")
        await _finish(gate)

    asyncio.run(scenario())
    assert "Mainnet" in _last(app) and "Testnet" not in _last(app) and "$500" in _last(app)


def test_the_message_that_was_tapped_last_gets_the_fresh_figures(app, monkeypatch):
    edited = []

    async def edit(self, text, **_k):
        edited.append((self.message.message_id, text))

    monkeypatch.setattr(rig._Query, "edit_message_text", edit)
    rig._swap(monkeypatch, nado_sync, "get_cached_snapshot", lambda *_a, **_k: None)

    async def scenario():
        gate = asyncio.Event()
        _slow_sync(app, monkeypatch, gate)
        await _tap_only(app, "portfolio:view", message_id=1)
        await _tap_only(app, "portfolio:view", message_id=2)
        await _finish(gate)

    asyncio.run(scenario())
    assert [m for m, text in edited if "$500" in text] == [2]


def test_a_read_that_hangs_does_not_block_the_next_close(app, monkeypatch):
    from src.nadobro.portfolio import clearing

    yes = _review(app)
    monkeypatch.setattr(clearing, "READ_TIMEOUT_SECONDS", 0.01)

    async def scenario():
        _slow_sync(app, monkeypatch, asyncio.Event())
        await asyncio.wait_for(app.tap(yes), 2)

    asyncio.run(scenario())
    assert not pages._closing and not app.venue.calls and app.button(CLOSE).endswith("unknown")


def test_without_an_account_nothing_is_loading(app, monkeypatch):
    monkeypatch.setattr(rig.user_service, "_get_cached_user", lambda _tid: rig.UserRow({
        "telegram_id": UID, "network_mode": TESTNET, "main_address": None, "language": "en"}))
    for data in ("portfolio:view", "portfolio:orders", f"portfolio:close_all_confirm:{TESTNET}"):
        asyncio.run(_steps(app.tap(data)))
        assert "No Nado account is connected" in _last(app) and "wallet:view" in _codes(app)


def test_a_list_that_nado_did_not_confirm_is_asked_again_and_can_then_be_closed(app, monkeypatch):
    """A failed read keeps the last known list. It is not a fresh one."""
    _closes(app, _closed_all(app))
    yes = _review(app)

    async def _kept(_uid, *, network, **_k):
        return {**app.snapshot(network), "stale": True}

    rig._swap(monkeypatch, nado_sync, "sync_user", _kept)
    asyncio.run(_steps(app.tap(yes)))
    assert not app.calls and "BTC" in _last(app) and "may not be complete" in _last(app)
    asyncio.run(_steps(lambda: app.tap(app.button(CLOSE))))
    assert app.calls == [f"positions {TESTNET}"]
