"""The pre-Slack notification names are gone (old-name removal 2026-12-15).

The old entry points were thin shims for one release so external callers
(mailroom, ai-stock-trading, vault ops/) could move first. They have moved;
this pins that the shims, the old env fallbacks and the old policy-key
fallback stay deleted, and that the routing state lives in its own
self-ignoring directory.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import todo_system.notify_format as notify_format

ROOT = Path(__file__).resolve().parents[2]
# Built from parts so this file is not itself a hit for the old-name grep.
_OLD = "ka" + "kao"


def test_old_entry_points_are_deleted():
    assert not (ROOT / "scripts" / f"{_OLD}_send.sh").exists()
    assert not (ROOT / "scripts" / f"notify_{_OLD}.sh").exists()
    assert not (ROOT / "todo_system" / f"{_OLD}_format.py").exists()
    assert importlib.util.find_spec(f"todo_system.{_OLD}_format") is None


def test_no_old_name_left_in_engine_code():
    """`git grep -i` over code, tests, prompts and the vault template finds no
    old channel name (docs may keep their history sections)."""
    r = subprocess.run(
        ["git", "-C", str(ROOT), "grep", "-il", _OLD, "--",
         "*.py", "*.sh", "*.yaml", "*.toml", "todo_system/prompts", "vault-template"],
        capture_output=True, text=True)
    assert r.returncode in (0, 1), r.stderr
    assert r.stdout == "", r.stdout


def test_bare_engine_tree_is_recognised(tmp_path):
    (tmp_path / "todo_system").mkdir()
    (tmp_path / "todo_system" / "notify_format.py").write_text("# engine\n", encoding="utf-8")
    assert notify_format._is_bare_engine_tree(tmp_path)
    (tmp_path / ".macp").mkdir()
    (tmp_path / ".macp" / "config.toml").write_text("", encoding="utf-8")
    assert not notify_format._is_bare_engine_tree(tmp_path)


def test_state_dir_is_self_ignoring(tmp_path):
    d = notify_format.state_dir(tmp_path)
    assert d == tmp_path / "logs" / "notify"
    assert (d / ".gitignore").read_text(encoding="utf-8") == "*\n"
    # idempotent, and never clobbers an existing ignore file
    (d / ".gitignore").write_text("*\n# kept\n", encoding="utf-8")
    assert notify_format.state_dir(tmp_path) == d
    assert (d / ".gitignore").read_text(encoding="utf-8") == "*\n# kept\n"


def test_route_writes_state_under_notify_dir_untracked(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setenv("NOTIFY_VAULT_DIR", str(tmp_path))
    verdict, final = notify_format.route("fyi", level="digest", now=1_700_000_000.0)
    assert (verdict, final) == ("digest", None)
    assert (tmp_path / "logs" / "notify" / "digest.jsonl").is_file()
    st = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain", "-uall"],
                        capture_output=True, text=True, check=True)
    assert st.stdout == ""
