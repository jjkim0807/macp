"""Wiring: the ExecStopPost= line gen_units writes really records the unit's run.

Part tests (scripts/systemd/test_gen_units.py) pin the line's text; this runs
it. The planner / todo-sync unit is rendered by the REAL ``gen_units.build``
in installed mode with this interpreter (the mode the host runs), the
``ExecStopPost=`` command is taken out of the unit text, ``%N`` is replaced by
the unit name the way systemd does, the unit's own ``Environment=`` pairs plus
the variables systemd sets for ExecStopPost= (``SERVICE_RESULT``,
``EXIT_CODE``, ``EXIT_STATUS``) are put in the environment, and the command
runs as a subprocess from the unit's ``WorkingDirectory`` — a throwaway vault.

  ① a failed run → ``Worker/_state/unit-health/<unit>.json`` says failed,
    a successful one → ok;
  ② three failed planner runs → the existing consecutive-failure page
    (``unit_health.check``, untouched thresholds and 6 h cooldown) names
    macp-planner, once;
  ③ macp-maintenance: the tick already records itself, so the same line on
    its unit would count one failed tick twice — which is why gen_units
    leaves it off that unit.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from todo_system import unit_health, worker
from todo_system.tests import test_maintenance_unit_health as _tmu
from todo_system.tests.test_stale_index_lock import plant_lock

REPO = Path(__file__).resolve().parents[2]
GEN_UNITS = REPO / "scripts" / "systemd" / "gen_units.py"
SYSTEMD_VARS = ("SERVICE_RESULT", "EXIT_CODE", "EXIT_STATUS")

# A real maintenance tick (only browser-pull live) — reused for ③.
tick = _tmu.tick


def _load_gen_units(vault: Path, home: Path):
    """gen_units reads VAULT/HOME at import: load it fresh against the tmp vault."""
    env = {"MACP_VAULT_ROOT": str(vault), "HOME": str(home),
           "MACP_ENGINE_ROOT": str(REPO)}
    with mock.patch.dict(os.environ, env):
        for key in ("MAESTRO_VAULT_DIR", "MACP_ENGINE_PYTHON", "MACP_CALENDAR_ID",
                    "MACP_LABEL_PREFIX"):
            os.environ.pop(key, None)
        spec = importlib.util.spec_from_file_location("gen_units_wiring", GEN_UNITS)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _directives(text: str, key: str) -> list[str]:
    return [ln[len(key) + 1:] for ln in text.splitlines() if ln.startswith(f"{key}=")]


def _run_stop_post(unit_text: str, unit: str, **systemd_vars: str) -> subprocess.CompletedProcess:
    """Run the unit's ExecStopPost= the way systemd would for ``unit``."""
    (cmd,) = _directives(unit_text, "ExecStopPost")
    assert cmd.startswith("-"), cmd          # a failed record never fails the unit
    argv = shlex.split(cmd[1:].replace("%N", unit))
    env = {k: v for k, v in os.environ.items() if k not in SYSTEMD_VARS}
    for pair in _directives(unit_text, "Environment"):
        key, _, value = pair.partition("=")
        env[key] = value
    env.update(systemd_vars)
    # -P keeps the cwd off sys.path; the installed engine is this checkout here.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO), env.get("PYTHONPATH", "")) if p)
    (cwd,) = _directives(unit_text, "WorkingDirectory")
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


def _state(vault: Path, unit: str) -> dict:
    path = vault / unit_health.STATE_DIR_REL / f"{unit}.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def units(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    mod = _load_gen_units(vault, tmp_path / "home")
    return vault, mod, mod.build(sys.executable)


FAILED = {"SERVICE_RESULT": "exit-code", "EXIT_CODE": "exited", "EXIT_STATUS": "1"}
SUCCESS = {"SERVICE_RESULT": "success", "EXIT_CODE": "exited", "EXIT_STATUS": "0"}


@pytest.mark.parametrize("unit", ["macp-planner", "macp-todo-sync"])
def test_generated_stop_post_records_failure_then_success(units, unit):
    vault, _mod, built = units
    text = built[f"{unit}.service"]

    proc = _run_stop_post(text, unit, **FAILED)
    assert proc.returncode == 0, proc.stderr
    state = _state(vault, unit)
    assert state["unit"] == unit
    assert state["last_ok"] is False
    assert state["consecutive_failures"] == 1
    assert state["last_error"] == "SERVICE_RESULT=exit-code exited=1"

    proc = _run_stop_post(text, unit, **SUCCESS)
    assert proc.returncode == 0, proc.stderr
    state = _state(vault, unit)
    assert state["last_ok"] is True
    assert state["consecutive_failures"] == 0
    # The success after a streak prints one recovery line (into the unit's log).
    assert unit in proc.stdout


def test_planner_streak_reaches_the_existing_page_once(units):
    vault, _mod, built = units
    text = built["macp-planner.service"]
    for _ in range(unit_health.ALERT_AFTER_FAILURES):
        proc = _run_stop_post(text, "macp-planner", SERVICE_RESULT="timeout",
                              EXIT_CODE="killed", EXIT_STATUS="TERM")
        assert proc.returncode == 0, proc.stderr
    assert _state(vault, "macp-planner")["consecutive_failures"] == 3

    pages: list[str] = []
    state_dir = vault / unit_health.STATE_DIR_REL
    now = _state(vault, "macp-planner")["last_ts"] + 1
    msg = unit_health.check(state_dir=state_dir, notify=pages.append, now=now)
    assert msg is not None and pages == [msg]
    assert "macp-planner" in msg.splitlines()[0]
    assert "SERVICE_RESULT=timeout killed=TERM" in msg
    # The existing 6 h cooldown still holds: a 4th failure an hour later, no page.
    _run_stop_post(text, "macp-planner", **FAILED)
    assert unit_health.check(state_dir=state_dir, notify=pages.append, now=now + 3600) is None
    assert len(pages) == 1


def test_maintenance_would_double_count_so_it_gets_no_stop_post(tick, tmp_path, capsys):
    """One failed REAL maintenance tick records itself once; the same ExecStopPost
    line on its unit would make it two. Hence gen_units leaves maintenance off."""
    clone, _origin_head, _pages, _clock = tick
    plant_lock(clone, age_s=60)              # young lock: browser-pull fails, rc 1
    assert worker.cmd_maintenance() == 1
    capsys.readouterr()
    vault = worker.UNIT_HEALTH_DIR.parents[len(unit_health.STATE_DIR_REL.parts) - 1]
    # The suite's redirected vault (conftest), shaped like a real one.
    assert vault / unit_health.STATE_DIR_REL == worker.UNIT_HEALTH_DIR
    assert _state(vault, worker.MAINTENANCE_UNIT)["consecutive_failures"] == 1

    mod = _load_gen_units(vault, tmp_path / "home")
    built = mod.build(sys.executable)
    maint = built["macp-maintenance.service"]
    assert _directives(maint, "ExecStopPost") == []
    # %N of macp-maintenance.service is the very name the tick records under.
    assert "macp-maintenance.service".removesuffix(".service") == worker.MAINTENANCE_UNIT

    # What the line would do if it were there: the same failed tick, counted again.
    would_be = maint + mod.unit_health_stop_post(f"{sys.executable} -P") + "\n"
    proc = _run_stop_post(would_be, worker.MAINTENANCE_UNIT, **FAILED)
    assert proc.returncode == 0, proc.stderr
    assert _state(vault, worker.MAINTENANCE_UNIT)["consecutive_failures"] == 2
