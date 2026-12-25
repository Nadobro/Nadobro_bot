"""The admin's copy trading menu ends an older prompt that still waits for an address."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.nadobro.handlers import copy_handler


def test_admin_menu_cancels_stale_admin_wallet_input():
    async def _case():
        context = SimpleNamespace(user_data={"pending_admin_copy_wallet": True})
        edit = AsyncMock()

        with patch.object(copy_handler, "run_blocking", new=AsyncMock(return_value=[])), \
             patch.object(copy_handler, "_edit_loc", edit), \
             patch.object(copy_handler, "is_admin", return_value=True):
            await copy_handler._handle_copy(SimpleNamespace(), "copy:admin:menu", context, 4242)

        assert "pending_admin_copy_wallet" not in context.user_data
        edit.assert_awaited_once()

    asyncio.run(_case())
