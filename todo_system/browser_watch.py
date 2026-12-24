"""Watch the HQ's logged-in browser profile and page when its login drops.

The macp-browser profile keeps sessions to consoles that have no API. A session
expires without telling anyone; the first sign used to be a task failing on a
login wall. The maintenance tick calls :func:`check_login_watch`, which runs the
profile's own probe at most once per interval and pages on state *transitions*
only.

Probe contract (``login-check.mjs``, separate repo): one line of JSON on stdout,
``{"state": ..., "account"?: ..., "checked_at": ...}``, with exit code
0 logged_in / 1 logged_out / 2 no_chrome / 3 unknown. The JSON ``state`` wins;
the exit code is the fallback when stdout does not parse. ``account`` is never
read, stored or sent, and stdout/stderr never reach a message.

Environment (read at call time):

  MACP_BROWSER_DIR               probe directory; default ~/.config/macp-browser.
                                 No ``login-check.mjs`` there → silent skip (the
                                 normal case on the Mac and remote hosts).
  MACP_BROWSER_NODE              node binary; default ``node``.
  MACP_BROWSER_WATCH_DIR         state directory (outside git); default
                                 ~/.local/share/macp/browser.
  MACP_HQ_SSH_HINT               ``gcloud compute ssh`` target in the re-login
                                 steps; default is a neutral placeholder.

Messages carry the re-login steps (start the browser, tunnel noVNC from the
Mac, log in by hand) so the page is actionable on its own. They carry nothing
the probe printed and no credential of any kind.

Self-restart (no_chrome only): before paging on ``no_chrome`` the watch runs
``bash <browser_dir>/browser.sh up`` once and probes again. Restarted and logged
in → no page, one log line (``browser-watch: chrome restarted, logged_in``).
``logged_out`` pages at once: re-login is the human's job.

Rechecks: when the attempt did not end in a login state (``up`` failed or timed
out, or the probe right after says ``no_chrome``/``unknown``) the page is held
and the next RECHECKS maintenance ticks (~5 min apart) probe again without
waiting for the interval and without restarting; nothing sleeps inside a tick.
``logged_in`` ends it (closing an alert that was already open), ``logged_out``
pages at once, and a last recheck that is still bad pages once. On 2026-12-24
Chrome came back by itself after an OOM kill, but the page had already gone out.
``rechecks_left`` in the state file counts them down. If that file cannot be
written the page is not held.

Restart guards (a restart that is skipped pages at once, with no rechecks):

  * at most one attempt per 30 minutes, tracked by ``last_restart_at`` in the
    state file (stamped on every attempt, so a failing ``up`` cannot loop);
  * no attempt while the default browser lease (``<browser_dir>/lease.json``,
    read-only here) is live — a human may be working over VNC;
  * ``logged_out`` and ``unknown`` never restart.

Background: the 2026-11-14 and 11-15 pages were the Remote Control restart
killing Xvfb along with Chrome (fixed in macp-browser#22), and 11-12 was an OOM
kill. The cookies stay in the profile, so ``up`` alone recovers the session.
Nothing ``browser.sh`` prints reaches a message, a log line or the state file.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

from . import ops_alerts
from .notify_format import compose_alert

STATES = ("logged_in", "logged_out", "no_chrome", "unknown")
BAD = frozenset({"logged_out", "no_chrome", "unknown"})
UNKNOWN_ALERT_STREAK = 3
RUN_TIMEOUT_S = 90  # the probe's own watchdog is 60s
RESTART_TIMEOUT_S = 120  # `browser.sh up`; a timeout is a failed restart
RESTART_BACKOFF_S = 1800.0  # one restart attempt per 30 minutes
RECHECKS = 2  # ticks that probe again after a restart before paging
INTERVAL_S = 3600.0  # seconds between probes
DEFAULT_SSH_HINT = "<hq-instance> --zone <zone> --project <project>"

_EXIT_STATES = {0: "logged_in", 1: "logged_out", 2: "no_chrome"}
# Same owner rule as the `macp-browser` wrapper's lease check.
_LEASE_OWNER_RE = re.compile(r"[A-Za-z0-9._:@-]+")


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def browser_dir() -> Path:
    env = _env("MACP_BROWSER_DIR")
    return Path(env).expanduser() if env else Path.home() / ".config" / "macp-browser"


def script_path() -> Path:
    return browser_dir() / "login-check.mjs"


def browser_sh_path() -> Path:
    return browser_dir() / "browser.sh"


def lease_path() -> Path:
    """The default instance's lease (the only one that runs the watched Chrome)."""
    return browser_dir() / "lease.json"


def node_bin() -> str:
    return _env("MACP_BROWSER_NODE") or "node"


def state_dir() -> Path:
    env = _env("MACP_BROWSER_WATCH_DIR")
    return Path(env).expanduser() if env else Path.home() / ".local" / "share" / "macp" / "browser"


def state_path() -> Path:
    return state_dir() / "login_watch.json"


def ssh_hint() -> str:
    return _env("MACP_HQ_SSH_HINT") or DEFAULT_SSH_HINT


# -- probe -------------------------------------------------------------------

def _parse_stdout(stdout: str) -> str | None:
    """`state` from the last non-empty stdout line; None when it doesn't parse."""
    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "state" not in data:
        return None
    state = data.get("state")
    return state if state in STATES else "unknown"


def run_login_check(script: Path, *, run: Callable = subprocess.run) -> str | None:
    """One of STATES, or None when the node binary itself is missing.

    A missing node is a configuration problem, not a lost login, so it gets its
    own signal instead of counting toward the unknown streak.
    """
    try:
        proc = run([node_bin(), str(script)], capture_output=True, text=True,
                   timeout=RUN_TIMEOUT_S, check=False)
    except FileNotFoundError:
        return None
    except (subprocess.SubprocessError, OSError):
        return "unknown"
    state = _parse_stdout(proc.stdout)
    if state is not None:
        return state
    return _EXIT_STATES.get(proc.returncode, "unknown")


# -- self-restart ------------------------------------------------------------

def lease_held(now: float) -> bool:
    """True when the default browser lease is live (read-only; never written).

    Mirrors the wrapper: live = a dict whose ``owner`` matches the allowed
    characters and whose numeric ``expires_epoch`` is after ``now``. A missing,
    unreadable, unparseable or expired file is free. The watch has no owner
    identity, so any live lease is someone else's.
    """
    try:
        text = lease_path().read_text(encoding="utf-8")
    except OSError:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    try:
        data = json.loads(lines[0])
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    owner = data.get("owner")
    expires = data.get("expires_epoch")
    if not isinstance(owner, str) or not _LEASE_OWNER_RE.fullmatch(owner):
        return False
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        return False
    return expires > now


def restart_chrome(*, run: Callable) -> str | None:
    """Run ``browser.sh up`` once; None on rc 0, else what went wrong.

    The reason is an exit code, the timeout or an exception type — never
    anything the script printed.
    """
    try:
        proc = run(["bash", str(browser_sh_path()), "up"], capture_output=True, text=True,
                   timeout=RESTART_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return f"timed out after {RESTART_TIMEOUT_S}s"
    except Exception as exc:  # noqa: BLE001 - a restart is best-effort
        return f"failed — {type(exc).__name__}"
    rc = getattr(proc, "returncode", 1)
    return None if rc == 0 else f"failed — rc {rc}"


def _maybe_restart(script: Path, prev: dict, now: float, *,
                   run: Callable, restart_run: Callable) -> tuple[str, bool]:
    """(state observed afterwards, whether a restart was attempted)."""
    last = prev.get("last_restart_at", 0.0)
    if not browser_sh_path().is_file():
        print("browser-watch: chrome restart skipped — browser.sh missing")
        return "no_chrome", False
    # A last restart in the future (clock stepped back) does not suppress.
    if 0 <= now - last < RESTART_BACKOFF_S:
        print("browser-watch: chrome restart skipped — backoff")
        return "no_chrome", False
    if lease_held(now):
        print("browser-watch: chrome restart skipped — lease held")
        return "no_chrome", False
    problem = restart_chrome(run=restart_run)
    if problem:
        print(f"browser-watch: chrome restart {problem}")
        return "no_chrome", True
    try:
        again = run_login_check(script, run=run)
    except Exception as exc:  # noqa: BLE001 - counts as a failed check
        print(f"browser-watch: chrome restarted, but the check failed — {type(exc).__name__}")
        return "no_chrome", True
    if again is None:
        print("browser-watch: chrome restarted, but the check failed — node binary not found")
        return "no_chrome", True
    if again == "logged_in":
        print("browser-watch: chrome restarted, logged_in")
    else:
        print(f"browser-watch: chrome restarted, but the check says {again}")
    return again, True


# -- state file --------------------------------------------------------------

def _default_state() -> dict:
    # No file yet: assume the last thing we told anyone was "logged in", so a
    # profile that is already broken at deploy time pages once.
    return {"last_checked_at": 0.0, "notified": "logged_in", "unknown_streak": 0,
            "last_restart_at": 0.0, "rechecks_left": 0}


def _read_state() -> dict:
    state = _default_state()
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if not isinstance(data, dict):
        return state
    try:
        state["last_checked_at"] = float(data.get("last_checked_at", 0.0))
    except (TypeError, ValueError):
        pass
    try:
        state["last_restart_at"] = float(data.get("last_restart_at", 0.0))
    except (TypeError, ValueError):
        pass
    if data.get("notified") in STATES:
        state["notified"] = data["notified"]
    streak = data.get("unknown_streak")
    if isinstance(streak, int) and streak >= 0:
        state["unknown_streak"] = streak
    left = data.get("rechecks_left")
    if isinstance(left, int) and not isinstance(left, bool):
        state["rechecks_left"] = max(0, min(left, RECHECKS))
    return state


def _write_state(state: dict) -> bool:
    """Replace the state file; False (and a log line) when it cannot be written."""
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        p = state_path()
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"last_checked_at": state["last_checked_at"],
                       "notified": state["notified"],
                       "unknown_streak": state["unknown_streak"],
                       "last_restart_at": state.get("last_restart_at", 0.0),
                       "rechecks_left": state.get("rechecks_left", 0)}, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError as exc:
        print(f"browser-watch: state write failed — {exc}")
        return False
    return True


# -- transitions -------------------------------------------------------------

def decide(prev: dict, observed: str) -> tuple[dict, str | None]:
    """Pure transition table: (new state, message kind or None).

    The kind is ``"recover"`` or ``"alert:<state>"``. The baseline is the last
    state we *paged* about, not the last one observed, so a bad state that
    persists stays quiet and a move between bad states (their fixes differ)
    pages once more.
    """
    new = dict(prev)
    notified = prev.get("notified", "logged_in")
    if observed == "logged_in":
        new["unknown_streak"] = 0
        if notified != "logged_in":
            new["notified"] = "logged_in"
            return new, "recover"
        return new, None
    if observed in ("logged_out", "no_chrome"):
        new["unknown_streak"] = 0
        if observed != notified:
            new["notified"] = observed
            return new, f"alert:{observed}"
        return new, None
    # unknown: one or two in a row is a network blip, the third is a page.
    streak = int(prev.get("unknown_streak", 0)) + 1
    new["unknown_streak"] = streak
    if streak >= UNKNOWN_ALERT_STREAK and notified != "unknown":
        new["notified"] = "unknown"
        return new, "alert:unknown"
    return new, None


# -- messages ----------------------------------------------------------------

_HEADLINES = {
    "logged_out": "🌐⚠️ 본부 브라우저 로그인 풀림 — 재로그인이 필요합니다",
    "no_chrome": "🌐⚠️ 본부 브라우저 Chrome 미기동 — 기동 후 로그인 확인이 필요합니다",
    "unknown": "🌐⚠️ 본부 브라우저 로그인 판정 불가 3회 연속 — 확인이 필요합니다",
}


def compose_login_alert(state: str) -> str:
    headline = _HEADLINES.get(state, _HEADLINES["unknown"])
    return compose_alert(headline, lines=[
        "1) 본부에서: browser.sh start",
        f"2) 맥에서: gcloud compute ssh {ssh_hint()} -- -L 6080:localhost:6080",
        "3) 맥 브라우저로 http://localhost:6080/vnc.html 열고 직접 로그인",
    ])


def compose_login_recovered() -> str:
    return compose_alert("✅ 본부 브라우저 로그인 복구 — 조치 불필요")


def _compose(kind: str) -> str:
    if kind == "recover":
        return compose_login_recovered()
    return compose_login_alert(kind.split(":", 1)[1])


def _sync_ops_task(kind: str) -> None:
    """Mirror the page into the durable `ops-hq-browser` vault human task.

    `recover` closes it; any `alert:<state>` (logged_out / no_chrome / the unknown
    3-streak) opens the single task with the same re-login steps the page carries.
    Delegated to ops_alerts, which is idempotent and fail-open, so this never
    perturbs the existing Slack paging/throttle regardless of call order."""
    if kind == "recover":
        ops_alerts.resolve_alert("hq-browser", "로그인 복구")
    elif kind.startswith("alert:"):
        state = kind.split(":", 1)[1]
        ops_alerts.open_alert(
            "hq-browser",
            _HEADLINES.get(state, _HEADLINES["unknown"]),
            [
                "본부에서: browser.sh start",
                f"맥에서: gcloud compute ssh {ssh_hint()} -- -L 6080:localhost:6080",
                "맥 브라우저로 http://localhost:6080/vnc.html 열고 직접 로그인",
            ],
            level="alert",
        )


# -- entry point -------------------------------------------------------------

def check_login_watch(now: float | None = None, *,
                      notify: Callable[[str], object] | None = None,
                      run: Callable = subprocess.run,
                      restart_run: Callable | None = None) -> str | None:
    """Probe at most once per interval; return the message sent, if any.

    On ``no_chrome`` try one ``browser.sh up`` (``restart_run``, default
    ``subprocess.run`` resolved at call time) and decide on the re-probe. If
    that is still ``no_chrome``/``unknown``, the next RECHECKS calls probe again
    regardless of the interval, and only the last of them pages.

    Never raises. The state is written BEFORE notifying, so a broken notifier
    cannot turn into one page per tick.
    """
    try:
        script = script_path()
        if not script.is_file():
            return None
        now = time.time() if now is None else now
        prev = _read_state()
        elapsed = now - prev["last_checked_at"]
        # Rechecks left over from more than an interval ago (host was down) are
        # stale: probe normally, restart included.
        rechecking = prev["rechecks_left"] > 0 and elapsed < INTERVAL_S
        # A last check in the future (clock stepped back) does not suppress.
        if 0 <= elapsed < INTERVAL_S and not rechecking:
            return None
        observed = run_login_check(script, run=run)
        if observed is None:
            print(f"browser-watch: node binary not found ({node_bin()}) — skipped")
            if not rechecking:
                _write_state({**prev, "last_checked_at": now, "rechecks_left": 0})
                return None
            observed = "no_chrome"  # a page is on hold; do not lose it
        last_restart_at = prev.get("last_restart_at", 0.0)
        left = 0
        if rechecking:
            left = prev["rechecks_left"] - 1
            print(f"browser-watch: {observed} on a recheck after the chrome restart")
        elif observed == "no_chrome":
            try:
                observed, attempted = _maybe_restart(
                    script, prev, now, run=run,
                    restart_run=restart_run or subprocess.run)
                if attempted:
                    last_restart_at, left = now, RECHECKS
            except Exception as exc:  # noqa: BLE001 - fall back to today's page
                print(f"browser-watch: restart error — {type(exc).__name__}")
                observed = "no_chrome"
        hold = left > 0 and observed in ("no_chrome", "unknown")
        # A hold that cannot be recorded would never end, so then page now.
        if hold and _write_state({**prev, "last_checked_at": now, "unknown_streak": 0,
                                  "last_restart_at": last_restart_at,
                                  "rechecks_left": left}):
            return None
        if hold or rechecking:
            # The rechecks were the wait: `unknown` pages here without a streak.
            prev = {**prev, "unknown_streak": UNKNOWN_ALERT_STREAK - 1}
        new, kind = decide(prev, observed)
        new["last_checked_at"] = now
        new["last_restart_at"] = last_restart_at
        new["rechecks_left"] = 0
        _write_state(new)
        if kind is None:
            return None
        _sync_ops_task(kind)
        msg = _compose(kind)
        if notify is not None:
            try:
                notify(msg)
            except Exception as exc:  # noqa: BLE001 - paging is best-effort
                print(f"browser-watch: notify failed — {exc}")
        return msg
    except Exception as exc:  # noqa: BLE001 - must never break maintenance
        print(f"browser-watch: error — {exc}")
        return None
