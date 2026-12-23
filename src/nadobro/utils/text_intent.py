"""Telling an instruction from a question in free text (no IO, no deps)."""
from __future__ import annotations

import re
from typing import Optional

_POLITE_PREFIX = re.compile(
    r"^\s*(?:(?:hey|hi|yo|ok|okay)\b[\s,]*)?(?:please|pls|kindly)?\s*"
    r"(?:(?:can|could|would|will)\s+(?:you|u)\s+(?:please\s+|pls\s+)?|i\s+(?:want|would\s+like|wanna)\s+to\s+|"
    r"let'?s\s+|please\s+|pls\s+)",
)
_QUESTION_LEAD = re.compile(
    r"^\s*(?:what|whats|what's|why|how|when|where|who|whom|which|whose|can|could|would|should|shall|"
    r"will|is|are|was|were|am|do|does|did|has|have|had|any|tell\s+me|explain|thoughts)\b"
)


def command_text(text: str) -> Optional[str]:
    """The instruction inside ``text``, or ``None`` when it is a QUESTION.

    QUESTION-TRADES (2026-12-23): the text parsers matched keywords anywhere, so
    "did ETH ETF close green today" closed the ETH position at market and
    "should I long 2 ETH now?" opened one. A question is never an order. A polite
    request ("can you buy 2 ETH?", "please close SOL") IS an instruction: its
    lead-in and trailing "?" are stripped and the rest is returned.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    lowered = raw.lower()
    m = _POLITE_PREFIX.match(lowered)
    if m and m.end() > 0:
        rest = raw[m.end():].strip().rstrip("?").strip()
        if rest and "?" not in rest and not _QUESTION_LEAD.match(rest.lower()):
            return rest
        return None
    if "?" in lowered or _QUESTION_LEAD.match(lowered):
        return None
    return raw
