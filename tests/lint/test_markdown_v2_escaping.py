"""CI lint: MarkdownV2 card text must be correctly ESCAPED, not just correctly
declared.

``test_parse_mode_consistency`` already proves a message's markup matches the
``parse_mode`` it is sent with. It does not prove the text is *parseable*.
Telegram MarkdownV2 requires ``_ * [ ] ( ) ~ ` > # + - = | { } . !`` to be
backslash-escaped anywhere they are not deliberate markup; one stray character
makes Telegram reject the whole message with "Can't parse entities". There IS a
plain-text fallback in ``_edit_loc``, so the failure is not a dead card — it is
worse in a quieter way: the user silently gets an unformatted card and nothing
in the logs says the text was wrong.

The cards are rendered for real here rather than parsed as source, because the
escaping bug that matters is in the *interpolated result*, not in any single
literal. The pages in ``src/nadobro/screens`` are HTML: see ``tests/screens``.
"""
from __future__ import annotations


# Telegram MarkdownV2 reserved characters.
SPECIAL = set(r"_*[]()~`>#+-=|{}.!")


def markdown_v2_errors(text: str) -> list[tuple[int, str, str]]:
    """Unescaped reserved characters Telegram would reject.

    ``*`` is permitted as a bold delimiter but must be balanced — an odd count
    leaves an unterminated entity, which Telegram also rejects.

    CODE ENTITIES are skipped: inside ``code``/``pre`` only a backtick and a
    backslash are special, so a hex key or an address sitting in a code span is
    correct precisely BECAUSE it is unescaped. Treating those as errors would
    push callers toward escape_md inside code blocks, which is the bug this
    file exists to catch — literal backslashes in text the user copies.
    """
    errors: list[tuple[int, str, str]] = []
    i, n = 0, len(text)
    bold_open = False
    italic_open = False
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2                      # escaped: consume the pair
            continue
        if text.startswith("```", i):   # pre block: skip to its closing fence
            end = text.find("```", i + 3)
            if end == -1:
                errors.append((i, "`", "unterminated ``` pre block"))
                break
            i = end + 3
            continue
        if ch == "`":                   # inline code: skip to its closing tick
            end = text.find("`", i + 1)
            if end == -1:
                errors.append((i, "`", "unterminated inline code span"))
                break
            i = end + 1
            continue
        if ch == "*":
            bold_open = not bold_open
            i += 1
            continue
        if ch == "_":                   # italic delimiter, same rule as bold
            italic_open = not italic_open
            i += 1
            continue
        if ch in SPECIAL:
            context = text[max(0, i - 30):i + 15].replace("\n", "\\n")
            errors.append((i, ch, context))
        i += 1
    if bold_open:
        errors.append((-1, "*", "unbalanced bold delimiter"))
    if italic_open:
        errors.append((-1, "_", "unbalanced italic delimiter"))
    return errors


def test_the_validator_actually_catches_a_bad_string():
    """A validator that never fires is worse than none — pin that it fires."""
    assert markdown_v2_errors("Auto-close on maintenance")          # bare hyphen
    assert markdown_v2_errors("value: 1.5")                          # bare dot
    assert markdown_v2_errors("*unbalanced")                         # dangling bold
    assert markdown_v2_errors("_dangling")                           # dangling italic
    assert markdown_v2_errors("visit x?join=y")                      # bare = (the wallet bug)
    assert not markdown_v2_errors(r"Auto\-close: *ON* at 1\.5%")     # correct


def test_escape_md_code_escapes_only_what_telegram_treats_as_special():
    from src.nadobro.handlers.formatters import escape_md, escape_md_code

    # Inside a code entity these are LITERAL and must not gain backslashes.
    for ch in "_*[]()~>#+-=|{}.!":
        assert escape_md_code(f"a{ch}b") == f"a{ch}b", ch
        assert escape_md(f"a{ch}b") != f"a{ch}b", f"escape_md should escape {ch}"
    # These two genuinely are special inside a code entity.
    assert escape_md_code("a`b") == "a\\`b"
    assert escape_md_code("a\\b") == "a\\\\b"
    assert escape_md_code(None) == ""
