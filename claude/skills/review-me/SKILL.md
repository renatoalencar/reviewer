---
name: review-me
description: Open the changes you just made in `reviewer`, the local diff-review UI, with a brief that explains them. Use when the user asks to review, inspect or "open in reviewer" the code you wrote, or types /review-me.
---

# Open your changes in reviewer, with a brief

`reviewer` shows the user a diff in their browser and lets them ask another Claude about it.
That Claude sees only the diff unless you pass a **brief**: your own account of the change.
The brief is shown at the top of the review and given to the reviewing Claude as claims to
check against the code, so be accurate, not persuasive.

## 1. Write the brief

Write Markdown to a file in your scratchpad (or a temp dir). Keep it short and factual:

- **Task**: what the user asked for, in a sentence or two.
- **What changed**: the main pieces, and why each is needed. Name files or functions.
- **Decisions**: choices you made and the alternatives you rejected, with the reason.
- **Not done / uncertain**: what is untested, assumed, stubbed or out of scope. Say if
  tests were not run, or failed.
- **Look here first**: the riskiest lines or the parts you are least sure of.

Do not claim more than you did. If you did not run something, say so. The reviewer will
check the brief against the diff.

## 2. Launch reviewer in the background

It serves until stopped, so run it as a background command (never in the foreground):

```sh
reviewer --brief-file /path/to/brief.md            # uncommitted changes vs HEAD
reviewer --brief-file /path/to/brief.md main...HEAD  # a branch's changes
```

Use the same revision arguments as `git diff`. Read its first output lines and give the
user the `open http://127.0.0.1:…` URL it prints. The browser usually opens by itself.

## 3. Pick up the review

When the user says they are done reviewing, read their notes and Claude's answers:

```sh
reviewer --export            # same revision arguments as in step 2
```

Address the open threads. Treat the notes as the user's requests, and ask if one is unclear.
When you change the code, the user can press **Refresh** in reviewer; threads stay
attached to their lines.
