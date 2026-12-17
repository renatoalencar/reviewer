"""Syntax highlighting for diff lines.

Each side of a file is lexed as a whole (so multi-line strings and comments are
coloured correctly), then split back into lines. Tokens map to a small set of
CSS classes (`hl-k` keyword, `hl-s` string, ...) that the page themes for light
and dark mode.
"""

from __future__ import annotations

import html

from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import (Comment, Keyword, Literal, Name, Number, Operator, String,
                            _TokenType)
from pygments.util import ClassNotFound

from .gitdiff import FileDiff

MAX_CHARS = 2_000_000

# Most specific first: the first ancestor of a token found here decides its class.
CLASSES: list[tuple[_TokenType, str]] = [
    (Comment, "c"),
    (String.Doc, "c"),
    (String, "s"),
    (Literal.String, "s"),
    (Number, "m"),
    (Keyword.Constant, "kc"),
    (Keyword.Type, "kt"),
    (Keyword, "k"),
    (Operator.Word, "k"),
    (Operator, "o"),
    (Name.Function, "nf"),
    (Name.Class, "nc"),
    (Name.Decorator, "nd"),
    (Name.Builtin, "nb"),
    (Name.Constant, "kc"),
    (Name.Tag, "nt"),
    (Name.Attribute, "na"),
    (Name.Namespace, "nc"),
    (Name.Label, "nd"),
]
_cache: dict[_TokenType, str | None] = {}


def _cls(ttype: _TokenType) -> str | None:
    if ttype in _cache:
        return _cache[ttype]
    found = None
    for base, cls in CLASSES:
        if ttype in base:  # pygments: `in` means "is the same type or a subtype of"
            found = cls
            break
    _cache[ttype] = found
    return found


def lexer_for(path: str, sample: str = ""):
    try:
        lexer = get_lexer_for_filename(path, sample[:4000])
    except ClassNotFound:
        return None
    lexer.stripnl = False
    lexer.stripall = False
    lexer.ensurenl = False
    return lexer


def highlight_lines(text: str, lexer) -> list[str]:
    """HTML for each line of `text` (no trailing newline handling surprises)."""
    lines: list[str] = [""]
    for ttype, value in lexer.get_tokens(text):
        cls = _cls(ttype)
        parts = value.split("\n")
        for i, part in enumerate(parts):
            if i:
                lines.append("")
            if part:
                esc = html.escape(part, quote=False)
                lines[-1] += f'<span class="hl-{cls}">{esc}</span>' if cls else esc
    return lines


def highlight_file(f: FileDiff, old: str | None, new: str | None) -> dict:
    """{"old": {line: html}, "new": {line: html}} for the lines that appear in the diff."""
    if f.binary or not f.hunks:
        return {"old": {}, "new": {}}
    want = {"old": set(), "new": set()}
    for hk in f.hunks:
        for ln in hk.lines:
            if ln.kind != "+":
                want["old"].add(ln.old)
            if ln.kind != "-":
                want["new"].add(ln.new)
    sample = new or old or "\n".join(ln.text for hk in f.hunks for ln in hk.lines)
    lexer = lexer_for(f.path, sample)
    if lexer is None:
        return {"old": {}, "new": {}, "language": None}
    out: dict = {"language": lexer.name}
    for side, text in (("old", old), ("new", new)):
        if not want[side]:
            out[side] = {}
            continue
        if text is None or len(text) > MAX_CHARS:
            out[side] = _from_hunks(f, side, lexer)
            continue
        lines = highlight_lines(text, lexer)
        out[side] = {n: lines[n - 1] for n in want[side] if 0 < n <= len(lines)}
    return out


def _from_hunks(f: FileDiff, side: str, lexer) -> dict[int, str]:
    """Fallback when the full file isn't available (patch input): lex each hunk's
    lines for that side on their own. Less accurate across hunk boundaries."""
    out: dict[int, str] = {}
    for hk in f.hunks:
        rows = [ln for ln in hk.lines if (ln.kind != "+" if side == "old" else ln.kind != "-")]
        if not rows:
            continue
        lines = highlight_lines("\n".join(ln.text for ln in rows), lexer)
        for ln, h in zip(rows, lines):
            n = ln.old if side == "old" else ln.new
            if n is not None:
                out[n] = h
    return out


def highlight_snippet(language: str, code: str) -> str | None:
    """HTML for a fenced code block in an answer, or None if the language is unknown."""
    if not language or len(code) > 200_000:
        return None
    try:
        lexer = get_lexer_by_name(language.lower())
    except ClassNotFound:
        return None
    lexer.stripnl = lexer.stripall = lexer.ensurenl = False
    return "\n".join(highlight_lines(code, lexer))
