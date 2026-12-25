"""More, wallet, disconnect, language, price limit, result cards and the network switch, reached
with the real buttons over an in-memory chat (``account_rig``)."""
from __future__ import annotations

import asyncio
import json

import pytest

from tests.handlers.account_rig import UID, WALLET, World

from src.nadobro.handlers.taps import account
from src.nadobro.screens import portfolio as pf
from src.nadobro.strategy import network_switch as ns
from src.nadobro.users import settings_service

GRID = {"running": True, "strategy": "grid", "product": "BTC"}


@pytest.fixture
def w(monkeypatch):
    world = World(monkeypatch)
    world.link()
    return world


def _settings(w, network="mainnet"):
    return json.loads(w.kv[f"user_settings:{UID}:{network}"])


# ── More ────────────────────────────────────────────────────────

def test_more_shows_what_is_set(w):
    w.alerts = [1, 2]
    w.kv[f"user_settings:{UID}:mainnet"] = json.dumps({"slippage": 2.0})
    w.tap("x:home:more")
    assert "0x7a3f…91c2 is connected" in w.last.text
    for label in ("Alerts: 2", "Price limit: 2%", "Result cards: All", "Network: Mainnet", "Language: English"):
        assert w.button(label)


def test_alerts_that_cannot_be_read_are_not_zero(w, monkeypatch):
    def down(_uid):
        raise RuntimeError("db down")

    monkeypatch.setattr(account, "get_user_alerts", down)
    w.tap("x:home:more")
    assert w.button("Alerts: loading")


@pytest.mark.parametrize("data", ["settings:view", "nav:settings:view", "settings:leverage_menu", "settings:leverage:20",
                                  "settings:risk_menu", "settings:risk:aggressive"])
def test_old_settings_buttons_open_more_and_save_nothing(w, data):
    w.tap(data)
    assert "is connected" in w.last.text and f"user_settings:{UID}:mainnet" not in w.kv


@pytest.mark.parametrize("word, shows", [
    ("👛 Wallet", "the trading key"), ("⚙️ Settings", "is connected"), ("🌐 Mode", "to Testnet, test money?")])
def test_the_words_of_the_old_keyboard_open_the_new_pages(w, word, shows):
    from src.nadobro.handlers.keyboards import REPLY_BUTTON_MAP

    if word not in REPLY_BUTTON_MAP:
        view = {"the trading key": "wallet:view", "is connected": "settings:view", "to Testnet, test money?": "nav:mode"}[shows]
        word = next(k for k, v in REPLY_BUTTON_MAP.items() if v == view)
    w.say(word)
    assert shows in w.last.text


# ── language, price limit, result cards ─────────────────────────

def test_the_language_changes_at_once(w):
    w.tap("settings:language:fr")
    assert w.row["language"] == "fr" and w.button("✓ Français") and w.button("Retour") == "x:home:more"
    w.tap("settings:language:xx")
    assert w.row["language"] == "fr"


def test_language_before_connecting_goes_back_to_the_first_message(monkeypatch):
    w = World(monkeypatch)
    w.command("start")
    w.press("Language")
    assert w.button("Back") == "x:start:later"
    w.press("Back")
    assert w.button("Connect my Nado account")


def test_the_price_limit_is_saved(w):
    w.tap("settings:slippage_menu")
    assert "moved more than 1%" in w.last.text
    w.press("0.5%")
    assert _settings(w)["slippage"] == 0.5 and "moved more than 0.5%" in w.last.text


@pytest.mark.parametrize("value", ["50", "abc", "-1", ""])
def test_a_price_limit_that_was_never_offered_is_not_saved(w, value):
    w.tap(f"settings:slippage:{value}")
    assert f"user_settings:{UID}:mainnet" not in w.kv and "moved more than 1%" in w.last.text


def test_result_cards_come_for_every_result_until_the_user_says_otherwise(w):
    assert settings_service.every_result_card(UID) is True
    w.tap("x:pf:cards")
    w.press("Only when I ask")
    assert settings_service.every_result_card(UID) is False and "only when you ask" in w.last.text
    w.row["network_mode"] = "testnet"
    assert settings_service.every_result_card(UID) is False, "one choice for both networks"
    w.press("Every result")
    assert settings_service.every_result_card(UID) is True


# ── wallet ──────────────────────────────────────────────────────

@pytest.mark.parametrize("key, shows", [
    (True, "Nado accepts the trading key"), (False, "Nado does not accept this trading key"),
    (None, "Trading key: loading")])
def test_the_wallet_page(w, key, shows):
    w.on_nado = key
    w.synced(free=812.5)
    w.tap("wallet:view")
    assert shows in w.last.text and "Free  $812.50" in w.last.text


def test_unknown_free_money_is_not_zero(w):
    w.tap("wallet:view")
    assert "Free  loading" in w.last.text


@pytest.mark.parametrize("old", [{"stale": True}, {"monotonic_ts": 1.0}])
def test_old_free_money_is_not_shown_as_a_fact(w, old):
    w.synced(free=812.5, **old)
    w.tap("wallet:view")
    assert "Free  loading" in w.last.text


def test_a_key_nado_did_not_answer_about_can_be_checked_again(w):
    w.on_nado = None
    w.tap("wallet:view")
    w.on_nado = True
    w.press("Check again")
    assert "Nado accepts the trading key" in w.last.text


def test_a_slow_nado_does_not_hold_the_tap(w, monkeypatch):
    drawn = []
    release = asyncio.Event()

    async def slow(_uid, **_k):
        await release.wait()
        return {}

    monkeypatch.setattr("src.nadobro.venue.nado_sync.sync_user", slow)
    monkeypatch.setattr(account, "WALLET_WAIT_SECONDS", 0.01)
    real = account.show.redraw

    async def redraw(message, screen):
        drawn.append(screen.text)
        return await real(message, screen)

    monkeypatch.setattr(account.show, "redraw", redraw)
    from src.nadobro.handlers import callbacks

    from types import SimpleNamespace

    async def run():
        message = w.post("older")
        query = SimpleNamespace(data="wallet:view", message=message, from_user=SimpleNamespace(id=UID),
                                edit_message_text=message.edit_text)
        await callbacks.handle_callback(SimpleNamespace(callback_query=query), w.ctx)
        assert "Trading key: loading" in message.text and not drawn
        release.set()
        await asyncio.sleep(0.05)
        assert "Nado accepts the trading key" in message.text and len(drawn) == 1

    asyncio.run(run())


def test_the_wallet_of_a_user_without_one_is_the_step_they_are_at(monkeypatch):
    w = World(monkeypatch)
    w.accept()
    w.tap("wallet:view")
    assert "Send the wallet address" in w.last.text
    w.say(WALLET)
    assert w.waiting()


# ── disconnect ──────────────────────────────────────────────────

@pytest.mark.parametrize("old", ["wallet:revoke_steps", "wallet:revoke_confirm", "wallet:remove_active", "/revoke"])
def test_every_way_to_disconnect_asks_first(w, old):
    w.stops = ["ETH-PERP"]
    w.command("revoke") if old == "/revoke" else w.tap(old)
    assert w.removed == [] and "Disconnect 0x7a3f…91c2?" in w.last.text and "ETH" in w.last.text


def test_disconnecting(w):
    w.removal = (True, "unlinked\nOrders of Grid BTC may still be live <there>.")
    w.tap("wallet:revoke_steps")
    data = w.button("Disconnect now")
    message = w.press("Disconnect now")
    assert w.removed == ["mainnet"] and "Disconnecting" in w.drawn[-2]
    assert "is disconnected" in message.text and "may still be live &lt;there&gt;" in message.text
    text = message.text
    w.tap(data, message)
    assert w.removed == ["mainnet"] and message.text == text, "the second tap leaves the warning in place"


NO_STOPS = pf.stops_code([])


@pytest.mark.parametrize("data", [f"x:pf:disconnect:t:0091c2:{NO_STOPS}", f"x:pf:disconnect:m:ffffff:{NO_STOPS}",
                                  "x:pf:disconnect:m:0091c2"])
def test_an_old_disconnect_button_asks_again(w, data):
    w.tap(data)
    assert w.removed == [] and "Disconnect 0x7a3f…91c2?" in w.last.text


@pytest.mark.parametrize("since", [["ETH", "SOL"], RuntimeError("db down")])
def test_stop_losses_set_since_the_review_are_named_first(w, since):
    w.stops = ["ETH-PERP"]
    w.tap("wallet:revoke_steps")
    w.stops = since
    w.press("Disconnect now")
    assert w.removed == [] and "Disconnect 0x7a3f…91c2?" in w.last.text
    w.press("Disconnect now")
    assert w.removed == ["mainnet"]


def test_a_bot_started_since_the_disconnect_review_is_named(w):
    w.tap("wallet:revoke_steps")
    w.runs["mainnet"] = GRID
    w.press("Disconnect now")
    assert w.removed == [] and "Market Maker is still running" in w.last.text


def test_the_same_wallet_can_be_disconnected_again_later(w):
    w.tap("wallet:revoke_steps")
    message = w.press("Disconnect now")
    w.link()
    w.tap("wallet:revoke_steps", message)
    w.tap(w.button("Disconnect now", message), message)
    assert len(w.removed) == 2


@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_a_running_bot_keeps_the_key(w, network):
    w.runs[network] = GRID
    w.tap("wallet:revoke_steps")
    assert "Market Maker is still running" in w.last.text and "Mainnet" not in w.last.text
    assert ("Testnet" in w.last.text) == (network == "testnet"), "test money is said, real money is not named"
    assert "Disconnect now" not in str(w.last.keyboard.inline_keyboard)


def test_other_things_that_need_the_key_are_named(w):
    w.refusal = "This wallet is still in use by 1 desk plan(s) (mainnet)."
    w.tap("wallet:revoke_steps")
    assert "Your wallet was not changed" in w.last.text and "1 desk plan(s)" in w.last.text


def test_a_refusal_at_the_last_moment_is_shown(w):
    w.removal = (False, "Could not check what is running on this wallet.")
    w.tap(f"x:pf:disconnect:m:0091c2:{NO_STOPS}")
    assert w.row["main_address"] and "Could not check" in w.last.text


def test_stop_losses_that_cannot_be_read_are_not_none(w):
    w.stops = RuntimeError("db down")
    w.tap("wallet:revoke_steps")
    assert "no longer watches your stop losses" in w.last.text


# ── network ─────────────────────────────────────────────────────

@pytest.mark.parametrize("old", ["home:mode", "nav:mode", "mode:testnet", "wallet:network:testnet"])
def test_every_way_to_change_the_network_asks_first(w, old):
    w.tap(old)
    assert w.switches == [] and "Switch from Mainnet to Testnet, test money?" in w.last.text


@pytest.mark.parametrize("old", ["mode:mainnet", "wallet:network:mainnet"])
def test_an_old_button_for_the_network_the_user_is_on(w, old):
    w.tap(old)
    assert w.switches == [] and w.button("Network: Mainnet")


def test_the_review_names_everything_that_stops_and_stays(w):
    w.runs["mainnet"] = GRID
    w.live.update(has_position=True, position_size=0.0012, position_value=120.0)
    w.plans, w.stops, w.copies = [{}], ["ETH"], [{"stop_requested": False}]
    w.synced("BTC", "ETH")
    w.tap("home:mode")
    for words in ("Stops  Market Maker", "Closes  0.0012 BTC, about $120.00", "Cancels plans  1",
                  "Your ETH position stays open on Mainnet", "Your ETH stop loss keeps working",
                  "Copy trading keeps running on Mainnet"):
        assert words in w.last.text, words


@pytest.mark.parametrize("strategy, live", [
    ("grid", {"position_known": False}), ("grid", {"position_unknown": True}), ("dn", {"has_position": True}),
    ("vol", {}), ("grid", {}), ("grid", {"has_position": True, "position_size": 1.0, "position_synced_ts": 1.0})])
def test_a_position_that_is_not_known_is_never_nothing(w, strategy, live):
    w.runs["mainnet"] = {**GRID, "strategy": strategy}
    w.live.update(live)
    w.synced("BTC")
    w.tap("home:mode")
    assert "its position, size loading" in w.last.text and "Your own positions" in w.last.text


@pytest.mark.parametrize("markets, says", [((), "it holds no position"), (None, "its position, size loading")])
def test_a_bot_holds_nothing_only_when_a_fresh_sync_says_so(w, markets, says):
    w.runs["mainnet"] = GRID
    if markets is not None:
        w.synced(*markets)
    w.tap("home:mode")
    assert says in w.last.text


def test_the_users_own_part_on_the_bots_market_stays_open(w):
    w.runs["mainnet"] = GRID
    w.live.update(has_position=True, position_size=1.0, foreign_size=2.0)
    w.synced("BTC")
    w.tap("home:mode")
    assert "Your BTC position stays open" in w.last.text


@pytest.mark.parametrize("snapshot", [None, {"stale": True}, {"positions_unknown": True}, {"monotonic_ts": 1.0}])
def test_positions_that_may_be_old_are_not_listed(w, snapshot):
    if snapshot is not None:
        w.synced("ETH", **snapshot)
    w.tap("home:mode")
    assert "Your own positions and stop losses on Mainnet stay as they are" in w.last.text


def test_switching(w):
    w.runs["mainnet"] = GRID
    w.tap("home:mode")
    data = w.button("Stop and switch")
    w.ctx.user_data["trade_card_session"] = {"network": "mainnet"}
    message = w.press("Stop and switch")
    assert w.switches == ["testnet"] and "Switching to Testnet" in w.drawn[-2]
    assert message.text == "HOME testnet" and "trade_card_session" not in w.ctx.user_data
    w.tap(data, message)
    assert w.switches == ["testnet"], "a second tap does not switch back or again"


def test_a_position_that_may_be_open_is_said_and_a_second_tap_keeps_it(w):
    w.switch_result = ns.NetworkSwitchResult(True, "mainnet", "testnet", items=(
        ns.SwitchItem(ns.STRATEGY, ns.STOPPED, "grid", "BTC", warning=ns.POSITION_MAY_BE_OPEN),))
    w.tap("home:mode")
    data = w.button("Switch to Testnet")
    message = w.press("Switch to Testnet")
    assert "A position in BTC may still be open on Mainnet" in message.text
    text = message.text
    w.tap(data, message)
    assert message.text == text


def test_what_started_after_the_review_is_reviewed_first(w):
    w.tap("home:mode")
    w.runs["mainnet"] = GRID
    w.press("Switch to Testnet")
    assert w.switches == [] and "Stops  Market Maker" in w.last.text


def test_another_run_of_the_same_kind_is_reviewed_first(w):
    w.runs["mainnet"] = {**GRID, "strategy_session_id": 1}
    w.tap("home:mode")
    w.runs["mainnet"] = {**GRID, "strategy_session_id": 2, "product": "SOL"}
    w.press("Stop and switch")
    assert w.switches == []
    w.press("Stop and switch")
    assert w.switches == ["testnet"]


def test_a_review_of_the_network_already_left_shows_home(w):
    w.tap("home:mode")
    w.row["network_mode"] = "testnet"
    w.press("Switch to Testnet")
    assert w.switches == [] and w.last.text == "HOME testnet"


def _refused(item, error=ns.ERR_NOT_CONFIRMED):
    return ns.NetworkSwitchResult(False, "mainnet", "testnet", items=(item,), error=error)


@pytest.mark.parametrize("result, says", [
    (_refused(ns.SwitchItem(ns.STRATEGY, ns.FAILED, "vol", "ETH")), "that Volume has stopped"),
    (_refused(ns.SwitchItem(ns.LEFTOVER_ORDERS, ns.FAILED, "grid", "BTC")), "that every order is cancelled"),
    (_refused(ns.SwitchItem(ns.STRATEGY, ns.STOPPED, "grid", "BTC"), ns.ERR_FLIP_FAILED), "Everything has stopped"),
    (RuntimeError("timeout"), "that every order is cancelled")])
def test_a_refused_switch_stays_and_can_be_tried_again(w, result, says):
    w.ctx.user_data["trade_card_session"] = {"network": "mainnet"}
    w.switch_result = result
    w.tap("home:mode")
    w.press("Switch to Testnet")
    assert "Still on Mainnet" in w.last.text and says in w.last.text and w.row["network_mode"] == "mainnet"
    assert "trade_card_session" in w.ctx.user_data, "nothing changed, so the previews are still right"
    w.switch_result = None
    w.press("Try again")
    assert w.row["network_mode"] == "testnet" and w.last.text == "HOME testnet"


def test_trying_again_never_stops_a_bot_started_since(w):
    w.switch_result = _refused(ns.SwitchItem(ns.STRATEGY, ns.FAILED, "grid", "BTC"))
    w.tap("home:mode")
    w.press("Switch to Testnet")
    w.runs["mainnet"] = GRID
    w.press("Try again")
    assert w.switches == ["testnet"] and "Stops  Market Maker" in w.last.text


@pytest.mark.parametrize("plans, tries", [(1, 2), (2, 1)])
def test_trying_again_cancels_only_the_plans_that_were_reviewed(w, plans, tries):
    w.runs["mainnet"], w.plans = GRID, [{}]
    w.switch_result = _refused(ns.SwitchItem(ns.STRATEGY, ns.FAILED, "grid", "BTC"))
    w.tap("home:mode")
    w.press("Stop and switch")
    w.runs.clear()
    w.plans = [{}] * plans
    w.press("Try again")
    assert len(w.switches) == tries


def test_a_broken_switch_never_claims_a_network_it_cannot_read(w, monkeypatch):
    def breaks(_uid, _target):
        w.row["network_mode"] = None
        raise RuntimeError("db down")

    monkeypatch.setattr(ns, "switch_network", breaks)
    w.tap("home:mode")
    w.press("Switch to Testnet")
    assert "Your network is not known" in w.last.text and "Still on" not in w.last.text
    w.row["network_mode"] = "testnet"
    w.press("Check again")
    assert w.last.text == "HOME testnet"


@pytest.mark.parametrize("data", ["home:mode", "x:pf:switch:m:unknown", "x:pf:switchretry:m", "wallet:view",
                                  "x:pf:disconnect:m:0091c2", "x:home:more"])
def test_nothing_happens_on_an_unknown_network(w, data):
    w.row["network_mode"] = None
    w.tap(data)
    assert w.switches == [] and w.removed == [] and "Couldn't check which network" in w.last.text
    assert w.button("Home")


def test_a_failed_read_never_means_nothing_runs(w, monkeypatch):
    def down(*_a):
        raise RuntimeError("db down")

    w.tap("home:mode")
    monkeypatch.setattr(account, "get_user_bot_state", down)
    w.press("Switch to Testnet")
    assert w.switches == [] and w.row["network_mode"] == "mainnet"
