"""walletrelinkstalestate-rail-flattens-new-wallet and
walletrelinkstalestate-pending-cleanup-wrong-wallet: what was started on wallet A
never touches wallet B, and the wallet cannot be swapped under a live run."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from _life_rig import KEY, NET, OTHER_WALLET, UID, WALLET, FakeVenue, rig  # noqa: F401


@pytest.fixture
def w(rig):  # noqa: F811
    """The rig plus the wallet row of ``users`` and the other automation."""
    # Imported before anything is patched: a module first loaded inside a test keeps
    # that test's fakes for the rest of the process.
    from src.nadobro.handlers import callbacks  # noqa: F401
    from src.nadobro.handlers.taps import account, start  # noqa: F401
    from src.nadobro.trading import copy_service, desk_store
    from src.nadobro.users import user_service as us

    rig.us, rig.plans, rig.copies, rig.writes = us, [], [], []

    def _execute(_sql, params=()):
        rig.writes.append(params)
        rig.user.main_address = params[0] if len(params) > 1 else None

    p = rig.mp.setattr
    p(us, "get_user", lambda _u: rig.user)
    p(us, "execute", _execute)
    p(us, "_invalidate_user_caches", lambda *_a: None)
    p("src.nadobro.users.audit_log.record_audit_event", lambda *_a, **_k: None)
    p(desk_store, "list_active_plans", lambda _u, net: list(rig.plans) if net == NET else [])
    p(copy_service, "get_user_copies", lambda _u, net=None: list(rig.copies))
    p(copy_service, "get_open_copy_positions", lambda _m: [{"id": 70, "product_id": 4}])
    p(copy_service, "close_copy_position", lambda pid, **_k: rig.ended.append(pid))
    p(copy_service, "stop_copy_mirror", lambda mid: rig.ended.append(mid))
    p(copy_service, "_finalize_mirror_session", lambda *_a: None)
    rig.ended = []
    rig.user.linked_signer_address = "0x" + "11" * 20
    rig.signer = {"verified": True, "error": None}
    p(FakeVenue, "verify_linked_signer", lambda _self, _s, **_k: dict(rig.signer), raising=False)
    p(rig.br, "_session_fee_truth_summary", lambda _s: "")
    p("src.nadobro.trading.engine_persistence.terminate_engine_executors", lambda _c: None)
    p("src.nadobro.trading.engine_persistence.clear_controller_progress", lambda _c: None)
    return rig


def _swap_to_b(w):
    """Wallet B is linked and holds the user's own trades."""
    w.user.main_address = OTHER_WALLET
    w.venue = FakeVenue(OTHER_WALLET)
    w.venue.pos = {2: 0.5, 4: 10.0}
    w.venue.orders = [{"product_id": 2, "digest": "0xmanual_B"}]


def _b_untouched(w):
    return w.venue.pos == {2: 0.5, 4: 10.0} and w.venue.closes == [] and w.venue.cancels == []


def _entries(store):
    return [e for _k, e in store.scan("strategy_cleanup:")]


# -- the guard at run time -------------------------------------------------------
@pytest.mark.parametrize("strategy", ["grid", "dn", "vol"])
@pytest.mark.parametrize("payload", [{"safety_only": True}, {}])
def test_a_run_of_wallet_a_ends_without_touching_wallet_b(w, pending_cleanup_store, strategy, payload):
    w.run_state(strategy, wallet_address=WALLET, auto_close_on_maintenance=1)
    _swap_to_b(w)
    w.pnl(-1000.0)

    async def _engine(*_a, **_k):
        raise AssertionError("traded on the other wallet")
    w.mp.setattr(w.er, "run_engine_cycle", _engine)
    w.paused = strategy == "dn"            # its auto-close-on-pause runs before the user check
    asyncio.run(w.job(strategy=strategy, **payload))
    assert _b_untouched(w)
    assert w.state()["running"] is False and w.engine_stops, "the old wallet's controller must stop"
    assert any("different wallet" in n and WALLET[-4:] in n for n in w.notes), w.notes
    (entry,) = _entries(pending_cleanup_store)
    assert entry["wallet_address"] == WALLET and entry["flatten_unconfirmed"] is True


def test_stop_never_closes_wallet_b(w, pending_cleanup_store):
    w.run_state("grid", wallet_address=WALLET)
    _swap_to_b(w)
    ok, msg = w.br.stop_user_bot(UID)
    assert _b_untouched(w) and w.state()["running"] is False and w.engine_stops
    assert ok is False and "different wallet" in msg
    assert [e["wallet_address"] for e in _entries(pending_cleanup_store)] == [WALLET]


def test_boot_never_cancels_on_wallet_b(w):
    w.run_state("grid", boot_id="old", wallet_address=WALLET)
    _swap_to_b(w)
    asyncio.run(w.br.boot_stand_down_strategies())
    assert _b_untouched(w) and w.state()["running"] is False
    assert not any("resting orders cancelled" in n for n in w.notes)


def test_a_retry_leaves_wallet_b_alone_and_keeps_the_record(w, pending_cleanup_store):
    w.run_state("grid", wallet_address=WALLET)
    w.venue.orders = [{"product_id": 2, "digest": "0xgrid_A"}]
    w.venue.cancel_order = lambda *_a, **_k: {"success": False, "error": "rate limited"}
    assert w.br.stop_user_bot(UID)[0] is False
    wallet_a = w.venue
    _swap_to_b(w)
    (res,) = w.br.retry_pending_cleanups(UID, NET)
    assert _b_untouched(w) and len(_entries(pending_cleanup_store)) == 1
    # It must not lock the network switch for a wallet the bot cannot sign for.
    assert res["ok"] is True and res["other_wallet"] == WALLET and res["flatten_unconfirmed"] is True
    for msg in (w.br.stop_user_bot(UID)[1], w.br.stop_all_user_bots(UID)[1]):
        assert WALLET[-4:] in msg and "BTC" in msg
    assert _b_untouched(w)
    # Wallet A is linked again: the same record is cleaned up.
    del wallet_a.cancel_order
    w.venue, w.user.main_address = wallet_a, WALLET
    (res,) = w.br.retry_pending_cleanups(UID, NET)
    assert res["ok"] is True and wallet_a.orders == [] and _entries(pending_cleanup_store) == []


def test_the_saved_runs_own_sweep_checks_the_wallet_too(w):
    state = w.run_state("grid", wallet_address=WALLET)
    w.kv[KEY] = json.dumps({**state, "running": False})
    _swap_to_b(w)
    w.br.stop_user_bot(UID)
    assert _b_untouched(w)


@pytest.mark.parametrize("recorded", [None, "", WALLET.upper().replace("0X", "0x"), WALLET])
def test_a_new_key_for_the_same_wallet_changes_nothing(w, recorded):
    w.run_state("grid", wallet_address=recorded)
    w.venue.pos = {2: 0.01}
    w.pnl(-10.0)
    asyncio.run(w.job(safety_only=True))
    assert w.venue.pos == {} and any("SL hit" in n for n in w.notes)


def test_a_start_records_its_wallet(w):
    w.mp.setattr(w.br, "_ensure_task", lambda *_a: None)
    w.mp.setattr(w.er, "engine_v2_enabled", lambda: False)
    ok, msg = w.br.start_user_bot(UID, strategy="grid", product="BTC", leverage=3, slippage_pct=1.0)
    assert ok, msg
    assert w.state()["wallet_address"] == WALLET


def test_the_network_switch_is_not_locked_by_another_wallets_leftovers(w, pending_cleanup_store):
    from src.nadobro.strategy import network_switch as ns, pending_cleanup

    pending_cleanup.record_failed(
        UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": 1, "wallet_address": WALLET},
        "user_stop", "rate limited")
    _swap_to_b(w)
    w.mp.setattr(w.us, "set_network_mode", lambda *_a: None)
    res = ns.switch_network(UID, "testnet")
    assert res.switched and _b_untouched(w)
    (item,) = [i for i in res.items if i.kind == ns.LEFTOVER_ORDERS]
    assert item.outcome == ns.KEPT and item.warning == ns.POSITION_MAY_BE_OPEN


def test_a_desk_cleanup_record_names_its_wallet(w, pending_cleanup_store):
    from src.nadobro.strategy import network_switch as ns

    ns._begin_desk_cleanup(UID, NET, "p1", "BTC", "perp")
    assert [e["wallet_address"] for e in _entries(pending_cleanup_store)] == [WALLET]


# -- the refusal -----------------------------------------------------------------
@pytest.mark.parametrize("network", ["mainnet", "testnet"])
def test_unlinking_is_refused_while_a_strategy_runs(w, network):
    state = w.run_state("grid", wallet_address=WALLET)
    w.kv.clear()
    w.kv[f"strategy_bot:{UID}:{network}"] = json.dumps(state)
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is False and "Stop it first" in msg and network in msg
    assert w.writes == [] and w.user.main_address == WALLET


def test_unlinking_is_refused_while_a_stop_is_still_closing(w):
    with w.br._stop_in_progress(UID, "testnet"):
        assert w.us.remove_user_private_key(UID, NET)[0] is False
    assert w.us.remove_user_private_key(UID, NET)[0] is True


@pytest.mark.parametrize("what", ["desk", "copy"])
def test_unlinking_is_refused_while_a_desk_plan_or_copy_runs(w, what):
    if what == "desk":
        w.plans = [{"plan_id": "p1", "status": "running"}]
    else:
        w.copies = [{"trader_label": "whale", "stop_requested": False}]
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is False and "Stop it first" in msg and w.writes == []


def test_unlinking_is_refused_when_the_state_cannot_be_read(w):
    def _boom(_k):
        raise RuntimeError("db down")
    w.mp.setattr(w.br, "get_bot_state_raw", _boom)
    assert w.us.remove_user_private_key(UID, NET)[0] is False and w.writes == []


CLOSING = {"mirror_id": 7, "trader_label": "whale", "stop_requested": True, "open_positions": 1, "network": NET}


def test_a_dead_signer_never_traps_the_user(w, pending_cleanup_store):
    """The revoke card says to disable 1CT on Nado first; then nothing can confirm."""
    w.run_state("grid", wallet_address=WALLET)
    w.venue.orders = [{"product_id": 2, "digest": "0xgrid_A"}]
    w.venue.cancel_order = lambda *_a, **_k: {"success": False, "error": "signer not authorized"}
    w.copies, w.signer = [dict(CLOSING)], {"verified": False, "error": None}
    w.br.stop_user_bot(UID)
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is True and w.user.main_address is None
    assert WALLET[-4:] in msg and "BTC" in msg, "say what may still be live, and where"
    assert len(_entries(pending_cleanup_store)) == 1


@pytest.mark.parametrize("signer", [
    {"verified": True, "error": None},
    {"verified": False, "error": "rate limited"},          # unknown is not "disabled"
])
def test_unlinking_waits_for_a_copy_that_is_still_closing(w, signer):
    """authz-wallet-reset-while-running: its retries close by USER, so after a re-link
    they would sell the new wallet's position."""
    w.copies, w.signer = [dict(CLOSING)], signer
    w.venue.pos = {4: 3.0}
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is False and "still being closed" in msg and w.writes == [] and w.ended == []
    assert "still being closed" in w.br.wallet_change_refusal(UID, OTHER_WALLET)
    assert w.br.wallet_change_refusal(UID, WALLET) is None


def test_an_unreadable_position_is_a_copy_still_closing(w):
    w.copies = [dict(CLOSING)]
    w.venue.positions_error = RuntimeError("denied")
    assert w.us.remove_user_private_key(UID, NET)[0] is False and w.writes == []


@pytest.mark.parametrize("why", ["key_disabled", "closed_by_hand"])
def test_a_copy_that_can_never_finish_is_ended_with_the_wallet(w, why):
    """Both would retry for ever, and then on whatever wallet is linked next."""
    w.copies = [dict(CLOSING)]
    if why == "key_disabled":
        w.signer, w.venue.pos = {"verified": False, "error": None}, {4: 3.0}
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is True and w.ended == [70, 7] and w.venue.closes == []
    assert "whale" in msg and WALLET[-4:] in msg


def test_unlinking_retries_a_leftover_cleanup_while_the_key_still_works(w, pending_cleanup_store):
    w.venue.orders = [{"product_id": 2, "digest": "0xgrid_A"}]
    from src.nadobro.strategy import pending_cleanup
    pending_cleanup.record_failed(
        UID, NET, {"strategy": "grid", "product": "BTC", "strategy_session_id": 1, "wallet_address": WALLET},
        "user_stop", "rate limited")
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok is True and w.venue.orders == [] and _entries(pending_cleanup_store) == []
    assert "0x" not in msg


# -- the screens -----------------------------------------------------------------
def _drawn(w, module, page):
    """What the last page said, after ``page(tap)`` ran."""
    from src.nadobro.handlers.taps.router import Tap

    texts, message = [], SimpleNamespace(chat_id=UID, message_id=7)

    async def _draw(_message, screen, *_a):
        texts.append(screen.plain)
        return message
    for name in ("show", "redraw", "send"):
        w.mp.setattr(f"src.nadobro.handlers.taps.show.{name}", _draw)
    w.mp.setattr(module, "get_user", lambda _u: w.user)
    tap = Tap(UID, SimpleNamespace(bot=None, user_data={}), "pf", (), object(), message)
    asyncio.run(page(tap))
    return texts[-1]


def test_the_disconnect_page_and_its_button_show_that_a_bot_runs(w):
    from src.nadobro.handlers.taps import account

    w.user.encrypted_linked_signer_pk = "cipher"
    w.run_state("grid", wallet_address=WALLET)
    assert "still running" in _drawn(w, account, account.disconnect)

    def confirmed(t):
        t.args = ("disconnect", NET[0], WALLET[-6:])
        return account.disconnect(t)
    assert "Stop it first" in _drawn(w, account, confirmed) and w.user.main_address == WALLET


def _save_the_key(w, address):
    """'I have saved it' for ``address``, on a Nado that lists the key."""
    from src.nadobro.handlers.taps import start

    async def _none(*_a):
        return True

    async def _figures(_uid):
        return {"balance": None, "positions": None, "updated_at": None}

    async def _home(_t):
        texts.append("home")
    texts = []
    p = w.mp.setattr
    p(start, "encrypt_with_server_key", lambda _b: b"cipher")
    p(start, "read_signer_registration", lambda *_a: True)
    p(start, "detach_previous_accounts", lambda *_a: [])
    for name in ("clear_wallet_pending_flow", "forget_key_message"):
        p(start, name, lambda *_a: None)
    p(start, "_remove_key_messages", _none)
    p(start, "_first_figures", _figures)
    p(start, "_home", _home)
    key = {"pk_hex": "0xabc", "linked_signer_address": "0x" + "11" * 20, "main_address": address}
    texts.append(_drawn(w, start, lambda t: start._ask_key(t, NET, key, t.message)) if address != WALLET else "")
    if address == WALLET:
        with pytest.raises(IndexError):  # nothing is drawn over the running bot's own page
            _drawn(w, start, lambda t: start._ask_key(t, NET, key, t.message))
    return texts


def test_linking_another_wallet_is_refused_while_a_strategy_runs(w):
    w.run_state("grid", wallet_address=WALLET)
    texts = _save_the_key(w, OTHER_WALLET)
    assert w.user.main_address == WALLET and w.writes == []
    assert "Stop it first" in texts[-1]


def test_relinking_the_runs_own_wallet_is_allowed(w):
    w.run_state("grid", wallet_address=WALLET)
    w.user.main_address = None
    assert "home" in _save_the_key(w, WALLET)
    assert w.user.main_address == WALLET


def test_removing_the_wallet_says_which_stop_losses_stop_working(w):
    """secrets-revoke-orphans-live-run: a stop-loss rule closes through the bot, so
    without the key it protects nothing."""
    w.mp.setattr("src.nadobro.trading.stop_loss_service.list_active_stop_loss_rules",
                 lambda _u, net: [{"product": "ETH"}] if net == NET else [])
    ok, msg = w.us.remove_user_private_key(UID, NET)
    assert ok and "stop-loss on ETH (mainnet) no longer protects" in msg and WALLET[-4:] in msg


def test_a_mirror_that_cannot_be_ended_keeps_the_wallet(w):
    w.copies = [dict(CLOSING, open_positions=0)]

    def _boom(_m):
        raise RuntimeError("db down")
    w.mp.setattr("src.nadobro.trading.copy_service.stop_copy_mirror", _boom)
    assert w.us.remove_user_private_key(UID, NET)[0] is False and w.writes == []
