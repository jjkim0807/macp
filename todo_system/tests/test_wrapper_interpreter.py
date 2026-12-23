"""The space-free PATH wrappers must run the ENGINE checkout, not the vault venv.

Since the public split the vault holds no todo_system/; its .venv carries a pinned,
older engine. 2026-10-25: `macp-emulator` from a vault cwd failed with "No module
named todo_system.orchestrator.emulator_cli" because the wrapper still used
PYTHONPATH=<vault> + <vault>/.venv/bin/python.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WRAPPERS = ["macp", "macp-sms", "macp-remote-gate", "macp-emulator", "macp-anthropic-usage",
            "macp-recall", "macp-applog"]


def _fake_python(path: Path, tag: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/usr/bin/env bash\necho "{tag} PYTHONPATH=$PYTHONPATH VAULT=$MACP_VAULT_ROOT ARGS=$*"\n')
    path.chmod(0o755)


@pytest.mark.parametrize("name", WRAPPERS)
def test_engine_checkout_is_preferred(tmp_path, name):
    engine = tmp_path / "engine"
    (engine / "todo_system").mkdir(parents=True)
    _fake_python(engine / ".venv" / "bin" / "python", "ENGINE")
    vault = tmp_path / "vault"
    _fake_python(vault / ".venv" / "bin" / "python", "VAULT")
    env = {k: v for k, v in os.environ.items() if k not in ("MACP_VAULT_ROOT", "MACP_REPO")}
    env.update(MACP_ENGINE_ROOT=str(engine), MACP_REPO=str(vault))
    out = subprocess.run(["bash", str(ROOT / "scripts" / name), "x"], env=env,
                         capture_output=True, text=True, cwd=tmp_path).stdout
    assert out.startswith("ENGINE "), out
    assert f"PYTHONPATH={engine}" in out
    assert f"VAULT={vault}" in out          # vault stays resolvable for the module


@pytest.mark.parametrize("name", WRAPPERS)
def test_falls_back_to_vault_venv_without_engine_checkout(tmp_path, name):
    vault = tmp_path / "vault"
    _fake_python(vault / ".venv" / "bin" / "python", "VAULT")
    env = {k: v for k, v in os.environ.items() if k not in ("MACP_VAULT_ROOT", "MACP_REPO")}
    env.update(MACP_ENGINE_ROOT=str(tmp_path / "no-engine"), MACP_REPO=str(vault))
    out = subprocess.run(["bash", str(ROOT / "scripts" / name), "x"], env=env,
                         capture_output=True, text=True, cwd=tmp_path).stdout
    assert out.startswith("VAULT "), out
    assert f"PYTHONPATH={vault}" in out


# --- the caller's directory never supplies the engine --------------------------------
# `python -m` looks in the current directory before PYTHONPATH. A worker that edits the
# engine stands in a checkout of it, so without -P the wrapper ran that branch's code,
# or ended with "No module named todo_system.recall" when the branch predates the module.

# What each wrapper runs, as a path in the package.
MODULES = {
    "macp": "macp/__main__.py",
    "macp-sms": "sms.py",
    "macp-remote-gate": "orchestrator/remote_gate.py",
    "macp-emulator": "orchestrator/emulator_cli.py",
    "macp-anthropic-usage": "anthropic_usage.py",
    "macp-recall": "recall.py",
    "macp-applog": "applog.py",
}
ARGS = ["a b", "--k", ""]


def _fake_engine(root: Path, tag: str, module: str | None) -> Path:
    """A `todo_system/` at ``root`` whose ``module`` says ``tag``; None: it lacks it."""
    package = root / "todo_system"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    if module:
        path = package / module
        path.parent.mkdir(exist_ok=True)
        (path.parent / "__init__.py").write_text("")
        path.write_text("import json, os, sys\n"
                        f"print(json.dumps([{tag!r}, os.getcwd(), sys.argv[1:]]))\n"
                        "sys.exit(7)\n")
    return root


def _real_python(path: Path, before: str = "") -> None:
    """An interpreter at ``path`` that is this one, after the shell lines ``before``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/usr/bin/env bash\n{before}exec "{sys.executable}" "$@"\n')
    path.chmod(0o755)


def _call(name: str, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items()
            if k not in ("MACP_VAULT_ROOT", "MACP_REPO", "PYTHONPATH", "PYTHONSAFEPATH")}
    return subprocess.run(["bash", str(ROOT / "scripts" / name), *ARGS],
                          env={**base, **env}, capture_output=True, text=True, cwd=cwd)


def test_every_wrapper_of_an_engine_module_is_covered_here():
    found = set()
    for path in (ROOT / "scripts").glob("macp*"):
        code = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                if not ln.lstrip().startswith("#")]
        if path.suffix != ".py" and any("-m todo_system." in ln for ln in code):
            found.add(path.name)
    assert found == set(WRAPPERS) == set(MODULES)


@pytest.mark.parametrize("stale_has_module", [True, False])
@pytest.mark.parametrize("name", WRAPPERS)
def test_an_engine_in_the_cwd_is_not_the_one_that_runs(tmp_path, name, stale_has_module):
    module = MODULES[name]
    engine = _fake_engine(tmp_path / "engine", "ENGINE", module)
    _real_python(engine / ".venv" / "bin" / "python")
    cwd = _fake_engine(tmp_path / "old", "STALE", module if stale_has_module else None)

    done = _call(name, cwd, MACP_ENGINE_ROOT=str(engine), MACP_REPO=str(tmp_path / "vault"))

    # the engine's module, in the caller's directory, with its arguments and exit code
    assert done.returncode == 7, done.stderr
    assert json.loads(done.stdout) == ["ENGINE", str(cwd), ARGS]


@pytest.mark.parametrize("name", WRAPPERS)
def test_the_vault_venv_fallback_skips_the_cwd_too(tmp_path, name):
    installed = _fake_engine(tmp_path / "site", "INSTALLED", MODULES[name])
    vault = tmp_path / "vault"
    _real_python(vault / ".venv" / "bin" / "python",
                 f'export PYTHONPATH="$PYTHONPATH:{installed}"\n')
    cwd = _fake_engine(tmp_path / "old", "STALE", MODULES[name])

    done = _call(name, cwd, MACP_ENGINE_ROOT=str(tmp_path / "none"), MACP_REPO=str(vault))

    assert done.returncode == 7, done.stderr
    assert json.loads(done.stdout) == ["INSTALLED", str(cwd), ARGS]


@pytest.mark.parametrize("name", WRAPPERS)
def test_a_fallback_python_older_than_3_11_still_runs(tmp_path, name):
    """Such a python does not know -P and exits 2 on it."""
    vault = _fake_engine(tmp_path / "vault", "VAULT", MODULES[name])
    _real_python(tmp_path / "bin" / "python3",
                 'if [ "$1" = -P ]; then echo "Unknown option: -P" >&2; exit 2; fi\n')
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()

    done = _call(name, cwd, MACP_ENGINE_ROOT=str(tmp_path / "none"), MACP_REPO=str(vault),
                 PATH=f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")

    assert (done.returncode, done.stderr) == (7, "")
    assert json.loads(done.stdout) == ["VAULT", str(cwd), ARGS]
