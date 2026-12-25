"""The message of a run that the user did not stop: the real rails, stop and screens over the
in-memory Nado of ``_life_rig``."""
from __future__ import annotations

import asyncio
import functools
import json

import pytest
from _daily_rig import NET, UID, buttons, daily  # noqa: F401
from _life_rig import OTHER_WALLET

from src.nadobro.handlers.taps import endings
from src.nadobro.strategy import pending_cleanup, run_endings


class Bot:
    def __init__(self):
        self.sent: list = []
        self.at_send = None

    async def _send(self, how, chat_id, text, reply_markup):
        assert chat_id == UID
        if self.at_send:
            self.at_send()
        self.sent.append((how, text.replace("<b>", "").replace("</b>", ""), buttons(reply_markup)))

    async def send_message(self, chat_id, text, reply_markup=None, **_k):
        await self._send("text", chat_id, text, reply_markup)

    async def send_photo(self, chat_id, photo, caption="", reply_markup=None, **_k):
        await self._send("photo", chat_id, caption, reply_markup)


@pytest.fixture
def bot(daily, monkeypatch):  # noqa: F811
    bot = Bot()
    run_endings.set_sender(functools.partial(endings.report, bot))
    monkeypatch.setattr(endings, "every_result_card", lambda _u: True)
    yield bot
    run_endings.set_sender(None)


async def _cycle(rig):
    await rig.job(safety_only=True)
    while run_endings._telling:
        await asyncio.sleep(0.005)


def _loses(rig, pct, *, strategy="grid", **state):
    rig.bot(strategy, **{"sl_pct": 5.0, **state})
    # The saved settings are merged into the run in every cycle.
    rig.settings = {"sl_pct": state.get("sl_pct", 5.0), "tp_pct": state.get("tp_pct", 0.0)}
    rig.holds(0.0012)
    rig.closes()
    rig.pnl(pct)
    rig.snap.update(has_position=True)


def test_a_stop_loss_arrives_as_the_card_with_the_approved_text(daily, bot):  # noqa: F811
    _loses(daily, -6.0)

    def everything_is_done():
        assert not daily.venue.pos and not pending_cleanup.list_entries(UID, NET), "the message came before the end"

    bot.at_send = everything_is_done
    asyncio.run(_cycle(daily))
    ((how, text, keys),) = bot.sent
    assert how == "photo" and text == "+$1.42 after fees\nBTC Grid stopped at your stop loss of −$5.00"
    assert keys["Set up again"] == "strategy:preview:grid" and not daily.notes


@pytest.mark.parametrize("strategy, pnl, fees", [
    ("grid", 0.125, 0.125), ("grid", -2.675, 0.005), ("mid", 1.005, 0.334), ("dn", 1.004, 0.334), ("dn", -0.125, 0.335)])
def test_the_words_agree_to_the_cent_with_what_the_card_prints(daily, bot, monkeypatch, strategy, pnl, fees):  # noqa: F811
    from src.nadobro.portfolio import pnl_card_type_b as card

    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_builder.build_type_b_card_data", lambda *_a: {
        "strategy": strategy, "pnl": pnl, "net_fees": fees, "volume": 2560.0})
    state = daily.bot(strategy)
    daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
    daily.sessions[1].update(status="stopped", stop_reason="time_limit")
    screen, _png = asyncio.run(endings.conclude(UID, NET, 1))
    def figures(line):
        return line.replace("<b>", "").replace("</b>", "").replace("\u2212", "-").replace("$", "").replace("+", "").split()

    # Under the card the fees are not repeated; the same line without the card names them.
    after, *said = figures(screen.text.split("\n")[0])
    bare, _word, paid, *_rest = figures(screen.bare)
    assert said == ["after", "fees"] and bare == after
    shown, printed_fees = (float(f(v).replace("$", "")) for f, v in ((card._fmt_pnl, pnl), (card._fmt_fees, fees)))
    assert float(paid) == printed_fees
    assert float(after) == pytest.approx(shown if strategy == "dn" else shown - printed_fees)


def test_the_message_waits_for_the_trigger_sweep(daily, bot, monkeypatch):  # noqa: F811
    _loses(daily, -6.0)
    order = []

    async def sweep(*_a, **_k):
        order.append("sweep")
        return True

    monkeypatch.setattr(daily.br, "_clear_stopped_run_triggers", sweep)
    bot.at_send = lambda: order.append("message")
    asyncio.run(_cycle(daily))
    assert order == ["sweep", "message"]


@pytest.mark.parametrize("sweep", ["not confirmed", "fails", "hangs"])
def test_trigger_orders_that_may_be_left_are_never_called_cancelled(daily, bot, monkeypatch, sweep):  # noqa: F811
    _loses(daily, -6.0)
    monkeypatch.setattr(daily.br, "_SESSION_ENGINE_STOP_SECONDS", 0.05)

    async def swept(*_a, **_k):
        if sweep == "fails":
            raise RuntimeError("429")
        if sweep == "hangs":
            await asyncio.sleep(0.3)
        return False

    monkeypatch.setattr(daily.br, "_clear_stopped_run_triggers", swept)
    daily.snapshot["trigger_orders_unknown"] = True
    asyncio.run(_cycle(daily))
    ((how, text, _keys),) = bot.sent
    assert how == "text" and "orders may still be open" in text and "cancelled  yes" not in text


def test_a_close_that_nado_did_not_confirm_is_said_with_the_estimate(daily, bot):  # noqa: F811
    _loses(daily, -6.0)
    daily.venue.positions_error = daily.sync_error = RuntimeError("429")
    asyncio.run(_cycle(daily))
    ((how, text, keys),) = bot.sent
    # What may still be open is the first line. How the run ended comes under it.
    assert how == "text" and text.startswith("Your BTC position may still be open\nBTC Grid stopped at your stop loss\n")
    assert "Result  about −$6.00 after fees" in text
    assert "closed" not in text
    assert keys["Check again"] == "x:res:check:m:1"


def test_a_safety_close_shows_its_card_only_on_tap(daily, bot):  # noqa: F811
    _loses(daily, -11.0, sl_pct=0.0)
    asyncio.run(_cycle(daily))
    ((how, text, keys),) = bot.sent
    assert how == "text" and text == "+$1.42 after $0.64 in fees\nBTC Grid stopped at its safety limit"
    assert keys["See the card"] == "portfolio:share_pnl:1"


def test_a_user_who_wants_cards_on_request_gets_the_words(daily, bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(endings, "every_result_card", lambda _u: False)
    _loses(daily, -6.0)
    asyncio.run(_cycle(daily))
    ((how, text, keys),) = bot.sent
    assert how == "text" and "See the card" in keys
    assert text == "+$1.42 after $0.64 in fees\nBTC Grid stopped at your stop loss of −$5.00"


def test_the_choice_that_cannot_be_read_does_not_hide_the_card(daily, bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(endings, "every_result_card", lambda _u: 1 / 0)
    _loses(daily, -6.0)
    asyncio.run(_cycle(daily))
    assert bot.sent[0][0] == "photo"


def test_the_old_notice_comes_when_the_result_cannot_be_read(daily, bot, monkeypatch):  # noqa: F811
    async def fails(*_a, **_k):
        raise RuntimeError("no database")

    monkeypatch.setattr(endings, "conclude", fails)
    _loses(daily, -6.0)
    asyncio.run(_cycle(daily))
    assert not bot.sent and any("SL hit" in n for n in daily.notes)


def test_the_result_is_in_the_language_of_the_user(daily, bot):  # noqa: F811
    daily.user.language = "fr"
    _loses(daily, -6.0)
    asyncio.run(_cycle(daily))
    assert bot.sent[0][1] == "+$1.42 après frais\nBTC Grid arrêté à votre stop loss de −$5.00"


def test_a_run_of_another_wallet_says_that_nothing_was_closed(daily, bot):  # noqa: F811
    daily.bot(wallet_address=OTHER_WALLET)
    daily.holds(0.0012)
    asyncio.run(_cycle(daily))
    ((how, text, _keys),) = bot.sent
    assert how == "text" and "its wallet is no longer linked" in text and daily.venue.pos


@pytest.mark.parametrize("stop_left, line", [(True, "Stop loss  still on Nado"), (False, "🔴 No stop loss")])
def test_a_restart_says_what_is_open_and_whether_a_stop_is_left(daily, bot, stop_left, line):  # noqa: F811
    daily.bot()
    daily.holds(0.5)
    if stop_left:
        daily.venue.orders = [{"product_id": 2, "digest": "0xstop", "is_trigger": True, "order": {
            "product_id": 2, "order": {"amount": -0.5},
            "trigger": {"price_trigger": {"price_requirement": {"oracle_price_below": "90"}}}}}]
    state = daily.state()
    ending = run_endings.RunEnding(UID, NET, 1, run_endings.RESTARTED, closed=False)
    daily.sessions[1].update(status="stopped", stop_reason=run_endings.RESTARTED)
    daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
    assert asyncio.run(endings.report(bot, ending)) is True
    ((_how, text, _keys),) = bot.sent
    assert text.split("\n")[:3] == ["0.5 BTC long is still open, about $50.00", "BTC Grid stopped by a restart", line]
    assert ("🔴 No stop loss" in text) is not stop_left


def test_a_liquidation_or_safety_close_never_brings_the_picture_by_itself(monkeypatch):
    monkeypatch.setattr(endings, "every_result_card", lambda _u: True)
    assert asyncio.run(endings.picture_wanted(UID)) is True
    assert all(asyncio.run(endings.picture_wanted(UID, e)) is False for e in run_endings.QUIET)
