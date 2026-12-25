"""Home, the running bot and Stop, tapped and typed the way a user does it."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from _daily_rig import NET, UID, Message, buttons, daily  # noqa: F401
from _life_rig import OTHER_WALLET
from telegram.error import TimedOut

from src.nadobro.handlers import account
from src.nadobro.screens import kit
from src.nadobro.strategy import pending_cleanup

STOP = "x:run:stopnow:m:1:0.0012"


def words(shown) -> str:
    return shown[1].replace("<b>", "").replace("</b>", "")


def old_trigger(pid, amount, when):
    return {"is_trigger": True, "order": {"product_id": pid, "order": {"amount": amount}, "trigger": {
        "price_trigger": {"price_requirement": {when: "1"}}}}}


# ── Home ────────────────────────────────────────────────────────

@pytest.mark.parametrize("button", ["nav:main", "nav:refresh", "x:home", "cancel_trade", "x:home:nonsense"])
def test_home_shows_the_balance_and_the_bot_with_its_result(daily, button):  # noqa: F811
    daily.bot(sl_pct=5.0)
    daily.holds(0.0012)
    daily.tap(button)
    text = words(daily.log[-1])
    # Home names the stop loss only when there is none or it is reached; the distance is on the bot card.
    assert "$1,204.12" in text and "Market Maker, BTC Grid  +$1.42 after fees" in text
    assert "no stop loss" not in text and "stop loss reached" not in text
    assert buttons(daily.log[-1][2])["Stop bot"] == "x:run:stop:m"


def test_start_and_the_home_key_open_home_for_a_connected_user(daily, monkeypatch):  # noqa: F811
    from src.nadobro.handlers import commands, messages
    from types import SimpleNamespace

    monkeypatch.setattr(commands, "get_or_create_user", lambda *_a, **_k: (daily.user, False, None))
    monkeypatch.setattr("src.nadobro.handlers.state_reset.clear_pending_user_state", lambda *_a: None)
    monkeypatch.setattr(messages, "leave_strategy_prompt", daily._nothing)
    assert "$1,204.12" in words(daily.type("/start")[0])
    update = SimpleNamespace(message=daily.message)
    asyncio.run(messages._dispatch_reply_button(update, daily.context, UID, "nav:main", "Home"))
    assert daily.log[-1][0] == "new" and "$1,204.12" in words(daily.log[-1])


def test_home_without_a_bot(daily):  # noqa: F811
    text = words(daily.tap("nav:main")[-1])
    assert "$1,204.12 free" in text and "No positions. No bot running." in text


def test_home_before_the_account_was_read_says_loading_and_no_zero(daily):  # noqa: F811
    daily.snapshot.clear()
    daily.sync_error = RuntimeError("throttled")
    text = words(daily.tap("nav:main")[-1])
    assert "loading" in text and "$0.00" not in text and "No positions" not in text


def test_a_user_who_is_not_connected_goes_on_connecting(daily):  # noqa: F811
    daily.user.linked_signer_address = None
    assert "not connected yet" in words(daily.tap("nav:main")[-1]) and not daily.synced


@pytest.mark.parametrize("button", ["nav:main", "strategy:status", "x:home:issue:m", "mm:fills", "x:run:sl:m:1:0"])
def test_when_the_records_cannot_be_read_nobody_says_that_no_bot_runs(daily, monkeypatch, button):  # noqa: F811
    monkeypatch.setattr(account, "read_facts", lambda _u: 1 / 0)
    text = words(daily.tap(button)[-1])
    assert "could not be read" in text and "No bot" not in text and not daily.engine_stops


def test_a_balance_that_was_never_read_is_not_zero(daily):  # noqa: F811
    daily.snapshot.update(positions_unknown=True, summary={}, equity={"total": 0}, spot_balances={})
    daily.sync_error = RuntimeError("throttled")
    text = words(daily.tap("nav:main")[0])
    assert "$0.00" not in text and "loading" in text and daily.synced == 1


def test_the_position_of_a_run_that_just_ended_is_not_shown_as_the_users_own(daily):  # noqa: F811
    """The account was read before the run ended, so it may still show what the run has closed since."""
    state = daily.bot()
    daily.holds(0.5)
    daily.read_at(8)
    daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
    daily.sessions[1].update(status="stopped", stop_reason="sl_hit", stopped_at=datetime.now(timezone.utc).isoformat())
    daily.venue.pos = {}
    first, second = daily.tap("nav:main")
    assert "BTC" not in words(first) and "No positions" not in words(first)
    assert "No positions." in words(second)


def test_home_lists_only_the_users_own_part(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    daily.copies = [{"mirror_id": 3, "network": NET, "open_positions": 1, "paused": False, "stop_requested": False,
                     "wallet": "0x" + "12" * 20, "net_pnl": 3.0, "total_allocated_usd": 500.0,
                     "cumulative_stop_loss_pct": 50.0}]
    daily.copied = [{"product_id": 4, "side": "long", "size": 2.0}]
    daily.snapshot["positions"] = [daily.position(2, 0.5), daily.position(4, 3.0, 9.0)]
    daily.venue.pos = {2: 0.5, 4: 3.0}
    daily.snapshot["open_orders"] = daily.venue.orders = [old_trigger(4, "-1", "oracle_price_below")]
    now = asyncio.run(account.load(UID))
    assert now.sizes == {"ETH": 1.0}
    # Nado shows one result for the bot's, the copy's and the user's part together.
    assert [(p.coin, p.long, p.result, p.has_stop) for p in now.positions] == [("ETH", True, None, True)]
    assert [(c.result, c.stop_loss) for c in now.copies] == [(3.0, 250.0)]


def test_positions_are_unknown_while_the_part_of_the_bot_is(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    daily.snap.update(position_unknown=True, session_pnl_net=0.0)
    now = asyncio.run(account.load(UID))
    assert now.positions is None and now.bot.result is None and now.bot.size is None


@pytest.mark.parametrize("orders, unread, has_stop", [
    ([], False, False), ([], True, None),
    ([old_trigger(2, "-1", "oracle_price_below")], False, True),        # sells when it falls: a stop
    ([old_trigger(2, "-1", "oracle_price_above")], False, False),       # sells when it rises: a take profit
    ([old_trigger(4, "-1", "oracle_price_below")], False, False),       # another market
    ([{"is_trigger": True}], False, None),
])
def test_a_missing_stop_loss_is_only_said_when_it_was_checked(daily, orders, unread, has_stop):  # noqa: F811
    daily.snapshot.update(positions=[daily.position(2, 1.0)], open_orders=orders, trigger_orders_unknown=unread)
    assert asyncio.run(account.load(UID)).positions[0].has_stop is has_stop


# ── the refresh behind a tap ────────────────────────────────────

def test_old_figures_are_shown_at_once_and_drawn_again_when_nado_answers(daily):  # noqa: F811
    daily.read_at(300)
    first, second = daily.tap("nav:main")
    assert "Waiting for Nado" not in words(second) and daily.synced == 1
    assert first[0] == second[0] == "edit"


def test_nothing_is_drawn_over_the_next_screen(daily):  # noqa: F811
    from src.nadobro.handlers import callbacks

    daily.read_at(300)
    daily.sync_hook = lambda: callbacks._CB_SEQ.update({UID: 99})
    assert len(daily.tap("nav:main")) == 1


def test_a_refresh_that_fails_keeps_the_figures_and_their_time(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.snap["position_synced_ts"] = time.time() - 600
    daily.sync_error = asyncio.TimeoutError()
    text = words(daily.tap("strategy:status")[-1])
    assert "Waiting for Nado" in text and "+$1.42" in text


# ── the bot card ────────────────────────────────────────────────

@pytest.mark.parametrize("way", ["strategy:status", "status:refresh", "mm:status:refresh", "/status", "/mm_status", "/mm_fills",
                                 "x:run"])
@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_every_way_to_the_running_bot_shows_the_result_the_stop_loss_judges(daily, way, strategy):  # noqa: F811
    daily.bot(strategy, sl_pct=5.0)
    daily.holds(-0.0012, pnl=-2.5)
    shown = (daily.type if way[0] == "/" else daily.tap)(way)
    text = words(shown[-1])
    # The drawing carries the distance: the dot is half way between the stop loss and zero.
    assert text.startswith("−$2.50 after fees") and str(kit.stop_line(-2.5, 5.0)) in text and "−$5.00 " in text
    assert "Holding  0.0012 BTC short" in text and "running 3h 12m" in text
    assert buttons(shown[-1][2])["Trades"] == "mm:fills"


def test_the_card_is_about_the_run_in_the_records_of_the_bot(daily):  # noqa: F811
    daily.bot(session=7)
    daily.sessions[9] = {**daily.sessions[7], "id": 9, "product_id": 4}      # a newer one still marked running
    now = asyncio.run(account.load(UID))
    assert now.bot.run_id == now.facts.session["id"] == 7


def test_a_failing_edit_does_not_lose_the_result(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.fills = 0
    draw, calls = daily.message.edit_text, []

    async def edit(*a, **k):
        calls.append(a)
        if len(calls) > 1:
            raise TimedOut()
        return await draw(*a, **k)

    monkeypatch.setattr(daily.message, "edit_text", edit)
    shown = daily.tap(STOP)      # drives edit() through asyncio.run()
    assert shown[-1][0] == "new" and "Nothing was traded" in words(shown[-1])


def test_the_stop_loss_in_dollars_is_a_percentage_of_the_margin_of_this_run(daily):  # noqa: F811
    daily.bot(run_margin_usd=200.0)
    daily.settings = {"sl_pct": 7.0, "notional_usd": 900.0}      # edited for the next run
    assert asyncio.run(account.load(UID)).bot.stop_loss == pytest.approx(14)
    for profit in (0.0, 5.0):      # without one the bot's own limit ends it
        daily.settings = {"sl_pct": 0.0, "tp_pct": profit}
        assert asyncio.run(account.load(UID)).bot.stop_loss == pytest.approx(20)


@pytest.mark.parametrize("strategy, reason, says", [
    ("mid", "expansion", "swings too widely"), ("rgrid", "venue_rejected_triggers", "not accepting"),
    ("rgrid", "venue_cancel_pending", "not cancelled yet"), ("rgrid", "venue_foreign_position", "Another BTC position is open"),
    ("grid", "stop_budget_too_tight", "Fees alone would reach the stop loss"), ("mid", "mystery", "No new orders right now"),
])
def test_a_bot_that_waits_says_why(daily, strategy, reason, says):  # noqa: F811
    daily.bot(strategy, mm_gate_verdict="PAUSE", mm_gate_reason=reason, mm_gate_since_ts=time.time() - 240)
    text = words(daily.tap("strategy:status")[-1])
    assert says in text and ", waiting 4m" in text and "running" not in text


def test_a_bot_that_quotes_is_running_and_a_fresh_one_is_starting(daily):  # noqa: F811
    daily.bot("mid", mm_gate_verdict="QUOTE")
    text = words(daily.tap("strategy:status")[-1])
    assert "BTC Mid, running 3h 12m" in text and "waiting" not in text
    daily.bot("mid", last_run_ts=0.0, started_at=datetime.now(timezone.utc).isoformat())
    assert "Placing the first orders" in words(daily.tap("strategy:status")[-1])


@pytest.mark.parametrize("state", [{"last_run_ts": time.time() - 900}, {"last_run_ts": 0.0}])
def test_a_bot_whose_cycles_do_not_come_is_not_called_running(daily, state):  # noqa: F811
    daily.bot(mm_gate_verdict="QUOTE", mm_gate_reason="venue_cancel_pending", interval_seconds=60, **state)
    text = words(daily.tap("strategy:status")[-1])
    assert "No new orders right now" in text and "BTC Grid, waiting" in text and "running" not in text
    assert "🟡 Market Maker, BTC Grid, waiting" in words(daily.tap("nav:main")[-1])


@pytest.mark.parametrize("first_cycle_done", [True, False])
def test_volume_without_a_price_waits_since_its_last_cycle_or_its_start(daily, monkeypatch, first_cycle_done):  # noqa: F811
    monkeypatch.setattr("src.nadobro.config.get_spot_product_id", lambda *_a, **_k: 1)
    ago = datetime.fromtimestamp(time.time() - 600, timezone.utc).isoformat()
    daily.bot("vol", "KBTC", last_error="Could not fetch market price", started_at=ago,
              last_run_ts=time.time() - 240 if first_cycle_done else 0.0)
    assert f"BTC Volume, waiting {'4m' if first_cycle_done else '10m'}" in words(daily.tap("strategy:status")[-1])


def test_without_a_bot_its_card_is_home(daily):  # noqa: F811
    assert "No bot running" in words(daily.tap("strategy:status")[-1])


def test_volume_and_delta_neutral_have_their_own_cards(daily, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.nadobro.config.get_spot_product_id", lambda *_a, **_k: 1)
    daily.bot("vol", "KBTC", sl_pct=10.0, target_volume_usd=5000.0)
    daily.snap.update(net_base=0.5, position_value=50.0, session_pnl_net=-2.0, volume=2000.0)
    text = words(daily.tap("strategy:status")[-1])
    assert "$2,000 traded for $2.00" in text and "0.5 BTC" in text and "−$10.00" in text
    daily.settings = {}
    account._figures.clear()
    daily.snap["position_unknown"] = True      # no price: what it holds has no value, so there is no result
    assert "loading" in words(daily.tap("strategy:status")[-1])

    monkeypatch.setattr("src.nadobro.trading.live_session.get_dn_run_result", lambda *_a, **_k: {
        "legs": [(2.0, 200.0), (-2.0, -200.0)], "session_pnl_net": 5.72, "volume": 800.0, "position_value": 400.0,
        "last_fill_at": time.time() - 60})
    daily.bot("dn", "BTC", dn_hold_seconds=3630)
    daily.sessions[1]["total_funding_paid"] = -0.3
    text = words(daily.tap("strategy:status")[-1])
    assert "+$5.72" in text and "+$0.30" in text and "59m" in text


def test_trades_opens_the_fills_of_this_run(daily, monkeypatch):  # noqa: F811
    from src.nadobro.handlers import portfolio_handler

    pages = AsyncMock()
    monkeypatch.setattr(portfolio_handler, "_handle_portfolio", pages)
    assert "No bot running" in words(daily.tap("mm:fills")[-1])
    daily.bot(session=7)
    daily.tap("mm:fills")
    assert pages.await_args.args[1] == "portfolio:session_trades:7:0"


# ── the stop loss of the running bot ────────────────────────────

@pytest.mark.parametrize("strategy", ["grid", "rgrid"])
def test_the_stop_loss_is_set_by_tap_and_by_text(daily, strategy):  # noqa: F811
    daily.bot(strategy, sl_pct=5.0)
    daily.holds(0.0012)
    page = daily.tap("x:run:sl:m:1")[-1]
    assert words(page).startswith("Stop loss\n5% of your $100 margin is −$5.00") and "type 0.1 to 100" in words(page)
    assert buttons(page[2])["2%"] == "x:run:sl:m:1:2"
    daily.type("7,5%")
    assert daily.taken and daily.sets == {"stop_pct": 7.5}
    assert str(kit.stop_line(1.42, 7.5)) in words(daily.log[-1]) and "−$7.50 " in words(daily.log[-1])
    daily.tap("x:run:sl:m:1:2")
    assert daily.sets == {"stop_pct": 2}


def test_only_a_number_is_an_answer_and_only_a_possible_one_is_saved(daily):  # noqa: F811
    daily.bot("grid")
    daily.tap("x:run:sl:m:1")
    daily.type("long btc 100")
    assert daily.taken is False
    daily.type("400")
    assert daily.taken and not daily.sets and "type 0.1 to 100" in words(daily.log[-1])


@pytest.mark.parametrize("strategy", ["grid", "mid", "rgrid", "dgrid"])
def test_the_stop_loss_can_be_turned_off(daily, strategy):  # noqa: F811
    daily.bot(strategy)
    page = daily.tap("x:run:sl:m:1")[-1]
    assert buttons(page[2])["No stop loss"] == "x:run:sl:m:1:0"
    # The bot runs, so the page says that a change reaches it at once.
    assert "\nApplies to your running bot now.\n" in words(page)
    daily.tap("x:run:sl:m:1:0")
    # The bot's own limit still ends it, so the card names that one.
    assert daily.sets == {"stop_pct": 0} and "−$10.00 " in words(daily.log[-1]) and "No stop loss" not in words(daily.log[-1])


@pytest.mark.parametrize("button", ["x:run:sl:t:1:2", "x:run:sl:m:9:2"])
def test_a_stop_loss_button_of_another_network_or_run_changes_nothing(daily, button):  # noqa: F811
    daily.bot("grid")
    daily.tap(button)
    assert not daily.sets and "BTC Grid" in words(daily.log[-1])


# ── Stop ────────────────────────────────────────────────────────

@pytest.mark.parametrize("way", ["x:run:stop:m", "x:run:stop:t", "strategy:stop", "status:stop", "/stop"])
def test_every_old_and_new_stop_button_asks_first(daily, way):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    shown = (daily.type if way[0] == "/" else daily.tap)(way)[-1]
    text = words(shown)
    assert "Stop Market Maker?" in text and "0.0012 BTC" in text and "after fees" in text
    assert buttons(shown[2])["Stop and close"] == STOP
    assert daily.running and not daily.venue.closes and not daily.engine_stops


def test_the_check_names_what_stays_open(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    daily.snap["foreign_size"] = 0.25
    daily.snapshot["positions"] = [daily.position(2, 0.75), daily.position(4, 1.0)]
    daily.venue.pos = {2: 0.75, 4: 1.0}
    text = words(daily.tap("x:run:stop:m")[-1])
    # The review says only what the stop touches: the ETH position is not written.
    assert "Cancels  all BTC orders, yours too" in text and "Closes  0.5 BTC" in text
    assert "Stays open  your 0.25 BTC long" in text and "ETH" not in text


def test_stop_says_stopping_at_once_and_then_brings_the_result_with_its_card(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    shown = daily.tap(STOP)
    assert [how for how, *_ in shown] == ["edit", "photo", "deleted"]
    assert "Closing 0.0012 BTC" in words(shown[0])
    text = words(shown[1])
    # The caption under the card: the result after fees and what ended. The fees are printed on the card.
    assert text == "+$1.42 after fees\nBTC Grid stopped by you"
    assert not daily.running and [(p, s) for p, s, _r in daily.venue.closes] == [(2, 0.0012)]


def _nothing_stored(daily):
    """An order has just filled: Nado has the position, the saved records do not."""
    daily.holds(0.02)
    daily.snap.update(net_base=0.0, position_value=0.0, session_pnl_net=-0.07, position_synced_ts=0.0, open_orders=0)
    daily.snapshot["positions"] = []
    daily.read_at(20)


def test_a_position_that_only_the_fills_show_yet_is_not_called_nothing(daily):  # noqa: F811
    """"Holding nothing" and "Closes nothing, it holds no BTC" were said about a bot with a position."""
    daily.bot()
    _nothing_stored(daily)
    daily.sync_error = TimeoutError()
    for button in ("strategy:status", "x:run:stop:m"):
        for shown in daily.tap(button):
            text = words(shown)
            assert ("loading" in text or "not known" in text) and "nothing" not in text and "holds no" not in text and "0.07" not in text


def test_a_bot_that_has_not_filled_yet_holds_nothing(daily):  # noqa: F811
    daily.bot()
    _nothing_stored(daily)
    daily.legs = {}
    assert "Holding nothing" in " ".join(words(daily.tap("strategy:status")[0]).split())


def test_the_result_says_what_the_stop_closed_and_not_what_the_check_knew(daily, monkeypatch):  # noqa: F811
    from src.nadobro.handlers.taps import endings

    told, draw = [], endings.screens.bot_result
    monkeypatch.setattr(endings.screens, "bot_result", lambda **facts: (told.append(facts), draw(**facts))[1])
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    daily.snap.update(net_base=0.0, position_value=0.0)      # the check is from before the fill
    shown = daily.tap(STOP)[-2]
    # The caption no longer says it in words, so the proof is what the result screen is told.
    assert shown[0] == "photo" and "stopped by you" in words(shown) and [facts["held"] for facts in told] == [True]


def test_a_stop_is_not_refused_because_the_size_moved(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.02)
    daily.closes()
    daily.tap(STOP)
    assert not daily.running and [s for _p, s, _r in daily.venue.closes] == [0.02]


@pytest.mark.parametrize("button", ["x:run:stopnow:t:1:0.0012", "x:run:stopnow:m:8:0.0012", "x:run:stopnow:m:0:0.0012"])
def test_a_stop_button_of_another_network_or_run_stops_nothing(daily, button):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    shown = daily.tap(button)[-1]
    assert daily.running and not daily.venue.closes and "Stop Market Maker?" in words(shown)
    assert buttons(shown[2])["Stop and close"] == STOP, "the check is drawn again for the bot that runs"


def test_a_second_tap_sends_nothing_and_the_result_still_takes_the_message(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    calls, stop = [], daily.br.stop_user_bot

    def slow(*a, **k):
        calls.append(a)
        time.sleep(0.2)
        return stop(*a, **k)

    monkeypatch.setattr(daily.br, "stop_user_bot", slow)
    shown = daily.tap(STOP, STOP)
    assert len(calls) == 1 and [how for how, *_ in shown] == ["edit", "edit", "photo", "deleted"]


def test_the_result_does_not_wipe_the_screen_the_user_went_on_to(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    stop = daily.br.stop_user_bot
    monkeypatch.setattr(daily.br, "stop_user_bot", lambda *a, **k: (time.sleep(0.2), stop(*a, **k))[1])
    shown = daily.tap(STOP, "nav:main")
    assert [how for how, *_ in shown].count("photo") == 1 and "deleted" not in [how for how, *_ in shown]


def test_a_stop_that_did_not_go_through_says_that_the_bot_still_runs(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    monkeypatch.setattr(daily.br, "stop_user_bot", lambda *_a, **_k: 1 / 0)
    shown = daily.tap(STOP)[-1]
    assert daily.running and "Market Maker is still running" in words(shown) and "has stopped" not in words(shown)
    assert buttons(shown[2])["Stop bot"] == "x:run:stop:m"


@pytest.mark.parametrize("strategy", ["grid", "vol", "dn"])
def test_a_stop_needs_only_the_records_of_the_bot(daily, monkeypatch, strategy):  # noqa: F811
    """Copies, settings or an odd row of the account may not stand between the user and Stop."""
    daily.bot(strategy)
    monkeypatch.setattr("src.nadobro.trading.copy_service.get_user_copies", lambda *_a, **_k: 1 / 0)
    asked = []
    monkeypatch.setattr(daily.br, "stop_user_bot", lambda *a, **_k: (asked.append(a), (False, "?"))[1])
    review = daily.tap("strategy:stop")[-1]
    red = next(b for row in review[2].inline_keyboard for b in row if b.callback_data.startswith("x:"))
    assert not asked
    daily.tap(red.callback_data)
    assert len(asked) == 1


def test_a_stop_whose_progress_cannot_be_drawn_is_not_called_an_error(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    draw, calls = daily.message.edit_text, []

    async def edit(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise TimedOut()
        return await draw(*a, **k)

    monkeypatch.setattr(daily.message, "edit_text", edit)
    shown = daily.tap(STOP)      # drives edit() through asyncio.run()
    assert not daily.running and not any("error" in words(s).lower() for s in shown)


def test_a_position_closed_after_the_last_read_is_not_called_the_users_own(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    daily.sync_error = RuntimeError("429")      # the account shown is from before the stop
    text = words(next(s for s in daily.tap(STOP) if s[0] == "photo"))
    assert "Your own" not in text and "still open" not in text


def test_a_run_that_something_else_ended_first_is_not_called_closed(daily, monkeypatch):  # noqa: F811
    """The stop loss won the race and could not close: Stop then only cancelled leftover orders."""
    daily.bot()
    daily.holds(0.0012)

    def lost_the_race(*_a, **_k):
        state = daily.state()
        daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
        daily.sessions[1].update(status="stopped", stop_reason="sl_hit")
        return True, "No active loop was running - cancelled 1 leftover resting order(s)"

    monkeypatch.setattr(daily.br, "stop_user_bot", lost_the_race)
    daily.sync_error = RuntimeError("429")
    shown = daily.tap(STOP)
    text = words(shown[-1])
    assert text.startswith("Your BTC position may still be open\nBTC Grid stopped at your stop loss")
    assert "Result  loading" in text and "closed" not in text and "photo" not in [how for how, *_ in shown]


def test_a_stop_that_nado_did_not_confirm_is_never_called_done(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    daily.venue.positions_error = daily.sync_error = RuntimeError("429")
    shown = daily.tap(STOP)
    text = words(shown[-1])
    assert text.startswith("Your BTC position may still be open\n") and "🔴 BTC orders may still be open" in text
    assert "closed" not in text and "cancelled" not in text and "photo" not in [how for how, *_ in shown]
    assert buttons(shown[-1][2])["Check again"] == "x:res:check:m:1"


def test_a_run_without_a_fill_has_no_card(daily):  # noqa: F811
    daily.bot()
    daily.fills = 0
    shown = daily.tap(STOP)
    assert "Nothing was traded" in words(shown[-1]) and shown[-1][0] == "edit"


def test_missing_closing_fills_are_not_a_result(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.5)      # closed on Nado, but its fill never arrives
    shown = daily.tap(STOP)[-1]
    assert not daily.venue.pos and "Result loading" in words(shown) and shown[0] != "photo"


def test_volume_is_stopped_from_its_own_check(daily, monkeypatch):  # noqa: F811
    monkeypatch.setattr("src.nadobro.config.get_spot_product_id", lambda *_a, **_k: 1)
    daily.bot("vol", "KBTC", target_volume_usd=5000.0, volume_done_usd=2000.0, vol_open_base=0.0,
              session_realized_pnl_usd=-3.0)
    asked = []
    monkeypatch.setattr(daily.br, "stop_user_bot", lambda *a, **_k: (asked.append(a), (True, "ok"))[1])
    for way in ("x:run:stop:m", "strategy:stop", "x:vol:stop:m:1"):
        shown = daily.tap(way)[-1]
        assert "Stop Volume?" in words(shown) and not asked
    assert buttons(shown[2])["Stop Volume"] == "x:vol:stopok:m:1"
    daily.tap("x:vol:stopok:t:1")
    assert not asked
    text = words(next(s for s in daily.tap("x:vol:stopok:m:1") if s[0] == "photo"))
    assert len(asked) == 1 and "$2,560 traded, +$1.42 after fees" in text


def test_delta_neutral_is_stopped_from_its_own_check(daily, monkeypatch):  # noqa: F811
    daily.bot("dn", "BTC")
    monkeypatch.setattr("src.nadobro.trading.engine_persistence.get_controller_progress", lambda *_a: {})
    monkeypatch.setattr(daily.br, "stop_user_bot", lambda *_a, **_k: (True, "ok"))
    assert "Stop Delta Neutral?" in words(daily.tap("x:dn:stop:m:1")[-1])
    text = words(next(s for s in daily.tap("x:dn:stopok:m:1") if s[0] == "photo"))
    # The card of this bot prints the result after fees.
    assert text == "+$2.06 after fees\nBTC Delta Neutral stopped early, funding +$0.50"


# ── a stop that is not confirmed ────────────────────────────────

def _unconfirmed(rig, *, closed=False, **entry):
    state = rig.bot()
    state["running"] = False
    rig.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps(state)
    rig.sessions[1].update(status="stopped", stop_reason="user_stop")
    pending_cleanup.record_failed(UID, NET, {**state, **entry}, "user_stop", "429", flatten_unconfirmed=not closed,
                                  product_ids=[2])


def test_home_leads_to_a_stop_that_is_not_confirmed(daily):  # noqa: F811
    _unconfirmed(daily)
    daily.holds(0.5)
    home = daily.tap("nav:main")[-1]
    assert buttons(home[2])["See what is open"] == "x:home:issue:m"
    first, last = daily.tap("x:home:issue:m")
    assert "may still be open" in words(first) and "0.5 BTC is still open" in words(last)
    assert "BTC" in buttons(last[2])["Close position"]


@pytest.mark.parametrize("way", ["x:home:issue:m", "x:res:check:m:1", "/stop_all"])
def test_a_restart_that_left_orders_open_never_says_that_the_position_is_closed(daily, way):  # noqa: F811
    """A restart only cancels orders. Its record said nothing of the position, and that was read as closed."""
    _unconfirmed(daily)
    for row, _entry in pending_cleanup.list_entries(UID, NET):
        pending_cleanup.delete(row)
    pending_cleanup.end(pending_cleanup.begin(
        UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": 1}, "redeploy_stand_down"),
        ok=False, error="resting orders not confirmed cancelled")
    daily.sessions[1].update(stop_reason="redeploy_stand_down")
    daily.holds(0.5)
    shown = daily.type(way) if way[0] == "/" else daily.tap(way)
    for step in shown:
        text = " ".join(words(step).split())
        assert "position closed" not in text and "No BTC position is open" not in text and "is closed" not in text
    assert "0.5 BTC" in words(shown[-1]) or "BTC still open" in words(shown[-1])


def test_stop_without_a_bot_opens_the_stop_that_is_not_confirmed(daily):  # noqa: F811
    _unconfirmed(daily)
    daily.sync_error = RuntimeError("429")
    assert "may still be open" in words(daily.type("/stop")[-1])


def test_check_again_only_reads_and_settles_the_record_when_all_is_gone(daily):  # noqa: F811
    _unconfirmed(daily)
    daily.venue.orders = [{"product_id": 2, "digest": "0x1"}]
    daily.legs = {2: (0.5, 100.0)}
    text = words(daily.tap("x:res:check:m:1")[-1])
    assert "orders are still open" in text and not daily.venue.cancels and pending_cleanup.list_entries(UID, NET)
    daily.venue.orders, daily.legs = [], {}
    shown = daily.tap("x:res:check:m:1")
    assert shown[0][0] == "photo" and not pending_cleanup.list_entries(UID, NET)


def test_a_second_check_does_not_bring_a_second_card(daily):  # noqa: F811
    _unconfirmed(daily)
    shown = daily.tap("x:res:check:m:1", "x:res:check:m:1")
    assert [how for how, *_ in shown] == ["photo", "deleted"]


def test_cancel_its_orders_cancels_them(daily):  # noqa: F811
    _unconfirmed(daily, closed=True)
    daily.venue.orders = [{"product_id": 2, "digest": "0x1"}]
    shown = daily.tap("x:res:cancel:m:1")
    assert daily.venue.cancels == ["0x1"] and shown[0][0] == "photo" and not daily.venue.closes


@pytest.mark.parametrize("strategy, product", [("grid", "BTC"), ("vol", "KBTC"), ("dn", "BTC")])
def test_the_red_button_tries_an_unfinished_stop_again(daily, monkeypatch, strategy, product):  # noqa: F811
    """The first stop ended the run and Nado did not confirm its cleanup. "/stop" and the button of
    the review clean up again; nothing is called closed before Nado has shown it."""
    _unconfirmed(daily, closed=True, strategy=strategy, product=product)
    daily.sessions[1]["strategy"] = strategy
    daily.venue.orders = [{"product_id": 2, "digest": "0x1"}]
    monkeypatch.setattr("src.nadobro.trading.trade_service.session_linked_digests", lambda _n, digests, _run: set(digests))
    ok = f"x:{strategy if strategy != 'grid' else 'run'}:{'stopnow' if strategy == 'grid' else 'stopok'}:m:"
    daily.tap(ok + "6")
    assert not daily.venue.cancels, "the button of another run"
    daily.tap(ok + "1")
    assert daily.venue.cancels == ["0x1"] and not daily.venue.closes


def test_a_check_that_cannot_read_leaves_the_message(daily, monkeypatch):  # noqa: F811
    _unconfirmed(daily)
    monkeypatch.setattr("src.nadobro.handlers.taps.endings.read_end", lambda *_a, **_k: 1 / 0)
    assert daily.tap("x:res:check:m:1") == []


def test_a_run_of_another_wallet_is_not_touched(daily):  # noqa: F811
    _unconfirmed(daily, wallet_address=OTHER_WALLET)
    assert "no longer linked" in words(daily.tap("x:home:issue:m")[-1])


def test_a_position_that_a_restart_left_is_on_home(daily):  # noqa: F811
    state = daily.bot()
    daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
    daily.sessions[1].update(status="stopped", stop_reason=account.RESTARTED)
    daily.holds(0.5)
    assert "0.5 BTC" in words(daily.tap("nav:main")[-1])
    text = words(daily.tap("x:home:issue:m")[-1])
    assert text.startswith("0.5 BTC long is still open, about $50.00\nBTC Grid stopped by a restart\n")
    assert "🔴 No stop loss" in text
    daily.venue.pos = {}      # closed since, whatever the fills say
    daily.read_at(30)
    daily.tap("nav:refresh")
    assert "No bot running" in words(daily.log[-1])


def test_a_paused_copy_with_open_positions_is_on_home(daily):  # noqa: F811
    daily.copies = [{"mirror_id": 3, "network": NET, "open_positions": 2, "paused": True, "stop_requested": False,
                     "wallet": "0x" + "12" * 20, "net_pnl": 3.0, "total_allocated_usd": 500.0, "margin_per_trade": 100.0,
                     "max_leverage": 5.0, "cumulative_stop_loss_pct": 0.0, "cumulative_take_profit_pct": 0.0,
                     "created_at": 1_700_000_000, "checked_at": time.time(), "close_fee_usd": 0.0,
                     "exits_work_paused": True}]
    assert "See what is open" in buttons(daily.tap("nav:main")[-1][2])
    assert "paused" in words(daily.tap("x:home:issue:m")[-1]).lower()
    daily.tap("x:home:issue:t")
    assert "See what is open" in buttons(daily.log[-1][2]), "a button of the other network leads Home"


# ── /stop_all ───────────────────────────────────────────────────

def test_stop_all_acts_at_once_and_answers_with_one_line_per_bot_and_the_card(daily):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    daily.closes()
    daily.copies = [{"mirror_id": 3, "network": NET, "open_positions": 1, "paused": False, "stop_requested": False}]
    shown = daily.type("/stop_all")
    assert [how for how, *_ in shown] == ["new", "edit", "photo"]
    text = words(shown[1])
    assert "Stopping all bots" in words(shown[0]) and "All bots stopped" in text
    assert "Market Maker, Mainnet  stopped, position closed" in text and "its copies are closed" in text
    assert not daily.running and len(daily.venue.closes) == 1


def test_stop_all_with_nothing_running(daily):  # noqa: F811
    assert "No bot was running" in words(daily.type("/stop_all")[-1])


@pytest.mark.parametrize("crash", [False, True])
def test_stop_all_says_what_is_not_confirmed_and_can_check_again(daily, monkeypatch, crash):  # noqa: F811
    daily.bot()
    daily.holds(0.0012)
    if crash:
        monkeypatch.setattr(daily.br, "stop_all_automation_for_user", lambda *_a: 1 / 0)
    daily.venue.positions_error = daily.sync_error = RuntimeError("429")
    shown = daily.type("/stop_all")[-1]
    if crash:
        # It crashed before anything was recorded, so nothing is known about the bot.
        assert "All bots stopped" not in words(shown)
        return
    assert "Not everything is confirmed stopped" in words(shown) and "BTC may still be open" in words(shown)
    assert buttons(shown[2])["Check again"] == "x:res:checkall"
    daily.venue.positions_error = daily.sync_error = None
    daily.venue.pos = {}
    message = Message(daily.log)
    assert "All bots stopped" in words(daily.tap("x:res:checkall", message=message)[-1])


@pytest.mark.parametrize("answers", [True, False])
def test_stop_all_does_not_call_an_older_unconfirmed_close_done(daily, answers):  # noqa: F811
    """It cancels the orders of that stop and closes nothing."""
    _unconfirmed(daily)
    daily.holds(0.5)
    if not answers:
        daily.sync_error = RuntimeError("429")
    shown = daily.type("/stop_all")
    text = words(shown[-1])
    assert "Not everything is confirmed stopped" in text and "position closed" not in text
    assert ("BTC still open" if answers else "BTC may still be open") in text
    assert "photo" not in [how for how, *_ in shown]


def test_stop_all_keeps_what_an_older_stop_had_seen_closed(daily):  # noqa: F811
    _unconfirmed(daily, closed=True)
    daily.sync_error = RuntimeError("429")
    assert "Market Maker, Mainnet  stopped, position closed" in words(daily.type("/stop_all")[1])


def test_stop_all_stops_without_waiting_for_telegram_or_for_its_records(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    monkeypatch.setattr("src.nadobro.trading.copy_service.get_user_copies", lambda *_a, **_k: 1 / 0)
    reply, stopped_first = daily.message.reply_text, []

    async def slow(*a, **k):
        for _ in range(100):
            if daily.engine_stops:
                break
            await asyncio.sleep(0.01)
        stopped_first.append(bool(daily.engine_stops))
        return await reply(*a, **k)

    monkeypatch.setattr(daily.message, "reply_text", slow)
    text = words(daily.type("/stop_all")[-1])      # drives slow() through asyncio.run()
    assert stopped_first[0] and not daily.running
    assert "Nothing was changed" not in text and "not confirmed" in text


def test_a_second_stop_all_gets_the_one_answer(daily, monkeypatch):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    daily.closes()
    calls, stop = [], daily.br.stop_all_automation_for_user
    monkeypatch.setattr(daily.br, "stop_all_automation_for_user",
                        lambda *a: (calls.append(a), time.sleep(0.2), stop(*a))[2])
    shown = daily.type("/stop_all", "/stop_all")
    assert len(calls) == 1
    assert [how for how, *_ in shown] == ["new", "new", "deleted", "edit", "photo"]


# ── what a run still holds, from its fills ──────────────────────

def test_open_legs_keep_the_average_entry_of_what_is_left(monkeypatch):
    from decimal import Decimal as D

    from src.nadobro.models import database

    fills = [(2, D(2), D(100)), (2, D(2), D(110)), (2, D(-1), D(130)), (4, D(1), D(5)), (4, D(-3), D(6)), (6, D(1), D(9)),
             (6, D(-1), D(9)), None]
    monkeypatch.setattr(database, "_session_match_where", lambda *_a: ("", ()))
    monkeypatch.setattr(database, "_session_fill_rows", lambda *_a: fills)
    monkeypatch.setattr("src.nadobro.quant.portfolio_calculator._fill_signed_base_price_ts",
                        lambda row, gross_of_fees: row and (*row, 0))
    assert database.get_session_open_legs(1, NET, UID) == {2: (D(3), D(105)), 4: (D(-2), D(6))}


@pytest.mark.parametrize("known, fills", [(True, 3), (False, 3), (None, 3), (False, 0)])
def test_a_position_left_open_is_only_called_the_users_when_it_is(daily, monkeypatch, known, fills):  # noqa: F811
    """The stop leaves what the run's fills do not explain. Only a tagged fill makes it the user's."""
    from src.nadobro.trading import live_session

    daily.bot()
    daily.holds(0.0012)
    daily.closes()
    stop = daily.br.cleanup_strategy_positions

    def close(*a, **k):
        result = stop(*a, **k)
        daily.venue.pos = {2: 0.5}
        daily.legs = {}
        return result

    def unreadable(*_a, **_k):
        raise RuntimeError("db down")

    daily.fills = fills
    monkeypatch.setattr(daily.br, "cleanup_strategy_positions", close)
    monkeypatch.setattr(live_session, "run_ledger", lambda *_a, **_k: (0.5 if known else 0.0, 100.0, 0.0))
    if known is None:
        monkeypatch.setattr(live_session, "holds_unexplained", unreadable)
    text = words([s for s in daily.tap(STOP) if s[1]][-1])
    assert "Nothing was traded" not in text
    assert ("Your own 0.5 BTC position is still open" in text) is bool(known)
    assert ("could not confirm that the bot opened it" in text) is not bool(known)
