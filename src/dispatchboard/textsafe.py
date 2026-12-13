"""Make untrusted text safe to print on a terminal.

Briefs, notes and error details are written by other agents. Raw control characters (ANSI
escape sequences, carriage returns, bidirectional overrides) could rewrite what an operator sees,
so human-readable output shows them as visible ``\\x..`` / ``\\u....`` escapes instead.
"""

from __future__ import annotations

import unicodedata


def safe_text(text: object, *, multiline: bool = False) -> str:
    """Escape control and format characters; keep newlines and tabs only if ``multiline``."""
    out: list[str] = []
    for ch in str(text):
        if multiline and ch in "\n\t":
            out.append(ch)
            continue
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Zl", "Zp"}:
            code = ord(ch)
            out.append(f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)
