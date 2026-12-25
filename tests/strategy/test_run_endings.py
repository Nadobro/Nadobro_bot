"""How a run that the bot ended itself is reported: every reason has words, and the user is
always told, whatever fails on the way."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from src.nadobro.strategy import run_endings as re_
from src.nadobro.strategy.run_endings import ENDINGS, RunEnding, ending_of

SRC = Path(__file__).resolve().parents[2] / "src/nadobro"
SOURCES = ("strategy/bot_runtime.py", "strategy/network_switch.py", "strategy/engine_runtime.py",
           "engine/controllers/volume_bot.py", "engine/controllers/delta_neutral.py")
END = RunEnding(user_id=7, network="mainnet", run=1, reason="sl_hit", closed=True)


@pytest.fixture(autouse=True)
def _no_sender():
    yield
    re_.set_sender(None)


def _texts(node: ast.AST) -> list[str]:
    """The strings an expression can give; an f-string up to its first value."""
    if isinstance(node, ast.JoinedStr):
        node = node.values[0]
    if isinstance(node, ast.IfExp):
        return _texts(node.body) + _texts(node.orelse)
    return [node.value] if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value else []


def _reasons(tree: ast.AST) -> set[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            found += [t for k in node.keywords if k.arg == "stop_reason" or (k.arg == "reason" and name == "_stop_session")
                      for t in _texts(k.value)]
            if name == "_complete":
                found += [t for a in node.args for t in _texts(a)]
            if name == "_finalize_session" or (name == "run_blocking_db" and "_finalize_session" in ast.unparse(node)):
                found += [t for a in node.args for t in _texts(a)]
        elif isinstance(node, ast.Dict):
            found += [t for k, v in zip(node.keys, node.values)
                      if isinstance(k, ast.Constant) and k.value == "stop_reason" for t in _texts(v)]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "stop_reason":
                found += [t for n in ast.walk(node) if isinstance(n, ast.Return) and n.value for t in _texts(n.value)]
            elif node.name.startswith("_evaluate_"):
                found += [t for n in ast.walk(node) if isinstance(n, ast.Assign)
                          and any(getattr(x, "id", "") == "reason" for x in n.targets) for t in _texts(n.value)]
    return set(found)


def test_every_reason_the_code_can_write_has_an_ending():
    found = set().union(*(_reasons(ast.parse((SRC / path).read_text())) for path in SOURCES))
    assert {"sl_hit", "tp_hit", "liq_guard", "overlay_drawdown", "duration_reached", "no_fill", "max_cycles",
            "hedge_broken", "funding_flip", "user_stop", "network_switch", "redeploy_stand_down", "wallet_changed",
            "maintenance_pause", "stale_session"} <= found, "the search itself still finds them"
    assert not {r for r in found if ending_of(r) is None}
    assert ending_of("eager_start_failed: timed out") == "not_started"
    assert ending_of(None) is None and ending_of("something new") is None


async def _tell(sender, ending=END, *, finish=False):
    told = []

    async def notice():
        told.append("notice")

    re_.set_sender(sender)
    await re_.tell(ending, notice)
    if finish:
        await asyncio.sleep(0.01)
        await re_.finish(1.0)
    while re_._telling:
        await asyncio.sleep(0.005)
    return told


def test_the_result_replaces_the_notice():
    seen = []

    async def send(ending):
        seen.append(ending)
        return True

    assert asyncio.run(_tell(send)) == [] and seen == [END]


def test_the_user_is_told_when_nothing_can_draw_the_result():
    async def fails(_ending):
        raise RuntimeError("no picture")

    async def sent_nothing(_ending):
        return False

    async def hangs(_ending):
        await asyncio.sleep(60)
        return True

    for sender in (None, fails, sent_nothing):
        assert asyncio.run(_tell(sender)) == ["notice"]
    assert asyncio.run(_tell(hangs, finish=True)) == ["notice"], "a shutdown does not swallow the message"


def test_a_result_that_takes_too_long_becomes_the_notice(monkeypatch):
    monkeypatch.setattr(re_, "_MAX_SECONDS", 0.02)

    async def hangs(_ending):
        await asyncio.sleep(60)
        return True

    assert asyncio.run(_tell(hangs)) == ["notice"]


def test_a_run_without_a_number_has_only_the_notice():
    async def send(_ending):
        raise AssertionError("there is no record to read")

    assert asyncio.run(_tell(send, RunEnding(7, "mainnet", 0, "sl_hit", True))) == ["notice"]


def test_a_restart_reads_nado_for_a_few_users_at_a_time():
    now, most = [0], [0]

    async def send(_ending):
        now[0] += 1
        most[0] = max(most[0], now[0])
        await asyncio.sleep(0.005)
        now[0] -= 1
        return True

    async def go():
        re_.set_sender(send)

        async def notice():
            raise AssertionError

        for user in range(12):
            await re_.tell(RunEnding(user, "mainnet", 1, re_.RESTARTED, False), notice)
        while re_._telling:
            await asyncio.sleep(0.005)

    asyncio.run(go())
    assert most[0] == re_._RESTARTS_AT_ONCE


def test_endings_are_names_the_screens_have_words_for():
    from src.nadobro.screens import results

    for ended in {*ENDINGS.values(), *re_.QUIET}:
        assert results._ended(ended, "grid")
