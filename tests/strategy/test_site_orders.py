"""A position the user opens on the Nado site, on the market a run trades, is the user's.

The bot has no tag for such an order. What tells it from one of the run's whose tag was
lost is the builder id: every order the bot sends carries it, its price triggers only since
2026-12-25 (a run that sends them so says it in its session). The database, the fill sync,
the ledger, the result, the rail and the close are the real ones; only the venue is a fake."""
from __future__ import annotations

import os

import pytest

from src.nadobro.trading import live_session as ls
from tests.strategy.test_sltp_rule_result import ENTRY, FEE, NET, PID, SIZE, UID, _arrange, run  # noqa: F401

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")

OURS, X18 = 77, 10 ** 18
REDUCE_ONLY, PRICE_TRIGGER, TWAP = 1 << 11, 1 << 12, 2 << 12
ROUTED = (OURS << 48) | 1


@pytest.fixture
def site(run, monkeypatch):  # noqa: F811
    """``site(base, price, parts=...)``: an order the bot never tagged, as the archive lists
    its fills. By default it was placed on the Nado site: no builder id."""
    from src.nadobro.quant import user_analytics
    from src.nadobro.venue import nado_sync

    monkeypatch.setattr(user_analytics, "our_builder_id", lambda *_a: OURS)
    run.unseen = []

    def order(name, base, price=ENTRY, *, fee=0.0, appendix=1, parts=None, minutes=200, seen=True, signed=None):
        for i, part in enumerate(parts or [base]):
            run.venue.pos = round(run.venue.pos + part, 12)
            run.venue.balance -= part * price + fee
            run.seq += 1
            flags = {} if appendix is None else {"appendix": str(appendix)}
            if signed is not None:                  # minutes ago; good for 90 seconds, as the SDK signs it
                flags["nonce"] = str((run_time(signed) + 90) * 1000 << 20)
            match = {
                "submission_idx": str(990_881_000 + run.seq), "product_id": PID, "product_name": "BTC-PERP",
                "digest": f"0xresult_{name}", "base_filled": str(round(part * 1e9) * 10 ** 9),
                "quote_filled": str(round((-part * price - fee) * 1e9) * 10 ** 9), "fee": str(int(fee * X18)),
                "timestamp": run_time(minutes) + i, "isolated": False,
                "order": {"amount": str(round(base * 1e9) * 10 ** 9), **flags}}
            if seen:
                nado_sync._write_matches(UID, NET, [match])
            else:
                run.unseen.append(match)

    async def get_matches(**_k):
        return run.unseen if run.venue.listed else None

    run.venue.get_matches = get_matches
    return order


def run_time(minutes):
    from datetime import timedelta

    from tests.strategy.test_sltp_rule_result import NOW

    return int((NOW - timedelta(minutes=minutes)).timestamp())


def _rows(name):
    from src.nadobro.db import query_all

    return query_all("SELECT source, strategy_session_id AS sid, via_nadobro FROM trades_mainnet "
                     "WHERE order_digest = %s ORDER BY id", (f"0xresult_{name}",))


def _stop(run, monkeypatch):  # noqa: F811
    """What Stop does with the position; the signed size that is left."""
    from src.nadobro.strategy import strategy_lifecycle as sl
    from src.nadobro.trading import trade_service as ts

    monkeypatch.setattr(sl, "get_product_id", lambda *_a, **_k: PID)
    monkeypatch.setattr(sl, "_FILL_CONFIRM_SECONDS", 0.0)
    monkeypatch.setattr(ts, "get_user_nado_client", lambda *_a, **_k: run.venue)
    monkeypatch.setattr(sl, "cancel_resting_orders_for_user", lambda *_a, **_k: {"success": True})

    def close(_uid, _product, size=None, **_k):
        held = run.venue.pos
        run.venue.pos = round(held - min(size, abs(held)) * (1 if held > 0 else -1), 12)
        return {"success": True}

    def close_all(*_a, **_k):
        run.venue.pos = 0.0
        return {"success": True}

    monkeypatch.setattr(sl, "close_position", close)
    monkeypatch.setattr(sl, "close_all_positions", close_all)
    return sl.cleanup_strategy_positions(
        UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": run.sid})


def _ledger(run):  # noqa: F811
    return ls.foreign_ledger(UID, NET, run.session())


# -- opening beside the run -----------------------------------------------------------
@pytest.mark.parametrize("source", ("cross", "live"))
@pytest.mark.parametrize("parts", [None, (0.1, 0.25, 0.15)])
def test_a_position_opened_on_the_site_is_not_the_runs(run, site, monkeypatch, source, parts):  # noqa: F811
    """Run long 0.08, the user buys 0.5, price -$50: -$7.44 for the run, it read -$32.44."""
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.5, parts=parts)
    _arrange(run, source, ENTRY - 50)
    snap = run.snap()
    assert snap["net_base"] == pytest.approx(SIZE) and snap["foreign_size"] == pytest.approx(0.5)
    assert snap["session_pnl_net"] == pytest.approx(-7.44)
    assert snap["volume"] == pytest.approx(SIZE * ENTRY, abs=2 * FEE)
    _arrange(run, source, ENTRY - 30)                   # -$9.28 with the closing fee; the stop is $10
    assert run.rail() is None
    assert {(r["source"], r["sid"], r["via_nadobro"]) for r in _rows("buy")} == {("manual", None, False)}
    res = _stop(run, monkeypatch)
    assert res["success"] and res["left_open"] == pytest.approx(0.5) and run.venue.pos == pytest.approx(0.5)


def test_the_runs_own_loss_still_stops_it(run, site):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.5)
    _arrange(run, "live", ENTRY - 100)
    assert run.rail() == "sl_hit"


def test_adding_and_closing_again_on_the_site(run, site, monkeypatch):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.3)
    site("more", 0.2, ENTRY + 100, minutes=190)
    assert _ledger(run) == (pytest.approx(0.5), pytest.approx(ENTRY + 40), pytest.approx(SIZE))
    site("part", -0.1, minutes=180, appendix=1 | REDUCE_ONLY)
    site("rest", -0.4, minutes=170, parts=(-0.3, -0.1))
    assert _ledger(run)[0] == 0
    # And open again, the other way: the ledger must not still count the first one.
    site("short", -0.5, minutes=160)
    assert _ledger(run)[0] == pytest.approx(-0.5)
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-7.44)
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(-0.42)


@pytest.mark.parametrize("parts", [None, (-0.05, -0.45)])
def test_an_opposite_position_opened_on_the_site_is_the_users(run, site, monkeypatch, parts):  # noqa: F811
    """0.5 sold against the run's 0.08: the venue shows short 0.42. The first part alone is
    smaller than what the run holds, so only the size of the order says what it is."""
    run.fill(SIZE, ENTRY, FEE)
    site("short", -0.5, parts=parts)
    _arrange(run, "live", ENTRY + 100)
    snap = run.snap()
    assert snap["net_base"] == pytest.approx(SIZE)
    assert snap["session_pnl_net"] == pytest.approx(8.0 - FEE)
    assert run.rail() is None
    _arrange(run, "live", ENTRY - 100)
    assert run.rail() == "sl_hit"
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(-0.42)


def test_adding_to_an_opposite_position_closes_nothing(run, site):  # noqa: F811
    """The account is short 0.42. Selling 0.08 more has exactly the size of the run."""
    run.fill(SIZE, ENTRY, FEE)
    site("short", -0.5)
    site("more", -SIZE, minutes=190)
    assert _rows("more")[0]["sid"] is None
    assert ls.run_ledger(UID, NET, run.session())[2] == pytest.approx(SIZE)


# -- closing --------------------------------------------------------------------------
@pytest.mark.parametrize("base,appendix", [(-SIZE, 1), (-SIZE, 1 | REDUCE_ONLY), (-5.0, 1 | REDUCE_ONLY)])
def test_closing_the_runs_position_on_the_site_is_the_runs_result(run, site, base, appendix):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("close", base, ENTRY - 100, parts=(-SIZE,), appendix=appendix)
    assert [r["sid"] for r in _rows("close")] == [run.sid]
    assert ls._load_own_base(run.sid, UID, NET, PID) == pytest.approx(0.0)
    snap = run.snap()
    assert snap["realized_pnl"] == pytest.approx(-8.0) and not snap["has_position"]


def test_closing_everything_on_the_site_ends_both(run, site):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.5)
    site("all", -0.58, ENTRY - 100, minutes=150, parts=(-0.3, -0.28), appendix=1 | REDUCE_ONLY)
    assert _ledger(run)[0] == 0
    assert ls.run_ledger(UID, NET, run.session())[2] == pytest.approx(0.0)
    _arrange(run, "live", ENTRY - 100)
    assert run.snap()["session_pnl_net"] == pytest.approx(-8.0 - FEE)       # the loss is not hidden


# -- the run's own order, its tag lost ------------------------------------------------
def test_an_order_of_the_runs_that_lost_its_tag_is_still_closed(run, site, monkeypatch):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("lost", SIZE, appendix=ROUTED)
    site("buy", 0.5)
    assert _rows("lost")[0] == {"source": "strategy", "sid": run.sid, "via_nadobro": True}
    _arrange(run, "live", ENTRY - 10)
    assert run.snap()["net_base"] == pytest.approx(2 * SIZE)
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(0.5)


@pytest.mark.parametrize("appendix", [None, 1 | PRICE_TRIGGER])
def test_unknown_counts_in_the_result_but_is_never_sold(run, site, monkeypatch, appendix):  # noqa: F811
    """No appendix, or a price trigger beside a run with a trigger ladder of a version whose
    own triggers carried no builder id."""
    run.execute("UPDATE strategy_sessions SET strategy = 'rgrid' WHERE id = %s", (run.sid,))
    run.fill(SIZE, ENTRY, FEE)
    site("what", 0.5, appendix=appendix)
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE - 29.0)
    res = _stop(run, monkeypatch)
    assert run.venue.pos == pytest.approx(0.5)
    assert res["success"] and res["left_open"] == pytest.approx(0.5) and res["left_unsure"]


def _ladder_run(run, *, marked=True, strategy="rgrid"):  # noqa: F811
    """A run with a trigger ladder; ``marked``: of a version that signs its triggers with
    the builder id."""
    import json

    run.execute("UPDATE strategy_sessions SET strategy = %s, config_snapshot = %s::jsonb WHERE id = %s",
                (strategy, json.dumps({"triggers_carry_builder": True} if marked else {}), run.sid))
    run.fill(SIZE, ENTRY, FEE)


@pytest.mark.parametrize("flags", [0, REDUCE_ONLY])
def test_a_trigger_with_our_builder_id_is_the_runs_without_its_tag(run, site, monkeypatch, flags):  # noqa: F811
    _ladder_run(run)
    site("rung", SIZE if not flags else -SIZE, appendix=ROUTED | PRICE_TRIGGER | flags)
    assert _rows("rung")[0] == {"source": "strategy", "sid": run.sid, "via_nadobro": True}
    assert ls._load_own_base(run.sid, UID, NET, PID) == pytest.approx(0.0 if flags else 2 * SIZE)
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(0.0)


def test_rungs_of_both_versions_in_one_run(run, site, monkeypatch):  # noqa: F811
    """A run an update did not end: the rung with our id is closed with the run, the one
    without it stays unknown, also when it was signed after the start."""
    _ladder_run(run, marked=False)
    site("new", SIZE, appendix=ROUTED | PRICE_TRIGGER, signed=250)
    site("old", 0.05, appendix=1 | PRICE_TRIGGER, signed=290)
    assert [_rows(n)[0]["sid"] for n in ("new", "old")] == [run.sid, run.sid]
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE - 50 * (2 * SIZE + 0.05))
    res = _stop(run, monkeypatch)
    assert run.venue.pos == pytest.approx(0.05) and res["left_unsure"]


@pytest.mark.parametrize("strategy", ["rgrid", "dgrid"])
def test_a_trigger_the_user_set_on_the_site_beside_a_ladder_is_theirs(run, site, monkeypatch, strategy):  # noqa: F811
    """-$50 on the user's 0.5 is $25 and is not the run's: only its own $4 are."""
    _ladder_run(run, strategy=strategy)
    site("entry", 0.5, appendix=1 | PRICE_TRIGGER, signed=290)
    assert _rows("entry")[0] == {"source": "manual", "sid": None, "via_nadobro": False}
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-4.0 - FEE)
    res = _stop(run, monkeypatch)
    assert res["success"] and not res["left_unsure"] and run.venue.pos == pytest.approx(0.5)


@pytest.mark.parametrize("case", ["older version", "signed before the run", "signing time unknown", "no builder id"])
def test_a_trigger_that_may_be_an_old_rung_stays_unknown(run, site, monkeypatch, case):  # noqa: F811
    """The run is five hours old. A rung an older version left can fill for up to 7 days."""
    from src.nadobro.quant import user_analytics

    _ladder_run(run, marked=case != "older version")
    if case == "no builder id":
        monkeypatch.setattr(user_analytics, "our_builder_id", lambda *_a: None)
    signed = {"signed before the run": 301, "signing time unknown": None}.get(case, 290)
    site("what", 0.5, appendix=1 | PRICE_TRIGGER, signed=signed)
    assert _rows("what")[0]["sid"] == run.sid
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE - 29.0)      # counted, so no loss is hidden
    res = _stop(run, monkeypatch)
    assert run.venue.pos == pytest.approx(0.5) and res["left_unsure"]       # and never sold


def test_a_twap_is_never_the_bots(run, site):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("twap", 0.5, appendix=1 | TWAP)
    assert _ledger(run)[0] == pytest.approx(0.5)


# -- take profits, stops and trigger orders the user set on the site ------------------
def test_a_trigger_order_beside_a_run_without_a_ladder_is_the_users(run, site, monkeypatch):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("entry", 0.5, appendix=1 | PRICE_TRIGGER)
    _arrange(run, "live", ENTRY - 30)
    assert run.snap()["session_pnl_net"] == pytest.approx(-2.4 - FEE)
    assert run.rail() is None
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(0.5)


@pytest.mark.parametrize("appendix", [1 | REDUCE_ONLY | PRICE_TRIGGER, None])
def test_the_users_position_ends_with_a_close_nobody_tagged(run, site, appendix):  # noqa: F811
    """Its take profit fired, or its flags are unreadable. The ledger went on counting the
    0.5, so a short opened later was the run's, and its volume held the close."""
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.5)
    site("tp", -0.5, ENTRY + 100, minutes=190, parts=(-0.2, -0.3), appendix=appendix)
    assert ls.run_ledger(UID, NET, run.session())[0] == 0
    site("short", -0.5, minutes=160)
    _arrange(run, "live", ENTRY + 100)                  # the short loses $50
    snap = run.snap()
    assert snap["foreign_size"] == pytest.approx(-0.5)
    assert snap["session_pnl_net"] == pytest.approx(8.0 - FEE)
    assert snap["volume"] == pytest.approx(SIZE * ENTRY, abs=2 * FEE)


def test_closing_everything_ends_a_run_that_is_small_beside_the_user(run, site):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 10.0)
    site("all", -10.08, ENTRY - 10, minutes=150)
    assert ls.run_ledger(UID, NET, run.session()) == (0.0, 0.0, pytest.approx(0.0))
    _arrange(run, "live", ENTRY - 1000)
    assert run.snap()["session_pnl_net"] == pytest.approx(-0.8 - FEE) and run.rail() is None


@pytest.mark.parametrize("strategy", ["grid", "rgrid"])
@pytest.mark.parametrize("trigger", [0, PRICE_TRIGGER])
def test_what_one_order_of_the_users_closed_stays_closed(run, site, strategy, trigger):  # noqa: F811
    """The site shows one position of 0.58, and closing it ends both parts. The run's $0.80
    loss is final: it went on moving with the price and stopped the run at any drop."""
    run.execute("UPDATE strategy_sessions SET strategy = %s WHERE id = %s", (strategy, run.sid))
    run.fill(SIZE, ENTRY, FEE)
    site("buy", 0.5)
    site("all", -0.58, ENTRY - 10, minutes=150, parts=(-0.3, -0.28), appendix=1 | REDUCE_ONLY | trigger)
    for mid in (ENTRY - 1000, ENTRY + 2000):
        _arrange(run, "live", mid)
        snap = run.snap()
        assert not snap["has_position"] and not snap["unrealized_estimated"]
        assert snap["session_pnl_net"] == pytest.approx(-0.8 - FEE)
        assert run.rail() is None
    run.fill(SIZE, ENTRY - 20, FEE, minutes=100)        # and the run goes on
    for source in ("live", "cross"):
        _arrange(run, source, ENTRY - 120)
        assert run.snap()["session_pnl_net"] == pytest.approx(-0.8 - 8.0 - 2 * FEE)


# -- tags that came late or not at all ------------------------------------------------
@pytest.mark.parametrize("source", ("desk", "copy"))
def test_a_position_the_bot_knows_is_not_the_runs_is_never_sold(run, site, monkeypatch, source):  # noqa: F811
    """The sync saw the fill before its tag, or only the copy's own record names it. It has
    our builder id, and the time window gave it to the run."""
    import json

    run.fill(SIZE, ENTRY, FEE)
    if source == "copy":
        run.execute(
            "INSERT INTO trades_mainnet (user_id, product_id, product_name, order_type, side, size, fill_size, price, "
            "fill_price, status, order_digest, source) VALUES (%s, 2, 'BTC-PERP', 'MARKET', 'long', 0.5, 0.5, %s, %s, "
            "'filled', '0xresult_other', 'copy')", (UID, ENTRY, ENTRY))
    site("other", 0.5, appendix=ROUTED)
    if source == "desk":
        run.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s,'filled',%s::jsonb,%s)",
                    ("t:0xresult_other", json.dumps({"source": "desk", "product_id": PID}), "0xresult_other"))
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(0.5)


# -- a position from before the run ---------------------------------------------------
def test_a_position_from_before_the_run_is_left_at_once(run, monkeypatch):  # noqa: F811
    """No fill since the start explains it, but the session says it was there: a stop has
    nothing to wait for, and the user is told that it is theirs."""
    import json

    from src.nadobro.strategy import strategy_lifecycle as sl

    run.execute("UPDATE strategy_sessions SET config_snapshot = %s::jsonb WHERE id = %s",
                (json.dumps({"baseline_size": 0.5, "baseline_entry": ENTRY}), run.sid))
    run.venue.pos, run.venue.balance = 0.5, -0.5 * ENTRY
    run.fill(SIZE, ENTRY, FEE)
    monkeypatch.setattr("src.nadobro.venue.nado_sync.record_new_fills", lambda *_a: pytest.fail("waited"))
    monkeypatch.setattr(sl.time, "sleep", lambda *_a: pytest.fail("waited"))
    res = _stop(run, monkeypatch)
    assert res["left_open"] == pytest.approx(0.5) and not res["left_unsure"]


# -- a fill the sync has not stored yet (it reads them every five minutes) ------------
@pytest.mark.parametrize("base", (0.5, -0.5))
def test_a_position_just_opened_on_the_site_does_not_stop_the_run(run, site, base):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("new", base, seen=False)
    _arrange(run, "live", ENTRY - 30 if base > 0 else ENTRY + 30)
    assert run.rail() is None
    assert [r["sid"] for r in _rows("new")] == [None]


@pytest.mark.parametrize("answer", [[], None])
def test_the_archive_can_be_a_moment_behind(run, site, monkeypatch, answer):  # noqa: F811
    """It answers without the fill, or the read is refused: the run is judged on its own
    fills for a minute. If the fill is still missing then, the size counts, so a loss is
    not hidden for good."""
    import time

    run.fill(SIZE, ENTRY, FEE)
    site("new", 0.5, seen=False)
    run.unseen = answer
    _arrange(run, "live", ENTRY - 30)
    assert run.rail() is None
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 61)
    assert run.rail() == "sl_hit"


def test_a_stop_reads_the_fills_before_it_closes(run, site, monkeypatch):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("new", 0.5, seen=False)
    site("own", SIZE, appendix=ROUTED, seen=False)
    res = _stop(run, monkeypatch)
    assert run.venue.pos == pytest.approx(0.5) and res["success"] and not res.get("left_unsure")


def test_a_stop_that_cannot_read_them_closes_what_is_proven(run, site, monkeypatch):  # noqa: F811
    run.fill(SIZE, ENTRY, FEE)
    site("new", 0.5, seen=False)

    run.unseen = None                           # the archive read is refused
    res = _stop(run, monkeypatch)
    assert run.venue.pos == pytest.approx(0.5) and res["left_unsure"]


# -- copy trading and the Desk --------------------------------------------------------
@pytest.mark.parametrize("source", ("copy", "desk"))
def test_a_copied_or_desk_position_beside_it_stays_apart(run, site, monkeypatch, source):  # noqa: F811
    import json

    run.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s,'filled',%s::jsonb,%s)",
                ("t:0xresult_other", json.dumps({"source": source, "product_id": PID}), "0xresult_other"))
    run.fill(SIZE, ENTRY, FEE)
    site("other", 0.2, appendix=ROUTED)
    site("buy", 0.5, minutes=190)
    lot = ls.user_lot(UID, NET, run.session())
    assert (lot.net, lot.others) == (pytest.approx(0.5), pytest.approx(SIZE + 0.2))
    _arrange(run, "live", ENTRY - 50)
    assert run.snap()["session_pnl_net"] == pytest.approx(-7.44)
    assert _stop(run, monkeypatch)["success"] and run.venue.pos == pytest.approx(0.7)


# -- Delta Neutral's perp leg ---------------------------------------------------------
@pytest.mark.parametrize("base,own", [(-0.5, -0.08), (0.5, -0.08), (0.05, -0.03)])
def test_the_perp_leg_of_delta_neutral(run, site, base, own):  # noqa: F811
    """What Stop may close there is the run's; buying part of the short back is its close."""
    from src.nadobro.models.database import get_session_net_base_by_product

    run.execute("UPDATE strategy_sessions SET strategy = 'dn' WHERE id = %s", (run.sid,))
    run.fill(-SIZE, ENTRY, FEE)
    site("perp", base)
    assert [r["sid"] for r in _rows("perp")] == [run.sid if abs(base) < SIZE else None]
    assert float(get_session_net_base_by_product(run.sid, NET)[PID]) == pytest.approx(own)
