"""Who sees a personal auto-memory in the records the ENGINE hands over: the
``related.md`` the runner writes for a worker (``stages.record_related``), and the
prompt block of the planner and the brief (``related_context.main``).

The same question asked by the worker itself is ``tests/test_recall.py``. Every
name is invented; the vault is a tmp one indexed with the stdlib backend.
"""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pytest

from todo_system import graph_memory as gm
from todo_system.orchestrator import related_context as rc
from todo_system.orchestrator import stages

LESSON, DIARY = "kiln-fan-stalls", "kiln-owner-diary"
BODY = "the kiln fan stalls after a thermocouple swap until the relay is reseated"
TITLE = "why does the kiln fan stall after the thermocouple swap"
VAULT_TASK, REPO_TASK = "kiln-vault-task", "kiln-repo-task"


class Vault:
    def __init__(self, root: Path):
        self.root = root

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def memory(self, slug: str) -> None:
        self.write(f"{gm.AUTO_MEMORY_ROOT}/{slug}.md",
                   f"---\ntitle: title of {slug}\nmetadata:\n  type: project\n---\n\n{BODY}\n")

    def personal(self, *names: str) -> None:
        self.write(gm.RECALL_EXCLUDE_FILE, "".join(f"{name}\n" for name in names))

    def index(self) -> None:
        embed, dim, name = gm.resolve_embedder(name="hash")
        con = gm.init_relations_db(self.root / "Memory" / "relations.sqlite")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            gm.scan_vault_and_index(vault_root=self.root, con=con)
            gm.embed_vault(con, vault_root=self.root, embedder=embed, dim=dim, name=name)
        con.close()


@pytest.fixture
def vault(tmp_path, monkeypatch) -> Vault:
    monkeypatch.setenv("MACP_EMBEDDER", "hash")
    monkeypatch.setattr(rc, "VAULT_ROOT", tmp_path / "vault")
    v = Vault(tmp_path / "vault")
    v.memory(LESSON)
    v.memory(DIARY)
    v.personal(DIARY)
    v.write(f"Todo/items/{VAULT_TASK}.md",
            f"---\nstatus: open\npriority: 90\ntitle: {TITLE}\n---\n\n[[{DIARY}]] [[{LESSON}]]\n")
    v.write(f"Todo/items/{REPO_TASK}.md",
            f"---\nstatus: open\npriority: 80\ntitle: {TITLE}\n"
            f"repo: \"https://example.invalid/public.git\"\n---\n\n[[{DIARY}]] [[{LESSON}]]\n")
    return v


def _related_md(tmp_path: Path, slug: str) -> str:
    run_dir = tmp_path / f"run-{slug}"
    run_dir.mkdir()
    stages.record_related(run_dir, {"slug": slug, "title": TITLE})
    path = run_dir / rc.RELATED_FILENAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


MARKS = {"ko": "개인 — 공개 리포·PR·외부로 옮기지 않는다",
         "en": "personal — do not copy into a public repository, a PR or anywhere outside"}


@pytest.mark.parametrize("lang", ["ko", "en"])
def test_related_md_of_a_vault_task_marks_the_personal_memory(vault, tmp_path, monkeypatch, lang):
    monkeypatch.setenv("MACP_LANGUAGE", lang)
    vault.index()

    lines = _related_md(tmp_path, VAULT_TASK).splitlines()

    (diary,) = [ln for ln in lines if ln.startswith(f"- `{DIARY}`")]
    (lesson,) = [ln for ln in lines if ln.startswith(f"- `{LESSON}`")]
    assert f"title of {DIARY}" in diary
    assert diary.endswith(f" · {MARKS[lang]}")
    assert rc.personal_mark() == MARKS[lang] and MARKS[lang] not in lesson


def test_related_md_of_a_repo_task_does_not_name_it(vault, tmp_path):
    vault.index()

    text = _related_md(tmp_path, REPO_TASK)

    assert LESSON in text                                                       # control
    assert DIARY not in text and rc.personal_mark() not in text


def test_a_link_left_from_before_it_was_personal_does_not_name_it_either(vault, tmp_path):
    vault.personal()
    vault.index()
    assert DIARY in _related_md(tmp_path, REPO_TASK)                            # control

    vault.personal(DIARY)               # neither the graph nor the index has caught up

    con = rc.open_index()
    hits = {it.slug: it.hops for it in gm.query_related(con, {"slug": REPO_TASK, "title": TITLE})}
    con.close()
    assert hits[DIARY] == 1, "the link is still in the graph"
    (tmp_path / f"run-{REPO_TASK}").rename(tmp_path / "earlier")
    text = _related_md(tmp_path, REPO_TASK)
    assert LESSON in text and DIARY not in text


def test_what_is_left_out_of_related_md_is_replaced_by_the_next_record(vault, tmp_path):
    diaries = [f"kiln-diary-{i:03d}" for i in range(gm.FUSION_DEPTH + 5)]
    for slug in diaries:
        vault.memory(slug)
    vault.personal(DIARY, *diaries)
    for i in range(rc.MAX_ITEMS + 2):
        vault.write(f"Notes/kiln-manual-{i}.md", "# Manual\n\nthe kiln fan needs a yearly cleaning\n")
    vault.index()

    text = _related_md(tmp_path, REPO_TASK)

    assert f"count: {rc.MAX_ITEMS}" in text.splitlines()
    assert "diary" not in text


@pytest.mark.parametrize("why", ["no such task", "no list", "unreadable list"])
def test_related_md_names_no_auto_memory_when_that_cannot_be_decided(vault, tmp_path, why):
    vault.write("Notes/kiln-manual.md", "# Manual\n\nthe kiln fan needs a yearly cleaning\n")
    vault.index()
    slug, listed = VAULT_TASK, vault.root / gm.RECALL_EXCLUDE_FILE
    if why == "no such task":
        (vault.root / "Todo" / "items" / f"{VAULT_TASK}.md").unlink()
    elif why == "no list":
        listed.unlink()
    else:
        listed.write_bytes(b"\xff\xfe\xff not utf-8")

    text = _related_md(tmp_path, slug)

    assert "Notes/kiln-manual.md" in text                                       # control
    assert LESSON not in text and DIARY not in text


def test_the_prompt_block_never_names_a_personal_memory(vault, capsys):
    """Though its first task is a vault task, whose own worker would see it."""
    vault.index()

    assert rc.main(["emit-context"]) == 0

    out = capsys.readouterr().out
    assert f"### `{VAULT_TASK}`" in out and LESSON in out                       # control
    assert DIARY not in out and rc.personal_mark() not in out


@pytest.mark.parametrize("front, access", [
    ("status: open\n", rc.ACCESS_ALL),
    ("status: open\nrepo: \"-\"\nworking_dir: \"-\"\n", rc.ACCESS_ALL),
    ("status: open\nrepo:\n", rc.ACCESS_ALL),
    ("status: open\nrepo: https://example.invalid/x.git\n", rc.ACCESS_WORK),
    ("status: open\nrepo:\n  https://example.invalid/x.git\n", rc.ACCESS_WORK),
    ("status: open\nrepo: [https://example.invalid/x.git]\n", rc.ACCESS_WORK),
    ("status: open\nworking_dir: /srv/checkout\n", rc.ACCESS_WORK),
    ("status: open\ndiscover_repo: https://example.invalid/x.git\n", rc.ACCESS_WORK),
    ("status: open\nrepo: [broken\n", rc.ACCESS_NONE),
    ("", rc.ACCESS_NONE),
])
def test_the_task_decides_what_its_worker_may_see(vault, front, access):
    vault.write("Todo/items/kiln-some-task.md", f"---\n{front}---\n\n# x\n")

    assert rc.memory_access(vault.root, "kiln-some-task") == access


def test_no_task_is_an_interactive_session_and_an_empty_one_is_not(vault):
    assert rc.memory_access(vault.root, None) == rc.ACCESS_ALL
    assert rc.memory_access(vault.root, "") == rc.ACCESS_NONE
