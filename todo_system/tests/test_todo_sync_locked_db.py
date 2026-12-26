"""The todo-sync daemon must outlive another program's write lock on todo.db.

2026-12-25: twice in one day the md -> todo.db import ran into a lock that
outlasted sqlite3's wait, ``database is locked`` left ``cmd_daemon`` and the
service died until systemd restarted it 30 s later.

These tests run the real ``cmd_daemon`` loop on a tmp vault. ``time.sleep`` is
the loop's only pause, so each test scripts what the rest of the world does
during each pause; the end of the script stops the daemon like Ctrl-C does.
The connection's lock wait is cut to 50 ms.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from todo_system import cli, sqlite_ro, worker

LOCK_WAIT_MS = 50


class World:
    """A tmp vault, a second program that can lock its todo.db, and the daemon."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.items = root / "Todo" / "items"
        self.items.mkdir(parents=True)
        self.db = root / "Todo" / "todo.db"
        self.heartbeat = root / "todo_sync_heartbeat"
        self.other = sqlite3.connect(self.db, isolation_level=None, timeout=0)
        self.mp = monkeypatch
        self.sleeps = 0

        monkeypatch.setattr(cli, "ROOT", root)
        monkeypatch.setattr(cli, "TODO_DIR", root / "Todo")
        monkeypatch.setattr(cli, "ITEMS_DIR", self.items)
        monkeypatch.setattr(worker, "TODO_SYNC_HEARTBEAT_PATH", self.heartbeat)
        # Steps after the import that this file is not about.
        monkeypatch.setattr(worker, "scan_queue", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_graph_memory", SimpleNamespace())

        real_connect = cli.db_connect

        def quick_connect(*args, **kwargs):
            con = real_connect(*args, **kwargs)
            con.execute(f"PRAGMA busy_timeout = {LOCK_WAIT_MS}")
            return con

        monkeypatch.setattr(cli, "db_connect", quick_connect)

    def write(self, slug: str, *, title: str = "T", status: str = "open", steps: int = 1) -> Path:
        path = self.items / f"{slug}.md"
        boxes = [f"- [ ] step {n}" for n in range(1, steps + 1)]
        path.write_text(
            "\n".join(["---", f"status: {status}", "---", "", f"# {title}", "", *boxes, ""]),
            encoding="utf-8",
        )
        return path

    def init_schema(self) -> None:
        con = cli.db_connect(self.db)
        cli.init_db(con)
        con.close()

    def lock(self, mode: str = "IMMEDIATE") -> None:
        self.other.execute(f"BEGIN {mode}")

    def unlock(self) -> None:
        self.other.execute("ROLLBACK")

    def assert_nobody_holds_the_write_lock(self) -> None:
        self.lock()
        self.unlock()

    def titles(self) -> dict[str, str]:
        return dict(self.other.execute("SELECT slug, title FROM tasks").fetchall())

    def run_daemon(self, *pauses: Callable[[], None]) -> int:
        script = iter(pauses)

        def sleep(_seconds: float) -> None:
            self.sleeps += 1
            step = next(script, None)
            if step is None:
                raise KeyboardInterrupt
            step()

        self.mp.setattr(cli, "time", SimpleNamespace(sleep=sleep, monotonic=time.monotonic))
        args = cli.build_parser().parse_args(["--db", str(self.db), "daemon"])
        return cli.cmd_daemon(args)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    w = World(tmp_path / "vault", monkeypatch)
    yield w
    w.other.close()


def _retry_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if "database is locked" in line]


def test_daemon_retries_a_change_that_met_a_locked_db(world: World, capsys) -> None:
    world.write("a", title="Old")

    def change_while_locked() -> None:
        world.write("a", title="New title")
        world.write("b", title="B")
        world.lock()

    def still_locked() -> None:
        assert not world.heartbeat.exists()
        assert len(_retry_lines(capsys.readouterr().out)) == 1

    def unlock() -> None:
        assert not world.heartbeat.exists()
        assert len(_retry_lines(capsys.readouterr().out)) == 1
        world.unlock()

    def saved() -> None:
        assert world.titles() == {"a": "New title", "b": "B"}
        assert not world.heartbeat.exists()
        capsys.readouterr()

    def quiet() -> None:
        # Saved once: the retry does not go on after it worked.
        assert "synced" not in capsys.readouterr().out

    assert world.run_daemon(change_while_locked, still_locked, unlock, saved, quiet) == 0


def test_failed_save_leaves_no_half_written_rows_and_no_lock(world: World) -> None:
    """A reader's open transaction lets every row write through and stops only
    the COMMIT, so the failed save has the whole import pending."""
    world.write("a", title="Old a")
    world.write("b", title="Old b")

    def change_under_a_reader() -> None:
        world.write("a", title="New a")
        (world.items / "b.md").unlink()
        world.other.execute("BEGIN")
        world.other.execute("SELECT count(*) FROM tasks").fetchone()

    def reader_leaves() -> None:
        world.other.execute("COMMIT")
        world.assert_nobody_holds_the_write_lock()
        assert world.titles() == {"a": "Old a", "b": "Old b"}
        assert not world.heartbeat.exists()

    def saved() -> None:
        assert world.titles() == {"a": "New a"}

    assert world.run_daemon(change_under_a_reader, reader_leaves, saved) == 0


def test_locked_day_change_is_retried_without_any_md_change(world: World, monkeypatch, capsys) -> None:
    world.write("a")
    clock = {"today": dt.date(2026, 12, 25)}

    class FakeDate(dt.date):
        @classmethod
        def today(cls):
            return clock["today"]

    monkeypatch.setattr(cli, "dt", SimpleNamespace(
        date=FakeDate, datetime=dt.datetime, timedelta=dt.timedelta))

    def midnight_while_locked() -> None:
        clock["today"] = dt.date(2026, 12, 26)
        world.lock()

    def unlock() -> None:
        capsys.readouterr()
        world.unlock()

    def saved() -> None:
        assert "synced 1 tasks" in capsys.readouterr().out

    assert world.run_daemon(midnight_while_locked, unlock, saved) == 0


@pytest.mark.parametrize("schema_exists", [False, True], ids=["init_db", "first-import"])
def test_daemon_waits_out_a_lock_at_startup(world: World, capsys, schema_exists: bool) -> None:
    if schema_exists:                 # init_db writes nothing; the import meets the lock
        world.init_schema()
    world.write("a", title="Before")
    world.lock()

    def change_and_unlock() -> None:
        assert len(_retry_lines(capsys.readouterr().out)) == 1
        assert not world.heartbeat.exists()
        world.write("a", title="Changed while waiting")
        world.unlock()

    def started() -> None:
        assert world.titles() == {"a": "Changed while waiting"}
        assert not world.heartbeat.exists()
        assert "initial sync: 1 tasks" in capsys.readouterr().out

    assert world.run_daemon(change_and_unlock, started) == 0


def test_md_changed_right_after_the_first_import_is_not_missed(world: World, monkeypatch) -> None:
    world.write("a", title="Before")
    real_sync = cli.sync_dashboard_note
    edits = [lambda: world.write("a", title="Edited during startup")]

    def edit_then_sync(con, **kwargs) -> None:
        if edits:
            edits.pop()()
        real_sync(con, **kwargs)

    monkeypatch.setattr(cli, "sync_dashboard_note", edit_then_sync)

    def nothing() -> None:
        pass

    def saved() -> None:
        assert world.titles() == {"a": "Edited during startup"}

    assert world.run_daemon(nothing, saved) == 0


def test_daemon_gives_up_after_a_bounded_number_of_locked_saves(world: World) -> None:
    world.write("a")

    def change_and_lock() -> None:
        world.write("a", title="New")
        world.lock()

    pauses = [change_and_lock] + [lambda: None] * (cli.DAEMON_LOCK_MAX_ATTEMPTS + 5)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        world.run_daemon(*pauses)
    assert world.sleeps == cli.DAEMON_LOCK_MAX_ATTEMPTS
    assert not world.heartbeat.exists()


def test_daemon_gives_up_when_the_db_stays_locked_at_startup(world: World) -> None:
    world.lock()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        world.run_daemon(*[lambda: None] * (cli.DAEMON_LOCK_MAX_ATTEMPTS + 5))
    assert world.sleeps == cli.DAEMON_LOCK_MAX_ATTEMPTS - 1


def test_a_successful_save_resets_the_give_up_count(world: World) -> None:
    world.write("a")
    n = 0

    def change_and_lock() -> None:
        nonlocal n
        n += 1
        world.write("a", title=f"Round {n}")
        world.lock()

    def nothing() -> None:
        pass

    # Each round fails MAX-1 times and then saves; two rounds together exceed MAX.
    one_round = [change_and_lock, *[nothing] * (cli.DAEMON_LOCK_MAX_ATTEMPTS - 2), world.unlock]
    assert world.run_daemon(*one_round, *one_round, nothing) == 0
    assert world.titles() == {"a": "Round 2"}


def test_missing_table_still_ends_the_daemon_at_once(world: World) -> None:
    world.write("a")

    def drop_table() -> None:
        world.other.execute("DROP TABLE tasks")
        world.write("a", title="New")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        world.run_daemon(drop_table, lambda: None)
    assert world.sleeps == 1


def test_corrupt_db_still_ends_the_daemon_at_once(world: World) -> None:
    world.other.close()
    world.db.write_bytes(b"this is not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        world.run_daemon(lambda: None)
    assert world.sleeps == 0


# --- import_markdown_to_db: how long and when it holds the write lock ---------


def test_files_are_read_and_notes_written_outside_the_write_lock(world: World, monkeypatch) -> None:
    world.init_schema()
    for slug in ("a", "b", "c"):
        world.write(slug)
    calls: list[str] = []

    def unlocked(name: str) -> None:
        real = getattr(cli, name)

        def wrapper(*args, **kwargs):
            calls.append(name)
            world.assert_nobody_holds_the_write_lock()
            return real(*args, **kwargs)

        monkeypatch.setattr(cli, name, wrapper)

    for name in ("parse_task_file", "sync_now_note", "sync_focus_note", "sync_dashboard_note"):
        unlocked(name)

    con = cli.db_connect(world.db)
    assert cli.import_markdown_to_db(con) == 3
    con.close()
    assert calls == ["parse_task_file"] * 3 + [
        "sync_now_note", "sync_focus_note", "sync_dashboard_note"]


def test_md_written_while_the_import_waited_is_not_overwritten(world: World, monkeypatch) -> None:
    """The orchestrator writes a task md and then its row. If that lands between
    the import's reads and its write lock, the import must not put the old
    content back, nor delete the row of a task file it had not seen."""
    world.init_schema()
    world.write("a", title="Old", status="open")
    world.write("gone", title="Gone")
    real_parse = cli.parse_task_file
    landed = []

    def parse_then_other_program_writes(path: Path):
        task = real_parse(path)
        if path.stem == "gone" and not landed:
            landed.append(True)
            world.write("a", title="Closed", status="done")
            world.write("new", title="New")
            path.unlink()
        return task

    monkeypatch.setattr(cli, "parse_task_file", parse_then_other_program_writes)
    con = cli.db_connect(world.db)
    assert cli.import_markdown_to_db(con) == 2
    con.close()
    assert world.titles() == {"a": "Closed", "new": "New"}


def test_reimport_replaces_subtasks_through_an_index(world: World) -> None:
    """Without it every task's DELETE scanned the whole subtasks table, which was
    most of the time the import held the write lock."""
    world.init_schema()
    world.write("a", steps=3)
    con = cli.db_connect(world.db)
    cli.import_markdown_to_db(con)
    world.write("a", steps=2)
    cli.import_markdown_to_db(con)
    assert con.execute("SELECT count(*) FROM subtasks").fetchone()[0] == 2
    plan = con.execute("EXPLAIN QUERY PLAN DELETE FROM subtasks WHERE task_id = 1").fetchall()
    con.close()
    assert "USING" in plan[0]["detail"] and "INDEX" in plan[0]["detail"]


def test_writers_wait_as_long_as_readers(tmp_path: Path) -> None:
    con = cli.db_connect(tmp_path / "todo.db")
    assert con.execute("PRAGMA busy_timeout").fetchone()[0] == sqlite_ro.RO_TIMEOUT_S * 1000
    con.close()
