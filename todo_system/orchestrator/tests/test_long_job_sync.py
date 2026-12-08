"""stages.sync_for_long_job against real git: a NEW long job must run on
origin's default-branch tip even when its tree is a detached per-run worktree
cut from a stale shared clone (2026-10-27: ai-stock-trading job ran on a
16-commits-behind tree and died "No such file")."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from todo_system.orchestrator import jobs, stages


def _g(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _setup(tmp_path: Path) -> tuple[Path, Path, Path]:
    origin = tmp_path / "origin.git"
    _g(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _g(tmp_path, "clone", "-q", str(origin), str(seed))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        _g(seed, "config", k, v)
    (seed / "a.txt").write_text("1\n")
    _g(seed, "add", "a.txt")
    _g(seed, "commit", "-qm", "base")
    _g(seed, "push", "-q", "origin", "main")
    clone = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(origin), str(clone))
    # origin moves on: the script the job needs lands later
    (seed / "collect.py").write_text("print('ok')\n")
    _g(seed, "add", "collect.py")
    _g(seed, "commit", "-qm", "add script")
    _g(seed, "push", "-q", "origin", "main")
    wt = tmp_path / "clone.wt" / "slug"
    _g(clone, "worktree", "add", "-q", "--detach", str(wt))
    return origin, clone, wt


def test_detached_stale_worktree_moves_to_origin_tip(tmp_path):
    _, _, wt = _setup(tmp_path)
    assert not (wt / "collect.py").exists()          # RED shape: stale tree
    note = stages.sync_for_long_job(wt)
    assert (wt / "collect.py").exists(), note
    assert "origin/main" in note


def test_old_ff_was_a_noop_on_detached_worktree(tmp_path):
    # Pins the bug: the previous call left the detached worktree stale.
    _, _, wt = _setup(tmp_path)
    assert stages.ff_default_branch(wt) == ""
    assert not (wt / "collect.py").exists()


def test_dirty_detached_worktree_is_left_alone(tmp_path):
    _, _, wt = _setup(tmp_path)
    (wt / "a.txt").write_text("edited\n")
    note = stages.sync_for_long_job(wt)
    assert "local changes" in note
    assert not (wt / "collect.py").exists()


def test_branch_checkout_keeps_old_behaviour(tmp_path):
    # ⑤ the job tree IS the shared clone (no per-run worktree): only the old
    # ff_default_branch runs, no second "shared clone" step.
    _, clone, _ = _setup(tmp_path)
    note = stages.sync_for_long_job(clone)            # clone is ON main, clean
    assert (clone / "collect.py").exists(), note
    assert "shared clone" not in note
    assert stages.shared_clone_of(clone) is None


# --- the shared clone behind the per-run worktree --------------------------
# 2026-12-08: ai-stock-trading's shared clone ~/Worker/ai-stock-trading sat 156
# commits behind (10-27's 3010506); a long job that `cd`s there found no test
# file (`collected 0 items`, rc=4). 13 more tasks use the same cd.

@pytest.fixture(autouse=True)
def _jobs_dir(tmp_path, monkeypatch):
    d = tmp_path / "jobs"
    d.mkdir()
    monkeypatch.setattr(jobs, "JOBS_DIR", d)
    return d


def _running_job(jobs_dir: Path, slug: str, cwd: Path, cmd: str = "sleep 1") -> None:
    # pid = this test process: alive and no .rc file, so jobs.poll says running.
    (jobs_dir / f"{slug}.json").write_text(json.dumps(
        {"slug": slug, "pid": os.getpid(), "cmd": cmd, "cwd": str(cwd),
         "started_ts": "2026-12-08T00:00:00+09:00"}))


def test_shared_clone_of_names_the_clone_behind_a_worktree(tmp_path):
    _, clone, wt = _setup(tmp_path)
    assert stages.shared_clone_of(wt) == Path(os.path.realpath(clone))


def test_stale_clean_shared_clone_is_fast_forwarded(tmp_path):
    # ①
    _, clone, wt = _setup(tmp_path)
    before = _g(clone, "rev-parse", "HEAD")
    assert not (clone / "collect.py").exists()        # RED shape: stale clone
    note = stages.sync_for_long_job(wt)
    assert (wt / "collect.py").exists(), note
    assert (clone / "collect.py").exists(), note
    after = _g(clone, "rev-parse", "HEAD")
    assert f"shared clone main {before[:7]} -> {after[:7]}" in note
    assert _g(clone, "branch", "--show-current") == "main"


def test_shared_clone_with_local_changes_is_left_alone(tmp_path):
    # ②
    _, clone, wt = _setup(tmp_path)
    before = _g(clone, "rev-parse", "HEAD")
    (clone / "a.txt").write_text("edited\n")
    note = stages.sync_for_long_job(wt)
    assert (wt / "collect.py").exists(), note          # the job tree still moves
    assert _g(clone, "rev-parse", "HEAD") == before
    assert (clone / "a.txt").read_text() == "edited\n"
    assert "shared clone main has local changes" in note


def test_shared_clone_on_a_worker_branch_is_left_alone(tmp_path):
    # ③
    _, clone, wt = _setup(tmp_path)
    _g(clone, "checkout", "-q", "-b", "worker/x")
    before = _g(clone, "rev-parse", "HEAD")
    note = stages.sync_for_long_job(wt)
    assert _g(clone, "rev-parse", "HEAD") == before
    assert _g(clone, "branch", "--show-current") == "worker/x"
    assert not (clone / "collect.py").exists()
    assert "shared clone on worker/x" in note


def test_running_job_with_cwd_in_shared_clone_blocks_ff(tmp_path, _jobs_dir):
    # ④ cwd form
    _, clone, wt = _setup(tmp_path)
    before = _g(clone, "rev-parse", "HEAD")
    _running_job(_jobs_dir, "other-job", clone / "sub")
    note = stages.sync_for_long_job(wt)
    assert _g(clone, "rev-parse", "HEAD") == before
    assert "long job other-job is running in it" in note
    assert (wt / "collect.py").exists(), note          # own tree unaffected


def test_running_job_that_cds_into_shared_clone_blocks_ff(tmp_path, _jobs_dir):
    # ④ the real-world form: cwd is the job's own worktree, cmd cd's to the clone
    _, clone, wt = _setup(tmp_path)
    before = _g(clone, "rev-parse", "HEAD")
    _running_job(_jobs_dir, "cd-job", tmp_path / "clone.wt" / "other",
                 cmd=f"cd {os.path.realpath(clone)} && uv run python x.py")
    note = stages.sync_for_long_job(wt)
    assert _g(clone, "rev-parse", "HEAD") == before
    assert "cd-job" in note


def test_finished_job_in_shared_clone_does_not_block(tmp_path, _jobs_dir):
    _, clone, wt = _setup(tmp_path)
    _running_job(_jobs_dir, "done-job", clone)
    (_jobs_dir / "done-job.rc").write_text("0")
    note = stages.sync_for_long_job(wt)
    assert (clone / "collect.py").exists(), note


def test_shared_clone_failure_never_raises(tmp_path, monkeypatch):
    _, clone, wt = _setup(tmp_path)

    def boom(*_a, **_k):
        raise OSError("no git")
    monkeypatch.setattr(stages, "ff_default_branch", boom)
    note = stages.sync_for_long_job(wt)               # must not raise
    assert "shared clone sync skipped (OSError)" in note


# --- running_job_in_clone: the pure judgement ------------------------------

C = "/home/u/Worker/repo"


def _st(state="running", cwd=None, cmd="", slug="j"):
    return {"slug": slug, "state": state, "cwd": cwd, "cmd": cmd}


@pytest.mark.parametrize("st", [
    _st(cwd=C),
    _st(cwd=C + "/data"),
    _st(cwd="/home/u/Worker/repo.wt/x", cmd=f"cd {C} && uv run x.py"),
    _st(cwd="/elsewhere", cmd="cd ~/Worker/repo && uv run x.py"),
    _st(cwd=None, cmd="cd $HOME/Worker/repo/sub; ls"),
    _st(cwd=None, cmd="cd \"${HOME}/Worker/repo\""),
])
def test_running_job_in_clone_detects(st):
    assert stages.running_job_in_clone(C, [st], home="/home/u") == "j"


@pytest.mark.parametrize("st", [
    _st(state="done", cwd=C),
    _st(state="failed", cwd=C),
    _st(state="absent", cwd=C),
    _st(cwd="/home/u/Worker/repo.wt/x"),               # sibling worktree, not below
    _st(cwd="/home/u/Worker/repo2"),
    _st(cwd=None, cmd="cd ~/Worker/repo2 && x"),
    _st(cwd=None, cmd="cd ~/Worker/repo.wt/x && x"),
    _st(cwd=None, cmd="cp /data/home/u/Worker/repo x"),
])
def test_running_job_in_clone_ignores(st):
    assert stages.running_job_in_clone(C, [st], home="/home/u") is None
