"""Orphaned `.git/index.lock` self-heal in the maintenance pulls.

2026-12-08: the HQ macp-browser checkout carried a 0-byte index.lock (no git
running) from 11-28 to 12-08, so every maintenance tick's browser-pull failed
with "ff-only pull 실패 (로컬 커밋?)" — 2554 failed ticks, two merged PRs never
deployed. These tests use REAL git repos (a bare origin + a clone that is one
commit behind) and the real `subprocess.run`, so the heal is shown on the same
`git pull --ff-only` that failed on the host.

Contract:
  * a lock older than STALE_INDEX_LOCK_AGE_S with no git process in the repo is
    deleted, one line is printed and the pull is retried in the same tick;
  * a young lock, or a git process working in the repo, leaves the lock alone
    and the pull still fails (reason returned);
  * the engine and service pulls heal the same way;
  * _git_running_in reads argv[0]/cwd/`-C` from a /proc-shaped tree, and
    answers None (leave the lock) when there is no process table.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from todo_system import worker

_GIT_ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
           "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *_GIT_ID, "-C", str(cwd), *args],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)


def behind_clone(tmp_path: Path, name: str = "checkout") -> tuple[Path, str]:
    """A clone of a bare origin, one commit behind it. Returns (clone, origin head)."""
    origin = tmp_path / f"{name}-origin.git"
    subprocess.run(["git", *_GIT_ID, "init", "-q", "--bare", "-b", "main", str(origin)],
                   check=True, capture_output=True)
    seed = tmp_path / f"{name}-seed"
    subprocess.run(["git", *_GIT_ID, "clone", "-q", str(origin), str(seed)],
                   check=True, capture_output=True)
    _git(seed, "checkout", "-q", "-b", "main")
    _commit(seed, "one.txt")
    _git(seed, "push", "-q", "origin", "main")
    clone = tmp_path / name
    subprocess.run(["git", *_GIT_ID, "clone", "-q", "-b", "main", str(origin), str(clone)],
                   check=True, capture_output=True)
    _commit(seed, "two.txt")
    _git(seed, "push", "-q", "origin", "main")
    return clone, _git(seed, "rev-parse", "HEAD")


def plant_lock(clone: Path, *, age_s: float) -> Path:
    lock = clone / ".git" / "index.lock"
    lock.write_bytes(b"")
    then = time.time() - age_s
    os.utime(lock, (then, then))
    return lock


@pytest.fixture
def no_git_running(monkeypatch):
    monkeypatch.setattr(worker, "_git_running_in", lambda checkout: False)


# -- browser-pull (the 2026-12-08 checkout) -----------------------------------

def test_stale_lock_is_removed_and_the_pull_retried(tmp_path, capsys, no_git_running):
    clone, origin_head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=2 * 3600)

    reasons = worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run)

    out = capsys.readouterr().out
    assert reasons == []
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head
    heal_lines = [ln for ln in out.splitlines() if "고아 index.lock 삭제" in ln]
    assert len(heal_lines) == 1 and heal_lines[0].startswith("browser-pull: ")
    assert "browser-pull: pulled" in out


def test_young_lock_is_left_alone(tmp_path, capsys, no_git_running):
    clone, origin_head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=5 * 60)

    reasons = worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run)

    assert reasons == ["browser-pull: ff-only pull 실패 (로컬 커밋?)"]
    assert lock.exists()
    assert _git(clone, "rev-parse", "HEAD") != origin_head
    assert "1시간 미만" in capsys.readouterr().out


def test_lock_with_git_running_is_left_alone(tmp_path, capsys, monkeypatch):
    clone, origin_head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=3 * 3600)
    seen = []
    monkeypatch.setattr(worker, "_git_running_in", lambda c: seen.append(c) or True)

    reasons = worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run)

    assert reasons == ["browser-pull: ff-only pull 실패 (로컬 커밋?)"]
    assert lock.exists()
    assert seen == [clone]
    assert "git이 돌고 있어 그대로 둠" in capsys.readouterr().out


def test_unknown_process_table_leaves_the_lock(tmp_path, capsys, monkeypatch):
    clone, _head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=3 * 3600)
    monkeypatch.setattr(worker, "_git_running_in", lambda c: None)

    assert worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run) != []
    assert lock.exists()
    assert "확인할 수 없어" in capsys.readouterr().out


def test_age_threshold_is_read_at_call_time(tmp_path, monkeypatch, no_git_running):
    clone, origin_head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=120)
    monkeypatch.setattr(worker, "STALE_INDEX_LOCK_AGE_S", 60)

    assert worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run) == []
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head


def test_real_process_scan_finds_no_git_in_a_quiet_tmp_repo(tmp_path, capsys):
    """The default _git_running_in (real /proc) on a repo nobody works in."""
    if not Path("/proc/self/cmdline").exists():
        pytest.skip("no /proc on this host")
    clone, origin_head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=2 * 3600)

    assert worker.pull_browser_checkout(browser_dir=clone, run=subprocess.run) == []
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head


# -- engine-pull and service-pull heal the same way ---------------------------

def test_engine_pull_heals_a_stale_lock(tmp_path, capsys, no_git_running):
    clone, origin_head = behind_clone(tmp_path, "engine")
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = plant_lock(clone, age_s=2 * 3600)

    assert worker.pull_engine_checkout(engine=clone, vault=vault, run=subprocess.run) == []
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head
    assert "engine-pull: 고아 index.lock 삭제" in capsys.readouterr().out


def test_service_pull_heals_a_stale_lock(tmp_path, capsys, no_git_running):
    clone, origin_head = behind_clone(tmp_path, "mailsorter")
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = plant_lock(clone, age_s=2 * 3600)

    reasons = worker.pull_service_checkouts(checkouts=[clone], vault=vault,
                                            run=subprocess.run, notify=lambda m: None)

    assert reasons == []
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head
    assert "service-pull: mailsorter: 고아 index.lock 삭제" in capsys.readouterr().out


# -- heal_stale_index_lock / _checkout_git_dir --------------------------------

def test_linked_worktree_lock_lives_in_its_own_git_dir(tmp_path, no_git_running):
    clone, _head = behind_clone(tmp_path)
    wt = tmp_path / "wt"
    _git(clone, "worktree", "add", "-q", "-b", "side", str(wt))
    gitdir = worker._checkout_git_dir(wt)
    assert gitdir is not None and gitdir.parent.name == "worktrees"
    lock = gitdir / "index.lock"
    lock.write_bytes(b"")
    os.utime(lock, (time.time() - 7200,) * 2)

    assert worker.heal_stale_index_lock(wt, label="t") is True
    assert not lock.exists()


def test_no_lock_is_a_quiet_false(tmp_path, capsys):
    clone, _head = behind_clone(tmp_path)
    assert worker.heal_stale_index_lock(clone, label="t") is False
    assert capsys.readouterr().out == ""


# -- _git_running_in over a /proc-shaped tree ---------------------------------

def _proc(root: Path, pid: int, argv: list[str], cwd: Path | None) -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    if cwd is not None:
        (d / "cwd").symlink_to(cwd)


def test_git_running_in_by_cwd_by_dash_c_and_not_others(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "self").mkdir()                      # non-numeric entries are ignored
    monkeypatch.setattr(worker, "PROC_DIR", proc)

    _proc(proc, 10, ["/usr/bin/python3", "-m", "x"], repo)          # not git
    _proc(proc, 11, ["git", "status"], other)                       # git elsewhere
    assert worker._git_running_in(repo) is False

    _proc(proc, 12, ["/usr/bin/git", "-C", str(repo), "pull"], other)
    assert worker._git_running_in(repo) is True


def test_git_running_in_by_cwd_inside(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    proc = tmp_path / "proc"
    _proc(proc, 20, ["git-remote-https", "origin"], repo / "sub")
    monkeypatch.setattr(worker, "PROC_DIR", proc)
    assert worker._git_running_in(repo) is True


def test_git_running_in_without_a_process_table_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "PROC_DIR", tmp_path / "absent")
    assert worker._git_running_in(tmp_path) is None


# -- the heal's lines follow the UI language (i18n `lock_heal.*`) -------------

def test_heal_lines_in_english_have_no_hangul(tmp_path, capsys, monkeypatch):
    import re

    monkeypatch.setenv("MACP_LANGUAGE", "en")
    clone, _head = behind_clone(tmp_path)
    lock = plant_lock(clone, age_s=600)                                  # young
    assert worker.heal_stale_index_lock(clone, label="x") is False
    plant_lock(clone, age_s=2 * 3600)
    monkeypatch.setattr(worker, "_git_running_in", lambda checkout: None)  # no /proc
    assert worker.heal_stale_index_lock(clone, label="x") is False
    monkeypatch.setattr(worker, "_git_running_in", lambda checkout: True)  # git busy
    assert worker.heal_stale_index_lock(clone, label="x") is False
    monkeypatch.setattr(worker, "_git_running_in", lambda checkout: False)
    assert worker.heal_stale_index_lock(clone, label="x") is True        # deleted
    assert not lock.exists()
    plant_lock(clone, age_s=2 * 3600)

    def boom(checkout):
        raise RuntimeError("probe broke")

    monkeypatch.setattr(worker, "_git_running_in", boom)
    assert worker.heal_stale_index_lock(clone, label="x") is False       # check failed

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5, lines
    assert all(ln.startswith("x: ") for ln in lines), lines
    assert "x: orphaned index.lock deleted (2.0 h old, no git running)" in lines[3]
    assert re.search(r"[가-힣]", "\n".join(lines)) is None, lines
