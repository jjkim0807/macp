"""Queue-view registration and vault upkeep.

`scan-queue` registers open `worker_mode: auto` tasks in `Worker/queue.json`,
the derived view the dashboard and the monitor read; the todo-sync daemon
calls `scan_queue()` on every change it detects. `maintenance` is the upkeep
tick: vault sync, log rotation, engine and browser checkout pulls, daemon
restarts, the silence and starvation alerts, the disk prune and the embedding
tick. Tasks are executed by the orchestrator and its runners
(todo_system/orchestrator), which also use this module's frontmatter parser,
queue I/O, heartbeats and notifier.

Stdlib only. Does NOT modify `todo_system/cli.py` — frontmatter parsing
is duplicated here intentionally so worker fields can evolve without
touching the main CLI.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import hashlib

from . import browser_watch
from . import i18n
from . import notify_format
from . import maintenance_disk
from . import maintenance_embed
from . import not_before as nb_gate
from . import ops_alerts
from . import paths
from . import unit_health
from .frontmatter_lists import parse_inline_list
from .notify_format import compose_alert
from .orchestrator import stages as _stages
from .orchestrator.statuses import is_closed
from .orchestrator import worktree_sweep as _worktree_sweep
from .vault_git_lock import vault_git_lock
from todo_system import daemonctl

# Two roots, split the way orchestrator/human.py and stages.py split theirs.
# _ENGINE_ROOT comes from paths.engine_root() — the repo root in a development
# checkout, todo_system/_engine in an installed wheel — and is immune to
# MACP_VAULT_ROOT: it anchors the files that ship with the engine —
# scripts/notify_send.sh and scripts/health_report.py (the stage prompts are
# orchestrator.stages.COMMANDS_DIR, inside the package). ROOT
# resolves through the vault resolver so vault data (Todo/, Worker/, logs/) is
# read from a redirected vault. Its start= anchor is paths.vault_search_start():
# the engine root in a checkout — byte-identical to _ENGINE_ROOT when the env is
# unset (the live config) — and None in an installed wheel, where the resolver
# falls back to the cwd-upward search instead of anchoring on site-packages.
# Looking health_report up under ROOT made restart_stale_daemons() a silent
# no-op in a split install (Notes/macp-public-split-inventory.md §11.8 c-1).
_ENGINE_ROOT = paths.engine_root()
ROOT = paths.vault_root(start=paths.vault_search_start())
TODO_DIR = ROOT / "Todo"
ITEMS_DIR = TODO_DIR / "items"
WORKER_DIR = ROOT / "Worker"

QUEUE_PATH = WORKER_DIR / "queue.json"
PLANNER_STATE_PATH = WORKER_DIR / "planner_state.json"

# Per-unit outcome state (todo_system/unit_health.py): maintenance records each
# tick here under MAINTENANCE_UNIT and pages on any unit's failure streak.
UNIT_HEALTH_DIR = ROOT / unit_health.STATE_DIR_REL
MAINTENANCE_UNIT = "macp-maintenance"

# todo-sync tick heartbeat: written by cli.cmd_daemon around each tick's real
# work, read by _todo_sync_idle. Present-and-fresh = a sync is mid-write;
# absent = the daemon is between ticks and safe to kickstart. This is the fix
# _todo_sync_idle's 2026-08-18 note prescribed — the process tree carries no
# usable signal (the uv wrapper's python child is permanently resident), so the
# tick itself has to say when it is working.
TODO_SYNC_HEARTBEAT_PATH = WORKER_DIR / "todo_sync_heartbeat"
# A tick is seconds of sqlite/file writes. A heartbeat older than this is a
# corpse from a tick that died mid-write (daemon killed, exception), not work.
# Without this cutoff a single crash would leave the gate reading "busy"
# forever — the constant-False defect rebuilt from another road.
TODO_SYNC_HEARTBEAT_STALE_S = 10 * 60


def todo_sync_heartbeat_start() -> None:
    """Mark a todo-sync tick as in-flight.

    Failure is deliberately silent: a heartbeat that cannot be written must not
    stop the sync itself. The cost is one wrong 'idle' reading (absent file),
    which the restart path tolerates — kickstart between ticks is exactly the
    safe case, and mid-tick kills need the file to exist to be prevented at all.
    """
    try:
        TODO_SYNC_HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        TODO_SYNC_HEARTBEAT_PATH.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def todo_sync_heartbeat_clear() -> None:
    try:
        TODO_SYNC_HEARTBEAT_PATH.unlink(missing_ok=True)
    except OSError:
        pass


# Runner tick heartbeat: written by orchestrator.runner around each tick's real
# work and re-touched at the top of every pipeline stage, read by _runner_idle.
# Present-and-fresh = a stage is executing; absent = the runner is standing by
# and safe to kickstart. Same shape as the todo-sync heartbeat above, for the
# same reason: the ledger cannot answer this question. A `dispatched` row is an
# assignment, not a running stage: on 2026-08-21 (moksori-2) one sat untouched
# for DAYS with nothing running while the usage guard held.
RUNNER_HEARTBEAT_PATH = WORKER_DIR / "_state" / "runner_heartbeat"
# A todo-sync tick is seconds; a runner tick is a five-stage pipeline, so the
# cutoff cannot be "how long a tick takes". It is instead the hard bound between
# two consecutive touches: the runner re-touches this file per stage, and one
# stage cannot outlive its subprocess.run timeout. That timeout is no longer a
# flat 3600 — a heavy task's stage runs up to stages.MAX_STAGE_TIMEOUT (10800s
# since 2026-10-18; 5400 before), so the cutoff is 1.5x THAT bound (270min).
# 1.5x absorbs scheduling slop while
# still disarming a corpse — with no cutoff a single crash would freeze the gate
# at "busy" forever, rebuilding the constant-False defect from another road.
# INVARIANT (pinned by test, since stages.py is not imported here to avoid a
# cycle): stages.MAX_STAGE_TIMEOUT + stages.REAP_MARGIN < this value.
RUNNER_HEARTBEAT_STALE_S = 270 * 60


def runner_heartbeat_start() -> None:
    """Mark a runner tick (one task's pipeline) as in-flight.

    Called again at the top of each stage so the freshness window stays bounded
    by one stage timeout instead of by the whole pipeline. Failure is silent for
    the same reason as todo_sync_heartbeat_start: a heartbeat that cannot be
    written must not stop the work it only describes. The cost is one wrong
    'idle' reading, and the live `claude -p` co-signal still covers the stage.
    """
    try:
        RUNNER_HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        RUNNER_HEARTBEAT_PATH.write_text(str(time.time()), encoding="utf-8")
    except OSError:
        pass


def runner_heartbeat_clear() -> None:
    try:
        RUNNER_HEARTBEAT_PATH.unlink(missing_ok=True)
    except OSError:
        pass


# Default per-stage tool whitelists (used when the task does not override).
#
# The values live in orchestrator.stages.STAGE_TOOLS and are aliased here; this
# module no longer spells them out. The names stay because
# WorkerTask.allowed_tools_* reads them by these names.
#
# Two hand-maintained copies is what this replaces, and they had drifted: by
# 2026-08-24 the verify whitelist here was missing all ten Step 5b fallback
# runners and implement was missing pnpm/node/npx — every one of them added to
# stages.py alone, because nothing tied the lists together.
#
# Importing stages keeps this module's stdlib-only contract — stages is
# stdlib-only too — and adds no cycle: orchestrator/__init__ is a docstring with
# no imports, and orchestrator/runner.py, the one module that pulls in both,
# already imports worker.
DEFAULT_IMPLEMENT_TOOLS = _stages.STAGE_TOOLS["implement"]

# Pipeline shape per worker_mode.
# - auto: implement → verify → report (for code-change tasks)
# - delegate: single-stage 'delegate' (for research/update-the-task-file tasks)
STAGES_AUTO = ("implement", "verify", "report")
STAGES_DELEGATE = ("delegate",)
STAGES_DISCOVER = _stages.STAGES_DISCOVER
STAGES_BY_MODE = {
    "auto": STAGES_AUTO,
    "delegate": STAGES_DELEGATE,
    "discover": STAGES_DISCOVER,
}

# Tool patterns that must NEVER be in any stage's allowed_tools whitelist.
# Substring match against the user-supplied allowed_tools string.
FORBIDDEN_TOOL_SUBSTRINGS = (
    "Bash(rm",
    "Bash(sudo",
    # No trailing space. These two carried one until 2026-08-05, which meant they
    # matched `Bash(curl -X …)` — a spelling nobody writes — and missed
    # `Bash(curl:*)`, the colon form the vault's own tasks use. Eleven tasks
    # granted exactly that and validated clean, so the guard was blocking the
    # wrong dialect. The sibling entries never had the space and were always
    # correct, which is why this stayed invisible.
    "Bash(curl",        # arbitrary curl can exfiltrate secrets
    "Bash(scp",
    "Bash(ssh",         # ssh to other hosts
    "Bash(git push --force",
    "Bash(git push -f",
    "Bash(* --no-verify",
)

# auto_merge defaults to TRUE (opt out per task with `auto_merge: false`).
# When true, the Report stage merges (`gh pr merge --squash --delete-branch`)
# once verify.md says `overall_status: pass` — Verify ran the project's own
# checks locally. GitHub Actions is not used (2026-09-16, every project), so
# there are no PR checks to wait for unless the task opts in with `ci: actions`.
# When false, Report leaves a ready PR open for human review.
AUTO_MERGE_TRUTHY = ("true", "1", "yes", "on")

# Heuristic dispatcher: keywords that indicate human-only steps (skip task).
# Korean-first since the vault is primarily Korean.
HUMAN_INTERVENTION_KEYWORDS = (
    "전화", "통화", "팩스",
    "방문", "면담", "출석", "내방",
    "본인", "사용자가", "내가 ",
    "결제", "구매", "납부",
    "결정", "선택", "고민",
    "면접", "지원서 작성",
    "서명", "날인", "인감",
    "제출", "발급",
    "신청서", "신청 ",
)
# Keywords that indicate research/desk work that an AI agent can do alone.
AUTONOMOUS_KEYWORDS = (
    "조사", "탐색", "비교", "분석", "정리", "리스트업",
    "추천", "요약", "검색", "후보", "스캔", "벤치마크",
    "문서화", "초안", "리서치",
)


# ---------------------------------------------------------------------------
# Planner state & hash utilities
# ---------------------------------------------------------------------------


def compute_todo_state_hash(queue: dict[str, Any] | None = None) -> str:
    """Compute a hash reflecting current state of Todo/items/** and queue.json.

    Used for planner exhausted backoff: if todo state hasn't changed since the
    last planner invocation, skip re-invoke to save tokens.

    The hash includes:
    - For each .md file in Todo/items/: mtime + first 500 chars
    - queue.json runs list (serialized)

    Args:
        queue: pre-fetched queue dict to reuse (avoids a redundant queue read
            when the caller already has one). Fetches fresh if not given.
    """
    h = hashlib.sha256()

    # Hash todo files (flat items/ layout, tags-based classification)
    if ITEMS_DIR.exists():
        for path in sorted(ITEMS_DIR.glob("*.md")):
            try:
                stat = path.stat()
                content = path.read_text(encoding="utf-8")[:500]
                h.update(f"{path.name}:{stat.st_mtime_ns}:{content}".encode("utf-8"))
            except OSError:
                continue

    # Hash queue runs
    if queue is None:
        queue = load_queue()
    h.update(json.dumps(queue.get("runs", []), sort_keys=True).encode("utf-8"))

    return h.hexdigest()[:16]


def load_planner_state() -> dict[str, Any]:
    """Load planner state (current verdict/hash/last_run).

    Reads Worker/planner_state.json. Returns {} if missing/invalid.
    """
    if not PLANNER_STATE_PATH.exists():
        return {}
    try:
        return json.loads(PLANNER_STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_planner_state(verdict: str, queue: dict[str, Any] | None = None) -> None:
    """Save planner state with current hash, timestamp, and verdict.

    Writes Worker/planner_state.json.

    Args:
        queue: pre-fetched queue dict to reuse (see compute_todo_state_hash).
    """
    todo_state_hash = compute_todo_state_hash(queue=queue)
    last_run = now_iso()

    state = {
        "todo_state_hash": todo_state_hash,
        "last_run": last_run,
        "verdict": verdict,
    }
    PLANNER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLANNER_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# frontmatter parsing (stdlib only; mirrors style of todo_system/cli.py)
# ---------------------------------------------------------------------------


def parse_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Return (frontmatter dict, body). Lists are returned as list[str].

    Intentionally duplicated from cli.py to avoid a tight coupling; this
    parser additionally recognises the worker-specific fields.
    """
    if not content.startswith("---\n"):
        return {}, content

    parts = content.split("\n---\n", 1)
    if len(parts) != 2:
        return {}, content

    fm_raw, body = parts
    fm_lines = fm_raw.splitlines()[1:]
    result: dict[str, Any] = {}
    idx = 0
    while idx < len(fm_lines):
        line = fm_lines[idx]
        if not line.strip():
            idx += 1
            continue
        if ":" not in line:
            idx += 1
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value == "":
            items: list[str] = []
            idx += 1
            while idx < len(fm_lines):
                sub = fm_lines[idx]
                if sub.strip().startswith("- "):
                    items.append(sub.strip()[2:].strip().strip('"').strip("'"))
                    idx += 1
                    continue
                break
            result[key] = items
            continue
        inline = parse_inline_list(value)
        if inline is not None:
            result[key] = inline
            idx += 1
            continue
        value = value.strip().strip('"').strip("'")
        result[key] = value
        idx += 1

    return result, body


# ---------------------------------------------------------------------------
# Task discovery
# ---------------------------------------------------------------------------


@dataclass
class WorkerTask:
    slug: str
    path: Path  # absolute
    rel_path: str  # relative to ROOT
    frontmatter: dict[str, Any]

    @property
    def worker_mode(self) -> str:
        return str(self.frontmatter.get("worker_mode", "off")).lower()

    @property
    def status(self) -> str:
        return str(self.frontmatter.get("status", "open")).lower()

    @property
    def max_turns(self) -> int | None:
        """Explicit per-task turn budget, or None to use the per-stage default."""
        raw = self.frontmatter.get("max_turns")
        if raw is None:
            return None
        try:
            return int(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    def _resolve_allowed_tools(self, default: str) -> str:
        raw = self.frontmatter.get("allowed_tools")
        if isinstance(raw, str) and raw.strip():
            return raw.replace(",", " ").strip()
        if raw is not None:
            # A YAML list is the common mistake and it is otherwise invisible:
            # the task silently runs without whatever it listed (gh, gcloud,
            # gradlew...) and dies later on a permissions error. Say so here.
            print(
                f"[warn] {self.slug}: allowed_tools is {type(raw).__name__}, not str — "
                f"ignoring it and falling back to '{default}'. "
                "Quote it as a comma-separated string; see `todo validate`.",
                flush=True,
            )
        return default

    @property
    def allowed_tools_implement(self) -> str:
        return self._resolve_allowed_tools(DEFAULT_IMPLEMENT_TOOLS)

    @property
    def delegate_opt_out(self) -> bool:
        """frontmatter `delegate: false` blocks dispatcher auto-pickup."""
        raw = self.frontmatter.get("delegate")
        if raw is None:
            return False
        return str(raw).strip().lower() in ("false", "0", "no", "off")

    @property
    def is_parent(self) -> bool:
        raw = self.frontmatter.get("is_parent")
        return str(raw).strip().lower() == "true" if raw is not None else False

    def matches_human_intervention(self) -> bool:
        """True if task text suggests steps requiring the human user."""
        text = self._search_text()
        return any(kw in text for kw in HUMAN_INTERVENTION_KEYWORDS)

    def matches_autonomous(self) -> bool:
        """True if task text suggests AI-doable desk research/update work."""
        text = self._search_text()
        return any(kw in text for kw in AUTONOMOUS_KEYWORDS)

    def _search_text(self) -> str:
        """Concatenated frontmatter fields used by the dispatcher heuristic."""
        parts: list[str] = []
        for key in ("title", "outcome", "next_action", "if_then"):
            v = self.frontmatter.get(key)
            if isinstance(v, str):
                parts.append(v)
        tags = self.frontmatter.get("tags")
        if isinstance(tags, list):
            parts.extend(str(t) for t in tags)
        return "  ".join(parts)

    @property
    def worker_branch(self) -> str:
        raw = self.frontmatter.get("worker_branch")
        if isinstance(raw, str) and raw.strip() and "<slug>" not in raw:
            return raw.strip()
        return f"worker/{self.slug}"

    @property
    def repo(self) -> str | None:
        """Optional external git repo URL. M4-a returns None for all tasks.

        If set, worker should clone repo to working_dir and run pipeline there.
        Stub: parsed but execution still vault-only until M4-c lands.
        """
        raw = self.frontmatter.get("repo")
        if isinstance(raw, str) and raw.strip() and raw.strip() != "-":
            return raw.strip()
        return None

    @property
    def working_dir(self) -> str | None:
        """Path where external repo is checked out (M4-c).

        Stub: parsed but unused in M4-a; execution still vault-only.
        """
        raw = self.frontmatter.get("working_dir")
        if isinstance(raw, str) and raw.strip() and raw.strip() != "-":
            return raw.strip()
        return None

    @property
    def is_external_repo(self) -> bool:
        return self.repo is not None

    @property
    def auto_merge(self) -> bool:
        """When True, Report stage waits for CI green then `gh pr merge`.

        Default is TRUE and should stay that way for nearly every task: the worker
        auto-merges PRs once required CI checks pass. A per-task frontmatter
        `auto_merge: false` is DEPRECATED (the orchestrator's injected value is
        authoritative and defaults true). To genuinely require human review before
        merge — reserve this for the rare, unavoidable case (irreversible / prod)
        — set `worker_mode: review`, which the orchestrator honors and surfaces
        the ready PR for approval.
        """
        raw = str(self.frontmatter.get("auto_merge", "true")).strip().lower()
        return raw in AUTO_MERGE_TRUTHY

    @property
    def title(self) -> str:
        # Best-effort: first '# ' heading in body, else slug.
        try:
            content = self.path.read_text(encoding="utf-8")
        except OSError:
            return self.slug
        _, body = parse_frontmatter(content)
        for line in body.splitlines():
            if line.startswith("# "):
                return line[2:].strip()
        return self.slug


def iter_worker_tasks_vault() -> Iterable[WorkerTask]:
    """Walk Todo/items/*.md and yield WorkerTask objects (flat layout)."""
    if not ITEMS_DIR.exists():
        return
    for path in sorted(ITEMS_DIR.glob("*.md")):
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm, _ = parse_frontmatter(content)
        yield WorkerTask(
            slug=path.stem,
            path=path,
            rel_path=str(path.relative_to(ROOT)),
            frontmatter=fm,
        )


def iter_worker_tasks() -> Iterable[WorkerTask]:
    """Yield WorkerTask objects from the vault markdown files."""
    yield from iter_worker_tasks_vault()


# ---------------------------------------------------------------------------
# Queue I/O
# ---------------------------------------------------------------------------


QUEUE_LOCK_PATH = WORKER_DIR / "queue.lock"


@contextlib.contextmanager
def queue_lock() -> Iterator[None]:
    """Exclusive flock on Worker/queue.lock — guards queue.json mutations.

    The orchestrator's queue reconcile takes it around its load/modify/save.
    """
    QUEUE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(QUEUE_LOCK_PATH, "w") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def load_queue() -> dict[str, Any]:
    """Load the run queue.

    Reads Worker/queue.json verbatim.

    Return shape is always {"runs": [...]} so callers are unchanged.
    """
    if not QUEUE_PATH.exists():
        return {"runs": []}
    try:
        return json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"runs": []}


def save_queue(queue: dict[str, Any]) -> None:
    """Persist the run queue.

    Writes Worker/queue.json verbatim.
    """
    QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    QUEUE_PATH.write_text(
        json.dumps(queue, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# Module constant (not recomputed per call) so tests can point every send at a
# recorder — or nowhere — with one monkeypatch (todo_system/conftest.py does the
# latter for the whole suite). Engine file, so _ENGINE_ROOT, not the vault.
NOTIFY_SEND_SCRIPT = _ENGINE_ROOT / "scripts" / "notify_send.sh"

# Notifications are an author-only opt-in. A channel is "configured" iff the
# vault holds the Slack secret — the one file scripts/notify_send.sh sends
# through. Without it, every send is a silent no-op after a single process-lifetime warning, so a
# bare checkout does not emit one WARN line per alert. This once-flag is
# module-level (reset by tests): the daemon is tick-per-process, so a disk
# marker would be wrong-scoped and would touch runtime files the tests block.
_notify_disabled_warned = False


def _notify_channel_configured() -> bool:
    """True iff a notification channel is set up in the vault. Mirrors
    scripts/notify_send.sh's own vault-dir precedence
    (``NOTIFY_VAULT_DIR`` → ``MACP_VAULT_ROOT`` → engine root) so the test seam's
    redirect is honoured, and its secret file (``.secrets/notify-slack.json``).
    Never raises — any OSError means "no channel"."""
    try:
        vault = Path(os.environ.get("NOTIFY_VAULT_DIR")
                     or os.environ.get("MACP_VAULT_ROOT")
                     or str(ROOT))
        return (vault / ".secrets" / "notify-slack.json").exists()
    except OSError:
        return False


def notify_send(message: str, link: str | None = None, *,
                 level: str | None = None, event_key: str | None = None) -> None:
    """Best-effort Slack notification. Never raises; failure is logged by the script.

    Calls scripts/notify_send.sh, which routes the noise tier and hands delivery
    to scripts/slack_send.py (Slack is the only channel); the script is itself
    non-fatal. We intentionally do not block the worker on notification failures. `link`, when
    given, is passed as the script's 2nd arg (the "Open" button target), so detail
    can live at a URL instead of being crammed into — and cut from — the text.

    `level` / `event_key` are the OPT-IN noise tiers (scripts/NOTIFY_ALERTS.md):
    both None — every pre-existing call — keeps today's immediate send without
    touching any routing state. digest/silent are handled in-process (no spawn);
    an immediate send with an event_key may be suppressed into the window's next
    delivery ("+N more"). Routing fails open to a plain send.

    Notifications themselves are an author-only opt-in: with no channel
    configured in the vault (no Slack secret) the send
    is a silent no-op after exactly one "notifications disabled" warning per
    process. The noise-tier routing above still runs first so a digest/silent
    entry is recorded even without a channel; only the immediate spawn is
    short-circuited. With a channel present, behaviour is byte-identical.
    """
    if level or event_key:
        try:
            verdict, final = notify_format.route(message, level=level, event_key=event_key)
        except Exception:
            verdict, final = "send", message
        if verdict != "send":
            return
        message = final if final is not None else message
    if not _notify_channel_configured():
        global _notify_disabled_warned
        if not _notify_disabled_warned:
            _notify_disabled_warned = True
            print("notifications disabled: no Slack secret in "
                  "<vault>/.secrets — suppressing sends for this process",
                  file=sys.stderr)
        return
    if not NOTIFY_SEND_SCRIPT.exists():
        return
    try:
        subprocess.run(
            ["bash", str(NOTIFY_SEND_SCRIPT), message] + ([link] if link else []),
            timeout=15,
            check=False,
            capture_output=True,
            env=notify_format.sender_env(ROOT),
        )
    except (OSError, subprocess.SubprocessError):
        pass


# -- Self-limiting composers for the worker's own Slack alerts ----------------
# Every worker alert leads with an emoji headline (what happened + what to do or
# "no action needed"); free-form detail (an English planner reason) rides as a
# word-clipped tail so nothing is blind-cut.
# All go through compose_alert → length is <= NOTIFY_TEXT_LIMIT by construction.

def _compose_dispatch_silence(pending_n: int, idle_h: float, threshold_h: float) -> str:
    return compose_alert(
        f"🤖⚠️ macp 정체: 대기 {pending_n}건인데 {idle_h:.1f}시간째 디스패치 없음 "
        f"(임계 {threshold_h:.0f}h, usage guard 아님) — 오케스트레이터/러너 확인이 필요합니다")


def _compose_starvation(since: str, why: str, parked_n: int) -> str:
    extra = f" (사람 대기 {parked_n}건)" if parked_n else ""
    return compose_alert(
        f"🤖💤 macp 유휴: 큐 비어있고 진행 0건 — 새 태스크를 넣어주세요{extra}",
        tail=f"플래너 exhausted({since}), 디스커버리 불가: {why}")


def _compose_daemon_restart_escalated(label: str, attempts: int) -> str:
    return compose_alert(
        f"🤖⚠️ macp 데몬 재기동 실패: {label} 이(가) {attempts}회 "
        f"재기동 후에도 구코드로 판정됩니다. 수동 확인 필요.")


def _compose_daemon_restart_deferred(label: str, stalled_s: float, deferrals: int) -> str:
    return compose_alert(
        f"🤖⚠️ macp 데몬 재기동 보류: {label} 이(가) {int(stalled_s // 3600)}시간 동안 "
        f"{deferrals}회 연속 '작업 중'으로 판정돼 재기동이 계속 연기됐습니다. "
        "구코드로 계속 도는 중이니 수동 확인 필요.")


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def make_run_id(slug: str) -> str:
    return dt.datetime.now().strftime("%Y%m%dT%H%M%S") + f"-{slug}"


# ---------------------------------------------------------------------------
# Stale worker worktree reporting (read-only)
# ---------------------------------------------------------------------------
def _default_worktree_parent() -> Path:
    """The clone root worktrees live under — ``MACP_WORKER_ROOT`` / the
    ``worker_root`` config key, default ``~/Worker``.

    A function, not a constant, so the knob is read per call. It also keeps the
    two sweeps below from touching the module-global ``paths``: both of them
    bind a LOCAL ``paths`` list, which would shadow the module and make a direct
    ``paths.worker_root()`` an unbound-local error.
    """
    return paths.worker_root()


# Live runs execute in a linked git worktree at `<paths.worker_root()>/wt-<slug>`
# so that a concurrent daemon `restore_main` cannot yank HEAD out from under a
# running stage. Nothing removes them once the PR merges, so they accumulate —
# 22 linked worktrees on this host when this was written. `reclaim_stale_worktrees`
# removes them on the todo-sync pass, and only when all four safety conditions
# hold: a worktree can hold the only copy of work that never made it into a commit.

WORKTREE_PREFIX = "wt-"
# Removals (and so detail lines) are capped so a 22-candidate host costs 6 log
# lines per todo-sync pass instead of 22 (same reasoning as the reconcile skip tally).
MAX_STALE_WORKTREE_ACTIONS = 5
# Bounds how many records are looked at: each one costs up to 4 git subprocesses
# (`status --porcelain`, `merge-base --is-ancestor`, `merge-tree --write-tree`,
# `rev-parse ^{tree}`).
MAX_SCANNED_WORKTREES = 50
# A count cap is not a runtime bound. 50 records x 4 subprocesses x the 10s
# per-call timeout is ~33 minutes, which swallows the todo-sync pass
# that runs it whole — and the `except Exception` below fails open on
# *failure*, never on *slowness*, so nothing else caps the wall clock.
#
# Not a hard ceiling: the deadline is read on loop *entry*, so the record already
# in flight can still spend 4x_GIT_TIMEOUT_S past it, on top of the two fixed
# calls made before the loop. Real worst case is ~70-90s, not 30s.
STALE_WORKTREE_BUDGET_S = 30
_GIT_TIMEOUT_S = 10
# `uv sync` resolves + links an environment; far slower than a git read, so it
# gets its own ceiling rather than the 10s git timeout.
_UV_SYNC_TIMEOUT_S = 300
# `npm ci` wipes and reinstalls node_modules — the same order of cost as uv sync.
_NPM_CI_TIMEOUT_S = 300
# Injection seam for the budget tests. Patching `time.monotonic` itself would not
# do: `subprocess.run(timeout=…)` reads the same function, so a fake clock turns
# real git calls into bogus `TimeoutExpired` that the fail-open path swallows,
# and the test goes vacuously green on an empty result.
_monotonic = time.monotonic
_TREE_OID_RE = re.compile(r"^[0-9a-f]{40}$")


def _parse_worktree_porcelain(text: str) -> list[dict[str, str]]:
    """Split `git worktree list --porcelain` output into one dict per worktree.

    Records are separated by a blank line. Every line is either `key value`
    (`worktree`, `HEAD`, `branch`) or a bare flag (`bare`, `detached`), and
    `locked` / `prunable` come either bare or with a trailing reason — which is
    kept as the value, so presence of the key is the test, never its truthiness.
    """
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    if current:
        records.append(current)
    return records


def _git_read(repo_root: Path, *args: str,
              timeout: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess:
    """Run one read-only git command against `repo_root`.

    `git -C <path>` rather than `cwd=` or `cd &&`: worker stages run behind a
    Bash whitelist that rejects `cd &&` and env-prefixed commands, so this is
    the form that stays runnable from inside a stage as well as from the daemon.
    """
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


# "uv sync pending" marker for the engine checkout. It lives in the vault's
# gitignored Worker/_state — never in the engine work tree, where an untracked
# file would make `status --porcelain` dirty and skip every later pull.
_ENGINE_SYNC_MARKER_NAME = "engine-uv-sync-pending"


def _engine_sync_marker(vault: Path) -> Path:
    return vault / "Worker" / "_state" / _ENGINE_SYNC_MARKER_NAME


# Consecutive skipped engine pulls (HEAD off main, a modified tracked file, or an
# untracked file an incoming commit would overwrite). A skip is silent by design,
# which is how the HQ engine sat 11 merged PRs behind for over a day (2026-11-26)
# with nothing turning red. The count lives beside the sync marker (vault
# Worker/_state, gitignored); the Nth consecutive skip opens one dashboard ops
# task, and the next pull that goes through clears the count and the task.
ENGINE_PULL_SKIP_ALERT_AFTER = 3
_ENGINE_PULL_SKIPS_NAME = "engine-pull-skips"
ENGINE_PULL_ALERT_KEY = "engine-pull-stalled"


def _engine_pull_skips_path(vault: Path) -> Path:
    return vault / "Worker" / "_state" / _ENGINE_PULL_SKIPS_NAME


def _bump_pull_skip_count(path: Path, label: str, why: str) -> int:
    """Print the one skip line, add one to the consecutive-skip count in ``path``
    (``"<count> <why>"``) and return the new count. Never raises: a state-file
    error prints one line and the in-memory count is still returned."""
    print(f"{label}: skip — {why}")
    try:
        count = int(path.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        count = 0
    count += 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{count} {why}\n", encoding="utf-8")
    except OSError as exc:
        print(f"{label}: 건너뜀 카운터 기록 실패 — {exc}")
    return count


def _clear_pull_skip_count(path: Path, label: str) -> bool:
    """Drop the skip count. True when there was one (so the caller resolves its
    alert); a missing file is one ``stat`` and False. Never raises."""
    if not path.exists():
        return False
    try:
        path.unlink()
    except OSError as exc:
        print(f"{label}: 건너뜀 카운터 삭제 실패 — {exc}")
    return True


def _engine_pull_skipped(vault: Path, engine: Path, why: str, alert_after: int) -> None:
    """Record one skipped pull; on exactly the ``alert_after``-th in a row, open
    the dashboard ops task. Never raises (a state-file error prints one line)."""
    count = _bump_pull_skip_count(_engine_pull_skips_path(vault), "engine-pull", why)
    if count != alert_after:
        return
    print(f"engine-pull: {count}회 연속 건너뜀 — 대시보드 경보")
    ops_alerts.open_alert(
        ENGINE_PULL_ALERT_KEY,
        f"엔진 자동 갱신이 {count}회 연속 건너뛰어짐 ({why})",
        [
            f"엔진 체크아웃({engine})에서 `git status`·`git branch --show-current`로 원인을 확인한다",
            "main이 아니면 main으로 돌리고, 수정된 추적 파일·겹치는 추적 안 되는 파일을 치운다",
            "다음 maintenance 틱에서 `engine-pull: pulled …`가 찍히면 이 태스크가 자동으로 닫힌다",
        ],
    )


def _engine_pull_went_through(vault: Path) -> None:
    """A pull succeeded: drop the skip count and close the ops task if one was
    opened. A no-op stat when nothing was skipped. Never raises."""
    if _clear_pull_skip_count(_engine_pull_skips_path(vault), "engine-pull"):
        ops_alerts.resolve_alert(ENGINE_PULL_ALERT_KEY, "엔진 자동 갱신 재개")


def _untracked_overlap(untracked: list[str], incoming: list[str]) -> list[str]:
    """Untracked paths an incoming change would write over: the same path, or one
    is a directory prefix of the other (an incoming file where an untracked
    directory sits, or the reverse)."""
    hits = []
    for u in untracked:
        u_dir = u.rstrip("/")
        for i in incoming:
            if i == u_dir or i.startswith(u_dir + "/") or u_dir.startswith(i + "/"):
                hits.append(u)
                break
    return hits


# Orphan `.git/index.lock` (2026-12-08). A git killed mid-write leaves its
# 0-byte index.lock behind, and every later command that writes the index —
# `pull --ff-only`, `merge --ff-only` — refuses with "File exists". The HQ
# macp-browser checkout carried one from 11-28 00:58 to 12-08: 2554 maintenance
# ticks failed on "browser-pull: ff-only pull 실패 (로컬 커밋?)", the checkout fell
# two merged PRs behind, and nothing paged. `status` and `fetch` do not need the
# lock, so the pull is the first step that fails; that is where it is healed.
# Read at call time so tests can shrink it.
STALE_INDEX_LOCK_AGE_S = 3600
# Where _git_running_in looks for processes. A test seam; Linux only — a host
# without it answers "cannot tell" and the lock is left alone.
PROC_DIR = Path("/proc")


def _checkout_git_dir(checkout: Path) -> Path | None:
    """The checkout's git dir without spawning git: ``.git`` itself, or the
    ``gitdir:`` a linked worktree's ``.git`` file names. None when neither."""
    dot = checkout / ".git"
    if dot.is_dir():
        return dot
    try:
        text = dot.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = checkout / gitdir
    return gitdir if gitdir.is_dir() else None


def _git_running_in(checkout: Path) -> bool | None:
    """Whether a git process is working in ``checkout`` right now.

    A process counts when its argv[0] is ``git`` or a ``git-*`` helper and its
    cwd is inside the checkout, or its argv has ``-C <dir>`` with ``<dir>``
    inside it. True / False, or None when there is no process table to read
    (no ``/proc``) — the caller must then leave the lock alone. A process whose
    cwd cannot be read (another user's) is judged by its argv alone.
    """
    try:
        pids = [e for e in PROC_DIR.iterdir() if e.name.isdigit()]
    except OSError:
        return None
    if not pids:
        return None
    target = os.path.realpath(checkout)

    def inside(path: str) -> bool:
        real = os.path.realpath(path)
        return real == target or real.startswith(target + os.sep)

    for entry in pids:
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        if not argv:
            continue
        exe = os.path.basename(argv[0])
        if exe != "git" and not exe.startswith("git-"):
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            cwd = None
        if cwd is not None and inside(cwd):
            return True
        for i, arg in enumerate(argv[:-1]):
            if arg == "-C":
                path = argv[i + 1]
                if not os.path.isabs(path):
                    if cwd is None:
                        continue
                    path = os.path.join(cwd, path)
                if inside(path):
                    return True
    return False


def heal_stale_index_lock(checkout: Path, *, label: str, now: float | None = None) -> bool:
    """Delete an orphaned ``index.lock`` in ``checkout``'s git dir.

    Deleted only when it is older than :data:`STALE_INDEX_LOCK_AGE_S` AND no
    git process works in the checkout (:func:`_git_running_in`); a young lock or
    a running git is someone's live write and stays, with one line saying why.
    Returns True when the lock is gone now (deleted here, or vanished while we
    looked) so the caller retries its command; False when there was none or it
    stays. Never raises.
    """
    try:
        gitdir = _checkout_git_dir(checkout)
        if gitdir is None:
            return False
        lock = gitdir / "index.lock"
        try:
            mtime = lock.stat().st_mtime
        except OSError:
            return False
        age = (time.time() if now is None else now) - mtime
        if age < STALE_INDEX_LOCK_AGE_S:
            print(i18n.t("lock_heal.young", label=label, minutes=int(age // 60)))
            return False
        running = _git_running_in(checkout)
        if running is None:
            print(i18n.t("lock_heal.git_unknown", label=label))
            return False
        if running:
            print(i18n.t("lock_heal.git_running", label=label))
            return False
        try:
            lock.unlink()
        except FileNotFoundError:
            return True
        print(i18n.t("lock_heal.deleted", label=label, hours=f"{age / 3600:.1f}",
                     lock=lock))
        return True
    except Exception as exc:  # noqa: BLE001 - the heal must never break the tick
        print(i18n.t("lock_heal.failed", label=label, exc=exc))
        return False


def _pull_with_lock_heal(pull: Callable[[], subprocess.CompletedProcess],
                         checkout: Path, label: str) -> bool:
    """Run ``pull``; when it fails and an orphaned index.lock was the reason it
    could be, heal it (:func:`heal_stale_index_lock`) and run ``pull`` once more.
    True when a run succeeded."""
    if pull().returncode == 0:
        return True
    if not heal_stale_index_lock(checkout, label=label):
        return False
    return pull().returncode == 0


def pull_engine_checkout(
    *,
    engine: Path | None = None,
    vault: Path | None = None,
    run: Callable = subprocess.run,
    skip_alert_after: int = ENGINE_PULL_SKIP_ALERT_AFTER,
) -> list[str]:
    """Best-effort ff-only pull of a *separate* engine checkout, inside the tick.

    When the engine runs from an installed layout — ``engine_root()`` is a git
    checkout (``~/Projects/macp``) distinct from the vault — a self-improvement
    PR merged into macp never reaches the resident HQ daemons unless that
    checkout is pulled. This ports the temporary ``ops/macp_engine_pull.sh``
    wiring into the maintenance tick so it runs right before
    :func:`restart_stale_daemons`: new code lands in the checkout and the same
    tick kickstarts the daemons onto it.

    Safety mirrors the ops script: no pull when HEAD is not ``main`` or a
    *tracked* file is modified (excluding ``Worker/`` scratch), and
    ``--ff-only`` so a local commit fails loudly and retries next tick rather
    than merging/rebasing. A dependency change (``pyproject.toml`` /
    ``uv.lock``) triggers ``uv sync``.

    Untracked files do not make the checkout dirty (``--untracked-files=no``): a
    fast-forward never touches them, and counting them let one stray runtime log
    (``logs/ alert-state files``) stall every pull for over a day (2026-11-26). The one case
    they matter — an incoming commit adds a path an untracked file occupies, which
    ``git pull`` would refuse — is checked after the fetch and skipped like a
    dirty tree. Every skip is counted; ``skip_alert_after`` consecutive skips
    (default :data:`ENGINE_PULL_SKIP_ALERT_AFTER`) open one dashboard ops task
    (:mod:`todo_system.ops_alerts`), and the next pull that goes through closes it.

    A ``uv sync`` that exits non-zero, times out or finds no ``uv`` leaves a
    "sync pending" marker (``vault/Worker/_state/engine-uv-sync-pending``).
    Without it the next tick would see ``before == after`` and never resync, so
    the daemons would run new code against the old environment. While the
    marker exists, every tick whose fetch + pull succeed runs ``uv sync`` again —
    even when the pull moved nothing, and without the dependency diff — until a
    sync succeeds and clears it. The HEAD/dirty skips and fetch/pull failures
    keep the marker as is. A tick with no marker and no new commit stays a
    no-op with no diff and no ``uv`` call. :func:`restart_stale_daemons` is not
    gated on the marker; the guarantee is the next-tick resync. Marker I/O
    errors print one line and never kill the tick.

    No-op (empty list) for the combined layout (``engine == vault``), a wheel
    install, or any non-checkout — anything without an ``engine/.git``.

    Returns the list of failure reasons: empty when nothing went wrong
    (including every skip / no-op), non-empty only when a git/uv command exited
    non-zero. The caller raises the tick rc on a non-empty list; subprocess
    failures do not raise, so a return value — not try/except alone — is what
    signals them.

    ``engine`` / ``vault`` / ``run`` are test seams; runtime calls pass nothing.
    """
    engine = Path(engine) if engine else paths.engine_root()
    vault = Path(vault) if vault else ROOT
    if engine == vault or not (engine / ".git").exists():
        return []

    def _git(*args: str) -> subprocess.CompletedProcess:
        return run(
            ["git", "-C", str(engine), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_S,
        )

    if _git("branch", "--show-current").stdout.strip() != "main":
        _engine_pull_skipped(vault, engine, "HEAD가 main이 아님", skip_alert_after)
        return []
    if _git("status", "--porcelain", "--untracked-files=no",
            "--", ".", ":!Worker").stdout.strip():
        _engine_pull_skipped(vault, engine, "체크아웃 dirty (추적 파일 수정)", skip_alert_after)
        return []

    before = _git("rev-parse", "--short", "HEAD").stdout.strip()
    if _git("fetch", "origin", "main").returncode != 0:
        return ["engine-pull: fetch 실패"]
    untracked = _git("ls-files", "--others", "--exclude-standard", "--directory",
                     "--", ".", ":!Worker").stdout.split("\n")
    untracked = [u for u in untracked if u.strip()]
    if untracked:
        incoming = _git("diff", "--name-only", "HEAD", "FETCH_HEAD")
        if incoming.returncode == 0:
            hits = _untracked_overlap(untracked, [p for p in incoming.stdout.split("\n") if p])
            if hits:
                shown = ", ".join(hits[:3]) + (" …" if len(hits) > 3 else "")
                _engine_pull_skipped(
                    vault, engine, f"추적 안 되는 파일이 들어올 커밋과 겹침 ({shown})",
                    skip_alert_after)
                return []
    if not _pull_with_lock_heal(lambda: _git("pull", "--ff-only", "origin", "main"),
                                engine, "engine-pull"):
        return [f"engine-pull: {i18n.t('pull.ff_only_failed')}"]
    _engine_pull_went_through(vault)
    after = _git("rev-parse", "--short", "HEAD").stdout.strip()
    marker = _engine_sync_marker(vault)
    pending = marker.exists()
    if before == after and not pending:
        return []

    # `diff --quiet` exits 0 when pyproject/uv.lock are unchanged, 1 when they
    # differ — only then does the environment need resyncing (unless an earlier
    # sync is still pending, which needs one regardless of this pull's diff).
    if not pending and _git(
        "diff", "--quiet", before, after, "--", "pyproject.toml", "uv.lock"
    ).returncode == 0:
        print(f"engine-pull: pulled {before} -> {after}")
        return []
    try:
        rc = run(
            ["uv", "sync", "-q"],
            cwd=str(engine),
            capture_output=True,
            text=True,
            check=False,
            timeout=_UV_SYNC_TIMEOUT_S,
        ).returncode
    except subprocess.TimeoutExpired:
        reason = "engine-pull: uv sync 타임아웃"
    except FileNotFoundError:
        reason = "engine-pull: uv sync 실패 — uv 없음"
    else:
        reason = None if rc == 0 else "engine-pull: uv sync 실패"

    if reason:
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {reason}\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"engine-pull: 보류 마커 기록 실패 — {exc}")
        return [reason]
    try:
        marker.unlink(missing_ok=True)
    except OSError as exc:
        print(f"engine-pull: 보류 마커 삭제 실패 — {exc}")
    if before != after:
        print(f"engine-pull: pulled {before} -> {after} + uv sync")
    else:
        print("engine-pull: 보류된 uv sync 재시도 성공")
    return []


# Service checkouts: sibling repos a timer runs *in place* (a mail sorter, a
# bot), listed in MACP_SERVICE_CHECKOUTS (os.pathsep-separated, so ``:`` on
# Linux/macOS; default empty = off). Nothing else pulled them, so merged PRs sat
# unrun on the host for days. Each one gets the engine-pull treatment: ff-only,
# skipped when unsafe, and the same consecutive-skip alert.
SERVICE_CHECKOUTS_ENV = "MACP_SERVICE_CHECKOUTS"
_SERVICE_PULL_SKIPS_DIR = "service-pull-skips"
SERVICE_PULL_ALERT_PREFIX = "service-pull-stalled"


def service_checkouts_from_env() -> list[Path]:
    """The configured service checkouts, ``~`` expanded, blanks and repeats
    dropped, in the configured order. Unset / empty → ``[]``."""
    out: list[Path] = []
    for part in os.environ.get(SERVICE_CHECKOUTS_ENV, "").split(os.pathsep):
        part = part.strip()
        if not part:
            continue
        p = Path(part).expanduser()
        if p not in out:
            out.append(p)
    return out


def _service_name(checkout: Path) -> str:
    """Filename/key-safe name of a checkout: its directory name, lowercased,
    non ``[a-z0-9-]`` → ``-``. Two checkouts with the same directory name share
    one streak and one alert — name them apart if that matters."""
    s = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]+", "-", checkout.name.lower())).strip("-")
    return s or "checkout"


def _service_pull_skips_path(vault: Path, name: str) -> Path:
    return vault / "Worker" / "_state" / _SERVICE_PULL_SKIPS_DIR / name


def _service_pull_skipped(vault: Path, checkout: Path, name: str, why: str,
                          alert_after: int, notify: Callable) -> None:
    """One skip of one service checkout. On exactly the ``alert_after``-th in a
    row: the engine-pull ops task (one per checkout) plus one Slack page. Never
    raises."""
    label = f"service-pull: {name}"
    count = _bump_pull_skip_count(_service_pull_skips_path(vault, name), label, why)
    if count != alert_after:
        return
    print(f"{label}: {count}회 연속 건너뜀 — 경보")
    title = f"서비스 체크아웃 {name} 자동 갱신이 {count}회 연속 건너뛰어짐 ({why})"
    ops_alerts.open_alert(
        f"{SERVICE_PULL_ALERT_PREFIX}-{name}",
        title,
        [
            f"체크아웃({checkout})에서 `git status`·`git branch --show-current`·"
            "`git log origin/main..HEAD`로 원인을 확인한다",
            "main이 아니면 main으로 돌리고, 수정된 추적 파일·로컬 커밋·겹치는 추적 안 되는 파일을 치운다",
            f"다음 maintenance 틱에서 `{label}: pulled …`나 무음 통과가 되면 이 태스크가 자동으로 닫힌다",
        ],
    )
    try:
        notify(compose_alert(f"⚠️ macp: {title} — 체크아웃 확인이 필요합니다"))
    except Exception as exc:  # noqa: BLE001 - a page must never break the tick
        print(f"{label}: 경보 전송 실패 — {exc}")


def _service_pull_went_through(vault: Path, name: str) -> None:
    if _clear_pull_skip_count(_service_pull_skips_path(vault, name), f"service-pull: {name}"):
        ops_alerts.resolve_alert(f"{SERVICE_PULL_ALERT_PREFIX}-{name}", "서비스 체크아웃 자동 갱신 재개")


def _pull_one_service_checkout(checkout: Path, *, vault: Path, run: Callable,
                               notify: Callable, skip_alert_after: int) -> list[str]:
    name = _service_name(checkout)

    def skip(why: str) -> list[str]:
        _service_pull_skipped(vault, checkout, name, why, skip_alert_after, notify)
        return []

    if not (checkout / ".git").exists():
        return skip("git 체크아웃이 아님 (경로 없음?)")

    def _git(*args: str) -> subprocess.CompletedProcess:
        return run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_S,
        )

    try:
        if _git("branch", "--show-current").stdout.strip() != "main":
            return skip("HEAD가 main이 아님")
        if _git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            return skip("체크아웃 dirty (추적 파일 수정)")
        before = _git("rev-parse", "--short", "HEAD").stdout.strip()
        if _git("fetch", "origin", "main").returncode != 0:
            return [f"service-pull: {name} fetch 실패"]
        # rc 0: HEAD is FETCH_HEAD or behind it (fast-forwardable); rc 1: a local
        # commit origin does not have — diverged, which ff-only would refuse.
        ancestor = _git("merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD").returncode
        if ancestor == 1:
            return skip("origin/main과 갈라짐 (로컬 커밋)")
        if ancestor != 0:
            return [f"service-pull: {name} merge-base 실패"]
        untracked = [u for u in _git("ls-files", "--others", "--exclude-standard",
                                     "--directory").stdout.split("\n") if u.strip()]
        if untracked:
            incoming = _git("diff", "--name-only", "HEAD", "FETCH_HEAD")
            if incoming.returncode == 0:
                hits = _untracked_overlap(untracked, [p for p in incoming.stdout.split("\n") if p])
                if hits:
                    shown = ", ".join(hits[:3]) + (" …" if len(hits) > 3 else "")
                    return skip(f"추적 안 되는 파일이 들어올 커밋과 겹침 ({shown})")
        if not _pull_with_lock_heal(lambda: _git("merge", "--ff-only", "FETCH_HEAD"),
                                    checkout, f"service-pull: {name}"):
            return [f"service-pull: {name} ff-only merge 실패"]
        after = _git("rev-parse", "--short", "HEAD").stdout.strip()
    except subprocess.TimeoutExpired:
        return [f"service-pull: {name} git 타임아웃"]
    _service_pull_went_through(vault, name)
    if before != after:
        print(f"service-pull: {name} pulled {before} -> {after}")
    return []


def pull_service_checkouts(
    *,
    checkouts: Iterable[Path] | None = None,
    vault: Path | None = None,
    run: Callable = subprocess.run,
    notify: Callable | None = None,
    skip_alert_after: int = ENGINE_PULL_SKIP_ALERT_AFTER,
) -> list[str]:
    """Best-effort ff-only pull of every service checkout, inside the tick.

    The list comes from ``MACP_SERVICE_CHECKOUTS`` (see
    :func:`service_checkouts_from_env`); unset or empty is a no-op with zero
    subprocess calls. Per checkout, mirroring :func:`pull_engine_checkout`:

    * skipped with one ``service-pull: <name>: skip — <why>`` line when the
      path is not a git checkout, HEAD is not ``main``, a *tracked* file is
      modified (untracked files do not count), HEAD has commits origin/main
      lacks (diverged), or an untracked file sits where an incoming commit
      writes;
    * otherwise ``fetch origin main`` + ``merge --ff-only FETCH_HEAD``.

    Skips are counted per checkout (``vault/Worker/_state/service-pull-skips/
    <name>``); the ``skip_alert_after``-th in a row (default: the engine's
    :data:`ENGINE_PULL_SKIP_ALERT_AFTER`) opens the ``ops-service-pull-stalled-
    <name>`` dashboard task and sends one ``notify`` page (default
    :func:`notify_send`, i.e. Slack). The next tick that goes through clears the
    count and closes the task. A fetch / merge-base / merge failure or a git
    timeout is a returned reason (the tick's rc goes to 1) and neither counts as
    a skip nor resets the streak. One checkout failing never stops the next.

    No dependency install or restart: a service run by a timer picks the new
    code up on its next start. ``checkouts`` / ``vault`` / ``run`` / ``notify``
    are test seams; runtime calls pass nothing.
    """
    targets = list(checkouts) if checkouts is not None else service_checkouts_from_env()
    if not targets:
        return []
    vault = Path(vault) if vault else ROOT
    notify = notify or notify_send
    reasons: list[str] = []
    for checkout in targets:
        checkout = Path(checkout)
        try:
            reasons += _pull_one_service_checkout(
                checkout, vault=vault, run=run, notify=notify,
                skip_alert_after=skip_alert_after)
        except Exception as exc:  # noqa: BLE001 - isolate one checkout from the rest
            reasons.append(f"service-pull: {_service_name(checkout)} error — {exc}")
    return reasons


def _vault_engine_pin(vault: Path) -> str | None:
    """The macp commit the vault's own ``uv.lock`` pins, or None.

    Only a vault that declares macp as a git dependency has one: its lock entry
    reads ``source = { git = "<url>#<40-hex sha>" }``. Detection is the lock's
    shape alone — never a URL or vault name — so registry / editable / path
    sources, a missing ``pyproject.toml`` or ``uv.lock``, and an unparsable lock
    all come back None.
    """
    if not (vault / "pyproject.toml").is_file() or not (vault / "uv.lock").is_file():
        return None
    try:
        data = tomllib.loads((vault / "uv.lock").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    for entry in data.get("package", []):
        if not isinstance(entry, dict) or entry.get("name") != "macp":
            continue
        source = entry.get("source")
        git = source.get("git") if isinstance(source, dict) else None
        if not isinstance(git, str) or "#" not in git:
            return None
        sha = git.rsplit("#", 1)[1]
        # Same 40-hex shape as a tree oid; reused rather than duplicated.
        return sha if _TREE_OID_RE.match(sha) else None
    return None


def bump_vault_engine_pin(
    *,
    engine: Path | None = None,
    vault: Path | None = None,
    run: Callable = subprocess.run,
) -> list[str]:
    """Move the vault's macp git pin up to the engine checkout's HEAD.

    A vault that pins macp as a git dependency in its own ``pyproject.toml``
    runs whatever commit ``uv.lock`` recorded every time someone does
    ``uv run python -m todo_system.cli …`` there — :func:`pull_engine_checkout`
    moves the daemons' checkout, not that pin, so the vault drifted 56 commits
    behind. Each tick this compares the pinned sha with the engine checkout's
    HEAD and, when the pin is strictly behind, runs ``uv lock --upgrade-package
    macp`` → ``uv sync`` → ``git add uv.lock`` → a commit limited to ``uv.lock``.
    Pushing is left to :func:`sync_vault_state`, so the commit leaves with the
    next vault sync.

    Skipped with one log line when the vault HEAD is not ``main``, when
    ``pyproject.toml`` / ``uv.lock`` have uncommitted changes, or when the index
    differs from HEAD (a commit would sweep that in — the 2026-09-25 reverse-diff
    accident). Only those two files count as dirty: the vault always carries
    ``Worker/`` runtime churn, and a whole-tree check would skip forever. No-op
    with zero subprocess calls when the vault has no macp git pin (wheel installs,
    ``vault-template``) or there is no separate engine checkout to compare with.
    A pin that is ahead of or diverged from the engine checkout is left alone —
    the engine catches up first. ``uv`` missing from PATH is a quiet skip.

    Once ``uv lock`` has run, any failure restores ``uv.lock`` from HEAD, so a
    half-done bump can neither trip the dirty check on every later tick nor
    leave a staged file that makes vault-sync defer everything.

    Returns failure reasons (empty on success and every skip / no-op), the same
    contract as :func:`pull_engine_checkout`. ``engine`` / ``vault`` / ``run``
    are test seams; runtime calls pass nothing.
    """
    engine = Path(engine) if engine else paths.engine_root()
    vault = Path(vault) if vault else ROOT
    old = _vault_engine_pin(vault)
    if old is None:
        return []
    if engine == vault or not (engine / ".git").exists() or not (vault / ".git").exists():
        return []

    def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
        return run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_S,
        )

    def _uv(*args: str) -> subprocess.CompletedProcess:
        return run(
            ["uv", *args],
            cwd=str(vault),
            capture_output=True,
            text=True,
            check=False,
            timeout=_UV_SYNC_TIMEOUT_S,
        )

    def _restore() -> None:
        # Best effort: the returned reason already reports the failure.
        _git(vault, "checkout", "HEAD", "--", "uv.lock")

    if _git(vault, "branch", "--show-current").stdout.strip() != "main":
        print("vault-pin: skip — 볼트 HEAD가 main이 아님")
        return []
    if _git(vault, "status", "--porcelain", "--", "pyproject.toml", "uv.lock").stdout.strip():
        print("vault-pin: skip — pyproject.toml/uv.lock dirty")
        return []
    if _git(vault, "diff", "--cached", "--quiet").returncode != 0:
        print("vault-pin: skip — index가 HEAD와 다름")
        return []

    head_proc = _git(engine, "rev-parse", "HEAD")
    head = head_proc.stdout.strip()
    if head_proc.returncode != 0 or not head or head == old:
        return []
    # rc 0 only when the pin is a strict ancestor of the engine HEAD; 1 (ahead /
    # diverged) or 128 (unknown object) means there is nothing safe to follow.
    if _git(engine, "merge-base", "--is-ancestor", old, head).returncode != 0:
        return []

    try:
        if _uv("lock", "-q", "--upgrade-package", "macp").returncode != 0:
            _restore()
            return ["vault-pin: uv lock 실패"]
    except FileNotFoundError:
        print("vault-pin: skip — uv 없음")
        return []
    except subprocess.TimeoutExpired:
        _restore()
        return ["vault-pin: uv lock 타임아웃"]
    # `diff --quiet` rc 0 = the lock did not move (origin not there yet) — no
    # sync, no commit; the next tick asks again.
    if _git(vault, "diff", "--quiet", "--", "uv.lock").returncode == 0:
        return []
    try:
        if _uv("sync", "-q").returncode != 0:
            _restore()
            return ["vault-pin: uv sync 실패"]
    except FileNotFoundError:
        _restore()
        print("vault-pin: skip — uv 없음")
        return []
    except subprocess.TimeoutExpired:
        _restore()
        return ["vault-pin: uv sync 타임아웃"]

    new = _vault_engine_pin(vault) or head
    if _git(vault, "add", "uv.lock").returncode != 0:
        _restore()
        return ["vault-pin: git add 실패"]
    msg = f"chore: bump macp pin {old[:7]} -> {new[:7]}"
    if _git(vault, "commit", "-q", "-m", msg, "--", "uv.lock").returncode != 0:
        _restore()
        return ["vault-pin: commit 실패"]
    print(f"vault-pin: {old[:7]} -> {new[:7]} committed (push는 vault-sync가)")
    return []


# The space-free PATH wrappers a worker stage's allowed_tools can grant (one per
# standing rule in stages._STANDING_RULES + SMS). Kept in sync below so a stage's
# `Bash(macp-*:*)` rule always resolves to the CURRENT engine's script.
_WRAPPER_NAMES = ("macp-sms", "macp-browser", "macp-remote-gate", "macp-emulator",
                  "macp-recall", "macp-applog")
_WRAPPER_BINDIR = Path("~/.local/bin").expanduser()


def sync_wrappers(*, engine: Path | None = None,
                  bindir: Path | None = None) -> list[str]:
    """Copy the engine's PATH-wrapper scripts into ``~/.local/bin`` when a dest is
    missing or its bytes differ, inside the maintenance tick right after the
    engine checkout is pulled.

    The motivating failure (2026-10-23): ``macp-remote-gate`` existed in the
    engine's ``scripts/`` and was granted to stages, but had never been installed
    on this host, so the stage hit ``exit 127`` (command not found). A
    self-improvement PR that adds or edits a wrapper must reach ``~/.local/bin``
    without a human running ``cp`` — the daemons about to restart onto the new
    code should serve the new wrappers in the same tick.

    Best-effort, mirroring :func:`pull_engine_checkout`: a per-file error is
    collected and the loop continues; only the names actually (re)installed are
    returned. Copies ONLY when the dest is absent or differs byte-for-byte, so a
    steady state writes nothing (and leaves mtimes alone). ``engine`` / ``bindir``
    are test seams; runtime calls pass nothing and get ``engine_root()/scripts``
    → ``~/.local/bin``.
    """
    engine = Path(engine) if engine is not None else paths.engine_root()
    bindir = Path(bindir).expanduser() if bindir is not None else _WRAPPER_BINDIR
    synced: list[str] = []
    try:
        bindir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"wrapper-sync: cannot create {bindir} — {exc}")
        return synced
    for name in _WRAPPER_NAMES:
        src = engine / "scripts" / name
        dest = bindir / name
        try:
            if not src.is_file():
                continue
            src_bytes = src.read_bytes()
            if dest.exists() and dest.read_bytes() == src_bytes:
                continue
            dest.write_bytes(src_bytes)
            dest.chmod(0o755)
            synced.append(name)
        except OSError as exc:
            print(f"wrapper-sync: {name} skipped — {exc}")
            continue
    return synced


def _browser_npm_bin() -> str:
    """The ``npm`` beside ``MACP_BROWSER_NODE`` when that is a path, else ``npm``.

    A node installed outside the unit's PATH (nvm, a tarball) ships its npm in
    the same ``bin/`` — the PATH lookup alone would miss it.
    """
    node = browser_watch.node_bin()
    if "/" in node:
        npm = Path(node).expanduser().parent / "npm"
        if npm.is_file():
            return str(npm)
    return "npm"


def _browser_modules_match_lock(d: Path) -> bool | None:
    """Whether ``d/node_modules`` holds every direct dependency the lock pins.

    Names come from ``package-lock.json`` → ``packages[""]`` dependencies and
    devDependencies (optional ones may legitimately be absent). Each needs a
    ``node_modules/<name>/package.json`` and, when the lock records a version
    for it, the same ``version``. Version drift matters for the retry case: a
    pull changed the lock, ``npm ci`` failed, and the next tick sees no new
    commit while node_modules still holds the old versions.

    None when the lock cannot be read or has an unexpected shape.
    """
    try:
        lock = json.loads((d / "package-lock.json").read_text(encoding="utf-8"))
        packages = lock["packages"]
        root = packages[""]
        names = [*root.get("dependencies", {}), *root.get("devDependencies", {})]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            KeyError, TypeError, AttributeError):
        return None
    for name in names:
        manifest = d / "node_modules" / name / "package.json"
        if not manifest.is_file():
            return False
        entry = packages.get(f"node_modules/{name}")
        want = entry.get("version") if isinstance(entry, dict) else None
        if want is None:
            continue
        try:
            have = json.loads(manifest.read_text(encoding="utf-8")).get("version")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            return False
        if have != want:
            return False
    return True


def pull_browser_checkout(
    *,
    browser_dir: Path | None = None,
    run: Callable = subprocess.run,
) -> list[str]:
    """Best-effort ff-only pull of the macp-browser checkout + ``npm ci`` on drift.

    The logged-in browser's MCP server runs from its own checkout
    (``MACP_BROWSER_DIR``, resolved by :func:`browser_watch.browser_dir`), which
    nothing pulled: on 2026-10-28 it was still on a commit from eight days
    earlier, so a merged server rewrite never deployed — and once pulled by
    hand, a newly added npm dependency was not installed either. Each tick this
    fetches and ``pull --ff-only``s ``main``, then runs ``npm ci`` when the pull
    changed ``package-lock.json`` or ``node_modules`` no longer matches the
    lock's direct dependencies (see :func:`_browser_modules_match_lock`).

    Safety mirrors :func:`pull_engine_checkout`: skipped with one log line when
    HEAD is not ``main`` or a tracked file has uncommitted changes (untracked
    files do not count — the checkout's profile, leases and node_modules are
    ignored anyway, and a stray file must not freeze updates forever), and
    ``--ff-only`` so a local commit fails loudly instead of merging/rebasing.
    No-op with zero subprocess calls when the directory is missing or is not a
    git checkout, so a host without the browser sees no change at all.

    Caveat: ``npm ci`` removes node_modules before reinstalling, so an MCP
    server *starting* in that window can fail to load; servers already running
    have their modules loaded and are unaffected.

    Returns failure reasons (empty on success and every skip / no-op), the same
    contract as :func:`pull_engine_checkout`; ``npm`` missing is a quiet skip.
    ``browser_dir`` / ``run`` are test seams; runtime calls pass nothing.
    """
    d = Path(browser_dir) if browser_dir is not None else browser_watch.browser_dir()
    if not (d / ".git").exists():
        return []

    def _git(*args: str) -> subprocess.CompletedProcess:
        return run(
            ["git", "-C", str(d), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_TIMEOUT_S,
        )

    try:
        if _git("branch", "--show-current").stdout.strip() != "main":
            print("browser-pull: skip — HEAD가 main이 아님")
            return []
        if _git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            print("browser-pull: skip — 체크아웃 dirty")
            return []
        before = _git("rev-parse", "--short", "HEAD").stdout.strip()
        if _git("fetch", "origin", "main").returncode != 0:
            return ["browser-pull: fetch 실패"]
        if not _pull_with_lock_heal(lambda: _git("pull", "--ff-only", "origin", "main"),
                                    d, "browser-pull"):
            return [f"browser-pull: {i18n.t('pull.ff_only_failed')}"]
        after = _git("rev-parse", "--short", "HEAD").stdout.strip()
        # `diff --quiet` exits 1 when package-lock.json differs between the two.
        lock_changed = before != after and _git(
            "diff", "--quiet", before, after, "--", "package-lock.json"
        ).returncode != 0
    except subprocess.TimeoutExpired:
        return ["browser-pull: git 타임아웃"]

    pulled = f"pulled {before} -> {after}" if before != after else ""
    if not (d / "package-lock.json").is_file():
        need_ci = False
    elif lock_changed:
        need_ci = True
    else:
        match = _browser_modules_match_lock(d)
        if match is None:
            print("browser-pull: skip npm — package-lock.json 파싱 실패")
            if pulled:
                print(f"browser-pull: {pulled}")
            return []
        need_ci = not match
    if not need_ci:
        if pulled:
            print(f"browser-pull: {pulled}")
        return []

    try:
        proc = run(
            [_browser_npm_bin(), "ci", "--no-audit", "--no-fund"],
            cwd=str(d),
            capture_output=True,
            text=True,
            check=False,
            timeout=_NPM_CI_TIMEOUT_S,
        )
    except FileNotFoundError:
        print(f"browser-pull: {pulled + ', ' if pulled else ''}skip — npm 없음")
        return []
    except subprocess.TimeoutExpired:
        return ["browser-pull: npm ci 타임아웃"]
    if proc.returncode != 0:
        return ["browser-pull: npm ci 실패"]
    if pulled:
        print(f"browser-pull: {pulled} + npm ci")
    else:
        print("browser-pull: npm ci (node_modules가 잠금과 다름)")
    return []


def _resolve_base_ref(repo_root: Path) -> str | None:
    """The ref a merged branch should already be contained in.

    `origin/main` first: a local `main` can sit behind the remote for hours on
    this host, and judging "already merged" against a stale base under-reports.
    """
    for ref in ("origin/main", "main"):
        r = _git_read(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if r.returncode == 0 and r.stdout.strip():
            return ref
    return None


def _is_contained_in_base(repo_root: Path, base: str, branch: str) -> bool:
    """True when `branch` contributes nothing that `base` does not already have.

    Two signals, OR'd, because worker PRs close with `gh pr merge --squash`:

    A. `merge-base --is-ancestor` — a real merge or fast-forward. On its own it
       misses every squash: the squashed commit is a *new* commit, so the branch
       tip is never an ancestor of main. Implementing only this would report 0
       of the 22 real worktrees while a synthetic-merge test went green.
    B. `merge-tree --write-tree` — merging `branch` into `base` yields base's own
       tree, i.e. the content is already there. This is what catches squashes.

    Signal B is read off the **stdout shape, not the return code**: merge-tree
    exits 1 both for a conflict and for a bad ref, so rc alone cannot tell
    "unmergeable" from "no such branch". A conflicted merge prints a non-oid
    first line, and a git older than 2.38 has no `--write-tree` at all — both
    land on the same conservative "not contained" answer.

    `--write-tree` writes loose objects into the object DB; it touches no ref,
    index, or working tree, and the objects are unreachable garbage that a
    later `gc` collects.
    """
    if _git_read(repo_root, "merge-base", "--is-ancestor", branch, base).returncode == 0:
        return True

    merged = _git_read(repo_root, "merge-tree", "--write-tree", base, branch)
    first_line = merged.stdout.split("\n", 1)[0].strip()
    if not _TREE_OID_RE.match(first_line):
        return False
    base_tree = _git_read(repo_root, "rev-parse", f"{base}^{{tree}}")
    return base_tree.returncode == 0 and base_tree.stdout.strip() == first_line


def _worktree_is_clean(path: Path) -> bool:
    """True only when the worktree has no modified, staged, or untracked files.

    Anything uncommitted means the worktree may be the only copy of that work,
    so it is not a removal candidate no matter how merged its branch is.
    """
    r = _git_read(path, "status", "--porcelain")
    return r.returncode == 0 and not r.stdout.strip()


def _removable_candidates(
    repo_root: Path, parent: Path,
    on_exclude: Callable[[str, str], None] | None = None,
) -> tuple[list[tuple[str, str]], int, int]:
    """Merged + clean `<parent>/wt-*` worktrees as `(path, branch)` pairs.

    The detection engine behind `reclaim_stale_worktrees`. It applies only
    safety conditions 1–2 — the branch's content is already in the base ref
    (real- or squash-merged, via `_is_contained_in_base`) and the worktree is
    clean (`_worktree_is_clean`) — and is read-only. The two *removal-only*
    gates (unpushed work, live process) are deliberately the caller's.

    Bounded in count (`MAX_SCANNED_WORKTREES`) and wall-clock
    (`STALE_WORKTREE_BUDGET_S`); the over-cap / over-budget tallies are returned
    so the caller can declare what it skipped rather than let a truncated scan
    read as "nothing to clean". `parent` must already be resolved.

    Not fail-open on its own — the caller wraps it in `try/except → []`, so a
    git that breaks (missing binary, timeout, not a repo) surfaces there. The
    budget deadline is anchored on entry, ahead of the two fixed git calls
    below, so a slow `worktree list` / base lookup eats into the same budget.

    `on_exclude(path, reason)` fires for a worktree that cleared the `wt-`
    prefix + worker-root parent filter but is then dropped on cond 2 (`dirty`)
    or cond 1 (`unmerged`). The reclaimer passes it to name *why* a `wt-*` never
    reached a `held/done` cleanup line — the previously silent gap this run closed
    (a superseded, still-unmerged worktree left no log trace at all). It fires
    only after the prefix/parent filter so unrelated worktrees (the main
    checkout, non-`wt-` siblings, out-of-root paths) never flood the tick log.
    """
    deadline = _monotonic() + STALE_WORKTREE_BUDGET_S

    listing = _git_read(repo_root, "worktree", "list", "--porcelain")
    if listing.returncode != 0:
        return [], 0, 0
    base = _resolve_base_ref(repo_root)
    if base is None:
        return [], 0, 0

    records = _parse_worktree_porcelain(listing.stdout)
    scanned = records[:MAX_SCANNED_WORKTREES]
    over_cap = max(0, len(records) - MAX_SCANNED_WORKTREES)
    over_budget = 0

    candidates: list[tuple[str, str]] = []
    for index, record in enumerate(scanned):
        # Read on entry, ahead of the cheap filters and every git call, so an
        # exhausted budget costs nothing more. Candidates already confirmed are
        # kept: a truncated scan still names what it found.
        if _monotonic() >= deadline:
            over_budget = len(scanned) - index
            break
        raw_path = record.get("worktree", "")
        branch = record.get("branch", "")
        # `detached` has no branch to judge against; `locked` means a human is
        # holding it; `prunable` means the path is already gone (that is
        # `worktree prune` territory, out of scope here).
        if not raw_path or not branch:
            continue
        if {"bare", "detached", "locked", "prunable"} & record.keys():
            continue
        path = Path(raw_path)
        # Only `<worker root>/wt-*`. This single rule also excludes the main
        # checkout for free, wherever it happens to live.
        if path.parent.resolve() != parent or not path.name.startswith(WORKTREE_PREFIX):
            continue
        if not _worktree_is_clean(path):
            if on_exclude is not None:
                on_exclude(raw_path, "dirty")
            continue
        if not _is_contained_in_base(repo_root, base, branch):
            if on_exclude is not None:
                on_exclude(raw_path, "unmerged")
            continue
        candidates.append((raw_path, branch))

    return candidates, over_cap, over_budget


def _worktree_process_free(path: Path) -> bool:
    """True only when no live process references `path` (safety cond 4).

    `pgrep -f <path>` matches against the full command line, so a stage still
    executing inside the worktree — or a shell cd'd into it — shows up. `_pgrep`
    already collapses the three outcomes for us:
      * non-empty stdout  → a match     → in use   → False
      * empty stdout (rc 1, no match)   → idle     → True
      * None (rc≥2 / OSError / timeout) → unknown  → False (treated as in use)
    Unknown resolves to "in use" for the same reason `_runner_idle` treats every
    unreadable signal as busy: never destroy a worktree on missing information.
    """
    out = _pgrep("-f", str(path))
    return out is not None and not out.strip()


def _branch_has_no_unpushed_work(worktree_path: Path) -> bool:
    """True when the worktree's branch has no commits its upstream lacks (cond 3).

    Run inside the worktree so `@{u}` resolves to *this* branch's upstream (it is
    relative to HEAD, and a candidate worktree always has its branch — never a
    detached HEAD, filtered upstream in `_removable_candidates` — checked out).

    * Upstream resolves → require `rev-list --count @{u}..HEAD == "0"`: every
      local commit is already on the remote branch.
    * No upstream → return True. The worker never pushes the `worker/<slug>`
      branch itself; only the PR reaches origin, so a squash-merged branch has
      no upstream, and cond 1 (`_is_contained_in_base`) has already proved its
      content is in the base ref. A `--not --remotes` or a bare `@{u}..` here
      would instead treat every such branch as unpushed and re-preserve all of
      them — the vacuous no-op this gate exists to avoid.
    """
    upstream = _git_read(worktree_path, "rev-parse", "--verify", "--quiet", "@{u}")
    if upstream.returncode != 0 or not upstream.stdout.strip():
        return True
    counted = _git_read(worktree_path, "rev-list", "--count", "@{u}..HEAD")
    return counted.returncode == 0 and counted.stdout.strip() == "0"


def _delete_local_branch(repo_root: Path, branch: str) -> None:
    """Delete the local branch behind a just-removed worktree — best effort.

    `branch` is the porcelain ref (`refs/heads/worker/<slug>`); strip the prefix
    to the short name `git branch -d` wants. Try the safe `-d` first; a
    squash-merged branch is "not fully merged" in git's ancestor-only sense, so
    on that refusal fall back to `-D` — safe here because cond 1
    (`_is_contained_in_base`) has already proved the content is in the base ref.
    A failed delete only leaves a stale local ref, harmless now that the worktree
    (the disk cost this reclaim exists to recover) is already gone.
    """
    prefix = "refs/heads/"
    short = branch[len(prefix):] if branch.startswith(prefix) else branch
    if not short:
        return
    if _git_read(repo_root, "branch", "-d", short).returncode != 0:
        _git_read(repo_root, "branch", "-D", short)


def reclaim_stale_worktrees(repo_root: Path = ROOT,
                            worktree_parent: Path | None = None) -> list[str]:
    """Remove merged, clean `wt-*` worktrees and their local branches.

    Detection (conditions 1–2) is `_removable_candidates`; this adds the two
    removal-only gates, and runs `git worktree remove` + `git branch -d/-D` when
    — and only when — all four safety conditions hold. Any candidate failing a
    gate is logged and left completely untouched.

    Scope is worktrees attached to `repo_root` only. A worker task on an
    external repo puts its `wt-<slug>` on *that* clone, which this repo's
    `git worktree list` cannot see — `orchestrator.worktree_sweep` covers those.

    All four are required to remove:
      1. content already in the base ref     — `_is_contained_in_base`  (cond 1)
      2. worktree clean, no uncommitted work  — `_worktree_is_clean`     (cond 2)
      3. no unpushed commits                  — `_branch_has_no_unpushed_work`
      4. no live process using the worktree   — `_worktree_process_free`

    Fail-open and count/time-bounded — it runs in the todo-sync pass
    (`scan_queue`), so a git that breaks *or* merely crawls must never stall
    that pass; whatever the two limits skip is declared in one summary line
    rather than dropped, so a truncated run never reads as "nothing to clean". `git worktree remove` is deliberately
    `--force`-free: if the tree turned dirty between the clean check and here
    (TOCTOU) git aborts the remove and we log a hold rather than destroy the
    change. At most `MAX_STALE_WORKTREE_ACTIONS` are reclaimed per tick (each is
    several git subprocesses); the remainder are summarised and drained next
    tick, once these are gone from the listing.
    """
    try:
        parent = (Path(worktree_parent) if worktree_parent is not None
                  else _default_worktree_parent()).resolve()
        excluded: list[str] = []
        candidates, over_cap, over_budget = _removable_candidates(
            repo_root, parent,
            on_exclude=lambda raw, reason: excluded.append(
                f"정리 제외: {raw} ({reason})"),
        )

        # Exclusions first: a `wt-*` dropped on cond 1 (unmerged) or cond 2
        # (dirty) never reaches the gate loop below, so before this it left no
        # trace — the silent [] this run diagnosed (wt-macp-orphan-superseded,
        # a still-unmerged branch).
        actions: list[str] = list(excluded)
        for raw_path, branch in candidates[:MAX_STALE_WORKTREE_ACTIONS]:
            path = Path(raw_path)
            # Cond 3 then cond 4, the removal-only gates.
            if not _branch_has_no_unpushed_work(path):
                actions.append(f"정리 보류: {raw_path} (unpushed)")
                continue
            if not _worktree_process_free(path):
                actions.append(f"정리 보류: {raw_path} (in-use)")
                continue
            if _git_read(repo_root, "worktree", "remove", raw_path).returncode != 0:
                # No --force, so a race that re-dirtied the tree lands here,
                # never on a destroyed change.
                actions.append(f"정리 보류: {raw_path} (remove 실패)")
                continue
            _delete_local_branch(repo_root, branch)
            actions.append(f"정리 완료: {raw_path} (worktree+branch 제거)")

        overflow = len(candidates) - MAX_STALE_WORKTREE_ACTIONS
        if overflow > 0:
            actions.append(
                f"정리 후보 {overflow}개 더 있음 "
                f"(git worktree list --porcelain으로 확인)"
            )
        # One line, counts summed, but the parenthetical names which limit fired:
        # "the host has more worktrees than we look at" and "we ran out of time"
        # call for different fixes.
        unscanned = over_cap + over_budget
        if unscanned > 0:
            if over_cap and over_budget:
                reason = (f"상한 {MAX_SCANNED_WORKTREES}개 + "
                          f"시간 예산 {STALE_WORKTREE_BUDGET_S}초 초과")
            elif over_budget:
                reason = f"시간 예산 {STALE_WORKTREE_BUDGET_S}초 초과"
            else:
                reason = f"상한 {MAX_SCANNED_WORKTREES}개"
            actions.append(f"worktree {unscanned}개는 검사하지 않음 ({reason})")
        return actions
    except Exception:
        return []


def cmd_maintenance() -> int:
    """Vault upkeep that used to ride along inside scan_queue().

    scan_queue() does two unrelated jobs: legacy-queue dispatch AND vault upkeep.
    After the v2 cutover the dispatch half is retired (the orchestrator owns it —
    running both is what produced the duplicate-dispatch loop), but the upkeep half
    still has to run somewhere:

      - sync_vault_state: commits + pushes the tracked ledger/episodes/mailbox.
        This one was NOT carried over at cutover time and went unnoticed for six
        days, because losing it changes nothing locally — it only means the
        remote (and any host that takes over) is stale.
      - pull_service_checkouts: ff-only pull of each MACP_SERVICE_CHECKOUTS
        repo (timer-run services), skips counted and alerted like engine-pull.
      - browser_watch.check_login_watch: hourly probe of the HQ's logged-in
        browser profile; pages on login-state transitions only.
      - maintenance_disk.check_and_prune: below 8 GiB free on the root disk,
        prunes re-downloadable caches (uv, old Gradle version caches and
        build-cache entries); silent when healthy, pages once a day if still low.
      - maintenance_embed.embed_tick: re-embeds the vault corpus incrementally
        (content-hash diff — unchanged docs are skipped), so query_related's
        semantic half does not answer from a stale snapshot; silent when nothing
        changed, one throttled line when sqlite-vec is absent.

    Each step is a named stage. A stage fails when it raises (one
    ``<stage>: error — …`` line) or returns failure reasons (printed as is);
    one failing stage never stops the next. After the last stage the tick
    prints ONE ``maintenance: stages <name>=<rc> … → rc=1`` line listing every
    stage (``maintenance: stages all ok (<n>) → rc=0`` when none failed), so a
    tick that ends rc 1 always says which stage it was (2026-12-08: 2554 failed
    ticks whose only trace was rc 1). It then records the tick in the unit
    health state file (:mod:`todo_system.unit_health`, unit
    :data:`MAINTENANCE_UNIT`) and runs the consecutive-failure page over every
    unit recorded there.
    """
    stage_rc: dict[str, int] = {}
    errors: list[str] = []

    def stage(name: str, body: Callable[[], list[str] | None]) -> None:
        try:
            reasons = list(body() or [])
        except Exception as exc:
            reasons = [f"{name}: error — {exc}"]
        for reason in reasons:
            print(reason)
        stage_rc[name] = 1 if reasons else 0
        errors.extend(reasons)

    # The third piece of scan_queue()'s upkeep, missing since the cutover.
    def vault_sync() -> None:
        synced = sync_vault_state()
        if synced > 0:
            print(f"vault-sync: {synced} file(s) committed")

    def log_rotate() -> None:
        for name in rotate_logs():
            print(f"log-rotate: {name} truncated")

    def wrapper_sync() -> None:
        for name in sync_wrappers():
            print(f"wrapper-sync: {name} (re)installed")

    def daemon_restart() -> None:
        for label in restart_stale_daemons():
            print(f"daemon-restart: {label} was running stale code — kickstarted")

    def paged(label: str, msg: str | None, first_line: bool = False) -> None:
        if msg:
            print(f"{label}: paged — {msg.splitlines()[0] if first_line else msg}")

    def line(text: str | None) -> None:
        if text:
            print(text)

    stage("vault-sync", vault_sync)
    stage("log-rotate", log_rotate)
    # Pull macp's own merged PRs into the engine checkout *before* the
    # restart below, so the daemons kickstart onto the new code in one tick.
    stage("engine-pull", lambda: pull_engine_checkout())
    # The engine checkout just moved; let the vault's own `uv run` follow it
    # instead of executing whatever commit its uv.lock pinned days ago.
    stage("vault-pin", lambda: bump_vault_engine_pin())
    # New engine code is on disk; refresh the ~/.local/bin PATH wrappers from
    # it in the same tick so a stage's `Bash(macp-*:*)` rule never hits a
    # missing/stale wrapper (the 2026-10-23 macp-remote-gate exit 127 block).
    stage("wrapper-sync", wrapper_sync)
    # The logged-in browser's MCP server lives in its own checkout; a merged
    # macp-browser PR (server code / npm deps) must reach it without a human
    # pull (2026-10-28: stuck checkout, then @modelcontextprotocol/sdk missing).
    stage("browser-pull", lambda: pull_browser_checkout())
    # Repos a timer runs in place (MACP_SERVICE_CHECKOUTS) had no updater at
    # all: merged PRs never ran on the host until someone pulled by hand.
    stage("service-pull", lambda: pull_service_checkouts())
    # macp edits its own source; the daemons executing those edits are
    # resident and would otherwise never load them.
    stage("daemon-restart", daemon_restart)
    # Everything that broke this week broke quietly. This is the one detector
    # for the task pipeline going silent with work still queued.
    stage("silence-check", lambda: paged("silence-check", check_dispatch_silence()))
    # ...and the mirror: the pipeline going silent with NOTHING queued and
    # no way left to find work on its own. Only a human can end that.
    stage("starvation-check", lambda: paged("starvation-check", check_work_starvation()))
    # The logged-in browser profile drops its session silently; find out
    # when it drops, not when a task next needs it.
    stage("browser-watch", lambda: paged(
        "browser-watch", browser_watch.check_login_watch(notify=notify_send), first_line=True))
    # The root disk fills with caches Gradle and uv re-download on demand
    # (2026-11-03: 6.4G free of 96G); prune them before a build hits ENOSPC.
    stage("disk-prune", lambda: line(maintenance_disk.check_and_prune(notify=notify_send)))
    # graph_memory.embed_vault has been incremental since G2 but nothing ever
    # ran it on a schedule, so query_related's semantic half answered from a
    # single manual run (2026-11-09) and silently degraded to BFS-only for
    # everything written since.
    stage("embed-tick", lambda: line(maintenance_embed.embed_tick()))

    rc = 1 if any(stage_rc.values()) else 0
    if rc:
        print("maintenance: stages "
              + " ".join(f"{name}={code}" for name, code in stage_rc.items())
              + f" → rc={rc}")
    else:   # a green tick stays one short line; silent steps stay unnamed
        print(f"maintenance: stages all ok ({len(stage_rc)}) → rc=0")
    # The unit itself failing on every tick was the silent part. Never raises.
    try:
        failed = [name for name, code in stage_rc.items() if code]
        unit_health.record(MAINTENANCE_UNIT, ok=not failed, failed_stages=failed,
                           last_error=errors[-1] if errors else "",
                           state_dir=UNIT_HEALTH_DIR)
        msg = unit_health.check(state_dir=UNIT_HEALTH_DIR, notify=notify_send)
        if msg:
            print(f"unit-health: paged — {msg.splitlines()[0]}")
    except Exception as exc:  # noqa: BLE001 - bookkeeping must never change the tick
        print(f"unit-health: error — {exc}")
    return rc


def scan_queue() -> int:
    queue = load_queue()

    # A pending row whose source task has closed is skipped: nothing else
    # closes a row that has no ledger assignment while its task still names a
    # dispatchable mode. Only an explicitly closed source counts — Todo/items
    # can be absent (a fresh clone), and "not found" must not close live rows.
    closed = {t.slug: t.status for t in iter_worker_tasks() if is_closed(t.status)}
    for entry in queue.get("runs", []):
        if entry.get("status") == "pending" and entry.get("slug") in closed:
            entry["status"] = "skipped"
            print(f"scan-queue: skip stale pending: {entry['slug']} "
                  f"(source {closed[entry['slug']]})")
    # Worktree sweeps: filesystem only, never the queue, and fail-open, so
    # neither can change what is registered below.
    swept = list(reclaim_stale_worktrees())
    try:
        swept.extend(_worktree_sweep.reclaim_parked_worktrees())
    except Exception:
        pass
    for action in swept:
        print(f"worktree-sweep: {action}")
    existing_slugs = {entry["slug"] for entry in queue["runs"]}
    # Slugs whose latest entry is still actionable; if completed/failed, allow re-queue only if user manually clears entry.
    actionable_status = {"pending", "in_progress"}
    actionable_slugs = {
        entry["slug"]
        for entry in queue["runs"]
        if entry.get("status") in actionable_status
    }

    added = 0
    # Create runs highest-priority-first so the FIFO (created_at) claim order
    # honors task priority within a scan batch. (Cross-batch ordering would need
    # a priority column on orchestrator_runs; this covers the common case.)
    for task in sorted(
        iter_worker_tasks(),
        key=lambda t: -int(t.frontmatter.get("priority", 0) or 0),
    ):
        if task.status != "open":
            continue
        # Date gate: `not_before` defers auto-dispatch until that moment (the
        # same field NOW honors). Lets a task stay worker_mode:auto yet not fire
        # until a window closes — e.g. a paper-trading round whose results can
        # only be recorded once the run ends. Date-only = 00:00 that day;
        # `YYYY-MM-DD HH:MM` / `THH:MM[:SS]` host-local; see not_before.py.
        if nb_gate.is_deferred(task.frontmatter.get("not_before")):
            continue
        if task.slug in actionable_slugs:
            continue
        # Already had a terminal run? Skip — user must remove the old entry to re-run.
        if task.slug in existing_slugs:
            continue

        mode = task.worker_mode
        # Dispatcher: tasks without an explicit worker_mode are evaluated by
        # cheap keyword heuristics. AUTONOMOUS_KEYWORDS present and no
        # HUMAN_INTERVENTION_KEYWORDS → auto-assign 'delegate'. Parents and
        # explicit opt-outs (`delegate: false`) are never auto-picked.
        if mode == "off":
            if task.is_parent or task.delegate_opt_out:
                continue
            if task.matches_human_intervention():
                continue
            if not task.matches_autonomous():
                continue
            mode = "delegate"
        elif mode not in STAGES_BY_MODE:
            continue

        queue["runs"].append({
            "slug": task.slug,
            "run_id": make_run_id(task.slug),
            "task_path": task.rel_path,
            "mode": mode,
            "host": "default",
            "status": "pending",
            "created_at": now_iso(),
            "started_at": None,
            "finished_at": None,
            "branch": None,
        })
        added += 1

    save_queue(queue)
    print(f"scan-queue: {added} new run(s) added; total entries = {len(queue['runs'])}")
    return 0


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


def cmd_list() -> int:
    queue = load_queue()
    runs = queue.get("runs", [])
    if not runs:
        print("no runs in queue")
        return 0
    pending = sum(1 for r in runs if r["status"] == "pending")
    in_progress = sum(1 for r in runs if r["status"] == "in_progress")
    completed = sum(1 for r in runs if r["status"] == "completed")
    failed = sum(1 for r in runs if r["status"] == "failed")
    print(
        f"queue summary: pending={pending} in_progress={in_progress} "
        f"completed={completed} failed={failed} total={len(runs)}"
    )
    for r in runs:
        print(
            f"- {r['status']:<11} {r['run_id']} | slug={r['slug']} | "
            f"branch={r.get('branch') or '-'}"
        )
    return 0


# Vault state that is git-tracked ON PURPOSE and has to reach the remote: the
# assignment ledger (.gitignore keeps it tracked so "a cloud takeover inherits"
# it), the run episodes that are the durable record of what the worker did, and
# the mailbox, whose consumed messages are deletions that otherwise pile up.
#
# Worker as a whole rather than an enumeration of its children, because naming
# children is how this list goes wrong: remote/ was missed on the first cut
# (silently one-way dispatch), and planner_policy.yaml — live planner config —
# would have been missed on the second. Everything noisy under Worker/ is
# already gitignored (runs/, queue.json, planner_state.json, *_state/), so the
# parent adds exactly the tracked files and nothing else.
#
# Deliberately NOT the whole vault — Todo/items/ and the generated indices are
# gitignored, and a blanket `git add -A` would sweep in whatever a stage happens
# to have left in the working tree mid-run.
VAULT_SYNC_PATHS = ("Worker", "Memory", "Todo/items")   # Todo/items tracked since 2026-09-10 (cloud-HQ SoT decision)

# How far back the stale-revert guard in sync_vault_state looks: the last N
# commits on HEAD, every commit counted — not N commits that touched the path.
# A path whose change has scrolled out of the window commits normally again,
# which bounds what a byte-identical legitimate revert can cost. Read at call
# time so tests can shrink it.
STALE_REVERT_WINDOW = 20

# How long a sync tick waits for the vault git lock (vault_git_lock.py) before
# it skips. A holder is one git sequence — a pull, a mailbox push — so a wait
# this long means something is wedged, and the next tick tries again. Read at
# call time so tests can shrink it.
VAULT_SYNC_LOCK_TIMEOUT_S = 30.0

# A full object id: SHA-1 (40 hex) or SHA-256 (64 hex). `--no-abbrev` is passed,
# so a raw record always carries one of these.
_RAW_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _raw_z_entries(out: str) -> list[tuple[str | None, str, str, str]]:
    """Parse `--raw -z` output into ``(commit, old_blob, new_blob, path)`` rows.

    Reads both shapes the stale-revert guard asks git for: `git diff --cached
    --raw -z` (commit is None) and `git log --raw -z --format=%H`, where each
    commit's hash is its own NUL-terminated token ahead of its records (a merge
    or an empty commit has none). Under -z the path is a token of its own, byte
    for byte and unquoted — which is what lets the vault's Korean filenames
    through — so it is taken verbatim and never stripped. A combined-diff record
    (``::``, a merge under -c/--cc) is skipped together with its path. Anything
    else is ignored, so output that is not raw at all parses as ``[]``.
    """
    rows: list[tuple[str | None, str, str, str]] = []
    commit: str | None = None
    tokens = out.split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i].strip("\n")
        i += 1
        if tok.startswith("::"):
            i += 1                       # the combined record's path
            continue
        if tok.startswith(":"):
            f = tok.split()
            if (len(f) >= 5 and _RAW_OID.fullmatch(f[2])
                    and _RAW_OID.fullmatch(f[3]) and i < len(tokens)):
                rows.append((commit, f[2], f[3], tokens[i]))
                i += 1
            continue
        if _RAW_OID.fullmatch(tok):
            commit = tok
    return rows


def _is_null_oid(oid: str) -> bool:
    """The all-zero id raw output uses for "no blob" (added / deleted side)."""
    return not oid.strip("0")


def _stale_revert_refusals(git, window: int) -> list[tuple[str, str]] | None:
    """Staged paths whose bytes are exactly what a recent commit replaced.

    Returns ``[(path, commit)]`` — `commit` being the newest of the last
    `window` commits on HEAD that changed `path` away from the blob now staged
    for it — or None when git could not answer, which the caller must treat as
    "cannot vouch for this commit". Never raises.

    Only a real blob on both sides counts:
      - a staged DELETION is never refused: consumed mailbox messages are
        deletions on nearly every tick, and refusing them would pile the
        inboxes back up;
      - a commit that ADDED the path has no earlier blob to go back to.
    A commit that DELETED the path does count — the same bytes coming back is
    a resurrection, and 30f97a346 brought a consumed inbox message back
    exactly that way.
    """
    try:
        diff = git("diff", "--cached", "--raw", "-z", "--no-abbrev",
                   "--no-renames", "--no-color")
        if diff.returncode != 0:
            return None
        staged = {path: new for _c, old, new, path in _raw_z_entries(diff.stdout or "")
                  if new != old and not _is_null_oid(new)}
        if not staged:
            return []
        log = git("log", f"-n{int(window)}", "--raw", "-z", "--no-abbrev",
                  "--no-renames", "--no-color", "--no-show-signature",
                  "--format=%H", "HEAD", "--")
        if log.returncode != 0:
            return None
        refusals: list[tuple[str, str]] = []
        # git log lists newest first, so the first match per path is the most
        # recent commit that made this exact change — the one to name.
        for commit, old, new, path in _raw_z_entries(log.stdout or ""):
            if (commit and path in staged and old != new
                    and not _is_null_oid(old) and staged[path] == old):
                refusals.append((path, commit))
                del staged[path]
        return refusals
    except Exception:  # noqa: BLE001 - "cannot tell" is answered by the caller
        return None


# --- push-stall self-heal (2026-11-28) ---------------------------------------
# For ~35 hours the HQ vault pushed nothing. A residual change to the tracked
# `uv.lock` (an interactive `uv run` had bumped the macp pin) made every
# `rebase origin/main` die with "cannot rebase: You have unstaged changes"
# (~1000 ticks). Then an interrupted autostash rebase left `.git/rebase-merge`
# behind and every later tick died with "already a rebase-merge directory"
# (149 ticks). Each failure was a print in logs/macp-maintenance.out.log and
# nothing paged. The helpers below do the hand recovery from that day:
# `rebase --quit`, put generated files back, one `merge origin/main`, push.
# When that cannot work, they page.

# Tracked files a generator rewrites: path -> companion file. A residual change
# to the path is put back to HEAD before integrating origin, but only while its
# companion is clean. `uv.lock` changing together with `pyproject.toml` is a
# person's dependency change and is kept. The pin itself is re-bumped by
# bump_vault_pin, which skips while uv.lock is dirty anyway. Memory/index.md,
# the other generated file in that outage, is under VAULT_SYNC_PATHS and is
# committed by the same tick, so it never reaches this point dirty.
VAULT_GENERATED_FILES = {"uv.lock": "pyproject.toml"}
# Page once the push has failed this long without a success in between...
VAULT_PUSH_STALL_ALERT_AFTER_S = 30 * 60
# ...and at most once per this window while it keeps failing.
VAULT_PUSH_STALL_COOLDOWN_S = 6 * 3600


def _git_detail(proc: subprocess.CompletedProcess, limit: int = 300) -> str:
    """git's own words on one line: stderr (or stdout) whitespace-collapsed."""
    text = " ".join((proc.stderr or proc.stdout or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _vault_git_dir(git) -> Path | None:
    """The checkout's absolute git dir, or None when git cannot say."""
    out = git("rev-parse", "--absolute-git-dir")
    path = Path((out.stdout or "").strip()) if out.returncode == 0 else None
    return path if path is not None and path.is_absolute() and path.is_dir() else None


def _ahead_of_origin(git) -> bool:
    """True when local main has commits origin/main (tracking ref) lacks."""
    out = git("rev-list", "--count", "origin/main..HEAD")
    try:
        return out.returncode == 0 and int((out.stdout or "").strip()) > 0
    except ValueError:
        return False


def _clear_stale_rebase(git, gitdir: Path) -> bool:
    """Quit a rebase that is no longer running. Returns False if it stays.

    The caller has proven HEAD is attached to main and holds the vault git
    lock, so a rebase-merge / rebase-apply directory is left over from a
    rebase that was stopped and walked away from. Its autostash commit is
    pinned at ``refs/macp/rescue/<utc ts>`` before anything else: `--quit`
    also files it in the stash list, but the mailbox runs `git stash clear`,
    so the stash list alone could lose it.

    `git rebase --quit`, never `--abort`. `--abort` resets HEAD to orig-head,
    the commit the rebase started from, and drops every commit the daemons
    made since. `--quit` removes the state directory and leaves HEAD, index
    and working tree alone. HEAD is compared before and after. A REBASE_HEAD
    that `--quit` leaves behind is deleted too: with no rebase it points at
    nothing in progress, and the in-progress guard would defer every tick on
    it. Nothing is touched when the autostash cannot be pinned.
    """
    dirs = [d for d in ("rebase-merge", "rebase-apply") if (gitdir / d).is_dir()]
    if not dirs:
        return True
    before = git("rev-parse", "HEAD").stdout.strip()
    for name in dirs:
        stash_file = gitdir / name / "autostash"
        try:
            autostash = stash_file.read_text(encoding="utf-8").strip()
        except OSError:
            autostash = ""
        if not autostash:
            continue
        ref = "refs/macp/rescue/" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        pinned = git("update-ref", ref, autostash)
        if pinned.returncode != 0:
            print(f"vault-sync: stale {name} found but its autostash {autostash[:12]} "
                  f"could not be pinned — leaving it for a person: {_git_detail(pinned)}")
            return False
        print(f"vault-sync: autostash {autostash[:12]} of the stale {name} kept at {ref}")
    quit_ = git("rebase", "--quit")
    after = git("rev-parse", "HEAD").stdout.strip()
    if quit_.returncode != 0 or any((gitdir / d).exists() for d in dirs):
        print(f"vault-sync: stale {'/'.join(dirs)} could not be cleared "
              f"(git rebase --quit): {_git_detail(quit_)}")
        return False
    if after != before:   # cannot happen with --quit; loud if it ever does
        print(f"vault-sync: HEAD moved {before[:12]} → {after[:12]} while clearing "
              "a stale rebase — stopping; check the reflog")
        return False
    if git("rev-parse", "--verify", "--quiet", "REBASE_HEAD").returncode == 0:
        git("update-ref", "-d", "REBASE_HEAD")
    print(f"vault-sync: cleared a stale {'/'.join(dirs)} with git rebase --quit "
          f"(HEAD unchanged at {after[:12]})")
    return True


def _restore_generated_files(git) -> None:
    """Put residual changes to VAULT_GENERATED_FILES back to HEAD's bytes."""
    for path, companion in VAULT_GENERATED_FILES.items():
        if git("diff", "--quiet", "--", path).returncode != 1:
            continue                      # clean, or git could not tell: leave it
        if git("diff", "--quiet", "HEAD", "--", companion).returncode != 0:
            print(f"vault-sync: {path} and {companion} both changed — a person's "
                  f"dependency change, left as is")
            continue
        restored = git("checkout", "HEAD", "--", path)
        if restored.returncode == 0:
            print(f"vault-sync: put generated {path} back to HEAD (its residual "
                  "change blocked integrating origin/main)")


def _integrate_origin_main(git) -> tuple[bool, str]:
    """Bring origin/main into local main so the push can land.

    Returns (ok, reason). A failure leaves no merge or rebase half-done and no
    change a person wrote lost. Steps:
      1. fetch, then rebase onto the remote-tracking ref, not `pull --rebase`.
         pull rebases onto FETCH_HEAD, which every concurrent fetch on this
         checkout rewrites ("Cannot rebase onto multiple branches", ~26 times
         2026-10-04/05).
      2. generated files go back to HEAD first (_restore_generated_files).
      3. a tracked-clean tree rebases, as before, for linear history.
      4. a tree with a person's uncommitted change, or a rebase that failed,
         takes ONE `merge origin/main` instead. git refuses a merge that would
         touch a dirty file and changes nothing, so the change survives either
         way. `merge-tree` checks for conflicts first, so a real conflict never
         starts a merge and needs no `merge --abort`. `--no-autostash` because
         an autostash is what 2026-11-17's lost working tree came from.
    """
    fetched = git("fetch", "origin", "main")
    if fetched.returncode != 0:
        return False, f"fetch origin main failed — {_git_detail(fetched)}"
    _restore_generated_files(git)
    if git("diff", "--quiet").returncode == 0:
        rebased = git("rebase", "origin/main")
        if rebased.returncode == 0:
            return True, ""
        git("rebase", "--abort")   # never leave a half-done rebase behind
        print(f"vault-sync: rebase before re-push failed — {_git_detail(rebased)}"
              " — trying one merge instead")
    probe = git("merge-tree", "--write-tree", "--name-only", "--no-messages",
                "HEAD", "origin/main")
    if probe.returncode == 1:
        files = list(dict.fromkeys(
            line for line in (probe.stdout or "").splitlines()[1:] if line.strip()))
        shown = ", ".join(files[:3]) + (f" 외 {len(files) - 3}건" if len(files) > 3 else "")
        reason = f"origin/main conflicts with local main on {shown or '(unnamed paths)'}"
        print(f"vault-sync: {reason} — not merging; a person resolves it")
        return False, reason
    if probe.returncode != 0:
        reason = f"merge-tree could not check origin/main — {_git_detail(probe)}"
        print(f"vault-sync: {reason}")
        return False, reason
    merged = git("merge", "--no-edit", "--no-autostash",
                 "-m", "chore: sync vault state (merge origin/main)", "origin/main")
    if merged.returncode != 0:
        if git("rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0:
            git("merge", "--abort")
        reason = f"merge origin/main refused — {_git_detail(merged)}"
        print(f"vault-sync: {reason}")
        return False, reason
    return True, ""


def _compose_vault_push_stall(stalled_min: int, reason: str, ahead: str, behind: str) -> str:
    return compose_alert(
        i18n.t("alert.vault_push_stall", stalled_min=stalled_min, ahead=ahead, behind=behind),
        tail=i18n.t("alert.vault_push_stall_tail", reason=reason))


def _note_push_outcome(git, gitdir: Path | None, *, ok: bool, reason: str = "",
                       now: float | None = None) -> str | None:
    """Track the push-failure streak and page when it has lasted too long.

    State is ``<git dir>/macp/vault-push-stall.json``. It is inside the git
    dir, so it can never be committed and it belongs to this checkout only.
    A success deletes it and prints one recovery line, but only if a streak
    existed. A normal tick writes nothing. A failure keeps the streak's first
    timestamp. Once that is VAULT_PUSH_STALL_ALERT_AFTER_S old, it pages
    through notify_send (the Slack path every worker alert uses) with
    the cause and the ahead/behind counts, at most once per
    VAULT_PUSH_STALL_COOLDOWN_S. Returns the message sent, or None. Never raises.
    """
    if gitdir is None:
        return None
    path = gitdir / "macp" / "vault-push-stall.json"
    now = time.time() if now is None else now
    try:
        if ok:
            if path.exists():
                try:
                    first = float(json.loads(path.read_text(encoding="utf-8"))["first_fail_ts"])
                    print(f"vault-sync: push recovered after {int((now - first) // 60)}m "
                          "of failures")
                except (OSError, ValueError, KeyError, TypeError):
                    print("vault-sync: push recovered")
                path.unlink(missing_ok=True)
            return None
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            first = float(state.get("first_fail_ts") or now)
            notified = float(state.get("notified_ts") or 0.0)
        except (OSError, ValueError, TypeError, AttributeError):
            first, notified = now, 0.0
        msg = None
        if now - first >= VAULT_PUSH_STALL_ALERT_AFTER_S and \
                now - notified >= VAULT_PUSH_STALL_COOLDOWN_S:
            counts = git("rev-list", "--left-right", "--count", "origin/main...HEAD")
            parts = (counts.stdout or "").split() if counts.returncode == 0 else []
            behind, ahead = (parts if len(parts) == 2 else ["?", "?"])
            msg = _compose_vault_push_stall(int((now - first) // 60), reason or "unknown",
                                            ahead, behind)
            notify_send(msg)
            notified = now
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"first_fail_ts": first, "notified_ts": notified,
                                    "last_reason": reason}, ensure_ascii=False),
                        encoding="utf-8")
        return msg
    except Exception as exc:  # noqa: BLE001 - the alert must never break the tick
        print(f"vault-sync: push-stall bookkeeping failed — {exc}")
        return None


def sync_vault_state(paths: tuple[str, ...] = VAULT_SYNC_PATHS, _run=None) -> int:
    """Commit + push the tracked vault state. Returns the number of files synced.

    The v2 cutover moved scan_queue()'s upkeep into cmd_maintenance and left this
    behind, so nothing committed vault state between 2026-07-30 and 2026-08-05:
    53 ledger entries and 59 run episodes lived only on this Mac, and the
    ledger's whole reason for being tracked — surviving a host handoff — was
    quietly false for six days. Local operation is unaffected, which is exactly
    why nobody noticed.

    Best-effort and non-fatal: several hosts push this repo, so a rejected push
    integrates origin/main once (_integrate_origin_main) and is retried. Every
    step is checked and logged. Anything still failing leaves the commit local,
    and the next tick retries even with nothing new to commit. A failure streak
    older than 30 minutes pages (_note_push_outcome). Nothing here may raise into
    maintenance. `_run` is a test seam; tests inject a fake to drive the
    push/rebase/re-push race without a real remote.

    The whole sequence runs under the vault git lock (vault_git_lock.py) that
    the orchestrator's `_pull_main` and the git mailbox take too: interleaved
    with a pull, these same steps published a revert nobody made (2026-11-17).
    A tick that cannot get the lock within VAULT_SYNC_LOCK_TIMEOUT_S runs no
    git at all — one line, and the state waits on disk for the next tick.
    """
    with vault_git_lock(ROOT, VAULT_SYNC_LOCK_TIMEOUT_S) as held:
        if not held:
            print("vault-sync: vault git lock busy — skipping this tick")
            return 0
        return _sync_vault_state_locked(paths, _run)


def _sync_vault_state_locked(paths: tuple[str, ...], _run) -> int:
    """sync_vault_state's git sequence; the caller holds the vault git lock.

    Runs git only through its own `git` helper and calls nothing else that
    takes the lock: the lock is not re-entrant, so a nested acquire would wait
    on this very holder until the timeout and then skip."""
    run = _run or subprocess.run

    def git(*args: str) -> subprocess.CompletedProcess:
        return run(["git", *args], cwd=ROOT, capture_output=True,
                   text=True, timeout=120)

    try:
        # The vault is both the repo we commit AND the working tree stages run
        # in — they `git checkout` here, which is why restore_main exists. HEAD is
        # therefore not always main, and committing regardless drops ledger
        # entries and episodes onto a task branch while `push origin main` pushes
        # a main that does not contain them. PRs #40 and #41 both swallowed vault
        # state this way (2026-08-05), survivable only because they merged; an
        # abandoned branch would take that state with it. Deferring costs one
        # tick, and the state is still on disk for the next one.
        head = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if head != "main":
            print(f"vault-sync: HEAD is {head!r}, not main — deferring")
            return 0
        # HEAD is attached to main and this process holds the vault git lock, so
        # a rebase-merge / rebase-apply directory here belongs to no running
        # rebase (a live one keeps HEAD detached). Left alone it fails every
        # later rebase — 149 ticks on 2026-11-28 — so it is quit (never
        # aborted) before anything else runs. See _clear_stale_rebase.
        gitdir = _vault_git_dir(git)
        if gitdir is not None and not _clear_stale_rebase(git, gitdir):
            _note_push_outcome(git, gitdir, ok=False,
                               reason="stale rebase state could not be cleared")
            return 0
        # A pending merge turns the commit below into a MERGE commit: `git commit`
        # with MERGE_HEAD present inherits that second parent and publishes the
        # WORKING TREE as the merge's resolution. 2026-11-09: a tick's _pull_main
        # left MERGE_HEAD behind (its `merge --abort` rc was discarded) and the
        # next `chore: sync vault state (13 files)` (36655ee53) finalised it,
        # dropping both task md files that PR #412 had just merged in — the
        # orchestrator's close had left pre-merge bytes on disk, and this commit
        # recorded them as what the merge decided. The reflog action is
        # `commit (merge)`, written only for a commit concluding MERGE_HEAD.
        #
        # NOT redundant with the index guard below: a conflicted merge leaves the
        # index dirty and is already deferred there, but this one's index was back
        # at HEAD, so only the working tree was stale. Checked FIRST so the log
        # carries the precise diagnosis rather than the generic one.
        #
        # Deliberately not healed here: aborting a merge someone else started —
        # from a maintenance tick, in the tree stages run in — is a destructive
        # guess. Defer, name the ref, and leave the state on disk for whoever
        # resolves it. A successful merge or rebase clears these refs, so the
        # steady state never trips this; only a genuinely half-done one does.
        for ref in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD"):
            if git("rev-parse", "--verify", "--quiet", ref).returncode == 0:
                print(f"vault-sync: {ref} present (merge/rebase in progress) — "
                      "deferring rather than committing its resolution")
                return 0
        existing = [p for p in paths if (ROOT / p).exists()]
        if not existing:
            return 0
        # `git add -A` stages what is on disk, but `git commit` writes the WHOLE
        # index — so an index left behind at an older tree silently commits a
        # reverse diff of everything that landed since. 2026-09-25: main was
        # advanced by a ref-only move (a reflog entry with no message) while the
        # index and working tree stayed on the previous tree, and the next
        # tick's `chore: sync vault state (16 files)` (e056a1e35) deleted the
        # DanceMirror beta-publish wiring of 7ff78bb55 with no alarm at all — a
        # person found it and restored it by hand (05b1c4053).
        #
        # Judged by --quiet's RETURN CODE, and deliberately with no pathspec:
        # what got reverted lived OUTSIDE the synced paths, so a path-limited
        # comparison would wave the same accident through. Any non-zero rc
        # defers — 1 means the index differs, anything else means git could not
        # tell us, and neither may authorise a commit. Not healed automatically:
        # a `read-tree` here would throw away a person's staging.
        if git("diff", "--cached", "--quiet").returncode != 0:
            names = git("diff", "--cached", "--name-only").stdout.strip().splitlines()
            detail = f" — staged: {', '.join(names[:3])}" if names else ""
            print("vault-sync: index is not at HEAD (ref-only move or manual "
                  f"staging) — deferring rather than committing a reverse diff{detail}")
            return 0
        git("add", "-A", *existing)
        # 2026-11-17: a tick's `merge --autostash` reset the working tree to the
        # HEAD of that moment and its stash was never re-applied, so HEAD held a
        # just-committed task md while the disk held the bytes from before it.
        # The index was back at HEAD and nothing was mid-merge — both guards
        # above passed — and `add -A` staged the old bytes, which the next sync
        # commit (30f97a346) published as a revert nobody made.
        #
        # So: a staged path whose new blob is exactly what one of the last
        # STALE_REVERT_WINDOW commits on HEAD replaced is taken back out of the
        # index, named in one line, and every other path commits as usual.
        # Between `add -A` and the commit on purpose — only the staged blobs
        # say what this commit would publish. The disk is left alone: whether
        # the old bytes or the commit are right is a person's call, and the
        # refusal repeats each tick until they decide or the change scrolls
        # out of the window. If git cannot answer the check, nothing commits
        # unchecked: the index goes back to HEAD (the index guard above has
        # just proven it was there before `add -A`, so only this tick's staging
        # is undone — left staged, it would trip that guard on every later
        # tick) and the tick is deferred.
        refusals = _stale_revert_refusals(git, STALE_REVERT_WINDOW)
        if refusals is None:
            print("vault-sync: stale-revert check could not read git — "
                  "deferring rather than committing unchecked")
            git("reset", "-q")
            return 0
        if refusals:
            for path, commit in refusals:
                print(f"vault-sync: refusing stale revert of {path} "
                      f"(restores {commit[:12]}^ blob)")
            # :(top,literal) — from the repo root whatever the cwd, and no
            # glob expansion of a `*` or `[` that happens to be in a filename.
            unstaged = git("restore", "--staged", "--",
                           *(f":(top,literal){p}" for p, _c in refusals))
            if unstaged.returncode != 0:
                detail = (unstaged.stderr or unstaged.stdout or "").strip()
                print("vault-sync: could not unstage the refused path(s) — "
                      f"deferring: {detail}")
                git("reset", "-q")
                return 0
        staged = git("diff", "--cached", "--name-only").stdout.strip()
        n = len(staged.splitlines()) if staged else 0
        if n:
            commit = git("commit", "-m", f"chore: sync vault state ({n} files)")
            if commit.returncode != 0:
                # A hook (the vault's pre-commit guard), identity or a stray
                # index.lock can refuse the commit. Left staged, this tick's
                # `add -A` would trip the index guard above on every later
                # tick and stop the vault syncing — so it is undone like the
                # two deferrals above: the guard proved the index was at HEAD
                # before `add -A`, so `reset -q` touches only this tick's
                # staging, never the disk or a person's.
                git("reset", "-q")
                print("vault-sync: commit failed — unstaged this tick's changes, "
                      f"retrying next tick: {_git_detail(commit)}")
                return 0
        elif not _ahead_of_origin(git):
            return 0
        # With nothing new to commit, commits a failed push left behind are
        # still retried: a stalled vault whose daemons go quiet would otherwise
        # never retry the recovery below, nor reach the stall alert.
        if git("push", "origin", "main").returncode == 0:
            _note_push_outcome(git, gitdir, ok=True)
            return n
        # Another host pushed first. Integrate it and push again — every step
        # checked and logged in full, non-fatally (an unchecked rebase or
        # re-push used to leave main behind origin with nothing logged).
        ok, reason = _integrate_origin_main(git)
        if ok:
            repush = git("push", "origin", "main")
            if repush.returncode == 0:
                _note_push_outcome(git, gitdir, ok=True)
                return n
            reason = f"push still rejected after integrating origin/main — {_git_detail(repush)}"
            print(f"vault-sync: {reason}")
        _note_push_outcome(git, gitdir, ok=False, reason=reason)
        return n
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"vault-sync: error — {exc}")
        return 0


SILENCE_THRESHOLD_S = 6 * 3600
SILENCE_STATE_FILE = ROOT / "Worker" / "_state" / "silence-alert.json"
SILENCE_COOLDOWN_S = 12 * 3600


def check_dispatch_silence(now: float | None = None,
                           threshold_s: float = SILENCE_THRESHOLD_S) -> str | None:
    """Alert when the system has work queued and has stopped doing it.

    Everything significant found in 2026-08-05/06 failed the same way: silently.
    The vault went six days unsynced, the runner ran seven commits stale, three
    paper runs died, the brief went missing — none of it turned anything red, so
    each was found only by someone going to look. The trading watchdog is the one
    silence detector that exists, and it is the only reason yesterday's paper run
    was noticed at all. This is that watchdog for the task pipeline.

    Deliberately narrow, because a false alarm here trains you to ignore it:

    - Silent with NOTHING queued is correct, not a fault.
    - Silent because the usage guard is pacing is correct too — it is the guard
      working, and it can legitimately hold for hours.
    - Only "work is waiting, the guard is not the reason, and nothing has been
      dispatched in `threshold_s`" pages.
    - The guard was the reason until a moment ago is not a stall either. Idle
      time runs from the later of the last ledger change and the moment the
      guard's last hold lifted (`usage_guard.hold_lifted_at`). Measured from the
      ledger alone, a weekly pace hold that lifted at 12:33 was paged at 12:34
      as "14.9h without a dispatch", one second before the orchestrator
      dispatched (2026-12-16).

    Returns the message sent, or None. Never raises: this runs inside the
    maintenance tick.
    """
    now = time.time() if now is None else now
    try:
        from .orchestrator import tasks as _tasks
        from .orchestrator.state_store import open_state_store

        # open_state_store(ROOT).ledger() is Ledger(ROOT/Worker/assignments).
        assignments = list(open_state_store(ROOT).ledger().all())
        parked = {a.task_id for a in assignments if a.state == "awaiting_human"}
        # load_dispatchable() is a TODO-level view: status open + worker_mode auto.
        # A task can satisfy that and still be correctly idle, because its LEDGER
        # entry is parked awaiting a human — dispatch() refuses to re-send those.
        # Counting them as "queued" made the first real firing a false positive
        # (2026-08-07: both queued tasks were parked on PRs awaiting review, and
        # the system was behaving exactly as designed). Silence while everything
        # waiting is waiting on a HUMAN is correct, not a stall.
        pending = [t for t in _tasks.load_dispatchable() if t.slug not in parked]
        if not pending:
            return None                      # nothing dispatchable: silence is correct

        released = None
        try:                                 # guard pacing is a legitimate hold
            from todo_system import usage_guard
            decision = usage_guard.check()
            if not decision.get("allowed", True):
                return None
            released = usage_guard.hold_lifted_at(decision, now)
        except Exception:
            pass                             # guard unreadable -> keep checking

        from .orchestrator.orchestrator import _parse_ts
        stamps = [_parse_ts(a.updated_ts) for a in assignments if a.updated_ts]
        last = max((s for s in stamps if s), default=0.0)
        # The hours the guard spent holding are not idle: count from its release.
        idle = now - max(last, released or 0.0)
        if idle < threshold_s:
            return None

        if now - _read_silence_state() < SILENCE_COOLDOWN_S:
            return None                      # already paged; do not repeat hourly
        msg = _compose_dispatch_silence(len(pending), idle / 3600, threshold_s / 3600)
        notify_send(msg)
        _write_silence_state(now)
        return msg
    except Exception as exc:
        print(f"silence-check: error — {exc}")
        return None


def _read_silence_state() -> float:
    try:
        return float(json.loads(SILENCE_STATE_FILE.read_text(encoding="utf-8"))["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _write_silence_state(ts: float) -> None:
    try:
        SILENCE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        SILENCE_STATE_FILE.write_text(json.dumps({"ts": ts}), encoding="utf-8")
    except OSError:
        pass


STARVATION_STATE_FILE = ROOT / "Worker" / "_state" / "starvation-alert.json"
STARVATION_COOLDOWN_S = 24 * 3600
PLANNER_STATE_FILE = ROOT / "Worker" / "planner_state.json"
_IN_FLIGHT_STATES = frozenset({"dispatched", "accepted", "in_progress"})


def check_work_starvation(now: float | None = None) -> str | None:
    """Alert when the system has NO work and cannot find any on its own.

    The mirror image of `check_dispatch_silence`. That one pages when work is
    queued and nothing moves; this one pages when nothing is queued and the two
    things that feed the queue have both given up: the planner answered
    `exhausted` and discovery (its fallback) has no repo it could explore. From
    here nothing changes until a human writes a task — and an idle pipeline is
    exactly as quiet as a healthy one, so without this the only way to notice
    is to go and look.

    Fires only when ALL of these hold:

    - No dispatchable task, once ledger-parked (awaiting_human) rows are set
      aside — those are the human's queue, not the AI's.
    - Nothing in flight in the ledger. A running task will change the state
      when it finishes; let it.
    - The planner has evaluated the CURRENT state and said `exhausted`: its
      `last_run` is newer than the last ledger change. A verdict older than the
      last completion is stale — the planner tick (30 min) re-plans on every run
      completion, and paging before it had the chance is a false alarm.
    - Discovery could not create a task either (`discovery.candidate` is the
      read-only form of the gate `planner_tick.sh` runs after an exhausted plan).
    - Not paused: Worker/_state/PAUSED is a human saying "be idle".

    One page per STARVATION_COOLDOWN_S (a day). Returns the message sent, or
    None. Never raises: this runs inside the maintenance tick.
    """
    now = time.time() if now is None else now
    try:
        if (ROOT / "Worker" / "_state" / "PAUSED").exists():
            return None                      # idle on purpose

        from .orchestrator import discovery, tasks as _tasks
        from .orchestrator.orchestrator import _parse_ts
        from .orchestrator.state_store import open_state_store

        assignments = list(open_state_store(ROOT).ledger().all())
        parked = {a.task_id for a in assignments if a.state == "awaiting_human"}
        runnable = [t for t in _tasks.load_dispatchable() if t.slug not in parked]
        if runnable:
            return None                      # there is work; silence is not the issue
        in_flight = [a for a in assignments if a.state in _IN_FLIGHT_STATES]
        if in_flight:
            return None                      # something is running; wait for it

        planner = _read_planner_state()
        verdict = str(planner.get("verdict") or "").lower()
        if verdict != "exhausted":
            return None                      # planner may still create work
        planned_at = _parse_ts(planner.get("last_run") or "")
        stamps = [_parse_ts(a.updated_ts) for a in assignments if a.updated_ts]
        last_change = max((s for s in stamps if s), default=0.0)
        if not planned_at or planned_at < last_change:
            return None                      # verdict predates the latest change

        url, why = discovery.candidate(now=now)
        if url is not None:
            return None                      # discovery still has a project to explore

        if now - _read_starvation_state() < STARVATION_COOLDOWN_S:
            return None                      # already paged today

        since = dt.datetime.fromtimestamp(planned_at).strftime("%m-%d %H:%M")
        msg = _compose_starvation(since, why or "-", len(parked))
        notify_send(msg)
        _write_starvation_state(now)
        return msg
    except Exception as exc:
        print(f"starvation-check: error — {exc}")
        return None


def _read_planner_state() -> dict:
    try:
        d = json.loads(PLANNER_STATE_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_starvation_state() -> float:
    try:
        return float(json.loads(STARVATION_STATE_FILE.read_text(encoding="utf-8"))["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _write_starvation_state(ts: float) -> None:
    try:
        STARVATION_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STARVATION_STATE_FILE.write_text(json.dumps({"ts": ts}), encoding="utf-8")
    except OSError:
        pass


# Ships with the engine, so it is looked up under _ENGINE_ROOT (c-1).
HEALTH_REPORT_SCRIPT = _ENGINE_ROOT / "scripts" / "health_report.py"
_HEALTH_REPORT: Any = None
_HEALTH_REPORT_LOADED = False


def _health_report() -> Any:
    """`scripts/health_report.py` loaded by path, or None if it will not load.

    The staleness rule and the code-timestamp rule live there and are imported
    here, never re-implemented — one owner, so a fix cannot land on one copy only.

    The dependency is deliberately one-way. launchd runs health_report.py with a
    bare /usr/bin/python3 and no venv, so that module must stay stdlib-only and
    must never import todo_system; loading it by path is what keeps the arrow
    pointing this direction. A failure here is printed, not swallowed: the whole
    point of this code is that a silent regression looks exactly like health.
    """
    global _HEALTH_REPORT, _HEALTH_REPORT_LOADED
    if _HEALTH_REPORT_LOADED:
        return _HEALTH_REPORT
    _HEALTH_REPORT_LOADED = True
    try:
        import importlib.util

        src = HEALTH_REPORT_SCRIPT
        spec = importlib.util.spec_from_file_location("health_report", src)
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {src}")
        mod = importlib.util.module_from_spec(spec)
        # Registration must precede exec: @dataclass resolves its stringified
        # (future-annotations) field types via sys.modules[cls.__module__].
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        _HEALTH_REPORT = mod
    except Exception as exc:  # noqa: BLE001 - any import failure must not kill the tick
        print(f"daemon-restart: health_report unavailable — {exc}")
        _HEALTH_REPORT = None
    return _HEALTH_REPORT


def code_change_time() -> float | None:
    """Epoch seconds of the last commit touching the runtime code paths, or None
    if that cannot be read.

    The same judgment restart_stale_daemons makes, exposed under a name the
    runner can call: the runner drains itself between runs when the code has
    moved past the commit it started on, so it needs the identical answer from
    the identical owner (scripts/health_report.py — CODE_TIME_PATHS + the
    `git log -1` rule live there and are never re-implemented here).

    Fails open by contract. Every failure mode — health_report will not load, no
    git, an unreadable HEAD, the rule itself raising — returns None, which the
    callers read as "no change". The alternative is a guard that can kill the
    process holding the queue, which is strictly worse than a missed restart.
    """
    try:
        hr = _health_report()
        if hr is None:
            return None
        when = hr.gather_code_time()
        if when is None:
            return None
        return float(when.timestamp())
    except Exception:  # noqa: BLE001 - see the fail-open contract above
        return None


# Daemons that stay resident, so they hold whatever code was on disk when they
# started. Every other job here respawns per tick and picks up changes for free —
# which is exactly why this gap stayed invisible: most of the system self-updates.
RUNNER_LABEL = daemonctl.SECONDBRAIN_PREFIX + "runner.worker-default"
TODO_SYNC_LABEL = daemonctl.SECONDBRAIN_PREFIX + "todo-sync"
DASHBOARD_LABEL = daemonctl.SECONDBRAIN_PREFIX + "dashboard"
LONG_LIVED_LABELS = (RUNNER_LABEL, TODO_SYNC_LABEL, DASHBOARD_LABEL)

# Same switch, same path as orchestrator.py:111 and scripts/planner_tick.sh:35.
# A pause is a person saying stop; it outranks every other signal here.
PAUSED_FILE = WORKER_DIR / "_state" / "PAUSED"

RESTART_STATE_FILE = WORKER_DIR / "_state" / "daemon-restart.json"
# Per stale window, not per lifetime: a daemon that keeps reading as stale after
# three kickstarts has something wrong that another SIGTERM will not fix, and the
# daemon in question is the one that dispatches work.
RESTART_MAX_ATTEMPTS = 3
# The maintenance tick is 300s. A restarted process needs to come up and show a
# new start time in `ps` before the next judgment means anything, so attempts are
# spaced well past one tick to stop a stale reading from firing a second kill.
RESTART_COOLDOWN_S = 15 * 60

# A deferral is not a failure, so it must not spend the restart budget — but that
# is exactly why it can go on forever in silence. Observed 2026-08-18: todo-sync
# had been deferred 169 consecutive times across four days with `attempts` still
# at 0, so the cap above never engaged and nobody was ever told. A gate that can
# only ever say "busy" (see _todo_sync_idle) makes that the steady state, not the
# edge case.
#
# Measured in TIME, not in ticks. The 169 figure is meaningless without knowing
# the launchd interval, and pinning a count here would silently change meaning
# the day that interval is retuned. Notify once past the threshold, then re-nag
# on a period, because a one-shot alert that is missed leaves the system quietly
# broken for days.
DEFER_NOTIFY_AFTER_S = 6 * 3600
DEFER_RENOTIFY_EVERY_S = 24 * 3600


def restart_stale_daemons(labels: tuple[str, ...] = LONG_LIVED_LABELS,
                          now: float | None = None) -> list[str]:
    """Kickstart resident daemons whose code changed after they started.

    macp modifies its own source, and the thing that executes those tasks is a
    resident process. So a task can fix the runner, merge green, and change
    nothing: on 2026-08-06 the runner was 7 commits behind its own repo — including
    a security fix to the tool whitelist — because nothing restarts it and the
    manual restarts had simply stopped happening. Its verify stage tested the new
    code in the working tree while the daemon dispatching it ran the old.

    Both the "which paths count as code" and the "started before the code" rules
    come from scripts/health_report.py, which the weekly report already uses —
    this stage is the actuator for that judgment, not a second opinion.

    Best-effort: this runs from maintenance, which respawns per tick and therefore
    always carries current code itself.
    """
    restarted: list[str] = []
    now = time.time() if now is None else now
    if PAUSED_FILE.exists():
        print("daemon-restart: paused — Worker/_state/PAUSED present, nothing restarted")
        return restarted
    hr = _health_report()
    if hr is None:
        return restarted                  # the loader already printed the reason
    try:
        code_time = hr.gather_code_time()
        if code_time is None:
            print("daemon-restart: skipped — code timestamp unreadable")
            return restarted
        code_ts = int(code_time.timestamp())
        live = _resident_daemons(labels)
        stale = hr.stale_daemons({lb: started for lb, (_pid, started) in live.items()},
                                 code_time)

        state = _read_restart_state()
        if state is None:
            print("daemon-restart: state file unreadable — refusing to restart "
                  "(fail-closed); delete Worker/_state/daemon-restart.json to reset")
            return restarted
        # A label that is no longer stale did its job. Drop its history so the
        # next stale window starts from a full budget.
        changed = False
        for done in [lb for lb in state if lb not in stale]:
            del state[done]
            changed = True

        for label in stale:
            pid, _started = live[label]
            entry = state.get(label)
            if not isinstance(entry, dict) or entry.get("code_ts") != code_ts:
                # First sighting of this stale window: fresh budget. The three
                # defer_* fields are tracked separately from attempts on purpose
                # — see the deferral branch below.
                entry = {"attempts": 0, "last_ts": 0.0, "code_ts": code_ts,
                         "escalated": False, "deferrals": 0,
                         "first_defer_ts": 0.0, "defer_notified_ts": 0.0}
            try:
                attempts = int(entry.get("attempts", RESTART_MAX_ATTEMPTS))
                last_ts = float(entry.get("last_ts", now))
            except (TypeError, ValueError):
                attempts, last_ts = RESTART_MAX_ATTEMPTS, now   # unreadable = spent

            if attempts >= RESTART_MAX_ATTEMPTS:
                # Restarting the dispatcher in a loop stops the whole system, so
                # the budget is hard. Page once, then stay quiet: an alert that
                # repeats every tick only teaches you to ignore it.
                if not entry.get("escalated"):
                    entry["escalated"] = True
                    state[label] = entry
                    changed = True
                    print(f"daemon-restart: {label} still stale after {attempts} "
                          f"attempts — giving up, escalated")
                    try:
                        notify_send(_compose_daemon_restart_escalated(label, attempts))
                    except Exception as exc:  # noqa: BLE001 - print already surfaced it
                        print(f"daemon-restart: escalation notify failed — {exc}")
                continue

            if now - last_ts < RESTART_COOLDOWN_S:
                print(f"daemon-restart: {label} cooling down — "
                      f"{int(RESTART_COOLDOWN_S - (now - last_ts))}s to go")
                continue

            if not _daemon_idle(label, pid):
                # Not a failure — the code is still stale, we just refuse to kill
                # a live run for it. The next tick is five minutes away, and a
                # deferral must not spend the budget or a busy daemon would
                # exhaust its attempts without one restart ever being tried.
                #
                # `attempts` is deliberately NOT touched here. Counting deferrals
                # into the restart budget would let a merely-busy daemon burn all
                # three attempts without one restart being tried, so the streak
                # gets its own fields and its own alert.
                _note_restart_deferral(label, entry, now)
                state[label] = entry
                changed = True
                continue

            entry["attempts"] = attempts + 1
            entry["last_ts"] = now
            # A restart was actually attempted, so the deferral streak is broken.
            entry["deferrals"] = 0
            entry["first_defer_ts"] = 0.0
            entry["defer_notified_ts"] = 0.0
            state[label] = entry
            changed = True
            print(f"daemon-restart: {label} stale — kickstarting "
                  f"(attempt {attempts + 1}/{RESTART_MAX_ATTEMPTS})")
            r = daemonctl.restart(label, timeout=60)
            if r.returncode == 0:
                restarted.append(label)
            else:
                print(f"daemon-restart: {label} failed — {(r.stderr or '').strip()[:120]}")
        if changed:
            _write_restart_state(state)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        print(f"daemon-restart: error — {exc}")
    return restarted


def _note_restart_deferral(label: str, entry: dict, now: float) -> None:
    """Record one deferral on `entry` in place, and page if the streak is old.

    Split out of restart_stale_daemons because the counters it maintains are
    deliberately NOT the restart budget: a deferral means "not now", a failed
    attempt means "broken". Merging them would let a healthy busy daemon spend
    its three attempts on days when it was simply working (criterion 5).

    The alert is keyed on elapsed time rather than a count of deferrals — the
    launchd interval is a tunable, so a count would quietly change meaning the
    day it moves. Notify once past DEFER_NOTIFY_AFTER_S, then re-nag every
    DEFER_RENOTIFY_EVERY_S: one alert that gets
    missed is how 169 deferrals went unseen for four days.
    """
    try:
        deferrals = int(entry.get("deferrals", 0))
        first_ts = float(entry.get("first_defer_ts", 0.0))
        notified_ts = float(entry.get("defer_notified_ts", 0.0))
    except (TypeError, ValueError):
        # Unreadable counters must not silence the alert, and must not fake one
        # either: restart the streak from this tick.
        deferrals, first_ts, notified_ts = 0, 0.0, 0.0

    deferrals += 1
    if first_ts <= 0:
        first_ts = now
    stalled_s = max(0.0, now - first_ts)

    entry["deferrals"] = deferrals
    entry["first_defer_ts"] = first_ts

    print(f"daemon-restart: {label} busy — deferred "
          f"({deferrals}x over {int(stalled_s // 60)}m)")

    if stalled_s < DEFER_NOTIFY_AFTER_S:
        return
    if notified_ts > 0 and now - notified_ts < DEFER_RENOTIFY_EVERY_S:
        return

    entry["defer_notified_ts"] = now
    try:
        notify_send(_compose_daemon_restart_deferred(label, stalled_s, deferrals))
    except Exception as exc:  # noqa: BLE001 - print already surfaced it
        print(f"daemon-restart: deferral notify failed — {exc}")


def _read_restart_state() -> dict | None:
    """Per-label restart bookkeeping, or None when it cannot be trusted.

    None is fail-closed and callers must not restart on it. A counter that reads
    zero because the file is corrupt would re-SIGTERM the dispatcher every tick
    forever — which is the outage this cap exists to prevent, arrived at by a
    different road.
    """
    if not RESTART_STATE_FILE.exists():
        return {}
    try:
        data = json.loads(RESTART_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_restart_state(state: dict) -> None:
    try:
        RESTART_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        RESTART_STATE_FILE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
    except (OSError, TypeError):
        pass


def _resident_daemons(labels: tuple[str, ...]) -> dict[str, tuple[int, dt.datetime]]:
    """label -> (pid, process start time) for the labels holding a live PID now.

    The restart target set is exactly `labels` ∩ resident. Interval jobs
    (orchestrator, brief, health, macp-monitor) re-exec per tick and therefore
    already run current code, so they are never candidates — an unreadable start
    time is treated the same way, as not-at-risk, because restarting on a guess
    is worse than missing one window.
    """
    live: dict[str, tuple[int, dt.datetime]] = {}
    for label in labels:
        pid = _daemon_pid(label)
        if pid is None:
            continue              # not resident right now; it will start fresh
        started = _process_start_ts(pid)
        if started is None:
            continue
        live[label] = (pid, dt.datetime.fromtimestamp(started, tz=dt.timezone.utc))
    return live


def _pgrep(*args: str) -> str | None:
    """stdout of `pgrep`, or None when the answer is unknown.

    rc=1 is pgrep's "no match" — a real answer, and the one that means idle.
    Anything else (rc≥2, OSError, timeout) is an absence of information.
    """
    try:
        r = subprocess.run(["pgrep", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode in (0, 1) else None


def _runner_idle(pid: int) -> bool:
    """Idle iff the tick heartbeat, the ledger's job flag and the process table
    all say nothing is running.

    `kickstart -k` sends SIGTERM, so a wrong "idle" here does not delay a run, it
    kills one mid-stage. Hence the conservative AND, and hence every unreadable
    signal resolving to busy: missing a restart window costs five minutes, and the
    next tick comes around anyway.

    What this gate deliberately does NOT read is the ledger's in-flight STATE
    (dispatched/accepted/in_progress). Those rows record what the orchestrator
    DECIDED, not what is executing. Until 2026-11-25 the runner left every
    non-bypass envelope queued and un-acked while the usage guard held — so a
    `dispatched` row sat there for DAYS with no process behind it (it is now
    taken back to the queue after 30 minutes, but the row is still not a
    process). On 2026-08-21 that read as busy and deferred the runner restart
    73 times in 6 hours (moksori-2), i.e. the same can-never-restart failure
    _todo_sync_idle had. Each signal kept below answers something the state
    field cannot:

    - The tick heartbeat: is a stage executing RIGHT NOW? The runner writes it
      before `handle()` and re-touches it per stage; between ticks it is absent.
      Same four branches as _todo_sync_idle, for the same reasons: absent →
      idle, fresh → busy, older than RUNNER_HEARTBEAT_STALE_S → a corpse from a
      tick that died mid-pipeline and not work (reading a corpse as busy would
      rebuild the constant-False defect from another road), unreadable → busy.
    - `job_running`: a detached long_job OUTLIVES the tick that spawned it, so
      it has neither a heartbeat nor a `claude -p` — the ledger is its only
      witness, which is why this one row flag survives the cut.
    - A live `claude -p`: covers what the heartbeat misses — a stage spawned
      outside the runner loop, or a heartbeat write that silently failed.

    Residual window: between the orchestrator writing `dispatched` and the
    runner writing the heartbeat there is up to one poll interval (15s) where
    this answers idle. A SIGTERM landing in it kills the runner BEFORE the stage
    starts, and the envelope is still queued un-acked, so the restarted runner
    picks it straight back up — the benign half of at-least-once delivery, not
    a mid-stage kill.
    """
    try:
        from .orchestrator.assignment import Ledger

        root = WORKER_DIR / "assignments"
        rows = Ledger(root).all()
        # Ledger.all() SKIPS rows it cannot parse, and a silently dropped row is
        # indistinguishable from "no work". If any file did not come back, we do
        # not know what is in flight — and the one that failed to parse could be
        # the running one.
        if root.exists() and len(rows) != len(list(root.glob("*.json"))):
            return False
        for a in rows:
            # A DONE row's flag is a leftover nothing will ever reset (the
            # orchestrator closed it without a runner reply); honouring it
            # deferred the restart 63x in 6h on 2026-09-26. Every other state
            # (FAILED-deferred, re-DISPATCHED) can still front a live long_job.
            if a.job_running and a.state != "done":
                return False
    except Exception:  # noqa: BLE001 - an unreadable ledger cannot authorise a SIGTERM
        return False
    try:
        mtime = RUNNER_HEARTBEAT_PATH.stat().st_mtime
    except FileNotFoundError:
        pass                     # between ticks — the safe kickstart window
    except OSError:
        return False             # "I cannot tell" must not authorise a SIGTERM
    else:
        if (time.time() - mtime) <= RUNNER_HEARTBEAT_STALE_S:
            return False         # a stage is mid-flight
    out = _pgrep("-fl", "claude -p")
    return out is not None and not out.strip()


def _todo_sync_idle(pid: int) -> bool:
    """Idle iff the tick heartbeat says no sync is mid-write.

    History: until 2026-08-21 this gate read the process tree and was the
    constant False — launchd's pid is the `uv` WRAPPER whose python child is
    permanently resident, so `pgrep -P` always answered. todo-sync was deferred
    169x over four days (2026-08-18), then 359x over 30 hours (2026-08-21),
    and could never be restarted automatically. The process tree carries no
    usable signal for this daemon shape (see git history of this docstring for
    the full argument), so the tick itself reports:

    - cli.cmd_daemon writes TODO_SYNC_HEARTBEAT_PATH on tick entry and unlinks
      it on tick exit. Between ticks (the `time.sleep(interval)` steady state)
      the file is absent → idle → safe to kickstart.
    - Present and fresh → a sync is mid-write → busy. Wrong-idle here SIGTERMs
      a sqlite write, so presence wins whenever it plausibly means work.
    - Present but older than TODO_SYNC_HEARTBEAT_STALE_S → a corpse from a tick
      that died mid-write, not work (a tick is seconds). Reading a corpse as
      busy would rebuild the constant-False defect from another road, so the
      cutoff treats it as idle. The subsequent kickstart also clears the state:
      the daemon restarts and the next completed tick removes the file.
    - Unreadable (OSError other than absence) → busy. "I cannot tell" must not
      authorise a SIGTERM, matching _runner_idle's fail-closed convention.

    `pid` is unused but kept: IDLE_GATES callers pass it uniformly, and a
    per-label signature fork would push complexity into _daemon_idle for
    nothing.
    """
    del pid  # the heartbeat, not the process tree, is the signal
    try:
        mtime = TODO_SYNC_HEARTBEAT_PATH.stat().st_mtime
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return (time.time() - mtime) > TODO_SYNC_HEARTBEAT_STALE_S


def _dashboard_idle(pid: int) -> bool:
    """Always idle. scripts/macp_dashboard.py is a stateless, read-only HTTP
    server: it holds no in-flight write, so a SIGTERM only costs the ~3s polling
    gap until launchd/systemd relaunches it. It still needs an explicit gate
    because _daemon_idle fails closed — a LONG_LIVED_LABELS entry with no
    IDLE_GATES entry returns False on every tick and defers forever, never
    restarting (the exact gap this label was added to close).

    `pid` is unused but kept for the uniform IDLE_GATES gate(pid) call
    convention, matching _todo_sync_idle.
    """
    del pid  # a stateless server is idle by construction; nothing to probe
    return True


# A restart is only ever authorised by an explicit per-label idle test. A label
# with no entry here is never restarted: "I do not know what this daemon is
# doing" must not be grounds for sending it a SIGTERM.
IDLE_GATES = {RUNNER_LABEL: _runner_idle, TODO_SYNC_LABEL: _todo_sync_idle,
              DASHBOARD_LABEL: _dashboard_idle}


def _daemon_idle(label: str, pid: int) -> bool:
    gate = IDLE_GATES.get(label)
    if gate is None:
        return False
    try:
        return bool(gate(pid))
    except Exception as exc:  # noqa: BLE001 - never let a probe kill the tick
        print(f"daemon-restart: {label} idle check failed — {exc}")
        return False


def _daemon_pid(label: str) -> int | None:
    """Live PID behind a daemon label — launchd on the Mac, systemd --user on the
    cloud HQ (todo_system.daemonctl)."""
    return daemonctl.main_pid(label)


def _process_start_ts(pid: int) -> int | None:
    """Unix start time of `pid`, via ps. None when it cannot be read."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        if not out:
            return None
        return int(dt.datetime.strptime(out, "%a %b %d %H:%M:%S %Y").timestamp())
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


LOG_ROTATE_MAX_BYTES = 32 * 1024 * 1024
LOG_ROTATE_KEEP_BYTES = 4 * 1024 * 1024


def rotate_logs(log_dir: Path | None = None,
                max_bytes: int = LOG_ROTATE_MAX_BYTES,
                keep_bytes: int = LOG_ROTATE_KEEP_BYTES) -> list[str]:
    """Cap the daemon logs, which nothing was bounding (todo-sync.out.log reached
    35 MB, worker.out.log 20 MB). Returns the names rotated.

    COPY-then-TRUNCATE, not rename: launchd holds these files open via
    StandardOutPath, so a renamed file keeps receiving writes to the moved inode
    and the fresh one stays empty forever. Truncating in place keeps the inode,
    and launchd's descriptor is O_APPEND, so the next write lands at the new
    end-of-file rather than leaving a multi-megabyte hole.

    The tail is what has diagnostic value, so the last `keep_bytes` are carried
    into `<name>.1` and the rest is dropped — an archive that doubles the disk
    footprint would defeat the purpose.
    """
    d = Path(log_dir) if log_dir else ROOT / "logs"
    rotated: list[str] = []
    if not d.is_dir():
        return rotated
    for p in sorted(d.glob("*.log")):
        try:
            if p.stat().st_size <= max_bytes:
                continue
            with p.open("rb") as f:
                f.seek(-keep_bytes, os.SEEK_END)
                f.readline()           # drop the partial line at the cut point
                tail = f.read()
            p.with_suffix(".log.1").write_bytes(tail)
            os.truncate(p, 0)
            rotated.append(p.name)
        except OSError as exc:
            print(f"log-rotate: {p.name} — {exc}")
    return rotated


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Queue view registration and vault upkeep"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("scan-queue", help="Scan Todo/items/** and register worker_mode:auto tasks in Worker/queue.json")

    sub.add_parser(
        "maintenance",
        help="Vault upkeep only (vault sync and the other upkeep steps) — no dispatch.",
    )

    sub.add_parser("list", help="List all entries in Worker/queue.json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "scan-queue":
        return scan_queue()
    if args.command == "maintenance":
        return cmd_maintenance()
    if args.command == "list":
        return cmd_list()
    parser.error(f"unknown command: {args.command}")
    return 2  # unreachable


if __name__ == "__main__":
    raise SystemExit(main())
