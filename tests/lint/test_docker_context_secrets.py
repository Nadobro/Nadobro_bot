"""secrets-relay-session-in-image: login and token files stay out of images.

The points relay is gone, but its Telegram login can still sit untracked in
``relay/`` on a developer machine, and images are built from the repo root.
Only the ignore file is read here, never the secret files themselves.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

_RELAY_SECRETS = (
    "relay_session.session",
    "relay_session.session-journal",
    "scripts/other.session",
    ".relay_auth_token_generated",
    ".fly-bootstrap.env",
    ".env",
    ".env.local",
)


def _to_regex(pattern: str) -> re.Pattern:
    """Docker's rules: anchored at the context root, ``*`` stops at a slash,
    ``**/`` matches any depth including none."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(rf"^{out}(?:/.*)?$")


def _ignored(ignore_file: Path, path: str) -> bool:
    patterns = [line.strip() for line in ignore_file.read_text().splitlines()]
    patterns = [p for p in patterns if p and not p.startswith("#")]
    assert not any(p.startswith("!") for p in patterns), "exceptions are not modelled here"
    return any(_to_regex(p.strip("/")).match(path) for p in patterns)


@pytest.mark.parametrize("name", _RELAY_SECRETS)
def test_relay_secrets_are_ignored(name):
    assert _ignored(_ROOT / ".dockerignore", f"relay/{name}")
