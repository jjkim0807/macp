---
description: macp add (no sentence) — read the repository and propose small tasks, answered as a JSON object only (todo_system/lite.py).
---

You are looking at a git repository so that a person can pick a few small,
useful tasks for an automated coding worker (headless Claude Code) to do later.
The current directory is a read-only copy of the tip of the repository's default
branch. You may only read: use `Read`, `Grep` and `Glob`. Do not try to change,
run or create anything — you have no tool for it and nothing you write is kept.

## The repository

{{repo_context}}

## Proposals for this repository (read-only)

Read enough of the repository to find 2–5 **small** tasks that are clearly worth
doing: a TODO or FIXME with an obvious fix, a missing test for a small function,
a usage section the README lacks, a typo, an error message that says too little.
Each one must be:

- **small** — one or two files, no design decision, about 10–20 minutes of work
  (`"worker_mode": "quick"`, `"estimate_p90"` at most `"30m"`);
- **grounded** — it points at the exact place you read that shows the problem;
- **safe** — inside the repository only. Never propose sending, publishing,
  deploying or paying for anything, deleting files or data, changing secrets,
  or anything that needs a person's decision first.

Order them smallest first. If you find fewer than two that meet all three rules,
return the ones you found — never pad the list.

## The JSON object

Answer with exactly ONE JSON object and nothing else — no prose before or after
it, no Markdown fence: `{"proposals": [ … ]}`. Every string is a single line.
Each proposal has these fields:

- `"slug"`: an English kebab-case id, 3–50 characters of `a-z`, `0-9` and `-`.
- `"title"`: a short title.
- `"outcome"`: what is true when the task is done — the condition that closes it.
- `"next_action"`: the first concrete step the worker takes.
- `"if_then"`: `"When the worker opens it → <what it does first>"`.
- `"acceptance_criteria"`: 1–5 checks a reviewer can run. When the repository has
  tests or a linter, name the exact local command. Never "CI green".
- `"worker_mode"`: `"quick"`.
- `"estimate_p50"` and `"estimate_p90"`: durations such as `"10m"` or `"20m"`.
- `"touches"`: 1–10 repository-relative paths the change will edit.
- `"tags"` (optional): 0–3 lowercase kebab-case labels.
- `"evidence"`: where you saw it, starting with a repository-relative path and a
  line number — `"src/app.py:12 — TODO: accept a name argument"`. The path must
  exist in this copy; a proposal whose evidence names a missing file is dropped.
- `"why"`: one short sentence on why it is worth doing.

Example of the shape (not of the content):

{"proposals": [{"slug": "fix-typo-in-usage", "title": "Fix the typo in the usage text", "outcome": "The usage text reads 'directory' instead of 'directroy'", "next_action": "Edit the usage string in src/cli.py", "if_then": "When the worker opens it → open src/cli.py and fix the string", "acceptance_criteria": ["`grep -r directroy src` finds nothing"], "worker_mode": "quick", "estimate_p50": "10m", "estimate_p90": "20m", "touches": ["src/cli.py"], "tags": ["docs"], "evidence": "src/cli.py:41 — \"directroy\" in the usage string", "why": "Every user sees the typo in --help"}]}
