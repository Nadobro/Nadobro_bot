"""The PnL card of a closed copy comes by itself, unless the user wants cards only on request."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.nadobro.trading import copy_service


@pytest.mark.parametrize("wanted", [True, False])
def test_the_card_of_a_copy_follows_the_setting(monkeypatch, wanted):
    bot = SimpleNamespace(send_photo=AsyncMock())
    monkeypatch.setattr(copy_service, "_bot_app", SimpleNamespace(bot=bot))
    monkeypatch.setattr("src.nadobro.users.settings_service.every_result_card", lambda _uid: wanted)
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_builder.build_copy_trade_card_data", lambda *a: {"id": a})
    monkeypatch.setattr("src.nadobro.portfolio.pnl_card_type_a.generate_type_a_card", lambda _data: b"png")
    # False: the caller sends the text instead.
    assert asyncio.run(copy_service._post_copy_close_card(7, "mainnet", 5, "closed")) is wanted
    assert bot.send_photo.await_count == int(wanted)
