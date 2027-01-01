#!/usr/bin/env python3
"""MaestroACP live status dashboard — a tiny local web page showing what the
control plane is doing right now.

    uv run python scripts/macp_dashboard.py            # serve on :8787, open browser
    uv run python scripts/macp_dashboard.py --port 9000 --no-open
    MACP_DASHBOARD_TOKEN=... uv run python scripts/macp_dashboard.py --host 0.0.0.0

Stdlib-only HTTP server. `/` serves the HTML shell; `/api/status` serves fresh
JSON that the page polls every few seconds; `/api/run?id=<run dir>` serves one
run's detail (stage rcs, artifact markdown, run.log tail) and `/api/task?slug=`
one task's (todo fields, ledger, task body, its runs) for the tap-through view.
`/graph` is an interactive view of graph_memory's typed edges, fed by
`/api/graph?as_of=<YYYY-MM-DD>` (read-only on `Memory/relations.sqlite`).
`POST /api/sms` is the phone's write-only SMS ingest (own `MACP_SMS_TOKEN`,
stored by `todo_system.sms`, never in the vault); a rejected ingest
(401/429/400/413) raises one notifier alert per kind per 6h
(`todo_system.sms.should_alert`). `POST /api/applog` is the same shape for beta
app builds' log batches (own `MACP_APPLOG_TOKEN`, stored by `todo_system.applog`
outside the vault, read with `macp-applog`). Reads the vault directly (ledger
assignments, run logs, agent liveness, todo.db) — no daemon changes.

Remote access: the vault is private (task titles, personal admin), so binding to
anything but loopback REQUIRES a shared secret in `MACP_DASHBOARD_TOKEN`. Open
`/?token=<secret>` once — it sets an HttpOnly cookie and every later request
(including the page's own `/api/status` polling) rides on it. `Authorization:
Bearer <secret>` works too. On loopback the token is optional. The intended
production shape on the HQ host is loopback + `tailscale serve` (HTTPS on the
tailnet); the token gate is the safety net for any other exposure path. Auth
failures are rate-limited per client (behind a loopback proxy: the rightmost
`X-Forwarded-For` hop, else `Tailscale-User-Login`, else the peer IP); while a
client is throttled even a correct token gets 429 until the window passes.
The one GET that needs no token is exactly `/healthz`: a fixed `ok` for liveness
probes (`scripts/devtunnel_watchdog.py`). It reads no state and is neither counted
as an auth failure nor throttled.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import functools
import glob
import hmac
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import webbrowser
from contextlib import contextmanager
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

_INSTALL_DIR = Path(__file__).resolve().parents[1]
# Run as `python scripts/macp_dashboard.py` puts scripts/ on sys.path, not the repo
# root — so `import todo_system` (registry/tasks enrichment) would silently fail.
import sys as _sys  # noqa: E402 — sys.path is set just below on purpose
if str(_INSTALL_DIR) not in _sys.path:
    _sys.path.insert(0, str(_INSTALL_DIR))
from todo_system import paths  # noqa: E402
from todo_system import sms  # noqa: E402
from todo_system.sqlite_ro import ro_uri  # noqa: E402
from todo_system import applog  # noqa: E402
from todo_system import i18n  # noqa: E402
from todo_system import not_before as _nb  # noqa: E402 — alias: is_deferred is taken below
from todo_system.orchestrator.assignment import display_state, is_deferred  # noqa: E402
# stdlib + atomic_io only — NOT orchestrator.orchestrator (engine-isolation).
from todo_system.orchestrator import agent_mode as _agent_mode  # noqa: E402
from todo_system.orchestrator.statuses import is_cancelled, is_closed  # noqa: E402
# Engine root through the resolver: dev checkout -> repo root (same value as the
# bootstrap above); wheel install -> todo_system/_engine, where scripts/ and
# .claude/commands ship in repo layout. The bootstrap only puts the engine on
# sys.path; this is the definition the rest of the module uses.
_INSTALL_DIR = paths.engine_root()
# Data root through the resolver: honours MACP_VAULT_ROOT / .macp/config.toml.
# The start= anchor is paths.vault_search_start(): the engine root in a checkout
# (byte-identical to the former Path(__file__).resolve().parent.parent when
# unset), None in an installed wheel so the cwd-upward search runs instead of
# anchoring on site-packages, which never holds a vault marker.
# When unset VAULT == _INSTALL_DIR (already on sys.path), so the guard below is a
# no-op and live behaviour is unchanged; an env redirect only adds the data root.
VAULT = paths.vault_root(start=paths.vault_search_start())
if str(VAULT) not in _sys.path:
    _sys.path.insert(0, str(VAULT))

ASSIGN = VAULT / "Worker" / "assignments"
RUNS = VAULT / "Worker" / "runs"
STATE = VAULT / "Worker" / "_state"
TODO_DB = VAULT / "Todo" / "todo.db"
ITEMS = VAULT / "Todo" / "items"
SESSIONS = VAULT / "Memory" / "sessions"
REGISTRY = VAULT / "Worker" / "agents" / "registry.yaml"
# Per-agent work|game mode (gitignored). Same file the orchestrator reads via
# agent_mode.state_path(Worker/) — game takes a heavy remote out of routing.
AGENT_MODE = _agent_mode.state_path(VAULT / "Worker")
# graph_memory's derived index (`python -m todo_system.graph_memory scan`). Read-only here.
RELATIONS_DB = VAULT / "Memory" / "relations.sqlite"

ACTIVE = ("dispatched", "in_progress")
# A worker took the task and its stages are executing — /api/status `running`.
# `dispatched` is NOT running: the task is assigned to a free slot and about to
# start, so it is the head of `waiting` (docs/dashboard-parity.md).
RUNNING = ("accepted", "in_progress")
# The default runner identity (systemd unit runs `--agent worker-default`). The
# server decides `active[].agent_is_default` from it so the web/app can drop the
# noisy "agent …" row line unless a non-default agent is running the task.
DEFAULT_RUNNER_AGENT = "worker-default"
STAGE_RE = re.compile(r"=== (\w+) \(rc=(\d+)\) ===")


# ---- collectors ------------------------------------------------------------

def _age_secs(ts: str) -> float | None:
    """Seconds since an ISO timestamp (None if unparseable)."""
    try:
        t = dt.datetime.fromisoformat(ts)
        now = dt.datetime.now(t.tzinfo) if t.tzinfo else dt.datetime.now()
        return (now - t).total_seconds()
    except (TypeError, ValueError):
        return None


def _iso_age(ts: str) -> str:
    """'3m', '2h', '1d' since an ISO timestamp (or '' if unparseable)."""
    s = _age_secs(ts)
    if s is None:
        return ""
    if s < 90:
        return f"{int(s)}s"
    if s < 5400:
        return f"{int(s / 60)}m"
    if s < 172800:
        return f"{int(s / 3600)}h"
    return f"{int(s / 86400)}d"


_PGREP_RECORD_RE = re.compile(r"^\d+ ")


def _vault_stage_markers(runs: Path) -> tuple[str, ...]:
    """Substrings that tie a stage argv to THIS vault: the orchestrator's absolute
    run_dir prefix (stages.py run metadata "- run_dir: `<RUNS>/<run-id>`").

    The trailing separator keeps a sibling vault whose path only adds a suffix
    (`/x/vault2`) from matching `/x/vault`. The resolved form is added when it
    differs, so a symlinked MACP_VAULT_ROOT resolved on one side only still
    matches.
    """
    def _resolved(p: Path) -> Path:
        try:
            return p.resolve()
        except OSError:
            return p

    return tuple(dict.fromkeys([f"{runs}{os.sep}", f"{_resolved(runs)}{os.sep}"]))


def _count_vault_stages(out: str, markers: tuple[str, ...]) -> int:
    """Count `pgrep -af "claude -p"` process records whose text carries a marker.

    Counted per process RECORD, not per line: a stage argv is the whole multi-line
    prompt and run_dir sits in the metadata block near its END. A pgrep that prints
    argv newlines raw splits one process over many lines, so a per-line
    `"claude -p" in line and RUNS in line` test would count zero real stages. A
    record starts at a `<pid> ` line containing "claude -p"; later lines that do
    not start a record are its continuation.
    """
    records: list[list[str]] = []
    for line in out.splitlines():
        if _PGREP_RECORD_RE.match(line) and "claude -p" in line:
            records.append([line])
        elif records:
            records[-1].append(line)
    return sum(1 for rec in records
               if any(m in "\n".join(rec) for m in markers))


def _worker_running() -> list[str]:
    """One marker per claude stage process of THIS vault running right now
    (best-effort via pgrep).

    `-a`, NOT `-l`: with `-f`, procps-ng's `-l` prints only the process NAME, so a
    live Implement stage comes back as "1696592 claude" — the `"claude -p" in line`
    filter below never matched and `worker_busy` was pinned False forever. The badge
    therefore read "유휴 (idle)" even with a stage 28 minutes into its run (observed
    2026-09-20). `-a` prints the full command line, which is what the filter needs.

    Scoped to this dashboard's VAULT: pgrep sees every `claude -p` on the host, so
    an empty scratch vault read "worker running — 3 claude stage(s)" from other
    vaults' processes (discovery 2026-10-25 smoke 2). A process counts only if its
    argv carries one of `_vault_stage_markers(RUNS)`. Brief runs and model
    probes (`claude -p ok`) carry no run_dir, so they are deliberately NOT counted —
    the badge means "a worker stage of this vault is running". Counting is per
    process record, not per line (see `_count_vault_stages`).

    The matched command lines are NOT returned: a stage's argv carries the entire
    prompt, and the caller only takes bool() of this. One sanitized marker per match
    keeps the count without dragging prompt text into /api/status.
    """
    try:
        out = subprocess.run(["pgrep", "-af", "claude -p"], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return []
    return ["claude -p"] * _count_vault_stages(out, _vault_stage_markers(RUNS))


# ---- worker-state derivation (why "idle"?) ---------------------------------
# The badge used to say only "유휴 (idle)". These helpers + the pure function
# below answer *why* it is idle. The two checkout helpers mirror
# orchestrator.py:_checkout_key / _checkout_label (2-line each) deliberately —
# importing the orchestrator here would drag the whole engine in and cross the
# engine-isolation gate; the duplication is pinned by tests instead.

_VAULT_CHECKOUT = "<vault>"

# worker_state enum, in priority order (first match wins). Kept in sync with the
# acceptance ladder: paused > hold > budget > running > post_run > waiting_serial
# > no_work.
WORKER_STATES = (
    "paused", "hold", "budget", "running",
    "post_run", "waiting_serial", "no_work",
)


def _checkout_key(payload: dict | None) -> str:
    """Which working tree a task runs in. External repos key on their clone URL
    (one checkout per repo); everything else keys on the vault. Mirror of
    orchestrator.py:_checkout_key."""
    return str((payload or {}).get("repo") or "") or _VAULT_CHECKOUT


def _checkout_label(key: str) -> str:
    """Short human name for a checkout key: the repo name of a clone URL
    (`.../some-app.git` -> `some-app`), else the key. Mirror of
    orchestrator.py:_checkout_label."""
    tail = key.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail.removesuffix(".git") or key


def determine_worker_state(
    *,
    stage_count: int,
    in_flight: list[dict],
    dispatchable_checkouts: list[str],
    paused: bool,
    usage_allowed: bool,
    runs_today: int,
    budget: int | None,
    cap: int = 1,
) -> tuple[str, str]:
    """Why is the worker in the state it is? Pure — no file/process/db I/O.

    Returns ``(worker_state, worker_state_detail)`` where ``worker_state`` is one
    of ``WORKER_STATES`` and ``worker_state_detail`` is a one-line gloss in ``ui_language()``
    carrying no prompt text or secrets.

    Inputs:
      - ``stage_count``: number of live claude stage processes.
      - ``in_flight``: in-flight ledger rows, each ``{"checkout", "label",
        "note"}`` (note already truncated upstream, prompt/secret-free).
      - ``dispatchable_checkouts``: checkout key of each auto-dispatchable
        candidate.
      - ``paused``: PAUSED file present.
      - ``usage_allowed``: usage-guard decision (``False`` == HOLD).
      - ``runs_today`` / ``budget``: daily_run_budget pacing; ``budget`` is
        ``None`` or ``0`` when unknown / unlimited (then ``budget`` never fires).
      - ``cap``: ``max_parallel_per_repo`` — how many runs may share ONE checkout
        at once. A checkout is "contended" (someone waits) only when its queued
        candidates EXCEED ``cap``. Defaults to 1 (serial), so an unknown profile
        keeps the historical behaviour.

    Priority ladder (first match wins): paused > hold > budget > running >
    post_run > waiting_serial > no_work.
    """
    if paused:
        return "paused", i18n.t("dash.state.paused")
    if not usage_allowed:
        return "hold", i18n.t("dash.state.hold")
    if budget and runs_today >= budget:
        return "budget", i18n.t("dash.state.budget", runs_today=runs_today, budget=budget)
    if stage_count >= 1:
        return "running", i18n.t("dash.state.running", n=stage_count)
    if in_flight:
        # stage 0 but a ledger row is still live: beta build / merge
        # post-processing finishing up. This is the salient state whether or not
        # candidates are queued behind it, so it sits above waiting_serial in the
        # ladder (real case ② scenario A: in-flight beta + same-repo candidate).
        labels = [r.get("label") or "?" for r in in_flight]
        if len(in_flight) == 1:
            note = (in_flight[0].get("note") or "")[:40]
            tail = f" — {note}" if note else ""
            return "post_run", i18n.t("dash.state.post_run_one", label=labels[0], tail=tail)
        uniq = sorted(set(labels))
        return "post_run", i18n.t("dash.state.post_run_many", n=len(in_flight),
                                  labels=", ".join(uniq))
    if dispatchable_checkouts:
        # stage 0, nothing in-flight: the orchestrator has not dispatched yet.
        # Candidates that collide on one checkout cannot all go (serial per
        # repo) — some wait on the others (real case ② scenario B: same-repo
        # candidates only). Distinct free checkouts are a pre-tick transition;
        # still waiting_serial per the 7-enum, with a detail saying dispatch is
        # imminent (see plan §design, transition case).
        waiters: dict[str, int] = {}
        for k in dispatchable_checkouts:
            waiters[_checkout_label(k)] = waiters.get(_checkout_label(k), 0) + 1
        contended = {lbl: n for lbl, n in waiters.items() if n > cap}
        if contended:
            parts = ", ".join(i18n.t("dash.state.contended_part", label=lbl, n=n)
                              for lbl, n in sorted(contended.items()))
            return "waiting_serial", i18n.t("dash.state.contended", parts=parts, cap=cap)
        return "waiting_serial", i18n.t("dash.state.next_tick", n=len(dispatchable_checkouts))
    return "no_work", i18n.t("dash.state.no_work")


def collect_assignments() -> list[dict]:
    rows = []
    for f in glob.glob(str(ASSIGN / "*.json")):
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception:
            continue
        ckey = _checkout_key(d.get("payload"))
        rows.append({
            "task": d.get("task_id", "?"),
            # Which working tree this row occupies — additive fields the
            # worker-state derivation reads; no existing consumer removes them.
            "checkout": ckey,
            "checkout_label": _checkout_label(ckey),
            # Display state: a FAILED row that is only waiting (checkout_busy /
            # job_running) reads "deferred", so it never lands in `attention`.
            # `deferred` repeats it as a bool for a client (the Android app)
            # that predates the new state value.
            "state": display_state(d) or "?",
            "deferred": is_deferred(d),
            "agent": d.get("agent_id", ""),
            # Heavy routing (additive): the default agent a heavy-remote task
            # comes back to, and the latest reroute away from a remote
            # ({agent, reason, ts, corr_id}); "" / None when not applicable.
            "fallback_agent": d.get("fallback_agent") or "",
            "rerouted_from": d.get("rerouted_from") or None,
            "refail": d.get("refail_count", 0),
            "capacity_limited": bool(d.get("capacity_limited")),
            "note": (d.get("last_note") or "")[:90],
            "updated": d.get("updated_ts", ""),
            "age": _iso_age(d.get("updated_ts", "")),
        })
    rows.sort(key=lambda r: r["updated"], reverse=True)
    return rows


def _run_summary(p: Path) -> dict:
    """One run dir → {run, slug, when, stages, artifacts} (the list-row shape)."""
    name = p.name
    slug = re.sub(r"^\d{8}T\d{6}-", "", name)
    log = p / "run.log"
    stages = []
    if log.exists():
        try:
            txt = log.read_text(encoding="utf-8", errors="replace")
        except Exception:
            txt = ""
        for m in STAGE_RE.finditer(txt):
            stages.append({"name": m.group(1), "rc": int(m.group(2))})
    arts = [a.name for a in p.iterdir() if a.suffix == ".md"] if p.exists() else []
    return {"run": name, "slug": slug, "when": name[9:15], "stages": stages,
            "artifacts": arts}


def collect_runs(limit: int = 14) -> list[dict]:
    dirs = sorted(glob.glob(str(RUNS / "2026*")), reverse=True)[:limit]
    return [_run_summary(Path(d)) for d in dirs]


# A run id is exactly a Worker/runs/ directory name — anything else (path
# separators, `..`, dotfiles) is rejected before touching the filesystem.
RUN_ID_RE = re.compile(r"^\d{8}T\d{6}-[A-Za-z0-9][A-Za-z0-9._-]*$")
# Stage artifacts in pipeline order; any other *.md in the run dir follows.
ARTIFACT_ORDER = ("quick.md", "delegate.md", "requirements.md",
                  "implementation_plan.md", "verify.md", "report.md")
ARTIFACT_MAX = 60_000   # chars per artifact sent to the client
LOG_TAIL_MAX = 8_000    # chars from the END of run.log (the latest stage is last)


@contextmanager
def _ro_conn(db_path: Path):
    """Read-only sqlite connection on `db_path`; yields None if the file doesn't
    exist. Guarantees close() even if the caller's queries raise (the callers
    below used to close only on the success path, leaking a connection on any
    mid-query exception)."""
    if not db_path.exists():
        yield None
        return
    con = sqlite3.connect(ro_uri(db_path), uri=True)
    try:
        yield con
    finally:
        con.close()


def _task_row(slug: str) -> dict:
    """The todo.db row of one task (empty dict if absent/unreadable)."""
    try:
        with _ro_conn(TODO_DB) as con:
            if con is None:
                return {}
            row = con.execute(
                "SELECT status, outcome, next_action, worker_mode, title, due, if_then, updated"
                " FROM tasks WHERE slug = ?", (slug,)).fetchone()
    except Exception:
        return {}
    if not row:
        return {}
    return {"status": row[0] or "", "outcome": row[1] or "",
            "next_action": row[2] or "", "worker_mode": row[3] or "",
            "title": row[4] or "", "due": row[5] or "", "if_then": row[6] or "",
            "updated": row[7] or ""}


def _ledger_row(slug: str) -> dict:
    """The task's worker-ledger entry (empty dict if none/unreadable)."""
    af = ASSIGN / f"{slug}.json"
    try:
        d = json.loads(af.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {"state": display_state(d), "deferred": is_deferred(d),
            "agent": d.get("agent_id", ""),
            "fallback_agent": d.get("fallback_agent") or "",
            "rerouted_from": d.get("rerouted_from") or None,
            "refail": d.get("refail_count", 0),
            "note": d.get("last_note") or "",
            "updated": d.get("updated_ts", ""),
            "age": _iso_age(d.get("updated_ts", ""))}


def collect_run_detail(run_id: str) -> dict | None:
    """Everything one run left behind — stage rcs, the stage artifacts' markdown,
    the tail of run.log, and the task/ledger context — for the tap-through detail
    view. None when the id is malformed or the run dir doesn't exist."""
    if not RUN_ID_RE.match(run_id or ""):
        return None
    p = RUNS / run_id
    if not p.is_dir():
        return None
    slug = re.sub(r"^\d{8}T\d{6}-", "", run_id)

    def _read(f: Path) -> str:
        try:
            return f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

    stages, log_tail, log_truncated = [], "", False
    log = p / "run.log"
    if log.exists():
        txt = _read(log)
        stages = [{"name": m.group(1), "rc": int(m.group(2))} for m in STAGE_RE.finditer(txt)]
        log_truncated = len(txt) > LOG_TAIL_MAX
        log_tail = txt[-LOG_TAIL_MAX:]

    mds = sorted((f for f in p.iterdir() if f.suffix == ".md" and f.is_file()),
                 key=lambda f: (ARTIFACT_ORDER.index(f.name)
                                if f.name in ARTIFACT_ORDER else len(ARTIFACT_ORDER), f.name))
    artifacts = []
    for f in mds:
        body = _read(f)
        artifacts.append({"name": f.name, "size": len(body),
                          "content": body[:ARTIFACT_MAX],
                          "truncated": len(body) > ARTIFACT_MAX})

    ledger = _ledger_row(slug)
    titles = _title_map()

    date = run_id[:8]
    return {
        "view": _run_view(p, slug, artifacts, stages, titles),
        "run": run_id, "slug": slug, "when": run_id[9:15],
        "date": f"{date[:4]}-{date[4:6]}-{date[6:8]}",
        "title": titles.get(slug, ""),
        "project": _project_map().get(slug) or _project_of(slug, "", []),
        "stages": stages,
        "task": _task_row(slug),
        "ledger": ledger,
        "artifacts": artifacts,
        "log_tail": log_tail,
        "log_truncated": log_truncated,
    }


# A task slug is a Todo/items/ file stem — no separators, no dotfiles.
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TASK_BODY_MAX = 30_000  # chars of the task file body (after frontmatter)
TASK_RUNS_MAX = 20      # newest runs listed for one task


def _run_view(run_dir: Path, slug: str, artifacts: list[dict], stages: list[dict],
              titles: dict) -> dict | None:
    """The readable `view` of a run (todo_system/detail_view.py), None if it fails:
    the raw fields still draw the screen."""
    try:
        from todo_system import detail_view, readable
        links = readable.Links(VAULT, titles, slug=slug)
        links.allowed = set(readable.linked_docs(readable.strip_frontmatter(
            readable.read_text(ITEMS / f"{slug}.md")), links))
        return detail_view.run_view(run_dir, artifacts, stages, links)
    except Exception as e:
        logger.warning("run view failed run=%s err=%s", run_dir.name, type(e).__name__)
        return None


def _detail_cards(slug: str) -> tuple[dict | None, dict | None]:
    """(decision, triage): the cards this task's list row carries, for its detail
    screen. Same functions as _attach_decisions / _attach_triage, one task."""
    from todo_system.orchestrator import triage as _tri
    if slug in _umbrellas_in_progress():
        return None, None
    decision = _tri.decision_card(slug, items_dir=ITEMS)
    facts = _tri.gather(slug, assign_dir=ASSIGN, items_dir=ITEMS, runs_dir=RUNS,
                        vault_root=VAULT, registry=_registry_or_none())
    if decision is None and facts is not None and facts.get("state") == "awaiting_human":
        decision = _tri.run_decision_card(facts)
    return decision, _tri.diagnose(facts) if facts is not None else None


def _dep_status(slug: str) -> dict[str, str]:
    """{depends_on slug: its todo status}, in file order."""
    statuses = _todo_status_map()
    return {d: statuses.get(d) or "" for d in _task_depends_on(slug)}


def _task_view(slug: str, text: str, task: dict, ledger: dict, titles: dict,
               run_dirs: list[Path]) -> dict | None:
    """The readable `view` of a task (todo_system/detail_view.py), None if it fails."""
    try:
        from todo_system import detail_view
        from todo_system.session_log import parse_frontmatter
        md = parse_frontmatter(text)[0] if text else {}
        nb = md.get("not_before")
        decision, triage = _detail_cards(slug)
        return detail_view.task_view(
            slug, text, md=md, task=task, ledger=ledger, vault=VAULT, titles=titles,
            dep_status=_dep_status(slug),
            later=_nb.display_not_before(nb) if _nb.is_deferred(nb) else "",
            run_dirs=run_dirs, umbrella=slug in _umbrellas_in_progress(),
            decision=decision, triage=triage)
    except Exception as e:
        logger.warning("task view failed task=%s err=%s", slug, type(e).__name__)
        return None


def collect_doc(slug: str, path: str) -> dict | None:
    """One note a task links to, for /api/doc; None for anything else."""
    if not SLUG_RE.match(slug or "") or not (ITEMS / f"{slug}.md").is_file():
        return None
    from todo_system import detail_view, readable
    return detail_view.doc_view(slug, path, md_text=readable.read_text(ITEMS / f"{slug}.md"),
                                vault=VAULT, titles=_title_map())


def collect_task_detail(slug: str) -> dict | None:
    """One task for the tap-through view from the human/attention/active lists:
    todo fields, ledger entry, the task file body (frontmatter stripped), and the
    task's runs (newest first) to drill into. None for a malformed slug or a
    task nothing knows about."""
    if not SLUG_RE.match(slug or ""):
        return None
    task, ledger = _task_row(slug), _ledger_row(slug)
    body = text = ""
    f = ITEMS / f"{slug}.md"
    if f.is_file():
        try:
            text = body = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            body = ""
        m = re.match(r"^---\n.*?\n---\n?", body, re.S)
        if m:
            body = body[m.end():]
        body = body.strip()
    # `*-<slug>` also matches runs of any slug ENDING in -<slug>; keep exact ones.
    dirs = sorted((d for d in glob.glob(str(RUNS / f"*-{slug}"))
                   if re.fullmatch(r"\d{8}T\d{6}-" + re.escape(slug), Path(d).name)),
                  reverse=True)[:TASK_RUNS_MAX]
    if not (task or ledger or body or dirs):
        return None
    runs = [_run_summary(Path(d)) for d in dirs]
    titles = _title_map()
    return {
        "slug": slug,
        "view": _task_view(slug, text, task, ledger, titles, [Path(d) for d in dirs]),
        "title": task.get("title") or titles.get(slug, ""),
        "project": _project_map().get(slug) or _project_of(slug, "", []),
        "task": task,
        "ledger": ledger,
        "body": body[:TASK_BODY_MAX],
        "body_truncated": len(body) > TASK_BODY_MAX,
        "runs": runs,
    }


def _mode_fields(modes: dict, agent_id: str) -> dict:
    """`mode` / `mode_since` / `mode_reason` for one /api/status agent row."""
    e = modes.get(agent_id) or {}
    return {"mode": e.get("mode", _agent_mode.WORK), "mode_since": e.get("since"),
            "mode_reason": e.get("reason", "")}


def collect_agents() -> list[dict]:
    seen = {}
    sp = STATE / "agent_seen.json"
    if sp.exists():
        try:
            seen = json.loads(sp.read_text(encoding="utf-8"))
        except Exception:
            seen = {}
    try:
        modes = _agent_mode.read_modes(AGENT_MODE)
    except Exception:  # read_modes never raises; belt and braces for /api/status
        modes = {}
    agents = []
    try:
        from todo_system.orchestrator.registry import load_registry
        reg = load_registry(str(REGISTRY))
        for a in reg.agents:
            # humans are not heartbeat subjects — `agents` carries runners only, so a
            # stale `alice … 10d 전` row can't read as "did a person die?". Same rule as
            # Orchestrator.agent_liveness(); judged by is_human, never a string compare.
            if a.is_human:
                continue
            last = seen.get(a.id, "")
            age = _iso_age(last)
            secs = _age_secs(last)
            agents.append({"id": a.id, "kind": a.kind, "host": getattr(a, "host", "") or "",
                           "projects": list(getattr(a, "projects", []))[:6],
                           "last_seen": last, "age": age,
                           "alive": secs is not None and secs < 600,
                           **_mode_fields(modes, a.id)})
    except Exception:
        # Registry unreadable (missing file, no PyYAML, bad YAML): nothing tells us who
        # is human, so fall open and expose every seen key as before — losing runner
        # liveness is worse than one stale human row. Pinned by
        # AgentsExcludeHumans.test_registry_unreadable_falls_back_to_every_seen_key.
        for aid, last in seen.items():
            age = _iso_age(last)
            secs = _age_secs(last)
            agents.append({"id": aid, "kind": "?", "host": "", "projects": [],
                           "last_seen": last, "age": age,
                           "alive": secs is not None and secs < 600,
                           **_mode_fields(modes, aid)})
    return agents


# every worker_mode the orchestrator dispatches on its own (orchestrator.tasks
# DISPATCHABLE_MODES) — `discover` rows are worker-run too, not a person's job.
AUTO_MODES = ("auto", "delegate", "quick", "discover")
# "사람 몫" rows due within this many days (or overdue) — plus pipeline-parked ones —
# are `urgent` and shown up top; the rest fold away under the life/dev details.
URGENT_DAYS = 3
WHY_ORDER = {"parked": 0, "owned": 1, "todo": 2, "blocked": 3, "manual": 4, "backlog": 5}
# Fallback only (see _category): tags that mark a repo-less task as a dev/coding
# project. The primary dev signal is now a `repo:` anywhere in the ancestor chain
# (any declared coding project, no special tag needed); these catch repo-less dev
# leaves (ai-stock-6/7 · dancemirror · tennis-macro) that no ancestor declares.
DEV_TAGS = {"side-project", "sideproject", "project", "app", "bug", "game", "meta",
            "infra", "ops", "macp", "worker", "ai-stock-trading"}

# (path, mtime) → repo cache so a 3s poll re-reads a task file only when it changes.
_REPO_CACHE: dict[str, tuple[float, str | None]] = {}


def _task_repo(slug: str) -> str | None:
    """The `repo:` frontmatter of Todo/items/<slug>.md (None if absent/unreadable),
    cached per (path, mtime). Any parse/import error is swallowed → None, so the
    dashboard never breaks and classification degrades safely to the tag fallback."""
    p = ITEMS / f"{slug}.md"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return None
    hit = _REPO_CACHE.get(slug)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    repo = None
    try:
        from todo_system.orchestrator.repos import read_task_repo
        repo, _ = read_task_repo(p)
    except Exception:
        repo = None
    _REPO_CACHE[slug] = (mtime, repo)
    return repo


# (path, mtime) → depends_on cache, same shape as _REPO_CACHE. todo.db has NO
# depends_on column, so the dashboard has to read the task markdown like
# orchestrator.tasks.load_blocked does; the cache is what keeps that off the 3s
# poll's hot path.
_DEPS_CACHE: dict[str, tuple[float, list[str]]] = {}


def _task_depends_on(slug: str) -> list[str]:
    """The `depends_on:` slugs of Todo/items/<slug>.md ([] if absent/unreadable).

    Normalised through the same two helpers the orchestrator uses, so
    `[[slug|alias]]` resolves to the bare slug and a dep can actually be matched
    against a status row. Any parse/import error degrades to [] — a dashboard
    must never break on one bad task file.
    """
    p = ITEMS / f"{slug}.md"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return []
    hit = _DEPS_CACHE.get(slug)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    deps: list[str] = []
    try:
        from todo_system.orchestrator.repos import read_task_depends_on
        from todo_system.orchestrator.tasks import _dep_slug
        deps = [d for d in (_dep_slug(x) for x in read_task_depends_on(p)) if d]
    except Exception:
        deps = []
    _DEPS_CACHE[slug] = (mtime, deps)
    return deps


def _repo_in_chain(slug: str, parent_map: dict[str, str]) -> bool:
    """True if the task or any ancestor declares a `repo:` — the structural
    'this is a coding project' signal, so a worker-made review-* child inherits its
    project's repo. Cycle-guarded, depth-capped (parent chains are shallow)."""
    seen: set[str] = set()
    cur = slug
    for _ in range(8):
        if not cur or cur in seen:
            break
        seen.add(cur)
        if _task_repo(cur):
            return True
        cur = parent_map.get(cur, "")
    return False


# A "결정 필요" row is a task someone has to *decide* — marked explicitly with the
# `decision` tag or `needs_decision: true` frontmatter (docs/dashboard-parity.md
# "human why"). (path, mtime) → flag cache, same shape as _REPO_CACHE.
DECISION_TAG = "decision"
_DECISION_CACHE: dict[str, tuple[float, bool]] = {}
_TRUTHY = {"true", "yes", "1", "on"}


_UNBLOCK_CACHE: dict[str, tuple[float, bool]] = {}


def _worker_takes_over_on_unblock(slug: str) -> bool:
    """True when a `worker_mode: blocked` task's completed chain hands it to a
    WORKER, not a person: `on_unblock:` (default `auto`, as task_deps reads it) is
    a worker mode, there is no `human_gate`, and `auto_activate` is not off. The
    orchestrator flips such a task within a tick, so its deps-ready moment is
    nobody's turn — counting it as 결정/🔥 urgent was noise (2026-11-17: three
    WorldGraph leaves sat there for a few minutes). Cached per (path, mtime);
    any read/parse error answers False, which keeps the old (urgent) behaviour."""
    p = ITEMS / f"{slug}.md"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return False
    hit = _UNBLOCK_CACHE.get(slug)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    flag = False
    try:
        from todo_system.session_log import parse_frontmatter
        fm, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))

        def _v(key: str) -> str:
            return str(fm.get(key) or "").split("#")[0].strip().strip("'\"").lower()

        on_unblock = _v("on_unblock") or "auto"
        flag = (on_unblock in AUTO_MODES
                and _v("human_gate") not in _TRUTHY
                and _v("auto_activate") not in ("false", "no", "0", "off"))
    except Exception:
        flag = False
    _UNBLOCK_CACHE[slug] = (mtime, flag)
    return flag


def _needs_decision(slug: str) -> bool:
    """The `needs_decision:` frontmatter of Todo/items/<slug>.md as a bool, cached
    per (path, mtime). A missing file or any parse error is swallowed → False, so
    the row degrades safely to a plain to-do instead of breaking the dashboard."""
    p = ITEMS / f"{slug}.md"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return False
    hit = _DECISION_CACHE.get(slug)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    flag = False
    try:
        from todo_system.session_log import parse_frontmatter
        fm, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        v = fm.get("needs_decision")
        flag = v is True or str(v).strip().strip("'\"").lower() in _TRUTHY
    except Exception:
        flag = False
    _DECISION_CACHE[slug] = (mtime, flag)
    return flag


# A to-do with a calendar time block still ahead of it (`scheduled: "YYYY-MM-DD
# HH:MM~HH:MM"`) is planned, not urgent: the calendar already holds it, and
# counting it under 결정 · 🔥 급한 것 made the header number mean "study blocks
# booked for tomorrow" (2026-11-04). Once the block's end passes with the task
# still open, the row is urgent again. (path, mtime) → end cache, as above.
_PLANNED_CACHE: dict[str, tuple[float, dt.datetime | None]] = {}


def _planned_block_end(slug: str) -> dt.datetime | None:
    """End of the `scheduled:` time block in Todo/items/<slug>.md (naive local time),
    None for no block, a date-only value, or any read/parse error."""
    p = ITEMS / f"{slug}.md"
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return None
    hit = _PLANNED_CACHE.get(slug)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    end = None
    try:
        from todo_system.session_log import parse_frontmatter
        from todo_system.calendar_sync import _parse_scheduled_value
        fm, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
        day, _start, stop = _parse_scheduled_value(str(fm.get("scheduled") or "").strip().strip("'\""))
        if day and stop:
            end = dt.datetime.combine(dt.date.fromisoformat(day),
                                      dt.time.fromisoformat(stop.zfill(5)))
    except Exception:
        end = None
    _PLANNED_CACHE[slug] = (mtime, end)
    return end


def _planned_ahead(slug: str, now: dt.datetime) -> bool:
    """True while the task's calendar time block has not ended yet."""
    end = _planned_block_end(slug)
    return end is not None and now < end


def _is_decision(tags: str, slug: str) -> bool:
    """True if the task is a decision: a `decision` tag (no file read) or
    `needs_decision: true` frontmatter. Explicit markers only — title/next_action
    prose is never read."""
    t = {x.strip().lower() for x in (tags or "").split(",")}
    if DECISION_TAG in t:
        return True
    return _needs_decision(slug)


def _category(tags: str, repo_present: bool = False, human_owned: bool = False) -> str:
    """dev vs 현생(life). Priority: repo-in-chain → dev (a declared coding project,
    no special tag needed); else a registry human-owner → life (personal admin —
    withdrawal / job / email); else the DEV_TAGS tag fallback (repo-less dev leaves
    stay dev, cv-* stay life)."""
    if repo_present:
        return "dev"
    if human_owned:
        return "life"
    t = {x.strip().lower() for x in (tags or "").split(",")}
    return "dev" if (t & DEV_TAGS) else "life"


def collect_deps() -> list[dict]:
    """Cross-project dependency graph — projects with a provides/depends_on/consumer
    relationship, so an upstream change's blast radius is visible."""
    try:
        from todo_system.macp import deps as D
        nodes = D.scan()
        down = D.downstream_edges(nodes)
        out = []
        for name in sorted(nodes):
            n = nodes[name]
            consumers = sorted(down.get(name, set()))
            if n.provides or n.depends_on or consumers:      # only linked projects
                out.append({"name": name, "provides": n.provides,
                            "depends_on": n.depends_on, "consumers": consumers})
        return out
    except Exception:
        return []


def _parse_date(v) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(v or "").strip()[:10])
    except ValueError:
        return None


def _is_urgent(why: str, due: str, today: dt.date, *, deps_ready: bool = False) -> bool:
    """parked (a PR/decision the pipeline is waiting on), a chain that just became
    this person's turn, or due ≤ today+URGENT_DAYS.

    `blocked` is never urgent — it waits on something else (often depends_on
    worker leaves that auto-unblock it), so a near due date isn't a person's
    action yet.

    `deps_ready` (2026-11-09) wins over the due date entirely: a task whose every
    dependency just closed IS the thing to do now, and most such tasks carry no
    `due` at all — gating them on one would leave the alert's dashboard half
    silent. Keyword-only with a False default, so every pre-existing caller
    behaves exactly as before.
    """
    if deps_ready:
        return True
    if why == "blocked":
        return False
    d = _parse_date(due)
    return why == "parked" or (d is not None and d <= today + dt.timedelta(days=URGENT_DAYS))


LIVE_PROJECT = ("open", "waiting", "blocked")
# "… (부모)" / "… (parent)" → "…";  "… (KIS, parent)" → "… (KIS)"
_PARENT_TITLE_RE = re.compile(r"\s*[(（]\s*(?:부모|parent)\s*[)）]\s*$|,\s*(?:부모|parent)\s*(?=[)）]\s*$)")


def collect_projects(assignments: list[dict]) -> list[dict]:
    """Top-level projects at a glance: every live (open/waiting/blocked) task with no
    *live* parent of its own that is a parent — is_parent=1 or some task names it as
    parent_slug (e.g. advote-voting, whose kids link by `parent:` only). A parent
    whose own parent is already done/cancelled (or unknown) is a root too: a
    hand-split umbrella under a closed root (mulkko-121-block-editor under the done
    mulkko-pivot-project, 2026-10-19) used to fall through to the human list. One row per
    project with its subtree's leaf progress and how many of its tasks the worker is
    running / has parked. These rows are the umbrella, not work a person picks up, so
    collect_status passes their slugs to collect_human, which leaves them out.

    Order: a project with a task running now first, then `priority` (high first),
    then the subtree's latest activity (newest of run dir, ledger update, task md
    `updated`, linked session journal `updated`) — so hand work on a project whose
    worker runs are old still reads as recent."""
    rows = []
    try:
        with _ro_conn(TODO_DB) as con:
            if con is None:
                return rows
            con.row_factory = sqlite3.Row
            cols = {c[1] for c in con.execute("PRAGMA table_info(tasks)")}
            prio = "priority" if "priority" in cols else "NULL"   # older DBs lack it
            upd = "COALESCE(updated,'')" if "updated" in cols else "''"
            tasks = {r["slug"]: dict(r) for r in con.execute(
                f"SELECT slug, title, status, COALESCE(parent_slug,'') parent, {prio} prio, "
                f"{upd} upd, "
                "COALESCE(is_parent,0) is_parent, COALESCE(next_action,'') next_action, "
                "COALESCE(due,'') due, COALESCE(worker_mode,'') wm, "
                "COALESCE(tags,'') tags FROM tasks")}
    except Exception:
        return rows
    kids: dict[str, list[str]] = {}
    for slug, t in tasks.items():
        if t["parent"] and t["parent"] != slug:
            kids.setdefault(t["parent"], []).append(slug)
    state = {r["task"]: r for r in assignments}
    last = _last_activity(assignments)
    for s, t in tasks.items():                     # hand edits: the md's `updated`
        _bump(last, s, _activity_when(t["upd"]))
    for s, when in _session_activity().items():    # hand sessions (Memory/sessions)
        if s in tasks:
            _bump(last, s, when)
    for slug, t in tasks.items():
        if (t["status"] not in LIVE_PROJECT or _live_parent(t["parent"], tasks)
                or not (t["is_parent"] or kids.get(slug))):
            continue
        done = total = active = attn = 0
        seen, stack = {slug}, list(kids.get(slug, []))
        latest = last.get(slug)
        while stack:                               # whole subtree, cycle-guarded
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            if c in last and (latest is None or last[c] > latest):
                latest = last[c]
            ct = tasks.get(c) or {}
            st = ct.get("status", "")
            a = state.get(c)
            if a and not is_closed(st):
                if a["state"] in ACTIVE:
                    active += 1
                elif (a["state"] in ("awaiting_human", "failed")
                      and not _has_open_child(c, kids, tasks)):
                    attn += 1          # an umbrella whose kids are open is not waiting
            if kids.get(c):
                stack.extend(kids[c])
                continue                           # progress counts leaves only
            if is_cancelled(st):                   # both spellings leave the total
                continue
            total += 1
            done += st == "done"
        rows.append({"slug": slug,
                     "title": _PARENT_TITLE_RE.sub("", t["title"] or "") or slug,
                     "project": _root_label(_top_ancestor(slug, tasks)),
                     "status": t["status"], "worker_mode": t["wm"],
                     # additive: server decides open vs. held so the client can fold
                     # waiting/blocked umbrellas under a collapsed "보류" toggle.
                     "on_hold": t["status"] in ("waiting", "blocked"),
                     "action": t["next_action"][:110],
                     "due": t["due"] if _parse_date(t["due"]) else "",
                     "leaves_done": done, "leaves_total": total,
                     "active": active, "attention": attn,
                     "priority": t["prio"],
                     "last_activity": latest.isoformat(timespec="seconds") if latest else "",
                     "last_age": _iso_age(latest.isoformat()) if latest else ""})
    rows.sort(key=lambda r: r["last_activity"], reverse=True)   # newest first …
    rows.sort(key=lambda r: (-r["active"], -(r["priority"] or 0)))  # … stable under these
    return rows


def _live_parent(parent: str, tasks: dict[str, dict]) -> bool:
    """True when `parent` names a task that is itself still live (open/waiting/blocked).
    A done/cancelled or unknown parent does not make its child a mid-level node."""
    return bool(parent) and (tasks.get(parent) or {}).get("status") in LIVE_PROJECT


def _top_ancestor(slug: str, tasks: dict[str, dict]) -> str:
    """The root of `slug`'s parent chain (closed ancestors included) — the chip label
    source, so a project row under a done root keeps the tree's colour and name."""
    cur, depth = slug, 0
    while depth < 20:
        par = (tasks.get(cur) or {}).get("parent") or ""
        if not par or par == cur or par not in tasks:
            return cur
        cur, depth = par, depth + 1
    return cur


def _has_open_child(slug: str, kids: dict[str, list[str]], tasks: dict[str, dict]) -> bool:
    return any(not is_closed((tasks.get(k) or {}).get("status"))
               for k in kids.get(slug, []))


def _umbrellas_in_progress() -> set[str]:
    """Parents with at least one open child — umbrellas whose children carry the work.

    Such a parent's ledger row can read awaiting_human (a 0-commit run whose only
    output was the split ends `result-no-pr`), but nobody has anything to do on it
    until its children finish; the orchestrator closes it then."""
    try:
        from todo_system.orchestrator.tasks import parents_with_open_children
        return parents_with_open_children(TODO_DB)
    except Exception:
        return set()


def _last_activity(assignments: list[dict]) -> dict[str, dt.datetime]:
    """{slug: latest local naive datetime} from run dir names (YYYYMMDDTHHMMSS-<slug>)
    and ledger updated_ts — one directory listing, no file reads."""
    out: dict[str, dt.datetime] = {}

    def bump(slug: str, when: dt.datetime | None):
        if when and (slug not in out or when > out[slug]):
            out[slug] = when
    try:
        names = os.listdir(RUNS)
    except OSError:
        names = []
    for n in names:
        ts, _, slug = n.partition("-")
        if slug:
            try:
                bump(slug, dt.datetime.strptime(ts, "%Y%m%dT%H%M%S"))
            except ValueError:
                pass
    for r in assignments:
        try:
            t = dt.datetime.fromisoformat(r.get("updated") or "")
        except ValueError:
            continue
        bump(r["task"], t.astimezone().replace(tzinfo=None) if t.tzinfo else t)
    return out


def _bump(out: dict[str, dt.datetime], slug: str, when: dt.datetime | None):
    """Raise out[slug] to `when` — never lowers an existing value."""
    if when and (slug not in out or when > out[slug]):
        out[slug] = when


def _parse_when(raw) -> dt.datetime | None:
    """Local naive datetime from an ISO date/datetime ('' / '-' / junk → None). A bare
    YYYY-MM-DD (task md `updated`) reads as that day's 00:00, so a same-day run time
    still wins over it."""
    raw = str(raw or "").strip()
    if not raw or raw == "-":
        return None
    try:
        t = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def _activity_when(raw) -> dt.datetime | None:
    """_parse_when, minus future times (they would render a negative age)."""
    t = _parse_when(raw)
    return t if t is not None and t <= dt.datetime.now() else None


# path → (mtime, project, related slugs, updated) so a 3s poll re-reads a session
# journal only when it changes.
_SESSION_CACHE: dict[str, tuple[float, str, tuple[str, ...], dt.datetime | None]] = {}


def _journal_slug(ref) -> str:
    """'[[Todo/items/foo|별칭]]' / 'foo.md' / 'foo' → 'foo'."""
    s = str(ref or "").strip().strip('"').strip("'").replace("[[", "").replace("]]", "")
    return s.split("|")[0].rsplit("/", 1)[-1].removesuffix(".md").strip()


def _session_activity() -> dict[str, dt.datetime]:
    """{slug: latest journal `updated`} over Memory/sessions/*.md, keyed by each
    journal's frontmatter `project` and every `related_tasks` slug — never by file
    name (<date>-<slug>.<host>.md, <date>-<id>-<slug>.<host>.md and the legacy
    <date>-<slug>.md all occur). Fail-soft: a missing dir, an unreadable or broken
    file, or an unparseable/future `updated` is skipped."""
    out: dict[str, dt.datetime] = {}
    try:
        paths = sorted(SESSIONS.glob("*.md"))
    except OSError:
        return out
    if not paths:
        _SESSION_CACHE.clear()
        return out
    try:
        from todo_system.session_log import parse_frontmatter
    except Exception:
        return out
    now = dt.datetime.now()
    seen: set[str] = set()
    for p in paths:
        key = str(p)
        try:
            mtime = p.stat().st_mtime
            hit = _SESSION_CACHE.get(key)
            if hit is None or hit[0] != mtime:
                fm, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="replace"))
                rel = fm.get("related_tasks") or []
                if isinstance(rel, str):
                    rel = [rel]
                hit = (mtime, _journal_slug(fm.get("project")),
                       tuple(s for s in map(_journal_slug, rel) if s),
                       _parse_when(fm.get("updated")))
                _SESSION_CACHE[key] = hit
        except Exception:
            continue
        seen.add(key)
        _, project, related, when = hit
        if when is None or when > now:
            continue
        for s in (project, *related):
            if s:
                _bump(out, s, when)
    for key in set(_SESSION_CACHE) - seen:          # keep the cache bounded
        _SESSION_CACHE.pop(key, None)
    return out


def collect_human(assignments: list[dict], today: dt.date | None = None,
                  projects: frozenset | set = frozenset(),
                  now: dt.datetime | None = None,
                  umbrellas: frozenset | set = frozenset()) -> list[dict]:
    """Everything that needs a person, not the worker: pipeline-parked tasks
    (awaiting_human), decision tasks (`decision` tag / `needs_decision` → `owned`),
    human-owned to-dos (registry human agent, not a decision → `todo`), and every
    open leaf todo that ISN'T auto-worked — blocked (unblock), manual (hand-dev),
    or with no worker_mode set (needs routing).

    Each row carries `urgent` (see _is_urgent) and `later` — true when its
    `not_before` is still in the future (not actionable yet; collect_status moves
    those to `human_later` so they don't crowd the list). Host-local; a time of
    day is honored (`not_before` stays `YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` when it
    has one). `today` alone means 00:00 that day; `now` pins the clock.

    **Human-row contract (engine-side source of truth; the vault's
    docs/dashboard-parity.md "human why" carries the same table).** Updated
    2026-11-09 by macp-human-action-ready-alerts:

    * `why` priority, first match wins: `parked` → `blocked` → `owned` → `todo` →
      `manual` → `backlog`. `blocked` now has TWO routes into it: `worker_mode:
      blocked`, and (new) *any* human row with an unfinished `depends_on`. No new
      `why` value was introduced on purpose — the shell splits rows on
      `why==='blocked'` alone to fold the "nothing to do yet" block away, the
      badge map and the Android app would render an unknown value as `?`, and
      WHY_ORDER stays exactly six keys.
    * `waiting_on: list[str]` — the dependency slugs that are NOT done yet. `[]`
      once the chain is complete. Same field name the queue-blocked rows use.
    * `ready_since: str` — the newest `updated` among the dependencies, set only
      when every one of them is done (else `""`). "Your turn since …".
    * A row whose deps are all done is `urgent` regardless of `due` (see
      _is_urgent), so the orchestrator's `_notify_human_ready` alert and this
      list agree about what is actionable.

    Dependency state is read from todo.db only, never from the task markdown: at
    a 3s poll an md read per dep per row would be the dashboard's hottest path,
    and the human rows themselves already come from the DB. The worst case is a
    dep closed less than one import-daemon tick (5 min) ago still showing as
    open. `_task_depends_on` IS an md read, but mtime-cached and only for rows
    that already made the human list."""
    if now is None:
        now = dt.datetime.combine(today, dt.time.min) if today else dt.datetime.now()
    today = today or now.date()
    items, seen = [], set()
    reg = None
    try:
        from todo_system.orchestrator.registry import load_registry
        reg = load_registry(str(REGISTRY))
    except Exception:
        reg = None
    human_ids = {a.id for a in reg.agents if a.kind == "human"} if reg else set()
    titles = _title_map()

    # 1) pipeline-parked for a human (PR review / decision / poison quarantine)
    for r in assignments:
        if (r["state"] == "awaiting_human"
                and not is_closed(r.get("todo_status"))
                and r["task"] not in umbrellas):
            # collect_status has already tied the ledger row to its todo title; the
            # slug is only the fallback (a parked row used to show its slug, 2026-12-03)
            items.append({"slug": r["task"], "title": r.get("title") or r["task"],
                          "category": "dev",
                          "action": r["note"] or i18n.t("dash.human.parked"), "why": "parked",
                          "project": r.get("project", ""), "due": "", "not_before": "",
                          "urgent": True, "later": False,
                          # Same key set on every row (test_category_and_row_keys_unchanged)
                          "waiting_on": [], "ready_since": ""})
            seen.add(r["task"])

    # 2) every open, non-parent todo that is NOT auto-worked → a person must act
    try:
        with _ro_conn(TODO_DB) as con:
            if con is not None:
                con.row_factory = sqlite3.Row
                # slug → parent (one light query) so a leaf can inherit an ancestor's
                # repo signal without a per-row DB hit.
                rows = list(con.execute("SELECT slug, COALESCE(parent_slug,''), "
                                        "COALESCE(tags,'') FROM tasks"))
                parent_map = {s: p for s, p, _ in rows}
                labels = _project_labels(rows)
                # A SECOND light query rather than widening the one above:
                # _project_labels unpacks it as exactly `for s, p, _ in rows`.
                # The `updated` column is guarded the way collect_projects guards
                # it — older DBs (and the test fixtures) lack it, and an
                # unguarded SELECT would raise OperationalError into the broad
                # `except` below, silently emptying the whole human list.
                cols = {c[1] for c in con.execute("PRAGMA table_info(tasks)")}
                upd = "COALESCE(updated,'')" if "updated" in cols else "''"
                dep_status, dep_updated = {}, {}
                for s, st, up in con.execute(
                        f"SELECT slug, COALESCE(status,''), {upd} FROM tasks"):
                    dep_status[s] = (st or "").lower()
                    dep_updated[s] = up or ""
                for r in con.execute("SELECT slug, title, next_action, tags, "
                                     "COALESCE(due,'') due, COALESCE(not_before,'') nb, "
                                     "COALESCE(parent_slug,'') parent, "
                                     "COALESCE(worker_mode,'') wm FROM tasks "
                                     "WHERE status='open' AND is_parent=0"):
                    slug, wm = r["slug"], r["wm"].lower()
                    if slug in seen or wm in AUTO_MODES:
                        continue                       # already listed, or auto-worked
                    if slug in projects:
                        continue                       # an umbrella → 프로젝트 card
                    if slug in umbrellas:
                        continue                       # a parent whose kids carry the work
                    owner = reg.for_project(slug) if reg else None
                    human_owned = bool(owner and owner.id in human_ids)
                    if wm == "blocked":
                        why = "blocked"                # waiting — beats a decision: nothing to act on yet
                    elif _is_decision(r["tags"], slug):
                        why = "owned"                  # a real decision (tag / needs_decision) — any owner
                    elif human_owned:
                        why = "todo"                   # a person does it (on its due/not_before)
                    elif wm == "manual":
                        why = "manual"                 # hand-developed
                    else:
                        why = "backlog"                # no worker_mode — decide / route it
                    # depends_on: an unfinished dep means "not your turn yet", so
                    # the row joins the waiting (`blocked`) family wherever it
                    # landed above — right after `parked`, ahead of
                    # owned/todo/manual/backlog, preserving first-match-wins. A
                    # complete chain instead makes it urgent and stamps when it
                    # became actionable.
                    deps = _task_depends_on(slug)
                    open_deps = [d for d in deps if dep_status.get(d) != "done"]
                    deps_ready = bool(deps) and not open_deps
                    if deps_ready and wm == "blocked" and _worker_takes_over_on_unblock(slug):
                        deps_ready = False             # the orchestrator flips it to a worker
                    if open_deps:
                        why = "blocked"
                    ready_since = ""
                    if deps_ready:
                        ready_since = max((dep_updated.get(d) or "") for d in deps)
                    # structural category: repo-in-chain (dev) > human-owner (life) > tags.
                    # only human-listed rows hit the (mtime-cached) file resolver.
                    repo_present = _repo_in_chain(slug, parent_map)
                    items.append({"slug": slug, "title": r["title"] or slug,
                                  "action": _plain_line(r["next_action"], titles)[:110], "why": why,
                                  "due": r["due"] if _parse_date(r["due"]) else "",
                                  "not_before": _nb.display_not_before(r["nb"]),
                                  "urgent": (_is_urgent(why, r["due"], today,
                                                        deps_ready=deps_ready)
                                             and not _planned_ahead(slug, now)),
                                  "later": _nb.is_deferred(r["nb"], now),
                                  "category": _category(r["tags"], repo_present, human_owned),
                                  "project": labels.get(slug, ""),
                                  "waiting_on": open_deps,
                                  "ready_since": ready_since})
                    seen.add(slug)
    except Exception:
        pass

    items.sort(key=_human_sort_key)
    return items


def _human_sort_key(r: dict) -> tuple:
    """Human-list order: urgent first, then WHY_ORDER, due, slug."""
    return (not r["urgent"], WHY_ORDER.get(r["why"], 9), r["due"] or "9999", r["slug"])


def _plain_line(text, titles: dict) -> str:
    """A row's sentence with markdown taken off and task slugs replaced by titles."""
    from todo_system import readable
    try:
        return readable.plain(text, readable.Links(VAULT, titles))
    except Exception:
        return str(text or "")


def _title_map() -> dict:
    """{slug: title} so tables can show a human-readable summary instead of the id."""
    m = {}
    try:
        with _ro_conn(TODO_DB) as con:
            if con is not None:
                for slug, title in con.execute("SELECT slug, title FROM tasks"):
                    if title:
                        m[slug] = title
    except Exception:
        pass
    return m


def _tag_map() -> dict:
    """{slug: comma-joined tags} from todo.db ({} when unreadable)."""
    m = {}
    try:
        with _ro_conn(TODO_DB) as con:
            if con is not None:
                for slug, tags in con.execute("SELECT slug, COALESCE(tags,'') FROM tasks"):
                    m[slug] = tags or ""
    except Exception:
        pass
    return m


# tags that are NOT a project name (so the tag-fallback picks a real project tag)
_GENERIC_TAGS = {"todo", "private", "work", "side-project", "sideproject", "app",
                 "project", "bug", "game", "ai", "meta", "admin", "finance",
                 "maintenance", "career", "military", "job", "integration",
                 "macp-propagated", "doc-cleanup", "research", "infra", "paper"}
_PARENT_SUFFIXES = ("-project", "-agent", "-game-mode", "-process", "-parent", "-mvp")


def _project_of(slug: str, parent: str, tags: list[str]) -> str:
    """A human-readable project label for a task. A "project" is a grouping the task
    is a leaf of — so we only trust a parent/slug-prefix candidate if the slug
    actually starts with it (prevents a sibling-as-parent or mis-parent giving a
    wrong label). Falls back to a distinctive tag (single-task projects), else ''
    (no chip for a genuinely standalone task)."""
    cands = []
    if parent and parent != slug:
        base = parent
        for suf in _PARENT_SUFFIXES:
            if base.endswith(suf):
                base = base[: -len(suf)]
                break
        cands.append(base)
    m = re.match(r"^(.+?)-\d", slug)                 # advote-1-… → advote
    if m:
        cands.append(m.group(1))
    for c in cands:                                  # trust only a real prefix grouping
        if c and c != slug and slug.startswith(c + "-"):
            return c
    for t in tags:                                   # dancemirror-app → 'dancemirror'
        if t and t not in _GENERIC_TAGS:
            return t
    return ""                                        # standalone → no chip


def _root_label(slug: str) -> str:
    """Chip label for a top-level project: its slug minus a generic parent suffix
    (ai-stock-trading-agent → ai-stock-trading, worldgraph-project → worldgraph)."""
    for suf in _PARENT_SUFFIXES:
        if slug.endswith(suf) and len(slug) > len(suf):
            return slug[: -len(suf)]
    return slug


def _project_labels(rows) -> dict:
    """{slug: project label} from (slug, parent_slug, tags) rows. A task that sits
    under a top-level parent (no parent of its own, has children) — or is one —
    takes that root's _root_label, so the 프로젝트 card chip and every descendant's
    chip in the other sections name and colour the same project. Anything outside
    such a tree keeps the _project_of heuristic (prefix / tag)."""
    rows = list(rows)
    parent = {s: (p or "") for s, p, _ in rows}
    has_kids = {p for s, p in parent.items() if p and p != s}
    m = {}
    for slug, par, tags in rows:
        cur, depth = slug, 0
        while parent.get(cur) and parent[cur] != cur and depth < 20:
            cur, depth = parent[cur], depth + 1
        if cur in has_kids and cur in parent:          # a real root with a subtree
            m[slug] = _root_label(cur)
        else:
            m[slug] = _project_of(slug, par or "",
                                  [t for t in (tags or "").split(",") if t])
    return m


def _project_map() -> dict:
    """{slug: project label} for every task (see _project_labels)."""
    try:
        with _ro_conn(TODO_DB) as con:
            if con is not None:
                return _project_labels(con.execute(
                    "SELECT slug, COALESCE(parent_slug,''), COALESCE(tags,'') FROM tasks"))
    except Exception:
        pass
    return {}


def _group_of(row: dict) -> str:
    """The grouping key for a dashboard row — the single place the server, the web
    client, and the parity contract ([[macp-dashboard-android-4-task-grouping]]) agree
    on. A row groups under its existing `project` label; a row with no project
    ('' / missing / None) has no group and always renders standalone. Additive: this
    only reads `project`, never mutates other fields."""
    return row.get("project") or ""


def _todo_status_map() -> dict:
    """{slug: todo status} — so the dashboard can tell a genuinely-open failure
    from a stale ledger entry whose todo was already cancelled/closed."""
    m = {}
    try:
        with _ro_conn(TODO_DB) as con:
            if con is not None:
                for slug, status in con.execute("SELECT slug, status FROM tasks"):
                    m[slug] = status
    except Exception:
        pass
    return m


def collect_todo() -> dict:
    out = {"open": 0, "done": 0, "by_mode": {}, "dispatchable": 0}
    try:
        with _ro_conn(TODO_DB) as con:
            if con is None:
                return out
            con.row_factory = sqlite3.Row
            for r in con.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status"):
                if r["status"] == "open":
                    out["open"] = r["c"]
                elif r["status"] == "done":
                    out["done"] = r["c"]
            for r in con.execute("SELECT COALESCE(worker_mode,'(unset)') m, COUNT(*) c "
                                 "FROM tasks WHERE status='open' AND is_parent=0 GROUP BY m"):
                out["by_mode"][r["m"]] = r["c"]
    except Exception:
        pass
    try:
        from todo_system.orchestrator import tasks as T
        out["dispatchable"] = len(T.load_dispatchable(str(TODO_DB)))
    except Exception:
        pass
    return out


# ---- graph memory view (/graph, /api/graph) ---------------------------------
# A read-only picture of graph_memory's bi-temporal `edges` table: which tasks,
# decisions, entities and notes point at which. `as_of` rewinds it to the edges
# that were live at that instant (recorded by then, not yet tombstoned), so the
# page can show how the graph looked on an earlier day.

GRAPH_MAX_NODES = 600   # keep the client-side layout responsive; most-connected first
_AS_OF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$")
# source_file prefix -> node kind (the edge's from_slug lives in that file)
_GRAPH_KINDS = (("Todo/items/", "task"), ("Decisions/", "decision"),
                ("Memory/entities/", "entity"), ("Memory/episodes/", "episode"),
                ("Notes/", "note"))


def _graph_as_of(raw: str | None) -> str | None:
    """Normalise ?as_of= to a comparable ISO string; a bare date means end of day.
    Anything else is ignored (None = now) rather than raising."""
    raw = (raw or "").strip()
    if not _AS_OF_RE.match(raw):
        return None
    if "T" not in raw:
        return raw + "T23:59:59"
    return raw if raw.count(":") == 2 else raw + ":00"


def _graph_kind(source_file: str) -> str:
    sf = (source_file or "").replace("\\", "/")
    for prefix, kind in _GRAPH_KINDS:
        if sf.startswith(prefix):
            return kind
    return "ref"


def collect_graph(as_of: str | None = None, max_nodes: int = GRAPH_MAX_NODES) -> dict:
    """Nodes + typed edges from ``Memory/relations.sqlite`` for the /graph page.

    Fail-soft like every collector: a missing or unreadable index comes back as
    ``available: False`` with empty lists, never an exception."""
    out = {"available": False, "as_of": as_of, "nodes": [], "edges": [],
           "truncated": 0, "first_recorded": None}
    try:
        with _ro_conn(RELATIONS_DB) as con:
            if con is None:
                return out
            if as_of:
                rows = con.execute(
                    "SELECT from_slug, to_slug, edge_type, source_file FROM edges "
                    "WHERE recorded_at <= ? AND (valid_until IS NULL OR valid_until > ?)",
                    (as_of, as_of)).fetchall()
            else:
                rows = con.execute(
                    "SELECT from_slug, to_slug, edge_type, source_file FROM edges "
                    "WHERE valid_until IS NULL").fetchall()
            out["first_recorded"] = con.execute("SELECT MIN(recorded_at) FROM edges").fetchone()[0]
    except Exception:
        return out
    out["available"] = True

    degree: dict[str, int] = {}
    kind: dict[str, str] = {}
    for frm, to, _t, sf in rows:
        degree[frm] = degree.get(frm, 0) + 1
        degree[to] = degree.get(to, 0) + 1
        kind.setdefault(frm, _graph_kind(sf))
    keep = set(sorted(degree, key=lambda s: (-degree[s], s))[:max_nodes])
    out["truncated"] = len(degree) - len(keep)

    titles, statuses = _title_map(), _todo_status_map()
    # A slug that only ever appears as a target (e.g. a parent task) still counts as a
    # task when todo.db knows it; "ref" is left for links to nothing indexed.
    out["nodes"] = [{"id": s, "label": titles.get(s) or s,
                     "kind": kind.get(s) or ("task" if s in titles else "ref"),
                     "status": statuses.get(s) or "", "degree": degree[s]}
                    for s in sorted(keep)]
    seen = set()
    for frm, to, etype, _sf in rows:
        sig = (frm, to, etype)
        if frm in keep and to in keep and sig not in seen:
            seen.add(sig)
            out["edges"].append({"from": frm, "to": to, "type": etype})
    return out


def collect_usage() -> dict | None:
    """Claude subscription usage + guard decision (todo_system/usage_guard.py).
    Reads the guard's state file only — the dashboard poll must never trigger a
    network fetch of its own."""
    try:
        st = json.loads((STATE / "usage_guard" / "latest.json").read_text())
    except Exception:
        return None
    d = st.get("decision") or {}
    wins = {w.get("name"): w for w in d.get("windows", [])}
    age = None
    try:
        age = int(dt.datetime.now().timestamp() - float(st.get("fetched_at")))
    except (TypeError, ValueError):
        pass
    now = dt.datetime.now().timestamp()

    def _epoch(v) -> float | None:
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    def _in_s(epoch: float | None) -> int | None:
        return None if epoch is None else int(epoch - now)

    blocked_until = _epoch(d.get("blocked_until"))
    # Last good utilization: prefer the fresh decision window, else fall back to
    # the last stored snapshot so a 429/no-data tick still shows real numbers
    # (not blank), letting the card tell idle from paced-HOLD from blind.
    usage = st.get("usage") or {}

    def _util(win_name: str, usage_key: str):
        w = wins.get(win_name) or {}
        if w.get("utilization") is not None:
            return w.get("utilization")
        return (usage.get(usage_key) or {}).get("utilization")

    next_retry_at = _epoch(st.get("next_retry_at"))
    return {
        "session": _util("session", "five_hour"),
        "weekly": _util("weekly", "seven_day"),
        "allowed": d.get("allowed", True),
        "reason": d.get("reason"),
        "age_s": age,
        # no-data visibility: is the snapshot stale, what was the last fetch error,
        # and when does the guard retry — so the card distinguishes idle / HOLD /
        # blind instead of silently going empty on 429.
        "stale": bool(d.get("stale")),
        "last_error": st.get("error"),
        "next_retry_at": next_retry_at,
        "next_retry_in_s": _in_s(next_retry_at),
        # When the hold lifts. The guard writes an absolute epoch (either the
        # window reset or the pace catch-up time, whichever is sooner); the
        # dashboard shows "in N h M m" so a glance answers "when can it run?".
        "blocked_until": blocked_until,
        "blocked_in_s": _in_s(blocked_until),
        "session_resets_at": _epoch((wins.get("session") or {}).get("resets_at")),
        "session_resets_in_s": _in_s(_epoch((wins.get("session") or {}).get("resets_at"))),
        "weekly_resets_at": _epoch((wins.get("weekly") or {}).get("resets_at")),
        "weekly_resets_in_s": _in_s(_epoch((wins.get("weekly") or {}).get("resets_at"))),
    }


def collect_account() -> dict:
    """The claude account the worker runs vault tasks as — the single source of
    truth is ``macp.config.current_account`` anchored at VAULT (the same pin +
    profile the runner resolves for a vault task): ``{active: <name|null>,
    config_dir: <str|''>, source: 'pin'|'profile'|'priority'|'none'}``.
    Fail-soft: any error reads as no account, so /api/status never breaks on it.
    ``collect_account_runtime`` adds ``accounts[]``, ``paused`` and
    ``last_switch`` on top (leaf 4); ``source`` gains the value ``override``."""
    out = {"active": None, "config_dir": "", "source": "none"}
    try:
        from todo_system.macp import accounts as _acc
        from todo_system.macp import config as _cfg
        acct, source = _cfg.current_account(VAULT)
        out["source"] = source
        if acct is not None:
            out["active"] = acct.name
            out["config_dir"] = str(_acc.config_dir_for(acct))
    except Exception:
        pass
    return out


def _pct(info) -> float | None:
    try:
        util = (info or {}).get("utilization")
        return float(util) if util is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def collect_account_runtime(base: dict) -> dict:
    """Leaf 4 fields on top of ``collect_account()``'s object — ADDED keys only
    (``accounts``, ``paused``, ``last_switch``); the three base keys are copied
    as given. Reads two state files, both resolved at call time under VAULT
    (or the same env overrides the engine honours), never the network:

    * ``Worker/_state/claude_accounts.json`` (``MACP_CLAUDE_ACCOUNTS_STATE``) —
      unavailable marks, the runtime override, the last switch;
    * ``Worker/_state/usage_guard/latest.json`` (``USAGE_GUARD_STATE_DIR``) —
      the per-account snapshots (``accounts.<name>``; the top-level usage when
      it is the recorded active account's).

    ``accounts[]``: one row per claude account of the profile anchored at VAULT
    — ``{name, active, available, reason, session_pct, weekly_pct, resets_at}``:
    ``active`` = same name as ``base.active``; ``available`` = no live
    unavailable mark; ``reason`` = the mark's reason (exhausted / auth /
    no_subscription) or null; ``session_pct`` / ``weekly_pct`` = that account's
    last snapshot or null; ``resets_at`` = the mark's ``until`` as epoch seconds,
    null when available or sticky. ``paused``: at least one claude account and
    none available. ``last_switch``: ``{from, to, reason, ts}`` or null.
    Fail-soft: any error leaves the base keys plus the empty additions."""
    out = dict(base)
    out.update({"accounts": [], "paused": False, "last_switch": None})
    try:
        from todo_system.macp import accounts as _acc
        from todo_system.macp import config as _cfg
        env_state = os.environ.get(_acc.ENV_RUNTIME_STATE)
        state_path = (Path(env_state).expanduser() if env_state
                      else Path(VAULT) / "Worker" / "_state" / "claude_accounts.json")
        runtime = _acc.load_runtime_state(path=state_path)
        env_ug = os.environ.get("USAGE_GUARD_STATE_DIR")
        ug_path = (Path(env_ug).expanduser() if env_ug
                   else Path(VAULT) / "Worker" / "_state" / "usage_guard") / "latest.json"
        try:
            ug = json.loads(ug_path.read_text(encoding="utf-8"))
        except Exception:
            ug = {}
        if not isinstance(ug, dict):
            ug = {}
        snaps = ug.get("accounts") if isinstance(ug.get("accounts"), dict) else {}
        ctx = _cfg.resolve(VAULT)
        prof = ctx.get("profile")
        cands = [a for a in (getattr(prof, "accounts", None) or [])
                 if getattr(a, "agent", "claude") == "claude"]
        now = time.time()
        rows = []
        for a in cands:
            entry = _acc.unavailable_entry(a, runtime, now)
            snap = snaps.get(a.name)
            usage = snap.get("usage") if isinstance(snap, dict) else None
            if not isinstance(usage, dict) and ug.get("account") == a.name:
                usage = ug.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            rows.append({
                "name": a.name,
                "active": a.name == base.get("active"),
                "available": entry is None,
                "reason": str(entry.get("reason") or "unavailable") if entry else None,
                "session_pct": _pct(usage.get("five_hour")),
                "weekly_pct": _pct(usage.get("seven_day")),
                "resets_at": _acc.until_epoch(entry) if entry else None,
            })
        out["accounts"] = rows
        out["paused"] = bool(rows) and not any(r["available"] for r in rows)
        last = runtime.get("last_switch")
        out["last_switch"] = last if isinstance(last, dict) else None
    except Exception:
        pass
    return out


def collect_account_slots() -> dict:
    """The runner's live parallel-slot usage this poll
    (``Worker/_state/runner_slots.json`` under VAULT, ``RUNNER_SLOTS_STATE``
    override) — the runner is the single source of truth for live slots, so the
    server only renders what it published. ``{total_used, total_max,
    per_account: [{name, used, max}]}``; the empty shape (0 / None / []) when no
    runner has reported (file absent on a host with no runner). Fail-soft: any
    error reads as the empty shape, so /api/status never breaks on it. Attached
    to the ``account`` object by :func:`collect_status` (kept OUT of
    :func:`collect_account_runtime`, whose key set is pinned by tests)."""
    out = {"total_used": 0, "total_max": None, "per_account": []}
    try:
        env_slots = os.environ.get("RUNNER_SLOTS_STATE")
        path = (Path(env_slots).expanduser() if env_slots
                else Path(VAULT) / "Worker" / "_state" / "runner_slots.json")
        snap = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(snap, dict):
            return out
        tu = snap.get("total_used")
        out["total_used"] = int(tu) if isinstance(tu, (int, float)) else 0
        tm = snap.get("total_max")
        out["total_max"] = int(tm) if isinstance(tm, (int, float)) else None
        per = snap.get("per_account") if isinstance(snap.get("per_account"), dict) else {}
        rows = []
        for name, v in per.items():
            v = v if isinstance(v, dict) else {}
            used, mx = v.get("used"), v.get("max")
            rows.append({"name": name,
                         "used": int(used) if isinstance(used, (int, float)) else 0,
                         "max": int(mx) if isinstance(mx, (int, float)) else None})
        out["per_account"] = rows
    except Exception:
        return {"total_used": 0, "total_max": None, "per_account": []}
    return out


# ---- Queue (docs/dashboard-parity.md "큐") ----------------------------------
QUEUE_KEYS = ("queue", "queue_upcoming", "queue_blocked")


def _usage_hold_of(usage: dict | None) -> str | None:
    """The tick's usage_hold verdict, read from the guard's state file decision
    (collect_usage) — never `Orchestrator.usage_hold()`, which refreshes usage
    state. Same fallback string as that method."""
    if not usage or usage.get("allowed", True):
        return None
    return usage.get("reason") or "usage guard blocked"


def _compute_queue(*, db: Path, assign: Path, registry: Path, now: float,
                   usage: dict | None) -> dict:
    """The three queue lists. Every wait verdict comes from the orchestrator's own
    gates (`Orchestrator.queue_snapshot`); this only assembles contract rows."""
    from todo_system.orchestrator import build_guard
    from todo_system.orchestrator import tasks as T
    from todo_system.orchestrator.assignment import Ledger
    from todo_system.orchestrator.orchestrator import Orchestrator, resolve_dispatch_limits
    from todo_system.orchestrator.registry import load_registry

    budget, cap, gradle_cap = resolve_dispatch_limits()
    orch = Orchestrator(None, load_registry(registry), Ledger(assign),
                        notify=lambda *a, **k: None, daily_run_budget=budget,
                        max_parallel_per_repo=max(1, int(cap)),
                        max_parallel_gradle_builds=max(0, int(gradle_cap)),
                        host_guard=build_guard.for_dispatch(Path(assign).parent / "_state"))
    snap = orch.queue_snapshot(T.load_dispatchable(db), now=now,
                               paused=orch.paused(), usage_hold=_usage_hold_of(usage),
                               budget_exceeded=orch.budget_exceeded())
    with _ro_conn(Path(db)) as con:
        labels = _project_labels(con.execute(
            "SELECT slug, COALESCE(parent_slug,''), COALESCE(tags,'') FROM tasks")) \
            if con is not None else {}
    meta = T.task_meta(db)

    def head(slug: str, title: str) -> dict:
        project = labels.get(slug) or _project_of(slug, "", [])
        return {"slug": slug, "title": title or "", "project": project,
                "group": _group_of({"project": project})}

    queue = []
    for r in snap:
        p, m = r["payload"], meta.get(r["slug"], {})
        queue.append({**head(r["slug"], p.get("summary") or ""),
                      "worker_mode": p.get("worker_mode") or "",
                      "priority": m.get("priority"),
                      "checkout": r["checkout"],
                      "wait": r["wait"],
                      "wait_text": r["wait_text"],
                      "holder": r["holder"],
                      "since": r["since"] or m.get("updated") or ""})
    upcoming = [{**head(r["slug"], r["title"]), "not_before": r["not_before"]}
                for r in T.load_upcoming(db, now=dt.datetime.fromtimestamp(now))]
    blocked = [{**head(r["slug"], r["title"]), "waiting_on": r["waiting_on"]}
               for r in T.load_blocked(db)]
    return {"queue": queue, "queue_upcoming": upcoming, "queue_blocked": blocked}


def collect_queue(*, db: Path | None = None, assign: Path | None = None,
                  registry: Path | None = None, now: float | None = None,
                  usage: dict | None = None) -> dict:
    """/api/status `queue` / `queue_upcoming` / `queue_blocked` — what is waiting,
    in tick order, and why. Read-only (no ledger/mailbox/usage writes, no
    network). Fail-soft: any error yields `[]` for all three keys. `cli queue`
    calls this same function, so the CLI and the web read identical rows."""
    try:
        return _compute_queue(db=Path(db or TODO_DB), assign=Path(assign or ASSIGN),
                              registry=Path(registry or REGISTRY),
                              now=time.time() if now is None else now, usage=usage)
    except Exception:
        return {k: [] for k in QUEUE_KEYS}


def collect_waiting(assigned: list[dict], queue: list[dict]) -> list[dict]:
    """/api/status `waiting` — every task that is not executing yet, each with the
    one line that says why. First the rows already assigned to a worker (ledger
    `dispatched`: handed to a free slot, about to start), then the queue in tick
    order with the orchestrator's own wait verdict. One row shape for both, so a
    client draws one list and never judges anything."""
    rows = [{"slug": r["task"], "title": r.get("title") or "",
             "project": r.get("project") or "", "group": _group_of(r),
             "wait": "assigned",
             "reason": i18n.t("dash.waiting.assigned", agent=r.get("agent") or "?"),
             "agent": r.get("agent") or "", "since": r.get("updated") or ""}
            for r in assigned]
    rows += [{"slug": q["slug"], "title": q["title"], "project": q["project"],
              "group": q["group"], "wait": q["wait"], "reason": q["wait_text"],
              "agent": "", "since": q["since"]}
             for q in queue]
    return rows


def _registry_or_none():
    """The agent registry, or None when it cannot be read (triage then skips the
    human-glob lookup instead of failing)."""
    try:
        from todo_system.orchestrator.registry import load_registry
        return load_registry(str(REGISTRY))
    except Exception:
        return None


def _attach_triage(attention: list[dict], parked: list[dict]) -> None:
    """Add `triage` to attention rows and human `why == "parked"` rows, in place.

    The contract (shape, rules, action ids) lives in the docstring of
    todo_system/orchestrator/triage.py. Local reads only (no gh/git/network):
    runs_dir is listed once and each slug is diagnosed once, so a task on both
    lists carries the same card. Fail-soft per row: an error leaves that row
    without the key and logs one line; /api/status never breaks over it."""
    try:
        from todo_system.orchestrator import triage as _tri
    except Exception as e:
        logger.warning("triage unavailable err=%s", type(e).__name__)
        return
    reg = _registry_or_none()
    latest = _tri.latest_runs(RUNS)
    cards: dict[str, dict | None] = {}
    for key, rows in (("task", attention), ("slug", parked)):
        for r in rows:
            slug = str(r.get(key) or "")
            if slug not in cards:
                try:
                    cards[slug] = _tri.diagnose(_tri.gather(
                        slug, assign_dir=ASSIGN, items_dir=ITEMS, runs_dir=RUNS,
                        vault_root=VAULT, registry=reg, latest_run=latest.get(slug, "")))
                except Exception as e:
                    logger.warning("triage failed task=%s err=%s", slug, type(e).__name__)
                    cards[slug] = None
            if cards[slug] is not None:
                r["triage"] = cards[slug]


def _attach_decisions(human: list[dict]) -> None:
    """Add `decision` to the answerable decision rows of `human`, in place, and
    move those rows to the front.

    The contract (which rows, the shape, the md-only judgment) lives in the
    docstring of todo_system/orchestrator/triage.py, "Decision cards". Only
    `why` owned / parked rows are asked; a row that gets a card also becomes
    `urgent`, so a decision never waits behind a due date or a time block.
    A parked row with no md card may carry the question its run asked
    (triage.run_decision_card, "Decision cards of a parked run"); its
    `action` then becomes that question.
    The sort is stable: rows with a card first, every other row in the order
    collect_human gave it. Local md reads only (mtime-cached), no gh/git/
    network. Fail-soft per row: an error leaves that row untouched and logs
    one line; /api/status never breaks over it."""
    try:
        from todo_system.orchestrator import triage as _tri
    except Exception as e:
        logger.warning("decision cards unavailable err=%s", type(e).__name__)
        return
    reg, latest = None, None                    # read once, only if a parked row needs them
    for r in human:
        if r.get("why") not in ("owned", "parked"):
            continue
        slug = str(r.get("slug") or "")
        try:
            card = _tri.decision_card(slug, items_dir=ITEMS)
            if card is None and r.get("why") == "parked":
                # the question a parked run asked (same docstring, "Decision cards
                # of a parked run"); its row note becomes that question, so the
                # raw blocker is shown nowhere but the card's folded details
                if latest is None:
                    reg, latest = _registry_or_none(), _tri.latest_runs(RUNS)
                card = _tri.run_decision_card(_tri.gather(
                    slug, assign_dir=ASSIGN, items_dir=ITEMS, runs_dir=RUNS, vault_root=VAULT,
                    registry=reg, latest_run=latest.get(slug, "")))
                if card is not None:
                    r["action"] = card["question"]
        except Exception as e:
            logger.warning("decision card failed task=%s err=%s", slug, type(e).__name__)
            continue
        if card is not None:
            r["decision"] = card
            r["urgent"] = True
    human.sort(key=lambda r: "decision" not in r)


# ---- One task, one place (docs/dashboard-parity.md "Page layout") ----------
# The seven lists of /api/status that draw a task as something to do or being
# done. A task sits in at most one of them. Not counted: `projects` (one overview
# card per parent task), `recent` / `runs` (history) and `active` / `queue` (the
# pre-split aliases of running / waiting; a client draws one or the other).
PLACEMENT_KEYS = ("human", "human_later", "attention", "running", "waiting",
                  "queue_upcoming", "queue_blocked")
# A parked row whose triage card says the engine carries on by itself
# (orchestrator/triage.py rules 9b and 11): a person has nothing to do, so the
# row belongs in 깨진 것 and never in the person's list.
ENGINE_PARK_RULES = frozenset({"vault_conflict_retry", "rescope_pending"})


def _slug_of(row: dict) -> str:
    return str(row.get("slug") or row.get("task") or "")


def _placement_rank(key: str, row: dict) -> int:
    """Which list keeps a task that several lists hold (lower wins).

    The ledger first, since it says what is happening to the task now: running ·
    assigned to a worker · parked for a person · broken. Then the task file, which
    says what should happen next: queued · start date ahead · waiting on
    prerequisites · a person's to-do · a person's to-do with a start date ahead."""
    if key == "running":
        return 0
    if key == "waiting":
        return 1 if row.get("wait") == "assigned" else 4
    if key == "human":
        return 2 if row.get("why") == "parked" else 7
    return {"attention": 3, "queue_upcoming": 5, "queue_blocked": 6,
            "human_later": 8}.get(key, 9)


def _settle_owners(human: list[dict], human_later: list[dict], attention: list[dict],
                   queue: dict) -> None:
    """The placements a rank alone cannot settle, in place.

    * A parked row whose card the engine carries on by itself (ENGINE_PARK_RULES)
      leaves the person's list; 깨진 것 keeps it.
    * A prerequisite chain (`worker_mode: blocked` with `depends_on`, i.e. a
      `queue_blocked` row) belongs to whoever takes it when the chain completes,
      as task_deps.is_human_task draws the line: the worker's (on_unblock a worker
      mode, no human_gate, auto_activate on, no decision marker) stays in the
      queue and leaves the person's lists; a person's leaves the queue, but only
      when a person's list really holds it, so no task falls off the page.
    * A failed row the orchestrator will retry takes the queue's verdict
      (`wait`, `wait_text`) onto its 깨진 것 row before its queue row goes.
    """
    engine = {r["task"] for r in attention
              if r.get("state") == "awaiting_human"
              and (r.get("triage") or {}).get("rule") in ENGINE_PARK_RULES}
    human[:] = [r for r in human if not (r.get("why") == "parked" and r["slug"] in engine)]
    tags = _tag_map()
    mine = {r["slug"] for r in (*human, *human_later)}
    worker_chain, person_chain = set(), set()
    for r in queue.get("queue_blocked") or []:
        s = r["slug"]
        if _worker_takes_over_on_unblock(s) and not _is_decision(tags.get(s, ""), s):
            worker_chain.add(s)
        elif s in mine:
            person_chain.add(s)
    # a parked row stays: the ledger outranks the task file (see _placement_rank)
    human[:] = [r for r in human if r.get("why") == "parked" or r["slug"] not in worker_chain]
    human_later[:] = [r for r in human_later if r["slug"] not in worker_chain]
    queue["queue_blocked"] = [r for r in queue.get("queue_blocked") or []
                              if r["slug"] not in person_chain]
    snap = {q["slug"]: q for q in queue.get("queue") or []}
    for r in attention:
        q = snap.get(r["task"])
        if r.get("state") == "failed" and q is not None:
            r["wait"] = q.get("wait") or ""
            r["wait_text"] = q.get("wait_text") or ""


def _said_in_card(text: str, row: dict) -> bool:
    """True when the row's decision or triage card already says `text`: the
    question repeats it, or the card quotes it (a stop reason in the evidence).
    The page then draws the card alone (`note_in_card`), not the line twice."""
    t = (text or "").strip()
    if not t:
        return False
    d, tri = row.get("decision") or {}, row.get("triage") or {}
    said = (d.get("question"), *(d.get("background") or ()),
            tri.get("reason"), *(tri.get("evidence") or ()), tri.get("advice"))
    return any(t in str(s) for s in said if s)


def _one_place(lists: dict[str, list[dict]]) -> dict[str, list[str]]:
    """Keep each task in the one placement list that ranks it first and drop its
    rows from the others, in place. Returns {key: [dropped slugs]}."""
    entries = [(_placement_rank(k, r), k, i, r) for k in PLACEMENT_KEYS
               for i, r in enumerate(lists.get(k) or [])]
    entries.sort(key=lambda e: e[0])               # stable: list order breaks ties
    seen: set[str] = set()
    keep: dict[str, set[int]] = {k: set() for k in PLACEMENT_KEYS}
    dropped: dict[str, list[str]] = {}
    for _rank, k, i, r in entries:
        s = _slug_of(r)
        if s and s in seen:
            dropped.setdefault(k, []).append(s)
            continue
        seen.add(s)
        keep[k].add(i)
    for k in PLACEMENT_KEYS:
        if k in lists:
            lists[k][:] = [r for i, r in enumerate(lists[k]) if i in keep[k]]
    return dropped


def collect_usage_value() -> dict:
    """`{"usage_value": model}` for /api/status, or `{}`.

    The contract (shape, counting rules, kinds) lives in the docstring of
    todo_system/usage_value.py; brief.sh renders the same model. Local file
    reads only, cached per file (mtime, size): no gh, git or network. Fail-soft:
    an error drops this one key and logs one line; /api/status never breaks."""
    try:
        from todo_system import usage_value as _uv
        return {"usage_value": _uv.build(runs_dir=RUNS, items_dir=ITEMS, assign_dir=ASSIGN)}
    except Exception as e:
        logger.warning("usage_value failed err=%s", type(e).__name__)
        return {}


def collect_status() -> dict:
    a = collect_assignments()
    tstatus = _todo_status_map()
    titles = _title_map()
    projects = _project_map()
    for r in a:                                    # tie each ledger row to its todo
        r["todo_status"] = tstatus.get(r["task"])
        r["title"] = titles.get(r["task"], "")
        r["project"] = projects.get(r["task"]) or _project_of(r["task"], "", [])
    runs = collect_runs(30)
    for r in runs:
        r["title"] = titles.get(r["slug"], "")
        r["project"] = projects.get(r["slug"]) or _project_of(r["slug"], "", [])
    today = dt.datetime.now().strftime("%Y%m%d")
    runs_today = len([d for d in glob.glob(str(RUNS / f"{today}T*"))])
    # A failed/awaiting ledger entry whose todo is already cancelled/done is a stale
    # bookkeeping leftover, not a live issue — don't surface it as "attention"
    # (is_closed: done / cancelled / canceled).
    # Three triage sections get a `group` key (additive) computed by the single
    # _group_of helper; the web client folds same-section rows that share a non-empty
    # group. recent/runs stay unstamped — recent (a[:40]) shares dict objects with
    # active/attention, so those objects may end up carrying `group` too; harmless,
    # it is a field addition and no consumer removes or renames anything.
    active = [r for r in a if r["state"] in ACTIVE]
    # The two groups the page shows: `running` (a worker is executing it) and
    # `waiting` (assigned-but-not-started, then the queue — built below).
    running_rows = [r for r in a if r["state"] in RUNNING]
    for r in (*active, *running_rows):             # additive: the server decides whether
        # the runner is the default one, so the client can hide the "agent …" line
        # unless a non-default agent is running the task. (recent shares these dict
        # objects per the note above; the extra bool riding along is harmless.)
        r["agent_is_default"] = (not r.get("agent")) or r["agent"] == DEFAULT_RUNNER_AGENT
    # "deferred" rows (display state) are deliberately absent: they are waiting,
    # not failing, and retry by themselves — nothing for a human to do.
    # An umbrella whose children are still open is in progress, not waiting on a
    # person — even when its own ledger row reads awaiting_human.
    umbrellas = _umbrellas_in_progress()
    attention = [r for r in a if r["state"] in ("awaiting_human", "failed")
                 and not is_closed(r.get("todo_status"))
                 and r["task"] not in umbrellas]
    projects_rows = collect_projects(a)
    human_all = collect_human(a, projects={p["slug"] for p in projects_rows},
                              umbrellas=umbrellas)
    human = [r for r in human_all if not r.get("later")]
    human_later = [r for r in human_all if r.get("later")]
    # Triage-row contract — SoT: todo_system/orchestrator/triage.py docstring.
    # Additive: attention rows and human `why == "parked"` rows gain `triage`
    # {rule, reason, evidence, advice, actions}; recent shares the attention row
    # objects, so it rides along there too. Fail-soft per row. Attached before
    # the placement below, which reads a parked row's card rule.
    _attach_triage(attention, [r for r in human if r.get("why") == "parked"])
    usage = collect_usage()
    queue = collect_queue(usage=usage)

    # One task, one place — SoT: docs/dashboard-parity.md "Page layout". The lists
    # above overlap (a parked task is a person's row AND a broken row, a
    # prerequisite chain is a person's "blocked" row AND a queue row, a failed
    # retry is broken AND queued); settle the owners, then keep each task in the
    # one list that ranks it first. Rows only leave lists; no key changes.
    _settle_owners(human, human_later, attention, queue)
    waiting = collect_waiting([r for r in a if r["state"] == "dispatched"],
                              queue.get("queue") or [])
    _one_place({"human": human, "human_later": human_later, "attention": attention,
                "running": running_rows, "waiting": waiting,
                "queue_upcoming": queue.setdefault("queue_upcoming", []),
                "queue_blocked": queue.setdefault("queue_blocked", [])})
    # the pre-split alias `queue` keeps only the rows `waiting` kept
    queued = {r["slug"] for r in waiting if r.get("wait") != "assigned"}
    queue["queue"] = [q for q in queue.get("queue") or [] if q["slug"] in queued]
    # `attention` is not cut: the placement above already took its tasks out of
    # every other list, so a cut here dropped them from the page (a retry, a
    # hand-over, an engine park past row twelve; docs/dashboard-parity.md §2).
    # Decision-card contract — SoT: the same docstring, "Decision cards".
    # Additive: an answerable decision row of `human` gains `decision`
    # {question, options}, is urgent and leads the list. Fail-soft per row.
    _attach_decisions(human)
    # Additive: a row whose note its own card already says (a decision's
    # question, a stop reason the triage card quotes) gains `note_in_card: true`
    # and the clients draw the card without the note. The key is absent otherwise.
    for r, note in (*((r, r.get("action")) for r in human),
                    *((r, r.get("note")) for r in attention)):
        if _said_in_card(note, r):
            r["note_in_card"] = True
    for r in (*active, *running_rows, *attention, *human_later):
        r["group"] = _group_of(r)
    for r in human:
        # A decision or an urgent row is never folded into its project group: it
        # is the thing to do now (a fold hid a PR's [머지] button, 2026-12-03).
        r["group"] = "" if ("decision" in r or r.get("urgent")) else _group_of(r)

    # ---- worker-state derivation (why "idle"?) ----
    # Gather the pure function's inputs from the same live data the rest of the
    # page already reads, then let determine_worker_state() name the state. Each
    # source is fail-soft (the collectors above already swallow their own errors);
    # a missing input degrades the answer, it never breaks /api/status.
    running = _worker_running()
    paused = (STATE / "PAUSED").exists()
    usage_allowed = bool((usage or {}).get("allowed", True))
    in_flight = [{"checkout": r.get("checkout"),
                  "label": r.get("checkout_label") or r.get("checkout") or "?",
                  "note": r.get("note") or ""}
                 for r in active]
    dispatchable_checkouts: list[str] = []
    try:
        from todo_system.orchestrator import tasks as T
        dispatchable_checkouts = [_checkout_key(t.payload)
                                  for t in T.load_dispatchable(str(TODO_DB))]
    except Exception:
        pass
    budget: int | None = None
    cap = 1                       # per-repo concurrent-run cap for the serial gloss
    try:                          # active host profile's daily_run_budget (0 = unlimited)
        from todo_system.macp import config as _cfg
        prof = _cfg.load_profile(_cfg.default_profile())
        budget = prof.daily_run_budget if prof else None
        if prof:                  # max_parallel_per_repo (leaf 5: default 2 = concurrency on)
            cap = max(1, int(getattr(prof, "max_parallel_per_repo", 1) or 1))
    except Exception:
        budget = None
    worker_state, worker_state_detail = determine_worker_state(
        stage_count=len(running),
        in_flight=in_flight,
        dispatchable_checkouts=dispatchable_checkouts,
        paused=paused,
        usage_allowed=usage_allowed,
        runs_today=runs_today,
        budget=budget,
        cap=cap,
    )

    return {
        "now": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "worker_busy": bool(running),
        "worker_state": worker_state,
        "worker_state_detail": worker_state_detail,
        "paused": paused,
        "runs_today": runs_today,
        "active": active,
        "attention": attention,
        "human": human,
        "human_later": human_later,
        "projects": projects_rows,
        "deps": collect_deps(),
        "recent": a[:40],
        "runs": runs,
        "agents": collect_agents(),
        "todo": collect_todo(),
        "usage": usage,
        # collect_account_runtime's key set is pinned by tests, so the live-slot
        # object is attached HERE (not folded into it): /api/status.account.slots.
        "account": {**collect_account_runtime(collect_account()),
                    "slots": collect_account_slots()},
        **queue,
        # Running / waiting — SoT: docs/dashboard-parity.md "Running and waiting".
        # Additive: `active` and `queue` above keep their old meaning for a
        # client that predates the split (`queue` minus the rows placed elsewhere).
        "running": running_rows,
        "waiting": waiting,
        # Usage vs results — SoT: todo_system/usage_value.py docstring. Additive:
        # one key, left out when its build fails.
        **collect_usage_value(),
    }


# ---- Logo ------------------------------------------------------------------

# Canonical copy: docs/brand/macp-logo.svg (a test keeps the two byte-identical).
# Embedded here so the server never reads docs/ at runtime; served as a base64
# data-URI favicon so it loads with the page — no extra route, no auth exception.
LOGO_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">\n'
    '<rect width="24" height="24" rx="5" fill="#0d1117"/>\n'
    '<path d="M6.5 17V8.5l5.5 5.5 5.5-5.5V17" fill="none" stroke="#58a6ff" '
    'stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>\n'
    '<circle cx="12" cy="6.5" r="1.5" fill="#58a6ff"/>\n'
    "</svg>\n"
)
FAVICON_HREF = "data:image/svg+xml;base64," + base64.b64encode(LOGO_SVG.encode("utf-8")).decode("ascii")


# ---- HTML ------------------------------------------------------------------

_HTML_TEMPLATE = """<!doctype html><html lang="@@dash.html.lang@@"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MaestroACP · live</title>
<meta name="color-scheme" content="dark light">
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<script>/* pre-paint: apply saved theme to <html data-theme> before first paint so an
   explicit light choice never flashes the dark default. auto/unknown = no attr
   (falls back to :root dark + prefers-color-scheme light). No external ref. */
try{var _t=localStorage.getItem('mdash.theme');if(_t==='light'||_t==='dark')document.documentElement.dataset.theme=_t}catch(_e){}</script>
<style>
/* Mobile-first single column. Dark theme; body text (--fg 16:1, --mut ~7.6:1 on
   --bg) meets WCAG AA 4.5:1, base font 14px. No external URL / font / script. */
:root{--bg:#0d1117;--card:#161b22;--bd:#30363d;--bd2:#242b34;
--fg:#e6edf3;--mut:#9ba5b0;
--grn:#3fb950;--red:#f85149;--yel:#d29922;--blu:#58a6ff;--pur:#bc8cff}
/* Light palette (docs/dashboard-parity.md §2, 11 tokens). Applied for OS light
   under auto (no explicit data-theme), and for an explicit data-theme="light".
   A media query and an attribute selector can't share one declaration block, so
   the same token list is written twice — keep both in sync if the contract moves. */
@media (prefers-color-scheme:light){:root:not([data-theme="dark"]){
--bg:#f6f8fa;--card:#ffffff;--bd:#d0d7de;--bd2:#eaeef2;
--fg:#1f2328;--mut:#59636e;
--grn:#1a7f37;--red:#cf222e;--yel:#9a6700;--blu:#0969da;--pur:#8250df}}
:root[data-theme="light"]{
--bg:#f6f8fa;--card:#ffffff;--bd:#d0d7de;--bd2:#eaeef2;
--fg:#1f2328;--mut:#59636e;
--grn:#1a7f37;--red:#cf222e;--yel:#9a6700;--blu:#0969da;--pur:#8250df}
*{box-sizing:border-box}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}
header{display:flex;align-items:center;gap:10px;padding:12px 16px;
border-bottom:1px solid var(--bd);position:sticky;top:0;background:var(--bg);z-index:5}
.htitle{flex:1;min-width:0;font-size:15px;font-weight:600;white-space:nowrap;
overflow:hidden;text-overflow:ellipsis}
.htitle .mut{font-weight:400;font-size:13px}
.dot{width:11px;height:11px;border-radius:50%;flex:none;background:var(--mut)}
a.pill{color:inherit;text-decoration:none}
.pill{padding:3px 11px;border-radius:20px;font-size:13px;font-weight:600;
border:1px solid var(--bd);white-space:nowrap}
#theme{background:transparent;color:var(--fg);font:inherit;cursor:pointer}
#theme:hover{border-color:var(--blu)}
.live{animation:pulse 1.5s infinite}@keyframes pulse{50%{opacity:.3}}
.wrap{max-width:900px;margin:0 auto;padding:14px 16px 28px;
display:flex;flex-direction:column;gap:12px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:13px 15px}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.6px;color:var(--mut);
margin:0 0 9px;font-weight:600;display:flex;align-items:center;gap:8px}
.cnt{background:color-mix(in srgb,var(--card),var(--bd));color:var(--fg);border-radius:20px;padding:1px 9px;
font-size:12px;font-weight:600}
.state{font-size:20px;font-weight:700;display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.state .sub{font-size:13px;font-weight:500;color:var(--mut)}
.metrics{display:flex;flex-wrap:wrap;gap:13px 22px;margin-top:13px}
.m{display:flex;flex-direction:column;min-width:50px}
.m b{font-size:22px;font-weight:700;line-height:1.1}
.m span{color:var(--mut);font-size:12px;margin-top:3px}
.usage{margin-top:13px;border-top:1px solid var(--bd2);padding-top:11px}
.ur{display:flex;flex-wrap:wrap;gap:11px 20px;align-items:baseline}
.ur .u{display:flex;flex-direction:column;min-width:62px}
.ur .u b{font-size:17px;font-weight:700}
.ur .u span{color:var(--mut);font-size:12px}
.list{display:flex;flex-direction:column}
.row{display:flex;gap:10px;align-items:baseline;padding:8px 0;border-bottom:1px solid var(--bd2)}
.row:last-child{border-bottom:none}
.row .main{flex:1;min-width:0}
.ttl{font-weight:500;overflow-wrap:anywhere}
.note{color:var(--mut);font-size:13px;margin-top:3px;overflow-wrap:anywhere}
.rmeta{display:flex;align-items:center;justify-content:flex-end;gap:6px;
flex:0 1 auto;min-width:0;flex-wrap:wrap}
.age{color:var(--mut);font-size:12px;white-space:nowrap}
.rmeta.qd{max-width:42%}
.qdeps{white-space:normal;overflow-wrap:anywhere;text-align:right}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.badge{padding:2px 8px;border-radius:6px;font-size:12px;font-weight:600;white-space:nowrap}
/* Badges: tint = semantic token at 15% over --card, text = the token darkened 25%
   toward --fg. Both derive only from the 11 tokens (no hardcoded badge hex, parity
   §2); the --fg nudge lifts the token's own ~4.9:1-on-white to ≥5.4:1 on the tint
   in both themes (yellow alone can't clear 4.5:1 undarkened — see run contrast table). */
.b-done{background:color-mix(in srgb,var(--grn) 15%,var(--card));color:color-mix(in srgb,var(--grn) 75%,var(--fg))}
.b-fail{background:color-mix(in srgb,var(--red) 15%,var(--card));color:color-mix(in srgb,var(--red) 75%,var(--fg))}
.b-run{background:color-mix(in srgb,var(--blu) 15%,var(--card));color:color-mix(in srgb,var(--blu) 75%,var(--fg))}
.b-wait{background:color-mix(in srgb,var(--yel) 15%,var(--card));color:color-mix(in srgb,var(--yel) 75%,var(--fg))}
.b-gray{background:color-mix(in srgb,var(--mut) 15%,var(--card));color:color-mix(in srgb,var(--mut) 75%,var(--fg))}
.b-def{background:color-mix(in srgb,var(--mut) 15%,var(--card));color:color-mix(in srgb,var(--mut) 75%,var(--fg))}
.b-pur{background:color-mix(in srgb,var(--pur) 15%,var(--card));color:color-mix(in srgb,var(--pur) 75%,var(--fg))}
.b-blu{background:color-mix(in srgb,var(--blu) 15%,var(--card));color:color-mix(in srgb,var(--blu) 75%,var(--fg))}
/* Project chip: the hue is hashed from the name (--h, set inline), the lightness follows
   the theme — light text on dark, dark text on light (the dark one read 1.4:1 on white). */
.pchip{display:inline-block;border-radius:6px;padding:1px 7px;font-size:12px;
font-weight:600;margin-right:5px;border:1px solid hsl(var(--h,0),35%,44%);color:hsl(var(--h,0),65%,74%)}
@media (prefers-color-scheme:light){:root:not([data-theme="dark"]) .pchip{
color:hsl(var(--h,0),70%,26%);border-color:hsl(var(--h,0),45%,72%)}}
:root[data-theme="light"] .pchip{color:hsl(var(--h,0),70%,26%);border-color:hsl(var(--h,0),45%,72%)}
.cp{background:color-mix(in srgb,var(--card),var(--bd));border:1px solid var(--bd);color:var(--mut);border-radius:6px;
cursor:pointer;font-size:12px;line-height:1;padding:2px 6px;margin-left:5px;white-space:nowrap}
.cp:hover{color:var(--fg);border-color:var(--blu)}.cp.ok{color:var(--grn);border-color:var(--grn)}
.stg{display:inline-block;min-width:16px;height:16px;border-radius:4px;font-size:10px;
text-align:center;line-height:16px;font-weight:700;margin-right:2px}
.s-ok{background:color-mix(in srgb,var(--grn) 15%,var(--card));color:color-mix(in srgb,var(--grn) 75%,var(--fg))}.s-bad{background:color-mix(in srgb,var(--red) 15%,var(--card));color:color-mix(in srgb,var(--red) 75%,var(--fg))}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chips span{background:color-mix(in srgb,var(--card),var(--bd));border-radius:6px;padding:3px 9px;font-size:13px;color:var(--fg)}
details>summary{cursor:pointer;font-size:13px;font-weight:600;color:var(--fg);
list-style:none;display:flex;align-items:center;gap:8px;padding:2px 0}
details>summary::-webkit-details-marker{display:none}
details>summary::before{content:'▸';color:var(--mut);font-size:11px;flex:none}
details[open]>summary::before{content:'▾'}
details>summary .cnt{margin-left:auto}
.pbar{display:inline-block;width:56px;height:6px;border-radius:3px;background:color-mix(in srgb,var(--card),var(--bd));
overflow:hidden;vertical-align:middle}.pbar i{display:block;height:100%;background:var(--grn)}
/* project rows are one line: chip + title clipped with ellipsis (info diet). The title
   keeps at least 45% of the row; the badges wrap instead (390px clipped it to "…"). */
.prj .main>div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.prj .main{min-width:45%}
/* Narrow screens: the header keeps the name and the state; the clock and subtitle go
   (the last update time is in the footer). */
@media (max-width:480px){header{gap:8px;padding:10px 12px}#clock,.htitle .mut{display:none}}
/* Folded task groups: same-section rows sharing a project collapse under one tappable
   header row (▸ collapsed / ▾ open); kids are indented and keep their own row behaviour. */
.grphead{font-weight:600}
.gar{color:var(--mut);font-size:13px;flex:none;margin-left:auto}
.grpkids{padding-left:10px;border-left:2px solid var(--bd2)}
.more{margin-top:9px;background:color-mix(in srgb,var(--card),var(--bd));border:1px solid var(--bd);color:var(--blu);
border-radius:8px;cursor:pointer;font-size:13px;padding:7px 12px;width:100%}
.more:hover{border-color:var(--blu)}
.amode{background:color-mix(in srgb,var(--card),var(--bd));border:1px solid var(--bd);color:var(--blu);
border-radius:8px;cursor:pointer;font-size:12px;padding:3px 9px;margin-left:8px;white-space:nowrap}
.amode:hover{border-color:var(--blu)}.amode:disabled{opacity:.5;cursor:wait}
/* Triage card under an attention / parked row: reason, evidence, advice, the server's
   buttons, a one-line instruction box and the result sentence (tokens only). */
.tri{margin-top:6px;border-left:2px solid var(--bd);padding-left:8px}
/* The cards take the row's full width on their own line under the title and badges, not
   the column left of the badges (390px squeezed a card's options to half the screen). */
.row.hascard{flex-wrap:wrap;row-gap:0}
.cards{flex:1 0 100%;min-width:0}
.treason{font-size:13px;font-weight:600;overflow-wrap:anywhere}
.tadv{font-size:13px;margin-top:3px;overflow-wrap:anywhere}
.tacts{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.thint{font-size:12px;margin-top:2px}
.tbtn{background:color-mix(in srgb,var(--card),var(--bd));border:1px solid var(--bd);color:var(--blu);
border-radius:8px;cursor:pointer;font-size:12px;padding:3px 9px;white-space:nowrap}
.tbtn:hover{border-color:var(--blu)}.tbtn:disabled{opacity:.5;cursor:wait}
.tin{display:flex;gap:6px;margin-top:6px}
.tri-in{flex:1;min-width:0;background:var(--bg);color:var(--fg);border:1px solid var(--bd);
border-radius:6px;font:inherit;font-size:13px;padding:3px 8px}
.tmsg{font-size:13px;margin-top:4px;overflow-wrap:anywhere}
.tmsg.ok{color:var(--grn)}.tmsg.err{color:var(--red)}
/* Decision card: the same box as a triage card; an option is a sentence, so its button wraps. */
.dec .tbtn{white-space:normal;text-align:left;overflow-wrap:anywhere}
/* An option with a consequence takes its own line; the raw worker text stays folded. */
.dopt{display:flex;flex-direction:column;gap:2px;min-width:0}.dopt.full{flex-basis:100%}
.tlink{background:none;border:0;color:var(--blu);cursor:pointer;font-size:12px;padding:0;margin-top:6px}
.ddet{overflow-wrap:anywhere;margin-top:2px}
.empty{color:var(--mut);font-size:13px;padding:5px 0}
.mut{color:var(--mut)}
footer{text-align:center;color:var(--mut);font-size:12px;padding:16px}
/* Tap-through detail: rows with data-open open a full-screen panel above the
   live page (which keeps polling underneath, untouched). */
.clk{cursor:pointer}.clk:hover{background:color-mix(in srgb,var(--fg) 5%,var(--bg))}
.lnk{background:color-mix(in srgb,var(--card),var(--bd));border:1px solid var(--bd);color:var(--blu);border-radius:6px;
cursor:pointer;font-size:13px;padding:5px 10px}
.lnk:hover{border-color:var(--blu)}
/* Filled buttons with blue text take the badge rule's text colour (--blu 25% toward --fg):
   plain --blu on the filled button read 4.34:1 in light, under AA for 12–13px text. */
.more,.amode,.tbtn,.lnk{color:color-mix(in srgb,var(--blu) 75%,var(--fg))}
#dv{position:fixed;inset:0;background:var(--bg);z-index:20;overflow-y:auto}
.pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);border:1px solid var(--bd2);
border-radius:8px;padding:10px;font-size:13px;margin-top:6px}
.pre.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.kv{margin-top:9px}.kv .k{color:var(--mut);font-size:12px;font-weight:600}
.kv .v{overflow-wrap:anywhere}
#dv details{margin-top:6px}#dv .card>details{margin-top:0}
/* Detail screens draw the server's `view` (docs/dashboard-parity.md "Detail screens"):
   .md is prose, so it reads at 15px and keeps list depth; a wide table scrolls alone. */
.dtitle{font-size:18px;font-weight:700;line-height:1.4;overflow-wrap:anywhere;margin:6px 0 8px}
.md{font-size:15px;line-height:1.65;overflow-wrap:anywhere}
.md>:first-child{margin-top:0}.md>:last-child{margin-bottom:0}
.md p,.md .li,.md .q{margin:6px 0}
.md .mh{font-weight:700;margin:14px 0 4px}
.md .li{display:flex;gap:8px;padding-left:calc(var(--d,0)*16px)}
.md .li>i{flex:none;font-style:normal;color:var(--mut);min-width:12px}
.md .li>div{min-width:0;flex:1}
.md .q{border-left:3px solid var(--bd);padding-left:10px;color:var(--mut)}
.md code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.88em;
background:color-mix(in srgb,var(--card),var(--bd));border-radius:4px;padding:1px 4px}
.md hr{border:0;border-top:1px solid var(--bd2);margin:12px 0}
.tw{overflow-x:auto;margin:8px 0}
.tw table{border-collapse:collapse;font-size:13px;line-height:1.5}
.tw th,.tw td{border:1px solid var(--bd2);padding:5px 8px;text-align:left;vertical-align:top;min-width:64px;max-width:280px}
.ilink{color:color-mix(in srgb,var(--blu) 75%,var(--fg));cursor:pointer;text-decoration:underline;
text-underline-offset:2px;text-decoration-thickness:1px}
.rep{border-top:1px solid var(--bd2);padding:12px 0}.rep:first-of-type{border-top:0;padding-top:0}
.rep:last-child{padding-bottom:0}
.rep .rt{font-size:15px;font-weight:700;margin-bottom:4px;overflow-wrap:anywhere}
.rep .lnk{margin-top:8px}
.logd{color:var(--mut);font-size:12px;margin-top:10px}
#dv .tbtn{font-size:14px;padding:8px 14px}
</style></head><body>
<header>
  <span id="hdot" class="dot"></span>
  <div class="htitle">MaestroACP<span class="mut"> · @@dash.html.subtitle@@</span></div>
  <span id="hstate" class="pill">…</span>
  <a id="graph-link" class="pill" href="graph">@@dash.html.graph_link@@</a>
  <button id="theme" class="pill" type="button" aria-label="@@dash.html.theme_aria@@">@@dash.js.theme_auto@@</button>
  <span id="clock" class="mut mono"></span>
</header>
<main class="wrap" id="app">
  <!-- @@dash.cmt.status@@ — always visible triage -->
  <section class="card" id="c-status">
    <div class="state"><span id="state-line">…</span><span class="sub" id="state-sub"></span><span class="sub" id="state-acct"></span></div>
    <!-- first screen = status line + 3 action counts in section order (@@dash.cmt.action_counts@@). runs today·
         queue·todo open·usage·@@dash.js.slots@@ moved into @@dash.html.system@@ (#sys-metrics / #usage). -->
    <div class="metrics">
      <div class="m"><b id="mv-human">–</b><span>@@dash.html.decide@@</span></div>
      <div class="m"><b id="mv-attn">–</b><span>@@dash.html.broken@@</span></div>
      <div class="m"><b id="mv-active">–</b><span>@@dash.html.in_progress@@</span></div>
    </div>
    <div class="tmsg" id="tri-toast" role="status" hidden></div>
  </section>

  <!-- Section order (docs/dashboard-parity.md "Page layout"): what a person acts on first —
       decide · broken · running · waiting — then the project overview, usage and history. -->
  <!-- @@dash.cmt.human@@ -->
  <section class="card" id="c-human">
    <h2>@@dash.html.to_decide@@ <span class="cnt" id="cnt-urgent">0</span></h2>
    <div class="list" id="human-urgent"></div>
    <details id="d-humanlife" style="margin-top:8px">
      <summary>🎓 @@dash.html.life@@ <span class="cnt" id="cnt-life">0</span></summary>
      <div class="list" id="human-life"></div>
    </details>
    <details id="d-humandev" style="margin-top:8px">
      <summary>🛠 @@dash.html.dev@@ <span class="cnt" id="cnt-dev">0</span></summary>
      <div class="list" id="human-dev"></div>
    </details>
    <details id="d-humanblocked" style="margin-top:8px">
      <summary>🔗 @@dash.html.blocked@@ <span class="cnt" id="cnt-blocked">0</span></summary>
      <div class="list" id="human-blocked"></div>
    </details>
    <details id="d-humanlater" style="margin-top:8px">
      <summary>⏳ @@dash.html.later@@ <span class="cnt" id="cnt-later">0</span></summary>
      <div class="list" id="human-later"></div>
    </details>
  </section>

  <!-- @@dash.cmt.broken@@ -->
  <section class="card" id="c-attention">
    <h2>@@dash.html.broken@@ <span class="cnt" id="cnt-attn">0</span></h2>
    <div class="list" id="attention"></div>
  </section>

  <!-- @@dash.cmt.active@@ -->
  <section class="card" id="c-active">
    <h2>@@dash.html.in_progress@@ <span class="cnt" id="cnt-active">0</span></h2>
    <div class="list" id="active"></div>
    <button class="more" data-sec="active" hidden>@@dash.html.more@@</button>
  </section>

  <!-- @@dash.cmt.queue@@ -->
  <section class="card" id="c-queue">
    <details id="d-queue">
      <summary>@@dash.html.queue@@ <span class="cnt" id="cnt-queue">0</span></summary>
      <div class="list" id="queue"></div>
      <details id="d-queue-upcoming" hidden style="margin-top:8px">
        <summary>⏳ @@dash.html.later@@ <span class="cnt" id="cnt-queue-upcoming">0</span></summary>
        <div class="list" id="queue-upcoming"></div>
      </details>
      <details id="d-queue-blocked" hidden style="margin-top:8px">
        <summary>🔗 @@dash.html.blocked@@ <span class="cnt" id="cnt-queue-blocked">0</span></summary>
        <div class="list" id="queue-blocked"></div>
      </details>
    </details>
  </section>

  <!-- @@dash.cmt.projects@@ -->
  <section class="card" id="c-projects">
    <h2>@@dash.html.projects@@ <span class="cnt" id="cnt-proj">0</span></h2>
    <div class="list" id="projects"></div>
    <button class="more" data-sec="projects" hidden>@@dash.html.more@@</button>
    <details id="d-projhold" hidden style="margin-top:8px">
      <summary>@@dash.html.on_hold@@ <span class="cnt" id="cnt-projhold">0</span></summary>
      <div class="list" id="projects-hold"></div>
    </details>
  </section>

  <!-- usage vs results: project x kind (server-aggregated and worded, read-only). Collapsed; hidden until the server sends rows. -->
  <section class="card" id="c-uv" hidden>
    <details id="d-uv">
      <summary><span id="uv-title"></span> <span class="cnt" id="cnt-uv"></span></summary>
      <div id="uv"></div>
    </details>
  </section>

  <!-- @@dash.cmt.system_1@@
       <details>/<div id> @@dash.cmt.system_2@@
       @@dash.cmt.system_3@@ -->
  <section class="card" id="c-recent">
    <details id="d-sys">
      <summary>@@dash.html.system@@</summary>
      <!-- runs today/queue/todo open·@@dash.js.slots@@·usage: moved off the first screen (same ids,
           update()/setUsage/setState keep working since the elements only moved). -->
      <div id="sys-metrics">
        <div class="metrics">
          <div class="m"><b id="mv-runs">–</b><span>runs today</span></div>
          <div class="m"><b id="mv-queue">–</b><span>queue</span></div>
          <div class="m"><b id="mv-open">–</b><span>todo open</span></div>
        </div>
        <div class="note" id="sys-slots"></div>
      </div>
      <div class="usage" id="usage" hidden></div>
      <details id="d-recent" open style="margin-top:8px">
        <summary>@@dash.html.history@@ <span class="cnt" id="cnt-recent">0</span></summary>
        <div class="list" id="recent"></div>
        <button class="more" data-sec="recent" hidden>@@dash.html.more@@</button>
      </details>
      <details id="d-agents" style="margin-top:8px">
        <summary>@@dash.html.agents@@ <span class="cnt" id="cnt-agents">0</span></summary>
        <div class="list" id="agents"></div>
      </details>
      <details id="d-mode" style="margin-top:8px">
        <summary>@@dash.html.by_mode@@ <span class="cnt" id="cnt-mode">0</span></summary>
        <div class="chips" id="mode"></div>
      </details>
      <details id="d-deps" style="margin-top:8px">
        <summary>🔗 @@dash.html.deps@@ <span class="cnt" id="cnt-deps">0</span></summary>
        <div class="list" id="deps"></div>
      </details>
      <!-- @@dash.cmt.runs_placeholder@@ -->
      <div id="d-runs" hidden><span class="cnt" id="cnt-runs">0</span><div class="list" id="runs"></div></div>
    </details>
  </section>
</main>
<footer>@@dash.html.footer@@ · <span id="upd"></span></footer>
<div id="dv" hidden>
  <header>
    <button class="lnk" id="dv-back" title="@@dash.html.back@@">←</button>
    <div class="htitle" id="dv-title">@@dash.html.detail@@</div>
    <button class="lnk" id="dv-reload" title="@@dash.html.reload@@">↻</button>
  </header>
  <main class="wrap" id="dv-body"></main>
</div>
<script>
// The shell above is static markup. tick() mounts delegated handlers ONCE, then
// each 3s poll only rewrites the leaf list bodies + metric numbers — it never
// wipes the whole #app — so open <details>, page scroll, and @@dash.html.more@@ stay put.
const $=id=>document.getElementById(id);
const esc=s=>(s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const esca=s=>(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// Ledger state → [label, badge class]; the raw state stays in the tooltip, an unknown one shows as is.
const ST={done:['@@dash.js.st_done@@','b-done'],failed:['@@dash.js.st_failed@@','b-fail'],deferred:['@@dash.js.st_deferred@@','b-def'],in_progress:['@@dash.html.in_progress@@','b-run'],accepted:['@@dash.js.st_accepted@@','b-run'],dispatched:['@@dash.js.qw_assigned@@','b-run'],awaiting_human:['@@dash.js.st_awaiting_human@@','b-wait']};
const badge=s=>{const m=ST[s]||[s,'b-gray'];return `<span class="badge ${m[1]}" title="${esca(s)}">${esc(m[0])}</span>`};
function pcolor(s){let h=0;for(const c of(s||''))h=(h*31+c.charCodeAt(0))>>>0;return h%360}
function copyBtn(id){return `<button class="cp" data-cp="${esca(id)}" title="@@dash.js.copy_id@@ ${esca(id)}">⧉ id</button>`}
function pchip(p){if(!p)return '';return `<span class="pchip" style="--h:${pcolor(p)}" title="@@dash.js.project@@ ${esca(p)}">${esc(p)}</span>`}
function tlabel(slug,title,project){return `${pchip(project)}<span class="ttl">${esc(title||slug)}</span>`}
// List rows carry no ⧉ id button (info diet); only the task/run detail views do.
function stages(st){return (st||[]).map(s=>`<span class="stg ${s.rc===0?'s-ok':'s-bad'}" title="${esc(s.name)} rc=${s.rc}">${esc((s.name[0]||'?').toUpperCase())}</span>`).join('')}
const empty=t=>`<div class="empty">${t}</div>`;
const dur=s=>{if(s==null)return '—';if(s<=0)return '@@dash.js.now@@';const h=Math.floor(s/3600),m=Math.floor((s%3600)/60);return h?`${h}@@dash.js.hours@@ ${m}@@dash.js.minutes@@`:`${m}@@dash.js.minutes@@`};
const at=e=>e==null?'':new Date(e*1000).toLocaleString('@@dash.js.locale@@',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});

const LIM=10, PROJLIM=5, ACTLIM=6, showAll={runs:false,recent:false,projects:false,active:false};
let last=null, mounted=false;

const WHY={parked:['@@dash.js.why_parked@@','b-wait'],owned:['@@dash.js.why_owned@@','b-pur'],todo:['@@dash.js.why_todo@@','b-blu'],blocked:['@@dash.html.blocked@@','b-gray'],manual:['@@dash.js.why_manual@@','b-gray'],backlog:['@@dash.js.why_backlog@@','b-blu']};
const whyBadge=w=>{const m=WHY[w]||['?','b-gray'];return `<span class="badge ${m[1]}">${m[0]}</span>`};

const md=s=>s?String(s).slice(5).replace('-','/').replace('T',' '):'';
// The row note, unless its card already says it (the server's `note_in_card`); with a card
// or a retry line below, an empty note draws nothing instead of '—'.
const noteLine=(t,r)=>r.note_in_card||(!t&&(r.decision||r.triage||r.wait_text))?'':`<div class="note">${esc(t)||'—'}</div>`;
// `⛓ N` = N unfinished depends_on (title lists them). A symbol + a count, so no
// new i18n key is needed and the ko/en DASHBOARD parity test is untouched.
// The cards (decision, then triage) follow the badges on a line of their own (.cards).
const humanRow=r=>`<div class="row clk${r.decision||r.triage?' hascard':''}" data-open="task:${esca(r.slug)}"><div class="main"><div>${tlabel(r.slug,r.title,r.project)}</div>${noteLine(r.action,r)}</div><div class="rmeta">${(r.waiting_on||[]).length?`<span class="age" title="${esca((r.waiting_on||[]).join(', '))}">⛓ ${(r.waiting_on||[]).length}</span> `:''}${r.later&&r.not_before?`<span class="age">${esc(md(r.not_before))}@@dash.js.from@@</span> `:''}${r.due?`<span class="age">~${esc(md(r.due))}</span> `:''}${whyBadge(r.why)}</div>${r.decision||r.triage?`<div class="cards">${decBlock(r.slug,r.decision)}${triBlock(r.slug,r.triage)}</div>`:''}</div>`;
// A failed run the orchestrator retries by itself carries the queue's line (wait_text) here,
// since the task is drawn in @@dash.html.broken@@ only.
const attnRow=r=>`<div class="row clk${r.triage?' hascard':''}" data-open="task:${esca(r.task)}"><div class="main"><div>${tlabel(r.task,r.title,r.project)}</div>${noteLine(r.note,r)}${r.wait_text?`<div class="note">${esc(r.wait_text)}</div>`:''}</div><div class="rmeta">${badge(r.state)}${r.capacity_limited?' <span class="badge b-gray">@@dash.js.capacity@@</span>':''}${r.refail?` <span class="age">↻${r.refail}</span>`:''} <span class="age mono">${esc(r.age)}</span></div>${r.triage?`<div class="cards">${triBlock(r.task,r.triage)}</div>`:''}</div>`;
// No badge for in_progress under the "running" title; accepted (and an older server's assigned rows) keep theirs.
const activeRow=r=>`<div class="row clk" data-open="task:${esca(r.task)}"><div class="main"><div>${tlabel(r.task,r.title,r.project)}</div>${(r.agent&&!r.agent_is_default)?`<div class="note">agent ${esc(r.agent)}</div>`:''}</div><div class="rmeta">${r.state!=='in_progress'?badge(r.state)+' ':''}<span class="age mono">${esc(r.age)}</span></div></div>`;
// A project's ⚠ N counts its tasks parked for a person or failed, so it is yellow (attention):
// red stays with the failed badge of a broken row.
const PST={waiting:['@@dash.html.on_hold@@','b-wait'],blocked:['@@dash.html.blocked@@','b-gray']};
const projRow=r=>{const t=r.leaves_total||0,dn=r.leaves_done||0,pc=t?Math.round(dn*100/t):0,st=PST[r.status];
  return `<div class="row clk prj" data-open="task:${esca(r.slug)}"><div class="main"><div>${tlabel(r.slug,r.title,r.project)}</div></div><div class="rmeta">${r.active?`<span class="badge b-run">● ${r.active}</span> `:''}${r.attention?`<span class="badge b-wait">⚠ ${r.attention}</span> `:''}${st?`<span class="badge ${st[1]}">${st[0]}</span> `:''}${r.last_age?`<span class="age" title="@@dash.js.last_activity@@ ${esca(r.last_activity)} @@dash.js.latest_of@@">${esc(r.last_age)}@@dash.js.ago@@</span> `:''}<span class="pbar" title="${dn}/${t}@@dash.js.done@@"><i style="width:${pc}%"></i></span> <span class="age mono">${dn}/${t}</span></div></div>`};
const runRow=r=>{const w=r.when||'';return `<div class="row clk" data-open="run:${esca(r.run)}"><div class="main"><div>${tlabel(r.slug,r.title,r.project)} <span class="age mono">${esc(w.slice(0,2))}:${esc(w.slice(2,4))}</span></div><div class="note">${stages(r.stages)||'—'}${(r.artifacts||[]).length?' · '+esc((r.artifacts||[]).join(', ')):''}</div></div></div>`};
const recentRow=r=>`<div class="row clk" data-open="task:${esca(r.task)}"><div class="main"><div>${tlabel(r.task,r.title,r.project)}</div><div class="note">${esc(r.note)||'—'}</div></div><div class="rmeta">${badge(r.state)}${r.todo_status&&r.todo_status!=='open'?` <span class="age">(${esc(r.todo_status)})</span>`:''} <span class="age mono">${esc(r.age)}</span></div></div>`;
// work|game mode (agent_mode.py): a game agent is out of heavy routing. A remote
// card gets one toggle button; the mode badge shows only while in game.
const agentGame=a=>a.mode==='game';
const agentModeBadge=a=>agentGame(a)?` <span class="badge b-wait">@@dash.js.agent_game@@</span>${a.mode_since?` <span class="note" style="display:inline">${esc('@@dash.js.agent_game_since@@'.replace('{since}',md(String(a.mode_since).slice(0,16))))}</span>`:''}`:'';
const agentModeBtn=a=>a.kind==='ai-remote'?`<button class="amode" data-amode="${esca(a.id)}" data-to="${agentGame(a)?'work':'game'}">${agentGame(a)?'@@dash.js.agent_btn_work@@':'@@dash.js.agent_btn_game@@'}</button>`:'';
const agentRow=a=>`<div class="row"><div class="main"><div><span class="dot" style="display:inline-block;width:9px;height:9px;margin-right:6px;background:${a.alive?'var(--grn)':'var(--mut)'}"></span>${esc(a.id)} <span class="note" style="display:inline">${esc(a.kind)}</span>${agentModeBadge(a)}</div><div class="note">${esc(a.host)||'—'}</div></div><span class="age mono">${a.age?esc(a.age)+'@@dash.js.ago@@':'—'}</span>${agentModeBtn(a)}</div>`;
async function setAgentMode(btn){
  btn.disabled=true;
  try{
    const r=await fetch('/api/agent-mode',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({agent:btn.dataset.amode,mode:btn.dataset.to,reason:'dashboard'})});
    if(!r.ok)throw new Error(String(r.status));
    await tick();
  }catch(_){btn.disabled=false;btn.textContent='✗ @@dash.js.agent_mode_failed@@'}
}
// Triage card (orchestrator/triage.py; the server judges, this only renders): reason,
// evidence, advice and the buttons the server offers (labels included). A click posts
// {task, action[, text]} to /api/action and shows the reply message as-is, never an HTTP
// status. No confirm dialog: the click is the approval. Per-slug UI state survives the poll.
const triState={};
const ts=s=>triState[s]||(triState[s]={});
function triBlock(slug,t){
  if(!t)return '';
  const st=ts(slug),s=esca(slug),dis=st.busy?' disabled':'';
  const ev=(t.evidence||[]).map(e=>`<div class="note">${esc(e)}</div>`).join('');
  const btns=(t.actions||[]).map(a=>`<button class="tbtn" data-act="${esca(a.id)}" data-slug="${s}"${dis}>${esc(a.label)}</button>`).join('');
  // one line per button, under the row: what that button does (the server's sentence)
  const hints=(t.actions||[]).filter(a=>a.hint).map(a=>`<div class="note thint">${esc(a.hint)}</div>`).join('');
  const box=st.open?`<div class="tin"><input class="tri-in" data-slug="${s}" maxlength="500" placeholder="@@dash.js.tri_placeholder@@" value="${esca(st.draft)}"><button class="tbtn" data-act="instruct-send" data-slug="${s}"${dis}>@@dash.js.tri_send@@</button></div>`:'';
  const msg=(st.busy&&!st.ans)?'<div class="tmsg">@@dash.js.tri_sending@@</div>':(st.msg?`<div class="tmsg ${st.ok?'ok':'err'}">${esc(st.msg)}</div>`:'');
  return `<div class="tri"><div class="treason">${esc(t.reason)}</div>${ev}${t.advice?`<div class="tadv">${esc(t.advice)}</div>`:''}${btns?`<div class="tacts">${btns}</div>`:''}${hints}${box}${msg}</div>`;
}
// The result also lands on the status card for 15 s: a cancel or merge removes the row.
let triToastTimer=null;
function triToast(msg,ok){const el=$('tri-toast');if(!el)return;el.textContent=msg;el.className='tmsg '+(ok?'ok':'err');el.hidden=false;
  clearTimeout(triToastTimer);triToastTimer=setTimeout(()=>{el.hidden=true},15000)}
// A decision card answers through the same sender: option (1-based) or text, action 'answer'.
// Its own reply line (st.amsg) and draft (st.adraft) keep it apart from a triage card on the same row.
async function triAct(slug,action,text,option){
  const st=ts(slug);if(st.busy)return;
  st.ans=action==='answer';
  st.busy=true;st.msg='';st.amsg='';if(last)update(last);
  let ok=false,msg='@@dash.js.tri_net_fail@@';
  try{
    const r=await fetch('/api/action',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify(option!=null?{task:slug,action,option}:(text==null?{task:slug,action}:{task:slug,action,text}))});
    const j=await r.json();
    if(j&&typeof j.message==='string'&&j.message){msg=j.message;ok=j.ok===true}
  }catch(_){}
  st.busy=false;
  if(st.ans){st.amsg=ok?'':msg;if(ok)st.adraft=''}
  else{st.msg=msg;st.ok=ok;if(ok){st.open=false;st.draft=''}}
  triToast(msg,ok);
  await tick();
  if(ok&&dcur&&dcur.slug===slug&&dstack.length)showDetail(dstack[dstack.length-1],true);
}
function triSend(slug){const st=ts(slug),v=(st.draft||'').trim();
  if(!v){st.msg='@@dash.js.tri_need_text@@';st.ok=false;if(last)update(last);return}
  triAct(slug,'instruct',v)}
function triClick(btn){
  const slug=btn.dataset.slug||'',act=btn.dataset.act||'',st=ts(slug);
  if(act==='instruct'){st.open=!st.open;st.msg='';if(last)update(last);
    if(st.open){const el=[...document.querySelectorAll($('dv').hidden?'.tri-in':'#dv .tri-in')].find(x=>x.dataset.slug===slug&&x.dataset.kind!=='answer');if(el)el.focus()}
    return}
  if(act==='instruct-send'){triSend(slug);return}
  triAct(slug,act,null);
}
const depRow=r=>`<div class="row"><div class="main"><div class="ttl mono">${esc(r.name)}</div><div class="note">${r.provides?'provides: '+esc(r.provides):'—'}${(r.depends_on||[]).length?' · ← '+r.depends_on.map(esc).join(', '):''}${(r.consumers||[]).length?' · → '+r.consumers.map(esc).join(', '):''}</div></div></div>`;
// Decision card (orchestrator/triage.py "Decision cards"; the server judges, this only renders):
// the question, one button per option exactly as sent, and a one-line box for any other answer.
// A click posts {task, action:'answer', option} (option = 1-based position) or {task, action:'answer',
// text} to /api/action and shows the reply message as-is. No confirm dialog. An answer only records:
// the server writes the choice down and runs nothing, whatever the option says.
// A parked run's card adds optional keys, drawn when present: background lines, what each option
// leads to (under its button), the recommended option and why, and the worker's raw text, folded
// behind a toggle (st.dopen survives the poll). Missing keys draw the card exactly as before.
function decBlock(slug,d){
  if(!d)return '';
  const st=ts(slug),s=esca(slug),dis=st.busy?' disabled':'';
  const cons=d.consequences||[],rec=d.recommended||0;
  const bg=(d.background||[]).map(b=>`<div class="note">${esc(b)}</div>`).join('');
  const opts=(d.options||[]).map((o,i)=>`<div class="dopt${cons[i]?' full':''}"><button class="tbtn" data-dec="opt" data-n="${i+1}" data-slug="${s}"${dis}>${esc(o)}${rec===i+1?` <span class="badge b-pur">@@dash.js.dec_recommended@@</span>`:''}</button>${cons[i]?`<div class="note">→ ${esc(cons[i])}</div>`:''}</div>`).join('');
  const why=rec&&d.reason?`<div class="tadv">@@dash.js.dec_reason@@: ${esc(d.reason)}</div>`:'';
  const det=d.detail?`<button class="tlink" data-dec="detail" data-slug="${s}">@@dash.js.dec_detail@@ ${st.dopen?'▾':'▸'}</button>${st.dopen?`<div class="note mono ddet">${esc(d.detail)}</div>`:''}`:'';
  const msg=(st.busy&&st.ans)?'<div class="tmsg">@@dash.js.tri_sending@@</div>':(st.amsg?`<div class="tmsg err">${esc(st.amsg)}</div>`:'');
  return `<div class="tri dec">${d.question?`<div class="treason">${esc(d.question)}</div>`:''}${bg}${opts?`<div class="tacts">${opts}</div>`:''}${why}<div class="tin"><input class="tri-in" data-kind="answer" data-slug="${s}" maxlength="500" placeholder="@@dash.js.dec_placeholder@@" value="${esca(st.adraft)}"><button class="tbtn" data-dec="send" data-slug="${s}"${dis}>@@dash.js.tri_send@@</button></div>${det}${msg}</div>`;
}
function decSend(slug){const st=ts(slug),v=(st.adraft||'').trim();
  if(!v){st.amsg='@@dash.js.dec_need_text@@';if(last)update(last);return}
  triAct(slug,'answer',v)}
function decClick(btn){
  const slug=btn.dataset.slug||'';
  if(btn.dataset.dec==='detail'){const st=ts(slug);st.dopen=!st.dopen;if(last)update(last);return}
  if(btn.dataset.dec==='send'){decSend(slug);return}
  triAct(slug,'answer',null,Number(btn.dataset.n));
}

// @@dash.html.queue@@ (docs/dashboard-parity.md "@@dash.html.queue@@"): the server judges `wait`; rows render in the
// order received (tick order). Existing badge classes only — no new colours.
const QW={assigned:['@@dash.js.qw_assigned@@','b-run'],next_tick:['@@dash.js.qw_next_tick@@','b-run'],no_slot:['@@dash.js.qw_no_slot@@','b-def'],checkout_busy:['@@dash.js.qw_checkout_busy@@','b-def'],gradle_cap:['@@dash.js.qw_gradle_cap@@','b-def'],low_memory:['@@dash.js.qw_low_memory@@','b-wait'],host_in_use:['@@dash.js.qw_host_in_use@@','b-wait'],usage_hold:['HOLD','b-wait'],paused:['PAUSED','b-wait'],budget:['@@dash.js.qw_budget@@','b-wait'],cooldown:['@@dash.js.qw_retry@@','b-gray'],capacity:['@@dash.js.qw_retry@@','b-gray']};
const qwBadge=w=>{const m=QW[w]||[w||'?','b-gray'];return `<span class="badge ${m[1]}">${esc(m[0])}</span>`};
// One row of `waiting` (server-worded `reason`); an older server's `queue` row carries wait_text/holder instead.
const queueRow=(r,i)=>{const why=r.reason||r.wait_text||'';return `<div class="row clk" data-open="task:${esca(r.slug)}"><div class="main"><div><span class="age mono">${i+1}</span> ${tlabel(r.slug,r.title,r.project)}</div><div class="note">${[esc(why),r.holder&&!why.includes(r.holder)?'← '+esc(r.holder):'',r.since?esc(md(String(r.since).slice(0,16)))+'@@dash.js.from@@':''].filter(Boolean).join(' · ')||'—'}</div></div><div class="rmeta">${qwBadge(r.wait)}</div></div>`};
const upcomingRow=r=>`<div class="row clk" data-open="task:${esca(r.slug)}"><div class="main"><div>${tlabel(r.slug,r.title,r.project)}</div></div><div class="rmeta"><span class="age">${esc(md(r.not_before))}@@dash.js.from@@</span></div></div>`;
const blockedRow=r=>`<div class="row clk" data-open="task:${esca(r.slug)}"><div class="main"><div>${tlabel(r.slug,r.title,r.project)}</div></div><div class="rmeta qd"><span class="age qdeps">${(r.waiting_on||[]).length?'← '+r.waiting_on.map(esc).join(', '):'@@dash.js.deps_done@@'}</span></div></div>`;
// Open/closed of the queue <details> survives reloads under the contract keys
// mdash.sec.queue / mdash.sec.queue-upcoming / mdash.sec.queue-blocked; the
// usage-vs-results card keeps its own under mdash.sec.usage-value.
const QSEC={'d-queue':'queue','d-queue-upcoming':'queue-upcoming','d-queue-blocked':'queue-blocked','d-uv':'usage-value'};
const secKey=s=>'mdash.sec.'+s;
function secMount(){for(const [id,s] of Object.entries(QSEC)){const el=$(id);if(!el)continue;
  try{el.open=localStorage.getItem(secKey(s))==='1'}catch(_){}
  el.addEventListener('toggle',()=>{try{localStorage.setItem(secKey(s),el.open?'1':'0')}catch(_){}})}}

const fill=(id,list,render,emptyMsg)=>{$(id).innerHTML=list.length?list.map(render).join(''):empty(emptyMsg)};
// Fold: within ONE section, rows sharing a non-empty `group` (count>=2) collapse into
// a single tappable header row placed at the group's first appearance (default
// collapsed). Open/closed is kept per section+group in localStorage so it survives both
// the 3s poll (leaf innerHTML swap) and a full reload. group='' or singletons stay as
// standalone rows, rendered in place by the section's own row renderer.
// Theme toggle: header button cycles auto→light→dark→auto. auto leaves <html>
// with no data-theme (CSS falls back to prefers-color-scheme). The pre-paint
// <head> script already set data-theme from storage before first paint; here we
// keep the button label in sync and handle clicks. Storage key = 'mdash.theme'.
const THEMES=['auto','light','dark'];
const THEME_LBL={auto:'@@dash.js.theme_auto@@',light:'@@dash.js.theme_light@@',dark:'@@dash.js.theme_dark@@'};
const themeGet=()=>{try{const t=localStorage.getItem('mdash.theme');return THEMES.includes(t)?t:'auto'}catch(_){return 'auto'}};
const themeApply=t=>{const el=document.documentElement;if(t==='light'||t==='dark')el.dataset.theme=t;else delete el.dataset.theme;const b=$('theme');if(b)b.textContent=THEME_LBL[t]||THEME_LBL.auto};
const themeSet=t=>{try{localStorage.setItem('mdash.theme',t)}catch(_){}themeApply(t)};

const grpKey=(sec,g)=>'mdash.grp.'+sec+'.'+g;
const grpOpen=(sec,g)=>{try{return localStorage.getItem(grpKey(sec,g))==='1'}catch(_){return false}};
const grpSet=(sec,g,v)=>{try{localStorage.setItem(grpKey(sec,g),v?'1':'0')}catch(_){}};
function foldFill(id,sec,list,render,emptyMsg){
  if(!list.length){$(id).innerHTML=empty(emptyMsg);return}
  const cnt={};for(const r of list){const g=r.group||'';if(g)cnt[g]=(cnt[g]||0)+1}
  const seen={};let h='';
  for(const r of list){
    const g=r.group||'';
    if(g&&cnt[g]>=2){
      if(seen[g])continue;                         // fold emitted at first appearance
      seen[g]=1;
      const op=grpOpen(sec,g);
      const kids=list.filter(x=>(x.group||'')===g).map(render).join('');
      h+=`<div class="grp"><div class="row grphead clk" data-gsec="${esca(sec)}" data-grp="${esca(g)}">${pchip(g)}<span class="cnt">${cnt[g]}@@dash.js.count@@</span><span class="gar">${op?'▾':'▸'}</span></div><div class="grpkids"${op?'':' hidden'}>${kids}</div></div>`;
    }else h+=render(r);                             // singleton / no-group → standalone
  }
  $(id).innerHTML=h;
}
function fillMore(sec,list,render){
  const shown=showAll[sec]?list:list.slice(0,LIM);
  $(sec).innerHTML=list.length?shown.map(render).join(''):empty('@@dash.js.none@@');
  const btn=document.querySelector(`.more[data-sec="${sec}"]`);
  if(btn){if(list.length>LIM){btn.hidden=false;btn.textContent=showAll[sec]?'@@dash.js.less@@':`@@dash.html.more@@ (+${list.length-LIM})`}else btn.hidden=true}
}
// Unified history: runs ∪ recent, deduped by slug (a run wins over a ledger-only
// recent — it carries more of "what happened"), newest first. Time key uses only
// existing fields: run `YYYYMMDDTHHMMSS-…`[:15] and recent `updated` ISO, both
// stripped to digits (YYYYMMDDHHMMSS) and compared as strings. Each row keeps its
// own click target (run→run:, task→task:) via its original renderer.
const histRow=h=>h.k==='run'?runRow(h.row):recentRow(h.row);
function renderHistory(d){
  const seen={},hist=[];
  for(const r of (d.runs||[])){const s=r.slug||'';if(s)seen[s]=1;
    hist.push({k:'run',slug:s,t:(r.run||'').slice(0,15).replace(/\\D/g,''),row:r})}
  for(const r of (d.recent||[])){const s=r.task||'';if(s&&seen[s])continue;
    hist.push({k:'task',slug:s,t:(r.updated||'').replace(/\\D/g,''),row:r})}
  hist.sort((a,b)=>b.t.localeCompare(a.t));
  $('cnt-recent').textContent=hist.length;
  const shown=showAll.recent?hist:hist.slice(0,LIM);
  $('recent').innerHTML=hist.length?shown.map(histRow).join(''):empty('@@dash.js.none@@');
  const btn=document.querySelector('.more[data-sec="recent"]');
  if(btn){if(hist.length>LIM){btn.hidden=false;btn.textContent=showAll.recent?'@@dash.js.less@@':`@@dash.html.more@@ (+${hist.length-LIM})`}else btn.hidden=true}
}

// worker_state (from /api/status) → badge label / short tag / color / live dot.
// `label` reads in the big state line, `hs` is the compact header chip.
const WSTATE={
  paused:        {label:'⏸ PAUSED',   hs:'PAUSED', color:'var(--yel)', live:false},
  hold:          {label:'⛔ usage HOLD',hs:'HOLD',  color:'var(--red)', live:false},
  budget:        {label:'⏳ @@dash.js.ws_budget@@', hs:'budget', color:'var(--yel)', live:false},
  running:       {label:'● @@dash.js.ws_running@@', hs:'@@dash.js.ws_running_hs@@', color:'var(--grn)', live:true},
  post_run:      {label:'◍ @@dash.js.ws_post_run@@',  hs:'@@dash.js.ws_post_run_hs@@', color:'var(--grn)', live:true},
  waiting_serial:{label:'◷ @@dash.js.ws_serial@@',  hs:'@@dash.js.ws_serial_hs@@',color:'var(--yel)', live:false},
  no_work:       {label:'○ @@dash.js.ws_idle@@',hs:'@@dash.js.ws_idle@@',color:'var(--mut)', live:false},
};
function setState(d){
  const sl=$('state-line'),hs=$('hstate');
  // Current Claude account (/api/status.account, leaf ③): the server decides, this only renders.
  // Missing key (older server) → blank; null active → '@@dash.js.account@@ -'. Leaf ④: ' · PAUSED' when
  // every account is unavailable (a.paused); accounts[]/last_switch are not rendered here.
  // Multi-account capacity: '@@dash.js.slots@@ used/max (name used/max, …)' from a.slots, which the
  // server (collect_account_slots) computes from the runner's snapshot — rendered only when a
  // runner has reported (total_max != null), else omitted. Server computes, client renders.
  // Off the first-screen account line (info diet) → #sys-slots inside @@dash.html.system@@.
  const ae=$('state-acct');
  if(ae){const a=d.account;ae.textContent=a?('@@dash.js.account@@ '+(a.active?`${a.active} (${a.source})`:'-')+(a.paused?' · PAUSED':'')):'';}
  const se=$('sys-slots');
  if(se){const a=d.account,s=a&&a.slots;
    if(s&&s.total_max!=null){
      const pa=(s.per_account||[]).map(r=>`${r.name} ${r.used}/${r.max==null?'-':r.max}`).join(', ');
      se.textContent=`@@dash.js.slots@@ ${s.total_used}/${s.total_max}`+(pa?` (${pa})`:'');}
    else se.textContent='';}
  const m=d.worker_state&&WSTATE[d.worker_state];
  if(m){
    sl.textContent=m.label;sl.style.color=m.color;
    hs.textContent=m.hs;hs.style.color=m.color;hs.style.borderColor=m.color;
    $('hdot').style.background=m.color;$('hdot').className='dot'+(m.live?' live':'');
    // The server already says *why* in one safe line; show it verbatim, but for
    // a usage HOLD prefer the live release countdown when the guard provides one.
    let sub=d.worker_state_detail||'';
    if(d.worker_state==='hold'&&d.usage){const s=d.usage.blocked_in_s;
      if(s!=null&&s>0)sub=`@@dash.js.hold_release@@ ${dur(s)}@@dash.js.later@@`}
    $('state-sub').textContent=sub;
    return;
  }
  // Fallback: an older server without worker_state — the legacy paused/hold/busy/idle logic.
  const paused=d.paused,busy=d.worker_busy,hold=d.usage&&!d.usage.allowed;
  let label,color,live=false;
  if(paused){label='⏸ PAUSED';color='var(--yel)'}
  else if(hold){label='⛔ usage HOLD';color='var(--red)'}
  else if(busy){label='● @@dash.js.ws_running@@';color='var(--grn)';live=true}
  else{label='○ @@dash.js.ws_idle@@';color='var(--mut)'}
  sl.textContent=label;sl.style.color=color;
  hs.textContent=paused?'PAUSED':(hold?'HOLD':(busy?'@@dash.js.ws_running_hs@@':'@@dash.js.ws_idle@@'));
  hs.style.color=color;hs.style.borderColor=color;
  $('hdot').style.background=color;$('hdot').className='dot'+(live?' live':'');
  let sub='';
  if(hold&&d.usage){const s=d.usage.blocked_in_s;sub=s!=null&&s>0?`@@dash.js.hold_release@@ ${dur(s)}@@dash.js.later@@`:'@@dash.js.hold_next_guard@@'}
  else if(busy){sub=`${d.active.length} @@dash.js.tasks_running@@`}
  $('state-sub').textContent=sub;
}

function setUsage(u){
  const box=$('usage');
  if(!u){box.hidden=true;box.innerHTML='';return}
  box.hidden=false;
  const pc=v=>v==null?'—':v+'%';
  const col=v=>v==null?'var(--mut)':(v>=80?'var(--red)':(v>=50?'var(--yel)':'var(--grn)'));
  let h=`<div class="ur"><div class="u"><b style="color:${col(u.session)}">${pc(u.session)}</b><span>session (5h)</span></div><div class="u"><b style="color:${col(u.weekly)}">${pc(u.weekly)}</b><span>weekly (7d)</span></div><div class="u"><b style="color:${u.allowed?'var(--grn)':'var(--red)'}">${u.allowed?'OPEN':'HOLD'}</b><span>guard</span></div></div>`;
  if(!u.allowed){
    h+=`<div class="note" style="color:var(--yel);margin-top:7px">@@dash.js.hold_release@@ ${u.blocked_in_s!=null&&u.blocked_in_s>0?dur(u.blocked_in_s)+'@@dash.js.later@@':(u.blocked_in_s!=null?'@@dash.js.hold_overdue@@':'@@dash.js.hold_unknown@@')}${u.blocked_until?` (${at(u.blocked_until)})`:''}</div>`;
    if(u.reason)h+=`<div class="note" style="color:var(--yel)">${esc(u.reason)}</div>`;
  }
  h+=`<div class="note" style="margin-top:7px">reset · session ${at(u.session_resets_at)||'—'} (${dur(u.session_resets_in_s)}@@dash.js.later@@) · weekly ${at(u.weekly_resets_at)||'—'} (${dur(u.weekly_resets_in_s)}@@dash.js.later@@)</div>`;
  if(u.age_s!=null&&u.age_s>3600)h+=`<div class="note">@@dash.js.usage_data@@ ${Math.round(u.age_s/60)}@@dash.js.min_ago_stale@@</div>`;
  box.innerHTML=h;
}

// Usage vs results (todo_system/usage_value.py): the server aggregates and words every cell; this only renders.
const uvRow=r=>`<div class="row"><div class="main"><div>${pchip(r.project)}<span class="ttl">${esc(r.kind_label)}</span></div><div class="note">${esc(r.text)}</div></div><div class="rmeta"><span class="age mono">${esc(r.out_tokens_text)}</span></div></div>`;
const uvPeriod=p=>{const t=p.total||{};return `<div class="kv"><div class="k">${esc(p.label)} ${esc(p.range)} · ${esc(t.out_tokens_text)}</div><div class="note">${esc(t.text)}</div></div><div class="list">${(p.rows||[]).map(uvRow).join('')||empty('@@dash.js.none@@')}</div>`};
function setUsageValue(u){
  const c=$('c-uv'),ps=(u&&u.periods)||[];
  if(!ps.some(p=>(p.rows||[]).length)){c.hidden=true;return}
  c.hidden=false;
  $('uv-title').textContent=u.title||'';
  $('cnt-uv').textContent=(ps[0].total&&ps[0].total.out_tokens_text)||'';
  $('uv').innerHTML=`<div class="note">${esc(u.basis)}</div>`+ps.map(uvPeriod).join('');
}

function update(d){
  setState(d);
  $('clock').textContent=(d.now||'').split(' ')[1]||d.now||'';
  $('upd').textContent='@@dash.js.last_update@@ '+(d.now||'');
  // Running = a worker is executing it (accepted/in_progress). `running` is the server's
  // list; an older server only sends `active` (which also holds assigned-but-unstarted rows).
  const run=d.running||d.active;
  $('mv-runs').textContent=d.runs_today;
  $('mv-active').textContent=run.length;
  $('mv-queue').textContent=(d.todo&&d.todo.dispatchable)||0;
  $('mv-attn').textContent=d.attention.length;
  const urgent=d.human.filter(r=>r.urgent),rest=d.human.filter(r=>!r.urgent),later=d.human_later||[];
  $('mv-human').textContent=urgent.length;
  $('mv-open').textContent=(d.todo&&d.todo.open)||0;
  setUsage(d.usage);

  // While a triage instruction is being typed, the lists that hold its input box keep
  // their rows (counts still update): a re-render every 3 s would drop the caret.
  const typing=!!(document.activeElement&&document.activeElement.classList.contains('tri-in'));
  const blocked=rest.filter(r=>r.why==='blocked'),open=rest.filter(r=>r.why!=='blocked');
  const life=open.filter(r=>r.category!=='dev'),dev=open.filter(r=>r.category==='dev');
  $('cnt-blocked').textContent=blocked.length;
  if(!typing)foldFill('human-blocked','human-blocked',blocked,humanRow,'@@dash.js.none@@');
  $('cnt-urgent').textContent=urgent.length;$('cnt-later').textContent=later.length;
  $('cnt-life').textContent=life.length;$('cnt-dev').textContent=dev.length;
  if(!typing){
    foldFill('human-urgent','human-urgent',urgent,humanRow,'@@dash.js.nothing_urgent@@');
    foldFill('human-life','human-life',life,humanRow,'@@dash.js.none@@');
    foldFill('human-dev','human-dev',dev,humanRow,'@@dash.js.none@@');
    foldFill('human-later','human-later',later,humanRow,'@@dash.js.none@@');
  }
  // empty sub-blocks fold away (human-urgent keeps its ✓ empty line; c-human stays).
  $('d-humanlife').hidden=!life.length;
  $('d-humandev').hidden=!dev.length;
  $('d-humanblocked').hidden=!blocked.length;
  $('d-humanlater').hidden=!later.length;

  // open projects, below the queue (top PROJLIM + @@dash.html.more@@); waiting/blocked fold
  // under a collapsed @@dash.html.on_hold@@. cnt-proj stays the full open count.
  const projs=d.projects||[],openP=projs.filter(p=>!p.on_hold),holdP=projs.filter(p=>p.on_hold);
  $('cnt-proj').textContent=openP.length;
  const shownP=showAll.projects?openP:openP.slice(0,PROJLIM);
  fill('projects',shownP,projRow,'@@dash.js.no_projects@@');
  const pbtn=document.querySelector('.more[data-sec="projects"]');
  if(pbtn){if(openP.length>PROJLIM){pbtn.hidden=false;pbtn.textContent=showAll.projects?'@@dash.js.less@@':`@@dash.html.more@@ (+${openP.length-PROJLIM})`}else pbtn.hidden=true}
  $('cnt-projhold').textContent=holdP.length;
  $('d-projhold').hidden=!holdP.length;
  fill('projects-hold',holdP,projRow,'@@dash.js.none@@');

  $('cnt-attn').textContent=d.attention.length;
  $('c-attention').hidden=!d.attention.length;   // @@dash.cmt.hide_broken@@
  if(!typing)foldFill('attention','attention',d.attention,attnRow,'@@dash.js.nothing_attention@@');

  // @@dash.html.in_progress@@: top ACTLIM on the first screen (folded by project), rest behind @@dash.html.more@@.
  // cnt-active stays the full count; foldFill keeps its grouping on the shown slice.
  $('cnt-active').textContent=run.length;
  const shownA=showAll.active?run:run.slice(0,ACTLIM);
  foldFill('active','active',shownA,activeRow,'@@dash.js.no_active@@');
  const abtn=document.querySelector('.more[data-sec="active"]');
  if(abtn){if(run.length>ACTLIM){abtn.hidden=false;abtn.textContent=showAll.active?'@@dash.js.less@@':`@@dash.html.more@@ (+${run.length-ACTLIM})`}else abtn.hidden=true}

  // @@dash.html.queue@@: assigned-but-not-started rows first, then the queue — server order as-is,
  // no group folding (the order is the information). `waiting` falls back to an older server's `queue`.
  const q=d.waiting||d.queue||[],qu=d.queue_upcoming||[],qb=d.queue_blocked||[];
  $('cnt-queue').textContent=q.length;
  fill('queue',q,queueRow,'@@dash.js.queue_empty@@');
  $('cnt-queue-upcoming').textContent=qu.length;
  $('cnt-queue-blocked').textContent=qb.length;
  fill('queue-upcoming',qu,upcomingRow,'@@dash.js.none@@');
  fill('queue-blocked',qb,blockedRow,'@@dash.js.none@@');
  $('d-queue-upcoming').hidden=!qu.length;
  $('d-queue-blocked').hidden=!qb.length;

  renderHistory(d);
  $('cnt-runs').textContent=d.runs.length;

  $('cnt-agents').textContent=d.agents.length;
  fill('agents',d.agents,agentRow,'@@dash.js.none@@');

  const modes=Object.entries((d.todo&&d.todo.by_mode)||{});
  $('cnt-mode').textContent=modes.length;
  $('mode').innerHTML=modes.length?modes.map(([k,v])=>`<span>${esc(k)}: ${v}</span>`).join(''):empty('@@dash.js.none@@');

  $('cnt-deps').textContent=d.deps.length;
  fill('deps',d.deps,depRow,'@@dash.js.no_deps@@');

  // Last on purpose: the card is optional, so nothing above waits on it.
  setUsageValue(d.usage_value);
  dvCards();
}

// ---- tap-through detail (run / task) ----
// A stack of 'run:<id>' / 'task:<slug>' refs mirrored into history, so the
// browser/phone back gesture steps back through details and finally closes.
const dstack=[];
const kv=(k,v)=>v?`<div class="kv"><div class="k">${esc(k)}</div><div class="v">${esc(String(v))}</div></div>`:'';
const pre=(t,mono)=>`<div class="pre${mono?' mono':''}">${esc(t)||'—'}</div>`;
const hm=w=>(w||'').length>=4?`${w.slice(0,2)}:${w.slice(2,4)}`:'';
const card=(inner)=>`<section class="card">${inner}</section>`;
// ---- the server's `view` (todo_system/detail_view.py): spans and blocks, drawn as they come ----
const sp=x=>(x||[]).map(s=>{
  let h=s.c?`<code>${esc(s.s)}</code>`:esc(s.s);if(s.b)h=`<b>${h}</b>`;
  if(s.open)return `<span class="ilink" role="link" tabindex="0" data-open="${esca(s.open)}">${h}</span>`;
  return s.url?`<a class="ilink" href="${esca(s.url)}" target="_blank" rel="noopener noreferrer">${h}</a>`:h}).join('');
const block=b=>{switch(b.t){
  case 'h':return `<div class="mh">${sp(b.x)}</div>`;
  case 'li':return `<div class="li" style="--d:${Number(b.depth)||0}"><i>${b.check===true?'☑':b.check===false?'☐':esc(b.n||'•')}</i><div>${sp(b.x)}</div></div>`;
  case 'quote':return `<div class="q">${sp(b.x)}</div>`;
  case 'code':return pre(b.text,1);
  case 'hr':return '<hr>';
  case 'table':return `<div class="tw"><table><tr>${(b.head||[]).map(c=>`<th>${sp(c)}</th>`).join('')}</tr>${(b.rows||[]).map(r=>`<tr>${r.map(c=>`<td>${sp(c)}</td>`).join('')}</tr>`).join('')}</table></div>`;
  default:return `<p>${sp(b.x)}</p>`}};
const blocks=l=>`<div class="md">${(l||[]).map(block).join('')}</div>`;
const fold=(title,inner,open)=>card(`<details${open?' open':''}><summary>${title}</summary>${inner}</details>`);
const sect=x=>fold(esc(x.title),blocks(x.blocks),x.open);
const cut=t=>t?'<div class="note">— @@dash.js.truncated@@ —</div>':'';
const TONE={wait:'b-wait',run:'b-run',done:'b-done',fail:'b-fail',gray:'b-gray'};
const idLine=slug=>`<div class="note mono">${esc(slug)} ${copyBtn(slug)}</div>`;
// What a person does on this screen: the sentence, the same cards the list row has, and
// "done" when the server offers it. Redrawn on every poll (dvCards), so a card's state shows.
function todoCard(d){
  const v=d.view,st=ts(d.slug);
  const closeB=v.close?`<div class="tacts"><button class="tbtn" data-act="done" data-slug="${esca(d.slug)}"${st.busy?' disabled':''}>${esc(v.close.label)}</button></div><div class="note thint">${esc(v.close.hint)}</div>${!v.triage&&st.msg?`<div class="tmsg ${st.ok?'ok':'err'}">${esc(st.msg)}</div>`:''}`:'';
  if(!(v.todo||[]).length&&!v.decision&&!v.triage&&!closeB)return '';
  return card(`<h2>@@dash.js.my_todo@@</h2>${(v.todo||[]).length?`<div class="md"><p>${sp(v.todo)}</p></div>`:''}${decBlock(d.slug,v.decision)}${triBlock(d.slug,v.triage)}${closeB}`);
}
let dcur=null;
function dvCards(){const el=$('dv-cards');if(!el||!dcur||!dcur.view)return;
  if(el.contains(document.activeElement)&&document.activeElement.classList.contains('tri-in'))return;
  el.innerHTML=todoCard(dcur)}
function repCard(d){
  const v=d.view,mine=v.state.who==='you',reps=v.reports||[];if(!reps.length)return '';
  const one=r=>`<div class="rep"><div class="rt">${esc(r.title)}</div>${mine&&(r.blocks||[]).length?`${r.plain?'':'<div class="note">@@dash.js.rep_not_plain@@</div>'}${blocks(r.blocks)}`:''}<button class="lnk" data-open="${esca(r.open)}">@@dash.js.rep_open@@</button></div>`;
  return mine?card(`<h2>@@dash.js.rep_mine@@ <span class="cnt">${reps.length}</span></h2>${reps.map(one).join('')}`)
    :fold(`@@dash.js.rep_other@@ <span class="cnt">${reps.length}</span>`,reps.map(one).join(''),false);
}
function logCard(v){
  const rows=l=>l.map(e=>`${e.date?`<div class="logd">${esc(e.date)}</div>`:''}<div class="md">${sp(e.x)}</div>`).join('');
  const all=v.log||[],own=all.filter(e=>!e.auto),auto=all.filter(e=>e.auto);if(!all.length)return '';
  return fold(`@@dash.js.record@@ <span class="cnt">${own.length}</span>`,`${rows(own)}${auto.length?`<details><summary>@@dash.js.record_auto@@ <span class="cnt">${auto.length}</span></summary>${rows(auto)}</details>`:''}`,false);
}
function resCard(r){return r?card(`<h2>@@dash.js.result@@</h2>${blocks(r.blocks)}${r.open?`<div style="margin-top:8px"><button class="lnk" data-open="${esca(r.open)}">@@dash.js.result_open@@</button></div>`:''}`):''}
const taskRunRow=r=>{const n=r.run||'';return `<div class="row clk" data-open="run:${esca(n)}"><div class="main"><div class="mono">${esc(n.slice(0,4))}-${esc(n.slice(4,6))}-${esc(n.slice(6,8))} ${hm(r.when)}</div><div class="note">${stages(r.stages)||'—'}</div></div><span class="age">›</span></div>`};
// Everything a person rarely needs, in one fold: ids, routing, the runs and their stages.
function techCard(d){
  const t=d.task||{},l=d.ledger||{},runs=d.runs||[],said=d.view&&/^(you|waiting)$/.test(d.view.state.who);
  return fold('@@dash.js.tech@@',`${idLine(d.slug)}${said?'':kv('@@dash.js.next_action@@',t.next_action)}${kv('If-Then',t.if_then)}${kv('worker_mode',t.worker_mode)}${kv('@@dash.js.worker_note@@',l.note)}${kv('agent',l.agent)}${l.state?`<div class="kv">${badge(l.state)}${l.refail?` <span class="age">↻${l.refail}</span>`:''} <span class="age mono">${esc(l.age||'')}</span></div>`:''}${runs.length?`<div class="kv"><div class="k">@@dash.js.runs@@ ${runs.length}</div></div><div class="list">${runs.map(taskRunRow).join('')}</div>`:''}`,false);
}
function taskDetail(d){
  const v=d.view;
  if(!v)return card(`<div class="dtitle">${esc(d.title||d.slug)}</div>`)+(d.body?card(pre(d.body)+cut(d.body_truncated)):'')+techCard(d);
  const facts=(v.facts||[]).map(f=>`<span class="age">${esc(f.k)} ${esc(f.v)}</span>`).join(' ');
  const deps=v.deps||[],glance=(v.summary||[]).length>0,held=v.state.who==='waiting';
  const depCard=deps.length?card(`<h2>@@dash.js.waits_for@@</h2><div class="md">${deps.map(x=>`<div class="li"><i>${x.done?'☑':'☐'}</i><div><span class="ilink" role="link" tabindex="0" data-open="task:${esca(x.slug)}">${esc(x.title)}</span></div></div>`).join('')}</div>`):'';
  return card(`${pchip(d.project)}<div class="dtitle">${esc(d.title||d.slug)}</div><div class="rmeta" style="justify-content:flex-start"><span class="badge ${TONE[v.state.tone]||'b-gray'}">${esc(v.state.label)}</span> ${facts}</div>`)
    +(glance?card(`<h2>@@dash.js.glance@@</h2>${blocks(v.summary)}`):'')
    +(held?depCard:'')+`<div id="dv-cards" style="display:contents">${todoCard(d)}</div>`
    +resCard(v.result)+repCard(d)+(held?'':depCard)
    +((v.goal||[]).length?fold('@@dash.js.outcome@@',`<div class="md"><p>${sp(v.goal)}</p></div>`,!glance&&!v.result):'')
    +(v.sections||[]).map(sect).join('')+cut(d.body_truncated)+logCard(v)+techCard(d);
}
function runDetail(d){
  const v=d.view||{},arts=v.artifacts||(d.artifacts||[]).map(a=>({name:a.name,label:a.name,raw:a.content,truncated:a.truncated}));
  const st=(v.stages||[]).map(s=>`<span class="badge ${s.ok?'b-done':'b-fail'}">${s.ok?'✓':'✗'} ${esc(s.label)}</span>`).join(' ');
  return card(`${pchip(d.project)}<div class="dtitle">${esc(d.title||d.slug)}</div><div class="note">${esc(d.date)} ${hm(d.when)}</div>${st?`<div class="rmeta" style="justify-content:flex-start;margin-top:8px">${st}</div>`:''}<div style="margin-top:10px"><button class="lnk" data-open="task:${esca(d.slug)}">@@dash.js.task_detail_link@@</button></div>`)
    +resCard(v.result)
    +(arts.length?arts.slice().reverse().map(a=>fold(esc(a.label),(a.raw!=null?pre(a.raw):blocks(a.blocks))+cut(a.truncated),false)).join(''):card(empty('@@dash.js.no_artifacts@@')))
    +fold('@@dash.js.tech@@',`${idLine(d.run)}${d.log_tail?`<div class="kv"><div class="k">run.log ${d.log_truncated?'(@@dash.js.tail_only@@)':''}</div></div>${pre(d.log_tail,1)}`:empty('@@dash.js.no_runlog@@')}`,false);
}
function docDetail(d){
  return card(`<div class="dtitle">${esc(d.title)}</div><div class="note">@@dash.js.updated@@ ${esc(d.updated)}</div>`)
    +((d.summary||[]).length?card(`<h2>@@dash.js.glance@@</h2>${blocks(d.summary)}`):'')
    +(d.sections||[]).map(sect).join('')+cut(d.truncated);
}
const DV={run:['@@dash.js.run_detail@@','@@dash.js.run_not_found@@',id=>`/api/run?id=${encodeURIComponent(id)}`,runDetail],
  task:['@@dash.js.task_detail@@','@@dash.js.task_not_found@@',id=>`/api/task?slug=${encodeURIComponent(id)}`,taskDetail],
  // id = "<task slug>|<note path>": the server opens only what that task links to
  doc:['@@dash.js.doc_detail@@','@@dash.js.doc_not_found@@',id=>`/api/doc?slug=${encodeURIComponent(id.split('|')[0])}&path=${encodeURIComponent(id.slice(id.indexOf('|')+1))}`,docDetail]};
// `quiet` redraws in place after an action: no loading text, the scroll position stays.
async function showDetail(ref,quiet){
  const i=ref.indexOf(':'),kind=ref.slice(0,i),id=ref.slice(i+1),body=$('dv-body'),k=DV[kind];
  if(!k)return;
  $('dv').hidden=false;document.body.style.overflow='hidden';
  $('dv-title').textContent=k[0];
  if(!quiet){dcur=null;body.innerHTML=card(empty('@@dash.js.loading@@'));$('dv').scrollTop=0}
  try{
    const r=await fetch(k[2](id));
    if(dstack[dstack.length-1]!==ref)return;          // user already moved on
    if(r.status===404){body.innerHTML=card(empty(k[1]));return}
    if(!r.ok)throw new Error(r.status);
    const d=await r.json();
    if(dstack[dstack.length-1]!==ref)return;
    dcur=kind==='task'?d:null;
    body.innerHTML=k[3](d);
  }catch(e){if(!quiet&&dstack[dstack.length-1]===ref)body.innerHTML=card(empty('@@dash.js.load_failed@@'))}
}
function openDetail(ref){dstack.push(ref);history.pushState({dv:dstack.length},'');showDetail(ref)}
function closeDetail(){dcur=null;$('dv').hidden=true;$('dv-body').innerHTML='';document.body.style.overflow=''}
window.addEventListener('popstate',()=>{dstack.pop();if(dstack.length)showDetail(dstack[dstack.length-1]);else closeDetail()});

async function cp(el){try{await navigator.clipboard.writeText(el.dataset.cp);const o=el.innerHTML;el.innerHTML='✓ @@dash.js.copied@@';el.classList.add('ok');setTimeout(()=>{el.innerHTML=o;el.classList.remove('ok')},1000)}catch(_){el.innerHTML='✗'}}

function mount(){
  // delegated on document so it survives every leaf innerHTML swap
  themeApply(themeGet());                    // sync button label (pre-paint set data-theme)
  secMount();                                // restore the queue sections' open state
  document.addEventListener('click',e=>{
    const tb=e.target.closest('#theme');if(tb){const i=THEMES.indexOf(themeGet());themeSet(THEMES[(i+1)%3]);return}
    const c=e.target.closest('.cp');if(c){e.stopPropagation();cp(c);return}
    const am=e.target.closest('[data-amode]');if(am){e.stopPropagation();setAgentMode(am);return}
    // decision and triage buttons first: they sit inside a row whose data-open would open the detail
    const da=e.target.closest('[data-dec]');if(da){e.stopPropagation();decClick(da);return}
    const ta=e.target.closest('[data-act]');if(ta){e.stopPropagation();triClick(ta);return}
    if(e.target.closest('.tri')&&!e.target.closest('.ilink'))return;
    if(e.target.closest('a.ilink'))return;
    if(e.target.closest('#dv-back')){history.back();return}
    if(e.target.closest('#dv-reload')){if(dstack.length)showDetail(dstack[dstack.length-1]);return}
    const gh=e.target.closest('[data-grp]');   // group header (no data-open) → toggle fold
    if(gh){const gs=gh.dataset.gsec,g=gh.dataset.grp,now=!grpOpen(gs,g);grpSet(gs,g,now);
      const kids=gh.parentElement.querySelector('.grpkids');if(kids)kids.hidden=!now;
      const ar=gh.querySelector('.gar');if(ar)ar.textContent=now?'▾':'▸';return}
    const o=e.target.closest('[data-open]');if(o){openDetail(o.dataset.open);return}
    const m=e.target.closest('.more');if(m){const sec=m.dataset.sec;showAll[sec]=!showAll[sec];
      if(last){if(sec==='recent')renderHistory(last);else update(last)}}
  });
  document.addEventListener('keydown',e=>{
    const ti=e.target.closest&&e.target.closest('.tri-in');
    if(ti&&e.key==='Enter'&&!e.isComposing){e.preventDefault();const s=ti.dataset.slug||'';
      if(ti.dataset.kind==='answer'){ts(s).adraft=ti.value;ti.blur();decSend(s)}else{ts(s).draft=ti.value;ti.blur();triSend(s)}
      return}
    const il=e.target.closest&&e.target.closest('.ilink[data-open]');if(il&&e.key==='Enter'){openDetail(il.dataset.open);return}
    if(e.key==='Escape'&&dstack.length)history.back()});
  document.addEventListener('input',e=>{const ti=e.target.closest&&e.target.closest('.tri-in');if(ti)ts(ti.dataset.slug||'')[ti.dataset.kind==='answer'?'adraft':'draft']=ti.value});
  mounted=true;
}

// One failed poll is not "disconnected": show it only 45 s after the last success,
// at once if nothing ever succeeded or on 401 (same rule as the app; parity doc).
const DISCONNECT_AFTER_MS=45000;let lastOk=0;
function showDisconnected(){const hs=$('hstate');hs.textContent='@@dash.js.disconnected@@';hs.style.color='var(--red)'}
async function tick(){
  try{const r=await fetch('/api/status');
    if(r.status===401){showDisconnected();return}
    if(!r.ok)throw new Error('http '+r.status);
    last=await r.json();lastOk=Date.now();if(!mounted)mount();update(last)}
  catch(e){if(!lastOk||Date.now()-lastOk>DISCONNECT_AFTER_MS)showDisconnected()}
}
tick();setInterval(tick,3000);
</script></body></html>"""
# The template above is language-neutral: each of its words is an @@key@@ marker
# whose ko/en text lives in i18n.DASHBOARD (e.g. the account line's "슬롯" label
# is dash.js.slots), so `language = "ko"` serves the page byte for byte as before.
_MARKER_RE = re.compile(r"@@([a-z0-9_.]+)@@")


@functools.lru_cache(maxsize=4)
def render_html(lang: str) -> str:
    """The page in ``lang``: every ``@@key@@`` marker filled from
    ``i18n.DASHBOARD`` (a key missing from that language renders as itself)."""
    ph = i18n.dashboard_phrases(lang)
    page = _MARKER_RE.sub(lambda m: ph.get(m.group(1), m.group(1)), _HTML_TEMPLATE)
    return page.replace("__FAVICON__", FAVICON_HREF)


HTML = render_html("ko")   # the ko page, byte-identical to the pre-i18n constant


# The /graph page: graph_memory's edges as an interactive node graph. Same rules as
# the main page — stdlib server, no external URL / font / script, the same theme
# tokens and `mdash.theme` choice, every string an i18n marker. The force layout is
# a small hand-rolled simulation (O(n²) repulsion, capped by GRAPH_MAX_NODES).
_GRAPH_TEMPLATE = """<!doctype html><html lang="@@dash.html.lang@@"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MaestroACP · @@dash.graph.title@@</title>
<meta name="color-scheme" content="dark light">
<link rel="icon" type="image/svg+xml" href="__FAVICON__">
<script>try{var _t=localStorage.getItem('mdash.theme');if(_t==='light'||_t==='dark')document.documentElement.dataset.theme=_t}catch(_e){}</script>
<style>
:root{--bg:#0d1117;--card:#161b22;--bd:#30363d;--bd2:#242b34;--fg:#e6edf3;--mut:#9ba5b0;
--grn:#3fb950;--red:#f85149;--yel:#d29922;--blu:#58a6ff;--pur:#bc8cff}
@media (prefers-color-scheme:light){:root:not([data-theme="dark"]){
--bg:#f6f8fa;--card:#ffffff;--bd:#d0d7de;--bd2:#eaeef2;--fg:#1f2328;--mut:#59636e;
--grn:#1a7f37;--red:#cf222e;--yel:#9a6700;--blu:#0969da;--pur:#8250df}}
:root[data-theme="light"]{--bg:#f6f8fa;--card:#ffffff;--bd:#d0d7de;--bd2:#eaeef2;--fg:#1f2328;
--mut:#59636e;--grn:#1a7f37;--red:#cf222e;--yel:#9a6700;--blu:#0969da;--pur:#8250df}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);display:flex;flex-direction:column;
font:14px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}
header{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:10px 16px;border-bottom:1px solid var(--bd)}
.htitle{font-size:15px;font-weight:600;margin-right:auto}
.mut{color:var(--mut)}
a{color:var(--blu);text-decoration:none}
input,button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--bd);
border-radius:6px;padding:4px 8px}
button{cursor:pointer}
#bar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:8px 16px;border-bottom:1px solid var(--bd2)}
.chip{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border:1px solid var(--bd);
border-radius:20px;font-size:12px;cursor:pointer;user-select:none}
.chip.off{opacity:.4}
.sw{width:9px;height:9px;border-radius:50%;display:inline-block}
#stage{position:relative;flex:1;min-height:320px;overflow:hidden}
svg{width:100%;height:100%;display:block;cursor:grab;touch-action:none}
svg.drag{cursor:grabbing}
.e{stroke:var(--bd);stroke-width:1}
.e.hl{stroke:var(--blu);stroke-width:1.8}
.n{stroke:var(--bg);stroke-width:1.5;cursor:pointer}
.n.sel{stroke:var(--fg);stroke-width:2.5}
.lbl{fill:var(--fg);font-size:11px;pointer-events:none;paint-order:stroke;stroke:var(--bg);stroke-width:3px}
.dim{opacity:.15}
#side{position:absolute;top:10px;right:10px;width:min(320px,calc(100% - 20px));max-height:calc(100% - 20px);
overflow:auto;background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px}
#side h3{margin:0 0 4px;font-size:15px;overflow-wrap:anywhere}
#side .row{display:flex;gap:6px;padding:4px 0;border-top:1px solid var(--bd2);font-size:13px}
#side .row a{flex:1;overflow-wrap:anywhere;cursor:pointer}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
#msg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
padding:24px;text-align:center;color:var(--mut)}
</style></head><body>
<header>
  <div class="htitle">MaestroACP<span class="mut"> · @@dash.graph.title@@</span></div>
  <a href="./">@@dash.graph.back@@</a>
</header>
<div id="bar">
  <input id="q" type="search" placeholder="@@dash.graph.search_ph@@" aria-label="@@dash.graph.search_ph@@">
  <label class="mut">@@dash.graph.as_of@@ <input id="asof" type="date"></label>
  <button id="now" type="button">@@dash.graph.now@@</button>
  <span id="types"></span>
  <span id="stats" class="mut"></span>
</div>
<div id="stage">
  <svg id="svg" aria-label="@@dash.graph.title@@"><g id="vp"><g id="eg"></g><g id="ng"></g><g id="lg"></g></g></svg>
  <div id="side" hidden></div>
  <div id="msg">@@dash.js.loading@@</div>
</div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const NS=$('svg').namespaceURI;
const KIND={task:'--blu',decision:'--pur',entity:'--grn',episode:'--yel',note:'--yel',ref:'--mut'};
const KNAME={task:'@@dash.graph.kind_task@@',decision:'@@dash.graph.kind_decision@@',entity:'@@dash.graph.kind_entity@@',
  episode:'@@dash.graph.kind_episode@@',note:'@@dash.graph.kind_note@@',ref:'@@dash.graph.kind_ref@@'};
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
let G={nodes:[],edges:[]},idx={},off=new Set(),sel=null,view={x:0,y:0,k:1},alpha=0,raf=0;

function mk(tag,attrs,parent){const e=document.createElementNS(NS,tag);for(const k in attrs)e.setAttribute(k,attrs[k]);parent.appendChild(e);return e}

async function load(){
  const a=$('asof').value;
  $('msg').hidden=false;$('msg').textContent='@@dash.js.loading@@';
  try{
    const r=await fetch('api/graph'+(a?'?as_of='+encodeURIComponent(a):''),{credentials:'same-origin'});
    build(await r.json());
  }catch(e){$('msg').textContent='@@dash.graph.load_failed@@'}
}

function build(d){
  const keep={};for(const n of G.nodes)keep[n.id]=n;   /* keep positions across time-travel reloads */
  G=d;idx={};
  const W=$('stage').clientWidth,H=$('stage').clientHeight;
  d.nodes.forEach((n,i)=>{const o=keep[n.id];const t=i*2.399963;const r=30*Math.sqrt(i+1);
    Object.assign(n,o?{x:o.x,y:o.y,fx:o.fx,fy:o.fy}:{x:W/2+r*Math.cos(t),y:H/2+r*Math.sin(t)},{vx:0,vy:0,nb:[]});idx[n.id]=n});
  for(const e of d.edges){const a=idx[e.from],b=idx[e.to];if(a&&b){a.nb.push([b,e.type,'out']);b.nb.push([a,e.type,'in'])}}
  if(!d.available){$('msg').textContent='@@dash.graph.unavailable@@';draw();return}
  if(!d.nodes.length){$('msg').textContent='@@dash.graph.empty@@';draw();return}
  $('msg').hidden=true;
  const types=[...new Set(d.edges.map(e=>e.type))].sort();
  $('types').innerHTML=types.map(t=>`<span class="chip${off.has(t)?' off':''}" data-t="${esc(t)}">${esc(t)}</span>`).join(' ');
  $('types').querySelectorAll('.chip').forEach(c=>c.onclick=()=>{off.has(c.dataset.t)?off.delete(c.dataset.t):off.add(c.dataset.t);c.classList.toggle('off');alpha=Math.max(alpha,.3);tick()});
  $('stats').textContent=`${d.nodes.length} @@dash.graph.nodes@@ · ${d.edges.length} @@dash.graph.edges@@`+(d.truncated?` (+${d.truncated} @@dash.graph.truncated@@)`:'');
  const warmStart=!Object.keys(keep).length;
  draw();alpha=warmStart?1:.5;if(warmStart){warm();fit()}else render();tick();
  select(sel&&idx[sel.id]);
}

function draw(){
  const eg=$('eg'),ng=$('ng'),lg=$('lg');eg.innerHTML=ng.innerHTML=lg.innerHTML='';
  for(const e of G.edges){e.el=mk('line',{class:'e'},eg)}
  for(const n of G.nodes){
    n.r=4+Math.min(10,Math.sqrt(n.degree)*2);
    n.el=mk('circle',{class:'n',r:n.r,fill:n.status==='done'||n.status==='canceled'||n.status==='cancelled'?css('--mut'):css(KIND[n.kind]||'--mut')},ng);
    const t=document.createElementNS(NS,'title');t.textContent=n.label;n.el.appendChild(t);
    n.lb=mk('text',{class:'lbl',dx:n.r+3,dy:4},lg);n.lb.textContent=n.label.length>28?n.label.slice(0,27)+'…':n.label;
    n.el.addEventListener('pointerdown',ev=>nodeDrag(ev,n));
  }
  filter();
}

function visible(e){return !off.has(e.type)}
function step(){   /* one simulation step: capped repulsion, springs, weak gravity */
  const N=G.nodes,W=$('stage').clientWidth,H=$('stage').clientHeight;
  for(let i=0;i<N.length;i++){const a=N[i];for(let j=i+1;j<N.length;j++){const b=N[j];
    let dx=a.x-b.x,dy=a.y-b.y,d2=dx*dx+dy*dy;if(d2>62500)continue;if(d2<100)d2=100;
    const f=400*alpha/d2;dx*=f;dy*=f;a.vx+=dx;a.vy+=dy;b.vx-=dx;b.vy-=dy}}
  for(const e of G.edges){if(!visible(e))continue;const a=idx[e.from],b=idx[e.to];if(!a||!b)continue;
    const dx=b.x-a.x,dy=b.y-a.y,d=Math.sqrt(dx*dx+dy*dy)||1,f=(d-50)*.06*alpha/d;
    a.vx+=dx*f;a.vy+=dy*f;b.vx-=dx*f;b.vy-=dy*f}
  for(const n of N){n.vx+=(W/2-n.x)*.02*alpha;n.vy+=(H/2-n.y)*.02*alpha;
    const v=Math.hypot(n.vx,n.vy);if(v>15){n.vx*=15/v;n.vy*=15/v}
    if(n.fx!=null){n.x=n.fx;n.y=n.fy;n.vx=n.vy=0}else{n.x+=n.vx*=.6;n.y+=n.vy*=.6}}
  alpha*=.97;
}
function warm(){   /* settle before first paint so the page opens on a laid-out graph */
  const n=G.nodes.length,iters=Math.min(200,Math.floor(2e7/Math.max(1,n*n)));
  for(let i=0;i<iters&&alpha>.02;i++)step();
}
function fit(){
  if(!G.nodes.length)return;const W=$('stage').clientWidth,H=$('stage').clientHeight;
  let x0=1e9,y0=1e9,x1=-1e9,y1=-1e9;
  for(const n of G.nodes){x0=Math.min(x0,n.x);y0=Math.min(y0,n.y);x1=Math.max(x1,n.x);y1=Math.max(y1,n.y)}
  const k=Math.min(2,Math.max(.2,Math.min((W-80)/Math.max(1,x1-x0),(H-80)/Math.max(1,y1-y0))));
  view.k=k;view.x=W/2-(x0+x1)/2*k;view.y=H/2-(y0+y1)/2*k;render();
}
function tick(){
  if(raf)return;
  const go=()=>{raf=0;step();render();if(alpha>.01)raf=requestAnimationFrame(go)};
  raf=requestAnimationFrame(go);
}

function render(){
  for(const e of G.edges){const a=idx[e.from],b=idx[e.to];if(!a||!b)continue;
    e.el.setAttribute('x1',a.x);e.el.setAttribute('y1',a.y);e.el.setAttribute('x2',b.x);e.el.setAttribute('y2',b.y)}
  for(const n of G.nodes){n.el.setAttribute('cx',n.x);n.el.setAttribute('cy',n.y);n.lb.setAttribute('x',n.x);n.lb.setAttribute('y',n.y)}
  $('vp').setAttribute('transform',`translate(${view.x},${view.y}) scale(${view.k})`);
}

function filter(){
  const q=$('q').value.trim().toLowerCase();
  const near=sel?new Set([sel.id,...sel.nb.filter(([,t])=>!off.has(t)).map(([m])=>m.id)]):null;
  for(const e of G.edges){const on=visible(e);e.el.style.display=on?'':'none';
    e.el.classList.toggle('hl',!!sel&&on&&(e.from===sel.id||e.to===sel.id));
    e.el.classList.toggle('dim',!!near&&!(e.from===sel.id||e.to===sel.id))}
  for(const n of G.nodes){
    const hit=q&&(n.label.toLowerCase().includes(q)||n.id.toLowerCase().includes(q));
    const dim=(near&&!near.has(n.id))||(q&&!hit);
    n.el.classList.toggle('dim',!!dim);n.el.classList.toggle('sel',sel===n);
    n.lb.style.display=(hit||sel===n||(near&&near.has(n.id))||(!q&&!near&&(n.degree>=3||G.nodes.length<=40)))?'':'none';
    n.lb.classList.toggle('dim',!!dim)}
}

function select(n){
  sel=n||null;filter();const s=$('side');s.hidden=!sel;if(!sel)return;
  const rows=n.nb.filter(([,t])=>!off.has(t)).map(([m,t,dir])=>`<div class="row"><span class="mut mono">${dir==='out'?'→':'←'} ${esc(t)}</span><a data-id="${esc(m.id)}">${esc(m.label)}</a></div>`).join('');
  s.innerHTML=`<h3>${esc(n.label)}</h3><div class="mut mono">${esc(n.id)}</div>
    <div class="mut">${esc(KNAME[n.kind]||n.kind)}${n.status?' · '+esc(n.status):''} · ${n.degree} @@dash.graph.links@@</div>
    <div style="margin-top:8px">${rows||'<span class="mut">@@dash.graph.none@@</span>'}</div>`;
  s.querySelectorAll('a[data-id]').forEach(a=>a.onclick=()=>{const m=idx[a.dataset.id];if(m){select(m);center(m)}});
}
function center(n){const W=$('stage').clientWidth,H=$('stage').clientHeight;view.x=W/2-n.x*view.k;view.y=H/2-n.y*view.k;render()}

function pt(ev){const r=$('svg').getBoundingClientRect();return{x:(ev.clientX-r.left-view.x)/view.k,y:(ev.clientY-r.top-view.y)/view.k}}
function nodeDrag(ev,n){
  ev.stopPropagation();const svg=$('svg');svg.setPointerCapture(ev.pointerId);let moved=false;
  const mv=e=>{const p=pt(e);n.fx=p.x;n.fy=p.y;moved=true;alpha=Math.max(alpha,.2);tick()};
  const up=()=>{svg.removeEventListener('pointermove',mv);svg.removeEventListener('pointerup',up);
    if(!moved){n.fx=n.fy=null;select(n===sel?null:n)}};
  svg.addEventListener('pointermove',mv);svg.addEventListener('pointerup',up);
}
(function panZoom(){
  const svg=$('svg');
  svg.addEventListener('pointerdown',ev=>{const sx=ev.clientX-view.x,sy=ev.clientY-view.y;svg.classList.add('drag');svg.setPointerCapture(ev.pointerId);
    let moved=false;
    const mv=e=>{view.x=e.clientX-sx;view.y=e.clientY-sy;moved=true;render()};
    const up=()=>{svg.classList.remove('drag');svg.removeEventListener('pointermove',mv);svg.removeEventListener('pointerup',up);
      if(!moved&&sel)select(null)};
    svg.addEventListener('pointermove',mv);svg.addEventListener('pointerup',up)});
  svg.addEventListener('wheel',ev=>{ev.preventDefault();const r=svg.getBoundingClientRect(),mx=ev.clientX-r.left,my=ev.clientY-r.top;
    const k=Math.min(4,Math.max(.2,view.k*Math.exp(-ev.deltaY*.0015)));
    view.x=mx-(mx-view.x)*k/view.k;view.y=my-(my-view.y)*k/view.k;view.k=k;render()},{passive:false});
})();
$('q').oninput=filter;
$('asof').onchange=load;
$('now').onclick=()=>{$('asof').value='';load()};
load();
</script></body></html>
"""


def render_graph_html(lang: str) -> str:
    """The /graph page in ``lang`` (same marker rules as :func:`render_html`)."""
    ph = i18n.dashboard_phrases(lang)
    page = _MARKER_RE.sub(lambda m: ph.get(m.group(1), m.group(1)), _GRAPH_TEMPLATE)
    return page.replace("__FAVICON__", FAVICON_HREF)


COOKIE = "macp_dash"
HEALTHZ_PATH = "/healthz"      # tokenless liveness; devtunnel_watchdog.py probes it
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS


# Auth-failure audit log. NullHandler keeps it silent on import (tests capture it
# with assertLogs); main() calls logging.basicConfig so a running service records
# failed attempts to its journal.
logger = logging.getLogger("macp.dashboard")
logger.addHandler(logging.NullHandler())


# -- ingest-failure alert (SMS and app logs) ---------------------------------
# A rejected phone POST (401/429/400/413) raises one notifier alert per kind per
# 6h per channel (`sms.should_alert` / `applog.should_alert`, file-backed so
# restarts can't flood). Fail-open: it runs on a daemon thread and swallows
# every error, so the HTTP reply and storage never change.
def _send_ingest_alert(message: str) -> None:
    # Imported here, not at module top: `worker` pulls in the orchestrator, which
    # the engine-isolation note near `_checkout_key` keeps out of this module.
    # Going through worker.notify_send also keeps the test conftest guard on it.
    from todo_system import worker
    worker.notify_send(message)


# seams: looked up at call time, tests patch them
SMS_ALERT_NOTIFY = _send_ingest_alert
APPLOG_ALERT_NOTIFY = _send_ingest_alert

_alert_threads: list[threading.Thread] = []
_alert_threads_lock = threading.Lock()


def _run_ingest_alert(kind: str, code: int, channel: str = "sms") -> None:
    try:
        if channel == "applog":
            if applog.should_alert(kind):
                APPLOG_ALERT_NOTIFY(applog.compose_ingest_alert(kind, code))
        elif sms.should_alert(kind):
            SMS_ALERT_NOTIFY(sms.compose_ingest_alert(kind, code))
    except Exception as e:
        # Type name only: an exception message could echo request data.
        logger.warning("%s ingest alert dropped kind=%s code=%d err=%s",
                       channel, kind, code, type(e).__name__)


def _dispatch_ingest_alert(kind: str, code: int, channel: str = "sms") -> None:
    try:
        t = threading.Thread(target=_run_ingest_alert, args=(kind, code, channel),
                             name=f"{channel}-alert-{kind}", daemon=True)
        with _alert_threads_lock:
            _alert_threads[:] = [x for x in _alert_threads if x.is_alive()]
            _alert_threads.append(t)
        t.start()
    except Exception as e:
        logger.warning("%s ingest alert not dispatched kind=%s err=%s",
                       channel, kind, type(e).__name__)


def wait_ingest_alerts(timeout: float = 5.0) -> bool:
    """Join pending alert threads (tests and ops). True if all finished in time."""
    deadline = time.monotonic() + timeout
    with _alert_threads_lock:
        pending = list(_alert_threads)
    for t in pending:
        t.join(max(0.0, deadline - time.monotonic()))
    return not any(t.is_alive() for t in pending)


STATUS_TTL_S = 2.0
# main() precomputes the /api/status body every N seconds in a background thread
# (see _StatusCache). <= 0 turns that off (plain TTL single-flight, as serve()).
STATUS_REFRESH_S = 5.0


def _compute_status_body() -> bytes:
    """The serialised /api/status body (collect_status looked up at call time)."""
    return json.dumps(collect_status()).encode("utf-8")


def _with_freshness(body: bytes, generated_at: str | None, at: float) -> bytes:
    """`body` with top-level `generated_at` (when the compute finished, local ISO)
    and `age_s` (seconds since then, at request time) spliced in. The body is
    cached pre-serialised, so this appends to the bytes instead of re-parsing
    them. Unchanged when there is no timestamp or the body is not a JSON object."""
    if generated_at is None:
        return body
    head = body.rstrip()
    if not head.endswith(b"}"):
        return body
    extra = json.dumps({"generated_at": generated_at,
                        "age_s": max(0.0, round(time.monotonic() - at, 1))}).encode("utf-8")
    inner = head[:-1]
    sep = b"" if inner.rstrip().endswith(b"{") else b", "
    return inner + sep + extra[1:]


def _registry_mode_agents() -> list:
    """The registry's non-human agents (the ones with a work|game mode); [] when
    the registry cannot be read."""
    try:
        from todo_system.orchestrator.registry import load_registry
        return [a for a in load_registry(str(REGISTRY)).agents if not a.is_human]
    except Exception:
        return []


def _registry_agent(agent_id: str):
    """The non-human registry agent `agent_id`, or None (unknown / human /
    unreadable registry)."""
    return next((a for a in _registry_mode_agents() if a.id == agent_id), None)


# POST /api/action runs gh/git through this callable (None = subprocess.run).
# Seam for the route tests, looked up at call time.
_ACTION_RUN = None
# An instruction or a text answer is one line: no control characters (newlines included).
_ACTION_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class _StatusCache:
    """Single-flight, short-TTL cache for the /api/status body.

    collect_status() walks the whole vault (every ledger json, the todo DB, run
    dirs) — 5-13 s on a loaded host. Each client polls every 3 s, and before this
    cache every request computed its own copy concurrently. Once a compute took
    longer than the poll interval, requests piled up faster than they finished:
    on 2026-10-22 (after the queue view added a second full ledger read) the
    server sat at 110 threads in futex waits, loopback requests timed out and the
    app could not reach HQ.

    Now at most ONE compute runs at a time per server. A request that finds a body
    younger than `ttl` gets it immediately; one that arrives while a compute is in
    flight waits for that compute instead of starting another. If the compute
    raises, waiters are released and the next request retries.

    Background mode (start_background; main() only): even single-flight, a
    request that lands after the TTL still waits for a whole compute, and on
    2026-11-17 that was 3-21 s per compute under load — long enough for the app's
    8 s timeout to show "disconnected". So a daemon thread recomputes every
    `interval` seconds and a request returns whatever body is there, whatever its
    age, without waiting. Only before the first body exists does a request wait
    (on the thread's compute — never a second one). A failed refresh logs one
    line, keeps the last good body and retries next cycle; invalidate() wakes the
    thread so a write shows up at once instead of after up to one interval."""

    def __init__(self, ttl: float = STATUS_TTL_S, wait_s: float = 60.0):
        self.ttl = ttl
        self.wait_s = wait_s
        self._cv = threading.Condition(threading.Lock())
        self._body: bytes | None = None
        self._at = 0.0
        self._gen_at: str | None = None
        self._busy = False
        self.interval = 0.0
        self._bg: threading.Thread | None = None
        self._stop = threading.Event()
        self._kick = threading.Event()

    @property
    def background(self) -> bool:
        return self._bg is not None

    def get(self, compute) -> bytes:
        return self.get_entry(compute)[0]

    def get_entry(self, compute) -> tuple[bytes, float, str | None]:
        """(body, monotonic time it was computed, generated_at ISO or None)."""
        with self._cv:
            while True:
                if self._body is not None and (
                        self._bg is not None or time.monotonic() - self._at < self.ttl):
                    return self._body, self._at, self._gen_at
                if not self._busy:
                    self._busy = True
                    break
                woke = self._cv.wait(timeout=self.wait_s)
                if not woke and self._body is not None:
                    # compute is stuck: serve the last good body
                    return self._body, self._at, self._gen_at
        try:
            body = compute()
        except BaseException:
            with self._cv:
                self._busy = False
                self._cv.notify_all()
            raise
        with self._cv:
            self._body, self._at, self._busy = body, time.monotonic(), False
            self._gen_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            at, gen = self._at, self._gen_at
            self._cv.notify_all()
        return body, at, gen

    def invalidate(self) -> None:
        """Make the next get() recompute (a write just changed what it shows);
        in background mode, wake the refresh thread to recompute now."""
        with self._cv:
            self._at = 0.0
        self._kick.set()

    def _refresh_once(self, compute, owned: bool) -> None:
        with self._cv:
            if not owned:
                if self._busy:
                    return                     # a request-path compute is in flight
                self._busy = True
        try:
            body = compute()
        except Exception as e:
            logger.warning("status refresh failed err=%s", type(e).__name__)
            with self._cv:
                self._busy = False
                self._cv.notify_all()
            return
        except BaseException:
            with self._cv:
                self._busy = False
                self._cv.notify_all()
            raise
        with self._cv:
            self._body, self._at, self._busy = body, time.monotonic(), False
            self._gen_at = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            self._cv.notify_all()

    def _loop(self, compute, owned: bool) -> None:
        while not self._stop.is_set():
            try:
                self._refresh_once(compute, owned)
            except Exception as e:             # never let the thread die
                logger.warning("status refresh loop error err=%s", type(e).__name__)
            owned = False
            self._kick.wait(self.interval)
            self._kick.clear()

    def start_background(self, compute, interval: float) -> threading.Thread:
        """Recompute the body every `interval` s in a daemon thread. The first
        compute is claimed synchronously (busy flag) so a request that arrives
        before the thread runs waits for it instead of starting its own."""
        if self._bg is not None:
            raise RuntimeError("status background refresh already started")
        self.interval = float(interval)
        self._stop.clear()
        self._kick.clear()
        with self._cv:
            owned = self._body is None and not self._busy
            if owned:
                self._busy = True
        t = threading.Thread(target=self._loop, args=(compute, owned),
                             name="macp-status-refresh", daemon=True)
        self._bg = t
        t.start()
        return t

    def stop_background(self, timeout: float = 5.0) -> None:
        t = self._bg
        if t is None:
            return
        self._stop.set()
        self._kick.set()
        t.join(timeout)


class Handler(BaseHTTPRequestHandler):
    # Shared secret; None = open (only allowed on loopback, see `serve`).
    token: str | None = None

    # Auth-failure rate limit. serve() injects a FRESH per-server _auth_failures /
    # _auth_lock into every BoundHandler so servers (and tests) never share state;
    # the class-level values here are only a fallback for direct instantiation.
    RL_WINDOW_S = 60
    RL_MAX_FAILS = 5
    _auth_failures: dict[str, list[float]] = {}
    _auth_lock = threading.Lock()
    _status_cache = _StatusCache()     # fallback; serve() gives each server its own

    def log_message(self, *a):  # quiet
        pass

    # -- auth ---------------------------------------------------------------
    def _presented(self) -> tuple[str | None, bool]:
        """(secret the client presented, came_from_query). Query wins so a fresh
        `/?token=` link can replace a stale cookie."""
        parsed = urlparse(self.path)
        q = parse_qs(parsed.query).get("token")
        if q:
            return q[0], True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip(), False
        jar = SimpleCookie(self.headers.get("Cookie", ""))
        if COOKIE in jar:
            return jar[COOKIE].value, False
        return None, False

    def _authorized(self) -> tuple[bool, bool]:
        """(ok, set_cookie). Constant-time compare so the token can't be guessed
        byte by byte from response timing."""
        if self.token is None:
            return True, False
        got, from_query = self._presented()
        if got is None or not hmac.compare_digest(got, self.token):
            return False, False
        return True, from_query

    # Rate-limit bucket key. Behind `tailscale serve` every request arrives from
    # loopback, so the peer IP alone would put every client in ONE bucket and one
    # client's typos would lock out the others. Headers are trusted ONLY from a
    # loopback peer (the local reverse proxy); a remote peer keeps its IP key.
    # Order: the RIGHTMOST X-Forwarded-For hop first (the proxy appends it; the left
    # part is client-controlled, so rotating it must not escape the bucket) — it is
    # per device, whereas several devices may share one tailnet login; then
    # Tailscale-User-Login (prefixed so it never collides with an IP); then the peer.
    _CLIENT_KEY_MAX = 128

    def _client_key(self) -> str:
        peer = self.client_address[0]
        if _is_loopback(peer) or peer.startswith("127."):
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
            if xff:
                return xff[:self._CLIENT_KEY_MAX]
            login = (self.headers.get("Tailscale-User-Login") or "").strip()
            if login:
                return "user:" + login[:self._CLIENT_KEY_MAX]
        return peer

    def _is_throttled(self, key: str) -> bool:
        """Read-only: True while `key` has >= RL_MAX_FAILS failures inside the
        window. Checked BEFORE the token compare so a throttled client is refused
        even with the right secret — otherwise the limit never blocks a guess."""
        now = time.monotonic()
        with self._auth_lock:
            n = sum(1 for t in self._auth_failures.get(key, ()) if now - t < self.RL_WINDOW_S)
        return n >= self.RL_MAX_FAILS

    def _note_auth_failure(self, key: str | None = None) -> bool:
        """Record an auth failure for this client key (see `_client_key`) and return
        True once it is over the sliding-window threshold (caller answers 429
        instead of 401). Logs the failure with the client key and the request PATH
        ONLY — never the presented secret (a token can arrive in `?token=`, so
        self.path is deliberately not logged)."""
        key = key or self._client_key()
        path = urlparse(self.path).path
        now = time.monotonic()
        with self._auth_lock:
            recent = [t for t in self._auth_failures.get(key, ()) if now - t < self.RL_WINDOW_S]
            recent.append(now)
            self._auth_failures[key] = recent
            over = len(recent) >= self.RL_MAX_FAILS
        logger.warning("dashboard auth failure client=%s path=%s fails=%d%s",
                       key, path, len(recent), " -> rate-limited (429)" if over else "")
        return over

    def _note_refused_while_throttled(self, key: str) -> None:
        """A CORRECT secret refused because `key` is throttled. Not recorded as a
        failure: the page polls /api/status every few seconds, and counting those
        would keep a throttled client locked out for as long as it polls."""
        logger.warning("dashboard auth refused while throttled client=%s path=%s",
                       key, urlparse(self.path).path)

    def _reply_throttled(self):
        self._reply(429, b"429 too many failed attempts; slow down\n",
                    "text/plain; charset=utf-8",
                    {"Retry-After": str(max(1, int(self.RL_WINDOW_S)))})

    def _reply(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _dashboard_gate(self) -> dict | None:
        """The dashboard-token gate shared by GET and the dashboard's own POSTs:
        throttle, then token. Returns the extra reply headers (Set-Cookie on a
        fresh `?token=`) when the request may proceed, or None after replying
        401/429 itself."""
        key = self._client_key()
        # An open (token=None) loopback dashboard is never throttled: SMS-ingest
        # failures share the bucket and must not lock out an intentionally open page.
        throttled = self.token is not None and self._is_throttled(key)
        ok, set_cookie = self._authorized()
        if throttled:
            if ok:
                self._note_refused_while_throttled(key)
            else:
                self._note_auth_failure(key)
            self._reply_throttled()
            return None
        if not ok:
            if self._note_auth_failure(key):
                self._reply_throttled()
            else:
                self._reply(401, b"401 unauthorized: open /?token=<MACP_DASHBOARD_TOKEN>\n",
                            "text/plain; charset=utf-8")
            return None
        extra = {}
        if set_cookie:
            # 30 days; HttpOnly keeps it out of page JS. `Secure` is deliberately
            # off: tailscale serve terminates TLS and forwards plain http here.
            extra["Set-Cookie"] = f"{COOKIE}={self.token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict"
        return extra

    def _reply_healthz(self):
        """The tokenless liveness answer: a fixed body, no state read, no cookie.
        Not `_reply`: send_response() adds a Server header naming the Python version."""
        body = b"ok\n"
        self.send_response_only(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # The one GET outside the gate, so a liveness probe is not an auth failure.
        # The raw target is compared, not a parsed path: `/healthz/`, `/healthz?x`
        # and `/healthz/../api/status` all still need the token.
        if self.path == HEALTHZ_PATH:
            self._reply_healthz()
            return
        extra = self._dashboard_gate()
        if extra is None:
            return
        if urlparse(self.path).path == "/api/status":
            cache = self._status_cache
            body, at, gen = cache.get_entry(_compute_status_body)
            if cache.background:
                body = _with_freshness(body, gen, at)
            self._reply(200, body, "application/json", extra)
        elif urlparse(self.path).path == "/api/task":
            slug = (parse_qs(urlparse(self.path).query).get("slug") or [""])[0]
            detail = collect_task_detail(slug)
            if detail is None:
                self._reply(404, b'{"error": "task not found"}', "application/json", extra)
            else:
                self._reply(200, json.dumps(detail).encode("utf-8"),
                            "application/json", extra)
        elif urlparse(self.path).path == "/api/run":
            run_id = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            detail = collect_run_detail(run_id)
            if detail is None:
                self._reply(404, b'{"error": "run not found"}', "application/json", extra)
            else:
                self._reply(200, json.dumps(detail).encode("utf-8"),
                            "application/json", extra)
        elif urlparse(self.path).path == "/api/doc":
            q = parse_qs(urlparse(self.path).query)
            doc = collect_doc((q.get("slug") or [""])[0], (q.get("path") or [""])[0])
            if doc is None:
                self._reply(404, b'{"error": "document not found"}', "application/json", extra)
            else:
                self._reply_json(200, doc, extra)
        elif urlparse(self.path).path == "/api/graph":
            as_of = _graph_as_of((parse_qs(urlparse(self.path).query).get("as_of") or [""])[0])
            self._reply(200, json.dumps(collect_graph(as_of)).encode("utf-8"),
                        "application/json", extra)
        elif urlparse(self.path).path == "/graph":
            self._reply(200, render_graph_html(paths.ui_language()).encode("utf-8"),
                        "text/html; charset=utf-8", extra)
        elif urlparse(self.path).path == "/sms-setup":
            self._reply(200, self._sms_setup_page().encode("utf-8"),
                        "text/html; charset=utf-8", extra)
        elif urlparse(self.path).path == "/api/agent-mode":
            self._get_agent_mode(extra)
        elif urlparse(self.path).path.startswith("/api/"):
            self._reply(404, b'{"error": "not found"}', "application/json", extra)
        else:
            self._reply(200, render_html(paths.ui_language()).encode("utf-8"),
                        "text/html; charset=utf-8", extra)


    def _sms_setup_page(self) -> str:
        """One-tap phone setup: a `macpsms://setup` link carrying this front's
        ingest URL and MACP_SMS_TOKEN. Behind the dashboard token, which already
        outranks the write-only SMS token."""
        sms_token = os.environ.get("MACP_SMS_TOKEN", "").strip()
        if not sms_token:
            body = "<p>MACP_SMS_TOKEN is not set on the host.</p>"
        else:
            host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")
            local = host.split(":")[0] in ("127.0.0.1", "localhost", "::1", "")
            scheme = self.headers.get("X-Forwarded-Proto") or ("http" if local else "https")
            endpoint = f"{scheme}://{host}/api/sms"
            link = f"macpsms://setup?url={quote(endpoint, safe='')}&token={quote(sms_token, safe='')}"
            body = (f'<p><a style="font-size:1.4em" href="{escape(link)}">{escape(i18n.t("dash.sms.apply"))}</a></p>'
                    f"<p>endpoint: <code>{escape(endpoint)}</code></p>")
        return ("<!doctype html><meta charset=utf-8>"
                '<meta name=viewport content="width=device-width,initial-scale=1">'
                f"<title>SMS relay setup</title><body style='font-family:sans-serif;padding:1em'>"
                f"<h2>{escape(i18n.t('dash.sms.title'))}</h2>{body}</body>")

    # -- SMS ingest (phone -> todo_system.sms) --------------------------------
    # Write-only and gated by its OWN secret (MACP_SMS_TOKEN): the phone never
    # holds the dashboard token, and the SMS token can't read the vault.
    SMS_MAX_BYTES = 256 * 1024
    # -- beta-app log ingest (app -> todo_system.applog) -----------------------
    # Same shape with its OWN secret (MACP_APPLOG_TOKEN): beta builds carry it in
    # BuildConfig, so it must stay write-only and separate from the SMS token.
    APPLOG_MAX_BYTES = 256 * 1024

    # -- agent work|game mode (agent_mode.py) ----------------------------------
    # Behind the DASHBOARD token (not the SMS one): it changes routing.
    AGENT_MODE_MAX_BYTES = 4096

    def _reply_json(self, code: int, obj, extra: dict | None = None):
        self._reply(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                    "application/json", extra)

    def _get_agent_mode(self, extra: dict):
        agent = (parse_qs(urlparse(self.path).query).get("agent") or [""])[0]
        if agent:
            if _registry_agent(agent) is None:
                self._reply_json(404, {"error": "unknown agent"}, extra)
                return
            self._reply_json(200, _agent_mode.get_mode(AGENT_MODE, agent), extra)
            return
        self._reply_json(200, {"agents": [_agent_mode.get_mode(AGENT_MODE, a.id)
                                          for a in _registry_mode_agents()]}, extra)

    def _post_agent_mode(self):
        extra = self._dashboard_gate()
        if extra is None:
            return
        # application/json only: a cross-site form/text POST cannot carry it
        # without a CORS preflight, which this server never answers.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._reply_json(415, {"error": "Content-Type must be application/json"}, extra)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > self.AGENT_MODE_MAX_BYTES:
            self._reply_json(413 if length > 0 else 400, {"error": "bad body size"}, extra)
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._reply_json(400, {"error": "body is not JSON"}, extra)
            return
        if not isinstance(data, dict):
            self._reply_json(400, {"error": "body must be an object"}, extra)
            return
        agent, mode, reason = data.get("agent"), data.get("mode"), data.get("reason")
        if not isinstance(agent, str) or _registry_agent(agent) is None:
            self._reply_json(404, {"error": "unknown agent"}, extra)
            return
        if mode not in _agent_mode.MODES:
            self._reply_json(400, {"error": "mode must be work|game"}, extra)
            return
        if reason is not None and not isinstance(reason, str):
            self._reply_json(400, {"error": "reason must be a string"}, extra)
            return
        try:
            res = _agent_mode.set_mode(AGENT_MODE, agent, mode, reason or "")
        except (OSError, ValueError) as e:
            logger.warning("agent-mode write failed agent=%s (%s)", agent,
                           e.__class__.__name__)
            self._reply_json(500, {"error": "state write failed"}, extra)
            return
        logger.info("agent-mode set agent=%s mode=%s changed=%s",
                    agent, res["mode"], res["changed"])
        self._status_cache.invalidate()
        self._reply_json(200, res, extra)

    # -- triage card actions (orchestrator/triage_actions.py) -----------------
    # Behind the DASHBOARD token: a click on a card is the human's approval. The
    # card is diagnosed again here and only an action it still offers runs.
    # `answer`, the reply to a decision card, is judged by _post_answer instead.
    ACTION_MAX_BYTES = 4096
    ACTION_TEXT_MAX = 500

    def _post_action(self):
        extra = self._dashboard_gate()
        if extra is None:
            return

        def refuse(code: int, key: str) -> None:
            self._reply_json(code, {"ok": False, "message": i18n.t(f"triage.result.{key}")},
                             extra)

        # application/json only, like /api/agent-mode: no cross-site form POST.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            refuse(415, "bad_request")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > self.ACTION_MAX_BYTES:
            refuse(413 if length > 0 else 400, "bad_request")
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            refuse(400, "bad_request")
            return
        if not isinstance(data, dict):
            refuse(400, "bad_request")
            return
        slug, action, text = data.get("task"), data.get("action"), data.get("text")
        from todo_system.orchestrator import triage as _tri
        from todo_system.orchestrator import triage_actions as _acts
        # the action id set is closed: an irreversible step has no id to ask for
        if not isinstance(slug, str) or not SLUG_RE.match(slug) or action not in _tri.ACTIONS:
            refuse(400, "bad_request")
            return
        if action == "answer":
            # a decision card's reply: judged by the decision card, not a triage card
            self._post_answer(slug, data.get("option"), text, extra)
            return
        if action == "done":
            self._post_done(slug, extra)
            return
        if action == "instruct":
            if (not isinstance(text, str) or _ACTION_CTRL_RE.search(text)
                    or not 1 <= len(text.strip()) <= self.ACTION_TEXT_MAX):
                refuse(400, "bad_text")
                return
            text = text.strip()
        else:
            text = None
        try:
            facts = _tri.gather(slug, assign_dir=ASSIGN, items_dir=ITEMS, runs_dir=RUNS,
                                vault_root=VAULT, registry=_registry_or_none())
            card = _tri.diagnose(facts)
        except Exception as e:
            logger.warning("dashboard action diagnosis failed task=%s err=%s", slug,
                           type(e).__name__)
            refuse(500, "internal")
            return
        if facts is None:
            refuse(404, "unknown_task")
            return
        offered = {a["id"] for a in (card or {}).get("actions", [])}
        if action not in offered or slug in _umbrellas_in_progress():
            logger.info("dashboard action refused task=%s action=%s rule=%s (not offered)",
                        slug, action, (card or {}).get("rule"))
            refuse(409, "not_offered")
            return
        try:
            ok, message = _acts.run_action(action, slug, facts, vault_root=VAULT,
                                           items_dir=ITEMS, text=text, run=_ACTION_RUN)
        except Exception as e:
            logger.warning("dashboard action crashed task=%s action=%s err=%s", slug, action,
                           type(e).__name__)
            ok, message = False, i18n.t("triage.result.internal")
        # the instruction text itself stays out of the log (length only)
        logger.info("dashboard action task=%s action=%s rule=%s ok=%s text_len=%d",
                    slug, action, card["rule"], ok, len(text or ""))
        self._status_cache.invalidate()
        self._reply_json(200, {"ok": ok, "message": message}, extra)

    def _post_done(self, slug: str, extra: dict) -> None:
        """`action: "done"` — a person marks their own task done from its detail
        screen. Judged again here (detail_view.closable), like every other action."""
        from todo_system import detail_view
        from todo_system.orchestrator import triage_actions as _acts
        from todo_system.session_log import parse_frontmatter

        path = ITEMS / f"{slug}.md"
        try:
            if not path.is_file():
                code, ok, key = 404, False, "unknown_task"
            else:
                md = parse_frontmatter(path.read_text(encoding="utf-8"))[0]
                open_deps = any(not is_closed(s) for s in _dep_status(slug).values())
                offered = detail_view.closable(md, _ledger_row(slug), open_deps=open_deps,
                                               later=_nb.is_deferred(md.get("not_before")),
                                               umbrella=slug in _umbrellas_in_progress())
                code, ok, key = (200, True, "") if offered else (409, False, "not_offered")
            message = i18n.t(f"triage.result.{key}") if key else ""
            if ok:
                ok, message = _acts.run_action("done", slug, None, vault_root=VAULT,
                                               items_dir=ITEMS, run=_ACTION_RUN)
        except Exception as e:
            logger.warning("dashboard action crashed task=%s action=done err=%s", slug,
                           type(e).__name__)
            code, ok, message = 200, False, i18n.t("triage.result.internal")
        logger.info("dashboard action task=%s action=done ok=%s", slug, ok)
        self._status_cache.invalidate()
        self._reply_json(code, {"ok": ok, "message": message}, extra)

    def _post_answer(self, slug: str, option, text, extra: dict) -> None:
        """`action: "answer"` — record what the person chose on a decision card.

        The body carries exactly one of `option` (the 1-based position in the
        `options` this server sent) or `text` (one line, 1..ACTION_TEXT_MAX
        chars). The decision card is read again here (triage.decision_card), so
        a stale screen cannot answer: no md is 404, an md that is not an
        answerable decision is 409, an option past the fresh list is 400.

        The answer only records (triage_actions._answer): one md commit and, for
        a waiting human assignment, one reply to the orchestrator. Nothing is
        closed, merged, resumed or dispatched here, whatever the choice says.

        With no md decision card, the question a parked run asked is judged the
        same way (triage.run_decision_card over fresh facts). Its answer is the
        one that carries the task on: the choice and the question are committed
        to the md and a resume is reserved after that commit
        (triage_actions._answer_run, instruct's path), which takes the card away."""
        from todo_system.orchestrator import triage as _tri
        from todo_system.orchestrator import triage_actions as _acts

        def refuse(code: int, key: str) -> None:
            self._reply_json(code, {"ok": False, "message": i18n.t(f"triage.result.{key}")},
                             extra)

        if (option is None) == (text is None):
            refuse(400, "bad_request")
            return
        if text is not None:
            if (not isinstance(text, str) or _ACTION_CTRL_RE.search(text)
                    or not 1 <= len(text.strip()) <= self.ACTION_TEXT_MAX):
                refuse(400, "bad_answer")
                return
        elif not isinstance(option, int) or isinstance(option, bool) or option < 1:
            refuse(400, "bad_option")
            return
        if not (ITEMS / f"{slug}.md").is_file():
            refuse(404, "unknown_task")
            return
        facts, run_card = None, None
        try:
            card = _tri.decision_card(slug, items_dir=ITEMS)
            if card is None:
                # a parked run's question: judged again from fresh facts, and its
                # answer records then resumes (triage_actions._answer_run)
                facts = _tri.gather(slug, assign_dir=ASSIGN, items_dir=ITEMS, runs_dir=RUNS,
                                    vault_root=VAULT, registry=_registry_or_none())
                card = run_card = _tri.run_decision_card(facts)
        except Exception as e:
            logger.warning("dashboard action answer: card failed task=%s err=%s", slug,
                           type(e).__name__)
            refuse(500, "internal")
            return
        if card is None or slug in _umbrellas_in_progress():
            logger.info("dashboard action refused task=%s action=answer (no decision to answer)",
                        slug)
            refuse(409, "not_offered")
            return
        if option is not None:
            if option > len(card["options"]):
                refuse(400, "bad_option")
                return
            choice = card["options"][option - 1]
        else:
            choice = " ".join(text.split())
        try:
            ok, message = _acts.run_action("answer", slug, facts, vault_root=VAULT,
                                           items_dir=ITEMS, text=choice, run=_ACTION_RUN,
                                           assign_dir=ASSIGN, run_card=run_card)
        except Exception as e:
            logger.warning("dashboard action crashed task=%s action=answer err=%s", slug,
                           type(e).__name__)
            ok, message = False, i18n.t("triage.result.internal")
        # the answer itself stays out of the log (length only), like an instruction
        logger.info("dashboard action task=%s action=answer rule=%s ok=%s text_len=%d",
                    slug, "decision" if run_card is None else "run_decision", ok, len(choice))
        self._status_cache.invalidate()
        self._reply_json(200, {"ok": ok, "message": message}, extra)

    def do_POST(self):
        if urlparse(self.path).path == "/api/action":
            self._post_action()
            return
        if urlparse(self.path).path == "/api/agent-mode":
            self._post_agent_mode()
            return
        if urlparse(self.path).path == "/api/sms":
            self._post_sms()
            return
        if urlparse(self.path).path == "/api/applog":
            self._post_applog()
            return
        self._reply(404, b'{"error": "not found"}', "application/json")

    def _ingest_body(self, channel: str, token_env: str, max_bytes: int) -> bytes | None:
        """The shared gate of the phone/app write-only ingests: the channel's own
        Bearer secret (503 when unset), the per-client failure throttle (429), then
        the body size (413 over `max_bytes`, 400 when empty). Returns the raw body,
        or None after replying (and dispatching the channel's throttled alert)."""
        secret = os.environ.get(token_env, "").strip()
        if not secret:
            self._reply(503, json.dumps({"error": f"{channel} ingest disabled ({token_env} unset)"}
                                        ).encode("utf-8"), "application/json")
            return None
        key = self._client_key()
        throttled = self._is_throttled(key)
        auth = self.headers.get("Authorization", "")
        got = auth[7:].strip() if auth.startswith("Bearer ") else ""
        good = bool(got) and hmac.compare_digest(got, secret)
        if throttled:
            if good:
                self._note_refused_while_throttled(key)
            else:
                self._note_auth_failure(key)
            _dispatch_ingest_alert("auth", 429, channel)
            self._reply_throttled()
            return None
        if not good:
            over = self._note_auth_failure(key)
            _dispatch_ingest_alert("auth", 429 if over else 401, channel)
            if over:
                self._reply_throttled()
            else:
                self._reply(401, b'{"error": "unauthorized"}', "application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > max_bytes:
            code = 413 if length > 0 else 400
            _dispatch_ingest_alert("too_large" if code == 413 else "bad_payload", code, channel)
            self._reply(code, b'{"error": "bad body size"}', "application/json")
            return None
        return self.rfile.read(length)

    def _ingest_bad_payload(self, channel: str, e: Exception):
        _dispatch_ingest_alert("bad_payload", 400, channel)  # str(e) stays in the reply only
        self._reply(400, json.dumps({"error": str(e)}).encode("utf-8"), "application/json")

    def _post_sms(self):
        body = self._ingest_body("sms", "MACP_SMS_TOKEN", self.SMS_MAX_BYTES)
        if body is None:
            return
        try:
            data = json.loads(body.decode("utf-8"))
            raw = data.get("messages", [data]) if isinstance(data, dict) else data
            if not isinstance(raw, list):
                raise ValueError("expected an object or a list")
            msgs = [sms.normalize(m) for m in raw]
        except (ValueError, UnicodeDecodeError) as e:
            self._ingest_bad_payload("sms", e)
            return
        added = sms.append(msgs)
        logger.info("sms ingest received=%d stored=%d", len(msgs), added)
        self._reply(200, json.dumps({"received": len(msgs), "stored": added}).encode("utf-8"),
                    "application/json")

    def _post_applog(self):
        """POST /api/applog: one batch from a beta build (todo_system.applog)."""
        body = self._ingest_body("applog", "MACP_APPLOG_TOKEN", self.APPLOG_MAX_BYTES)
        if body is None:
            return
        try:
            app, records = applog.normalize_batch(json.loads(body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError) as e:
            self._ingest_bad_payload("applog", e)
            return
        added = applog.append(app, records)
        logger.info("applog ingest app=%s received=%d stored=%d", app, len(records), added)
        self._reply(200, json.dumps({"received": len(records), "stored": added}).encode("utf-8"),
                    "application/json")


def serve(host: str, port: int, token: str | None,
          public_exposure: bool = False) -> ThreadingHTTPServer:
    """Bind the server (not yet serving). Refuses to bind without a token whenever
    the vault would be reachable off this host — either a non-loopback bind, or a
    loopback bind that sits behind a public tunnel (`public_exposure=True`, set by
    main() from MACP_PUBLIC_EXPOSURE). A tunnel such as Tailscale Funnel or
    cloudflared forwards to 127.0.0.1, so the non-loopback check alone can't see it
    — without this the vault would be published to the internet with no token gate."""
    if (not _is_loopback(host) or public_exposure) and not token:
        raise SystemExit(
            f"refusing to bind {host}:{port} without MACP_DASHBOARD_TOKEN "
            "(the dashboard exposes private vault contents; set the token before "
            "exposing it on a non-loopback address or behind a public tunnel with "
            "MACP_PUBLIC_EXPOSURE=1)")
    handler = type("BoundHandler", (Handler,), {
        "token": token or None,
        "_auth_failures": {},          # per-server: no leakage across servers/tests
        "_auth_lock": threading.Lock(),
        "_status_cache": _StatusCache(),   # per-server single-flight /api/status
    })
    return ThreadingHTTPServer((host, port), handler)


def start_status_refresh(srv: ThreadingHTTPServer, interval: float) -> bool:
    """Start `srv`'s /api/status background refresh (main() only — servers built
    by serve() alone, e.g. in tests, keep the TTL single-flight). False when
    `interval` <= 0 (disabled)."""
    if interval <= 0:
        return False
    srv.RequestHandlerClass._status_cache.start_background(_compute_status_body, interval)
    return True


def main() -> int:
    # Record auth failures to the service journal (audit trail for exposed fronts).
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(prog=os.environ.get("MACP_DASHBOARD_PROG") or None)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; anything but loopback needs MACP_DASHBOARD_TOKEN")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()
    os.chdir(VAULT)
    # A tunnel (Funnel/cloudflared) forwards to loopback, so a public front must
    # declare itself here — the loopback bind alone looks private to serve().
    public = os.environ.get("MACP_PUBLIC_EXPOSURE", "").strip() not in ("", "0")
    srv = serve(args.host, args.port,
                os.environ.get("MACP_DASHBOARD_TOKEN", "").strip(),
                public_exposure=public)
    refresh_s = STATUS_REFRESH_S
    if start_status_refresh(srv, refresh_s):
        logger.info("status background refresh interval_s=%s", refresh_s)
    else:
        logger.info("status background refresh disabled")
    url = f"http://{args.host}:{args.port}/"
    print(f"MaestroACP dashboard → {url}  (Ctrl-C to stop)")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        srv.RequestHandlerClass._status_cache.stop_background(timeout=1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
