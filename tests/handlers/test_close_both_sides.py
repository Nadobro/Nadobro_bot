"""What is left of a finished Delta Neutral run: one review, one close, only what the run bought."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from _daily_rig import NET, UID, buttons, daily  # noqa: F401
from _life_rig import OTHER_WALLET, WALLET

SPOT = 1      # the coin's market; the short is on 2
OK = "x:res:bothok:m:1:0.5:0.5"


@pytest.fixture
def left(daily, monkeypatch):  # noqa: F811
    """A restart ended the run; both sides are still open."""
    state = daily.bot("dn", "BTC", wallet_address=WALLET)
    daily.kv[f"strategy_bot:{UID}:{NET}"] = json.dumps({**state, "running": False})
    daily.sessions[1].update(status="stopped", stop_reason="redeploy_stand_down")
    daily.venue.pos = {2: -0.5}
    daily.legs = {SPOT: (0.5, 100.0), 2: (-0.5, 100.0)}
    daily.snapshot["spot_balances"] = {"0": 900.0, SPOT: 3.0}      # 2.5 of them are the user's own
    daily.closed = []

    def close(uid, network, state):
        daily.closed.append((uid, network, dict(state)))
        daily.venue.pos, daily.legs = {}, {}
        return {"success": True}

    monkeypatch.setattr(daily.br, "cleanup_strategy_positions", close)
    return daily


def words(shown) -> str:
    return shown[1].replace("<b>", "").replace("</b>", "")


def test_the_review_names_both_sides_and_closes_nothing(left):
    shown = left.tap("x:res:both:m:1")[-1]
    assert "Sells  0.5 BTC" in words(shown) and "Closes the short of  0.5 BTC, about $50.00" in words(shown)
    assert buttons(shown[2])["Close both now"] == OK and not left.closed


def test_the_green_light_closes_this_run_once_and_brings_the_result(left):
    shown = left.tap(OK, OK)
    assert left.closed == [(UID, NET, {"strategy": "dn", "product": "BTC", "strategy_session_id": 1})]
    assert "Closing both sides" in words(shown[0]) and "No BTC position is open" in words(shown[-1])


@pytest.mark.parametrize("button", ["x:res:bothok:m:1:0.4:0.5", "x:res:bothok:m:1:0.5:0.6"])
def test_other_sizes_than_the_review_showed_ask_again(left, button):
    assert "Close both now" in buttons(left.tap(button)[-1][2]) and not left.closed


@pytest.mark.parametrize("button", ["x:res:bothok:t:1:0.5:0.5", "x:res:bothok:m:8:0.5:0.5"])
def test_another_network_or_run_closes_nothing(left, button):
    left.tap(button)
    assert not left.closed and left.venue.pos


def test_an_account_that_was_not_read_closes_nothing(left):
    left.sync_error = RuntimeError("429")
    text = words(left.tap(OK)[-1])
    assert text.startswith("Your BTC position may still be open\n") and "closed" not in text and not left.closed


@pytest.mark.parametrize("gone, ok, does", [
    (2, "x:res:bothok:m:1:0.5:0", "Sells  0.5 BTC"), (SPOT, "x:res:bothok:m:1:0:0.5", "Closes the short of  0.5 BTC"),
], ids=["coin left", "short left"])
def test_one_side_that_is_left_is_closed_the_same_way(left, gone, ok, does):
    """Only this run's part, not the 2.5 BTC that the user holds themselves."""
    left.legs.pop(gone)
    left.venue.pos.pop(gone, None)
    shown = left.tap("x:res:both:m:1")[-1]
    assert does in words(shown) and "open side" in words(shown) and buttons(shown[2])["Close now"] == ok
    shown = left.tap(ok)
    assert "Closing the open side" in words(shown[0])
    assert left.closed == [(UID, NET, {"strategy": "dn", "product": "BTC", "strategy_session_id": 1})]


def test_a_stop_that_leaves_one_side_leads_to_that_review(left):
    left.sessions[1]["stop_reason"] = "user_stop"
    left.legs.pop(SPOT)
    shown = left.tap("x:res:check:m:1")[-1]
    assert "0.5 BTC" in words(shown) and buttons(shown[2])["Close the other side"] == "x:res:both:m:1"
    assert not left.closed


@pytest.mark.parametrize("change", ["running", "wallet", "unknown wallet", "strategy"])
def test_the_close_itself_refuses_what_it_cannot_prove(left, change):
    key = f"strategy_bot:{UID}:{NET}"
    state = json.loads(left.kv[key])
    if change == "strategy":
        left.sessions[1]["strategy"] = "grid"
    else:
        state.update({"running": {"running": True}, "wallet": {"wallet_address": OTHER_WALLET},
                      "unknown wallet": {"strategy_session_id": 9}}[change])
        left.kv[key] = json.dumps(state)
    assert left.br.close_ended_dn_run(UID, NET, 1)["success"] is False and not left.closed


def test_an_end_that_cannot_be_read_calls_nothing_done(left, monkeypatch):
    from src.nadobro.handlers.taps import results

    monkeypatch.setattr(results, "conclude", AsyncMock(side_effect=RuntimeError("no database")))
    text = words(left.tap(OK)[-1])
    assert text.startswith("Your BTC position may still be open\n") and "🔴 BTC orders may still be open" in text
    assert "closed" not in text and "cancelled" not in text
