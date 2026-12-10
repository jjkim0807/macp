"""cmd_maintenance end to end: orphaned index.lock heal + unit failure page.

Entry-point level on purpose (the task's acceptance criteria): the REAL
``worker.cmd_maintenance`` runs against a REAL macp-browser checkout (a clone
one commit behind a bare origin, pointed at through ``MACP_BROWSER_DIR``) with
the real ``pull_browser_checkout`` / ``heal_stale_index_lock`` /
``unit_health.record`` / ``unit_health.check``. Only the unrelated steps are
quieted and the pager (``worker.kakao_notify``) and the unit-health clock are
fakes.

This replays 2026-12-08: an index.lock in the browser checkout made every tick
end rc 1 with no page for 11 days.

  ① a lock older than an hour with no git running → deleted, pull goes
     through, the tick is rc 0;
  ② a lock that keeps the pull failing → rc 1 with ``browser-pull=1`` on the
     stage line every tick, ONE page on the third consecutive failure naming
     the stage and the last error line;
  ③ further failing ticks inside the 6 h window → no second page.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from todo_system import unit_health, worker
from todo_system.tests.test_stale_index_lock import _git, behind_clone, plant_lock


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def tick(tmp_path, monkeypatch):
    """A maintenance tick whose only live step is browser-pull."""
    monkeypatch.setattr(worker, "sync_vault_state", lambda: 0)
    for name in ("rotate_logs", "pull_engine_checkout", "bump_vault_engine_pin",
                 "sync_wrappers", "pull_service_checkouts", "restart_stale_daemons"):
        monkeypatch.setattr(worker, name, lambda: [])
    for name in ("check_dispatch_silence", "check_work_starvation"):
        monkeypatch.setattr(worker, name, lambda: None)
    monkeypatch.setattr(worker.browser_watch, "check_login_watch", lambda **k: None)
    monkeypatch.setattr(worker.maintenance_disk, "check_and_prune", lambda **k: None)
    monkeypatch.setattr(worker.maintenance_embed, "embed_tick", lambda: None)

    clone, origin_head = behind_clone(tmp_path, "macp-browser")
    monkeypatch.setenv("MACP_BROWSER_DIR", str(clone))
    pages: list[str] = []
    monkeypatch.setattr(worker, "kakao_notify", lambda msg, *a, **k: pages.append(msg))
    clock = Clock(time.time())
    monkeypatch.setattr(unit_health, "_now", clock)
    return clone, origin_head, pages, clock


def _stage_line(out: str) -> str:
    lines = [ln for ln in out.splitlines() if ln.startswith("maintenance: stages ")]
    assert len(lines) == 1, out
    return lines[0]


def _state() -> dict:
    return json.loads((worker.UNIT_HEALTH_DIR / "macp-maintenance.json").read_text(encoding="utf-8"))


def test_orphaned_lock_is_healed_and_the_tick_goes_green(tick, capsys):
    clone, origin_head, pages, _clock = tick
    lock = plant_lock(clone, age_s=2 * 3600)

    assert worker.cmd_maintenance() == 0

    out = capsys.readouterr().out
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head
    assert "browser-pull: 고아 index.lock 삭제" in out
    assert _stage_line(out) == "maintenance: stages all ok (13) → rc=0"
    assert _state()["last_ok"] is True
    assert pages == []


def test_failing_stage_pages_once_then_stays_quiet_then_heals(tick, capsys):
    clone, origin_head, pages, clock = tick
    lock = plant_lock(clone, age_s=60)          # young: left alone, the pull fails

    # ② three failing ticks, five minutes apart → exactly one page, on the third
    for n in range(1, 4):
        assert worker.cmd_maintenance() == 1
        out = capsys.readouterr().out
        line = _stage_line(out)
        assert "browser-pull=1" in line and "engine-pull=0" in line
        assert line.endswith("→ rc=1")
        assert len(pages) == (1 if n == 3 else 0), n
        clock.t += 300
    assert "unit-health: paged — 🤖⚠️ macp 유닛 연속 실패: macp-maintenance" in out
    page = pages[0]
    assert "macp-maintenance" in page and "3회 연속 실패" in page
    assert "단계 browser-pull" in page
    assert "browser-pull: ff-only pull 실패 (로컬 커밋?)" in page   # the last error line
    state = _state()
    assert state["failed_stages"] == ["browser-pull"]
    assert state["consecutive_failures"] == 3

    # ③ still failing, still inside the 6 h window → no second page
    for _ in range(10):
        assert worker.cmd_maintenance() == 1
        clock.t += 300
    assert len(pages) == 1
    assert _state()["consecutive_failures"] == 13
    capsys.readouterr()

    # ① the lock ages past an hour with nobody holding it → healed, green, recovered
    os.utime(lock, (time.time() - 2 * 3600,) * 2)
    assert worker.cmd_maintenance() == 0
    out = capsys.readouterr().out
    assert not lock.exists()
    assert _git(clone, "rev-parse", "HEAD") == origin_head
    assert "unit-health: macp-maintenance 복구 — 13회 연속 실패" in out
    assert _stage_line(out).endswith("all ok (13) → rc=0")
    assert _state()["consecutive_failures"] == 0
    assert len(pages) == 1


def test_a_raising_stage_is_named_on_the_stage_line(tick, monkeypatch, capsys):
    _clone, _head, _pages, _clock = tick

    def boom():
        raise RuntimeError("wrapper dir unwritable")

    monkeypatch.setattr(worker, "sync_wrappers", boom)
    assert worker.cmd_maintenance() == 1
    out = capsys.readouterr().out
    assert "wrapper-sync: error — wrapper dir unwritable" in out
    assert "wrapper-sync=1" in _stage_line(out)
    assert _state()["last_error"] == "wrapper-sync: error — wrapper dir unwritable"


def test_heal_page_and_recovery_lines_in_english_have_no_hangul(tick, monkeypatch, capsys):
    """Engine default language (en): the heal line, the page and the recovery
    line carry no Korean and no author-environment wording."""
    import re

    hangul = re.compile(r"[가-힣]")
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    clone, _head, pages, clock = tick
    plant_lock(clone, age_s=2 * 3600)

    def boom():
        raise RuntimeError("wrapper dir unwritable")

    monkeypatch.setattr(worker, "sync_wrappers", boom)
    outs = []
    for _ in range(3):
        assert worker.cmd_maintenance() == 1
        outs.append(capsys.readouterr().out)
        clock.t += 300
    heal = [ln for ln in outs[0].splitlines() if "index.lock" in ln]
    assert heal and heal[0].startswith("browser-pull: orphaned index.lock deleted")
    paged = [ln for ln in outs[2].splitlines() if ln.startswith("unit-health: paged")]
    assert paged and "macp unit keeps failing: macp-maintenance" in paged[0]
    assert len(pages) == 1
    assert "3 failures in a row" in pages[0] and "steps wrapper-sync" in pages[0]
    assert "check the logs on the host" in pages[0]

    monkeypatch.setattr(worker, "sync_wrappers", lambda: [])
    assert worker.cmd_maintenance() == 0
    recovered = [ln for ln in capsys.readouterr().out.splitlines()
                 if ln.startswith("unit-health: macp-maintenance")]
    assert recovered and "recovered — succeeded after 3 failures in a row" in recovered[0]
    for text in (*heal, *paged, *pages, *recovered):
        assert hangul.search(text) is None, text


def test_unit_health_bookkeeping_failure_never_changes_rc(tick, monkeypatch, capsys):
    def broken(*a, **k):
        raise OSError("read-only fs")

    monkeypatch.setattr(worker.unit_health, "record", broken)
    assert worker.cmd_maintenance() == 0
    assert "unit-health: error — read-only fs" in capsys.readouterr().out
