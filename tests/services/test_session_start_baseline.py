"""accounting-stale-baseline-phantom-pnl: a position closed just before Start is
still 'open' in the synced positions table for a while. It must never count as
this run's PnL, nor as its starting baseline."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest

from _life_rig import UID, rig  # noqa: F401 - rig is a fixture


class Book:
    """The positions table + session metrics the snapshot reads."""

    def __init__(self, rig):  # noqa: F811
        self.rig, self.rows, self.started = rig, [], time.time()
        p = rig.mp.setattr
        p(rig.ls, "get_live_session_snapshot", rig.real_snapshot)
        p(rig.mdb, "get_open_position_rows_for_product", lambda *_a: [dict(r) for r in self.rows])
        p(rig.mdb, "get_session_live_metrics", lambda *_a, **_k: {"fills": 0})
        p(rig.mdb, "get_session_turnover", lambda *_a, **_k: {})
        p(rig.mdb, "count_open_orders_for_product", lambda *_a, **_k: 0)

    def row(self, *, size=0.01, entry=50000.0, mark=60000.0, age=0.0):
        self.rows = [{
            "side": "long", "size": size, "avg_entry_price": entry,
            "est_pnl": size * (mark - entry), "unsettled": size * (mark - entry),
            "synced_ts": time.time() - age,
        }]

    def start(self, strategy="mid"):
        self.rig.kv.clear()
        self.rig.sessions.clear()
        sid = self.rig.br._create_session(UID, strategy, "BTC", "mainnet", {"notional_usd": 100})
        self.rig.sessions[sid]["started_at"] = datetime.fromtimestamp(self.started, timezone.utc)
        self.rig.kv["strategy_bot:42:mainnet"] = __import__("json").dumps({
            "running": True, "boot_id": self.rig.br.BOOT_ID, "strategy": strategy, "product": "BTC", "strategy_session_id": sid,
            "sl_pct": 5.0, "tp_pct": 5.0, "rgrid_stop_loss_pct": 5.0, "rgrid_take_profit_pct": 5.0,
            "notional_usd": 100.0,
        })

    def rail(self, strategy="mid"):
        asyncio.run(self.rig.job(strategy=strategy, safety_only=True))
        return self.rig.state()["running"]


@pytest.fixture
def book(rig):  # noqa: F811
    rig.venue.mid = 60000.0
    return Book(rig)


@pytest.mark.parametrize("strategy", ["grid", "rgrid", "dgrid", "mid"])
@pytest.mark.parametrize("entry", [50000.0, 70000.0])
def test_no_phantom_before_or_after_the_sync_catches_up(book, strategy, entry):
    book.row(entry=entry, age=40)                  # closed on the venue, row not synced
    book.start(strategy)
    assert book.rail(strategy) is True, "stopped on the closed position's PnL (row still open)"
    book.rows = []                                 # the sync closes the row
    assert book.rail(strategy) is True, "stopped on a phantom baseline (row closed)"
    assert book.rig.venue.closes == []


def test_row_written_by_a_sync_already_in_flight_at_start_is_not_trusted(book):
    book.start()
    book.started = time.time() - 5
    book.rig.sessions[1]["started_at"] = datetime.fromtimestamp(book.started, timezone.utc)
    book.row(entry=70000.0, age=2)                 # synced after start, read before the close
    assert book.rail() is True


def test_unreadable_position_is_unknown_not_the_old_row(book):
    """The live read fails: neither the pre-start row nor 'flat' may be judged."""
    book.row(entry=70000.0, age=40)
    book.start()
    book.rig.venue.positions_error = RuntimeError("read denied")
    snap = book.rig.real_snapshot(
        UID, "mainnet", book.rig.sessions[1], state=book.rig.state(), client=book.rig.venue)
    assert snap["position_unknown"] is True and snap["unrealized_pnl"] == 0.0
    assert book.rail() is True


def test_a_run_matching_the_closed_side_still_trips_its_stop(book):
    """A stale long baseline used to cancel the new long's loss: no working SL."""
    book.row(entry=62000.0, age=40)
    book.start()
    book.started = time.time() - 600
    book.rig.sessions[1]["started_at"] = datetime.fromtimestamp(book.started, timezone.utc)
    book.row(size=0.01, entry=60000.0, mark=59000.0)
    book.rig.venue.mid, book.rig.venue.pos = 59000.0, {2: 0.01}
    book.rig.mp.setattr(book.rig.mdb, "get_session_live_metrics",
                        lambda *_a, **_k: {"fills": 1, "own_lots": {2: (0.01, 600.0)}})
    assert book.rail() is False
    assert book.rig.sessions[1]["stop_reason"] == "sl_hit"
