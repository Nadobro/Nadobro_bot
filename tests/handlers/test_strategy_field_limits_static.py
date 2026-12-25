"""Static guard: every whitelisted strategy field has a limits entry.

AUDIT-MM-2026-07-14 #1: ``mm_cross_after_seconds`` was added to
``allowed_numeric_fields`` without a ``limits`` entry — every Cross button
then crashed on ``limits[field]``. The handler now rejects such fields
defensively, but a silent reject is still a dead button, so this test pins
the invariant at the source level: the whitelist must be a subset of the
limits keys (and of the custom-input help so ✍️ paths stay reachable).
"""
import ast
import pathlib

SRC = pathlib.Path("src/nadobro/handlers/strategy_handler.py").read_text()
TREE = ast.parse(SRC)


def _string_elts(node) -> set[str]:
    return {e.value for e in getattr(node, "elts", []) if isinstance(e, ast.Constant)}


def _collect():
    allowed: set[str] = set()
    limit_keys: set[str] = set()
    input_allowed: set[str] = set()
    help_keys: set[str] = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            name = getattr(target, "id", "")
            if name == "allowed_numeric_fields" and isinstance(node.value, ast.Set):
                allowed = _string_elts(node.value)
            elif name == "limits" and isinstance(node.value, ast.Dict):
                limit_keys = {
                    k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
            elif name == "allowed_inputs" and isinstance(node.value, ast.Tuple):
                input_allowed = _string_elts(node.value)
            elif name == "help_text" and isinstance(node.value, ast.Dict):
                help_keys = {
                    k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
    return allowed, limit_keys, input_allowed, help_keys


def test_every_whitelisted_numeric_field_has_a_limits_entry():
    allowed, limit_keys, _, _ = _collect()
    assert allowed, "failed to locate allowed_numeric_fields in source"
    assert limit_keys, "failed to locate limits dict in source"
    missing = allowed - limit_keys
    assert not missing, (
        f"whitelisted fields with no limits entry (buttons would be dead): {sorted(missing)}"
    )


def test_every_custom_input_field_is_numeric_whitelisted():
    allowed, _, input_allowed, _ = _collect()
    assert input_allowed, "failed to locate allowed_inputs in source"
    # A ✍️ input for a field the set-path rejects can never be saved.
    orphans = input_allowed - allowed
    assert not orphans, f"custom-input fields missing from allowed_numeric_fields: {sorted(orphans)}"



def test_conf_for_card_supplies_the_selected_product(monkeypatch):
    """The disclosure was dead because settings["strategies"][sid] has no
    "product" key — the selected asset lives in context.user_data."""
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    ctx = SimpleNamespace(user_data={"strategy_pair:grid": "btc"})
    conf = _conf_for_card({"strategies": {"grid": {"notional_usd": 100.0}}}, "grid", ctx)
    assert conf["product"] == "BTC"
    assert conf["notional_usd"] == 100.0


def test_conf_for_card_never_mutates_stored_settings():
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    settings = {"strategies": {"grid": {"notional_usd": 100.0}}}
    ctx = SimpleNamespace(user_data={"strategy_pair:grid": "ETH"})
    _conf_for_card(settings, "grid", ctx)
    assert "product" not in settings["strategies"]["grid"], "leaked into stored settings"


def test_conf_for_card_tolerates_a_missing_selection_and_a_bad_context():
    from types import SimpleNamespace
    from src.nadobro.handlers.strategy_handler import _conf_for_card
    assert "product" not in _conf_for_card({"strategies": {"dn": {}}}, "dn",
                                           SimpleNamespace(user_data={}))
    # A bad context still degrades to "no selection" rather than raising. The only
    # key the overlay adds unconditionally is the effective leverage (CARD-LEV-
    # DIVERGE) — display-only, and never a product it cannot know.
    bad_ctx = _conf_for_card({"strategies": {"dn": {}}}, "dn", object())
    assert "product" not in bad_ctx
    assert set(bad_ctx) == {"leverage"}


def test_every_card_conf_site_uses_the_helper():
    """Guard against a new card being wired to the bare settings dict again.

    Exactly TWO sites may read it directly — _append_mm_pretrade_breakdown and
    _build_strategy_preview_text — because neither takes `context`; the preview
    already passes a real symbol (dn_spot_symbol) of its own. Every card rendered
    from _handle_strategy must go through _conf_for_card or its disclosure is dead.
    """
    import pathlib
    src = pathlib.Path("src/nadobro/handlers/strategy_handler.py").read_text()
    bare = src.count('conf = settings.get("strategies", {}).get(strategy_id, {})')
    assert bare <= 2, (
        f"{bare} sites read the stored config directly (expected <= 2). A card "
        f"wired that way does not carry the selected product, so its "
        f"effective-size disclosure silently renders the pre-floor number."
    )
    # Prefix match, no closing paren: the helper grew a `network` argument for the
    # effective-leverage overlay and a literal-with-paren guard broke on it. Match
    # the call, not its arity.
    assert src.count("_conf_for_card(settings, strategy_id, context") >= 7
