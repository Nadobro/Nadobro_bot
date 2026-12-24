"""Every sentence of every screen exists in all five languages and keeps its values."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.nadobro.screens import words
from src.nadobro.screens.words import WORDS

LANGS = ("zh", "fr", "ar", "ru", "ko")
SCREENS = Path(__file__).resolve().parents[2] / "src/nadobro/screens"


def _keys_used() -> dict[str, str]:
    """First arguments of say(...) and button(...), plus keys passed to _translated(...)."""
    used = {}
    for path in SCREENS.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name in ("say", "button", "_translated", "word") and node.args:
                    for c in ast.walk(node.args[0]):
                        if isinstance(c, ast.Constant) and isinstance(c.value, str):
                            used[c.value] = path.name
    return used


def test_every_sentence_in_the_code_is_translated():
    missing = {k: f for k, f in _keys_used().items() if k and not set(LANGS) <= set(WORDS.get(k, {}))}
    assert not missing


@pytest.mark.parametrize("lang", LANGS)
def test_a_translation_keeps_the_values_and_the_formatting(lang):
    marks = (r"\{\w+\}", r"\*\*", r"`")
    wrong = [k for k, e in WORDS.items()
             if any(sorted(re.findall(m, k)) != sorted(re.findall(m, e[lang])) for m in marks)]
    assert not wrong


def test_two_modules_never_translate_the_same_sentence_differently():
    seen: dict[str, tuple[str, dict]] = {}
    clashes = []
    for name in sorted(p.stem for p in (SCREENS / "words").glob("*.py") if p.stem != "__init__"):
        module = getattr(words, name, None)
        assert module is not None, f"words/{name}.py is not merged in words/__init__.py"
        for key, entry in module.WORDS.items():
            if key in seen:
                clashes.append((key, seen[key][0], name))
            seen[key] = (name, entry)
    assert not clashes, "keep a shared sentence in words/common.py"


def test_no_sentence_uses_a_banned_word_or_an_extra_emoji():
    emoji = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF]")
    allowed = set("🟢🟡🔴✓⚪")
    assert not [k for k in WORDS if set(emoji.findall(k)) - allowed]
    banned = re.compile(r"\b(seamless|unlock|empower|elevate|supercharge|oops|awesome|simply|robust|leverage your)\b", re.I)
    assert not [k for k in WORDS if banned.search(k)]
