"""Orchestrator core — route tasks to agents, dispatch, and track replies.

Router     : task slug -> owning agent (registry).
Dispatcher : send TASK_ASSIGN, open an Assignment (dedup against active ones).
Tracker    : consume replies from the orchestrator inbox, advance assignments.
Humans     : dispatch parks as awaiting_human (one Slack nudge); never timed
             out to failure.

Mac-side (uses registry/human). A single-writer Lease guards against two
orchestrators running at once (cloud-ready seam).
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from . import agent_mode, human, message as m, stages
from .. import i18n, notify_format, not_before as _nb, paths
from ..vault_git_lock import vault_git_lock
from .atomic_io import atomic_write_text
from .dashboard import _MERGED_BUT_BLOCKED
from .assignment import (
    ACCEPTED, ASSIGN_TTL_S, AWAITING_HUMAN, DISPATCHED, DONE, FAILED, IN_PROGRESS,
    REJECTED, REQUEUED, RESUMED_SCHEDULED, Assignment, Ledger, is_requeued,
)
from . import build_guard
from .lease import Lease

from .mailbox import DEFAULT_ROOT, Mailbox, open_mailbox
from .registry import CAP_DEVICE, CAP_GENERAL, CAP_HEAVY, Agent, Registry, load_registry
from .state_store import open_state_store

_IN_FLIGHT = (DISPATCHED, ACCEPTED, IN_PROGRESS)

# Queue-view wait verdicts — WHY a dispatchable task is not out yet. Emitted by
# queue_snapshot() into /api/status `queue[].wait` and `cli queue --json`, and
# rendered by the web/app dashboards: treat these strings as wire format.
WAIT_NEXT_TICK = "next_tick"
WAIT_CHECKOUT_BUSY = "checkout_busy"
WAIT_GRADLE_CAP = "gradle_cap"
WAIT_USAGE_HOLD = "usage_hold"
WAIT_PAUSED = "paused"
WAIT_BUDGET = "budget"
WAIT_COOLDOWN = "cooldown"
WAIT_CAPACITY = "capacity"
WAIT_NO_SLOT = "no_slot"          # its worker has no free slot right now
WAIT_LOW_MEMORY = build_guard.LOW_MEMORY      # "low_memory": too little for a build
WAIT_HOST_IN_USE = build_guard.HOST_IN_USE    # "host_in_use": a person is using it
# Outermost gate wins when several apply (lower rank = further out). Display
# priority only — tick() still evaluates the gates in its own order.
WAIT_RANK = {
    WAIT_PAUSED: 0,
    WAIT_USAGE_HOLD: 1, WAIT_BUDGET: 1,
    WAIT_COOLDOWN: 2, WAIT_CAPACITY: 2,
    WAIT_NO_SLOT: 3, WAIT_CHECKOUT_BUSY: 3, WAIT_GRADLE_CAP: 3,
    WAIT_LOW_MEMORY: 3, WAIT_HOST_IN_USE: 3,
    WAIT_NEXT_TICK: 4,
}


# jobs.poll() states in which a long_job task's NEXT dispatch only starts the
# detached job (`absent`) or polls it (`running`): StagedExecutor._long_job_gate
# returns before any account, agent or Claude stage. `done` / `failed` mean the
# job is over (rc file written, or the process died without one), and that
# dispatch runs the pipeline or records the failure.
LONG_JOB_PHASE_STATES = frozenset({"absent", "running"})


def long_job_phase(payload: dict | None, job_state: str | None) -> bool:
    """Is this task's next dispatch only its long_job's start or poll?

    Pure: `job_state` is jobs.poll()'s state for the task's slug on this host
    (Orchestrator._job_state reads it). Such a dispatch spends no Claude, so the
    usage hold does not apply to it (hold_wait) and it needs no usage-paced slot
    (_slot_gate). Once the job is over the task waits for the hold like any
    other. A job that ran on another host reads `absent` here; the dispatch that
    finds it done goes on into the pipeline, where the runner's in-flight brake
    (`_wait_for_session_headroom`) still paces every Claude stage.
    """
    return bool((payload or {}).get("long_job")) and job_state in LONG_JOB_PHASE_STATES


def hold_wait(payload: dict | None, *, paused: bool, usage_hold: str | None,
              budget_exceeded: bool, job_state: str | None = None) -> str | None:
    """Which tick-wide hold keeps this task out of `runnable`, or None.

    Pure: the hold inputs are passed in, so tick() feeds its own reads and
    the queue view feeds read-only ones (it must never call `usage_hold()`, which
    refreshes usage state). PAUSED stops everything — a human saying stop, which
    a task file cannot countermand. `bypass_guard: true` lets a task through the
    COST holds (quota pacing, daily run budget) only. The usage hold also lets
    through a dispatch that is only a long_job's start or poll
    (`long_job_phase(payload, job_state)`); the daily budget still applies to it.
    When both cost holds apply, usage_hold is reported: they share one display
    tier.
    """
    if paused:
        return WAIT_PAUSED
    if (payload or {}).get("bypass_guard"):
        return None
    if usage_hold and not long_job_phase(payload, job_state):
        return WAIT_USAGE_HOLD
    if budget_exceeded:
        return WAIT_BUDGET
    return None


class LedgerGate(NamedTuple):
    """dispatch()'s read-only verdict on a task's existing ledger row.

    kind: "done" | "busy" (non-terminal: in-flight or AWAITING_HUMAN) | "poison"
    (would be quarantined now) | "poll" (deferred row inside the job-poll
    cooldown) | "capacity" (capacity_limited, inside its backoff) | "cooldown"
    (inside the fail backoff) | "go". `until` = epoch the cooldown ends, else None.
    """
    kind: str
    until: float | None = None
    deferred: bool = False
    capacity: bool = False


class CheckoutGate(NamedTuple):
    """_dispatch_serial_per_checkout's verdict for one task against `live`.

    wait: WAIT_CHECKOUT_BUSY | WAIT_GRADLE_CAP | WAIT_LOW_MEMORY | WAIT_HOST_IN_USE
    | None (free). holder = slug of the first in-flight sibling for checkout_busy;
    reason = `_hold_reason` text; gradle_runs = the count for gradle_cap, `sweep` =
    the beta sweep is one of them; hold = build_guard's verdict for the last two.
    """
    wait: str | None
    holder: str = ""
    reason: str = ""
    gradle_runs: int = 0
    sweep: bool = False
    hold: build_guard.Hold | None = None


class SlotGate(NamedTuple):
    """One worker's room for one more run (`Orchestrator._slot_gate`).

    free = cap − used. `cap` is what the worker last announced in a HEARTBEAT
    (`slots.max`), or its registry `concurrency` when it has never announced.
    `used` is the larger of the ledger's in-flight rows on it and its announced
    `slots.used`. `silent_s` is set — and free is 0 — when it stopped
    announcing: seconds since its last slots heartbeat.
    """
    free: int
    cap: int = 0
    used: int = 0
    silent_s: float | None = None

# What one agent's mailbox read can legitimately raise: an unreachable or
# unreadable root, a failed git subprocess, an unknown transport, or a
# malformed envelope out of receive(). Anything else is a bug and propagates.
_MAILBOX_READ_ERRORS = (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError)

# Key for "runs in the vault checkout" — tasks with no external `repo`. Not a
# repo URL, so it can never collide with one.
_VAULT_CHECKOUT = "<vault>"

DEFAULT_LEDGER = "Worker/assignments"
DEFAULT_LEASE = "Worker/orchestrator.lock"

# Alert framings — stamped on the assignment at the exact moment a human-facing
# alert fires: one per _notify_review branch, plus the poison quarantine. The
# stamp records which branch ACTUALLY fired (never inferred from state later),
# so even a branch believed unreachable gets audited if it regresses into
# firing. reconcile_merged compares the stamp against how the task finally
# closes: a FAILURE framing followed by a benign close is a false alarm and
# gets self-recorded (see _record_false_alarm). These strings land in the
# git-tracked assignment JSON — treat them as wire format.
ALERT_BLOCKED = "blocked"                       # blocked — precondition unmet
ALERT_REVIEW_PR = "review-pr"                   # PR open, awaiting review/merge
# A vault PR parked on a conflict in engine state / other tasks' md only: no
# alert, the engine retries it (reconcile_vault_conflicts). = the history type.
ALERT_VAULT_CONFLICT_RETRY = "vault-conflict-retry"
ALERT_RESULT_NO_PR = "result-no-pr"             # completed normally, 0-commit
ALERT_FAILURE_SUSPECTED = "failure-suspected"   # suspected failure, needs investigation
ALERT_QUARANTINE = "quarantine"                 # quarantined after repeated failures
ALERT_TIMEOUT_PARK = "timeout-park"             # 2 consecutive stage timeouts — cannot continue
ALERT_CLOSED_UNMERGED = "closed-unmerged"       # delegate PR closed without merging — needs a decision
# History-type stamp reconcile_merged leaves on a parked delegate row whose PR a
# human CLOSED without merging — the one-time "it will never merge, decide" alert's
# park-once guard, sibling to _MERGED_BUT_BLOCKED. Also wire format (git-tracked
# assignment JSON): never re-spell it.
_CLOSED_UNMERGED = "closed-unmerged-alerted"
# Progress-Log suffix collect() leaves when it closes a task because the runner
# found the worker branch's work already in the default branch (superseded.py,
# reason `merged`). User-facing and written into git-tracked task markdown, like
# the no-op close note: treat it as wire format.
_SUPERSEDED_MD_NOTE = "superseded: 브랜치 변경이 이미 기본 브랜치에 반영됨"
# ALERT_TIMEOUT_PARK is deliberately NOT in FAILURE_ALERT_KINDS: like ALERT_BLOCKED
# it is a legitimate park (the task is too big for one stage, work is safe on
# origin), not a suspected code defect, so reconcile_merged must not log a benign
# close of it as a false alarm.
# ALERT_RESCOPE_PENDING: a blocked park whose run dir carries a machine-readable,
# auto-executable split plan (rescope.json). collect() stamps it INSTEAD of
# ALERT_BLOCKED and suppresses the ⛔ human ping; reconcile_rescope then auto-splits
# the task. Like the two parks above it is benign (not a defect), so it is NOT in
# FAILURE_ALERT_KINDS. Mirrors rescope.ALERT_RESCOPE_PENDING (wire format).
ALERT_RESCOPE_PENDING = "rescope-pending"
FAILURE_ALERT_KINDS = frozenset({ALERT_FAILURE_SUSPECTED, ALERT_QUARANTINE})

# The same task re-parking on the same gate re-fires _notify_review every time
# the re-dispatch machine buys another run — 2026-08-18 that meant 10 review
# pings in a day, half of them the same task on the same gate. Within this
# window such repeats merge into one delivery ("+N more" on the window's next
# send). Keyed per (framing, task): a REAL state change (blocked → PR open)
# changes the framing and therefore alerts immediately.
REVIEW_RENOTIFY_COOLDOWN_S = 6 * 3600.0


def _parse_ts(ts) -> float:
    # Tolerate a numeric epoch or a malformed/missing value: one bad ledger entry
    # must never crash the whole auto tick (which would freeze ALL dispatch).
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return dt.datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return 0.0


# Key on the REJECT history entry of a person's "run it again" (`human reply
# --status reject` on a parked row): when they answered. collect() adds it; an
# agent's own REJECT has none. Wire format (git-tracked ledger JSON).
_ANSWERED_TS = "answered_ts"


def _last_restart(a: Assignment | None) -> dict | None:
    """The history entry of the last time a person had this task run again: a
    `resumed-scheduled` (resume.consume) or a REJECT with `_ANSWERED_TS`. None if
    nobody did. dispatch() carries it onto the next row."""
    return next((h for h in reversed(getattr(a, "history", None) or [])
                 if isinstance(h, dict)
                 and (h.get("type") == RESUMED_SCHEDULED or _ANSWERED_TS in h)), None)


# History entry for a runner's finding that the branch's merged PR is an earlier
# run's (reply payload `older_pr_merged_at`); `merged_at` is when that PR merged.
# Wire format (git-tracked ledger JSON).
_OLDER_PR = "older-pr-merged"


def _last_older_pr(a: Assignment | None) -> dict | None:
    """The row's latest `_OLDER_PR` entry, or None. dispatch() carries it onto the
    next row."""
    return next((h for h in reversed(getattr(a, "history", None) or [])
                 if isinstance(h, dict) and h.get("type") == _OLDER_PR), None)


def _local_iso(ts) -> str:
    """A ledger timestamp as local naive ISO to the second; "" if unparseable."""
    epoch = _parse_ts(ts)
    if not epoch:
        return ""
    return dt.datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _clock(epoch: float | None, now: float) -> str:
    """`HH:MM` for a same-day epoch, `MM/DD HH:MM` otherwise; "?" when unknown."""
    if not epoch:
        return "?"
    when = dt.datetime.fromtimestamp(epoch)
    same_day = when.date() == dt.datetime.fromtimestamp(now).date()
    return when.strftime("%H:%M" if same_day else "%m/%d %H:%M")


@dataclass
class Task:
    slug: str
    payload: dict = field(default_factory=dict)  # outcome/next_action/branch/requires/summary


# Per-row error isolation prints one line per swallowed exception. A SYSTEMATIC
# defect (`tasks.task_status` raising for every row) therefore prints one line
# per ledger row, on every 5-minute tick, burying every other signal. Three keeps
# the first occurrences debuggable; the rest become a count.
_SKIP_LINE_CAP = 3
# A GitHub PR URL inside a run's report.md — the only durable record of a closed
# task's PR (the Assignment never persists `pr_url`). Used by _dep_run_link.
_PR_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
# How recently a dependency must have closed for the FIRST-EVER sweep to alert on
# it. Without this, deploying the feature onto a vault with months of closed
# chains would page the human once per historical task in a single tick.
HUMAN_READY_BACKFILL_WINDOW_S = 24 * 3600.0
# The summary line quotes the cause, and `str(e)` is unbounded — an unabridged
# key would re-create the flood the cap exists to end.
_SKIP_KEY_MAXLEN = 120


class _SkipTally:
    """Caps repeated identical per-row skip lines within ONE reconcile sweep.

    Deliberately sweep-local: built at the top of each sweep and discarded with
    it. A tally that outlived the sweep would go quiet from the second tick
    onward, which does not stop a flood — it only stops it being VISIBLE, and a
    systematic defect would then be indistinguishable from a healthy tick.

    Isolation behaviour is untouched: every exception is still caught per row
    and still skips only that row. This changes how much of that gets printed.
    """

    def __init__(self, sweep: str, cap: int = _SKIP_LINE_CAP):
        self.sweep = sweep
        self.cap = cap
        self.counts: dict[str, int] = {}

    def record(self, tid: str, e: BaseException) -> None:
        """Print the first `cap` skips of each distinct cause; tally the rest.

        The key is (exception type, message) so two different defects hitting the
        same sweep stay separately visible instead of masking each other.
        """
        key = f"{type(e).__name__}: {e}"
        n = self.counts.get(key, 0) + 1
        self.counts[key] = n
        if n <= self.cap:
            # Byte-identical to the pre-cap line: the row name must stay in it.
            print(f"[orchestrator] {self.sweep}: {tid} skipped: {e}")

    def flush(self) -> None:
        """One summary line per SUPPRESSED cause — silent when nothing was capped.

        Staying silent matters: a tick where every row reconciled cleanly, or
        where fewer than `cap` rows failed, must not gain a new line.
        """
        for key, n in self.counts.items():   # insertion order = first-seen order
            if n <= self.cap:
                continue
            short = key if len(key) <= _SKIP_KEY_MAXLEN else key[:_SKIP_KEY_MAXLEN] + "…"
            print(f"[orchestrator] {self.sweep}: 같은 원인으로 {n - self.cap}건 "
                  f"추가 skip ({short})")


# --- touches overlap -------------------------------------------------------
# A pure, stdlib-only predicate for "may these two same-repo tasks run at the
# same time?". It lives at module level (no Orchestrator state) and sits on the
# 5-minute tick path, so — like rescope.py — it uses ONLY stdlib and stays a
# pure string computation: no fnmatch, no filesystem, no network.
#
# Glob-vs-glob overlap is undecidable in general, so this is deliberately
# CONSERVATIVE: when in doubt it reports overlap, which serialises the tasks —
# the safe default the serial-per-repo invariant already guarantees. It is only
# ever consulted when max_parallel_per_repo > 1; at cap 1 the dispatch
# cap short-circuits before any of this runs.

def _as_glob_list(v) -> list[str]:
    """Coerce a payload field (touches / depends_on) to a list of non-empty
    strings. Anything else — a bare string, None, a mapping — yields []."""
    if not isinstance(v, (list, tuple)):
        return []
    return [s.strip() for s in v if isinstance(s, str) and s.strip()]


def _static_prefix(glob: str) -> str:
    """The leading path components of a glob BEFORE its first wildcard.

    `a/b/*.py` -> `a/b`, `a/b.py` -> `a/b.py`, `**/x` -> `` (empty: a leading
    wildcard can match anywhere). Pure split on `/`; a component is static only
    when it contains none of the glob metacharacters `*?[`.
    """
    prefix: list[str] = []
    for comp in glob.strip("/").split("/"):
        if any(ch in comp for ch in "*?["):
            break
        prefix.append(comp)
    return "/".join(prefix)


def _globs_overlap(a: str, b: str) -> bool:
    """Conservative overlap of two globs via static-prefix containment.

    An empty static prefix (leading wildcard) can reach anywhere, so it overlaps
    everything. Otherwise two prefixes overlap when they are equal or one is a
    path-component ancestor of the other (the trailing `/` guard stops `a/b`
    from being read as an ancestor of the sibling `a/bc`).
    """
    pa, pb = _static_prefix(a), _static_prefix(b)
    if pa == "" or pb == "":
        return True
    if pa == pb:
        return True
    return pb.startswith(pa + "/") or pa.startswith(pb + "/")


def _touches_disjoint(a_globs: list[str], b_globs: list[str]) -> bool:
    """True iff no glob in one set overlaps any glob in the other."""
    return not any(_globs_overlap(a, b) for a in a_globs for b in b_globs)


# --- heavy-task routing ----------------------------------------------------
# A heavy task (gradle build, emulator run, long job) goes to an online remote
# that advertises the `heavy` capability, and comes back to its for_project
# owner when that remote goes quiet.
REMOTE_ONLINE_S = 900.0            # liveness "online" bound
REMOTE_ACCEPT_TIMEOUT_S = 600.0    # DISPATCHED -> ACCEPT bound

# Ledger `rerouted_from.reason` values — shown in status/trace/api: wire format.
REROUTE_ACCEPT_TIMEOUT = "accept-timeout"
REROUTE_AGENT_STALE = "agent-stale"
REROUTE_REJECTED = "rejected"
REROUTE_PAUSED_GAME = "paused:game"      # the remote's owner switched it to game

# Why _route_decision sent a task to a remote instead of its owner.
ROUTE_HEAVY = "heavy"          # heavy task → `heavy` remote (envelope requires heavy)
ROUTE_OVERFLOW = "overflow"    # owner full → idle `general` remote (no requires)


def _payload_bool(v) -> bool | None:
    """True/False for a bool or a true/false-ish string; None otherwise."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "yes", "1"):
            return True
        if s in ("false", "no", "0"):
            return False
    return None


def _worker_mode_beats_human_glob(payload: dict | None) -> bool:
    """Should a task a human owns only by GLOB go to an AI agent instead?

    True when the payload's `worker_mode` is one the queue dispatches on its own
    (tasks.DISPATCHABLE_MODES) and the task carries no explicit "a person must
    decide" marker (`decision` tag / `needs_decision: true` — the same predicate
    as task_deps / the dashboard's human `why`). A worker prep task under a
    person's `foo-*` glob is a machine's job; without this, dispatch() parked it
    as a kind-human AWAITING_HUMAN row. Never raises: any odd payload → False,
    i.e. today's human answer.
    """
    try:
        if not isinstance(payload, dict):
            return False
        # Lazy: tasks.py imports Task from this module at its top.
        from .tasks import DISPATCHABLE_MODES
        from .. import task_deps
        mode = payload.get("worker_mode")
        if not isinstance(mode, str) or mode.strip().lower() not in DISPATCHABLE_MODES:
            return False
        raw_tags = payload.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = raw_tags.split(",")
        tags = [str(t).strip().lower() for t in raw_tags]
        marker = {"tags": tags,
                  "needs_decision": bool(_payload_bool(payload.get("needs_decision")))}
        return not task_deps._has_decision_marker(marker)
    except Exception:  # noqa: BLE001 - fail-closed to the human owner
        return False


def is_heavy(payload: dict | None, repo_dir: Path | None) -> bool:
    """Is this task heavy enough to prefer a stronger machine?

    1. `heavy: false` — never (the explicit opt-out beats every signal below).
    2. `heavy: true` — always.
    3. `emulator` / `screen_check` (carried as `heavy_signals` by the loader, or
       under their own names) or a `long_job`.
    4. A `gradlew` at the resolved repo checkout root (`repo_dir`; None for a
       vault task or a clone not on disk yet).
    Pure apart from that one stat. Any error → False, i.e. the existing routing.
    """
    try:
        p = payload or {}
        flag = _payload_bool(p.get("heavy"))
        if flag is not None:
            return flag
        if p.get("heavy_signals"):
            return True
        if _payload_bool(p.get("emulator")) or _payload_bool(p.get("screen_check")):
            return True
        if p.get("long_job"):
            return True
        if repo_dir is not None and (Path(repo_dir) / "gradlew").exists():
            return True
        return False
    except Exception:  # noqa: BLE001 - fail-closed to the existing routing
        return False


# A repo whose tasks must never overflow to a remote declares it with this
# file at its root (its content is comments only; presence is the signal).
REPO_LOCAL_ONLY_FILE = ".macp/local_only"
# A repo declares the host tools its build/tests need, one per line (`#`
# comments allowed), so every task on it inherits them without frontmatter.
REPO_REQUIRES_TOOLS_FILE = ".macp/requires_tools"
_REPO_ROUTING_FILES = (REPO_LOCAL_ONLY_FILE, REPO_REQUIRES_TOOLS_FILE)

# Bound on each local git read below. A hung one ends the attempt, so a repo
# costs routing at most this long before its working tree is read instead.
ROUTING_GIT_TIMEOUT_S = 3


def _routing_files_at_origin(clone: Path) -> dict[str, str] | None:
    """{path: text} of the routing files on origin's default branch, as last
    fetched — or None when that branch is unknown (not a git clone, no origin).

    Reads refs and objects only: no fetch, and nothing in the clone moves. May
    raise (git missing, timeout, unreadable object); the caller falls back."""
    # Without its own `.git`, git would answer for a repository further up.
    if not (clone / ".git").exists():
        return None

    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(clone), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=ROUTING_GIT_TIMEOUT_S,
            # a partial clone must not download a missing object from here
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})

    # origin/HEAD, else main — the rule of stages.default_branch.
    for ref in ("refs/remotes/origin/HEAD", "refs/remotes/origin/main"):
        tree = git("ls-tree", ref, "--", *_REPO_ROUTING_FILES)
        if tree.returncode == 0:
            break
    else:
        return None
    found: dict[str, str] = {}
    for line in tree.stdout.splitlines():        # <mode> <type> <sha>\t<path>
        meta, _, path = line.partition("\t")
        _mode, kind, sha = meta.split()
        if kind != "blob":
            continue
        found[path] = ""                         # local_only: presence is all
        if path == REPO_REQUIRES_TOOLS_FILE:
            blob = git("cat-file", "blob", sha)
            blob.check_returncode()
            found[path] = blob.stdout
    return found


def _routing_files_in_tree(clone: Path) -> dict[str, str]:
    """The same files as they are in the clone's working tree. Never raises."""
    found: dict[str, str] = {}
    for path in _REPO_ROUTING_FILES:
        try:
            f = clone / path
            if f.is_file():
                found[path] = ""
                found[path] = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return found


def repo_routing_files(repo_dir: Path | None,
                       cache: dict[str, dict[str, str]] | None = None) -> dict[str, str]:
    """{path: text} of the `.macp/` files that steer routing, for the repo whose
    shared clone is `repo_dir` (None: a vault task → {}).

    Read from origin's default branch, not from the clone's working tree: tasks
    run in worktrees of their own, so nothing keeps that tree current. The
    engine's sat 416 commits behind (2026-12-24), before `.macp/local_only`
    existed, and its tasks went to remotes that cannot run its suite. The
    working tree answers only when origin's branch cannot be read. `cache` holds
    the answer per clone for one routing pass. Never raises."""
    if repo_dir is None:
        return {}
    key = str(repo_dir)
    if cache is not None and key in cache:
        return cache[key]
    clone = Path(repo_dir)
    try:
        found = _routing_files_at_origin(clone)
    except Exception:  # noqa: BLE001 - git failed or hung: the tree, as before
        found = None
    if found is None:
        found = _routing_files_in_tree(clone)
    if cache is not None:
        cache[key] = found
    return found


def repo_local_only(repo_dir: Path | None,
                    cache: dict[str, dict[str, str]] | None = None) -> bool:
    """Does the repo (shared clone `repo_dir`) declare `.macp/local_only`?
    (repo_routing_files says where that is read, and what `cache` is.)

    The engine repo does: its full test suite runs 11~20 minutes on the
    dispatching host but overran a slower remote's 25-minute tool cap, so the
    run could not verify and parked for a person (#288 on macbook, 2026-12-13).
    None (a vault task) or a clone not on disk → False."""
    return REPO_LOCAL_ONLY_FILE in repo_routing_files(repo_dir, cache)


def overflow_eligible(payload: dict | None, existing: Assignment | None = None,
                      repo_dir: Path | None = None,
                      cache: dict[str, dict[str, str]] | None = None) -> bool:
    """May this (non-heavy) task go to an idle `general` remote when its
    catch-all owner on the dispatching host is full? (Orchestrator._overflow_pick)

    Never:
    - a vault task (no `repo`): its checkout is the dispatching host's vault;
    - a `long_job` task: the job's real data cache lives on the dispatching host
      only (2026-12-08 an ai-stock long_job on desktop-wsl skipped its 12
      real-cache tests and failed);
    - `local_only: true` in the frontmatter, or a repo (shared clone
      `repo_dir`) that declares `.macp/local_only` (repo_local_only);
    - a task a person must decide (`decision` tag / `needs_decision: true`);
    - a task a remote REJECTed (its latest reroute, or any reroute in its
      history, was `rejected`).
    Any error → False, i.e. the existing routing (wait for the owner's slot).
    """
    try:
        p = payload or {}
        if not p.get("repo") or p.get("long_job"):
            return False
        if _payload_bool(p.get("local_only")) is True or repo_local_only(repo_dir, cache):
            return False
        from .. import task_deps
        raw_tags = p.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = raw_tags.split(",")
        marker = {"tags": [str(t).strip().lower() for t in raw_tags],
                  "needs_decision": bool(_payload_bool(p.get("needs_decision")))}
        if task_deps._has_decision_marker(marker):
            return False
        if existing is not None:
            rr = getattr(existing, "rerouted_from", None) or {}
            if rr.get("reason") == REROUTE_REJECTED:
                return False
            if any(isinstance(h, dict) and h.get("type") == "rerouted"
                   and h.get("reason") == REROUTE_REJECTED
                   for h in (existing.history or [])):
                return False
        return True
    except Exception:  # noqa: BLE001 - fail-closed to the owner's queue
        return False


def needs_device(payload: dict | None, repo_dir: Path | None,
                 app_paths: tuple[str, ...] = ("app/",)) -> bool:
    """May this task need a device check (screen check / emulator) after verify?

    Routing happens before any diff exists, so this mirrors what the runner's
    post-verify screen check can do, conservatively:

    1. `emulator` / `screen_check` asked for (`heavy_signals`, or under their own
       names) → True.
    2. A vault task (no `repo`) → False: there is no app to look at.
    3. The repo checkout is unknown (not cloned yet / unresolvable) → True: keep
       it where a device check is possible.
    4. No `gradlew` at the checkout root → False: the runner's screen check is a
       no-op for a non-app repo (screen_check.is_app_repo).
    5. Any of the repo's `app_paths` (default `app/`; widened per repo in the
       vault's beta_publish_config) exists as a directory → True: an app diff
       turns the screen check on by default.
    Otherwise False (e.g. a Gradle server repo). Any error → True (safe side).

    There is deliberately no `screen_check: false` exemption: that frontmatter
    value never reaches the payload (tasks.load_dispatchable carries only true
    signals), so the runner would still run the check on an app diff.
    """
    try:
        p = payload or {}
        if p.get("heavy_signals"):
            return True
        if _payload_bool(p.get("emulator")) or _payload_bool(p.get("screen_check")):
            return True
        if not p.get("repo"):
            return False
        if repo_dir is None or not Path(repo_dir).is_dir():
            return True
        root = Path(repo_dir)
        if not (root / "gradlew").exists():
            return False
        for ap in app_paths:
            rel = str(ap).strip().strip("/")
            if rel and (root / rel).is_dir():
                return True
        return False
    except Exception:  # noqa: BLE001 - fail toward the host that has the node
        return True


def _tool_names(raw) -> set[str]:
    """`requires_tools` as written — a list, or a comma/space-separated string."""
    if isinstance(raw, str):
        raw = raw.replace(",", " ").split()
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(t).strip() for t in raw if str(t).strip()}


def required_tools(payload: dict | None, repo_dir: Path | None,
                   cache: dict[str, dict[str, str]] | None = None) -> set[str]:
    """Host tools this task's run needs: the task's `requires_tools` plus the
    repo's `.macp/requires_tools` (repo_routing_files; `repo_dir` is its shared
    clone, None for a vault task). Compared with a runner's reported
    `missing_tools` in _pick_remote. Never raises; an unreadable declaration
    adds nothing, which keeps today's routing."""
    try:
        need = _tool_names((payload or {}).get("requires_tools"))
        text = repo_routing_files(repo_dir, cache).get(REPO_REQUIRES_TOOLS_FILE, "")
        return need | _tool_names(" ".join(ln.split("#", 1)[0] for ln in text.splitlines()))
    except Exception:  # noqa: BLE001 - an unreadable declaration requires nothing
        return set()


def _reads_routing_files_once(method):
    """Orchestrator method decorator: one pass over many tasks reads each repo's
    routing files once (repo_routing_files `cache`). Dropped when the pass ends,
    so the next tick sees what was fetched in between."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        self._routing_files = {}
        try:
            return method(self, *args, **kwargs)
        finally:
            self._routing_files = None
    return wrapper


class Orchestrator:
    # repo_routing_files cache of the pass under way; None outside one.
    _routing_files: dict[str, dict[str, str]] | None = None

    def __init__(self, mailbox: Mailbox, registry: Registry, ledger: Ledger,
                 notify: human.Notifier = human.default_notifier, max_attempts: int = 2,
                 fail_cooldown_s: float = 6 * 3600, stale_timeout_s: float = 3600,
                 fail_cooldown_base_s: float = 900, fail_backoff: float = 4.0,
                 poison_threshold: int = 3, daily_run_budget: int = 40,
                 max_parallel_per_repo: int = 2,
                 max_parallel_gradle_builds: int = 0,
                 capacity_cooldown_s: float = 1800,
                 capacity_cooldown_max_s: float = 6 * 3600,
                 job_poll_cooldown_s: float = 300,
                 default_uri: str = f"git://{DEFAULT_ROOT}",
                 mailbox_base: Path | None = None,
                 alert_route=None,
                 assign_timeout_s: float = ASSIGN_TTL_S,
                 host_guard: build_guard.HostGuard | None = None,
                 sweep_state_path: Path | None = None):
        self.mb = mailbox                 # default; used for collect (pulls replies)
        self.reg = registry
        self.ledger = ledger
        self.notify = notify
        # Noise-tier router in front of `notify` (scripts/NOTIFY_ALERTS.md).
        # NOT named `route` — that is the task→agent router method below.
        # Injectable so tests pin state files to a tmp dir; the default reads
        # its paths from NOTIFY_VAULT_DIR at call time (same seam notify_send.sh
        # honours). `notify` keeps its (text, link) shape — injected fakes only
        # ever see send-verdict deliveries.
        self.alert_route = alert_route or notify_format.route
        self.max_attempts = max_attempts
        self.fail_cooldown_s = fail_cooldown_s          # cap on the tiered cooldown
        self.fail_cooldown_base_s = fail_cooldown_base_s  # 1st re-dispatch delay
        self.fail_backoff = fail_backoff                # escalation factor
        self.poison_threshold = poison_threshold        # re-fails before quarantine
        self.daily_run_budget = daily_run_budget        # max task-runs/day (0=∞)
        # Per-repo concurrent in-flight cap (default 2 = concurrency on; leaf 5 flipped
        # it 1→2). Only same-repo tasks whose touches do not overlap get dispatched
        # concurrently; the rest stay serial. A sub-constraint of the global
        # usage_guard slot (#191) — does not raise the global cap or double-count.
        self.max_parallel_per_repo = max_parallel_per_repo
        # Cross-checkout concurrent gradle-capable-run global cap (memory guard, 8GB;
        # [[runner-cgroup-memhigh-freeze-orphan-gradle]]). 0/negative = unlimited
        # (dormant); only enforced at dispatch when > 0. Separate from the usage_guard
        # quota slot and the per-repo cap, and does not double-count (counts only
        # gradle runs). Default is 0, so today's behavior is unchanged.
        self.max_parallel_gradle_builds = max_parallel_gradle_builds
        # Memory / host-in-use checks before a heavy build (None = none), and where
        # the beta sweep records its own build (None = beta_publish's default).
        self.host_guard = host_guard
        self.sweep_state_path = sweep_state_path
        self._unpublishable_logged: set[tuple[str, str]] = set()
        self.capacity_cooldown_s = capacity_cooldown_s  # re-check delay after a
                                                        # usage/rate limit (no refail)
        self.capacity_cooldown_max_s = capacity_cooldown_max_s  # cap on that backoff
        self.job_poll_cooldown_s = job_poll_cooldown_s  # re-check delay while a
                                                        # detached long_job runs
        self.stale_timeout_s = stale_timeout_s
        # How long a row may stay DISPATCHED before requeue_unstarted takes it
        # back (the runner uses the same bound for an envelope it finds late).
        self.assign_timeout_s = assign_timeout_s
        # This tick's hold verdicts (hold_wait's inputs). tick() sets them before
        # anything is sent, so _retry / _reroute judge an assignment exactly as
        # the dispatch pass does. Outside a tick (CLI collect / serve): no hold.
        self._hold = {"paused": False, "usage_hold": None, "budget_exceeded": False}
        self.default_uri = default_uri
        # Base for RELATIVE mailbox uris opened later, per agent (`_mailbox_for`).
        # None = open_mailbox's own default (the cwd), so every existing caller
        # and test is unchanged; `_main` passes the vault root so a registry's
        # relative `mailbox: file://Worker/agents` resolves against the vault
        # instead of wherever the process was started.
        self._mb_base = mailbox_base
        self._agent_mb: dict[str, Mailbox] = {}
        # Side channel set by usage_hold(): {"release_eta"} of the last blocked
        # verdict (decision["release_eta"]), None when not blocked. usage_hold()
        # itself keeps returning str | None.
        self.usage_hold_info: dict | None = None

    def _runs_today(self) -> int:
        """Cost proxy: task pipeline runs started today (Worker/runs/<YYYYMMDD…>)."""
        day = dt.datetime.now().strftime("%Y%m%d")
        runs = self.ledger.root.parent / "runs"
        if not runs.exists():
            return 0
        return sum(1 for p in runs.iterdir() if p.name.startswith(day))

    def budget_exceeded(self) -> bool:
        return bool(self.daily_run_budget) and self._runs_today() >= self.daily_run_budget

    def paused(self) -> bool:
        """Manual quiesce switch: touch Worker/_state/PAUSED to stop starting new
        work (dispatch) while still collecting in-flight replies — e.g. to drain
        the system to zero before an upgrade. Remove the file to resume."""
        return (self.ledger.root.parent / "_state" / "PAUSED").exists()

    # -- Agent liveness (control-plane health mgmt) -----------------------
    def _seen_path(self) -> Path:
        return self.ledger.root.parent / "_state" / "agent_seen.json"

    # -- Agent work|game mode (agent_mode.py) -----------------------------
    def _agent_mode_path(self) -> Path:
        """`Worker/agents/_state/agent_mode.json`, anchored like paused() /
        _seen_path(). A ledger without a `.root` (the SQLite backend) falls back
        to the vault's `Worker/` dir."""
        try:
            worker_dir = self.ledger.root.parent
        except AttributeError:
            worker_dir = paths.vault_root_or_cwd() / "Worker"
        return agent_mode.state_path(worker_dir)

    def agent_modes(self) -> dict[str, dict]:
        """`{agent_id: {"mode", "since", "reason"}}`; `{}` (everyone works) on
        any error — fail-open, never raises into the tick."""
        try:
            return agent_mode.read_modes(self._agent_mode_path())
        except Exception:  # noqa: BLE001 - fail-open to work
            return {}

    def _record_seen(self, agent_id: str) -> None:
        """Any inbound message = a liveness signal from that agent. Recorded to a
        gitignored state file so the control plane knows who's alive without SSH."""
        if not agent_id or agent_id == m.ORCHESTRATOR:
            return
        try:
            if self.reg.get(agent_id).is_human:
                return      # humans send no heartbeat (same rule as agent_liveness)
        except Exception:
            pass            # unregistered sender / broken registry: record as before
        try:
            p = self._seen_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                seen = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                seen = {}
            seen[agent_id] = m.now_iso()
            p.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def agent_liveness(self, stale_after_s: float = 900,
                       now: float | None = None) -> dict[str, dict]:
        """Per-(non-human)-agent health: online < stale_after < stale < 3x < dead;
        'unknown' if never seen. Humans aren't heartbeat-monitored."""
        now = now if now is not None else dt.datetime.now().timestamp()
        try:
            seen = json.loads(self._seen_path().read_text(encoding="utf-8"))
        except Exception:
            seen = {}
        out: dict[str, dict] = {}
        for ag in self.reg.agents:
            if ag.is_human:
                continue
            ts = seen.get(ag.id)
            if not ts:
                out[ag.id] = {"status": "unknown", "last_seen": None, "age_s": None}
                continue
            age = now - _parse_ts(ts)
            status = ("online" if age < stale_after_s
                      else "stale" if age < 3 * stale_after_s else "dead")
            out[ag.id] = {"status": status, "last_seen": ts, "age_s": round(age)}
        return out

    # -- Worker slots (free-slot dispatch) ---------------------------------
    def _slots_path(self) -> Path:
        return self.ledger.root.parent / "_state" / "agent_slots.json"

    def agent_slots(self) -> dict:
        """`{agent_id: {"max", "used", "ts"}}` — the slots each runner last
        announced in a HEARTBEAT, stamped with this host's clock at collect.
        `{}` on any error. Gitignored state, beside agent_seen.json."""
        try:
            d = json.loads(self._slots_path().read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _record_slots(self, msg: m.Envelope) -> None:
        """Keep the `slots` a runner's HEARTBEAT carries. A heartbeat without
        them (a runner on older code) changes nothing. Never raises."""
        try:
            p = msg.payload or {}
            slots = p.get("slots")
            rec = {"max": max(0, int(slots["max"])),
                   "used": max(0, int(slots.get("used") or 0)), "ts": m.now_iso()}
            known = self.agent_slots()
            # The runner's tool probe (runner.probe_tools). A heartbeat without
            # it (a runner on older code) keeps the last report it had, if any.
            prev = known.get(msg.frm) if isinstance(known.get(msg.frm), dict) else {}
            for key in ("missing_tools", "probed_tools"):
                val = p.get(key, prev.get(key))
                if isinstance(val, list):
                    rec[key] = [str(t) for t in val if str(t).strip()]
            known[msg.frm] = rec
            p = self._slots_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(p, json.dumps(known, ensure_ascii=False, indent=2),
                              encoding="utf-8")
        except Exception:
            pass

    def agent_missing_tools(self, agent_id: str) -> list[str]:
        """The tools `agent_id`'s runner last reported missing (its HEARTBEAT's
        `missing_tools`, kept in agent_slots.json). [] when it never reported —
        unknown is read as "has everything", the routing before the probe."""
        rec = self.agent_slots().get(agent_id)
        tools = rec.get("missing_tools") if isinstance(rec, dict) else None
        return [str(t) for t in tools] if isinstance(tools, list) else []

    def _busy_by_agent(self, skip: str | None = None) -> Counter:
        """agent id -> how many of its ledger rows are in flight (`skip` = a
        task id to leave out: the row a retry is about to re-send)."""
        return Counter(a.agent_id for a in self.ledger.all()
                       if a.state in _IN_FLIGHT and a.task_id != skip)

    def _slot_gate(self, agent: Agent, payload: dict | None = None,
                   busy: Counter | None = None, now: float | None = None, *,
                   job_state: str | None = None) -> SlotGate:
        """Room on `agent` for one more run of `payload`, read-only.

        A `bypass_guard` task always has a capacity of at least 1: its worker
        may announce 0 because its usage headroom is gone, and a bypass task is
        allowed to run then, one at a time. So is a long_job's start or poll
        (`long_job_phase(payload, job_state)`), which needs no usage headroom at
        all. A worker that stopped announcing (REMOTE_ONLINE_S) has no slot
        for anything."""
        now = now if now is not None else dt.datetime.now().timestamp()
        used = (busy if busy is not None else self._busy_by_agent()).get(agent.id, 0)
        cap = max(1, int(agent.concurrency or 1))          # never announced
        try:
            rec = self.agent_slots().get(agent.id)
            if isinstance(rec, dict):
                silent = now - _parse_ts(rec.get("ts"))
                if silent >= REMOTE_ONLINE_S:
                    return SlotGate(0, 0, used, silent)
                cap, used = int(rec["max"]), max(used, int(rec.get("used") or 0))
        except Exception:  # noqa: BLE001 - an unreadable record = never announced
            pass
        if (payload or {}).get("bypass_guard") or long_job_phase(payload, job_state):
            cap = max(cap, 1)
        return SlotGate(cap - used, cap, used)

    def _job_state(self, slug: str | None, payload: dict | None) -> str | None:
        """jobs.poll() state of `slug`'s long_job on this host — what
        `long_job_phase` judges — or None for a task without a long_job.
        Read-only (a file read and a signal-0 probe), so the queue view calls it
        too. Never raises: None keeps the task under the usage hold, as before."""
        if not slug or not (payload or {}).get("long_job"):
            return None
        try:
            from . import jobs
            return jobs.poll(slug).get("state")
        except Exception:  # noqa: BLE001 - fail toward the existing hold
            return None

    def _assignable(self, agent: Agent, payload: dict | None,
                    skip: str | None = None) -> bool:
        """May `payload` be sent to `agent` right now? The one judgment every
        assignment passes: this tick's holds (pause, usage, daily budget —
        `bypass_guard` passes the cost holds, a long_job's start or poll the
        usage hold), this host's room for a heavy build (`_build_gate`, a local
        agent only) and a free slot on that worker. `skip` is the task's own id:
        its row is left out of the counts, and its long_job state is read."""
        job_state = self._job_state(skip, payload)
        if hold_wait(payload, **self._hold, job_state=job_state) is not None:
            return False
        if agent.is_human:
            return True
        if not agent.is_remote:
            bg = self._build_gate(skip or "", payload, self._checkout_inflight())
            if bg.wait is not None:
                print(f"[orchestrator] {skip}: not re-sent — {self._build_hold_log(bg)}")
                return False
        return self._slot_gate(
            agent, payload, self._busy_by_agent(skip), job_state=job_state).free > 0

    def _fail_cooldown(self, refail_count: int) -> float:
        """Tiered backoff: a first failure retries fast (transient stage flakes
        shouldn't stall a project for hours), and repeated failures back off
        toward the full cap (a genuinely stuck task shouldn't churn). E.g. base
        15m -> 1h -> 4h -> capped at fail_cooldown_s."""
        cd = self.fail_cooldown_base_s * (self.fail_backoff ** max(0, refail_count))
        return min(cd, self.fail_cooldown_s)

    def _capacity_cooldown(self, capacity_retry_count: int) -> float:
        """Backoff for consecutive usage/rate-limit deferrals.

        A capacity limit is not the task's fault, so it never poisons the task and
        the task must resume by itself once quota returns — but the re-check has to
        back off. At the flat 30min it used to re-check, a task whose every attempt
        hit an exhausted weekly quota re-dispatched ~40x/day (the daily_run_budget
        cap) for days, each one spending a full pipeline just to rediscover the
        limit. Exponential from capacity_cooldown_s, capped, so it stays
        self-healing but cheap.
        """
        cd = self.capacity_cooldown_s * (self.fail_backoff ** max(0, capacity_retry_count))
        return min(cd, self.capacity_cooldown_max_s)

    def _mailbox_for(self, agent: Agent) -> Mailbox:
        """Dispatch to each agent via ITS declared transport (registry
        `mailbox`): a local agent uses file:// (no git churn), a remote agent
        git:// (synced through the vault repo). The orchestrator only addresses
        the agent id — location-agnostic. Falls back to the default mailbox."""
        uri = getattr(agent, "mailbox", None)
        if not uri or uri == self.default_uri:
            return self.mb
        if uri not in self._agent_mb:
            self._agent_mb[uri] = open_mailbox(uri, base=self._mb_base)
        return self._agent_mb[uri]

    # -- Router -----------------------------------------------------------
    def route(self, slug: str, payload: dict | None = None, *,
              existing: Assignment | None = None,
              busy: Counter | None = None) -> Agent | None:
        """The agent a task goes to. With no payload this is the plain
        for_project owner — every slug-only caller (queue view, human-owned
        check) keeps its exact old answer. With a payload, a dispatchable
        non-decision task a human owns only by glob goes to the most specific
        non-human agent (see _route_decision). `busy` = in-flight rows per
        agent, for a caller that simulates claims (default: the ledger)."""
        return self._route_decision(slug, payload, existing, busy)[0]

    def _route_decision(self, slug: str, payload: dict | None,
                        existing: Assignment | None = None,
                        busy: Counter | None = None,
                        ) -> tuple[Agent | None, Agent | None, str]:
        """(agent, fallback, why). `fallback` is the for_project owner when a
        remote was picked instead of it, else None; `why` is ROUTE_HEAVY or
        ROUTE_OVERFLOW then, else "". Only an AI-local owner is ever bypassed: a
        human or a project-owned remote keeps its task.

        Two reasons to bypass it: the task is heavy (_pick_remote with `heavy`),
        or — for an ordinary task — the owner is the `"*"` catch-all, it has no
        free slot, and an idle `general` remote does (_overflow_pick).

        A task with `local_only: true` in its frontmatter is never moved to a
        remote for either reason.

        One exception to "a human keeps its task": when the human matched the
        slug only by GLOB and the payload is a dispatchable, non-decision task
        (_worker_mode_beats_human_glob), the base becomes the most specific
        non-human match (registry `"*"` catch-all in practice) and the heavy
        branch below runs on it as usual. An exact human listing, a decision
        task, a non-dispatchable mode, or no non-human match keeps the human."""
        base = self.reg.for_project(slug)
        if (payload is not None and base is not None and base.is_human
                and not base.matches_exactly(slug)
                and _worker_mode_beats_human_glob(payload)):
            alt = self.reg.for_project(slug, skip_human_globs=True)
            # No log line here: route() also runs on every tick's remote-queue
            # view (_route_for), so a print would repeat each tick.
            if alt is not None and not alt.is_human:
                base = alt
        if payload is None or base is None or base.is_human or base.is_remote:
            return base, None, ""
        if _payload_bool(payload.get("local_only")) is True:
            return base, None, ""
        repo_dir = self._heavy_repo_dir(payload)
        if not is_heavy(payload, repo_dir):
            pick = self._overflow_pick(base, payload, existing, busy)
            return (pick, base, ROUTE_OVERFLOW) if pick is not None else (base, None, "")
        device = needs_device(payload, repo_dir, self._app_paths(payload))
        pick = self._pick_remote(CAP_HEAVY, existing, need_device=device,
                                 payload=payload, busy=busy,
                                 job_state=self._job_state(slug, payload))
        return (pick, base, ROUTE_HEAVY) if pick is not None else (base, None, "")

    def _overflow_pick(self, base: Agent, payload: dict,
                       existing: Assignment | None = None,
                       busy: Counter | None = None) -> Agent | None:
        """An idle `general` remote for an ordinary task whose owner is full, or
        None (the task waits for its owner, as before).

        Only the dispatching host's `"*"` catch-all (worker-default) overflows,
        only when its slot gate says no room (`_slot_gate(...).free <= 0` — a
        free slot there always wins), and only for an overflow_eligible task.
        Which remote is usable is the same single check heavy routing uses
        (_pick_remote). The ledger keeps `fallback_agent`, so reroute_remote
        brings the task back exactly like a heavy one. A repo that declares
        `.macp/local_only` (the engine repo) never overflows; heavy routing in
        _route_decision does not read that file, so its heavy tasks go as before."""
        if "*" not in (base.projects or []) or not overflow_eligible(
                payload, existing, repo_dir=self._heavy_repo_dir(payload),
                cache=self._routing_files):
            return None
        if self._slot_gate(base, payload, busy).free > 0:
            return None
        return self._pick_remote(CAP_GENERAL, existing, payload=payload, busy=busy)

    @staticmethod
    def _app_paths(payload: dict | None) -> tuple[str, ...]:
        """The repo's screen-check app paths (vault beta_publish_config entry,
        default `app/`) — the same source the runner's screen check reads."""
        try:
            from . import beta_publish, repos, screen_check
            repo = (payload or {}).get("repo")
            entry = beta_publish.repo_config(repos.repo_name(str(repo))) if repo else None
            return screen_check.app_paths(entry)
        except Exception:  # noqa: BLE001 - config is optional
            return ("app/",)

    @staticmethod
    def _heavy_repo_dir(payload: dict | None) -> Path | None:
        """The shared clone root of an external-repo task (where `gradlew` would
        sit) — the same resolution as _is_gradle_checkout. None for a vault task."""
        repo = (payload or {}).get("repo")
        if not repo:
            return None
        try:
            from . import repos
            return repos.local_path(str(repo))
        except Exception:  # noqa: BLE001 - unresolvable → not gradle-heavy
            return None

    def _pick_remote(self, capability: str = CAP_HEAVY,
                     existing: Assignment | None = None,
                     now: float | None = None, *,
                     need_device: bool = False,
                     payload: dict | None = None,
                     busy: Counter | None = None,
                     job_state: str | None = None) -> Agent | None:
        """The first remote advertising `capability` (registry order) that is
        usable now — `heavy` for heavy routing, `general` for overflow.

        This is THE single "is this remote available?" check — online by
        agent_liveness (REMOTE_ONLINE_S), not in `game` mode (a game agent
        counts as offline — agent_mode.py), with a free slot (_slot_gate, which
        reads `job_state` the way it reads `bypass_guard`),
        and not the agent that last REJECTED this very task (or that it was just
        rerouted away from and now waits in the queue for its fallback — without
        that bar it would bounce straight back), and whose mailbox can
        publish right now (Mailbox.can_send). With `need_device`
        (needs_device) a remote must also advertise `device`. A remote whose
        runner reported a tool missing (HEARTBEAT `missing_tools`) that the task
        needs (required_tools) is skipped — its tests would fail for the host's
        sake, not the task's. Any future availability rule belongs here."""
        remotes = self.reg.remotes_with(capability)
        if not remotes:
            return None
        needed = (required_tools(payload, self._heavy_repo_dir(payload),
                                 self._routing_files)
                  if payload is not None else set())
        liveness = self.agent_liveness(stale_after_s=REMOTE_ONLINE_S, now=now)
        modes = self.agent_modes()
        rr = (getattr(existing, "rerouted_from", None) or {}) if existing else {}
        refused = (rr.get("agent") if rr.get("reason") == REROUTE_REJECTED
                   or is_requeued(existing) else None)
        if busy is None:
            busy = self._busy_by_agent()
        for a in remotes:
            if need_device and CAP_DEVICE not in (a.capabilities or []):
                continue
            if liveness.get(a.id, {}).get("status") != "online":
                continue
            if agent_mode.is_game(modes, a.id):
                continue
            if a.id == refused:
                continue
            if self._slot_gate(a, payload, busy, now, job_state=job_state).free <= 0:
                continue
            lacking = sorted(needed & set(self.agent_missing_tools(a.id)))
            if lacking:
                key = (a.id, "tools", tuple(lacking))
                logged = self.__dict__.setdefault("_unpublishable_logged", set())
                if key not in logged:
                    logged.add(key)
                    print(f"[orchestrator] remote routing: skipping {a.id} — "
                          f"runner lacks {', '.join(lacking)}")
                continue
            why = self._mailbox_for(a).can_send()
            if why:
                key = (a.id, why)
                logged = self.__dict__.setdefault("_unpublishable_logged", set())
                if key not in logged:
                    logged.add(key)
                    print(f"[orchestrator] remote routing: skipping {a.id} — {why}")
                continue
            return a
        return None

    # -- Dispatcher -------------------------------------------------------
    def dispatch(self, task: Task, now: float | None = None) -> Assignment | None:
        """Send a task to its owning agent. No-op if already active (dedup),
        unroutable, or recently failed (cooldown — so an open-but-unresolvable
        task is not re-processed every tick; that once looped expensive
        opus+max-effort pipelines on already-done tasks)."""
        closed = self._task_md_closed(task)
        if closed:
            print(f"[orchestrator] dispatch: {task.slug} md status={closed!r} — not dispatched")
            return None
        existing = self.ledger.load(task.slug)
        g = self._ledger_gate(existing, now)
        if g.kind in ("done", "busy"):
            return None
        # Bound here, not just inside the FAILED/REJECTED block, because the
        # re-dispatch block further down reads it under the same condition — and a
        # future reorder must not turn that into a NameError.
        deferred = g.deferred
        if g.kind == "poison":
            # Quarantine it (park for a human) once and stop churning cost.
            existing.state = AWAITING_HUMAN
            existing.updated_ts = m.now_iso()
            existing.history.append({"ts": m.now_iso(), "type": "quarantined-poison",
                                     "from": "orchestrator"})
            # Failure framing, stamped before the save below — _notify_poison
            # runs after it, so a set inside the notifier would never persist.
            existing.last_alert_kind = ALERT_QUARANTINE
            self.ledger.save(existing)
            self._notify_poison(existing)
            return None
        if g.kind in ("poll", "capacity", "cooldown"):
            return None
        agent, fallback, why = self._route_decision(task.slug, task.payload, existing)
        if agent is None:
            return None
        extra: dict = {}
        if fallback is not None and why == ROUTE_OVERFLOW:
            # An ordinary task: no `requires` on the envelope — any `general`
            # runner can run it, and the fallback path is the heavy one.
            print(f"[orchestrator] {task.slug}: overflow → {agent.id} "
                  f"({fallback.id} full; fallback {fallback.id})")
        elif fallback is not None:
            # Heavy → remote: `requires: [heavy]` rides on the ENVELOPE only. In
            # the ledger payload it would follow a reroute/_retry to the default
            # agent, which lacks the capability and would REJECT it forever.
            base_req = (task.payload or {}).get("requires") or []
            if isinstance(base_req, str):
                base_req = [base_req]
            extra["requires"] = sorted({*base_req, "heavy"})
            print(f"[orchestrator] {task.slug}: heavy → {agent.id} "
                  f"(fallback {fallback.id})")
        env_payload = {**(task.payload or {}), **extra} if extra else task.payload
        env = m.Envelope(to=agent.id, type=m.TASK_ASSIGN, task_id=task.slug,
                         payload=env_payload)
        self._mailbox_for(agent).send(env)   # via the agent's own transport
        a = Assignment(task_id=task.slug, agent_id=agent.id, corr_id=env.corr_id,
                       kind=agent.kind, payload=task.payload)
        if fallback is not None:
            a.fallback_agent = fallback.id
        if existing is not None and getattr(existing, "rerouted_from", None):
            # Keep the latest reroute on the row: it is what bars a remote that
            # REJECTED this task from being picked again (_pick_remote,
            # overflow_eligible).
            a.rerouted_from = dict(existing.rerouted_from)
        # A new row starts with an empty history. Keep when a person had the task run
        # again, and which merged PR was an earlier run's: reconcile_merged must not
        # close it on an older PR.
        a.history += [dict(h) for h in (_last_restart(existing), _last_older_pr(existing))
                      if h is not None]
        if existing and existing.state in (FAILED, REJECTED):
            # carry the accumulated count forward; only a real failure escalates it
            # (a capacity limit preserves it but doesn't count against the task).
            a.refail_count = existing.refail_count
            # Carry the timeout streak too, so consecutive timeouts across a
            # cooldown re-dispatch (not just the in-place _retry) still reach the
            # 2× park. collect() resets it on any non-timeout outcome.
            a.timeout_streak = getattr(existing, "timeout_streak", 0)
            if deferred:
                # Polling a job we asked for, or re-trying a run the checkout guard
                # held back. Neither a defect (no refail) nor a quota problem (no
                # capacity backoff) — the wait is expected and bounded by the job
                # (or the sibling run), so re-check on the flat cooldown.
                pass
            elif getattr(existing, "capacity_limited", False):
                # Consecutive quota deferrals: don't blame the task (refail stays
                # put) but do escalate the re-check interval, else this re-dispatches
                # forever while quota is out.
                a.capacity_retry_count = getattr(existing, "capacity_retry_count", 0) + 1
            else:
                a.refail_count += 1
                a.capacity_retry_count = 0   # a real outcome clears the quota streak
        if agent.is_human:
            a.state = AWAITING_HUMAN
            self._nudge(agent, a)
        self.ledger.save(a)
        return a

    def _task_md_closed(self, task: Task) -> str | None:
        """The closed status (done/cancelled/canceled) the payload's own task md
        states, else None. Every send passes dispatch(), including callers that
        build a Task without load_dispatchable (CLI dispatch). Reads `task_path`,
        not tasks.task_status(slug),
        so a payload without one is untouched. Fail-open: never raises."""
        try:
            from . import repos
            raw = (task.payload or {}).get("task_path") or ""
            if not raw:
                return None
            p = Path(raw)
            if not p.is_absolute():
                # ledger.root is Worker/assignments -> the vault root is two up.
                p = Path(self.ledger.root).parent.parent / p
            if not p.is_file():
                return None
            return repos.task_closed_from_fm(repos._frontmatter(p))
        except Exception:  # noqa: BLE001 - fail-open: dispatch as before
            return None

    def _ledger_gate(self, existing: Assignment | None,
                     now: float | None = None) -> LedgerGate:
        """dispatch()'s dedup/poison/cooldown verdict on `existing`, with no side
        effects — dispatch() performs the quarantine writes itself, and the queue
        view (queue_snapshot) reads the same verdict to explain a wait. `now` is
        resolved only for a FAILED/REJECTED row past the poison check, exactly
        where dispatch() always resolved it."""
        if existing and existing.state == DONE:
            # already completed — never re-run (dedup even if the todo status
            # wasn't marked done, e.g. a failed mark_done; this is what let a
            # merged task re-run into a duplicate PR)
            return LedgerGate("done")
        if existing and not existing.is_terminal:
            # Includes every AWAITING_HUMAN row, which is why parking is absolute:
            # a parked task is skipped here no matter what its markdown says. Do
            # NOT relax this (and do not add AWAITING_HUMAN to assignment.TERMINAL)
            # — it is what keeps a PR review or a NEEDS_INPUT question waiting for
            # the human who owes an answer. Un-parking goes through `cli resume`
            # (reconcile_resumes) or `human reply`: each moves the row to a
            # terminal state first, and only then does it reach this line as
            # re-dispatchable.
            return LedgerGate("busy")
        if existing and existing.state in (FAILED, REJECTED):
            capacity = getattr(existing, "capacity_limited", False)
            # A detached long_job in flight is a wait we asked for: not a defect,
            # so it must never poison, and it clears by itself.
            job_running = getattr(existing, "job_running", False)
            # Ditto a run the checkout guard held back: it never started, so there
            # is no evidence about the task at all. Counting that as a failure
            # would let a busy sibling quarantine a perfectly healthy task.
            checkout_busy = getattr(existing, "checkout_busy", False)
            # Ditto a row taken back into the queue (_requeue): nothing ran, and
            # the only thing it waits for is a free slot — no cooldown at all.
            requeued = is_requeued(existing)
            deferred = job_running or checkout_busy or requeued
            if not (capacity or deferred) \
                    and existing.refail_count >= self.poison_threshold \
                    and not existing.kind.startswith("human"):
                # poison task: don't retry a task that keeps failing forever — the
                # tiered cooldown alone would re-dispatch it every 6h indefinitely.
                # Capacity limits never poison — they aren't the task's fault.
                return LedgerGate("poison", None, deferred, capacity)
            if requeued:
                return LedgerGate("go", None, deferred, capacity)
            now = now if now is not None else dt.datetime.now().timestamp()
            # a usage/rate limit just needs to wait for capacity, not the escalating
            # fail backoff (which is for genuinely broken tasks). A long_job poll is
            # cheaper still — no agent is spawned — so it re-checks on a flat, short
            # interval: the capacity backoff would leave a finished job idle for up
            # to its full window before anyone noticed.
            if deferred:
                cooldown, kind = self.job_poll_cooldown_s, "poll"
            elif capacity:
                cooldown, kind = (self._capacity_cooldown(
                    getattr(existing, "capacity_retry_count", 0)), "capacity")
            else:
                cooldown, kind = self._fail_cooldown(existing.refail_count), "cooldown"
            started = _parse_ts(existing.updated_ts)
            if now - started < cooldown:
                return LedgerGate(kind, started + cooldown, deferred, capacity)
            return LedgerGate("go", None, deferred, capacity)
        return LedgerGate("go")

    @staticmethod
    def _checkout_key(payload: dict | None) -> str:
        """Which working tree a task will run in. Tasks carrying the same key
        share one checkout on disk and therefore must not run at the same time.

        External repos key on their clone URL (one ~/Worker/<name> per repo);
        everything else keys on the vault, which is itself a single checkout.
        """
        return str((payload or {}).get("repo") or "") or _VAULT_CHECKOUT

    def _checkout_owners(self) -> dict[str, str]:
        """checkout key -> slug of the live assignment holding it. Terminal and
        parked (awaiting_human) assignments hold nothing — only in-flight work
        does. Two in-flight rows on one key should not exist (that is what the
        serial dispatch prevents); if they do, either slug names the owner."""
        return {self._checkout_key(a.payload): a.task_id for a in self.ledger.all()
                if a.state in _IN_FLIGHT}

    def _checkouts_in_flight(self) -> set[str]:
        """Checkouts currently owned by a live assignment (keys of
        _checkout_owners)."""
        return set(self._checkout_owners())

    def _checkout_inflight(self) -> dict[str, list[Assignment]]:
        """checkout key -> ALL live assignment rows holding it (slug + payload).

        `_checkout_owners` (key -> single slug) is kept for the serial path and
        its two callers; this sibling is what the per-repo cap needs when
        max_parallel_per_repo > 1 — the FULL owner rows, so the overlap
        predicate can read each owner's `touches`/`depends_on` off its payload.
        Same liveness filter as `_checkout_owners`: only in-flight rows own a
        checkout (terminal and parked rows own nothing). Rows on a REMOTE agent
        are in here too, for the overlap check only: _checkout_gate leaves them
        out of this host's caps."""
        out: dict[str, list[Assignment]] = {}
        for a in self.ledger.all():
            if a.state in _IN_FLIGHT:
                out.setdefault(self._checkout_key(a.payload), []).append(a)
        return out

    def _is_remote_agent(self, agent_id: str | None) -> bool:
        try:
            return bool(agent_id) and self.reg.get(agent_id).is_remote
        except KeyError:
            return False

    def _route_for(self, t: Task, busy: Counter | None = None) -> Agent | None:
        """The agent `t` would go to this tick. A remote one runs in its own
        clone, so this host's per-repo / gradle caps do not apply to it."""
        try:
            return self.route(t.slug, t.payload, existing=self.ledger.load(t.slug),
                              busy=busy)
        except Exception:  # noqa: BLE001 - unknown → the plain owner, local gates
            return self.route(t.slug)

    def _is_gradle_checkout(self, key: str) -> bool:
        """Does this checkout key resolve to a Gradle project (a `gradlew` at its
        shared clone root)? The vault key and any non-URL key are never Gradle; a
        URL whose shared clone is not on disk yet → False (conservative — the
        dormant default means this never bites, and the protective cap wants a
        KNOWN gradle checkout, not a guess). Lazy sibling import + stdlib only, like
        the rest of the dispatch tick path (rescope.py)."""
        if not key or key == _VAULT_CHECKOUT:
            return False
        try:
            from . import repos
            return (repos.local_path(key) / "gradlew").exists()
        except Exception:
            return False

    @staticmethod
    def _can_run_concurrently(a_slug: str, a_payload: dict,
                              b_slug: str, b_payload: dict) -> bool:
        """May two tasks that share one checkout run at the SAME time?

        Pure predicate (no Orchestrator state) — the dispatch cap's inner test.
        True ONLY when: both tasks declare a `touches` glob list, those glob
        sets are disjoint (static-prefix conservative), and neither task
        `depends_on` the other. A missing/empty `touches`, any overlap, or a
        `depends_on` edge -> False -> serialise. Consulted only when
        max_parallel_per_repo > 1; at cap 1 the cap short-circuits
        before it, so this never changes serial behaviour.
        """
        a_t = _as_glob_list(a_payload.get("touches"))
        b_t = _as_glob_list(b_payload.get("touches"))
        if not a_t or not b_t:
            return False
        if b_slug in _as_glob_list(a_payload.get("depends_on")):
            return False
        if a_slug in _as_glob_list(b_payload.get("depends_on")):
            return False
        return _touches_disjoint(a_t, b_t)

    @staticmethod
    def _declared_overlap(a_payload: dict | None, b_payload: dict | None) -> bool:
        """Do both tasks declare `touches`, and do the lists overlap?

        The test for a same-repo pair with a REMOTE run in it. Such a pair shares
        no checkout, so an unknown (no `touches`) does not serialise it the way
        _can_run_concurrently does, but two runs editing the same files still
        collide at merge: on 2026-12-23 one on this host and one on a remote both
        claimed the same DB schema version."""
        a_t = _as_glob_list((a_payload or {}).get("touches"))
        b_t = _as_glob_list((b_payload or {}).get("touches"))
        return bool(a_t and b_t) and not _touches_disjoint(a_t, b_t)

    @staticmethod
    def _hold_reason(t_slug: str, t_payload: dict, held: list, cap: int) -> str:
        """WHY is `t` held behind the siblings already in `held`? A short phrase
        in the configured UI language (i18n `hold.*`) for the deferred row's
        note, so the dashboards can tell a plain cap hit from a 'touches
        undetermined' hold from a real overlap.

        Mirrors the dispatch guard's own branches (cap first, then the first
        sibling `_can_run_concurrently` rejects, classified in that predicate's
        own order: empty `touches` on either side > a depends_on edge > a genuine
        glob overlap). Pure — no Orchestrator state, stdlib + same-module helpers.
        """
        if len(held) >= cap:
            return i18n.t("hold.cap", cap=cap)
        t_touch = _as_glob_list((t_payload or {}).get("touches"))
        for o in held:
            o_payload = o.payload or {}
            if Orchestrator._can_run_concurrently(
                    t_slug, t_payload or {}, o.task_id, o_payload):
                continue
            if not t_touch or not _as_glob_list(o_payload.get("touches")):
                return i18n.t("hold.no_touches")
            if (o.task_id in _as_glob_list((t_payload or {}).get("depends_on"))
                    or t_slug in _as_glob_list(o_payload.get("depends_on"))):
                return i18n.t("hold.depends_on")
            return i18n.t("hold.overlap")
        return i18n.t("hold.serial")      # unreachable (we only hold when a sibling blocks)

    @staticmethod
    def _checkout_label(key: str) -> str:
        """Short, human-readable name for a checkout key: the repo name of a
        clone URL (`.../if-then-habits.git` -> `if-then-habits`), else the key."""
        tail = key.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return tail.removesuffix(".git") or key

    def _note_checkout_hold(self, t: Task, key: str, owner: str,
                            reason: str | None = None) -> None:
        """Make a held task's ledger row say WHY it is still waiting.

        `reason` (from `_hold_reason`) distinguishes a cap hit from a
        'touches undetermined' hold from a real overlap, so a dashboard reader
        can tell "this is just serial-per-repo" from "these two were judged to
        overlap". It flows onto the row's `last_note`, which both dashboards
        already render.

        Only a deferred row (A.is_deferred: FAILED + checkout_busy/job_running)
        is rewritten. Its note is the runner's "held by a LIVE sibling run"
        from an earlier attempt, which goes stale the moment this hold takes
        over — and the hold itself is otherwise only printed to a log nobody
        reads. A GENUINE failure in the hold keeps its note: that is the
        failure's diagnosis (Orchestrator.md and the brief escalate on it), and
        the row may still be inside its fail cooldown, so "waiting on a
        sibling" would not even be the true reason.

        Presentation only: state, history, and `updated_ts` are left alone —
        `updated_ts` is the deferral cooldown's clock, and bumping it on every
        note would silently push the re-dispatch back. Saves only when the note
        actually changes, so an unchanged hold costs no write per tick.
        """
        a = self.ledger.load(t.slug)
        if a is None or not a.is_deferred:
            return
        if reason is None:
            reason = i18n.t("hold.serial")
        other = f"`{owner}`" if owner and owner != t.slug else i18n.t("hold.other_task")
        note = i18n.t("hold.note", label=self._checkout_label(key), other=other,
                      reason=reason)[:200]
        if a.last_note == note:
            return
        a.last_note = note
        self.ledger.save(a)

    def _checkout_gate(self, t: Task, key: str, live: dict[str, list[Assignment]],
                       cap: int, *, remote: bool = False,
                       record: bool = False) -> CheckoutGate:
        """May `t` start given the in-flight rows in `live`? Pure read (no ledger
        write, no print) — the serial dispatch loop and the queue view share it.
        Per-repo cap / touches overlap first, then `_build_gate` (host checks and
        the global gradle cap). Only the dispatch loop passes `record=True`, which
        starts the task's host-in-use wait clock.

        `remote`: `t` is bound for a remote agent. A remote run works in its own
        clone and memory, so it neither obeys nor fills this host's two caps; a
        pair with one in it is held only for a declared overlap.
        """
        siblings = [o for o in live.get(key, []) if o.task_id != t.slug]
        held = [] if remote else [o for o in siblings
                                  if not self._is_remote_agent(o.agent_id)]
        if held and (len(held) >= cap or not all(
                self._can_run_concurrently(
                    t.slug, t.payload or {}, o.task_id, o.payload or {})
                for o in held)):
            reason = self._hold_reason(t.slug, t.payload or {}, held, cap)
            return CheckoutGate(WAIT_CHECKOUT_BUSY, held[0].task_id, reason)
        for o in siblings:
            if ((remote or self._is_remote_agent(o.agent_id))
                    and self._declared_overlap(t.payload, o.payload)):
                return CheckoutGate(WAIT_CHECKOUT_BUSY, o.task_id, i18n.t("hold.overlap"))
        if remote:
            return CheckoutGate(None)
        return self._build_gate(t.slug, t.payload, live, record=record)

    def _build_gate(self, slug: str, payload: dict | None,
                    live: dict[str, list[Assignment]], *,
                    record: bool = False) -> CheckoutGate:
        """Has THIS host room for one more heavy build? Asked for a run on a gradle
        checkout or with `heavy: true`: the host checks (build_guard), then for a
        gradle checkout the global cap. Every local assignment passes it — the
        dispatch loop through _checkout_gate, a retry or a reroute through
        _assignable. A check on a long_job that is already running starts no build,
        so the host checks let it through."""
        if self.host_guard is None and self.max_parallel_gradle_builds <= 0:
            return CheckoutGate(None)
        gradle = self._is_gradle_checkout(self._checkout_key(payload))
        if not gradle and _payload_bool((payload or {}).get("heavy")) is not True:
            return CheckoutGate(None)
        if self.host_guard is not None and self._job_state(slug, payload) != "running":
            hold = self.host_guard.check(slug, record=record)
            if hold is not None:
                return CheckoutGate(hold.reason, hold=hold)
        # Global gradle-build ceiling (AC b): a dispatch-time cap on concurrent
        # gradle-capable runs across ALL checkouts — a memory guard (8GB;
        # [[runner-cgroup-memhigh-freeze-orphan-gradle]]) layered BELOW the
        # per-repo cap above and SEPARATE from usage_guard's quota slots, double-
        # counting neither (it counts live gradle RUNS only). Dormant at the
        # default 0 (= unlimited); enforced only when > 0, so cap-1 behaviour is
        # bit-for-bit (AC4). `live` already carries this tick's earlier
        # dispatches, so the count holds across several gradle repos in one tick.
        # The detached beta sweep builds here too but has no ledger row, so its place
        # is added; the sweep counts these runs in return (_host_build_gate).
        if gradle and self.max_parallel_gradle_builds > 0:
            sweep = self._sweep_build_slots()
            n = self.local_gradle_runs(live, skip=slug) + sweep
            if n >= self.max_parallel_gradle_builds:
                return CheckoutGate(WAIT_GRADLE_CAP, gradle_runs=n, sweep=bool(sweep))
        return CheckoutGate(None)

    def local_gradle_runs(self, live: dict[str, list[Assignment]] | None = None,
                          skip: str = "") -> int:
        """In-flight runs on this host's gradle checkouts (`skip` = a task left out)."""
        live = self._checkout_inflight() if live is None else live
        return sum(sum(o.task_id != skip and not self._is_remote_agent(o.agent_id)
                       for o in rows)
                   for k, rows in live.items() if self._is_gradle_checkout(k))

    def _sweep_build_slots(self) -> int:
        """Places of the gradle cap the beta sweep takes (0 when unreadable)."""
        try:
            from . import beta_publish
            return beta_publish.sweep_build_slots(
                self.sweep_state_path or beta_publish.SWEEP_STATE_PATH)
        except Exception as e:  # noqa: BLE001 - the sweep must not stop dispatch
            print(f"[orchestrator] beta sweep not counted (fail-open): {e}")
            return 0

    def _build_hold_log(self, cg: CheckoutGate) -> str:
        """The log text of a _build_gate hold."""
        if cg.hold is not None:
            return cg.hold.describe()
        return (f"global gradle-build cap {self.max_parallel_gradle_builds} reached "
                f"({cg.gradle_runs} live{', beta sweep included' if cg.sweep else ''})")

    @_reads_routing_files_once
    def _dispatch_serial_per_checkout(self, runnable: list[Task]) -> list[Assignment]:
        """Dispatch, but never put two tasks in one checkout at the same time.

        Every consumer of a checkout assumes it owns it: `prepare_external_branch`
        does `checkout -f` + `checkout -B`, and stages run `git clean -fd`. Those
        are safe only under the invariant stages.py states outright — "runs are
        serial per repo". Nothing enforced it. `tick()` dispatched every runnable
        task at once, so two tasks on the same repo raced one `.git`.

        That is what happened on 2026-08-14: leaf 16 and leaf 17 (both
        ai-stock-trading, both worker_mode auto) went out together and ended up
        with 12 concurrent `claude -p` stages on one checkout. Leaf 17's finished,
        self-tested implementation was fast-forwarded onto its branch and a racing
        branch-prep reset the branch back to origin/main seconds later — the work
        survived only because the stage had tagged it. Leaf 16's long_job artifact
        was `git clean -fd`'d away by leaf 17's stage in the same window.

        Holding a task back is free: it stays open and the next tick dispatches it
        once the checkout is quiescent. A wedged in-flight assignment cannot block
        its checkout forever — reap_stale() runs first in tick() and moves it to a
        terminal state, which releases the key.

        And never hand a worker more than it has room for (`_slot_gate`): a task
        whose worker has no free slot stays in the queue, where any tick can
        still give it to whichever worker frees up, instead of in one worker's
        mailbox. Until 2026-11-25 every runnable task was pushed out at once and
        the runner judged usage and slots again before taking one; seven tasks
        sat `dispatched` on one worker for up to five days that way.
        """
        # cap=1: any non-empty `held` trips `len(held) >= cap`, which
        # short-circuits the `or` BEFORE _can_run_concurrently is ever evaluated,
        # so the concurrency path stays dormant and this loop behaves exactly
        # like the pre-cap serial one (bit-for-bit). leaf 5 flipped the default to
        # 2 (concurrency on); at cap 2 a task with no/overlapping `touches` still
        # serialises via _can_run_concurrently, only disjoint-touches pairs run
        # together — so a profile can still pin cap=1 to force every repo serial.
        live = self._checkout_inflight()
        busy = self._busy_by_agent()
        cap = max(1, int(self.max_parallel_per_repo))   # guard against 0/negative: never below serial
        dispatched: list[Assignment] = []
        full: dict[str, list] = {}       # agent id -> [SlotGate, tasks waiting on it]
        for t in runnable:
            agent = self._route_for(t, busy)
            remote = agent is not None and agent.is_remote
            key = self._checkout_key(t.payload)
            cg = self._checkout_gate(t, key, live, cap, remote=remote, record=True)
            if cg.wait == WAIT_CHECKOUT_BUSY:
                print(f"[orchestrator] {t.slug}: deferred — checkout "
                      f"{key} is busy (serial per repo; {cg.reason})")
                try:
                    self._note_checkout_hold(t, key, cg.holder, cg.reason)
                except OSError:
                    pass      # a cosmetic note must never break the dispatch loop
                continue
            if cg.wait is not None:
                print(f"[orchestrator] {t.slug}: deferred — {self._build_hold_log(cg)}")
                continue
            # Only a row dispatch() would send needs a slot; anything else (in
            # flight, cooling down, poison to quarantine) is dispatch()'s to refuse.
            if (agent is not None and not agent.is_human
                    and self._ledger_gate(self.ledger.load(t.slug)).kind == "go"):
                sg = self._slot_gate(agent, t.payload, busy,
                                     job_state=self._job_state(t.slug, t.payload))
                if sg.free <= 0:
                    full.setdefault(agent.id, [sg, 0])[1] += 1
                    continue          # stays in the queue, for any later tick
            a = self.dispatch(t)
            if a is None:
                continue          # dedup/cooldown/unroutable: claims nothing
            if self.host_guard is not None:
                self.host_guard.started(t.slug)
            dispatched.append(a)
            busy[a.agent_id] += 1
            live.setdefault(key, []).append(a)
        for agent_id, (sg, n) in full.items():      # one line per full worker
            print(f"[orchestrator] {n} task(s) wait in the queue — "
                  f"{self._slot_text(agent_id, sg)}")
        return dispatched

    @staticmethod
    def _slot_text(agent_id: str, sg: SlotGate) -> str:
        """One line in the UI language (i18n `wait.*`): why `agent_id` has no free slot."""
        if sg.silent_s is not None:
            return i18n.t("wait.slot_silent", agent=agent_id,
                          minutes=int(sg.silent_s // 60))
        return i18n.t("wait.no_slot", agent=agent_id, used=sg.used, cap=sg.cap)

    # -- Queue view (read-only) -------------------------------------------
    @_reads_routing_files_once
    def queue_snapshot(self, tasks: list[Task], *, now: float | None = None,
                       paused: bool = False, usage_hold: str | None = None,
                       budget_exceeded: bool = False) -> list[dict]:
        """Why each dispatchable task is not out yet, in tick() order.

        Read-only: no ledger/mailbox write, no print, no usage refresh — the hold
        inputs are passed in. It runs the SAME gates tick() runs (hold_wait →
        _slot_gate → _checkout_gate → _ledger_gate) and simulates this tick's
        claims the way _dispatch_serial_per_checkout does, so a later task reads
        `no_slot` or `checkout_busy` behind an earlier `next_tick` one. Rows
        that tick() can never dispatch — DONE, in-flight, AWAITING_HUMAN,
        unroutable — are left out rather than shown as `next_tick`. When several
        gates apply the outermost (WAIT_RANK) is reported.
        """
        now = now if now is not None else dt.datetime.now().timestamp()
        live = self._checkout_inflight()
        busy = self._busy_by_agent()
        cap = max(1, int(self.max_parallel_per_repo))
        out: list[dict] = []
        for t in tasks:
            existing = self.ledger.load(t.slug)
            lg = self._ledger_gate(existing, now)
            if lg.kind in ("done", "busy") or self.route(t.slug) is None:
                continue
            key = self._checkout_key(t.payload)
            job_state = self._job_state(t.slug, t.payload)
            h = hold_wait(t.payload, paused=paused, usage_hold=usage_hold,
                          budget_exceeded=budget_exceeded, job_state=job_state)
            agent = self._route_for(t, busy) if h is None else None
            remote = agent is not None and agent.is_remote
            cg = (self._checkout_gate(t, key, live, cap, remote=remote) if h is None
                  else CheckoutGate(None))
            sg = (self._slot_gate(agent, t.payload, busy, now, job_state=job_state)
                  if agent is not None and not agent.is_human and cg.wait is None
                  else None)
            slot = (agent.id, sg) if sg is not None and sg.free <= 0 else None
            lw = {"poll": WAIT_COOLDOWN, "cooldown": WAIT_COOLDOWN,
                  "poison": WAIT_COOLDOWN, "capacity": WAIT_CAPACITY}.get(lg.kind)
            waits = [w for w in (h, lw, cg.wait, WAIT_NO_SLOT if slot else None) if w]
            wait = min(waits, key=WAIT_RANK.__getitem__) if waits else WAIT_NEXT_TICK
            if h is None and cg.wait is None and slot is None and lg.kind == "go":
                # what dispatch() would return this tick — claims a slot and the
                # checkout key for the rest of the pass; never saved
                if sg is not None:
                    busy[agent.id] += 1
                live.setdefault(key, []).append(Assignment(
                    task_id=t.slug, agent_id=agent.id if agent is not None else "",
                    corr_id="", payload=t.payload))
            holder = cg.holder if wait == WAIT_CHECKOUT_BUSY else ""
            out.append({
                "slug": t.slug,
                "wait": wait,
                "wait_text": (self._slot_text(*slot) if wait == WAIT_NO_SLOT else
                              # heavy or overflow: say which remote takes it
                              i18n.t("wait.next_tick_remote", agent=agent.id)
                              if wait == WAIT_NEXT_TICK and remote else
                              self._wait_text(wait, lg, existing, cg, key, usage_hold, now)),
                "holder": holder,
                "checkout": self._checkout_label(key),
                "since": _local_iso(existing.updated_ts) if existing else "",
                "payload": t.payload or {},
            })
        return out

    def _wait_text(self, wait: str, lg: LedgerGate, existing: Assignment | None,
                   cg: CheckoutGate, key: str, usage_hold: str | None,
                   now: float) -> str:
        """One line in the UI language (i18n `wait.*`) explaining `wait` (queue
        view only). Display text: nothing parses it back — the `wait` code is
        the machine-readable field."""
        if wait == WAIT_PAUSED:
            return i18n.t("wait.paused")
        if wait == WAIT_USAGE_HOLD:
            return i18n.t("wait.usage_hold", hold=usage_hold)
        if wait == WAIT_BUDGET:
            return i18n.t("wait.budget", runs=self._runs_today(),
                          budget=self.daily_run_budget)
        if wait == WAIT_COOLDOWN:
            if lg.kind == "poison":
                return i18n.t("wait.poison")
            if lg.kind == "poll":
                return i18n.t("wait.poll", clock=_clock(lg.until, now))
            n = existing.refail_count if existing else 0
            return i18n.t("wait.cooldown", clock=_clock(lg.until, now), n=n)
        if wait == WAIT_CAPACITY:
            return i18n.t("wait.capacity", clock=_clock(lg.until, now))
        if wait == WAIT_CHECKOUT_BUSY:
            return i18n.t("wait.checkout_busy", label=self._checkout_label(key),
                          holder=cg.holder, reason=cg.reason)
        if wait == WAIT_GRADLE_CAP:
            return i18n.t("wait.gradle_cap_sweep" if cg.sweep else "wait.gradle_cap",
                          cap=self.max_parallel_gradle_builds, n=cg.gradle_runs)
        if wait == WAIT_LOW_MEMORY:
            return i18n.t("wait.low_memory", free=cg.hold.free_mb, floor=cg.hold.min_mb)
        if wait == WAIT_HOST_IN_USE:
            return i18n.t("wait.host_in_use", minutes=cg.hold.idle_min,
                          clock=_clock(cg.hold.until, now))
        return i18n.t("wait.next_tick")

    # -- Tracker ----------------------------------------------------------
    def collect(self) -> list[Assignment]:
        """Consume agent replies from the orchestrator inbox, advance state."""
        updated: list[Assignment] = []
        msgs = self.mb.receive(m.ORCHESTRATOR)
        # Slots first, whatever the arrival order: a FAIL's in-place retry below
        # needs the slot its own run just gave back, which the runner announces
        # right after that FAIL.
        for msg in msgs:
            if msg.type == m.HEARTBEAT:
                self._record_slots(msg)
        for msg in msgs:
            self._record_seen(msg.frm)      # every message = a liveness signal
            if msg.type == m.HEARTBEAT:      # liveness + slots, no assignment
                self.mb.ack(m.ORCHESTRATOR, msg)
                continue
            a = self.ledger.load(msg.task_id)
            if a and (not a.corr_id or a.corr_id == msg.corr_id):
                parked = a.state == AWAITING_HUMAN
                if a.apply_reply(msg):
                    if parked and msg.type == m.REJECT:
                        # "Run it again" from a person. Told apart by the row's
                        # state, not the sender: the documented command answers as
                        # `--agent worker-default`. The envelope's own time, so a
                        # PR merged between the answer and this tick still counts.
                        a.history[-1][_ANSWERED_TS] = msg.ts
                    self._adopt_renamed_branch(a, msg)
                    older = (msg.payload or {}).get("older_pr_merged_at")
                    if older:       # a runner older than this key sends none
                        a.history.append({"ts": m.now_iso(), "type": _OLDER_PR,
                                          "from": msg.frm, "merged_at": str(older)})
                    # Before the outcome is routed: a FAIL that carries a pick
                    # retries below and a RESULT closes, and both need the line
                    # already in the md (the retry reads it; a close samples the
                    # md's fingerprint first).
                    self._record_worker_decision(a, msg)
                    orphaned = (msg.payload or {}).get("orphaned_commits")
                    orphaned = orphaned if isinstance(orphaned, dict) else None
                    if msg.type == m.FAIL and orphaned:
                        # Before the outcome is routed, so no park/retry branch
                        # below can swallow it: branch prep rewound a prior
                        # attempt's unpushed commits and THIS attempt did not
                        # finish the task either, so that work may be all there is.
                        self._notify_orphaned_commits(a, msg)
                    elif msg.type == m.RESULT and orphaned:
                        # Not a loss. The run that did the rewind went on to finish
                        # the SAME task through its own verify, so the dead
                        # attempt's commits are superseded. Paging for them asks a
                        # human to judge work already redone and merged, and
                        # cherry-picking them would stack a duplicate on main
                        # (mulkko-39, 2026-09-17: 5 "rewound" commits, same 4 files
                        # rewritten and merged as PR #77). Ancestry cannot see this
                        # — the redo has different shas and different bytes — so it
                        # is decided by outcome here. The shas stay in the run's
                        # stages.json; this leaves a trace in history too.
                        a.history.append({"ts": m.now_iso(), "type": "orphans-superseded",
                                          "from": "orchestrator",
                                          "tip": str(orphaned.get("tip", ""))[:12],
                                          "count": orphaned.get("count")})
                        print(f"[orchestrator] {a.task_id}: {orphaned.get('count')} "
                              "rewound commit(s) superseded by this successful run "
                              "— not alerting")
                    if msg.type == m.FAIL and (msg.payload or {}).get("capacity_limited") \
                            and (msg.payload or {}).get("account_switch"):
                        # Leaf 4: the runner rotated the Claude account (or ran
                        # out of them). Announce once; the park/retry branches
                        # below are untouched — the capacity deferral re-dispatches
                        # exactly as before. apply_reply does not keep
                        # `account_switch`, so it is read off the payload here.
                        self._notify_account_switch(a, msg)
                    # Timeout streak: a task that keeps hitting the stage cap must
                    # not re-dispatch into the same wall forever. Count CONSECUTIVE
                    # runner-reported timeouts (checkpoint-pushed, work safe); any
                    # other terminal outcome resets it. Managed here (not in
                    # apply_reply) so an ACCEPT/PROGRESS on the retry cannot reset
                    # the count that the park branch below reads.
                    if msg.type == m.RESULT:
                        a.timeout_streak = 0
                    elif msg.type == m.FAIL:
                        a.timeout_streak = (a.timeout_streak + 1
                                            if (msg.payload or {}).get("timed_out") else 0)
                    sup = self._superseded_reason(a, msg)
                    if sup:
                        # The task is already over (its md was closed by a person,
                        # or the runner found the branch's work in the default
                        # branch): close the row quietly. No park, no alert, no
                        # retry. Every branch below is untouched for any other
                        # reply.
                        try:
                            self._close_superseded(a, sup)
                        except Exception as e:  # noqa: BLE001 - never break collect
                            print(f"[orchestrator] {a.task_id}: superseded close "
                                  f"failed ({type(e).__name__}: {e})")
                    elif msg.type == m.NEEDS_INPUT:
                        a.state = AWAITING_HUMAN  # AI asked for a human decision
                    elif msg.type == m.RESULT:
                        if (msg.payload or {}).get("review_required"):
                            a.state = AWAITING_HUMAN      # PR opened, not merged —
                            self._explain_remote_park(a, msg)
                            self._notify_review(a, msg)   # park for human approval
                        else:
                            # A proven no-op (runner tagged the payload `no_op`)
                            # closes with a Progress-Log evidence line and NO alert;
                            # every other success closes exactly as before
                            # (note=None). The user-facing string is owned here,
                            # like _notify_review's headlines.
                            note = ("no-op: 변경할 것 없음(점검으로 충족)"
                                    if (msg.payload or {}).get("no_op") else None)
                            self._close_with_evidence(a, note=note)  # done -> close the todo task
                    elif a.state == FAILED and getattr(a, "blocked_on", ""):
                        # Verify named an external blocker. Retrying cannot clear
                        # it — the precondition lives outside this task — so park
                        # it where a human sees the blocker instead of re-buying
                        # the pipeline every cooldown (bean-cards-2 paid for two
                        # full runs against an unmerged upstream, 2026-08-05).
                        a.state = AWAITING_HUMAN
                        a.last_note = f"blocked on {a.blocked_on} — not a defect"[:200]
                        # Record this run's dir so reconcile_rescope can find the
                        # machine-readable split plan the run may have left. Store the
                        # run-id basename only (host-independent — the git-tracked
                        # ledger must not carry an absolute per-host path).
                        run_dir = str((msg.payload or {}).get("run_dir") or "").strip()
                        if run_dir:
                            a.payload["last_run_dir"] = Path(run_dir).name
                        # A remote runner's park (macbook·desktop-wsl) carried its
                        # split plan INLINE because its run dir lives on another host
                        # — HQ has no rescope.json to read. Restore it to HQ's own run
                        # dir now, BEFORE _rescope_pending, so that gate and
                        # reconcile_rescope run the ordinary local path exactly as for
                        # an HQ run. No field (HQ run, or no viable plan) → no-op.
                        self._persist_remote_rescope(
                            run_dir, (msg.payload or {}).get("rescope"))
                        # Auto-rescope: if the park carries a viable plan, suppress the
                        # ⛔ (stamp ALERT_RESCOPE_PENDING instead) and let
                        # reconcile_rescope split the task; otherwise alert as before.
                        if self._rescope_pending(a, run_dir):
                            a.last_alert_kind = ALERT_RESCOPE_PENDING
                            a.history.append({"ts": m.now_iso(),
                                              "type": "rescope-pending", "from": "orchestrator"})
                            print(f"[orchestrator] {a.task_id}: park carries a viable "
                                  f"rescope plan — ⛔ suppressed, reconcile_rescope will split")
                        else:
                            self._notify_review(a, msg)
                    elif a.state == FAILED and a.timed_out and a.timeout_streak >= 2:
                        # Two consecutive stage timeouts. The work is safe on
                        # origin (checkpoint_push), so this is not a loss — but a
                        # third re-dispatch just re-buys a pipeline that gets cut at
                        # the same wall. Park for a human to split the task or move
                        # it to a long_job. The first timeout (streak==1) still
                        # falls through to _retry below and resumes on origin/<branch>.
                        a.state = AWAITING_HUMAN
                        a.last_alert_kind = ALERT_TIMEOUT_PARK
                        a.last_note = (f"{a.timeout_streak}회 연속 stage timeout — "
                                       "이어가기 불가")[:200]
                        self._notify_timeout_park(a)
                    elif a.state == FAILED and a.kind.startswith("ai") \
                            and a.attempts < self.max_attempts:
                        self._retry(a)             # bounded re-dispatch
                    self.ledger.save(a)
                    updated.append(a)
            else:
                # #3: this reply matches no active assignment (or carries a stale
                # corr_id) and is about to be ACKed and dropped. That is exactly
                # the reaper-then-late-runner-reply race — a completed task's
                # RESULT/FAIL vanished without a trace. HEARTBEATs already
                # `continue`d above, so this only fires on real drops (RESULT/FAIL
                # /etc.). Leave a log line so the loss is at least observable.
                if a is None:
                    print(f"[orchestrator] collect: dropping {msg.type} for "
                          f"{msg.task_id} from {msg.frm} — no assignment on record")
                elif self._is_late_rerouted(a, msg):
                    # The heavy remote this task was taken away from is still
                    # talking about its old run. One line, no state change.
                    rr = a.rerouted_from or {}
                    print(f"[orchestrator] collect: ignoring late {msg.type} for "
                          f"{msg.task_id} from {msg.frm} — rerouted to "
                          f"{a.agent_id} ({rr.get('reason', '')})")
                else:
                    print(f"[orchestrator] collect: dropping {msg.type} for "
                          f"{msg.task_id} from {msg.frm} — corr_id mismatch "
                          f"(expected {a.corr_id}, got {msg.corr_id})")
            self.mb.ack(m.ORCHESTRATOR, msg)
        return updated

    @staticmethod
    def _record_worker_decision(a: Assignment, msg: m.Envelope) -> None:
        """Write a reversible choice the run made into the task's Progress Log.

        Decision 2026-11-20: a choice that guards no irreversible step is the
        worker's to make, not a person's. The runner reads the stage's
        ```decision block (stages.decision_record) and sends the pick as
        `decided` — on a FAIL instead of a park (the retry then reads the line
        and carries on), or on a RESULT the run finished with. The line is the
        record a person reads later and may overturn; nobody is alerted.

        md only, never git: the todo-sync daemon commits Todo/items/ like every
        other orchestrator md write. The same line twice is written once. Never
        raises: a missing md or a write that keeps racing leaves a log line."""
        decided = (msg.payload or {}).get("decided")
        if msg.type not in (m.FAIL, m.RESULT) or not isinstance(decided, dict):
            return
        try:
            from . import tasks

            def line(key: str, limit: int = 200) -> str:
                return " ".join(str(decided.get(key) or "").split())[:limit]

            choice, question, reason = line("choice", 120), line("question"), line("reason")
            if not choice:
                return
            entry = i18n.t("triage.md.worker_decided", today=dt.date.today().isoformat(),
                           choice=choice, question=question or "-",
                           reason=i18n.t("triage.md.worker_decided_reason", reason=reason)
                           if reason else "")
            written = tasks.append_progress_entry(a.task_id, entry)
            a.history.append({"ts": m.now_iso(), "type": "worker-decided",
                              "from": "orchestrator", "written": bool(written)})
            print(f"[orchestrator] {a.task_id}: reversible choice recorded "
                  f"({'written' if written else 'NOT written'}) — not a park")
        except Exception as e:  # noqa: BLE001 - never break collect
            print(f"[orchestrator] {a.task_id}: worker decision not recorded "
                  f"({type(e).__name__}: {e})")

    @staticmethod
    def _adopt_renamed_branch(a: Assignment, msg: m.Envelope) -> None:
        """Follow the runner onto its `-rN` branch.

        A run whose origin/<branch> held an older, diverged lineage pushes under
        `<root>-rN` instead of force-pushing (stages.resolve_push_branch), and
        says so in its reply payload's `branch`. The ledger row must follow:
        reconcile_merged looks the PR up by `payload["branch"]`, and a retry
        re-dispatches that same payload — so a row left on the old name would
        never see its PR merge and would retry onto the stale lineage.

        Only a `-rN` sibling of the row's current branch is adopted; any other
        reply `branch` (the usual echo of the dispatch name) changes nothing.
        Never raises: a malformed payload leaves the row as it was."""
        try:
            from . import stages
            new = (msg.payload or {}).get("branch")
            cur = (a.payload or {}).get("branch") or f"worker/{a.task_id}"
            if not isinstance(new, str) or not stages.is_suffix_successor(new, cur):
                return
            if a.payload is None:
                a.payload = {}
            a.payload["branch"] = new
            a.history.append({"ts": m.now_iso(), "type": "branch-renamed",
                              "from": "orchestrator", "old": cur, "new": new})
            print(f"[orchestrator] {a.task_id}: branch {cur} -> {new} "
                  "(origin had a diverged older run; no force-push)")
        except Exception:  # noqa: BLE001 - never break collect
            return

    def _superseded_reason(self, a: Assignment, msg: m.Envelope) -> str:
        """Why this reply's outcome is dropped without a park, an alert or a
        retry (a superseded.REASON_*), else "".

        Two ways to a reason:

        * the runner said so. Its RESULT carries `superseded: <reason>`
          (StagedExecutor._superseded_exit): it stopped at a stage boundary
          because the task md was closed or the branch's work was already in
          the default branch.
        * this host's own md says the task is closed, and the reply is one of
          the three that page a person: a `review_required` RESULT, a FAIL that
          names a blocker ("선행 조건 미충족"), or a second consecutive stage
          timeout. On 2026-11-18 two tasks that had already been merged and
          closed by hand produced exactly the last two alerts.

        The md is read ONLY for those three shapes. ACCEPT / PROGRESS, an
        ordinary success and a plain FAIL never reach the read and take the
        branches below untouched; a plain FAIL on a closed task is already
        handled by `_retry`'s own guard (`retry-skipped-closed`). Git is never
        probed here: collect() is on the 5-minute tick, and a row a remote
        runner worked has no checkout on this host.

        Fail-open: anything unreadable answers "" and the reply is routed
        exactly as before. Human rows are never touched."""
        try:
            from . import superseded
            if a.kind.startswith("human"):
                return ""
            p = msg.payload or {}
            if msg.type == m.RESULT:
                reported = superseded.normalize_reason(p.get(superseded.RESULT_KEY))
                if reported:
                    return reported
                if not p.get("review_required"):
                    return ""       # an ordinary success closes exactly as before
            elif msg.type == m.FAIL:
                if not (getattr(a, "blocked_on", "")
                        or (a.timed_out and a.timeout_streak >= 2)):
                    return ""       # plain failure: _retry's own closed-task guard
            else:
                return ""
            # ledger.root is Worker/assignments -> the vault root is two up.
            status = superseded.md_closed_status(
                a.payload, Path(self.ledger.root).parent.parent)
            return superseded.judge(status, None).reason
        except Exception:  # noqa: BLE001 - fail-open: route the reply as before
            return ""

    def _close_superseded(self, a: Assignment, reason: str) -> None:
        """Close the row of a superseded task, quietly. collect() saves it.

        What happens to the task md depends on what THIS host reads in it:

        * closed here: the md is left byte-for-byte alone. A person closed it,
          so `cancelled` must not be rewritten to `done`, no box is ticked and
          nothing fans out downstream. Only the ledger row moves to DONE, with
          the closed bytes as close evidence (the `retry-skipped-closed` shape:
          no open md can match them, so a later reopen is respected).
        * not closed, reason `merged`: the runner measured the branch's work in
          the default branch, so the task is closed the way reconcile_merged
          closes a merged PR (`_close_with_evidence`), with a Progress-Log line
          saying why.
        * not closed, any other reason: the runner claims the md is closed and
          this host does not see it (its copy of the vault is behind, or the
          task was reopened in between). A task is never closed on hearsay:
          the row goes back to FAILED and the ordinary re-dispatch path picks
          it up, where dispatch() re-reads the md. Still no alert.

        The state change sits after the last call that can raise, so an
        exception here leaves the row in the state apply_reply gave it."""
        from . import superseded, tasks
        vault_root = Path(self.ledger.root).parent.parent
        closed = superseded.md_closed_status(a.payload, vault_root)
        if not closed and reason != superseded.REASON_MERGED:
            a.state = FAILED
            a.updated_ts = m.now_iso()
            a.last_note = ("superseded reported, but the task md is not closed "
                           "here — requeued")
            a.history.append({"ts": m.now_iso(), "type": superseded.HISTORY_UNCONFIRMED,
                              "from": "orchestrator", "reason": reason})
            print(f"[orchestrator] {a.task_id}: superseded ({reason}) reported, but "
                  "the task md is not closed here — requeued, no alert")
            return
        if closed:
            md = superseded.task_md_path(a.payload, vault_root)
            if md is not None and md.stem == a.task_id:
                fingerprint = tasks.md_fingerprint(a.task_id, items_dir=md.parent)
            else:
                fingerprint = tasks.md_fingerprint(a.task_id)
            note = (f"superseded: task md already {closed} — run outcome dropped, "
                    "no alert")
        else:
            fingerprint = None      # stamped by _close_with_evidence, before its write
            self._close_with_evidence(a, note=_SUPERSEDED_MD_NOTE)
            note = "superseded: branch work already merged — task closed"
        if fingerprint is not None:
            a.close_fingerprint = fingerprint
        a.state = DONE
        a.updated_ts = m.now_iso()
        a.last_note = note[:200]
        # Clear the deferral flags with the state, as reconcile_merged does: a
        # row closed here gets no further runner reply that would reset them.
        a.job_running = False
        a.checkout_busy = False
        a.history.append({"ts": m.now_iso(), "type": superseded.HISTORY_TYPE,
                          "from": "orchestrator", "reason": reason})
        print(f"[orchestrator] {a.task_id}: superseded ({reason}) — closed, no alert")

    def _no_pr_artifact_hint(self, a: Assignment, p: dict) -> str:
        """Point at the artifact this run actually produced. The payload's
        `stages` list names what ran (delegate/quick pipelines never write
        report.md); without it, name only what is known — a run dir, or failing
        that the task id — rather than guess a filename."""
        completed = p.get("stages") or []
        art = stages.STAGE_ARTIFACT.get(str(completed[-1])) if completed else None
        run_dir = p.get("run_dir") or ""
        if run_dir:
            base = f"Worker/runs/{Path(run_dir).name}"
            return f"{base}/{art}" if art else base
        if art:
            return i18n.t("alert.no_pr_hint_art", task=a.task_id, art=art)
        return i18n.t("alert.no_pr_hint", task=a.task_id)

    def _task_title(self, slug: str) -> str:
        """Best-effort human title for line 2 of an alert — the task md's first
        `# ` heading, else the slug. Never raises: an alert must not depend on a
        readable file (a slug like `play-store-9-ifthen-targetsdk-36` is still a
        valid fallback identity)."""
        try:
            # Resolved per call (not a module const): the daemon is long-lived and
            # tests redirect MACP_VAULT_ROOT, so freezing this at import would pin
            # the wrong Todo/items. Follows the env; engine-root when unset in a
            # checkout (vault_search_start()), cwd-upward search in a wheel.
            path = (paths.vault_root(start=paths.vault_search_start())
                    / "Todo" / "items" / f"{slug}.md")
            for line in path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s.startswith("# "):
                    return s[2:].strip() or slug
        except Exception:
            pass
        return slug

    def _notify_routed(self, text: str, link: str | None = None, *,
                       level: str | None = None, event_key: str | None = None,
                       cooldown_s: float = 0.0) -> None:
        """The ONE gate every orchestrator alert passes on its way to `notify`.

        Applies the noise tier (digest/silent never reach the notifier) and the
        event-key merge window for immediate alerts. Any routing failure falls
        open to a plain send — losing an alert costs more than a duplicate —
        and a notify failure stays swallowed exactly as it was at every call
        site before (an alert must never break collect/dispatch)."""
        try:
            verdict, final = self.alert_route(text, level=level, event_key=event_key,
                                              cooldown_s=cooldown_s)
        except Exception:
            verdict, final = "send", text
        if verdict != "send":
            return
        try:
            self.notify(final if final is not None else text, link)
        except Exception:
            pass

    def _notify_account_switch(self, a: Assignment, msg: m.Envelope) -> None:
        """Leaf 4 of macp-multi-claude-account: a capacity FAIL whose payload
        carries `account_switch` (the runner rotated the Claude account) is
        announced ONCE — one alert per switch, one per pause:

        * switch (`to` set): event key `account-switch:<from>:<to>` inside the
          router's cooldown window; the runner's `rotate_active` is idempotent
          (an already-marked account yields no second switch), so one wall
          produces one key.
        * paused (`to` None — no account left): `macp.accounts.claim_paused_alert`
          claims the runtime state's current `paused_since`, so the alert goes
          out once per pause and again only after the pause lifted and a new one
          began; the event key `account-paused` is a second belt.

        Re-dispatch is NOT touched: the capacity deferral path (cooldown, no
        refail) re-dispatches as before, on the new active account."""
        sw = (msg.payload or {}).get("account_switch")
        if not isinstance(sw, dict):
            return
        frm = str(sw.get("from") or "?")
        to = sw.get("to")
        reason = str(sw.get("reason") or "capacity")
        lines = [f"📋 {self._task_title(a.task_id)}"]
        if to:
            headline = i18n.t("alert.account_switch", frm=frm, to=to, reason=reason)
            self._notify_routed(human.compose_alert(headline, lines), None,
                                event_key=f"account-switch:{frm}:{to}",
                                cooldown_s=REVIEW_RENOTIFY_COOLDOWN_S)
            return
        try:
            from todo_system.macp import accounts as ACC
            first = ACC.claim_paused_alert()
        except Exception:
            first = True                 # a broken guard must not lose the alert
        if not first:
            return
        headline = i18n.t("alert.account_paused", frm=frm, reason=reason)
        self._notify_routed(human.compose_alert(headline, lines), None,
                            event_key="account-paused", cooldown_s=REVIEW_RENOTIFY_COOLDOWN_S)

    def _notify_review(self, a: Assignment, msg: m.Envelope) -> None:
        """Ping the human about a run that stopped short of merging.

        The message used to assert "pipeline complete · PR open (unmerged)" unconditionally.
        That is only sometimes true: gutenberg-reader-3 was reported that way on
        2026-08-07 while its report said `overall_status: fail` and `pr_url: null`
        — the human was asked to review and merge something that did not exist.
        An alert that describes an outcome it never checked is worse than none,
        because it spends attention on a fiction. Say what actually happened.
        The no-PR branch violated the same rule in the other direction until
        2026-09-04: dripcoffee-integcheck-advote finished a delegate run clean
        (0 commits, nothing to merge) and was announced as a failure pointing at
        a report.md that delegate mode never writes. Read msg.type instead.
        """
        p = msg.payload or {}
        pr = p.get("pr_url") or ""
        # Each branch stamps its framing on the assignment (outside the notify
        # try below, so a Slack failure never loses the record; persisted by the
        # caller's ledger.save). reconcile_merged reads it to self-detect false
        # alarms.
        blocker = getattr(a, "blocked_on", "")
        # The PR URL rides in the "Open" button (link arg), never in the text body,
        # so it can never be bisected. repo/branch/run path are NOT carried — they
        # are in the run record and the PR already; the phone alert only needs
        # WHAT happened + the ONE thing to do (in the headline) + which task.
        link: str | None = None
        lines = [f"📋 {self._task_title(a.task_id)}"]
        tail = ""
        if blocker:
            a.last_alert_kind = ALERT_BLOCKED
            headline = i18n.t("alert.review_blocked")
            # The park's plain-language question when it asked one (a ```decision
            # block, stages.normalize_decision); else the English blocker as a
            # word-clipped tail — the run/PR has the full text either way.
            decision = getattr(a, "decision", None)
            question = str(decision.get("question") or "") if isinstance(decision, dict) else ""
            tail = i18n.t("alert.reason", reason=question or blocker)
        elif pr and self._vault_conflict_retryable(a):
            # The conflict is the vault sync's (engine state / other tasks' md), not
            # a choice for a person: no alert, reconcile_vault_conflicts retries it
            # and tells a person only if that does not clear it.
            a.last_alert_kind = ALERT_VAULT_CONFLICT_RETRY
            print(f"[orchestrator] {a.task_id}: vault PR conflict on engine/other-task "
                  "files only — alert suppressed, the engine retries the rebuild")
            return
        elif pr:
            a.last_alert_kind = ALERT_REVIEW_PR
            headline = i18n.t("alert.review_pr")
            link = pr
        elif msg.type == m.RESULT:
            a.last_alert_kind = ALERT_RESULT_NO_PR
            headline = i18n.t("alert.review_result_no_pr")
            lines.append(i18n.t("alert.result", hint=self._no_pr_artifact_hint(a, p)))
        else:
            a.last_alert_kind = ALERT_FAILURE_SUSPECTED
            headline = i18n.t("alert.review_failure")
            lines.append(f"run: {self._no_pr_artifact_hint(a, p)}")
        text = human.compose_alert(headline, lines, tail=tail)
        # Immediate — a human judgement is the whole point. The event key pins
        # (framing, task): the same task re-hitting the same gate within the
        # cooldown merges into one delivery, a framing CHANGE alerts at once.
        self._notify_routed(text, link,
                            event_key=f"review:{a.last_alert_kind}:{a.task_id}",
                            cooldown_s=REVIEW_RENOTIFY_COOLDOWN_S)

    def _explain_remote_park(self, a: Assignment, msg: m.Envelope) -> None:
        """Put the cause a remote runner's park note cannot see in front of it.

        Three desktop-wsl parks (2026-12-12~13) all read "auto_merge did NOT land
        (conflict/red check/perm)": one branch had never reached origin, one run
        failed tests for want of zsh on that host. HQ can tell both apart: it
        asks origin for the RESULT's branch (stages.branch_missing_on_origin —
        definitely absent AND its PR not MERGED; any unknown adds nothing), and
        it has the runner's last tool report (agent_missing_tools). Remote
        agents only — an HQ run's own note already says what it saw. Edits
        `last_note` (and leaves a history line) before the alert reads it;
        never raises into collect."""
        try:
            agent = self.reg.get(msg.frm)
            if not agent.is_remote:
                return
        except Exception:  # noqa: BLE001 - unregistered sender: nothing to add
            return
        try:
            p = msg.payload or {}
            causes: list[str] = []
            repo, branch = str(p.get("repo") or ""), str(p.get("branch") or "")
            note = a.last_note or ""
            # Either language counts as "already named": the runner wrote its
            # note in its own host's UI language.
            if repo and branch and not stages.names_branch_not_on_origin(note) \
                    and stages.branch_missing_on_origin(branch, url=repo):
                causes.append(f"{stages.branch_not_on_origin_note()}({msg.frm})")
            missing = self.agent_missing_tools(msg.frm)
            if missing:
                causes.append(i18n.t("runner.env_missing_tools", agent=msg.frm,
                                     tools=", ".join(missing)))
            if not causes:
                return
            a.last_note = (" · ".join(causes) + (f" · {note}" if note else ""))[:200]
            a.history.append({"ts": m.now_iso(), "type": "remote-park-diagnosis",
                              "from": "orchestrator", "causes": causes})
            print(f"[orchestrator] {a.task_id}: remote park from {msg.frm} — "
                  + "; ".join(causes))
        except Exception as e:  # noqa: BLE001 - a diagnosis must never break collect
            print(f"[orchestrator] {a.task_id}: remote park diagnosis skipped "
                  f"({type(e).__name__}: {e})")

    def _persist_remote_rescope(self, run_dir: str, plan) -> None:
        """A remote runner's plan-stage park carried its split plan inline (its run
        dir lives on another host, so HQ has no rescope.json). Write it to HQ's own
        `Worker/runs/<run-id>/rescope.json` using the SAME run-id basename collect()
        stored as `last_run_dir`, so `_rescope_pending` and `reconcile_rescope` find
        it on the ordinary local path. Best-effort: never raises into collect, does
        nothing without a dict `plan`, and `save_remote_rescope` never overwrites an
        HQ run's own file — so the existing HQ path is untouched."""
        try:
            if not run_dir or not isinstance(plan, dict):
                return
            from . import rescope
            runs_dir = Path(self.ledger.root).parent / "runs"
            rescope.save_remote_rescope(runs_dir, Path(run_dir).name, plan)
        except Exception as e:  # noqa: BLE001 — never break collect
            print(f"[orchestrator] _persist_remote_rescope skipped "
                  f"({type(e).__name__}: {e})")

    def _rescope_pending(self, a: Assignment, run_dir: str) -> bool:
        """True if this blocked park carries a machine-readable split plan that is
        safe to auto-execute — so collect() suppresses the ⛔ and reconcile_rescope
        runs it. Fail-open False → keep the ⛔ (never a silent park)."""
        try:
            from . import rescope, repos
            from .. import cli
            vault_root = Path(self.ledger.root).parent.parent
            runs_dir = Path(self.ledger.root).parent / "runs"
            rd = runs_dir / Path(run_dir).name if run_dir else None
            if rd is None or rescope.load_rescope(rd) is None:
                found = rescope.find_latest_rescope(runs_dir, a.task_id)
                rd = found[0] if found else None
            if rd is None:
                return False
            parent_fm = repos._frontmatter(Path(cli.ITEMS_DIR) / f"{a.task_id}.md")
            state_path = rescope._rescoped_state_path(vault_root)
            return rescope.plan_is_auto_viable(
                rd, parent_fm, state_path=state_path, parent_slug=a.task_id)
        except Exception:
            return False

    def _notify_orphaned_commits(self, a: Assignment, msg: m.Envelope) -> None:
        """Tell the human that branch prep rewound a prior attempt's unpushed work.

        This was detected all along — prepare_external_branch names the commits it
        is about to drop — but said it only to `progress`, which lands in
        Worker/runs/<id>/run.log. Nobody opens run.log unless they already suspect
        something, so the losses were invisible by construction.

        Deliberately NOT a repair. The commits stay dangling until git gc, and
        whether they should be replayed is a judgement (a dead attempt's work may
        be wrong, superseded, or already redone) — so this hands over the shas and
        stops. One ping; a notify failure must never break collect."""
        info = (msg.payload or {}).get("orphaned_commits") or {}
        p = msg.payload or {}
        shas = [str(s)[:8] for s in (info.get("shas") or [])]   # 8-char short shas: a value format, not a message cut
        shown, more = shas[:3], max(0, len(shas) - 3)
        count = info.get("count", len(shas))
        tip = str(info.get("tip", ""))[:8]
        # Headline carries the two facts this alert exists for — how many, and that
        # a decision is needed — so it survives any length. The tip sha and the
        # cherry-pick command ride as WHOLE lines only (compose_alert drops a line
        # that would overflow, never bisects it), so a truncated sha can never
        # masquerade as a usable one, and the full set is always in stages.json.
        headline = i18n.t("alert.orphaned", count=count)
        lines = [
            f"📋 {self._task_title(a.task_id)}",
            f"tip {tip}" if tip else "",
            f"git cherry-pick {' '.join(shown)}" + (f" (+{more})" if more else ""),
            f"branch {info.get('branch') or p.get('branch') or ''}".rstrip(),
            f"run {p.get('run_dir', '')}/stages.json" if p.get("run_dir") else "",
        ]
        text = human.compose_alert(headline, lines)
        self._notify_routed(text, None, event_key=f"orphaned:{a.task_id}")

    def _notify_poison(self, a: Assignment) -> None:
        """A task quarantined after repeated failures — hand it to a human instead
        of retrying forever. One ping; never break dispatch on a notify failure."""
        headline = i18n.t("alert.poison", n=a.refail_count)
        tail = i18n.t("alert.recent_reason", note=a.last_note) if a.last_note else ""
        text = human.compose_alert(headline, [f"📋 {self._task_title(a.task_id)}"], tail=tail)
        self._notify_routed(text, None, event_key=f"poison:{a.task_id}")

    def _notify_timeout_park(self, a: Assignment) -> None:
        """Two consecutive stage timeouts — re-dispatching just re-buys a pipeline
        that keeps getting cut at the same stage. Hand it to a human. The commits
        are safe on origin (checkpoint_push), so this is a 'too big for one stage'
        alert, not a loss alert. One ping; never break collect on a notify failure."""
        headline = i18n.t("alert.timeout_park", n=a.timeout_streak)
        lines = [f"📋 {self._task_title(a.task_id)}",
                 i18n.t("alert.timeout_checkpointed")]
        text = human.compose_alert(headline, lines)
        self._notify_routed(text, None, event_key=f"timeout-park:{a.task_id}")

    def _notify_close_failed(self, slug: str, note: str | None = None) -> None:
        """mark_done returned False (md missing, or CAS gave up after retries) — the
        close did NOT land, so the ledger and md may disagree. One ping; never break
        collect on a notify failure (reconcile_closed still retries next tick)."""
        headline = i18n.t("alert.close_failed", slug=slug)
        lines = [f"📋 {self._task_title(slug)}"]
        tail = i18n.t("alert.recent_reason", note=note) if note else ""
        text = human.compose_alert(headline, lines, tail=tail)
        self._notify_routed(text, None, event_key=f"close-failed:{slug}")

    def _close_task(self, slug: str, note: str | None = None) -> None:
        """Close the todo task on success so it is not re-dispatched. A close
        failure must never break collect. An optional `note` (the no-op close's
        reason) rides mark_done's single write as a Progress-Log evidence suffix;
        None = the byte-identical close every other caller does."""
        try:
            from . import tasks
            # Forward `note` ONLY when set: the common close stays the byte-identical
            # mark_done(slug) call every existing caller (and the tests/lambdas that
            # pin it) expects; the no-op close is the one path that threads a note.
            if note is None:
                result = tasks.mark_done(slug)
            else:
                result = tasks.mark_done(slug, note=note)
        except Exception as e:  # noqa: BLE001 - a close failure must not break collect
            # …but it must not be silent either. play-store-3 (2026-09-10) went
            # ledger=done with its markdown still `open` and nothing said why;
            # the three leaves depending on it stayed blocked for 15 hours.
            # reconcile_closed() below re-tries; this line is what tells a
            # human which of the two is lying.
            print(f"[orchestrator] _close_task: mark_done({slug}) failed — "
                  f"{type(e).__name__}: {e}")
        else:
            # mark_done returns bool; a `False` means the close did not land (md
            # missing, or CAS gave up). Until now that slid silently into
            # _propagate_downstream — the same play-store-3 shape the exception
            # branch guards, just reached by a return instead of a raise. Surface
            # it. Gate strictly on `is False`, NOT `not result`: many close callers
            # (and tests) mock mark_done to return None, which must stay a no-op.
            if result is False:
                print(f"[orchestrator] _close_task: mark_done({slug}) returned False — "
                      f"close did not land; see reconcile_closed next tick")
                self._notify_close_failed(slug, note)
        self._propagate_downstream(slug)

    def _close_with_evidence(self, a: Assignment, note: str | None = None) -> None:
        """`_close_task`, after stamping the evidence reconcile_closed reads: the
        md's fingerprint as it was just BEFORE this close. If the close write is
        lost or rewound, the md still matches it; once a human reopens the task
        it never will. Persisting `a` is the caller's job — both callers save it
        right after.

        The fingerprint is sampled BEFORE the close write, so an optional `note`
        (the no-op close's reason, written AS PART OF that close) never changes the
        bytes reconcile_closed compares against — a lost close still leaves the
        pre-close bytes behind exactly. Callers that pass no note are unchanged.

        Known interaction with a vault merge, left as it is on purpose: if a merge
        rewrites the md between this sampling and the close, the fingerprint is the
        PRE-merge bytes while the md on disk is the merged ones, so a close lost
        after that point does not match and reconcile_closed reads it as a human
        reopen — it logs `reopen-respected` and leaves the task open rather than
        re-closing it. That is why the 2026-11-09 revert stayed visibly open
        instead of being healed silently. Keep it that way: respecting an apparent
        human reopen is the conservative side of this trade, and the fix for the
        revert itself belongs in the writer (tasks.mark_done's compare-and-swap),
        not in loosening this evidence."""
        try:
            from . import tasks
            a.close_fingerprint = tasks.md_fingerprint(a.task_id)
        except Exception:  # noqa: BLE001 - missing evidence only means the old re-close
            a.close_fingerprint = ""
        # Same reason as _close_task: keep the note=None close byte-identical to the
        # call every other caller makes; only the no-op close passes a note.
        if note is None:
            self._close_task(a.task_id)
        else:
            self._close_task(a.task_id, note=note)

    # A DONE row older than this is history, not a close in progress: its task
    # may legitimately have been reopened by a human since. Bounding the sweep
    # keeps a deliberate `cli reopen` from being undone weeks later. Inside the
    # window the close evidence (Assignment.close_fingerprint) is what protects a
    # reopen — the bound alone let the 2026-09-17 one be undone two minutes in.
    CLOSE_BACKSTOP_S = 24 * 3600

    def reconcile_closed(self, now: float | None = None) -> list[str]:
        """Re-close a task whose ledger row is DONE but whose todo status is still
        open — the two must agree, and `_close_task` is best-effort, so a lost
        write here (an exception it swallowed, a file the vault sync rewound)
        would otherwise leave the task un-dispatchable AND un-finished forever:
        dispatch() skips DONE rows, task_deps never sees `done`, and every
        dependant stays `blocked`. Returns the slugs it closed.

        "ledger DONE + md open" is also exactly what a human reopen looks like —
        a hand edit or `cli reopen`, neither of which touches the ledger. On
        2026-09-17 macp-dashboard-public-access was reopened at 06:49, two minutes
        after reconcile_merged closed it, and this sweep closed it again as a
        "lost" close. So a row that carries close evidence (close_fingerprint:
        the md's bytes just before the orchestrator closed it) is re-closed only
        while the md still matches it — a lost or rewound close leaves those
        bytes behind exactly. An md that changed since is someone's reopen: it
        stays open and the skip is logged once (history `reopen-respected`),
        not on every tick of the 24h window. A row with no evidence (older
        build) keeps the old unconditional re-close, without reading the md."""
        out: list[str] = []
        try:
            from . import tasks
            now = now if now is not None else dt.datetime.now().timestamp()
            for a in self.ledger.all():
                try:
                    if a.state != DONE:
                        continue
                    # A rescoped parent's ledger row is DONE but its todo is left OPEN
                    # on purpose — it is now a bundle, closed only once its children
                    # finish (AC5's reconcile_parents). Skip it so this sweep does not
                    # re-close the open bundle early.
                    if any(isinstance(h, dict) and h.get("type") == "rescoped"
                           for h in (a.history or [])):
                        continue
                    if now - _parse_ts(a.updated_ts) > self.CLOSE_BACKSTOP_S:
                        continue
                    status = tasks.task_status(a.task_id)
                    if status != "open":
                        continue          # done/cancelled/missing: nothing to heal
                    evidence = getattr(a, "close_fingerprint", "")
                    if evidence:
                        current = tasks.md_fingerprint(a.task_id)
                        if not current:
                            continue      # unreadable right now: no verdict either way
                        if current != evidence:
                            if not any(h.get("type") == "reopen-respected"
                                       for h in a.history):
                                print(f"[orchestrator] reconcile_closed: {a.task_id} is "
                                      f"ledger=done but todo=open and its markdown changed "
                                      f"after the orchestrator closed it — respecting a "
                                      f"human reopen, left open")
                                a.history.append({"ts": m.now_iso(),
                                                  "type": "reopen-respected",
                                                  "from": "orchestrator"})
                                # updated_ts deliberately untouched: it anchors the
                                # 24h window, and a note is not a new close.
                                self.ledger.save(a)
                            continue
                    if not tasks.mark_done(a.task_id):
                        continue
                    print(f"[orchestrator] reconcile_closed: {a.task_id} was ledger=done "
                          f"but todo=open — closed (the RESULT-time close did not land)")
                    out.append(a.task_id)
                except Exception as e:  # noqa: BLE001 - one row's defect
                    print(f"[orchestrator] reconcile_closed: {getattr(a, 'task_id', '?')}: "
                          f"{type(e).__name__}: {e}")
        except Exception as e:  # noqa: BLE001 - never raise into tick()
            print(f"[orchestrator] reconcile_closed: sweep aborted: {e}")
        return out

    def _compose_propagate_alert(self, proj: str, created: list[str]) -> str:
        """Self-limiting alert for downstream integration-checks just created. The
        count + the ask are in the headline; the slug list rides as a word-clipped
        tail (each slug is one whitespace-free token, so it is never bisected)."""
        headline = i18n.t("alert.propagate", proj=proj, n=len(created))
        return human.compose_alert(headline, tail=", ".join(created))

    def _propagate_downstream(self, slug: str) -> None:
        """If the just-landed task belongs to a PLATFORM project (its .macp declares
        `provides`) that other projects depend on, create one integration-check task
        per direct consumer so an upstream change doesn't silently break them.
        Best-effort + no-op unless deps are declared; dedups by existing file."""
        try:
            from ..macp import config as MC, deps as MD
            a = self.ledger.load(slug)
            wd = (a.payload or {}).get("working_dir") if a else None
            if not wd:
                return
            root = MC.find_project_root(wd)
            cfg = MC.load_project(root) if root else None
            if not cfg or not cfg.provides:          # only platform projects fan out
                return
            proj = MD.project_name(root, cfg)
            nodes = MD.scan()
            created = []
            for spec in MD.integration_task_specs(proj, nodes,
                                                  reason=f"'{proj}' 변경 머지 ({slug})"):
                path = MD.VAULT_ROOT / "Todo" / "items" / f"{spec['slug']}.md"
                if path.exists():
                    continue                          # dedup — don't recreate
                MD.write_integration_task(spec)
                created.append(spec["slug"])
            if created:
                # Digest tier: the checks were CREATED automatically and their
                # outcomes alert on their own — nothing to do right now.
                self._notify_routed(self._compose_propagate_alert(proj, created),
                                    None, level=notify_format.LEVEL_DIGEST,
                                    event_key=f"propagate:{proj}")
        except Exception:
            pass

    def _retry(self, a: Assignment) -> None:
        # #1: re-confirm the todo is still OPEN before re-dispatching. A task can
        # land + be closed between the FAIL reply and this retry — e.g. the reaper
        # failed it while a late-but-successful runner reply was in flight, or a
        # human merged + closed it. Re-sending then burns a whole pipeline run on
        # already-done work (observed 2026-07-30: ai-stock-trading-5h merged via
        # PR #19 and closed, yet re-ran the next morning and failed on a usage
        # limit). dispatch() has a DONE guard, but _retry is reached directly from
        # collect() and bypasses it — so the guard has to live here too.
        # Fail-open: only a definite done/cancelled stops the retry; open / None /
        # a missing file still retries, so a status-read glitch never strands a
        # genuinely-failed task.
        from . import tasks
        try:
            status = tasks.task_status(a.task_id)
        except Exception:
            status = None
        if tasks.is_closed(status):
            a.state = DONE
            a.updated_ts = m.now_iso()
            a.history.append({"ts": m.now_iso(), "type": "retry-skipped-closed",
                              "from": "orchestrator"})
            # Evidence for reconcile_closed: this path wrote nothing, so the md's
            # CLOSED bytes are the reference — no open md can match them, and a
            # later reopen is left alone rather than read as a lost close.
            a.close_fingerprint = tasks.md_fingerprint(a.task_id)
            return   # caller (collect) persists via ledger.save
        try:
            agent = self.reg.get(a.agent_id)
        except KeyError:
            agent = None
        if agent is not None and not self._assignable(agent, a.payload, skip=a.task_id):
            # A hold, or no free slot on its worker: no in-place retry. The row
            # stays FAILED and the ordinary re-dispatch path takes it (cooldown,
            # then a free slot) — it does not wait in a mailbox.
            a.history.append({"ts": m.now_iso(), "type": "retry-held",
                              "from": "orchestrator"})
            return
        a.attempts += 1
        a.state = DISPATCHED
        env = m.Envelope(to=a.agent_id, type=m.TASK_ASSIGN, task_id=a.task_id,
                         payload=a.payload)
        a.corr_id = env.corr_id
        # #2: re-dispatch over the agent's OWN transport (dispatch uses
        # _mailbox_for), not the default self.mb. A remote git:// agent whose
        # retry went to the local default mailbox never received it.
        try:
            mb = self._mailbox_for(self.reg.get(a.agent_id))
        except KeyError:
            mb = self.mb   # agent gone from the registry: fall back, never crash collect
        mb.send(env)

    # -- Human parking (never fail) ----------------------------------------
    def _nudge(self, agent: Agent, a: Assignment) -> None:
        env = m.Envelope(to=agent.id, type=m.TASK_ASSIGN, task_id=a.task_id,
                         payload=a.payload)
        # The first-dispatch alert to a human agent: immediate tier, once per
        # dispatch, no event key.
        self._notify_routed(human.compose_notice(env, agent), None)
        a.last_nudge_ts = m.now_iso()
        a.nudge_index += 1

    def _queued_task_ids(self) -> set[str]:
        """task_ids whose TASK_ASSIGN is still sitting UNACKED in an agent's inbox.

        Such a task has been dispatched but not yet picked up — it is waiting in
        line, not stalled, and must not be reaped. Runners execute serially and a
        staged pipeline routinely runs longer than stale_timeout_s, so anything
        dispatched behind one would otherwise be failed before it ever started.
        """
        return {tid for tid, _corr in self._queued_pairs()}

    def _queued_pairs(self) -> set[tuple[str, str]]:
        """(task_id, corr_id) of every TASK_ASSIGN still unacked in an agent's
        inbox. A rerouted task leaves its OLD envelope in the quiet remote's inbox;
        only the pair tells whether the row's CURRENT dispatch is the one waiting."""
        queued: set[tuple[str, str]] = set()
        for agent in self.reg.agents:
            try:
                for env in self._mailbox_for(agent).receive(agent.id):
                    if env.type == m.TASK_ASSIGN and env.task_id:
                        queued.add((env.task_id, env.corr_id))
            except _MAILBOX_READ_ERRORS as exc:
                # A write refused by the pytest tripwire (todo_system/conftest.py)
                # is a PermissionError, but not an unreachable mailbox.
                if getattr(exc, "never_swallow", False):
                    raise
                continue      # an unreachable mailbox must not block reaping others
        return queued

    def _stale_bound_for(self, a: Assignment) -> float:
        """The stale cutoff for one in-flight assignment, in seconds.

        A heavy task's stage legitimately runs up to stages.stage_timeout_for(its
        payload) with no PROGRESS touch (a stage emits none mid-run — only the
        runner does, between stages), so a flat stale_timeout_s reaps it the
        instant its own longer stage passes that flat bound. The run then dies as
        reaped-stale AND its unpushed commits are rewound by the next dispatch's
        branch prep (mulkko-32, 2026-09-13). Push the cutoff out to one full
        stage_timeout plus REAP_MARGIN of slack, but never below the configured
        stale_timeout_s (a caller wanting a longer floor keeps it). Defensive: a
        payload that cannot be sized falls back to stale_timeout_s rather than
        raising inside the reaper loop."""
        try:
            return max(self.stale_timeout_s,
                       stages.stage_timeout_for(a.payload) + stages.REAP_MARGIN)
        except Exception:
            return self.stale_timeout_s

    def reap_stale(self, now: float | None = None) -> list[Assignment]:
        """Mark tasks stuck in flight past their derived stale bound as failed — a
        runner that crashed mid-task would otherwise leave an assignment
        in_progress forever. Failed -> the cooldown/retry path handles it. Humans
        (parked, unbounded) are never reaped. The bound is per-row
        (_stale_bound_for), not a flat stale_timeout_s, so a heavy task's longer
        stage is not mistaken for a corpse.

        A task still queued in its agent's inbox is exempt: the timeout is meant to
        catch a runner that took the work and went silent, not one that has not
        reached the work yet. Without this, dispatching two tasks to a serial runner
        reliably failed the second — observed 2026-07-29 on
        macp-cleanup-supabase-and-links, reaped while still unacked in the inbox,
        behind a task that was executing normally.
        """
        now = now if now is not None else dt.datetime.now().timestamp()
        pairs = self._queued_pairs()
        queued = {tid for tid, _corr in pairs}
        reaped: list[Assignment] = []
        for a in self.ledger.all():
            if a.task_id in queued and not (
                    getattr(a, "rerouted_from", None)
                    and (a.task_id, a.corr_id) not in pairs):
                # dispatched but not yet picked up. A rerouted row is exempt only
                # while ITS OWN envelope waits — the quiet remote's stale copy of
                # the old dispatch must not shield the new one forever.
                continue
            if a.state in _IN_FLIGHT and not a.kind.startswith("human") \
                    and now - _parse_ts(a.updated_ts) >= self._stale_bound_for(a):
                a.state = FAILED
                a.updated_ts = m.now_iso()
                a.history.append({"ts": m.now_iso(), "type": "reaped-stale",
                                  "from": "orchestrator"})
                self.ledger.save(a)
                reaped.append(a)
        return reaped

    # -- Back to the queue ---------------------------------------------------
    def _cancel(self, agent_id: str, a: Assignment, sweep: str, reason: str,
                **extra) -> None:
        """Tell `agent_id` to drop `a`'s current dispatch (its corr_id): an
        unstarted envelope is skipped, a running one stops at its next stage
        boundary without pushing. A send failure is one log line."""
        cancel = m.Envelope(to=agent_id, type=m.CANCEL, task_id=a.task_id,
                            corr_id=a.corr_id, payload={"reason": reason, **extra})
        try:
            try:
                mb = self._mailbox_for(self.reg.get(agent_id))
            except KeyError:
                mb = self.mb
            mb.send(cancel)
        except Exception as e:  # noqa: BLE001 - the caller still proceeds
            print(f"[orchestrator] {sweep}: {a.task_id} — CANCEL to {agent_id} "
                  f"failed: {e}")

    @staticmethod
    def _requeue(a: Assignment, note: str) -> None:
        """Put a row back in the queue. Nothing ran, so nothing counts against
        the task: no refail, no cooldown, no alert — `_ledger_gate` reads the
        `requeued` history entry as "go" and every view shows the row as
        waiting. A fresh corr_id makes a late reply to the old dispatch a
        logged drop instead of a revival. The caller saves the row."""
        ts = m.now_iso()
        a.state = FAILED
        a.updated_ts = ts
        a.corr_id = m.new_id()
        a.last_note = note[:200]
        a.history.append({"ts": ts, "type": REQUEUED, "from": "orchestrator",
                          "note": note[:200]})

    def requeue_unstarted(self, now: float | None = None) -> list[Assignment]:
        """Take back assignments no worker started within `assign_timeout_s`.

        A task is assigned only to a worker with a free slot, so `dispatched`
        means "about to start". A row still DISPATCHED after 30 minutes was not
        started — its worker lost the slot, went down, or the row predates
        free-slot dispatch — and would otherwise sit in that one mailbox while
        other workers idle. CANCEL the envelope and requeue the row (`_requeue`:
        no refail, no poison, no alert); the next dispatch pass gives it to
        whichever worker has room. Runs after collect(), so a row whose ACCEPT
        arrived this tick is already ACCEPTED and is left alone. Humans are
        parked AWAITING_HUMAN, never DISPATCHED. Fail-open, per-row isolated."""
        out: list[Assignment] = []
        try:
            now = now if now is not None else dt.datetime.now().timestamp()
            tally = _SkipTally("requeue_unstarted")
            for a in self.ledger.all():
                try:
                    age = now - _parse_ts(a.updated_ts)
                    if a.state != DISPATCHED or age < self.assign_timeout_s:
                        continue
                    self._cancel(a.agent_id, a, "requeue",
                                 f"not started within {int(self.assign_timeout_s // 60)} min")
                    self._requeue(a, f"{a.agent_id}에서 {int(age // 60)}분 동안 시작되지 "
                                     "않음 — 큐로 되돌림")
                    self.ledger.save(a)
                    out.append(a)
                    print(f"[orchestrator] {a.task_id}: not started on {a.agent_id} "
                          f"for {int(age // 60)} min — back in the queue (no refail)")
                except Exception as e:  # noqa: BLE001 - one row never kills the sweep
                    tally.record(a.task_id, e)
            tally.flush()
        except Exception as e:  # noqa: BLE001 - fail-open
            print(f"[orchestrator] requeue_unstarted skipped (fail-open): {e}")
        return out

    # -- Heavy-remote reroute ----------------------------------------------
    @staticmethod
    def _is_late_rerouted(a: Assignment, msg: m.Envelope) -> bool:
        """Is `msg` a reply from the remote this task was rerouted away from,
        about the run it was taken off (its old corr_id)?"""
        rr = getattr(a, "rerouted_from", None) or {}
        return bool(rr) and rr.get("agent") == msg.frm \
            and rr.get("corr_id") == msg.corr_id

    def _reroute_reason(self, a: Assignment, liveness: dict, now: float,
                        accept_timeout: float, *,
                        modes: dict | None = None) -> str | None:
        if (a.state in (DISPATCHED, ACCEPTED, IN_PROGRESS)
                and agent_mode.is_game(modes, a.agent_id)):
            return REROUTE_PAUSED_GAME
        if a.state == DISPATCHED:
            if now - _parse_ts(a.updated_ts) >= accept_timeout:
                return REROUTE_ACCEPT_TIMEOUT
            return None
        if a.state in (ACCEPTED, IN_PROGRESS):
            if liveness.get(a.agent_id, {}).get("status") != "online":
                return REROUTE_AGENT_STALE
            return None
        if a.state == REJECTED and a.history:
            last = a.history[-1]
            if isinstance(last, dict) and last.get("type") == m.REJECT \
                    and last.get("from") == a.agent_id:
                return REROUTE_REJECTED
        return None

    def reroute_remote(self, now: float | None = None) -> list[Assignment]:
        """Bring heavy tasks back from a remote that went quiet.

        Only rows the heavy router sent away (`fallback_agent` set) are looked
        at — a project-owned remote task is never moved. Four triggers:
        the remote was switched to game mode while the row was in flight
        (`paused:game` — agent_mode.py), no ACCEPT within
        REMOTE_ACCEPT_TIMEOUT_S (`accept-timeout`; the
        unacked envelope that exempts the row from reap_stale is exactly the
        offline-remote case), the remote stopped being online after it took the
        task (`agent-stale`), or it REJECTED the task (`rejected`). The row is
        re-dispatched to its fallback agent with a NEW corr_id, the remote gets a
        CANCEL for the old one, and nothing counts against the task. Fail-open:
        never raises into the tick. Nothing moves while PAUSED.
        """
        moved: list[Assignment] = []
        try:
            if self.paused():
                return moved
            now = now if now is not None else dt.datetime.now().timestamp()
            rows = [a for a in self.ledger.all()
                    if getattr(a, "fallback_agent", "")
                    and a.agent_id != a.fallback_agent]
            if not rows:
                return moved
            liveness = self.agent_liveness(stale_after_s=REMOTE_ONLINE_S, now=now)
            timeout = REMOTE_ACCEPT_TIMEOUT_S
            modes = self.agent_modes()
            tally = _SkipTally("reroute_remote")
            for a in rows:
                try:
                    reason = self._reroute_reason(a, liveness, now, timeout,
                                                  modes=modes)
                    if reason and self._reroute(a, reason):
                        moved.append(a)
                except Exception as e:  # noqa: BLE001 - one row never kills the sweep
                    tally.record(a.task_id, e)
            tally.flush()
        except Exception as e:  # noqa: BLE001 - fail-open
            print(f"[orchestrator] reroute_remote skipped (fail-open): {e}")
        return moved

    def _reroute(self, a: Assignment, reason: str) -> bool:
        """Move one row from its heavy remote back to `fallback_agent`. True when
        the row changed."""
        old_agent, old_corr = a.agent_id, a.corr_id
        try:
            target = self.reg.get(a.fallback_agent)
        except KeyError:
            target = self.reg.for_project(a.task_id)
        if target is None or target.is_remote or target.is_human:
            print(f"[orchestrator] reroute: {a.task_id} — no usable fallback agent "
                  f"({a.fallback_agent or '?'}); left on {old_agent}")
            return False
        # Tell the remote to drop the old run (see _cancel).
        self._cancel(old_agent, a, "reroute", f"rerouted: {reason}",
                     rerouted_to=target.id)
        ts = m.now_iso()
        a.rerouted_from = {"agent": old_agent, "reason": reason, "ts": ts,
                           "corr_id": old_corr}
        a.history.append({"ts": ts, "type": "rerouted", "from": "orchestrator",
                          "agent": old_agent, "reason": reason})
        a.fallback_agent = ""
        a.updated_ts = ts
        if self._task_md_closed(Task(a.task_id, a.payload)):
            # Closed meanwhile: cancel only, never re-send closed work.
            a.state = REJECTED
            a.last_note = "rerouted: task md closed — not re-dispatched"
            self.ledger.save(a)
            print(f"[orchestrator] reroute: {a.task_id} from {old_agent} ({reason}) "
                  "— task closed, not re-dispatched")
            return True
        if not self._assignable(target, a.payload, skip=a.task_id):
            # A hold, or no free slot on the fallback: back to the queue rather
            # than into its mailbox. The dispatch pass re-sends it when it can.
            self._requeue(a, f"rerouted from {old_agent}: {reason} — "
                             f"{target.id}에 빈 슬롯이 날 때까지 큐에서 대기")
            self.ledger.save(a)
            print(f"[orchestrator] reroute: {a.task_id} from {old_agent} ({reason}) "
                  f"— {target.id} cannot take it now, back in the queue")
            return True
        # The ledger payload never carries `requires: [heavy]` (envelope-only), so
        # the default agent gets exactly the task's own payload.
        env = m.Envelope(to=target.id, type=m.TASK_ASSIGN, task_id=a.task_id,
                         payload=a.payload)
        self._mailbox_for(target).send(env)
        a.agent_id = target.id
        a.kind = target.kind
        a.corr_id = env.corr_id
        a.state = DISPATCHED
        a.last_note = f"rerouted from {old_agent}: {reason}"[:200]
        self.ledger.save(a)
        print(f"[orchestrator] reroute: {a.task_id} {old_agent} → {target.id} "
              f"({reason}); refail unchanged")
        return True

    @staticmethod
    def _vault_conflict_retryable(a: Assignment) -> bool:
        """vault_pr_rebuild.retry_eligible on this row's park note and repo, with
        retries left. Never raises."""
        try:
            from . import vault_pr_rebuild as vpr
            tries = sum(1 for h in a.history if h.get("type") == vpr.RETRY_HISTORY_TYPE)
            return (tries < vpr.RETRY_MAX
                    and vpr.retry_eligible(a.last_note, a.task_id, (a.payload or {}).get("repo")))
        except Exception:       # noqa: BLE001
            return False

    @staticmethod
    def _gh_repo_arg(checkout: Path) -> str | None:
        """`origin`'s URL for `gh --repo` (runner.StagedExecutor._origin_repo_arg's
        rule), so `gh pr merge --delete-branch` acts on the server only and never
        touches the live checkout. None for a path remote or no origin."""
        try:
            r = stages._git(checkout, "remote", "get-url", "origin")
            url = (r.stdout or "").strip() if getattr(r, "returncode", 1) == 0 else ""
        except Exception:       # noqa: BLE001
            return None
        return url if ("://" in url or url.startswith("git@")) else None

    def reconcile_vault_conflicts(self, now: float | None = None, *,
                                  rebuild=None) -> list[str]:
        """Retry the rebuild + merge of vault PRs parked on a sync-only conflict.

        A vault delegate PR whose rebuild stopped on a conflict in files that are
        all engine state or other tasks' md (vault_pr_rebuild.retry_eligible) is
        parked without an alert (_notify_review stamps ALERT_VAULT_CONFLICT_RETRY).
        Nothing there is a person's to decide (Decisions/2026-11-20-human-gate-
        irreversible-only): it is the vault push stall's doing (2026-11-28
        compute-cost-review-20261128), and the same rebuild goes through once main
        catches up. So every tick this sweeps those rows and, at most once per
        RETRY_SPACING_S and RETRY_MAX times in all, runs rebuild_and_merge again
        in the live vault with `remote_tip=True` (object database, the remote
        branch and the PR only — the live checkout and its branch never move).

        * merged -> the note says so; reconcile_merged (later this tick) closes it.
        * still conflicting on engine/other-task files with retries left -> wait.
        * the conflict now names the run's own files, or the retries ran out ->
          ALERT_REVIEW_PR and one alert: the triage card asks the person which
          side the files should follow.

        Rows parked as ALERT_REVIEW_PR before this sweep existed are adopted when
        their note qualifies. Fail-open: never raises into tick(); one bad row
        skips only itself."""
        done: list[str] = []
        try:
            from . import tasks, vault_pr_rebuild as vpr
            vault_root = Path(self.ledger.root).parent.parent
            t_now = time.time() if now is None else now
            for a in self.ledger.all():
                try:
                    if (a.state != AWAITING_HUMAN or a.kind.startswith("human")
                            or a.last_alert_kind not in (ALERT_REVIEW_PR,
                                                         ALERT_VAULT_CONFLICT_RETRY)
                            or not self._vault_conflict_retryable(a)):
                        continue
                    if tasks.is_closed(tasks.task_status(a.task_id)):
                        continue
                    tries = [h for h in a.history if h.get("type") == vpr.RETRY_HISTORY_TYPE]
                    since = _parse_ts(tries[-1].get("ts") if tries else a.updated_ts)
                    if t_now - since < vpr.RETRY_SPACING_S:
                        if a.last_alert_kind != ALERT_VAULT_CONFLICT_RETRY:
                            # adopt a pre-sweep review-pr park quietly
                            a.last_alert_kind = ALERT_VAULT_CONFLICT_RETRY
                            self.ledger.save(a)
                        continue
                    if not (vault_root / ".git").exists():
                        continue
                    parsed = vpr.parse_park_note(a.last_note) or {}
                    branch = (a.payload or {}).get("branch") or f"worker/{a.task_id}"
                    fn = rebuild or vpr.rebuild_and_merge
                    rb = fn(vault_root, branch, repo=self._gh_repo_arg(vault_root),
                            remote_tip=True) or {}
                    note = str(rb.get("note") or "")
                    a.history.append({"ts": m.now_iso(), "type": vpr.RETRY_HISTORY_TYPE,
                                      "from": "orchestrator", "note": note[:200]})
                    target = parsed.get("target") or branch
                    if rb.get("merged"):
                        a.last_alert_kind = ALERT_VAULT_CONFLICT_RETRY
                        a.last_note = f"재배치 재시도로 머지됨 — {target}: {note}"[:200]
                        done.append(a.task_id)
                        print(f"[orchestrator] reconcile_vault_conflicts: {a.task_id} "
                              f"merged on retry {len(tries) + 1}")
                    else:
                        if rb.get("conflict_files"):
                            a.last_note = vpr.park_note(target, note)
                        if self._vault_conflict_retryable(a):
                            a.last_alert_kind = ALERT_VAULT_CONFLICT_RETRY
                        else:
                            a.last_alert_kind = ALERT_REVIEW_PR
                            text = human.compose_alert(
                                i18n.t("alert.vault_conflict_human"),
                                [f"📋 {self._task_title(a.task_id)}"])
                            self._notify_routed(
                                text, target if target.startswith("https://") else None,
                                event_key=f"review:{ALERT_REVIEW_PR}:{a.task_id}",
                                cooldown_s=REVIEW_RENOTIFY_COOLDOWN_S)
                            print(f"[orchestrator] reconcile_vault_conflicts: {a.task_id} "
                                  f"handed to a person after {len(tries) + 1} retries")
                    self.ledger.save(a)
                except Exception as e:      # noqa: BLE001 - one row skips only itself
                    print(f"[orchestrator] reconcile_vault_conflicts: {a.task_id} skipped "
                          f"({type(e).__name__}: {e})")
        except Exception as e:              # noqa: BLE001 - never raises into tick()
            print(f"[orchestrator] reconcile_vault_conflicts skipped (fail-open): {e}")
        return done

    def reconcile_merged(self) -> list[Assignment]:
        """#5: auto-close tasks whose PR already merged but whose todo stayed open.

        Until now every such case was fixed by hand (4b, 5a, 5e-1/3/4,
        worldgraph-15 …). Scans the ledger for AI assignments parked as
        AWAITING_HUMAN — the state a 'PR opened, not merged' task lands in — asks
        GitHub whether that branch's PR has since merged, and if so closes the
        todo + marks the ledger DONE.

        Ledger-scoped (not a full todo.db scan) by design: AWAITING_HUMAN is
        the 'awaiting human merge' set, and FAILED is included because a task
        whose PR merged can still end FAILED — a retry attempt after the merge
        dies on an empty diff or a usage limit, and that terminal write wins.
        Observed 2026-07-30: dancemirror-selfcam-mirror-toggle's PR #1 merged,
        but its last attempt failed on capacity, so the ledger read
        failed(capacity) and the AWAITING_HUMAN-only scan skipped it forever.
        REJECTED is swept for the same reason, and because leaving it out was an
        inconsistency rather than a decision: `dispatch()` already treats
        (FAILED, REJECTED) as one retry class and `dashboard` renders them as one
        "Failure" section, so a REJECTED assignment shows up as a failure but was the
        only kind the sweep could never clear. The state is only ever reached via
        an agent REJECT reply, so nothing further arrives to move it — and the
        one path that does close a cancelled todo (`_retry`) runs from collect(),
        i.e. only when a new reply comes. worldgraph-project-doc-sync sat
        REJECTED from 2026-07-21 to 2026-09-02 that way: diagnosed in its own note
        as "todo cancelled — task withdrawn, not a defect", yet rendered as the
        dashboard's only failure every day for 43 days. A failures section that is
        never empty stops being read.

        These states are small sets, so the `gh` calls stay bounded. Best-effort
        and gh-gated: the whole body is wrapped so it can NEVER raise into tick()
        (an exception there would freeze all dispatch), each ledger row is
        isolated so one bad row skips only itself (logged via _SkipTally), and
        it is a no-op when `gh` is absent — gh_pr_merged returns None → we
        skip. Only a definite
        True closes a task, so a task that is genuinely still awaiting merge (or
        genuinely failed with no landed work) is never closed out from under a
        human.

        A merged PR is not "the work is over" when Verify named a step still owed
        outside it (`blocked_on`). 2026-09-17 macp-dashboard-public-access: PR #129
        merged the code half, the Tailscale Funnel steps were a human's, and this
        sweep closed the task anyway — dropping it from every human-waiting list
        while the Funnel stayed off. So a merged row with a blocker whose todo is
        still open is parked (AWAITING_HUMAN, where Orchestrator.md shows the
        blocker) instead of closed; once the human closes the md, the "todo
        already closed" path below ends it.

        A resume (`cli resume`) or a person's `human reply --status reject` clears
        that blocker to get the rest done, so for such a row (_last_restart) only a
        PR merged AFTER the resume or the answer is evidence. The older one is the
        half that had already landed; closing on it dropped the rest before the new
        run started (a cooldown, a hold, no free slot) or after it failed. When
        either time cannot be read the row stays as it is and the next tick asks
        again. A running agent's own REJECT is not such an answer.

        The same holds without a restart when the runner reported that the merged PR
        is an earlier run's (_last_older_pr): only a PR merged after that one is
        evidence. With both records, the later time counts."""
        reconciled: list[Assignment] = []
        skips = _SkipTally("reconcile_merged")
        try:
            from . import stages, tasks
            for a in self.ledger.all():
                try:
                    if a.state not in (AWAITING_HUMAN, FAILED, REJECTED) \
                            or a.kind.startswith("human"):
                        continue
                    branch = (a.payload or {}).get("branch") or f"worker/{a.task_id}"
                    repo = (a.payload or {}).get("repo")
                    note = "reconciled: PR merged out-of-band — task closed"
                    if stages.gh_pr_merged(branch, repo) is not True:
                        # No merged PR for this branch — but work can land WITHOUT one.
                        # ks-kmp-5a1 (2026-08-05) shipped inside a sibling task's PR
                        # #11, so its own branch was never pushed and `gh pr view`
                        # answered None forever, parking a finished task permanently:
                        # 33 re-dispatches of a task that had nothing left to do. The
                        # todo being closed is the authority on "this work is over",
                        # so trust it and stop holding a human slot for it. Both
                        # spellings: task_status returns the md value as written
                        # (only lowercased).
                        if not tasks.is_closed(tasks.task_status(a.task_id)):
                            # Genuinely unfinished → leave it parked. One exception needs
                            # a human: a parked delegate whose PR a person CLOSED without
                            # merging will NEVER merge, so reconcile_merged would hold it
                            # AWAITING_HUMAN forever with no new signal. Alert once
                            # (history-guarded, like _MERGED_BUT_BLOCKED's park-once) so a
                            # person reopens/redoes/drops it. Only on a DEFINITE CLOSED
                            # from gh — None (no gh, error) stays silent, the safe side —
                            # and only for an AWAITING_HUMAN row (a FAILED/REJECTED one is
                            # a different flow). The row stays parked either way.
                            if (a.state == AWAITING_HUMAN
                                    and not any(h.get("type") == _CLOSED_UNMERGED
                                                for h in a.history)
                                    and stages.gh_pr_state(branch, repo) == "CLOSED"):
                                a.last_alert_kind = ALERT_CLOSED_UNMERGED
                                a.last_note = f"PR closed without merging — {branch}"[:200]
                                a.history.append({"ts": m.now_iso(), "type": _CLOSED_UNMERGED,
                                                  "from": "orchestrator"})
                                text = human.compose_alert(
                                    i18n.t("alert.closed_unmerged"),
                                    [f"📋 {self._task_title(a.task_id)}"])
                                self._notify_routed(
                                    text, event_key=f"closed-unmerged:{a.task_id}")
                                self.ledger.save(a)
                                print(f"[orchestrator] reconcile_merged: {a.task_id} PR "
                                      "closed unmerged — alerted a human once")
                            continue     # genuinely unfinished → leave it parked
                        note = "reconciled: todo already closed — no PR of its own to merge"
                    elif getattr(a, "blocked_on", ""):
                        # Merged, but a named step is still owed outside the PR (see
                        # the docstring). Checked only on this branch and only for rows
                        # with a blocker, so a plain merged row costs no extra md read.
                        if not tasks.is_closed(tasks.task_status(a.task_id)):
                            # Park once: re-park a FAILED/REJECTED row every time (else
                            # it re-dispatches onto a merged branch), but record an
                            # already-parked one only on first sight, not every tick.
                            if a.state != AWAITING_HUMAN or not any(
                                    h.get("type") == _MERGED_BUT_BLOCKED for h in a.history):
                                a.state = AWAITING_HUMAN
                                a.last_note = f"PR merged — still blocked on {a.blocked_on}"[:200]
                                a.history.append({"ts": m.now_iso(), "type": _MERGED_BUT_BLOCKED,
                                                  "from": "orchestrator"})
                                print(f"[orchestrator] reconcile_merged: {a.task_id} PR merged "
                                      f"but blocked_on is set — parked for a human, not closed")
                                self.ledger.save(a)
                            continue     # updated_ts kept: the park time stays the park time
                        note = ("reconciled: todo already closed — PR merged; the blocked_on "
                                "step was finished by a human")
                    else:
                        # Merged, but is it a PR this task had already left behind
                        # (see the docstring)? Only a row with such a record pays for
                        # the second gh call.
                        restart, older = _last_restart(a), _last_older_pr(a)
                        after = []
                        if restart is not None:
                            after.append(restart.get(_ANSWERED_TS, restart.get("ts")))
                        if older is not None:
                            after.append(older.get("merged_at"))
                        if after and tasks.is_closed(tasks.task_status(a.task_id)):
                            note = ("reconciled: todo already closed — task had been restarted"
                                    if restart is not None else
                                    "reconciled: todo already closed — its merged PR was an "
                                    "earlier run's")
                        elif after:
                            merged_at = stages._iso_to_epoch(stages.gh_pr_merged_at(branch, repo))
                            floors = [stages._iso_to_epoch(ts) for ts in after]
                            if merged_at is None or None in floors \
                                    or merged_at <= max(floors):
                                continue
                    # BEFORE the mutations below, deliberately: the episode quotes
                    # the parked-time last_note/updated_ts, which they overwrite.
                    self._record_false_alarm(a, note)
                    self._close_with_evidence(a)         # mark_done + downstream fan-out
                    a.state = DONE
                    a.updated_ts = m.now_iso()
                    # Overwrite the note too, not just the state. It still reads
                    # "auto_merge did NOT land … needs review" from the attempt that
                    # parked this — true then, false now — and Orchestrator.md renders
                    # last_note verbatim, so the resolved task keeps advertising work
                    # that no longer exists (observed on tennis-macro-monday-evening-
                    # slot-scan-failure, 2026-08-05).
                    a.last_note = note
                    # Clear the deferral flags with the state. A FAILED+job_running row
                    # closed here never gets the next runner reply that would reset
                    # them, so a stale `job_running` sat on a DONE row and made
                    # worker._runner_idle answer "busy" forever — the runner restart
                    # was deferred 63x over 6h (ai-stock-trading-lowturnover-ic-to-
                    # sharpe, 2026-09-26).
                    a.job_running = False
                    a.checkout_busy = False
                    a.history.append({"ts": m.now_iso(), "type": "reconciled-merged",
                                      "from": "orchestrator"})
                    self.ledger.save(a)
                    reconciled.append(a)
                except Exception as e:
                    # Per row, so one bad row skips only itself: a single raise
                    # (gh, todo.db, a ledger write) used to drop every merged-PR
                    # row sorted after it from the whole tick, silently.
                    tid = getattr(a, "task_id", "?") or "?"
                    skips.record(tid, e)
            skips.flush()
        except Exception as e:
            # Outer net stays: the sweep's own scaffolding (the import,
            # ledger.all()) can still fail, and this must never raise into tick().
            print(f"[orchestrator] reconcile_merged: sweep aborted: {e}")
        return reconciled

    def _record_false_alarm(self, a: Assignment, note: str) -> None:
        """Self-record a false alarm: a task parked under a FAILURE framing
        (suspected-failure / quarantine) that the sweep is now closing benignly
        ("PR merged out-of-band" / "todo already closed").

        Why: 2026-09-04 dripcoffee-integcheck-advote — a clean 0-commit RESULT
        was announced at 10:32 as "suspected failure, needs investigation" and the same assignment
        was reconciled benignly at 10:52. The refutation was machine-visible the
        whole time, but the planner's inputs carry no execution history, so this
        defect class lived outside the self-improvement loop until a human
        happened to read both messages. Episodes land in Memory/episodes/, which
        the planner already consumes.

        Contract: must run BEFORE the caller overwrites last_note/updated_ts —
        the episode quotes the parked-time values. Recurrence appends to the
        existing per-task file instead of creating another (a per-occurrence
        pattern once piled up 143 episode files and buried the signal). Own
        try/except: the caller's per-row net would otherwise skip this row, so
        an episode write error would cost the DONE transition it diagnoses — a
        diagnostic must never do that."""
        try:
            kind = getattr(a, "last_alert_kind", "")
            if kind not in FAILURE_ALERT_KINDS:
                return    # benign framing (or pre-field ledger row): not a false alarm
            # Vault root relative to the ledger (Worker/assignments -> vault) —
            # never a hardcoded path, so tests stay inside their tmp vault.
            episodes = self.ledger.root.parent.parent / "Memory" / "episodes"
            section = (
                f"## {m.now_iso()} 양성 종결 기록\n\n"
                f"- 실패 프레이밍: `{kind}` (파킹 {a.updated_ts})\n"
                f"- 파킹 사유(당시 last_note): {a.last_note or '-'}\n"
                f"- 양성 종결: {note}\n"
                f"- 참고: `Worker/assignments/{a.task_id}.json` · "
                f"Worker/runs/ 아래 {a.task_id} 최신 run\n"
            )
            # Anchored on the full task_id + the -false-alarm- literal, so a
            # slug that suffixes another can never inherit its episode.
            prior = sorted(episodes.glob(f"*-false-alarm-{a.task_id}.md"))
            if prior:
                text = prior[-1].read_text(encoding="utf-8").rstrip() + "\n\n" + section
                prior[-1].write_text(text, encoding="utf-8")
                return
            episodes.mkdir(parents=True, exist_ok=True)
            now = dt.datetime.now()
            header = (
                "---\n"
                "tags:\n  - memory\n  - episode\n  - worker\n  - false-alarm\n"
                f"event_date: {now:%Y-%m-%d}\n"
                f"recorded_date: {now:%Y-%m-%d}\n"
                f"slug: {a.task_id}\n"
                "kind: false-alarm\n"
                "---\n\n"
                f"# {now:%Y-%m-%d} — False alarm: {a.task_id}\n\n"
                "실패 프레이밍 알림으로 사람을 호출해 파킹했던 태스크가 양성 노트로\n"
                "자동 종결됐다 — 알림이 결과와 어긋난 사례. 재발하면 아래에 append된다.\n\n"
            )
            (episodes / f"{now:%Y-%m-%d-%H%M}-false-alarm-{a.task_id}.md").write_text(
                header + section, encoding="utf-8")
        except Exception:
            pass      # diagnostics never break the sweep

    def _parent_seen_path(self) -> Path:
        return self.ledger.root.parent / "_state" / "parent_reconcile.json"

    def _parent_already_surfaced(self, slug: str) -> bool:
        try:
            seen = json.loads(self._parent_seen_path().read_text(encoding="utf-8"))
        except Exception:
            seen = {}
        return slug in seen

    def _record_parent_surfaced(self, slugs: list[str]) -> None:
        """A parent has no Assignment, so there is no ledger history to dedup on —
        the state lives in a gitignored file, like agent_seen.json."""
        try:
            p = self._parent_seen_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                seen = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                seen = {}
            for slug in slugs:
                seen[slug] = m.now_iso()
            p.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _notify_parent_complete(self, rows: list[dict]) -> None:
        """One ping listing parents whose children are all finished. Never break
        the tick on a notify failure."""
        headline = i18n.t("alert.parent_complete", n=len(rows))
        row_lines = [f"- {r['slug']} ({r.get('title') or '-'})" for r in rows]
        text = human.compose_alert(headline, row_lines)
        # Immediate (a close/keep judgement is being asked); no event key —
        # _record_parent_surfaced already guarantees once-per-parent.
        self._notify_routed(text, None)

    def reconcile_parents(self) -> list[str]:
        """Surface parent tasks whose children have all finished — and AUTO-CLOSE the
        ones this orchestrator created by auto-rescoping (AC5).

        A parent is excluded from the dispatch query (`is_parent=0`), so no
        worker ever closes one; and the Orchestrator.md dashboard renders the
        Ledger, which a parent has no entry in. So a finished project could stay
        `open` indefinitely with a stale `next_action` — the only thing that ever
        caught it was a human noticing.

        For an ORDINARY parent, surfacing-only stays the rule: closing it is a
        judgement about whether the project is actually finished (children may
        have been descoped rather than done), which belongs to a human. But a
        bundle carrying `auto_rescoped: true` was created mechanically by
        reconcile_rescope from a worker's split plan, so once every child is done
        the bundle has no independent work left — it is closed automatically
        (`tasks.mark_done`). A failed close is left unrecorded so it retries next
        tick; a successful one drops out of `parents_needing_review` on its own
        (its status is no longer open). Paths resolve through `cli.*` (env-aware)
        so the daemon's cwd no longer has to be the vault root.

        Never raises into tick(): outer net + per-row isolation, like
        reconcile_split_parents. One bad parent row is skipped and named via
        _SkipTally; the rows behind it are still closed/surfaced, and the skipped
        row stays unrecorded so it retries next tick.
        """
        processed: list[str] = []
        skips = _SkipTally("reconcile_parents")
        try:
            from . import tasks, repos
            from .. import cli
            rows = [r for r in tasks.parents_needing_review(cli.DB_PATH)
                    if not self._parent_already_surfaced(r["slug"])]
            if not rows:
                return []
            closed: list[str] = []
            to_surface: list[dict] = []
            for r in rows:
                try:
                    slug = r["slug"]
                    fm = repos._frontmatter(Path(cli.ITEMS_DIR) / f"{slug}.md")
                    if str(fm.get("auto_rescoped") or "").strip().lower() in ("true", "1", "yes", "on"):
                        if tasks.mark_done(slug):
                            closed.append(slug)
                            print(f"[orchestrator] reconcile_parents: auto-closed rescope "
                                  f"bundle {slug} (all children done)")
                        # a failed close stays unrecorded below, so it retries next tick
                    else:
                        to_surface.append(r)
                except Exception as e:  # noqa: BLE001 — per-row isolation
                    skips.record((r.get("slug") if isinstance(r, dict) else None) or "?", e)
            skips.flush()
            if to_surface:
                self._notify_parent_complete(to_surface)
            processed = closed + [r["slug"] for r in to_surface]
            self._record_parent_surfaced(processed)
        except Exception as e:  # noqa: BLE001 — never raise into tick()
            print(f"[orchestrator] reconcile_parents: sweep aborted: {e}")
            return []
        return processed

    # -- "it is your turn" alerts (deps-ready human tasks) -------------------
    # A human-owned task that declares `depends_on` had NO announcement path:
    # auto_unblock only flips tasks into worker modes, so a `manual` leaf whose
    # upstream closed just became quietly actionable and waited to be noticed
    # (2026-11-09). These three helpers are the once-only state, the alert body,
    # and the PR link; `reconcile_human_ready` below sweeps them every tick.

    def _human_ready_seen_path(self) -> Path:
        """Gitignored, same place and shape as `_parent_seen_path`."""
        return self.ledger.root.parent / "_state" / "human_ready.json"

    def _human_ready_seen(self) -> dict:
        """`{slug: {"fp": <dep-set fingerprint>, "ts": iso}}` — {} if unreadable.

        The fingerprint, not the timestamp, is the dedup key: a timestamp alone
        could not tell "already told them" from "a dep was reopened and closed
        again", so the alert would never re-arm.
        """
        try:
            seen = json.loads(self._human_ready_seen_path().read_text(encoding="utf-8"))
            return seen if isinstance(seen, dict) else {}
        except Exception:
            return {}

    def _write_human_ready(self, state: dict) -> None:
        try:
            p = self._human_ready_seen_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _dep_run_link(self, dep_slug: str, runs_dir: Path | None = None) -> str | None:
        """Best-effort PR URL from the dependency's newest run report.

        The Assignment never persists `pr_url` (it exists only in the delivering
        payload, `_notify_review`), so the closed upstream's own report.md is the
        only durable place its PR is written down. It rides in the `link` arg —
        the "Open" button — never in the body: a URL in the text can be clipped
        mid-token by the length budget. None whenever anything is missing.
        """
        if not dep_slug:
            return None
        try:
            runs = stages.runs_for(dep_slug, runs_dir or stages.RUNS_DIR)
            for run in reversed(runs):                  # newest first
                report = run / "report.md"
                try:
                    text = report.read_text(encoding="utf-8")
                except Exception:
                    continue
                hit = _PR_URL_RE.search(text)
                if hit:
                    return hit.group(0)
        except Exception:
            pass
        return None

    def _notify_human_ready(self, row: dict, runs_dir: Path | None = None) -> None:
        """One immediate ping: this task is now a person's to act on.

        Immediate tier is the whole point — the person is the only thing left in
        the chain, and a digest would park "your turn" for up to a day. Lines are
        ordered most-actionable first because `compose_alert` DROPS a line that
        would overflow (never cuts it), so the title and next_action survive even
        when a long If-Then does not. The event key is a second belt behind
        `_human_ready_seen`; `_notify_routed` already swallows notifier failures.
        """
        slug = row.get("slug") or "?"
        lines = [f"📋 {self._task_title(slug)}"]
        if row.get("next_action"):
            lines.append(i18n.t("alert.human_ready_next", next_action=row["next_action"]))
        if row.get("if_then"):
            lines.append(i18n.t("alert.human_ready_ifthen", if_then=row["if_then"]))
        if row.get("last_dep"):
            lines.append(i18n.t("alert.human_ready_dep", dep=row["last_dep"]))
        self._notify_routed(
            human.compose_alert(i18n.t("alert.human_ready"), lines),
            self._dep_run_link(row.get("last_dep") or "", runs_dir),
            level=notify_format.LEVEL_IMMEDIATE, event_key=f"human-ready:{slug}")

    def _is_human_owned(self, slug: str) -> bool:
        """Whether the registry routes this task to a human agent. False on any
        lookup failure — a broken registry must not invent an owner to page."""
        try:
            owner = self.route(slug)
            return bool(owner is not None and getattr(owner, "is_human", False))
        except Exception:
            return False

    def _dep_done_at(self, dep: str, items_dir: Path | str | None = None) -> str | None:
        """When the dependency finished: its ledger row's `updated_ts`, else its
        markdown `updated:`, else None.

        `items_dir` is passed by the sweep so the md fallback reads the SAME
        directory the scan read — otherwise a sweep pointed at one items dir
        could take a timestamp from another. Only the first-ever sweep's backfill
        guard consults this, and it treats None as "too old to announce"."""
        try:
            a = self.ledger.load(dep)
            ts = getattr(a, "updated_ts", None) if a else None
            if ts:
                return str(ts)
        except Exception:
            pass
        try:
            from . import repos
            from .. import cli
            base = Path(items_dir) if items_dir is not None else Path(cli.ITEMS_DIR)
            fm = repos._frontmatter(base / f"{dep}.md")
            updated = str(fm.get("updated") or "").split("#")[0].strip()
            return updated or None
        except Exception:
            return None

    @staticmethod
    def _within_backfill_window(iso: str | None, now: dt.datetime | None = None) -> bool:
        """Whether `iso` is recent enough for the first-ever sweep to announce.

        Unparseable or absent → False (conservative): on a vault with months of
        closed chains, guessing "recent" would page the human once per historical
        task in a single tick. A silenced row is still RECORDED, so its next
        genuine ready event alerts normally.
        """
        if not iso:
            return False
        try:
            stamp = dt.datetime.fromisoformat(str(iso).strip().replace("Z", "+00:00"))
        except Exception:
            try:
                stamp = dt.datetime.fromisoformat(str(iso).strip()[:10])
            except Exception:
                return False
        now = now or dt.datetime.now()
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone().replace(tzinfo=None)
        if now.tzinfo is not None:
            now = now.astimezone().replace(tzinfo=None)
        return 0 <= (now - stamp).total_seconds() <= HUMAN_READY_BACKFILL_WINDOW_S

    def reconcile_human_ready(self, unblock_flips: list | None = None, *,
                              items_dir: Path | str | None = None,
                              db: Path | str | None = None,
                              runs_dir: Path | None = None,
                              dep_done_at=None,
                              now: dt.datetime | None = None) -> list[str]:
        """Tell the human, once, about every task that just became THEIR turn.

        The gap this closes: `auto_unblock` (which runs immediately before this,
        in `_main`) only flips tasks into *worker* modes. A `manual` / `review` /
        `decision` leaf whose upstream closed simply became actionable with no
        announcement anywhere — no Slack, no dashboard urgency — and waited to be
        noticed (2026-11-09).

        Two sources merge into one row per slug:

        * the sweep — every open human task whose `depends_on` is fully done
          (`task_deps.human_deps_ready`, the same done test `resolve_unblocks`
          uses), and
        * this tick's `unblock_flips`, keeping only flips into a HUMAN mode. A
          flip to auto/delegate/quick/discover is a worker's cue, not a person's.

        Both paths key on the dep-set fingerprint, so a task that the flip and the
        sweep both find is one row and one alert.

        Once-only, but re-arming: `_human_ready_seen` stores `{slug: {fp, ts}}`,
        and an entry is PRUNED when its slug is still in the scan but no longer
        ready — so reopening a dep (or the task) and closing it again alerts
        again. Only slugs the scan actually saw may be pruned: a failed scan
        yields an empty ready set, and pruning on that would wipe the whole file
        and flood on the next healthy tick.

        Two flood guards: a `deferred` row (future `not_before`) is neither
        alerted nor pruned, and on the very first sweep — no state file yet — only
        chains whose last dep closed inside `HUMAN_READY_BACKFILL_WINDOW_S` are
        announced; the rest are recorded silently.

        Never raises into `tick()`: per-row isolation via `_SkipTally` plus an
        outer net, like `reconcile_parents`.
        """
        notified: list[str] = []
        skips = _SkipTally("reconcile_human_ready")
        try:
            from .. import cli, task_deps
            items = Path(items_dir) if items_dir is not None else Path(cli.ITEMS_DIR)
            database = Path(db) if db is not None else Path(cli.DB_PATH)
            scan = task_deps.scan_items(items)
            rows, warnings = task_deps.human_deps_ready(
                scan, database, is_human_owned=self._is_human_owned,
                dep_done_at=(dep_done_at if dep_done_at is not None
                             else lambda d: self._dep_done_at(d, items)),
                now=now)
            for w in warnings:
                print(f"[orchestrator] reconcile_human_ready: {w}")

            # Merge this tick's human-mode flips. Already-present slugs are left
            # alone so the two paths cannot double-send.
            have = {r["slug"] for r in rows}
            for flip in unblock_flips or []:
                try:
                    slug, mode = flip[0], flip[1]
                except Exception:
                    continue
                if slug in have or mode not in task_deps.HUMAN_WORK_MODES:
                    continue
                t = scan.get(slug)
                if not t or not t.get("depends_on"):
                    continue          # nothing to say about a task we cannot read
                deps = sorted(t["depends_on"])
                rows.append({
                    "slug": slug, "depends_on": deps, "last_dep": deps[-1],
                    "last_dep_at": None,
                    "fingerprint": task_deps._fingerprint(deps),
                    "deferred": _nb.is_deferred(t.get("not_before"), now),
                    "next_action": t.get("next_action") or "",
                    "if_then": t.get("if_then") or ""})
                have.add(slug)

            state_path = self._human_ready_seen_path()
            first_sweep = not state_path.exists()
            seen = self._human_ready_seen()
            stamp = m.now_iso()
            for r in rows:
                try:
                    if r["deferred"]:
                        continue                 # not alerted, and not pruned below
                    prev = seen.get(r["slug"])
                    if isinstance(prev, dict) and prev.get("fp") == r["fingerprint"]:
                        continue                 # already told them about this chain
                    if first_sweep and not self._within_backfill_window(
                            r.get("last_dep_at"), now):
                        seen[r["slug"]] = {"fp": r["fingerprint"], "ts": stamp,
                                           "backfilled": True}
                        continue
                    self._notify_human_ready(r, runs_dir)
                    notified.append(r["slug"])
                    seen[r["slug"]] = {"fp": r["fingerprint"], "ts": stamp}
                except Exception as e:  # noqa: BLE001 — per-row isolation
                    skips.record((r.get("slug") if isinstance(r, dict) else None) or "?", e)
            skips.flush()
            still = {r["slug"] for r in rows}     # includes deferred rows on purpose
            for slug in list(seen):
                if slug in scan and slug not in still:
                    del seen[slug]                # re-arm: ready again later = new alert
            self._write_human_ready(seen)
        except Exception as e:  # noqa: BLE001 — never raise into tick()
            print(f"[orchestrator] reconcile_human_ready: sweep aborted: {e}")
            return notified
        return notified

    def _close_split_parent_row(self, a: Assignment, note: str, kind: str) -> None:
        """Transition a parked split-parent ledger row to DONE, reusing
        reconcile_merged's battle-tested close shape: record any false alarm (inert
        for the benign `blocked` framing), stamp close_fingerprint + mark_done via
        _close_with_evidence, then set DONE + tidy the deferral flags + history.

        _close_with_evidence is what keeps this from fighting reconcile_closed: it
        stamps the md's bytes just BEFORE the close, and mark_done appends CLOSE_TRACE
        on a real open->done close, so a later human reopen diverges from the stamp
        and reconcile_closed respects it. On an already-done md (the AC3 branch)
        mark_done is a near no-op and the stamp is the done bytes — reconcile_closed
        still never re-opens, since it only acts on ledger=DONE + md=open.
        Idempotent: once state is DONE the sweep's row guard skips the row."""
        self._record_false_alarm(a, note)     # inert unless framing was a FAILURE kind
        self._close_with_evidence(a)          # stamp fingerprint + mark_done (+ fan-out)
        a.state = DONE
        a.updated_ts = m.now_iso()
        a.last_note = note[:200]
        # Clear the deferral flags with the state, exactly as reconcile_merged does:
        # a FAILED+job_running row closed here never gets the next runner reply that
        # would reset them, so a stale flag would otherwise sit on a DONE row.
        a.job_running = False
        a.checkout_busy = False
        a.history.append({"ts": m.now_iso(), "type": kind, "from": "orchestrator"})
        self.ledger.save(a)

    def reconcile_split_parents(self) -> list[str]:
        """Auto-close a parent a human split BY HAND, and tidy its parked ledger row.

        When Implement parks a task as "too big for one stage — re-scope it" and a
        human (or an interactive session) splits it by hand into children — each
        child `parent: "[[<parent>]]"`, with NO `auto_rescoped`/`is_parent` stamp —
        nothing closed the parent once every child finished:
        `parents_needing_review` only sees `is_parent=1` bundles (cause ①), so the
        parent's ledger row sat AWAITING_HUMAN forever, stuck in the dashboard's
        "awaiting human" list. That is exactly what happened to
        dancemirror-unified-projects (2026-10-10~11).

        This is the ledger-DRIVEN, gh-INDEPENDENT twin of reconcile_merged's "todo
        already closed" path. Per row (AWAITING_HUMAN/FAILED, non-human):

          - AC3 — md already done/cancelled (a human closed it directly): tidy the
            ledger row to DONE so it drops out of "awaiting human".
            This generalizes reconcile_merged's close but without the `gh` call, so a
            `gh` hiccup can no longer abort it mid-tick.
          - AC1/AC2 — md still open: close the parent md AND tidy the ledger, but
            ONLY when the park is an oversize re-scope park (last_alert_kind ==
            ALERT_BLOCKED and re-scope wording in blocked_on/last_note — see
            rescope.is_oversize_rescope_park) AND every child is done. The
            "children >=1, all done" co-condition (tasks.child_status_rollup) excludes
            external-blocker parks (which have no children) on its own; anything short
            of it stays parked — false negative over false positive, the requirement's bias.
            A `result-no-pr` row (a 0-commit run whose only output was splitting
            the task into children) counts as the same re-scope signal: the
            children existing is the evidence, and they must all be done.

        Runs BEFORE reconcile_merged in tick() so the row is already DONE when that
        gh-gated sweep iterates and its state guard skips it (no double close). An
        ordinary project umbrella has no parked re-scope row at all, so it is never
        seen here and stays surfaced-only (reconcile_parents). Never raises into
        tick(): outer net + per-row isolation, like the other reconcile sweeps.
        Lazy sibling imports only (engine isolation).
        """
        out: list[str] = []
        skips = _SkipTally("reconcile_split_parents")
        try:
            from . import rescope, tasks
            from .. import cli
            for a in self.ledger.all():
                try:
                    if a.state not in (AWAITING_HUMAN, FAILED) or a.kind.startswith("human"):
                        continue
                    status = tasks.task_status(a.task_id)
                    if tasks.is_closed(status):
                        # AC3: the md is already closed; only the ledger lags behind.
                        self._close_split_parent_row(
                            a, "reconciled: todo already closed — ledger tidied",
                            "reconciled-ledger-tidy")
                        out.append(a.task_id)
                        continue
                    # AC1/AC2: md still open — close it only on the oversize-rescope
                    # signal AND the all-children-done co-condition.
                    kind = getattr(a, "last_alert_kind", "")
                    if kind == ALERT_RESULT_NO_PR:
                        # A 0-commit run whose output was the split itself: the
                        # worker created the children and handed the parent back
                        # (mulkko-95, 2026-10-13). The children ARE the re-scope.
                        pass
                    elif kind != ALERT_BLOCKED or not rescope.is_oversize_rescope_park(
                            getattr(a, "blocked_on", ""), getattr(a, "last_note", "")):
                        continue
                    roll = tasks.child_status_rollup(a.task_id, cli.DB_PATH)
                    if not roll["all_closed"]:
                        continue      # not all children done (or none) -> stay parked
                    self._close_split_parent_row(
                        a, f"manual-split parent auto-closed: {roll['n']} children done",
                        "reconciled-manual-split")
                    out.append(a.task_id)
                except Exception as e:  # noqa: BLE001 — per-row isolation
                    skips.record(getattr(a, "task_id", "?") or "?", e)
            skips.flush()
        except Exception as e:  # noqa: BLE001 — never raise into tick()
            print(f"[orchestrator] reconcile_split_parents: sweep aborted: {e}")
        return out

    def reconcile_queue(self) -> list[str]:
        """#22: close out `Worker/queue.json` entries whose task is DONE.

        `queue.json` lost its consumer in the 2026-07-29 v2 cutover — the v1
        `<prefix>secondbrain.worker` job that used to claim `pending` entries
        was retired, but the todo-sync daemon still calls `scan_queue()` to fill
        it, and the dashboard still renders it. So entries were only ever
        appended: a task could be merged and DONE in the ledger while its queue
        entry sat `pending` forever, which is what made the queue view show
        phantom work (issue #22, re-observed 2026-07-31).

        DONE only, deliberately. A FAILED ledger state means "the last attempt
        failed", not "this task is over" — a capacity/rate-limit failure is
        retried once quota returns, so `pending` is the honest queue rendering.

        Best-effort and lock-guarded: wrapped so it can never raise into tick(),
        since an exception here would freeze all dispatch. Per-entry isolation
        inside the lock: one bad entry is skipped and named via _SkipTally, the
        rest are still reconciled, and save_queue still runs once under the lock.
        Each entry's verdict and values are computed before it is mutated, so a
        skipped entry is never left half-written.
        """
        changed: list[str] = []
        skips = _SkipTally("reconcile_queue")
        try:
            from .. import worker as _worker
            done = {a.task_id for a in self.ledger.all() if a.state == DONE}
            assigned = {a.task_id for a in self.ledger.all()}
            with _worker.queue_lock():
                queue = _worker.load_queue()
                for run in queue.get("runs", []):
                    try:
                        if run.get("status") not in ("pending", "in_progress"):
                            continue
                        slug = run.get("slug")
                        finished = run.get("finished_at") or m.now_iso()
                        if slug in done:
                            run["status"] = "completed"
                            run["finished_at"] = finished
                            changed.append(slug)
                            continue
                        if self._unclaimable(run, assigned):
                            run["status"] = "skipped"
                            run["finished_at"] = finished
                            run["failure_reason"] = "task is no longer dispatchable"
                            changed.append(slug)
                    except Exception as e:  # noqa: BLE001 — per-row isolation
                        skips.record((run.get("slug") if isinstance(run, dict) else None) or "?", e)
                skips.flush()
                if changed:
                    _worker.save_queue(queue)
        except Exception as e:  # noqa: BLE001 — never raise into tick()
            print(f"[orchestrator] reconcile_queue: sweep aborted: {e}")
        return changed

    def _unclaimable(self, run: dict, assigned: set[str]) -> bool:
        """A pending queue run that nothing can ever claim or close.

        `load_dispatchable` only yields tasks whose worker_mode is dispatchable,
        so a task edited down to human-only (the field removed, or set to
        `blocked`/`manual`) drops out of every future candidate set — but its
        old `pending` run stays in the view forever, because reconcile only ever
        closed runs the ledger had marked DONE. macp_monitor reads that view and
        reports the leftover as "pending with no assignment → dispatch is not
        happening (routing failure suspected)", which is a false alarm about a
        task that is simply a person's to do: linkedin-profile-refresh sat there
        85h that way, human-owned with no worker_mode at all (2026-09-06).

        Fail-closed on doubt, unlike the loader's md gate: a missing or
        unreadable markdown returns False and the run is left pending. Voiding a
        real run because a file could not be read would be far worse than
        leaving one stale entry in a derived view. A run whose task has ANY
        ledger assignment is never touched — that is live work, and its reply
        path is what closes it.
        """
        from . import repos
        from .tasks import DISPATCHABLE_MODES

        slug = run.get("slug")
        if not slug or slug in assigned:
            return False
        path = run.get("task_path")
        if not path:
            return False
        if not Path(path).is_file():
            return self._task_md_never_on_head(path)
        return repos.read_task_worker_mode(path) not in DISPATCHABLE_MODES

    def _task_md_never_on_head(self, raw: str) -> bool:
        """A queued run's markdown is missing on disk — is that *definitive*?

        Only when git itself answers: the vault is a work tree and HEAD has no
        such path. That is the 2026-10-21 shape — `dripcoffee-discovery-20260920`
        (738h) and `notify-channel-1-telegram-backend` (211h) were queued from a
        checkout sitting on a worker branch, and their md only ever existed on
        those never-merged branches, so nothing could claim or close the runs.
        Anything short of a clean git answer (not a repo, git missing, timeout,
        path outside the tree) keeps the fail-closed default: stay pending.
        """
        import subprocess
        try:
            vault_root = Path(self.ledger.root).parent.parent
            p = Path(raw)
            if not p.is_absolute():
                p = vault_root / p
            if p.exists():
                return False
            top = subprocess.run(["git", "-C", str(vault_root), "rev-parse", "--show-toplevel"],
                                 capture_output=True, text=True, timeout=15)
            if top.returncode != 0:
                return False
            rel = p.resolve().relative_to(Path(top.stdout.strip()).resolve())
            probe = subprocess.run(["git", "-C", str(vault_root), "cat-file", "-e", f"HEAD:{rel.as_posix()}"],
                                   capture_output=True, text=True, timeout=15)
            return probe.returncode != 0 and not probe.stdout and "Not a valid object name HEAD" not in probe.stderr
        except Exception:
            return False

    def usage_hold(self) -> str | None:
        """Reason string when the Claude-usage guard says to stop starting new
        work (subscription quota pacing — see todo_system.usage_guard), else
        None. Fail-open and never raises: a guard failure must not freeze the
        tick. After the verdict, the inactive accounts' snapshots are refreshed
        (leaf 4, `usage_guard.refresh_inactive_accounts`: TTL ×4, their own
        lock/backoff) for the dashboard and the runner's `exhausted_until` —
        never part of the verdict, and its failure is swallowed on its own.
        A blocked verdict also sets `self.usage_hold_info` ({"release_eta"})
        for the tick log line."""
        self.usage_hold_info = None
        try:
            from todo_system import usage_guard
            # Limit-reset grants: spend one when the weekly limit is at the wall
            # and the week is on pace for it (usage_resets.plan_claim). Before
            # the verdict, so a successful claim lets this tick dispatch.
            try:
                from todo_system import usage_resets
                if not usage_resets.autoclaim_enabled():
                    raise LookupError("autoclaim off")
                snap = usage_guard.get_snapshot()
                claimed = usage_resets.maybe_claim(
                    snap.get("usage"), notify=lambda m: human.default_notifier(m))
                if claimed:
                    print(f"[orchestrator] usage-reset claim: {claimed.get('grant_id')} -> "
                          f"{claimed.get('result')} ({claimed.get('why') or claimed.get('reason')})")
            except Exception:
                pass
            d = usage_guard.check()
            try:
                usage_guard.refresh_inactive_accounts()
            except Exception:
                pass
            if not d.get("allowed", True):
                self.usage_hold_info = {"release_eta": d.get("release_eta")}
                return d.get("reason") or "usage guard blocked"
        except Exception:
            pass
        return None

    def _beta_sweep_tick(self) -> None:
        """Start the beta catch-up sweep when it is due — publish a main that the
        merge-time publisher missed (DanceMirror 35cdd60, 2026-09-25).

        Returns immediately: the gate only writes a state file and spawns a
        DETACHED process, because a sweep contains a gradle build that would
        otherwise freeze dispatch for up to 30 minutes. The min-poll interval,
        the HEAD==main guard and the "already running" check all live inside
        spawn_sweep_if_due. Fail-open — a publisher problem must never stall a
        tick. See todo_system.orchestrator.beta_publish.
        """
        try:
            from . import beta_publish
            vault_root = Path(self.ledger.root).parent.parent
            beta_publish.spawn_sweep_if_due(
                vault_root=vault_root,
                progress=lambda msg: print(f"[orchestrator] {msg}"))
        except Exception as e:
            print(f"[orchestrator] beta sweep tick skipped (fail-open): {e}")

    def _server_deploy_watch_tick(self) -> list[str]:
        """Alert ONCE when a merged server change is not running in production.

        server_deploy_watch.run_once finds, per repo in
        ``<vault>/.macp/server_deploy_watch.json``, the newest origin/<default>
        commit touching the server paths, reads the running image tag with the
        configured READ-ONLY command, and alerts when production has been behind
        longer than the grace period (per repo + per commit, clears itself). It
        NEVER deploys — the deploy command only appears in the alert text, since
        deploys need the owner's approval for several apps. The 10-min min-poll
        and the state file live inside run_once. With no config file we return
        before importing, so a bare checkout's tick (and every tmp-vault tick
        test) does no work. Fail-open: a watch problem must never stall a tick.
        Returns the repos alerted this call. See
        todo_system.orchestrator.server_deploy_watch."""
        try:
            # ledger.root is Worker/assignments -> the vault root is two up.
            vault_root = Path(self.ledger.root).parent.parent
            if not (vault_root / ".macp" / "server_deploy_watch.json").exists():
                return []                         # not configured → silent, no import per tick
            from . import server_deploy_watch
            return server_deploy_watch.run_once(
                vault_root=vault_root,
                # A user-facing outage the owner must act on → default (immediate)
                # tier; the state file is the real per-commit throttle.
                notify=lambda msg, *, event_key: self._notify_routed(
                    msg, None, event_key=event_key),
                progress=lambda s: print(f"[orchestrator] {s}"),
            )
        except Exception as e:
            print(f"[orchestrator] server deploy watch tick skipped (fail-open): {e}")
            return []

    def reconcile_resumes(self) -> list[str]:
        """Consume conditional deferred-resume reservations (`cli resume`).

        A human who fixes a task's md — adding a `long_job:`, clearing a bad
        `allowed_tools` — has to wait for the vault to carry that commit before a
        re-dispatch is worth buying, because `tasks.py` reads the payload from the
        LIVE checkout's md. Until now that wait was hand-operated: poll, then edit
        `Worker/assignments/<slug>.json` by hand. `resume.consume` does it from a
        reservation file instead.

        `backdate_s` overshoots the tiered fail cooldown on purpose. dispatch()
        anchors that cooldown on `updated_ts` (:357), so a resume that stamped
        `now` would charge the human's explicit "go" a whole fresh window.
        `_fail_cooldown` returns the BASE at `refail_count=0` (which is what the
        resume sets), but passing the CAP keeps this correct if the tiering is
        ever retuned. `state=FAILED` is in TERMINAL, so reap_stale cannot mistake
        the back-dated timestamp for a stalled run.

        Fail-open like the beta sweep above: `consume` already swallows per-record and
        sweep-level errors, and this wrapper catches whatever is left (the import,
        `ledger.root`) so a reservation file can never stall dispatch.
        """
        try:
            from ..notify_format import LEVEL_DIGEST
            from . import resume
            # ledger.root is Worker/assignments -> the vault root is two up.
            vault_root = Path(self.ledger.root).parent.parent
            return resume.consume(
                self.ledger, vault_root,
                backdate_s=max(self.fail_cooldown_s, self.fail_cooldown_base_s) + 60,
                # digest, not immediate: a resume needs no human decision — it is
                # the human's own earlier decision finally taking effect. The
                # per-slug event_key keeps two reasons for the same task separate.
                notify=lambda msg, *, event_key: self._notify_routed(
                    msg, None, level=LEVEL_DIGEST, event_key=event_key),
            )
        except Exception as e:
            print(f"[orchestrator] resume sweep skipped (fail-open): {e}")
            return []

    def reconcile_rescope(self) -> list[str]:
        """Auto-execute parked rescope plans into serial sub-tasks (fail-open).

        A task parked with ALERT_RESCOPE_PENDING carries a machine-readable split
        plan; this runs it — creating the sub-tasks, flipping the parent to an off
        bundle, tidying the parked assignment — so the pipeline keeps moving without
        a human. The info alert is digest (nothing to do right now); the fallback
        ⛔ for a plan that turns out not auto-viable is immediate. Mirrors
        reconcile_resumes' wrapper: vault root from the ledger, notify through the
        routing gate, any failure swallowed so it can never stall dispatch.
        """
        try:
            from ..notify_format import LEVEL_DIGEST
            from . import rescope
            vault_root = Path(self.ledger.root).parent.parent
            return rescope.execute_rescope(
                self.ledger, vault_root,
                notify=lambda msg, *, event_key, level=LEVEL_DIGEST: self._notify_routed(
                    msg, None, level=level, event_key=event_key),
            )
        except Exception as e:
            print(f"[orchestrator] rescope sweep skipped (fail-open): {e}")
            return []

    def tick(self, tasks: list[Task], now: float | None = None, *,
             unblock_flips: list | None = None) -> dict:
        # The holds come first: every send below — a reroute, a retry, the
        # dispatch pass — passes the same assignment-time judgment (_assignable).
        # This is the ONE place usage is judged; a runner starts what it is given.
        usage_hold = self.usage_hold()
        # stop starting new work; in-flight replies below are still collected
        paused = self.paused()
        budget = self.budget_exceeded()
        self._hold = {"paused": paused, "usage_hold": usage_hold,
                      "budget_exceeded": budget}
        hold = budget or paused or bool(usage_hold)
        # A heavy task whose remote went quiet (or refused) moves back to its
        # default agent on the no-refail path before reap_stale could fail it,
        # and before a REJECTED row reaches dispatch()'s refail+1 cooldown.
        rerouted = self.reroute_remote(now)
        reaped = self.reap_stale(now)
        # `bypass_guard: true` lets one task through a COST hold — quota pacing or
        # the daily run budget — for work that is worth spending out of turn. It
        # deliberately does NOT override an explicit pause: that is a human saying
        # stop, and a task file should not be able to countermand it. A long_job
        # whose job is still to start or still running passes the usage hold too:
        # that dispatch only starts or polls the job and spends no Claude
        # (long_job_phase). The verdict is hold_wait(), which the queue view shares.
        runnable = tasks if not hold else [
            t for t in tasks if hold_wait(t.payload, paused=paused, usage_hold=usage_hold,
                                          budget_exceeded=budget,
                                          job_state=self._job_state(t.slug, t.payload))
            is None]
        if hold and runnable:
            for t in runnable:
                why = ("bypass_guard" if (t.payload or {}).get("bypass_guard")
                       else "long_job start/poll")
                print(f"[orchestrator] {t.slug}: {why} — dispatching despite "
                      f"hold ({usage_hold or 'daily budget'})")
        # BEFORE dispatch on purpose: the reservation back-dates `updated_ts` past
        # the fail cooldown, so the freed task goes out in THIS tick's dispatch
        # below instead of waiting another whole window. Runs even under a hold —
        # the hold below still gates the actual dispatch.
        resumed = self.reconcile_resumes()     # `cli resume` condition met -> requeue
        # Same placement as the resume sweep above: run BEFORE dispatch so the parent
        # is tidied and the first sub-task's DB row is written this tick (dispatch
        # picks it up next tick). Fail-open — never raises into the tick.
        rescoped = self.reconcile_rescope()    # parked rescope plan -> auto-split
        # Replies BEFORE dispatch (they were after it until 2026-11-25): a slot
        # heartbeat or a RESULT that arrived since the last tick frees its slot
        # and its checkout for THIS tick's dispatch instead of the next one.
        # Still collected under a hold — only the dispatch pass is gated.
        updated = self.collect()
        returned = self.requeue_unstarted(now)  # not started in 30 min -> queue
        dispatched = self._dispatch_serial_per_checkout(runnable)
        # AFTER collect (a child closed THIS tick is already in todo.db — mark_done
        # refreshes it synchronously) and BEFORE reconcile_merged, so this
        # gh-INDEPENDENT close transitions the parked row to DONE first and
        # reconcile_merged's state guard then skips it (no double close). Closes a
        # hand-split parent once its children are all done and tidies the parked
        # ledger row; fail-open, never raises into the tick.
        split_parents = self.reconcile_split_parents()
        # BEFORE reconcile_merged: a vault PR this retry merges is closed below in
        # the same tick. Fail-open, gh/git only for rows parked on a sync conflict.
        vault_retried = self.reconcile_vault_conflicts(now)
        reconciled = self.reconcile_merged()   # #5: close merged-but-open PR tasks
        closed = self.reconcile_closed(now)     # ledger done but todo open -> close
        parents = self.reconcile_parents()     # children all done -> tell a human
        # Beside reconcile_parents on purpose — both answer "what does a PERSON
        # now have to do". Runs AFTER collect/reconcile_closed so a dep closed in
        # THIS tick already reads as done. `unblock_flips` are the flips
        # `_main`'s auto_unblock just applied; fail-open, never raises.
        human_ready = self.reconcile_human_ready(unblock_flips)
        requeued = self.reconcile_queue()      # #22: terminal ledger -> queue view
        self._beta_sweep_tick()                # unpublished main → beta catch-up (fail-open, detached)
        self._server_deploy_watch_tick()       # merged server change not in production → one alert (fail-open, 10-min throttle)
        return {"rerouted": rerouted, "returned": returned,
                "reaped": reaped, "dispatched": dispatched, "updated": updated,
                "reconciled": reconciled, "closed": closed,
                "vault_retried": vault_retried,
                "resumed": resumed,
                "rescoped": rescoped,
                "split_parents": split_parents,
                "parents": parents,
                "human_ready": human_ready,
                "requeued": requeued,
                "budget_reached": self.budget_exceeded(), "paused": self.paused(),
                "usage_hold": usage_hold,
                "usage_hold_eta": ((self.usage_hold_info or {}).get("release_eta")
                                   if usage_hold else None)}


def status_line(a: Assignment) -> str:
    """One `orchestrator status` row. The head (state, task, agent, nudge#) is
    the historical format; heavy routing only APPENDS — the fallback agent of a
    task sent to a heavy remote, and the latest reroute away from one."""
    extra = f" nudge#{a.nudge_index}" if a.state == AWAITING_HUMAN else ""
    line = f"{a.state:14s} {a.task_id:40s} {a.agent_id}{extra}"
    if getattr(a, "fallback_agent", ""):
        line += f" (heavy; fallback {a.fallback_agent})"
    rr = getattr(a, "rerouted_from", None) or {}
    if rr:
        line += (f" ⇐rerouted from {rr.get('agent', '?')} "
                 f"({rr.get('reason', '')} @ {rr.get('ts', '')})")
    return line


def _usage_hold_suffix(result: dict) -> str:
    """The ` USAGE-HOLD (...)` part of the `auto` tick line, with the release
    ETA (ISO) when the guard knows one."""
    hold = result.get("usage_hold")
    if not hold:
        return ""
    eta = result.get("usage_hold_eta")
    return f" USAGE-HOLD ({hold}; eta {eta})" if eta else f" USAGE-HOLD ({hold})"


def _import_md(items_dir: Path) -> None:
    """Rebuild todo.db from the task markdown (`cli import-md`) of the vault that
    `items_dir` belongs to, so the rest of this tick reads what a pre-dispatch
    step just wrote into it. A non-zero exit is not an error here — the todo-sync
    daemon imports the same files on its next pass; a timeout raises."""
    subprocess.run(
        [sys.executable, "-P", "-m", "todo_system.cli", "import-md"],
        cwd=str(Path(items_dir).parent.parent), check=False,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)


def auto_unblock(db: Path, items_dir: Path, *, _apply=None, _import=None) -> list:
    """Flip `blocked` tasks whose every `depends_on` is done (task_deps) and, when
    anything flipped, sync todo.db so this tick's load_dispatchable sees them.
    Fail-open: any error is one log line and an empty result, never a dead tick.
    The same step planner_tick.sh runs; both are idempotent (an already-flipped
    task is no longer `blocked`, so a second pass finds nothing).

    A blocked task waiting on a cancelled dep is never flipped; task_deps names it
    in `warnings` and each line is logged here, every tick, the way
    reconcile_human_ready logs human_deps_ready's warnings — no alert channel.
    An injected `_apply` (tests) is called with the old two-argument shape."""
    warnings: list[str] = []
    try:
        if _apply is None:
            from .. import task_deps
            flips, _cyclic = task_deps.apply_unblocks(
                items_dir=items_dir, db=db, warnings=warnings)
        else:
            flips, _cyclic = _apply(items_dir=items_dir, db=db)
    except Exception as e:
        print(f"[orchestrator] dependency unblock skipped (fail-open): {e}")
        return []
    for w in warnings:
        print(f"[orchestrator] auto_unblock: {w}")
    if not flips:
        return []
    for slug, mode in flips:
        print(f"[orchestrator] auto-unblocked {slug} -> worker_mode {mode} (deps done)")
    try:
        if _import is None:
            _import_md(items_dir)
        else:
            _import()
    except Exception as e:
        print(f"[orchestrator] import-md after unblock failed (fail-open): {e}")
    return flips


def auto_recur(items_dir: Path, *, _generate=None, _import=None) -> list:
    """Write the next round of every `recur:` series whose newest round has reached
    its `not_before` (todo_system.recur.generate_due) and, when anything was
    written, sync todo.db so the new round is listed as upcoming at once.

    This is the one place a repeating task gets its next round. It runs on every
    tick, before the candidates are read — so the next round of a worker task is
    on disk before the current one is dispatched and cannot be lost with a failed
    run — and it needs no worker at all, so a person's own task repeats too.

    The new file is plain vault state under Todo/items: the todo-sync commit
    (worker.sync_vault_state) carries it to the remote like any task a tick wrote.

    Idempotent (the round just written is not due until its own `not_before`) and
    fail-open: any error is one log line and an empty result, never a dead tick.
    A vault in which no task carries `recur` is only read — no write, no import,
    no output."""
    try:
        if _generate is None:
            from .. import recur
            _generate = recur.generate_due
        created = _generate(
            items_dir, warn=lambda why: print(f"[orchestrator] recur skipped {why}"))
    except Exception as e:
        print(f"[orchestrator] recur sweep skipped (fail-open): {e}")
        return []
    if not created:
        return []
    for c in created:
        print(f"[orchestrator] recur: created {c.slug} from {c.source} "
              f"(not_before {c.not_before})")
    try:
        if _import is None:
            _import_md(items_dir)
        else:
            _import()
    except Exception as e:
        print(f"[orchestrator] import-md after recur failed (fail-open): {e}")
    return created


# How long a tick's `_pull_main` waits for the vault git lock before it skips
# the pull. A holder is one git sequence (a sync, a mailbox push), so a wait
# this long means something is wedged; the next tick pulls. Read at call time.
PULL_LOCK_TIMEOUT_S = 30.0

# What git prints when it refuses to START a merge because the working tree is
# in the way — a tracked local edit or an untracked file the merge would
# overwrite or remove. Parsed under LC_ALL=C (see `_pull_main`).
_MERGE_REFUSED_DIRTY = (
    "would be overwritten by merge",
    "would be removed by merge",
    "would lose untracked files",
)


def _merge_refused_dirty(cp) -> bool:
    """Whether a failed merge was git refusing to start over local changes."""
    if cp.returncode == 0:
        return False
    text = f"{cp.stderr or ''}\n{cp.stdout or ''}"
    return any(s in text for s in _MERGE_REFUSED_DIRTY)


def _refused_paths(cp, limit: int = 3) -> str:
    """The paths git lists (tab-indented) under a dirty refusal, at most
    `limit` of them and a count of the rest."""
    text = f"{cp.stderr or ''}\n{cp.stdout or ''}"
    paths = [ln.strip() for ln in text.splitlines()
             if ln.startswith("\t") and ln.strip()]
    shown = ", ".join(paths[:limit])
    if len(paths) > limit:
        shown += f" (+{len(paths) - limit} more)"
    return shown


def _pull_main(root: Path, _run=None, *, attempts: int = 3, _sleep=None) -> None:
    """Best-effort catch-up of local main to origin before a tick, race-hardened.

    The tick never pulled, so the OTHER host's assignments ledger / inbox / Todo
    items aged indefinitely on this one (macp-cloud-hq-migration pilot,
    2026-09-11). Only when HEAD is main: stages check out task branches in this
    same tree, and pulling under them would fight the run — the same reason
    sync_vault_state defers (worker.py).

    Two hosts push this vault, so a single `pull --rebase` kept losing a race:
    while it rebased, this host's own sync daemon committed and moved main, and
    the rebase aborted with a non-content error that the tick then swallowed in
    one truncated log line — leaving local main quietly behind origin (this
    task). So instead of rebasing under a moving HEAD, this fetches and
    fast-forwards (the pure-behind case stays linear), falls back to a real merge
    only for a genuine local-ahead divergence, and retries the whole round a few
    times to ride out a concurrent ref move. Any residual failure (offline, a
    real conflict, no git) is one UNtruncated log line, never fatal to the tick.
    `_run`/`_sleep` are test seams; tests inject fakes so no real pull executes.

    2026-11-17 changed three things. `merge --autostash` stashed the dirty
    tree, reset it to the HEAD of that moment, and — when the merge and then
    its abort failed — never re-applied the stash; a second later this host's
    sync committed the stale disk as a revert nobody made (30f97a346). So:

      * the whole sequence — HEAD check, fetch, merge, abort — runs under the
        vault git lock (vault_git_lock.py) that sync_vault_state and the git
        mailbox take too. Busy past PULL_LOCK_TIMEOUT_S: no git, one line;
      * no merge autostashes. `--no-autostash` also beats a `merge.autoStash`
        config. When local edits overlap the incoming change git refuses
        before touching anything; that is one `dirty — deferring pull` line
        and no retry — the dirt is still there a second later — and the next
        sync commits the edit, after which the pull is clean;
      * `merge --abort` runs only when a merge actually started (MERGE_HEAD
        exists). A merge git refused up front leaves nothing to abort, and
        aborting it anyway is how log line 74483 read "There is no merge to
        abort".
    """
    run = _run or subprocess.run
    sleep = _sleep or time.sleep
    # The refusal text is parsed (_merge_refused_dirty), so pin git to its
    # untranslated messages: a host locale must not turn a dirty refusal into
    # an unrecognised failure.
    env = {**os.environ, "LC_ALL": "C"}

    def git(*args: str):
        return run(["git", *args], cwd=root, capture_output=True,
                   text=True, timeout=120, env=env)

    def deferred(cp) -> bool:
        if not _merge_refused_dirty(cp):
            return False
        print(f"hq-host pull: dirty — deferring pull ({_refused_paths(cp)})")
        return True

    try:
        with vault_git_lock(root, PULL_LOCK_TIMEOUT_S) as held:
            if not held:
                print("hq-host pull: vault git lock busy — skipping this tick")
                return
            head = git("rev-parse", "--abbrev-ref", "HEAD")
            if head.returncode != 0 or head.stdout.strip() != "main":
                return
            detail = ""
            for i in range(attempts):
                fetched = git("fetch", "origin", "main")
                if fetched.returncode != 0:
                    detail = (fetched.stderr or fetched.stdout or "").strip()
                    # A vault with no `origin` at all (the lite-mode vault that
                    # `macp init` creates) has nothing to catch up with: stop
                    # quietly instead of three retries and an error-looking line
                    # every tick. Asked only after a failed fetch, so a vault that
                    # has a remote runs the same git calls as before up to here.
                    if i == 0 and git("remote", "get-url", "origin").returncode != 0:
                        return
                    if i + 1 < attempts:
                        sleep(1)
                    continue
                # Pure-behind (the common case) fast-forwards and stays linear.
                ff = git("merge", "--ff-only", "--no-autostash", "FETCH_HEAD")
                if ff.returncode == 0 or deferred(ff):
                    return
                # ff-only refused: a genuine local-ahead divergence (make a merge
                # commit — sync pushes it next tick) or the ref moved under us.
                merged = git("merge", "--no-edit", "--no-autostash", "FETCH_HEAD")
                if merged.returncode == 0 or deferred(merged):
                    return
                # Neither landed this round: never leave the tree mid-merge, wait
                # a beat for the concurrent writer to settle, then try the whole
                # round again. A persistent (non-race) failure falls out of the
                # loop below.
                #
                # The abort's rc used to be discarded, so an abort that FAILED
                # left MERGE_HEAD standing with nothing in the log — and a
                # surviving MERGE_HEAD is what let the next `chore: sync vault
                # state` commit inherit the merge and publish stale working-tree
                # bytes as its resolution (36655ee53, 2026-11-09; two task md
                # files lost). Not retried and nothing is reset: this is the tree
                # stages check out into, so forcing it from a tick is a
                # destructive guess. One line, plus sync_vault_state's own
                # refusal to commit mid-merge, is the safe pair.
                if git("rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                    aborted = git("merge", "--abort")
                    if aborted.returncode != 0:
                        detail = (aborted.stderr or aborted.stdout or "").strip()
                        print(f"hq-host pull: merge --abort failed "
                              f"({aborted.returncode}) — MERGE_HEAD may survive "
                              f"into the next sync: {detail}")
                detail = (merged.stderr or merged.stdout
                          or ff.stderr or ff.stdout or "").strip()
                if i + 1 < attempts:
                    sleep(1)
            print(f"hq-host pull: non-fatal — {detail}")
    except Exception as e:
        print(f"hq-host pull: non-fatal — {e}")


def _check_divergence(root: Path, _run=None, *, threshold: int = 3) -> dict:
    """Record how far local main has drifted from origin/main, and for how long.

    A pull that keeps losing the race in `_pull_main` leaves local main quietly
    behind origin — the tick logged one line and moved on, so the drift stayed
    invisible until a human noticed days-stale state. This fetches, counts
    behind/ahead, and tracks a consecutive-behind streak in a host-local state
    file the dashboard renders (ahead/behind are per-host, so the file lives in
    gitignored Worker/_state and is never synced). It alerts once the streak
    crosses `threshold`. Never raises: a divergence probe must not take the tick
    down. `_run` is a test seam; tests inject a fake so no real fetch executes.
    """
    run = _run or subprocess.run
    state_path = root / "Worker" / "_state" / "divergence.json"
    try:
        prior = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        prior = {}

    behind = ahead = 0
    detail = ""
    try:
        run(["git", "fetch", "origin", "main"], cwd=root,
            capture_output=True, text=True, timeout=120)
        counted = run(["git", "rev-list", "--left-right", "--count",
                       "origin/main...HEAD"], cwd=root,
                      capture_output=True, text=True, timeout=120)
        parts = counted.stdout.split()
        if counted.returncode == 0 and len(parts) >= 2:
            behind, ahead = int(parts[0]), int(parts[1])
        else:
            detail = (counted.stderr or counted.stdout or "").strip()
    except Exception as e:
        detail = str(e)

    try:
        prev_streak = int(prior.get("consecutive_behind", 0))
    except (TypeError, ValueError):
        prev_streak = 0
    consecutive = prev_streak + 1 if behind > 0 else 0

    state = {
        "ahead": ahead,
        "behind": behind,
        "consecutive_behind": consecutive,
        "threshold": threshold,
        "alert": consecutive >= threshold,
        "updated": dt.datetime.now().isoformat(timespec="seconds"),
        "last_detail": detail,
    }
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except Exception as e:
        print(f"divergence-check: could not persist — {e}")
    return state


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def resolve_dispatch_limits() -> tuple:
    """(daily_run_budget, max_parallel_per_repo, max_parallel_gradle_builds) —
    the raw profile values `_main` builds the dispatching Orchestrator with.
    Unfloored: callers apply max(1, …) / max(0, …) themselves. Shared with the
    dashboard's queue view so it judges with the same limits the tick uses."""
    # per-profile budget + per-repo concurrency cap from ~/.macp (the active
    # profile owns cost governance). The cap defaults to 2 (concurrency on — leaf
    # 5 flipped it from 1 now that worktree isolation + the touches judge landed)
    # and is read via getattr, so a profile that has not added the field yet falls
    # back to the same 2. It is a SUB-constraint of the global usage_guard slot
    # pacing (#191), never a raise of the global ceiling.
    budget = 40
    cap = 2
    gradle_cap = 0
    try:
        from todo_system import macp
        prof = macp.load_profile(macp.default_profile())
        if prof:
            budget = prof.daily_run_budget
            cap = getattr(prof, "max_parallel_per_repo", 2)
            gradle_cap = getattr(prof, "max_parallel_gradle_builds", 0)
    except Exception:
        pass
    return budget, cap, gradle_cap


def local_gradle_runs(vault_root: Path) -> int:
    """Worker runs building with gradle on this host right now, read from the
    vault's ledger — for a process that is not the orchestrator (the beta sweep)."""
    return Orchestrator(None, load_registry(None, base=vault_root),
                        open_state_store(vault_root).ledger(),
                        notify=lambda *a, **k: None).local_gradle_runs()


def _cmd_agent_mode(orch: Orchestrator, agent_id: str, mode: str | None,
                    reason: str) -> int:
    """`agent-mode <id> [game|work] [--reason …]` — one output line. rc 2 for an
    unknown or human agent, 1 when the state file cannot be written."""
    try:
        ag = orch.reg.get(agent_id)
    except KeyError:
        print(f"error: unknown agent '{agent_id}'", file=sys.stderr)
        return 2
    if ag.is_human:
        print(f"error: '{agent_id}' is a human agent — it has no work|game mode",
              file=sys.stderr)
        return 2
    path = orch._agent_mode_path()

    def _why(r: str) -> str:
        return f" (reason: {r})" if r else ""

    if mode is None:
        cur = agent_mode.get_mode(path, agent_id)
        print(f"agent-mode {agent_id}: {cur['mode']} since {cur['since'] or '-'}"
              f"{_why(cur['reason'])}")
        return 0
    old = agent_mode.get_mode(path, agent_id)["mode"]
    try:
        res = agent_mode.set_mode(path, agent_id, mode, reason)
    except OSError as e:
        print(f"error: could not write {path}: {e}", file=sys.stderr)
        return 1
    if res["changed"]:
        print(f"agent-mode {agent_id}: {old} -> {res['mode']} since {res['since']}"
              f"{_why(res['reason'])}")
    else:
        print(f"agent-mode {agent_id}: {res['mode']} (unchanged since {res['since']})"
              f"{_why(res['reason'])}")
    return 0


def _main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    p = argparse.ArgumentParser(prog="python -m todo_system.orchestrator.orchestrator")
    p.add_argument("--uri", default=f"git://{DEFAULT_ROOT}")
    p.add_argument("--registry", default=None)
    p.add_argument("--ledger", default=DEFAULT_LEDGER)
    p.add_argument("--lease", default=None, help="acquire single-writer lease at path")
    sub = p.add_subparsers(dest="cmd", required=True)

    pd = sub.add_parser("dispatch", help="Route + send a task to its agent")
    pd.add_argument("--task", required=True)
    pd.add_argument("--payload", default="{}")

    sub.add_parser("collect", help="Process agent replies into the ledger")
    sub.add_parser("status", help="List assignments")
    sub.add_parser("agents", help="Show agent liveness (health)")

    pam = sub.add_parser(
        "agent-mode",
        help="Show or set a remote agent's work|game mode "
             "(game = heavy routing treats it as offline)")
    pam.add_argument("agent")
    pam.add_argument("mode", nargs="?", choices=agent_mode.MODES)
    pam.add_argument("--reason", default="")

    ptr = sub.add_parser(
        "trace",
        help="One task's current truth: latest run, per-artifact provenance "
             "(this run vs inherited), ledger state, branch/PR. Read-only.")
    ptr.add_argument("--task", required=True)

    pa = sub.add_parser("auto", help="Load auto tasks from todo.db and run a full tick")
    pa.add_argument("--db", default="Todo/todo.db")
    pa.add_argument("--items-dir", default="Todo/items")

    pdash = sub.add_parser("dashboard", help="Regenerate Todo/Orchestrator.md")
    pdash.add_argument("--out", default="Todo/Orchestrator.md")
    # Feeds the stale-human-task sweep. Both dashboard writers take it: the tick
    # script calls `dashboard`, a coexistence deployment calls `serve`, and a
    # section that renders in only one of them is a section nobody trusts.
    pdash.add_argument("--db", default="Todo/todo.db")
    # Feeds the decision action-item sweep, and travels with `--db` for the same
    # reason: a section that renders in only one of the two writers is a section
    # nobody trusts. Two paths because the detector takes no default directories.
    pdash.add_argument("--decisions-dir", default="Decisions")
    pdash.add_argument("--items-dir", default="Todo/items")

    ps = sub.add_parser(
        "serve",
        help="Coexistence tick: collect + dashboard, NO AI dispatch "
             "(safe to run alongside the legacy worker).")
    ps.add_argument("--out", default="Todo/Orchestrator.md")
    ps.add_argument("--db", default="Todo/todo.db")
    ps.add_argument("--decisions-dir", default="Decisions")
    ps.add_argument("--items-dir", default="Todo/items")

    args = p.parse_args(argv)

    # Every path argument above defaults to a VAULT-RELATIVE string
    # (`Worker/assignments`, `Todo/todo.db`, `git://Worker/agents`), which used
    # to mean "relative to the cwd" and so forced this command to run with its
    # cwd at the vault. Resolve them against the vault root instead; the
    # argument *strings* are untouched, so an absolute argument still wins
    # (`base / "/abs"` == `/abs`) and a cwd-at-the-vault invocation — what the
    # systemd/launchd units do — produces byte-identical values.
    base = paths.vault_root_or_cwd()

    # HQ host guard — only the marker-elected host runs the AI-dispatch
    # subcommands (`auto`, `dispatch` — the two that reach dispatch()). Before
    # the lease on purpose: a non-HQ host must not even create the lock file.
    # `serve`/`dashboard` stay allowed on any host; a missing marker changes
    # nothing (fail-open — see hq_host.py). Silent when allowed: this runs
    # every 5-minute tick.
    if args.cmd in ("auto", "dispatch"):
        from . import hq_host
        ok, reason = hq_host.check(base)
        if not ok:
            print(f"hq-host guard: {reason}")
            return 3
        if args.cmd == "auto":
            # The vault repo, not the cwd: these three read the HQ marker and
            # git-pull/diff the vault. From a cwd outside it they inspected
            # (and pulled) whatever repo the process happened to sit in.
            _pull_main(base)
            _check_divergence(base)

    if args.lease:
        lease = Lease(args.lease)
        if not lease.acquire():
            held = lease.current()
            print(f"error: orchestrator lease held by {held.holder if held else '?'}")
            return 1

    budget, cap, gradle_cap = resolve_dispatch_limits()
    # At default args open_state_store(base).mailbox()/.ledger() are byte-identical
    # to open_mailbox(default uri, base) / Ledger(base/DEFAULT_LEDGER). A
    # non-default --uri/--ledger keeps the direct construction.
    if args.uri == f"git://{DEFAULT_ROOT}" and args.ledger == DEFAULT_LEDGER:
        store = open_state_store(base)
        mailbox = store.mailbox()
        ledger = store.ledger()
    else:
        mailbox = open_mailbox(args.uri, base=base)
        ledger = Ledger(base / args.ledger)
    orch = Orchestrator(mailbox,
                        load_registry(args.registry, base=base),
                        ledger, daily_run_budget=budget,
                        max_parallel_per_repo=max(1, int(cap)),
                        max_parallel_gradle_builds=max(0, int(gradle_cap)),
                        default_uri=args.uri, mailbox_base=base,
                        host_guard=build_guard.for_dispatch(
                            Path(ledger.root).parent / "_state"))

    if args.cmd == "dispatch":
        a = orch.dispatch(Task(args.task, json.loads(args.payload)))
        if a is None:
            print(f"not dispatched (already active or unroutable): {args.task}")
            return 0
        print(f"dispatched {a.task_id} -> {a.agent_id} [{a.state}]")
        return 0

    if args.cmd == "collect":
        for a in orch.collect():
            print(f"{a.task_id} -> {a.agent_id} [{a.state}]")
        return 0

    if args.cmd == "status":
        for a in orch.ledger.all():
            print(status_line(a))
        return 0

    if args.cmd == "agent-mode":
        return _cmd_agent_mode(orch, args.agent, args.mode, args.reason)

    if args.cmd == "agents":
        modes = orch.agent_modes()
        for aid, h in orch.agent_liveness().items():
            age = f"{h['age_s']}s ago" if h["age_s"] is not None else "never"
            # Only a game agent gets the suffix: every working line is unchanged.
            game = (f" mode: game since {modes[aid].get('since') or '-'}"
                    if agent_mode.is_game(modes, aid) else "")
            print(f"{h['status']:8s} {aid:24s} last-seen: {age}{game}")
        return 0

    if args.cmd == "trace":
        from . import trace
        # deliberately no --out: this command prints and changes nothing, which
        # is what makes it safe to run in the middle of an incident
        print(trace.render(args.task, orch.ledger))
        return 0

    if args.cmd == "auto":
        from . import tasks
        import sqlite3
        db = base / args.db
        # Dependency unblock on EVERY tick, before the candidates are read: a task
        # whose upstream was closed by the previous tick goes out in this one.
        # Until 2026-10-26 only planner_tick.sh (30-min timer) ran task_deps, so a
        # serial chain idled up to 30 min between links (mulkko-133 done 18:54,
        # mulkko-134 still blocked until the 18:59 planner tick).
        # The flips are carried into the tick so reconcile_human_ready can alert on
        # the ones that landed in a HUMAN mode — those have no worker to pick them
        # up, and before 2026-11-09 nothing announced them at all.
        flips = auto_unblock(db, base / args.items_dir)
        # Repeating tasks (`recur:`), also on every tick and also before the
        # candidates are read: a round whose `not_before` has come gets its next
        # round written beside it now, whatever then happens to this round's run.
        auto_recur(base / args.items_dir)
        try:
            cands = tasks.load_dispatchable(db)
        except sqlite3.OperationalError:
            if db.is_file():
                raise
            # A fresh vault has no todo.db until the first import. Say so and still
            # run the tick (collect / reap / reconcile need no task database).
            print(f"[orchestrator] no task database at {db} — run "
                  "`python -m todo_system.cli import-md` first", file=sys.stderr)
            cands = []
        result = orch.tick(cands, unblock_flips=flips)
        budget = f" BUDGET-REACHED (runs today={orch._runs_today()}/{orch.daily_run_budget})" \
            if result.get("budget_reached") else ""
        budget += " PAUSED" if result.get("paused") else ""
        budget += _usage_hold_suffix(result)
        print(f"candidates={len(cands)} dispatched={len(result['dispatched'])} "
              f"updated={len(result['updated'])} "
              f"reaped={len(result['reaped'])} "
              f"reconciled={len(result['reconciled'])} "
              f"closed={len(result.get('closed', []))} "
              f"split_parents={len(result.get('split_parents', []))} "
              f"parents={len(result.get('parents', []))} "
              f"requeued={len(result['requeued'])} "
              # Appended at the END on purpose: macp_monitor keys off the
              # `candidates=N dispatched=N` prefix and the trailing hold suffixes,
              # and test_orchestrator_cli asserts the existing token run verbatim.
              f"human_ready={len(result.get('human_ready', []))}"
              # Only when something moved, so an ordinary tick line is unchanged.
              + (f" rerouted={len(result['rerouted'])}" if result.get("rerouted") else "")
              + (f" returned={len(result['returned'])}" if result.get("returned") else "")
              + budget)
        for a in result.get("returned") or []:
            print(f"  returned {a.task_id} ({a.last_note})")
        for a in result.get("rerouted") or []:
            rr = a.rerouted_from or {}
            print(f"  rerouted {a.task_id} {rr.get('agent', '?')} -> {a.agent_id} "
                  f"({rr.get('reason', '')})")
        for a in result["dispatched"]:
            print(f"  dispatched {a.task_id} -> {a.agent_id}")
        return 0

    if args.cmd == "dashboard":
        from . import dashboard
        # One resolved value per path, reused in the write and in the printed
        # line, so the output never names a different file than the one written.
        out = base / args.out
        dashboard.write(orch.ledger, orch.reg, out, base / args.db,
                        base / args.decisions_dir, base / args.items_dir)
        print(f"wrote {out}")
        return 0

    if args.cmd == "serve":
        from . import dashboard
        out = base / args.out
        updated = orch.collect()
        dashboard.write(orch.ledger, orch.reg, out, base / args.db,
                        base / args.decisions_dir, base / args.items_dir)
        print(f"serve: collected={len(updated)} "
              f"dashboard={out} (coexistence — no AI dispatch)")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
