import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_reviewer.claude import Assistant, RepoTools, ToolError, build_context
from ai_reviewer.export import to_markdown
from ai_reviewer.gitdiff import DiffSource, parse_diff
from ai_reviewer.server import App
from ai_reviewer.store import ReviewStore


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n\n\nprint(add(1, 2))\n")
    (tmp_path / "old_name.txt").write_text("".join(f"line {i}\n" for i in range(20)))
    (tmp_path / "gone.txt").write_text("bye\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "init")
    # The "AI" edits: modify, rename, delete, add an untracked file.
    (tmp_path / "app.py").write_text(
        "def add(a, b):\n    # -- a/ looks like a header but is code\n    return a + b + 0\n\n\nprint(add(1, 2))\n")
    git(tmp_path, "mv", "old_name.txt", "new name.txt")
    git(tmp_path, "rm", "-q", "gone.txt")
    (tmp_path / "helper.py").write_text("import nonexistent\n")
    return tmp_path


def test_parse_working_tree(repo: Path):
    src = DiffSource(repo=repo)
    files = {f.path: f for f in parse_diff(src.raw_diff())}
    assert set(files) == {"app.py", "new name.txt", "gone.txt", "helper.py"}
    app = files["app.py"]
    assert (app.additions, app.deletions) == (2, 1)
    added = [(ln.new, ln.text) for h in app.hunks for ln in h.lines if ln.kind == "+"]
    assert added == [(2, "    # -- a/ looks like a header but is code"), (3, "    return a + b + 0")]
    assert files["new name.txt"].status == "renamed"
    assert files["new name.txt"].old_path == "old_name.txt"
    assert files["gone.txt"].status == "deleted"
    assert files["helper.py"].status == "added"
    assert files["helper.py"].hunks[0].lines[0].new == 1


def test_parse_line_that_looks_like_header():
    patch = (
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n"
        "--- a/not-a-header\n+++ b/also-code\n keep\n"
    )
    [f] = parse_diff(patch)
    assert [ln.kind for ln in f.hunks[0].lines] == ["-", "+", " "]
    assert f.hunks[0].lines[0].text == "-- a/not-a-header"


def test_plain_unified_patch():
    patch = "--- a/f.c\n+++ b/f.c\n@@ -1 +1 @@\n-x\n+y\n--- a/g.c\n+++ b/g.c\n@@ -3,0 +4 @@\n+z\n"
    files = parse_diff(patch)
    assert [f.path for f in files] == ["f.c", "g.c"]
    assert files[1].hunks[0].lines[0].new == 4


def test_store_roundtrip(tmp_path: Path):
    s = ReviewStore(tmp_path, "working tree vs HEAD")
    t = s.create_thread("lines", "a.py", "new", 3, 5, "+x")
    s.add_entry(t["id"], "you", "note", "suspicious")
    s.append_conversation(t["id"], [{"role": "user", "content": "q"}])
    s.set_reviewed("a.py", True)
    again = ReviewStore(tmp_path, "working tree vs HEAD")
    snap = again.snapshot()
    assert snap["reviewed"].keys() == {"a.py"}
    assert "conversation" not in snap["threads"][0]
    assert again.conversation(t["id"]) == [{"role": "user", "content": "q"}]
    assert (tmp_path / ".reviewer" / ".gitignore").read_text() == "*\n"
    with pytest.raises(ValueError):
        s.create_thread("lines", "a.py")


def test_tools_confined(repo: Path):
    tools = RepoTools(repo)
    assert "return a + b + 0" in tools.read_file("app.py")
    assert "return a + b\n" in tools.read_file("app.py", ref="HEAD") + "\n"
    with pytest.raises(ToolError):
        tools.read_file("../etc/passwd")
    with pytest.raises(ToolError):
        tools.read_file("app.py", ref="--output=/tmp/x")
    assert "helper.py:1:import nonexistent" in tools.search_code("nonexistent")
    assert tools.search_code("zzz_no_match") == "No matches."
    with pytest.raises(ToolError):
        tools.run("read_file", {"path": 3})


def test_build_context_has_cached_diff_first():
    thread = {"scope": "lines", "path": "a.py", "side": "new", "start": 2, "end": 3, "snippet": "+x"}
    blocks = build_context(target="t", raw_diff="DIFF", files_in_diff=["a.py"], thread=thread,
                           file_diff_text=None, file_text="a\nb\nc\n", notes=["n1"], question="why?")
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert "DIFF" in blocks[0]["text"]
    body = blocks[1]["text"]
    assert "lines 2-3 of a.py" in body and "- n1" in body and body.endswith("why?")


# ---------------------------------------------------------------- tool loop with a fake API


class Block(SimpleNamespace):
    def to_dict(self):
        return {k: v for k, v in vars(self).items()}


class FakeStream:
    def __init__(self, msg):
        self.msg = msg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for b in self.msg.content:
            if b.type == "text":
                yield SimpleNamespace(type="text", text=b.text)

    def get_final_message(self):
        return self.msg


def fake_msg(stop, *blocks):
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
    return SimpleNamespace(stop_reason=stop, content=list(blocks), usage=usage)


def test_tool_loop(repo: Path):
    a = Assistant(repo)
    replies = iter([
        fake_msg("tool_use", Block(type="text", text="Let me check."),
                 Block(type="tool_use", id="tu1", name="search_code", input={"pattern": "def add"})),
        fake_msg("end_turn", Block(type="text", text="`add` is defined at app.py:1.")),
    ])
    sent = []

    def fake_stream(messages):
        sent.append(list(messages))
        return FakeStream(next(replies))

    a._stream = fake_stream
    events = list(a.ask([], [{"type": "text", "text": "q"}]))
    kinds = [k for k, _ in events]
    assert kinds.count("tool") == 1 and kinds[-1] == "done"
    done = events[-1][1]
    assert done["text"] == "Let me check.\n\n`add` is defined at app.py:1."
    roles = [m["role"] for m in done["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]
    tool_result = done["messages"][2]["content"][0]
    assert tool_result["tool_use_id"] == "tu1" and "app.py:1:def add" in tool_result["content"]
    # Second request replays the first turn exactly (append-only history).
    assert sent[1][:2] == done["messages"][:2]
    assert done["usage"]["input"] == 20


def test_refusal_is_not_persisted(repo: Path):
    a = Assistant(repo)
    a._stream = lambda m: FakeStream(fake_msg("refusal"))
    events = list(a.ask([], [{"type": "text", "text": "q"}]))
    assert [k for k, _ in events] == ["error"]


def test_app_ask_and_export(repo: Path):
    class StubAssistant:
        model = "stub"

        def ask(self, history, content):
            self.content = content
            yield "text", "hi"
            yield "done", {"text": "It adds.", "usage": {}, "messages": [
                {"role": "user", "content": content},
                {"role": "assistant", "content": [{"type": "text", "text": "It adds."}]}]}

    stub = StubAssistant()
    app = App(DiffSource(repo=repo), stub)
    t = app.store.create_thread("lines", "app.py", "new", 2, 3, "+x")
    app.store.add_entry(t["id"], "you", "note", "why + 0?")
    list(app.ask(t["id"], "What changed?"))
    first = stub.content[1]["text"]
    assert "return a + b + 0" in first  # current file content was included
    assert "why + 0?" in first          # pending note was included
    list(app.ask(t["id"], "And?"))
    assert stub.content == [{"type": "text", "text": "And?"}]  # follow-up, no new notes
    assert app.file_text("app.py", "old").startswith("def add(a, b):\n    return a + b\n")
    md = to_markdown(app.state(), app.store.data)
    assert "`app.py:2-3`" in md and "**Note:** why + 0?" in md and "> It adds." in md


# ---------------------------------------------------------------- Claude Code CLI backend

FIXTURE = Path(__file__).parent / "fixtures" / "cli_stream.jsonl"


def fake_claude(tmp_path: Path, monkeypatch, script: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "claude"
    exe.write_text("#!/bin/sh\n" + script)
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return tmp_path / "args.txt"


def test_cli_backend_streams_real_output(repo: Path, tmp_path: Path, monkeypatch):
    from ai_reviewer.cli_backend import CliAssistant

    args = fake_claude(tmp_path, monkeypatch,
                       f'printf "%s\\n" "$@" > {tmp_path}/args.txt; cat > {tmp_path}/stdin.txt; '
                       f'cat {FIXTURE}\n')
    a = CliAssistant(repo, model="haiku")
    events = list(a.ask([{"cli_session": "old-session"}], [{"type": "text", "text": "where is mean?"}]))
    kinds = [k for k, _ in events]
    tools = [v for k, v in events if k == "tool"]
    assert len(tools) == 1 and tools[0].startswith("search /def mean")
    assert kinds[-1] == "done"
    done = events[-1][1]
    assert "calc.py" in done["text"]
    assert done["messages"] == [{"cli_session": "07db4f28-b8ac-4d1d-810a-19d43ac9c1fc"}]
    streamed = "".join(v for k, v in events if k == "text")
    assert "defined in" in streamed
    argv = args.read_text().splitlines()
    assert argv[argv.index("--resume") + 1] == "old-session"
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert (tmp_path / "stdin.txt").read_text() == "where is mean?"


def test_cli_backend_failure(repo: Path, tmp_path: Path, monkeypatch):
    from ai_reviewer.cli_backend import CliAssistant

    fake_claude(tmp_path, monkeypatch, 'cat >/dev/null; echo "Not logged in" >&2; exit 1\n')
    events = list(CliAssistant(repo).ask([], [{"type": "text", "text": "q"}]))
    assert events == [("error", "claude exited with code 1: Not logged in")]


def test_history_is_backend_specific():
    from ai_reviewer.server import _history_for

    conv = [{"role": "user", "content": "x"}, {"cli_session": "s1"}]
    assert _history_for(conv, SimpleNamespace(backend="cli")) == [{"cli_session": "s1"}]
    assert _history_for(conv, SimpleNamespace(backend="api")) == [{"role": "user", "content": "x"}]


# ---------------------------------------------------------------- semantic views

def test_symbol_outline():
    from ai_reviewer.symbols import outline

    old = ("class A:\n    def f(self):\n        return 1\n    def g(self):\n        return 2\n"
           "def old_name(a):\n    total = a * 2\n    return total + len(str(a))\ndef gone():\n    pass\ndef fmt(a,b):\n    return a+b\n")
    new = ("class A:\n    def f(self):\n        return 10\n    def g(self):\n        return 2\n"
           "def new_name(a):\n    total = a * 2\n    return total + len(str(a))\ndef fmt(a, b):\n    return a + b\ndef fresh():\n    pass\n")
    got = {(c["status"], c["qualname"]) for c in outline("m.py", old, new)["changes"]}
    assert got == {("modified", "A.f"), ("renamed", "new_name"), ("whitespace", "fmt"),
                   ("removed", "gone"), ("added", "fresh")}  # A itself and A.g unchanged
    assert outline("notes.txt", "a", "b")["language"] is None


def test_ansi_to_html():
    from ai_reviewer.structural import ansi_to_html

    html = ansi_to_html("\x1b[1;31mold<x>\x1b[0m same \x1b[38;2;10;20;30mrgb\x1b[39m")
    assert '<span class="ansi-fg-red ansi-bold">old&lt;x&gt;</span>' in html
    assert ' same <span style="color:#0a141e">rgb</span>' in html


def test_structural_uses_difft(repo: Path, tmp_path: Path, monkeypatch):
    from ai_reviewer.structural import structural_diff

    monkeypatch.setenv("PATH", "/nonexistent")
    assert "not installed" in structural_diff("a.py", "x", "y")["error"]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "difft").write_text(
        '#!/bin/sh\nfor last; do :; done\nprintf "%s --- Python\\n\\033[32mok\\033[0m\\n" "$last"\n')
    (bindir / "difft").chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    r = structural_diff("src/a.py", "x", "y")
    assert r["html"].startswith("src/a.py --- Python")  # temp path replaced by the real one
    assert '<span class="ansi-fg-green">ok</span>' in r["html"]


def test_walkthrough_parse_and_coverage(repo: Path):
    from ai_reviewer import walkthrough as wt

    files = parse_diff(DiffSource(repo=repo).raw_diff())
    prompt = wt.build_prompt("t", files, {})[0]["text"]
    assert "    2 +    # -- a/ looks like a header but is code" in prompt.replace("     ", "    ")
    reply = """Here you go:
```json
{"overview": "Tweaks add.", "steps": [
 {"title": "Change add", "summary": "Adds `+ 0`.", "risk": "medium", "risk_reason": "why?",
  "ranges": [{"path": "app.py", "side": "new", "start": 2, "end": 3},
             {"path": "nope.py", "side": "new", "start": 1, "end": 1}]}]}
```"""
    w = wt.parse(reply, files)
    [step] = w["steps"]
    assert step["ranges"] == [{"path": "app.py", "side": "new", "start": 2, "end": 3}]
    uncovered = {(u["path"], u["side"]) for u in w["uncovered"]}
    assert ("app.py", "old") not in uncovered  # removed line sits inside the covered rewrite
    assert ("gone.txt", "old") in uncovered    # a deleted file no step mentions
    assert ("helper.py", "new") in uncovered
    with pytest.raises(ValueError):
        wt.parse("no json here", files)


def test_app_walkthrough_saves(repo: Path):
    class Stub:
        def ask(self, history, content):
            yield "text", "..."
            yield "done", {"text": '{"overview": "o", "steps": [{"title": "t", "summary": "s",'
                                   ' "ranges": [{"path": "app.py", "start": 1, "end": 6}]}]}',
                           "messages": [], "usage": {}}

    app = App(DiffSource(repo=repo), Stub())
    events = list(app.walkthrough())
    assert events[-1][0] == "done"
    assert app.store.snapshot()["walkthrough"]["steps"][0]["title"] == "t"
    app.store.set_step_done("s1", True)
    assert "1. [x] **t**" in to_markdown(app.state(), app.store.data)
    outlines = app.outlines()
    assert {c["qualname"] for c in outlines["app.py"]["changes"]} == {"add"}


# ---------------------------------------------------------------- syntax highlighting

def test_highlight_whole_file_context():
    from ai_reviewer.highlight import highlight_file

    old = 'x = 1\n'
    new = 'x = 1\ns = """first\n<second>\n"""\ndef f():\n    return 2  # done\n'
    f = parse_diff("diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1 +1,6 @@\n x = 1\n"
                   '+s = """first\n+<second>\n+"""\n+def f():\n+    return 2  # done\n')[0]
    hl = highlight_file(f, old, new)
    assert hl["language"] == "Python"
    # Line 3 is inside a multi-line string: it must be coloured as a string and escaped.
    assert hl["new"][3] == '<span class="hl-s">&lt;second&gt;</span>'
    assert '<span class="hl-k">def</span>' in hl["new"][5]
    assert '<span class="hl-c"># done</span>' in hl["new"][6]
    assert set(hl["old"]) == {1}


def test_highlight_fallbacks():
    from ai_reviewer.highlight import highlight_file, highlight_snippet

    f = parse_diff("diff --git a/x.unknownext b/x.unknownext\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n")[0]
    assert highlight_file(f, "a\n", "b\n")["language"] is None
    g = parse_diff("diff --git a/g.go b/g.go\n--- a/g.go\n+++ b/g.go\n@@ -1 +1 @@\n-func a() {}\n+func b() {}\n")[0]
    hl = highlight_file(g, None, None)  # patch input: lex the hunk lines themselves
    assert "hl-k" in hl["new"][1] and "hl-k" in hl["old"][1]
    assert highlight_snippet("python", "def f(): pass").startswith('<span class="hl-k">def</span>')
    assert highlight_snippet("nosuchlang", "x") is None


# ---------------------------------------------------------------- author brief


def test_build_context_puts_brief_in_cached_block():
    thread = {"scope": "general"}
    kw = dict(target="t", raw_diff="DIFF", files_in_diff=["a.py"], thread=thread,
              file_diff_text=None, file_text=None, notes=[], question="q")
    plain = build_context(**kw)
    with_brief = build_context(**kw, brief="Adds X; Y untested")
    assert "author_brief" not in plain[0]["text"]
    assert with_brief[0]["cache_control"] == {"type": "ephemeral"}
    assert "<author_brief>\nAdds X; Y untested\n</author_brief>" in with_brief[0]["text"]
    assert "claims, not verified facts" in with_brief[0]["text"]
    assert with_brief[1] == plain[1]


def test_walkthrough_prompt_includes_brief(repo: Path):
    from ai_reviewer import walkthrough as wt
    files = parse_diff(DiffSource(repo=repo).raw_diff())
    assert "author_brief" not in wt.build_prompt("t", files, {})[0]["text"]
    assert "<author_brief>\nWHY\n</author_brief>" in wt.build_prompt("t", files, {}, brief="WHY")[0]["text"]


def test_brief_saved_kept_and_exported(repo: Path):
    class StubAssistant:
        def ask(self, history, content):
            self.content = content
            yield "done", {"text": "ok", "usage": {}, "messages": []}

    App(DiffSource(repo=repo), StubAssistant(), brief="first")
    stub = StubAssistant()
    app = App(DiffSource(repo=repo), stub)  # no brief: keeps the saved one
    assert app.brief == "first"
    assert app.state()["review"]["brief"]["text"] == "first"
    t = app.store.create_thread("general", None, None, None, None, None)
    list(app.ask(t["id"], "q"))
    assert "<author_brief>\nfirst\n</author_brief>" in stub.content[0]["text"]
    app = App(DiffSource(repo=repo), stub, brief="second")
    assert ReviewStore(repo, DiffSource(repo=repo).describe()).brief == "second"
    md = to_markdown(app.state(), app.store.data)
    assert "## Author's brief\n\nsecond\n" in md


def test_cli_brief_options(repo: Path, tmp_path: Path, monkeypatch, capsys):
    from ai_reviewer import cli
    with pytest.raises(SystemExit):
        cli.main(["-C", str(repo), "--patch", "-", "--brief-file", "-"])
    with pytest.raises(SystemExit):
        cli.main(["-C", str(repo), "--brief", "a", "--brief-file", "b"])
    brief = tmp_path / "brief.md"
    brief.write_text("  From a file.\n\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert cli.main(["-C", str(repo), "--brief-file", str(brief), "--export"]) == 0
    assert "## Author's brief\n\nFrom a file.\n" in capsys.readouterr().out
