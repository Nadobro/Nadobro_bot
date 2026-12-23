"""The alert scan: both networks, percent funding, stops first, nothing lost on a failed send.

copydesk-15-funding-alert-units, copydesk-16-alerts-dead-on-other-network,
infra-12 / copydesk-23-alert-lost-on-send-failure, infra-04 (price source).
Lives here because it needs the real telegram.error, which tests/services stubs out.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg2")

from telegram.error import Forbidden, NetworkError, RetryAfter, TimedOut  # noqa: E402

from src.nadobro.models import database as dbm  # noqa: E402
from src.nadobro.notify import alert_service as al  # noqa: E402
from src.nadobro.runtime import scheduler as sch  # noqa: E402

UID = 5


def _alert(i=1, cond="above", target=100_000.0):
    return {"id": i, "user_id": UID, "product_name": "BTC-PERP", "condition": cond, "target_value": target}


class _Client:
    def __init__(self, network, price, rate=None):
        self.network, self.price, self.rate = network, price, rate

    def get_all_market_prices(self):
        if isinstance(self.price, Exception):
            raise self.price
        return {"BTC": {"mid": self.price}} if self.price else {}

    def get_funding_rate(self, _pid):
        return self.rate


@pytest.fixture
def w(monkeypatch):
    p = monkeypatch.setattr
    w = SimpleNamespace(alerts={"mainnet": [], "testnet": []}, marked=[], sent=[], fail=[], now=1_000.0, stops=[],
                        clients={"mainnet": _Client("mainnet", 110_000.0), "testnet": _Client("testnet", 90_000.0)})

    async def _send(chat_id, text):
        if w.fail:
            raise w.fail.pop(0)
        w.sent.append(text)

    def _mark(i, network="mainnet"):
        w.marked.append((network, i))
        w.alerts[network] = [a for a in w.alerts[network] if a["id"] != i]

    active = lambda network=None: list(w.alerts[network])  # noqa: E731
    p(dbm, "get_all_active_alerts", active)
    p(al, "get_all_active_alerts", active)
    p(al, "update_alert_triggered", _mark)
    p(al, "_outbox", {}, raising=False)
    p(al, "_now", lambda: w.now, raising=False)
    p(sch, "_bot_app", SimpleNamespace(bot=SimpleNamespace(send_message=_send)))
    p(sch, "_check_client", w.clients["testnet"])
    p(sch, "get_or_create_readonly_client", lambda _a, network, **k: w.clients[network], raising=False)
    p(sch, "_last_market_snapshot", {"ts": 0.0, "prices": {}})
    p("src.nadobro.i18n.get_user_language", lambda _u: "en")
    p("src.nadobro.config.get_product_id", lambda *a, **k: 2)
    p(sch, "process_stop_losses", lambda source: w.stops.append(source) or [])
    w.job = lambda: asyncio.run(sch.handle_alert_job({}))
    return w


def test_alerts_on_both_networks_are_judged_on_their_own_price(w):
    w.alerts["mainnet"] = [_alert(1)]
    w.alerts["testnet"] = [_alert(1), _alert(2, "below", 95_000.0)]
    w.job()
    assert w.marked == [("mainnet", 1), ("testnet", 2)] and len(w.sent) == 2


@pytest.mark.parametrize("rate,cond,target,fires", [
    (0.0005, "funding_above", 0.01, True), (0.0005, "funding_below", 0.01, False),
    (None, "funding_below", 0.01, False)])
def test_funding_is_compared_and_shown_in_percent(w, rate, cond, target, fires):
    w.clients["mainnet"].rate = {"funding_rate": rate}
    w.alerts["mainnet"] = [_alert(1, cond, target)]
    w.job()
    assert bool(w.sent) is fires
    if fires:
        assert "0.0500%" in w.sent[0]


def test_an_alert_is_only_used_up_once_it_was_delivered(w):
    w.alerts["mainnet"] = [_alert(1)]
    w.fail = [NetworkError("down")]
    w.job()
    assert w.sent == [] and w.marked == []
    w.clients["mainnet"].price = 50.0        # the price has moved back: it still crossed
    w.now += 60
    w.job()
    assert len(w.sent) == 1 and w.marked == [("mainnet", 1)]


def test_flood_control_is_waited_out_without_blocking_the_scan(w):
    w.alerts["mainnet"] = [_alert(1)]
    w.fail = [RetryAfter(40)]
    w.job()
    w.now += 20
    w.job()
    assert w.sent == [] and len(w.stops) == 2
    w.now += 30
    w.job()
    assert len(w.sent) == 1


def test_a_user_who_blocked_the_bot_is_not_retried_for_ever(w):
    w.alerts["mainnet"] = [_alert(1)]
    w.fail = [Forbidden("blocked")]
    w.job()
    assert w.marked == [("mainnet", 1)] and al._outbox == {}


def test_a_timeout_is_repeated_a_few_times_at_most(w):
    w.alerts["mainnet"] = [_alert(1)]
    w.fail = [TimedOut() for _ in range(20)]
    for _ in range(20):
        w.job()
        w.now += 600
    assert len(w.fail) >= 16 and w.marked == [("mainnet", 1)]


def test_a_delivered_alert_whose_mark_failed_is_not_sent_again(w, monkeypatch):
    w.alerts["mainnet"] = [_alert(1)]
    good, broken = al.update_alert_triggered, [1]

    def _mark(i, network="mainnet"):
        if broken:
            broken.pop()
            raise RuntimeError("db down")
        good(i, network)

    monkeypatch.setattr(al, "update_alert_triggered", _mark)
    w.job()
    w.now += 60
    w.job()
    assert len(w.sent) == 1 and w.marked == [("mainnet", 1)]


def test_a_lost_stop_loss_notice_is_sent_later(w, monkeypatch):
    notes = [[{"user_id": UID, "text": "stopped {x}"}], []]
    monkeypatch.setattr(sch, "process_stop_losses", lambda _s: notes.pop(0))
    w.fail = [NetworkError("down")]
    w.job()
    w.now += 60
    w.job()
    assert w.sent == ["stopped {x}"]


def test_stops_run_when_the_alert_price_feed_is_dead(w):
    w.clients["testnet"].price = RuntimeError("down")
    w.alerts["mainnet"], w.alerts["testnet"] = [_alert(1)], [_alert(1)]
    w.job()
    assert len(w.stops) == 1 and w.marked == [("mainnet", 1)]


def test_a_stop_is_not_judged_on_an_old_snapshot(w, monkeypatch):
    ages = {"mainnet": 3.0, "testnet": 400.0}
    monkeypatch.setattr(sch, "all_market_prices_age", ages.get, raising=False)
    w.job()
    source = w.stops[0]
    assert source("mainnet")["BTC"]["mid"] == 110_000.0 and source("testnet") == {}
