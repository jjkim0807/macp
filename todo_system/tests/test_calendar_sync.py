"""Calendar sync only ever puts human-owned tasks on a person's calendar."""
from __future__ import annotations

import datetime as dt
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

import pytest

from todo_system import calendar_sync as CS
from todo_system import cli as CLI
from todo_system.ownership import human_owned_sql_filter, is_worker_owned


@pytest.fixture(autouse=True)
def _no_overdue_reschedule(monkeypatch):
    """These tests pin past dates against the real clock; the overdue-block
    mover (test_calendar_reschedule.py) would otherwise rewrite their md."""
    monkeypatch.setattr(CS, "reschedule_overdue_blocks", lambda *_a, **_k: [])


class _FakeEvents:
    """Minimal google-api-client `service.events()` stand-in."""

    def __init__(self, existing=None):
        self.existing = list(existing or [])
        self.inserted: list[dict] = []
        self.deleted: list[str] = []

    # --- the executable-request shape the real client returns ---
    class _Req:
        def __init__(self, result):
            self._result = result

        def execute(self):
            return self._result

    def list(self, **kw):
        if "privateExtendedProperty" in kw:  # per-slug lookup in _upsert_event
            slug = kw["privateExtendedProperty"].split("=", 1)[1]
            items = [e for e in self.existing if e["_slug"] == slug]
            return self._Req({"items": items})
        return self._Req({"items": list(self.existing)})  # cleanup scan

    def insert(self, calendarId, body):
        self.inserted.append(body)
        return self._Req({})

    def delete(self, calendarId, eventId):
        self.deleted.append(eventId)
        return self._Req({})


class _FakeService:
    def __init__(self, events):
        self._events = events

    def events(self):
        return self._events


def _db(rows):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE tasks (slug TEXT, title TEXT, due TEXT, next_action TEXT, "
        "path TEXT, status TEXT, worker_mode TEXT)"
    )
    con.executemany(
        "INSERT INTO tasks (slug, title, due, next_action, path, status, worker_mode) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    return con


def _full_db(rows: list[dict]) -> sqlite3.Connection:
    """Build a tmp sqlite DB with the full `cli.init_db` schema that
    `render_unified_markdown` requires (priority, lane, estimate_p50, updated)."""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    CLI.init_db(con)
    for i, row in enumerate(rows):
        defaults = {
            "slug": f"task-{i}",
            "title": f"Task {i}",
            "path": f"Todo/items/task-{i}.md",
            "status": "open",
            "due": None,
            "next_action": None,
            "estimate_p50": None,
            "priority": None,
            "lane": None,
            "updated": None,
            "imported_at": "2026-01-01T00:00:00",
        }
        defaults.update(row)
        con.execute(
            "INSERT INTO tasks (slug, title, path, status, due, next_action, "
            "estimate_p50, priority, lane, updated, imported_at) "
            "VALUES (:slug, :title, :path, :status, :due, :next_action, "
            ":estimate_p50, :priority, :lane, :updated, :imported_at)",
            defaults,
        )
    con.commit()
    return con


def _sync(con, events, **kw):
    """Run sync_due_tasks_to_calendar against the fakes. These ownership and
    cleanup tests predate the timed-only default and use bare due dates, so
    they run the all-dated rule unless a test passes ``timed_only``."""
    kw.setdefault("timed_only", False)
    orig_load, orig_build = CS.load_credentials, CS.build
    CS.load_credentials = lambda *a, **k: object()
    CS.build = lambda *a, **k: _FakeService(events)
    try:
        return CS.sync_due_tasks_to_calendar(
            con=con,
            calendar_id="cal",
            client_secret_path=Path("/nope"),
            token_path=Path("/nope"),
            **kw,
        )
    finally:
        CS.load_credentials, CS.build = orig_load, orig_build


class CalendarOwnershipTest(unittest.TestCase):
    def test_worker_owned_tasks_never_reach_the_calendar(self):
        con = _db([
            ("mine", "human task", "2026-08-10", "", "x.md", "open", None),
            ("bot", "worker task", "2026-08-10", "", "y.md", "open", "auto"),
            ("bot2", "delegated", "2026-08-10", "", "z.md", "open", "delegate"),
        ])
        events = _FakeEvents()
        created, _ = _sync(con, events)

        self.assertEqual(created, 1)
        summaries = [b["summary"] for b in events.inserted]
        self.assertEqual(summaries, ["human task"])
        self.assertEqual(
            events.inserted[0]["reminders"], {"useDefault": False, "overrides": []}
        )

    def test_manual_and_off_stay_on_the_calendar(self):
        # `manual` / `off` mean a human owns it despite living in a worker cluster.
        con = _db([
            ("m", "manual task", "2026-08-10", "", "x.md", "open", "manual"),
            ("o", "off task", "2026-08-10", "", "y.md", "open", "off"),
        ])
        events = _FakeEvents()
        created, _ = _sync(con, events)
        self.assertEqual(created, 2)

    def test_already_synced_worker_event_gets_deleted(self):
        """The regression: worker tasks that reached the calendar get cleaned up."""
        con = _db([("bot", "worker task", "2026-08-10", "", "y.md", "open", "auto")])
        events = _FakeEvents(existing=[
            {"id": "ev1", "_slug": "bot",
             "extendedProperties": {"private": {"todo_slug": "bot"}}},
        ])
        created, _ = _sync(con, events)

        self.assertEqual(created, 0)
        self.assertEqual(events.inserted, [])
        self.assertEqual(events.deleted, ["ev1"])

    def test_undated_task_loses_its_old_event(self):
        """A task put on hold (due and scheduled cleared) must not keep the
        event it got while dated — it used to be skipped but never cleaned."""
        con = _db([("held", "held task", "-", "", "/nonexistent/held.md", "open", None)])
        events = _FakeEvents(existing=[
            {"id": "ev-old", "_slug": "held",
             "extendedProperties": {"private": {"todo_slug": "held"}}},
        ])
        created, skipped = _sync(con, events)

        self.assertEqual((created, skipped), (0, 1))
        self.assertEqual(events.inserted, [])
        self.assertEqual(events.deleted, ["ev-old"])

    def test_cleanup_ignores_non_todo_events(self):
        con = _db([("mine", "human task", "2026-08-10", "", "x.md", "open", None)])
        events = _FakeEvents(existing=[
            {"id": "personal", "_slug": None, "extendedProperties": {}},
        ])
        _sync(con, events)
        self.assertEqual(events.deleted, [])


class CalendarParentWithTimedChildrenTest(unittest.TestCase):
    def _write(self, d: Path, name: str, fm: str) -> str:
        path = d / f"{name}.md"
        path.write_text(f"---\n{fm}\n---\n# {name}\n", encoding="utf-8")
        return str(path)

    def test_parent_with_timed_open_child_is_left_off_and_its_event_removed(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            parent = self._write(d, "prep", "due: 2026-10-29")
            child = self._write(
                d, "prep-1",
                'parent: "[[prep|Prep]]"\nscheduled: "2026-10-28 10:00~12:00"',
            )
            con = _db([
                ("prep", "prep parent", "2026-10-29", "", parent, "open", "manual"),
                ("prep-1", "block one", "2026-10-29", "", child, "open", "manual"),
            ])
            events = _FakeEvents(existing=[
                {"id": "allday", "_slug": "prep",
                 "extendedProperties": {"private": {"todo_slug": "prep"}}},
            ])
            created, _ = _sync(con, events)

        self.assertEqual(created, 1)
        self.assertEqual([b["summary"] for b in events.inserted], ["block one"])
        self.assertIn("dateTime", events.inserted[0]["start"])
        self.assertEqual(events.deleted, ["allday"])

    def test_parent_with_only_dated_children_keeps_its_event(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            parent = self._write(d, "proj", "due: 2026-11-01")
            child = self._write(d, "proj-1", 'parent: "[[proj]]"\nscheduled: 2026-10-30')
            con = _db([
                ("proj", "project", "2026-11-01", "", parent, "open", None),
                ("proj-1", "step", "2026-10-30", "", child, "open", None),
            ])
            events = _FakeEvents()
            created, _ = _sync(con, events)

        self.assertEqual(created, 2)
        self.assertEqual(events.deleted, [])


class CalendarTimedOnlyTest(unittest.TestCase):
    """Default rule (2026-11-14): only timed work blocks reach the calendar."""

    def _write(self, d: Path, name: str, fm: str) -> str:
        path = d / f"{name}.md"
        path.write_text(f"---\n{fm}\n---\n# {name}\n", encoding="utf-8")
        return str(path)

    def _run(self, seed_old_event=True, **kw):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            due_only = self._write(d, "relogin", "due: 2026-11-15")
            all_day = self._write(d, "wait", "due: 2026-11-20\nscheduled: 2026-11-20")
            deadline = self._write(d, "file", "due: 2026-11-20\ndue_time: 18:00")
            timed = self._write(
                d, "interview", 'due: 2026-11-20\nscheduled: "2026-11-20 10:00~12:00"')
            con = _db([
                ("relogin", "re-login", "2026-11-15", "", due_only, "open", "manual"),
                ("wait", "wait for reply", "2026-11-20", "", all_day, "open", None),
                ("file", "submit form", "2026-11-20", "", deadline, "open", None),
                ("interview", "interview", "2026-11-20", "", timed, "open", None),
            ])
            events = _FakeEvents(existing=[
                {"id": "old-allday", "_slug": "relogin",
                 "extendedProperties": {"private": {"todo_slug": "relogin"}}},
            ] if seed_old_event else [])
            orig_load, orig_build = CS.load_credentials, CS.build
            CS.load_credentials = lambda *a, **k: object()
            CS.build = lambda *a, **k: _FakeService(events)
            try:
                result = CS.sync_due_tasks_to_calendar(
                    con=con, calendar_id="cal",
                    client_secret_path=Path("/nope"), token_path=Path("/nope"), **kw)
            finally:
                CS.load_credentials, CS.build = orig_load, orig_build
        return result, events

    def test_default_puts_only_timed_blocks_on_the_calendar(self):
        (created, skipped), events = self._run()
        self.assertEqual([b["summary"] for b in events.inserted], ["interview"])
        self.assertIn("dateTime", events.inserted[0]["start"])
        self.assertEqual((created, skipped), (1, 3))
        # the all-day event an untimed task got under the old rule is removed
        self.assertEqual(events.deleted, ["old-allday"])

    def test_all_dated_keeps_the_old_rule(self):
        (created, _), events = self._run(seed_old_event=False, timed_only=False)
        self.assertEqual(created, 4)
        self.assertEqual(events.deleted, [])


class CalendarDecisionTasksTest(unittest.TestCase):
    """A decision task (`decision` tag or `needs_decision: true`) is answered on
    the dashboard, so it gets no calendar block even with a `scheduled:` time
    block, and the event it already has is removed by the stale cleanup."""

    BLOCK = 'scheduled: "2026-12-01 10:00~10:30"'

    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def _write(self, name: str, fm: str) -> str:
        path = self.d / f"{name}.md"
        path.write_text(f"---\n{fm}\n---\n# {name}\n", encoding="utf-8")
        return str(path)

    @staticmethod
    def _event(eid: str, slug: str) -> dict:
        return {"id": eid, "_slug": slug,
                "extendedProperties": {"private": {"todo_slug": slug}}}

    def test_decision_task_with_a_time_block_is_not_synced_and_its_event_is_removed(self):
        pick = self._write("pick", f"needs_decision: true\n{self.BLOCK}")
        work = self._write("work", 'scheduled: "2026-12-01 11:00~12:00"')
        con = _db([
            ("pick", "pick a plan", "-", "", pick, "open", "manual"),
            ("work", "work block", "-", "", work, "open", "manual"),
        ])
        events = _FakeEvents(existing=[self._event("ev-pick", "pick")])
        created, skipped = _sync(con, events, timed_only=True)

        self.assertEqual([b["summary"] for b in events.inserted], ["work block"])
        self.assertEqual(events.deleted, ["ev-pick"])
        self.assertEqual((created, skipped), (1, 0))

    def test_decision_tag_in_block_and_inline_form_is_left_off(self):
        block = self._write("tag-block", f"tags:\n  - todo\n  - decision\n{self.BLOCK}")
        inline = self._write("tag-inline", f"tags: [todo, decision]\n{self.BLOCK}")
        con = _db([
            ("tag-block", "block form", "-", "", block, "open", "manual"),
            ("tag-inline", "inline form", "-", "", inline, "open", None),
        ])
        events = _FakeEvents(existing=[self._event("ev-block", "tag-block"),
                                       self._event("ev-inline", "tag-inline")])
        created, _ = _sync(con, events, timed_only=True)

        self.assertEqual(events.inserted, [])
        self.assertEqual(sorted(events.deleted), ["ev-block", "ev-inline"])
        self.assertEqual(created, 0)

    def test_all_dated_rule_leaves_a_decision_task_off_too(self):
        pick = self._write("pick", "needs_decision: true\ndue: 2026-12-01")
        con = _db([("pick", "pick a plan", "2026-12-01", "", pick, "open", "manual")])
        events = _FakeEvents(existing=[self._event("ev-pick", "pick")])
        created, _ = _sync(con, events)                      # timed_only=False

        self.assertEqual(events.inserted, [])
        self.assertEqual(events.deleted, ["ev-pick"])
        self.assertEqual(created, 0)

    def test_an_answered_or_plain_task_keeps_its_block(self):
        answered = self._write("answered", f"needs_decision: false\n{self.BLOCK}")
        plain = self._write("plain", f"tags:\n  - todo\n  - decisions-log\n{self.BLOCK}")
        con = _db([
            ("answered", "answered task", "-", "", answered, "open", "manual"),
            ("plain", "plain task", "-", "", plain, "open", "manual"),
        ])
        events = _FakeEvents()
        created, _ = _sync(con, events, timed_only=True)

        self.assertEqual(sorted(b["summary"] for b in events.inserted),
                         ["answered task", "plain task"])
        self.assertEqual(events.deleted, [])
        self.assertEqual(created, 2)

    def test_a_decision_child_does_not_cover_its_parent(self):
        # A timed child normally makes its parent a container (left off the
        # calendar). A decision child has no block of its own any more, so the
        # parent keeps its event.
        parent = self._write("prep", 'scheduled: "2026-12-01 09:00~09:30"')
        child = self._write("prep-1", f'parent: "[[prep]]"\nneeds_decision: true\n{self.BLOCK}')
        con = _db([
            ("prep", "prep parent", "-", "", parent, "open", "manual"),
            ("prep-1", "pick one", "-", "", child, "open", "manual"),
        ])
        events = _FakeEvents()
        created, _ = _sync(con, events, timed_only=True)

        self.assertEqual([b["summary"] for b in events.inserted], ["prep parent"])
        self.assertEqual(created, 1)

    def test_a_parent_with_its_own_time_block_is_not_a_container(self):
        # Study blocks name the exam as parent; the exam's own block must stay.
        exam = self._write("exam", 'scheduled: "2026-12-08 14:00~16:30"')
        study = self._write("study", f'parent: "[[exam]]"\n{self.BLOCK}')
        umbrella = self._write("umbrella", "due: 2026-12-09")
        prep = self._write("prep", f'parent: "[[umbrella]]"\n{self.BLOCK}')
        con = _db([
            ("exam", "coding test", "-", "", exam, "open", "manual"),
            ("study", "study block", "-", "", study, "open", "manual"),
            ("umbrella", "umbrella", "2026-12-09", "", umbrella, "open", "manual"),
            ("prep", "prep block", "-", "", prep, "open", "manual"),
        ])
        events = _FakeEvents(existing=[self._event("ev-umbrella", "umbrella")])
        created, _ = _sync(con, events, timed_only=False)

        # the timed parent keeps its event; an untimed parent is still a container
        self.assertEqual(sorted(b["summary"] for b in events.inserted),
                         ["coding test", "prep block", "study block"])
        self.assertEqual(events.deleted, ["ev-umbrella"])
        self.assertEqual(created, 3)

    def test_a_done_decision_task_gets_no_done_event(self):
        done = 'scheduled: "2026-12-01 10:00~10:30"\ncompleted: "2026-12-01 10:20"'
        picked = self._write("picked", f"needs_decision: true\n{done}")
        worked = self._write("worked", done)
        con = _db([
            ("picked", "picked a plan", "-", "", picked, "done", "manual"),
            ("worked", "did the work", "-", "", worked, "done", "manual"),
        ])
        events = _FakeEvents(existing=[self._event("ev-picked", "picked")])
        with mock.patch.object(CS, "_now_local", lambda: dt.datetime(2026, 12, 1, 12, 0)):
            created, _ = _sync(con, events, timed_only=True)

        # the plain done block keeps its record; the decision gets none and loses
        # the live event it had
        self.assertEqual([b["summary"] for b in events.inserted], ["✅ did the work"])
        self.assertEqual(events.deleted, ["ev-picked"])
        self.assertEqual(created, 1)


def test_is_decision_task_reads_the_markers_and_fails_open(tmp_path, monkeypatch):
    def md(name: str, fm: str) -> str:
        p = tmp_path / f"{name}.md"
        p.write_text(f"---\n{fm}\n---\n# {name}\n", encoding="utf-8")
        return str(p)

    assert CS._is_decision_task(md("a", "needs_decision: true")) is True
    assert CS._is_decision_task(md("b", 'needs_decision: "Yes"')) is True
    assert CS._is_decision_task(md("c", "tags:\n  - todo\n  - Decision")) is True
    assert CS._is_decision_task(md("d", "tags: [todo, decision]")) is True
    assert CS._is_decision_task(md("e", "needs_decision: false")) is False
    assert CS._is_decision_task(md("f", "tags:\n  - todo")) is False
    assert CS._is_decision_task(md("g", "title: needs_decision: true")) is False
    # only a plain truthy value counts (the dashboard's reading): a typo or an
    # inline comment keeps the block rather than dropping it unseen
    assert CS._is_decision_task(md("h", "needs_decision: true  # pick one")) is False
    assert CS._is_decision_task(md("i", "needs_decision: maybe")) is False
    # a relative path resolves against the vault root, like every other md read here
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    assert CS._is_decision_task("a.md") is True
    # fail-open: an unreadable md is the old behaviour (synced like any task)
    assert CS._is_decision_task("missing.md") is False
    assert CS._is_decision_task(str(tmp_path)) is False
    (tmp_path / "plain.md").write_text("no frontmatter\n", encoding="utf-8")
    assert CS._is_decision_task("plain.md") is False


def test_parent_slug_forms(tmp_path):
    for raw, want in [
        ('"[[a-b]]"', "a-b"), ('"[[a-b|Title]]"', "a-b"),
        ("Todo/items/a-b", "a-b"), ("-", None),
    ]:
        f = tmp_path / "t.md"
        f.write_text(f"---\nparent: {raw}\n---\n", encoding="utf-8")
        assert CS._parent_slug(str(f)) == want
    g = tmp_path / "none.md"
    g.write_text("---\ndue: -\n---\n", encoding="utf-8")
    assert CS._parent_slug(str(g)) is None


# Every value `test_mapping` below pins, plus the padded variants that used to
# split the two implementations (`is_worker_owned` strips, the SQL predicate
# did not). Keep in sync with `test_mapping` when either list grows.
OWNERSHIP_CASES = (
    "auto", "delegate", "blocked", "review", "quick", "AUTO",
    None, "", "  ", "-", "off", "manual", "Manual",
    "manual ", " auto",
)


class OwnershipTest(unittest.TestCase):
    def test_mapping(self):
        for mode in ("auto", "delegate", "blocked", "review", "quick", "AUTO"):
            self.assertTrue(is_worker_owned(mode), mode)
        for mode in (None, "", "  ", "-", "off", "manual", "Manual"):
            self.assertFalse(is_worker_owned(mode), mode)

    def test_sql_filter_agrees_with_is_worker_owned(self):
        """The two implementations of the mapping must never disagree.

        Settled by a real sqlite query, not by reading the predicate: the two
        sides normalize independently (`.strip().lower()` vs `LOWER(TRIM(...))`)
        and only the engine's own answer proves they land in the same place.
        The filter selects human-owned rows, so being selected is exactly the
        negation of `is_worker_owned`.
        """
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE tasks (slug TEXT, worker_mode TEXT)")
        con.executemany(
            "INSERT INTO tasks (slug, worker_mode) VALUES (?, ?)",
            [(str(i), mode) for i, mode in enumerate(OWNERSHIP_CASES)],
        )

        predicate, params = human_owned_sql_filter()
        selected = {
            row[0]
            for row in con.execute(f"SELECT slug FROM tasks WHERE {predicate}", params)
        }

        for i, mode in enumerate(OWNERSHIP_CASES):
            with self.subTest(worker_mode=mode):
                self.assertEqual(
                    str(i) in selected,
                    not is_worker_owned(mode),
                    f"SQL filter and is_worker_owned disagree on {mode!r}",
                )


def test_extract_field_missing_file_returns_none(tmp_path):
    assert CS._extract_field_from_markdown(str(tmp_path / "nope.md"), "due") is None


def test_extract_field_missing_field_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    p = tmp_path / "task.md"
    p.write_text("---\ntitle: something\n---\n\nbody\n", encoding="utf-8")
    assert CS._extract_field_from_markdown(str(p), "due") is None


def test_extract_field_strips_quotes(tmp_path, monkeypatch):
    # 현행 동작 고정: 정규식이 앞뒤 따옴표를 벗겨서 반환한다 (큰따옴표/작은따옴표 둘 다).
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    p1 = tmp_path / "double.md"
    p1.write_text('---\ndue: "2026-09-30"\n---\n', encoding="utf-8")
    assert CS._extract_field_from_markdown(str(p1), "due") == "2026-09-30"

    p2 = tmp_path / "single.md"
    p2.write_text("---\ndue: '2026-09-30'\n---\n", encoding="utf-8")
    assert CS._extract_field_from_markdown(str(p2), "due") == "2026-09-30"


def test_extract_field_uses_first_match_in_body(tmp_path, monkeypatch):
    # 현행 동작 고정: re.MULTILINE이라 frontmatter 뒤 본문에 같은 필드명이 다시
    # 나오면 오탐 가능하지만, 파일 앞쪽(frontmatter)의 첫 매치가 채택된다.
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    p = tmp_path / "dup.md"
    p.write_text(
        "---\ndue: 2026-09-01\n---\n\n본문에도 같은 필드가 나옴: due: 2026-09-30\n",
        encoding="utf-8",
    )
    assert CS._extract_field_from_markdown(str(p), "due") == "2026-09-01"


def test_extract_field_relative_path_resolved_against_root(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    (tmp_path / "sub").mkdir()
    p = tmp_path / "sub" / "task.md"
    p.write_text("---\ndue: 2026-10-01\n---\n", encoding="utf-8")
    assert CS._extract_field_from_markdown("sub/task.md", "due") == "2026-10-01"


def _write_task_md(tmp_path: Path, name: str, **fields: str) -> str:
    """Write a minimal frontmatter-only markdown file, return its path string."""
    lines = ["---"]
    for k, v in fields.items():
        lines.append(f"{k}: {v}")
    lines.append("---")
    p = tmp_path / f"{name}.md"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def test_parse_scheduled_date_and_time_range(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "a", scheduled='"2026-09-30 14:00~15:30"')
    assert CS._parse_scheduled(path) == ("2026-09-30", "14:00", "15:30")


def test_parse_scheduled_date_only(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "b", scheduled='"2026-09-30"')
    assert CS._parse_scheduled(path) == ("2026-09-30", None, None)


def test_parse_scheduled_time_only_single_digit_hour(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "c", scheduled='"9:30~10:00"')
    assert CS._parse_scheduled(path) == (None, "9:30", "10:00")


def test_parse_scheduled_dash_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "d", scheduled='"-"')
    assert CS._parse_scheduled(path) == (None, None, None)


def test_parse_scheduled_missing_field_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "e", title="no scheduled field")
    assert CS._parse_scheduled(path) == (None, None, None)


def test_parse_scheduled_unrecognized_format_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "f", scheduled='"내일 오후"')
    assert CS._parse_scheduled(path) == (None, None, None)


def test_parse_due_time_extracts_leading_time(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "a", due_time='"18:00"')
    assert CS._parse_due_time(path) == "18:00"


def test_parse_due_time_dash_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "b", due_time='"-"')
    assert CS._parse_due_time(path) is None


def test_parse_due_time_bad_format_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "c", due_time='"저녁"')
    assert CS._parse_due_time(path) is None


def test_parse_due_time_trailing_text_still_matches(tmp_path, monkeypatch):
    # 현행 동작 고정: re.match는 문자열 시작점만 고정하므로 뒤에 텍스트가
    # 붙어도(마감 안내 문구 등) 앞의 시각 패턴만 추출된다.
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    path = _write_task_md(tmp_path, "d", due_time='"9:05 마감"')
    assert CS._parse_due_time(path) == "9:05"


KST = dt.timezone(dt.timedelta(hours=9))


def _forbid_google_calls(monkeypatch):
    def _forbidden(*a, **k):
        raise AssertionError("load_credentials/build must not be called")

    monkeypatch.setattr(CS, "load_credentials", _forbidden)
    monkeypatch.setattr(CS, "build", _forbidden)


def test_render_calendar_markdown_no_events(monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "fetch_upcoming_events", lambda *a, **k: [])

    out = CS.render_calendar_markdown("cal", Path("/nope"), Path("/nope"))

    assert "tags:" in out
    assert "  - todo" in out
    assert "  - calendar" in out
    assert "updated:" in out
    assert "> last_synced:" in out
    assert "> calendar:" in out
    assert "> range:" in out
    assert "- 예정된 일정 없음" in out
    assert out.count("###") == 0


def test_render_calendar_markdown_groups_and_labels(monkeypatch):
    _forbid_google_calls(monkeypatch)

    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    if abs((fixed_now - fixed_now.replace(hour=0, minute=0, second=0, microsecond=0)).total_seconds()) < 5:
        pytest.skip("fixed now too close to KST midnight")

    class _FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(CS.dt, "datetime", _FixedDateTime)

    today = fixed_now.date()
    tomorrow = today + dt.timedelta(days=1)
    plus3 = today + dt.timedelta(days=3)

    events = [
        {"summary": "오늘 일정", "start": today.isoformat(), "end": today.isoformat(),
         "all_day": True, "location": ""},
        {"summary": "내일 일정", "start": tomorrow.isoformat(), "end": tomorrow.isoformat(),
         "all_day": True, "location": ""},
        {"summary": "+3일 일정", "start": plus3.isoformat(), "end": plus3.isoformat(),
         "all_day": True, "location": ""},
    ]
    monkeypatch.setattr(CS, "fetch_upcoming_events", lambda *a, **k: events)

    out = CS.render_calendar_markdown("cal", Path("/nope"), Path("/nope"))

    today_label = "**오늘** ("
    tomorrow_label = "**내일** ("
    plus3_label = f"{plus3.month}/{plus3.day} ("

    assert today_label in out
    assert tomorrow_label in out
    assert plus3_label in out
    assert out.index(today_label) < out.index(tomorrow_label) < out.index(plus3_label)


def test_render_calendar_markdown_event_line_formats(monkeypatch):
    _forbid_google_calls(monkeypatch)

    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)

    class _FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(CS.dt, "datetime", _FixedDateTime)

    day = fixed_now.date().isoformat()
    events = [
        {"summary": "종일 이벤트", "start": day, "end": day,
         "all_day": True, "location": ""},
        {"summary": "시간 이벤트", "start": f"{day}T09:00:00+09:00", "end": f"{day}T10:00:00+09:00",
         "all_day": False, "location": ""},
        {"summary": "링크 이벤트", "start": f"{day}T11:00:00+09:00", "end": f"{day}T12:00:00+09:00",
         "all_day": False, "location": "https://example.com/x"},
        {"summary": "장소 이벤트", "start": f"{day}T13:00:00+09:00", "end": f"{day}T14:00:00+09:00",
         "all_day": False, "location": "회의실 A"},
    ]
    monkeypatch.setattr(CS, "fetch_upcoming_events", lambda *a, **k: events)

    out = CS.render_calendar_markdown("cal", Path("/nope"), Path("/nope"))

    assert "- 종일 | 종일 이벤트" in out
    assert "- 09:00~10:00 | 시간 이벤트" in out
    assert "@ [링크](https://example.com/x)" in out
    assert "@ 회의실 A" in out
    for line in out.splitlines():
        if "종일 이벤트" in line:
            assert "@" not in line


def _fix_now(monkeypatch, fixed_now: dt.datetime) -> None:
    class _FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(CS.dt, "datetime", _FixedDateTime)


def test_render_unified_injects_events_skips_fetch(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(
        CS,
        "fetch_upcoming_events",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("fetch_upcoming_events must not be called when events= given")
        ),
    )
    monkeypatch.setattr(CS, "ROOT", tmp_path)

    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    today = fixed_now.date().isoformat()

    con = _full_db([{"slug": "injected", "title": "주입된 태스크", "due": today}])
    events = [{"summary": "회의", "start": f"{today}T10:00:00", "end": f"{today}T11:00:00",
               "all_day": False, "location": None}]

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=events)

    assert "회의" in out
    assert "주입된 태스크" in out


def test_render_unified_priority_icon_thresholds(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    today = fixed_now.date()

    rows = [
        {"slug": "red", "title": "Red", "priority": 90, "due": (today + dt.timedelta(days=1)).isoformat()},
        {"slug": "yellow", "title": "Yellow", "priority": 70, "due": (today + dt.timedelta(days=2)).isoformat()},
        {"slug": "purple", "title": "Purple", "priority": 50, "due": (today + dt.timedelta(days=3)).isoformat()},
        {"slug": "green", "title": "Green", "priority": 20, "due": (today + dt.timedelta(days=4)).isoformat()},
    ]
    con = _full_db(rows)

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=[])

    assert "🔴" in out
    assert "🟡" in out
    assert "🟣" in out
    assert "🟢" in out


def test_render_unified_overdue_vs_undated(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    yesterday = (fixed_now.date() - dt.timedelta(days=1)).isoformat()

    rows = [
        {"slug": "late", "title": "Late Task", "due": yesterday},
        {"slug": "someday", "title": "Someday Task", "due": None},
    ]
    con = _full_db(rows)

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=[])

    assert "### 🚨 Overdue" in out
    overdue_block = out.split("### 🚨 Overdue", 1)[1].split("###", 1)[0]
    assert "Late Task" in overdue_block

    # Undated tasks are never placed in a date section nor the overdue block,
    # but they still show up in the overall priority view (not filtered out).
    assert "Someday Task" not in overdue_block
    assert "### 🔥 전체 우선순위 뷰" in out
    priority_view_block = out.split("### 🔥 전체 우선순위 뷰", 1)[1]
    assert "Someday Task" in priority_view_block


def test_render_unified_composite_score_orders_priority_view(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    today = fixed_now.date()

    rows = [
        {"slug": "far", "title": "Far Due", "priority": 50, "due": (today + dt.timedelta(days=20)).isoformat()},
        {"slug": "near", "title": "Near Due", "priority": 50, "due": (today + dt.timedelta(days=1)).isoformat()},
    ]
    con = _full_db(rows)

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=[])

    priority_view_block = out.split("### 🔥 전체 우선순위 뷰", 1)[1]
    assert priority_view_block.index("Near Due") < priority_view_block.index("Far Due")


def test_render_unified_parent_link_and_is_parent_excluded(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    today = fixed_now.date().isoformat()

    child_path = _write_task_md(tmp_path, "child", parent="[[parent-slug]]", due=f'"{today}"')
    parent_path = _write_task_md(tmp_path, "parent", is_parent="true", due=f'"{today}"')

    rows = [
        {"slug": "child", "title": "Child Task", "path": child_path, "due": today},
        {"slug": "parent-slug", "title": "Parent Task", "path": parent_path, "due": today},
    ]
    con = _full_db(rows)

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=[])

    assert "↑[[Todo/items/parent-slug|parent-slug]]" in out
    priority_view_block = out.split("### 🔥 전체 우선순위 뷰", 1)[1]
    assert "Parent Task" not in priority_view_block


def test_render_unified_calendar_and_todo_share_date_section(tmp_path, monkeypatch):
    _forbid_google_calls(monkeypatch)
    monkeypatch.setattr(CS, "ROOT", tmp_path)
    fixed_now = dt.datetime(2026, 9, 28, 12, 0, 0, tzinfo=KST)
    _fix_now(monkeypatch, fixed_now)
    target_day = (fixed_now.date() + dt.timedelta(days=3)).isoformat()

    con = _full_db([{"slug": "shared-day", "title": "공유된 날짜 태스크", "due": target_day}])
    events = [{"summary": "회의", "start": f"{target_day}T10:00:00", "end": f"{target_day}T11:00:00",
               "all_day": False, "location": None}]

    out = CS.render_unified_markdown("cal", Path("/nope"), Path("/nope"), con, events=events)

    d = dt.date.fromisoformat(target_day)
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]
    section_header = f"### {d.month}/{d.day} ({weekdays[d.weekday()]})"
    assert section_header in out
    section_block = out.split(section_header, 1)[1].split("###", 1)[0]
    assert "- 📅" in section_block and "회의" in section_block
    assert "공유된 날짜 태스크" in section_block


# --- AC2: the event timezone is configuration, not a hard-coded Asia/Seoul ----
# `_event_timezone()` is `paths.timezone()`: MACP_TIMEZONE → the `timezone` key
# of .macp/config.toml → the host's own IANA zone → None. None means the body
# omits `timeZone` entirely and Google applies the calendar's own zone.
#
# TRAP these cases are written around: the gate runs with
# MACP_VAULT_ROOT=vault-template, and the host's /etc/localtime usually answers,
# so clearing MACP_TIMEZONE is NOT enough to reach the None branch — the
# "no zone" cases patch the resolver itself.


def _upsert(events, **kw):
    """`_upsert_event` with everything but the timing fields pinned."""
    fields = dict(scheduled_date=None, scheduled_start=None, scheduled_end=None,
                  due_time=None)
    fields.update(kw)
    CS._upsert_event(_FakeService(events), "cal", "s", "title", "2026-08-10",
                     next_action="", source_path="x.md", **fields)
    return events.inserted[0]


def _no_timezone_configured(monkeypatch):
    monkeypatch.setattr(CS.paths, "timezone", lambda *a, **k: None)


def test_event_timezone_comes_from_the_env(monkeypatch):
    monkeypatch.setenv("MACP_TIMEZONE", "Europe/Berlin")
    body = _upsert(_FakeEvents(), scheduled_start="09:00", scheduled_end="10:00")
    assert body["start"]["timeZone"] == "Europe/Berlin"
    assert body["end"]["timeZone"] == "Europe/Berlin"
    # The dateTime half is untouched by the zone knob.
    assert body["start"]["dateTime"].startswith("2026-08-10T09:00")


def test_event_timezone_comes_from_the_config_key(monkeypatch, tmp_path):
    """The `timezone` key of the vault's .macp/config.toml, read via paths."""
    (tmp_path / ".macp").mkdir()
    (tmp_path / ".macp" / "config.toml").write_text(
        'timezone = "Europe/Berlin"\n', encoding="utf-8")
    monkeypatch.delenv("MACP_TIMEZONE", raising=False)
    monkeypatch.setenv("MACP_VAULT_ROOT", str(tmp_path))
    body = _upsert(_FakeEvents(), scheduled_start="09:00", scheduled_end="10:00")
    assert body["start"]["timeZone"] == "Europe/Berlin"


def test_due_time_event_also_takes_the_configured_timezone(monkeypatch):
    monkeypatch.setenv("MACP_TIMEZONE", "Europe/Berlin")
    body = _upsert(_FakeEvents(), due_time="14:30")
    assert body["start"]["timeZone"] == "Europe/Berlin"
    assert body["end"]["timeZone"] == "Europe/Berlin"
    assert body["start"]["dateTime"].startswith("2026-08-10T14:30")


def test_no_configured_timezone_omits_the_key_entirely(monkeypatch):
    """"No key → host local" is observed as the ABSENCE of `timeZone`: Google
    then applies the calendar's own timezone. Never a guessed region."""
    _no_timezone_configured(monkeypatch)
    body = _upsert(_FakeEvents(), scheduled_start="09:00", scheduled_end="10:00")
    assert "timeZone" not in body["start"]
    assert "timeZone" not in body["end"]
    assert body["start"]["dateTime"].startswith("2026-08-10T09:00")


def test_no_configured_timezone_omits_the_key_on_the_due_time_path(monkeypatch):
    _no_timezone_configured(monkeypatch)
    body = _upsert(_FakeEvents(), due_time="14:30")
    assert "timeZone" not in body["start"]
    assert "timeZone" not in body["end"]


def test_all_day_event_never_carried_a_timezone(monkeypatch):
    """Invariance: the all-day branch uses `date`, not `dateTime`, and the zone
    knob must not start adding a key there."""
    monkeypatch.setenv("MACP_TIMEZONE", "Europe/Berlin")
    body = _upsert(_FakeEvents())
    assert body["start"] == {"date": "2026-08-10"}
    assert body["end"] == {"date": "2026-08-11"}


def test_event_tzinfo_uses_the_configured_zone(monkeypatch):
    monkeypatch.setenv("MACP_TIMEZONE", "Europe/Berlin")
    offset = dt.datetime(2026, 1, 15, tzinfo=CS._event_tzinfo()).utcoffset()
    assert offset == dt.timedelta(hours=1)        # CET in January


def test_event_tzinfo_falls_back_to_the_host_zone_on_an_unknown_name(monkeypatch):
    """A bad name must not raise inside a daemon tick; the clock arithmetic
    call sites need an aware datetime and have no "say nothing" option."""
    monkeypatch.setenv("MACP_TIMEZONE", "Not/AZone")
    assert CS._event_tzinfo() == dt.datetime.now().astimezone().tzinfo


class _RecordingEvents(_FakeEvents):
    def __init__(self):
        super().__init__()
        self.list_kw: list[dict] = []

    def list(self, **kw):
        self.list_kw.append(kw)
        return super().list(**kw)


def _fetch(monkeypatch, events):
    monkeypatch.setattr(CS, "load_credentials", lambda *a, **k: object())
    monkeypatch.setattr(CS, "build", lambda *a, **k: _FakeService(events))
    return CS.fetch_upcoming_events("cal", Path("/nope"), Path("/nope"))


def test_fetch_passes_the_configured_timezone_to_the_api(monkeypatch):
    monkeypatch.setenv("MACP_TIMEZONE", "Europe/Berlin")
    events = _RecordingEvents()
    _fetch(monkeypatch, events)
    assert events.list_kw[0]["timeZone"] == "Europe/Berlin"


def test_fetch_omits_the_timezone_argument_when_nothing_is_configured(monkeypatch):
    _no_timezone_configured(monkeypatch)
    events = _RecordingEvents()
    _fetch(monkeypatch, events)
    assert "timeZone" not in events.list_kw[0]


if __name__ == "__main__":
    unittest.main()


# --- two-way sync (2026-10-27) ------------------------------------------------
# Before: every md change deleted and re-inserted every event, so a time moved in
# the calendar app snapped back within minutes. Now the event remembers what macp
# last wrote; calendar-side edits flow into the md's `scheduled:`.

class _TwoWayEvents(_FakeEvents):
    def __init__(self, existing=None):
        super().__init__(existing)
        self.patched: list[tuple[str, dict]] = []

    def patch(self, calendarId, eventId, body):
        self.patched.append((eventId, body))
        for e in self.existing:
            if e["id"] == eventId:
                e.update({k: v for k, v in body.items()})
        return self._Req({})


def _task_md(tmp_path, slug, scheduled):
    p = tmp_path / f"{slug}.md"
    p.write_text(
        "---\nstatus: open\ndue: 2026-11-02\nupdated: 2026-10-20\n"
        f'scheduled: "{scheduled}"\n---\n\n# t\n\n## Progress Log\n\n- 2026-10-20: made\n',
        encoding="utf-8")
    return p


def _two_way(monkeypatch, tmp_path, scheduled, existing):
    monkeypatch.setattr(CS, "_event_timezone", lambda: "Asia/Seoul")
    p = _task_md(tmp_path, "t1", scheduled)
    con = _db([("t1", "Task one", "2026-11-02", "na", str(p), "open", None)])
    ev = _TwoWayEvents(existing)
    _sync(con, ev)
    return p, ev


def _seoul(day, hm):
    return {"dateTime": f"{day}T{hm}:00+09:00", "timeZone": "Asia/Seoul"}


def _existing(start, end, base_start, base_end, updated="2026-10-21T00:00:00Z"):
    priv = {"todo_slug": "t1"}
    if base_start:
        priv.update(macp_start=base_start, macp_end=base_end)
    return {"id": "e1", "_slug": "t1", "start": start, "end": end, "summary": "Task one",
            "description": "slug: t1\nnext_action: na\nsource: X", "updated": updated,
            "extendedProperties": {"private": priv}}


def test_new_task_is_inserted_with_a_baseline(monkeypatch, tmp_path):
    _, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 10:00~11:00", [])
    (body,) = ev.inserted
    priv = body["extendedProperties"]["private"]
    assert priv["macp_start"] == "T:2026-11-02T01:00" and priv["macp_end"] == "T:2026-11-02T02:00"


def test_calendar_edit_is_pulled_into_md_and_not_reverted(monkeypatch, tmp_path):
    # macp wrote 10:00~11:00; the user moved it to 14:00~15:30 in the calendar app.
    moved = _existing(_seoul("2026-11-03", "14:00"), _seoul("2026-11-03", "15:30"),
                      "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 10:00~11:00", [moved])
    text = p.read_text(encoding="utf-8")
    assert 'scheduled: "2026-11-03 14:00~15:30"' in text
    assert "캘린더에서 일정을 옮겨" in text
    assert not ev.inserted and not ev.deleted                 # no delete+re-insert any more
    (_, body), = ev.patched
    assert body["start"]["dateTime"].startswith("2026-11-03T14:00")
    # second pass: md == calendar == baseline → no write (no ping-pong)
    con = _db([("t1", "Task one", "2026-11-02", "na", str(p), "open", None)])
    ev2 = _TwoWayEvents([ev.existing[0] | {"description": body["description"]}])
    _sync(con, ev2)
    assert not ev2.patched and not ev2.inserted and not ev2.deleted


def test_md_edit_patches_the_event(monkeypatch, tmp_path):
    same = _existing(_seoul("2026-11-02", "10:00"), _seoul("2026-11-02", "11:00"),
                     "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 16:00~17:00", [same])
    (_, body), = ev.patched
    assert body["start"]["dateTime"].startswith("2026-11-02T16:00")
    assert 'scheduled: "2026-11-02 16:00~17:00"' in p.read_text(encoding="utf-8")


def test_unchanged_event_makes_no_api_write(monkeypatch, tmp_path):
    same = _existing(_seoul("2026-11-02", "10:00"), _seoul("2026-11-02", "11:00"),
                     "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    same["description"] = f"slug: t1\nnext_action: na\nsource: {tmp_path / 't1.md'}"
    _, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 10:00~11:00", [same])
    assert not ev.patched and not ev.inserted and not ev.deleted


def test_both_changed_later_edit_wins(monkeypatch, tmp_path):
    moved_old = _existing(_seoul("2026-11-03", "14:00"), _seoul("2026-11-03", "15:00"),
                          "T:2026-11-02T01:00", "T:2026-11-02T02:00",
                          updated="2000-01-01T00:00:00Z")         # older than the md
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 16:00~17:00", [moved_old])
    assert 'scheduled: "2026-11-02 16:00~17:00"' in p.read_text(encoding="utf-8")
    (_, body), = ev.patched
    assert body["start"]["dateTime"].startswith("2026-11-02T16:00")   # md won

    moved_new = _existing(_seoul("2026-11-03", "14:00"), _seoul("2026-11-03", "15:00"),
                          "T:2026-11-02T01:00", "T:2026-11-02T02:00",
                          updated="2999-01-01T00:00:00Z")         # newer than the md
    p2, ev2 = _two_way(monkeypatch, tmp_path, "2026-11-02 16:00~17:00", [moved_new])
    assert 'scheduled: "2026-11-03 14:00~15:00"' in p2.read_text(encoding="utf-8")


def test_legacy_event_without_baseline_takes_md_once(monkeypatch, tmp_path):
    legacy = _existing(_seoul("2026-11-03", "14:00"), _seoul("2026-11-03", "15:00"), None, None)
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 10:00~11:00", [legacy])
    (_, body), = ev.patched
    assert body["extendedProperties"]["private"]["macp_start"] == "T:2026-11-02T01:00"
    assert 'scheduled: "2026-11-02 10:00~11:00"' in p.read_text(encoding="utf-8")


def test_all_day_move_pulls_a_date(monkeypatch, tmp_path):
    moved = _existing({"date": "2026-11-05"}, {"date": "2026-11-06"},
                      "D:2026-11-02", "D:2026-11-03")
    p, _ = _two_way(monkeypatch, tmp_path, "2026-11-02", [moved])
    assert 'scheduled: "2026-11-05"' in p.read_text(encoding="utf-8")


# --- shapes the md cannot express (multi-day all-day, overnight timed) --------
# `scheduled:` holds one day (+ an optional same-day time range). A pulled
# multi-day or midnight-spanning event is written to the md lossily, and the
# next tick used to read that lossy md as an md edit and patch the event back
# to one day. Each round trip below checks BOTH halves of "no ping-pong": the
# event is not patched again AND the md is not rewritten again.

def _second_pass(p, ev, title="Task one"):
    con = _db([("t1", title, "2026-11-02", "na", str(p), "open", None)])
    ev2 = _TwoWayEvents([ev.existing[0]])
    _sync(con, ev2)
    return ev2


def test_multi_day_all_day_edit_survives_the_round_trip(monkeypatch, tmp_path):
    moved = _existing({"date": "2026-11-05"}, {"date": "2026-11-08"},
                      "D:2026-11-02", "D:2026-11-03")
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02", [moved])
    assert 'scheduled: "2026-11-05"' in p.read_text(encoding="utf-8")
    (_, body), = ev.patched
    assert body["start"] == {"date": "2026-11-05"} and body["end"] == {"date": "2026-11-08"}
    before = p.read_text(encoding="utf-8")

    ev2 = _second_pass(p, ev)
    assert not ev2.patched and not ev2.inserted and not ev2.deleted
    assert p.read_text(encoding="utf-8") == before
    assert ev2.existing[0]["end"] == {"date": "2026-11-08"}


def test_overnight_timed_edit_survives_the_round_trip(monkeypatch, tmp_path):
    moved = _existing(_seoul("2026-11-03", "23:00"), _seoul("2026-11-04", "01:00"),
                      "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 10:00~11:00", [moved])
    assert 'scheduled: "2026-11-03"' in p.read_text(encoding="utf-8")
    (_, body), = ev.patched
    assert body["start"]["dateTime"].startswith("2026-11-03T23:00")
    assert body["end"]["dateTime"].startswith("2026-11-04T01:00")
    before = p.read_text(encoding="utf-8")

    ev2 = _second_pass(p, ev)
    assert not ev2.patched and not ev2.inserted and not ev2.deleted
    assert p.read_text(encoding="utf-8") == before


def test_title_change_after_pull_keeps_the_calendar_shape(monkeypatch, tmp_path):
    moved = _existing({"date": "2026-11-05"}, {"date": "2026-11-08"},
                      "D:2026-11-02", "D:2026-11-03")
    p, ev = _two_way(monkeypatch, tmp_path, "2026-11-02", [moved])
    before = p.read_text(encoding="utf-8")

    ev2 = _second_pass(p, ev, title="Task one renamed")
    (_, body), = ev2.patched
    assert body["summary"] == "Task one renamed"
    assert body["start"] == {"date": "2026-11-05"} and body["end"] == {"date": "2026-11-08"}
    assert p.read_text(encoding="utf-8") == before
    # ...and the text-only patch leaves a steady state behind.
    ev3 = _second_pass(p, ev2, title="Task one renamed")
    assert not ev3.patched and p.read_text(encoding="utf-8") == before


def test_overnight_pull_without_due_projects_from_the_new_scheduled_date(monkeypatch, tmp_path):
    """No `due:` → the scheduled date stands in for it, and `due_time` hangs the
    1h block on that date. The pull moves `scheduled:`, so the md-side baseline
    must be projected from the NEW date or the next tick reverts once."""
    monkeypatch.setattr(CS, "_event_timezone", lambda: "Asia/Seoul")
    p = tmp_path / "t1.md"
    p.write_text(
        "---\nstatus: open\ndue: -\nupdated: 2026-10-20\ndue_time: 09:00\n"
        'scheduled: "2026-11-02"\n---\n\n# t\n\n## Progress Log\n\n- 2026-10-20: made\n',
        encoding="utf-8")
    moved = _existing(_seoul("2026-11-03", "23:00"), _seoul("2026-11-04", "01:00"),
                      "T:2026-11-02T00:00", "T:2026-11-02T01:00")
    con = _db([("t1", "Task one", "-", "na", str(p), "open", None)])
    ev = _TwoWayEvents([moved])
    _sync(con, ev)
    assert 'scheduled: "2026-11-03"' in p.read_text(encoding="utf-8")
    assert len(ev.patched) == 1
    before = p.read_text(encoding="utf-8")

    con = _db([("t1", "Task one", "-", "na", str(p), "open", None)])
    ev2 = _TwoWayEvents([ev.existing[0]])
    _sync(con, ev2)
    assert not ev2.patched and not ev2.inserted and not ev2.deleted
    assert p.read_text(encoding="utf-8") == before


def test_pulled_progress_log_line_lands_in_its_section(monkeypatch, tmp_path):
    monkeypatch.setattr(CS, "_event_timezone", lambda: "Asia/Seoul")
    p = tmp_path / "t1.md"
    p.write_text(
        "---\nstatus: open\ndue: 2026-11-02\nupdated: 2026-10-20\n"
        'scheduled: "2026-11-02 10:00~11:00"\n---\n\n# t\n\n'
        "## Progress Log\n\n- 2026-10-20: made\n\n## Notes\n\nkeep\n",
        encoding="utf-8")
    con = _db([("t1", "Task one", "2026-11-02", "na", str(p), "open", None)])
    moved = _existing(_seoul("2026-11-03", "14:00"), _seoul("2026-11-03", "15:30"),
                      "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    _sync(con, _TwoWayEvents([moved]))

    text = p.read_text(encoding="utf-8")
    assert text.count("캘린더에서 일정을 옮겨") == 1
    made = text.index("- 2026-10-20: made")
    logged = text.index("캘린더에서 일정을 옮겨")
    notes = text.index("## Notes")
    assert made < logged < notes
    assert text.endswith("## Notes\n\nkeep\n")


def test_write_scheduled_without_progress_log_adds_no_line(tmp_path):
    p = tmp_path / "t1.md"
    p.write_text('---\nstatus: open\nscheduled: "2026-11-02"\n---\n\n# t\n\nbody\n',
                 encoding="utf-8")
    CS._write_scheduled(str(p), "2026-11-05")
    text = p.read_text(encoding="utf-8")
    assert 'scheduled: "2026-11-05"' in text
    assert "캘린더에서 일정을 옮겨" not in text
    assert text.endswith("# t\n\nbody\n")


def test_canon_treats_offset_and_timezone_forms_alike(monkeypatch):
    monkeypatch.setattr(CS, "_event_timezone", lambda: "Asia/Seoul")
    a = CS._canon({"dateTime": "2026-11-02T10:00:00+09:00"})
    b = CS._canon({"dateTime": "2026-11-02T10:00:00", "timeZone": "Asia/Seoul"})
    c = CS._canon({"dateTime": "2026-11-02T01:00:00Z"})
    assert a == b == c == "T:2026-11-02T01:00"


# --- shape change: all-day <-> timed (2026-11-03) ------------------------------
# Google's patch merges the start/end maps, so a body with only `dateTime` left the
# event's old `date` in place and the API answered 400 "Invalid start time" on every
# tick. The patch must null the key of the other shape.

def test_md_edit_from_all_day_to_timed_nulls_the_stale_date(monkeypatch, tmp_path):
    all_day = _existing({"date": "2026-11-02"}, {"date": "2026-11-03"},
                        "D:2026-11-02", "D:2026-11-03")
    _, ev = _two_way(monkeypatch, tmp_path, "2026-11-02 14:00~16:00", [all_day])
    (_, body), = ev.patched
    assert body["start"]["dateTime"].startswith("2026-11-02T14:00")
    assert body["start"]["date"] is None and body["end"]["date"] is None


def test_md_edit_from_timed_to_all_day_nulls_the_stale_datetime(monkeypatch, tmp_path):
    timed = _existing(_seoul("2026-11-02", "10:00"), _seoul("2026-11-02", "11:00"),
                      "T:2026-11-02T01:00", "T:2026-11-02T02:00")
    _, ev = _two_way(monkeypatch, tmp_path, "2026-11-04", [timed])
    (_, body), = ev.patched
    assert body["start"]["date"] == "2026-11-04"
    assert body["start"]["dateTime"] is None and body["end"]["dateTime"] is None
