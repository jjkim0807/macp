"""The files macp writes into a user's repository follow the UI language.

`lite.register_repo` — what the first `macp add "<sentence>"` calls
(`todo_system/lite.py`), and what `macp init` of the project CLI does through
the same `memory.ensure_memory` + `memory.link_agent_context` pair
(`todo_system/macp/__main__.py`) — writes `AGENTS.md` and
`.macp/memory/index.md`. Under the default language (en) neither has Hangul;
under `MACP_LANGUAGE=ko` both are byte-identical to what macp wrote before the
texts moved into `i18n`. An index written under one language keeps every line
when it is rewritten under the other, and keeps its own items heading.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from todo_system import i18n, lite
from todo_system.macp import memory as MEM

_HANGUL = re.compile("[가-힣]")

# What macp wrote before this change (origin/main 2ef3585), byte for byte.
OLD_KO_AGENTS = (
    "# Agent guide\n\n<!-- MaestroACP -->\n"
    "MaestroACP project memory: read `.macp/memory/` for accumulated project context "
    "(decisions, facts, conventions).\n\n"
    "이 프로젝트는 MaestroACP(`macp`)로 관리됩니다. 작업하며 의미있는 결정·컨텍스트·"
    "gotcha가 생기면 `macp memory add <name> --content \"...\"`로 `.macp/memory/`에 "
    "남기세요 — 프로젝트 repo와 함께 커밋되어 다른 환경/에이전트가 그대로 이어받습니다. "
    "(등록/진행상황 업데이트는 `/macp` 슬래시 커맨드로도 가능.)\n")
OLD_KO_INDEX = (
    "# Project memory (MaestroACP)\n\n"
    "이 프로젝트를 개발할 때 필요한 컨텍스트·결정·사실을 여기 누적한다. "
    "`.macp/memory/` 파일들은 프로젝트 repo와 함께 커밋/푸시되어 다른 환경에서도 "
    "동일한 컨텍스트로 이어진다.\n")
OLD_KO_DEFAULT_PRELUDE = "# Project memory (MaestroACP)\n\n프로젝트 개발 컨텍스트·결정·사실 누적.\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout


def _user_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid",
         "commit", "-q", "-m", "init")
    return path


@pytest.fixture
def clean(tmp_path, monkeypatch):
    """A clean HOME and no MACP_* language/vault settings; a vault dir with no
    config, so the UI language comes from MACP_LANGUAGE alone (unset = en)."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.delenv("MACP_LANGUAGE", raising=False)
    vault = tmp_path / "home" / ".macp" / "vault"
    vault.mkdir(parents=True)
    monkeypatch.setenv("MACP_VAULT_ROOT", str(vault))
    return tmp_path, vault


def _register(tmp_path: Path, vault: Path, name: str = "proj") -> Path:
    repo = _user_repo(tmp_path / name)
    changed = lite.register_repo(repo, vault)
    assert "AGENTS.md" in changed and ".macp/memory/index.md" in changed
    return repo


def _files(repo: Path) -> tuple[str, str]:
    return ((repo / "AGENTS.md").read_text(encoding="utf-8"),
            MEM.index_path(repo).read_text(encoding="utf-8"))


# --- the real path: lite.register_repo ------------------------------------------------


def test_register_repo_default_language_writes_no_hangul(clean):
    tmp_path, vault = clean
    repo = _register(tmp_path, vault)
    agents, index = _files(repo)
    assert not _HANGUL.search(agents), agents
    assert not _HANGUL.search(index), index
    assert agents == (
        "# Agent guide\n\n<!-- MaestroACP -->\n" + MEM.POINTER + "\n\n"
        + i18n.MESSAGES["en"]["memory.agents_guide"] + "\n")
    assert "`macp memory add <name> --content \"...\"`" in agents
    assert "`/macp` slash command" in agents
    assert index == ("# Project memory (MaestroACP)\n\n"
                     + i18n.MESSAGES["en"]["memory.index_intro"] + "\n")
    # the first memory entry adds the English items heading, still no Hangul
    MEM.write_memory(repo, "note", "x")
    index = MEM.index_path(repo).read_text(encoding="utf-8")
    assert not _HANGUL.search(index), index
    assert index.endswith("\n## Memory files\n- [note.md](note.md)\n")


def test_register_repo_ko_is_byte_identical_to_before(clean, monkeypatch):
    tmp_path, vault = clean
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    repo = _register(tmp_path, vault)
    agents, index = _files(repo)
    assert agents == OLD_KO_AGENTS
    assert index == OLD_KO_INDEX
    MEM.write_memory(repo, "note", "x")
    assert MEM.index_path(repo).read_text(encoding="utf-8") == (
        OLD_KO_INDEX + "\n## 항목\n- [note.md](note.md)\n")


def test_default_prelude_follows_language(clean, monkeypatch):
    """An index with no prose gets the default prelude: the old text under ko,
    no Hangul under en."""
    tmp_path, _ = clean
    repo = tmp_path / "bare"
    MEM.ensure_memory(repo)
    MEM.index_path(repo).write_text("", encoding="utf-8")
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    MEM.write_memory(repo, "a", "a")
    assert MEM.index_path(repo).read_text(encoding="utf-8") == (
        OLD_KO_DEFAULT_PRELUDE + "\n## 항목\n- [a.md](a.md)\n")
    MEM.index_path(repo).write_text("", encoding="utf-8")
    monkeypatch.delenv("MACP_LANGUAGE")
    MEM.write_memory(repo, "a", "a")
    text = MEM.index_path(repo).read_text(encoding="utf-8")
    assert not _HANGUL.search(text), text
    assert text == ("# Project memory (MaestroACP)\n\n"
                    + i18n.MESSAGES["en"]["memory.prelude"]
                    + "\n\n## Memory files\n- [a.md](a.md)\n")


# --- an index written in one language, rewritten in the other -------------------------

_KO_INDEX = (
    "# 커스텀 머리말\n\n사람이 쓴 설명 문단.\n\n## 항목\n섹션 첫 줄 메모\n"
    "- [b.md](b.md) — 비 설명\n  들여쓴 연속줄\n- [a.md](a.md) (에이)\n\n"
    "## 메모\n섹션 뒤 산문.\n")
_EN_INDEX = (
    "# Custom title\n\nHand-written paragraph.\n\n## Memory files\nnote above the items\n"
    "- [b.md](b.md) — about b\n  indented continuation\n- [a.md](a.md) (a)\n\n"
    "## Notes\nprose after the section.\n")


def _seed(repo: Path, text: str) -> None:
    MEM.ensure_memory(repo)
    for name in ("a", "b"):
        (MEM.memory_dir(repo) / f"{name}.md").write_text(name + "\n", encoding="utf-8")
    MEM.index_path(repo).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("lang", [None, "ko"])
@pytest.mark.parametrize("seed", [_KO_INDEX, _EN_INDEX], ids=["ko-index", "en-index"])
def test_rewrite_in_either_language_keeps_every_line_and_the_heading(
        clean, monkeypatch, lang, seed):
    """`macp memory add` (write_memory) on an index written under either language
    loses no item, tail, continuation, section-head or out-of-section line, and
    writes back the heading the file already had — never the other language's."""
    tmp_path, _ = clean
    if lang:
        monkeypatch.setenv("MACP_LANGUAGE", lang)
    repo = tmp_path / "proj"
    _seed(repo, seed)
    MEM.write_memory(repo, "c", "c")
    text = MEM.index_path(repo).read_text(encoding="utf-8")
    for line in seed.splitlines():
        if line.strip():
            assert line in text.splitlines(), (line, text)
    assert "- [c.md](c.md)" in text.splitlines()
    own = "## 항목" if seed is _KO_INDEX else "## Memory files"
    other = "## Memory files" if seed is _KO_INDEX else "## 항목"
    assert text.count(own) == 1 and other not in text
    # the new entry lands inside the section, sorted, before the trailing prose
    trailer = "## 메모" if seed is _KO_INDEX else "## Notes"
    assert text.index("[a.md]") < text.index("[b.md]") < text.index("[c.md]") < text.index(trailer)
    # and a second rewrite changes nothing
    MEM._refresh_index(repo)
    assert MEM.index_path(repo).read_text(encoding="utf-8") == text


@pytest.mark.parametrize("header", ["## 항목", "## Memory files"])
def test_parse_index_reads_both_headings(header):
    prelude, head, items, trailer = MEM._parse_index(
        f"# t\n\n{header}\n- [x.md](x.md) tail\n\n## after\nrest\n")
    assert prelude == "# t\n"
    assert head == []
    assert items == {"x.md": (" tail", [])}
    assert trailer == "## after\nrest"


def test_ko_intro_without_section_gets_current_language_heading(clean):
    """A ko index whose section does not exist yet keeps its ko paragraph; only the
    new section heading is in the current language (en) — nothing is translated."""
    tmp_path, _ = clean
    repo = tmp_path / "proj"
    MEM.ensure_memory(repo)
    MEM.index_path(repo).write_text(OLD_KO_INDEX, encoding="utf-8")
    MEM.write_memory(repo, "note", "x")
    assert MEM.index_path(repo).read_text(encoding="utf-8") == (
        OLD_KO_INDEX + "\n## Memory files\n- [note.md](note.md)\n")


def test_items_headings_cover_every_language():
    assert MEM._items_headers() == {"## 항목", "## Memory files"}
