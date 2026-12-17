# reviewer

A local tool for **reading and understanding AI-generated code before you accept it**.
It opens a diff in your browser, where you can:

- **Take notes** on any line or range (click a line number; shift-click to extend), on a whole
  file, or on the change as a whole.
- **Ask Claude** about what you selected. Claude sees the full diff and the file, and can read
  and search the rest of the repo, so it checks things like "does this function exist with
  this signature?" instead of guessing. You see which files it looked at.
- **Follow up** in the same thread. Notes you add between questions are passed along.
- **Track progress**: mark files reviewed, resolve threads, and pick up where you left off.
  Everything is saved in `.reviewer/` inside the repo (git-ignored automatically).
- **Export** your notes and Claude's answers as Markdown, to keep, paste into a PR, or hand
  back to the agent that wrote the code.

- **See the change semantically**:
  - **Symbol outline** per file and for the whole change: which functions, classes and
    methods were added, removed, renamed, modified, or changed only in whitespace (tree-sitter,
    many languages). Click a symbol to jump to it.
  - **Structural view** per file (toggle *Lines / Structural*). It renders the diff with
    [difftastic](https://difftastic.wilfred.me.uk/), which compares syntax trees, so
    reformatting disappears and you see only real code changes. Needs `difft` on PATH
    (`sudo pacman -S difftastic`, `brew install difftastic`, `cargo install difftastic`).
  - **Walkthrough**: Claude splits the change into ordered, logical steps. Each step has a
    risk level and links to its lines, and you tick steps off as you read them. Changed lines
    that no step covers are listed separately, so nothing Claude skipped goes unnoticed.

The tool does not review anything by itself. You drive the review, and Claude answers
questions when you ask.

## Install

Requires Python 3.11+ and git.

```sh
uv tool install --editable .      # or: pipx install -e .
```

Claude answers through one of two backends:

- **Claude Code CLI** (default when no API key is set): runs `claude -p` with your
  existing Claude Code login, so usage counts against your Claude plan. Nothing else to set up.
- **Anthropic API**: used when `ANTHROPIC_API_KEY` is set, or with `--backend api`.

Force one with `--backend cli` or `--backend api`.

## Use

Run it inside the repository that has the changes:

```sh
reviewer                      # uncommitted changes (including new files) vs HEAD
reviewer main                 # working tree vs main
reviewer main...feature       # what the feature branch added since it forked
reviewer HEAD~3..HEAD         # the last three commits
reviewer --staged             # only what is staged
gh pr diff 42 | reviewer --patch -
reviewer --export > review.md # saved notes and answers, as Markdown
```

Options: `--backend auto|cli|api`, `--model` (CLI: your Claude Code default, or e.g.
`opus`/`sonnet`/`haiku`; API: `claude-opus-5-5`), `--effort low|medium|high|xhigh|max`,
`-U N` context lines, `--brief TEXT` / `--brief-file FILE`, `--port`, `--no-browser`, `-C path/to/repo`.

### Running from Claude Code

The agent that wrote the change can pass a **brief**: its own account of what it did and
why, what it is unsure of, and where to look first.

```sh
reviewer --brief "Adds retry to fetch(); the backoff path is untested"
reviewer --brief-file brief.md main...HEAD
```

The brief is shown at the top of the review, saved with it (a later run without a brief
keeps it, and a new brief replaces it), and included in `--export`. Claude gets it in Ask
and Walkthrough prompts as *claims to check*, so it points out where the code does not match.

`claude/skills/review-me` is a Claude Code skill that teaches the agent to write the brief,
launch reviewer in the background, and read your notes back with `--export` afterwards.
Install it with:

```sh
ln -s "$PWD/claude/skills/review-me" ~/.claude/skills/review-me
```

Then ask Claude to "open this in reviewer" (or type `/review-me`).

When the AI keeps editing while you review, press **Refresh** (or `r`) to reload the diff.
Threads stay attached to their lines. A thread whose lines changed is flagged
"code changed since", and one whose lines are gone moves to the top of its file.

### Keys

| Key | Action |
| --- | --- |
| click / shift-click line number | select a line / range |
| `Ctrl+Enter` | ask Claude |
| `Alt+Enter` | add a note |
| `Esc` | cancel |
| `j` / `k` | next / previous file |
| `v` | toggle "reviewed" on the current file |
| `r` | refresh the diff |

## How it works

- `gitdiff.py` runs `git diff` (plus untracked files) and parses it into files, hunks and lines.
- `server.py` is a stdlib HTTP server on `127.0.0.1` serving a vanilla-JS UI from `static/`.
  The API requires a random per-session token from the URL that the CLI prints.
- `claude.py` calls the Messages API with streaming. It gives Claude three read-only tools
  (`read_file`, `search_code`, `list_files`), all limited to the repository root.
  The diff goes first in the prompt with a cache breakpoint, so later questions on the same
  diff are cheap. Each thread's API conversation is stored append-only, so follow-ups replay
  the original context exactly.
- Refusal fallback (`fallbacks: "default"`) is enabled for models that support it.
- `cli_backend.py` runs `claude -p --output-format stream-json` in the repo with only the
  read-only `Read`, `Grep` and `Glob` tools, no MCP servers, and no settings files. That
  means no hooks and no CLAUDE.md. Each thread keeps its own Claude Code session and
  continues it with `--resume`.
- `store.py` keeps one JSON file per diff target in `.reviewer/reviews/`.
- `symbols.py` builds the symbol outline with `tree-sitter-language-pack`. Grammars download
  on first use of each language into `~/.cache/tree-sitter-language-pack/`.
- `structural.py` runs `difft` on the old and new file versions and converts its colour
  output to HTML.
- `walkthrough.py` sends Claude the diff with explicit line numbers and the symbol outline,
  validates the JSON reply, and computes coverage against the current diff.

**Privacy:** asking a question sends the diff, the selected file, and any files Claude
chooses to read to the Anthropic API. Notes you never ask about stay on your machine.

## Development

```sh
uv sync
uv run pytest
```
