"""readable.py: vault markdown read once, for both dashboards."""
import pytest

from todo_system import readable as rd


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "Notes" / "audit").mkdir(parents=True)
    (tmp_path / "Decisions").mkdir()
    (tmp_path / "Notes" / "audit" / "2026-01-02.md").write_text(
        "---\nx: 1\n---\n# Weekly `audit`\n\n## TL;DR\n\n- all quiet\n", encoding="utf-8")
    (tmp_path / "secret.md").write_text("# secret\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def links(vault):
    return rd.Links(vault, {"fix-the-door": "Fix **the** door"}, slug="read-it")


def text(spans):
    return "".join(s["s"] for s in spans)


def test_inline_marks(links):
    spans = rd.parse_inline("a **b `c`** [site](https://e.example/x) <b>", links)
    assert spans == [{"s": "a "}, {"s": "b ", "b": True}, {"s": "c", "c": True, "b": True},
                     {"s": " "}, {"s": "site", "url": "https://e.example/x"}, {"s": " <b>"}]


@pytest.mark.parametrize("src", ["[[fix-the-door]]", "[[Todo/items/fix-the-door]]",
                                 "`fix-the-door`", "fix-the-door"])
def test_task_is_named_by_title(links, src):
    assert rd.parse_inline(src, links) == [{"s": "Fix the door", "open": "task:fix-the-door"}]


def test_unknown_slug_and_paths_stay(links):
    assert rd.parse_inline("not-a-task and x/fix-the-door/y", links) == [
        {"s": "not-a-task and x/fix-the-door/y"}]
    assert rd.parse_inline("[[Memory/entities/some-thing]]", links) == [{"s": "some-thing"}]


def test_doc_link_has_title_and_ref(links):
    assert rd.parse_inline("[[Notes/audit/2026-01-02]]", links) == [
        {"s": "Weekly audit", "open": "doc:read-it|Notes/audit/2026-01-02.md"}]


@pytest.mark.parametrize("target", ["../secret", "Notes/../secret", "secret", "/etc/passwd"])
def test_doc_path_is_confined(links, target):
    assert links.doc_path(target) is None


def test_doc_path_refuses_symlink_out(vault, links):
    (vault / "Notes" / "out.md").symlink_to(vault / "secret.md")
    assert links.doc_path("Notes/out") is None


def test_script_scheme_is_not_a_link(links):
    assert all("url" not in s for s in rd.parse_inline("[x](javascript:alert)", links))


def test_blocks():
    md = ("# T\n\npara one\nstill one\n\n- [ ] todo\n  - [x] nested\n    more\n1. first\n\n"
          "> q1\n> q2\n\n| a | b |\n|---|---|\n| 1 |\n\n```sh\n## not a heading\n```\n---\n")
    b = rd.parse_blocks(md)
    assert [x["t"] for x in b] == ["h", "p", "li", "li", "li", "quote", "table", "code", "hr"]
    assert text(b[1]["x"]) == "para one still one"
    assert (b[2]["check"], b[3]["check"], b[3]["depth"]) == (False, True, 1)
    assert text(b[3]["x"]) == "nested more" and b[4]["n"] == "1."
    assert text(b[5]["x"]) == "q1 q2"
    assert b[6]["rows"] == [[[{"s": "1"}], []]]
    assert b[7]["text"] == "## not a heading"


def test_sections_skip_fences_and_title():
    parts = rd.split_sections("# T\n\nintro\n\n## A\n\n```\n## no\n```\n\n## B\nx")
    assert [p[0] for p in parts] == ["", "A", "B"]
    assert parts[0][1] == "intro" and "## no" in parts[1][1]


def test_summary_prefers_the_plain_one():
    body = "# T\n\n## 1. TL;DR\n\n- jargon\n\n## 한눈에\n\n- plain\n"
    assert rd.summary_of(body) == {"plain": True,
                                   "blocks": [{"t": "li", "depth": 0, "x": [{"s": "plain"}]}]}
    assert rd.summary_of("## TL;DR (한 줄)\n\none line\n")["plain"] is False
    assert rd.summary_of("## Other\n\nx") is None


def test_empty_plain_section_does_not_count():
    assert not rd.has_summary("## At a glance\n\n## Steps\n\n- x")


def test_log_is_newest_first_and_flags_bookkeeping(links):
    log = rd.parse_log("- 2026-01-01: made\n  by hand\n"
                       "- 2026-01-02: 지난 블록 자동 재배치 (3번째) (calendar sync)\n", links)
    assert [(e["date"], e["auto"]) for e in log] == [("2026-01-02", True), ("2026-01-01", False)]
    assert text(log[1]["x"]) == "made by hand"


def test_linked_docs_once_and_never_tasks(links):
    src = "[[fix-the-door]] [[Notes/audit/2026-01-02]] `Notes/audit/2026-01-02.md` [[nope]]"
    assert rd.linked_docs(src, links) == ["Notes/audit/2026-01-02.md"]


def test_plain_line(links):
    assert rd.plain("do `x` for [[fix-the-door]]\n now", links) == "do x for Fix the door now"


def _todo(md):
    line, rest = rd.split_todo(rd.parse_blocks(md))
    return text(line), [b["t"] for b in rest]


def test_split_todo_takes_the_line_and_what_hangs_under_it():
    assert _todo("- a\n- **내가 할 일**: `x` 하기\n  - 하나\n- b") == ("x 하기 · 하나", ["li", "li"])
    assert _todo("**What I have to do:**\n\n1. read\n2. answer") == ("1. read 2. answer", [])
    assert _todo("### 내가 할 일\n\n읽기\n\n### 배경\n\n- 왜") == ("읽기", ["h", "li"])
    assert _todo("- 내가 할 일 목록을 줄였다\n- 끝") == ("", ["li", "li"])


@pytest.mark.parametrize("line,want", [
    ("없음", True), ("없습니다. 자동으로 반영합니다.", True), ("지금은 없습니다.", True),
    ("Nothing for now.", True), ("none", True), ("", False),
    ("지금은 없습니다. 1월 4일에 인원을 확인합니다.", False),
    ("궁금한 것이 없으면 닫습니다.", False), ("Nothing now. Call them on Monday.", False)])
def test_says_nothing_reads_the_whole_line(line, want):
    assert rd.says_nothing([{"s": line}]) is want
