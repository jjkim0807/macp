"""Gate scripts resolve the repo root from the script's own location, not the cwd.

Before the fix, ``REPO="$(git rev-parse --show-toplevel)"`` made a run from another
git repo (e.g. the vault) bundle that repo and die with
``fatal: pathspec 'todo_system' did not match any files``.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[2]


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_export_engine_tree_ignores_cwd_repo(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _git("init", "-q", cwd=other)
    dest = tmp_path / "dest"
    proc = subprocess.run(
        ["bash", str(ENGINE / "scripts" / "export_engine_tree.sh"), str(dest)],
        cwd=other,
        capture_output=True,
        text=True,
        timeout=600,
    )
    out = proc.stdout + proc.stderr
    assert "did not match" not in out, out
    assert f"repo: {ENGINE}" in out, out
    assert (dest / "todo_system").is_dir(), out
