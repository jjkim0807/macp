"""Tests for ``todo_system.session_end`` — the one-shot session-end checklist.

Convention mirrors ``test_session_log.py``: real throwaway git repos in
``tmp_path`` rather than mocks (the failure mode worth catching is "session-end
mis-commits or mis-classifies against a real working tree"), and the shared
``isolated_vault`` fixture for anything that records/commits a journal, so an
unpatched run can never ``git commit`` into the developer's real vault.

Pure classification/sync/daemon helpers are exercised against bare ``tmp_path``
git repos with an explicit ``root`` argument, so they need no vault redirection.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from todo_system import paths, session_end, session_log


# ---------------------------------------------------------------------------
# git helpers (real repos in tmp_path) — copied from test_session_log to keep
# that module untouched.
# ---------------------------------------------------------------------------


def _run_git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)], capture_output=True, check=True
    )
    _run_git(path, "config", "user.email", "test@example.com")
    _run_git(path, "config", "user.name", "Test User")
    _run_git(path, "config", "commit.gpgsign", "false")
    _run_git(path, "config", "core.hooksPath", str(path / ".no-hooks"))
    return path


def _commit(repo: Path, filename: str, subject: str) -> str:
    (repo / filename).write_text(filename, encoding="utf-8")
    _run_git(repo, "add", filename)
    _run_git(repo, "commit", "-q", "-m", subject)
    return _run_git(repo, "rev-parse", "HEAD")


def _write(repo: Path, rel: str, content: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# classify_status (AC: the §10.1 buckets)
# ---------------------------------------------------------------------------


def test_classify_buckets_worker_as_ignorable_and_notes_as_must_commit(tmp_path):
    # Seed the dirs as tracked first — as they are in the real vault — so git
    # reports individual paths (`` M Notes/keep.md``, ``?? Worker/foo``) rather than
    # collapsing a wholly-untracked dir to ``?? Notes/``. The modified tracked file
    # also exercises the leading-space `` M`` porcelain code (the strip regression).
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "Notes/keep.md", "existing\n")
    _write(repo, "Worker/keep", "existing\n")
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "seed vault dirs")

    _write(repo, "Notes/keep.md", "edited\n")  # ` M Notes/keep.md`
    _write(repo, "Worker/foo", "runtime churn\n")  # `?? Worker/foo`

    buckets = session_end.classify_status(repo)

    assert buckets["must_commit"] == ["Notes/keep.md"]
    assert buckets["ignorable"] == ["Worker/foo"]


def test_classify_marks_gitignored_paths_as_ignored(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _write(repo, ".gitignore", "Todo/todo.db\n")
    _write(repo, "Todo/keep.md", "existing\n")  # keeps Todo/ from collapsing
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "seed gitignore")
    _write(repo, "Todo/todo.db", "binary-ish\n")

    buckets = session_end.classify_status(repo)

    assert "Todo/todo.db" in buckets["ignored"]
    assert "Todo/todo.db" not in buckets["must_commit"]


# ---------------------------------------------------------------------------
# Memory/index.md is classified by its DIFF, not its path (AC#5 / R1 §4)
# ---------------------------------------------------------------------------

_INDEX_BEFORE = "---\nlast_synced: 2026-09-04T10:00:00\nfoo: bar\n---\n\nbody\n"


def _seed_index(repo: Path) -> None:
    _write(repo, "Memory/index.md", _INDEX_BEFORE)
    _run_git(repo, "add", "Memory/index.md")
    _run_git(repo, "commit", "-q", "-m", "seed index")


def test_index_md_last_synced_only_change_is_ignorable(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _seed_index(repo)
    _write(repo, "Memory/index.md", _INDEX_BEFORE.replace("10:00:00", "11:00:00"))

    assert session_end._index_only_last_synced(repo) is True
    buckets = session_end.classify_status(repo)
    assert buckets["ignorable"] == ["Memory/index.md"]
    assert buckets["must_commit"] == []


def test_index_md_other_line_change_is_must_commit(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _seed_index(repo)
    changed = _INDEX_BEFORE.replace("10:00:00", "11:00:00").replace("foo: bar", "foo: CHANGED")
    _write(repo, "Memory/index.md", changed)

    assert session_end._index_only_last_synced(repo) is False
    buckets = session_end.classify_status(repo)
    assert buckets["must_commit"] == ["Memory/index.md"]
    assert buckets["ignorable"] == []


def test_index_md_untracked_is_must_commit(tmp_path):
    """An index.md that never made it into HEAD has an empty diff → not the
    daemon's last_synced churn → the human must commit it."""
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "Memory/keep.md", "existing\n")  # keeps Memory/ from collapsing
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-q", "-m", "seed")
    _write(repo, "Memory/index.md", _INDEX_BEFORE)  # untracked

    assert session_end._index_only_last_synced(repo) is False
    assert "Memory/index.md" in session_end.classify_status(repo)["must_commit"]


# ---------------------------------------------------------------------------
# sync_status (report only; ahead>0 is normal)
# ---------------------------------------------------------------------------


def test_sync_status_reports_behind_and_ahead(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    base = _commit(repo, "a.txt", "base")
    _run_git(repo, "update-ref", "refs/remotes/origin/main", base)
    assert session_end.sync_status(repo) == (0, 0)

    _commit(repo, "b.txt", "ahead one")
    assert session_end.sync_status(repo) == (0, 1)


def test_sync_status_is_none_without_an_origin_main_ref(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "a.txt", "base")
    assert session_end.sync_status(repo) is None


# ---------------------------------------------------------------------------
# daemon liveness (report only; never restart)
# ---------------------------------------------------------------------------


def test_parse_daemon_pids_reads_the_pid_column():
    text = (
        "PID\tStatus\tLabel\n"
        "12345\t0\tcom.example.secondbrain.todo-sync\n"
        "-\t0\tcom.example.secondbrain.worker\n"
        "999\t0\tcom.apple.something.else\n"  # non-secondbrain → skipped
    )
    assert session_end._parse_daemon_pids(text) == {
        "com.example.secondbrain.todo-sync": 12345,
        "com.example.secondbrain.worker": None,  # "-" → loaded but not running
    }


def test_daemon_pids_parses_a_fake_launchctl_listing(monkeypatch):
    fake = subprocess.CompletedProcess(
        args=["launchctl", "list"],
        returncode=0,
        stdout="123\t0\tcom.example.secondbrain.todo-sync\n",
        stderr="",
    )
    # Exercise the launchctl branch on either host: on Linux _daemon_pids would
    # otherwise early-return via daemonctl.loaded_pids and never reach the injected
    # subprocess.run. Forcing IS_DARWIN keeps the original mac assertion live.
    monkeypatch.setattr(session_end.daemonctl, "IS_DARWIN", True)
    monkeypatch.setattr(session_end.subprocess, "run", lambda *a, **k: fake)
    assert session_end._daemon_pids() == {"com.example.secondbrain.todo-sync": 123}


def test_daemon_pids_returns_none_when_launchctl_is_absent(monkeypatch):
    def _boom(*a, **k):
        raise FileNotFoundError("launchctl not installed")

    # Force the launchctl branch so the FileNotFoundError path is what runs on
    # Linux too (else _daemon_pids early-returns via daemonctl.loaded_pids → {}).
    monkeypatch.setattr(session_end.daemonctl, "IS_DARWIN", True)
    monkeypatch.setattr(session_end.subprocess, "run", _boom)
    assert session_end._daemon_pids() is None


def test_daemon_pids_on_systemd_path_matches_the_org_prefix(monkeypatch):
    """Regression: daemonctl.loaded_pids filters by str.startswith(prefix), but
    every daemonctl.UNITS label starts with the org prefix (here the injected
    "com.example."), not the bare substring "secondbrain" that _DAEMON_MATCH
    holds. Passing that substring as the prefix made the non-darwin branch always
    return {}, silently hiding every live daemon in the session-end report.
    The prefix is injected (UNITS + _DAEMON_UNIT_PREFIX) so the case does not
    lean on the cwd vault's config."""
    monkeypatch.setattr(session_end.daemonctl, "IS_DARWIN", False)
    monkeypatch.setattr(session_end.daemonctl, "UNITS",
                        session_end.daemonctl.build_units("com.example."))
    monkeypatch.setattr(session_end, "_DAEMON_UNIT_PREFIX", "com.example.secondbrain.")

    def _fake_run(cmd, timeout):
        unit = cmd[-1]
        if unit == "macp-todo-sync.service":
            stdout = "LoadState=loaded\nMainPID=456\n"
        else:
            stdout = "LoadState=not-found\nMainPID=0\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(session_end.daemonctl, "_run", _fake_run)
    pids = session_end._daemon_pids()
    assert pids == {"com.example.secondbrain.todo-sync": 456}


# ---------------------------------------------------------------------------
# cmd_session_end — dry-run (classify/report only)
# ---------------------------------------------------------------------------


def test_dry_run_classifies_without_recording_or_committing(isolated_vault, monkeypatch, capsys):
    # Guard: both roots point at the tmp vault before anything can git-write.
    assert session_log.ROOT == isolated_vault.root
    monkeypatch.setattr(session_end, "ROOT", isolated_vault.root)
    _init_repo(isolated_vault.root)
    _write(isolated_vault.root, "Notes/keep.md", "existing\n")  # tracked so Notes/ won't collapse
    _run_git(isolated_vault.root, "add", "-A")
    _run_git(isolated_vault.root, "commit", "-q", "-m", "seed")
    base = _run_git(isolated_vault.root, "rev-parse", "HEAD")
    _write(isolated_vault.root, "Notes/wip.md", "unsaved\n")  # a must_commit file

    rc = session_end.main(["session-end", "--project", "demo", "--dry-run"])

    assert rc == 1  # non-exempt file present → non-zero even in dry-run
    assert _run_git(isolated_vault.root, "rev-parse", "HEAD") == base  # no new commit
    assert list(isolated_vault.sessions.glob("*.md")) == []  # no journal written
    out = capsys.readouterr().out
    assert "[dry-run]" in out
    assert "무시" in out and "처리할 것" in out
    assert "Notes/wip.md" in out


# ---------------------------------------------------------------------------
# cmd_session_end — exit code contract
# ---------------------------------------------------------------------------


def test_exit_nonzero_when_a_must_commit_file_remains_after_recording(
    isolated_vault, monkeypatch, capsys
):
    assert session_log.ROOT == isolated_vault.root
    monkeypatch.setattr(session_end, "ROOT", isolated_vault.root)
    root = isolated_vault.root
    _init_repo(root)
    _write(root, "Notes/keep.md", "existing\n")  # tracked so Notes/ won't collapse
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-q", "-m", "seed")
    _write(root, "Notes/wip.md", "unsaved content\n")  # not staged by the journal commit

    rc = session_end.main(["session-end", "--project", "demo", "--note", "n"])

    assert rc == 1
    # the journal WAS committed, but the content file was deliberately left for the human
    assert (
        _run_git(root, "log", "-1", "--format=%s")
        == "chore(session): demo manual-work checkpoint"
    )
    assert "?? Notes/wip.md" in _run_git(root, "status", "--porcelain")
    assert "Notes/wip.md" in capsys.readouterr().out


def test_exit_zero_on_a_clean_tree_after_the_journal_commit(isolated_vault, monkeypatch, capsys):
    assert session_log.ROOT == isolated_vault.root
    monkeypatch.setattr(session_end, "ROOT", isolated_vault.root)
    root = isolated_vault.root
    _init_repo(root)
    _commit(root, "seed.txt", "seed")

    rc = session_end.main(["session-end", "--project", "demo", "--note", "n"])

    assert rc == 0  # journal committed; nothing left in must_commit
    assert "처리할 것: 없음" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_session_end — ahead>0 regression (AC#4): ahead of origin ≠ failure
# ---------------------------------------------------------------------------


def test_ahead_of_origin_still_exits_zero_and_reports_ahead(isolated_vault, monkeypatch, capsys):
    assert session_log.ROOT == isolated_vault.root
    monkeypatch.setattr(session_end, "ROOT", isolated_vault.root)
    root = isolated_vault.root
    _init_repo(root)
    base = _commit(root, "seed.txt", "seed")
    _run_git(root, "update-ref", "refs/remotes/origin/main", base)
    _commit(root, "feature.txt", "ahead of origin")  # ahead=1 before session-end runs

    rc = session_end.main(["session-end", "--project", "demo", "--note", "n"])

    assert rc == 0  # ahead>0 must NOT force a non-zero exit
    behind, ahead = session_end.sync_status(root)
    assert (behind, ahead) == (0, 2)  # the pre-existing commit + the journal commit
    assert f"ahead {ahead}" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_session_end — end-to-end journal recording (journal only, never content)
# ---------------------------------------------------------------------------


def test_end_to_end_records_and_commits_only_the_journal(isolated_vault, monkeypatch, capsys):
    assert session_log.ROOT == isolated_vault.root
    monkeypatch.setattr(session_end, "ROOT", isolated_vault.root)
    monkeypatch.setenv("MACP_HOST_ID", "host-a")  # journal names carry the host
    root = isolated_vault.root
    _init_repo(root)
    _commit(root, "seed.txt", "seed")

    rc = session_end.main(
        ["session-end", "--project", "demo", "--note", "did stuff", "--task", "some-task"]
    )

    assert rc == 0
    assert (
        _run_git(root, "log", "-1", "--format=%s")
        == "chore(session): demo manual-work checkpoint"
    )
    committed = _run_git(root, "show", "--name-only", "--format=", "HEAD").split()
    assert len(committed) == 1
    assert committed[0].startswith("Memory/sessions/") and committed[0].endswith("-demo.host-a.md")

    journals = list(isolated_vault.sessions.glob("*-demo.*.md"))
    assert len(journals) == 1
    text = journals[0].read_text(encoding="utf-8")
    assert "did stuff" in text
    assert "[[Todo/items/some-task]]" in text

    out = capsys.readouterr().out
    assert "커밋됨(저널):" in out
    assert "처리할 것: 없음" in out

    # The committed journal is not itself reported as an outstanding must_commit.
    assert session_end.classify_status(root)["must_commit"] == []


# ---------------------------------------------------------------------------
# CLI wiring (imported lazily — cli.py pulls google deps present only under uv)
# ---------------------------------------------------------------------------


def test_cli_parser_wires_the_session_end_subcommand():
    from todo_system import cli

    args = cli.build_parser().parse_args(
        ["session-end", "--project", "demo", "--task", "t1", "--dry-run"]
    )
    assert args.func is session_end.cmd_session_end
    assert args.project == "demo"
    assert args.dry_run is True
    assert args.task == ["t1"]


# ---------------------------------------------------------------------------
# ROOT now flows through the shared paths.vault_root resolver (public-split
# follow-up). Two properties pin the migration: (b) env-unset it is byte-identical
# to the old Path(__file__).resolve().parents[1], and (a) the exact expression the
# module uses is redirectable via MACP_VAULT_ROOT. ROOT is an import-time constant,
# so we assert against the resolver called with the module's own start= anchor
# rather than reloading (reload would risk polluting the module globals the rest of
# the suite monkeypatches).
#
# Byte-identity holds when the engine runs from a combined layout (a
# .macp/config.toml marker at the checkout root); since the engine split no real
# checkout carries it, so (b) is split in two: inside a monkeypatch context the
# ``combined_layout`` fixture (todo_system/conftest.py) stands in for that checkout and
# the resolver returns it unchanged; with the patch undone, on the real tree the
# resolver's anchor is this module's own parents[1].
# ---------------------------------------------------------------------------


def test_root_is_byte_identical_repo_root_when_env_unset(monkeypatch, combined_layout, install_engine_at):
    env = os.environ.get("MACP_VAULT_ROOT")    # what the module saw at import
    with monkeypatch.context() as m:
        m.delenv("MACP_VAULT_ROOT", raising=False)
        install_engine_at(m, combined_layout)
        # The exact expression session_end.py:43 evaluates: in a combined layout the
        # .macp marker at the install root makes the resolver return that root
        # unchanged — the value the old hard-coded parents[1] produced.
        assert paths.vault_search_start() == combined_layout
        assert paths.vault_root(start=paths.vault_search_start()) == combined_layout
    # real tree: the anchor is this module's own parents[1], a real engine root
    install = Path(session_end.__file__).resolve().parents[1]
    assert paths.vault_search_start() == install
    assert (install / "todo_system" / "session_end.py").is_file()
    # ...and the module holds the resolver's import-time value (the env vault when
    # a worker stage set MACP_VAULT_ROOT before import).
    expected = (Path(env).expanduser() if env
                else paths.vault_root(start=paths.vault_search_start()))
    assert session_end.ROOT == expected


def test_root_is_redirectable_via_macp_vault_root_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MACP_VAULT_ROOT", str(tmp_path))
    install = Path(session_end.__file__).resolve().parents[1]
    # Same expression session_end.py:43 evaluates — env wins over the anchor.
    assert paths.vault_root(start=install) == tmp_path


# ---------------------------------------------------------------------------
# UI language: the summary goes through i18n.t (en default, ko unchanged)
# ---------------------------------------------------------------------------

_HANGUL = re.compile("[가-힣]")
_REPO = Path(__file__).resolve().parents[2]

# Every summary line as session_end.py printed it before i18n (2faa4f7), byte for byte.
_KO_BEFORE = {
    "title": "=== 세션 마무리 (CLAUDE.md §10) ===",
    "must_head": ("처리할 것 (반드시 커밋 — 안 하면 워커 worktree·원격에 안 보이고, "
                  "원격이 같은 파일을 바꾸면 pull 보류·push 막힘):"),
    "must_none": "처리할 것: 없음 (must_commit 잔여 없음).",
    "sync_none": "동기화: origin/main 원격추적 ref 없음 — 상태 미확인.",
    "daemons_unavailable": "데몬: launchctl 사용 불가 — 생존 확인 생략.",
    "daemons_none": "데몬: secondbrain 항목 없음 — 로드되지 않음(주의).",
    "hint": ("  ↳ '미실행'은 주기 작업(brief/health 등)이면 정상. "
             "todo-sync·runner가 미실행이면 사람이 확인(재시작 금지 — auto-kickstart)."),
}

# Inputs that reach every branch of _format_summary between them.
_BUCKETS = {"ignorable": ["Worker/a"], "ignored": ["Todo/todo.db"], "must_commit": ["Notes/n.md"]}
_EMPTY = {"ignorable": [], "ignored": [], "must_commit": []}
_DAEMONS = {"com.x.secondbrain.todo-sync": 123, "com.x.secondbrain.brief": None}


def _all_branches() -> list[str]:
    out = session_end._format_summary(_BUCKETS, ["Memory/sessions/j.md"], (1, 2), _DAEMONS, True)
    out += session_end._format_summary(_EMPTY, [], None, None, False)
    out += session_end._format_summary(_EMPTY, [], None, {}, False)
    return out


def test_format_summary_en_has_no_hangul_or_vault_section(monkeypatch):
    monkeypatch.delenv("MACP_LANGUAGE", raising=False)
    monkeypatch.setenv("MACP_VAULT_ROOT", str(_REPO / "vault-template"))
    lines = _all_branches()
    text = "\n".join(lines)
    assert _HANGUL.search(text) is None, text
    assert "§10" not in text and "CLAUDE.md" not in text
    assert lines[0] == "=== session end === [dry-run]"
    assert lines[1] == "ignored 2 / committed 1 / to handle 1"
    assert "  - Notes/n.md" in lines
    assert "sync: behind 1 / ahead 2" in text
    assert "com.x.secondbrain.brief=not running" in text
    assert "com.x.secondbrain.todo-sync=PID 123" in text


def test_format_summary_ko_is_the_pre_i18n_text(monkeypatch):
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    assert _all_branches() == [
        _KO_BEFORE["title"] + " [dry-run]",
        "무시 2 / 커밋 1 / 처리할 것 1",
        "커밋됨(저널): Memory/sessions/j.md",
        _KO_BEFORE["must_head"],
        "  - Notes/n.md",
        "동기화: behind 1 / ahead 2 — ahead>0은 정상(todo-sync 데몬이 push). 수동 push 불필요.",
        "데몬: com.x.secondbrain.brief=미실행 · com.x.secondbrain.todo-sync=PID 123",
        _KO_BEFORE["hint"],
        _KO_BEFORE["title"],
        "무시 0 / 커밋 0 / 처리할 것 0",
        _KO_BEFORE["must_none"],
        _KO_BEFORE["sync_none"],
        _KO_BEFORE["daemons_unavailable"],
        _KO_BEFORE["title"],
        "무시 0 / 커밋 0 / 처리할 것 0",
        _KO_BEFORE["must_none"],
        _KO_BEFORE["sync_none"],
        _KO_BEFORE["daemons_none"],
    ]


def _run_session_end_cli(vault: Path, home: Path, language: str | None):
    """`python -m todo_system.cli session-end … --dry-run` as a user would run it:
    clean HOME, no MACP_*/USAGE_GUARD_* variables, the vault given by MACP_VAULT_ROOT."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MACP_", "USAGE_GUARD_"))}
    env["HOME"] = str(home)
    env["MACP_VAULT_ROOT"] = str(vault)
    if language:
        env["MACP_LANGUAGE"] = language
    return subprocess.run(
        [sys.executable, "-m", "todo_system.cli", "session-end",
         "--project", "x", "--note", "y", "--dry-run"],
        cwd=_REPO, env=env, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture()
def template_vault(tmp_path):
    vault = tmp_path / "vault"
    shutil.copytree(_REPO / "vault-template", vault)
    home = tmp_path / "home"
    home.mkdir()
    return vault, home


@pytest.mark.parametrize("git_repo", [False, True], ids=["plain-dir", "git-with-untracked"])
def test_cli_session_end_dry_run_language(template_vault, git_repo):
    vault, home = template_vault
    if git_repo:
        # A fresh `git init` leaves the template untracked → must_commit → exit 1.
        subprocess.run(["git", "init", "-q", str(vault)], check=True)
    expected_rc = 1 if git_repo else 0

    en = _run_session_end_cli(vault, home, None)
    assert en.returncode == expected_rc, en.stdout + en.stderr
    assert _HANGUL.search(en.stdout + en.stderr) is None, en.stdout
    assert "§10" not in en.stdout
    assert en.stdout.startswith("=== session end === [dry-run]\n")
    assert ("to handle (commit these" in en.stdout) is git_repo

    ko = _run_session_end_cli(vault, home, "ko")
    assert ko.returncode == expected_rc, ko.stdout + ko.stderr
    lines = ko.stdout.splitlines()
    assert lines[0] == _KO_BEFORE["title"] + " [dry-run]"
    assert re.fullmatch(r"무시 \d+ / 커밋 0 / 처리할 것 \d+", lines[1])
    if git_repo:
        assert lines[2] == _KO_BEFORE["must_head"]
    else:
        assert lines[1:3] == ["무시 0 / 커밋 0 / 처리할 것 0", _KO_BEFORE["must_none"]]
    assert _KO_BEFORE["sync_none"] in lines
    # The daemon line depends on the host's service manager; it is one of the ko forms.
    assert lines[-1].startswith(("데몬: ", "  ↳ '미실행'")), lines[-1]


def test_cli_help_for_session_end_names_no_vault_section():
    from todo_system import cli

    top = cli.build_parser().format_help()  # what `cli --help` / `macp --help` print
    assert "session-end" in top and "journal" in top
    assert "§10" not in top
    assert "§10" not in (session_end.__doc__ or "")
    assert "§10" not in session_end.build_parser().description
