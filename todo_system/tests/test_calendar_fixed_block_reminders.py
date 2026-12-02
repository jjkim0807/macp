"""Fixed-time human blocks (`reschedule: false`) carry popup reminders and the
md's `location:` through create AND patch (2026-12-02: an interview block lost
the reminders a person had patched in by hand on the next md edit).

Entry-point tests: the real ``sync_due_tasks_to_calendar`` against a Google-like
fake whose PATCH merges maps key by key, so "the patch kept the location" means
what it means against the real API.
"""
from __future__ import annotations

import copy
import sqlite3
from pathlib import Path

import pytest

from todo_system import calendar_sync as CS
from todo_system import task_validate as TV
from todo_system import worker as W

POPUPS = [{"method": "popup", "minutes": 60}, {"method": "popup", "minutes": 10}]
NO_REMINDERS = {"useDefault": False, "overrides": []}


def _merge(dst: dict, patch: dict) -> None:
    """Google's PATCH: nested maps merge, an explicit null deletes, lists replace."""
    for k, v in patch.items():
        if v is None:
            dst.pop(k, None)
        elif isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = copy.deepcopy(v)


class _Req:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


class _GEvents:
    def __init__(self, existing=None):
        self.existing: list[dict] = [copy.deepcopy(e) for e in existing or []]
        self.inserted: list[dict] = []
        self.patched: list[tuple[str, dict]] = []
        self.deleted: list[str] = []
        self._n = 0

    def list(self, **kw):
        prop = kw.get("privateExtendedProperty")
        items = self.existing
        if prop:
            k, v = prop.split("=", 1)
            items = [e for e in items
                     if ((e.get("extendedProperties") or {}).get("private") or {}).get(k) == v]
        return _Req({"items": [copy.deepcopy(e) for e in items]})

    def insert(self, calendarId, body):
        self._n += 1
        ev = copy.deepcopy(body)
        ev["id"] = f"new{self._n}"
        self.existing.append(ev)
        self.inserted.append(copy.deepcopy(body))
        return _Req(ev)

    def patch(self, calendarId, eventId, body):
        ev = self.get(eventId)
        _merge(ev, body)
        self.patched.append((eventId, copy.deepcopy(body)))
        return _Req(ev)

    def delete(self, calendarId, eventId):
        self.existing = [e for e in self.existing if e["id"] != eventId]
        self.deleted.append(eventId)
        return _Req({})

    def get(self, event_id):
        return next(e for e in self.existing if e["id"] == event_id)


class _GService:
    def __init__(self, events):
        self._events = events

    def events(self):
        return self._events


@pytest.fixture
def pinned(monkeypatch):
    monkeypatch.setattr(CS, "_event_timezone", lambda: "Asia/Seoul")
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(CS, "_event_tzinfo", lambda: ZoneInfo("Asia/Seoul"))
    monkeypatch.setattr(CS, "reschedule_overdue_blocks", lambda *_a, **_k: [])


def _md(d: Path, slug: str, *, scheduled: str = "2026-12-10 13:00~15:00",
        extra: tuple[str, ...] = ()) -> Path:
    lines = ["---", "status: open", f'scheduled: "{scheduled}"', *extra,
             "---", f"# {slug}", ""]
    p = d / f"{slug}.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def _db(path: Path, slug: str = "t", next_action: str = "go"):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, due TEXT, next_action TEXT, "
                "path TEXT, status TEXT, worker_mode TEXT)")
    con.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?)",
                (slug, "면접", None, next_action, str(path), "open", "manual"))
    return con


def _sync(con, events, monkeypatch):
    monkeypatch.setattr(CS, "load_credentials", lambda *a, **k: object())
    monkeypatch.setattr(CS, "build", lambda *a, **k: _GService(events))
    return CS.sync_due_tasks_to_calendar(con=con, calendar_id="cal",
                                         client_secret_path=Path("/nope"),
                                         token_path=Path("/nope"))


def _priv(ev: dict) -> dict:
    return (ev.get("extendedProperties") or {}).get("private") or {}


FIXED = ("reschedule: false", 'location: "서울 강남구 테헤란로 1, 5층"')


def test_fixed_block_created_with_popups_and_location(tmp_path, pinned, monkeypatch):
    con = _db(_md(tmp_path, "t", extra=FIXED))
    events = _GEvents()
    _sync(con, events, monkeypatch)

    (body,) = events.inserted
    assert body["reminders"] == {"useDefault": False, "overrides": POPUPS}
    assert body["location"] == "서울 강남구 테헤란로 1, 5층"
    assert _priv(body)["macp_fixed"] == "1"

    # Steady state: a second tick writes nothing.
    _sync(con, events, monkeypatch)
    assert events.patched == [] and len(events.inserted) == 1


def test_md_edit_patch_keeps_popups_and_location(tmp_path, pinned, monkeypatch):
    p = _md(tmp_path, "t", extra=FIXED)
    con = _db(p)
    events = _GEvents()
    _sync(con, events, monkeypatch)

    # The md moves the block (an md-side edit) — the patch must re-send both.
    _md(tmp_path, "t", scheduled="2026-12-10 14:00~16:00", extra=FIXED)
    _sync(con, events, monkeypatch)
    ((eid, body),) = events.patched
    assert body["reminders"]["overrides"] == POPUPS
    assert body["location"] == "서울 강남구 테헤란로 1, 5층"
    ev = events.get(eid)
    assert ev["reminders"]["overrides"] == POPUPS
    assert ev["location"] == "서울 강남구 테헤란로 1, 5층"

    # A text-only change (next_action) patches too, and still keeps both.
    con.execute("UPDATE tasks SET next_action = 'bring id'")
    _sync(con, events, monkeypatch)
    assert len(events.patched) == 2
    assert events.get(eid)["reminders"]["overrides"] == POPUPS
    assert events.get(eid)["location"] == "서울 강남구 테헤란로 1, 5층"


def test_no_location_in_md_keeps_calendar_location(tmp_path, pinned, monkeypatch):
    p = _md(tmp_path, "t", extra=("reschedule: false",))
    con = _db(p)
    events = _GEvents()
    _sync(con, events, monkeypatch)
    (body,) = events.inserted
    assert "location" not in body
    eid = events.existing[0]["id"]

    # A person types a place into the calendar app; then the md is edited.
    events.get(eid)["location"] = "판교 사옥 3층"
    _md(tmp_path, "t", scheduled="2026-12-10 14:00~16:00", extra=("reschedule: false",))
    _sync(con, events, monkeypatch)
    ((_, patch),) = events.patched
    assert "location" not in patch
    assert events.get(eid)["location"] == "판교 사옥 3층"
    assert events.get(eid)["reminders"]["overrides"] == POPUPS


def test_location_added_to_md_reaches_existing_event(tmp_path, pinned, monkeypatch):
    p = _md(tmp_path, "t", extra=("reschedule: false",))
    con = _db(p)
    events = _GEvents()
    _sync(con, events, monkeypatch)

    # Same block, only `location:` added — no time change, still patched.
    _md(tmp_path, "t", extra=FIXED)
    _sync(con, events, monkeypatch)
    assert len(events.patched) == 1
    assert events.existing[0]["location"] == "서울 강남구 테헤란로 1, 5층"


def test_plain_block_keeps_no_reminders(tmp_path, pinned, monkeypatch):
    con = _db(_md(tmp_path, "t"))
    events = _GEvents()
    _sync(con, events, monkeypatch)
    (body,) = events.inserted
    assert body["reminders"] == NO_REMINDERS
    assert "macp_fixed" not in _priv(body)
    assert "location" not in body

    # A focus block with reminders someone added by hand is not churned every tick.
    events.existing[0]["reminders"] = {"useDefault": True}
    _sync(con, events, monkeypatch)
    assert events.patched == []


def test_legacy_event_without_popups_is_upgraded(tmp_path, pinned, monkeypatch):
    """An event created before this change (no popups, no marker) is patched
    once when its md says `reschedule: false`, then left alone."""
    p = _md(tmp_path, "t")
    con = _db(p)
    events = _GEvents()
    _sync(con, events, monkeypatch)
    _md(tmp_path, "t", extra=("reschedule: false",))
    _sync(con, events, monkeypatch)
    assert len(events.patched) == 1
    ev = events.existing[0]
    assert ev["reminders"]["overrides"] == POPUPS and _priv(ev)["macp_fixed"] == "1"

    # Hand-edited reminders on a fixed block are put back (the sync owns them).
    ev["reminders"] = {"useDefault": False, "overrides": [{"method": "popup", "minutes": 5}]}
    _sync(con, events, monkeypatch)
    assert events.existing[0]["reminders"]["overrides"] == POPUPS

    # Dropping `reschedule: false` clears the popups and the marker.
    _md(tmp_path, "t")
    _sync(con, events, monkeypatch)
    ev = events.existing[0]
    assert ev["reminders"] == NO_REMINDERS and "macp_fixed" not in _priv(ev)
    n = len(events.patched)
    _sync(con, events, monkeypatch)
    assert len(events.patched) == n


@pytest.mark.parametrize("line, expected", [
    ('location: "강남역 2번 출구"', "강남역 2번 출구"),
    ("location: 'Room 4'", "Room 4"),
    ("location: https://meet.example.com/x", "https://meet.example.com/x"),
    ("location: -", None),
    ("location:", None),
    ('location: ""', None),
])
def test_location_reader(tmp_path, line, expected):
    assert CS._location(str(_md(tmp_path, "t", extra=(line,)))) == expected


def test_location_reader_ignores_list_and_body(tmp_path):
    p = tmp_path / "t.md"
    p.write_text("---\nstatus: open\nlocation:\n  - a\n---\nlocation: body text\n",
                 encoding="utf-8")
    assert CS._location(str(p)) is None


# --- task_validate: `location` is a known one-line field ----------------------

def _issues(text: str):
    fm, body = W.parse_frontmatter(text)
    return [i for i in TV.validate_frontmatter(fm, body) if i.field == "location"]


def test_validate_accepts_one_line_location():
    assert _issues('---\nstatus: open\nlocation: "서울 강남구"\n---\n') == []


def test_validate_flags_list_location():
    (issue,) = _issues("---\nstatus: open\nlocation:\n  - a\n  - b\n---\n")
    assert issue.level == TV.WARN
    assert "one line" in issue.message
