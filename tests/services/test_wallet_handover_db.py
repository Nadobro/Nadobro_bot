"""walletrelinkstalestate-same-wallet-two-users: a person moves to a new
Telegram account and registers the bot's new signer. Against a real Postgres.

The old account kept the address and a key, so its strategy kept ticking and its
sync could claim the new account's fills.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest


def _db_reachable() -> bool:
    url = os.environ.get("SUPABASE_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        return False
    try:
        import psycopg2

        psycopg2.connect(url).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_reachable(), reason="no reachable Postgres (DATABASE_URL)")

OLD, NEW, BYSTANDER = 990101, 990102, 990103
UIDS = (OLD, NEW, BYSTANDER)
WALLET = "0x" + "ab" * 20
OLD_SIGNER, NEW_SIGNER, OTHER_SIGNER = ("0x" + c * 40 for c in "123")


def _wipe():
    from src.nadobro.db import execute
    from src.nadobro.users.user_service import invalidate_user_cache

    for uid in UIDS:
        execute("DELETE FROM users WHERE telegram_id = %s", (uid,))
        execute("DELETE FROM bot_state WHERE key LIKE %s", (f"%{uid}%",))
        invalidate_user_cache(uid)
    execute("DELETE FROM trades_mainnet WHERE user_id IN %s", (UIDS,))


@pytest.fixture
def handover(monkeypatch):
    from src.nadobro.db import execute, init_db, query_one
    from src.nadobro.handlers.taps import start
    from src.nadobro.handlers.taps.router import Tap
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.users.onboarding_service import set_new_onboarding_tos_accepted
    from src.nadobro.users.wallet_pending_flow import persist_wallet_pending_flow
    from src.nadobro.venue import nado_client

    init_db()
    _wipe()
    for uid, address, signer in (
        (OLD, WALLET.upper().replace("0X", "0x"), OLD_SIGNER),  # stored in another case
        (NEW, None, None),
        (BYSTANDER, "0x" + "cd" * 20, OTHER_SIGNER),
    ):
        execute(
            "INSERT INTO users (telegram_id, network_mode, main_address, linked_signer_address,"
            " encrypted_linked_signer_pk, last_active) VALUES (%s, 'mainnet', %s, %s, %s, now())",
            (uid, address, signer, signer and "a2V5"),
        )
    # What Nado lists per network; None = the read fails.
    registered = {"mainnet": NEW_SIGNER, "testnet": ""}

    def _client(_address, network, **_kw):
        def verify(expected, *, use_cache=True):
            current = registered[network]
            return {"verified": bool(current) and current == expected, "current_signer": current,
                    "error": "HTTP 429" if current is None else None}
        return SimpleNamespace(verify_linked_signer=verify)

    monkeypatch.setattr(nado_client, "get_or_create_readonly_client", _client)
    monkeypatch.setattr(start, "encrypt_with_server_key", lambda raw: raw)
    monkeypatch.setattr("src.nadobro.users.wallet_pending_flow.encrypt_with_server_key", lambda raw: raw)
    monkeypatch.setattr("src.nadobro.users.wallet_pending_flow.decrypt_with_server_key", lambda raw: raw)
    said: dict[int, list[str]] = {uid: [] for uid in UIDS}

    async def _send(chat_id, text, **_kw):
        said[chat_id].append(text)

    async def _draw(_message, screen):
        said[NEW].append(screen.plain)
        return SimpleNamespace(chat_id=NEW, message_id=7)

    async def _no_figures(_uid, _network):
        return {"balance": None, "positions": None, "updated_at": None}

    for name in ("show", "redraw", "send"):
        monkeypatch.setattr(f"src.nadobro.handlers.taps.show.{name}", _draw)
    monkeypatch.setattr(start, "_first_figures", _no_figures)

    def link():
        """'I have saved it' of the new account, whose waiting key is NEW_SIGNER's."""
        persist_wallet_pending_flow(NEW, pk_hex="pk", linked_signer_address=NEW_SIGNER, main_address=WALLET)
        set_new_onboarding_tos_accepted(NEW)
        ctx = SimpleNamespace(bot=SimpleNamespace(send_message=_send), user_data={})
        message = SimpleNamespace(chat_id=NEW, message_id=7)
        asyncio.run(start.tap(Tap(NEW, ctx, "start", ("key", "m", WALLET[-4:]), object(), message)))

    def run_strategy():
        bot_runtime._save_state(OLD, "mainnet", {"running": True, "strategy": "mid", "product": "BTC"})

    yield SimpleNamespace(
        link=link, run_strategy=run_strategy, said=said, registered=registered,
        row=lambda uid: query_one("SELECT * FROM users WHERE telegram_id = %s", (uid,)),
        old_state=lambda: bot_runtime.get_user_bot_state(OLD, "mainnet"),
    )
    _wipe()


def _polled() -> set[int]:
    from src.nadobro.venue import nado_sync

    return {int(r["telegram_id"]) for r in nado_sync.active_users(limit=1000)} & set(UIDS)


def test_the_old_account_is_unlinked_and_no_longer_synced(handover):
    assert OLD in _polled()
    handover.link()
    assert handover.row(NEW)["main_address"] == WALLET
    old = handover.row(OLD)
    assert (old["main_address"], old["linked_signer_address"], old["encrypted_linked_signer_pk"]) == (None,) * 3
    assert _polled() == {NEW, BYSTANDER}, "only the account whose signer is registered reads the wallet"
    assert handover.row(BYSTANDER)["linked_signer_address"] == OTHER_SIGNER
    assert any("Another Telegram account replaced your trading key" in text for text in handover.said[OLD])
    assert not any("Another Telegram account" in text for text in handover.said[NEW])


def test_the_old_accounts_strategy_is_stopped_first(handover, monkeypatch):
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.trading import trade_service

    def _no_venue(*_a, **_k):
        raise AssertionError("the replaced key cannot sign anything")

    monkeypatch.setattr(bot_runtime, "cleanup_strategy_positions", _no_venue)
    monkeypatch.setattr(trade_service, "cancel_resting_orders_for_user", _no_venue)
    handover.run_strategy()
    handover.link()
    assert handover.old_state()["running"] is False
    assert handover.row(OLD)["main_address"] is None
    assert any("position were left open. Check them on Nado now" in text for text in handover.said[NEW])


@pytest.mark.parametrize("on_testnet", [OLD_SIGNER, None], ids=["still_registered", "unreadable"])
def test_a_key_that_may_still_work_on_the_other_network_is_kept(handover, on_testnet):
    handover.registered["testnet"] = on_testnet
    handover.run_strategy()
    handover.link()
    assert handover.row(NEW)["main_address"] == WALLET
    assert handover.row(OLD)["linked_signer_address"] == OLD_SIGNER
    assert handover.old_state()["running"] is False, "its mainnet run cannot sign anything any more"


def test_a_run_on_the_network_where_the_key_still_works_goes_on(handover):
    from src.nadobro.db import execute
    from src.nadobro.strategy import bot_runtime

    handover.registered["testnet"] = OLD_SIGNER
    execute("UPDATE users SET network_mode = 'testnet' WHERE telegram_id = %s", (OLD,))
    bot_runtime._save_state(OLD, "testnet", {"running": True, "strategy": "mid", "product": "BTC"})
    handover.link()
    assert bot_runtime.get_user_bot_state(OLD, "testnet")["running"] is True
    assert handover.row(OLD)["linked_signer_address"] == OLD_SIGNER


def test_an_unproven_address_detaches_nobody(handover):
    handover.registered["mainnet"] = OLD_SIGNER
    handover.link()
    assert handover.row(NEW)["main_address"] is None
    assert handover.row(OLD)["linked_signer_address"] == OLD_SIGNER


@pytest.fixture
def automation():
    """A copied trader with an open position and a running Desk plan on the old account."""
    from src.nadobro.db import execute, execute_returning, query_all

    def clean():
        for net in ("mainnet", "testnet"):
            execute(f"DELETE FROM desk_plans_{net} WHERE user_id = %s", (OLD,))
        execute("DELETE FROM copy_positions WHERE user_id = %s", (OLD,))
        execute("DELETE FROM copy_mirrors WHERE user_id = %s", (OLD,))
        execute("DELETE FROM copy_traders WHERE wallet_address = '0xhandover'")

    def add(network="mainnet"):
        trader = execute_returning(
            "INSERT INTO copy_traders (wallet_address) VALUES ('0xhandover') RETURNING id")["id"]
        mirror = execute_returning(
            "INSERT INTO copy_mirrors (user_id, trader_id, network) VALUES (%s, %s, %s) RETURNING id",
            (OLD, trader, network))["id"]
        execute("INSERT INTO copy_positions (mirror_id, user_id, product_id, product_name, side, "
                "entry_price, size, leverage, status) VALUES (%s, %s, 2, 'BTC-PERP', 'LONG', 60000, 0.01, 1, 'open')",
                (mirror, OLD))
        execute(f"INSERT INTO desk_plans_{network} (user_id, plan_id, status, plan_json) "
                "VALUES (%s, 'handover', 'running', '{}')", (OLD,))

    def live(network="mainnet"):
        return (
            len(query_all("SELECT 1 FROM copy_mirrors WHERE user_id = %s AND active", (OLD,))),
            len(query_all("SELECT 1 FROM copy_positions WHERE user_id = %s AND status = 'open'", (OLD,))),
            len(query_all(f"SELECT 1 FROM desk_plans_{network} WHERE user_id = %s AND status = 'running'", (OLD,))),
        )

    clean()
    yield SimpleNamespace(add=add, live=live)
    clean()


def test_copies_and_desk_plans_do_not_keep_the_old_account_linked(handover, automation):
    """The user's own unlink is refused while these run; a replaced key cannot stop them properly."""
    automation.add()
    handover.link()
    assert automation.live() == (0, 0, 0)
    old = handover.row(OLD)
    assert (old["main_address"], old["linked_signer_address"], old["encrypted_linked_signer_pk"]) == (None,) * 3
    assert _polled() == {NEW, BYSTANDER}
    assert any("position were left open. Check them on Nado now" in text for text in handover.said[NEW])


def test_only_the_network_of_the_dead_key_is_stood_down(handover, automation):
    handover.registered["testnet"] = OLD_SIGNER
    automation.add("testnet")
    handover.link()
    assert automation.live("testnet") == (1, 1, 1)
    assert handover.row(OLD)["linked_signer_address"] == OLD_SIGNER


def test_an_account_that_could_not_be_stood_down_keeps_its_link(handover, automation, monkeypatch, caplog):
    """Unlinked with a live copy, that copy would act on whatever wallet it links next."""
    from src.nadobro.trading import copy_service

    def _down(*_a, **_k):
        raise RuntimeError("db down")

    automation.add()
    monkeypatch.setattr(copy_service, "stop_copy_mirror", _down)
    handover.link()
    assert handover.row(OLD)["main_address"] is not None
    assert "could not detach" in caplog.text
