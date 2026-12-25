"""The copy trading pages: whom to copy, the limits, the start, and the copies that run."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from src.nadobro import i18n
from src.nadobro.screens.bots import CopySetup
from tests.handlers.taps_rig import OWN, UID, rig, swap  # noqa: F401 - rig is a fixture

WHO = "0x" + "c1" * 20
OTHER = "0x" + "d2" * 20


@pytest.fixture
def copies(rig, monkeypatch):  # noqa: F811
    from src.nadobro.models import database
    from src.nadobro.trading import copy_discovery, copy_service
    from src.nadobro.users import admin_service

    rig.copies, rig.calls, rig.answer = [], [], (True, "done")
    rig.leaders = [{"wallet_address": WHO, "roi": 0.25, "active_days": 30, "rank": 1}]

    def add(wallet=WHO, mirror=9, **more):
        rig.copies.append({
            "mirror_id": mirror, "wallet": wallet, "network": "mainnet", "margin_per_trade": 100.0, "max_leverage": 10.0,
            "cumulative_stop_loss_pct": 20.0, "cumulative_take_profit_pct": 0.0, "total_allocated_usd": 500.0,
            "net_pnl": -12.5, "open_positions": 2, "paused": False, "stop_requested": False,
            "exits_work_paused": True,
            "created_at": 1_700_000_000, "checked_at": time.time(), "close_fee_usd": 0.5, **more})

    def does(name, change=lambda *a, **k: None):
        def called(*args, **kwargs):
            rig.calls.append((name, args, kwargs))
            if isinstance(rig.answer, Exception):
                raise rig.answer
            if rig.answer[0]:
                change(*args, **kwargs)
            return rig.answer
        monkeypatch.setattr(copy_service, name, called)

    def listed(_uid, network=None):
        if rig.nado_down:
            raise RuntimeError("database")
        return [dict(c) for c in rig.copies]

    def set_to(**values):
        return lambda _uid, mirror, *_a: next(c for c in rig.copies if c["mirror_id"] == mirror).update(values)

    rig.add, rig.wallet_of_copy = add, OWN
    monkeypatch.setattr(database, "get_copy_mirror", lambda _id: {"follower_address": rig.wallet_of_copy})
    monkeypatch.setattr(copy_service, "get_user_copies", listed)
    monkeypatch.setattr(copy_service, "add_trader", lambda *_a, **_k: (True, "ok", 7))
    monkeypatch.setattr(copy_service, "get_available_traders", lambda *_a: [{"id": 7, "wallet": WHO}])
    monkeypatch.setattr(copy_discovery, "leaderboard_page", lambda page=0: SimpleNamespace(
        rows=rig.leaders, available=rig.leaders is not None, has_more=True))
    swap(monkeypatch, admin_service, "is_admin", lambda *_a: False)
    does("start_copy", lambda *_a, **_k: add())
    does("pause_copy", set_to(paused=True))
    does("resume_copy", set_to(paused=False))
    does("stop_copy", lambda *_a: rig.copies.clear())
    does("set_copy_exit", lambda _uid, mirror, what, share: set_to(**{
        {"sl": "cumulative_stop_loss_pct", "tp": "cumulative_take_profit_pct"}[what]: share})(_uid, mirror))
    monkeypatch.setattr(rig.copying, "_totals", lambda *_a: (-13.0, {"run": 7, "volume": 900.0}))
    rig.every_card = True
    swap(monkeypatch, rig.ss, "every_result_card", lambda _uid: rig.every_card)
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_type_b.generate_type_b_card", lambda _card: b"run")
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_type_a.generate_type_a_card", lambda _card: b"trade")
    return rig


def _names(copies):
    return [name for name, _args, _kwargs in copies.calls]


# ── whom to copy ────────────────────────────────────────────────

def test_somebody_who_copies_nobody_is_asked_whom_to_copy(copies):
    assert "send a Nado wallet address" in copies.tap("copy:hub")
    copies.say(WHO)
    assert copies.ctx.user_data["copy_setup"] == CopySetup(WHO, 500, 100, 10, 100, 0)
    assert "Per trade: $100" in copies.buttons and "Stop loss: $100" in copies.buttons
    copies.say(OTHER)
    assert copies.chat == [OTHER], "an address belongs to the page that asked for it"


@pytest.mark.parametrize("sent", ["0x1234", OWN, "0x" + "ab" * 32, "word " * 11 + "word"])
def test_what_is_not_a_wallet_to_copy(copies, sent):
    copies.tap("x:copy:who")
    copies.say(sent)
    assert "copy_setup" not in copies.ctx.user_data and sent not in copies.text or copies.chat
    if sent == OWN:
        assert "own wallet" in copies.text


def test_the_leaderboard(copies):
    assert "+25" in copies.tap("copy:lb:0")
    assert copies.button("copy:lb:1:")
    copies.tap(copies.button("copy:lb:follow:"))
    assert copies.ctx.user_data["copy_setup"].trader == WHO
    copies.leaders = None
    copies.tap("copy:lb:0:pnl")
    assert "+25" not in copies.text and not any(d.startswith("copy:lb:follow") for d in copies.buttons.values())


def test_the_list_of_several_copies(copies):
    copies.add()
    copies.add(OTHER, 10, paused=True, net_pnl=4.0)
    copies.add("0x" + "e3" * 20, 11, network="testnet")
    copies.tap("copy:hub")
    assert {"x:copy:run:9", "x:copy:run:10", "x:copy:who"} <= set(copies.buttons.values())
    assert "x:copy:run:11" not in copies.buttons.values()
    copies.tap(f"copy:lb:follow:{WHO}")
    assert "x:copy:stop:m:9" in copies.buttons.values(), "the copy of this trader that is there already"


@pytest.mark.parametrize("data", ["copy:hub", "copy:dashboard", "x:copy:run:9", "x:copy:set:9", "x:copy:stop:m:9",
                                  "x:copy:stopok:m:9", "x:copy:exit:m:9:sl:50"])
def test_copies_that_cannot_be_read_are_not_no_copies(copies, data):
    copies.add()
    copies.nado_down = True
    copies.tap(data)
    assert "read" in copies.text and "$" not in copies.text and not copies.calls


# ── the limits ──────────────────────────────────────────────────

@pytest.mark.parametrize("page, text, field, value", [
    ("total", "1000", "total", 1000), ("total", "50", "total", None), ("total", "450", "total", 450),
    ("trade", "$250", "per_trade", 250), ("trade", "50", "per_trade", None), ("lev", "20", "leverage", 20),
    ("lev", "41", "leverage", None), ("sl", "50", "stop_loss", 50), ("sl", "10%", "stop_loss", 50), ("sl", "0", "stop_loss", 0),
    ("tp", "250", "take_profit", 250), ("tp", "1", "take_profit", 1)])
def test_a_typed_limit(copies, page, text, field, value):
    copies.tap(f"copy:lb:follow:{WHO}")
    before = copies.ctx.user_data["copy_setup"]
    copies.tap(f"x:copy:{page}")
    copies.say(text)
    draft = copies.ctx.user_data["copy_setup"]
    assert float(getattr(draft, field)) == (float(getattr(before, field)) if value is None else value)
    assert not copies.chat


def test_typed_limits_with_many_decimals_start_as_they_are_shown(copies):
    copies.tap(f"copy:lb:follow:{WHO}")
    for page, text in (("total", "999999.987654"), ("trade", "4999.987654"), ("lev", "39.87654"), ("sl", "99.98%"), ("tp", "199.98%")):
        copies.tap(f"x:copy:{page}")
        copies.say(text)
    copies.tap(copies.button("x:copy:go:"))
    (_name, _args, given), = copies.calls
    assert (given["total_allocated_usd"], given["margin_per_trade"], given["max_leverage"]) == (999999.99, 4999.99, 39.9)


def test_nothing_below_the_smallest_trade_of_the_service_is_offered(copies):
    from src.nadobro.trading.copy_service import MIN_MARGIN_PER_TRADE

    copies.tap(f"copy:lb:follow:{WHO}")
    copies.tap("x:copy:trade")
    offered = [float(d.rsplit(":", 1)[1]) for d in copies.buttons.values() if d.startswith("x:copy:trade:")]
    assert min(offered) == MIN_MARGIN_PER_TRADE == 100
    copies.tap("x:copy:trade:50")
    assert copies.ctx.user_data["copy_setup"].per_trade == 100


# ── the start ───────────────────────────────────────────────────

def _go(copies):
    copies.tap(f"copy:lb:follow:{WHO}")
    return copies.button("x:copy:go:")


def test_a_copy_starts_once_with_what_was_shown(copies):
    go = _go(copies)
    copies.tap(go, go)
    copies.tap(go)
    (_name, args, given), = copies.calls
    assert args == (UID, 7) and given == {
        "network": "mainnet", "margin_per_trade": 100.0, "max_leverage": 10.0, "total_allocated_usd": 500.0,
        "cumulative_stop_loss_pct": 20.0, "cumulative_take_profit_pct": 0.0}
    assert "copy_setup" not in copies.ctx.user_data


def test_an_older_green_button_starts_nothing(copies):
    go = _go(copies)
    copies.tap("x:copy:total:1000")
    copies.tap(go)
    assert not copies.calls and copies.button("x:copy:go:") != go
    go = copies.button("x:copy:go:")
    copies.network = "testnet"
    copies.tap(go)
    assert not copies.calls
    copies.network = "mainnet"
    copies.ctx.user_data.clear()            # a restart
    copies.tap(go)
    assert not copies.calls


def test_what_keeps_a_copy_from_starting(copies):
    go = _go(copies)
    copies.wallet = (False, "Your trading key was removed.")
    assert "Your trading key was removed." in copies.tap(go)
    copies.wallet, copies.onboarded = (True, ""), False
    copies.tap(go)
    copies.onboarded = True
    assert not copies.calls
    for answer in ((False, "You copy 3 traders already."), RuntimeError("boom")):
        copies.answer = answer
        copies.tap(go)
        assert not copies.copies
    copies.answer = (True, "")
    copies.tap(go)
    assert copies.copies


# ── a copy that runs ────────────────────────────────────────────

@pytest.mark.parametrize("typed, share", [("50", 10), ("30%", 30), ("0", 0), ("100", 20)])
def test_the_stop_loss_and_take_profit_of_a_running_copy(copies, typed, share):
    copies.add()
    for what in ("sl", "tp"):
        copies.tap("x:copy:set:9")
        copies.tap(copies.button(f"x:copy:exit:m:9:{what}"))
        copies.say(typed)
        assert copies.calls[-1] == ("set_copy_exit", (UID, 9, what, pytest.approx(share)), {})
        assert any("Stop loss" in b for b in copies.buttons), "the settings show the new value"


def test_a_value_that_does_not_fit_or_is_for_the_other_network_changes_nothing(copies):
    copies.add()
    for data in ("x:copy:exit:m:9:sl:501", "x:copy:exit:t:9:sl:50", "x:copy:exit:m:9:xx:50", "x:copy:exit:m:8:sl:50"):
        copies.tap(data)
        assert not copies.calls


def test_a_paused_copy_says_what_still_closes_it(copies):
    copies.add()
    copies.tap("x:copy:set:9")
    copies.tap(copies.button("x:copy:pause:"))
    assert "Stop loss  −$100.00" in copies.text and "The trader's closes are not followed" in copies.text
    assert "only after you resume" not in copies.text
    working = copies.text
    copies.copies[0]["exits_work_paused"] = False
    copies.tap("x:copy:run:9")
    assert "Your stop loss and take profit work again only after you resume." in copies.text
    assert copies.text != working, "limits that wait are never shown like limits that work"
    copies.tap("x:copy:set:9")
    assert "only after you resume" in copies.text
    copies.tap(copies.button("x:copy:resume:"))
    assert _names(copies) == ["pause_copy", "resume_copy"] and "paused" not in copies.text


def test_a_resume_works_only_on_the_network_of_its_button(copies):
    copies.add(paused=True)
    copies.network = "testnet"
    assert "another network" in copies.tap("x:copy:resume:m:9") and not copies.calls
    copies.network = "mainnet"
    copies.tap("x:copy:resume:m:9")
    assert _names(copies) == ["resume_copy"]


@pytest.mark.parametrize("checked", [None, 1_700_000_100])
def test_open_copies_that_nobody_values_have_no_known_result(copies, checked):
    copies.add(net_pnl=0.0, checked_at=checked)
    for data in ("copy:hub", "x:copy:run:9", "x:copy:stop:m:9"):
        assert "loading" in copies.tap(data) and "$0.00" not in copies.text and "Updated" not in copies.text
    copies.copies[0].update(open_positions=0, net_pnl=-3.0)
    assert "$3.00" in copies.tap("x:copy:run:9"), "with nothing open the result is final"


def test_the_check_before_a_stop_counts_the_fee_of_closing(copies):
    copies.add()
    assert "−$13.00" in copies.tap("x:copy:stop:m:9")


def test_a_resume_that_is_refused_is_said(copies):
    copies.add(paused=True)
    copies.answer = (False, "Not while the wallet is not linked.")
    assert "Not while the wallet is not linked." in copies.tap("x:copy:resume:m:9")


@pytest.mark.parametrize("data", ["x:copy:pause:t:9", "x:copy:resume:t:9", "x:copy:stopok:t:9", "x:copy:stopok:m:8"])
def test_a_button_of_another_network_or_copy_does_nothing(copies, data):
    copies.add(paused="resume" in data)
    copies.tap(data)
    assert not copies.calls


def test_a_stop_runs_once_and_ends_with_its_pnl_card(copies):
    copies.add()
    copies.tap("x:copy:stop:m:9")
    assert not copies.calls
    ok = copies.button("x:copy:stopok:")
    copies.copies[0]["open_positions"] = 3      # one more since: it is closed too
    copies.tap(ok, ok)
    assert _names(copies) == ["stop_copy"] and copies.photos == 1 and "$13.00" in copies.text


def test_with_cards_only_on_request_the_result_has_a_button_for_it(copies):
    copies.add()
    copies.every_card = False
    copies.tap("x:copy:stopok:m:9")
    assert not copies.photos and "$13.00" in copies.text
    assert "portfolio:share_pnl:7" in copies.buttons.values()


# ── what ends without a tap ─────────────────────────────────────

class Chat:
    """The bot of the poller. Nobody has tapped anything."""

    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((None, text, kw["reply_markup"]))

    async def send_photo(self, chat_id, photo, caption, **kw):
        self.sent.append((photo.getvalue(), caption, kw["reply_markup"]))


def _reported(copies, monkeypatch, **ending):
    from src.nadobro.portfolio import pnl_card_builder
    from src.nadobro.trading.copy_service import CopyEnding

    monkeypatch.setattr(pnl_card_builder, "build_copy_trade_card_data", lambda _uid, _network, position: {
        "unsupported": "not_found"} if position == 404 else {"base_symbol": "SOL", "pnl": 6.39, "fees": None})
    chat = Chat()
    told = asyncio.run(copies.copying.report(chat, CopyEnding(
        **{"user_id": UID, "network": "mainnet", "mirror_id": 9, "trader": WHO, "closed_by": "trader", **ending})))
    assert told is bool(chat.sent)
    return chat.sent[0] if told else None


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


@pytest.mark.parametrize("closed_by, says", [
    ("trader", "closed SOL, so yours closed too."), ("trader_mostly", "closed almost all of their SOL"),
    ("trade_stop_loss", "SOL copy of 0xc1c1…c1c1 closed at its stop loss"), ("nado", "SOL copy of 0xc1c1…c1c1 closed on Nado"),
])
def test_a_copied_position_that_closes_comes_as_its_card(copies, monkeypatch, closed_by, says):
    png, words, markup = _reported(copies, monkeypatch, closed_by=closed_by, position_id=5)
    assert png == b"trade" and says in words and "+$6.39" in words
    assert "0xc1c1…c1c1" in words, "the trader is always named: several can be copied at once"
    assert "before fees" in words, "the fees are only known for the whole copy"
    assert not any(c.startswith("portfolio:share_pnl") for c in _callbacks(markup))


def test_a_copied_position_with_cards_only_on_request(copies, monkeypatch):
    copies.every_card = False
    png, words, markup = _reported(copies, monkeypatch, position_id=5)
    assert png is None and "+$6.39" in words and "portfolio:share_pnl:copy:5" in _callbacks(markup)


def test_a_position_that_is_not_there_is_left_to_the_short_text(copies, monkeypatch):
    assert _reported(copies, monkeypatch, position_id=404) is None


@pytest.mark.parametrize("lang", ["en", "zh", "fr", "ar", "ru", "ko"])
@pytest.mark.parametrize("closed_by", ["stop_loss", "take_profit", "user"])
def test_a_copy_that_its_own_limit_ends(copies, monkeypatch, closed_by, lang):
    copies.lang = lang
    swap(monkeypatch, i18n, "get_user_language", lambda _uid: lang)
    png, words, _markup = _reported(copies, monkeypatch, closed_by=closed_by, copying=False)
    assert png == b"run" and "13.00" in words
    if lang == "en":
        assert {"stop_loss": "stopped at your stop loss", "take_profit": "stopped at your take profit",
                "user": "You stopped copying"}[closed_by] in words
    else:
        assert "Copying has stopped" not in words and "You stopped" not in words


@pytest.mark.parametrize("answer", [(False, "2 positions are still open"), RuntimeError("boom")])
@pytest.mark.parametrize("kept", [True, False])
def test_a_stop_that_is_not_done_never_says_stopped(copies, answer, kept, monkeypatch):
    from src.nadobro.trading import copy_service

    def stop(*_a):
        copies.copies[0]["stop_requested"] = kept
        if isinstance(answer, Exception):
            raise answer
        return answer

    copies.add()
    monkeypatch.setattr(copy_service, "stop_copy", stop)
    copies.tap("x:copy:stopok:m:9")
    assert copies.photos == 0
    assert ("Closing your copies of" in copies.text) is kept
    assert ("x:copy:stopok:m:9" in copies.buttons.values()) is not kept, "nothing tries again: the user can"


def test_a_stop_on_a_wallet_that_is_no_longer_linked_closed_nothing(copies):
    copies.add()
    copies.wallet_of_copy = OTHER
    copies.tap("x:copy:stopok:m:9")
    assert "Nothing was closed" in copies.text and "copies are closed" not in copies.text and not copies.photos


def test_a_copy_that_ended_before_its_stop_shows_its_result(copies, monkeypatch):
    from src.nadobro.trading import copy_service

    def ended(*_a):
        copies.copies.clear()
        return False, "Mirror already stopped."

    copies.add()
    monkeypatch.setattr(copy_service, "stop_copy", ended)
    copies.tap("x:copy:stopok:m:9")
    assert copies.photos == 1 and "$13.00" in copies.text


def test_a_failed_stop_whose_state_cannot_be_read_says_so(copies):
    copies.add()
    copies.answer = RuntimeError("boom")
    copies.tap("x:copy:stop:m:9")
    seen = iter([False, True])
    real = copies.copying.copy_service.get_user_copies

    def listed(*a, **k):
        copies.nado_down = next(seen, True)
        return real(*a, **k)

    copies.copying.copy_service.get_user_copies = listed
    try:
        copies.tap("x:copy:stopok:m:9")
    finally:
        copies.copying.copy_service.get_user_copies = real
    assert "is stopping" not in copies.text and "stopped" not in copies.text


# ── old buttons ─────────────────────────────────────────────────

@pytest.mark.parametrize("data", [
    "copy:hub", "copy:dashboard", "copy:clear:confirm", "copy:clear:do", "copy:trader:7", "copy:trader:99", "copy:start:7",
    "copy:lb:0:quality", f"copy:lb:view:{WHO}", f"copy:lb:follow:{WHO}", "copy:budget:250", "copy:risk:1", "copy:lev:5",
    "copy:csl:0", "copy:ctp:0", "copy:confirm", "copy:confirm:mainnet", "copy:confirm:testnet", "copy:add_custom",
    "copy:pause:9", "copy:resume:9", "copy:stop:9", "copy:exits:9", "copy:exit:9:sl", "copy:remove:7", "copy:refresh"])
@pytest.mark.parametrize("running", [False, True])
def test_an_old_button_opens_a_page_and_does_nothing_else(copies, data, running):
    if running:
        copies.add(paused=data == "copy:resume:9")
    text = copies.tap(data)
    assert text and "error" not in text.lower() and "Unknown" not in text
    assert not copies.calls


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_the_pages_in_every_language(copies, lang):
    copies.lang = lang
    pages = ["copy:hub", "copy:lb:0", f"copy:lb:follow:{WHO}", *(f"x:copy:{x}" for x in ("total", "trade", "lev", "sl", "tp"))]
    for data in pages:
        assert "{" not in copies.tap(data) and copies.text
    copies.add()
    for data in ("copy:hub", "x:copy:run:9", "x:copy:set:9", "x:copy:exit:m:9:sl", "x:copy:stop:m:9", "x:copy:pause:m:9"):
        assert "{" not in copies.tap(data) and copies.text
