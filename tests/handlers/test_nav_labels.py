"""Navigation labels: pagination must never wear a hierarchical-back verb.

The audit's F-04. Trade history shipped ``⬅ Back`` as its *previous page*
control, sitting beside ``Next ➡``, while ``◀ Back`` everywhere else in the bot
means "go up one level". A user on page 2 taps what reads as "leave this
screen" and instead moves one page. Performance had the identical bug.

The formatter/keyboard snapshots do not cover these modules — they build their
keyboards inline rather than through ``keyboards.py`` — so this suite is their
guard.
"""

from __future__ import annotations

import re
from pathlib import Path

from _stubs import install_test_stubs

install_test_stubs()

from src.nadobro.handlers import ui  # noqa: E402

HANDLERS_DIR = Path(__file__).resolve().parents[2] / "src" / "nadobro" / "handlers"


# --------------------------------------------------------------------------
# the invariant itself
# --------------------------------------------------------------------------


def test_pagination_and_hierarchical_labels_are_disjoint():
    """The two vocabularies must not overlap — that overlap *was* the bug."""
    pagination = {ui.NAV_NEWER, ui.NAV_OLDER, ui.NAV_PREV, ui.NAV_NEXT}
    hierarchical = {ui.NAV_BACK, ui.NAV_HOME, ui.nav_back_to("Portfolio")}
    assert not (pagination & hierarchical)
    # And they must be distinguishable at a glance: different arrow glyphs.
    assert all("‹" in p or "›" in p for p in pagination)
    assert not any("‹" in h or "›" in h for h in hierarchical)


# --------------------------------------------------------------------------
# regression guard against the glyph drifting back
# --------------------------------------------------------------------------

_LEFT_ARROW_BUTTON = re.compile(r'InlineKeyboardButton\(\s*"⬅')


def test_no_handler_reintroduces_the_heavy_left_arrow():
    """One left-arrow glyph, not two.

    ``⬅`` and ``◀`` were both in use for the same action, in different weights,
    which is the icon-family inconsistency in miniature. ``◀`` won because it
    is what 41 of the 49 back buttons already used.
    """
    offenders = []
    for path in sorted(HANDLERS_DIR.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _LEFT_ARROW_BUTTON.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "these buttons use ⬅ instead of the house ◀ (or ‹ for pagination):\n"
        + "\n".join(f"  {o}" for o in offenders)
    )
