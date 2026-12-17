"""Render a review as Markdown: something to keep, paste into a PR, or hand back to the AI."""

from __future__ import annotations

import time


def _anchor(t: dict) -> str:
    if t["scope"] == "general":
        return "Whole change"
    if t["scope"] == "file":
        return f"`{t['path']}`"
    span = str(t["start"]) if t["start"] == t["end"] else f"{t['start']}-{t['end']}"
    side = " (old)" if t.get("side") == "old" else ""
    return f"`{t['path']}:{span}`{side}"


def _quote(text: str) -> str:
    return "\n".join("> " + ln if ln else ">" for ln in text.splitlines())


def to_markdown(state: dict, data: dict, include_answers: bool = True) -> str:
    files = state["files"]
    reviewed = data.get("reviewed", {})
    threads = data.get("threads", [])
    out = [f"# Review: {state['target']}", ""]
    out.append(f"_Exported {time.strftime('%Y-%m-%d %H:%M')} · {len(files)} files changed · "
               f"{sum(1 for f in files if f['path'] in reviewed)} marked reviewed · "
               f"{sum(1 for t in threads if t['status'] == 'open')} open threads_")
    out.append("")

    brief = (state.get("review") or {}).get("brief") or data.get("brief")
    if brief and brief.get("text"):
        out += ["## Author's brief", "", brief["text"].strip(), ""]

    w = (state.get("review") or {}).get("walkthrough") or data.get("walkthrough")
    if w and w.get("steps"):
        out += ["## Walkthrough", ""]
        if w.get("overview"):
            out += [w["overview"], ""]
        for i, st in enumerate(w["steps"], 1):
            mark = "x" if st.get("done") else " "
            ranges = ", ".join(f"`{r['path']}:{r['start']}-{r['end']}`" for r in st["ranges"])
            risk = f" ({st['risk']} risk: {st['risk_reason']})" if st["risk"] != "low" else ""
            out += [f"{i}. [{mark}] **{st['title']}**{risk}: {st['summary']} {ranges}".rstrip()]
        if w.get("uncovered"):
            out += ["", "Not covered by any step: " + ", ".join(
                f"`{r['path']}:{r['start']}-{r['end']}`" for r in w["uncovered"])]
        out.append("")

    order = {f["path"]: i for i, f in enumerate(files)}
    threads = sorted(
        threads,
        key=lambda t: (t["scope"] != "general", order.get(t.get("path") or "", 1e9),
                       t.get("start") or 0, t["created"]),
    )
    for status, title in (("open", "Open"), ("resolved", "Resolved")):
        group = [t for t in threads if t["status"] == status and t["entries"]]
        if not group:
            continue
        out += [f"## {title}", ""]
        for t in group:
            out.append(f"### {_anchor(t)}")
            if t.get("snippet"):
                out += ["", "```", t["snippet"], "```"]
            out.append("")
            for e in t["entries"]:
                if e["kind"] == "note":
                    out += [f"**Note:** {e['text']}", ""]
                elif e["kind"] == "question":
                    out += [f"**Q:** {e['text']}", ""]
                elif e["kind"] == "answer" and include_answers:
                    out += ["**Claude:**", "", _quote(e["text"]), ""]
    unreviewed = [f["path"] for f in files if f["path"] not in reviewed]
    if unreviewed:
        out += ["## Not yet reviewed", ""] + [f"- `{p}`" for p in unreviewed] + [""]
    return "\n".join(out)
