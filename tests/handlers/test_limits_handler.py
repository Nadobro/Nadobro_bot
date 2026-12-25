"""``/limits``: what each command changes, and what the owner reads back."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import limits_handler as h  # noqa: E402
from src.nadobro.trading import loss_limits as ll  # noqa: E402


@pytest.mark.parametrize("command,expected", [
    ("daily 50", {"daily_loss_usd": 50.0, "daily_loss_pct": 0.0}),
    ("daily $1,500", {"daily_loss_usd": 1500.0, "daily_loss_pct": 0.0}),
    ("daily 5%", {"daily_loss_usd": 0.0, "daily_loss_pct": 5.0}),
    ("daily off", {"daily_loss_usd": 0.0, "daily_loss_pct": 0.0}),
    ("drop 10", {"max_drawdown_pct": 10.0}),
    ("DROP 10%", {"max_drawdown_pct": 10.0}),
    ("drop off", {"max_drawdown_pct": 0.0}),
    ("action close", {"action": "close"}),
    ("daily -5", None), ("daily 0", None), ("daily nan", None), ("daily 150%", None),
    ("drop 100", None), ("drop $500", {"max_drawdown_pct": None}), ("action sell", None),
    ("daily", None), ("weekly 5", None), ("daily 50 60", None),
])
def test_parse(command, expected):
    if expected == {"max_drawdown_pct": None}:      # dollars make no sense for a drop
        expected = None
    assert h.parse_change(command.split()) == expected


@pytest.fixture
def say(monkeypatch):
    rows: dict[str, str] = {}
    monkeypatch.setattr(ll, "_last_enabled", {})     # process-wide memory; keep it out of other tests
    monkeypatch.setattr(ll, "get_bot_state", lambda k: json.loads(rows[k]) if k in rows else None)
    monkeypatch.setattr(ll, "set_bot_state", lambda k, v: rows.__setitem__(k, json.dumps(v)))
    for name in ("NADO_DAILY_LOSS_LIMIT_USD", "NADO_DAILY_LOSS_LIMIT_PCT", "NADO_MAX_DRAWDOWN_PCT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(h, "get_user", lambda _u: SimpleNamespace(network_mode=SimpleNamespace(value="testnet")))
    monkeypatch.setattr(h, "get_user_language", lambda _u: "en")
    from src.nadobro.strategy import loss_limit_guard

    async def measure(uid, network):
        measured.append((uid, network))

    measured: list = []
    monkeypatch.setattr(loss_limit_guard, "check_account", measure)

    def run(command=""):
        replies = []

        async def reply_text(text, **_kw):
            replies.append(text)

        update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=SimpleNamespace(reply_text=reply_text))
        asyncio.run(h.cmd_limits(update, SimpleNamespace(args=command.split())))
        assert len(replies) == 1
        return replies[0]

    run.measured = measured
    return run


def test_setting_a_limit_and_reading_it_back(say):
    assert "Daily loss: off" in say() and "Total drop: off" in say()
    text = say("daily 50")
    assert say.measured == [(1, "testnet")], "measured at once, so nothing waits for the poll"
    assert "on testnet" in text and "Daily loss: $50.00" in text and "keep positions open" in text
    assert "close perp positions" in say("action close").split("\n\n")[0]
    assert ll.get_config(1, "mainnet").enabled is False, "the other network is untouched"


def test_a_bad_command_changes_nothing_and_explains(say):
    say("daily 50")
    assert say("daily lots").startswith("Set a limit:")
    assert ll.get_config(1, "testnet").daily_loss_usd == 50


def test_turning_limits_on_forgets_what_was_measured_before(say):
    say("drop 10")
    ll.observe(1, "testnet", equity=1000, flows=[])
    say("daily 50")
    assert ll.get_status(1, "testnet").record, "adding a second limit keeps the record"
    say("daily off")
    say("drop off")
    say("drop 10")
    assert ll.get_status(1, "testnet").record is None


def test_a_hit_limit_is_shown_and_reset_clears_it(say):
    say("drop 10")
    now = ll.time.time()
    for i, value in enumerate([1000, 800, 800, 800, 800]):
        ll.observe(1, "testnet", equity=value, flows=[], now=now - 100 + i * 20)
    assert "Total drop limit reached" in say() and "20.0%" in say()
    assert "Total drop limit reached" not in say("reset")
