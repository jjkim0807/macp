"""todo_system.unit_health: the per-unit outcome state files and the page.

The convention is a directory of ``<unit>.json`` files; maintenance records
itself and runs ``check`` over the whole directory, so another unit (planner,
todo-sync) that records through the ``record`` CLI rides in the same page.
"""
from __future__ import annotations

import json

from todo_system import unit_health as uh

T0 = 1_800_000_000.0


class Pager:
    def __init__(self):
        self.sent: list[str] = []

    def __call__(self, msg: str) -> None:
        self.sent.append(msg)


def test_streak_counts_and_success_resets(tmp_path, capsys):
    for i in range(2):
        st = uh.record("macp-x", ok=False, failed_stages=["a"], last_error=f"a: boom {i}",
                       state_dir=tmp_path, now=T0 + i)
    assert st["consecutive_failures"] == 2
    assert st["first_fail_ts"] == T0
    assert st["last_error"] == "a: boom 1"

    st = uh.record("macp-x", ok=True, state_dir=tmp_path, now=T0 + 600)
    assert st["consecutive_failures"] == 0 and st["last_ok"] is True
    assert st["first_fail_ts"] is None and st["notified_ts"] == 0
    assert "macp-x 복구 — 2회 연속 실패 (10분)" in capsys.readouterr().out
    on_disk = json.loads((tmp_path / "macp-x.json").read_text(encoding="utf-8"))
    assert on_disk == st


def test_three_failures_page_once_then_cooldown(tmp_path):
    pager = Pager()
    for i in range(2):
        uh.record("macp-x", ok=False, failed_stages=["a"], last_error="e",
                  state_dir=tmp_path, now=T0 + i * 300)
        assert uh.check(state_dir=tmp_path, notify=pager, now=T0 + i * 300) is None
    uh.record("macp-x", ok=False, failed_stages=["a"], last_error="e",
              state_dir=tmp_path, now=T0 + 600)
    msg = uh.check(state_dir=tmp_path, notify=pager, now=T0 + 600)
    assert msg is not None and pager.sent == [msg]
    assert "macp-x" in msg and "3회 연속 실패" in msg and "단계 a" in msg

    # inside the 6 h window: no second page however long it keeps failing
    for i in range(1, 20):
        now = T0 + 600 + i * 300
        uh.record("macp-x", ok=False, failed_stages=["a"], state_dir=tmp_path, now=now)
        assert uh.check(state_dir=tmp_path, notify=pager, now=now) is None
    assert len(pager.sent) == 1

    # past the window: one more
    later = T0 + 600 + uh.ALERT_COOLDOWN_S
    uh.record("macp-x", ok=False, state_dir=tmp_path, now=later)
    assert uh.check(state_dir=tmp_path, notify=pager, now=later) is not None
    assert len(pager.sent) == 2


def test_one_hour_streak_pages_before_three_runs(tmp_path):
    """A 30-minute timer: two failed runs an hour apart are enough."""
    pager = Pager()
    uh.record("macp-planner", ok=False, state_dir=tmp_path, now=T0)
    uh.record("macp-planner", ok=False, state_dir=tmp_path, now=T0 + 3600)
    assert uh.check(state_dir=tmp_path, notify=pager, now=T0 + 3600) is not None


def test_recovered_unit_is_not_paged(tmp_path):
    pager = Pager()
    for i in range(5):
        uh.record("macp-x", ok=False, state_dir=tmp_path, now=T0 + i)
    uh.record("macp-x", ok=True, state_dir=tmp_path, now=T0 + 10)
    assert uh.check(state_dir=tmp_path, notify=pager, now=T0 + 10) is None
    assert pager.sent == []


def test_other_units_ride_in_the_same_page_via_the_cli(tmp_path):
    """planner/todo-sync record through the CLI; maintenance's check lists them."""
    pager = Pager()
    for i in range(3):
        assert uh.main(["record", "macp-planner", "--failed", "--stage", "plan",
                        "--error", "planner: argv too long", "--state-dir", str(tmp_path)]) == 0
        uh.record("macp-maintenance", ok=False, failed_stages=["browser-pull"],
                  last_error="browser-pull: ff-only pull 실패 (로컬 커밋?)", state_dir=tmp_path)
    msg = uh.check(state_dir=tmp_path, notify=pager)
    assert pager.sent == [msg]
    assert "macp-planner" in msg and "macp-maintenance" in msg
    assert "planner: argv too long" in msg and "browser-pull: ff-only pull 실패" in msg


def test_a_new_failing_unit_is_not_hidden_by_anothers_cooldown(tmp_path):
    pager = Pager()
    for i in range(3):
        uh.record("macp-a", ok=False, state_dir=tmp_path, now=T0 + i)
    assert uh.check(state_dir=tmp_path, notify=pager, now=T0 + 3) is not None
    for i in range(3):
        uh.record("macp-b", ok=False, state_dir=tmp_path, now=T0 + 100 + i)
    msg = uh.check(state_dir=tmp_path, notify=pager, now=T0 + 103)
    assert msg is not None and "macp-b" in msg
    assert len(pager.sent) == 2


def test_cli_from_systemd_exec_stop_post(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVICE_RESULT", "exit-code")
    monkeypatch.setenv("EXIT_CODE", "exited")
    monkeypatch.setenv("EXIT_STATUS", "1")
    assert uh.main(["record", "macp-todo-sync", "--state-dir", str(tmp_path)]) == 0
    st = json.loads((tmp_path / "macp-todo-sync.json").read_text(encoding="utf-8"))
    assert st["last_ok"] is False and st["consecutive_failures"] == 1
    assert st["last_error"] == "SERVICE_RESULT=exit-code exited=1"

    monkeypatch.setenv("SERVICE_RESULT", "success")
    assert uh.main(["record", "macp-todo-sync", "--state-dir", str(tmp_path)]) == 0
    st = json.loads((tmp_path / "macp-todo-sync.json").read_text(encoding="utf-8"))
    assert st["last_ok"] is True and st["consecutive_failures"] == 0


def test_garbage_state_files_are_ignored(tmp_path):
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "list.json").write_text("[1, 2]", encoding="utf-8")
    assert uh.check(state_dir=tmp_path, notify=Pager()) is None
    assert uh.check(state_dir=tmp_path / "absent", notify=Pager()) is None
