import os
import unittest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.users.wallet_pending_flow import (
    clear_wallet_pending_flow,
    load_wallet_pending_flow,
    persist_wallet_pending_flow,
)


class WalletPendingFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The round-trip test does REAL Fernet encryption of the pending pk.
        # Tests must not depend on a developer's .env key — generate one.
        if not os.environ.get("ENCRYPTION_KEY") and not os.environ.get("ENCRYPTION_KEYS"):
            from cryptography.fernet import Fernet

            os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
            from src.nadobro.core import crypto

            crypto._fernet_instance = None  # drop any cached (key-less) instance

    @unittest.skipUnless(
        os.environ.get("DATABASE_URL") or os.environ.get("SUPABASE_DATABASE_URL"),
        "PostgreSQL required (set DATABASE_URL or SUPABASE_DATABASE_URL)",
    )
    def test_persist_and_load_round_trip(self):
        uid = 9_888_776_601
        try:
            persist_wallet_pending_flow(
                uid,
                pk_hex="0xabc123",
                linked_signer_address="0x1111111111111111111111111111111111111111",
            )
            loaded = load_wallet_pending_flow(uid)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["main_address"], "")
            self.assertEqual(loaded["pk_hex"], "0xabc123")
            self.assertEqual(
                loaded["linked_signer_address"],
                "0x1111111111111111111111111111111111111111",
            )
        finally:
            clear_wallet_pending_flow(uid)

if __name__ == "__main__":
    unittest.main()
