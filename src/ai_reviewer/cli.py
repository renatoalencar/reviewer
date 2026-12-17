"""reviewer: open a local review UI for a diff."""

from __future__ import annotations

import argparse
import hashlib
import sys
import webbrowser
from pathlib import Path

import os

from .claude import DEFAULT_EFFORT, DEFAULT_MODEL, Assistant
from .cli_backend import CliAssistant, cli_available
from .export import to_markdown
from .gitdiff import DiffSource, repo_root
from .server import App, serve

EPILOG = """\
examples:
  reviewer                      uncommitted changes (incl. new files) vs HEAD
  reviewer main                 working tree vs main
  reviewer main...feature       what the feature branch added since it forked
  reviewer HEAD~3..HEAD         the last three commits
  reviewer --staged             only what is staged
  gh pr diff 42 | reviewer --patch -
  reviewer --export > review.md write the saved notes and answers as Markdown
  reviewer --brief-file brief.md  include the author's description of the change
"""

MAX_BRIEF_CHARS = 20_000


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="reviewer",
        description="Review a diff in your browser: take notes on lines and ask Claude about the code.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("revs", nargs="*", help="revisions or a range, as for `git diff`")
    ap.add_argument("--staged", action="store_true", help="review staged changes only")
    ap.add_argument("--patch", metavar="FILE", help="review a patch file ('-' for stdin)")
    ap.add_argument("-C", "--repo", default=".", help="repository path (default: current dir)")
    ap.add_argument("-U", "--context", type=int, default=5, help="context lines (default 5)")
    ap.add_argument("--port", type=int, default=0, help="port (default: any free port)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser")
    ap.add_argument("--backend", choices=["auto", "cli", "api"], default="auto",
                    help="cli: your local Claude Code login (`claude -p`); api: ANTHROPIC_API_KEY. "
                         "auto (default): api if an API key is set, else cli")
    ap.add_argument("--model", help=f"Claude model (api default {DEFAULT_MODEL}; "
                                     "cli default: your Claude Code default, e.g. opus, sonnet)")
    ap.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"],
                    help=f"how hard Claude thinks (api default {DEFAULT_EFFORT}; "
                         "cli default: your Claude Code setting)")
    brief_group = ap.add_mutually_exclusive_group()
    brief_group.add_argument("--brief", metavar="TEXT",
                             help="the author's description of the change (Markdown): shown in "
                                  "the UI, saved with the review, and given to Claude as claims to check")
    brief_group.add_argument("--brief-file", metavar="FILE",
                             help="read the brief from a file ('-' for stdin)")
    ap.add_argument("--export", action="store_true",
                    help="print the saved review as Markdown and exit")
    args = ap.parse_args(argv)
    if args.brief_file == "-" and args.patch == "-":
        ap.error("--brief-file - and --patch - cannot both read stdin")

    brief = args.brief
    if args.brief_file:
        try:
            brief = (sys.stdin.read() if args.brief_file == "-"
                     else Path(args.brief_file).read_text())
        except OSError as e:
            print(f"reviewer: cannot read brief: {e}", file=sys.stderr)
            return 2
    brief = (brief or "").strip() or None
    if brief and len(brief) > MAX_BRIEF_CHARS:
        print(f"reviewer: brief is {len(brief):,} characters; keeping the first "
              f"{MAX_BRIEF_CHARS:,}", file=sys.stderr)
        brief = brief[:MAX_BRIEF_CHARS] + "\n\n[brief truncated]"

    repo = repo_root(Path(args.repo))
    patch = args.patch
    patch_text = None
    if patch == "-":
        patch_text = sys.stdin.read()
        # Name stdin patches by content so piping the same patch reopens its review.
        patch = "stdin-" + hashlib.sha1(patch_text.encode()).hexdigest()[:10]
    source = DiffSource(repo=repo, revs=args.revs, staged=args.staged, patch_file=patch,
                        patch_text=patch_text, context=args.context)

    backend = args.backend
    if backend == "auto":
        has_key = os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        backend = "api" if has_key or not cli_available() else "cli"
    if backend == "cli":
        if not cli_available():
            print("reviewer: --backend cli needs the `claude` command on PATH", file=sys.stderr)
            return 2
        assistant = CliAssistant(repo, model=args.model, effort=args.effort)
    else:
        assistant = Assistant(repo, model=args.model or DEFAULT_MODEL,
                              effort=args.effort or DEFAULT_EFFORT)

    try:
        app = App(source, assistant, brief=brief)
    except RuntimeError as e:
        print(f"reviewer: {e}", file=sys.stderr)
        return 2

    if args.export:
        sys.stdout.write(to_markdown(app.state(), app.store.data))
        return 0

    if not app.files:
        print(f"reviewer: no changes for {source.describe()}", file=sys.stderr)
        return 1

    httpd = serve(app, args.port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/#t={app.token}"
    print(f"Reviewing {source.describe()} in {repo}")
    print(f"  {len(app.files)} files · notes saved to {app.store.path}")
    print(f"  answering with {assistant.label}")
    print(f"  open {url}")
    print("  Ctrl-C to stop", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
