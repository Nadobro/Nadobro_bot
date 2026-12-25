"""The first message, connecting a Nado account, Home before it is connected, and Help.

The trading key that waits to be saved on Nado is kept encrypted in bot_state together with the
wallet it is for (``users/wallet_pending_flow.py``), and nowhere else. Leaving the page, /start
and a restart keep it; it ends when it is used, or an hour after it was last shown. Every message
that shows it is noted, and taken out of the chat once the account is connected.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path

from eth_account import Account
from telegram.error import BadRequest, TelegramError

from src.nadobro.core.async_utils import fire_and_forget, run_blocking, run_blocking_db, run_blocking_sdk_capped
from src.nadobro.core.crypto import encrypt_with_server_key
from src.nadobro.handlers.network_guard import network_of
from src.nadobro.handlers.state_reset import clear_state_after_network_switch
from src.nadobro.handlers.taps import account, show
from src.nadobro.handlers.taps.router import NETWORK, Tap
from src.nadobro.i18n import _ACTIVE_LANG, LANGUAGE_LABELS, language_context
from src.nadobro.screens import portfolio as pf
from src.nadobro.screens import start as screens
from src.nadobro.screens.kit import Screen, maybe_key, maybe_secret
from src.nadobro.strategy import network_switch
from src.nadobro.strategy.bot_runtime import get_user_bot_state
from src.nadobro.users.onboarding_service import (
    is_new_onboarding_complete, set_new_onboarding_language, set_new_onboarding_tos_accepted,
)
from src.nadobro.users.user_service import (
    get_user, save_linked_signer, update_user_language, wallet_change_refusal,
)
from src.nadobro.users.wallet_handover import detach_previous_accounts, read_signer_registration
from src.nadobro.users.wallet_pending_flow import (
    clear_key_messages, clear_wallet_pending_flow, forget_key_message, load_key_messages, load_wallet_pending_flow,
    persist_wallet_pending_flow, remember_key_message,
)

logger = logging.getLogger(__name__)

WELCOME_PICTURE = Path(__file__).resolve().parents[4] / "assets/ui/welcome.png"
NADO_SECONDS = 10.0  # the longest a page waits for Nado's answer about a wallet or its key
FIRST_FIGURES_SECONDS = 3.0
# Built for the wallet before this one, so they must not trade with it.
_OLD_WALLET_PREVIEWS = ("trade_card_session", "vol_fee_quote", "vault_confirm")

_picture_id = None  # Telegram's name for the picture, so it is uploaded once per process


@dataclass(frozen=True)
class _User:
    network: str | None
    linked: str           # the connected wallet, or ''
    accepted: bool        # pressed the start button, which accepts the terms
    pending: dict | None  # the key that waits, only for a user without a connected wallet


def _read(telegram_id: int) -> _User:
    user = get_user(telegram_id)
    linked = account.linked_address(user)
    return _User(network_of(user), linked, is_new_onboarding_complete(telegram_id),
                 None if linked else load_wallet_pending_flow(telegram_id))


# ── what is shown before an account is connected ────────────────

async def not_connected(t: Tap) -> bool:
    """Home, Trade and /start of a user without a connected account: the welcome, or how far
    connecting has come. False: the user is connected, show what was asked for."""
    user = await run_blocking_db(_read, t.telegram_id)
    if user.linked and user.accepted:
        return False
    if user.network is None:
        await account.no_network(t)
    elif user.accepted and user.pending:
        await _draw(t, screens.home_unfinished(network=user.network, address=user.pending["main_address"] or None))
    elif t.query is not None:
        await _draw(t, screens.welcome(network=user.network))
    else:
        await _send_welcome(t.message, screens.welcome(network=user.network))
    return True


async def _send_welcome(message, screen: Screen) -> None:
    global _picture_id
    try:
        picture = _picture_id or await run_blocking(WELCOME_PICTURE.read_bytes)
        sent = await message.reply_photo(
            photo=picture, caption=screen.text, parse_mode=screen.parse_mode, reply_markup=screen.keyboard)
        _picture_id = sent.photo[-1].file_id
    except (OSError, TelegramError):  # policy: degrade-ok(the same words, without the picture)
        logger.warning("the welcome picture was not sent", exc_info=True)
        _picture_id = None
        await show.send(message, screen)


async def help_page(t: Tap) -> None:
    user = await run_blocking_db(get_user, t.telegram_id)
    await t.show(screens.help_screen(connected=bool(account.linked_address(user))))


async def first_language(t: Tap, code: str) -> None:
    """The language buttons of the older first message."""
    if code in LANGUAGE_LABELS:
        def save():
            set_new_onboarding_language(t.telegram_id, code)
            update_user_language(t.telegram_id, code, source="onboarding")

        await run_blocking_db(save)
        _ACTIVE_LANG.set(code)
    await _home(t)


async def _home(t: Tap) -> None:
    from src.nadobro.handlers.taps import daily

    await daily.home(t)


# ── buttons ─────────────────────────────────────────────────────

async def tap(t: Tap) -> None:
    action = t.args[0] if t.args else ""
    if action == "net":
        await _go_to(t)
    elif action == "later":
        await _home(t)
    elif action in ("account", "key"):
        await _check(t, action)
    else:
        await connect(t, accept=True, new_address=action == "address")


async def connect(t: Tap, *, accept: bool = False, new_address: bool = False) -> None:
    """The step of connecting that the user is at. ``accept``: the start button was pressed."""
    t = replace(t, area="start")  # typed text comes back to this module
    user = await run_blocking_db(_read, t.telegram_id)
    if not user.accepted:
        if not accept:
            await not_connected(t)
            return
        await run_blocking_db(set_new_onboarding_tos_accepted, t.telegram_id)
    if user.network is None:
        await account.no_network(t)
    elif user.linked:
        await _home(t)
    elif new_address and user.pending:
        await run_blocking_db(_keep, t.telegram_id, user.pending, "")
        await _ask_address(t, user.network)
    else:
        await _step(t, user)


async def _step(t: Tap, user: _User) -> None:
    if user.pending and user.pending["main_address"]:
        await _draw_key(t, screens.connect2, user.network, user.pending)
    else:
        await _ask_address(t, user.network)


async def _ask_address(t: Tap, network: str, screen: Screen | None = None) -> None:
    t.wait_for("address", network)
    await _draw(t, screen or screens.connect1(network=network))


async def _go_to(t: Tap) -> None:
    """The network button of the welcome."""
    user = await run_blocking_db(_read, t.telegram_id)
    target = NETWORK.get(t.args[1] if len(t.args) > 1 else "")
    if user.network is None:
        return await account.no_network(t)
    if target and target != user.network:
        if user.linked or not await account.nothing_runs(t.telegram_id, user.network):
            return await account.network_review(t)
        result = await run_blocking(network_switch.switch_network, t.telegram_id, target)
        if not result.switched:
            await t.show(pf.network_refused(network=user.network,
                                            stopped=result.error == network_switch.ERR_FLIP_FAILED))
            return
        await clear_state_after_network_switch(t.context, t.telegram_id)
    if user.linked:
        return await _home(t)
    screen = screens.welcome(network=target or user.network)
    if not getattr(t.message, "photo", None):
        await _draw(t, screen)
        return
    try:
        await t.query.edit_message_caption(
            caption=screen.text, parse_mode=screen.parse_mode, reply_markup=screen.keyboard)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


# ── the address ─────────────────────────────────────────────────

async def typed(t: Tap, what: str, text: str) -> bool:
    """The answer to connect1. A sentence or a trade goes on to the chat."""
    return await _sent(t, text)


async def unasked(t: Tap, text: str) -> bool:
    """A wallet address, a private key or a recovery phrase sent while no page asks for one: the
    page was left, or the bot restarted. A secret must never go on to the chat. Of a connected user
    only a private key is taken: a dozen words are far more often a question."""
    waiting, secret = t.context.user_data, maybe_secret(text)
    if not secret and (not _address(text) or waiting.get("pending_copy_wallet")
                       or waiting.get("pending_admin_copy_wallet")):
        return False
    user = await run_blocking_db(_read, t.telegram_id)
    if user.linked and maybe_key(text):
        await _delete(t)
        if user.network is None:
            await account.no_network(t)
        else:
            await _draw(t, screens.maybe_key_sent(network=user.network))
        return True
    if user.linked or not (secret or user.accepted):
        return False
    return await _sent(t, text)


def _address(text: str) -> str:
    return text.lower() if re.fullmatch(r"0[xX][0-9a-fA-F]{40}", text) else ""


async def _delete(t: Tap) -> None:
    try:
        await t.message.delete()
    except TelegramError:  # policy: degrade-ok(the page tells the user to delete it)
        logger.info("could not delete a message uid=%s", t.telegram_id)


async def _sent(t: Tap, text: str) -> bool:
    address, secret = _address(text), maybe_secret(text)
    one_word = len(text.split()) == 1
    if not address and not secret and not (one_word and (text.startswith("0x") or "." in text or len(text) >= 20)):
        return False
    user = await run_blocking_db(_read, t.telegram_id)
    if user.linked:
        return False
    if user.network is None:
        await account.no_network(t)
        return True
    if secret:
        await _delete(t)
    if not address:
        await _ask_address(t, user.network, screens.address_not_valid(network=user.network, maybe_secret=secret))
        return True
    if not user.pending:
        # Messages with a key that has expired would only be copied by mistake.
        await _remove_key_messages(t.context.bot, t.telegram_id)
    key = await run_blocking_db(_keep, t.telegram_id, user.pending or _new_key(), address)
    shown = await _draw(t, screens.checking(network=user.network, address=address))
    await _ask_account(t, user.network, key, shown)
    return True


def _new_key() -> dict:
    created = Account.create()
    return {"pk_hex": "0x" + created.key.hex().removeprefix("0x"), "linked_signer_address": created.address}


def _keep(telegram_id: int, key: dict, address: str) -> dict:
    """Store the waiting key for ``address``. Its hour starts again."""
    key = {**key, "main_address": address}
    persist_wallet_pending_flow(telegram_id, **key)
    return key


async def _ask_account(t: Tap, network: str, key: dict, shown) -> None:
    address = key["main_address"]
    exists = await run_blocking_sdk_capped(_has_account, t.telegram_id, address, network,
                                           timeout_seconds=NADO_SECONDS, default=None)
    if exists is False:
        await _draw(t, screens.no_account(network=network, address=address), shown)
    else:  # unknown: step 2 checks again
        await _draw_key(t, screens.connect2, network, key, shown)


def _has_account(telegram_id: int, address: str, network: str) -> bool | None:
    from src.nadobro.venue.nado_client import get_or_create_readonly_client

    try:
        answer = get_or_create_readonly_client(address, network, user_id=int(telegram_id)).get_balance(force=True)
    except Exception:  # policy: degrade-ok(not known is not "no account")
        logger.warning("account check failed uid=%s", telegram_id, exc_info=True)
        return None
    if answer.get("exists"):
        return True
    return None if any(answer.get(k) for k in ("unavailable", "pending", "_cached")) else False


# ── the key ─────────────────────────────────────────────────────

async def _check(t: Tap, action: str) -> None:
    """x:start:account and x:start:key with the network and the wallet they were drawn for."""
    user = await run_blocking_db(_read, t.telegram_id)
    if user.network is None:
        return await account.no_network(t)
    if user.linked:
        return await _home(t)
    if not user.pending:
        return await _ask_address(t, user.network, screens.key_expired(network=user.network))
    address = user.pending["main_address"]
    if not address or t.args[1:] != tuple(screens.check_key(user.network, address).split(":")[3:]):
        return await _step(t, user)
    shown = await _draw(t, screens.checking(network=user.network, address=address))
    if action == "account":
        await _ask_account(t, user.network, user.pending, shown)
    else:
        await _ask_key(t, user.network, user.pending, shown)


async def _ask_key(t: Tap, network: str, key: dict, shown) -> None:
    address, signer = key["main_address"], key["linked_signer_address"]
    refusal = await run_blocking(wallet_change_refusal, t.telegram_id, address)
    if refusal:
        await _draw(t, pf.wallet_in_use(network=network, reason=refusal, again=screens.check_key(network, address)),
                    shown)
        return
    # The address is public, so a pasted one proves nothing. Only its owner can register the key.
    registered = await run_blocking_sdk_capped(read_signer_registration, t.telegram_id, address, signer, network,
                                               timeout_seconds=NADO_SECONDS, default=None)
    if not registered:
        await _draw_key(t, screens.connect_failed, network, key, shown, answered=registered is False)
        return
    await run_blocking(_save, t.telegram_id, key)
    for name in _OLD_WALLET_PREVIEWS:
        t.context.user_data.pop(name, None)
    # From here on the key is in use, so it must not stay readable in the chat.
    removed = await _remove_key_messages(t.context.bot, t.telegram_id)
    if (await run_blocking_db(get_user_bot_state, t.telegram_id, network)).get("running"):
        await _home(t)  # the same wallet with a new key, and its bot never stopped
    else:
        await _draw(t, screens.home_idle(network=network, just_connected=address, **await _first_figures(t.telegram_id, network)),
                    shown)
    if not removed:
        await show.send(shown, screens.key_left_in_chat())
    await _hand_over(t, shown, address, network)


def _save(telegram_id: int, key: dict) -> None:
    save_linked_signer(telegram_id, key["main_address"], key["linked_signer_address"],
                       encrypt_with_server_key(key["pk_hex"].encode("utf-8")))
    try:
        from src.nadobro.users.audit_log import record_audit_event

        record_audit_event(telegram_id, "wallet_linked", f"signer={key['linked_signer_address']}")
    except Exception:  # policy: degrade-ok(the wallet is saved; only the audit line is lost)
        logger.warning("wallet: no audit line uid=%s", telegram_id, exc_info=True)
    clear_wallet_pending_flow(telegram_id)


async def _first_figures(telegram_id: int, network: str) -> dict:
    """Balance and positions of the account just connected. None where Nado has not answered."""
    from src.nadobro.venue.nado_sync import sync_user

    sync = fire_and_forget(sync_user(telegram_id, network=network, reason="ui"), name="first-figures")
    done, _ = await asyncio.wait({sync}, timeout=FIRST_FIGURES_SECONDS)
    snapshot = sync.result() if done and not sync.exception() else {}
    if not snapshot or snapshot.get("stale") or snapshot.get("positions_unknown") or not snapshot.get("summary"):
        return {"balance": None, "positions": None, "updated_at": None}
    return {"balance": (snapshot.get("equity") or {}).get("total"), "positions": len(snapshot.get("positions") or []),
            "updated_at": snapshot.get("monotonic_ts")}


async def _hand_over(t: Tap, shown, address: str, network: str) -> None:
    """Detach the Telegram accounts this wallet moved away from, and tell both sides."""
    try:
        detached = await run_blocking(detach_previous_accounts, t.telegram_id, address, network)
    except Exception:  # policy: degrade-ok(the new link is already saved)
        logger.warning("wallet handover failed uid=%s", t.telegram_id, exc_info=True)
        return
    for other in detached:
        with language_context(other["language"]):
            notice = screens.replaced_by_another_account(network=network)
        try:
            await t.context.bot.send_message(
                chat_id=other["telegram_id"], text=notice.text, parse_mode=notice.parse_mode,
                reply_markup=notice.keyboard)
        except Exception as exc:  # policy: degrade-ok(that account may have blocked the bot)
            logger.warning("wallet handover: notice not delivered uid=%s: %s", other["telegram_id"], exc)
    if any(other["was_running"] for other in detached):
        await show.send(shown, screens.other_account_stopped(network=network))


# ── messages that show the key ──────────────────────────────────

async def _draw(t: Tap, screen: Screen, shown=None):
    """Draw a page without the key, over ``shown`` if given. Returns the message it is in."""
    now = await show.redraw(shown, screen) if shown is not None else await t.show(screen) or t.message
    if t.query is not None:
        await run_blocking_db(forget_key_message, t.telegram_id, now.chat_id, now.message_id)
    return now


async def _draw_key(t: Tap, screen, network: str, key: dict, shown=None, **facts) -> None:
    """Draw ``connect2`` or ``connect_failed`` and note the message: both hold the key."""
    await run_blocking_db(_keep, t.telegram_id, key, key["main_address"])
    drawn = screen(network=network, address=key["main_address"], key=key["pk_hex"], **facts)
    now = await show.redraw(shown, drawn) if shown is not None else await t.show(drawn) or t.message
    try:
        await run_blocking_db(remember_key_message, t.telegram_id, now.chat_id, now.message_id)
    except Exception:  # policy: degrade-ok(the page was sent; only its clean-up is lost)
        logger.warning("wallet: could not note a key message uid=%s", t.telegram_id, exc_info=True)


async def _remove_key_messages(bot, telegram_id: int) -> bool:
    """Take every message that showed the key out of the chat. False: one may still show it."""
    removed = True
    try:
        for shown in await run_blocking_db(load_key_messages, telegram_id):
            try:
                await bot.delete_message(**shown)
            except TelegramError as exc:
                if "not found" in str(exc).lower():  # the user deleted it
                    continue
                try:
                    # Telegram refuses to delete old messages. Take the key out of the text instead.
                    await bot.edit_message_text(screens.key_removed().plain, **shown)
                except TelegramError as again:
                    logger.warning("wallet: key message not removed uid=%s: %s", telegram_id, again)
                    removed = False
        await run_blocking_db(clear_key_messages, telegram_id)
    except Exception:  # policy: degrade-ok(the caller tells the user to look for it)
        logger.warning("wallet: key message clean-up failed uid=%s", telegram_id, exc_info=True)
        return False
    return removed
