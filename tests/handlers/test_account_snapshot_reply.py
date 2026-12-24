"""ui-account-snapshot-literal-n: the reply printed the letter "n" for a line break."""
import asyncio
from types import SimpleNamespace

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import intent_handlers  # noqa: E402


def test_account_snapshot_reply_has_real_line_breaks(monkeypatch):
    sent = []

    async def _reply(text, **_k):
        sent.append(text)

    monkeypatch.setattr(intent_handlers, "tooling_enabled", lambda: True)
    monkeypatch.setattr(
        intent_handlers, "get_account_and_performance_snapshot",
        lambda *_a, **_k: {"success": False, "account_error": "venue down", "performance": {"total_trades": 3}},
    )
    update = SimpleNamespace(message=SimpleNamespace(reply_text=_reply))
    assert asyncio.run(intent_handlers.handle_trade_intent_message(update, None, 7, "show my account snapshot"))
    assert "\\n" not in sent[0]
    assert len(sent[0].splitlines()) == 10
    assert sent[0].splitlines()[-1] == "⚠️ venue down"
