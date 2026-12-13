"""Per-unit outcome state files and the consecutive-failure page.

Why (2026-12-08): ``macp-maintenance.service`` ended ``failed`` 2554 times in a
row over 11 days (an orphaned ``index.lock`` broke browser-pull) and nothing
paged. The vault push stall (35 h) and the planner's 4-day death were the same
shape: a unit failing on every run, each failure one line in a log nobody reads.

The convention — one JSON file per unit under
``<vault>/Worker/_state/unit-health/<unit>.json`` (gitignored):

``unit``                 the unit name (``macp-maintenance``, ``macp-planner`` …)
``last_ts``              epoch seconds of the last recorded run
``last_ok``              whether that run succeeded
``consecutive_failures`` failures in a row, 0 after a success
``first_fail_ts``        epoch seconds the current streak began (None when ok)
``failed_stages``        names of the stages that failed in the last run
``last_error``           the last error line of the last failed run
``notified_ts``          when this unit was last in a page (0 = never)

:func:`record` writes one run. :func:`check` reads EVERY file in the directory
and sends one page listing every unit whose streak reached
:data:`ALERT_AFTER_FAILURES` runs or :data:`ALERT_AFTER_S` seconds, at most once
per :data:`ALERT_COOLDOWN_S` per unit. maintenance records itself and runs the
check each tick, so any other unit that records through the same convention —
the ``record`` CLI below, e.g. from a unit's ``ExecStopPost=`` — rides in the
same page without code here knowing about it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Callable

from . import i18n
from .notify_format import compose_alert

STATE_DIR_REL = Path("Worker") / "_state" / "unit-health"
# Page when a streak reaches this many failed runs...
ALERT_AFTER_FAILURES = 3
# ...or has lasted this long (a 30-minute timer reaches 3 runs only after 90 min)...
ALERT_AFTER_S = 3600
# ...and at most once per unit per this window while it keeps failing.
ALERT_COOLDOWN_S = 6 * 3600

def _now() -> float:
    """The clock record/check read when no ``now`` is passed (a test seam)."""
    return time.time()


_UNIT_RE = re.compile(r"[^A-Za-z0-9_.@-]+")


def default_state_dir() -> Path:
    from . import paths
    return paths.vault_root(start=paths.vault_search_start()) / STATE_DIR_REL


def _file_for(state_dir: Path, unit: str) -> Path:
    name = _UNIT_RE.sub("-", unit).strip("-.") or "unit"
    return state_dir / f"{name}.json"


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def record(unit: str, *, ok: bool, failed_stages: list[str] | tuple[str, ...] = (),
           last_error: str = "", state_dir: Path | None = None,
           now: float | None = None) -> dict:
    """Record one run of ``unit``; returns the state written.

    A success resets the streak (and ``notified_ts``, so the next streak pages
    on its own clock) and prints one recovery line when a streak existed. A
    failure adds one to the streak and keeps its first timestamp.
    """
    state_dir = default_state_dir() if state_dir is None else Path(state_dir)
    now = _now() if now is None else now
    path = _file_for(state_dir, unit)
    prev = _load(path) or {}
    streak = int(_num(prev.get("consecutive_failures"), 0))
    if ok:
        if streak:
            first = _num(prev.get("first_fail_ts"), now)
            print(i18n.t("unit_health.recovered", unit=unit, streak=streak,
                         minutes=int((now - first) // 60)))
        state = {"unit": unit, "last_ts": now, "last_ok": True,
                 "consecutive_failures": 0, "first_fail_ts": None,
                 "failed_stages": [], "last_error": "", "notified_ts": 0}
    else:
        state = {"unit": unit, "last_ts": now, "last_ok": False,
                 "consecutive_failures": streak + 1,
                 "first_fail_ts": (_num(prev.get("first_fail_ts"), now)
                                   if streak and prev.get("first_fail_ts") else now),
                 "failed_stages": list(failed_stages),
                 "last_error": " ".join(str(last_error).split())[:300],
                 "notified_ts": _num(prev.get("notified_ts"), 0)}
    _write(path, state)
    return state


def _failing(state: dict, now: float, alert_after: int, alert_after_s: float) -> bool:
    if state.get("last_ok", True):
        return False
    streak = int(_num(state.get("consecutive_failures"), 0))
    first = _num(state.get("first_fail_ts"), now)
    return streak >= alert_after or (streak > 0 and now - first >= alert_after_s)


def _line(state: dict, now: float) -> str:
    streak = int(_num(state.get("consecutive_failures"), 0))
    minutes = int((now - _num(state.get("first_fail_ts"), now)) // 60)
    stages = ", ".join(state.get("failed_stages") or []) or "-"
    err = state.get("last_error") or "-"
    return i18n.t("unit_health.line", unit=state.get("unit", "?"), streak=streak,
                  minutes=minutes, stages=stages, err=err)


def compose(failing: list[dict], now: float) -> str:
    names = ", ".join(str(s.get("unit", "?")) for s in failing)
    return compose_alert(i18n.t("unit_health.headline", names=names),
                         [_line(s, now) for s in failing])


def check(*, state_dir: Path | None = None, notify: Callable[[str], None],
          now: float | None = None, alert_after: int | None = None,
          alert_after_s: float | None = None, cooldown_s: float | None = None) -> str | None:
    """Page once for every unit whose failure streak is over the bar.

    Reads every ``*.json`` in ``state_dir``. A unit is failing when its last run
    failed and its streak reached ``alert_after`` runs or ``alert_after_s``
    seconds. The page goes out when at least one failing unit has not been in a
    page for ``cooldown_s``; it lists every failing unit (so a second unit is
    not hidden by the first's cooldown) and stamps ``notified_ts`` on each.
    Returns the message sent, or None. A notify that raises is reported and the
    stamps are not written, so the next tick tries again.
    """
    state_dir = default_state_dir() if state_dir is None else Path(state_dir)
    now = _now() if now is None else now
    alert_after = ALERT_AFTER_FAILURES if alert_after is None else alert_after
    alert_after_s = ALERT_AFTER_S if alert_after_s is None else alert_after_s
    cooldown_s = ALERT_COOLDOWN_S if cooldown_s is None else cooldown_s
    try:
        files = sorted(state_dir.glob("*.json"))
    except OSError:
        return None
    failing: list[tuple[Path, dict]] = []
    for path in files:
        state = _load(path)
        if state is not None and _failing(state, now, alert_after, alert_after_s):
            failing.append((path, state))
    if not any(now - _num(s.get("notified_ts"), 0) >= cooldown_s for _p, s in failing):
        return None
    msg = compose([s for _p, s in failing], now)
    notify(msg)
    for path, state in failing:
        state["notified_ts"] = now
        _write(path, state)
    return msg


def _from_systemd() -> tuple[bool, str]:
    """ok/error from the variables systemd sets for ExecStopPost=."""
    result = os.environ.get("SERVICE_RESULT", "")
    code = os.environ.get("EXIT_CODE", "")
    status = os.environ.get("EXIT_STATUS", "")
    return result == "success", f"SERVICE_RESULT={result or '?'} {code}={status}".strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m todo_system.unit_health",
                                 description="unit outcome state files (Worker/_state/unit-health)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="record one run of a unit")
    rec.add_argument("unit")
    group = rec.add_mutually_exclusive_group()
    group.add_argument("--ok", action="store_true")
    group.add_argument("--failed", action="store_true")
    rec.add_argument("--stage", action="append", default=[],
                     help="a failed stage name (repeatable)")
    rec.add_argument("--error", default="", help="the last error line")
    rec.add_argument("--state-dir", type=Path, default=None)
    chk = sub.add_parser("show", help="print every unit's state")
    chk.add_argument("--state-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    state_dir = args.state_dir or default_state_dir()
    if args.cmd == "record":
        if args.ok or args.failed:
            ok, error = args.ok, args.error
        else:   # no flag: ExecStopPost= — systemd says how the run ended
            ok, sd_error = _from_systemd()
            error = args.error or sd_error
        record(args.unit, ok=ok, failed_stages=args.stage,
               last_error="" if ok else error, state_dir=state_dir)
        return 0
    for path in sorted(state_dir.glob("*.json")) if state_dir.is_dir() else []:
        state = _load(path)
        if state is None:
            continue
        print(f"{state.get('unit', path.stem)}: ok={state.get('last_ok')} "
              f"streak={state.get('consecutive_failures')} "
              f"stages={','.join(state.get('failed_stages') or []) or '-'} "
              f"error={state.get('last_error') or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
