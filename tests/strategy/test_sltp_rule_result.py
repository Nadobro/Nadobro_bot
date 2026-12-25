"""What a perp run's SL and TP are judged on (owner rule 2026-12-24): realized +
unrealized PnL - fees - funding, each exactly once and only the run's own.

$200 run at 40x: SL 5% ends it at -$10, TP 50% at +$100. The database, the fill sync,
the snapshot and the rail are the real ones; only the venue's position read and the
stop order are fakes."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the local test Postgres")

UID, NET, PID = 990_881, "mainnet", 2
MARGIN, ENTRY, SIZE = 200.0, 100_000.0, 0.08
FEE = 3.44                                   # 4.3bp of $8,000
CLOSE = 0.00043                              # the taker fee of the order that ends the run
NOW = datetime.now(timezone.utc).replace(microsecond=0)


class Venue:
    """One netted BTC position. ``balance`` is what the venue calls v_quote_balance."""

    def __init__(self):
        self.pos, self.balance, self.mid, self.listed = 0.0, 0.0, ENTRY, True

    def get_market_price(self, *_a, **_k):
        return {"mid": self.mid}

    def get_all_positions(self, **_k):
        if not self.listed:
            raise RuntimeError("rate limited")
        if abs(self.pos) < 1e-12:
            return []
        return [{"product_id": PID, "amount": abs(self.pos), "signed_amount": self.pos,
                 "side": "LONG" if self.pos > 0 else "SHORT", "price": abs(self.balance / self.pos),
                 "v_quote_balance": self.balance}]

    def get_open_orders(self, *_a, **_k):
        return []


class Run:
    def __init__(self, monkeypatch):
        from src.nadobro.db import execute, execute_returning
        from src.nadobro.strategy import bot_runtime, engine_runtime

        self.execute, self.br, self.venue, self.stops, self.seq = execute, bot_runtime, Venue(), [], 0
        self.sid = execute_returning(
            "INSERT INTO strategy_sessions (user_id, strategy, product_id, product_name, network, started_at, status) "
            "VALUES (%s, 'grid', 2, 'BTC', %s, %s, 'running') RETURNING id",
            (UID, NET, NOW - timedelta(hours=5)))["id"]
        self.state = {"strategy": "grid", "running": True, "product": "BTC", "strategy_session_id": self.sid,
                      "run_margin_usd": MARGIN, "notional_usd": MARGIN, "sl_pct": 5.0, "tp_pct": 50.0}

        async def stop(*_a, reason, **_k):
            self.stops.append(reason)

        monkeypatch.setattr(bot_runtime, "_stop_session", stop)
        monkeypatch.setattr(bot_runtime, "_runtime_loop", None)
        monkeypatch.setattr(engine_runtime, "note_run_venue_position", lambda *_a: None)

    def fill(self, base, price, fee, *, minutes=270, owner="run", known=True, builder=None, appendix=None):
        """A fill on the venue; ``known=False``: the bot has not recorded it yet;
        ``owner=None``: of an order the bot has no tag for."""
        from src.nadobro.venue import nado_sync

        self.venue.pos += base
        self.venue.balance -= base * price + fee
        if not known:
            return
        self.seq += 1
        digest = f"0xresult{self.seq}"
        tag = {"source": "strategy", "strategy_session_id": self.sid} if owner == "run" else {"source": "manual"}
        if owner:
            self.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s, 'filled', %s::jsonb, %s)",
                         (f"t:{digest}", json.dumps({**tag, "product_id": PID}), digest))
        x18 = 10 ** 18
        if appendix is None and builder is not None:        # the venue signs it into the order's flags
            appendix = str(builder << 48 | 1)
        nado_sync._write_matches(UID, NET, [{
            "submission_idx": str(990_881_000 + self.seq), "product_id": PID, "product_name": "BTC-PERP",
            "digest": digest, "base_filled": str(round(base * 1e9) * 10 ** 9),
            "quote_filled": str(round((-base * price - fee) * 1e9) * 10 ** 9), "fee": str(int(fee * x18)),
            "timestamp": int((NOW - timedelta(minutes=minutes)).timestamp()), "isolated": False, "builder_id": builder,
            "order": {"digest": digest, "appendix": appendix}}])

    def funding(self, amount, *, minutes=60, charged=None):
        from src.nadobro.venue import nado_sync

        self.venue.balance -= amount
        held = self.venue.pos if charged is None else charged
        nado_sync._write_funding(UID, NET, [{
            "type": "funding", "product_id": PID, "amount": str(round(amount * 1e9) * 10 ** 9),
            "balance_amount": str(round(held * 1e9) * 10 ** 9), "rate_x18": "0", "oracle_price_x18": "0",
            "timestamp": int((NOW - timedelta(minutes=minutes)).timestamp())}])

    def stored(self, kind, *, age=0):
        """The synced positions row: 'cross', 'isolated' (no PnL, no entry) or 'corrupt'
        (the indexer's figures are nonsense, so the sync wrote ``unsettled``)."""
        from src.nadobro.quant.portfolio_calculator import positions_from_account_summary
        from src.nadobro.venue import nado_sync

        v, notional = self.venue, abs(self.venue.pos) * self.venue.mid
        row = {"product_id": PID, "symbol": "BTC-PERP", "position_size": str(v.pos), "notional_value": str(notional)}
        if kind == "isolated":
            summary = {"isolated_positions": [{**row, "net_margin": "200", "leverage": "40"}]}
        else:
            entry = 170_000.0 if kind == "corrupt" else ENTRY
            summary = {"cross_positions": [{
                **row, "avg_entry_price": str(entry), "est_pnl": str(v.pos * (v.mid - entry)),
                "unsettled": str(v.pos * v.mid + v.balance), "margin_used": "200", "leverage": "40"}]}
        nado_sync._write_positions(UID, NET, [p.to_dict() for p in positions_from_account_summary(summary)])
        self.execute("UPDATE positions SET synced_at = now() - (%s * interval '1 second') WHERE user_id = %s", (age, UID))

    def session(self):
        from src.nadobro.db import query_one

        return dict(query_one("SELECT * FROM strategy_sessions WHERE id = %s", (self.sid,)))

    def snap(self):
        from src.nadobro.trading.live_session import get_live_session_snapshot

        return get_live_session_snapshot(UID, NET, self.session(), state=self.state, client=self.venue)

    def rail(self):
        """One pass of the real rail; the reason it stopped the run with, or None."""
        self.stops.clear()
        asyncio.run(self.br._run_sltp_safety_rails(UID, NET, self.state, self.state["strategy"], "BTC", self.venue))
        return self.stops[0] if self.stops else None

    def price_for(self, result, costs):
        """The price at which closing now leaves the run exactly at ``result``."""
        return (result + SIZE * ENTRY + costs) / (SIZE * (1 - CLOSE))


@pytest.fixture
def run(monkeypatch):
    from src.nadobro.db import execute

    def wipe():
        for table in ("trades_mainnet", "strategy_sessions", "positions", "funding_payments_mainnet"):
            execute(f"DELETE FROM {table} WHERE user_id = %s", (UID,))
        execute("DELETE FROM order_intents WHERE order_digest LIKE %s", ("0xresult%",))

    wipe()
    execute("INSERT INTO users (telegram_id) VALUES (%s) ON CONFLICT DO NOTHING", (UID,))
    yield Run(monkeypatch)
    wipe()
    execute("DELETE FROM users WHERE telegram_id = %s", (UID,))


SOURCES = ("cross", "corrupt", "isolated", "live", "stale")


def _arrange(run, source, mid):
    run.venue.mid = mid
    run.execute("DELETE FROM positions WHERE user_id = %s", (UID,))
    if source == "stale":
        run.stored("cross", age=600)
        run.venue.listed = False            # and the venue cannot be read either
    elif source != "live":
        run.stored(source)


# -- the owner's example, whichever way the position is read --------------------------
@pytest.mark.parametrize("source", SOURCES)
def test_five_percent_of_200_is_ten_dollars(run, source):
    run.fill(SIZE, ENTRY, FEE)
    run.funding(0.5)
    _arrange(run, source, run.price_for(-9.99, FEE + 0.5))
    assert run.rail() is None
    _arrange(run, source, run.price_for(-10.0, FEE + 0.5) - 1e-6)
    assert run.rail() == "sl_hit"


@pytest.mark.parametrize("source", ("cross", "corrupt", "isolated", "live"))
def test_fifty_percent_of_200_is_a_hundred_dollars(run, source):
    run.fill(SIZE, ENTRY, FEE)
    run.funding(0.5)
    _arrange(run, source, run.price_for(99.99, FEE + 0.5))
    assert run.rail() is None
    _arrange(run, source, run.price_for(100.0, FEE + 0.5) + 1e-6)
    assert run.rail() == "tp_hit"


@pytest.mark.parametrize("source", ("cross", "live"))
def test_a_changed_stop_is_followed_live(run, source):
    run.fill(SIZE, ENTRY, FEE)
    _arrange(run, source, run.price_for(-12.0, FEE))
    run.state["sl_pct"] = 7.0
    assert run.rail() is None               # raised: $14
    run.state["sl_pct"] = 5.0
    assert run.rail() == "sl_hit"           # lowered again: $10


# -- MARGIN-4 -------------------------------------------------------------------------
@pytest.mark.parametrize("source", SOURCES)
def test_fees_and_funding_count_once_however_the_position_is_read(run, source):
    run.fill(SIZE, ENTRY, FEE)
    run.funding(0.5)
    _arrange(run, source, ENTRY)
    snap = run.snap()
    assert snap["unrealized_pnl"] == pytest.approx(0.0, abs=1e-6)
    assert snap["session_pnl_net"] == pytest.approx(-3.94)
    assert not snap["unrealized_estimated"]


@pytest.mark.parametrize("source", SOURCES)
def test_profit_already_taken_counts_once(run, source):
    """The venue still carries the PnL of the part that is closed in its balance."""
    run.fill(2 * SIZE, ENTRY, 2 * FEE)
    run.fill(-SIZE, ENTRY + 500, FEE, minutes=200)      # +$40
    _arrange(run, source, ENTRY - 1000)                 # -$80 on the rest
    snap = run.snap()
    assert snap["realized_pnl"] == pytest.approx(40.0)
    assert snap["unrealized_pnl"] == pytest.approx(-80.0)
    assert snap["session_pnl_net"] == pytest.approx(-40.0 - 3 * FEE)


def test_what_an_earlier_run_left_in_the_venue_balance_is_not_this_runs(run):
    run.venue.balance = 60.0
    run.fill(SIZE, ENTRY, FEE)
    _arrange(run, "live", ENTRY - 500)                  # -$40
    assert run.snap()["session_pnl_net"] == pytest.approx(-43.44)
    assert run.rail() == "sl_hit"


def test_a_short_and_a_users_position_beside_it(run):
    run.fill(-SIZE, ENTRY, FEE)
    run.fill(0.5, ENTRY - 1000, 21.0, owner="user", minutes=200)
    _arrange(run, "live", ENTRY + 1000)
    snap = run.snap()
    assert snap["foreign_size"] == pytest.approx(0.5)
    assert snap["unrealized_pnl"] == pytest.approx(-80.0)
    assert snap["session_pnl_net"] == pytest.approx(-83.44)


# -- a fill the bot has not recorded yet ----------------------------------------------
def test_an_unrecorded_fill_is_said_and_never_hides_a_loss(run):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(SIZE, ENTRY, FEE, known=False)
    _arrange(run, "live", ENTRY - 1000)                 # -$160 - $6.88 on both
    snap = run.snap()
    assert snap["unrealized_estimated"] is True
    assert snap["session_pnl_net"] == pytest.approx(-160.0 - 2 * FEE)
    assert run.rail() == "sl_hit"


def test_an_unrecorded_fill_does_not_count_the_costs_twice(run):
    """-$6.88 is not -$10: a fill that is a moment late must not end the run."""
    run.fill(SIZE, ENTRY, FEE)
    run.fill(SIZE / 100, ENTRY, FEE / 100, known=False)
    _arrange(run, "live", ENTRY)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE * 1.01)
    assert run.rail() is None


def test_an_unrecorded_fill_never_uses_an_old_balance_to_hide_a_loss(run):
    run.venue.balance = 500.0                           # from before the run
    run.fill(SIZE, ENTRY, FEE)
    run.fill(SIZE / 100, ENTRY, 0.0, known=False)
    _arrange(run, "live", ENTRY - 1000)
    assert run.snap()["session_pnl_net"] <= -83.0
    assert run.rail() == "sl_hit"


def test_no_profit_is_taken_on_an_estimate(run):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(SIZE, ENTRY, FEE, known=False)
    _arrange(run, "live", ENTRY + 3000)
    assert run.snap()["session_pnl_net"] > 110.0
    assert run.rail() is None


@pytest.mark.parametrize("left", [SIZE, 0.0])
@pytest.mark.parametrize("source", ("cross", "live"))
def test_no_profit_is_taken_while_a_close_is_not_recorded(run, source, left):
    """+$150 booked, then a lot closed at a loss that the bot has not seen yet: the size
    left (or none) says nothing of that loss, and the run is not at +$100."""
    run.fill(-0.2, ENTRY, 0.0, minutes=280)
    run.fill(0.2, ENTRY - 750, 0.0, minutes=275)
    run.fill(2 * SIZE, ENTRY, FEE)
    run.fill(left - 2 * SIZE, ENTRY - 370, 0.0, known=False)
    _arrange(run, source if left else "live", ENTRY - 370)      # -$59.20 on both lots
    snap = run.snap()
    assert snap["unrealized_estimated"] is True
    assert snap["session_pnl_net"] == pytest.approx(150.0 - 59.2 - FEE)
    assert run.rail() is None


def test_a_loss_closed_but_not_recorded_yet_is_not_hidden(run):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(-SIZE, ENTRY - 1000, FEE, known=False)
    _arrange(run, "live", ENTRY - 1000)
    assert run.snap()["session_pnl_net"] == pytest.approx(-83.44)
    assert run.rail() == "sl_hit"


# -- the user's own position on the same market ---------------------------------------
@pytest.mark.parametrize("source", ("cross", "live"))
@pytest.mark.parametrize("move", (1000, -1000))
def test_closing_your_own_position_on_the_nado_site_is_not_the_runs_profit(run, source, move):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(0.5, ENTRY, 0.0, owner="user", minutes=200)
    run.fill(-0.3, ENTRY + 1000, 0.0, owner=None, minutes=100, builder=0)
    run.fill(-0.2, ENTRY + 1000, 0.0, owner=None, minutes=99, builder=0)
    _arrange(run, source, ENTRY + move)
    snap = run.snap()
    assert snap["net_base"] == pytest.approx(SIZE) and not snap["unrealized_estimated"]
    assert snap["session_pnl_net"] == pytest.approx(SIZE * move - FEE)


def test_a_close_routed_by_the_bot_stays_the_runs_when_its_tag_is_lost(run, monkeypatch):
    """The user holds the same side, so the size alone could be a close of theirs."""
    monkeypatch.setattr("src.nadobro.quant.user_analytics.our_builder_id", lambda *_a: 77)
    run.fill(SIZE, ENTRY, FEE)
    run.fill(0.5, ENTRY, 0.0, owner="user", minutes=200)
    run.fill(-SIZE, ENTRY - 1000, FEE, owner=None, minutes=100, builder=77)
    _arrange(run, "live", ENTRY - 1000)
    assert run.snap()["realized_pnl"] == pytest.approx(-80.0)
    assert run.rail() == "sl_hit"


# -- MARGIN-10 ------------------------------------------------------------------------
def test_a_payment_is_in_the_result_as_soon_as_it_is_stored(run):
    run.fill(SIZE, ENTRY, FEE)
    run.funding(4.0)
    assert run.session()["total_funding_paid"] == pytest.approx(4.0)


@pytest.mark.parametrize("own,theirs,paid,share", [
    (0.08, 0.92, 10.0, 0.8),            # the run is 8% of the position
    (0.08, -0.06, 0.2, 0.8),            # opposite sides: the run pays on its own whole size
    (0.08, -0.5, -4.2, 0.8),            # the account receives, the run still pays
    (-0.08, 0.5, 4.2, -0.8),            # and the other way round
])
def test_only_the_runs_share_of_a_payment_counts(run, own, theirs, paid, share):
    run.fill(own, ENTRY, 0.0)
    run.fill(theirs, ENTRY, 0.0, owner="user")
    run.funding(paid)
    assert run.session()["total_funding_paid"] == pytest.approx(share)


def test_a_payment_from_before_the_users_position_is_all_the_runs(run):
    run.fill(SIZE, ENTRY, 0.0, minutes=270)
    run.fill(0.92, ENTRY, 0.0, owner="user", minutes=90)
    run.funding(0.8, minutes=120, charged=SIZE)
    run.funding(10.0, minutes=60)
    assert run.session()["total_funding_paid"] == pytest.approx(1.6)


def test_a_payment_whose_share_is_unknown_is_kept_and_logged(run, caplog):
    run.fill(SIZE, ENTRY, 0.0)
    run.fill(0.2, ENTRY, 0.0, owner="user")
    run.funding(3.0, charged=5.0)                       # the venue charged a size nobody recorded
    assert run.session()["total_funding_paid"] == pytest.approx(3.0)
    assert "funding share unknown" in caplog.text
    run.funding(-3.0, charged=-5.0, minutes=30)         # money received is not credited
    assert run.session()["total_funding_paid"] == pytest.approx(3.0)


def test_a_payment_on_more_than_the_run_holds_is_not_taken_for_its_own(run, caplog):
    """Nobody else's fill is known, but the venue charged a far larger position."""
    run.fill(SIZE, ENTRY, 0.0)
    run.funding(3.0, charged=5.0)
    assert run.session()["total_funding_paid"] == pytest.approx(3.0)
    assert "funding share unknown" in caplog.text
    run.funding(-30.0, charged=5.0, minutes=30)
    assert run.session()["total_funding_paid"] == pytest.approx(3.0)


def test_the_users_funding_does_not_stop_the_run(run):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(0.92, ENTRY, 0.0, owner="user")
    run.funding(10.0)
    _arrange(run, "live", ENTRY)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE - 0.8)
    assert run.rail() is None


def test_a_payment_that_arrives_after_the_stop_still_reaches_the_run(run):
    run.fill(SIZE, ENTRY, 0.0)
    run.execute("UPDATE strategy_sessions SET status = 'stopped', stopped_at = %s WHERE id = %s",
                (NOW - timedelta(minutes=20), run.sid))
    run.funding(1.5, minutes=30)
    run.funding(1.0, minutes=10)                        # after the run
    assert run.session()["total_funding_paid"] == pytest.approx(1.5)


# -- a trade the user makes on the Nado site meanwhile ----------------------------------
@pytest.fixture
def ours(monkeypatch):
    monkeypatch.setattr("src.nadobro.quant.user_analytics.our_builder_id", lambda *_a: 77)


@pytest.mark.parametrize("source", ("cross", "live"))
@pytest.mark.parametrize("theirs", (0.5, -0.5))
def test_a_position_opened_on_the_nado_site_is_not_the_runs(run, ours, source, theirs):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(theirs, ENTRY, 0.0, owner=None, builder=0, minutes=100)
    for mid in (ENTRY - 20, ENTRY + 300):               # -$10 and +$150 on the user's own
        _arrange(run, source, mid)
        snap = run.snap()
        assert snap["net_base"] == pytest.approx(SIZE) and snap["foreign_size"] == pytest.approx(theirs)
        assert snap["session_pnl_net"] == pytest.approx(SIZE * (mid - ENTRY) - FEE)
        assert run.rail() is None


def test_the_funding_of_that_position_is_not_the_runs(run, ours):
    run.fill(SIZE, ENTRY, 0.0)
    run.fill(0.92, ENTRY, 0.0, owner=None, builder=0, minutes=100)
    run.funding(10.0)
    assert run.session()["total_funding_paid"] == pytest.approx(0.8)


def test_closing_the_run_on_the_nado_site_is_the_runs_result(run, ours):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(-SIZE, ENTRY - 1000, FEE, owner=None, builder=0, minutes=100)
    _arrange(run, "live", ENTRY - 1000)
    assert run.snap()["session_pnl_net"] == pytest.approx(-80.0 - 2 * FEE)
    assert run.rail() == "sl_hit"


def test_a_run_closed_there_does_not_get_the_users_next_position(run, ours):
    run.fill(SIZE, ENTRY, FEE)
    run.fill(-SIZE, ENTRY, 0.0, owner=None, builder=0, minutes=100)
    run.fill(0.5, ENTRY, 0.0, owner=None, builder=0, minutes=90)
    _arrange(run, "live", ENTRY - 200)                  # -$100 on the user's own
    snap = run.snap()
    assert snap["net_base"] == pytest.approx(0.0) and snap["session_pnl_net"] == pytest.approx(-FEE)
    assert run.rail() is None


def test_unreadable_funding_is_not_a_run_without_funding(run, monkeypatch):
    """The refresh of the session totals wrote a zero over it first."""
    from src.nadobro.models import database as db

    run.fill(SIZE, ENTRY, FEE)
    run.funding(4.0)

    def unreadable(*_a):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(db, "_run_funding", unreadable)
    db.rollup_session_from_trades(run.sid, NET)
    db.rollup_engine_session_pnl_funding(run.sid, NET)
    assert run.session()["total_funding_paid"] == pytest.approx(4.0)


def test_a_rung_of_the_run_whose_tag_is_lost_stays_the_runs(run, ours):
    """Reverse Grid enters with price triggers; an older version signed them without the
    builder id."""
    run.execute("UPDATE strategy_sessions SET strategy = 'rgrid' WHERE id = %s", (run.sid,))
    run.state["strategy"] = "rgrid"
    run.fill(SIZE, ENTRY, FEE)
    run.fill(SIZE, ENTRY, FEE, owner=None, builder=0, appendix=str(1 | 1 << 12), minutes=100)
    _arrange(run, "live", ENTRY - 100)
    assert run.snap()["net_base"] == pytest.approx(2 * SIZE)
    assert run.rail() == "sl_hit"                       # -$16 - $6.88


@pytest.mark.parametrize("how", ["engine order", "price trigger"])
def test_the_builder_fee_of_a_fill_is_counted_once(run, ours, monkeypatch, how):
    """The archive names two amounts per fill, ``fee`` and ``builder_fee``. The run's result
    takes ``fee`` as the whole cost: before the venue confirms an engine fill (the recorder
    splits 1bp out of it), and after. ``builder_fee`` is kept beside it and never added."""
    from src.nadobro.db import query_one
    from src.nadobro.engine.types import TradeType
    from src.nadobro.models.database import get_session_live_metrics
    from src.nadobro.trading import engine_persistence as ep
    from src.nadobro.venue import nado_sync

    def fees():
        return get_session_live_metrics(run.sid, NET, UID)["fees"]

    digest, x18 = "0xresult_builder", 10 ** 18
    run.execute("INSERT INTO order_intents (intent_id, status, value, order_digest) VALUES (%s, 'filled', %s::jsonb, %s)",
                (f"t:{digest}", json.dumps({"source": "strategy", "strategy_session_id": run.sid, "product_id": PID}), digest))
    if how == "engine order":                   # a trigger's fill is known only from the venue
        monkeypatch.setattr(ep, "_resolve_engine_fill_product", lambda *_a: (PID, "BTC-PERP"))
        ep.DbTradeRecorder().record(f"grid:{UID}:{NET}", "BTC-PERP", TradeType.BUY, SIZE, ENTRY, FEE, digest)
        assert fees() == pytest.approx(FEE)
    run.venue.pos, run.venue.balance = SIZE, -SIZE * ENTRY - FEE
    nado_sync._write_matches(UID, NET, [{
        "submission_idx": "990881777", "product_id": PID, "product_name": "BTC-PERP", "digest": digest,
        "base_filled": str(round(SIZE * 1e9) * 10 ** 9), "quote_filled": str(round((-SIZE * ENTRY - FEE) * 1e9) * 10 ** 9),
        "fee": str(round(FEE * x18)), "builder_fee": str(round(0.80 * x18)), "isolated": False,
        "timestamp": int((NOW - timedelta(minutes=100)).timestamp()),
        "order": {"appendix": str(77 << 48 | 10 << 38 | (how == "price trigger") << 12 | 1)}}])
    row = query_one("SELECT COUNT(*) AS n, MAX(builder_fee_x18) AS builder FROM trades_mainnet WHERE order_digest = %s", (digest,))
    assert row["n"] == 1 and (row["builder"] is None or float(row["builder"]) / x18 == pytest.approx(0.80))
    assert fees() == pytest.approx(FEE)
    assert run.session()["total_fees_paid"] == pytest.approx(FEE)
    _arrange(run, "live", ENTRY)
    assert run.snap()["session_pnl_net"] == pytest.approx(-FEE)
