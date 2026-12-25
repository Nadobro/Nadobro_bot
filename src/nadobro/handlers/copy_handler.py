"""The admin's list of traders (copy:admin:*). The rest of copy: is ``taps/copying.py``.

May import shared utils from callbacks at module level: callbacks only imports this
module lazily inside its _handle_copy shim, so there is no cycle.
"""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

from src.nadobro.core.async_utils import run_blocking
from src.nadobro.handlers.callbacks import _edit_loc
from src.nadobro.handlers.formatters import escape_md
from src.nadobro.handlers.keyboards import back_kb, copy_admin_menu_kb
from src.nadobro.i18n import get_active_language
from src.nadobro.users.admin_service import is_admin


async def _handle_copy(query, data, context, telegram_id):
    from src.nadobro.handlers.taps import copying
    from src.nadobro.users.admin_service import list_copy_traders, remove_copy_trader

    parts = data.split(":")
    if parts[1] != "admin" or len(parts) < 3:
        await copying.old_button(query, data, context, telegram_id)
        return
    if not is_admin(telegram_id):
        await _edit_loc(query, "⚠️ Admin access required\\.", parse_mode=ParseMode.MARKDOWN_V2, reply_markup=back_kb())
        return

    sub = parts[2]
    if sub == "menu":
        # The Cancel button for the free-text admin add flow returns here.
        # Do not let its next unrelated message become a curated trader.
        context.user_data.pop("pending_admin_copy_wallet", None)
        traders = await run_blocking(list_copy_traders)
        await _edit_loc(query,
            "⚙️ *Manage Copy Traders*\n\nAdd or remove traders from the copy trading pool\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=copy_admin_menu_kb(traders, lang=get_active_language()),
        )
    elif sub == "add":
        context.user_data["pending_admin_copy_wallet"] = True
        await _edit_loc(query,
            "➕ *Add Trader*\n\nSend the Ethereum wallet address \\(0x\\.\\.\\.\\) and an optional label separated by a space\\.",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ Cancel", callback_data="copy:admin:menu")],
            ]),
        )
    elif sub == "remove" and len(parts) >= 4:
        trader_id = int(parts[3])
        ok, msg = await run_blocking(remove_copy_trader, telegram_id, trader_id)
        prefix = "✅" if ok else "⚠️"
        traders = await run_blocking(list_copy_traders)
        await _edit_loc(query,
            f"{prefix} {escape_md(msg)}",
            parse_mode=ParseMode.MARKDOWN_V2,
            reply_markup=copy_admin_menu_kb(traders, lang=get_active_language()),
        )
