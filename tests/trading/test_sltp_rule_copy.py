"""Owner's rule for copy trading: SL and TP are a percentage of the budget of that copy,
judged on realized + unrealized PnL - fees - funding of the copied positions. $200 with a
5% stop ends at -$10, with a 50% take profit at +$100. Real poll, fake venue."""

from __future__ import annotations

import asyncio

import pytest

from src.nadobro import i18n
from src.nadobro.quant.sltp_overshoot import close_fee_rate
from src.nadobro.trading import copy_service as cs
from tests.trading._copy_rig import USER, WALLET_A, Rig

SIZE, ENTRY, FEES, FUNDING = 4.0, 100.0, 0.30, 0.20
LEADER = {1: 10.0}


@pytest.fixture()
def rig(monkeypatch):
    r = Rig(monkeypatch)
    r.mirror.update(total_allocated_usd=200.0, cumulative_stop_loss_pct=5.0, cumulative_take_profit_pct=50.0,
                    cumulative_fees_usd=FEES, margin_per_trade=200.0)
    r.funding = FUNDING
    monkeypatch.setattr(cs, "get_mirror_funding_paid", lambda _m, _n: r.funding, raising=False)
    monkeypatch.setattr(cs, "TP_CONFIRM_GAP_SECONDS", 0.0)
    monkeypatch.setattr(cs, "SCALE_UPS_ENABLED", False)
    monkeypatch.setattr(r.venue, "get_all_positions", lambda **_k: [        # as Nado: no PnL field
        {"product_id": p, "amount": abs(s), "signed_amount": s, "side": "LONG" if s > 0 else "SHORT"}
        for p, s in r.venue.pos.items() if s])
    return r


def _price_for(result: float, realized: float = 0.0) -> float:
    """The price at which the user is left with ``result`` once the closing fee is paid."""
    open_pnl = result - realized + FEES + FUNDING
    return (open_pnl + SIZE * ENTRY) / (SIZE * (1 - close_fee_rate()))


def _result(rig, result: float, polls: int = 1) -> bool:
    """Poll with the copy at ``result``; whether it is still running."""
    rig.venue.mid[1] = _price_for(result)
    for _ in range(polls):
        if rig.mirror["active"]:
            rig.poll(LEADER)
    return rig.mirror["active"]


def test_the_owners_stop_loss(rig):
    rig.row(1, SIZE)
    assert _result(rig, -9.99, polls=3)
    assert not rig.market
    assert not _result(rig, -10.00)
    assert rig.sent == [(SIZE, True)]


def test_the_owners_take_profit(rig):
    rig.row(1, SIZE)
    assert _result(rig, 99.99, polls=3)
    assert not rig.market
    assert not _result(rig, 100.00, polls=2)


def test_a_result_that_is_all_realized(rig):
    for realized, runs in ((-9.49, True), (-9.50, False)):      # 0.50 of fees and funding
        rig.mirror.update(active=True, cumulative_pnl=realized)
        rig.poll()
        assert rig.mirror["active"] is runs


def test_a_raised_and_a_lowered_stop_loss_are_followed_live(rig):
    rig.row(1, SIZE)
    rig.mirror["cumulative_stop_loss_pct"] = 10.0
    assert _result(rig, -19.99)
    rig.mirror["cumulative_stop_loss_pct"] = 20.0
    assert _result(rig, -20.00)
    rig.mirror["cumulative_stop_loss_pct"] = 8.0
    assert not _result(rig, -16.00)


def test_a_stop_raised_while_the_poll_runs_does_not_stop_at_the_old_number(rig):
    rig.row(1, SIZE)
    rig.venue.mid[1] = _price_for(-10.0)
    read_at_the_start_of_the_poll = dict(rig.mirror)
    rig.mirror["cumulative_stop_loss_pct"] = 10.0
    asyncio.run(cs._sync_mirror_positions(read_at_the_start_of_the_poll, {}, leader_trusted=False))
    assert rig.mirror["active"] and not rig.market
    assert not _result(rig, -20.0)


def test_funding_paid_counts_as_a_loss_and_funding_received_as_a_gain(rig):
    rig.row(1, SIZE)
    price = _price_for(-9.0)
    rig.venue.mid[1] = price
    rig.funding = FUNDING - 1.0
    rig.poll(LEADER)
    assert rig.mirror["active"]
    rig.funding = FUNDING + 1.0
    rig.poll(LEADER)
    assert not rig.mirror["active"]
    note = next(n for n in rig.notes if "Auto-Stopped" in n)
    assert "-$10.00" in note and "funding $1.20" in note and "$200" in note


def test_the_message_is_in_the_users_language(rig, monkeypatch):
    monkeypatch.setattr(i18n, "get_user_language", lambda _u: "fr")
    rig.row(1, SIZE)
    assert not _result(rig, -10.0)
    note = next(n for n in rig.notes if "-$10.00" in n)
    assert "Auto-Stopped" not in note and "allocated" not in note


# ── An open position whose price cannot be read ─────────────────────────────

def _silent(rig, pid=1):
    rig.venue.mid[pid] = 0.0


def test_no_take_profit_while_an_open_position_cannot_be_priced(rig, monkeypatch):
    stored = []
    monkeypatch.setattr(cs, "set_mirror_unrealized", lambda _m, v: stored.append(v))
    rig.row(1, SIZE)
    rig.mirror["cumulative_pnl"] = 105.0
    _silent(rig)
    for _ in range(3):
        rig.poll(LEADER)
    assert rig.mirror["active"] and not rig.market
    assert stored == [], "an unknown result is not a result of 0"


def test_an_unread_price_starts_the_take_profit_check_again(rig):
    rig.row(1, SIZE)
    assert _result(rig, 101.0)          # first reading
    _silent(rig)
    rig.poll(LEADER)
    assert _result(rig, 101.0)          # first reading again
    assert not _result(rig, 101.0)


def test_a_loss_on_the_coins_that_are_read_still_stops_the_copy(rig):
    rig.row(1, SIZE)
    rig.row(2, 1.0)
    rig.poll({1: 10.0, 2: 10.0})
    _silent(rig, 2)
    rig.venue.mid[1] = _price_for(-9.0)
    rig.poll({1: 10.0, 2: 10.0})
    assert rig.mirror["active"]
    rig.venue.mid[1] = _price_for(-15.0)
    rig.poll({1: 10.0, 2: 10.0})
    assert not rig.mirror["active"] or rig.mirror["stop_requested"]


@pytest.mark.parametrize("last_price,others,runs", [
    (92.0, -1.0, True),         # -8 when last read
    (92.0, -5.0, False),
    (150.0, -40.0, True),       # +50 when last read
    (None, -40.0, True),        # never read: unknown, not flat
])
def test_an_unread_coin_counts_with_its_last_reading_for_the_stop(rig, last_price, others, runs):
    rig.row(1, SIZE)
    rig.row(2, 1.0)
    rig.venue.mid[2] = last_price or 0.0
    rig.poll({1: 10.0, 2: 10.0})
    assert rig.mirror["active"]
    _silent(rig, 2)
    rig.venue.mid[1] = _price_for(others)
    rig.poll({1: 10.0, 2: 10.0})
    assert (rig.mirror["active"] and not rig.mirror["stop_requested"]) is runs


def test_the_user_is_told_once_when_a_price_stays_unreadable(rig):
    rig.row(1, SIZE)
    _silent(rig)
    for _ in range(cs.UNREAD_PRICE_POLLS * 3):
        rig.poll(LEADER)
    assert len([n for n in rig.notes if "P1-PERP" in n and "price" in n]) == 1


def test_a_position_gone_from_the_account_is_not_booked_without_a_price(rig, monkeypatch):
    booked = []
    monkeypatch.setattr(cs, "update_mirror_accounting", lambda *_a, **k: booked.append(k))
    rig.row(1, SIZE)
    rig.venue.pos.clear()
    _silent(rig)
    for _ in range(3):
        rig.poll(LEADER)
    assert rig.open_rows and booked == [], "closed at an unknown price is not closed for $0"
    rig.venue.mid[1] = 98.0
    rig.poll(LEADER)
    assert not rig.open_rows and booked[0]["pnl_delta"] == pytest.approx(-8.0)


# ── The copied trader cannot be read ────────────────────────────────────────

@pytest.fixture()
def blind(rig, monkeypatch):
    async def not_paused():
        return False

    def unreadable(*_a):
        raise RuntimeError("denied")

    monkeypatch.setattr(cs, "get_all_active_mirrors_v2", lambda: [dict(rig.mirror)] if rig.mirror["active"] else [])
    monkeypatch.setattr(cs, "_global_pause_blocks_opens", not_paused)
    monkeypatch.setattr(cs, "_load_leader_position_map", unreadable)
    return rig


def test_the_stop_is_judged_when_the_copied_trader_cannot_be_read(blind):
    blind.row(1, SIZE)
    blind.venue.mid[1] = _price_for(-10.0)
    asyncio.run(cs._poll_all_mirrors())
    assert not blind.mirror["active"]


def test_an_unreadable_trader_has_not_closed_anything(blind):
    blind.row(1, SIZE)
    blind.blocks.add((2, "long"))
    blind.venue.mid[1] = 100.0
    for _ in range(4):
        asyncio.run(cs._poll_all_mirrors())
    assert not blind.market and not blind.maker
    assert len(blind.open_rows) == 1 and blind.blocks == {(2, "long")}
    assert blind.mirror["active"] and blind.notes == []


# ── Raising and lowering SL and TP of a running copy ────────────────────────

@pytest.fixture()
def edit(rig, monkeypatch):
    def save(mirror_id, user_id, field, pct):
        m = rig.mirror
        if mirror_id != m["id"] or user_id != m["user_id"] or not m["active"] or m["stop_requested"]:
            return False
        m["cumulative_stop_loss_pct" if field == "sl" else "cumulative_take_profit_pct"] = pct
        return True

    monkeypatch.setattr(cs, "set_mirror_exit", save, raising=False)
    return rig


def test_an_edit_reaches_the_running_copy_and_nothing_else(edit):
    edit.row(1, SIZE)
    before = dict(edit.mirror)
    ok, text = cs.set_copy_exit(USER, 5, "sl", 10.0)
    assert ok and "10%" in text and "-$20.00" in text
    assert _result(edit, -10.0)
    ok, text = cs.set_copy_exit(USER, 5, "tp", 7.5)
    assert ok and "7.5%" in text and "+$15.00" in text
    changed = {k for k in before if edit.mirror[k] != before[k]}
    assert changed == {"cumulative_stop_loss_pct", "cumulative_take_profit_pct"}
    assert not _result(edit, -20.0)


def test_a_new_take_profit_is_confirmed_from_the_start(edit):
    edit.row(1, SIZE)
    assert _result(edit, 100.0)
    cs.set_copy_exit(USER, 5, "tp", 40.0)
    assert _result(edit, 100.0)
    assert not _result(edit, 100.0)


def test_zero_switches_an_exit_off(edit):
    edit.row(1, SIZE)
    ok, text = cs.set_copy_exit(USER, 5, "sl", 0.0)
    assert ok and "off" in text
    assert _result(edit, -150.0)


@pytest.mark.parametrize("field,pct", [
    ("sl", 0.01), ("sl", 100.1), ("sl", -5.0), ("sl", float("nan")), ("tp", 200.1), ("tp", float("inf")),
])
def test_a_value_outside_the_limits_changes_nothing(edit, field, pct):
    before = dict(edit.mirror)
    ok, text = cs.set_copy_exit(USER, 5, field, pct)
    assert not ok and "0.05" in text and edit.mirror == before


@pytest.mark.parametrize("who,state", [
    (USER + 1, {}), (USER, {"stop_requested": True}), (USER, {"active": False}),
])
def test_not_someone_elses_copy_and_not_one_that_is_stopping(edit, who, state):
    edit.mirror.update(state)
    before = dict(edit.mirror)
    ok, _text = cs.set_copy_exit(who, 5, "sl", 50.0)
    assert not ok and edit.mirror == before


def test_the_result_shown_is_the_one_that_is_judged(rig, monkeypatch):
    rig.mirror.update(cumulative_pnl=-3.0, last_unrealized_pnl_usd=-2.0, wallet_address=WALLET_A)
    [copy] = cs.get_user_copies(USER)
    assert copy["net_pnl"] == pytest.approx(-3.0 - 2.0 - FEES - FUNDING)
