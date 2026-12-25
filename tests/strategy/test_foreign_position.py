"""sameproductcontention-1: a position the user opened by hand, by copy or on the
Desk on a running strategy's product is not the run's PnL and not the run's to close."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

from _life_rig import NET, UID, rig  # noqa: F401 - rig is a fixture
from src.nadobro.trading import live_session as ls

RUN, USER = 0.005, 0.1
START = datetime.now(timezone.utc) - timedelta(hours=1)


def _fill(digest="0xuser", side="long", base=USER, price=60000.0, **kw):
    return {"order_digest": digest, "side": side, "base": base, "price": price,
            "close_row": False, "reduce_only": False, **kw}


@pytest.fixture
def shared(rig):  # noqa: F811
    """GRID long 0.005 BTC at 60000 with $100 margin and a 5% stop; the user holds 0.1."""
    rig.own = RUN
    p = rig.mp.setattr
    p(ls, "get_live_session_snapshot", rig.real_snapshot)
    p(rig.mdb, "get_session_live_metrics", lambda *_a, **_k: {"fills": 1, "own_lots": {2: (RUN, RUN * 60000)}})
    p(rig.mdb, "get_session_turnover", lambda *_a, **_k: {})
    p(rig.mdb, "count_open_orders_for_product", lambda *_a, **_k: 0)

    real = rig.venue.get_all_positions

    def _positions(**kw):
        # Every lot was opened at 60000.
        return [dict(r, amount=abs(r["signed_amount"]), v_quote_balance=-60000.0 * r["signed_amount"])
                for r in real(**kw)]

    rig.venue.get_all_positions = _positions
    rig.venue.mid = 60000.0
    rig.foreign_fills = [_fill()]
    rig.venue.pos = {2: RUN + USER, 4: 3.0}
    return rig


def _run(shared, strategy="grid", **extra):
    shared.run_state(strategy, rgrid_stop_loss_pct=5.0, **extra)
    shared.sessions[1]["started_at"] = START


def _tick(shared, strategy="grid"):
    asyncio.run(shared.job(strategy=strategy, safety_only=True))


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_the_users_loss_does_not_fire_the_runs_stop(shared, strategy):
    _run(shared, strategy)
    shared.venue.mid = 59900.0               # run -$0.50, user -$10
    _tick(shared, strategy)
    assert shared.state()["running"] is True and shared.venue.closes == []


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
def test_the_stop_closes_the_runs_part_and_leaves_the_users(shared, strategy):
    _run(shared, strategy)
    shared.venue.mid = 58000.0               # run -$10 of $100
    _tick(shared, strategy)
    assert shared.sessions[1]["stop_reason"] == "sl_hit"
    assert shared.venue.pos == {2: pytest.approx(USER), 4: 3.0}
    assert any("left open" in n and "LONG 0.1 BTC-PERP" in n for n in shared.notes), shared.notes


@pytest.mark.parametrize("stop", ["stop_user_bot", "stop_all_user_bots"])
def test_a_tapped_stop_leaves_it_too_and_says_so(shared, stop):
    _run(shared)
    ok, msg = getattr(shared.br, stop)(UID)
    assert ok and shared.venue.pos == {2: pytest.approx(USER), 4: 3.0}
    assert "left open" in msg


def test_the_opposite_side_is_never_increased(shared):
    """The user is short 0.1: the net is short, and selling the run's 0.005 would add to it."""
    shared.foreign_fills = [_fill(side="short")]
    shared.venue.pos = {2: RUN - USER}
    _run(shared)
    ok, msg = shared.br.stop_user_bot(UID)
    assert ok and shared.venue.closes == [] and "SHORT 0.095" in msg


def test_the_run_is_closed_when_the_user_closed_theirs_outside_the_bot(shared):
    shared.venue.pos = {2: RUN}
    _run(shared)
    ok, msg = shared.br.stop_user_bot(UID)
    assert ok, msg
    assert 2 not in shared.venue.pos


def test_a_part_nobody_can_place_is_not_closed_and_the_user_is_told(shared):
    """No tag says whose the 0.1 is: only what the run's own orders filled is closed."""
    shared.foreign_fills = []
    _run(shared)
    ok, msg = shared.br.stop_user_bot(UID)
    assert ok and shared.venue.pos[2] == pytest.approx(USER)
    assert "could not be confirmed" in msg and "LONG 0.1 BTC-PERP" in msg


def test_nothing_is_closed_while_the_ledger_is_unreadable(shared):
    def _boom(*_a, **_k):
        raise RuntimeError("db down")

    shared.mp.setattr(ls, "_load_foreign_fills", _boom)
    _run(shared)
    ok, _msg = shared.br.stop_user_bot(UID)
    assert not ok and shared.venue.closes == []


def test_an_unreadable_position_never_falls_back_to_closing_everything(shared):
    _run(shared)
    shared.venue.positions_error = RuntimeError("denied")
    ok, msg = shared.br.stop_user_bot(UID)
    assert not ok and "cleanup failed" in msg and shared.venue.closes == []


def test_a_partial_fill_is_retried_and_never_reaches_the_users_part(shared):
    real, sizes = shared.venue.place_market_order, []

    def _half(pid, size, is_buy, **kw):
        sizes.append(size)
        return real(pid, size / 2 if len(sizes) == 1 else size, is_buy, **kw)

    shared.venue.place_market_order = _half
    _run(shared)
    ok, _msg = shared.br.stop_user_bot(UID)
    assert ok and sizes == [pytest.approx(RUN), pytest.approx(RUN / 2)]
    assert shared.venue.pos[2] == pytest.approx(USER)


def test_an_unreadable_ledger_skips_the_rail_for_one_pass(shared):
    def _boom(*_a, **_k):
        raise RuntimeError("db down")

    shared.mp.setattr(ls, "_load_foreign_fills", _boom)
    _run(shared)
    shared.venue.mid = 59900.0
    _tick(shared)
    assert shared.state()["running"] is True


# -- the arithmetic ----------------------------------------------------------------
@pytest.mark.parametrize("fills,net,entry,taken", [
    ([_fill(base=1, price=100), _fill("0x2", base=1, price=200)], 2.0, 150.0, 0.0),
    # A hand close only reduces it; beyond that it took the run's own part.
    ([_fill(base=1, price=100), _fill("0x2", "short", 0.4, 90, reduce_only=True)], 0.6, 100.0, 0.0),
    ([_fill(base=1, price=100), _fill("0x2", "short", 1.5, 90, reduce_only=True)], 0.0, 0.0, -0.5),
    ([_fill("0x2", "short", 1.5, 90, close_row=True)], 0.0, 0.0, -1.5),
    # The synthetic close row and its venue fill are one close.
    ([_fill(base=1, price=100), _fill("0x2", "short", 0.4, 90), _fill("0x2", "short", 0.4, 90, close_row=True)],
     0.6, 100.0, 0.0),
    # Selling more than was held opens a short.
    ([_fill(base=1, price=100), _fill("0x2", "short", 3, 90)], -2.0, 90.0, 0.0),
])
def test_replay(fills, net, entry, taken):
    assert ls._replay_foreign_fills(fills) == (pytest.approx(net), pytest.approx(entry), pytest.approx(taken))


@pytest.mark.parametrize("net,foreign,taken,own,part", [
    (0.105, 0.1, 0.0, 0.005, 0.1),
    (0.105, 0.1, 0.0, 0.0, 0.1),          # the run's fill is not recorded yet
    (0.1, 0.1, 0.0, 0.005, 0.095),        # nor its close: at most the run's own size
    (0.1, 0.1, 0.0, 0.0, 0.1),            # the run closed: all that is left is the user's
    (0.1, 0.1, 0.0, 0.1, 0.0),            # the user's was closed outside the bot
    (0.005, 0.1, 0.0, 0.005, 0.0),        # closed outside the bot
    (0.045, 0.1, 0.0, 0.005, 0.04),       # partly closed outside the bot
    (-0.095, -0.1, 0.0, 0.005, -0.1),
    (0.105, 0.1, -0.005, 0.010, 0.1),     # a hand close took half of the run's 0.010
    (0.105, 0.0, 0.0, 0.005, 0.0),
])
def test_foreign_part_is_what_the_run_does_not_explain(net, foreign, taken, own, part):
    assert ls.foreign_part(net, (foreign, 60000.0, own + taken)) == pytest.approx(part)


# -- the query, against Postgres ---------------------------------------------------
@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")
def test_only_orders_tagged_as_somebody_elses_count():
    import json

    from src.nadobro.db import execute

    uid, sid = 990142, 7701
    execute("DELETE FROM trades_mainnet WHERE user_id = %s", (uid,))
    execute("DELETE FROM order_intents WHERE order_digest LIKE '0xf0re%%'", ())

    def _trade(digest, *, tag=None, session=None, product=2, status="filled", at=START, kind="market", **value):
        execute(
            "INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, price, status, "
            "order_digest, fill_size, fill_price, filled_at, created_at, source, strategy_session_id) "
            "VALUES (%s,%s,'BTC-PERP',%s,'long',1,100,%s,%s,0.5,101,%s,now(),'manual',%s)",
            (uid, product, kind, status, digest, at + timedelta(minutes=1), session))
        if tag:
            execute(
                "INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s,'filled',%s::jsonb,%s)",
                (f"t:{digest}:{tag}", json.dumps({"source": tag, **value}), digest))

    try:
        _trade("0xf0re_manual", tag="manual")
        _trade("0xf0re_copy", tag="copy", strategy_session_id=55)
        _trade("0xf0re_desk_close", tag="manual", kind="MARKET_CLOSE", reduce_only=True)
        _trade("0xf0re_no_product", tag="manual", product=0, product_id=2)
        # Not provably foreign:
        _trade("0xf0re_untagged")
        _trade("0xf0re_mine", tag="strategy", session=sid, strategy_session_id=sid)
        _trade("0xf0re_mine_unlinked_row", tag="manual")
        execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s,'filled',%s::jsonb,%s)",
                ("t:x", json.dumps({"source": "strategy", "strategy_session_id": sid}), "0xf0re_mine_unlinked_row"))
        _trade("0xf0re_other_product", tag="manual", product=4)
        _trade("0xf0re_before", tag="manual", at=START - timedelta(hours=2))
        _trade("0xf0re_open", tag="manual", status="pending")
        rows = ls._load_foreign_fills(sid, uid, "mainnet", 2, START)
    finally:
        execute("DELETE FROM trades_mainnet WHERE user_id = %s", (uid,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE '0xf0re%%'", ())
    assert {r["order_digest"] for r in rows} == {
        "0xf0re_manual", "0xf0re_copy", "0xf0re_desk_close", "0xf0re_no_product"}
    by = {r["order_digest"]: r for r in rows}
    assert float(by["0xf0re_manual"]["base"]) == 0.5 and float(by["0xf0re_manual"]["price"]) == 101
    assert by["0xf0re_desk_close"]["close_row"] is True and by["0xf0re_desk_close"]["reduce_only"] is True
    assert by["0xf0re_manual"]["close_row"] is False and by["0xf0re_manual"]["reduce_only"] is False


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
@pytest.mark.parametrize("unsure", [False, True])
def test_the_note_about_what_is_left_open_is_translated(monkeypatch, lang, unsure):
    from src.nadobro import i18n
    from src.nadobro.strategy import bot_runtime as br

    text = br._left_open_text({"left_unsure": unsure})
    fields = {"side": "LONG", "size": "0.1", "product": "BTC-PERP", "network": NET, "strategy": "GRID"}
    shown = i18n.localize_text(text, lang)
    assert shown != text and "0.1 BTC-PERP" in shown.format(**fields)
