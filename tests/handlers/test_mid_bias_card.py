"""BIAS-ON-CARD (2026-07-31): direction was only reachable via Advanced, and users reported that Mid had
"no long/short setting". The start card carries a one-tap Short / Neutral / Long row with a mark on the
active lean. What the bot card says while the regime gate pauses quoting: test_home_and_running_bot.py."""

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers.keyboards import strategy_action_kb  # noqa: E402


def _flat_buttons(kb):
    return [btn for row in kb.inline_keyboard for btn in row]


def test_mid_start_card_carries_bias_row():
    kb = strategy_action_kb("mid", "BTC", ["BTC", "ETH", "SOL"], mid_bias=0.0, network="mainnet")
    callbacks = [btn.callback_data for btn in _flat_buttons(kb)]
    assert "strategy:bias:mid:-0.5" in callbacks
    assert "strategy:bias:mid:0" in callbacks
    assert "strategy:bias:mid:0.5" in callbacks


def test_mid_bias_row_marks_the_active_lean():
    kb = strategy_action_kb("mid", "BTC", ["BTC"], mid_bias=0.5, network="mainnet")
    by_cb = {btn.callback_data: btn.text for btn in _flat_buttons(kb)}
    assert by_cb["strategy:bias:mid:0.5"].startswith("✅")
    assert not by_cb["strategy:bias:mid:0"].startswith("✅")
    assert not by_cb["strategy:bias:mid:-0.5"].startswith("✅")

    kb_short = strategy_action_kb("mid", "BTC", ["BTC"], mid_bias=-1.0, network="mainnet")
    by_cb_short = {btn.callback_data: btn.text for btn in _flat_buttons(kb_short)}
    assert by_cb_short["strategy:bias:mid:-0.5"].startswith("✅")


def test_other_strategies_have_no_bias_row():
    for sid in ("grid", "rgrid", "dgrid", "vol", "dn"):
        kb = strategy_action_kb(sid, "BTC", ["BTC"], network="mainnet")
        callbacks = [btn.callback_data for btn in _flat_buttons(kb)]
        assert not any(cb.startswith("strategy:bias:") for cb in callbacks), sid
