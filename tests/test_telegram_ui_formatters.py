import unittest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import formatters
from src.nadobro.handlers import keyboards


class TelegramUiFormatterTests(unittest.TestCase):
    def test_alert_menu_intro_uses_new_toolkit_copy(self):
        text = formatters.fmt_alert_menu_intro()
        self.assertIn("*What you can set*", text)
        self.assertIn("├ Price alerts", text)
        self.assertIn("└ PnL triggers", text)

    def test_home_keyboard_emoji_semantics_match(self):
        self.assertEqual(keyboards.HOME_MODULE_EMOJIS["trade"], "🤖")
        self.assertTrue(keyboards.HOME_BTN_TRADE.startswith("🤖"))
        self.assertTrue(keyboards.HOME_BTN_ALERTS.startswith("🔔"))
        self.assertTrue(keyboards.HOME_BTN_MODE.startswith("🌐"))

    # --- navigation / workflow uplift ---------------------------------------

    def test_module_labels_are_standardized(self):
        # No legacy names; one name per module.
        self.assertEqual(keyboards.HOME_BTN_ALERTS, "🔔 Alerts")
        self.assertEqual(keyboards.HOME_BTN_SETTINGS, "⚙️ Settings")
        self.assertEqual(keyboards.HOME_BTN_REFER, "🎁 Referrals")
        # Legacy labels still route (backward compatible).
        self.assertEqual(keyboards.REPLY_BUTTON_MAP.get("Control Panel"), "settings:view")
        self.assertEqual(keyboards.REPLY_BUTTON_MAP.get("Alert Engine"), "alert:menu")


if __name__ == "__main__":
    unittest.main()
