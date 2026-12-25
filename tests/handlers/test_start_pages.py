"""/start, connecting a Nado account and Help, as a user meets them: real buttons, typed texts and
commands over an in-memory chat (``account_rig``)."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tests.handlers.account_rig import UID, WALLET, World

from telegram.error import BadRequest, TimedOut

from src.nadobro.handlers.taps import start
from src.nadobro.users import wallet_pending_flow

OTHER = "0x" + "ab" * 20
WELCOME = "<b>Trade your Nado account from this chat</b>"


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


def _at_step_two(w):
    w.accept()
    w.command("start")
    w.press("Connect my Nado account")
    w.say(WALLET)
    assert w.last.text.startswith("<b>Save this trading key on Nado</b>")
    return w.waiting()


# ── /start ──────────────────────────────────────────────────────

def test_the_first_message_is_the_picture_with_the_welcome(w):
    w.command("start")
    assert w.last.photo and w.last.text.startswith(WELCOME)
    assert w.pictures[0][:4] == b"\x89PNG"
    w.command("start")
    assert w.pictures[1] == "picture-1", "the picture is uploaded once"


@pytest.mark.parametrize("problem", ["no file", TimedOut("slow"), BadRequest("wrong file identifier")])
def test_without_the_picture_the_words_are_sent(w, monkeypatch, tmp_path, problem):
    if problem == "no file":
        monkeypatch.setattr(start, "WELCOME_PICTURE", tmp_path / "none.png")
    else:
        w.picture_error = problem
    w.command("start")
    assert not w.last.photo and w.last.text.startswith(WELCOME)


def test_the_picture_is_in_the_repository_and_the_words_fit_under_it():
    from src.nadobro import i18n
    from src.nadobro.screens import start as screens

    assert start.WELCOME_PICTURE.is_file()
    for lang in i18n.LANGUAGE_LABELS:
        with i18n.language_context(lang):
            assert len(screens.welcome(network="mainnet").plain) <= 1024


def test_the_start_button_accepts_the_terms_and_asks_for_the_address(w):
    w.command("start")
    welcome = w.last
    w.press("Connect my Nado account")
    assert '"tos_accepted": true' in w.kv[f"onboarding_v2:{UID}"]
    assert w.last.text.startswith("<b>Send the wallet address you use on Nado</b>")
    assert w.last is not welcome and welcome.photo, "the picture stays"


def test_nothing_is_accepted_by_looking_around(w):
    w.command("start")
    for data in ("wallet:view", "nav:main", "nav:trade", "x:start:later", "nav:help", "x:home:more"):
        w.tap(data)
    assert f"onboarding_v2:{UID}" not in w.kv


def test_start_of_a_connected_user_is_home(w):
    w.link()
    w.command("start")
    assert not w.pictures and not w.last.text.startswith(WELCOME)


# ── connecting ──────────────────────────────────────────────────

def test_connecting_from_the_first_message_to_home(w):
    secret = _at_step_two(w)
    assert secret in w.last.text and w.last.keyboard.inline_keyboard[0][0].copy_text.text == secret
    w.synced("ETH")
    w.press("I have saved it")
    assert [(a, sealed) for a, _signer, sealed in w.saved] == [(WALLET, b"sealed:" + secret.encode())]
    assert w.last.text.startswith("<b>Connected: 0x7a3f…91c2</b>")
    assert "<b>$1,240.50</b> in your account" in w.last.text and "Open positions: 1." in w.last.text
    assert not w.shows(secret) and w.waiting() is None


@pytest.mark.parametrize("answer, says", [
    (False, "Nado does not show this key yet"), (None, "Your key is not checked yet")])
def test_a_key_nado_does_not_confirm_connects_nothing_and_can_be_checked_again(w, answer, says):
    secret = _at_step_two(w)
    w.on_nado = answer
    w.press("I have saved it")
    assert w.saved == [] and says in w.last.text and w.waiting() == secret
    w.on_nado = True
    w.press("Check again")
    assert len(w.saved) == 1 and not w.shows(secret)


def test_a_second_tap_on_i_have_saved_it_changes_nothing(w):
    _at_step_two(w)
    w.press("I have saved it")
    w.tap("x:start:key:m:91c2")
    assert len(w.saved) == 1 and w.last.text == "HOME mainnet"


def test_the_key_survives_leaving_start_and_a_restart(w):
    secret = _at_step_two(w)
    w.press("Finish later")
    assert not w.shows(secret) and "One step left: save the trading key on Nado for 0x7a3f…91c2" in w.last.text
    for data in ("nav:help", "nav:main", "nav:strategy_hub", "x:home:more"):
        w.tap(data)
    w.restart()
    w.command("start")
    assert "One step left: save the trading key on Nado for 0x7a3f…91c2" in w.last.text and len(w.pictures) == 1
    w.press("Continue connecting")
    assert secret in w.last.text


def test_every_message_that_shows_the_key_is_removed_and_no_other(w):
    secret = _at_step_two(w)
    first = w.last
    w.command("start")
    left = w.last
    w.press("Continue connecting")
    w.press("Finish later")
    w.tap("x:start:connect", w.post("one more"))
    w.press("I have saved it")
    assert first.message_id not in w.chat and left.message_id in w.chat
    assert not w.shows(secret)


def test_a_key_message_too_old_to_delete_is_overwritten(w):
    secret = _at_step_two(w)
    w.tap("x:start:connect", w.post("one more"))
    w.can_delete = False
    w.press("I have saved it")
    assert not w.shows(secret) and w.shows("Your trading key was removed from this message")


def test_the_user_is_told_when_the_key_stays_in_the_chat(w, monkeypatch):
    _at_step_two(w)
    w.tap("x:start:connect", w.post("one more"))
    w.can_delete = False

    monkeypatch.setattr(w, "edit_message_text", AsyncMock(side_effect=BadRequest("Message can't be edited")))
    w.press("I have saved it")
    assert len(w.saved) == 1 and "Your trading key is still in an older message here" in w.last.text
    assert "Delete that message now" in w.last.text


def test_an_expired_key_is_replaced_and_its_messages_go(w, monkeypatch):
    secret = _at_step_two(w)
    older = w.last
    monkeypatch.setattr(wallet_pending_flow, "WALLET_PENDING_TTL_SECONDS", -1)
    w.tap("x:start:key:m:91c2", w.post("the same button elsewhere"))
    assert w.saved == [] and "can no longer be used" in w.last.text
    monkeypatch.setattr(wallet_pending_flow, "WALLET_PENDING_TTL_SECONDS", 3600)
    w.say(WALLET)
    assert w.waiting() not in (None, secret) and older.message_id not in w.chat


@pytest.mark.parametrize("data", ["x:start:key:t:91c2", "x:start:key:m:ffff", "x:start:account:t:91c2"])
def test_a_check_for_another_network_or_wallet_checks_nothing(w, data):
    secret = _at_step_two(w)
    asked = w.asked
    w.tap(data)
    assert w.saved == [] and secret in w.last.text and w.asked == asked


def test_a_wallet_without_an_account_is_told_and_can_change_the_address(w):
    w.accept()
    w.tap("x:start:connect")
    w.nado_account = False
    w.say(WALLET)
    assert "This wallet has no Nado account yet" in w.last.text
    secret = w.waiting()
    w.nado_account = True
    w.press("Check again")
    assert secret in w.last.text
    w.tap("x:start:address")
    assert "Send the wallet address" in w.last.text
    w.say(OTHER)
    assert "0xabab…abab" in w.last.text and w.waiting() == secret


def test_no_answer_about_the_account_is_not_no_account(w):
    w.accept()
    w.tap("x:start:connect")
    w.nado_account = None
    w.say(WALLET)
    assert "Save this trading key" in w.last.text


@pytest.mark.parametrize("text", ["0x1234", "vitalik.eth", WALLET + "ff"])
def test_what_is_no_address_is_refused(w, text):
    w.accept()
    w.tap("x:start:connect")
    w.say(text)
    assert "That is not a wallet address" in w.last.text and w.waiting() is None and not w.to_chat
    w.say(WALLET)
    assert w.waiting()


@pytest.mark.parametrize("text", ["how do I deposit?", "gm", "is long eth 200 a good idea"])
def test_other_words_go_on_to_the_chat(w, text):
    w.accept()
    w.tap("x:start:connect")
    w.say(text)
    assert w.to_chat == [text] and w.waiting() is None


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("secret", ["9c2e47b1" * 8, "0x" + "9c2e47b1" * 8])
def test_a_private_key_never_reaches_the_chat_and_is_deleted(w, asked, secret):
    if asked:
        w.tap("x:start:connect")
    w.say(secret)
    assert not w.to_chat and not w.shows(secret)
    assert "That may be a private key" in w.last.text and secret not in str(w.kv)


@pytest.mark.parametrize("waiting", [None, "x_wait", "pending_admin_copy_wallet"])
def test_a_recovery_phrase_never_reaches_the_chat(w, waiting):
    phrase = " ".join(["abandon"] * 12)
    if waiting:
        w.tap("x:start:connect")
        w.ctx.user_data[waiting] = w.ctx.user_data.pop("x_wait")
    w.say(phrase)
    assert "recovery phrase" in w.last.text and not w.to_chat and not w.shows(phrase)


@pytest.mark.parametrize("waiting", [None, "pending_referral_claim", "pending_admin_copy_wallet", "pending_question"])
@pytest.mark.parametrize("secret", ["9c2e47b1" * 8, "0X" + "9C2E47B1" * 8, " 0x" + "9c2e47b1" * 8 + "\n"])
def test_a_private_key_of_a_connected_user_never_reaches_the_chat(w, secret, waiting):
    w.link()
    if waiting:
        w.ctx.user_data[waiting] = {} if waiting == "pending_question" else True
    w.say(secret)
    assert not w.to_chat and not w.shows(secret.strip())
    assert "That may be a private key" in w.last.text and "send only the wallet address" not in w.last.text


@pytest.mark.parametrize("text", [
    " ".join(["market"] * 12), " ".join(["could", "bitcoin", "rally"] * 8), "9c2e47b1" * 7, "9c2e47b1" * 9,
    "is 0x" + "9c2e47b1" * 8 + " a transaction you know"])
def test_what_a_connected_user_asks_reaches_the_chat(w, text):
    w.link()
    w.say(text)
    assert w.to_chat == [text] and w.shows(text)


def test_a_long_question_is_not_taken_for_a_recovery_phrase(w):
    text = "how do I open a Nado account with my phone wallet and add money"
    w.tap("x:start:connect")
    w.say(text)
    assert w.to_chat == [text] and w.shows(text)


def test_an_address_is_taken_after_a_restart(w):
    w.accept()
    w.tap("x:start:connect")
    w.restart()
    w.say(WALLET)
    assert "Save this trading key" in w.last.text


def test_an_address_of_a_connected_user_goes_on_to_the_chat(w):
    w.link()
    w.say(OTHER)
    assert w.to_chat == [OTHER] and w.waiting() is None


def test_a_wallet_in_use_is_not_replaced(w):
    secret = _at_step_two(w)
    w.refusal = "This wallet is still in use by GRID BTC <mainnet>."
    w.press("I have saved it")
    assert w.saved == [] and "still in use by GRID BTC &lt;mainnet&gt;" in w.last.text and w.waiting() == secret
    w.refusal = None
    w.press("Try again")
    assert len(w.saved) == 1


def test_a_running_bot_of_the_same_wallet_is_not_hidden_by_no_bot_running(w):
    _at_step_two(w)
    w.runs["mainnet"] = {"running": True, "strategy": "grid", "product": "BTC"}
    w.press("I have saved it")
    assert w.shows("HOME mainnet") and not w.shows("No bot running")


def test_unknown_figures_are_loading_not_zero(w):
    _at_step_two(w)
    w.synced(stale=True, total=0)
    w.press("I have saved it")
    assert "Your account is loading" in w.last.text and "$0.00" not in w.last.text


def test_previews_of_the_old_wallet_are_dropped(w):
    _at_step_two(w)
    w.ctx.user_data["trade_card_session"] = {"network": "mainnet"}
    w.press("I have saved it")
    assert "trade_card_session" not in w.ctx.user_data


def test_both_sides_hear_that_the_wallet_moved(w):
    _at_step_two(w)
    w.detached = [{"telegram_id": 5, "language": "fr", "was_running": True}]
    w.press("I have saved it")
    assert w.notices[0][0] == 5 and w.notices[0][1].startswith("<b>Un autre compte Telegram a remplacé votre clé de trading</b>")
    assert w.notices[0][2] is not None
    assert "Another Telegram account ran a bot on this wallet" in w.last.text and w.button("Home")
    assert "Its orders and its position were left open" in w.last.text


def test_the_service_failing_while_saving_keeps_the_key(w, monkeypatch):
    secret = _at_step_two(w)

    def down(*_a):
        raise RuntimeError("db down")

    monkeypatch.setattr(start, "save_linked_signer", down)
    w.press("I have saved it")
    assert w.waiting() == secret and w.saved == [] and "Connected" not in w.last.text


# ── the network of the first message ────────────────────────────

def test_the_first_message_can_change_to_test_money(w):
    w.command("start")
    w.press("Use test money")
    assert w.row["network_mode"] == "testnet" and w.last.photo and "Testnet" in w.last.text
    w.tap("x:start:net:t")
    assert w.switches == ["testnet"], "a second tap changes nothing"


@pytest.mark.parametrize("why", ["connected", "running"])
def test_with_an_account_or_a_bot_the_network_is_reviewed_first(w, why):
    if why == "connected":
        w.link()
    else:
        w.plans = [{"plan_id": "p1"}]
    w.tap("x:start:net:t")
    assert w.switches == [] and "Switch from Mainnet to Testnet, test money?" in w.last.text


def test_a_refused_change_is_said(w):
    from src.nadobro.strategy.network_switch import ERR_NOT_CONFIRMED, NetworkSwitchResult

    w.switch_result = NetworkSwitchResult(False, "mainnet", "testnet", error=ERR_NOT_CONFIRMED)
    w.tap("x:start:net:t")
    assert "Still on Mainnet" in w.last.text and w.row["network_mode"] == "mainnet"


def test_an_unknown_network_does_nothing(w):
    w.row["network_mode"] = None
    w.tap("x:start:net:t")
    assert w.switches == [] and "Couldn't check which network" in w.last.text


# ── before an account is connected ──────────────────────────────

@pytest.mark.parametrize("data", ["nav:main", "nav:refresh", "nav:trade", "onboarding:resume", "nav:quick_start"])
def test_home_and_trade_show_how_far_connecting_has_come(w, data):
    w.tap(data)
    assert w.last.text.startswith(WELCOME) and w.button("Connect my Nado account")
    _at_step_two(w)
    w.tap(data)
    assert "One step left: save the trading key on Nado for 0x7a3f…91c2" in w.last.text


@pytest.mark.parametrize("data, shows, language", [
    ("onb:accept_tos", "<b>Send the wallet address", "en"), ("onb:lang:fr", "<b>Tradez votre compte Nado depuis ce chat</b>", "fr")])
def test_the_buttons_of_the_old_first_message_still_work(w, data, shows, language):
    w.tap(data)
    assert w.last.text.startswith(shows) and w.row["language"] == language


# ── help and the menu ───────────────────────────────────────────

@pytest.mark.parametrize("linked", [True, False])
def test_help(w, linked):
    if linked:
        w.link()
    w.command("help")
    first = [b.callback_data for b in w.last.keyboard.inline_keyboard[0]]
    assert "To trade, type a line like this" in w.last.text and first == ["nav:trade" if linked else "x:start:connect"]
    text = w.last.text
    w.tap("nav:help", w.post("older"))
    assert w.last.text == text


def test_the_command_menu_has_seven_commands_in_every_language():
    from src.nadobro.handlers.commands import set_command_menu

    menus = {}

    class Bot:
        async def set_my_commands(self, menu, language_code=None):
            menus[language_code] = [(c.command, c.description) for c in menu]

    asyncio.run(set_command_menu(Bot()))
    assert set(menus) == {None, "zh", "fr", "ar", "ru", "ko"}
    for menu in menus.values():
        assert [name for name, _ in menu] == ["start", "status", "portfolio", "trade", "stop", "stop_all", "help"]
    assert len({tuple(m) for m in menus.values()}) == 6


def test_portfolio_without_an_account_is_the_step_to_connect_one(w):
    w.command("portfolio")
    assert w.button("Connect my Nado account") and "$0" not in w.last.text


@pytest.mark.parametrize("button", ["portfolio:view", "portfolio:refresh:7d", "portfolio:orders", "pos:view",
                                    "portfolio:close_all_confirm:mainnet"])
def test_the_portfolio_button_without_an_account_too(w, button):
    w.tap(button)
    assert w.button("Connect my Nado account") == "x:start:connect" and "$0" not in w.last.text


def test_starting_a_bot_without_an_account_too(w, monkeypatch):
    from src.nadobro.users import settings_service

    monkeypatch.setattr(settings_service, "get_bot_state_raw", w.kv.get)
    monkeypatch.setattr(settings_service, "set_bot_state",
                        lambda key, value: w.kv.__setitem__(key, value if isinstance(value, str) else json.dumps(value)))
    monkeypatch.setattr(settings_service, "get_last_strategy_session", lambda *_a: None)
    w.tap("strategy:start:grid:BTC:mainnet")
    assert w.button("Connect my Nado account") == "x:start:connect"


@pytest.mark.parametrize("command, view", [("portfolio", "portfolio:view"), ("trade", "nav:trade")])
def test_portfolio_and_trade_open_the_same_page_as_their_buttons(w, monkeypatch, command, view):
    from src.nadobro.handlers import messages

    dispatch = AsyncMock()
    monkeypatch.setattr(messages, "_dispatch_reply_button", dispatch)
    w.command(command)
    assert dispatch.await_args.args[2:4] == (UID, view)
