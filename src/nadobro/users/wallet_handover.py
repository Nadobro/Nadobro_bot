"""One Nado wallet, one bot account.

Nado registers a single linked signer per subaccount. Once a Telegram account
has proven that ITS signer is the registered one, any other account holding the
same wallet address has a dead key: it can no longer trade or cancel, but it
would keep its strategy ticking and keep syncing (and claiming) the wallet's
fills. walletrelinkstalestate-same-wallet-two-users.
"""
from __future__ import annotations

import logging

from src.nadobro.db import query_all
from src.nadobro.users.user_service import unlink_wallet

logger = logging.getLogger(__name__)


def read_signer_registration(telegram_id: int, main_address: str, signer: str, network: str) -> bool | None:
    """Does Nado list ``signer`` as the linked signer of ``main_address``?

    None means the check could not be read, which is not a "no"."""
    from src.nadobro.venue.nado_client import get_or_create_readonly_client

    try:
        client = get_or_create_readonly_client(main_address, network, user_id=int(telegram_id))
        check = client.verify_linked_signer(signer, use_cache=False)
    except Exception:
        logger.warning("wallet link: signer check failed uid=%s", telegram_id, exc_info=True)
        return None
    if check.get("verified"):
        return True
    return None if check.get("error") else False


def detach_previous_accounts(telegram_id: int, main_address: str, network: str) -> list[dict]:
    """Stop, and unlink, every other account on ``main_address``. Blocking.

    Call only after ``telegram_id``'s signer was read back as the registered one
    on ``network``. Whatever runs on ``network`` is stopped. The account is unlinked too,
    unless its signer is still registered on the OTHER network or could not be
    checked there: that key may still work.
    Returns ``{"telegram_id", "language", "was_running"}`` per account.
    """
    from src.nadobro.strategy import bot_runtime

    other_network = "testnet" if network == "mainnet" else "mainnet"
    accounts: list[dict] = []
    for row in query_all(
        "SELECT telegram_id, linked_signer_address, language, network_mode FROM users "
        "WHERE lower(main_address) = lower(%s) AND telegram_id <> %s AND linked_signer_address IS NOT NULL",
        (main_address, int(telegram_id)),
    ) or []:
        holder = int(row["telegram_id"])
        account = {"telegram_id": holder, "language": row.get("language"), "was_running": False}
        accounts.append(account)
        try:
            dead_everywhere = read_signer_registration(
                holder, main_address, row["linked_signer_address"], other_network) is False
            # A run only exists on the account's active network.
            if (dead_everywhere or row["network_mode"] == network) and bot_runtime.get_user_bot_state(
                    holder).get("running"):
                # No venue cancel or flatten: Nado rejects everything this key signs.
                bot_runtime.stop_user_bot(holder, cancel_orders=False)
                account["was_running"] = True
            dead_networks = (network, other_network) if dead_everywhere else (network,)
            if bot_runtime.end_automation_of_dead_key(holder, dead_networks):
                account["was_running"] = True
            if dead_everywhere:
                unlink_wallet(holder, network)
            else:
                logger.info("wallet handover: uid=%s keeps its link (key may work on %s)", holder, other_network)
        except Exception:  # policy: degrade-ok(the new link stands; this account stays as it was)
            logger.warning("wallet handover: could not detach uid=%s", holder, exc_info=True)
    return accounts
