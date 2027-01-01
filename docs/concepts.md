# How it works

macp is a **control plane for coding agents**. A coding agent can finish the task in
front of it. macp decides which task is in front of it, with how much model and which
tools, whether the result is really done, and when a person has to decide something.

- [Two planes](#two-planes)
- [The life of a task](#the-life-of-a-task)
- [The staged pipeline](#the-staged-pipeline)
- [Choosing resources](#choosing-resources)
- [Keeping the queue full](#keeping-the-queue-full)
- [When a person is needed](#when-a-person-is-needed)
- [Engine and vault](#engine-and-vault)
- [Repository map](#repository-map)

## Two planes

| | Control plane — decides | Data plane — does |
|---|---|---|
| **Who** | orchestrator, planner, assignment ledger, usage guard | runners driving coding agents; people |
| **What** | what to run next, where, with which model tier and tools, when to retry, when to ask a person | research, code, run tests, open PRs, answer questions |
| **State** | `Worker/assignments/*.json` (ledger), `Worker/agents/*/inbox` (mailboxes) | `Worker/runs/<run_id>/` artifacts, git branches and PRs |

The planes talk only through **messages** (`TASK_ASSIGN`, `PROGRESS`, `RESULT`,
`NEEDS_INPUT`, …) in file mailboxes, and through the ledger. A runner does not know how
tasks are chosen, and the orchestrator does not know how code gets written. That
separation is what keeps macp independent of any particular agent. The runner calls an
`Executor` (`todo_system/orchestrator/runner.py`), and stage execution sits behind an
`AgentBackend` (`todo_system/orchestrator/agent_backend.py`). Claude Code
(`claude -p`) runs every stage; a capability gate refuses, before dispatch, a backend
that can't meet a stage's required capabilities (e.g. the tool allowlist a read-only stage
needs) rather than silently dropping the guarantee.

A person is a data-plane agent too: `registry.yaml` lists you as `kind: human`. Tasks
routed to you are parked in your inbox, not executed.

## The life of a task

```
 Todo/items/x.md ──todo-sync──► todo.db ──orchestrator tick──► ledger: dispatched
                                                                  │
                         runner picks up TASK_ASSIGN ◄────────────┘
                                   │
                    implement → verify → report
                                   │
                  RESULT ──► orchestrator collects ──► ledger: done ──► task md: done
                     │
                     ├─ verify FAIL ─────────► retried (bounded), then failed
                     ├─ too big ─────────────► split into 2–5 subtasks (rescope)
                     └─ needs a decision ────► awaiting_human (you are asked)
```

1. **You write** `Todo/items/<slug>.md`. The **todo-sync** daemon imports it into
   `Todo/todo.db`, a cache. The markdown stays the source of truth.
2. Every ~5 minutes an **orchestrator tick** (`orchestrator auto`) runs. It loads every
   task whose `worker_mode` is dispatchable (`auto`, `quick`, `delegate`, `discover`) and
   checks five gates:
   - `not_before`
   - `depends_on`
   - the usage guard
   - per-repository concurrency
   - the `touches` overlap
   Then it routes each remaining task through `registry.yaml` and, **only when that
   worker has a free slot**, writes an assignment to the ledger. A task whose worker
   is full stays in the queue, so `dispatched` means "about to start".
3. The **runner** receives the `TASK_ASSIGN`, prepares a git worktree, and runs the
   pipeline. It starts what it is given: usage was judged when the task was assigned.
   Each stage writes its artifact into `Worker/runs/<run_id>/`.
4. The **report** stage pushes the branch and opens a PR. Unless the task says
   `auto_merge: false` (leaving the field out means `true`), it also squash-merges the
   PR once verify has passed. A device check (the post-verify
   screen check, an emulator run) is never a merge condition: one that could not run
   is recorded in `verify.md` as unverified, and the change merges on its other checks.
5. The next tick **collects** the result. On success the ledger goes to `done` and the
   task file is closed. On failure the orchestrator decides whether to retry, park the
   task, or give up. Stale runs are reaped.

Ledger states: `dispatched`, `accepted`, `in_progress`, `done`, `failed`, `rejected`,
`awaiting_human`, `needs_input`, `deferred`. Never edit the ledger by hand: the
orchestrator owns it. To change what happens to a task, edit its markdown or reply
through the human CLI.

This state is **git-backed**: the ledger lives in the vault tree as
`Worker/assignments/*.json` and the mailboxes as `Worker/agents/*/inbox/*.json`,
committed and synced like everything else, so a second host can take over from git
alone. `todo.db` is a derived cache of the task markdown.

## The staged pipeline

| Stage | Reads | Writes | Job |
|---|---|---|---|
| implement | task file, vault notes, the code | `implementation_plan.md`, code on `worker/<slug>`, `run.log` | understand the task, write a short plan, make the change, commit |
| verify | the diff | `verify.md` | run the project's own checks **locally**, judge against `acceptance_criteria` |
| report | everything | `report.md`, PR | summarize, push, open the PR, merge if allowed |

Shorter pipelines exist for smaller work, all set by `worker_mode`:

- **`quick`**: one combined stage for a trivial change.
- **`delegate`**: research or update work that edits the task file or notes and merges
  no code.
- **`discover`**: clone a project, run its tests and build, and report candidate tasks.

Each stage is a separate agent call with its own time limit, turn budget and tool
allowlist (`orchestrator/stages.py`). The stages share nothing but the artifacts on
disk. A stage that overruns loses only its own work, and the next stage can always
see what the previous one produced.

Verification is local by design. macp does not use GitHub Actions. The verify stage
runs the repository's own commands (`pytest`, `ruff`, `./gradlew test`, …) in the
worktree.

## Choosing resources

**Model tier.** `model_select.classify_tier` picks heavy, standard or light. The first
matching rule wins:

1. an explicit `model_tier:` field
2. tags: `hard`/`complex`/`architecture` mean heavy; `trivial`/`quick`/`chore` mean light
3. `worker_mode`: `quick` means light, `delegate` means standard
4. `estimate_p90`: ≤ 45 min means light, ≥ 4 h means heavy
5. otherwise standard

Each tier is a **ladder** of models tried top-down (the first one available on your
account is used), with an effort level (heavy max, standard high, light medium) and a
stage timeout (3 h / 2 h / 1 h).

**Tools.** Each stage has a default allowlist. A task's `allowed_tools` string is added
to it on the implement, quick and delegate stages, for example to allow
`Bash(./gradlew:*)`; verify, report and discover keep their default, because the
pipeline trusts what they report. The runner refuses to start a stage whose final
allowlist contains a few dangerous rules (`_safe_tools` raises `ValueError`; it does not
strip them), and `validate` reports the same as an ERROR beforehand. Treat the allowlist as a guard rail, not a sandbox (see [SECURITY.md](../SECURITY.md)).

**Memory.** Before the first stage the engine writes `related.md` into the run
directory: the past tasks, run episodes, notes and decisions its index relates to the
task. A stage that gets stuck later can ask for itself: `macp-recall "<question>"`
searches the same index with free text and prints title, path and a one-line gist per
result. Both rank by meaning (embeddings) and by shared words (BM25) together. The index
also takes in Claude Code's auto-memory when the vault keeps it in `Memory/claude/vault/`.
Some of those files are about you, not the work: the ones `Memory/claude/recall-exclude.txt`
lists (one name per line) and the ones of `type: user`; without a readable list, all of
them. An interactive session and a vault task find these too, each marked as personal. A
worker whose task names a `repo` (or a `discover_repo`) never does, neither through `macp-recall` nor in
`related.md`, and neither do the planner and the brief. They are indexed only when the
embedder computes on your machine (`hash`, `hash-ko`, `local`). This filters answers; it
does not stop a stage from opening a vault file. implement, verify, quick and delegate hold that rule by default. Each call is
recorded in the run's `recall.log`, and the report states how many calls a run made and
how many of the results it went on to cite.

**Repo playbooks.** A task that has a `repo` also gets that repo's playbook, fixed into
its implement and verify prompts rather than searched for: `Memory/playbooks/<repo>.md`, at
most 2 KB, a short list of the pitfalls the repo's earlier runs hit. The runner rebuilds it
at the start of every run of that repo from three sources: verify FAIL→PASS pairs of one task
(the failure's cause by a fixed rule, the fixing commits, and the lesson the PASS run's
episode recorded), and the interactive memories about the repo. Repeats merge into one
line, run lessons older than 60 days drop out, and every source passes the same privacy
filter as `related.md`, so no personal memory gets in. Only the host that runs the orchestrator writes the file. The weekly usage table in the
brief ends with one line that counts same-cause FAIL repeats per week, which is how to tell
whether the playbooks earn their keep; `python -m todo_system.playbooks recurrence` prints
the full table.

**Isolation and concurrency.** Every run gets its own git worktree on
`worker/<slug>` — a vault task too, so the vault you work in stays on its default
branch while it runs ([where a run works](running.md#where-a-run-works)). Two tasks on the same repository run at the same time only when both
declare `touches` lists that do not overlap. When one of them runs on a remote, only an
overlap both sides declared holds the later one back. Global caps are the profile fields
`max_parallel_per_repo` (default 2) and `max_parallel_gradle_builds`, which app betas count
toward as well. Heavy builds can also wait for free memory, or while a person is using the
host ([Configuration](configuration.md#holding-heavy-builds-while-the-host-is-busy)).

**Usage pacing.** The usage guard reads your Claude subscription's 5-hour and weekly
utilization. It holds new dispatch (`USAGE-HOLD`) when automation runs ahead of the
elapsed share of the window, and above a hard cap. Slack below the line buys extra
parallel slots. A single task can pass a pacing hold with `bypass_guard: true`.
A task's `long_job` is still started and checked during a hold, because that uses no
Claude. Once the job has finished, the task waits for the hold like any other.

**Free slots.** Every runner tells the orchestrator how many runs it can hold right
now and how many it holds (`slots: {max, used}` in each `HEARTBEAT`). `max` is the
registry `concurrency`, narrowed by usage headroom and free memory, and 0 while the
runner drains for a restart. The orchestrator assigns a task only to a worker with
`max − used > 0`, so nothing waits in a mailbox. A worker that has never announced is
given its registry `concurrency`; one whose heartbeat stopped (15 minutes) is given
nothing. An assignment no worker started within 30 minutes is taken back: the
orchestrator cancels it and puts the task in the queue again, with no failure counted.

**Splitting.** When implement finds a task too big for one stage, the worker parks it
with a split proposal. `rescope` then writes 2–5 dependent subtasks
(`depends_on` chains, each with `parent:`) without a person. When every subtask is
done, the parent closes. A task the **plan** stage declares too big is split the same
way: the engine writes the proposal itself along the plan's `### Phase N:` headings,
but only when every `acceptance_criteria` item maps to exactly one Phase by its leading
`§N` key (local-gate items go to every subtask). Anything less clear-cut, and any task
with `auto_merge: false` or `human_gate: true`, stays parked for a person.

A plan can also state its split itself, as one fenced `rescope` block in
`implementation_plan.md`: for each subtask its slug, the Phases it covers, its
acceptance criteria and its `touches`, and optionally a title, an outcome, a model tier
and estimates. When the block is there the engine uses it as written — no `§N` keys
needed — and never falls back to the heading-based split: a block it cannot use
(invalid JSON, fewer than 2 or more than 5 subtasks, Phases not covered exactly once
and in order, an unsafe slug or path) leaves the task parked for a person, and the
same `auto_merge` / `human_gate` guards apply. Each subtask then gets its own
`touches` and model tier instead of the parent's.

## Keeping the queue full

When there is nothing dispatchable, the **planner** tick (`scripts/planner_tick.sh`,
prompt `todo_system/prompts/worker-planner.md`) reads the vault and the projects and files
new tasks that are safe to run without confirmation. It works harder while
subscription tokens are going unused and the queue is idle (`orchestrator/planner_mode.py`).
**Discovery** goes further: it clones a project, runs its tests, build and a smoke
launch, sweeps the tree, and turns what it finds into candidate tasks
(`orchestrator/discovery.py`).

Follow-ups that a report stage names ("next steps") are picked up durably as well
(`orchestrator/followups.py`), so finished work keeps leading to the next piece of work.

## When a person is needed

macp asks only when a decision is really yours, and it says exactly what it needs:

- A run that hits a question it cannot answer moves to **`awaiting_human`**. The
  question and the blocker (`blocked_on`) are recorded and shown in the daily brief and
  on the dashboard.
- Tasks that only a person can do (`worker_mode: manual`, or routed to your `human`
  agent) are tracked in the same ledger.

Answer from the CLI:

```bash
cd ~/my-vault
uv run --project ~/macp python -m todo_system.orchestrator.human reply \
    --agent worker-default --task <slug> --status reject --note "Re-run with the new spec"
```

Statuses: `done`, `progress`, `needs-input`, `accept`, `reject`. After a `reject` on a
parked task, only a PR merged later than your answer closes the task; one that had
already merged does not. To change a parked
task's instructions, edit its markdown, commit, and run
`cli resume <slug> --after-commit <sha>`. The task is dispatched again once the vault
contains that commit. If a vault sync rebase rewrites that commit's sha, the
reservation still resolves: the same patch (by `git patch-id`) in HEAD's history counts.
Reservations made before this was added (no stored patch-id) keep the strict ancestor check.

## Engine and vault

| | Engine (this repository) | Vault (yours, private) |
|---|---|---|
| Contains | code, prompts (`todo_system/prompts/`), unit generators, the vault skeleton | tasks, ledger, runs, memory, notes, decisions, secrets, host identity |
| Updated by | `git pull` / your PRs | the daemons and you |
| Found via | the install location | `MACP_VAULT_ROOT`, else the nearest `.macp/config.toml` |

The engine never writes personal data into its own tree, and
`scripts/check_engine_isolation.sh` checks that it runs from a bare clone. Several
machines can share one vault through git: one host dispatches, and the others run
workers.

## Repository map

| Path | What lives there |
|---|---|
| `todo_system/cli.py` | the task CLI: `new`, `validate`, `import-md`, `list`, `set`, `complete`, `daemon`, `resume`, `session-end` |
| `todo_system/orchestrator/orchestrator.py` | the tick: dispatch, collect, retry, reap, reconcile |
| `todo_system/orchestrator/runner.py`, `stages.py` | the runner, executors and stage definitions (prompts, tools, timeouts) |
| `todo_system/orchestrator/model_select.py` | model tiers and ladders |
| `todo_system/orchestrator/assignment.py`, `mailbox.py`, `message.py`, `registry.py` | the ledger, mailboxes, message types and agent registry |
| `todo_system/orchestrator/rescope.py`, `followups.py`, `discovery.py`, `planner_mode.py` | splitting, follow-ups, discovery, planner intensity |
| `todo_system/orchestrator/human.py`, `resume.py`, `decisions.py` | the human side: replies, conditional resume, decision surfacing |
| `todo_system/orchestrator/trace.py`, `metrics.py`, `dashboard.py` | read-only views of the system |
| `todo_system/usage_guard.py` | subscription usage pacing |
| `todo_system/macp/` | profiles and accounts (`python -m todo_system.macp`) |
| `todo_system/paths.py` | how the engine finds the vault and itself |
| `todo_system/prompts/` | the stage prompts (`worker-research.md`, `worker-implement.md`, …) and the planner prompt |
| `.claude/commands/` | interactive skills (`/brief`, `/todo`, …) |
| `scripts/` | daemons, the dashboard, unit installers and integrations — see [scripts/README.md](../scripts/README.md) |
| `vault-template/` | the vault skeleton |
| `.claude-plugin/`, `plugins/macp/` | the Claude Code plugin: `/macp …` runs the `macp` CLI ([plugins/macp](../plugins/macp/README.md)) |
| `docs/design/` | design notes |
