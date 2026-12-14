"""planner_tick.sh silent-failure alert — the real script, the real health module.

2026-11-27..12-01 every planner call died with ``claude: Argument list too
long`` and nothing paged: the tick printed the line and moved on. The tick now
keeps the claude RC in ``Worker/_state/planner_health.json`` and, through
``todo_system.orchestrator.planner_health``, pages via the same
``notify_send.sh`` the worker/* post-verify uses when the calls keep failing (3
in a row by default) or ``Worker/planner_state.json`` last_run stays >24h old
across a call — once per 6h.

Harness shape copied from test_planner_tick_keep_alive.py (installed layout: no
pyproject, a fake ``MACP_PYTHON``). The fake interpreter runs the REAL
planner_health module (every other engine module is a no-op), so this drives
script → module → send end to end; ``claude`` and ``notify_send.sh`` are fakes
that log what they got. Neutral strings only: the public identifier gate scans
this tree.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REAL_ENGINE = Path(__file__).resolve().parents[2]
_PLANNER = "planner_tick.sh"

_FAKE_PY = f'''#!{sys.executable}
import json, os, runpy, sys
argv = sys.argv[1:]
with open(os.environ["SEAM_TEST_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "py", "argv": argv}}) + "\\n")
if "-c" in argv:
    sys.path.insert(0, {str(_REAL_ENGINE)!r})
    exec(argv[argv.index("-c") + 1], {{}})
mod = argv[argv.index("-m") + 1] if "-m" in argv else ""
if mod == "todo_system.orchestrator.planner_health":
    sys.path.insert(0, {str(_REAL_ENGINE)!r})
    sys.argv = [mod] + argv[argv.index("-m") + 2:]
    runpy.run_module(mod, run_name="__main__", alter_sys=True)
'''

# rc and output come from env so one fake serves the failing and the healthy tick.
_FAKE_CLAUDE = f'''#!{sys.executable}
import json, os, sys
with open(os.environ["SEAM_TEST_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "claude", "argv": sys.argv[1:]}}) + "\\n")
if not sys.stdin.isatty():
    sys.stdin.read()
out = os.environ.get("SEAM_CLAUDE_OUT", "")
if os.environ.get("SEAM_CLAUDE_STDERR") == "1":
    sys.stderr.write(out)
else:
    sys.stdout.write(out)
sys.exit(int(os.environ.get("SEAM_CLAUDE_RC", "0")))
'''

_FAKE_SEND = f'''#!{sys.executable}
import json, os, sys
with open(os.environ["SEAM_TEST_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "send", "argv": sys.argv[1:]}}) + "\\n")
'''

_FAKE_SQLITE = "#!/bin/sh\nexit 0\n"

_ARGV_ERR = "bash: line 1: /usr/local/bin/claude: Argument list too long\n"
_OK_OUT = 'verdict: exhausted tasks=0 reason="nothing to do"\n'


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


class _Tick:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.log = tmp / "calls.jsonl"
        self.bin = tmp / "bin"
        self.home = tmp / "home"
        self.home.mkdir()
        _write_exec(self.bin / "fakepy", _FAKE_PY)
        _write_exec(self.bin / "claude", _FAKE_CLAUDE)
        _write_exec(self.bin / "sqlite3", _FAKE_SQLITE)
        self.vault = tmp / "vault"
        (self.vault / ".macp").mkdir(parents=True)
        (self.vault / ".macp" / "config.toml").write_text("", encoding="utf-8")
        scripts = tmp / "site" / "todo_system" / "_engine" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(_REAL_ENGINE / "scripts" / _PLANNER, scripts / _PLANNER)
        # Split layout: NOTIFY_SEND="$ENGINE_DIR/scripts/notify_send.sh", run with bash.
        _write_exec(scripts / "notify_send.sh",
                    f'#!/bin/sh\nexec {sys.executable} {self.bin / "fakesend"} "$@"\n')
        _write_exec(self.bin / "fakesend", _FAKE_SEND)
        self.script = scripts / _PLANNER
        self.state = self.vault / "Worker" / "_state" / "planner_health.json"

    def run(self, *, rc: int = 0, out: str = _OK_OUT, stderr: bool = False,
            **env: str) -> subprocess.CompletedProcess:
        # The exhausted backoff would skip every tick after the first (the fake
        # sqlite gives one hash); a changed task list is what re-invokes in life.
        (self.vault / "Worker" / "_state" / "planner_tick_state.json").unlink(missing_ok=True)
        full = {
            "PATH": f"{self.bin}{os.pathsep}/usr/bin:/bin",
            "HOME": str(self.home),
            "SEAM_TEST_LOG": str(self.log),
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
            "PYTHONUTF8": "1",
            "TZ": "UTC",
            "MACP_VAULT_ROOT": str(self.vault),
            "MACP_PYTHON": str(self.bin / "fakepy"),
            "SEAM_CLAUDE_RC": str(rc),
            "SEAM_CLAUDE_OUT": out,
            "SEAM_CLAUDE_STDERR": "1" if stderr else "0",
            **env,
        }
        r = subprocess.run(["bash", str(self.script)], env=full, capture_output=True,
                           text=True, errors="replace", timeout=60)
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert "[planner-tick] done" in r.stdout, r.stdout
        return r

    def calls(self, tool: str) -> list[dict]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()
                if line.strip()]
        return [r for r in rows if r["tool"] == tool]

    def sends(self) -> list[str]:
        return [c["argv"][0] for c in self.calls("send")]

    def health(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def planner_state(self, **fields) -> None:
        p = self.vault / "Worker" / "planner_state.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(fields), encoding="utf-8")


@pytest.fixture
def tick(tmp_path) -> _Tick:
    return _Tick(tmp_path)


def test_three_failed_calls_page_once_with_the_cause(tick):
    for n in (1, 2):
        r = tick.run(rc=126, out=_ARGV_ERR, stderr=True)
        assert tick.sends() == [], r.stdout
        assert tick.health()["consecutive_failures"] == n
        assert tick.health()["last_rc"] == 126
    r = tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    assert len(tick.calls("claude")) == 3
    sends = tick.sends()
    assert len(sends) == 1, (sends, r.stdout)
    assert "3회 연속 실패" in sends[0] and "rc 126" in sends[0], sends[0]
    assert "Argument list too long" in sends[0], sends[0]
    assert "[planner-tick] ALERT" in r.stdout, r.stdout
    h = tick.health()
    assert h["consecutive_failures"] == 3 and h["last_ok"] is False
    assert h["last_cause"].endswith("Argument list too long")
    assert len(h["last_cause"]) <= 120


def test_a_healthy_call_resets_the_streak(tick):
    tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    tick.run(rc=0, out=_OK_OUT)
    h = tick.health()
    assert h["consecutive_failures"] == 0 and h["last_ok"] is True and h["last_rc"] == 0
    # Two more failures after the reset are 2 in a row, not 4: still quiet.
    tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    assert tick.sends() == []
    assert tick.health()["consecutive_failures"] == 2


def test_no_repage_inside_the_throttle_then_repage_after(tick):
    for _ in range(3):
        tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    assert len(tick.sends()) == 1
    r = tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    assert len(tick.sends()) == 1, r.stdout          # 4th failure, inside 6h: quiet
    assert tick.health()["consecutive_failures"] == 4
    # Age the last page past 6h: the still-failing planner pages again.
    h = tick.health()
    h["last_alert_at"] = int(time.time()) - 7 * 3600
    tick.state.write_text(json.dumps(h), encoding="utf-8")
    tick.run(rc=126, out=_ARGV_ERR, stderr=True)
    assert len(tick.sends()) == 2
    assert "5회 연속 실패" in tick.sends()[1]


def test_exit_zero_with_an_error_line_counts_as_failure(tick):
    for _ in range(3):
        tick.run(rc=0, out="Error: Reached max turns (30)\n")
    sends = tick.sends()
    assert len(sends) == 1 and "rc 0" in sends[0] and "Reached max turns" in sends[0], sends


def test_stale_last_run_across_a_call_pages(tick):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    tick.planner_state(last_run=old, verdict="tasks_created")
    r = tick.run(rc=0, out=_OK_OUT)      # the call "succeeds" but writes no state
    sends = tick.sends()
    assert len(sends) == 1, (sends, r.stdout)
    assert "last_run" in sends[0] and "30시간" in sends[0], sends[0]
    assert tick.health()["consecutive_failures"] == 0
    tick.run(rc=0, out=_OK_OUT)          # inside the throttle: quiet
    assert len(tick.sends()) == 1


def test_fresh_last_run_and_healthy_call_stay_quiet(tick):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tick.planner_state(last_run=now)
    r = tick.run(rc=0, out=_OK_OUT)
    assert tick.sends() == []
    assert "ALERT" not in r.stdout, r.stdout
    # The healthy path still shows the planner's output as before.
    assert "verdict: exhausted tasks=0" in r.stdout, r.stdout
