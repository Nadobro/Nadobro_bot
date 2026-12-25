"""The number of orders and the size curve reach the controller, also on a live run."""
from __future__ import annotations

from decimal import Decimal

from src.nadobro.strategy import engine_runtime as er


def test_levels_and_curve_reach_the_mapped_config():
    for sid, extra in (("mid", {}), ("grid", {"fill_anchored": 1})):
        cfg = er.map_strategy_config(
            sid, {"notional_usd": 400.0, "levels": 4, "size_curve": "geometric", **extra},
            Decimal("400"), product="BTC-PERP", leverage=1,
        )
        assert cfg["ladder_levels"] == 4, sid
        assert cfg["ladder_curve"] == "geometric", sid


def test_mapped_config_drives_the_controller():
    """The last hop: mapped config -> live controller attributes."""
    from src.nadobro.engine.controllers.fill_anchored import FillAnchoredQuotingController

    cfg = er.map_strategy_config(
        "grid", {"notional_usd": 400.0, "levels": 4, "size_curve": "linear", "fill_anchored": 1},
        Decimal("400"), product="BTC-PERP", leverage=1,
    )
    c = FillAnchoredQuotingController(
        user_id=1, configs=cfg, orchestrator=object(), adapter=object(),
        inventory=None, controller_id="grid:1:mainnet",
    )
    assert c.ladder_levels == 4
    assert c.ladder_curve == "linear"
    assert c.order_amount_quote == Decimal("400")     # per-SIDE total


def test_live_edit_refreshes_the_ladder_on_a_running_controller():
    """Without this the user's edit is stored, shown on the card, and ignored
    until a full stop/start — the failure mode this codebase keeps hitting."""
    from src.nadobro.engine.controllers.fill_anchored import FillAnchoredQuotingController

    old = er.map_strategy_config(
        "grid", {"notional_usd": 400.0, "levels": 1, "fill_anchored": 1},
        Decimal("400"), product="BTC-PERP", leverage=1,
    )
    new = er.map_strategy_config(
        "grid", {"notional_usd": 400.0, "levels": 4, "size_curve": "geometric", "fill_anchored": 1},
        Decimal("400"), product="BTC-PERP", leverage=1,
    )
    c = FillAnchoredQuotingController(
        user_id=1, configs=old, orchestrator=object(), adapter=object(),
        inventory=None, controller_id="grid:1:mainnet",
    )
    assert c.ladder_levels == 1
    er._apply_fill_anchored_controller_config(c, new)
    assert c.ladder_levels == 4
    assert c.ladder_curve == "geometric"


_GRID_RANGE = (0.05, 1.0)     # grid re-anchors on SMALL drifts
_RGRID_RANGE = (0.1, 10.0)    # rgrid follows trends and banks far from entry


def test_no_tread_branding_in_any_user_facing_string():
    """Card/button/message text must not name another product. Comments and
    docstrings are historical references and are deliberately not scanned."""
    import ast
    import pathlib

    offenders = []
    for path in pathlib.Path("src").rglob("*.py"):
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", None)
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                        and isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and id(node) not in docstrings:
                low = node.value.lower()
                if "tread" in low and "thread" not in low:
                    offenders.append(f"{path}:{node.lineno}: {node.value[:60]}")
    assert not offenders, "third-party name in user-facing strings:\n" + "\n".join(offenders)
