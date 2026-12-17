"""Persist a review (threads, notes, Claude conversations, reviewed-file marks) as JSON."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any


def _now() -> float:
    return round(time.time(), 3)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:80] or "review"


class ReviewStore:
    """One JSON file per diff target under <repo>/.reviewer/reviews/.

    A thread is anchored to the whole change set (scope "general"), a file ("file"),
    or a line range on one side of a file's diff ("lines"). It keeps two histories:
    `entries`, what the UI shows, and `conversation`, the exact messages sent to
    Claude, which is only ever appended to so follow-up questions replay the
    original context byte for byte.
    """

    def __init__(self, repo: Path, target: str):
        root = repo / ".reviewer"
        (root / "reviews").mkdir(parents=True, exist_ok=True)
        ignore = root / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")
        self.path = root / "reviews" / f"{_slug(target)}.json"
        self._lock = threading.RLock()
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:
            self.data = {
                "version": 1,
                "target": target,
                "created": _now(),
                "reviewed": {},
                "threads": [],
            }
            self._save()

    # ------------------------------------------------------------------ io
    def _save(self) -> None:
        self.data["updated"] = _now()
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False))
        tmp.replace(self.path)

    def snapshot(self) -> dict:
        """The review as the UI sees it (without the raw API conversations)."""
        with self._lock:
            return {
                "target": self.data["target"],
                "reviewed": dict(self.data["reviewed"]),
                "threads": [
                    {k: v for k, v in t.items() if k != "conversation"}
                    for t in self.data["threads"]
                ],
                "walkthrough": self.data.get("walkthrough"),
                "brief": self.data.get("brief"),
            }

    # ------------------------------------------------------------------ brief
    def set_brief(self, text: str) -> None:
        """The author's description of the change; replaces any earlier one."""
        with self._lock:
            self.data["brief"] = {"text": text, "updated": _now()}
            self._save()

    @property
    def brief(self) -> str | None:
        with self._lock:
            b = self.data.get("brief")
            return b["text"] if b else None

    # ------------------------------------------------------------------ files
    def set_reviewed(self, path: str, reviewed: bool) -> None:
        with self._lock:
            if reviewed:
                self.data["reviewed"][path] = _now()
            else:
                self.data["reviewed"].pop(path, None)
            self._save()

    # ------------------------------------------------------------------ walkthrough
    def set_walkthrough(self, walkthrough: dict) -> None:
        with self._lock:
            self.data["walkthrough"] = {**walkthrough, "created": _now()}
            self._save()

    def set_step_done(self, step_id: str, done: bool) -> None:
        with self._lock:
            wt = self.data.get("walkthrough") or {}
            for s in wt.get("steps", []):
                if s["id"] == step_id:
                    s["done"] = done
                    self._save()
                    return
            raise KeyError(step_id)

    # ------------------------------------------------------------------ threads
    def thread(self, thread_id: str) -> dict:
        for t in self.data["threads"]:
            if t["id"] == thread_id:
                return t
        raise KeyError(thread_id)

    def create_thread(
        self,
        scope: str,
        path: str | None = None,
        side: str | None = None,
        start: int | None = None,
        end: int | None = None,
        snippet: str | None = None,
    ) -> dict:
        if scope not in ("general", "file", "lines"):
            raise ValueError(f"bad scope {scope!r}")
        if scope != "general" and not path:
            raise ValueError("path required")
        if scope == "lines" and (side not in ("old", "new") or not start or not end):
            raise ValueError("lines threads need side, start and end")
        t = {
            "id": uuid.uuid4().hex[:12],
            "scope": scope,
            "path": path,
            "side": side,
            "start": start,
            "end": end,
            "snippet": snippet,
            "status": "open",
            "created": _now(),
            "entries": [],
            "conversation": [],
        }
        with self._lock:
            self.data["threads"].append(t)
            self._save()
        return t

    def add_entry(self, thread_id: str, role: str, kind: str, text: str, **extra: Any) -> dict:
        entry = {"id": uuid.uuid4().hex[:12], "role": role, "kind": kind, "text": text,
                 "ts": _now(), **extra}
        with self._lock:
            self.thread(thread_id)["entries"].append(entry)
            self._save()
        return entry

    def update_entry(self, thread_id: str, entry_id: str, text: str) -> None:
        with self._lock:
            for e in self.thread(thread_id)["entries"]:
                if e["id"] == entry_id and e["role"] == "you" and e["kind"] == "note":
                    e["text"] = text
                    e["edited"] = _now()
                    self._save()
                    return
            raise KeyError(entry_id)

    def delete_entry(self, thread_id: str, entry_id: str) -> None:
        with self._lock:
            t = self.thread(thread_id)
            t["entries"] = [e for e in t["entries"] if e["id"] != entry_id]
            self._save()

    def set_status(self, thread_id: str, status: str) -> None:
        if status not in ("open", "resolved"):
            raise ValueError(status)
        with self._lock:
            self.thread(thread_id)["status"] = status
            self._save()

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            self.data["threads"] = [t for t in self.data["threads"] if t["id"] != thread_id]
            self._save()

    def conversation(self, thread_id: str) -> list[dict]:
        with self._lock:
            return list(self.thread(thread_id)["conversation"])

    def append_conversation(self, thread_id: str, messages: list[dict]) -> None:
        with self._lock:
            self.thread(thread_id)["conversation"].extend(messages)
            self._save()
