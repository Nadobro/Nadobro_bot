"""Every callback a screen function can produce has a handler, and a tap on it draws a real screen."""
from __future__ import annotations

import ast
import logging
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from _daily_rig import UID, daily  # noqa: F401

from src.nadobro import db
from src.nadobro.handlers.taps import router
from src.nadobro.screens import alerts, bots, daily as day, kit, market_maker, portfolio, results, start, trade

SCREENS = (alerts, bots, day, kit, market_maker, portfolio, results, start, trade)
ANY = "\0"


def produced() -> set[str]:
    """Every callback literal in the code of the screens; ``ANY`` where a value goes."""
    found = set()
    for module in SCREENS:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        skip = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
        skip |= {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
        for node in ast.walk(tree):
            if id(node) in skip:
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            elif isinstance(node, ast.JoinedStr):
                text = "".join(_part(module, v) for v in node.values)
            else:
                continue
            if re.fullmatch(r"[a-z]+:[a-z\0][^\s]*", text):
                found.add(text.replace("{}", ANY))
    # trade.py joins these from parts: its helper names the action first.
    calls = [n for n in ast.walk(ast.parse(Path(trade.__file__).read_text(encoding="utf-8"))) if isinstance(n, ast.Call)]
    drafts = {n.args[0].value for n in calls if getattr(n.func, "id", "") == "draft_action" and n.args
              and isinstance(n.args[0], ast.Constant)}
    return (found - {"x:tr"}) | {f"x:tr:{what}:{ANY}:{ANY}" for what in drafts}


def _part(module, value) -> str:
    if isinstance(value, ast.Constant):
        return value.value
    known = getattr(module, value.value.id, None) if isinstance(value.value, ast.Name) else None
    return known if isinstance(known, str) else ANY


# What to put where a value goes, in this order; the rest is "1".
SAMPLES = {
    "x:copy": ("total",),
    "x:tr:pos": ("m", "BTC"), "x:tr:close": ("m", "BTC", "all"), "x:tr:exit": ("m", "BTC", "sl"),
    "x:tr:epick": ("m", "BTC", "sl", "10"), "x:tr:esave": ("m", "BTC", "L", "sl", "90"),
    "x:tr:shut": ("m", "BTC", "all", "old"), "x:tr:check": ("m", "t9"), "x:tr:go": ("m", "0a1b2c3d", "old"),
    "x:pf:page": ("7d", "1"), "x:dn:stop": ("m", "1"),
    "x:res:bothok": ("m", "1", "1:1"), "settings:language": ("fr",), "strategy:preview": ("grid",),
    "portfolio:refresh": ("7d",), "strategy:set:dn:dn_hold_seconds": ("3600",),
}
# The buttons of Volume and Delta Neutral that end in a value, which the screen adds.
ENDS = {"dn:fixed_margin_usd:": "100", "vol:session_margin_usd:": "100", "vol:target_volume_usd:": "1000",
        "vol:vol_execution_algo:": "twap"}
# The last branch of its area: a tap that no other branch takes.
LAST = {"x:start:connect", "x:tr:refresh", "x:mm:"}


def _tappable(data: str) -> str:
    route = data.split(ANY)[0].rstrip(":")
    values = list(SAMPLES.get(route, ("m",) if data.startswith("x:") and not data.startswith("x:tr") else ()))
    while ANY in data:
        data = data.replace(ANY, values.pop(0) if values else "1", 1)
    return data + next((value for end, value in ENDS.items() if data.endswith(end)), "")


def _of_both_bots(data: str) -> list[str]:
    """Volume and Delta Neutral share some pages, which put their own name into the buttons."""
    return [data.replace(ANY, bot, 1) for bot in ("vol", "dn")] if data.startswith(f"x:{ANY}:") else [data]


BUTTONS = sorted({_tappable(d) for found in produced() for d in _of_both_bots(found)})


def test_the_search_finds_the_buttons():
    assert len(BUTTONS) > 110
    assert {"nav:main", "portfolio:view", "x:res:hide", "x:tr:review:1:1", "x:home:more", "x:run:stop:m"} <= set(BUTTONS)
    assert {"mm", "copy", "vol", "dn", "alerts"} <= {d.split(":")[1] for d in BUTTONS}
    assert {"x:alerts:list", "x:alerts:new:m", "x:alerts:coin:m:1", "x:alerts:kind:m:1:1", "x:alerts:del:m:1"} <= set(BUTTONS)


@pytest.mark.parametrize("data", [d for d in BUTTONS if d.startswith("x:")])
def test_the_area_knows_the_button_by_name(data):
    _, area, what, *_ = [*data.split(":"), ""]
    page = router.ACCOUNT.get((area, what))
    names = {node.value for node in ast.walk(ast.parse(Path(_owner(area, page)).read_text(encoding="utf-8")))
             if isinstance(node, ast.Constant)}
    assert page or what in names or f"x:{area}:{what}" in LAST


def _owner(area: str, page) -> str:
    return router._module(area).__file__ if not page else router.__file__


@pytest.fixture
def empty_database(monkeypatch):
    """Every statement runs and finds nothing."""
    cursor = MagicMock(rowcount=0, description=None)
    cursor.fetchone.return_value, cursor.fetchall.return_value = None, []
    cursor.__enter__.return_value = cursor
    connection = MagicMock(closed=0)
    connection.cursor.return_value = cursor
    monkeypatch.setattr(db, "get_pool", lambda: MagicMock(getconn=lambda *_a, **_k: connection))


# Buttons of messages that were sent before these screens. They stay in the chats.
OLD = [
    "home:mode", "mode:mainnet", "nav:main", "settings:view", "settings:leverage_menu", "settings:leverage:5",
    "settings:risk_menu", "settings:risk:balanced", "settings:language_menu", "desk:view", "points:view", "resources:home",
    "wallet:view", "wallet:balance", "wallet:revoke_steps", "wallet:revoke_confirm", "onboarding:resume",
    "onb:accept_tos", "onb:lang:en", "nav:trade", "trade:long", "trade:limit_short", "trade:close", "trade:close_all:mainnet", "product:long:BTC",
    "size:long:BTC:0.5", "leverage:long:BTC:0.5:5", "exec_trade:mainnet", "cancel_trade", "card:trade:side:long",
    "pos:view", "pos:close:BTC:mainnet", "pos:close_all:mainnet", "pos:confirm_close_all:mainnet", "pos:close_all",
    "mm:status:refresh", "status:refresh", "status:stop", "strategy:status", "strategy:stop",
    "portfolio:positions", "portfolio:hours", "portfolio:close_all_confirm:mainnet", "portfolio:close_all_yes:mainnet",
    "portfolio:cancel_all_yes:mainnet",
    "alert:menu", "alert:set", "alert:view", "alert:product:BTC", "alert:cond:BTC:above", "alert:cond:BTC:pnl_below",
    "alert:del:7", "nav:alert:menu",
]


@pytest.mark.parametrize("data", BUTTONS + OLD)
def test_a_tap_draws_a_screen(daily, empty_database, caplog, data):  # noqa: F811
    daily.user.salt = daily.user.created_at = None
    daily.user.telegram_id = UID
    daily.bot()
    daily.holds(0.5)
    with caplog.at_level(logging.WARNING):
        shown = daily.tap(data)
    wrong = [r.getMessage() for r in caplog.records if r.getMessage().startswith(("Callback error", "Callback BadRequest"))
             or "unknown target" in r.getMessage()]
    assert not wrong, wrong
    assert shown, "nothing happened"
    assert not [s for s in shown if "Unknown action" in s[1] or "An error occurred" in s[1]]
    assert daily.running or data.startswith(("x:run:stopnow", "x:vol:stopok", "x:dn:stopok")), "only its own button stops a bot"
