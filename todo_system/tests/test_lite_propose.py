"""``macp add`` with no sentence proposes, ``macp add <number…>`` picks
(todo_system/lite.py :func:`propose` / :func:`pick`; docs/design/lite-first-run.md
§5 and §6 leaf 2).

The command tests run the real ``macp`` entry point in a subprocess with a clean
HOME and the fake ``claude`` (``fixtures/lite_fake_claude/claude``) first on
PATH, exactly like test_lite.py's path test. The fake logs every call's argv
(after the prompt), cwd and cwd entries to ``FAKE_CLAUDE_CALLS``, so a test can
see which tools the proposal call was allowed and where it ran.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from todo_system import lite, task_validate
from todo_system.tests.test_lite import _clean_env, _git, _macp, _task_fields, _user_repo


def _env(tmp_path: Path, **extra: str) -> tuple[dict, Path]:
    return _clean_env(tmp_path, MACP_LANGUAGE="en",
                      FAKE_CLAUDE_CALLS=str(tmp_path / "fake-calls.jsonl"), **extra)


def _run(args: list[str], cwd: Path, env: dict):
    """`macp …` with no terminal on stdin (a script, the plugin, the gate)."""
    return subprocess.run([sys.executable, "-m", "todo_system._entry", *args], cwd=cwd,
                          env=env, capture_output=True, text=True, timeout=900,
                          stdin=subprocess.DEVNULL)


def _calls(tmp_path: Path) -> list[dict]:
    p = tmp_path / "fake-calls.jsonl"
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln]


def _repo_state(repo: Path) -> tuple[str, str, str]:
    return (_git(repo, "status", "--porcelain", "--ignored"),
            _git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
            _git(repo, "rev-parse", "HEAD"))


def _tasks(vault: Path) -> list[str]:
    return sorted(p.stem for p in (vault / "Todo" / "items").glob("*.md"))


def _one_line_error(r) -> str:
    err = r.stderr.strip()
    assert r.returncode == 1, r.stdout + r.stderr
    assert "\n" not in err and "Traceback" not in err, err
    return err


# --- the command path: propose (read-only) → pick (no model) → up --once -------------


def test_propose_is_read_only_and_pick_makes_only_the_picked_task(tmp_path):
    env, home = _env(tmp_path)
    vault = home / ".macp" / "vault"
    repo = _user_repo(tmp_path / "proj")
    assert _macp(["init"], repo, env).returncode == 0
    before = _repo_state(repo)

    # 1. `macp add` (no sentence, no terminal): numbered proposals with evidence
    prop = _run(["add"], repo, env)
    assert prop.returncode == 0, prop.stdout + prop.stderr
    out = prop.stdout
    assert "nothing has been changed yet" in out
    assert "1. Add an install line to the README — quick · ~10m · README.md" in out
    assert "2. Add a usage line to the README — quick" in out
    assert "evidence: README.md:1 — the README has a title and no install line" in out
    # the proposal whose evidence names a file that is not in the repository is left out
    assert "missing" not in out and "  3. " not in out
    assert "left out 1 proposal(s)" in out
    assert "to pick: macp add <number…> (numbers: 1 2)" in out

    # … and nothing changed: the repository (status, refs, HEAD), and no task file
    assert _repo_state(repo) == before
    assert not (repo / ".macp").exists() and not (repo / "AGENTS.md").exists()
    assert _tasks(vault) == []

    # the one model call: read-only tools only, in a checkout that is not the user's
    calls = _calls(tmp_path)
    assert [c["kind"] for c in calls] == ["probe", "propose"]
    call = calls[-1]
    argv = call["argv"]
    i = argv.index("--allowed-tools")
    assert argv[i + 1:] == ["Read", "Grep", "Glob"]
    assert argv.count("--allowed-tools") == 1
    assert not any(a.startswith(("--dangerously", "--permission-mode", "--add-dir"))
                   for a in argv)
    assert argv[argv.index("--max-turns") + 1] == str(lite.PROPOSE_MAX_TURNS)
    cwd = Path(call["cwd"]).resolve()
    assert cwd != repo.resolve() and repo.resolve() not in cwd.parents
    assert vault.resolve() not in cwd.parents
    assert "README.md" in call["entries"]           # a checkout of the repository …
    assert not cwd.exists()                          # … that is gone afterwards
    # the clone it was taken from is the worker's, under the vault's worker_root
    assert (home / ".macp" / "work" / "proj" / ".git").exists()
    assert _git(home / ".macp" / "work" / "proj", "worktree", "list").count("\n") == 0

    # the list waits in the vault, outside git
    state = list((vault / "Worker" / "_state" / "lite-proposals").glob("*.json"))
    assert len(state) == 1
    assert _git(vault, "status", "--porcelain") == ""

    # 2. a number that is not on the list: one line, nothing made, no model call
    bad = _run(["add", "9"], repo, env)
    assert "there is no proposal 9 — numbers you can pick: 1 2" in _one_line_error(bad)
    bad2 = _run(["add", "1", "9"], repo, env)      # all-or-nothing
    assert "there is no proposal 9" in _one_line_error(bad2)
    assert _tasks(vault) == [] and _repo_state(repo) == before

    # 3. `macp add 1`: the task file, with no model call at all
    n_calls = len(_calls(tmp_path))
    picked = _run(["add", "1"], repo, env)
    assert picked.returncode == 0, picked.stdout + picked.stderr
    assert len(_calls(tmp_path)) == n_calls
    assert "task added: readme-install-line (quick)" in picked.stdout
    assert "1 proposal(s) not picked yet — macp add 2" in picked.stdout
    assert "next: macp up --once" in picked.stdout
    assert _tasks(vault) == ["readme-install-line"]
    task = vault / "Todo" / "items" / "readme-install-line.md"
    assert [i for i in task_validate.validate_file(task) if i.level == task_validate.ERROR] == []
    text = task.read_text(encoding="utf-8")
    assert "proposal 1 from macp add — a newcomer has to guess it" in text
    assert "evidence: README.md:1" in text
    # a task now exists, so the repository is registered (leaf 1), and only then
    assert "first task here, so the repository is now registered" in picked.stdout
    assert (repo / ".macp" / "config.toml").is_file()
    assert _git(repo, "for-each-ref", "--format=%(refname) %(objectname)") == before[1]

    # a picked number is gone; the rest keep their numbers
    again = _run(["add", "1"], repo, env)
    assert "there is no proposal 1 — numbers you can pick: 2" in _one_line_error(again)

    # 4. the picked task runs like any other: one quick stage, a branch to review
    up = _macp(["up", "--once"], repo, env)
    assert up.returncode == 0, up.stdout + up.stderr
    assert "status: waiting for your review" in up.stdout
    assert _git(repo, "log", "--format=%s", "main..worker/readme-install-line") == \
        "chore(worker): readme-install-line — add an install line"
    assert [c["kind"] for c in _calls(tmp_path)] == ["probe", "propose", "stage quick"]

    # 5. the last one: the list is used up
    last = _run(["add", "2"], repo, env)
    assert last.returncode == 0, last.stdout + last.stderr
    assert "task added: readme-usage-line (quick)" in last.stdout
    assert "not picked yet" not in last.stdout
    assert state[0].exists() is False
    empty = _run(["add", "2"], repo, env)
    assert "no proposals to pick" in _one_line_error(empty)


def test_pick_before_any_proposal_is_one_line_and_calls_nothing(tmp_path):
    env, home = _env(tmp_path)
    repo = _user_repo(tmp_path / "proj")
    assert _macp(["init"], repo, env).returncode == 0
    r = _run(["add", "1"], repo, env)
    assert "run macp add without a sentence first" in _one_line_error(r)
    assert [c["kind"] for c in _calls(tmp_path)] == ["probe"]
    assert _git(repo, "status", "--porcelain") == ""


def test_a_terminal_picks_below_the_list(tmp_path):
    """In a terminal `macp add` asks for numbers under the list; the answer goes
    through the same pick (no second model call)."""
    env, home = _env(tmp_path)
    vault = home / ".macp" / "vault"
    repo = _user_repo(tmp_path / "proj")
    assert _macp(["init"], repo, env).returncode == 0
    code = ("import builtins, sys\n"
            "from todo_system import _entry, lite\n"
            "lite._interactive = lambda: True\n"
            "builtins.input = lambda prompt='': (print(prompt, end=''), '2')[1]\n"
            "sys.exit(_entry.main(['add']))\n")
    r = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True,
                       text=True, timeout=900, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "numbers to pick (space-separated, Enter = none):" in r.stdout
    assert "task added: readme-usage-line (quick)" in r.stdout
    assert "1 proposal(s) not picked yet — macp add 1" in r.stdout
    assert "to pick: macp add" not in r.stdout
    assert _tasks(vault) == ["readme-usage-line"]
    assert [c["kind"] for c in _calls(tmp_path)] == ["probe", "propose"]


@pytest.mark.parametrize("reply,needle", [
    (json.dumps({"proposals": [_task_fields(evidence="nowhere.py:1", why="w")]}),
     "no usable proposal came back (all 1"),
    ("I looked around and found nothing.", "was not a list of proposals"),
])
def test_no_usable_proposal_is_one_line_and_saves_nothing(tmp_path, reply, needle):
    env, home = _env(tmp_path, FAKE_CLAUDE_PROPOSE_REPLY=reply)
    vault = home / ".macp" / "vault"
    repo = _user_repo(tmp_path / "proj")
    assert _macp(["init"], repo, env).returncode == 0
    r = _run(["add"], repo, env)
    assert needle in _one_line_error(r)
    assert _tasks(vault) == []
    assert not (vault / "Worker" / "_state" / "lite-proposals").exists() or \
        list((vault / "Worker" / "_state" / "lite-proposals").glob("*.json")) == []
    assert _git(repo, "status", "--porcelain") == ""


def test_proposals_already_queued_are_left_out(tmp_path):
    """A proposal whose slug an open task already has is not shown again, and the
    open task is named to the model."""
    env, home = _env(tmp_path)
    vault = home / ".macp" / "vault"
    repo = _user_repo(tmp_path / "proj")
    assert _macp(["init"], repo, env).returncode == 0
    assert _macp(["add", "Add an install line to the README"], repo, env).returncode == 0
    assert _tasks(vault) == ["readme-install-line"]
    r = _run(["add"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1. Add a usage line to the README" in r.stdout
    assert "install line to the README —" not in r.stdout
    assert "left out 2 proposal(s)" in r.stdout


# --- the checks one proposal goes through ---------------------------------------------


@pytest.fixture
def small_repo(tmp_path):
    repo = _user_repo(tmp_path / "r")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("a = 1\n# TODO: b\nc = 3\n", encoding="utf-8")
    _git(repo, "add", "src/app.py")
    _git(repo, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid",
         "commit", "-q", "-m", "app")
    return repo


@pytest.mark.parametrize("evidence,ok", [
    ("src/app.py:2 — TODO: b", True),
    ("`src/app.py:1-3`", True),
    ("./README.md:1", True),
    ("README.md — no install line", True),
    ("src/app.py:4", False),               # past the end of the file
    ("src/app.py:0", False),
    ("src/nope.py:1", False),              # no such file
    ("src:1", False),                      # a directory, not a file
    ("/etc/passwd:1", False),
    ("../outside.txt:1", False),
    ("", False),
])
def test_evidence_must_name_a_file_and_lines_in_it(small_repo, evidence, ok):
    assert lite.evidence_holds(small_repo, "HEAD", evidence) is ok


@pytest.mark.parametrize("over,kept", [
    ({}, True),
    ({"estimate_p90": "45m"}, False),      # bigger than quick
    ({"estimate_p90": "1h"}, False),
    ({"worker_mode": "auto"}, False),
    ({"evidence": "src/gone.py:1"}, False),
    ({"why": ""}, False),
    ({"why": "two\nlines"}, False),
    ({"slug": "Bad Slug"}, False),         # the `macp add` field checks still apply
    ({"slug": "already-open"}, False),     # an open task has it
])
def test_check_proposal(small_repo, over, kept, monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    obj = _task_fields(**{"evidence": "src/app.py:2 — TODO: b", "why": "it is left over",
                          **over})
    got = lite.check_proposal(obj, small_repo, "HEAD", {"already-open"})
    assert (got is not None) is kept
    if kept:
        assert got["evidence"] == "src/app.py:2 — TODO: b" and got["why"] == "it is left over"


def test_check_proposal_drops_a_repeated_slug(small_repo):
    taken: set[str] = set()
    obj = _task_fields(evidence="src/app.py:2", why="w")
    assert lite.check_proposal(obj, small_repo, "HEAD", taken) is not None
    assert lite.check_proposal(dict(obj), small_repo, "HEAD", taken) is None


def test_the_sentence_add_call_is_unchanged(tmp_path, monkeypatch):
    """`macp add "<sentence>"` keeps its one-turn call with no tool list in an
    empty temp directory — only the proposal call passes --allowed-tools."""
    seen: list = []

    def fake_run(argv, cwd=None, **_k):
        seen.append((argv, cwd))
        return subprocess.CompletedProcess(argv, 0, json.dumps(_task_fields()), "")

    from todo_system.orchestrator import model_select
    monkeypatch.setattr(model_select, "resolve_model", lambda **_k: "fake-model")
    monkeypatch.setattr(lite.shutil, "which", lambda _n: "/usr/bin/claude")
    monkeypatch.setattr(lite.subprocess, "run", fake_run)
    assert lite.ask_claude("## The request (verbatim)\nx")["slug"] == "fix-usage-typo"
    argv, cwd = seen[-1]
    assert argv[argv.index("--max-turns") + 1] == "1" and "--allowed-tools" not in argv
    assert Path(cwd).name.startswith("macp-add-")
