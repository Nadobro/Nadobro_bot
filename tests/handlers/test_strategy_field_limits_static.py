"""Every setting a Volume or Delta Neutral button offers can be saved, and every one the
user can type has bounds. A button whose field had none was a dead button once
(AUDIT-MM-2026-07-14 #1)."""
import pytest

from src.nadobro.handlers import strategy_handler as sh


@pytest.mark.parametrize("sid", ["vol", "dn"])
def test_every_offered_setting_has_bounds_that_take_it(sid):
    assert set(sh._QUESTIONS[sid]) <= set(sh._LIMITS[sid])
    offered = [b.callback_data.split(":") for section, _label in sh._strategy_config_sections(sid)
               for row in sh._strategy_config_section_kb(sid, section).inline_keyboard for b in row]
    values = [(p[3], float(p[4])) for p in offered if p[1] == "set"]
    assert values and {p[3] for p in offered if p[1] == "input"} <= set(sh._QUESTIONS[sid])
    for field, value in values:
        low, high = sh._LIMITS[sid][field]
        assert low <= value <= high or sh._zero_turns_it_off(sid, field, value), (field, value)


# ── VOL-DIRECTION-TAB (reported 2026-07-28, resolved round 3) ───
# The Direction tab originally rendered the TP/SL keyboard (it ignored `section`).
# Wiring it up exposed the deeper problem: vol is spot-only and bot_runtime
# FORCE-SETS vol_direction="long" for a spot market, so a SHORT the user picked
# could never be honoured — the card would have claimed SHORT while every run
# bought spot. The tab is removed until a vol market exists that can run short.

def _vol_kb(section):
    from src.nadobro.handlers.strategy_handler import _strategy_config_section_kb
    return _strategy_config_section_kb("vol", section)


def _callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def test_vol_offers_no_direction_tab():
    from src.nadobro.handlers.strategy_handler import _strategy_config_sections
    keys = [k for k, _label in _strategy_config_sections("vol")]
    assert "direction" not in keys, (
        "the Direction tab is back, but bot_runtime still forces spot vol to long "
        "— the card would claim a side the engine ignores"
    )
    assert "risk" in keys


def test_vol_exposes_no_direction_control_anywhere():
    from src.nadobro.handlers.strategy_handler import _strategy_config_sections
    for section, _label in _strategy_config_sections("vol"):
        for cb in _callbacks(_vol_kb(section)):
            assert "vol_direction" not in cb, cb


def test_vol_default_section_is_reachable_and_has_the_real_controls():
    from src.nadobro.handlers.strategy_handler import _strategy_config_sections
    default = _strategy_config_sections("vol")[0][0]
    cbs = " ".join(_callbacks(_vol_kb(default)))
    for field in ("tp_pct", "sl_pct", "session_margin_usd", "target_volume_usd"):
        assert field in cbs, f"{field} unreachable from the default vol tab"


def test_every_vol_field_routes_to_an_existing_section():
    from src.nadobro.handlers.strategy_handler import (
        _strategy_section_for_field, _strategy_config_sections)
    keys = [k for k, _l in _strategy_config_sections("vol")]
    for field in ("tp_pct", "sl_pct", "session_margin_usd", "target_volume_usd",
                  "vol_direction"):
        assert _strategy_section_for_field("vol", field) in keys, field


# ── SPOT-EXIT-GUARANTEE on the UI ───────────────────────────────
# engine_runtime raises a DN/Vol spot leg to min_notional x 1.15 so its EXIT can
# still clear the venue floor (kBTC $100 vs a ~$99 leg, prod 2026-07-28). The
# cards must not keep claiming the smaller number the user typed — that is real
# capital they did not ask for.

_KBTC_ROW = {"id": 1, "base": "KBTC", "symbol": "KBTC", "underlying_key": "BTC",
             "min_size_x18": "100000000000000000000"}     # $100, the live value


def _warm_spot_cache(monkeypatch):
    from src.nadobro.venue import product_catalog as pc
    monkeypatch.setitem(pc._spot_catalog_cache, "mainnet",
                        {"ts": 9e18, "data": {"spots": {"KBTC": _KBTC_ROW}}})


def test_leg_size_shows_the_effective_size_when_the_floor_raises_it(monkeypatch):
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    out = _leg_size_display(100.0, "BTC", "mainnet")
    assert "$100" in out and "$115" in out, out
    assert "floor" in out


def test_leg_size_is_plain_when_the_user_is_already_above_the_floor(monkeypatch):
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    assert _leg_size_display(500.0, "BTC", "mainnet") == "$500"


def test_leg_size_never_blocks_the_tap_on_a_cache_miss(monkeypatch):
    """Click-path rule: serve cached or nothing. A cold catalog must NOT fetch."""
    from src.nadobro.venue import product_catalog as pc
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    monkeypatch.setattr(pc, "_spot_catalog_cache", {})

    def _boom(*a, **k):
        raise AssertionError("the card fetched the catalog — this hangs the tap")

    monkeypatch.setattr(pc, "_build_dynamic_spot_catalog", _boom)
    monkeypatch.setattr(pc, "get_spot_catalog", _boom)
    assert _leg_size_display(100.0, "BTC", "mainnet") == "$100"


def test_leg_size_is_plain_without_a_product(monkeypatch):
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    assert _leg_size_display(100.0, "", "mainnet") == "$100"
    assert _leg_size_display(100.0, None, "mainnet") == "$100"


def test_leg_size_survives_a_broken_catalog_row(monkeypatch):
    from src.nadobro.venue import product_catalog as pc
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    monkeypatch.setitem(pc._spot_catalog_cache, "mainnet",
                        {"ts": 9e18, "data": {"spots": {"KBTC": {
                            "base": "KBTC", "min_size_x18": "not-a-number"}}}})
    assert _leg_size_display(100.0, "BTC", "mainnet") == "$100"


def test_the_dn_core_card_shows_the_effective_leg(monkeypatch):
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _strategy_config_section_text
    line = [l for l in _strategy_config_section_text(
        "dn", {"product": "BTC", "fixed_margin_usd": 100.0}, "mainnet", "setup"
    ).split("\n") if "per leg" in l][0]
    assert "$115" in line, line


def test_the_vol_card_shows_the_effective_margin(monkeypatch):
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _strategy_config_section_text
    line = [l for l in _strategy_config_section_text(
        "vol", {"product": "BTC", "session_margin_usd": 100.0}, "mainnet", "risk"
    ).split("\n") if "Margin per cycle" in l][0]
    assert "$115" in line, line


def test_the_effective_size_string_is_markdownv2_safe(monkeypatch):
    """Unescaped ( ) or . in MarkdownV2 makes Telegram reject the whole message."""
    _warm_spot_cache(monkeypatch)
    from src.nadobro.handlers.strategy_handler import _leg_size_display
    out = _leg_size_display(100.0, "BTC", "mainnet")
    # every literal paren must be backslash-escaped
    for i, ch in enumerate(out):
        if ch in "()":
            assert i > 0 and out[i - 1] == "\\", f"unescaped {ch!r} in {out!r}"


def test_conf_for_card_supplies_the_selected_product(monkeypatch):
    """The disclosure was dead because settings["strategies"][sid] has no
    "product" key — the selected asset lives in context.user_data."""
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    ctx = SimpleNamespace(user_data={"strategy_pair:dn": "btc"})
    conf = _conf_for_card({"strategies": {"dn": {"fixed_margin_usd": 100.0}}}, "dn", ctx)
    assert conf["product"] == "BTC"
    assert conf["fixed_margin_usd"] == 100.0


def test_conf_for_card_never_mutates_stored_settings():
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    settings = {"strategies": {"dn": {"fixed_margin_usd": 100.0}}}
    ctx = SimpleNamespace(user_data={"strategy_pair:dn": "ETH"})
    _conf_for_card(settings, "dn", ctx)
    assert "product" not in settings["strategies"]["dn"], "leaked into stored settings"


def test_conf_for_card_tolerates_a_missing_selection_and_a_bad_context():
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    assert "product" not in _conf_for_card({"strategies": {"dn": {}}}, "dn",
                                           SimpleNamespace(user_data={}))
    # A bad context degrades to "no selection" rather than raising.
    assert _conf_for_card({"strategies": {"dn": {}}}, "dn", object()) == {}


def test_the_dn_core_card_disclosure_is_LIVE_end_to_end(monkeypatch):
    """The whole point: a $100 leg on kBTC must render as raised to $115."""
    from types import SimpleNamespace
    from src.nadobro.venue import product_catalog as pc
    from src.nadobro.handlers.strategy_handler import (
        _conf_for_card, _strategy_config_section_text)
    monkeypatch.setitem(pc._spot_catalog_cache, "mainnet",
                        {"ts": 9e18, "data": {"spots": {"KBTC": _KBTC_ROW}}})
    ctx = SimpleNamespace(user_data={"strategy_pair:dn": "BTC"})
    conf = _conf_for_card({"strategies": {"dn": {"fixed_margin_usd": 100.0}}}, "dn", ctx)
    line = [l for l in _strategy_config_section_text("dn", conf, "mainnet", "setup").split("\n")
            if "per leg" in l][0]
    assert "$115" in line, f"the disclosure is still dead: {line}"


def test_every_card_conf_site_uses_the_helper():
    """Guard against a new card being wired to the bare settings dict again.

    Only _build_strategy_preview_text may read it directly: it takes no `context`
    and passes a real symbol (dn_spot_symbol) of its own. Every card rendered
    from _handle_strategy must go through _conf_for_card or its disclosure is dead.
    """
    import pathlib
    src = pathlib.Path("src/nadobro/handlers/strategy_handler.py").read_text()
    bare = src.count('conf = settings.get("strategies", {}).get(strategy_id, {})')
    assert bare <= 1, (
        f"{bare} sites read the stored config directly (expected <= 1). A card "
        f"wired that way does not carry the selected product, so its "
        f"effective-size disclosure silently renders the pre-floor number."
    )
    assert src.count("_conf_for_card(settings, strategy_id, context") == 4
