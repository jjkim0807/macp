"""The tick must outlive a todo-sync write that holds todo.db locked.

2026-12-22: under load the md -> todo.db import kept the file locked for longer
than sqlite3's default 5 s wait, `load_dispatchable` raised "database is locked"
and the whole tick (dispatch, beta sweep) was lost, 12 times in two hours.
"""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from todo_system import cli, sqlite_ro
from todo_system.orchestrator import tasks

LOCK_S = 8.0        # longer than sqlite3.connect's default timeout (5 s)
ORCHESTRATOR = Path(tasks.__file__).resolve().parent


class LockedTodoDbTest(unittest.TestCase):
    def test_load_dispatchable_waits_out_an_exclusive_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "todo.db"
            con = cli.db_connect(db)
            cli.init_db(con)
            con.execute(
                "INSERT INTO tasks (slug, title, path, status, worker_mode, imported_at) "
                "VALUES ('t-1', 'T', '', 'open', 'auto', '2026-12-22')")
            con.commit()
            con.close()

            locked = threading.Event()

            def hold() -> None:
                writer = sqlite3.connect(db, isolation_level=None)
                try:
                    writer.execute("BEGIN EXCLUSIVE")
                    locked.set()
                    time.sleep(LOCK_S)
                    writer.execute("ROLLBACK")
                finally:
                    writer.close()

            holder = threading.Thread(target=hold)
            holder.start()
            try:
                self.assertTrue(locked.wait(10))
                started = time.monotonic()
                found = tasks.load_dispatchable(db)
                waited = time.monotonic() - started
            finally:
                holder.join()
        self.assertEqual([t.slug for t in found], ["t-1"])
        self.assertGreater(waited, 5.0)     # it really sat behind the lock


class OneReadConnectionTest(unittest.TestCase):
    def test_todo_db_readers_all_use_connect_ro(self) -> None:
        # related_context reads Memory/relations.sqlite, not todo.db.
        files = [p for p in ORCHESTRATOR.glob("*.py") if p.name != "related_context.py"]
        files.append(ORCHESTRATOR.parent / "task_deps.py")
        own = [p.name for p in files if "sqlite3.connect(" in p.read_text(encoding="utf-8")]
        self.assertEqual(own, [], "open todo.db with sqlite_ro.connect_ro")

    def test_wait_is_longer_than_the_lock_seen_under_load(self) -> None:
        self.assertGreater(sqlite_ro.RO_TIMEOUT_S, LOCK_S)


if __name__ == "__main__":
    unittest.main()
