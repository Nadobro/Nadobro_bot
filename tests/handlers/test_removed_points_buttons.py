"""Nado Points was removed; its buttons live on in old messages and menus."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.nadobro import i18n
from src.nadobro.handlers import callbacks
from src.nadobro.handlers.keyboards import REPLY_BUTTON_MAP
from src.nadobro.handlers.ui import toast_for


@pytest.mark.parametrize(
    "data", ["points:view", "points:refresh", "points:cancel", "points:replyopt:1", "market:radar"]
)
def test_old_inline_buttons_land_on_home(monkeypatch, data):
    inner = AsyncMock()
    monkeypatch.setattr(callbacks, "_handle_callback_inner", inner)
    monkeypatch.setattr(callbacks, "get_user_language", lambda _uid: "en")
    query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=1))
    asyncio.run(callbacks.handle_callback(SimpleNamespace(callback_query=query), None))
    assert inner.await_args.args[3] == "nav:main"


def test_old_reply_buttons_land_on_home():
    assert REPLY_BUTTON_MAP["🏆 Nado Points"] == "nav:main"
    assert REPLY_BUTTON_MAP["📡 Market Radar"] == "nav:main"


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_an_old_translated_points_button_lands_on_home(lang):
    label = i18n.localize_label("🏆 Nado Points", lang)
    assert label != "🏆 Nado Points"
    assert REPLY_BUTTON_MAP[i18n.resolve_reply_button_text(label)] == "nav:main"


def test_old_points_tap_says_the_feature_is_gone():
    assert toast_for("points:refresh") == "Nado Points has been removed"
