"""Collect a diff from git (or a patch file) and parse it into files, hunks and lines."""

from __future__ import annotations

import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
DIFF_FLAGS = ["--no-color", "--no-ext-diff", "-M", "--src-prefix=a/", "--dst-prefix=b/"]
MAX_UNTRACKED_BYTES = 1_000_000


@dataclass
class Line:
    kind: str  # " " context, "+" added, "-" removed
    old: int | None
    new: int | None
    text: str


@dataclass
class Hunk:
    header: str
    old_start: int
    new_start: int
    lines: list[Line] = field(default_factory=list)


@dataclass
class FileDiff:
    path: str
    old_path: str | None = None
    status: str = "modified"  # added | deleted | modified | renamed
    binary: bool = False
    hunks: list[Hunk] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DiffSource:
    """Where the diff comes from. `describe()` doubles as the review's identity."""

    repo: Path
    revs: list[str] = field(default_factory=list)
    staged: bool = False
    patch_file: str | None = None
    patch_text: str | None = None  # stdin patches are read once and kept
    context: int = 3

    def describe(self) -> str:
        if self.patch_file:
            return f"patch {self.patch_file}"
        if self.staged:
            return f"staged vs {self.revs[0] if self.revs else 'HEAD'}"
        if not self.revs:
            return "working tree vs HEAD"
        if len(self.revs) == 1 and ".." not in self.revs[0]:
            return f"working tree vs {self.revs[0]}"
        return " ".join(self.revs)

    def includes_untracked(self) -> bool:
        if self.patch_file or self.staged:
            return False
        return len(self.revs) <= 1 and not any(".." in r for r in self.revs)

    def raw_diff(self) -> str:
        if self.patch_file:
            if self.patch_text is None:
                self.patch_text = Path(self.patch_file).read_text(errors="replace")
            return self.patch_text
        args = ["diff", *DIFF_FLAGS, f"-U{self.context}"]
        if self.staged:
            args.append("--cached")
        revs = self.revs or [_head_or_empty(self.repo)]
        out = _git(self.repo, *args, *revs, "--")
        if self.includes_untracked():
            out += _untracked_diff(self.repo, self.context)
        return out


def _git(repo: Path, *args: str, ok_codes: tuple[int, ...] = (0,)) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        errors="replace",
    )
    if proc.returncode not in ok_codes:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _head_or_empty(repo: Path) -> str:
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=repo, capture_output=True
    )
    return "HEAD" if probe.returncode == 0 else EMPTY_TREE


def _untracked_diff(repo: Path, context: int) -> str:
    names = _git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    chunks = []
    for name in filter(None, names):
        path = repo / name
        if not path.is_file():
            continue
        if path.stat().st_size > MAX_UNTRACKED_BYTES:
            chunks.append(
                f"diff --git a/{name} b/{name}\nnew file mode 100644\n"
                f"Binary files /dev/null and b/{name} differ\n"
            )
            continue
        # --no-index exits 1 when the files differ, which is always the case here.
        chunks.append(
            _git(repo, "diff", "--no-index", *DIFF_FLAGS, f"-U{context}", "--",
                 "/dev/null", name, ok_codes=(0, 1))
        )
    return "".join(chunks)


def repo_root(start: Path) -> Path:
    try:
        return Path(_git(start, "rev-parse", "--show-toplevel").strip())
    except (RuntimeError, FileNotFoundError):
        return start.resolve()


# --------------------------------------------------------------------------- parsing

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


def _strip_prefix(p: str) -> str | None:
    p = p.split("\t", 1)[0]
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape")
    if p == "/dev/null":
        return None
    return p[2:] if p[:2] in ("a/", "b/") else p


def _paths_from_header(rest: str) -> tuple[str, str]:
    # "a/<p> b/<p>" when the path did not change: split exactly in half.
    if rest.startswith("a/") and (len(rest) - 3) % 2 == 0:
        n = (len(rest) - 3) // 2
        a, b = rest[2 : 2 + n], rest[5 + n :]
        if a == b and rest[2 + n : 5 + n] == " b/":
            return a, b
    a, _, b = rest.partition(" b/")
    return _strip_prefix(a) or a, b


def parse_diff(text: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    hunk: Hunk | None = None
    old_no = new_no = 0
    old_left = new_left = 0  # lines still owed to the current hunk, from its @@ header

    for raw in text.splitlines():
        if hunk is not None and (old_left > 0 or new_left > 0):
            kind = raw[:1] if raw else " "  # some tools strip the space on blank context lines
            if kind == "\\":
                continue  # "\ No newline at end of file"
            if kind == " ":
                hunk.lines.append(Line(" ", old_no, new_no, raw[1:]))
                old_no += 1
                new_no += 1
                old_left -= 1
                new_left -= 1
                continue
            if kind == "+":
                hunk.lines.append(Line("+", None, new_no, raw[1:]))
                new_no += 1
                new_left -= 1
                cur.additions += 1
                continue
            if kind == "-":
                hunk.lines.append(Line("-", old_no, None, raw[1:]))
                old_no += 1
                old_left -= 1
                cur.deletions += 1
                continue
            # Malformed/truncated hunk: fall through and treat as a header line.
        if raw.startswith("\\"):
            continue
        if raw.startswith("diff --git "):
            a, b = _paths_from_header(raw[len("diff --git ") :])
            cur = FileDiff(path=b, old_path=a if a != b else None)
            files.append(cur)
            hunk = None
            continue
        if cur is None or (hunk is not None and raw.startswith("--- ")):
            # Plain unified patches (no "diff --git") start each file at "--- ".
            if raw.startswith("--- "):
                cur = FileDiff(path="")
                files.append(cur)
            else:
                continue
        m = HUNK_RE.match(raw)
        if m:
            old_no, new_no = int(m.group(1)), int(m.group(3))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            hunk = Hunk(header=raw, old_start=old_no, new_start=new_no)
            cur.hunks.append(hunk)
            continue
        hunk = None
        if raw.startswith("new file mode"):
            cur.status = "added"
        elif raw.startswith("deleted file mode"):
            cur.status = "deleted"
        elif raw.startswith("rename from "):
            cur.status = "renamed"
            cur.old_path = raw[len("rename from ") :]
        elif raw.startswith("rename to "):
            cur.path = raw[len("rename to ") :]
        elif raw.startswith("Binary files ") or raw == "GIT binary patch":
            cur.binary = True
        elif raw.startswith("--- "):
            old = _strip_prefix(raw[4:])
            if old is None:
                cur.status = "added"
            elif cur.old_path is None and old != cur.path:
                cur.old_path = old
        elif raw.startswith("+++ "):
            new = _strip_prefix(raw[4:])
            if new is None:
                cur.status = "deleted"
                cur.path = cur.old_path or cur.path
            else:
                cur.path = new
                if cur.old_path == new:
                    cur.old_path = None

    for f in files:
        if f.status == "modified" and f.old_path and f.old_path != f.path:
            f.status = "renamed"
        if f.status == "deleted" and not f.path:
            f.path = f.old_path or "?"
    return files

