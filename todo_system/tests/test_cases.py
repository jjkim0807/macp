"""`case_keys`: one case per key (validate) and finding a case (cases find).

mailroom links a mail to a task only when exactly one task's `case_keys`
match it; two tasks sharing a key leave every mail of that case unlinked.
The uniqueness check is driven through the real `python -m todo_system.cli`
entry point against a throwaway vault (``MACP_VAULT_ROOT=<tmp>``), so the
test proves the wiring, not only the helper. All names below are synthetic.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from todo_system import cases, task_validate

REPO = Path(__file__).resolve().parents[2]


def _task(
    slug: str,
    *,
    keys: str | None = None,
    status: str = "open",
    parent: str | None = None,
    scheduled: str | None = None,
    title: str | None = None,
) -> str:
    lines = [
        "---",
        "tags:",
        "  - todo",
        "  - work",
        f"status: {status}",
        'due: "-"',
        "updated: 2026-12-01",
        'outcome: "synthetic"',
        'next_action: "synthetic"',
        'if_then: "synthetic"',
        "review_cycle: weekly",
    ]
    if keys is not None:
        lines.append(keys)
    if parent is not None:
        lines.append(f'parent: "{parent}"')
    if scheduled is not None:
        lines.append(f'scheduled: "{scheduled}"')
    lines += ["---", "", f"# {title or slug}", "", "## Progress Log", "", "- 2026-12-01: x", ""]
    return "\n".join(lines)


def _vault(tmp_path: Path, files: dict[str, str]) -> Path:
    items = tmp_path / "Todo" / "items"
    items.mkdir(parents=True)
    for slug, text in files.items():
        (items / f"{slug}.md").write_text(text, encoding="utf-8")
    return tmp_path


def _run(vault: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, MACP_VAULT_ROOT=str(vault))
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        capture_output=True,
        text=True,
        cwd=str(REPO),
        env=env,
        timeout=120,
    )


# -- key parsing: the same inputs mailroom's actions._parse_keys accepts ------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('case_keys: ["Acme", "아크미", "acme-recruit@", "posting-12345"]',
         ["Acme", "아크미", "acme-recruit@", "posting-12345"]),
        ("case_keys: ['Acme', 아크미]", ["Acme", "아크미"]),
        ("case_keys: Acme", ["Acme"]),
        ('case_keys: "Acme"', ["Acme"]),
        ('case_keys: ["A", "Acme", "Acme"]', ["Acme"]),  # <2 chars and repeats dropped
        ('case_keys: ["a, b corp"]', ["a, b corp"]),  # comma inside quotes
    ],
)
def test_inline_and_scalar_keys(line: str, expected: list[str]) -> None:
    text = f"---\nstatus: open\n{line}\n---\n# t\n"
    assert cases.case_keys_from_text(text) == expected


def test_block_list_keys() -> None:
    text = "---\ncase_keys:\n  - Acme\n  - \"posting-12345\"\n  - x\nstatus: open\n---\n# t\n"
    assert cases.case_keys_from_text(text) == ["Acme", "posting-12345"]


def test_no_case_keys_line_is_none() -> None:
    assert cases.case_keys_from_text("---\nstatus: open\n---\n# t\n") is None


def test_load_cases_skips_mail_tasks_and_keyless(tmp_path: Path) -> None:
    vault = _vault(tmp_path, {
        "acme-application": _task("acme-application", keys='case_keys: ["Acme"]'),
        "mail-acme-result": _task("mail-acme-result", keys='case_keys: ["Acme"]'),
        "short-key": _task("short-key", keys='case_keys: ["A"]'),
        "plain": _task("plain"),
    })
    loaded = cases.load_cases(vault / "Todo" / "items")
    assert [c.slug for c in loaded] == ["acme-application"]


# -- uniqueness --------------------------------------------------------------


def test_conflicts_equal_case_insensitive_and_substring() -> None:
    a = cases.Case("a-task", ("Acme",), "A", "open")
    b = cases.Case("b-task", ("ACME Korea",), "B", "done")
    c = cases.Case("c-task", ("Globex", "globex-hr@"), "C", "open")  # own keys overlap: fine
    found = cases.key_conflicts([a, b, c])
    assert set(found) == {"a-task", "b-task"}
    assert found["a-task"] == [cases.Conflict("b-task", "Acme", "ACME Korea")]
    assert found["b-task"] == [cases.Conflict("a-task", "ACME Korea", "Acme")]


def _dup_vault(tmp_path: Path) -> Path:
    return _vault(tmp_path, {
        "acme-application": _task(
            "acme-application", keys='case_keys: ["Acme", "posting-12345"]'),
        "acme-interview": _task(
            "acme-interview", keys="case_keys:\n  - acme\n  - acme-recruit@"),
        "globex-application": _task(
            "globex-application", keys='case_keys: ["Globex"]'),
        # Closed on both sides: still a conflict (a closed case still gets mail).
        "initech-application": _task(
            "initech-application", keys='case_keys: ["Initech"]', status="done"),
        "initech-old": _task(
            "initech-old", keys='case_keys: ["initech"]', status="done"),
    })


def test_cli_validate_slug_exits_1_naming_both_tasks_and_key(tmp_path: Path) -> None:
    vault = _dup_vault(tmp_path)
    res = _run(vault, "todo_system.cli", "validate", "acme-application")
    assert res.returncode == 1, res.stdout + res.stderr
    line = next(ln for ln in res.stdout.splitlines() if "case_keys" in ln)
    assert line.startswith("[error] acme-application: case_keys")
    assert "acme-interview" in line and "'Acme'" in line and "'acme'" in line

    other = _run(vault, "todo_system.cli", "validate", "acme-interview")
    assert other.returncode == 1
    assert any("acme-application" in ln for ln in other.stdout.splitlines()
               if ln.startswith("[error] acme-interview: case_keys"))


def test_cli_validate_unique_keys_pass(tmp_path: Path) -> None:
    vault = _dup_vault(tmp_path)
    res = _run(vault, "todo_system.cli", "validate", "globex-application")
    assert "case_keys" not in res.stdout
    assert res.returncode == 0, res.stdout + res.stderr


def test_cli_validate_all_and_import_md_show_same_lines(tmp_path: Path) -> None:
    vault = _dup_vault(tmp_path)
    single = _run(vault, "todo_system.cli", "validate", "acme-application")
    expected = [ln for ln in single.stdout.splitlines() if "case_keys" in ln]
    assert expected

    every = _run(vault, "todo_system.cli", "validate")
    assert every.returncode == 1
    for ln in expected:
        assert ln in every.stdout
    # Closed tasks are reported even though plain `validate` covers open tasks only.
    assert "[error] initech-application: case_keys" in every.stdout
    assert "[error] initech-old: case_keys" in every.stdout
    assert "globex-application: case_keys" not in every.stdout

    imported = _run(vault, "todo_system.cli", "--db", str(tmp_path / "t.db"), "import-md")
    assert imported.returncode == 0, imported.stdout + imported.stderr
    for ln in expected:
        assert f"- {ln}" in imported.stdout
    assert "- [error] initech-old: case_keys" in imported.stdout


def test_validate_dir_keeps_closed_case_conflicts_only(tmp_path: Path) -> None:
    vault = _dup_vault(tmp_path)
    found = task_validate.validate_dir(vault / "Todo" / "items", only_open=True)
    assert [i.field for i in found["initech-old"]] == ["case_keys"]


# -- find --------------------------------------------------------------------
# Fixture keys follow mailroom README's case_keys rule: company name (Korean
# and English), address local part, posting number.


def _find_vault(tmp_path: Path) -> Path:
    return _vault(tmp_path, {
        "acme-application": _task(
            "acme-application",
            keys='case_keys: ["아크미", "Acme", "acme-recruit@", "posting-12345"]',
            status="done",
            title="아크미 백엔드 지원",
        ),
        "acme-interview-prep": _task(
            "acme-interview-prep",
            parent="[[acme-application]]",
            scheduled="2026-12-10 14:00~15:00",
        ),
        "mail-acme-result": _task(
            "mail-acme-result",
            parent="[[Todo/items/acme-application|아크미 지원]]",
        ),
        "acme-old-step": _task(
            "acme-old-step", parent="[[acme-application]]", status="done"),
        "globex-application": _task(
            "globex-application",
            keys="case_keys:\n  - 글로벡스\n  - globex-hr@\n  - JOB-777",
        ),
        "unrelated": _task("unrelated", scheduled="2026-12-10 09:00~10:00"),
    })


@pytest.mark.parametrize(
    "text",
    [
        "아크미 채용팀 <acme-recruit@example.com>",
        "[ACME] 서류 전형 결과 안내",
        "Re: posting-12345 면접 일정",
    ],
)
def test_find_one_case_prints_case_and_open_children(tmp_path: Path, text: str) -> None:
    vault = _find_vault(tmp_path)
    res = _run(vault, "todo_system.cases", "find", text)
    assert res.returncode == 0, res.stdout + res.stderr
    lines = res.stdout.splitlines()
    assert lines[0].startswith("case acme-application · 아크미 백엔드 지원 · status=done")
    assert lines[1:] == [
        "  child acme-interview-prep · scheduled=2026-12-10 14:00~15:00",
        "  child mail-acme-result · scheduled=-",
    ]


def test_find_block_list_keys_case_insensitive(tmp_path: Path) -> None:
    vault = _find_vault(tmp_path)
    res = _run(vault, "todo_system.cases", "find", "job-777", "1차", "면접")
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.splitlines() == [
        "case globex-application · globex-application · status=open · key=JOB-777"
    ]


def test_find_no_match_exits_1(tmp_path: Path) -> None:
    vault = _find_vault(tmp_path)
    res = _run(vault, "todo_system.cases", "find", "Initech 채용")
    assert res.returncode == 1
    assert "no case" in res.stdout


def test_find_two_matches_exits_2_listing_all(tmp_path: Path) -> None:
    vault = _find_vault(tmp_path)
    res = _run(vault, "todo_system.cases", "find", "아크미·글로벡스 공동 채용")
    assert res.returncode == 2
    assert "ambiguous: 2 cases" in res.stdout
    assert "case acme-application" in res.stdout
    assert "case globex-application" in res.stdout
    assert "child" not in res.stdout


def test_parent_slug_forms() -> None:
    assert cases.parent_slug("[[acme-application]]") == "acme-application"
    assert cases.parent_slug("[[Todo/items/acme-application|t]]") == "acme-application"
    assert cases.parent_slug('"[[acme-application]]"') == "acme-application"
    assert cases.parent_slug("acme-application") == "acme-application"
    assert cases.parent_slug("-") is None
    assert cases.parent_slug(None) is None
