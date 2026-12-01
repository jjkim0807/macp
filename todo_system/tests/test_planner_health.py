"""planner_health unit edges — classify, stall parsing, knobs, CLI fail-open.

The end-to-end contract (script → module → send) lives in
test_planner_tick_health_alert.py; this file pins the small decisions it rests on.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from todo_system.orchestrator import planner_health as ph

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()


def _rec(tmp_path, rc, out, now=NOW, planner_state=None):
    ps = tmp_path / "planner_state.json"
    if planner_state is not None:
        ps.write_text(json.dumps(planner_state), encoding="utf-8")
    return ph.record(rc, out, state_path=tmp_path / "h.json", planner_state_path=ps, now=now)


def test_classify_shapes():
    assert ph.classify(0, "verdict: exhausted tasks=0\n") == (True, "verdict: exhausted tasks=0")
    ok, cause = ph.classify(126, "bash: line 1: /x/claude: Argument list too long\n")
    assert not ok and cause.endswith("Argument list too long")
    assert ph.classify(0, "Error: Reached max turns (30)\n")[0] is False
    assert ph.classify(0, "API Error: 500 overloaded\n")[0] is False
    assert ph.classify(1, "") == (False, "출력 없음")
    # The last error line wins over later noise.
    assert ph.classify(1, "Error: first\nmore\nError: second\ntrailing\n")[1] == "Error: second"


def test_capacity_notice_without_verdict_fails_but_quoted_with_verdict_does_not():
    assert ph.classify(0, "You've hit your limit · resets 2pm\n")[0] is False
    assert ph.classify(0, "noted a rate limit in the logs\nverdict: exhausted tasks=0\n")[0] is True


def test_error_word_mid_sentence_is_not_a_failure():
    assert ph.classify(0, "fixed the Error handling task\nverdict: tasks_created tasks=1\n")[0] is True


def test_cause_is_cut_to_120_chars():
    ok, cause = ph.classify(1, "Error: " + "x" * 300)
    assert len(cause) == 120


def test_stall_uses_offset_and_naive_timestamps(tmp_path):
    old = datetime.fromtimestamp(NOW, timezone.utc) - timedelta(hours=25)
    _, msg = _rec(tmp_path, 0, "verdict: x\n", planner_state={"last_run": old.isoformat()})
    assert msg and "25시간" in msg
    fresh = datetime.fromtimestamp(NOW, timezone.utc) - timedelta(hours=1)
    other = tmp_path / "b"
    other.mkdir()
    _, msg = _rec(other, 0, "verdict: x\n",
                  planner_state={"last_run": fresh.strftime("%Y-%m-%dT%H:%M:%SZ")})
    assert msg is None


def test_missing_or_garbage_planner_state_skips_the_stall_check(tmp_path):
    assert _rec(tmp_path, 0, "verdict: x\n")[1] is None
    assert _rec(tmp_path, 0, "verdict: x\n", planner_state={"last_run": "nope"})[1] is None


def test_knobs_and_throttle(tmp_path, monkeypatch):
    monkeypatch.setenv("MAESTRO_PLANNER_ALERT_FAILURES", "2")
    monkeypatch.setenv("MAESTRO_PLANNER_ALERT_THROTTLE_HOURS", "1")
    assert _rec(tmp_path, 1, "Error: a")[1] is None
    state, msg = _rec(tmp_path, 1, "Error: a")
    assert msg and "2회 연속 실패" in msg and state["last_alert_kind"] == "failures"
    assert _rec(tmp_path, 1, "Error: a", now=NOW + 1800)[1] is None
    assert _rec(tmp_path, 1, "Error: a", now=NOW + 3700)[1] is not None


def test_garbage_state_file_starts_over(tmp_path):
    (tmp_path / "h.json").write_text("[not a dict", encoding="utf-8")
    state, _ = _rec(tmp_path, 1, "Error: a")
    assert state["consecutive_failures"] == 1


def test_cli_prints_status_and_alert_and_never_fails(tmp_path, capsys):
    out = tmp_path / "out.txt"
    out.write_text("Error: boom\n", encoding="utf-8")
    args = ["record", "--rc", "2", "--output", str(out), "--state", str(tmp_path / "h.json"),
            "--planner-state", str(tmp_path / "none.json")]
    for _ in range(3):
        assert ph.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2].startswith("STATUS=rc=2 fail 3 in a row: Error: boom")
    assert lines[-1].startswith("ALERT=[Planner]") and "rc 2" in lines[-1]
    # An RC the shell failed to capture counts as a failure, not success.
    assert ph.main(["record", "--rc", "", "--state", str(tmp_path / "h2.json")]) == 0
    assert json.loads((tmp_path / "h2.json").read_text())["last_ok"] is False
    # Unusable args/paths: exit 0, nothing printed beyond argparse noise.
    assert ph.main(["record"]) == 0
    assert ph.main(["record", "--rc", "0", "--state", str(tmp_path)]) == 0
