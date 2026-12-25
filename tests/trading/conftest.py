"""Copy tests start with no order on record, a readable (empty) saved state and no
strategy running. A test that wants something else patches it itself."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clean_copy_state(request, monkeypatch):
    if "copy" not in request.path.name:
        yield
        return
    from src.nadobro.strategy import bot_runtime
    from src.nadobro.trading import copy_service as cs

    def clear():
        for name in (
            "_PENDING_MAKER_OPENS", "_ROW_ORDERS", "_ROW_ORDERS_IN_HAND", "_NOTICES",
            "_EXTERNAL_CLOSE_SUSPECTS", "_TP_BREACH_FIRST_SEEN", "_OPEN_PNL",
        ):
            getattr(cs, name).clear()

    clear()
    monkeypatch.setattr(cs, "_orders_restored", True)
    monkeypatch.setattr(cs, "get_mirror_funding_paid", lambda *_a: 0.0)
    monkeypatch.setattr(cs, "_stand_down_pending", False)
    monkeypatch.setattr(cs, "_stand_down_mirrors", None)
    monkeypatch.setattr(bot_runtime, "_load_state", lambda *_a: {"running": False})
    yield
    clear()
