"""The poller: reads the account, announces a hit once, closes only when asked to,
and keeps trying until everything really is closed."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.strategy import bot_runtime  # noqa: E402
from src.nadobro.strategy import loss_limit_guard as guard  # noqa: E402
from src.nadobro.trading import loss_limits as ll  # noqa: E402

NOW = 1_800_014_400.0 - (1_800_014_400.0 % 86_400) + 43_200
ACCOUNT = (1, "mainnet")


@pytest.fixture
def world(monkeypatch):
    rows: dict[str, str] = {}
    w = SimpleNamespace(rows=rows, equity=1000.0, flows=[], now=NOW, said=[], nudges=0, closes=[], errors=[])
    monkeypatch.setattr(ll, "get_bot_state", lambda k: json.loads(rows[k]) if k in rows else None)
    monkeypatch.setattr(ll, "set_bot_state", lambda k, v: rows.__setitem__(k, json.dumps(v)))
    monkeypatch.setattr(ll.time, "time", lambda: w.now)
    monkeypatch.setattr(ll, "_last_enabled", {})     # process-wide memory; keep it out of other tests
    monkeypatch.setattr(guard, "query_all", lambda *_a: [
        {"key": k, "value": v} for k, v in rows.items() if k.startswith(ll.CONFIG_PREFIX)
    ])
    for name in ("NADO_DAILY_LOSS_LIMIT_USD", "NADO_DAILY_LOSS_LIMIT_PCT", "NADO_MAX_DRAWDOWN_PCT"):
        monkeypatch.delenv(name, raising=False)

    async def read(*_a):
        if w.equity is None:
            raise RuntimeError("venue down")
        return w.equity, list(w.flows)

    async def notify(_uid, text, **fmt):
        w.said.append(text.format(**fmt))

    def close(uid, network):
        w.closes.append((uid, network))
        return list(w.errors)

    def nudge(*_a):
        w.nudges += 1

    monkeypatch.setattr(guard, "read_account", read)
    monkeypatch.setattr(guard, "_close_everything", close)
    monkeypatch.setattr(bot_runtime, "_notify", notify)
    monkeypatch.setattr(bot_runtime, "nudge_strategy_cycle", nudge)
    for memory in (guard._closing, guard._reason_before, guard._last_close_notice):
        memory.clear()
    return w


def _poll(w, times=1):
    async def body():
        for _ in range(times):
            w.now += 20
            await guard.tick_loss_limits()
            if guard._closing:
                await asyncio.gather(*guard._closing.values())
        guard._closing.clear()

    asyncio.run(body())


def test_nobody_is_polled_without_limits(world, monkeypatch):
    monkeypatch.setattr(guard, "check_account", lambda *_a: pytest.fail("polled an account with no limits"))
    ll.set_config(*ACCOUNT, daily_loss_usd=0)
    _poll(world, 2)
    assert world.said == []


def test_pause_announces_once_wakes_the_strategy_and_closes_nothing(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50)
    _poll(world)
    world.equity = 940.0
    _poll(world, 10)
    assert len(world.said) == 1 and "-$60.00" in world.said[0] and "$50.00" in world.said[0]
    assert world.nudges == 1 and world.closes == []


def test_close_runs_once_when_it_works(world):
    ll.set_config(*ACCOUNT, max_drawdown_pct=10, action="close")
    _poll(world)
    world.equity = 890.0
    _poll(world, 10)
    assert world.closes == [ACCOUNT]
    assert len(world.said) == 2 and "closed" in world.said[1]


def test_close_is_retried_until_done_without_repeating_the_warning(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50, action="close")
    _poll(world)
    world.equity, world.errors = 900.0, ["positions: venue busy"]
    _poll(world, 8)
    assert len(world.closes) >= 4
    assert sum("not everything" in text for text in world.said) == 1
    world.errors = []
    _poll(world, 5)
    done = len(world.closes)
    _poll(world, 5)
    assert len(world.closes) == done, "and then it stops"


def test_close_is_retried_even_while_the_account_cannot_be_read(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50, action="close")
    _poll(world)
    world.equity, world.errors = 900.0, ["x"]
    _poll(world, 5)
    before, world.equity = len(world.closes), None
    _poll(world, 2)
    assert len(world.closes) == before + 2


def test_switching_to_pause_calls_off_a_pending_close(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50, action="close")
    _poll(world)
    world.equity, world.errors = 900.0, ["x"]
    _poll(world, 5)
    ll.set_config(*ACCOUNT, action="pause")
    before = len(world.closes)
    _poll(world, 3)
    assert len(world.closes) == before


def test_unreadable_account_is_never_a_hit_but_blocks_new_orders(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50, action="close")
    _poll(world)
    world.equity = None
    _poll(world, 12)
    assert world.said == [] and world.closes == []
    assert ll.blocked_reason(*ACCOUNT) == ll.UNREADABLE


def test_the_owner_hears_when_the_daily_block_ends(world):
    ll.set_config(*ACCOUNT, daily_loss_usd=50)
    _poll(world)
    world.equity = 940.0
    _poll(world, 5)
    world.now = NOW + 43_200 + 5
    _poll(world)
    assert "no longer blocks" in world.said[-1]
    assert ll.blocked_reason(*ACCOUNT) is None


def test_deployment_default_covers_active_users_without_their_own_setting(world, monkeypatch):
    from src.nadobro.venue import nado_sync

    monkeypatch.setenv("NADO_DAILY_LOSS_LIMIT_USD", "100")
    monkeypatch.setattr(nado_sync, "active_users", lambda _n: [
        {"telegram_id": 1, "network": "mainnet"}, {"telegram_id": 2, "network": "mainnet"},
    ])
    ll.set_config(*ACCOUNT, daily_loss_usd=0)
    assert guard.accounts_with_limits() == [(2, "mainnet")]


@pytest.fixture
def closing(monkeypatch):
    """Everything ``_close_everything`` touches, answering "done" unless told otherwise."""
    from src.nadobro.models import database
    from src.nadobro.strategy import pending_cleanup, strategy_lifecycle
    from src.nadobro.trading import copy_service, desk_store, trade_service

    ok = {"engine_ok": True, "engine_error": None, "cleanup_ok": True, "cleanup_error": None, "triggers_ok": True}
    w = SimpleNamespace(order=[], state={"running": True, "strategy": "grid"}, stop=ok, copy=(True, ""),
                        flat={"success": True, "products": []}, pending=[], retried=[], sold={"success": True})

    def step(name, answer):
        return lambda *_a, **_k: w.order.append(name) or getattr(w, answer)

    def stop(_uid, _net, state, **_k):
        w.order.append("strategy")
        state["running"] = False
        return w.stop

    monkeypatch.setattr(bot_runtime, "_load_state", lambda *_a: w.state)
    monkeypatch.setattr(bot_runtime, "_stop_running_strategy", stop)
    monkeypatch.setattr(bot_runtime, "retry_pending_cleanups", step("retry", "retried"))
    monkeypatch.setattr(pending_cleanup, "list_entries", lambda *_a: w.pending)
    monkeypatch.setattr(strategy_lifecycle, "cleanup_strategy_positions", step("sell spot", "sold"))
    monkeypatch.setattr(database, "get_user_active_mirrors_v2", lambda *_a: [{"id": 7}])
    monkeypatch.setattr(copy_service, "stop_copy", step("copy", "copy"))
    monkeypatch.setattr(desk_store, "list_active_plans", lambda *_a: [{"plan_id": "p1"}])
    monkeypatch.setattr(desk_store, "cancel_plan", lambda *_a: w.order.append("desk") or True)
    monkeypatch.setattr(trade_service, "close_all_positions", step("positions", "flat"))
    return w


def test_close_everything_stops_automation_first_and_a_failing_part_does_not_stop_the_next(closing):
    closing.stop = {**closing.stop, "engine_ok": False, "engine_error": "timeout"}
    assert guard._close_everything(1, "testnet") == ["strategy: timeout"]
    assert closing.order == ["copy", "strategy", "desk", "positions"]


def test_a_stop_whose_venue_half_failed_is_finished_by_the_next_pass(closing):
    closing.stop = {**closing.stop, "triggers_ok": False}
    assert guard._close_everything(1, "mainnet"), "an entry trigger may still be armed"
    closing.retried = [{"ok": False, "error": "trigger list unavailable"}]
    assert guard._close_everything(1, "mainnet") == ["strategy: trigger list unavailable"], (
        "'not running' alone must not read as done")
    closing.retried = [{"ok": True, "error": None}]
    assert guard._close_everything(1, "mainnet") == []


def test_an_unsold_spot_leg_is_sold_before_its_record_is_cleared(closing):
    closing.state = {"running": False, "strategy": "vol"}
    closing.pending = [("k", {"strategy": "vol", "flatten_unconfirmed": True})]
    closing.sold = {"success": False, "error": "thin book"}
    assert guard._close_everything(1, "mainnet") == ["strategy: thin book"]
    assert "retry" not in closing.order, "the record that asks for the sale must survive"
    closing.sold = {"success": True}
    assert guard._close_everything(1, "mainnet") == []


def test_nothing_is_sold_while_another_stop_is_still_selling_it(closing, monkeypatch):
    closing.state = {"running": False, "strategy": "vol"}
    closing.pending = [("k", {"strategy": "vol", "status": "in_progress"})]
    monkeypatch.setattr(bot_runtime, "is_stop_in_progress", lambda *_a: True)
    assert guard._close_everything(1, "mainnet") == ["strategy: still being stopped"]
    assert "sell spot" not in closing.order
    monkeypatch.setattr(bot_runtime, "is_stop_in_progress", lambda *_a: False)
    assert guard._close_everything(1, "mainnet") == []
    assert "sell spot" in closing.order, "a stop that died half way left the sale to do"


def test_a_leftover_of_an_unlinked_wallet_is_not_sold_from_this_one(closing, monkeypatch):
    closing.state = {"running": False, "strategy": "vol"}
    closing.pending = [("k", {"strategy": "vol", "flatten_unconfirmed": True, "wallet_address": "0xold"})]
    monkeypatch.setattr(bot_runtime, "_is_other_wallet", lambda _uid, wallet: wallet == "0xold")
    assert guard._close_everything(1, "mainnet") == []
    assert "sell spot" not in closing.order


def test_a_copy_that_cannot_close_counts_only_while_something_is_open(closing):
    closing.copy = (False, "nothing to reduce")
    closing.flat = {"success": True, "products": ["BTC-PERP"]}
    assert guard._close_everything(1, "mainnet") == ["copy trading: nothing to reduce"]
    closing.flat = {"success": True, "products": []}
    assert guard._close_everything(1, "mainnet") == [], "confirmed flat: the copy row is only bookkeeping"


def test_reading_uses_the_value_and_own_isolated_accounts(monkeypatch):
    from src.nadobro.users import user_service
    from src.nadobro.venue import nado_archive

    async def summary(ts=None):
        return {"portfolio_value": "1234.5"}

    client = SimpleNamespace(
        calculate_account_summary=summary, subaccount_hex="0xparent",
        _isolated_subaccounts=lambda: [("0xchild", 2)],
    )
    monkeypatch.setattr(user_service, "get_user_nado_client", lambda *_a: None)
    monkeypatch.setattr(user_service, "get_user_readonly_client", lambda *_a: client)
    asked = {}

    def flows(network, sub, own_subaccounts=None):
        asked.update(network=network, sub=sub, own=own_subaccounts)
        return []

    monkeypatch.setattr(nado_archive, "query_collateral_flows", flows)
    assert asyncio.run(guard.read_account(1, "mainnet")) == (1234.5, [])
    assert asked == {"network": "mainnet", "sub": "0xparent", "own": {"0xchild"}}
