"""The evidence a ``macp up --once`` result block carries
(docs/design/lite-first-run.md §5 "결과에 실리는 것", §6 leaf 4).

The three command-level tests run the real ``macp`` entry point with the
stand-in ``claude`` (``fixtures/lite_fake_claude/claude``) in a clean HOME, so the
real orchestrator and runner write the run records the block reads:

* ``quick`` — the criteria written before the work, and ``quick.md``'s checks
  line said as the worker's own check;
* ``auto`` (implement → verify → report) — ``verify.md``'s per-criterion
  verdicts and evidence said as an independent verification;
* verify FAIL — "did not pass" and the criterion it failed on, and nothing that
  reads like a result to review.

The stand-in leaves no CLI transcript, so the runner records each stage's usage
as unavailable: the stage count is there and the time line is not (never a 0).
"""

from __future__ import annotations

import json
from pathlib import Path

from todo_system import lite
from todo_system.tests.test_lite import _clean_env, _macp
from todo_system.tests.test_lite_up_output import _no_engine_words, _repo_on

SLUG = "readme-install-line"
TITLE = "Add an install line to the README"
CRITERIA = ["README.md contains an 'Install' line", "`grep -n Install README.md` finds it"]


def _reply(mode: str) -> str:
    return json.dumps({
        "slug": SLUG, "title": TITLE, "outcome": "README.md has a one-line install instruction",
        "next_action": "Append the install line to README.md",
        "if_then": "When the worker opens it -> edit README.md",
        "acceptance_criteria": CRITERIA, "worker_mode": mode,
        "estimate_p50": "10m", "estimate_p90": "20m", "touches": ["README.md"],
        "tags": ["docs"],
    })


def _run(tmp_path: Path, mode: str, **env_extra):
    env, home = _clean_env(tmp_path, FAKE_CLAUDE_ADD_REPLY=_reply(mode), **env_extra)
    repo = _repo_on(tmp_path / "proj", "main")
    for args in (["init"], ["add", TITLE]):
        r = _macp(args, repo, env)
        assert r.returncode == 0, r.stdout + r.stderr
    up = _macp(["up", "--once"], repo, env)
    calls = [c for c in (tmp_path / "fake-claude.log").read_text().split("\n") if c]
    return up, [c for c in calls if c.startswith("stage ")], home / ".macp" / "vault"


def _block(out: str) -> list[str]:
    lines = out.splitlines()
    return lines[lines.index(f"result: {TITLE} ({SLUG})"):]


def test_quick_run_shows_the_criteria_and_the_workers_own_check(tmp_path):
    up, stages, _ = _run(tmp_path, "quick", MACP_LANGUAGE="en")
    assert up.returncode == 0, up.stdout + up.stderr
    assert stages == ["stage quick"]
    _no_engine_words(up.stdout)
    block = _block(up.stdout)
    assert block[1] == "  status: waiting for your review"
    head = block.index("  done when: 2 condition(s) written down before the work")
    assert block[head + 1:head + 3] == [f"    · {c}" for c in CRITERIA]
    assert ("  checked: self-check — the worker ran it itself: "
            "`grep -n Install README.md` → 1 match") in block
    assert not any("independent verification" in ln for ln in block)
    # one stage ran; the stand-in leaves no transcript → no time line, never a 0
    assert "  this run: 1 stage(s)" in block
    assert not any(ln.startswith("  time:") for ln in block), block
    # the evidence comes before the commands to type next
    assert block.index("  this run: 1 stage(s)") < block.index("  next:")


def test_auto_run_shows_the_verify_sessions_verdicts_as_independent(tmp_path):
    up, stages, _ = _run(tmp_path, "auto", MACP_LANGUAGE="ko")
    out = up.stdout
    assert up.returncode == 0, out + up.stderr
    assert stages == ["stage implement", "stage verify", "stage report"]
    _no_engine_words(out)
    lines = out.splitlines()
    block = lines[lines.index(f"결과: {TITLE} ({SLUG})"):]
    assert block[1] == "  상태: 검토 대기"
    head = block.index("  완료 조건: 일하기 전에 적어 둔 것 2개")
    assert block[head + 1:head + 3] == [f"    · {c}" for c in CRITERIA]
    v = block.index("  확인: 독립 검증 — 따로 띄운 검증 세션이 조건마다 판정했어요")
    assert block[v + 1:v + 3] == [f"    · 통과: {CRITERIA[0]} — README.md L3",
                                  f"    · 통과: {CRITERIA[1]} — README.md L3"]
    assert not any("스스로 확인" in ln for ln in block)
    assert "  요약: Added the install line." in block
    assert "  이 실행: 스테이지 3개" in block
    assert not any(ln.startswith("  걸린 시간:") for ln in block), block


def test_verify_fail_says_it_did_not_pass_and_on_what(tmp_path):
    up, stages, vault = _run(tmp_path, "auto", MACP_LANGUAGE="en",
                             FAKE_CLAUDE_VERIFY_STATUS="fail")
    out = up.stdout
    assert up.returncode == 1, out + up.stderr
    assert stages == ["stage implement", "stage verify"]          # no report
    _no_engine_words(out)
    block = _block(out)
    assert block[1] == "  status: failed"
    v = block.index("  verification: did not pass — a separate verify session held it back")
    assert block[v + 1:v + 3] == ["  conditions it did not meet:",
                                  f"    · not met: {CRITERIA[0]} — README.md has no such line"]
    # the passing criterion is not listed, nor anything that reads like success
    joined = "\n".join(block)
    for word in (CRITERIA[1], "passed:", "waiting for your review", "independent verification",
                 "next:", "merge", "macp complete", "verify FAIL", "FAIL"):
        assert word not in joined, joined
    runs = sorted((vault / "Worker" / "runs").glob(f"*-{SLUG}"))
    assert f"  run record: {runs[-1]}" in block
    assert "  this run: 2 stage(s)" in block          # implement and verify; no report


def test_up_once_ends_with_the_proposals_not_picked_yet(tmp_path):
    """Proposals → pick one → ``up --once``: the rest of the list is offered at
    the end, once, with the numbers to pick."""
    env, _ = _clean_env(tmp_path, MACP_LANGUAGE="en")
    repo = _repo_on(tmp_path / "proj", "main")
    for args in (["init"], ["add"], ["add", "1"]):
        r = _macp(args, repo, env)
        assert r.returncode == 0, r.stdout + r.stderr
    up = _macp(["up", "--once"], repo, env)
    assert up.returncode == 0, up.stdout + up.stderr
    lines = up.stdout.splitlines()
    assert lines[-1] == "1 proposal(s) not picked yet — macp add 2", up.stdout
    assert lines.count(lines[-1]) == 1


# --- the pieces -----------------------------------------------------------------


def test_run_stats_shows_time_only_when_every_stage_has_a_usage_record(tmp_path):
    def write(data):
        (tmp_path / "stages.json").write_text(json.dumps(data), encoding="utf-8")

    rec = {"duration_ms": 30_500, "num_turns": 9}
    write({"completed": ["implement", "verify", "report"],
           "usage": {"implement": rec, "verify": rec, "report": rec}})
    assert lite.run_stats(tmp_path) == {"stages": 3, "seconds": 91.5, "turns": 27}
    write({"completed": ["implement", "verify"],
           "usage": {"implement": rec, "verify": {"unavailable": "transcript not found"}}})
    assert lite.run_stats(tmp_path) == {"stages": 2}          # partial → no undercount
    write({"completed": ["quick"], "usage": {"quick": {"duration_ms": 0, "num_turns": 0}}})
    assert lite.run_stats(tmp_path) == {"stages": 1}          # never a 0
    write({"completed": ["quick"], "usage": {"quick": {"duration_ms": 41_000}}})
    assert lite.run_stats(tmp_path) == {"stages": 1, "seconds": 41.0}
    write({"model_tier": "light"})
    assert lite.run_stats(tmp_path) == {}
    assert lite.run_stats(None) == {}


def test_evidence_lines_render_the_time_line_when_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    (tmp_path / "stages.json").write_text(json.dumps(
        {"completed": ["quick"], "usage": {"quick": {"duration_ms": 41_000, "num_turns": 14}}}))
    (tmp_path / "quick.md").write_text("overall_status: pass\n- checks: -\n")
    lines = lite.evidence_lines(tmp_path, "no-such-task", tmp_path, "review")
    assert lines == ["  checked: self-check — the worker left no record of the checks it ran",
                     "  this run: 1 stage(s)", "  time: 41s · 14 turns"]


def test_read_verify_reads_the_criteria_table_by_its_header(tmp_path):
    (tmp_path / "verify.md").write_text(
        "---\noverall_status: fail\n---\n\n## Checks Run\n\n| # | Command | Exit |\n|---|---|---|\n"
        "| 1 | `x` | 0 |\n\n## Acceptance Criteria\n\n"
        "| # | Criterion | Check | Status | Evidence |\n|---|---|---|---|---|\n"
        '| 1 | "tests pass" | #1 | PASS | 12 passed |\n'
        "| 2 | a \\| b | diff | UNVERIFIED | - |\n\n## Branch State\n\n| not | this |\n")
    assert lite.read_verify(tmp_path) == {
        "status": "fail",
        "rows": [("tests pass", "PASS", "12 passed"), ("a | b", "UNVERIFIED", "")]}
    (tmp_path / "verify.md").unlink()
    assert lite.read_verify(tmp_path) is None
