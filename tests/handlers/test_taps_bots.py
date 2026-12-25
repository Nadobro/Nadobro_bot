"""The Volume and Delta Neutral pages: every button, typed value, start and stop."""
from __future__ import annotations

import pytest

from tests.handlers.taps_rig import UID, rig, swap  # noqa: F401 - rig is a fixture

BOTS = ("vol", "dn")
NAME = {"vol": "Volume", "dn": "Delta Neutral"}
COIN = {"vol": "KBTC", "dn": "BTC"}


@pytest.fixture
def ready(rig):  # noqa: F811
    """Settings that may start: sizes Nado takes as they are."""
    rig.save("vol", session_margin_usd=200.0, target_volume_usd=10000.0, sl_pct=5.0, tp_pct=50.0)
    rig.save("dn", fixed_margin_usd=200.0, dn_hold_seconds=3600, dn_cycles=1, sl_pct=0.0, tp_pct=0.0)
    return rig


def _start_button(rig, bot):  # noqa: F811
    rig.tap(f"x:{bot}:review")
    return rig.button(f"x:{bot}:go:")


# ── the pages ───────────────────────────────────────────────────

def test_the_list_of_other_bots_from_a_button_and_from_the_old_reply_keyboard(rig):  # noqa: F811
    assert "What do you want it to do?" in rig.tap("nav:strategy_hub")
    assert "What do you want it to do?" in rig.say("🧠 Strategy Lab")
    assert {"strategy:preview:vol", "strategy:preview:dn", "copy:hub"} <= set(rig.buttons.values())


OLD = {
    "strategy:preview:{s}": "", "strategy:config:{s}": "", "strategy:config_section:{s}:risk": "",
    "strategy:config_section:{s}:setup": "", "strategy:preset:{s}:tiny": "", "strategy:activate:{s}": "",
    "strategy:custom:{s}:0": "?", "strategy:pair:{s}:NOPE": "?", "strategy:pair:{s}": "",
    "strategy:input:{s}:sl_pct": "stop", "strategy:input:{s}:tp_pct": "take profit",
    "strategy:input:{s}:notional_usd": "?", "strategy:input:{s}:levels": "", "strategy:set:{s}:levels:4": "",
    "strategy:set:{s}:sl_pct:nan": "stop", "strategy:set:{s}:sl_pct": "", "strategy:set_text:{s}:vol_direction:short": "",
    "strategy:start:{s}": "", "strategy:startok:{s}": "",
}


@pytest.mark.parametrize("bot", BOTS)
@pytest.mark.parametrize("data", OLD)
def test_an_old_button_opens_a_page_and_changes_nothing(ready, bot, data):
    before = ready.conf(bot)
    text = ready.tap(data.format(s=bot))
    assert NAME[bot] in text or OLD[data] in text.lower()
    assert "error" not in text.lower() and "Unknown" not in text
    assert ready.conf(bot) == before and not ready.started and not ready.stopped


@pytest.mark.parametrize("bot, data", [
    ("vol", "strategy:start:vol:KBTC"), ("vol", "strategy:start:vol:KBTC:long:mainnet"),
    ("vol", "strategy:startok:vol:KBTC:mainnet"), ("vol", "strategy:startok:vol:KBTC:testnet"),
    ("vol", "strategy:start:vol:GONE:mainnet"), ("dn", "strategy:start:dn:BTC"), ("dn", "strategy:start:dn:BTC:mainnet"),
    ("dn", "strategy:start:dn:BTC:testnet")])
def test_an_old_start_button_draws_the_review_and_starts_nothing(ready, bot, data):
    ready.tap(data)
    assert not ready.started
    assert ready.button(f"x:{bot}:go:m:{COIN[bot]}:")


def test_other_old_buttons_of_the_two_bots(ready):
    assert "Which coin" in ready.tap("strategy:funding:dn") and "+0.03%" in ready.text
    ready.tap("strategy:pair:dn:ETH")
    assert "ETH" in ready.text and ready.ctx.user_data["strategy_pair:dn"] == "ETH"
    ready.tap("strategy:volmarket:vol:perp")
    assert "BTC spot" in ready.text
    ready.tap("strategy:set:vol:session_margin_usd:250")
    ready.tap("strategy:set:dn:sl_pct:5")
    ready.tap("strategy:set_text:vol:vol_execution_algo:taker")
    assert ready.conf("vol")["session_margin_usd"] == 250 and ready.conf("dn")["sl_pct"] == 5
    assert ready.conf("vol")["vol_execution_algo"] == "taker"
    assert "Stop loss: $10" in ready.tap("strategy:preview:dn") or "Stop loss: $10" in ready.buttons


@pytest.mark.parametrize("bot", BOTS)
def test_unreadable_settings_are_never_shown_as_defaults(ready, monkeypatch, bot):
    def fails(*_a, **_k):
        raise RuntimeError("database")

    monkeypatch.setattr(ready.bots, "get_user_settings", fails)
    for data in (f"strategy:preview:{bot}", f"x:{bot}:review", f"x:{bot}:sl", f"x:{bot}:sl:5", f"x:{bot}:go:m:{COIN[bot]}:1"):
        ready.tap(data)
        assert "$" not in ready.text and not ready.started


@pytest.mark.parametrize("bot", BOTS)
def test_no_price_is_loading_and_cannot_be_agreed_to(ready, bot):
    ready.nado_down = True
    assert "loading" in ready.tap(f"strategy:preview:{bot}").lower()
    ready.tap(f"x:{bot}:review")
    assert "loading" in ready.text.lower() and "$0.00" not in ready.text
    assert not any(d.startswith(f"x:{bot}:go") for d in ready.buttons.values())


@pytest.mark.parametrize("bot", BOTS)
def test_a_tap_does_not_wait_for_nado(ready, bot):
    """The first page comes from memory; what Nado says is drawn over it."""
    ready.cold = True
    ready.tap(f"strategy:preview:{bot}")
    assert ready.reads[0] is True and False in ready.reads
    assert "loading" in ready.pages[0][0].lower() and "loading" not in ready.pages[-1][0].lower()


# ── values ──────────────────────────────────────────────────────

@pytest.mark.parametrize("bot, page, text, key, saved", [
    ("vol", "strategy:input:vol:session_margin_usd", "250", "session_margin_usd", 250),
    ("vol", "strategy:input:vol:session_margin_usd", "$1,000", "session_margin_usd", None),
    ("vol", "strategy:input:vol:target_volume_usd", "25,000", "target_volume_usd", 25000),
    ("vol", "x:vol:sl", "10", "sl_pct", 5), ("vol", "x:vol:sl", "7%", "sl_pct", 7), ("vol", "x:vol:sl", "0", "sl_pct", None),
    ("vol", "x:vol:tp", "$100", "tp_pct", 50), ("vol", "x:vol:tp", "0", "tp_pct", 0),
    ("dn", "strategy:input:dn:fixed_margin_usd", "300 usd", "fixed_margin_usd", 300),
    ("dn", "x:dn:time", "2h", "dn_hold_seconds", 7200), ("dn", "x:dn:time", "200", "dn_hold_seconds", None),
    ("dn", "strategy:input:dn:dn_cycles", "5", "dn_cycles", 5), ("dn", "strategy:input:dn:dn_cycles", "2.5", "dn_cycles", None),
    ("dn", "x:dn:sl", "10", "sl_pct", 5), ("dn", "x:dn:tp", "50%", "tp_pct", 50), ("dn", "x:dn:sl", "0", "sl_pct", 0)])
def test_a_typed_value(ready, bot, page, text, key, saved):
    before = ready.conf(bot)[key]
    asked = ready.tap(page)
    ready.say(text)
    assert ready.conf(bot)[key] == pytest.approx(before if saved is None else saved)
    assert not ready.chat
    assert (ready.text == asked) is (saved is None), "a value that does not fit is asked for again"


def test_text_that_is_no_answer_goes_on_to_the_chat(ready):
    ready.tap("x:vol:sl")
    ready.say("how do stop losses work?")
    assert ready.chat == ["how do stop losses work?"] and ready.conf("vol")["sl_pct"] == 5
    ready.tap("nav:strategy_hub")
    ready.say("7%")
    assert ready.conf("vol")["sl_pct"] == 5, "the next tap has closed the page"


def test_a_typed_value_never_lands_on_the_other_network(ready):
    ready.tap("x:vol:sl")
    ready.network = "testnet"
    ready.say("7%")
    ready.network = "mainnet"
    assert ready.conf("vol")["sl_pct"] == 5


@pytest.mark.parametrize("lang", ["zh", "fr", "ar", "ru", "ko"])
def test_the_pages_in_every_language(ready, lang):
    ready.lang = lang
    for bot in BOTS:
        size = {"vol": "session_margin_usd", "dn": "fixed_margin_usd"}[bot]
        for data in (f"strategy:preview:{bot}", f"x:{bot}:review", f"x:{bot}:sl", f"x:{bot}:tp", f"x:{bot}:time",
                     f"strategy:input:{bot}:{size}", "strategy:input:dn:dn_cycles", f"strategy:custom:{bot}:0"):
            text = ready.tap(data)
            assert text and "{" not in text and "**" not in text
        ready.run(bot, COIN[bot])
        for data in (f"strategy:preview:{bot}", f"x:{bot}:sl", f"x:{bot}:tp", f"x:{bot}:stop:m:7"):
            text = ready.tap(data)
            assert text and "{" not in text and "**" not in text
        ready.state = {}


# ── the start ───────────────────────────────────────────────────

@pytest.mark.parametrize("bot", BOTS)
def test_the_green_button_starts_what_it_showed_once(ready, bot):
    go = _start_button(ready, bot)
    ready.tap(go, go)
    ready.tap(go)
    (args, given), = ready.started
    assert args == (UID,)
    assert (given["strategy"], given["product"], given["network"]) == (bot, COIN[bot], "mainnet")
    assert given["settings"] == ready.ss.get_strategy_settings(UID, bot)[1], "or the start refuses it"
    assert given["leverage"] == 1.0, "a default of 5x is no reason to refuse a hedge that runs at 1x"
    assert "Stop bot" in " ".join(ready.buttons), "the running bot is on the screen"


def test_the_costs_of_the_setup_the_review_and_the_agreement_are_one_number(ready):
    ready.tap("strategy:preview:vol")
    assert "$1.80 to $5.50" in ready.text
    go = _start_button(ready, "vol")
    assert "$1.80 to $5.50" in ready.text and "Stop loss  −$10.00" in ready.text and "+$100.00" in ready.text
    ready.tap(go)
    agreed = ready.conf("vol")
    assert (agreed["vol_fee_ack_waiting_usd"], agreed["vol_fee_ack_estimate_usd"]) == (1.8, 5.5)
    assert agreed["vol_fee_ack_nadobro_usd"] == 1 and agreed["vol_fee_ack_rate_bp"] == pytest.approx(5.5)
    assert (agreed["vol_fee_ack_margin_usd"], agreed["vol_fee_ack_volume_usd"]) == (200, 10000)


@pytest.mark.parametrize("bot, change", [
    ("vol", {"session_margin_usd": 100.0}), ("vol", {"target_volume_usd": 5000.0}), ("vol", {"sl_pct": 10.0}),
    ("vol", {"tp_pct": 0.0}), ("vol", {"vol_execution_algo": "taker"}), ("dn", {"fixed_margin_usd": 300.0}),
    ("dn", {"dn_hold_seconds": 7200}), ("dn", {"dn_cycles": 5}), ("dn", {"sl_pct": 5.0}), ("dn", {"tp_pct": 5.0})])
def test_a_start_with_other_values_than_the_saved_ones_shows_the_review_again(ready, bot, change):
    go = _start_button(ready, bot)
    ready.save(bot, **change)
    ready.tap(go)
    assert not ready.started and ready.button(f"x:{bot}:go:") != go
    ready.tap(ready.button(f"x:{bot}:go:"))
    assert len(ready.started) == 1


@pytest.mark.parametrize("bot", BOTS)
def test_a_start_for_another_coin_or_network_shows_the_review_again(ready, bot):
    go = _start_button(ready, bot)
    ready.ctx.user_data[f"strategy_pair:{bot}"] = {"vol": "WETH", "dn": "ETH"}[bot]
    ready.tap(go)
    assert not ready.started
    ready.network = "testnet"
    ready.tap(go)
    assert not ready.started and "Testnet" in ready.text
    ready.tap(f"x:{bot}:go", f"x:{bot}:go:m", f"x:{bot}:go:z:BTC:1:2:3")
    assert not ready.started


@pytest.mark.parametrize("bot", BOTS)
def test_a_switch_of_the_network_during_the_checks_starts_nothing(ready, monkeypatch, bot):
    go, read = _start_button(ready, bot), ready.bots._read_saved

    def switched(*args):
        ready.network = "testnet"
        ready.save(bot, **mainnet)
        return read(*args)

    mainnet = ready.conf(bot)
    monkeypatch.setattr(ready.bots, "_read_saved", switched)
    ready.tap(go)
    assert not ready.started and "Testnet" in ready.text


@pytest.mark.parametrize("bot", BOTS)
def test_the_start_gets_the_settings_of_the_card_when_another_tap_changes_them(ready, monkeypatch, bot):
    """The start compares them with the saved ones (tests/strategy/test_market_maker_start.py) and refuses."""
    go, shown = _start_button(ready, bot), ready.conf(bot)["sl_pct"]

    def meanwhile(*_a, **_k):
        ready.save(bot, sl_pct=80.0)        # the other tap, after the last look at the settings
        return True, ""

    monkeypatch.setattr(ready.bots, "ensure_active_wallet_ready", meanwhile)
    ready.tap(go)
    (_args, given), = ready.started
    assert given["settings"]["sl_pct"] == shown and given["settings"] != ready.conf(bot)


@pytest.mark.parametrize("bot", BOTS)
def test_clearly_worse_costs_are_shown_before_the_start(ready, bot):
    go = _start_button(ready, bot)
    ready.price = {"bid": 99000.0, "ask": 101000.0, "mid": 100000.0}
    ready.tap(go)
    assert not ready.started and ready.button(f"x:{bot}:go:") != go


@pytest.mark.parametrize("ask", [100015.0, 100001.0])         # now $5.75 and $5.05
def test_the_agreement_keeps_the_cost_that_was_on_the_card(ready, ask):
    go = _start_button(ready, "vol")
    ready.price = {"bid": 200000.0 - ask, "ask": ask, "mid": 100000.0}
    ready.tap(go)
    agreed = ready.conf("vol")
    assert len(ready.started) == 1 and agreed["vol_fee_ack_estimate_usd"] == 5.5
    assert agreed["vol_fee_ack_rate_bp"] == pytest.approx(5.5)


@pytest.mark.parametrize("bot, page", [("vol", "strategy:input:vol:session_margin_usd"), ("vol", "strategy:input:vol:target_volume_usd"),
                                       ("dn", "strategy:input:dn:fixed_margin_usd")])
def test_a_typed_amount_with_many_decimals_runs_as_it_is_shown(ready, bot, page):
    ready.tap(page)
    ready.say("333.123456789")
    assert ready.conf(bot)[page.rsplit(":", 1)[1]] == 333.12
    ready.save(bot, **{page.rsplit(":", 1)[1]: 333.123456789})      # saved before amounts were rounded
    ready.tap(_start_button(ready, bot))
    assert len(ready.started) == 1


def test_the_list_of_coins_never_reads_the_catalog_on_the_event_loop(ready, monkeypatch):
    import asyncio

    from src.nadobro.venue import product_catalog

    def reads(*_a, **_k):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return 100.0

    swap(monkeypatch, product_catalog, "get_spot_min_notional_usd", reads)
    assert "Which coin" in ready.tap("strategy:custom:vol:0")


@pytest.mark.parametrize("bot", BOTS)
def test_nothing_starts_while_nado_is_silent(ready, bot):
    go = _start_button(ready, bot)
    ready.nado_down = True
    ready.tap(go)
    assert not ready.started and "not answer" in ready.text
    ready.nado_down = False
    ready.tap(go)
    assert len(ready.started) == 1, "the button is good again"


@pytest.mark.parametrize("answer", [(False, "Not enough USDT0."), RuntimeError("boom")])
def test_a_failed_start_is_said_and_can_be_tried_again(ready, answer):
    go = _start_button(ready, "vol")
    ready.start_answer = answer
    ready.tap(go)
    assert "Volume" in ready.text and not any("stop" in b.lower() for b in ready.buttons)
    if isinstance(answer, tuple):
        assert "Not enough USDT0." in ready.text
    ready.start_answer = (True, "")
    ready.tap(go)
    assert len(ready.started) == 2


@pytest.mark.parametrize("left, says", [("run", "Stop bot"), ("orders", "Check again"), ("nothing", "Change")])
def test_what_a_failed_start_has_left_is_never_called_nothing(ready, monkeypatch, left, says):
    go = _start_button(ready, "vol")

    def fails(*_a, **_k):
        ready.started.append(1)
        if left != "nothing":
            ready.run("vol", running=left == "run")
        if left == "orders":
            monkeypatch.setattr(ready.runs.pending_cleanup, "list_entries", lambda *_a: [("key", {"run_id": "7"})])
        raise RuntimeError("boom")

    monkeypatch.setattr(ready.runs.bot_runtime, "start_user_bot", fails)
    ready.tap(go)
    assert says in ready.buttons and ("Nothing was started" in ready.text) is (left == "nothing")


def test_what_keeps_a_bot_from_starting(ready):
    go = _start_button(ready, "vol")
    ready.wallet = (False, "Your trading key was removed.")
    assert "Your trading key was removed." in ready.tap(go)
    ready.wallet, ready.onboarded = (True, ""), False
    ready.tap(go)
    ready.onboarded = True
    ready.run("dn", "BTC")
    assert "Delta Neutral" in ready.tap(go)
    assert not ready.started
    ready.run("vol")
    ready.tap(go)
    assert not ready.started and "Stop bot" in " ".join(ready.buttons)


# ── while it runs ───────────────────────────────────────────────

def test_the_stop_loss_of_a_running_bot_is_of_the_margin_it_started_with(ready):
    ready.run("vol")                          # started with $100; $200 is saved for the next one
    ready.tap("strategy:preview:vol")
    assert "Stop loss: $5" in ready.buttons and "Take profit: $50" in ready.buttons
    ready.tap("x:vol:sl")
    ready.say("20")
    assert ready.conf("vol")["sl_pct"] == 20 and "Stop loss: $20" in ready.buttons
    ready.tap("x:vol:tp:0")
    assert ready.conf("vol")["tp_pct"] == 0 and "Take profit: Off" in ready.buttons
    ready.tap("strategy:set:vol:session_margin_usd:500")
    assert ready.conf("vol")["session_margin_usd"] == 200 and "Stop bot" in " ".join(ready.buttons)


def test_a_run_from_before_the_margin_was_recorded_shows_the_dollars_it_is_stopped_at(ready):
    ready.run("vol", run_margin_usd=None, session_margin_usd=300.0)
    ready.tap("strategy:preview:vol")
    assert "Stop loss: $15" in ready.buttons


@pytest.mark.parametrize("bot", BOTS)
def test_the_running_bot_shows_unknown_figures_as_loading(ready, bot):
    ready.run(bot, COIN[bot])
    ready.nado_down = True
    ready.tap(f"strategy:preview:{bot}")
    assert "loading" in ready.text.lower() and "$0.00" not in ready.text
    ready.nado_down = False
    ready.tap(f"strategy:preview:{bot}")
    assert {"vol": "1.25", "dn": "0.75"}[bot] in ready.text


@pytest.mark.parametrize("bot", BOTS)
def test_a_stop_runs_once_and_ends_with_its_pnl_card(ready, monkeypatch, bot):
    from src.nadobro.portfolio import pnl_card_type_b

    monkeypatch.setattr(ready.runs, "_totals", lambda r: {
        "fills": 4, "funding": 0.5, "card": {"pnl": 3.0, "net_fees": 1.0, "volume": 4000.0}})
    monkeypatch.setattr(pnl_card_type_b, "generate_type_b_card", lambda _data: b"png")
    ready.run(bot, COIN[bot])
    ready.tap(f"x:{bot}:stop:m:7")
    assert not ready.stopped
    ok = ready.button(f"x:{bot}:stopok:")
    ready.tap(ok, ok)
    assert ready.stopped == 1 and ready.photos == 1
    assert {"vol": "+$2.00", "dn": "+$3.00"}[bot] in ready.text


def test_a_stop_is_good_for_its_own_run_however_old_its_figures_are(ready):
    ready.run("vol")
    ready.nado_down = True
    for other in ("x:vol:stopok:m:6", "x:vol:stopok:t:7"):
        ready.tap(other)
        assert ready.stopped == 0 and ready.button("x:vol:stopok:m:7")
    ready.tap("x:vol:stopok:m:7")
    assert ready.stopped == 1


@pytest.mark.parametrize("answer", [(False, "timeout"), RuntimeError("boom")])
def test_a_stop_that_nado_did_not_confirm_never_says_stopped(ready, answer):
    ready.run("vol")
    ready.stop_answer = answer
    ready.tap("x:vol:stopok:m:7")
    assert "not confirm" in ready.text.lower() or "could not" in ready.text.lower()
    assert ready.photos == 0


@pytest.mark.parametrize("position_left", [False, True])
def test_the_red_button_tries_an_unfinished_stop_again(ready, monkeypatch, position_left):
    """The first stop ended the run, and Nado did not confirm its cleanup."""
    entries = [("key", {"run_id": "7"})]

    def again(*_a):
        ready.stopped += 1
        entries.clear()
        return False, "No running strategy bot found."

    monkeypatch.setattr(ready.runs.pending_cleanup, "list_entries", lambda *_a: list(entries))
    monkeypatch.setattr(ready.runs.bot_runtime, "stop_user_bot", again)
    monkeypatch.setattr(ready.runs, "_totals", lambda r: None if position_left else {
        "fills": 0, "funding": 0.0, "card": {}})
    ready.run("vol", running=False)
    ready.tap("x:vol:stopok:m:6")
    assert ready.stopped == 0
    ready.tap("x:vol:stopok:m:7")
    assert ready.stopped == 1
    assert ("Coins sold  not confirmed" in ready.text) is position_left, ready.text
    ready.tap("x:vol:stopok:m:7")
    assert ready.stopped == 1, "nothing is left to stop"


def test_the_side_that_is_left_of_delta_neutral(ready):
    ready.run("dn", "BTC")
    ready.stop_answer = (False, "timeout")
    ready.hedge = {**ready.hedge, "legs": [(0.0, 0.0), (-0.002, -200.0)]}
    ready.tap("x:dn:stopok:m:7")
    assert "0.002" in ready.text and any(d.startswith("x:dn:close:m:BTC:short") for d in ready.buttons.values())


def test_a_run_that_traded_nothing_and_one_that_ended_meanwhile(ready, monkeypatch):
    monkeypatch.setattr(ready.runs, "_totals", lambda r: {"fills": 0, "funding": 0.0, "card": {}})
    ready.run("vol")
    ready.tap("x:vol:stopok:m:7")
    assert ready.stopped == 1 and ready.photos == 0 and "BTC" in ready.text
    ready.tap("x:vol:stop:m:7")
    assert "What do you want it to do?" in ready.text
    ready.tap("x:vol:stopok:m:7")
    assert ready.stopped == 1


def test_a_card_that_is_read_behind_a_tap_never_covers_the_next_page(ready, monkeypatch):
    from src.nadobro.handlers import callbacks

    def gone_on(*_a, **_k):
        callbacks._CB_SEQ[UID] += 1       # the next tap
        return {"net_base": 0, "session_pnl_net": 1.0, "volume": 1.0}

    monkeypatch.setattr(ready.runs.live_session, "get_live_session_snapshot", gone_on)
    ready.run("vol")
    ready.tap("strategy:preview:vol")
    assert len(ready.pages) == 1


def test_the_limits_of_the_order_size_are_the_ones_of_the_engine():
    from src.nadobro.handlers.taps.bots import LIMITS
    from src.nadobro.quant.vol_fee_estimator import MAX_MARGIN_USD, MIN_MARGIN_USD

    assert LIMITS["vol", "session_margin_usd"] == (MIN_MARGIN_USD, MAX_MARGIN_USD)
