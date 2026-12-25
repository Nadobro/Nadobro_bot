"""One callback means one thing in every area, and every callback used today still has a handler."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.nadobro.screens import alerts, bots, daily, kit, market_maker, portfolio, results, start, trade

ROOT = Path(__file__).resolve().parents[2] / "src/nadobro"
AREAS = (alerts, bots, daily, kit, market_maker, portfolio, results, start, trade)


def _strings(module) -> set[str]:
    """Every string in the code of a module, without its docstrings."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    return {n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs}


def test_a_new_callback_belongs_to_one_module():
    owners: dict[str, set[str]] = {}
    for module in AREAS:
        for text in _strings(module):
            found = re.match(r"x:[a-z]+(:[a-z]+)?", text)
            if found:
                owners.setdefault(found.group(), set()).add(module.__name__.rsplit(".", 1)[-1])
    # trade.py builds "x:tr:<what>" of a draft from the bare prefix.
    assert owners.pop("x:tr") == {"trade"}
    assert len(owners) > 40
    assert not {route: who for route, who in owners.items() if len(who) > 1}


def test_the_market_maker_button_never_picks_a_mode():
    """strategy:preview:<mode> sets a finished bot up again, with its mode. A plain button must not."""
    assert kit.MARKET_MAKER == market_maker.CARD == start.MARKET_MAKER == daily.MARKET_MAKER == "x:mm"
    assert not [m.__name__ for m in AREAS if any(s.startswith("strategy:preview:grid") for s in _strings(m))]


def test_every_callback_of_today_has_a_handler():
    handlers = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "handlers").rglob("*.py"))
    today = r"(nav|home|portfolio|strategy|settings|copy|wallet|mm|alert|vault|refer|card):([a-z_]+)"
    used = {m.groups() for module in AREAS for text in _strings(module) if (m := re.match(today, text))}
    assert len(used) > 25
    assert not [f"{area}:{action}" for area, action in used
                if f'"{action}"' not in handlers and f"{area}:{action}" not in handlers]


@pytest.mark.parametrize("network", ["", None, "devnet"])
def test_an_unknown_network_is_never_drawn_as_test_money(network):
    run = daily.Run("Market Maker", "BTC", "Grid", 1, size=1, value=1)
    setup = market_maker.Setup(network=network, coin="BTC", mode="grid", margin=100, leverage=5, stop_pct=5,
                               safety_pct=0, orders=500, stop_limits_orders=False, count=2, order_size=250, count_chosen=0,
                               gap_pct=0, profit_pct=0, minutes=0,
                               trigger_orders=True)
    for build in (
        lambda: daily.stop_review(run, network=network, end_result=1, updated_at=1, now=1),
        lambda: market_maker.review(setup, fee_low=1, fee_high=1, nadobro_fee=0, smallest_gap=1, updated_at=1),
        lambda: results.stop_unconfirmed(strategy="grid", coin="BTC", network=network, run=1, closed=None, cancelled=True),
        lambda: start.welcome(network=network),
        lambda: kit.test_note(network), lambda: kit.network_name(network), lambda: kit.open_nado(network),
    ):
        with pytest.raises(ValueError):
            build()
