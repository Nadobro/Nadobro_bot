"""Whole ways through the bot, tapped and typed as a user does (see ``_journey_rig``)."""
import re

import pytest

from src.nadobro.handlers.pnl_cards import run_figures
from tests.services.test_ledger_review_db import _db_reachable
from tests.strategy._journey_rig import UID, journey  # noqa: F401 - journey is a fixture

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")
TRADER = "0x" + "ab" * 20
MAKERS = ("grid", "mid", "rgrid", "dgrid")
BOTS = (*MAKERS, "vol", "dn", "copy")
# The price of what the bot bought at $100,000 when a $200 run is past -$10 and past +$100.
ENDS = {**dict.fromkeys(MAKERS, (99_080, 110_200)), "vol": (95_050, 150_400), "dn": (95_050, 150_800),
        "copy": (96_000, 140_300)}


def set_up(j, bot):
    """From Home to the review of a run with $200, a 5% stop loss and a 50% take profit."""
    j.say("/start")
    if bot == "copy":
        j.tap("Other bots"), j.tap("Copy trading"), j.say(TRADER)
        for page, value in (("Total", "200"), ("Stop loss", "5%"), ("Take profit", "50%")):
            j.tap(page), j.say(value)
        return
    if bot in MAKERS:
        j.tap("Market Maker"), j.tap(f"x:mm:mode:{bot}"), j.tap("Back"), j.tap("Margin"), j.say("200"), j.tap("Back")
        j.tap("Advanced"), j.tap("Take profit"), j.say("50%")
        j.tap("x:mm:sl"), j.say("5%")
        j.tap("x:mm:review")
        return
    j.tap("Other bots"), j.tap({"vol": "Volume", "dn": "Delta Neutral"}[bot])
    j.tap({"vol": "Per order", "dn": "Per side"}[bot]), j.say("200")
    j.tap("Stop loss"), j.say("5%"), j.tap("Take profit"), j.say("50%")
    j.tap("Review")


def start(j, bot):
    set_up(j, bot)
    review = j.text
    j.tap(next(label for label in j.keys if label in ("Start with real money", "Agree and start")))
    if bot == "copy":
        j.trader = {2: 0.05}
        j.poll()
    elif bot in MAKERS:
        j.bot_buys(2, 0.01)
    else:
        j.bot_buys(1, 0.002)
        if bot == "dn":
            j.bot_buys(2, -0.002)
    if bot != "copy":
        j.look(safety_only=False)       # the first full look: the bot is no longer "starting"
    j.later()
    return review


def judged(j, bot):
    """What its stop loss and take profit see now. A copy's take profit needs two readings."""
    if bot != "copy":
        return j.look()
    said = j.poll()
    for mirror in j.copies._TP_BREACH_FIRST_SEEN:
        j.copies._TP_BREACH_FIRST_SEEN[mirror] -= 60
    return said + j.poll()


def running_card(j, bot):
    j.later()
    j.tap("nav:main")
    if bot == "copy":
        j.tap("copy:hub")
        j.tap("0xabab")
    else:
        j.tap("strategy:status")
    return j.text


def amount(text):
    """The result a message begins with, in cents."""
    text = re.sub(r"^\$[\d,]+ traded for ", "−", text)           # what the volume has cost
    text = re.sub(r"^\$[\d,]+ traded, ", "", text)
    sign, number = re.search(r"([−+]?)\$([\d,]+\.\d\d)", text).groups()
    return round(float(number.replace(",", "")) * 100) * (-1 if sign == "−" else 1)


def cash(j):
    return round((j.nado.coins[0] - 5_000) * 100)


def moved(j, bot, price):
    j.nado.price[1 if bot in ("vol", "dn") else 2] = float(price)


@pytest.mark.parametrize("ending", ["stop loss", "take profit"])
@pytest.mark.parametrize("bot", BOTS)
def test_two_hundred_dollars_with_5_and_50_percent(journey, bot, ending):  # noqa: F811
    j = journey()
    review = start(j, bot)
    assert "−$10.00" in review and "+$100.00" in review

    down, up = ENDS[bot]
    moved(j, bot, 100_000 + ((down if ending == "stop loss" else up) - 100_000) * 0.9)
    assert judged(j, bot) == []
    card = running_card(j, bot)
    limit = "−$10.00" if ending == "stop loss" else "+$100.00"
    assert limit in card and ", running " in card, card
    worth = j.nado.coins[0] - 5_000 + sum(j.nado.coins.get(p, 0) * j.nado.price[p] for p in (1, 3)) + sum(
        b * j.nado.price[p] + j.nado.paid[p] for p, b in j.nado.pos.items())
    assert abs(amount(card) - round(worth * 100)) <= 1, (card, worth)

    moved(j, bot, down if ending == "stop loss" else up)
    (how, said, keys), = judged(j, bot)
    assert how == "photo" and ending in said and "Home" in keys
    assert not j.nado.pos and not j.nado.coins.get(1)
    before, fees = run_figures(j.cards[-1])
    assert abs(amount(said) - cash(j)) <= 1, said                    # what the wallet really got
    assert round((before - type(before)(fees)) * 100) == amount(said)       # what the picture prints
    assert (amount(said) <= -990) if ending == "stop loss" else (amount(said) >= 10_000), said

    j.later()
    j.tap("nav:main")
    assert "running" not in j.text.lower().replace("no bot is running", "").replace("no bot running", ""), j.text


def quiet(j):
    """No run is judged or shown any more, and nothing it held is left."""
    assert not j.nado.pos and not j.nado.coins.get(1)
    j.later()
    j.tap("nav:main")
    assert "No positions. No bot running." in j.text, j.text


def test_the_card_of_a_market_maker_names_every_end(journey):  # noqa: F811
    j = journey()
    set_up(j, "grid")
    j.tap("x:mm:time"), j.say("2h"), j.tap("x:mm:review")
    j.tap("Start with real money")
    j.bot_buys(2, 0.01)
    j.look(safety_only=False)
    card = running_card(j, "grid")
    assert "−$10.00 ─" in card and "Take profit  +$100.00\n" in card and "Time limit  2h\n" in card, card


def test_the_time_limit_ends_a_market_maker(journey):  # noqa: F811
    j = journey()
    set_up(j, "grid")
    j.tap("x:mm:time"), j.say("2h"), j.tap("x:mm:review")
    j.tap("Start with real money")
    j.bot_buys(2, 0.01)
    j.look(safety_only=False)
    j.br._save_state(UID, "mainnet", {**j.state, "started_at": "2020-01-01T00:00:00+00:00"})
    said = j.look()
    assert [how for how, *_ in said] == ["photo"] and "time limit" in said[0][1].lower(), said
    assert abs(amount(said[0][1]) - cash(j)) <= 1
    quiet(j)


def test_delta_neutral_says_when_it_closes_although_no_time_was_chosen(journey):  # noqa: F811
    j = journey()
    start(j, "dn")
    card = running_card(j, "dn")
    assert re.search(r"Closes in  (59m|1h)", card), card


@pytest.mark.parametrize("bot", BOTS)
def test_stop_all_gives_the_result_and_the_card_of_every_run(journey, bot):  # noqa: F811
    j = journey()
    start(j, bot)
    said = j.say("/stop_all")
    photos = [text for how, text, _ in said if how == "photo"]
    assert len(photos) == 1 and len(j.cards) == 1, said
    assert abs(amount(photos[0]) - cash(j)) <= 1, photos
    quiet(j)


@pytest.mark.parametrize("bot", BOTS)
def test_stop_asks_first_and_then_gives_the_result_once(journey, bot):  # noqa: F811
    j = journey()
    start(j, bot)
    held = {**j.nado.pos}, j.nado.coins.get(1)
    j.say("/stop")
    assert ({**j.nado.pos}, j.nado.coins.get(1)) == held, "asking closes nothing"
    said = j.tap(next(data for data in j.keys.values() if "stop" in data))
    assert len(j.cards) == 1, said
    assert abs(amount(next(text for how, text, _ in said if how == "photo")) - cash(j)) <= 1
    quiet(j)


def test_a_network_switch_gives_the_result_of_the_bot_it_stopped(journey):  # noqa: F811
    j = journey()
    start(j, "grid")
    j.tap("home:mode")
    said = j.tap(next(data for data in j.keys.values() if ":go:" in data or "switch" in data))
    assert len(j.cards) == 1, said
    assert abs(amount(next(text for how, text, _ in said if how == "photo")) - cash(j)) <= 1
    assert not j.nado.pos


def restart(j):
    j.mp.setattr(j.br, "BOOT_ID", "another boot")
    j._run(j.br.boot_stand_down_strategies)
    return j._run(j.copies.boot_stand_down_mirrors)


def test_a_restart_says_what_volume_left_open(journey):  # noqa: F811
    j = journey()
    start(j, "vol")
    restart(j)
    j.later()
    j.tap("nav:main")
    assert "0.002 BTC bought" in j.text and "loading" not in j.text, j.text
    assert j.nado.coins[1] == 0.002, "a restart closes nothing"


@pytest.mark.parametrize("language", ["en", "zh", "fr", "ar", "ru", "ko"])
def test_a_restart_pauses_a_copy_and_says_so(journey, language):  # noqa: F811
    j = journey(language=language)
    j.tap("copy:hub"), j.say(TRADER)
    j.tap(next(data for data in j.keys.values() if ":go:" in data))
    j.trader = {2: 0.05}
    j.poll()
    j.copies.set_copy_bot_app(type("App", (), {"bot": j.bot})())
    restart(j)
    assert j.nado.pos and "0xabab…abab" in j.text and "Mainnet" in j.text
    assert "mirror" not in j.text and "⏸" not in j.text
    resume = next(label for label, data in j.keys.items() if data.startswith("copy:resume"))
    assert ("Resume" in resume) == (language == "en") and "▶" not in resume
    j.trader = {2: 0.1}
    held = {**j.nado.pos}
    j.poll()
    assert j.nado.pos == held, "a paused copy opens nothing"


@pytest.mark.parametrize("language", ["en", "zh", "fr", "ar", "ru", "ko"])
def test_two_trades_too_fast_after_each_other(journey, language):  # noqa: F811
    j = journey(language=language)
    for size in ("$200", "$300"):
        j.say(f"long BTC {size} 5x")
        j.tap(next(data for data in j.keys.values() if ":go:" in data))
    assert "Rate limit" not in j.text and ("Too soon after your last trade" in j.text) == (language == "en")
    assert j.nado.pos[2] == 0.002


def test_connecting_step_by_step(journey, monkeypatch):  # noqa: F811
    from cryptography.fernet import Fernet

    from src.nadobro.handlers.taps import start as steps
    from src.nadobro.venue import nado_client

    j, saved = journey(connected=False), []
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(nado_client, "get_or_create_readonly_client", lambda *_a, **_k: j.nado)
    monkeypatch.setattr(steps, "read_signer_registration", lambda *_a: bool(saved))

    j.say("/start")
    j.tap("Connect my Nado account"), j.say("0x123")
    assert "not a wallet address" in j.text
    j.say("0x" + "cd" * 20)
    assert "Save this trading key on Nado" in j.text
    j.tap("I have saved it")
    assert "Nado does not show this key yet" in j.text
    saved.append(True)
    j.tap("Check again")
    assert "Connected" in j.text and "$5,000.00" in j.text
    j.say("long BTC $200 5x")
    assert "Open BTC long" in j.keys


def test_no_database_write_on_the_event_loop_when_a_menu_is_opened(journey, monkeypatch):  # noqa: F811
    import threading

    from src.nadobro.handlers import state_reset

    j, threads = journey(), []
    real = state_reset._clear_persisted_pending
    monkeypatch.setattr(state_reset, "_clear_persisted_pending",
                        lambda uid: (threads.append(threading.current_thread()), real(uid))[1])
    j.tap("nav:main"), j.tap("nav:strategy_hub"), j.say("🏠 Home")
    assert threads and threading.main_thread() not in threads
