"""Installed-wheel smoke for 13b: the daemon shell scripts run from site-packages.

Extends the 13a smoke (``test_installed_wheel_smoke_13a.py``) without touching
it. The wheel comes from the session-scoped ``installed_wheel`` in
``conftest.py`` (built once per pytest session, offline with ``UV_OFFLINE=1``),
everything under pytest's tmp dirs — the build goes to ``--out-dir``, the venv,
the vault and ``HOME`` are tmp, the real vault is never named.

What it pins, from site-packages, with ``python -P`` and ``PYTHONPATH`` /
``MACP_PYTHON`` scrubbed so nothing can quietly import this checkout:

* ``todo_system/_engine`` ships no ``pyproject.toml`` — the premise of the
  scripts' layout test — and the installed scripts carry the 13b branch.
* ``engine_script kakao_send.sh`` (the old-name shim) runs the shipped
  ``notify_send.sh`` from site-packages and delivers to Slack; with
  ``KAKAO_LEVEL=digest`` it reaches ``kakao_route.py``'s real router under
  ``MACP_PYTHON`` (queued, nothing sent) instead of its import-failure
  fail-open (sent anyway): before 13b the ``/usr/bin/python3`` call could not
  import ``todo_system`` from ``_engine``. The network is a local fake Slack
  endpoint.

The two script-running cases need zsh (the scripts are ``#!/bin/zsh``); the
build and layout cases have no skip, the leaf-12 stance. No literal from the
identifier gate's pattern may appear in this file: it sits inside the scanned
tree.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from todo_system.tests._notify_harness import SlackRecorder, write_slack_secret

REPO = Path(__file__).resolve().parents[2]
# Env that would point uv or the children back at this checkout / the live vault,
# or pre-decide the scripts' interpreter.
_SCRUB = (
    "PYTHONPATH",
    "PYTHONSAFEPATH",
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
    "MAESTRO_VAULT_DIR",
    "KAKAO_VAULT_DIR",
    "MACP_VAULT_ROOT",
    "MACP_PYTHON",
    "KAKAO_LEVEL",
    "KAKAO_EVENT_KEY",
    "KAKAO_PROFILE",
    "NOTIFY_LEVEL",
    "NOTIFY_EVENT_KEY",
    "NOTIFY_PROFILE",
    "MACP_REPO_SLUG",
)
_REPO_SLUG = "acme/smoke-13b"
_BRANCH = '[[ ! -f "$ENGINE_DIR/pyproject.toml" && -n "${MACP_PYTHON:-}" ]]'
_DAEMON_SCRIPTS = ("orchestrator_tick.sh", "brief.sh",
                   "notify_send.sh", "notify_brief.sh")
# old name -> the body it execs
_SHIMS = {"kakao_send.sh": "notify_send.sh", "notify_kakao.sh": "notify_brief.sh"}
_SAMPLE_TASK = """---
tags:
  - todo
  - infra
status: open
due: "-"
updated: 2026-10-08
outcome: "installed-wheel smoke 13b — daemon shell scripts from site-packages"
next_action: "none; fixture only"
if_then: "used only inside the throwaway vault"
estimate_p50: 5m
estimate_p90: 10m
review_cycle: "-"
---

# installed-wheel smoke 13b sample task

- [ ] exists so Todo/items is a real vault tree (5m)

## Progress Log

- 2026-10-08: created by test_installed_wheel_smoke_13b.py
"""
# Tripwire in $HOME/.local/bin: the old uv line would land here first.
_UV_TRIPWIRE = """#!/bin/sh
printf 'uv %s\\n' "$*" >> "$SMOKE_UV_LOG"
exit 97
"""

needs_zsh = pytest.mark.skipif(shutil.which("zsh") is None,
                               reason="the daemon scripts are #!/bin/zsh")
needs_system_python = pytest.mark.skipif(
    not Path("/usr/bin/python3").exists(),
    reason="the kakao scripts keep their stdlib helpers on /usr/bin/python3")


def _base_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _SCRUB}


def _child_env(vault: Path) -> dict[str, str]:
    env = _base_env()
    env["MACP_VAULT_ROOT"] = str(vault)
    env["SMOKE_REPO"] = str(REPO)
    return env


def _script_env(vault: Path, home: Path, *, extra_path: Path | None = None) -> dict[str, str]:
    """Env for a daemon script run: throwaway vault, tmp HOME (tripwire +
    migration check), the fakes' log paths, optionally a bin dir ahead of PATH."""
    env = _child_env(vault)
    env["HOME"] = str(home)
    env["SMOKE_UV_LOG"] = str(home / "uv-tripwire.log")
    env["PYTHONUTF8"] = "1"
    if extra_path is not None:
        env["PATH"] = f"{extra_path}{os.pathsep}{env['PATH']}"
    return env


def _run(args, *, cwd: Path, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(a) for a in args], cwd=str(cwd), env=env,
        capture_output=True, text=True, errors="replace", timeout=timeout,
    )


def _ok(proc: subprocess.CompletedProcess, what: str) -> subprocess.CompletedProcess:
    assert proc.returncode == 0, (
        f"{what}: rc={proc.returncode}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}")
    return proc


def _py(installed, vault: Path, cwd: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return _run([installed.venv / "bin" / "python", "-P", *args],
                cwd=cwd, env=_child_env(vault), timeout=timeout)


def _engine_script(installed, cwd: Path, env: dict[str, str], *args: str,
                   timeout: int = 180) -> subprocess.CompletedProcess:
    return _run([installed.venv / "bin" / "python", "-P", "-m", "todo_system.engine_script", *args],
                cwd=cwd, env=env, timeout=timeout)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture(scope="module")
def installed(installed_wheel):
    """The session's single wheel install (conftest ``installed_wheel``)."""
    return installed_wheel


@pytest.fixture(scope="module")
def slack():
    srv = SlackRecorder()
    yield srv
    srv.close()


@pytest.fixture(scope="module")
def vault(tmp_path_factory, slack) -> Path:
    """Throwaway vault: the isolation script's skeleton, the .macp marker with a
    repo_slug, a Slack secret pointing at the local fake endpoint. The scripts
    create logs/ and Worker/_state themselves."""
    root = tmp_path_factory.mktemp("smoke-vault-13b")
    for rel in ("Todo/items", "Memory/sessions", "Memory/episodes", "Notes",
                "Decisions", "Worker", ".macp", ".secrets"):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / ".macp" / "config.toml").write_text(f'repo_slug = "{_REPO_SLUG}"\n', encoding="utf-8")
    (root / "Todo" / "items" / "sample-installed-smoke-13b.md").write_text(
        _SAMPLE_TASK, encoding="utf-8")
    write_slack_secret(root, {"default": slack.url("default")})
    return root


@pytest.fixture(scope="module")
def empty_cwd(tmp_path_factory) -> Path:
    """Legs that must not depend on the cwd run from here: nothing above it is a vault."""
    return tmp_path_factory.mktemp("smoke-cwd-13b")


@pytest.fixture(scope="module")
def home(tmp_path_factory) -> Path:
    """Tmp HOME with the uv tripwire in ``.local/bin``."""
    root = tmp_path_factory.mktemp("smoke-home-13b")
    _write_exec(root / ".local" / "bin" / "uv", _UV_TRIPWIRE)
    return root


@pytest.fixture(scope="module")
def site_engine(installed, vault, empty_cwd) -> Path:
    """site-packages/todo_system/_engine of the installed wheel, from the child."""
    proc = _ok(_py(installed, vault, empty_cwd, "-c",
                   "from todo_system import paths; print(paths.engine_root())"),
               "engine_root probe")
    root = Path(proc.stdout.strip().splitlines()[-1])
    assert root.parts[-3:] == ("site-packages", "todo_system", "_engine"), root
    assert root.is_relative_to(installed.venv.resolve()), (root, installed.venv)
    return root


# --- the layout premise and the wheel's script bodies ----------------------------


def test_installed_engine_dir_is_not_a_project(site_engine):
    # The scripts' layout test: no pyproject beside an installed _engine.
    assert not (site_engine / "pyproject.toml").exists(), site_engine
    for name in _DAEMON_SCRIPTS:
        assert (site_engine / "scripts" / name).is_file(), name


def test_wheel_scripts_carry_the_installed_branch(site_engine):
    # `uv build` reads the working tree, so this pins what shipped, not the checkout.
    for name in _DAEMON_SCRIPTS:
        text = (site_engine / "scripts" / name).read_text(encoding="utf-8")
        assert text.count(_BRANCH) == 1, name
    for name, body in _SHIMS.items():
        text = (site_engine / "scripts" / name).read_text(encoding="utf-8")
        assert body in text and "MACP_PYTHON" not in text, name


# --- positive control: the shim runs the shipped body from site-packages ----------


@needs_zsh
@needs_system_python
def test_engine_script_runs_kakao_send_shim_from_site_packages(installed, vault, empty_cwd,
                                                               home, slack):
    env = _script_env(vault, home)
    before = len(slack.requests)
    proc = _engine_script(installed, empty_cwd, env, "kakao_send.sh", "smoke 13b")
    out = proc.stdout + proc.stderr
    print(f"--- engine_script kakao_send.sh rc={proc.returncode} ---\n{out}")
    assert proc.returncode == 0, f"rc={proc.returncode}\n{out}"
    assert "sent (slack)" in out, out
    assert slack.texts()[before:] == ["smoke 13b"], slack.requests


@needs_zsh
@needs_system_python
def test_engine_script_digest_routes_through_site_packages(installed, vault, empty_cwd,
                                                           home, slack):
    env = _script_env(vault, home)
    env["KAKAO_LEVEL"] = "digest"
    before = len(slack.requests)
    proc = _engine_script(installed, empty_cwd, env, "kakao_send.sh", "digest 13b")
    out = proc.stdout + proc.stderr
    print(f"--- engine_script kakao_send.sh (digest) rc={proc.returncode} ---\n{out}")
    assert proc.returncode == 0, f"rc={proc.returncode}\n{out}"
    # RED before 13b: kakao_route.py failed its import, printed SEND (fail-open)
    # and the memo went out. Routed for real, it is queued and nothing is sent.
    assert "route: QUEUED" in out, out
    assert len(slack.requests) == before
    queue = vault / "logs" / "kakao_digest.jsonl"
    assert queue.is_file(), sorted(p.name for p in (vault / "logs").iterdir())
    assert "digest 13b" in queue.read_text(encoding="utf-8")
