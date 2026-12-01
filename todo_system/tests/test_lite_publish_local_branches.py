"""``lite.Engine.publish_local_branches`` through its real push path.

The ``up`` order tests in ``test_lite.py`` / ``test_lite_up_output.py`` replace
this method with a recorder, so its body — ledger walk, path-remote check,
branch-presence checks, ``stages.checkpoint_push`` — never ran under test. Here
it runs for real against two throwaway git repositories under ``tmp_path``:

* a user repository with no remote of its own, named by a task's ``repo:`` as a
  local path, and
* the worker's shared clone of it (``repos.local_path`` under
  ``MACP_WORKER_ROOT``), whose ``origin`` is that path.

A task parked ``awaiting_human`` whose ``worker/<slug>`` branch exists only in
the clone must come out with the same branch, at the same commit, in the user
repository. The three skip branches — a URL remote, a branch the user repository
already has, a clone without the branch — must push nothing and raise nothing.
No network, no real vault, no real ``~/Worker``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from todo_system import lite
from todo_system.orchestrator.assignment import AWAITING_HUMAN, Assignment, Ledger

SLUG = "demo-task"
BRANCH = f"worker/{SLUG}"
IDENT = ("-c", "user.name=someone", "-c", "user.email=someone@example.invalid",
         "-c", "commit.gpgsign=false")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *IDENT, *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def _ref(repo: Path, branch: str = BRANCH) -> str | None:
    r = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                       cwd=repo, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """vault + user repo + the worker's shared clone, all under tmp_path."""
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(var, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("MACP_WORKER_ROOT", str(work))

    user = tmp_path / "projects" / "demo-repo"
    user.mkdir(parents=True)
    _git(user, "init", "-q", "-b", "main")
    _commit(user, "README.md", "# demo\n")

    clone = work / "demo-repo"
    _git(tmp_path, "clone", "-q", str(user), str(clone))

    vault = tmp_path / "vault"
    (vault / "Todo" / "items").mkdir(parents=True)
    return vault, user, clone


def _task(vault: Path, repo: str, state: str = AWAITING_HUMAN) -> None:
    (vault / "Todo" / "items" / f"{SLUG}.md").write_text(
        f'---\ntags:\n  - todo\nstatus: open\nrepo: "{repo}"\n---\n\n# demo\n',
        encoding="utf-8")
    Ledger(vault / "Worker" / "assignments").save(
        Assignment(task_id=SLUG, agent_id="worker", corr_id="c1", state=state))


def _clone_branch(clone: Path) -> str:
    _git(clone, "checkout", "-q", "-b", BRANCH)
    sha = _commit(clone, "result.txt", "worker output\n")
    _git(clone, "checkout", "-q", "main")
    return sha


def test_branch_only_in_the_clone_is_pushed_into_the_user_repo(setup, capsys):
    vault, user, clone = setup
    sha = _clone_branch(clone)
    _task(vault, str(user))
    assert _ref(user) is None

    lite.Engine(vault).publish_local_branches()

    assert _ref(user) == sha
    assert _ref(user, "main") == _ref(clone, "main")      # nothing else moved
    assert BRANCH in capsys.readouterr().out


def test_url_remote_task_is_skipped(setup, capsys):
    vault, user, clone = setup
    _clone_branch(clone)
    # Same checkout name, so the clone this URL resolves to is the one holding
    # the branch: only the URL check stands between it and a push.
    _task(vault, "https://example.invalid/demo/demo-repo.git")

    lite.Engine(vault).publish_local_branches()

    assert _ref(user) is None
    assert capsys.readouterr().out == ""


def test_branch_already_in_the_user_repo_is_left_alone(setup, capsys):
    vault, user, clone = setup
    _git(user, "branch", BRANCH)
    before = _ref(user)
    clone_sha = _clone_branch(clone)
    assert clone_sha != before
    _task(vault, str(user))

    lite.Engine(vault).publish_local_branches()

    assert _ref(user) == before
    assert capsys.readouterr().out == ""


def test_clone_without_the_branch_pushes_nothing(setup, capsys):
    vault, user, clone = setup
    _task(vault, str(user))
    assert _ref(clone) is None

    lite.Engine(vault).publish_local_branches()

    assert _ref(user) is None
    assert capsys.readouterr().out == ""


def test_task_not_awaiting_human_is_skipped(setup, capsys):
    vault, user, clone = setup
    _clone_branch(clone)
    _task(vault, str(user), state="dispatched")

    lite.Engine(vault).publish_local_branches()

    assert _ref(user) is None
    assert capsys.readouterr().out == ""
