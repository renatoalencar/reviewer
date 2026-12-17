"""Ask Claude about the code under review.

Claude gets the diff and the reviewer's selection up front, plus three read-only
tools over the repository so it can check claims (does this function exist? who
calls it?) instead of guessing. Everything it reads stays inside the repo root.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anthropic

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
MAX_TOOL_STEPS = 20
MAX_DIFF_CHARS = 600_000  # beyond this, send only the relevant file's diff
MAX_FILE_LINES = 3000
NO_CREDENTIALS = ("No valid Anthropic credentials. Set ANTHROPIC_API_KEY (or run "
                  "`ant auth login`), restart reviewer, and ask again.")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept the server-side `fallbacks: "default"` refusal fallback.
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2",
                   "claude-fable-5-1", "claude-sonnet-5-5"}

SYSTEM_PROMPT = """\
You are helping a person review code that an AI coding assistant wrote. They are \
reading the diff themselves and come to you to understand it and to check it. Your \
job is to make their judgment better informed, not to approve the change for them.

How to answer:
- Answer the question that was asked, first and directly. Then add only what they \
would want to know next.
- Ground every claim in the code and cite it as path:line. When an answer depends on \
code you have not been shown (a function's definition, its callers, a config value, \
a library's API), use the tools to look before you assert anything. If you could not \
verify something, say so plainly rather than presenting a guess as fact.
- AI-written code tends to fail in particular ways. Keep them in mind, but raise one \
only when you can point at it in this code, never as a generic checklist: calls to \
functions, methods, options or packages that do not exist or have a different \
signature; logic that reads plausibly but is wrong on edge cases; errors that are \
swallowed or replaced with silent defaults; tests that pass without exercising the \
behaviour (asserting on mocks, over-mocking); changes outside the stated scope; \
duplicated or dead code; comments and docstrings that describe something the code \
does not do.
- When an author brief is included, it is what the AI that wrote the change says it \
did. Do not take it on trust: point out where the code does not do what the brief \
says, and where the code does things the brief does not mention.
- Notes written by the reviewer are their own observations. Treat them as context, \
and say so if one looks mistaken.
- Be concise. Use Markdown, with fenced code blocks for code."""

TOOLS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": (
            "Read a file from the repository under review, with line numbers. Use it to "
            "check definitions, callers, configs and tests the diff depends on. Paths "
            "are relative to the repository root. By default reads the working tree; "
            "pass `ref` (e.g. 'HEAD' or a commit) to read the file as of that revision."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
                "ref": {"type": "string"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_code",
        "description": (
            "Search the repository with an extended regular expression (git grep -E). "
            "Returns matching lines as path:line:text, at most 200. Use it to find "
            "definitions, usages and similar existing code."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path_glob": {
                    "type": "string",
                    "description": "Optional pathspec glob to limit the search, e.g. 'src/**/*.py'.",
                },
                "ignore_case": {"type": "boolean"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_files",
        "description": "List files in the repository, optionally under a directory prefix.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {"prefix": {"type": "string"}},
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    pass


class RepoTools:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.is_git = (self.root / ".git").exists() or _run(
            ["git", "rev-parse", "--git-dir"], self.root
        )[0] == 0

    def _resolve(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise ToolError(f"{rel}: outside the repository")
        return p

    def run(self, name: str, args: dict) -> str:
        if name == "read_file":
            return self.read_file(**_check(args, {"path": str}, {"start_line": int,
                                                                  "end_line": int, "ref": str}))
        if name == "search_code":
            return self.search_code(**_check(args, {"pattern": str},
                                             {"path_glob": str, "ignore_case": bool}))
        if name == "list_files":
            return self.list_files(**_check(args, {}, {"prefix": str}))
        raise ToolError(f"unknown tool {name}")

    def read_file(self, path: str, start_line: int | None = None,
                  end_line: int | None = None, ref: str | None = None) -> str:
        if ref:
            if ref.startswith("-") or not re.fullmatch(r"[\w./~^@{}-]+", ref):
                raise ToolError(f"invalid ref {ref!r}")
            self._resolve(path)  # confinement check on the path itself
            code, out, err = _run(["git", "show", f"{ref}:{path}"], self.root)
            if code != 0:
                raise ToolError(err.strip() or f"cannot read {path} at {ref}")
            text = out
        else:
            p = self._resolve(path)
            if p.is_dir():
                raise ToolError(f"{path} is a directory; use list_files")
            if not p.is_file():
                raise ToolError(f"{path}: no such file")
            text = p.read_text(errors="replace")
        lines = text.splitlines()
        start = max(1, start_line or 1)
        end = min(len(lines), end_line or start + MAX_FILE_LINES - 1)
        if end - start + 1 > MAX_FILE_LINES:
            end = start + MAX_FILE_LINES - 1
        body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n[... file has {len(lines)} lines; showed {start}-{end}]" if end < len(lines) else ""
        return f"{path} ({len(lines)} lines)\n{body}{more}"

    def search_code(self, pattern: str, path_glob: str | None = None,
                    ignore_case: bool = False) -> str:
        if self.is_git:
            cmd = ["git", "grep", "-n", "-I", "-E", "--untracked", "--max-count=50"]
            if ignore_case:
                cmd.append("-i")
            cmd += ["-e", pattern, "--"]
            if path_glob:
                cmd.append(f":(glob){path_glob}")
            code, out, err = _run(cmd, self.root)
            if code == 1:
                return "No matches."
            if code != 0:
                raise ToolError(err.strip())
            lines = out.splitlines()
        else:
            rx = re.compile(pattern, re.I if ignore_case else 0)
            lines = []
            for rel in self._walk():
                if path_glob and not fnmatch.fnmatch(rel, path_glob):
                    continue
                try:
                    for i, line in enumerate((self.root / rel).read_text().splitlines(), 1):
                        if rx.search(line):
                            lines.append(f"{rel}:{i}:{line}")
                except (UnicodeDecodeError, OSError):
                    continue
        if not lines:
            return "No matches."
        shown = [ln[:300] for ln in lines[:200]]
        extra = f"\n[{len(lines) - 200} more matches not shown]" if len(lines) > 200 else ""
        return "\n".join(shown) + extra

    def list_files(self, prefix: str | None = None) -> str:
        if self.is_git:
            code, out, err = _run(["git", "ls-files", "--cached", "--others",
                                   "--exclude-standard"], self.root)
            if code != 0:
                raise ToolError(err.strip())
            files = out.splitlines()
        else:
            files = list(self._walk())
        if prefix:
            files = [f for f in files if f.startswith(prefix.lstrip("./"))]
        if len(files) > 1000:
            return "\n".join(files[:1000]) + f"\n[{len(files) - 1000} more files]"
        return "\n".join(files) or "No files."

    def _walk(self) -> Iterator[str]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"]
            for f in filenames:
                yield os.path.relpath(os.path.join(dirpath, f), self.root)


def _run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)
    return p.returncode, p.stdout, p.stderr


def _check(args: Any, required: dict[str, type], optional: dict[str, type]) -> dict:
    """Validate tool input ourselves: with eager input streaming the API does not."""
    if not isinstance(args, dict):
        raise ToolError("tool input must be an object")
    out = {}
    for key, typ in {**required, **optional}.items():
        if key not in args or args[key] is None:
            if key in required:
                raise ToolError(f"missing required field {key!r}")
            continue
        val = args[key]
        if typ is int and isinstance(val, bool) or not isinstance(val, typ):
            raise ToolError(f"field {key!r} must be {typ.__name__}")
        out[key] = val
    unknown = set(args) - set(out) - set(required) - set(optional)
    if unknown:
        raise ToolError(f"unknown fields {sorted(unknown)}")
    return out


def describe_tool_call(name: str, args: dict) -> str:
    if name == "read_file":
        rng = ""
        if args.get("start_line") or args.get("end_line"):
            rng = f":{args.get('start_line', 1)}-{args.get('end_line', '')}"
        at = f" @ {args['ref']}" if args.get("ref") else ""
        return f"read {args.get('path', '?')}{rng}{at}"
    if name == "search_code":
        where = f" in {args['path_glob']}" if args.get("path_glob") else ""
        return f"search /{args.get('pattern', '')}/{where}"
    if name == "list_files":
        return f"list files {args.get('prefix') or ''}".strip()
    return name


# --------------------------------------------------------------------------- context


def brief_block(brief: str) -> str:
    return ("The AI that wrote this change described it as follows. These are its "
            "claims, not verified facts: check them against the code.\n"
            f"<author_brief>\n{brief}\n</author_brief>")


def build_context(
    *,
    target: str,
    raw_diff: str,
    files_in_diff: list[str],
    thread: dict,
    file_diff_text: str | None,
    file_text: str | None,
    notes: list[str],
    question: str,
    brief: str | None = None,
) -> list[dict]:
    """Content blocks for the first question in a thread.

    The diff block comes first and carries a cache breakpoint, so every thread on
    the same diff reuses it from the prompt cache.
    """
    if len(raw_diff) <= MAX_DIFF_CHARS:
        diff_block = (f"The change under review ({target}). Full diff:\n\n"
                      f"<diff>\n{raw_diff}\n</diff>")
    else:
        listing = "\n".join(files_in_diff)
        diff_block = (
            f"The change under review ({target}) is too large to include in full "
            f"({len(raw_diff):,} characters). Files changed:\n{listing}\n\n"
            "Only the diff of the file being discussed is included below; use the tools "
            "to read anything else you need."
        )
    if brief:
        diff_block += "\n\n" + brief_block(brief)
    blocks: list[dict] = [{"type": "text", "text": diff_block,
                           "cache_control": {"type": "ephemeral"}}]

    parts: list[str] = []
    scope = thread["scope"]
    path = thread.get("path")
    if len(raw_diff) > MAX_DIFF_CHARS and file_diff_text:
        parts.append(f"<file_diff path=\"{path}\">\n{file_diff_text}\n</file_diff>")
    if scope in ("file", "lines") and file_text is not None:
        version = "before the change" if thread.get("side") == "old" else "after the change"
        lines = file_text.splitlines()
        if len(lines) <= MAX_FILE_LINES:
            numbered = "\n".join(f"{i:>5}  {ln}" for i, ln in enumerate(lines, 1))
            parts.append(f"Full content of {path} {version}:\n<file path=\"{path}\">\n"
                         f"{numbered}\n</file>")
        else:
            parts.append(f"{path} has {len(lines)} lines; read it with the tools as needed.")
    if scope == "lines":
        side = "removed/old" if thread["side"] == "old" else "new"
        span = (f"line {thread['start']}" if thread["start"] == thread["end"]
                else f"lines {thread['start']}-{thread['end']}")
        parts.append(f"The reviewer selected {span} of {path} ({side} side):\n"
                     f"<selection>\n{thread.get('snippet') or ''}\n</selection>")
    elif scope == "file":
        parts.append(f"The reviewer is asking about the changes to {path} as a whole.")
    else:
        parts.append("The reviewer is asking about the change set as a whole.")
    if notes:
        parts.append("The reviewer's notes so far:\n" + "\n".join(f"- {n}" for n in notes))
    parts.append(f"Question:\n{question}")
    blocks.append({"type": "text", "text": "\n\n".join(parts)})
    return blocks


def followup_content(notes: list[str], question: str) -> list[dict]:
    text = question
    if notes:
        text = ("New reviewer notes since your last answer:\n"
                + "\n".join(f"- {n}" for n in notes) + f"\n\nQuestion:\n{question}")
    return [{"type": "text", "text": text}]


# --------------------------------------------------------------------------- loop


class Assistant:
    backend = "api"

    def __init__(self, repo: Path, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT):
        self.tools = RepoTools(repo)
        self.model = model
        self.effort = effort
        self._client: anthropic.Anthropic | None = None

    @property
    def label(self) -> str:
        return f"Anthropic API ({self.model})"

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic()
        return self._client

    def _stream(self, messages: list[dict]):
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=64000,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},  # caches the growing conversation tail
        )
        if self.model in FALLBACK_MODELS:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return self.client.beta.messages.stream(**kwargs)

    def ask(self, history: list[dict], user_content: list[dict]) -> Iterator[tuple[str, Any]]:
        """Run one question to completion, yielding UI events.

        Events: ("text", str), ("tool", str), ("notice", str), ("error", str) and
        finally ("done", {"text", "messages", "usage"}) where `messages` are the
        new turns to append to the thread's conversation. Nothing is yielded as
        "done" on failure, so a failed question leaves the history untouched.
        """
        new: list[dict] = [{"role": "user", "content": user_content}]
        texts: list[str] = []
        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        json_retries = 0
        step = 0
        while step < MAX_TOOL_STEPS:
            step += 1
            try:
                with self._stream(history + new) as stream:
                    for event in stream:
                        if event.type == "text":
                            yield "text", event.text
                    msg = stream.get_final_message()
            except ValueError:
                # Eager input streaming produced unparseable tool JSON; re-issue the turn.
                json_retries += 1
                if json_retries > 2:
                    yield "error", "Claude produced malformed tool input repeatedly."
                    return
                yield "notice", "Retrying a malformed tool call..."
                step -= 1
                continue
            except anthropic.AuthenticationError:
                yield "error", NO_CREDENTIALS
                return
            except TypeError as e:
                # The SDK raises TypeError when no credential is configured at all.
                if "authentication" not in str(e):
                    raise
                yield "error", NO_CREDENTIALS
                return
            except anthropic.RateLimitError:
                yield "error", "Rate limited by the API. Wait a moment and ask again."
                return
            except anthropic.BadRequestError as e:
                yield "error", f"The API rejected the request: {e.message}"
                return
            except anthropic.APIStatusError as e:
                yield "error", f"API error {e.status_code}: {e.message}"
                return
            except anthropic.APIConnectionError:
                yield "error", "Could not reach the Anthropic API. Check your connection."
                return
            except anthropic.AnthropicError as e:  # e.g. no credentials configured at all
                yield "error", str(e)
                return
            json_retries = 0

            u = msg.usage
            usage["input"] += u.input_tokens or 0
            usage["output"] += u.output_tokens or 0
            usage["cache_read"] += u.cache_read_input_tokens or 0
            usage["cache_write"] += u.cache_creation_input_tokens or 0

            if msg.stop_reason == "refusal":
                yield "error", "Claude declined to answer this question."
                return

            # Replay the assistant turn exactly as returned (thinking blocks included).
            new.append({"role": "assistant",
                        "content": [b.to_dict() for b in msg.content]})
            step_text = "".join(b.text for b in msg.content if b.type == "text").strip()
            if step_text:
                texts.append(step_text)

            tool_uses = [b for b in msg.content if b.type == "tool_use"]
            if msg.stop_reason == "max_tokens":
                if tool_uses:
                    # Truncated tool call: don't run it, and don't keep the partial turn.
                    new.pop()
                    yield "error", "The answer hit the output limit mid tool call."
                    return
                yield "notice", "The answer was cut off at the output limit."
                break
            if msg.stop_reason != "tool_use" or not tool_uses:
                break

            results = []
            for tu in tool_uses:
                yield "tool", describe_tool_call(tu.name, tu.input if isinstance(tu.input, dict) else {})
                try:
                    out = self.tools.run(tu.name, tu.input)
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
                except ToolError as e:
                    results.append({"type": "tool_result", "tool_use_id": tu.id,
                                    "content": str(e), "is_error": True})
            new.append({"role": "user", "content": results})
            if texts:
                yield "text", "\n\n"  # separate prose from successive steps
        else:
            yield "notice", f"Stopped after {MAX_TOOL_STEPS} tool steps."

        if new[-1]["role"] != "assistant":
            # Ended on tool results (step cap): close the turn so history stays valid.
            new.append({"role": "assistant", "content": [
                {"type": "text", "text": "(Stopped: tool step limit reached.)"}]})
        yield "done", {"text": "\n\n".join(texts), "messages": new, "usage": usage}
