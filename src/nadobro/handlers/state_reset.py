import logging

from telegram.ext import CallbackContext

from src.nadobro.core.async_utils import run_blocking_db
from src.nadobro.strategy.strategy_pending_input import clear_strategy_pending_input
from src.nadobro.trading.text_trade_pending import (
    clear_text_close_all_pending,
    clear_text_trade_pending,
)
from src.nadobro.users.wallet_pending_flow import clear_wallet_pending_flow

logger = logging.getLogger(__name__)

# Any in-progress conversational/multi-step state that should be discarded
# when users intentionally navigate back home.
_TRANSIENT_USER_DATA_KEYS = (
    "pending_trade",
    "pending_question",
    "pending_alert",
    "pending_strategy_input",
    "pending_bro_input",
    "pending_copy_wallet",
    "pending_admin_copy_wallet",
    "pending_copy_exit",
    "pending_referral_claim",
    "wallet_flow",
    "wallet_linked_signer_pk",
    "wallet_main_address",
    "wallet_linked_signer_address",
    "pending_text_trade",
    "pending_text_close_all",
    "trade_flow",
    "trade_flow_custom_size",
    "trade_flow_tp_input",
    "trade_flow_sl_input",
    "trade_flow_limit_price_input",
    "copy_setup",
    "active_setup",
    "vault_pending_amount",
    "x_wait",
)

# Previews that survive ordinary navigation (the guided trade card owns its own
# Home/Cancel exits; the Volume fee consent is re-checked at ack time) but are
# meaningless after a testnet<->mainnet switch. PREVIEW-NETWORK-BIND: every
# confirm is also bound to its network at confirm time (handlers/
# network_guard.py), so this clear is hygiene, not the safety control.
# Never listed here: ``vault_op_inflight`` (guards a mint/burn still in flight)
# and the home card's own message key (``home_card.HOME_CARD_KEY``).
_NETWORK_SWITCH_EXTRA_KEYS = (
    "trade_card_session",
    "vol_fee_quote",
)


def _clear_persisted_pending(telegram_user_id: int) -> None:
    """Drop the bot_state copies of in-progress flows (sync psycopg2 IO).

    Each clearer is independent: one failing must not keep the others."""
    uid = int(telegram_user_id)
    for clearer in (
        clear_strategy_pending_input,
        clear_text_trade_pending,
        clear_text_close_all_pending,
        clear_wallet_pending_flow,
    ):
        try:
            clearer(uid)
        except Exception:  # policy: degrade-ok(stale pending state expires by TTL; confirm-time checks still apply)
            # Debug, not warning: this also runs on every nav tap, where the
            # old code swallowed these silently.
            logger.debug("state_reset: %s failed for uid=%s", getattr(clearer, "__name__", clearer), uid, exc_info=True)


# Set once this process has cleared the bot_state copy of a strategy prompt, so a
# prompt armed before a restart is still ended by the first tap after it, and an
# ordinary tap costs no database round trip.
_STRATEGY_PROMPT_SYNCED = "_strategy_prompt_synced"


async def leave_strategy_prompt(context: CallbackContext | None, telegram_user_id: int) -> None:
    """End a "type a number" strategy prompt: the user went somewhere else.

    Called for every button and slash command. The prompt used to live an hour and take the next
    number typed anywhere: a price typed for an alert became the strategy's margin
    (ui-strategy-input-survives-back). ``strategy:input`` arms its own prompt after
    this ran, so the prompt in memory is always the newest one."""
    if context is None:
        return
    armed = context.user_data.pop("pending_strategy_input", None)
    if not armed and context.user_data.get(_STRATEGY_PROMPT_SYNCED):
        return
    try:
        await run_blocking_db(clear_strategy_pending_input, int(telegram_user_id))
        context.user_data[_STRATEGY_PROMPT_SYNCED] = True
    except Exception:  # policy: degrade-ok(retried on the next tap; the copy expires by TTL)
        context.user_data.pop(_STRATEGY_PROMPT_SYNCED, None)
        logger.warning("could not clear the strategy prompt for uid=%s", telegram_user_id, exc_info=True)


# Trade-card steps that take the next typed number.
TRADE_CARD_TEXT_STATES = ("size_custom_input", "limit_price", "tp_input", "sl_input")


def pause_trade_card_input(context: CallbackContext | None, paused: bool = True) -> None:
    """Stop (or resume) the guided card taking typed text; the card itself stays.

    The card kept taking every message for its 15 minutes after the user had gone
    Home: "close all" was swallowed and an alert price became its size
    (ui-trade-card-input-survives-home). Its own buttons resume it."""
    session = context.user_data.get("trade_card_session") if context is not None else None
    if not isinstance(session, dict):
        return
    if paused and session.get("state") in TRADE_CARD_TEXT_STATES:
        session["text_input_paused"] = True
    elif not paused:
        session.pop("text_input_paused", None)


# Prompts that take the next message, whatever it is. An alert price became the Alpha
# Agent's budget, and a typed trade became a wallet address.
_TYPED_PROMPT_KEYS = (
    "pending_alert", "pending_question", "pending_bro_input", "pending_copy_wallet",
    "pending_admin_copy_wallet", "pending_copy_exit", "vault_pending_amount", "x_wait",
)


# A network switch clears the previews itself, once it has happened. A refused one
# leaves them valid (see clear_state_after_network_switch).
_NETWORK_SWITCH_BUTTONS = ("mode:", "wallet:network:")


def leave_typed_prompts(context: CallbackContext | None, callback_data: str = "") -> None:
    """A button or slash command was used: end the prompts waiting for text, and pause the
    trade card's input unless the button is the card's own. A button that asks for text
    arms its own prompt after this."""
    if context is None:
        return
    switching = callback_data.startswith(_NETWORK_SWITCH_BUTTONS)
    for key in _TYPED_PROMPT_KEYS[:1] if switching else _TYPED_PROMPT_KEYS:
        context.user_data.pop(key, None)
    pause_trade_card_input(context, paused=not callback_data.startswith("card:trade:"))


_TYPED_CONFIRMS_SYNCED = "_typed_confirms_synced"


async def leave_typed_confirms(
    context: CallbackContext | None, telegram_user_id: int, callback_data: str = "",
) -> None:
    """Forget the typed trade and the typed close-all that wait for "confirm".

    They outlived the screen they were shown on: "confirm" typed under a newer trade
    preview closed every position. Called for every button and slash command, and when
    the trade card takes a number. Both are also kept in bot_state (see
    ``_STRATEGY_PROMPT_SYNCED``)."""
    if context is None or callback_data.startswith(_NETWORK_SWITCH_BUTTONS):
        return
    armed = [key for key in ("pending_text_trade", "pending_text_close_all")
             if context.user_data.pop(key, None)]
    if not armed and context.user_data.get(_TYPED_CONFIRMS_SYNCED):
        return

    def _clear() -> bool:
        trade = clear_text_trade_pending(int(telegram_user_id))
        close_all = clear_text_close_all_pending(int(telegram_user_id))
        return bool(trade and close_all)

    context.user_data[_TYPED_CONFIRMS_SYNCED] = await run_blocking_db(_clear)


def clear_pending_user_state(context: CallbackContext | None, telegram_user_id: int | None = None) -> None:
    if context is None:
        return
    for key in _TRANSIENT_USER_DATA_KEYS:
        context.user_data.pop(key, None)
    pause_trade_card_input(context)
    if telegram_user_id is not None:
        _clear_persisted_pending(int(telegram_user_id))


async def clear_state_after_network_switch(context: CallbackContext | None, telegram_user_id: int) -> None:
    """Discard every in-flight preview after a SUCCESSFUL network switch.

    Call it only once the switch has actually happened: a refused or failed
    switch leaves the user on the network their previews were built on, so
    those previews are still valid. The in-memory pops run on the loop (dict
    ops); the persisted bot_state deletes run on the DB pool."""
    if context is not None:
        for key in _TRANSIENT_USER_DATA_KEYS + _NETWORK_SWITCH_EXTRA_KEYS:
            context.user_data.pop(key, None)
    await run_blocking_db(_clear_persisted_pending, int(telegram_user_id))
