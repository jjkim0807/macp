"""The usage line a ``macp up --once`` result ends with
(docs/design/lite-first-run.md §5 "결과에 실리는 것", §6 leaf 5).

Display only: the line reads the usage guard's snapshot and evaluates it the way
the loop's guard does, while ``--once`` keeps the guard itself off. The
command-level tests run the real ``macp`` entry point with the stand-in
``claude`` in a clean HOME:

* a prepared snapshot (a Claude login file plus a fresh guard snapshot in the
  vault) → both windows' utilization and the pace sentence, and no fetch;
* no login file → no line, no error, and the guard never fetched (no snapshot
  file was written);
* a snapshot over the pace line → the line says so and ``--once`` still ran the
  task to review.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

from todo_system import lite, usage_guard
from todo_system.tests.test_lite import _clean_env, _macp
from todo_system.tests.test_lite_up_output import _no_engine_words, _repo_on

TITLE = "Add an install line to the README"
# Any real request would fail at once instead of reaching the network.
NO_NET = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
          "NO_PROXY": "", "no_proxy": ""}


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _snapshot_file(home: Path) -> Path:
    return home / ".macp" / "vault" / "Worker" / "_state" / "usage_guard" / "latest.json"


def _login(home: Path) -> None:
    """The Claude login the guard reads (the legacy config dir's credentials)."""
    d = home / ".claude"
    d.mkdir(parents=True, exist_ok=True)
    (d / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "test-token-not-real"}}), encoding="utf-8")


def _prepare_snapshot(home: Path, five_hour: dict, seven_day: dict) -> float:
    """A fresh guard snapshot in the vault, as the loop would have cached it."""
    now = float(int(time.time()))
    path = _snapshot_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "fetched_at": now, "attempted_at": now, "error": None, "fail_count": 0,
        "next_retry_at": 0, "usage": {"five_hour": five_hour, "seven_day": seven_day}}),
        encoding="utf-8")
    return now


def _first_run(tmp_path: Path, *, login: bool, snapshot=None, **env_extra):
    env, home = _clean_env(tmp_path, **NO_NET, **env_extra)
    repo = _repo_on(tmp_path / "proj", "main")
    for args in (["init"], ["add", TITLE]):
        r = _macp(args, repo, env)
        assert r.returncode == 0, r.stdout + r.stderr
    if login:
        _login(home)
    written = _prepare_snapshot(home, *snapshot) if snapshot else None
    up = _macp(["up", "--once"], repo, env)
    return up, home, written


def test_prepared_snapshot_shows_both_windows_and_the_pace_sentence(tmp_path):
    now = time.time()
    up, home, written = _first_run(
        tmp_path, login=True, MACP_LANGUAGE="en",
        snapshot=({"utilization": 12.0, "resets_at": _iso(now + 4 * 3600)},      # 20% elapsed
                  {"utilization": 31.0, "resets_at": _iso(now + 5 * 86400)}))    # ~28.6% elapsed
    out = up.stdout
    assert up.returncode == 0, out + up.stderr
    _no_engine_words(out)
    lines = out.splitlines()
    # pace lines: 5h min(20 + 30, 80) = 50 · week min(28.6 + 12, 90) ≈ 41
    want = ("usage: 5-hour window 12% · week 31% — `macp up` keeps running until the pace "
            "line (5-hour window 50% · week 41%), then stops starting new work")
    assert want in lines, out
    assert lines.count(want) == 1
    # after the result block, never inside it
    assert lines.index(want) > lines.index("  status: waiting for your review")
    # a fresh snapshot is read, not re-fetched
    state = json.loads(_snapshot_file(home).read_text(encoding="utf-8"))
    assert state["attempted_at"] == written and state["fetched_at"] == written


def test_no_login_means_no_line_no_error_and_no_fetch(tmp_path):
    up, home, _ = _first_run(tmp_path, login=False, MACP_LANGUAGE="en")
    out = up.stdout + up.stderr
    assert up.returncode == 0, out
    assert "waiting for your review" in up.stdout
    assert "usage:" not in out
    assert "token" not in out.lower() and "error" not in out.lower(), out
    # the guard never tried to fetch: a fetch attempt always writes its snapshot file
    assert not _snapshot_file(home).exists()


def test_snapshot_over_the_pace_line_still_runs_once(tmp_path):
    now = time.time()
    resets = float(int(now + 2 * 3600))
    up, home, _ = _first_run(
        tmp_path, login=True, MACP_LANGUAGE="ko",
        snapshot=({"utilization": 85.0, "resets_at": _iso(resets)},             # ≥ 80% cap
                  {"utilization": 31.0, "resets_at": _iso(now + 5 * 86400)}))
    out = up.stdout
    assert up.returncode == 0, out + up.stderr
    calls = [c for c in (tmp_path / "fake-claude.log").read_text().split("\n") if c]
    assert [c for c in calls if c.startswith("stage ")] == ["stage quick"]   # it ran
    assert "  상태: 검토 대기" in out.splitlines()
    until = dt.datetime.fromtimestamp(resets).strftime("%m-%d %H:%M")
    assert (f"사용량: 5시간 창 85% · 주간 31% — 페이스 선을 넘었어요. `macp up`이면 {until}까지 "
            "새 일을 시작하지 않아요(`--once`는 상관없이 돌아요)") in out.splitlines(), out


def test_a_caller_who_turned_the_guard_off_gets_no_line(tmp_path):
    now = time.time()
    up, _, _ = _first_run(
        tmp_path, login=True, MACP_LANGUAGE="en", USAGE_GUARD_DISABLE="1",
        snapshot=({"utilization": 12.0, "resets_at": _iso(now + 4 * 3600)},
                  {"utilization": 31.0, "resets_at": _iso(now + 5 * 86400)}))
    assert up.returncode == 0, up.stdout + up.stderr
    assert "waiting for your review" in up.stdout
    assert "usage:" not in up.stdout


# --- the pieces -----------------------------------------------------------------


def test_usage_line_without_a_login_never_reaches_the_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("USAGE_GUARD_STATE_DIR", str(tmp_path / "guard"))
    monkeypatch.setattr(usage_guard, "_read_token", lambda: None)

    def boom(*_a, **_k):
        raise AssertionError("usage was fetched without a login")

    monkeypatch.setattr(usage_guard, "get_snapshot", boom)
    monkeypatch.setattr(usage_guard, "_request_usage", boom)
    assert lite.usage_line() is None
    assert not (tmp_path / "guard").exists()


def test_usage_line_leaves_out_a_failed_or_stale_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(usage_guard, "_read_token", lambda: "t")
    now = 1_800_000_000.0
    monkeypatch.setattr(usage_guard, "get_snapshot", lambda **_k: {"error": "HTTPError: 429"})
    assert lite.usage_line(now=now) is None
    old = {"fetched_at": now - 4 * 3600, "usage": {"five_hour": {"utilization": 1.0}}}
    monkeypatch.setattr(usage_guard, "get_snapshot", lambda **_k: old)
    assert lite.usage_line(now=now) is None                   # older than stale_ok_s (3h)

    def broken(**_k):
        raise RuntimeError("lock")

    monkeypatch.setattr(usage_guard, "get_snapshot", broken)
    assert lite.usage_line(now=now) is None                   # never raises


def test_usage_text_reads_the_guards_decision(monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    for k in ("USAGE_GUARD_SESSION_ALLOWANCE", "USAGE_GUARD_WEEKLY_ALLOWANCE",
              "USAGE_GUARD_SESSION_STAGE_CAP", "USAGE_GUARD_SESSION_HARD_CAP",
              "USAGE_GUARD_WEEKLY_HARD_CAP"):
        monkeypatch.delenv(k, raising=False)
    now = 1_800_000_000.0
    d = usage_guard.evaluate({"five_hour": None,
                              "seven_day": {"utilization": 30.0,
                                            "resets_at": _iso(now + 3.5 * 86400)}}, now)
    # no 5-hour window running = 0% used, 0% elapsed; the week is half gone
    assert lite.usage_text(d) == (
        "usage: 5-hour window 0% · week 30% — `macp up` keeps running until the pace "
        "line (5-hour window 30% · week 62%), then stops starting new work")
    d = usage_guard.evaluate({"five_hour": {"utilization": 10.0, "resets_at": _iso(now + 3600)},
                              "seven_day": {"utilization": 75.0,
                                            "resets_at": _iso(now + 3.5 * 86400)}}, now)
    assert not d["allowed"]                                   # week 75 > 50 + 12
    until = dt.datetime.fromtimestamp(d["blocked_until"]).strftime("%m-%d %H:%M")
    assert lite.usage_text(d) == (
        "usage: 5-hour window 10% · week 75% — ahead of the pace line; `macp up` would "
        f"start no new work until {until} (`--once` runs regardless)")
    assert lite.usage_text({"allowed": True, "windows": []}) is None
    assert lite.usage_text({"allowed": True, "windows": [
        {"name": "weekly", "utilization": None, "elapsed_pct": None}]}) is None
