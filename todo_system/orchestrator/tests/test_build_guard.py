"""Heavy builds share one cap and wait for the host (build_guard).

On 2026-12-24 worker builds and the detached beta sweep's build overlapped,
because the Gradle cap counted only the ledger's runs, and the host ran out of
memory while a person was using a service on it. These tests drive the paths that
start builds: the dispatch loop, a retry, `_main auto`, the sweep, its CLI entry
point and the runner's merge-time publish.

Every state path is under tmp_path and the publisher is always a spy.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from todo_system import macp
from todo_system.macp import config as macp_config
from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import beta_publish as bp
from todo_system.orchestrator import build_guard as bg
from todo_system.orchestrator import orchestrator as orch_mod
from todo_system.orchestrator.assignment import Assignment, Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import Orchestrator, Task
from todo_system.orchestrator.registry import Agent, Registry

APP = "https://github.com/example-org/mobile.git"
APP2 = "https://github.com/example-org/tablet.git"
LIB = "https://github.com/example-org/lib.git"
SHA = "a" * 40


@pytest.fixture(autouse=True)
def _gradle_repos(monkeypatch):
    monkeypatch.setattr(Orchestrator, "_is_gradle_checkout",
                        lambda self, key: key in (APP, APP2))


@pytest.fixture
def used_file(tmp_path):
    """A file a service on this host writes while a person uses it — just now."""
    f = tmp_path / "service" / "data.db"
    f.parent.mkdir()
    f.write_text("x", encoding="utf-8")
    return f


def _age(path: Path, minutes: float) -> None:
    ts = time.time() - minutes * 60
    os.utime(path, (ts, ts))


def _guard(tmp_path, *, free=None, name="waits.json", **limits) -> bg.HostGuard:
    return bg.HostGuard(bg.Limits(**limits), tmp_path / name, memory=lambda: free)


def _orch(tmp_path, *, cap=0, guard=None) -> Orchestrator:
    o = Orchestrator(
        FileMailbox(tmp_path / "agents"),
        Registry([Agent(id="w", kind="ai-local", projects=["*"], repo="~/x", concurrency=8),
                  Agent(id="far", kind="ai-remote", projects=["far-*"], repo="~/x",
                        concurrency=8)]),
        Ledger(tmp_path / "Worker" / "assignments"), notify=lambda *a, **k: None,
        max_parallel_gradle_builds=cap, host_guard=guard,
        sweep_state_path=tmp_path / "beta_sweep.json")
    return o


def _row(orch, slug, repo=APP, agent="w", state=A.IN_PROGRESS) -> Assignment:
    a = Assignment(task_id=slug, agent_id=agent, corr_id="c", kind="ai-local",
                   state=state, payload={"repo": repo})
    orch.ledger.save(a)
    return a


def _sent(orch, *tasks) -> list[str]:
    return [a.task_id for a in orch._dispatch_serial_per_checkout(list(tasks))]


def _wait(orch, task) -> dict:
    return orch.queue_snapshot([task], now=time.time())[0]


# --- the checks themselves ----------------------------------------------------

def test_memory_below_the_floor_holds_and_unknown_memory_does_not(tmp_path):
    hold = _guard(tmp_path, free=1200.0, min_free_memory_mb=3000).check("t")
    assert (hold.reason, hold.free_mb, hold.min_mb) == ("low_memory", 1200, 3000)
    assert _guard(tmp_path, free=3000.0, min_free_memory_mb=3000).check("t") is None
    assert _guard(tmp_path, free=None, min_free_memory_mb=3000).check("t") is None
    assert _guard(tmp_path, free=1.0).check("t") is None            # not configured


def test_in_use_holds_until_the_file_is_quiet(tmp_path, used_file):
    g = _guard(tmp_path, in_use_paths=(str(used_file),), in_use_minutes=10)
    assert g.check("t").reason == "host_in_use"
    _age(used_file, 11)
    assert g.check("t") is None
    # SQLite in WAL mode writes only the sidecar while a person is playing.
    used_file.with_name("data.db-wal").write_text("x", encoding="utf-8")
    assert g.check("t").reason == "host_in_use"


def test_a_missing_file_never_holds(tmp_path):
    g = _guard(tmp_path, in_use_paths=(str(tmp_path / "nope.db"),))
    assert g.check("t") is None


def test_in_use_wait_is_bounded_per_build(tmp_path, used_file):
    g = _guard(tmp_path, in_use_paths=(str(used_file),), in_use_max_wait_minutes=60)
    now = time.time()
    assert g.check("t", now, record=True).until == pytest.approx(now + 3600)
    os.utime(used_file, (now + 3500, now + 3500))                   # still in use
    assert g.check("t", now + 3500, record=True) is not None
    os.utime(used_file, (now + 3700, now + 3700))
    assert g.check("t", now + 3700, record=True) is None            # waited an hour
    assert g.check("other", now + 3700, record=True) is not None    # its own clock
    g.started("t")
    assert g.check("t", now + 3700, record=True) is not None        # the next build waits


def test_a_wait_that_cannot_be_recorded_does_not_hold(tmp_path, used_file):
    (tmp_path / "blocked").write_text("a file, not a directory", encoding="utf-8")
    g = bg.HostGuard(bg.Limits(in_use_paths=(str(used_file),)),
                     tmp_path / "blocked" / "waits.json")
    assert g.check("t", record=True) is None


# --- dispatch -----------------------------------------------------------------

def _mark_sweep_building(tmp_path, pid=None):
    bp._save_sweep_state(tmp_path / "beta_sweep.json", {
        "building": {"repo": "mobile", "pid": pid or os.getpid(), "ts": time.time()}})


def test_a_sweep_build_fills_the_cap_for_dispatch(tmp_path, capsys):
    orch = _orch(tmp_path, cap=1)
    _mark_sweep_building(tmp_path)
    assert _sent(orch, Task("app", {"repo": APP}), Task("lib", {"repo": LIB})) == ["lib"]
    assert "beta sweep included" in capsys.readouterr().out
    row = _wait(orch, Task("app", {"repo": APP}))
    assert row["wait"] == "gradle_cap" and row["wait_text"]

    bp._set_sweep_field(tmp_path / "beta_sweep.json", "building", None)
    assert _sent(orch, Task("app", {"repo": APP})) == ["app"]


def test_cap_two_leaves_room_beside_the_sweep(tmp_path):
    orch = _orch(tmp_path, cap=2)
    _mark_sweep_building(tmp_path)
    assert _sent(orch, Task("a", {"repo": APP}), Task("b", {"repo": APP2})) == ["a"]


def test_a_dead_or_old_sweep_record_counts_as_nothing(tmp_path):
    state = tmp_path / "beta_sweep.json"
    _mark_sweep_building(tmp_path)
    assert bp.sweep_build_slots(state) == 1
    assert bp.sweep_build_slots(state, is_alive=lambda _p: False) == 0
    assert bp.sweep_build_slots(state, now=time.time() + bp._BUILD_TIMEOUT + 700) == 0
    state.write_text("garbage", encoding="utf-8")
    assert bp.sweep_build_slots(state) == 0


@pytest.mark.parametrize("reason", ["low_memory", "host_in_use"])
def test_dispatch_and_queue_view_hold_a_heavy_build(tmp_path, used_file, capsys, reason):
    guard = (_guard(tmp_path, free=500.0, min_free_memory_mb=3000) if reason == "low_memory"
             else _guard(tmp_path, in_use_paths=(str(used_file),)))
    orch = _orch(tmp_path, guard=guard)
    tasks = [Task("app", {"repo": APP}), Task("job", {"repo": LIB, "heavy": True}),
             Task("lib", {"repo": LIB})]
    assert _sent(orch, *tasks) == ["lib"]
    log = capsys.readouterr().out
    assert "app: deferred" in log and "job: deferred" in log
    row = _wait(orch, tasks[0])
    assert row["wait"] == reason and row["wait_text"]
    assert str(used_file) not in log + row["wait_text"]             # no private path


def test_the_queue_view_starts_no_wait_clock(tmp_path, used_file):
    guard = _guard(tmp_path, in_use_paths=(str(used_file),))
    _wait(_orch(tmp_path, guard=guard), Task("app", {"repo": APP}))
    assert not guard.waits_path.exists()


def test_dispatch_goes_out_after_the_longest_wait(tmp_path, used_file):
    guard = _guard(tmp_path, in_use_paths=(str(used_file),), in_use_max_wait_minutes=60)
    orch = _orch(tmp_path, guard=guard)
    assert _sent(orch, Task("app", {"repo": APP})) == []
    old = time.time() - 3700
    guard._save({"app": {"since": old, "last": old}})
    assert _sent(orch, Task("app", {"repo": APP})) == ["app"]
    assert guard._load() == {}


def test_a_remote_run_and_a_running_long_job_are_not_held(tmp_path, monkeypatch):
    orch = _orch(tmp_path, guard=_guard(tmp_path, free=1.0, min_free_memory_mb=3000))
    assert _sent(orch, Task("far-app", {"repo": APP})) == ["far-app"]
    monkeypatch.setattr(orch, "_job_state", lambda slug, payload: "running")
    assert _sent(orch, Task("poll", {"repo": APP2, "long_job": "x"})) == ["poll"]


@pytest.mark.parametrize("held_by", ["memory", "sweep"])
def test_a_retry_passes_the_same_gate(tmp_path, monkeypatch, held_by):
    monkeypatch.setattr("todo_system.orchestrator.tasks.task_status", lambda slug: "open")
    guard = _guard(tmp_path, free=1.0, min_free_memory_mb=3000) if held_by == "memory" else None
    orch = _orch(tmp_path, cap=1, guard=guard)
    if held_by == "sweep":
        _mark_sweep_building(tmp_path)
    a = _row(orch, "app", state=A.FAILED)
    orch._retry(a)
    assert a.state == A.FAILED and a.history[-1]["type"] == "retry-held"

    orch.host_guard = None
    bp._set_sweep_field(tmp_path / "beta_sweep.json", "building", None)
    orch._retry(a)
    assert a.state == A.DISPATCHED


def test_auto_reads_the_profile_and_holds_the_build(tmp_path, monkeypatch, used_file, capsys):
    """The real entry point: profile file → `_main auto` → no assignment."""
    monkeypatch.setattr(macp_config, "PROFILES", tmp_path / "profiles")
    macp.write_profile(macp_config.Profile(
        name=macp.default_profile(), build_in_use_paths=[str(used_file)]))
    root = tmp_path / "Worker"
    (root / "agents").mkdir(parents=True)
    uri = f"file://{root / 'agents'}"
    reg = tmp_path / "registry.yaml"
    reg.write_text("agents:\n  - id: worker-default\n    kind: ai-local\n"
                   f"    projects: ['*']\n    mailbox: '{uri}'\n", encoding="utf-8")
    monkeypatch.setattr("todo_system.orchestrator.hq_host.check", lambda *_a: (True, ""))
    monkeypatch.setattr(orch_mod, "_pull_main", lambda *_a: None)
    monkeypatch.setattr(orch_mod, "_check_divergence", lambda *_a: None)
    monkeypatch.setattr(orch_mod, "auto_unblock", lambda *_a: [])
    monkeypatch.setattr(orch_mod, "auto_recur", lambda *_a: [])
    monkeypatch.setattr("todo_system.orchestrator.tasks.load_dispatchable",
                        lambda _db: [Task("app", {"repo": APP})])
    monkeypatch.setattr(Orchestrator, "tick", lambda self, tasks, **_k: {
        "reaped": [], "updated": [], "reconciled": [], "requeued": [],
        "dispatched": self._dispatch_serial_per_checkout(tasks)})
    argv = ["--ledger", str(root / "assignments"), "--registry", str(reg),
            "--uri", uri, "auto"]
    assert orch_mod._main(argv) == 0
    out = capsys.readouterr().out
    assert "app: deferred — host is in use" in out and "dispatched=0" in out
    assert list(json.loads((root / "_state" / "build_waits.json").read_text())) == ["app"]

    _age(used_file, 30)
    assert orch_mod._main(argv) == 0
    assert "dispatched app -> worker-default" in capsys.readouterr().out


# --- the sweep ----------------------------------------------------------------

class Spy:
    def __init__(self, state_path=None):
        self.shas, self.seen, self.state_path = [], [], state_path

    def __call__(self, repo_name, repo_dir, sha, payload, **kw):
        self.shas.append(sha)
        if self.state_path:
            self.seen.append(bp.sweep_build_slots(self.state_path))
        return f"published {repo_name}"


def _fake_run(argv, *, cwd=None, env=None, timeout=None):
    return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def sweep(tmp_path):
    """Run one sweep over a single unpublished repo; returns (spy, alerts, log)."""
    entry = {"group": "g", "build_cmd": ["./gradlew"], "apk_path": "a.apk"}
    (tmp_path / "cfg.json").write_text(json.dumps({"repos": {"mobile": entry}}))
    (tmp_path / "wm.json").write_text(json.dumps(
        {"repos": {"mobile": {"version_code": 1, "last_published_sha": None}}}))
    (tmp_path / "clones" / "mobile" / ".git").mkdir(parents=True)
    state = tmp_path / "beta_sweep.json"

    def go(gate, now=None):
        spy, alerts, log = Spy(state), [], []
        bp.sweep_unpublished(
            config_path=tmp_path / "cfg.json", watermark_path=tmp_path / "wm.json",
            lock_dir=tmp_path / "locks", state_path=state,
            worktree_root=tmp_path / "wt", worker_root=tmp_path / "clones",
            ls_remote=lambda _n: SHA, publish=spy, run=_fake_run, notify=alerts.append,
            progress=log.append, now=now, gate=gate)
        return spy, alerts, log
    return go


def _state(tmp_path) -> dict:
    return json.loads((tmp_path / "beta_sweep.json").read_text(encoding="utf-8"))


def test_a_full_cap_defers_the_sweep_without_a_failure(tmp_path, sweep):
    orch = _orch(tmp_path, cap=1)
    row = _row(orch, "app")
    gate = bg.SweepGate(_guard(tmp_path), 1, orch.local_gradle_runs)
    bp._save_sweep_state(tmp_path / "beta_sweep.json", {"last_tick_ts": time.time()})

    spy, alerts, log = sweep(gate)
    assert spy.shas == [] and alerts == []
    assert any("deferred to the next tick" in ln and "cap 1" in ln for ln in log)
    state = _state(tmp_path)
    assert not state.get("repos")                       # no failure, so no backoff
    assert "last_tick_ts" not in state                  # due again on the next tick

    row.state = A.DONE
    orch.ledger.save(row)
    spy, _alerts, _log = sweep(gate)
    assert spy.shas == [SHA]
    assert spy.seen == [1]                              # counted while it built
    assert bp.sweep_build_slots(tmp_path / "beta_sweep.json") == 0
    assert "cap_wait" not in _state(tmp_path)


def test_a_remote_run_does_not_defer_the_sweep(tmp_path, sweep):
    orch = _orch(tmp_path, cap=1)
    _row(orch, "far-app", agent="far")
    spy, _a, _l = sweep(bg.SweepGate(_guard(tmp_path), 1, orch.local_gradle_runs))
    assert spy.shas == [SHA]


def test_a_sweep_kept_waiting_by_the_cap_gets_the_next_place(tmp_path, sweep):
    orch = _orch(tmp_path, cap=1)
    _row(orch, "app")
    gate = bg.SweepGate(_guard(tmp_path), 1, orch.local_gradle_runs)
    now = time.time()
    sweep(gate, now - bp.SWEEP_CAP_RESERVE_S - 1)
    sweep(gate, now - 300)
    orch.ledger.save(Assignment(task_id="app", agent_id="w", corr_id="c", state=A.DONE))
    assert _sent(orch, Task("next", {"repo": APP2})) == []         # the place is the sweep's
    spy, _a, _l = sweep(gate, now)
    assert spy.shas == [SHA]
    assert _sent(orch, Task("next", {"repo": APP2})) == ["next"]


@pytest.mark.parametrize("why", ["memory", "in use"])
def test_the_host_checks_defer_the_sweep(tmp_path, sweep, used_file, why):
    guard = (_guard(tmp_path, free=1.0, min_free_memory_mb=3000) if why == "memory"
             else _guard(tmp_path, in_use_paths=(str(used_file),)))
    spy, alerts, log = sweep(bg.SweepGate(guard, 0, lambda: 0))
    assert spy.shas == [] and alerts == [] and any(why in ln for ln in log)
    assert not _state(tmp_path).get("repos")


def test_an_unreadable_ledger_does_not_stop_betas(tmp_path, sweep):
    def broken():
        raise OSError("ledger")
    spy, _a, _l = sweep(bg.SweepGate(_guard(tmp_path), 1, broken))
    assert spy.shas == [SHA]


def test_the_sweep_command_uses_the_real_gate(tmp_path, monkeypatch, used_file):
    """`beta_publish sweep` — what the tick spawns — reads the profile's cap and
    checks, and counts runs from the vault's own ledger and registry."""
    monkeypatch.setattr(macp_config, "PROFILES", tmp_path / "profiles")
    macp.write_profile(macp_config.Profile(
        name=macp.default_profile(), max_parallel_gradle_builds=1,
        build_in_use_paths=[str(used_file)]))
    agents = tmp_path / "Worker" / "agents"
    agents.mkdir(parents=True)
    (agents / "registry.yaml").write_text(
        "agents:\n  - id: w\n    kind: ai-local\n    projects: ['*']\n", encoding="utf-8")
    monkeypatch.setattr(bp, "_VAULT_DATA_ROOT", tmp_path)
    monkeypatch.setattr(bp, "SWEEP_STATE_PATH", tmp_path / "beta_sweep.json")
    got: list[dict] = []
    monkeypatch.setattr(bp, "sweep_unpublished", lambda **kw: got.append(kw) or [])
    assert bp.main(["sweep"]) == 0
    gate = got[0]["gate"]

    assert gate.check("mobile", time.time()).reason == "host_in_use"
    _age(used_file, 30)
    assert gate.check("mobile", time.time()) is None
    _row(_orch(tmp_path), "app")
    hold = gate.check("mobile", time.time())
    assert (hold.reason, hold.running, hold.cap) == ("gradle_cap", 1, 1)


# --- merge-time publish -------------------------------------------------------

def test_the_runner_leaves_a_held_beta_to_the_sweep(tmp_path, monkeypatch, used_file):
    from todo_system.orchestrator import runner as runner_mod
    monkeypatch.setattr(macp_config, "PROFILES", tmp_path / "profiles")
    macp.write_profile(macp_config.Profile(
        name=macp.default_profile(), build_in_use_paths=[str(used_file)]))
    monkeypatch.setattr(bp, "SWEEP_STATE_PATH", tmp_path / "beta_sweep.json")
    monkeypatch.setattr(bp, "repo_config", lambda *_a, **_k: {"group": "g"})
    monkeypatch.setattr(bp, "resolve_merge_sha", lambda *_a, **_k: SHA)
    monkeypatch.setattr(runner_mod.stages, "default_branch", lambda _r: "main")
    pages: list[str] = []
    monkeypatch.setattr(runner_mod._worker, "notify_send", pages.append)
    built: list[str] = []
    monkeypatch.setattr(bp, "_publish_in_worktree",
                        lambda cand, *_a, **_k: built.append(cand["sha"]) or "beta 2")
    log: list[str] = []

    def publish():
        return runner_mod.StagedExecutor._publish_beta(
            None, tmp_path, APP, "worker/x", tmp_path, {}, "t", log.append)

    assert publish() == "" and built == [] and pages == []
    assert any("left to the sweep" in ln for ln in log)
    _age(used_file, 30)
    assert publish() == " — beta 2" and built == [SHA]


# --- profile fields -----------------------------------------------------------

def test_profile_fields_round_trip_and_default_to_off(tmp_path, monkeypatch):
    monkeypatch.setattr(macp_config, "PROFILES", tmp_path)
    prof = macp_config.Profile(
        name="p", build_min_free_memory_mb=2500, build_in_use_paths=["~/a.db", "/b.log"],
        build_in_use_minutes=5, build_in_use_max_wait_minutes=90)
    macp_config.write_profile(prof)
    assert macp_config.load_profile("p") == prof
    text = macp_config.write_profile(macp_config.Profile(name="q")).read_text()
    assert "build_" not in text
    monkeypatch.setattr(macp, "default_profile", lambda: "q")
    assert bg.load_limits() == bg.Limits()
    (tmp_path / "q" / "config.toml").write_text(
        'name = "q"\nbuild_in_use_paths = "~/one.db"\n', encoding="utf-8")
    assert bg.load_limits().in_use_paths == ("~/one.db",)
