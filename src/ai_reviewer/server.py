"""Local HTTP server: serves the UI and a small JSON API. Binds to 127.0.0.1 only."""

from __future__ import annotations

import json
import secrets
import subprocess
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .claude import Assistant, build_context, followup_content
from .export import to_markdown
from .gitdiff import DiffSource, FileDiff, parse_diff
from .store import ReviewStore
from .structural import difft_path, structural_diff
from .symbols import outline
from .highlight import highlight_file, highlight_snippet
from . import walkthrough as wt

STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}


class App:
    def __init__(self, source: DiffSource, assistant: Assistant, brief: str | None = None):
        self.source = source
        self.assistant = assistant
        self.store = ReviewStore(source.repo, source.describe())
        if brief:
            self.store.set_brief(brief)
        self.token = secrets.token_urlsafe(18)
        self._lock = threading.Lock()
        self.raw_diff = ""
        self.files: list[FileDiff] = []
        self._outlines: dict[str, tuple[int, dict]] = {}
        self._highlights: dict[str, tuple[int, dict]] = {}
        self.refresh()

    @property
    def brief(self) -> str | None:
        return self.store.brief

    def refresh(self) -> None:
        raw = self.source.raw_diff()
        files = parse_diff(raw)
        with self._lock:
            self.raw_diff, self.files = raw, files

    def state(self) -> dict:
        return {
            "target": self.source.describe(),
            "repo": str(self.source.repo),
            "model": getattr(self.assistant, "label", "Claude"),
            "files": [f.to_dict() for f in self.files],
            "review": self._review_snapshot(),
            "diff_hash": wt.diff_hash(self.raw_diff),
            "difft": difft_path() is not None,
        }

    def _review_snapshot(self) -> dict:
        snap = self.store.snapshot()
        w = snap.get("walkthrough")
        if w:  # coverage is always against the diff as it is now
            snap["walkthrough"] = {**w, "uncovered": wt.uncovered(w["steps"], self.files)}
        return snap

    # ----------------------------------------------------------------- semantic views
    def outline(self, f: FileDiff) -> dict:
        old = "" if f.status == "added" else self.file_text(f.path, "old")
        new = "" if f.status == "deleted" else self.file_text(f.path, "new")
        key = hash((old, new))
        cached = self._outlines.get(f.path)
        if cached and cached[0] == key:
            return cached[1]
        result = outline(f.path, old, new)
        self._outlines[f.path] = (key, result)
        return result

    def highlight(self, path: str) -> dict:
        f = next((f for f in self.files if f.path == path), None)
        if f is None:
            return {"old": {}, "new": {}}
        old = "" if f.status == "added" else self.file_text(f.path, "old")
        new = "" if f.status == "deleted" else self.file_text(f.path, "new")
        key = hash((old, new, tuple(h.header for h in f.hunks)))
        cached = self._highlights.get(path)
        if cached and cached[0] == key:
            return cached[1]
        result = highlight_file(f, old, new)
        self._highlights[path] = (key, result)
        return result

    def outlines(self) -> dict[str, dict]:
        return {f.path: self.outline(f) for f in self.files if not f.binary}

    def structural(self, path: str, width: int, background: str) -> dict:
        f = next((f for f in self.files if f.path == path), None)
        if f is None:
            return {"error": "file not in diff"}
        old = "" if f.status == "added" else self.file_text(path, "old")
        new = "" if f.status == "deleted" else self.file_text(path, "new")
        if old is None or new is None:
            return {"error": "Structural view needs both versions of the file (not available "
                             "for patch input)."}
        return structural_diff(path, old, new, width=width, background=background)

    def walkthrough(self):
        """Ask for a walkthrough; yields progress events, then done/error."""
        content = wt.build_prompt(self.source.describe(), self.files, self.outlines(),
                                  brief=self.brief)
        steps = 0
        for kind, payload in self.assistant.ask([], content):
            if kind in ("tool", "notice"):
                yield kind, payload
            elif kind == "text":
                steps += len(payload)
                yield "progress", steps
            elif kind == "error":
                yield "error", payload
                return
            elif kind == "done":
                try:
                    result = wt.parse(payload["text"], self.files)
                except ValueError as e:
                    yield "error", str(e)
                    return
                result["diff_hash"] = wt.diff_hash(self.raw_diff)
                result["by"] = getattr(self.assistant, "label", "Claude")
                self.store.set_walkthrough(result)
                yield "done", self._review_snapshot()["walkthrough"]

    # ----------------------------------------------------------------- file text
    def file_text(self, path: str, side: str | None) -> str | None:
        """Content of `path` after (side new) or before (side old) the change."""
        f = next((f for f in self.files if f.path == path), None)
        if side == "old":
            if f is not None and f.status == "added":
                return ""
            old_path = (f.old_path if f and f.old_path else path)
            rev = self._old_rev()
            if rev is None:
                return None
            return _git_show(self.source.repo, rev, old_path)
        if f is not None and f.status == "deleted":
            return ""
        new_rev = self._new_rev()
        if new_rev == ":":
            return _git_show(self.source.repo, "", path, index=True)
        if new_rev:
            return _git_show(self.source.repo, new_rev, path)
        p = (self.source.repo / path).resolve()
        if self.source.repo.resolve() not in p.parents or not p.is_file():
            return None
        return p.read_text(errors="replace")

    def _old_rev(self) -> str | None:
        s = self.source
        if s.patch_file:
            return None
        if not s.revs:
            return "HEAD"
        r = s.revs[0]
        if "..." in r:
            a, b = r.split("...", 1)
            return _merge_base(s.repo, a or "HEAD", b or "HEAD")
        if ".." in r:
            return r.split("..", 1)[0] or "HEAD"
        return r

    def _new_rev(self) -> str | None:
        """None = working tree, ':' = index, otherwise a revision."""
        s = self.source
        if s.patch_file:
            return None
        if s.staged:
            return ":"
        if len(s.revs) == 2:
            return s.revs[1]
        if s.revs and ".." in s.revs[0]:
            return s.revs[0].split("..", 1)[1].lstrip(".") or "HEAD"
        return None

    def file_diff_text(self, path: str) -> str | None:
        marker = None
        chunks, cur = [], []
        for line in self.raw_diff.splitlines():
            if line.startswith("diff --git "):
                if cur and marker:
                    chunks.append("\n".join(cur))
                cur, marker = [line], line.endswith(f" b/{path}")
            elif cur is not None:
                cur.append(line)
        if cur and marker:
            chunks.append("\n".join(cur))
        return "\n".join(chunks) or None

    # ----------------------------------------------------------------- questions
    def ask(self, thread_id: str, question: str):
        store = self.store
        thread = store.thread(thread_id)
        history = _history_for(store.conversation(thread_id), self.assistant)
        # Notes added since Claude last answered in this thread.
        notes: list[str] = []
        for e in thread["entries"]:
            if e["kind"] == "answer":
                notes = []
            elif e["kind"] == "note":
                notes.append(e["text"])
        store.add_entry(thread_id, "you", "question", question)

        if not history:
            content = build_context(
                target=self.source.describe(),
                raw_diff=self.raw_diff,
                files_in_diff=[f.path for f in self.files],
                thread=thread,
                file_diff_text=self.file_diff_text(thread["path"]) if thread.get("path") else None,
                file_text=(self.file_text(thread["path"], thread.get("side"))
                           if thread.get("path") else None),
                notes=notes,
                question=question,
                brief=self.brief,
            )
        else:
            content = followup_content(notes, question)

        tools_used: list[str] = []
        try:
            yield from self._run_ask(thread_id, history, content, tools_used)
        except Exception as e:  # never leave a question silently unanswered
            entry = store.add_entry(thread_id, "claude", "error", f"Internal error: {e!r}")
            yield "error", entry

    def _run_ask(self, thread_id: str, history: list, content: list, tools_used: list):
        store = self.store
        for kind, payload in self.assistant.ask(history, content):
            if kind == "tool":
                tools_used.append(payload)
            if kind == "done":
                store.append_conversation(thread_id, payload["messages"])
                entry = store.add_entry(thread_id, "claude", "answer", payload["text"],
                                        tools=tools_used, usage=payload["usage"])
                yield "done", entry
            elif kind == "error":
                entry = store.add_entry(thread_id, "claude", "error", payload)
                yield "error", entry
            else:
                yield kind, payload


def _history_for(conversation: list[dict], assistant) -> list[dict]:
    """The part of a thread's history this backend can continue.

    API turns are role/content messages; CLI turns are {"cli_session": id}
    markers. If the thread was started on the other backend, return nothing so
    the question is asked with full context again.
    """
    if getattr(assistant, "backend", "api") == "cli":
        return [m for m in conversation if "cli_session" in m]
    return [m for m in conversation if "role" in m]


def _git_show(repo: Path, rev: str, path: str, index: bool = False) -> str | None:
    spec = f":{path}" if index else f"{rev}:{path}"
    p = subprocess.run(["git", "show", spec], cwd=repo, capture_output=True,
                       text=True, errors="replace")
    return p.stdout if p.returncode == 0 else None


def _merge_base(repo: Path, a: str, b: str) -> str | None:
    p = subprocess.run(["git", "merge-base", a, b], cwd=repo, capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None


# --------------------------------------------------------------------------- HTTP


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        # -- helpers
        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200) -> None:
            self._send(status, json.dumps(obj).encode(), "application/json")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        def _authorized(self) -> bool:
            # A custom header can't be sent cross-origin without a CORS preflight,
            # which we never answer, so other websites can't drive this API.
            return secrets.compare_digest(self.headers.get("X-Reviewer-Token", ""), app.token)

        # -- routes
        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if not self._authorized():
                return self._json({"error": "forbidden"}, 403)
            if path == "/api/state":
                return self._json(app.state())
            if path == "/api/export":
                md = to_markdown(app.state(), app.store.data)
                return self._send(200, md.encode(), "text/markdown; charset=utf-8")
            q = parse_qs(urlparse(self.path).query)
            if path == "/api/highlight":
                return self._json(app.highlight(q.get("path", [""])[0]))
            if path == "/api/symbols":
                return self._json(app.outlines())
            if path == "/api/structural":
                try:
                    width = int(q.get("width", ["160"])[0])
                except ValueError:
                    width = 160
                return self._json(app.structural(q.get("path", [""])[0], width,
                                                 q.get("bg", ["light"])[0]))
            if path == "/api/file":
                text = app.file_text(q.get("path", [""])[0], q.get("side", ["new"])[0])
                return self._json({"text": text})
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._authorized():
                return self._json({"error": "forbidden"}, 403)
            parts = urlparse(self.path).path.strip("/").split("/")
            try:
                body = self._body()
                if parts == ["api", "refresh"]:
                    app.refresh()
                    return self._json(app.state())
                if parts == ["api", "highlight-snippet"]:
                    return self._json({"html": highlight_snippet(body.get("lang", ""),
                                                                 body.get("code", ""))})
                if parts == ["api", "walkthrough"]:
                    return self._stream(app.walkthrough())
                if parts == ["api", "walkthrough", "step"]:
                    app.store.set_step_done(body["id"], bool(body["done"]))
                    return self._json({"ok": True})
                if parts == ["api", "reviewed"]:
                    app.store.set_reviewed(body["path"], bool(body["reviewed"]))
                    return self._json({"ok": True})
                if parts == ["api", "threads"]:
                    t = app.store.create_thread(
                        body["scope"], body.get("path"), body.get("side"),
                        body.get("start"), body.get("end"), body.get("snippet"))
                    if body.get("note"):
                        app.store.add_entry(t["id"], "you", "note", body["note"])
                    return self._json(_public(app.store.thread(t["id"])))
                if len(parts) >= 4 and parts[:2] == ["api", "threads"]:
                    tid, action = parts[2], parts[3]
                    if action == "note":
                        app.store.add_entry(tid, "you", "note", body["text"])
                    elif action == "edit":
                        app.store.update_entry(tid, body["entry"], body["text"])
                    elif action == "delete-entry":
                        app.store.delete_entry(tid, body["entry"])
                    elif action == "status":
                        app.store.set_status(tid, body["status"])
                    elif action == "delete":
                        app.store.delete_thread(tid)
                        return self._json({"ok": True})
                    elif action == "ask":
                        return self._ask(tid, body["question"])
                    else:
                        return self._json({"error": "unknown action"}, 404)
                    return self._json(_public(app.store.thread(tid)))
            except KeyError as e:
                return self._json({"error": f"missing or unknown {e}"}, 400)
            except (ValueError, RuntimeError) as e:
                return self._json({"error": str(e)}, 400)
            self._json({"error": "not found"}, 404)

        def _ask(self, tid: str, question: str) -> None:
            app.store.thread(tid)  # 400 via KeyError before we start streaming
            self._stream(app.ask(tid, question))

        def _stream(self, events) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                for kind, payload in _guarded(events):
                    data = json.dumps({"type": kind, "data": payload})
                    self.wfile.write(f"data: {data}\n\n".encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # browser went away; whatever finished was already saved

        def _static(self, name: str) -> None:
            if "/" in name or name.startswith("."):
                return self._json({"error": "not found"}, 404)
            try:
                data = resources.files("ai_reviewer.static").joinpath(name).read_bytes()
            except (FileNotFoundError, IsADirectoryError):
                return self._json({"error": "not found"}, 404)
            ctype = STATIC_TYPES.get(Path(name).suffix, "application/octet-stream")
            self._send(200, data, ctype)

    return Handler


def _guarded(events):
    """Turn an unexpected exception into an error event instead of a dead stream."""
    try:
        yield from events
    except Exception as e:
        yield "error", f"Internal error: {e!r}"


def _public(thread: dict) -> dict:
    return {k: v for k, v in thread.items() if k != "conversation"}


def serve(app: App, port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    httpd.daemon_threads = True
    return httpd
