"""Read-only SQLite connections (leaf module: stdlib only).

A f-string ``file:{path}?mode=ro`` breaks when the path holds ``#``/``?``/``%``:
SQLite cuts the URI there, drops ``mode=ro`` and silently creates a new empty
database at the truncated path. ``Path.as_uri()`` percent-escapes the path.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

# How long a todo.db reader waits for a writer to let go of the file. The md ->
# todo.db import (`cli.import_markdown_to_db`) blocks readers for seconds on a
# loaded host; sqlite3's default 5 s wait gave up and killed the whole
# orchestrator tick (2026-12-22, 12 times in two hours).
RO_TIMEOUT_S = 30.0


def ro_uri(db_path: str | Path) -> str:
    """``file:`` URI for *db_path* that opens read-only, path properly escaped."""
    return Path(db_path).resolve().as_uri() + "?mode=ro"


def connect_ro(db_path: str | Path) -> sqlite3.Connection:
    """Read-only connection to *db_path* that waits up to RO_TIMEOUT_S for a lock."""
    return sqlite3.connect(ro_uri(db_path), uri=True, timeout=RO_TIMEOUT_S)
