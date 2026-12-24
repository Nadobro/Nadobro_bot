"""PREVIEW-NETWORK-BIND unit tests: the binding primitives, the i18n of the
refusal, the switch-time clean-up helper, and the already-safe Desk path.

The end-to-end scenarios (every preview built on TESTNET and confirmed after
the user's network became MAINNET) live in ``test_preview_network_binding.py``.
"""
from __future__ import annotations

import asyncio
import re
from decimal import Decimal

import pytest

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro import i18n  # noqa: E402
from src.nadobro.handlers import (  # noqa: E402
    desk_handler,
    home_card,
    keyboards,
    orders_view,
    portfolio_deck,
    positions_view,
    state_reset,
    strategy_handler,
    vault_handler,
)
from src.nadobro.handlers.network_guard import (  # noqa: E402
    NETWORK_UNKNOWN_TEXT,
    STALE_ACTION_TEXT,
    STALE_TRADE_TEXT,
    STALE_UNKNOWN_TEXT,
    bind_cb,
    network_unknown_text,
    same_network,
    stale_preview_text,
    unbind_cb,
)
from src.nadobro.quant.vol_fee_estimator import estimate_vol_fees  # noqa: E402
from src.nadobro.trading.desk_plans import ST_DRAFT, ExecutionPlan  # noqa: E402

_NON_EN = ("zh", "fr", "ar", "ru", "ko")
_PLACEHOLDER = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


# --------------------------------------------------------------------------- #
# The comparison fails closed                                                  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "built, current, expected",
    [
        ("testnet", "testnet", True),
        ("mainnet", "mainnet", True),
        ("MAINNET", " mainnet ", True),
        ("testnet", "mainnet", False),
        ("mainnet", "testnet", False),
        (None, "testnet", False),        # unstamped preview
        ("", "mainnet", False),
        ("testnet", None, False),        # current network unknown
        (None, None, False),
        ("devnet", "devnet", False),     # junk on both sides is still not a match
        (True, "mainnet", False),        # the legacy ``pending_text_close_all = True`` flag
    ],
)
def test_same_network_is_true_only_for_two_equal_valid_networks(built, current, expected):
    assert same_network(built, current) is expected


# --------------------------------------------------------------------------- #
# callback_data tagging                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "data",
    [
        "pos:confirm_close_all",
        "pos:close:BTC",
        "portfolio:close_all_yes",
        "portfolio:cancel_all_yes",
        "portfolio:cancel_order:3",
        "portfolio:cancel_order:d:abcdef1234567890",
        "strategy:start:grid:BTC",
        "strategy:startok:vol:KBTC",
        "vault:deposit:confirm:100.0",
        "vault:withdraw:confirm:1.2345678901234567e-05",
        "portfolio:close_all_confirm",
        "portfolio:cancel_all_confirm",
        "pos:close_all",
        "trade:close_all",
        "copy:confirm",
        "exec_trade:pending",
    ],
)
@pytest.mark.parametrize("network", ["testnet", "mainnet"])
def test_bind_and_unbind_round_trip(data, network):
    bound = bind_cb(data, network)
    assert bound == f"{data}:{network}"
    assert unbind_cb(bound) == (data, network)


@pytest.mark.parametrize(
    "data",
    ["pos:confirm_close_all", "strategy:start:grid:BTC", "pos:close:TESTNETX", "mode:testnet_", "", "testnet"],
)
def test_unbind_leaves_an_untagged_callback_alone(data):
    assert unbind_cb(data) == (data, None)


@pytest.mark.parametrize("network", [None, "", "devnet", "Main net"])
def test_bind_refuses_anything_but_a_real_network(network):
    with pytest.raises(ValueError):
        bind_cb("pos:confirm_close_all", network)


def test_bind_refuses_callback_data_over_telegrams_64_byte_limit():
    assert len(bind_cb("x" * 56, "mainnet")) == 64  # exactly at the limit is fine
    with pytest.raises(ValueError):
        bind_cb("x" * 57, "testnet")  # one byte over is not


def test_the_longest_real_confirms_fit_in_64_bytes():
    """Worst cases that the renderers actually produce."""
    worst = [
        # float repr at its longest (the vault amounts are raw floats)
        vault_handler._deposit_confirm_card(-1.2345678901234567e-308, None, network="mainnet", nonce="0a1b2c3d"),
        vault_handler._withdraw_confirm_card(1.2345678901234567e-308, {}, network="testnet", nonce="0a1b2c3d"),
    ]
    callbacks = [btn.callback_data for _text, kb in worst for row in kb.inline_keyboard for btn in row]
    callbacks += [
        orders_view.cancel_callback_for({"digest": "0x" + "f" * 64}, 999, network="testnet"),
        orders_view.cancel_callback_for({}, 99_999, network="mainnet"),
    ]
    for data in callbacks:
        assert len(data.encode("utf-8")) <= 64, data


def _est():
    return estimate_vol_fees(
        margin_usd=100, target_volume_usd=10_000,
        taker_fee_rate=Decimal("0.0004"), builder_fee_rate=Decimal("0.0001"),
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda: keyboards.positions_kb([]),
        lambda: keyboards.close_product_kb(),
        lambda: keyboards.confirm_close_all_kb(),
        lambda: keyboards.strategy_action_kb("grid"),
        lambda: orders_view.cancel_callback_for({}, 0),
        lambda: orders_view.render_cancel_all_confirm(),
        lambda: portfolio_deck.render_close_all_confirm(),
        lambda: vault_handler._deposit_confirm_card(100.0, nonce="0a1b2c3d"),
        lambda: vault_handler._withdraw_confirm_card(1.0, {}, nonce="0a1b2c3d"),
        lambda: strategy_handler._vol_fee_quote_key(_est(), 0.0),
        lambda: keyboards.trade_confirm_kb(),
        lambda: keyboards.copy_confirm_kb(setup_id="0a1b2c3d"),
        lambda: portfolio_deck.portfolio_deck_kb(True, True),
    ],
    ids=[
        "positions_kb", "close_product_kb", "confirm_close_all_kb", "strategy_action_kb",
        "cancel_callback_for", "render_cancel_all_confirm", "render_close_all_confirm",
        "deposit_confirm_card", "withdraw_confirm_card", "vol_fee_quote_key",
        "trade_confirm_kb", "copy_confirm_kb", "portfolio_deck_kb",
    ],
)
def test_every_binding_builder_requires_the_network(build):
    """No default: a ``"mainnet"`` default is exactly how a card rendered on
    testnet ended up acting on mainnet."""
    with pytest.raises(TypeError):
        build()


def _callbacks(kb) -> list[str]:
    return [btn.callback_data for row in kb.inline_keyboard for btn in row]


def test_executing_buttons_are_tagged_with_the_network_they_were_rendered_on():
    kb = keyboards.positions_kb([{"product_name": "BTC-PERP"}], network="testnet")
    callbacks = _callbacks(kb)
    assert "pos:close:BTC:testnet" in callbacks
    # The opener carries the card's network too: the confirm it opens is bound
    # to it, never to the network current at the second tap.
    assert "pos:close_all:testnet" in callbacks
    assert "pos:close_all" not in callbacks
    assert _callbacks(keyboards.trade_confirm_kb(network="testnet"))[1] == "exec_trade:pending:testnet"
    assert _callbacks(keyboards.copy_confirm_kb(network="testnet", setup_id="0a1b2c3d"))[0] == "copy:confirm:0a1b2c3d:testnet"
    assert keyboards.confirm_close_all_kb(network="mainnet").inline_keyboard[0][0].callback_data == (
        "pos:confirm_close_all:mainnet"
    )
    start = keyboards.strategy_action_kb("grid", "BTC", ["BTC"], network="testnet").inline_keyboard[0][0]
    assert start.callback_data == "strategy:start:grid:BTC:testnet"
    _text, deposit = vault_handler._deposit_confirm_card(250.0, None, network="testnet", nonce="0a1b2c3d")
    assert deposit.inline_keyboard[0][0].callback_data == "vault:deposit:confirm:0a1b2c3d:testnet"


def _snapshot(network):
    snap = {
        "positions": [{"product_id": 2, "product_name": "BTC-PERP", "symbol": "BTC-PERP", "is_long": True,
                       "amount": "0.01", "avg_entry_price": "60000", "notional_value": "600", "est_pnl": "1"}],
        "open_orders": [{"product_id": 2, "product_name": "BTC-PERP", "side": "BUY", "amount": "0.01",
                         "price": "59000", "digest": "0x" + "ab" * 32}],
        "stats": {},
        "equity": {},
    }
    if network is not None:
        snap["network"] = network
    return snap


_BULK_OPENERS = ("portfolio:close_all_confirm", "portfolio:cancel_all_confirm")


@pytest.mark.parametrize("network", ["testnet", "mainnet"])
def test_portfolio_views_bind_their_bulk_openers_to_the_snapshot_network(network):
    """R1-BULK-OPENER-UNBOUND: every bulk opener carries the network of the
    view it sits on (the snapshot's), like the per-order cancels next to it."""
    snap = _snapshot(network)
    positions = _callbacks(positions_view.render_positions_view(snap)[1])
    assert f"portfolio:close_all_confirm:{network}" in positions
    assert f"portfolio:cancel_all_confirm:{network}" in positions
    assert f"portfolio:cancel_order:d:{'ab' * 8}:{network}" in positions
    orders = _callbacks(orders_view.render_orders_view(snap)[1])
    assert f"portfolio:cancel_all_confirm:{network}" in orders
    deck = _callbacks(portfolio_deck.render_portfolio_deck(snap)[1])
    assert f"portfolio:close_all_confirm:{network}" in deck
    for callbacks in (positions, orders, deck):
        assert not set(callbacks) & set(_BULK_OPENERS), "an untagged bulk opener was rendered"


@pytest.mark.parametrize("network", [None, "", "devnet"])
def test_portfolio_views_render_no_bound_button_for_an_unknown_network(network):
    """R1-FABRICATED-MAINNET-BINDING: a snapshot that cannot say which network
    it was read from gets no executing button and no opener, rather than
    buttons bound to a guessed ``"mainnet"``. The view itself still renders."""
    snap = _snapshot(network)
    for text, kb in (
        positions_view.render_positions_view(snap),
        orders_view.render_orders_view(snap),
        portfolio_deck.render_portfolio_deck(snap),
    ):
        assert "BTC-PERP" in text
        bound = [c for c in _callbacks(kb) if unbind_cb(c)[1] is not None or c.startswith(_BULK_OPENERS)]
        assert bound == [], bound
        assert not any(c.startswith("portfolio:cancel_order") for c in _callbacks(kb))
    assert portfolio_deck.portfolio_deck_kb(True, False, network=network).inline_keyboard  # still a deck


# --------------------------------------------------------------------------- #
# i18n of the refusal                                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("key", [STALE_TRADE_TEXT, STALE_ACTION_TEXT, STALE_UNKNOWN_TEXT, NETWORK_UNKNOWN_TEXT])
def test_refusal_strings_are_translated_in_every_language(key):
    entry = i18n._TEXTS.get(key)
    assert entry is not None, f"missing from i18n._TEXTS: {key!r}"
    assert set(entry) == set(_NON_EN)
    for lang, text in entry.items():
        assert text and text != key, lang
        assert set(_PLACEHOLDER.findall(text)) == set(_PLACEHOLDER.findall(key)), lang
        assert "⚠️" in text, lang


@pytest.mark.parametrize("lang", sorted(i18n.SUPPORTED_LANGS))
@pytest.mark.parametrize("notice", ["trade", "action"])
def test_refusal_names_both_networks_in_every_language(lang, notice):
    with i18n.language_context(lang):
        text = stale_preview_text("testnet", "mainnet", notice=notice)
    assert "TESTNET" in text and "MAINNET" in text, text
    assert "{" not in text and "}" not in text, text
    if lang == "en":
        assert "Nothing was sent" in text
    else:
        assert text != (STALE_TRADE_TEXT if notice == "trade" else STALE_ACTION_TEXT).format(
            built="TESTNET", current="MAINNET"
        ), f"{lang} fell back to English"


@pytest.mark.parametrize("lang", sorted(i18n.SUPPORTED_LANGS))
@pytest.mark.parametrize("built, current", [(None, "mainnet"), ("testnet", None), ("junk", "testnet")])
def test_refusal_without_a_known_network_says_out_of_date(lang, built, current):
    with i18n.language_context(lang):
        text = stale_preview_text(built, current, notice="trade")
    assert text == i18n.localize_text(STALE_UNKNOWN_TEXT, lang)


@pytest.mark.parametrize("lang", sorted(i18n.SUPPORTED_LANGS))
def test_unknown_network_notice_is_localized(lang):
    with i18n.language_context(lang):
        text = network_unknown_text()
    assert text == i18n.localize_text(NETWORK_UNKNOWN_TEXT, lang)
    assert "testnet" in text and "mainnet" in text, text
    if lang != "en":
        assert text != NETWORK_UNKNOWN_TEXT, f"{lang} fell back to English"


def test_refusal_text_needs_no_parse_mode():
    """Sent without a parse mode: it must carry no Markdown/HTML markup."""
    for key in (STALE_TRADE_TEXT, STALE_ACTION_TEXT, STALE_UNKNOWN_TEXT, NETWORK_UNKNOWN_TEXT):
        for text in [key, *i18n._TEXTS[key].values()]:
            assert not any(ch in text for ch in "*_`\\<>"), text


# --------------------------------------------------------------------------- #
# The switch-time clean-up                                                     #
# --------------------------------------------------------------------------- #
class _Ctx:
    def __init__(self) -> None:
        self.user_data: dict = {}


def _patch_persisted(monkeypatch) -> tuple[list, list]:
    """Record the bot_state clearers and the pool they run on."""
    cleared: list = []
    pooled: list = []
    for name in (
        "clear_strategy_pending_input",
        "clear_text_trade_pending",
        "clear_text_close_all_pending",
        "clear_wallet_pending_flow",
    ):
        monkeypatch.setattr(state_reset, name, lambda uid, _n=name: cleared.append((_n, uid)))

    async def _db_pool(fn, *args, **kwargs):
        pooled.append(fn.__name__)
        return fn(*args, **kwargs)

    monkeypatch.setattr(state_reset, "run_blocking_db", _db_pool)
    return cleared, pooled


def test_switch_clean_up_drops_every_preview_and_keeps_live_guards(monkeypatch):
    cleared, pooled = _patch_persisted(monkeypatch)
    ctx = _Ctx()
    for key in state_reset._TRANSIENT_USER_DATA_KEYS + state_reset._NETWORK_SWITCH_EXTRA_KEYS:
        ctx.user_data[key] = {"network": "testnet"}
    ctx.user_data["vault_op_inflight"] = "deposit"   # a mint still in flight
    ctx.user_data[home_card.HOME_CARD_KEY] = {"message_id": 7}  # view state, not a preview

    asyncio.run(state_reset.clear_state_after_network_switch(ctx, 42))

    assert ctx.user_data == {"vault_op_inflight": "deposit", home_card.HOME_CARD_KEY: {"message_id": 7}}
    assert "trade_card_session" in state_reset._NETWORK_SWITCH_EXTRA_KEYS
    assert "vol_fee_quote" in state_reset._NETWORK_SWITCH_EXTRA_KEYS
    assert sorted(name for name, _uid in cleared) == [
        "clear_strategy_pending_input",
        "clear_text_close_all_pending",
        "clear_text_trade_pending",
        "clear_wallet_pending_flow",
    ]
    assert {uid for _name, uid in cleared} == {42}
    assert pooled == ["_clear_persisted_pending"], "the bot_state deletes must run on the DB pool, not the loop"


def test_switch_clean_up_without_a_context_still_clears_bot_state(monkeypatch):
    cleared, _pooled = _patch_persisted(monkeypatch)
    asyncio.run(state_reset.clear_state_after_network_switch(None, 42))
    assert len(cleared) == 4


def test_one_failing_clearer_does_not_stop_the_others(monkeypatch):
    cleared, _pooled = _patch_persisted(monkeypatch)

    def _boom(_uid):
        raise RuntimeError("db down")

    monkeypatch.setattr(state_reset, "clear_text_trade_pending", _boom)
    asyncio.run(state_reset.clear_state_after_network_switch(_Ctx(), 42))
    assert sorted(name for name, _uid in cleared) == [
        "clear_strategy_pending_input",
        "clear_text_close_all_pending",
        "clear_wallet_pending_flow",
    ]


def test_navigation_clean_up_is_unchanged(monkeypatch):
    """``clear_pending_user_state`` (every nav tap) keeps its old contract: the
    trade card and the Volume consent survive navigation."""
    cleared, _pooled = _patch_persisted(monkeypatch)
    ctx = _Ctx()
    ctx.user_data.update({"trade_card_session": {"x": 1}, "vol_fee_quote": ("q",), "pending_trade": {"x": 1}})
    state_reset.clear_pending_user_state(ctx, 42)
    assert ctx.user_data == {"trade_card_session": {"x": 1}, "vol_fee_quote": ("q",)}
    assert len(cleared) == 4
    cleared.clear()
    state_reset.clear_pending_user_state(None, 42)
    assert cleared == []


# --------------------------------------------------------------------------- #
# Desk: already bound by construction (per-network plan tables)                #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("current", ["testnet", "mainnet"], ids=["same_network", "cross_network"])
def test_desk_draft_is_armed_only_on_its_own_network(monkeypatch, current):
    """Desk drafts live in ``desk_plans_<network>`` and the confirm looks the
    plan up in the CURRENT network's table, so a testnet draft confirmed after
    the switch is simply not found. Lock that in (with a same-network control
    that must arm, so the check can never pass vacuously)."""
    plan = ExecutionPlan(algo="twap", market="spot", product="ETH", side="buy",
                         size_quote=500.0, duration_minutes=60, interval_seconds=30)
    tables = {
        "testnet": {plan.plan_id: {"row_id": 1, "user_id": 42, "plan_id": plan.plan_id,
                                    "status": ST_DRAFT, "plan": plan, "state": {}}},
        "mainnet": {},
    }
    confirmed: list = []
    edits: list = []

    async def _edit(_query, text, **_kw):
        edits.append(str(text))

    monkeypatch.setattr(desk_handler, "_edit_loc", _edit)
    monkeypatch.setattr(desk_handler, "_network_of", lambda _tid: current)
    monkeypatch.setattr(desk_handler, "is_trading_paused", lambda: False)
    monkeypatch.setattr(desk_handler.desk_store, "get_plan", lambda pid, net: tables[net].get(pid))
    monkeypatch.setattr(desk_handler.desk_store, "count_confirmed_today", lambda *_a: 0)
    monkeypatch.setattr(desk_handler.desk_store, "confirm_plan", lambda *a: confirmed.append(a) or True)

    asyncio.run(desk_handler.handle_desk_callback(object(), f"desk:confirm:{plan.plan_id}", 42, None))

    if current == "testnet":
        assert [(a[0], a[2]) for a in confirmed] == [(plan.plan_id, "testnet")]
    else:
        assert confirmed == [], "a testnet draft was armed on mainnet"
        assert edits and "gone" in edits[-1]
