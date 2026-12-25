"""Boot stand-down: redeploys never auto-resume copy trading.

``boot_stand_down_mirrors`` pauses every active, unpaused mirror at boot and
notifies each owner with Resume/Stop controls (main.py gates the call on
NADO_COPY_AUTO_RESUME, default false). Paused mirrors copy
nothing, only their SL and TP go on (test_copy_paused_exits.py). Until the pause is
confirmed the poller copies nothing either (bootshutdownwindow-03).
"""

import asyncio

import pytest

import src.nadobro.trading.copy_service as copy_service


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    async def _now(_s):
        return None

    monkeypatch.setattr(copy_service.asyncio, "sleep", _now)


def _mirror(mid, user_id, *, network="mainnet", wallet="0xleader00001", label="Leader"):
    return {
        "id": mid,
        "user_id": user_id,
        "trader_id": 1,
        "network": network,
        "wallet_address": wallet,
        "label": label,
    }


def test_stand_down_pauses_all_and_notifies_each_owner(monkeypatch):
    mirrors = [
        _mirror(11, 1001, label="Alpha"),
        _mirror(12, 1001, network="testnet", label="Beta"),
        _mirror(21, 2002, label="Gamma"),
    ]
    paused, notified = [], []

    monkeypatch.setattr(copy_service, "get_all_active_mirrors_v2", lambda *a, **k: mirrors)
    monkeypatch.setattr(copy_service, "pause_copy_mirrors", lambda ids: paused.extend(ids) or ids)
    monkeypatch.setattr(
        copy_service, "get_open_copy_positions",
        lambda mid: [{"id": 1}] if mid == 11 else [],
    )

    async def _capture_notify(user_id, text, reply_markup=None):
        notified.append((user_id, text, reply_markup))

    monkeypatch.setattr(copy_service, "_notify_user", _capture_notify)

    count = asyncio.run(copy_service.boot_stand_down_mirrors())

    assert count == 3
    assert sorted(paused) == [11, 12, 21]
    # One message per owner, not per mirror.
    assert sorted(u for u, _, _ in notified) == [1001, 2002]

    msg_1001 = next(t for u, t, _ in notified if u == 1001)
    assert "paused" in msg_1001.lower()
    assert "Alpha" in msg_1001 and "Beta" in msg_1001
    # Open exposure is called out explicitly (mirror 11 had an open row and no SL or TP).
    assert msg_1001.count("Nothing closes them") == 1

    # The prompt carries the dashboard's Resume/Stop controls.
    markup_1001 = next(m for u, _, m in notified if u == 1001)
    callbacks = [b.callback_data for row in markup_1001.inline_keyboard for b in row]
    assert "copy:resume:11" in callbacks and "copy:stop:11" in callbacks
    assert "copy:resume:12" in callbacks and "copy:stop:12" in callbacks


def test_stand_down_with_no_active_mirrors_is_quiet(monkeypatch):
    monkeypatch.setattr(copy_service, "get_all_active_mirrors_v2", lambda *a, **k: [])
    called = []
    monkeypatch.setattr(copy_service, "pause_copy_mirrors", lambda ids: called.append(ids) or ids)

    assert asyncio.run(copy_service.boot_stand_down_mirrors()) == 0
    assert called == []


class _Db:
    """copy_mirrors, on a database that can be down."""

    def __init__(self, monkeypatch, *mirrors):
        self.rows = {m["id"]: {**m, "active": True, "paused": False, "stop_requested": False} for m in mirrors}
        self.down = False           # nothing gets through
        self.reply_lost = False     # the pause lands, its answer does not arrive
        self.notified: list[tuple[int, str]] = []
        self.synced: list[int] = []

        def p(name, value):
            monkeypatch.setattr(copy_service, name, value)

        p("get_all_active_mirrors_v2", self.active)
        p("pause_copy_mirrors", self.pause)
        p("get_open_copy_positions", lambda _mid: [])
        p("_notify_user", self.notify)
        p("_sync_mirror_positions", self.sync)
        p("_load_leader_position_map", lambda *_a: {})
        p("_leader_read_is_trustworthy", lambda *_a: True)
        p("get_bot_state", lambda _k: None)
        p("is_trading_paused", lambda: False)

    def active(self, *_a):
        return [dict(r) for r in self.rows.values() if r["active"] and (not r["paused"] or r["stop_requested"])]

    def pause(self, ids):
        if self.down:
            raise RuntimeError("db down")
        done = [i for i in ids if self.rows[i]["active"] and not self.rows[i]["stop_requested"]]
        for i in done:
            self.rows[i]["paused"] = True
        if self.reply_lost:
            raise RuntimeError("connection closed")
        return done

    async def notify(self, user_id, text, reply_markup=None):
        self.notified.append((user_id, text))

    async def sync(self, mirror, *_a, **_k):
        self.synced.append(mirror["id"])


def test_nothing_is_copied_until_the_pause_is_confirmed(monkeypatch):
    db = _Db(monkeypatch, _mirror(31, 3003), _mirror(32, 3003, label="Stopping"))
    db.rows[32]["stop_requested"] = True
    db.down = True
    assert asyncio.run(copy_service.boot_stand_down_mirrors()) == 0
    asyncio.run(copy_service._poll_all_mirrors())
    assert db.synced == [32], "only the stop the user asked for goes on"
    assert db.notified == [], "nobody is told 'paused' before it is"

    db.down = False
    asyncio.run(copy_service._poll_all_mirrors())
    assert db.rows[31]["paused"] is True and db.synced == [32, 32]
    assert len(db.notified) == 1

    db.rows[31]["paused"] = False       # the user taps Resume
    asyncio.run(copy_service._poll_all_mirrors())
    assert 31 in db.synced and db.rows[31]["paused"] is False


def test_a_pause_that_landed_without_its_reply_is_still_announced(monkeypatch):
    db = _Db(monkeypatch, _mirror(31, 3003))
    db.reply_lost = True
    assert asyncio.run(copy_service.boot_stand_down_mirrors()) == 0
    db.reply_lost = False
    asyncio.run(copy_service._poll_all_mirrors())
    assert db.synced == [] and [u for u, _ in db.notified] == [3003]


def test_a_mirror_stopped_meanwhile_is_not_announced_as_paused(monkeypatch):
    db = _Db(monkeypatch, _mirror(31, 3003), _mirror(32, 4004))
    pause = db.pause

    def stopped_first(ids):
        db.rows[32].update(active=False)
        return pause(ids)

    monkeypatch.setattr(copy_service, "pause_copy_mirrors", stopped_first)
    assert asyncio.run(copy_service.boot_stand_down_mirrors()) == 1
    assert [u for u, _ in db.notified] == [3003]


def test_a_user_who_cannot_be_reached_does_not_hold_up_the_rest(monkeypatch):
    db = _Db(monkeypatch, _mirror(31, 3003), _mirror(32, 4004))
    notify = db.notify

    async def blocked(user_id, text, reply_markup=None):
        if user_id == 3003:
            raise RuntimeError("bot was blocked")
        await notify(user_id, text)

    monkeypatch.setattr(copy_service, "_notify_user", blocked)
    assert asyncio.run(copy_service.boot_stand_down_mirrors()) == 2
    assert [u for u, _ in db.notified] == [4004]
