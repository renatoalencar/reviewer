"""Structural diff of one file via difftastic (`difft`), rendered from ANSI to HTML."""

from __future__ import annotations

import html
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
# Non-colour escapes (cursor moves, OSC links); SGR ("...m") is handled separately.
OTHER_ESC_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]|\x1b\][^\x07]*\x07")


def difft_path() -> str | None:
    return shutil.which("difft")


def structural_diff(path: str, old: str, new: str, width: int = 160,
                    background: str = "light", display: str = "side-by-side") -> dict:
    exe = difft_path()
    if not exe:
        return {"error": "difftastic is not installed. Install it (e.g. `sudo pacman -S "
                         "difftastic`, `brew install difftastic`, or `cargo install "
                         "difftastic`), then reload."}
    name = Path(path).name or "file"
    with tempfile.TemporaryDirectory(prefix="reviewer-difft-") as tmp:
        a = Path(tmp, "a", name)
        b = Path(tmp, "b", name)
        a.parent.mkdir()
        b.parent.mkdir()
        a.write_text(old)
        b.write_text(new)
        cmd = [exe, "--color", "always", "--display", display,
               "--width", str(max(60, min(width, 400))),
               "--background", "dark" if background == "dark" else "light",
               "--syntax-highlight", "on", str(a), str(b)]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                               timeout=60)
        except subprocess.TimeoutExpired:
            return {"error": "difftastic timed out on this file."}
        if p.returncode not in (0, 1):
            return {"error": f"difft failed: {p.stderr.strip()[-500:]}"}
        out = p.stdout
        # difft's header names the temp files; replace them with the real path.
        out = out.replace(str(a), path).replace(str(b), path)
    plain = SGR_RE.sub("", out)
    note = None
    if "No syntactic changes" in plain or "No changes" in plain:
        note = "No syntactic changes: the edits to this file are formatting only."
    return {"html": ansi_to_html(out), "note": note}


_BASIC = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]


def ansi_to_html(text: str) -> str:
    """Convert SGR-coloured text to <span>s. 16 colours map to CSS classes so the
    page theme decides the actual colours; 256/truecolour become inline styles."""
    text = OTHER_ESC_RE.sub("", text)
    out: list[str] = []
    state: dict[str, str | bool | None] = {}
    pos = 0
    open_span = False

    def span_open() -> str:
        cls, style = [], []
        for key in ("fg", "bg"):
            v = state.get(key)
            if isinstance(v, str):
                if v.startswith("#"):
                    style.append(f"{'color' if key == 'fg' else 'background'}:{v}")
                else:
                    cls.append(f"ansi-{key}-{v}")
        for flag in ("bold", "dim", "italic", "underline"):
            if state.get(flag):
                cls.append(f"ansi-{flag}")
        if not cls and not style:
            return ""
        attrs = f' class="{" ".join(cls)}"' if cls else ""
        attrs += f' style="{";".join(style)}"' if style else ""
        return f"<span{attrs}>"

    for m in SGR_RE.finditer(text):
        if m.start() > pos:
            out.append(html.escape(text[pos : m.start()]))
        pos = m.end()
        _apply_sgr(state, m.group(1))
        if open_span:
            out.append("</span>")
            open_span = False
        tag = span_open()
        if tag:
            out.append(tag)
            open_span = True
    out.append(html.escape(text[pos:]))
    if open_span:
        out.append("</span>")
    return "".join(out)


def _color(codes: list[int], i: int) -> tuple[str | None, int]:
    """Parse 38;5;n / 38;2;r;g;b starting at codes[i] (the 5 or 2). Returns (css, consumed)."""
    if i < len(codes) and codes[i] == 5 and i + 1 < len(codes):
        n = codes[i + 1]
        if n < 8:
            return _BASIC[n], 2
        if n < 16:
            return "bright-" + _BASIC[n - 8], 2
        if n < 232:
            n -= 16
            r, g, b = (n // 36) % 6, (n // 6) % 6, n % 6
            conv = lambda v: 0 if v == 0 else 55 + v * 40  # noqa: E731
            return f"#{conv(r):02x}{conv(g):02x}{conv(b):02x}", 2
        v = 8 + (n - 232) * 10
        return f"#{v:02x}{v:02x}{v:02x}", 2
    if i < len(codes) and codes[i] == 2 and i + 3 < len(codes):
        r, g, b = codes[i + 1 : i + 4]
        return f"#{r:02x}{g:02x}{b:02x}", 4
    return None, 0


def _apply_sgr(state: dict, params: str) -> None:
    codes = [int(c) if c else 0 for c in params.split(";")] if params else [0]
    i = 0
    while i < len(codes):
        c = codes[i]
        if c == 0:
            state.clear()
        elif c == 1:
            state["bold"] = True
        elif c == 2:
            state["dim"] = True
        elif c == 3:
            state["italic"] = True
        elif c == 4:
            state["underline"] = True
        elif c == 22:
            state["bold"] = state["dim"] = False
        elif c == 23:
            state["italic"] = False
        elif c == 24:
            state["underline"] = False
        elif 30 <= c <= 37:
            state["fg"] = _BASIC[c - 30]
        elif 90 <= c <= 97:
            state["fg"] = "bright-" + _BASIC[c - 90]
        elif 40 <= c <= 47:
            state["bg"] = _BASIC[c - 40]
        elif 100 <= c <= 107:
            state["bg"] = "bright-" + _BASIC[c - 100]
        elif c == 39:
            state["fg"] = None
        elif c == 49:
            state["bg"] = None
        elif c in (38, 48):
            css, used = _color(codes, i + 1)
            if css:
                state["fg" if c == 38 else "bg"] = css
            i += used
        i += 1
