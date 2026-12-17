"""Symbol-level ("semantic") outline of a file's change.

Parses the old and new versions with tree-sitter, pairs up functions, classes,
methods etc. by qualified name, and reports which were added, removed, renamed,
modified, or changed only in whitespace. A container (class, impl, ...) counts as
modified only when its own code changed, not when just one of its members did.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

import tree_sitter_language_pack as tslp

MAX_BYTES = 1_000_000
MIN_RENAME_CHARS = 30


@dataclass
class Sym:
    qualname: str
    name: str
    kind: str
    start: int  # 1-based, inclusive
    end: int
    own: str    # source text with nested symbols cut out
    depth: int


@dataclass
class Change:
    qualname: str
    kind: str
    status: str  # added | removed | modified | renamed | whitespace
    new_start: int | None = None
    new_end: int | None = None
    old_start: int | None = None
    old_end: int | None = None
    renamed_from: str | None = None
    depth: int = 0


def _kind(item) -> str:
    k = str(item.kind).split(".")[-1].rstrip("_").lower()
    return {"class": "class"}.get(k, k)


def _extract(src: str, language: str) -> list[Sym]:
    data = src.encode()
    result = tslp.process(src, tslp.ProcessConfig(language=language, structure=True))
    out: list[Sym] = []

    def walk(items, prefix: str, depth: int) -> None:
        for it in items:
            name = it.name or "?"
            qual = f"{prefix}.{name}" if prefix else name
            sp = it.span
            # Cut nested symbols out so a member change doesn't mark its container.
            pieces, pos = [], sp.start_byte
            for ch in sorted(it.children, key=lambda c: c.span.start_byte):
                pieces.append(data[pos : ch.span.start_byte])
                pos = max(pos, ch.span.end_byte)
            pieces.append(data[pos : sp.end_byte])
            own = b"".join(pieces).decode(errors="replace")
            out.append(Sym(qual, name, _kind(it), sp.start_line + 1, sp.end_line + 1, own, depth))
            walk(it.children, qual, depth + 1)

    walk(result.structure, "", 0)
    return out


def _norm(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r" ?([^\w\s]) ?", r"\1", text)


def _keyed(syms: list[Sym]) -> dict[str, Sym]:
    """Key by qualified name, numbering duplicates (overloads, redefinitions)."""
    seen: dict[str, int] = {}
    out = {}
    for s in syms:
        base = f"{s.kind}:{s.qualname}"
        n = seen.get(base, 0)
        seen[base] = n + 1
        out[f"{base}#{n}" if n else base] = s
    return out


# Prose and doc formats have no symbols worth outlining (and .txt detects as vimdoc).
SKIP_LANGUAGES = {"vimdoc", "markdown", "markdown_inline", "rst", "org", "latex", "bibtex"}


def language_for(path: str) -> str | None:
    if path.lower().endswith(".txt"):
        return None
    try:
        lang = tslp.detect_language_from_path(path)
    except Exception:
        return None
    return None if lang in SKIP_LANGUAGES else lang


def outline(path: str, old: str | None, new: str | None) -> dict:
    """{"language", "changes": [Change...], "note"} for one file."""
    lang = language_for(path)
    if not lang:
        return {"language": None, "changes": [], "note": "no parser for this file type"}
    if old is None or new is None:
        return {"language": lang, "changes": [], "note": "old or new version unavailable"}
    if len(old) > MAX_BYTES or len(new) > MAX_BYTES:
        return {"language": lang, "changes": [], "note": "file too large to outline"}
    try:
        before = _keyed(_extract(old, lang)) if old else {}
        after = _keyed(_extract(new, lang)) if new else {}
    except Exception as e:  # parser download failure, unsupported grammar, ...
        return {"language": lang, "changes": [], "note": f"could not parse: {e}"}

    changes: list[Change] = []
    added = [k for k in after if k not in before]
    removed = [k for k in before if k not in after]

    for key, s in after.items():
        o = before.get(key)
        if o is None or o.own == s.own:
            continue
        status = "whitespace" if _norm(o.own) == _norm(s.own) else "modified"
        changes.append(Change(s.qualname, s.kind, status, s.start, s.end, o.start, o.end,
                              depth=s.depth))

    # A removed + added pair whose code is identical apart from the name is a rename.
    for ka in list(added):
        a = after[ka]
        body_a = _norm(re.sub(rf"\b{re.escape(a.name)}\b", "\0", a.own, count=1))
        if len(body_a) < MIN_RENAME_CHARS:
            continue  # tiny bodies (`pass`, `{}`) match each other by accident
        for kr in removed:
            r = before[kr]
            if r.kind != a.kind or r.depth != a.depth:
                continue
            if _norm(re.sub(rf"\b{re.escape(r.name)}\b", "\0", r.own, count=1)) == body_a:
                changes.append(Change(a.qualname, a.kind, "renamed", a.start, a.end,
                                      r.start, r.end, renamed_from=r.qualname, depth=a.depth))
                added.remove(ka)
                removed.remove(kr)
                break

    for k in added:
        s = after[k]
        changes.append(Change(s.qualname, s.kind, "added", s.start, s.end, depth=s.depth))
    for k in removed:
        s = before[k]
        changes.append(Change(s.qualname, s.kind, "removed", old_start=s.start, old_end=s.end,
                              depth=s.depth))

    changes.sort(key=lambda c: (c.new_start if c.new_start is not None else c.old_start or 0,
                                c.depth))
    return {"language": lang, "changes": [asdict(c) for c in changes], "note": None}
