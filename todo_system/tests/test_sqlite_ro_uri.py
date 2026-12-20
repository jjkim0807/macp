"""ro_uri: a vault path with `#`/`?`/`%` must still open mode=ro (no stray file)."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from todo_system.orchestrator import tasks
from todo_system.sqlite_ro import ro_uri


def _make_db(db: Path) -> None:
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE tasks (slug TEXT, title TEXT, path TEXT, outcome TEXT, "
        "next_action TEXT, tags TEXT, worker_mode TEXT, status TEXT, "
        "is_parent INTEGER DEFAULT 0)"
    )
    con.commit()
    con.close()


class RoUriEscapeTest(unittest.TestCase):
    def _check(self, dirname: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            db = parent / dirname / "Todo" / "todo.db"
            _make_db(db)
            before = sorted(p.name for p in parent.iterdir())
            tasks.load_dispatchable(db)  # no OperationalError
            self.assertEqual(sorted(p.name for p in parent.iterdir()), before)

    def test_hash_in_path(self) -> None:
        self._check("v#1")

    def test_percent_in_path(self) -> None:
        self._check("v%41")

    def test_question_mark_in_path(self) -> None:
        self._check("v?x")

    def test_connection_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "a#b" / "todo.db"
            _make_db(db)
            con = sqlite3.connect(ro_uri(db), uri=True)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    con.execute("INSERT INTO tasks (slug) VALUES ('x')")
            finally:
                con.close()


if __name__ == "__main__":
    unittest.main()
