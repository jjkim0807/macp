"""Planner health — page when the planner agent keeps dying quietly.

Why: 2026-11-27 16:20 .. 12-01 every planner call died with ``claude: Argument
list too long`` (the follow-up context outgrew the 128 KiB argv cap). The tick
printed the line and moved on, ``Worker/planner_state.json`` froze at
``tasks_created``, discovery never ran, and nobody knew for four days.

``scripts/planner_tick.sh`` calls :func:`main` (``record``) right after each
planner call with the claude RC and a file holding the call's output. This
module keeps ``Worker/_state/planner_health.json`` (untracked runtime state)::

    {"last_rc": 126, "last_ok": false, "last_cause": "<one line, <=120 chars>",
     "last_invoke_at": <epoch>, "consecutive_failures": 3,
     "last_alert_at": <epoch>, "last_alert_kind": "failures"}

and decides whether to page. Two triggers share one throttle (default 6h —
they are two symptoms of one breakage, so paging both would be noise):

  failures  ``consecutive_failures`` >= N (default 3). A call fails when claude
            exits non-zero, when its output carries an error line (``Error: …``,
            ``API Error …``, ``Argument list too long``), or when it printed no
            ``verdict:`` line but a usage-limit notice — the CLI can exit 0 on an
            exhausted quota. A healthy call resets the count to 0.
  stall     the call just ran, yet ``Worker/planner_state.json`` ``last_run`` is
            still older than STALL_HOURS (default 24). A working planner always
            rewrites ``last_run`` at least on its 24h heartbeat, so a call that
            leaves it stale did not work, whatever its RC said. A missing or
            unreadable ``last_run`` (fresh vault) skips this check.

The page itself goes out through the shell's existing ``$NOTIFY_SEND`` (the
channel dispatcher — Slack when its secret is present): this module only prints
``ALERT=<message>`` and records ``last_alert_at``. Knobs (env, read per call):
``MAESTRO_PLANNER_ALERT_FAILURES`` (3), ``MAESTRO_PLANNER_ALERT_STALL_HOURS``
(24), ``MAESTRO_PLANNER_ALERT_THROTTLE_HOURS`` (6).

CLI (always exits 0; any error prints nothing, so the tick stays fail-open)::

    python -m todo_system.orchestrator.planner_health record --rc RC \\
        [--output FILE] [--state FILE] [--planner-state FILE]
    -> STATUS=<one line>
       ALERT=<message>          (only when a page is due)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

STATE_PATH = "Worker/_state/planner_health.json"
PLANNER_STATE_PATH = "Worker/planner_state.json"
CAUSE_CHARS = 120

DEFAULT_FAILURES = 3
DEFAULT_STALL_HOURS = 24.0
DEFAULT_THROTTLE_HOURS = 6.0

# A line that says the call itself broke. Anchored at line start for the CLI's
# own `Error: …` / `API Error: …` shapes so a planner that merely mentions an
# error mid-sentence is not counted; the exec failure is matched anywhere
# because bash prefixes it (`bash: line 1: /path/claude: Argument list too long`).
_ERROR_LINE_RE = re.compile(r"^\s*(?:API\s+)?Error\b|Argument list too long", re.IGNORECASE)
_VERDICT_RE = re.compile(r"^\s*verdict:", re.IGNORECASE | re.MULTILINE)


def _env_number(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return v if v > 0 else default


def _is_capacity_limit(text: str) -> bool:
    try:
        from .stages import is_capacity_limit
    except Exception:  # noqa: BLE001 — a missing helper must not sink the tick
        return False
    return is_capacity_limit(text)


def classify(rc: int, output: str) -> tuple[bool, str]:
    """``(ok, cause)`` for one planner call. ``cause`` is one line of at most
    120 chars: the last error line, else the last non-empty line, else a note."""
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    errors = [ln for ln in lines if _ERROR_LINE_RE.search(ln)]
    failed = rc != 0 or bool(errors)
    if not failed and output and not _VERDICT_RE.search(output) and _is_capacity_limit(output):
        failed = True
    if errors:
        cause = errors[-1]
    elif lines:
        cause = lines[-1]
    else:
        cause = "출력 없음"
    return (not failed), cause[:CAUSE_CHARS]


def _parse_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()          # naive = host local time
    return parsed.timestamp()


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def record(rc: int, output: str, *, state_path: Path, planner_state_path: Path,
           now: float | None = None) -> tuple[dict, str | None]:
    """Fold one call into the state file; return ``(state, alert_message|None)``."""
    now = time.time() if now is None else now
    failures_n = int(_env_number("MAESTRO_PLANNER_ALERT_FAILURES", DEFAULT_FAILURES))
    stall_h = _env_number("MAESTRO_PLANNER_ALERT_STALL_HOURS", DEFAULT_STALL_HOURS)
    throttle_h = _env_number("MAESTRO_PLANNER_ALERT_THROTTLE_HOURS", DEFAULT_THROTTLE_HOURS)

    state = _load_json(state_path)
    ok, cause = classify(rc, output)
    streak = 0 if ok else int(state.get("consecutive_failures") or 0) + 1
    state.update({
        "last_rc": rc,
        "last_ok": ok,
        "last_cause": cause,
        "last_invoke_at": int(now),
        "consecutive_failures": streak,
    })

    kind = message = None
    if streak >= failures_n:
        kind = "failures"
        message = (f"[Planner] 플래너 에이전트 호출 {streak}회 연속 실패 (rc {rc}) — "
                   f"할 일 찾기·탐색이 멈춤. 원인: {cause}")
    else:
        last_run = _parse_ts(_load_json(planner_state_path).get("last_run"))
        if last_run is not None and now - last_run > stall_h * 3600:
            hours = int((now - last_run) // 3600)
            kind = "stall"
            message = (f"[Planner] planner_state.json last_run이 {hours}시간째 그대로인데 "
                       f"에이전트를 계속 부름 (rc {rc}) — 마지막 출력: {cause}")

    if message is not None:
        last_alert = state.get("last_alert_at")
        if isinstance(last_alert, (int, float)) and now - last_alert < throttle_h * 3600:
            message = None
        else:
            state["last_alert_at"] = int(now)
            state["last_alert_kind"] = kind

    _write_json(state_path, state)
    return state, message


def _read_output(path: str | None) -> str:
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="planner_health")
    sub = ap.add_subparsers(dest="cmd")
    rec = sub.add_parser("record")
    rec.add_argument("--rc", required=True)
    rec.add_argument("--output", default=None)
    rec.add_argument("--state", default=STATE_PATH)
    rec.add_argument("--planner-state", default=PLANNER_STATE_PATH)
    try:
        args = ap.parse_args(argv)
        if args.cmd != "record":
            return 0
        try:
            rc = int(str(args.rc).strip())
        except ValueError:
            rc = 1          # an RC the shell could not capture is not a success
        state, message = record(rc, _read_output(args.output),
                                state_path=Path(args.state),
                                planner_state_path=Path(args.planner_state))
        status = "ok" if state["last_ok"] else f"fail {state['consecutive_failures']} in a row"
        print(f"STATUS=rc={rc} {status}: {state['last_cause']}")
        if message:
            print("ALERT=" + message.replace("\n", " "))
    except SystemExit:
        return 0
    except Exception:  # noqa: BLE001 — fail-open: the tick never breaks on bookkeeping
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
