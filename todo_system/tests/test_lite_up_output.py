"""What a person reads from ``macp up --once`` and ``macp status`` (todo_system/lite.py).

The end-to-end tests run the real ``macp`` entry point (``_entry`` → ``lite.main``
→ ``cmd_up``) in a clean HOME with the stand-in ``claude``
(``fixtures/lite_fake_claude/claude``), so the real orchestrator and runner
produce the output, not a formatter fed by hand. They pin:

* progress — plain sentences, none of the engine's counters, mailbox lines or
  ledger state names, and no line twice;
* result — a block per task with the branch, ``git diff --stat`` lines, the run
  record's summary and the commands to type next, in a repository whose branch
  is not called ``main``;
* failure — the reason and the run record path, exit code 1, nothing that reads
  like a result to review (the closing tick has already re-queued the task);
* drain — one ``--once`` runs every task queued when it started, one round each;
* ``--verbose`` — the engine's lines exactly as before;
* ``macp status`` — the same words.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from todo_system import lite
from todo_system.orchestrator import assignment as A
from todo_system.tests.test_lite import _clean_env, _git, _macp

SLUG = "readme-install-line"
TITLE = "Add an install line to the README"
FORBIDDEN = ("candidates=", "dispatched=", "reaped=", "recv TASK_ASSIGN", "nudge#",
             "in_progress", "awaiting_human", "RESULT:", "processed 1 message",
             "== dispatch ==", "[accepted]")


def _repo_on(path: Path, branch: str) -> Path:
    """The user's repository: one commit on ``branch``, no remote."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", branch)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid",
         "commit", "-q", "-m", "init")
    return path


def _first_run(tmp_path: Path, *, branch: str = "main", up_args=("--once",), **env_extra):
    env, home = _clean_env(tmp_path, **env_extra)
    repo = _repo_on(tmp_path / "proj", branch)
    for args in (["init"], ["add", "Add an install line to the README"]):
        r = _macp(args, repo, env)
        assert r.returncode == 0, r.stdout + r.stderr
    up = _macp(["up", *up_args], repo, env)
    status = _macp(["status"], repo, env)
    return SimpleNamespace(env=env, home=home, repo=repo, up=up, status=status,
                           vault=home / ".macp" / "vault")


def _no_engine_words(text: str) -> None:
    for word in FORBIDDEN:
        assert word not in text, f"{word!r} in default output:\n{text}"


def test_up_once_default_output_is_sentences_and_a_result_block(tmp_path):
    run = _first_run(tmp_path, branch="trunk", MACP_LANGUAGE="en")
    out = run.up.stdout
    assert run.up.returncode == 0, out + run.up.stderr
    _no_engine_words(out)
    lines = out.splitlines()
    # progress: sent -> working on <title> -> finished, each said once, in order
    sent = lines.index("sent 1 task(s) to the worker")
    working = lines.index(f"the worker is working on “{TITLE}”…")
    finished = next(i for i, ln in enumerate(lines) if ln.startswith("the worker finished ("))
    assert sent < working < finished
    said = [ln for ln in lines if ln.strip() and not ln.startswith(" ")]
    assert len(said) == len(set(said)), out
    # result block: branch, diff stat, summary, next commands
    head = lines.index(f"result: {TITLE} ({SLUG})")
    block = "\n".join(lines[head:])
    branch = f"worker/{SLUG}"
    assert "  status: waiting for your review" in block
    assert f"  branch: {branch} in {run.repo}" in block
    assert "  changes: 1 file changed, 2 insertions(+)" in block
    assert "    README.md | 2 ++" in block
    assert "  summary: one README line" in block
    # the base is the user's own commit, found without naming the default branch
    base = _git(run.repo, "rev-parse", "--short", "trunk")
    assert f"    git -C {run.repo} diff {base} {branch}" in block
    assert f"    git -C {run.repo} merge {branch}" in block
    assert f"    macp complete {SLUG}" in block
    assert "main" not in block.replace(str(run.repo), "")
    # the commands it prints work as printed
    diff = subprocess.run(["git", "-C", str(run.repo), "diff", base, branch],
                          capture_output=True, text=True)
    assert diff.returncode == 0 and "+Install:" in diff.stdout
    # status says the same in the same words
    st = run.status.stdout
    assert run.status.returncode == 0, st + run.status.stderr
    _no_engine_words(st)
    assert f"  {TITLE} ({SLUG})" in st and "    status: waiting for your review" in st
    assert f"      macp complete {SLUG}" in st


def test_up_once_failure_says_why_and_where_and_does_not_look_like_a_result(tmp_path):
    run = _first_run(tmp_path, MACP_LANGUAGE="ko", FAKE_CLAUDE_STAGE_STATUS="fail")
    out = run.up.stdout
    assert run.up.returncode == 1, out + run.up.stderr
    _no_engine_words(out)
    assert "태스크 1개를 워커에 보냈어요" in out
    assert f"결과: {TITLE} ({SLUG})" in out
    assert "  상태: 실패" in out
    assert "  이유: README.md is generated from docs/readme.tmpl; the task names the wrong file" in out
    runs = sorted((run.vault / "Worker" / "runs").glob(f"*-{SLUG}"))
    assert runs and f"  런 기록: {runs[-1]}" in out
    # the closing tick re-queued it: say so, and offer nothing to review or merge
    assert "다음 `macp up`에서 다시 시도해요" in out
    assert str(run.vault / "Todo" / "items" / f"{SLUG}.md") in out
    for word in ("검토 대기", "다음에 칠 명령", "merge", "macp complete"):
        assert word not in out, out
    # status reads the re-queued row as the failure it was
    st = run.status.stdout
    _no_engine_words(st)
    assert "    상태: 실패" in st and "    이유: README.md is generated" in st
    assert "검토 대기" not in st


def test_up_once_verbose_keeps_the_engine_lines(tmp_path):
    run = _first_run(tmp_path, up_args=("--once", "--verbose"), MACP_LANGUAGE="en")
    out = run.up.stdout
    assert run.up.returncode == 0, out + run.up.stderr
    assert "== dispatch ==" in out and "recv TASK_ASSIGN task=readme-install-line" in out
    assert f"dispatched {SLUG} -> worker-default" in out
    # collect ran after the worker and before the closing tick
    assert out.index("processed 1 message(s)") < out.index("== collect results ==") \
        < out.rindex("candidates=")
    assert f"awaiting_human {SLUG}" in out and "nudge#0" in out
    # the result block follows the engine's lines
    assert out.rindex("nudge#0") < out.index(f"result: {TITLE} ({SLUG})")
    # no progress sentences in verbose mode: the engine says the same
    assert "sent 1 task(s)" not in out


def _add_reply(slug: str, title: str, path: str) -> str:
    return json.dumps({
        "slug": slug, "title": title, "outcome": f"{title} is done",
        "next_action": f"Edit {path}", "if_then": f"When the worker opens it -> edit {path}",
        "acceptance_criteria": [f"{path} has the new line"], "worker_mode": "quick",
        "estimate_p50": "10m", "estimate_p90": "20m", "touches": [path], "tags": ["docs"],
    })


DRAIN = (("readme-install-line", "Add an install line to the README"),
         ("readme-usage-line", "Add a usage line to the README"),
         ("readme-license-line", "Add a license line to the README"))


def test_up_once_drains_the_queue_it_started_with(tmp_path):
    """docs/design/lite-first-run.md §6 leaf 3: three tasks queued, one
    `macp up --once` → all three wait for review and no row is left assigned."""
    env, home = _clean_env(tmp_path, MACP_LANGUAGE="en")
    repo = _repo_on(tmp_path / "proj", "main")
    vault = home / ".macp" / "vault"
    assert _macp(["init"], repo, env).returncode == 0
    for slug, title in DRAIN:
        r = _macp(["add", title], repo, {**env, "FAKE_CLAUDE_ADD_REPLY":
                                         _add_reply(slug, title, "README.md")})
        assert r.returncode == 0 and f"task added: {slug} (quick)" in r.stdout, \
            r.stdout + r.stderr

    up = _macp(["up", "--once"], repo, env)
    out = up.stdout
    assert up.returncode == 0, out + up.stderr
    _no_engine_words(out)

    rows = {a.task_id: a for a in A.Ledger(vault / "Worker" / "assignments").all()}
    assert set(rows) == {slug for slug, _ in DRAIN}
    assert {a.state for a in rows.values()} == {A.AWAITING_HUMAN}
    assert [a for a in rows.values() if a.state == A.DISPATCHED] == []
    # one quick stage per task, each run once
    calls = [c for c in (tmp_path / "fake-claude.log").read_text().split("\n") if c]
    assert calls.count("stage quick") == 3
    # every task names its turn, and each has a result block to review
    lines = out.splitlines()
    for slug, title in DRAIN:
        assert lines.count(f"the worker is working on “{title}”…") == 1, out
        head = lines.index(f"result: {title} ({slug})")
        assert lines[head + 1] == "  status: waiting for your review", out
        assert f"worker/{slug}" in _git(repo, "branch", "--list", f"worker/{slug}")
    assert sum(ln.startswith("the worker finished (") for ln in lines) == 1
    # the next call has nothing left to run
    again = _macp(["up", "--once"], repo, env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "no task is waiting for the worker" in again.stdout
    calls = [c for c in (tmp_path / "fake-claude.log").read_text().split("\n") if c]
    assert calls.count("stage quick") == 3


# --- the pieces, without a subprocess ----------------------------------------------


class _Tty(io.StringIO):
    def isatty(self):
        return True


class _Eng:
    def __init__(self, rows):
        self.rows = rows

    def ledger(self):
        return self.rows


def _row(slug, state, title, **kw):
    return SimpleNamespace(task_id=slug, state=state, payload={"summary": title},
                           last_note=kw.get("last_note", ""), decision=kw.get("decision", {}),
                           blocked_on=kw.get("blocked_on", ""), history=kw.get("history", []))


def test_progress_on_a_terminal_redraws_one_line(monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    now = [100.0]
    sent = [_row("a-task", A.DISPATCHED, "Task A")]
    tty = _Tty()
    p = lite.Progress(_Eng(sent), sent, stream=tty, clock=lambda: now[0], interval=3600)
    p.start()
    for t in (101.0, 165.0):
        now[0] = t
        p.poll()
    now[0] = 170.0
    p.stop()
    text = tty.getvalue()
    assert text.count("\r\x1b[K") == 3                   # first draw + two redraws
    assert "the worker is working on “Task A”… (1m 05s)" in text
    assert text.endswith("\nthe worker finished (1m 10s)\n")
    finished_lines = [ln for ln in text.split("\n") if ln and "\r" not in ln]
    assert finished_lines == ["sent 1 task(s) to the worker", "the worker finished (1m 10s)"]


def test_progress_in_a_pipe_names_each_task_once(monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    sent = [_row("a-task", A.DISPATCHED, "Task A"), _row("b-task", A.DISPATCHED, "Task B")]
    eng = _Eng(sent)
    pipe = io.StringIO()
    p = lite.Progress(eng, sent, stream=pipe, clock=lambda: 0.0, interval=3600)
    p.start()
    for active in ("a-task", "a-task", "b-task", "b-task"):
        eng.rows = [_row(s, A.IN_PROGRESS if s == active else A.DISPATCHED, s.upper())
                    for s in ("a-task", "b-task")]
        p.poll()
    p.stop()
    assert pipe.getvalue().splitlines() == [
        "sent 2 task(s) to the worker",
        "the worker takes them one at a time (2 tasks)",
        "the worker is working on “Task A”…",
        "the worker is working on “Task B”…",
        "the worker finished (0s)",
    ]


def test_progress_names_a_task_a_later_round_sent(monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    first = [_row("a-task", A.DISPATCHED, "Task A")]
    pipe = io.StringIO()
    p = lite.Progress(_Eng(first), first, stream=pipe, clock=lambda: 0.0, interval=3600)
    p.start()
    p.add([_row("b-task", A.DISPATCHED, "Task B")])
    p.add([_row("b-task", A.DISPATCHED, "Task B")])          # already named: silent
    p.stop()
    assert pipe.getvalue().splitlines() == [
        "sent 1 task(s) to the worker",
        "the worker is working on “Task A”…",
        "the worker is working on “Task B”…",
        "the worker finished (0s)",
    ]
    # nothing went in the first round, then a later one sent a task
    pipe = io.StringIO()
    p = lite.Progress(_Eng([]), [], stream=pipe, clock=lambda: 0.0, interval=3600)
    p.start()
    p.add([_row("c-task", A.DISPATCHED, "Task C")])
    p.stop()
    assert pipe.getvalue().splitlines()[1:] == [
        "sent 1 task(s) to the worker",
        "the worker is working on “Task C”…",
        "the worker finished (0s)",
    ]


def test_next_round_runs_only_tasks_queued_at_the_start_and_never_twice():
    a, b, c = (_row(s, A.DISPATCHED, s) for s in ("a", "b", "c"))
    done = _row("d", A.AWAITING_HUMAN, "d")
    queued = {"a", "b", "c", "d"}
    assert lite.next_round([done, b], queued=queued, ran={"a", "d"}) == [b]
    # a task added after the call started waits for the next call
    assert lite.next_round([done, b], queued={"a", "d"}, ran={"a", "d"}) == []
    # a re-queued failure holds the slot: stop rather than run it again
    assert lite.next_round([a, b], queued=queued, ran={"a"}) == []
    assert lite.next_round([done], queued=queued, ran={"d"}) == []
    # the worker takes every assigned envelope, so a round is all of them
    assert lite.next_round([b, c], queued={"b"}, ran=set()) == [b, c]


def test_up_once_rounds_are_bounded_by_the_module_constant(monkeypatch, tmp_path):
    """A queue that never empties (each closing tick assigns a fresh task) stops
    after UP_ONCE_MAX_ROUNDS rounds; collect still precedes every closing tick."""
    (tmp_path / "Todo" / "items").mkdir(parents=True)
    names = [f"t{i}" for i in range(lite.UP_ONCE_MAX_ROUNDS + 5)]
    for n in names:
        (tmp_path / "Todo" / "items" / f"{n}.md").write_text("x")
    calls: list[str] = []
    ticks = iter(range(len(names) + 1))
    assigned: list = []

    def tick(self):
        calls.append("tick")
        i = next(ticks)
        assigned[:] = [_row(names[i], A.DISPATCHED, names[i])]
        return 0

    def ledger(self):
        return list(assigned)

    monkeypatch.setattr(lite.Engine, "tick", tick)
    monkeypatch.setattr(lite.Engine, "ledger", ledger)
    for name in ("sync_tasks", "run_worker_once", "collect",
                 "publish_local_branches", "commit_tasks"):
        monkeypatch.setattr(lite.Engine, name, lambda self, _n=name: calls.append(_n) or 0)
    monkeypatch.setattr(lite, "print_results", lambda *a, **k: False)
    assert lite.up_once(tmp_path, stream=io.StringIO()) == 0
    assert calls.count("run_worker_once") == lite.UP_ONCE_MAX_ROUNDS
    one_round = ["run_worker_once", "collect", "tick", "publish_local_branches", "commit_tasks"]
    assert calls == ["sync_tasks", "tick"] + one_round * lite.UP_ONCE_MAX_ROUNDS


def test_classify_reads_the_row_in_plain_kinds():
    fail = {"status": "fail", "notes": "the reason", "summary": ""}
    assert lite.classify(_row("s", A.AWAITING_HUMAN, "t"), {"status": "pass"})[0] == "review"
    assert lite.classify(_row("s", A.AWAITING_HUMAN, "t"), fail) == ("failed", "the reason")
    asks = _row("s", A.AWAITING_HUMAN, "t", decision={"question": "Which one?"})
    assert lite.classify(asks, {}) == ("question", "Which one?")
    blocked = _row("s", A.AWAITING_HUMAN, "t", blocked_on="upstream PR #3")
    assert lite.classify(blocked, {}) == ("blocked", "upstream PR #3")
    requeued = _row("s", A.DISPATCHED, "t", last_note="quick FAIL — not merged",
                    history=[{"type": "ACCEPT"}, {"type": "FAIL"}])
    assert lite.classify(requeued, {}) == ("failed", "quick FAIL — not merged")
    assert lite.classify(_row("s", A.DISPATCHED, "t"), {})[0] == "queued"
    assert lite.classify(_row("s", A.IN_PROGRESS, "t"), {})[0] == "running"
    assert lite.classify(_row("s", A.DONE, "t"), {})[0] == "done"


def test_read_run_record_prefers_the_report_tldr(tmp_path):
    (tmp_path / "report.md").write_text(
        "---\noverall_status: pass\n---\n\n## TL;DR (한 줄)\n\nAdded the flag.\n\n## 무엇을\n")
    (tmp_path / "quick.md").write_text("- change: ignored\n")
    assert lite.read_run_record(tmp_path) == {"status": "pass", "summary": "Added the flag.",
                                              "notes": ""}
    (tmp_path / "report.md").unlink()
    (tmp_path / "quick.md").write_text("overall_status: skip\n- change: none\n- notes: -\n")
    assert lite.read_run_record(tmp_path) == {"status": "skip", "summary": "", "notes": ""}
    assert lite.read_run_record(None) == {}
