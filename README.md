# macp — Maestro Agent Control Plane

**Queue tasks; macp keeps coding agents working on them around the clock.**

[한국어 README](README.ko.md) · [Getting started](docs/getting-started.md) ·
[How it works](docs/concepts.md) · [Task files](docs/tasks.md) ·
[Running 24/7](docs/running.md) · [Configuration](docs/configuration.md) ·
[Troubleshooting](docs/troubleshooting.md) · [Security](SECURITY.md)

A coding agent is good at the one task in front of it. Keeping many projects moving
takes more than that. Something has to decide what to work on next, how much model to
spend on it, which tools it may use, when it is really finished, and when a person has
to step in. macp is that layer.

You write tasks as small markdown files. macp then:

- **Analyzes and splits.** Every task goes through implement (which plans first) →
  verify → report. A task that turns out too big for one implement stage is split
  into 2–5 dependent subtasks automatically.
- **Allocates resources.** Each task gets a model tier (heavy / standard / light)
  chosen from its difficulty, a tool allowlist, its own git worktree, and a slot under
  per-repository concurrency limits. Usage pacing keeps automation inside your
  subscription limits.
- **Runs 24/7.** Daemons dispatch work, collect results, retry, and clean up stale runs
  without anyone watching. You are asked only when a decision is yours.
- **Refills the queue.** When the task pool runs dry, a planner runs and re-reads your
  projects (tests, build, docs) to find needed work and files it as new tasks.

macp aims to be **orthogonal to the coding agent**. The agent writes the code; macp
decides what gets worked on, with which resources, and when. Agents sit behind an
`Executor` interface, and stage execution behind an `AgentBackend` interface.
[Claude Code](https://code.claude.com) (`claude -p`) runs every stage; a dispatch-time
capability gate refuses a backend that can't meet a stage's needs (e.g. the tool allowlist
a read-only stage relies on) instead of silently weakening it.

**In use.** From 2026-07-20 to 2026-10-20 the author's instance completed **1,080
tasks** on its own across **22 independent repositories**. In October 2026 that was
about 25 a day (counted from its assignment ledger).

## How it fits together

```
          you ──────────────► Todo/items/*.md  (one task per file)
                                     │
                       ┌─────────────┴───────────────┐
  control plane        │ orchestrator (every ~5 min) │◄── planner (queue empty?
                       │ route · pace · dispatch ·   │     find work, file tasks)
                       │ collect · retry · reap      │
                       └─────────────┬───────────────┘
                                     │  assignment ledger + mailbox
                       ┌─────────────┴───────────────┐
  data plane           │ runner                      │──► coding agent per stage
                       │ implement → verify          │     (own worktree, model tier,
                       │ → report (PR)               │      tool allowlist)
                       └─────────────┬───────────────┘
                                     │  questions it cannot answer
                                     ▼
                                    you
```

The **control plane** (orchestrator, planner, ledger) decides; the **data plane**
(agent runners and people) does the work. Everything personal lives in a **vault**
directory you own: tasks, memory, run records, secrets. This repository is the engine
and holds no personal data. [How it works](docs/concepts.md) has the full picture.

Orchestration state — the assignment ledger, the mailboxes and the planner's notes —
is **git-backed**, living in the vault tree (`Worker/assignments/`, `Worker/agents/`)
so a second host can take over from git alone; the derived `todo.db` task cache is
rebuilt from the task markdown.

## Try it in five minutes

macp reads a repository of yours and proposes a few small tasks. You pick one, and a real
Claude Code worker finishes it and leaves you a pull request — or a local branch, if the
repository has no GitHub remote — together with the conditions it was held to and how
they were checked. Nothing is changed before you pick, and nothing is merged for you.

You need Linux or macOS, Python ≥ 3.12, [`uv`](https://docs.astral.sh/uv/), `git`, and
the [Claude Code](https://code.claude.com) CLI, logged in. If the repository's remote is
on GitHub, the pull request also needs the [`gh`](https://cli.github.com) CLI, logged in,
with permission to push to that remote. Without `gh` the result is the branch
`worker/<slug>` pushed to the remote, with no pull request and no pull request link.
Install macp once:

    uv tool install git+https://github.com/jjkim0807/macp

Then, inside a git repository you own:

```bash
macp init          # makes ~/.macp/vault; your repository is untouched
macp add           # reads the repository and proposes a few small tasks; pick by number
macp up --once     # runs what you picked, shows the result with its evidence, then exits
```

- `macp init` creates your vault (tasks, run records, memory) under `~/.macp/` and
  checks that Claude Code answers. There are no environment variables to set and no
  vault repository to create. It writes nothing to your repository.
- `macp add` with no sentence reads your repository and proposes a few (at most five)
  small tasks, smallest first, each with the `file:line` it is based on. It reads what the
  worker will see — the committed tip of your default branch, in the worker's own clone
  under `~/.macp/work` — with read-only tools, in one model call. Nothing is changed and
  no task exists until you pick: type the numbers below the list, or run `macp add 2`
  (where nothing can be typed — a script, the Claude Code plugin — the list ends with
  that hint). For the first try, pick one. It is one read of the files, not a run of
  your tests or of the planner the 24/7 setup uses, so a proposal is only as good as
  what the files show.
- To hand over a task of your own instead, give it in one sentence:
  `macp add "Add an install section to the README"`.
- Either way the task becomes a validated task file; you never edit frontmatter, and
  picking makes no further model call. The first task for a repository also marks it
  as managed: it changes `.macp/` (and `CLAUDE.md` / `AGENTS.md`) in your repository and
  commits nothing. Commit those changes and the worker reads the project memory too; if
  you don't, the next `macp add` only prints an "uncommitted changes" note and carries on.
  The worker sees committed work only — pushed work, when the repository has a remote.
- `macp up --once` runs the same orchestrator and runner the 24/7 setup uses until
  everything you queued has finished — several picks run one after another — then
  exits. The worker works in its own clone, on the branch `worker/<slug>`. Your
  checkout is not touched.

For a repository without a GitHub remote it looks like this (the repository and the
numbers are made up):

```text
$ macp add
reading the repository for small tasks… (read-only, nothing is changed)
small tasks found in this repository — nothing has been changed yet
  1. Add an install section to the README — quick · ~10m · README.md
     evidence: README.md:1 — the README has a title and no install section
     why: a newcomer has to guess how to install it
  2. Let main() take a name argument — quick · ~15m · src/app.py, tests/test_app.py
     evidence: src/app.py:2 — "TODO: accept a name argument"
     why: the greeting is hard-coded
  model call: 24.3s
numbers to pick (space-separated, Enter = none): 1
first task here, so the repository is now registered: /home/you/my-project
  files changed in your repository (not committed): .macp/config.toml, .macp/memory/index.md, AGENTS.md
  the worker sees committed work only — commit .macp/ and it reads the project memory too
task added: readme-install-section (quick) — README.md has an Install section
  file: /home/you/.macp/vault/Todo/items/readme-install-section.md
1 proposal(s) not picked yet — macp add 2
next: macp up --once

$ macp up --once
sent 1 task(s) to the worker
the worker is working on “Add an install section to the README”… (41s)
the worker finished (41s)

result: Add an install section to the README (readme-install-section)
  status: waiting for your review
  branch: worker/readme-install-section in /home/you/my-project
  changes: 1 file changed, 6 insertions(+)
    README.md | 6 ++++++
  summary: added an Install section with the uv tool install line
  done when: 2 condition(s) written down before the work
    · README.md has an "Install" section
    · the section shows the uv tool install line
  checked: self-check — the worker ran it itself: `grep -n "^## Install" README.md` → 1 match
  this run: 1 stage(s)
  time: 41s · 14 turns
  next:
    git -C /home/you/my-project diff 3f2c1a9 worker/readme-install-section
    git -C /home/you/my-project merge worker/readme-install-section
    macp complete readme-install-section

usage: 5-hour window 12% · week 31% — `macp up` keeps running until the pace line (5-hour window 64% · week 47%), then stops starting new work
1 proposal(s) not picked yet — macp add 2
```

What the result adds to "a branch appeared":

- **done when** — the task's conditions, written down before the work started.
- **checked** — how the work was checked, in words that say who checked it. A small
  (`quick`) task like this one is checked by the worker itself, and the line says so. A
  larger task goes through a separate verify session, and the block shows its verdict
  and evidence for each condition (`checked: independent verification`); when that
  session holds the work back, the block says it did not pass and on which conditions,
  so a branch that failed never reads as a success.
- **this run** — the stages and, when the run recorded them, its time and turns.
- **usage** — your subscription's usage, display only (next paragraph).
- **proposals left** — the ones you have not picked. They wait in the vault, not in your
  repository: `macp add 2` picks one later, and `macp add` alone reads the repository
  again and replaces the list.

With a GitHub remote and `gh`, the block shows the pull request link instead of the
branch, and `next` says to review and merge it. If the worker fails or asks you
something, the block says why and where the run record is, and `macp up --once` exits
with 1 when a task failed. `macp status` shows the same block later.
`macp up --once --verbose` also prints the engine's own lines (tick counters, mailbox
messages, ledger states).

`macp up` keeps the loop running in the foreground and paces itself against your
Claude subscription usage; `macp up --once` runs what you queued right away.
Its results end with one usage line: it reads your Claude login's 5-hour and weekly
utilization (the same snapshot the loop's usage guard reads, via the login in
`~/.claude/.credentials.json`) and shows the pace line where `macp up` would stop
starting new work — display only, `--once` never waits on it, and without a login
file the line is left out.
`macp up --service` installs the loop as one systemd user unit.

The worker is a headless agent with your user account's permissions — read
[SECURITY.md](SECURITY.md) first. [Getting started](docs/getting-started.md) explains
each step and still documents the manual loop. `bash scripts/check_engine_isolation.sh`
runs this flow (`macp init`, `macp add`, `macp add 1`, `macp up --once`, `macp status`)
in a clean HOME with a stand-in for `claude`. It fails if the command block above
changes, if the repository changes before a proposal is picked, if picking calls the
model, or if the result block lacks the branch, the conditions, the check, the stage
count or the proposals left.

`macp` from the install line above is the command these docs mean. A development
checkout's `scripts/macp` wrapper is a different program (the project/profile CLI).

### Already using Claude Code?

With macp installed by the line above, add it to Claude Code once, inside any session:

    /plugin marketplace add jjkim0807/macp
    /plugin install macp@macp

Then the same commands are slash commands in every session: `/macp init`, `/macp add`
(it lists the proposals — pick with `/macp add 2`), `/macp add "<one sentence>"`,
`/macp up --once`, `/macp status`. The plugin has no code
of its own: each slash command runs the `macp` command and shows what it prints, and
`/macp up` runs in the background of the session. Where another `/macp` command
already exists, as in this repository, type `/macp:macp` instead.
[plugins/macp](plugins/macp/README.md) has the details.

## Who it's for

macp fits an individual or a small operator who wants coding agents working on several
repositories all the time. You need a machine or VM where an agent may act with your
user account's permissions.

It does not fit if you want a hosted SaaS for a team. It also does not fit if you
expect it to trade real money or deploy to production with nobody watching.

## Status

macp runs the author's projects every day. The core (task CLI, orchestrator, staged
runner, usage guard, dashboard) is tested and runs standalone. It is still a
personal-scale system, published as-is:

- Workers execute code on your machine and can push to GitHub. **Read
  [SECURITY.md](SECURITY.md) before the first live run.**
- Some integrations are shaped around the author's setup: KakaoTalk/Slack
  notifications and an app-beta publishing sweep. They stay
  silent unless their config file exists; see
  [scripts/NOTIFICATIONS.md](scripts/NOTIFICATIONS.md).
- Parts of the worker prompts (`todo_system/prompts/`), code comments and log messages
  are in Korean. Translation is in progress.

## Contributing

Open an issue first, or send a pull request directly. Before you open a pull request,
run the three commands under [Development](#development) locally. All three must exit
0. This repository is public: do not commit personal identifiers such as emails,
hostnames or private paths.

## Development

```bash
MACP_VAULT_ROOT=vault-template uv run --with pytest python -m pytest -q todo_system scripts/systemd
uv run --with ruff ruff check .
bash scripts/check_engine_isolation.sh
```

GitHub Actions is not used; run the checks locally. The full suite takes several
minutes. [docs/concepts.md](docs/concepts.md#repository-map) has a map of the
repository.

## License

MIT — see [`LICENSE`](LICENSE).
