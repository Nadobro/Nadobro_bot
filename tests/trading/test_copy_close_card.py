"""What ends by itself in a copy is told once: as the result with its PnL card, or else in short."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER
from tests.trading.test_sltp_rule_copy import LEADER, SIZE, _result, rig  # noqa: F401 - rig is a fixture

MIRROR = {"id": 5, "user_id": 7, "network": "testnet", "wallet_address": "0xabc"}


def _told(monkeypatch, send, **mirror):
    monkeypatch.setattr(cs, "_send_ending", send)
    return asyncio.run(cs._tell_ending({**MIRROR, **mirror}, "trader", 3))


@pytest.mark.parametrize("stopping", [False, True])
def test_the_result_is_drawn_by_whoever_registered_for_it(monkeypatch, stopping):
    send = AsyncMock(return_value=True)
    assert _told(monkeypatch, send, stop_requested=stopping) is True
    assert [call.args[0] for call in send.await_args_list] == [cs.CopyEnding(7, "testnet", 5, "0xabc", "trader", 3, copying=not stopping)]


def test_without_a_drawn_result_the_service_says_it_in_short(monkeypatch):
    assert _told(monkeypatch, None) is False
    assert _told(monkeypatch, AsyncMock(side_effect=RuntimeError("boom"))) is False


@pytest.fixture
def drawn(rig):  # noqa: F811
    rig.draws_results = True
    rig.row(1, SIZE)
    rig.mirror.update(cumulative_stop_loss_pct=0.0, cumulative_take_profit_pct=0.0)
    return rig


def _only(rig, *endings):  # noqa: F811
    assert rig.endings == list(endings) and not rig.notes, "told once"


def test_a_position_that_the_trader_closed(drawn):
    drawn.poll({})
    _only(drawn, ("trader", drawn.rows[0]["id"]))


def test_a_position_that_the_trader_turned_around(drawn):
    drawn.poll({1: -10.0})
    assert drawn.endings == [("trader", drawn.rows[0]["id"])]


def test_a_position_that_the_trader_turned_around_is_said_in_short_when_the_result_cannot_be_drawn(drawn):
    drawn.draws_results = False
    drawn.poll({1: -10.0})
    assert sum("Copy Position Closed" in note for note in drawn.notes) == 1, "told once"


def test_a_position_that_the_trader_almost_left(drawn):
    drawn.rows[0]["leader_size"] = 10.0
    drawn.poll({1: 0.1})
    _only(drawn, ("trader_mostly", drawn.rows[0]["id"]))


def test_a_position_that_was_closed_on_nado(drawn):
    drawn.venue.pos.clear()
    for _ in range(3):
        drawn.poll(LEADER)
    _only(drawn, ("nado", drawn.rows[0]["id"]))


@pytest.mark.parametrize("limit, result, ended", [("stop_loss", -10.0, "stop_loss"), ("take_profit", 100.0, "take_profit")])
def test_a_copy_that_its_own_limit_ends(drawn, limit, result, ended):
    drawn.mirror.update(cumulative_stop_loss_pct=5.0, cumulative_take_profit_pct=50.0)
    assert not _result(drawn, result, polls=2)
    _only(drawn, (ended, None))


def test_a_stop_loss_whose_close_failed_first_is_still_told_as_the_stop_loss(drawn):
    drawn.mirror["cumulative_stop_loss_pct"] = 5.0
    drawn.fill_ratio = 0.5
    assert _result(drawn, -10.0) and drawn.mirror["stop_requested"] and not drawn.endings
    drawn.fill_ratio = 1.0
    drawn.poll(LEADER)
    assert not drawn.mirror["active"] and drawn.endings == [("stop_loss", None)]


def test_a_stop_of_the_user_that_the_poller_finishes(drawn):
    drawn.fill_ratio = 0.5
    assert cs.stop_copy(USER, 5)[0] is False
    drawn.fill_ratio = 1.0
    drawn.poll({})
    _only(drawn, ("user", None))
