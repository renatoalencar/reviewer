"""Claude-written walkthrough: the change split into ordered, logical steps.

Claude gets a diff with explicit old/new line numbers (so it never has to count
lines from @@ headers) plus the symbol outline, and answers with JSON. We validate
it against the actual diff and compute which changed lines no step covers, so a
skipped change is visible instead of silently missing.
"""

from __future__ import annotations

import hashlib
import json
import re

from .claude import brief_block
from .gitdiff import FileDiff

MAX_CHARS = 600_000

INSTRUCTIONS = """\
Write a guided walkthrough of this change for the reviewer.

Split the change into logical steps, each with one coherent purpose, and order them so \
that reading in order builds understanding: usually foundations (types, data, helpers) \
before the code that uses them, and tests after the code they test. Every changed line \
should belong to some step; a small "misc" step is fine for leftovers.

For each step give:
- "title": at most 10 words
- "summary": 2-4 sentences on what changed and why it matters to a reviewer. Say so when \
you are unsure of intent.
- "risk": "low", "medium" or "high", and "risk_reason" (one sentence) when not low
- "ranges": a list of {"path", "side", "start", "end"} using the line numbers shown in the \
numbered diff. Use side "new" (the NEW column), or "old" (the OLD column) only for code \
that was purely removed.

If an author brief is given, use its stated intent to order and explain the steps, \
but trust the code over the brief. Raise a step's risk when it does something the brief \
does not mention or contradicts the brief, and say so in "risk_reason".

Also give "overview": 2-3 sentences on what the whole change does.

Reply with only a JSON object {"overview": ..., "steps": [...]} inside one ```json fenced \
block, and nothing else."""


def diff_hash(raw_diff: str) -> str:
    return hashlib.sha1(raw_diff.encode()).hexdigest()[:16]


def numbered_diff(files: list[FileDiff], outlines: dict[str, dict]) -> str:
    parts: list[str] = []
    used = 0
    omitted: list[str] = []
    for f in files:
        head = f"=== {f.path} ({f.status}"
        head += f", from {f.old_path})" if f.old_path else ")"
        lines = [head]
        changes = (outlines.get(f.path) or {}).get("changes") or []
        if changes:
            lines.append("symbols: " + "; ".join(
                f"{c['status']} {c['kind']} {c['qualname']}" for c in changes))
        if f.binary:
            lines.append("(binary)")
        lines.append("  OLD   NEW")
        for hk in f.hunks:
            lines.append(hk.header)
            for ln in hk.lines:
                lines.append(f"{ln.old or '':>5} {ln.new or '':>5} {ln.kind}{ln.text}")
        block = "\n".join(lines)
        if used + len(block) > MAX_CHARS:
            omitted.append(f.path)
            continue
        used += len(block)
        parts.append(block)
    if omitted:
        parts.append("Omitted for size (read them with the tools if needed): "
                     + ", ".join(omitted))
    return "\n\n".join(parts)


def build_prompt(target: str, files: list[FileDiff], outlines: dict[str, dict],
                 brief: str | None = None) -> list[dict]:
    extra = f"{brief_block(brief)}\n\n" if brief else ""
    return [{"type": "text", "text": (
        f"The change under review ({target}), with explicit line numbers:\n\n"
        f"<numbered_diff>\n{numbered_diff(files, outlines)}\n</numbered_diff>\n\n"
        f"{extra}{INSTRUCTIONS}")}]


def _extract_json(text: str) -> dict:
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n```", text, re.S)
    candidates = list(reversed(blocks))
    if "{" in text:
        candidates.append(text[text.index("{") : text.rindex("}") + 1])
    for c in candidates:
        try:
            data = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            return data
    raise ValueError("Claude's reply did not contain a walkthrough JSON object.")


def _changed_lines(f: FileDiff) -> list[tuple[str, int, int | None]]:
    """(side, line, anchor) for each changed line. A removed line's anchor is the new-side
    line it sits next to, so a step covering the replacement code also covers it."""
    out = []
    for hk in f.hunks:
        for i, ln in enumerate(hk.lines):
            if ln.kind == "+":
                out.append(("new", ln.new, None))
            elif ln.kind == "-":
                nxt = next((l.new for l in hk.lines[i + 1:] if l.new is not None), None)
                out.append(("old", ln.old, nxt))
    return out


def parse(text: str, files: list[FileDiff]) -> dict:
    data = _extract_json(text)
    by_path = {f.path: f for f in files}
    steps = []
    for i, s in enumerate(data["steps"]):
        if not isinstance(s, dict):
            continue
        ranges = []
        for r in s.get("ranges") or []:
            if not isinstance(r, dict):
                continue
            path = r.get("path")
            if path not in by_path:
                # Accept a path Claude wrote with a different prefix.
                path = next((p for p in by_path if isinstance(path, str)
                             and (p.endswith("/" + path) or path.endswith("/" + p))), None)
            try:
                start, end = int(r.get("start")), int(r.get("end", r.get("start")))
            except (TypeError, ValueError):
                continue
            if path is None or start < 1:
                continue
            side = "old" if r.get("side") == "old" else "new"
            ranges.append({"path": path, "side": side, "start": min(start, end),
                           "end": max(start, end)})
        risk = s.get("risk") if s.get("risk") in ("low", "medium", "high") else "low"
        steps.append({
            "id": f"s{i + 1}",
            "title": str(s.get("title") or f"Step {i + 1}")[:200],
            "summary": str(s.get("summary") or ""),
            "risk": risk,
            "risk_reason": str(s.get("risk_reason") or "") if risk != "low" else "",
            "ranges": ranges,
            "done": False,
        })
    if not steps:
        raise ValueError("The walkthrough had no steps.")
    return {"overview": str(data.get("overview") or ""), "steps": steps,
            "uncovered": uncovered(steps, files)}


def uncovered(steps: list[dict], files: list[FileDiff]) -> list[dict]:
    covered: set[tuple[str, str, int]] = set()
    for s in steps:
        for r in s["ranges"]:
            for n in range(r["start"], r["end"] + 1):
                covered.add((r["path"], r["side"], n))
    out: list[dict] = []
    for f in files:
        run: dict | None = None
        for side, n, anchor in _changed_lines(f):
            near = anchor is not None and ((f.path, "new", anchor) in covered
                                           or (f.path, "new", anchor - 1) in covered)
            if (f.path, side, n) in covered or near:
                run = None
                continue
            if run and run["side"] == side and run["end"] == n - 1:
                run["end"] = n
            else:
                run = {"path": f.path, "side": side, "start": n, "end": n}
                out.append(run)
    return out
