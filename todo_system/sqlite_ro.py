"""Read-only SQLite URI builder (leaf module: stdlib only).

A f-string ``file:{path}?mode=ro`` breaks when the path holds ``#``/``?``/``%``:
SQLite cuts the URI there, drops ``mode=ro`` and silently creates a new empty
database at the truncated path. ``Path.as_uri()`` percent-escapes the path.
"""
from __future__ import annotations

from pathlib import Path


def ro_uri(db_path: str | Path) -> str:
    """``file:`` URI for *db_path* that opens read-only, path properly escaped."""
    return Path(db_path).resolve().as_uri() + "?mode=ro"
