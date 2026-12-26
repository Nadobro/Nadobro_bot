"""Alerts in the chat: every button, the typed level, sentences, and the buttons of older messages.
The real callback and message routers and the real rules of ``alert_service`` over tables in memory."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tests.handlers import taps_rig
from tests.handlers.taps_rig import UID, rig  # noqa: F401 - rig is a fixture

BTC_ID = 2


class Tables:
    """alerts_mainnet and alerts_testnet: each counts its own numbers from 1."""

    def __init__(self):
        self.rows = {"mainnet": [], "testnet": []}
        self.watch = {"mainnet": False, "testnet": False}
        self.down = False

    def _check(self):
        if self.down:
            raise RuntimeError("pool exhausted")

    def insert(self, data, network="mainnet"):
        self._check()
        row = {**data, "id": len(self.rows[network]) + 1, "is_active": True, "created_at": "2026-12-25T10:00:00"}
        self.rows[network].append(row)
        return row["id"]

    def by_user(self, telegram_id, active_only=True, network="mainnet"):
        self._check()
        return [dict(r) for r in reversed(self.rows[network]) if r["user_id"] == telegram_id and r["is_active"]]

    def one(self, alert_id, telegram_id, network="mainnet"):
        self._check()
        return next((dict(r) for r in self.rows[network] if r["id"] == alert_id and r["user_id"] == telegram_id), None)

    def update(self, alert_id, is_active, network="mainnet"):
        self._check()
        for r in self.rows[network]:
            if r["id"] == alert_id:
                r["is_active"] = is_active

    def active(self, network="mainnet"):
        return [(r["product_name"], r["condition"], r["target_value"]) for r in self.rows[network] if r["is_active"]]


@pytest.fixture
def a(rig, monkeypatch):  # noqa: F811
    from src.nadobro.models import database
    from src.nadobro.notify import alert_service

    db = Tables()
    rig.db, rig.positions = db, []
    p = monkeypatch.setattr
    p(alert_service, "insert_alert", db.insert)
    p(alert_service, "get_alerts_by_user", db.by_user)
    p(alert_service, "get_alert_by_id_and_user", db.one)
    p(alert_service, "update_alert", db.update)
    p(alert_service, "_outbox", {})
    p("src.nadobro.handlers.taps.account.every_result_card", lambda _uid: False)
    p(database, "get_vault_deposit_watch",
      lambda _uid, network="mainnet": {"enabled": True} if db.watch[network] else None)

    def positions(_client):
        if isinstance(rig.positions, Exception):
            raise rig.positions
        return list(rig.positions)

    p(taps_rig.Client, "get_all_positions", positions, raising=False)
    return rig


def holds(rig, pnl=12.4, coin="BTC"):  # noqa: F811
    rig.positions = [{"product_id": BTC_ID, "product_name": f"{coin}-PERP", "amount": 0.01, "signed_amount": 0.01,
                      "unrealized_pnl": pnl}]


def fill(rig, count, network="mainnet"):  # noqa: F811
    for n in range(count):
        rig.db.insert({"user_id": UID, "product_id": BTC_ID, "product_name": "BTC-PERP", "condition": "above",
                       "target_value": 200_000.0 + n}, network)


# ── the pages ───────────────────────────────────────────────────

def test_more_counts_the_alerts_of_this_network_and_opens_the_list(a):
    fill(a, 2)
    fill(a, 1, "testnet")
    a.tap("x:home:more")
    assert a.buttons["Alerts: 2"] == "x:alerts:list"
    assert a.tap("x:alerts:list").startswith("2 alerts\n\nBTC above  $200,001\nBTC above  $200,000")
    a.network = "testnet"
    assert a.tap("x:alerts:list").startswith("1 alert\nTestnet\n\nBTC above  $200,000")


def test_an_alert_is_set_from_the_buttons_and_removed_again(a):
    assert a.tap("x:alerts:list") == "No alerts"
    assert a.tap(a.buttons["New alert"]).startswith("Which coin?\n\nTap a coin, or type its name.")
    assert a.tap(a.buttons["BTC"]) == "Which BTC alert?\n\nNow  $100,000.00"
    assert a.tap(a.buttons["Price above"]) == (
        "Alert when BTC is above which price?\n\nNow  $100,000.00\nType a price, like 110000.")
    assert a.say("120k") == "Alert set\n\nBTC above  $120,000\nNow  $100,000.00"
    assert a.db.active() == [("BTC-PERP", "above", 120000.0)] and "x_wait" not in a.ctx.user_data
    assert a.buttons == {"Remove": "x:alerts:del:m:1", "Alerts": "x:alerts:list"}
    assert a.tap("x:alerts:list") == "1 alert\n\nBTC above  $120,000"
    assert a.tap(a.buttons["Remove BTC above $120,000"]) == "No alerts"
    assert a.db.active() == []


def test_a_coin_is_typed_and_an_unknown_one_is_named(a):
    a.tap("x:alerts:new:m")
    assert a.say("nope") == "Which coin?\nNado has no market called nope.\n\nTap a coin, or type its name."
    assert a.say("eth") == "Which ETH alert?\n\nNow  $100,000.00"
    assert a.buttons["Funding below"] == "x:alerts:kind:m:ETH:funding_below"


def test_funding_and_pnl_show_what_they_are_now(a):
    holds(a)
    assert a.tap("x:alerts:kind:m:BTC:funding_above") == (
        "Alert when BTC funding is above which rate?\n\nNow  0.0300%\nType the 24h rate in percent, like 0.01.")
    assert a.say("0.05%") == "Alert set\n\nBTC funding above  0.0500%\nNow  0.0300%"
    assert a.tap("x:alerts:kind:m:BTC:pnl_below") == (
        "Alert when your BTC PnL is below how much?\n\nNow  +$12.40\nType an amount in dollars, like -50.")
    assert a.say("-$50") == "Alert set\n\nBTC PnL below  −$50\nNow  +$12.40"
    assert a.tap("x:alerts:list") == (
        "2 alerts\n\nBTC PnL below  −$50\nBTC funding above  0.0500%\n\nFunding is the 24h rate.")


def test_a_page_is_shown_without_the_figure_nado_does_not_give(a):
    a.nado_down = True
    assert a.tap("x:alerts:coin:m:BTC") == "Which BTC alert?\n\nNow  loading"
    assert a.tap("x:alerts:kind:m:BTC:above") == "Alert when BTC is above which price?\n\nNow  loading\nType a price."
    assert a.say("120000") == "Alert set\n\nBTC above  $120,000\nNow  loading"


def test_a_typo_is_asked_for_again_and_the_page_keeps_waiting(a):
    a.tap("x:alerts:kind:m:BTC:above")
    for typo in ("0,0215", "95,00", "nan", "--5", "ten", "5%", "0", "-5", "sl 1.5"):
        assert a.say(typo).startswith("Alert when BTC is above which price?\nThat is not a number.\n\nNow  "), typo
    assert not a.db.active() and not a.chat
    assert a.say("$120,000.50").startswith("Alert set\n\nBTC above  $120,000.50")


def test_the_vault_watch_is_listed_with_its_own_button(a):
    a.db.watch["mainnet"] = True
    assert a.tap("x:alerts:list") == "1 alert\n\nNLP Vault  when deposits open"
    assert a.buttons["Remove NLP Vault alert"] == "vault:watch:off"
    a.tap("x:home:more")
    assert "Alerts: 1" in a.buttons


def test_alerts_that_cannot_be_read_are_not_called_none(a):
    a.db.down = True
    assert a.tap("x:alerts:list") == "Your alerts could not be read"
    assert a.buttons == {"Try again": "x:alerts:list", "Back": "x:home:more"}


# ── what is refused ─────────────────────────────────────────────

@pytest.mark.parametrize("kind, typed, said", [
    ("above", "90000", "BTC is already above $90,000"), ("above", "100000", "BTC is already above $100,000"),
    ("below", "110k", "BTC is already below $110,000"),
    ("funding_above", "0.01", "BTC 24h funding is already above 0.0100%"),
    ("funding_below", "0.03", "BTC 24h funding is already below 0.0300%"),
    ("pnl_above", "10", "Your BTC PnL is already above $10"), ("pnl_below", "20", "Your BTC PnL is already below $20"),
])
def test_a_level_the_market_has_passed_is_refused_and_the_next_number_is_tried(a, kind, typed, said):
    holds(a)
    a.tap(f"x:alerts:kind:m:BTC:{kind}")
    assert a.say(typed).startswith(f"{said}\nNothing was set.\n\nNow  ")
    assert not a.db.active() and a.buttons == {"Back": "x:alerts:coin:m:BTC"}
    good = {"above": "120000", "below": "90000", "funding_above": "0.05", "funding_below": "-0.01",
            "pnl_above": "50", "pnl_below": "-50"}[kind]
    assert a.say(good).startswith("Alert set\n\n") and len(a.db.active()) == 1


def test_the_same_alert_is_not_set_twice(a):
    a.tap("x:alerts:kind:m:BTC:above")
    a.say("120000")
    a.tap("x:alerts:kind:m:BTC:above")
    assert a.say("120k") == "You already have this alert\nNothing was set.\n\nBTC above  $120,000"
    assert a.buttons == {"Alerts": "x:alerts:list", "Back": "x:alerts:coin:m:BTC"}
    assert a.say("130k").startswith("Alert set") and len(a.db.active()) == 2
    # The same level on the other side, on another coin or on the other network is another alert.
    a.tap("x:alerts:kind:m:ETH:above")
    assert a.say("120k").startswith("Alert set")
    a.network = "testnet"
    a.tap("x:alerts:kind:t:BTC:above")
    assert a.say("120k").startswith("Alert set\nTestnet")


def test_an_alert_that_was_removed_can_be_set_again(a):
    a.tap("x:alerts:kind:m:BTC:above")
    a.say("120000")
    a.tap("x:alerts:del:m:1")
    a.tap("x:alerts:kind:m:BTC:above")
    assert a.say("120000").startswith("Alert set")


def test_twenty_alerts_are_the_most_on_one_network(a):
    fill(a, 20)
    a.tap("x:alerts:kind:m:BTC:below")
    assert a.say("90000") == "You already have 20 alerts\nNothing was set. Remove one first."
    assert a.buttons == {"Alerts": "x:alerts:list"} and len(a.db.active()) == 20 and "x_wait" not in a.ctx.user_data
    a.network = "testnet"
    a.tap("x:alerts:kind:t:BTC:below")
    assert a.say("90000").startswith("Alert set\nTestnet")


@pytest.mark.parametrize("kind", ["pnl_above", "pnl_below"])
def test_a_pnl_alert_needs_a_position_in_that_coin(a, kind):
    holds(a, coin="ETH")
    assert a.tap(f"x:alerts:kind:m:BTC:{kind}") == "You have no open BTC position\nNothing was set."
    assert a.buttons == {"Back": "x:alerts:coin:m:BTC"} and "x_wait" not in a.ctx.user_data
    assert a.say("set an alert for my btc pnl above 50") == "You have no open BTC position\nNothing was set."
    assert not a.db.active()


def test_a_position_that_cannot_be_read_does_not_refuse_the_alert(a):
    a.positions = RuntimeError("positions unavailable")
    assert a.tap("x:alerts:kind:m:BTC:pnl_above").endswith("Now  loading\nType an amount in dollars, like 50.")
    assert a.say("50") == "Alert set\n\nBTC PnL above  $50\nNow  loading"


def test_a_save_that_fails_is_said_and_the_page_keeps_waiting(a):
    a.tap("x:alerts:kind:m:BTC:above")
    a.db.down = True
    assert a.say("120000") == "The alert could not be saved\nNothing was set."
    a.db.down = False
    assert a.say("120000").startswith("Alert set")


# ── the two networks ────────────────────────────────────────────

def test_a_remove_button_of_one_network_never_removes_on_the_other(a):
    fill(a, 1)
    fill(a, 1, "testnet")
    a.tap("x:alerts:list")
    button = a.buttons["Remove BTC above $200,000"]
    assert button == "x:alerts:del:m:1"
    a.network = "testnet"
    assert a.tap(button) == "1 alert\nTestnet\n\nBTC above  $200,000"
    assert len(a.db.active("mainnet")) == len(a.db.active("testnet")) == 1
    assert a.tap("x:alerts:del:t:1") == "No alerts\nTestnet"
    assert len(a.db.active("mainnet")) == 1 and not a.db.active("testnet")


@pytest.mark.parametrize("button", ["x:alerts:new:m", "x:alerts:coin:m:BTC", "x:alerts:kind:m:BTC:above"])
def test_a_button_of_the_other_network_only_opens_the_list(a, button):
    a.network = "testnet"
    assert a.tap(button) == "No alerts\nTestnet"
    assert "x_wait" not in a.ctx.user_data


def test_a_level_typed_after_a_switch_sets_nothing(a):
    a.tap("x:alerts:kind:m:BTC:above")
    a.network = "testnet"
    a.say("120000")
    assert not a.db.active("mainnet") and not a.db.active("testnet") and a.chat == ["120000"]


def test_an_alert_of_another_user_is_not_removed(a):
    a.db.insert({"user_id": UID + 1, "product_id": BTC_ID, "product_name": "BTC-PERP", "condition": "above",
                 "target_value": 1.0})
    a.tap("x:alerts:del:m:1")
    assert a.db.rows["mainnet"][0]["is_active"]


@pytest.mark.parametrize("button", ["x:alerts:del:m:x", "x:alerts:del:m", "x:alerts:kind:m:BTC:sideways",
                                    "x:alerts:coin:m:NOPE", "x:alerts:kind:m:NOPE:above", "x:alerts:what:m", "x:alerts"])
def test_a_button_that_names_nothing_draws_a_page(a, button):
    assert a.tap(button) and not a.db.active()


# ── sentences ───────────────────────────────────────────────────

@pytest.mark.parametrize("text, saved, shown", [
    ("alert me when BTC hits 120k", ("BTC-PERP", "above", 120000.0), "BTC above  $120,000"),
    ("alert me when BTC hits 70k", ("BTC-PERP", "below", 70000.0), "BTC below  $70,000"),
    ("notify me when ETH drops below 3000", ("ETH-PERP", "below", 3000.0), "ETH below  $3,000"),
    ("tell me when btc is above 100k", ("BTC-PERP", "above", 100000.0), "BTC above  $100,000"),
    ("alert btc above 170000", ("BTC-PERP", "above", 170000.0), "BTC above  $170,000"),
    ("set alert BTC 70000", ("BTC-PERP", "below", 70000.0), "BTC below  $70,000"),
    ("alert me if BTC funding above 0.05", ("BTC-PERP", "funding_above", 0.05), "BTC funding above  0.0500%"),
    ("set an alert for my btc pnl above 50", ("BTC-PERP", "pnl_above", 50.0), "BTC PnL above  $50"),
    ("Can you alert me when SOL goes under $95?", ("SOL-PERP", "below", 95.0), "SOL below  $95"),
])
def test_a_sentence_sets_the_alert_it_asks_for(a, text, saved, shown):
    holds(a)
    a.price = {"mid": 99_000.0}
    said = a.say(text)
    assert said.startswith(f"Alert set\n\n{shown}\nNow  ") and a.db.active() == [saved]
    assert not a.chat and a.buttons["Remove"] == "x:alerts:del:m:1"


@pytest.mark.parametrize("text", ["alerts", "my alerts", "show my alerts", "remove my BTC alert", "delete alert",
                                  "🔔 Alerts", "Alert Engine"])
def test_a_sentence_about_the_alerts_opens_the_list_and_removes_nothing(a, text):
    fill(a, 1)
    assert a.say(text) == "1 alert\n\nBTC above  $200,000"
    assert len(a.db.active()) == 1 and not a.chat


@pytest.mark.parametrize("text, page", [
    ("alert me when PEPE hits 1", "Which coin?\nNado has no market called PEPE.\n\nTap a coin, or type its name."),
    ("set an alert", "Which coin?\n\nTap a coin, or type its name."),
    ("alert btc", "Which BTC alert?\n\nNow  $100,000.00"),
    ("alert me when btc drops", "Alert when BTC is below which price?\n\nNow  $100,000.00\nType a price, like 95000."),
    ("alert me when btc drops 5%", "Alert when BTC is below which price?\n\nNow  $100,000.00\nType a price, like 95000."),
    ("alert me when btc hits 70k or 80k", "Which BTC alert?\n\nNow  $100,000.00"),
])
def test_a_sentence_that_leaves_something_out_opens_that_step_and_guesses_nothing(a, text, page):
    assert a.say(text) == page
    assert not a.db.active() and not a.chat


def test_a_level_without_a_direction_is_not_guessed_while_the_price_is_unknown(a):
    a.nado_down = True
    assert a.say("alert me when BTC hits 70k") == "Which BTC alert?\n\nNow  loading"
    assert not a.db.active()


def test_the_step_a_sentence_opened_takes_the_typed_answer(a):
    a.say("alert me when btc drops")
    assert a.say("90k").startswith("Alert set\n\nBTC below  $90,000")
    a.say("new alert")
    assert a.say("eth") == "Which ETH alert?\n\nNow  $100,000.00"


def test_a_sentence_typed_at_another_page_is_still_an_alert(a):
    a.tap("x:alerts:kind:m:BTC:above")
    assert a.say("alert me when ETH hits 120k").startswith("Alert set\n\nETH above  $120,000")
    assert a.db.active() == [("ETH-PERP", "above", 120000.0)] and "x_wait" not in a.ctx.user_data


@pytest.mark.parametrize("text", [
    "how do alerts work?", "can you alert me?", "what is an alert", "why did my alert not fire",
    "alert me when something big happens", "tell me a joke", "tell me when to buy btc",
])
def test_a_question_goes_to_the_chat_and_sets_nothing(a, text):
    a.say(text)
    assert a.chat == [text] and not a.db.active()
    assert "alert" not in a.text.lower()


async def _said(rig, text):  # noqa: F811
    from src.nadobro.handlers.taps import alerts
    from src.nadobro.handlers.taps.router import Tap

    return await alerts.said(Tap(UID, rig.ctx, "alerts", message=taps_rig.Message(rig, text)), text)


@pytest.mark.parametrize("text", ["long btc 100", "buy 0.1 btc when price hits 70k", "what is the btc price",
                                  "alert me when btc hits 70k and buy 100"])
def test_what_is_no_alert_order_is_left_for_the_rest_of_the_chat(a, text):
    assert asyncio.run(_said(a, text)) is False
    assert not a.pages and not a.db.active()


def test_a_sentence_on_testnet_sets_a_testnet_alert(a):
    a.network = "testnet"
    assert a.say("alert me when BTC hits 120k") == "Alert set\nTestnet\n\nBTC above  $120,000\nNow  $100,000.00"
    assert a.db.active("testnet") == [("BTC-PERP", "above", 120000.0)] and not a.db.active("mainnet")
    assert a.buttons["Remove"] == "x:alerts:del:t:1"


# ── older messages and the command ──────────────────────────────

def test_the_buttons_of_older_messages_lead_to_the_new_pages(a):
    fill(a, 1)
    for old in ("alert:menu", "alert:view", "nav:alert:menu"):
        assert a.tap(old) == "1 alert\n\nBTC above  $200,000", old
    assert a.tap("alert:set").startswith("Which coin?")
    assert a.tap("alert:product:BTC") == "Which BTC alert?\n\nNow  $100,000.00"
    assert a.tap("alert:cond:BTC:below").startswith("Alert when BTC is below which price?")
    assert a.say("90000").startswith("Alert set\n\nBTC below  $90,000")


def test_an_old_delete_button_names_no_network_and_removes_nothing(a):
    fill(a, 1)
    fill(a, 1, "testnet")
    assert a.tap("alert:del:1") == "1 alert\n\nBTC above  $200,000"
    assert len(a.db.active("mainnet")) == len(a.db.active("testnet")) == 1


def test_the_command_opens_the_list_and_ends_a_typed_prompt(a):
    from src.nadobro.handlers import commands

    a.tap("x:alerts:kind:m:BTC:above")
    update = SimpleNamespace(message=taps_rig.Message(a, "/alerts"), effective_user=SimpleNamespace(id=UID, username="u"),
                             effective_chat=SimpleNamespace(id=UID))
    a._do(lambda: commands.cmd_alerts(update, a.ctx))
    assert a.text == "No alerts" and "x_wait" not in a.ctx.user_data


def test_the_command_is_registered_and_is_not_in_the_menu():
    from pathlib import Path

    from src.nadobro.screens.start import commands

    main = (Path(__file__).resolve().parents[2] / "main.py").read_text()
    assert 'CommandHandler("alerts", with_user_serialized(cmd_alerts))' in main
    assert "alerts" not in {name for name, _ in commands()} and len(commands()) == 7


def test_nothing_on_a_tap_reads_the_database_or_nado_on_the_event_loop(a, monkeypatch):
    import threading

    from src.nadobro.notify import alert_service

    loop_thread, seen = [], []

    def watched(name):
        real = getattr(alert_service, name)

        def call(*args, **kw):
            seen.append((name, threading.current_thread() is loop_thread[0]))
            return real(*args, **kw)
        return call

    for name in ("get_user_alerts", "create_alert", "delete_alert", "read_now"):
        monkeypatch.setattr(alert_service, name, watched(name))

    async def go():
        from src.nadobro.handlers import callbacks, messages

        loop_thread.append(threading.current_thread())
        for data in ("x:alerts:list", "x:alerts:coin:m:BTC", "x:alerts:kind:m:BTC:above"):
            await callbacks.handle_callback(
                SimpleNamespace(callback_query=a.query(data), effective_chat=SimpleNamespace(id=UID)), a.ctx)
        update = SimpleNamespace(message=taps_rig.Message(a, "120k"), effective_user=SimpleNamespace(id=UID, username="u"),
                                 effective_chat=SimpleNamespace(id=UID), callback_query=None)
        await messages.handle_message(update, a.ctx)
        await callbacks.handle_callback(
            SimpleNamespace(callback_query=a.query("x:alerts:del:m:1"), effective_chat=SimpleNamespace(id=UID)), a.ctx)

    asyncio.run(go())
    assert {name for name, _ in seen} == {"get_user_alerts", "create_alert", "delete_alert", "read_now"}
    assert not [name for name, on_loop in seen if on_loop]
