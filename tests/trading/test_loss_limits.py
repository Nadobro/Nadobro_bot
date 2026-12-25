"""Account loss limits: they stop trading when they should and stay quiet when not.

``advance`` / ``block_reason`` are pure, so the arithmetic is driven with explicit
readings; the persisted path runs over an in-memory ``bot_state`` that round-trips
through JSON exactly like the real one.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.trading import loss_limits as ll  # noqa: E402

DAY = 86_400.0
NOON = 1_800_014_400.0 - (1_800_014_400.0 % DAY) + DAY / 2      # 12:00 UTC of some day
POLL = 20.0


@pytest.fixture
def store(monkeypatch):
    rows: dict[str, str] = {}

    def get(key):
        return json.loads(rows[key]) if key in rows else None

    monkeypatch.setattr(ll, "get_bot_state", get)
    monkeypatch.setattr(ll, "set_bot_state", lambda key, value: rows.__setitem__(key, json.dumps(value)))
    monkeypatch.setattr(ll, "_last_enabled", {})
    for name in ("NADO_DAILY_LOSS_LIMIT_USD", "NADO_DAILY_LOSS_LIMIT_PCT", "NADO_MAX_DRAWDOWN_PCT",
                 "NADO_LOSS_LIMIT_ACTION"):
        monkeypatch.delenv(name, raising=False)
    return rows


class Account:
    """Feeds readings to the pure functions the way the poller does."""

    def __init__(self, equity=1000.0, now=NOON, **config):
        self.config = ll.LossLimitConfig(**config)
        self.now, self.flows, self.record, self.hits = now, [], None, []
        self.read(equity)
        self.hold(equity, ll.SETTLE_SECONDS + POLL)      # past the just-started grace

    def read(self, equity, after=POLL):
        self.now += after
        self.record, hits = ll.advance(
            self.record, self.config, equity=equity, flows=list(self.flows), now=self.now,
        )
        self.hits += hits
        return self.blocked

    def hold(self, equity, seconds=60.0):
        for _ in range(int(seconds / POLL)):
            self.read(equity)
        return self.blocked

    def move_money(self, usd):
        self.flows.append({"idx": len(self.flows) + 1, "usd": usd, "type": "x"})

    @property
    def blocked(self):
        return ll.block_reason(self.record, self.config, self.now)


# -- daily loss ---------------------------------------------------------------
def test_daily_loss_blocks_at_the_limit_and_not_before():
    a = Account(daily_loss_usd=50)
    assert a.hold(950.01) is None and a.hits == []
    assert a.read(950.0) == ll.DAILY, "the first reading past the limit already blocks"
    assert a.hits == [], "but it is recorded only once confirmed"
    a.hold(950.0)
    assert a.hits == [ll.DAILY], "announced exactly once"


def test_daily_hit_stays_for_the_day_even_if_the_account_recovers():
    a = Account(daily_loss_usd=50)
    a.hold(940.0)
    assert a.hold(1000.0) == ll.DAILY


def test_a_one_reading_dip_blocks_but_does_not_latch():
    a = Account(daily_loss_usd=50)
    assert a.read(900.0) == ll.DAILY
    assert a.read(1000.0) is None
    assert a.hold(1000.0) is None and a.hits == []


def test_daily_block_ends_at_midnight_utc_and_counts_from_there():
    a = Account(daily_loss_usd=50)
    a.hold(940.0)
    midnight = a.now - a.now % DAY + DAY
    while a.now + POLL < midnight:
        a.now = min(a.now + 600, midnight - POLL - 1)
        a.read(940.0)
    assert a.blocked == ll.DAILY
    assert a.read(940.0, after=60) is None, "a new UTC day starts clean"
    assert ll.daily_pnl(a.record) == 0
    assert a.hold(891.0) is None
    assert a.hold(890.0) == ll.DAILY, "a second losing day is judged on its own"


def test_daily_percent_is_a_share_of_the_day_start_value_and_smaller_limit_wins():
    a = Account(daily_loss_pct=5)
    assert ll.daily_limit_usd(a.record, a.config) == pytest.approx(50)
    assert a.hold(951.0) is None
    assert a.hold(949.9) == ll.DAILY
    both = Account(daily_loss_usd=30, daily_loss_pct=5)
    assert both.hold(969.9) == ll.DAILY


def test_losses_while_the_bot_was_down_overnight_count_against_the_new_day():
    a = Account(daily_loss_usd=50)
    a.read(900.0, after=DAY)
    assert ll.daily_pnl(a.record) == -100
    assert a.blocked == ll.DAILY


# -- total drop ---------------------------------------------------------------
def test_total_drop_is_measured_from_the_highest_value_and_survives_midnight():
    a = Account(max_drawdown_pct=10)
    a.hold(1200.0, 200)                              # new high
    assert a.hold(1081.0) is None, "9.9% below the high"
    assert a.hold(1080.0) == ll.DRAWDOWN
    assert a.hits == [ll.DRAWDOWN]
    for _ in range(3):                               # days pass, the value recovers
        a.read(1190.0, after=DAY)
    assert a.blocked == ll.DRAWDOWN, "only the owner's reset ends it"


def test_a_slow_bleed_over_days_trips_the_drop_but_never_the_daily_limit():
    a = Account(daily_loss_usd=50, max_drawdown_pct=10)
    value = 1000.0
    for _ in range(4):
        value -= 24
        a.read(value, after=DAY / 2)
        a.hold(value)
    assert a.blocked is None
    value -= 24
    a.read(value, after=DAY / 2)
    a.hold(value)
    assert a.hits == [ll.DRAWDOWN]


# -- deposits and withdrawals ---------------------------------------------------
def test_a_withdrawal_is_not_a_loss_and_a_deposit_is_not_a_gain():
    a = Account(daily_loss_usd=50, max_drawdown_pct=10)
    a.move_money(-400)
    assert a.hold(600.0) is None
    a.move_money(5000)
    a.hold(5600.0)
    assert ll.daily_pnl(a.record) == 0 and ll.drawdown_pct(a.record) == 0
    assert a.hits == []


def test_a_withdrawal_listed_late_pauses_new_orders_but_never_latches():
    a = Account(daily_loss_usd=50, max_drawdown_pct=10)
    assert a.read(600.0) is not None                 # value moved, archive lags
    a.move_money(-400)
    assert a.read(600.0) is None and a.hits == []


def test_a_deposit_listed_late_does_not_raise_the_peak():
    a = Account(max_drawdown_pct=10)
    a.read(5000.0)
    a.move_money(4000)
    a.hold(5000.0)
    assert a.record["peak"] == 5000 and ll.drawdown_pct(a.record) == 0 and a.blocked is None


def test_a_deposit_cannot_hide_a_loss():
    a = Account(daily_loss_usd=50)
    a.move_money(500)
    assert a.hold(1440.0) == ll.DAILY


def test_a_withdrawal_changes_neither_percentage():
    a = Account(daily_loss_pct=5, max_drawdown_pct=20)
    a.hold(970.0)
    a.move_money(-800)
    assert a.hold(170.0) is None, "down 3%, then took out $800: still down 3%"
    assert ll.drawdown_pct(a.record) == pytest.approx(3)
    assert ll.daily_limit_usd(a.record, a.config) == 50, "5% of the day's opening $1,000"
    a.move_money(9000)
    a.hold(9170.0)
    assert ll.daily_limit_usd(a.record, a.config) == 50 and ll.drawdown_pct(a.record) == pytest.approx(3)


def test_taking_everything_out_and_coming_back_is_not_a_drop():
    a = Account(max_drawdown_pct=20)
    a.read(0.0)                                      # value gone, archive lags
    a.move_money(-1000)
    assert a.read(0.0) is None
    a.move_money(500)
    assert a.hold(500.0) is None and a.hits == []
    assert a.hold(390.0) == ll.DRAWDOWN


@pytest.mark.parametrize("moved", [500, -500])
def test_money_moved_just_before_tracking_starts_is_part_of_the_start(moved):
    config = ll.LossLimitConfig(daily_loss_usd=50, max_drawdown_pct=10)
    record, _ = ll.advance(None, config, equity=1000 + moved, flows=[], now=NOON)
    flows = [{"idx": 3, "usd": float(moved)}]
    for step in range(1, 12):
        record, hits = ll.advance(record, config, equity=1000 + moved, flows=flows, now=NOON + 20 * step)
        assert hits == [] and ll.daily_pnl(record) == 0 and ll.drawdown_pct(record) == 0


@pytest.mark.parametrize("moved", [500, -500])
def test_money_moved_around_midnight_and_listed_after_it(moved):
    midnight = NOON + DAY / 2
    a = Account(now=midnight - 400, daily_loss_usd=50)
    a.now = midnight - 15
    a.read(1000.0 + moved, after=5)                  # moved just before midnight
    a.read(1000.0 + moved, after=20)                 # new day, still unlisted
    a.move_money(moved)
    a.hold(1000.0 + moved)
    assert ll.daily_pnl(a.record) == 0 and a.hits == [] and a.blocked is None
    assert a.hold(1000.0 + moved - 50) == ll.DAILY, "and a real loss still counts in full"


def test_midnight_does_not_reopen_an_account_that_is_still_being_closed():
    midnight = NOON + DAY / 2
    a = Account(now=midnight - 500, daily_loss_usd=50, action="close")
    a.hold(900.0)
    assert a.record["close_due"] == [ll.DAILY]
    a.now = midnight
    assert a.read(900.0) == ll.DAILY, "the hit has expired, the unfinished close has not"
    a.record["close_due"] = []                       # what mark_closed does
    assert a.read(900.0) is None


def test_old_deposits_are_not_counted_when_tracking_starts():
    config = ll.LossLimitConfig(daily_loss_usd=50)
    record, _ = ll.advance(None, config, equity=1000, flows=[{"idx": 7, "usd": 1000.0}], now=NOON)
    record, _ = ll.advance(record, config, equity=1000, flows=[{"idx": 7, "usd": 1000.0}], now=NOON + 20)
    assert ll.daily_pnl(record) == 0


# -- unknown is not fine ----------------------------------------------------------
def test_figures_that_stop_arriving_block_new_orders_until_they_return():
    a = Account(daily_loss_usd=50)
    a.now += ll.STALE_SECONDS + 1
    assert a.blocked == ll.UNREADABLE
    assert a.read(1000.0) is None and a.hits == []


# -- settings, persistence -----------------------------------------------------------
def test_off_by_default(store):
    assert ll.opening_block(1, "mainnet") is None
    assert ll.observe(1, "mainnet", equity=5, flows=[]) == (None, [])
    floor, drawdown, state = ll.risk_state(1, "mainnet")
    assert floor is None and drawdown is None and not state.is_blocked


def _run(uid, network, equities, now):
    for value in equities:
        now += POLL
        ll.observe(uid, network, equity=value, flows=[], now=now)
    return now


def test_a_restart_keeps_the_hit_the_day_start_and_the_peak(store, monkeypatch):
    ll.set_config(1, "mainnet", daily_loss_usd=50, max_drawdown_pct=50)
    now = _run(1, "mainnet", [1000, 940, 940, 940, 940], NOON)
    monkeypatch.setattr(ll, "_last_enabled", {})      # what a new process knows
    status = ll.get_status(1, "mainnet", now=now)
    assert status.reason == ll.DAILY and status.daily_pnl_usd == -60
    assert status.record["peak"] == 1000


def test_accounts_and_networks_do_not_share_a_limit(store):
    ll.set_config(1, "mainnet", daily_loss_usd=50)
    ll.set_config(1, "testnet", daily_loss_usd=50)
    now = _run(1, "mainnet", [1000, 900, 900, 900], NOON)
    _run(1, "testnet", [1000, 1000, 1000, 1000], NOON)
    assert ll.get_status(1, "mainnet", now=now).reason == ll.DAILY
    assert ll.get_status(1, "testnet", now=now).reason is None
    assert ll.get_status(2, "mainnet", now=now).reason is None


def test_reset_ends_a_total_drop_and_starts_a_new_peak(store):
    ll.set_config(1, "mainnet", max_drawdown_pct=10)
    now = _run(1, "mainnet", [1000, 800, 800, 800, 800], NOON)
    assert ll.get_status(1, "mainnet", now=now).reason == ll.DRAWDOWN
    ll.reset(1, "mainnet")
    now = _run(1, "mainnet", [800], now)
    assert ll.get_status(1, "mainnet", now=now).reason is None


def test_deployment_defaults_apply_until_the_user_sets_their_own_even_to_off(store, monkeypatch):
    monkeypatch.setenv("NADO_DAILY_LOSS_LIMIT_USD", "500")
    assert ll.get_config(1, "mainnet").daily_loss_usd == 500
    ll.set_config(1, "mainnet", daily_loss_usd=0)
    assert not ll.get_config(1, "mainnet").enabled


@pytest.mark.parametrize("bad", ["-5", "nan", "inf", "x", None, ""])
def test_unusable_amounts_mean_off_never_a_strange_limit(bad):
    assert ll._amount(bad) == 0.0


def test_database_down_blocks_only_accounts_known_to_have_limits(store, monkeypatch):
    ll.set_config(1, "mainnet", daily_loss_usd=50)
    ll.get_config(1, "mainnet")

    def down(_key):
        raise RuntimeError("db down")

    monkeypatch.setattr(ll, "get_bot_state", down)
    assert ll.blocked_reason(1, "mainnet") == ll.UNREADABLE
    assert ll.blocked_reason(2, "mainnet") is None
    assert ll.risk_state(1, "mainnet")[2].is_blocked is True


def test_engine_figures_match_the_account(store, monkeypatch):
    ll.set_config(1, "mainnet", daily_loss_usd=50, max_drawdown_pct=10)
    now = _run(1, "mainnet", [1000, 970], NOON)
    monkeypatch.setattr(ll.time, "time", lambda: now)
    floor, drawdown, state = ll.risk_state(1, "mainnet")
    assert (floor, drawdown) == (Decimal(-50), Decimal("0.1"))
    assert state.daily_pnl_quote == -30 and state.drawdown_pct == Decimal("0.03") and not state.is_blocked


def test_hit_remembers_whether_a_close_out_is_owed(store):
    ll.set_config(1, "mainnet", daily_loss_usd=50, action="close")
    _run(1, "mainnet", [1000, 900, 900, 900, 900], NOON)
    record = json.loads(store["loss_limits:1:mainnet"])
    assert record["close_due"] == [ll.DAILY]
    ll.mark_closed(1, "mainnet")
    record = json.loads(store["loss_limits:1:mainnet"])
    assert record["close_due"] == [] and ll.DAILY in record["hits"]
