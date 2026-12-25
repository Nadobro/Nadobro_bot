"""Guard against the bug where typing `confirm` for a text trade silently
fell through to the AI chat because in-process `context.user_data` was lost
between the preview and the confirmation (worker restart / multi-machine).
"""
import asyncio
import sys
import time
import types
import unittest
from unittest.mock import patch

from _stubs import install_test_stubs

install_test_stubs()


class _InMemoryBotState:
    """Drop-in replacement for `bot_state` table backed by a dict."""

    def __init__(self):
        self.store: dict = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


_store = _InMemoryBotState()


def _patched_get_bot_state(key):
    return _store.get(key)


def _patched_set_bot_state(key, value):
    _store.set(key, value)


def _patched_execute(sql, params=()):
    if "DELETE FROM bot_state" in sql and params:
        _store.delete(params[0])
    return None


_store_patches = [
    patch("src.nadobro.trading.text_trade_pending.get_bot_state", _patched_get_bot_state),
    patch("src.nadobro.trading.text_trade_pending.set_bot_state", _patched_set_bot_state),
    patch("src.nadobro.trading.text_trade_pending.execute", _patched_execute),
]


def _start_patches():
    for p in _store_patches:
        p.start()


def _stop_patches():
    for p in _store_patches:
        p.stop()


class TextTradePendingPersistenceTests(unittest.TestCase):
    def setUp(self):
        _store.store.clear()
        _start_patches()

    def tearDown(self):
        _stop_patches()

    def test_close_all_persistence_roundtrip(self):
        from src.nadobro.trading.text_trade_pending import (
            clear_text_close_all_pending,
            load_text_close_all_pending,
            persist_text_close_all_pending,
        )

        self.assertFalse(load_text_close_all_pending(99))
        persist_text_close_all_pending(99)
        self.assertTrue(load_text_close_all_pending(99))
        clear_text_close_all_pending(99)
        self.assertFalse(load_text_close_all_pending(99))


if __name__ == "__main__":
    unittest.main()
