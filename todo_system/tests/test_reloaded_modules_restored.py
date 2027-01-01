"""A test that reloads a module must not leave new objects behind for later tests.

``_reloaded_modules_restored`` (todo_system/conftest.py) guarantees it. The two
identity checks hold at any position in a run; the last test gives them something to
catch whatever the order, by running them in a fresh pytest right after one reloading
test per module and per file.
"""

from __future__ import annotations

import inspect
import subprocess
import sys
from pathlib import Path

from todo_system import cli, daemonctl, usage_guard, worker
from todo_system.macp import config, deps
from todo_system.orchestrator import (
    beta_publish,
    discovery,
    followups,
    human,
    jobs,
    metrics,
    model_select,
    stages,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _functions_and_classes(module):
    return {name: obj for name, obj in vars(module).items()
            if inspect.isfunction(obj) or inspect.isclass(obj)}


# Every module some test reloads, as it was at collection: before any test ran.
_AT_COLLECTION = {
    module: _functions_and_classes(module)
    for module in (cli, daemonctl, usage_guard, worker, config, deps, beta_publish, discovery,
                   followups, human, jobs, metrics, model_select, stages)}

_PATHS = "todo_system/tests/test_paths.py"
_RELOADING_TESTS = (
    f"{_PATHS}::test_worker_root_env_redirects_module_and_derived_dirs",
    f"{_PATHS}::test_jobs_root_env_redirects_module_and_derived_dirs",
    f"{_PATHS}::test_metrics_root_env_redirects_module_and_derived_dirs",
    f"{_PATHS}::test_model_select_root_env_redirects_module_and_derived_dirs",
    f"{_PATHS}::test_deps_vault_root_env_redirects_module_and_derived_dirs",
    f"{_PATHS}::test_beta_publish_env_redirects_data_root_only_engine_immune",
    f"{_PATHS}::test_human_env_redirects_ledger_only_engine_immune",
    f"{_PATHS}::test_stages_env_redirects_runs_only_engine_immune",
    f"{_PATHS}::test_discovery_env_redirects_all_vault_data",
    f"{_PATHS}::test_followups_env_redirects_all_vault_data",
    "todo_system/tests/test_usage_guard.py::test_root_env_redirects_module_and_state_path",
    "todo_system/tests/test_cli_default_calendar_neutral.py::test_default_calendar_follows_env",
    "todo_system/tests/test_beta_publish.py::test_config_path_follows_macp_vault_root_and_is_read",
    "todo_system/tests/test_daemonctl.py::test_module_units_follow_label_prefix_at_import",
    "todo_system/tests/test_claude_accounts_cli.py::AccountCliTest::test_list_empty_profile",
    "todo_system/macp/tests/test_macp.py::MacpTest::test_resolve_outside_project",
    "todo_system/macp/tests/test_macp_cli.py::MacpCliTest::test_deps_empty_root",
)


def test_stages_seams_are_the_objects_conftest_captured(monkeypatch, real_vault_worktree):
    monkeypatch.undo()      # the guard's own wrappers off: this only compares identities
    assert stages.prepare_vault_branch is real_vault_worktree["prepare_vault_branch"]
    assert stages.remove_worktree is real_vault_worktree["remove_worktree"]


def test_reloaded_modules_keep_their_original_functions_and_classes(monkeypatch):
    monkeypatch.undo()
    replaced = [f"{module.__name__}.{name}"
                for module, original in _AT_COLLECTION.items()
                for name, obj in original.items() if vars(module).get(name) is not obj]
    assert replaced == []


def test_identities_hold_right_after_the_reloading_tests():
    here = Path(__file__).relative_to(_REPO_ROOT)
    checks = [f"{here}::{test.__name__}" for test in (
        test_stages_seams_are_the_objects_conftest_captured,
        test_reloaded_modules_keep_their_original_functions_and_classes)]
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *_RELOADING_TESTS, *checks],
        cwd=_REPO_ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]
    # The exact count, so a skipped reloading test cannot empty the run.
    assert f"{len(_RELOADING_TESTS) + len(checks)} passed" in proc.stdout, proc.stdout[-2000:]
