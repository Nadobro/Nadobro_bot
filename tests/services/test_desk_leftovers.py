"""What the Desk runner does with an order a plan left behind, at boot and later.

copydesk-12: a redeploy parked the plan and left its limit entry on the book.
copydesk-13: a cancel the venue did not confirm was reported as done.
walletrelinkstalestate: a session kept the wallet it was started with.
sameproductcontention-7: closing a position by hand left the plan's stop armed.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.engine.controllers.desk import DeskController
from src.nadobro.engine.desk_plan import ExecutionPlan, ExitPlan
from src.nadobro.engine.inventory import InventoryRepository
from src.nadobro.engine.orchestrator import ExecutorOrchestrator
from src.nadobro.engine.types import OrderType, TradeType
from src.nadobro.strategy import engine_runtime
from src.nadobro.trading import desk_runtime, desk_store
from src.nadobro.users import user_service
from tests.engine._mock_nado import MockNadoAdapter

D = Decimal
UID, NET, KEY = 7, "mainnet", (7, "mainnet", "desk")
META = {"ETH-PERP": SimpleNamespace(product_id=4, tick_size=D("0.1"), lot_size=D("0.001"))}


class Desk:
    """The runner over an in-memory plan table, a mock venue and a real controller."""

    def __init__(self, monkeypatch):
        self.rows: dict = {}
        self.sent: list = []
        self.stopped = 0
        self.user = SimpleNamespace(main_address="0xAAA", linked_signer_address="0xs1")
        self.adapter = MockNadoAdapter(mid=D(100))
        self.client = SimpleNamespace(get_open_orders=lambda _pid, _refresh=False: self.book)
        self.book: list | None = []
        self.runtime = SimpleNamespace(_controllers={}, start=self.start, tick=self.tick, stop=self.stop)
        active = ("awaiting_trigger", "running")

        def finish(pid, _net, status, error=None):
            row = self.rows[pid]
            if row["status"] not in active:
                return False
            row.update(status=status, error=error)
            return True

        def claim(pid, _net):
            self.rows[pid]["status"] = "running"
            return True

        def live(*_a):
            return [dict(r) for r in self.rows.values() if r["status"] in active]

        for name, fn in {
            "list_active_plans": lambda _uid, net: live() if net == NET else [],
            "list_users_with_active_plans": lambda net: [UID] if net == NET and live() else [],
            "list_plans_with_open_orders": lambda net: [
                dict(r) for r in self.rows.values()
                if net == NET and r["status"] not in active and r["state"].get("open_orders")],
            "update_state": lambda pid, _net, state: self.rows[pid].update(state=dict(state)),
            "claim_trigger_fire": claim, "finish_plan": finish,
            "fail_plan": lambda pid, net, error: finish(pid, net, "failed", error),
            "get_plan": lambda pid, _net: self.rows.get(pid),
        }.items():
            monkeypatch.setattr(desk_store, name, fn, raising=False)

        async def notify(_uid, evt):
            self.sent.append(evt)

        monkeypatch.setattr(desk_runtime, "_notify_event", notify)
        monkeypatch.setattr(desk_runtime, "_spot_market_open_sync", lambda *_a: True)
        monkeypatch.setattr("src.nadobro.users.admin_service.is_trading_paused", lambda: False)
        monkeypatch.setattr(user_service, "get_user", lambda _uid: self.user)
        monkeypatch.setattr(user_service, "get_user_nado_client", lambda *_a, **_k: self.client)
        monkeypatch.setattr(engine_runtime, "RUNTIME", self.runtime)
        monkeypatch.setattr(engine_runtime, "build_product_meta_from_catalog", lambda _c: META)
        monkeypatch.setattr(engine_runtime, "build_adapter", lambda *_a, **_k: self.adapter)
        monkeypatch.setattr("src.nadobro.trading.engine_persistence.DbInventoryRepository", InventoryRepository)
        monkeypatch.setenv("NADO_DESK_ENABLE", "true")
        monkeypatch.delenv("NADO_DESK_RESUME_ON_RESTART", raising=False)
        monkeypatch.setattr(desk_runtime, "_bot_app", object())
        monkeypatch.setattr(desk_runtime, "_RUNNING", set())
        monkeypatch.setattr(desk_runtime, "_SESSION_WALLET", {}, raising=False)
        monkeypatch.setattr(desk_runtime, "_leftovers", {}, raising=False)
        monkeypatch.setattr(desk_runtime, "_sweep_due", 0.0, raising=False)
        monkeypatch.setattr(desk_runtime, "_boot_standdown_done", True)

    async def start(self, uid, net, _strategy, configs, adapter, inventory):
        self.orch = ExecutorOrchestrator()
        c = DeskController(user_id=uid, orchestrator=self.orch, adapter=adapter, inventory=inventory,
                           configs=configs, controller_id="DESK")
        await self.orch.spawn_controller(c)
        self.runtime._controllers[KEY] = c

    async def tick(self, *_a):
        await self.orch.tick_controller("DESK")

    async def stop(self, *_a):
        self.stopped += 1
        self.runtime._controllers.pop(KEY, None)
        await self.orch.stop_controller("DESK")

    def add(self, plan, status="awaiting_trigger", state=None):
        self.rows[plan.plan_id] = {"plan_id": plan.plan_id, "user_id": UID, "status": status,
                                   "plan": plan, "state": state or {}, "error": None}
        return self.rows[plan.plan_id]

    async def run(self, n=1):
        for _ in range(n):
            desk_runtime._sweep_due = 0.0
            for job in desk_runtime._leftovers.values():
                job.next_ts = 0.0
            await desk_runtime.tick_desk_runner()

    def types(self):
        out = [e["type"] for e in self.sent]
        self.sent.clear()
        return out


@pytest.fixture
def desk(monkeypatch):
    return Desk(monkeypatch)


def limit(**kw):
    return ExecutionPlan(**{**dict(algo="limit", market="perp", product="ETH", side="buy", size_base=1.0,
                                   leverage=2, limit_price=95.0, exits=ExitPlan(sl_pct=5.0)), **kw})


def fail_cancels(adapter, n):
    adapter.fail_on, adapter.fail_remaining = {"cancel_order"}, n


def resting(plan, order, **state):
    return {"entry_started": True, "entry_done": False, "filled_base": "0", "filled_quote": "0",
            "wallet": "0xaaa", "open_orders": [{
                "digest": order.id, "trading_pair": plan.venue_pair(), "side": "BUY", "order_type": "LIMIT",
                "amount_base": "1", "price": "95", "filled_base": "0", "filled_quote": "0", "leg": "entry"}],
            **state}


async def rest(desk):
    return await desk.adapter.place_order("ETH-PERP", TradeType.BUY, OrderType.LIMIT, D(1), D(95))


# -- copydesk-13: the last plan of a session -----------------------------------

def test_cancelling_the_only_plan_says_so_once_its_order_is_gone(desk):
    async def body():
        row = desk.add(limit())
        await desk.run(2)
        desk.types()
        row["status"] = "cancelled"
        await desk.run()
        assert desk.adapter.cancelled == ["ord-1"] and desk.types() == ["plan_cancelled"]
        assert desk.stopped == 1 and row["state"]["open_orders"] == []

    asyncio.run(body())


def test_an_unconfirmed_cancel_is_carried_on_after_the_session_ended(desk):
    async def body():
        row = desk.add(limit())
        await desk.run(2)
        desk.types()
        row["status"] = "cancelled"
        fail_cancels(desk.adapter, 4)                  # the session's stop, and the first sweep
        await desk.run()
        assert desk.types() == ["cancel_unconfirmed"] and desk.adapter.cancelled == []
        assert row["state"]["open_orders"]
        await desk.run()
        assert desk.adapter.cancelled == ["ord-1"] and desk.types() == ["leftover_gone"]
        await desk.run(2)
        assert desk.types() == [] and desk_runtime._leftovers == {}

    asyncio.run(body())


def test_a_leftover_that_filled_is_reported_as_an_open_position(desk):
    async def body():
        plan = limit()
        order = await rest(desk)
        desk.adapter.fill_order(order.id, amount=D("0.4"), partial=True)
        row = desk.add(plan, "cancelled", resting(plan, order))
        await desk.run()
        assert [(e["type"], e["filled_base"]) for e in desk.sent] == [("leftover_filled", "0.4")]
        assert row["state"]["filled_base"] == "0.4" and row["state"]["open_orders"] == []
        assert len(desk.adapter.placed) == 1           # the sweep only cancels

    asyncio.run(body())


def test_a_leftover_of_another_wallet_is_left_alone_and_said_once(desk):
    async def body():
        plan = limit()
        order = await rest(desk)
        desk.add(plan, "cancelled", resting(plan, order, wallet="0xbbb"))
        await desk.run(3)
        assert desk.adapter.cancelled == [] and desk.types() == ["leftover_other_wallet"]

    asyncio.run(body())


def test_an_unreadable_wallet_is_not_taken_for_another_one(desk, monkeypatch):
    async def body():
        plan = limit()
        order = await rest(desk)
        row = desk.add(plan, "cancelled", resting(plan, order))
        monkeypatch.setattr(user_service, "get_user", lambda _uid: (_ for _ in ()).throw(RuntimeError("db")))
        await desk.run()
        assert desk.types() == [] and row["state"]["open_orders"]

    asyncio.run(body())


# -- copydesk-12: redeploy ------------------------------------------------------

def test_a_redeploy_cancels_the_resting_entry_and_says_what_is_open(desk, monkeypatch):
    async def body():
        monkeypatch.setattr(desk_runtime, "_boot_standdown_done", False)
        plan = limit()
        order = await rest(desk)
        row = desk.add(plan, "running", resting(plan, order, filled_base="0.4", filled_quote="38"))
        await desk.run()
        parked = desk.sent[0]
        assert parked["type"] == "plan_parked_running" and row["status"] == "cancelled"
        assert parked["also"] == ["parked_position", "parked_order"]
        assert (parked["filled_base"], parked["vwap"]) == ("0.4", "95")
        assert desk.adapter.cancelled == [order.id] and desk.types()[1:] == ["leftover_gone"]
        await desk.run(3)
        assert len(desk.adapter.placed) == 1 and KEY not in desk.runtime._controllers

    asyncio.run(body())


@pytest.mark.parametrize("others,cancelled,event", [
    ([], ["ord-1"], "leftover_gone"),
    ([{"digest": "mine", "side": "LONG", "price": 95.0, "amount": 2.0}], ["ord-1"], "leftover_gone"),
    # Two orders that look the same: one is the user's own. Touch neither.
    ([{"digest": "mine", "side": "LONG", "price": 95.0, "amount": 1.0}], [], "leftover_unknown"),
])
def test_an_entry_from_before_the_upgrade_is_found_in_the_book(desk, monkeypatch, others, cancelled, event):
    async def body():
        monkeypatch.setattr(desk_runtime, "_boot_standdown_done", False)
        order = await rest(desk)
        desk.book = [{"digest": order.id, "side": "LONG", "price": 95.0, "amount": 1.0}, *others]
        desk.add(limit(), "running", {"entry_started": True, "entry_done": False,
                                      "filled_base": "0", "filled_quote": "0"})
        await desk.run()
        assert desk.adapter.cancelled == cancelled
        assert desk.types() == ["plan_parked_running", event]

    asyncio.run(body())


def test_a_plan_that_was_over_before_the_redeploy_only_gets_its_status_written(desk, monkeypatch):
    async def body():
        monkeypatch.setattr(desk_runtime, "_boot_standdown_done", False)
        done = {"entry_started": True, "entry_done": True, "filled_base": "0", "closed_base": "1",
                "exit_quote": "95", "final": ["completed", None]}
        sold = desk.add(limit(), "running", done)
        failed = desk.add(limit(), "running", {**done, "final": ["failed", "no margin"]})
        await desk.run()
        assert (sold["status"], sold["error"]) == ("completed", None)
        assert (failed["status"], failed["error"]) == ("failed", "no margin")
        assert desk.types() == [] and desk.adapter.placed == []

    asyncio.run(body())


@pytest.mark.parametrize("left,also", [("0", ["parked_closed"]), ("0.6", ["parked_position", "parked_closed"])])
def test_a_parked_plan_says_what_it_had_already_closed(left, also):
    out = desk_runtime._parked_details(limit(), {
        "entry_started": True, "entry_done": True, "filled_base": left, "filled_quote": "57", "closed_base": "0.4"})
    assert out["also"] == also and out["closed_base"] == "0.4"


def test_an_unreadable_book_is_not_an_empty_one(desk):
    async def body():
        order = await rest(desk)
        plan = limit()
        state = resting(plan, order)
        state["open_orders"][0]["digest"] = ""
        desk.add(plan, "cancelled", state)
        desk.book = None
        await desk.run(2)
        assert desk.types() == []
        desk.book = [{"digest": order.id, "side": "LONG", "price": 95.0, "amount": 1.0}]
        await desk.run()
        assert desk.adapter.cancelled == [order.id]

    asyncio.run(body())


# -- walletrelinkstalestate -----------------------------------------------------

def test_a_session_is_not_kept_on_a_wallet_that_is_no_longer_linked(desk):
    async def body():
        row = desk.add(limit())
        await desk.run(2)
        desk.types()
        desk.user = SimpleNamespace(main_address="0xBBB", linked_signer_address="0xs2")
        await desk.run(2)
        assert row["status"] == "cancelled" and desk.adapter.cancelled == ["ord-1"]
        assert desk.types() == ["plan_wallet_changed"] and desk.stopped == 1

    asyncio.run(body())


def test_a_new_signer_of_the_same_wallet_takes_over_without_touching_the_plan(desk):
    async def body():
        row = desk.add(limit())
        await desk.run(2)
        fresh = SimpleNamespace()
        desk.client = fresh
        desk.user = SimpleNamespace(main_address="0xAAA", linked_signer_address="0xs2")
        await desk.run()
        assert desk.adapter._client is fresh and row["status"] == "running"
        assert desk.adapter.cancelled == [] and desk.stopped == 0

    asyncio.run(body())


# -- sameproductcontention-7 ----------------------------------------------------

def test_a_manual_close_ends_the_plans_that_guarded_the_position(desk, monkeypatch):
    monkeypatch.setattr("src.nadobro.trading.live_session.others_base", lambda *_a: 0.0)
    done = {"entry_started": True, "entry_done": True, "filled_base": "1", "filled_quote": "95"}
    guarded = desk.add(limit(), "running", done)
    entering = desk.add(limit(), "running", {"entry_started": True})
    other = desk.add(limit(product="BTC"), "running", done)
    spot = desk.add(limit(market="spot", leverage=None), "running", done)
    assert desk_store.end_plans_for_closed_position(UID, NET, ["ETH-PERP"]) == 1
    assert (guarded["status"], guarded["error"]) == ("cancelled", desk_store.POSITION_CLOSED_NOTE)
    assert {r["status"] for r in (entering, other, spot)} == {"running"}


def test_the_user_reads_that_the_position_was_closed_not_that_the_plan_was_cancelled(desk, monkeypatch):
    monkeypatch.setattr("src.nadobro.trading.live_session.others_base", lambda *_a: 0.0)

    async def body():
        row = desk.add(ExecutionPlan(algo="market", market="perp", product="ETH", side="buy", size_base=1.0,
                                     leverage=2, exits=ExitPlan(sl_pct=5.0)))
        await desk.run(3)
        desk.types()
        desk_store.end_plans_for_closed_position(UID, NET, ["ETH-PERP"])
        assert row["status"] == "cancelled"
        await desk.run()
        assert desk.types() == ["position_closed"]

    asyncio.run(body())


# -- messages -------------------------------------------------------------------

def test_a_parked_market_order_is_not_called_resting():
    state = {"entry_started": True, "open_orders": [{"leg": "entry", "order_type": "MARKET"}]}
    assert desk_runtime._parked_details(limit(), state)["also"] == ["parked_no_fill", "parked_fills"]


def test_every_ending_has_a_template_that_formats():
    import inspect
    import re

    from src.nadobro.engine.controllers import desk as ctrl

    src = inspect.getsource(ctrl) + inspect.getsource(desk_runtime)
    used = set(re.findall(r'"((?:plan|entry|exit|order|position|cancel|leftover|parked)_[a-z_]+)"', src))
    named = {u for u in used if u.startswith(("leftover_", "parked_"))} | {
        "position_closed", "cancel_unconfirmed", "plan_cancelled", "plan_completed", "plan_failed"}
    assert named <= set(desk_runtime._EVENT_TEXT)


def test_a_parked_plan_message_lists_what_is_open(monkeypatch):
    sent = []

    class Bot:
        async def send_message(self, chat_id, text):
            sent.append(text)

    monkeypatch.setattr(desk_runtime, "_bot_app", SimpleNamespace(bot=Bot()))
    monkeypatch.setattr("src.nadobro.i18n.get_user_language", lambda _uid: "en")
    asyncio.run(desk_runtime._notify_event(UID, {
        "type": "plan_parked_running", "summary": "LIMIT BUY ETH", "product": "ETH",
        "also": ["parked_position", "parked_order"], "filled_base": "0.4", "vwap": "95"}))
    assert "Open from this plan: 0.4 ETH at ~95" in sent[0] and "being cancelled" in sent[0]


def test_a_known_order_is_cancelled_without_searching_every_book():
    """The real adapter, new to this process, with the digest from the checkpoint."""
    from src.nadobro.engine.adapter.nado import NadoAdapter, ProductMeta
    from src.nadobro.engine.controllers.desk import settle_order

    calls = []

    class Client:
        async def cancel_orders(self, product_id, digests):
            calls.append(("cancel", product_id, digests))
            return {"success": True}

        def get_open_orders(self, pid, _refresh=False, **_k):
            calls.append(("book", pid))
            return []

        async def get_matches(self, product_ids):
            return []

    products = {f"P{i}-PERP": ProductMeta(i, D("0.1"), D("0.001"), D(1)) for i in range(20)}
    known = desk_runtime._KnownOrders(products)
    rec = {"digest": "0xabc", "trading_pair": "P4-PERP", "side": "BUY", "order_type": "LIMIT",
           "amount_base": "1", "price": "95", "leg": "entry"}
    known.learn({"open_orders": [rec]})
    res = asyncio.run(settle_order(NadoAdapter(Client(), products, registry=known), rec))
    assert res is not None and calls[0] == ("cancel", 4, ["0xabc"])
    assert {c[1] for c in calls} == {4}


def test_a_full_close_tells_the_desk_and_a_failed_one_does_not(monkeypatch):
    from tests.services.test_close_all_sweep import _close_all, _FakeClient

    ended = []
    monkeypatch.setattr(desk_store, "end_plans_for_closed_position",
                        lambda uid, net, products: ended.append((uid, net, sorted(products))))
    _close_all(_FakeClient())
    assert ended == [(1234, "mainnet", ["BTC-PERP"])]

    class Stuck(_FakeClient):
        def place_market_order(self, pid, size, **kw):
            return {"success": True, "digest": "0xC1"}     # accepted, still open

    ended.clear()
    _close_all(Stuck())
    assert not any(products for _uid, _net, products in ended)
