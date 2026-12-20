"""`validate` names an unknown `status` and an unreadable `not_before` / `due`.

All three fail silently at runtime: a typo'd status (`opne`) is neither open nor
closed, so the dispatcher and NOW/FOCUS skip the task without a word; an
unreadable `not_before` (`tomorrow`) parses to None, which `not_before.py`
treats as "no gate", so a deferred task runs at once; an unreadable `due`
(`next friday`) is dropped by every `date.fromisoformat` reader. Validation
warns about each; the runtime rules themselves are left untouched.
"""
from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from todo_system import task_validate as TV
from todo_system.not_before import parse_not_before
from todo_system.orchestrator import statuses

REPO = Path(__file__).resolve().parents[2]
VAULT_TEMPLATE = REPO / "vault-template"


def _issues(fm, field):
    return [i for i in TV.validate_frontmatter(fm) if i.field == field]


# --- status -----------------------------------------------------------------

def test_unknown_status_warns_with_field_and_value():
    issues = _issues({"status": "opne"}, "status")
    assert len(issues) == 1
    assert issues[0].level == TV.WARN
    assert "'opne'" in issues[0].message
    assert "open" in issues[0].message and "done" in issues[0].message


# Every value the engine, its templates and the live vault actually write.
@pytest.mark.parametrize("value", ["open", "done", "cancelled", "canceled", "waiting",
                                   "blocked", "Open", " done ", "DONE"])
def test_known_status_is_quiet(value):
    assert _issues({"status": value}, "status") == []


@pytest.mark.parametrize("fm", [{}, {"status": ""}, {"status": None}])
def test_absent_or_empty_status_is_quiet(fm):
    assert _issues(fm, "status") == []


def test_known_set_reuses_engine_definitions():
    assert statuses.CLOSED_STATUSES <= statuses.KNOWN_STATUSES
    assert statuses.OPEN_STATUSES <= statuses.KNOWN_STATUSES
    from todo_system.orchestrator import discovery

    assert discovery.ACTIVE_STATUSES == statuses.OPEN_STATUSES


def test_inline_comment_status_is_reported_once_as_the_comment_error():
    issues = _issues({"status": "open # open | done"}, "status")
    assert [i.level for i in issues] == [TV.ERROR]
    assert "inline comment" in issues[0].message


# --- not_before -------------------------------------------------------------

@pytest.mark.parametrize("value", ["tomorrow", "2026/12/20", "next week"])
def test_unreadable_not_before_warns(value):
    assert parse_not_before(value) is None  # the runtime reads it as "no gate"
    issues = _issues({"not_before": value}, "not_before")
    assert len(issues) == 1
    assert issues[0].level == TV.WARN
    assert repr(value) in issues[0].message
    assert "YYYY-MM-DD" in issues[0].message


@pytest.mark.parametrize("value", ["", "-", None, "2026-12-20", "2026-12-20 18:00",
                                   "2026-12-20T18:00:00", "2026-12-20T18:00+09:00",
                                   "2026-12-20 (after exam)", dt.date(2026, 12, 20)])
def test_readable_or_absent_not_before_is_quiet(value):
    assert _issues({"not_before": value}, "not_before") == []


def test_not_before_parser_stays_fail_open():
    assert parse_not_before("tomorrow") is None


# --- due --------------------------------------------------------------------

@pytest.mark.parametrize("value", ["next friday", "2026/12/20", "12-20", "2026-12-20 18:00"])
def test_unreadable_due_warns(value):
    issues = _issues({"due": value}, "due")
    assert len(issues) == 1
    assert issues[0].level == TV.WARN
    assert repr(value) in issues[0].message
    assert "YYYY-MM-DD" in issues[0].message


@pytest.mark.parametrize("value", ["", "-", None, "2026-12-20", "20261220",
                                   dt.date(2026, 12, 20)])
def test_readable_or_absent_due_is_quiet(value):
    assert _issues({"due": value}, "due") == []


def test_inline_comment_due_is_reported_once_as_the_comment_error():
    issues = _issues({"due": "2026-12-20 # deadline"}, "due")
    assert [i.level for i in issues] == [TV.ERROR]


def test_new_checks_never_raise_an_error():
    issues = TV.validate_frontmatter({"status": "opne", "not_before": "tomorrow",
                                      "due": "next friday"})
    assert {i.field for i in issues} >= {"status", "not_before", "due"}
    assert not [i for i in issues if i.level == TV.ERROR]


# --- validate_dir -----------------------------------------------------------

_TASK = """---
tags:
  - todo
status: {status}
due: {due}
not_before: {not_before}
outcome: "o"
next_action: "n"
if_then: "i"
---

# t
"""


def _write(items: Path, slug: str, *, status: str = "open", due: str = '"-"',
           not_before: str = '"-"') -> None:
    (items / f"{slug}.md").write_text(
        _TASK.format(status=status, due=due, not_before=not_before), encoding="utf-8")


def test_validate_dir_checks_unknown_status_and_still_skips_closed(tmp_path):
    items = tmp_path / "items"
    items.mkdir()
    _write(items, "typo", status="opne")
    _write(items, "done-bad-due", status="done", due='"next friday"')
    _write(items, "cancelled-bad-due", status="cancelled", due='"next friday"')
    _write(items, "waiting-bad-due", status="waiting", due='"next friday"')
    _write(items, "open-bad-nb", not_before='"tomorrow"')
    _write(items, "clean")

    found = TV.validate_dir(items)
    assert set(found) == {"typo", "open-bad-nb"}
    assert [i.field for i in found["typo"]] == ["status"]
    assert [i.field for i in found["open-bad-nb"]] == ["not_before"]

    everything = TV.validate_dir(items, only_open=False)
    assert {"done-bad-due", "cancelled-bad-due", "waiting-bad-due"} <= set(everything)


# --- wiring: the real CLI on a copy of vault-template ----------------------

def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    shutil.copytree(VAULT_TEMPLATE, vault)
    return vault


def _validate(vault: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "MACP_VAULT_ROOT": str(vault)}
    return subprocess.run([sys.executable, "-m", "todo_system.cli", "validate", *args],
                          capture_output=True, text=True, cwd=str(REPO), env=env)


def test_cli_validate_reports_status_typo_and_bad_dates(tmp_path):
    vault = _vault(tmp_path)
    items = vault / "Todo" / "items"
    _write(items, "c-status-typo", status="opne")
    _write(items, "c-bad-dates", not_before='"2026/12/20"', due='"next friday"')
    _write(items, "c-closed", status="done", due='"next friday"')

    single = _validate(vault, "c-status-typo")
    assert single.returncode == 0, single.stderr  # WARN only
    assert "[warn] c-status-typo: status — unrecognised value 'opne'" in single.stdout
    assert "0 error(s)" in single.stdout

    every = _validate(vault)
    assert every.returncode == 0, every.stderr
    out = every.stdout
    assert "[warn] c-status-typo: status — " in out  # no longer skipped by only_open
    assert "[warn] c-bad-dates: not_before — unreadable value '2026/12/20'" in out
    assert "[warn] c-bad-dates: due — unreadable value 'next friday'" in out
    assert "c-closed" not in out


# -- not_before whose time tail is dropped (read as 00:00 that day) -----------

@pytest.mark.parametrize("value", [
    "2026-12-20 24:00",
    "2026-12-20 9am",
    "2026-12-20 18:00 KST",
    "2026-12-20 1800",
])
def test_not_before_dropped_time_tail_warns(value):
    issues = _issues({"not_before": value}, "not_before")
    assert len(issues) == 1
    msg = issues[0].message
    assert "00:00" in msg and "YYYY-MM-DD HH:MM" in msg
    assert not any("\uac00" <= ch <= "\ud7a3" for ch in msg)


@pytest.mark.parametrize("value", [
    "2026-10-12 (after exam)",
    "2026-12-20",
    "2026-12-20 18:00",
    "2026-12-20T18:00:00+09:00",
    "2026-12-20T09:00:00Z",
    dt.date(2026, 12, 20),
    "-",
])
def test_not_before_without_dropped_time_is_quiet(value):
    assert _issues({"not_before": value}, "not_before") == []


def test_unreadable_not_before_still_gets_the_original_warning_only():
    issues = _issues({"not_before": "tomorrow"}, "not_before")
    assert len(issues) == 1
    assert "no deferral" in issues[0].message
