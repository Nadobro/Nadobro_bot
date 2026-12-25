"""The buttons and typed answers of the approved screens reach their own area."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from telegram.error import BadRequest  # noqa: E402

from src.nadobro.handlers import state_reset  # noqa: E402
from src.nadobro.handlers.taps import router, show  # noqa: E402
from src.nadobro.screens.kit import Screen  # noqa: E402

SCREEN = Screen("<b>Home</b> &amp; away")


def _query(edit=None, photo=None):
    message = SimpleNamespace(photo=photo, reply_text=AsyncMock())
    return SimpleNamespace(message=message, edit_message_text=edit or AsyncMock())


@pytest.fixture
def area(monkeypatch):
    seen = SimpleNamespace(taps=[], typed=[], network="mainnet", answers=True)

    async def tap(t):
        seen.taps.append((t.area, t.args))
        if t.args[:1] == ("margin",):
            t.wait_for("margin", "mainnet")

    async def typed(t, what, text):
        seen.typed.append((t.area, what, text))
        return seen.answers

    async def network(_uid):
        return seen.network

    monkeypatch.setattr(router, "_module", lambda name: SimpleNamespace(tap=tap, typed=typed) if name in router.AREAS else None)
    monkeypatch.setattr(router, "active_network", network)
    return seen


def _route(data, user_data=None):
    ctx = SimpleNamespace(user_data={} if user_data is None else user_data)
    return asyncio.run(router.route(None, ctx, _query(), data, 7)), ctx


def test_a_button_goes_to_its_area_and_an_unknown_one_to_nobody(area):
    assert _route("x:mm:coin:BTC")[0] is True and area.taps == [("mm", ("coin", "BTC"))]
    assert _route("x:nobody:1")[0] is False


def test_typed_text_goes_to_the_open_page_until_the_next_tap(area):
    _, ctx = _route("x:mm:margin")
    say = lambda text: asyncio.run(router.typed(SimpleNamespace(message=None), ctx, 7, text))  # noqa: E731
    assert say("250") is True and area.typed == [("mm", "margin", "250")]
    area.answers = False
    assert say("long btc 100") is False, "a page may hand on what is not an answer"
    state_reset.leave_typed_prompts(ctx, "nav:main")
    assert say("250") is False and len(area.typed) == 2


@pytest.mark.parametrize("now", ["testnet", None])
def test_typed_text_never_answers_a_page_of_another_network(area, now):
    _, ctx = _route("x:mm:margin")
    area.network = now
    assert asyncio.run(router.typed(SimpleNamespace(message=None), ctx, 7, "250")) is False
    assert not area.typed and router.WAIT_KEY not in ctx.user_data


@pytest.mark.parametrize("tag, now, same", [
    ("m", "mainnet", True), ("t", "testnet", True), ("m", "testnet", False), ("m", None, False), ("x", "mainnet", False)])
def test_a_button_is_only_good_for_its_own_network(area, tag, now, same):
    area.network = now
    assert asyncio.run(router.Tap(7, None, "mm").still_on(tag)) is same


def test_a_pnl_card_is_never_edited_away():
    q = _query(photo=["card"])
    asyncio.run(show.show(q, SCREEN))
    q.edit_message_text.assert_not_called()
    assert q.message.reply_text.call_args.args == (SCREEN.text,)


def test_the_same_words_arrive_when_telegram_cannot_read_the_formatting():
    q = _query(AsyncMock(side_effect=[BadRequest("Can't parse entities: x"), None]))
    asyncio.run(show.show(q, SCREEN))
    assert q.edit_message_text.call_args.args == ("Home & away",)
    assert "parse_mode" not in q.edit_message_text.call_args.kwargs


def test_an_unchanged_screen_is_not_an_error_and_a_lost_message_is_sent_again():
    q = _query(AsyncMock(side_effect=BadRequest("Message is not modified")))
    asyncio.run(show.show(q, SCREEN))
    q.message.reply_text.assert_not_called()
    q = _query(AsyncMock(side_effect=BadRequest("Message can't be edited")))
    asyncio.run(show.show(q, SCREEN))
    q.message.reply_text.assert_awaited_once()
    with pytest.raises(BadRequest):
        asyncio.run(show.show(_query(AsyncMock(side_effect=BadRequest("Chat not found"))), SCREEN))
