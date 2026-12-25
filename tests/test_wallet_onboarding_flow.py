import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import callbacks


class WalletOnboardingFlowTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL"),
        "PostgreSQL required (set DATABASE_URL or SUPABASE_DATABASE_URL)",
    )
    def test_trade_callback_shows_wallet_error_when_wallet_missing(self):
        tid = 9_888_776_655
        from src.nadobro.db import execute
        from src.nadobro.users.onboarding_service import set_new_onboarding_tos_accepted
        from src.nadobro.users.user_service import get_or_create_user

        query = SimpleNamespace(edit_message_text=AsyncMock(), message=None)
        context = SimpleNamespace(user_data={})
        try:
            get_or_create_user(tid, username="pytest_wallet_flow")
            set_new_onboarding_tos_accepted(tid)
            asyncio.run(callbacks.trade_tap.old_button(context, query, "trade:long", tid))
        finally:
            execute("DELETE FROM bot_state WHERE key = %s", (f"onboarding_v2:{tid}",))
            execute("DELETE FROM users WHERE telegram_id = %s", (tid,))

        query.edit_message_text.assert_awaited()
        text = (query.edit_message_text.call_args[0][0] if query.edit_message_text.call_args else "") or ""
        self.assertIn("Nadobro can trade your money. It cannot withdraw it.", text)
        markup = query.edit_message_text.call_args[1]["reply_markup"]
        self.assertIn("x:start:connect", [b.callback_data for row in markup.inline_keyboard for b in row])

    def test_nav_main_clears_pending_multi_step_state(self):
        query = SimpleNamespace(edit_message_text=AsyncMock())
        context = SimpleNamespace(
            user_data={
                "x_wait": {"area": "alerts", "what": "value:BTC:above", "network": "mainnet"},
                "pending_strategy_input": {"strategy": "grid", "field": "spread_bp"},
                "pending_bro_input": {"field": "tp_sl"},
                "pending_admin_copy_wallet": True,
                "vault_pending_amount": "deposit",
            }
        )

        fake_user = SimpleNamespace(network_mode=SimpleNamespace(value="mainnet"))

        async def mock_run_blocking(fn, *args, **kwargs):
            if fn is callbacks.get_user:
                return fake_user
            raise AssertionError(f"unexpected run_blocking target: {fn!r}")

        with patch.object(callbacks, "_show_dashboard", AsyncMock()), patch.object(
            callbacks, "run_blocking", side_effect=mock_run_blocking
        ):
            asyncio.run(callbacks._handle_nav(query, "nav:main", 1, context))

        self.assertEqual(context.user_data, {})

    def test_nav_unknown_target_shows_fallback_message(self):
        query = SimpleNamespace(edit_message_text=AsyncMock())
        context = SimpleNamespace(user_data={})
        fake_user = SimpleNamespace(network_mode=SimpleNamespace(value="mainnet"))

        mock_edit = AsyncMock()

        async def mock_run_blocking(fn, *args, **kwargs):
            if fn is callbacks.get_user:
                return fake_user
            raise AssertionError(f"unexpected run_blocking target: {fn!r}")

        with patch.object(callbacks, "_edit_loc", mock_edit), patch.object(
            callbacks, "run_blocking", side_effect=mock_run_blocking
        ):
            asyncio.run(callbacks._handle_nav(query, "nav:totally_unknown", 1, context))

        mock_edit.assert_awaited()
        arg_text = mock_edit.call_args[0][1]
        self.assertIn("not available", arg_text.lower())


if __name__ == "__main__":
    unittest.main()
