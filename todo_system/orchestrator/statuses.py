"""The one definition of "this task is closed".

A task md may record a cancelled task as `cancelled` (two l's, the engine's own
spelling) or `canceled` (one l, the US spelling a human sometimes
writes). Both mean closed. Before this module every caller kept its own copy of
the set, and several copies knew only `cancelled` — so a `canceled` task's failed
queue entry was auto-retried, and dashboard/metrics counts left it out.

This is a dependency-free leaf on purpose: `tasks` imports `repos` and
`orchestrator.orchestrator`, so neither can import `tasks` for the set without a cycle.
They (and `worker`, `metrics`, `state_store`, the dashboard) import this module
instead; `tasks` re-exports the names as the public `tasks.CLOSED_STATUSES` /
`tasks.is_closed`.

`done`-only checks ("did it finish?", the `done` count) are a different question
and do not use this.
"""

from __future__ import annotations

# Ordered tuples are the source: a frozenset has no stable iteration order, and
# the SQL fragments below must render byte-identically every run.
_CLOSED_ORDER = ("done", "cancelled", "canceled")
_CANCELLED_ORDER = ("cancelled", "canceled")

CLOSED_STATUSES = frozenset(_CLOSED_ORDER)
CANCELLED_STATUSES = frozenset(_CANCELLED_ORDER)

# The open side: a task that is still alive. `open` is the only runnable one;
# `waiting` / `blocked` are alive but parked (NOW/FOCUS list them, `cli set
# --status` writes them). Kept here rather than in `discovery`, which resolves
# the vault root at import time and so cannot be imported by `task_validate`.
_OPEN_ORDER = ("open", "waiting", "blocked")
OPEN_STATUSES = frozenset(_OPEN_ORDER)

# Every status the engine knows. Anything else is a typo the engine treats as
# neither open nor closed — the task silently drops out of every queue.
KNOWN_STATUSES = OPEN_STATUSES | CLOSED_STATUSES


def _sql_list(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


# For `LOWER(status) IN <...>` — "('done', 'cancelled', 'canceled')".
CLOSED_STATUSES_SQL = _sql_list(_CLOSED_ORDER)
CANCELLED_STATUSES_SQL = _sql_list(_CANCELLED_ORDER)


def _norm(status: object) -> str:
    return str(status or "").strip().lower()


def is_closed(status: object) -> bool:
    """True for done / cancelled / canceled (case- and whitespace-insensitive).
    None, "" and any open state are not closed."""
    return _norm(status) in CLOSED_STATUSES


def is_cancelled(status: object) -> bool:
    """True for cancelled / canceled (case- and whitespace-insensitive)."""
    return _norm(status) in CANCELLED_STATUSES
