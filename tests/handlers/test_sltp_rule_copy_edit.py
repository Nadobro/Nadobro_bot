"""A user can raise or lower the SL and TP of a running copy from My Copies, tapped or
typed, and sees the dollar amount. Real routing; only the database rows are faked."""

from __future__ import annotations

import asyncio

import pytest

from tests.handlers.md2 import find_problems
from tests.handlers.test_preview_network_binding import UID, h  # noqa: F401
from src.nadobro import i18n
from src.nadobro.handlers import copy_handler
from src.nadobro.handlers.keyboards import copy_exits_kb
from src.nadobro.trading import copy_service as cs

_GET_USER_COPIES = cs.get_user_copies  # the rig has no copies; these tests read their own rows
LANGS = ("en", "zh", "fr", "ar", "ru", "ko")


@pytest.fixture()
def copies(h, monkeypatch):  # noqa: F811
    h.row = {
        "id": 5, "user_id": UID, "trader_id": 9, "network": "mainnet", "active": True, "paused": False,
        "stop_requested": False, "label": "whale.eth", "wallet_address": "0x" + "c" * 40, "margin_per_trade": 100.0,
        "max_leverage": 5.0, "total_allocated_usd": 200.0, "cumulative_stop_loss_pct": 5.0,
        "cumulative_take_profit_pct": 50.0, "cumulative_pnl": -3.0, "cumulative_fees_usd": 1.0,
        "last_unrealized_pnl_usd": 0.0,
    }
    h.other = {**h.row, "id": 6, "user_id": UID + 1}

    def save(mirror_id, user_id, field, pct):
        for row in (h.row, h.other):
            if (row["id"], row["user_id"]) == (mirror_id, user_id) and row["active"] and not row["stop_requested"]:
                row["cumulative_stop_loss_pct" if field == "sl" else "cumulative_take_profit_pct"] = pct
                return True
        return False

    monkeypatch.setattr(cs, "get_user_copies", _GET_USER_COPIES)
    monkeypatch.setattr(cs, "get_user_active_mirrors_v2", lambda u, network=None: [
        dict(r) for r in (h.row, h.other) if r["user_id"] == u and r["active"]])
    monkeypatch.setattr(cs, "get_copy_mirror", lambda i: dict(h.row if i == 5 else h.other))
    monkeypatch.setattr(cs, "get_open_copy_positions", lambda _m: [])
    monkeypatch.setattr(cs, "get_mirror_funding_paid", lambda *_a: 0.5)
    monkeypatch.setattr(cs, "set_mirror_exit", save)
    monkeypatch.setattr(i18n, "get_user_language", lambda _u: "en")
    return h


def _last(h):  # noqa: F811
    return h.screen.texts()[-1].replace("\\", "")


def _go(h, *steps):  # noqa: F811
    async def run():
        for kind, value in steps:
            await getattr(h, kind)(value)
    asyncio.run(run())


def test_the_dashboard_shows_the_exits_and_opens_their_card(copies):
    _go(copies, ("tap", "copy:dashboard"))
    assert "SL: 5% (-$10.00) | TP: 50% (+$100.00)" in _last(copies)
    _go(copies, ("tap", copies.button("copy:exits:5")))
    text = _last(copies)
    assert "Budget: *$200*" in text and "*5% (-$10.00)*" in text and "*50% (+$100.00)*" in text
    assert "Result so far: *-$4.50 (-2.2%)*" in text, "after fees and funding"


def test_a_tap_sets_the_stop_loss(copies):
    _go(copies, ("tap", "copy:exits:5"))
    _go(copies, ("tap", copies.button("copy:exits:5:sl:10")))
    assert copies.row["cumulative_stop_loss_pct"] == 10.0
    assert "is now 10% (-$20.00)" in _last(copies)
    _go(copies, ("tap", "copy:exits:5:tp:0"))
    assert copies.row["cumulative_take_profit_pct"] == 0.0 and "Take profit: *off*" in _last(copies)


@pytest.mark.parametrize("typed,saved", [("7.5", 7.5), ("7.5%", 7.5), ("3 %", 3.0), ("0", 0.0)])
def test_a_typed_stop_loss(copies, typed, saved):
    _go(copies, ("tap", "copy:exits:5:sl"), ("say", typed))
    assert copies.row["cumulative_stop_loss_pct"] == saved
    assert copies.row["cumulative_take_profit_pct"] == 50.0
    assert "pending_copy_exit" not in copies.ctx.user_data


def test_a_wrong_number_changes_nothing_and_can_be_typed_again(copies):
    _go(copies, ("tap", "copy:exits:5:tp"), ("say", "900"))
    assert copies.row["cumulative_take_profit_pct"] == 50.0 and "0.05 to 200" in _last(copies)
    _go(copies, ("say", "lots"))
    assert copies.row["cumulative_take_profit_pct"] == 50.0
    _go(copies, ("say", "80"))
    assert copies.row["cumulative_take_profit_pct"] == 80.0 and "+$160.00" in _last(copies)


@pytest.mark.parametrize("leave", ["copy:dashboard", "copy:exits:5", "nav:main"])
def test_a_number_typed_after_leaving_is_not_taken(copies, leave):
    _go(copies, ("tap", "copy:exits:5:sl"), ("tap", leave))
    assert "pending_copy_exit" not in copies.ctx.user_data


def test_someone_elses_copy_is_neither_shown_nor_changed(copies):
    before = dict(copies.other)
    for data in ("copy:exits:6", "copy:exits:6:sl", "copy:exits:6:sl:50"):
        _go(copies, ("tap", data))
        assert "Nothing was changed" in _last(copies)
    assert copies.other == before and "pending_copy_exit" not in copies.ctx.user_data


def test_a_copy_that_started_stopping_keeps_its_numbers(copies):
    _go(copies, ("tap", "copy:exits:5:sl"))
    copies.row["stop_requested"] = True
    _go(copies, ("say", "50"))
    assert copies.row["cumulative_stop_loss_pct"] == 5.0 and "closing its positions" in _last(copies)
    assert "pending_copy_exit" not in copies.ctx.user_data


def test_a_paused_copy_says_that_nothing_is_checked(copies):
    copies.row["paused"] = True
    _go(copies, ("tap", "copy:exits:5:sl:20"))
    assert copies.row["cumulative_stop_loss_pct"] == 20.0 and "paused" in _last(copies)


@pytest.mark.parametrize("lang", LANGS)
def test_the_card_renders_in_every_language(copies, lang):
    copies.row.update(paused=True, label="a_b*c.eth", cumulative_stop_loss_pct=0.0)
    [copy] = cs.get_user_copies(UID)
    with i18n.language_context(lang):
        text = copy_handler.copy_exits_text(copy)
        buttons = [b for row in copy_exits_kb(copy).inline_keyboard for b in row]
        labels = [i18n.localize_label(b.text, lang) for b in buttons]
    assert not find_problems(text)
    assert ("Stop loss and take profit" in text) is (lang == "en")
    assert ("SL off" in labels) is (lang == "en")
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)
