"""Ask questions through the local Claude Code CLI (`claude -p`), using its login.

Same event interface as `claude.Assistant`. Instead of replaying the message
history itself, it keeps one Claude Code session per thread and continues it
with `--resume`. Claude Code's own read-only tools (Read, Grep, Glob) replace
ours; no other tools, MCP servers, hooks or settings files are loaded.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .claude import SYSTEM_PROMPT

TOOLS = "Read,Grep,Glob"


def cli_available() -> bool:
    return shutil.which("claude") is not None


def describe_cli_tool(name: str, inp: dict) -> str:
    if name == "Read":
        path = inp.get("file_path", "?")
        if inp.get("offset") or inp.get("limit"):
            start = inp.get("offset") or 1
            return f"read {path}:{start}-{start + (inp.get('limit') or 0)}"
        return f"read {path}"
    if name == "Grep":
        where = inp.get("glob") or inp.get("path") or ""
        return f"search /{inp.get('pattern', '')}/" + (f" in {where}" if where else "")
    if name == "Glob":
        return f"list files {inp.get('pattern', '')}"
    return name


class CliAssistant:
    backend = "cli"

    def __init__(self, repo: Path, model: str | None = None, effort: str | None = None):
        self.repo = repo
        self.model = model
        self.effort = effort

    @property
    def label(self) -> str:
        return f"Claude Code CLI{f' ({self.model})' if self.model else ''}"

    def _command(self, session: str | None) -> list[str]:
        cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages",
               "--tools", TOOLS, "--allowedTools", TOOLS,
               "--system-prompt", SYSTEM_PROMPT,
               "--setting-sources", "", "--strict-mcp-config"]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        if session:
            cmd += ["--resume", session]
        return cmd

    def ask(self, history: list[dict], user_content: list[dict]) -> Iterator[tuple[str, Any]]:
        """`history` holds {"cli_session": id} markers; the last one is resumed."""
        session = next((m["cli_session"] for m in reversed(history) if "cli_session" in m), None)
        prompt = "\n\n".join(b["text"] for b in user_content if b.get("type") == "text")
        try:
            proc = subprocess.Popen(
                self._command(session), cwd=self.repo, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", bufsize=1)
        except FileNotFoundError:
            yield "error", "The `claude` command was not found on PATH."
            return

        # Feed the prompt from a thread so a large diff can't deadlock the pipes.
        def feed() -> None:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        threading.Thread(target=feed, daemon=True).start()
        stderr: list[str] = []
        threading.Thread(target=lambda: stderr.extend(proc.stderr), daemon=True).start()

        texts: list[str] = []
        emitted_text = False
        result: dict | None = None
        try:
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = ev.get("type")
                if kind == "stream_event":
                    e = ev.get("event", {})
                    if (e.get("type") == "content_block_start"
                            and e.get("content_block", {}).get("type") == "text" and emitted_text):
                        yield "text", "\n\n"  # separate prose from successive steps
                    d = e.get("delta", {})
                    if d.get("type") == "text_delta" and d.get("text"):
                        emitted_text = True
                        yield "text", d["text"]
                elif kind == "assistant":
                    for b in ev.get("message", {}).get("content", []):
                        if b.get("type") == "text" and b.get("text", "").strip():
                            texts.append(b["text"].strip())
                        elif b.get("type") == "tool_use":
                            yield "tool", describe_cli_tool(b.get("name", ""), b.get("input") or {})
                elif kind == "rate_limit_event":
                    info = ev.get("rate_limit_info", {})
                    if info.get("status") not in (None, "allowed"):
                        yield "notice", f"Claude Code usage limit: {info.get('status')}"
                elif kind == "result":
                    result = ev
            proc.wait()
        finally:
            if proc.poll() is None:  # browser went away mid-answer
                proc.kill()

        if result is None:
            tail = "".join(stderr).strip()[-600:]
            yield "error", f"claude exited with code {proc.returncode}" + (f": {tail}" if tail else "")
            return
        if result.get("is_error") or result.get("subtype") != "success":
            msg = result.get("result") or result.get("subtype") or "unknown error"
            if result.get("stop_reason") == "refusal":
                msg = "Claude declined to answer this question."
            yield "error", f"Claude Code: {msg}"
            return
        if result.get("stop_reason") == "max_tokens":
            yield "notice", "The answer was cut off at the output limit."

        u = result.get("usage") or {}
        usage = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                 "cache_read": u.get("cache_read_input_tokens", 0),
                 "cache_write": u.get("cache_creation_input_tokens", 0)}
        yield "done", {
            "text": "\n\n".join(texts) or (result.get("result") or ""),
            "messages": [{"cli_session": result["session_id"]}],
            "usage": usage,
        }
