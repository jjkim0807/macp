"""``cli new`` must refuse slugs that would escape ``Todo/items/``.

Runs the real command in a subprocess against a throwaway copy of
``vault-template`` so nothing touches the live vault.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture()
def vault(tmp_path):
    root = tmp_path / "vault"
    shutil.copytree(REPO / "vault-template", root)
    return root


def run_new(root: Path, slug: str):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MACP_", "USAGE_GUARD_"))}
    env["MACP_VAULT_ROOT"] = str(root)
    return subprocess.run(
        [sys.executable, "-m", "todo_system.cli", "new", slug, "--template", "work"],
        cwd=REPO, env=env, capture_output=True, text=True,
    )


def all_files(root: Path):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("slug", ["../escape", "a/b", "Bad Slug", ".hidden", "", "a..b"])
def test_bad_slug_rejected(vault, slug):
    before = all_files(vault)
    r = run_new(vault, slug)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "invalid slug" in r.stdout
    assert all_files(vault) == before
    assert not (vault / "Todo" / "escape.md").exists()


@pytest.mark.parametrize("slug", ["ok-slug-1", "review-x-20260624T0801"])
def test_good_slug_created(vault, slug):
    r = run_new(vault, slug)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (vault / "Todo" / "items" / f"{slug}.md").is_file()
