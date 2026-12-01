"""`repo:` that is neither a hosted remote nor a git checkout gets a WARN.

The runner splits `repo:` on `stages.is_url_remote` alone, so a bare name such
as `repo: example-repo` is silently read as a local path — the task runs with
"local origin, no PR". Validation flags the authoring mistake; the runtime rule
itself is left untouched.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from todo_system import task_validate as TV

REPO = Path(__file__).resolve().parents[2]


def _repo_issues(fm):
    return [i for i in TV.validate_frontmatter(fm) if i.field == "repo"]


def _checkout(tmp_path: Path, name: str = "checkout") -> Path:
    path = tmp_path / name
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


@pytest.mark.parametrize("value", ["example-repo", "local:~/example-repo",
                                   "/nonexistent/example-repo", "owner/example-repo"])
def test_non_url_non_checkout_repo_warns(value):
    issues = _repo_issues({"status": "open", "worker_mode": "auto", "repo": value})
    assert len(issues) == 1
    assert issues[0].level == TV.WARN
    msg = issues[0].message
    assert repr(value) in msg
    assert "local path" in msg and "PR" in msg  # what goes wrong
    assert "clone URL" in msg and "absolute path" in msg  # how to fix


def test_directory_without_git_warns(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert [i.level for i in _repo_issues({"status": "open", "repo": str(plain)})] == [TV.WARN]


def test_missing_status_counts_as_open():
    assert len(_repo_issues({"repo": "example-repo"})) == 1


def test_warning_never_becomes_an_error():
    issues = TV.validate_frontmatter({"status": "open", "worker_mode": "auto",
                                      "repo": "example-repo", "touches": ["src/**"]})
    assert [i.level for i in issues if i.field == "repo"] == [TV.WARN]
    assert not [i for i in issues if i.level == TV.ERROR]


@pytest.mark.parametrize("value", ["https://example.test/owner/example-repo.git",
                                   "git@example.test:owner/example-repo.git",
                                   "ssh://git@example.test/owner/example-repo.git"])
def test_url_repo_is_quiet(value):
    assert _repo_issues({"status": "open", "repo": value}) == []


def test_real_checkout_absolute_path_is_quiet(tmp_path):
    checkout = _checkout(tmp_path)
    assert _repo_issues({"status": "open", "repo": str(checkout)}) == []
    assert _repo_issues({"status": "open", "repo": f"  {checkout}  "}) == []


def test_tilde_checkout_path_is_expanded(tmp_path, monkeypatch):
    _checkout(tmp_path, "home-checkout")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert _repo_issues({"status": "open", "repo": "~/home-checkout"}) == []
    assert len(_repo_issues({"status": "open", "repo": "~/not-there"})) == 1


@pytest.mark.parametrize("fm", [{"status": "open"},
                                {"status": "open", "repo": ""},
                                {"status": "open", "repo": "   "}])
def test_vault_task_without_repo_is_quiet(fm):
    assert _repo_issues(fm) == []


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_closed_task_is_quiet(status):
    assert _repo_issues({"status": status, "repo": "example-repo"}) == []


def test_runtime_rule_still_reads_bare_name_as_local():
    """The check reports what the runner does; it must not change it."""
    from todo_system.orchestrator import stages

    assert not stages.is_url_remote("example-repo")


# --- the real entry point: `python -m todo_system.cli validate` ----------------

_TASK = """---
tags:
  - todo
status: {status}
due: "-"
worker_mode: auto
repo: "{repo}"
touches:
  - "src/**"
outcome: "o"
next_action: "n"
if_then: "i"
---

# t
"""


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    (vault / "Todo" / "items").mkdir(parents=True)
    return vault


def _write(vault: Path, slug: str, *, repo: str, status: str = "open") -> None:
    path = vault / "Todo" / "items" / f"{slug}.md"
    path.write_text(_TASK.format(repo=repo, status=status), encoding="utf-8")


def _validate(vault: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MACP_VAULT_ROOT": str(vault)}
    return subprocess.run([sys.executable, "-m", "todo_system.cli", "validate", *args],
                          capture_output=True, text=True, cwd=str(REPO), env=env)


def test_cli_validate_reports_the_warning_without_failing(tmp_path):
    vault = _vault(tmp_path)
    checkout = _checkout(tmp_path)
    _write(vault, "bare-name", repo="example-repo")
    _write(vault, "url-task", repo="https://example.test/owner/example-repo.git")
    _write(vault, "path-task", repo=str(checkout))
    _write(vault, "closed-bare-name", repo="example-repo", status="done")

    single = _validate(vault, "bare-name")
    assert single.returncode == 0, single.stderr  # WARN only: dispatch is not blocked
    assert "[warn] bare-name: repo — 'example-repo' is neither a hosted remote" in single.stdout
    assert "0 error(s)" in single.stdout

    every = _validate(vault)
    assert every.returncode == 0, every.stderr
    flagged = [line for line in every.stdout.splitlines() if ": repo — " in line]
    assert flagged == [line for line in flagged if line.startswith("[warn] bare-name:")]
    assert len(flagged) == 1

    for quiet in ("url-task", "path-task"):
        out = _validate(vault, quiet)
        assert out.returncode == 0, out.stderr
        assert "worker contract OK" in out.stdout
