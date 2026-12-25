"""Read a rendered screen back into the notation of the approved design."""
from __future__ import annotations

import html
import re

COLORS = {"primary": "blue", "success": "green", "danger": "red"}


def text_of(screen) -> str:
    out = screen.text
    out = re.sub(r"<tg-time[^>]*>(\d\d:\d\d) UTC</tg-time>", r"\1", out)
    out = re.sub(r"<blockquote>(.*?)</blockquote>",
                 lambda m: "\n".join("|" + line for line in m.group(1).split("\n")), out, flags=re.S)
    out = re.sub(r"</?b>", "**", out)
    out = re.sub(r"</?code>", "`", out)
    out = re.sub(r"</?i>", "_", out)
    assert not re.search(r"<[^>]+>", out), out
    return html.unescape(out)


def buttons_of(screen) -> list[str]:
    rows = []
    for row in screen.keyboard.inline_keyboard:
        cells = []
        for b in row:
            style = getattr(b, "style", None) or (getattr(b, "api_kwargs", None) or {}).get("style")
            cells.append(b.text + (f" {{{COLORS[style]}}}" if style else ""))
        rows.append("|".join(cells))
    return rows
