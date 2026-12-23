"""Related past records, computed by the engine and handed over as data.

Why this module exists: the three consumers that most need "which past records
relate to this task" are the three that **cannot run a command to find out**.

* The research stage's whitelist is ``STAGE_TOOLS["research"] = "Read Write"``
  (``orchestrator/stages.py``) — no Bash at all. ``TASK_TOOLS_STAGES`` names no
  read-only stage, so a task's own ``allowed_tools`` cannot widen it either,
  so "run this query yourself" is a dead instruction there however it is worded.
* ``scripts/brief.sh`` passes ``Read Write Edit Bash(git log:*) Bash(git diff:*)
  Bash(git status:*)`` — same conclusion.
* ``scripts/planner_tick.sh`` does pass a bare ``Bash``, so the planner *could*
  run a query. It is injected anyway: a tick-computed section is deterministic
  and its cost is bounded by the tick, not by what the agent decides to do.

So the engine runs the query and hands over the answer: the runner writes
``<run_dir>/related.md`` before the research stage starts
(:func:`stages.record_related` → :func:`write_related`), and the two shell ticks
append :func:`emit_context`'s block to their prompt. **No agent's tool
permissions change** — that is a hard requirement, pinned by
``todo_system/tests/test_related_context_wiring.py``.

One module for all three consumers so the privacy boundary is enforced in one
place. It is the fifth member of the ``emit-context`` family the planner tick
already calls (``followups`` / ``discovery`` / ``planner_mode`` / ``keep_alive``),
and shaped like them: always exit 0, print nothing on any failure.

R5 privacy boundary — **metadata only**. A rendered line carries the slug, the
title, the source path, the score split and the edge type. It never carries a
body excerpt, nor ``outcome`` / ``next_action`` text: those are read as *query
input* (``graph_memory._task_query_text``) and must not come back out. A reader
who needs more opens the ``source`` path itself.

One reader gets one field more. :func:`doc_card` is the record card behind
free-text recall (``todo_system.recall``, which a worker stage runs mid-run as
``macp-recall "<question>"``): title, path and the document's own one-line
summary field, with the R5 document filter checked again at read time. It is a
separate function, so ``related.md`` and both prompt sections stay metadata-only
and byte-identical. The recall rule is granted by ``stages.STAGE_TOOLS`` to the
four stages that already run commands; the planner's and the brief's whitelists
are not touched.

The repo playbooks (``todo_system.playbooks``) are the other reader that carries
text out: one scrubbed line per pitfall, fixed into a repo's implement/verify
prompts. They read every source through :func:`read_document` /
:func:`r5_allows`, the same document filter as :func:`doc_card`.

Fail-open by contract. Every public function swallows its own errors and
degrades, in this order:

1. **hybrid** — text rankings (vector KNN, word matches) + graph BFS, when the
   vault has been indexed;
2. **BFS-only** — when it has not (``graph_memory._knn_seeds`` returns ``{}`` by
   itself, no exception); the rendered ``mode:`` says which of the two ran;
3. **nothing at all** — no file, no prompt section — when the DB is missing,
   unreadable, or has no ``edges`` table. A pipeline must never fail because a
   *hint* could not be computed.

The DB is opened **read-only** (``mode=ro``): ``graph_memory.init_relations_db``
is a write path (mkdir + CREATE TABLE), and neither a run on an external repo nor
a planner tick may create or migrate the vault's ``Memory/relations.sqlite``. A
missing ``edges`` table therefore *raises* on a ro connection and becomes case 3
above, which is the wanted behaviour — creating the table instead would be a
write AND would hide the fact that nothing is indexed yet. Edge freshness is the
todo-sync daemon's job (it calls ``scan_vault_and_index`` every cycle), so
nothing here scans the vault. The journal mode is left alone on purpose: WAL
would create ``relations.sqlite-wal`` / ``-shm``, which are NOT gitignored in the
vault, and untracked files under ``Memory/`` stay invisible to worker worktrees and the
remote until committed (CLAUDE.md §10.1).

CLI (``planner_tick.sh`` / ``brief.sh``; always exits 0):

    python -m todo_system.orchestrator.related_context emit-context \
        [--limit N] [--per-task N] [--vault-root DIR]

Stdlib only, like ``graph_memory`` itself — no top-level ``import sqlite_vec``
anywhere (that stays behind ``graph_memory._load_sqlite_vec``'s lazy seam).
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, NamedTuple, Sequence

from .. import graph_memory as gm

MAX_ITEMS = 8          # AC#1: "최대 8개" per task, in related.md and per prompt row
DEFAULT_TASKS = 5      # planner passes --limit 5; brief passes --limit 3
MIN_KNN = 10           # never ask query_related for fewer seeds than its own default
HEADING_SCAN_LINES = 40  # how far into a body `title_for` looks for its first H1

RELATED_FILENAME = "related.md"
SNAPSHOT_REL = ("Todo", "Snapshots", "latest.json")
ITEMS_REL = ("Todo", "items")

PROMPT_HEADING = "## 관련 과거 기록 (memory v2, 엔진이 미리 질의)"

# Seams, both read at CALL time — never frozen into a default argument — so a
# test can point them at a tmp vault, and so `--vault-root` really redirects.
VAULT_ROOT: Path | None = None   # None → graph_memory.ROOT (attribute, not a copy)
DB_PATH: Path | None = None      # None → derived from VAULT_ROOT, else graph_memory.DB_PATH


# -- config -------------------------------------------------------------------

def vault_root() -> Path:
    """``gm.ROOT`` is read as an ATTRIBUTE here, not imported as a value: tests
    (and ``eval_memory``) redirect the vault with ``monkeypatch.setattr(gm,
    "ROOT", …)``, which a ``from ..graph_memory import ROOT`` would defeat."""
    return Path(VAULT_ROOT) if VAULT_ROOT is not None else Path(gm.ROOT)


def db_path(root: Path | None = None) -> Path:
    """The edges DB. A vault root always redirects the DB with it — an explicit
    ``root`` (``--vault-root``) included, so a CLI run against another vault
    cannot read this host's DB while rendering that vault's tasks. The filename
    is taken from ``gm.DB_PATH`` so it is spelt in one place."""
    if root is not None:
        return Path(root) / "Memory" / Path(gm.DB_PATH).name
    if DB_PATH is not None:
        return Path(DB_PATH)
    if VAULT_ROOT is not None:
        return Path(VAULT_ROOT) / "Memory" / Path(gm.DB_PATH).name
    return Path(gm.DB_PATH)


# -- the read-only connection -------------------------------------------------

def _connect_ro(path: Path | None = None) -> sqlite3.Connection | None:
    """A read-only connection to the edges DB, or ``None`` — never a raise, and
    never a created file. ``mode=ro`` is the whole point (see module docstring)."""
    db = Path(path) if path is not None else db_path()
    try:
        if not db.is_file():
            return None
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    except (sqlite3.Error, OSError, ValueError):
        return None


def open_index(root: Path | None = None) -> sqlite3.Connection | None:
    """The read-only connection to ``root``'s edge DB (the resolved vault's when
    ``root`` is ``None``), or ``None`` when there is none to read. The public
    spelling of what :func:`emit_context` does, for the recall CLI."""
    return _connect_ro(db_path(root))


# -- who may see an auto-memory -----------------------------------------------
# Some auto-memories are about the person (``graph_memory.is_personal_memory``).
# They are indexed, because a session doing the person's own errands needs them;
# what must not happen is one of them ending up in a public repository. So the
# answer depends on who asks, and every reader takes it from here.

ACCESS_ALL = "all"      # personal ones too, each carrying PERSONAL_MARK
ACCESS_WORK = "work"    # auto-memory about the work only
ACCESS_NONE = "none"    # no auto-memory at all

PERSONAL_MARK = "개인 — 공개 리포·PR·외부로 옮기지 않는다"

KIND_WORK = "work"
KIND_PERSONAL = "personal"
KIND_HIDDEN = "hidden"  # the MEMORY index, or a file that cannot be read


def memory_access(root: Path, task_id: str | None) -> str:
    """What the asker may see of the auto-memory of the vault at ``root``.

    ``task_id`` is ``None`` for an interactive session: everything. A worker sees
    everything on a vault task, and only the memories about the work when its task
    names another repository (``repo:`` / ``working_dir:``, or the field a
    discovery task has instead, ``discovery.REPO_FIELD``). A task that cannot be
    found or read, or a personal list that cannot be, means none of it. The task
    is read the way the dispatcher reads it (``repos.frontmatter_with_error``)."""
    if task_id is None:
        return ACCESS_ALL
    try:
        from . import discovery, repos
        doc = Path(root).joinpath(*ITEMS_REL, f"{task_id}.md")
        fm, broken = repos.frontmatter_with_error(doc)
        if broken or not fm or gm.auto_memory_exclusions(root) is None:
            return ACCESS_NONE
        elsewhere = any(str(fm.get(key) or "-").strip() not in ("", "-")
                        for key in ("repo", "working_dir", discovery.REPO_FIELD))
        return ACCESS_WORK if elsewhere else ACCESS_ALL
    except Exception:       # noqa: BLE001 - who asks is unknown, so nothing is shown
        return ACCESS_NONE


def _memory_kind(base: Path, path: Path, listed: frozenset[str] | None) -> str | None:
    """Which kind of auto-memory ``path`` is, from the file and the vault's list
    (``listed``) as they are now — an index row may be older than either. ``None``
    for a document that is not an auto-memory. A symlink is judged by its own name
    and by its target's."""
    real = path.resolve()

    def under(p: Path, b: Path) -> bool:
        return p.is_relative_to(b) and gm.is_auto_memory(p.relative_to(b))
    if not under(path, base) and not under(real, base.resolve()):
        return None
    names = {path.name, real.name}
    if any(gm.is_memory_index(name) for name in names):
        return KIND_HIDDEN
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return KIND_HIDDEN
    if any(gm.is_personal_memory(name, text, listed) for name in names):
        return KIND_PERSONAL
    return KIND_WORK


def _may_see(kind: str | None, access: str) -> bool:
    if kind is None:
        return True
    return (access == ACCESS_ALL and kind != KIND_HIDDEN) or \
        (access == ACCESS_WORK and kind == KIND_WORK)


def memory_filter(root: Path, access: str = ACCESS_WORK) -> Callable[[str], bool]:
    """The ``visible`` argument of ``graph_memory.query_related`` for this access.
    Build one per question: it remembers its answers, since both rankings ask."""
    base = Path(root)
    listed = gm.auto_memory_exclusions(base)

    @functools.cache
    def visible(source_file: str) -> bool:
        if not gm.is_auto_memory(source_file):
            return True
        return access != ACCESS_NONE and \
            _may_see(_memory_kind(base, base / source_file, listed), access)
    return visible


# -- titles (metadata, so R5-clean) -------------------------------------------

def _own_doc(root: Path, slug: str, source_file: str | None) -> Path | None:
    """The vault file that IS ``slug``'s own document, or ``None``.

    ``source_file`` counts only when its stem matches the slug. For a *graph* hit
    it is the file that DECLARED the connecting edge — one endpoint's file, which
    is usually the OTHER node — so reading a title out of it would label this
    item with its neighbour's title. For a pure-semantic hit it is the doc
    itself, so the stem check accepts it (and nested paths like
    ``Notes/<dir>/<file>.md`` come for free). Otherwise the slug is looked up
    directly under each scan root: five ``is_file()`` calls, no vault walk.
    """
    if source_file:
        candidate = Path(source_file)
        if candidate.stem == slug:
            own = root / candidate
            if own.is_file():
                return own
    for rel in gm.SCAN_ROOTS:
        own = root / rel / f"{slug}.md"
        if own.is_file():
            return own
    return None


def title_for(root: Path, slug: str, source_file: str | None = None) -> str:
    """The doc's own title: frontmatter ``title``, else its first ``# `` heading,
    else the slug.

    The H1 leg is not a nicety — it is where this vault actually keeps titles.
    Neither the task template (CLAUDE.md §3) nor the episode writer emits a
    ``title:`` field, so frontmatter-only resolution fell back to the slug for
    almost every record and the title column carried no information at all
    (measured against the live vault, 2026-11-09).

    Still metadata only, so no R5 concern: a document's own heading is the same
    class of fact as a ``title:`` field and strictly less than any body prose.
    Only the FIRST H1 is read, and only within the first
    ``HEADING_SCAN_LINES`` lines of the body, so a ``#`` deeper in the document
    can never be lifted out. Every failure falls back to the slug **silently** —
    a missing title must not cost the whole item.
    """
    own = _own_doc(Path(root), slug, source_file)
    if own is None:
        return slug
    try:
        fm, body = gm.parse_frontmatter(own.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return slug
    return _title_from(fm, body, slug)


def _title_from(fm: Mapping[str, Any], body: str, slug: str) -> str:
    """:func:`title_for`'s rule over an already-parsed document: frontmatter
    ``title``, else the first H1 within ``HEADING_SCAN_LINES``, else the slug."""
    raw = fm.get("title")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    for line in body.splitlines()[:HEADING_SCAN_LINES]:
        if line.startswith("# "):
            return line[2:].strip() or slug
    return slug


# -- one record's card, for free-text recall (todo_system.recall) --------------
# The fourth consumer of this module does not get a file or a prompt section: a
# worker stage asks a question mid-run (``macp-recall "<question>"``) and reads
# the answer off stdout. It is here, and not in the CLI, for the reason in the
# module docstring: the privacy boundary is enforced in one place.
#
# What a card may carry is wider than :func:`item_line` by exactly one field,
# the gist, because the caller has nothing else to decide by — it has no run
# directory to open first. The gist is the document's own one-line summary
# field and nothing else. Body text never leaves, and neither does
# ``next_action`` / ``if_then``.

GIST_FIELDS = ("description", "summary", "outcome")   # first non-empty one wins
GIST_FACT_FIELDS = ("event_date", "date")             # the date beside a `status`
GIST_MAX_CHARS = 160


class DocCard(NamedTuple):
    """One record as recall may show it: metadata plus its own one-line summary."""

    slug: str
    path: str    # vault-relative path of the document itself, "/"-separated
    title: str
    gist: str    # "" when the document declares nothing usable
    personal: bool = False   # about the person: shown with PERSONAL_MARK


def _one_line(text: str, limit: int) -> str:
    """Whitespace collapsed to single spaces, cut to ``limit`` characters."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:max(limit - 1, 0)].rstrip() + "…"


def gist_for(fm: Mapping[str, Any]) -> str:
    """The one-line gist of a document, from its frontmatter alone.

    The first non-empty string among ``GIST_FIELDS``. A document with none of
    them but a ``status`` (an episode, a decision) gets that status and its
    date instead, which for a worker episode says whether the run passed and
    when. ``""`` otherwise — a bare date says nothing, and the title and the
    path are the answer then.
    """
    for key in GIST_FIELDS:
        value = fm.get(key)
        if isinstance(value, str) and value.strip():
            return _one_line(value, GIST_MAX_CHARS)
    status = fm.get("status")
    if not (isinstance(status, str) and status.strip()):
        return ""
    facts = [f"status: {status.strip()}"]
    for key in GIST_FACT_FIELDS:
        value = fm.get(key)
        if isinstance(value, str) and value.strip():
            facts.append(value.strip())
            break
    return _one_line(" · ".join(facts), GIST_MAX_CHARS)


def doc_card(root: Path, slug: str, source_file: str | None = None, *,
             access: str = ACCESS_WORK) -> DocCard | None:
    """The card of ``slug``'s own document, or ``None`` when it must not be shown.

    ``None`` for a record with no document on disk (a stale index row, a dangling
    link: there is nothing to open), for a document that resolves outside the
    vault, for one that cannot be read, for an auto-memory ``access`` does not
    cover (:func:`memory_access`), and for one outside the R5 boundary
    (``graph_memory.is_embeddable``: SMS / mail / health-raw / OTP by path
    segment or tag). The boundary is checked HERE, at read time, on the file as
    it is now — the index was filtered when it was built, and a document tagged
    since then is still in it until the next embed tick. Unreadable means not
    shown: the check cannot be made, so the answer is no.
    """
    base = Path(root)
    own = _own_doc(base, slug, source_file)
    if own is None:
        return None
    doc = read_document(base, own)
    if doc is None:
        return None
    rel, fm, body = doc
    kind = _memory_kind(base, own, gm.auto_memory_exclusions(base))
    if not _may_see(kind, access):
        return None
    return DocCard(slug=slug, path=rel, title=_title_from(fm, body, slug), gist=gist_for(fm),
                   personal=kind == KIND_PERSONAL)


# -- the R5 document boundary, for readers that carry text out -----------------
# Two readers take more than metadata out of a document: the recall card above
# (one summary field) and the repo playbooks (``todo_system.playbooks``: one
# line per pitfall, from run artifacts, episodes and interactive memory, fixed
# into a repo's implement/verify prompts). Both decide what they may read HERE,
# so the boundary stays one function: a document is read only when it is inside
# the vault and ``graph_memory.is_embeddable`` lets it through, checked on the
# file as it is now.

def r5_allows(rel_path: str | Path, fm: Mapping[str, Any]) -> bool:
    """Whether a document (vault-relative path + frontmatter) is inside the R5
    boundary. Never raises: a check that cannot be made answers no."""
    try:
        return bool(gm.is_embeddable(rel_path, dict(fm)))
    except Exception:       # noqa: BLE001 - unknown means not shown
        return False


def read_document(root: Path, path: Path, *,
                  head: int | None = None) -> tuple[str, dict, str] | None:
    """``(vault-relative path, frontmatter, body)`` of ``path``, or ``None``.

    ``None`` for a file outside ``root`` (symlinks resolved), one that cannot
    be read or decoded as UTF-8, and one outside the R5 boundary
    (:func:`r5_allows`). ``head`` reads only the first ``head`` characters —
    enough for the frontmatter of a long task file."""
    base = Path(root)
    try:
        rel = Path(path).resolve().relative_to(base.resolve()).as_posix()
        with open(path, encoding="utf-8") as fh:
            text = fh.read(head) if head else fh.read()
        fm, body = gm.parse_frontmatter(text)
    except (OSError, ValueError):
        return None
    if not r5_allows(rel, fm):
        return None
    return rel, fm, body


# -- the query ----------------------------------------------------------------

def related_items(task: Mapping[str, Any], *, limit: int = MAX_ITEMS,
                  con: sqlite3.Connection | None = None, root: Path | None = None,
                  access: str = ACCESS_WORK) -> list:
    """Up to ``limit`` :class:`graph_memory.RelatedItem` for one task identity.

    The single choke point for the fail-open contract:
    **no exception leaves this function**, so
    every consumer degrades to "no hint" by doing nothing special. Pass ``con``
    to reuse one read-only connection across several tasks (the CLI does);
    otherwise one is opened and closed here. ``root`` is the vault ``con`` belongs
    to, the resolved one by default. ``access`` says which auto-memories may be
    among them; the default leaves the personal ones out.
    """
    if limit <= 0:
        return []
    own_con = con is None
    try:
        if own_con:
            con = _connect_ro()
        if con is None:
            return []
        base = Path(root) if root is not None else vault_root()
        items = gm.query_related(con, task, k=max(int(limit), MIN_KNN),
                                 visible=memory_filter(base, access))
        # No link may lead to a personal auto-memory, but one stays in the graph
        # until the scan after the memory became personal: its name is dropped
        # here. (An item without `hops` was found by its text, so `visible` has
        # already judged the document itself.)
        private = gm.private_memory_slugs(base, every=access == ACCESS_NONE)
        listed = gm.auto_memory_exclusions(base)
        kept = []
        for it in items:
            if it.hops is not None and gm._memory_key(it.slug) in private:
                continue
            own = _own_doc(base, it.slug, it.source_file)
            if own is not None and not _may_see(_memory_kind(base, own, listed), access):
                continue        # a symlink elsewhere in the vault to a memory
            kept.append(it)
        return kept[:int(limit)]
    except Exception:       # noqa: BLE001 - a hint must never break the caller
        return []
    finally:
        if own_con and con is not None:
            try:
                con.close()
            except Exception:   # noqa: BLE001 - closing is best-effort too
                pass


def mode_of(items: Sequence) -> str:
    """``"hybrid"`` when a text ranking (vectors or word matches) contributed, else
    ``"bfs-only"``. An honest signal for the reader (and a testable one): it says
    whether the vault's embeddings were in play or the result is pure graph."""
    text = any(getattr(it.score, part, 0.0) > 0 for it in items for part in ("vector", "word"))
    return "hybrid" if text else "bfs-only"


# -- rendering (metadata only — this is where R5 is enforced) -----------------

def item_line(item, title: str, *, personal: bool = False) -> str:
    """One rendered record: slug, title, source, split score, discovering edge, and
    :data:`PERSONAL_MARK` when it is a ``personal`` auto-memory.

    Deliberately NOT included: any body text, ``outcome`` or ``next_action``.
    Those are query *input* only (``graph_memory._task_query_text``); letting
    them out here would turn a metadata pointer into a content leak (R5).
    """
    bits = [f"- `{item.slug}` — {title}"]
    if item.source_file:
        bits.append(f"source: `{item.source_file}`")
    bits.append(
        f"score {item.score.combined:.3f} "
        f"(vector {item.score.vector:.2f} / word {getattr(item.score, 'word', 0.0):.2f} "
        f"/ graph {item.score.graph:.2f})"
    )
    if item.edge_type:
        hops = item.hops
        hop_text = f", {hops} hop" if isinstance(hops, int) else ""
        bits.append(f"edge: {item.edge_type}{hop_text}")
    if item.run_id:
        bits.append(f"run: `{item.run_id}`")
    if personal:
        bits.append(PERSONAL_MARK)
    return " · ".join(bits)


def render_lines(items: Sequence, *, root: Path) -> list[str]:
    """:func:`item_line` for each item, titles resolved against ``root``."""
    base = Path(root)
    listed = gm.auto_memory_exclusions(base)
    lines = []
    for it in items:
        own = _own_doc(base, it.slug, it.source_file)
        personal = own is not None and _memory_kind(base, own, listed) == KIND_PERSONAL
        lines.append(item_line(it, title_for(base, it.slug, it.source_file), personal=personal))
    return lines


def render_related_md(task: Mapping[str, Any], items: Sequence, *,
                      root: Path, run_id: str | None = None,
                      now: str | None = None) -> str:
    """The body of ``<run_dir>/related.md``. Metadata only (see :func:`item_line`)."""
    slug = str(task.get("slug") or "")
    generated = now or dt.datetime.now().isoformat(timespec="seconds")
    lines = [
        "---",
        "kind: related",
        f"run_id: {run_id or '-'}",
        f"slug: {slug or '-'}",
        f"generated: {generated}",
        "source: graph_memory.query_related",
        f"mode: {mode_of(items)}",
        f"count: {len(items)}",
        "---",
        "",
        f"# 관련 과거 기록 — {slug or '(slug 없음)'}",
        "",
        "엔진이 research 스테이지가 시작되기 **전에** 질의해 둔 목록이다 (이 스테이지의 도구는",
        "`Read Write` 뿐이라 직접 질의할 수 없다). **메타데이터만** 적혀 있다 — 본문 발췌는 없다.",
        "더 필요하면 아래 `source` 경로를 직접 Read 하라. 이 파일이 아예 없으면 엔진이 만들지",
        "못한 것이고 실패가 아니다 — 그냥 진행하면 된다.",
        "",
    ]
    lines += render_lines(items, root=root)
    lines.append("")
    return "\n".join(lines)


def render_prompt_section(rows: Iterable[tuple[Mapping[str, Any], Sequence]], *,
                          root: Path, heading: str = PROMPT_HEADING) -> str:
    """The block ``planner_tick.sh`` / ``brief.sh`` append to their prompt.

    Returns ``""`` when no row has any item — which is what lets both callers
    keep their prompt **byte-identical** on the common path (the ``followups`` /
    ``keep_alive`` contract: empty output ⇒ nothing appended).
    """
    body: list[str] = []
    for task, items in rows:
        if not items:
            continue
        slug = str(task.get("slug") or "?")
        title = task.get("title")
        label = f"`{slug}`" + (f" — {title}" if isinstance(title, str) and title.strip() else "")
        body.append(f"### {label}")
        body.append("")
        body += render_lines(items, root=root)
        body.append("")
    if not body:
        return ""
    return "\n".join([
        heading,
        "",
        "아래는 엔진이 `graph_memory.query_related`로 미리 뽑아 둔 **메타데이터만**의 목록이다 "
        "(본문 발췌 없음). 중복 생성을 피하고 과거 실패·결정을 잇는 데 쓰고, 더 필요하면 "
        "`source` 경로를 직접 읽어라. 목록이 비어 있으면 이 섹션 자체가 없다.",
        "",
        *body,
    ])


# -- which tasks to query (AC#2's "후보/Top-3") --------------------------------

def _snapshot_tasks(root: Path, limit: int) -> list[dict[str, Any]]:
    """``Todo/Snapshots/latest.json``'s ``top_priority`` head.

    That array is ``tasks WHERE status='open'`` sorted by priority desc
    (``scripts/export_db_snapshot.py``), and ``brief.sh`` regenerates the file
    immediately before it assembles the prompt — so brief's "Top-3" here is the
    head of the very list the brief agent then reads.
    """
    path = root
    for part in SNAPSHOT_REL:
        path = path / part
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = doc.get("top_priority") if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        if len(out) >= limit:
            break
        if not isinstance(row, dict):
            continue
        slug = row.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            continue
        out.append(_task_identity(slug.strip(), row))
    return out


def _task_identity(slug: str, src: Mapping[str, Any]) -> dict[str, Any]:
    """A task mapping shaped for ``graph_memory.query_related``.

    ``outcome`` / ``next_action`` / ``touches`` are carried because
    ``_task_query_text`` queries with them — they are INPUT only and never
    rendered (see :func:`item_line`)."""
    task: dict[str, Any] = {"slug": slug}
    for key in ("title", "touches", "outcome", "next_action"):
        value = src.get(key)
        if isinstance(value, (list, tuple)) or (isinstance(value, str) and value.strip()):
            task[key] = value
    return task


def _priority_of(fm: Mapping[str, Any]) -> float:
    try:
        return float(str(fm.get("priority", "")).strip() or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _items_tasks(root: Path, limit: int) -> list[dict[str, Any]]:
    """Fallback for a vault with no snapshot (``vault-template`` included): open
    tasks from ``Todo/items/*.md`` frontmatter, priority desc then slug asc so
    the answer is deterministic. Shaped like ``eval_memory._scan_vault_tasks``."""
    items_dir = root
    for part in ITEMS_REL:
        items_dir = items_dir / part
    if not items_dir.is_dir():
        return []
    rows: list[tuple[float, str, dict[str, Any]]] = []
    for path in sorted(items_dir.glob("*.md")):
        try:
            fm, _body = gm.parse_frontmatter(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if str(fm.get("status", "")).strip() not in ("", "open"):
            continue
        rows.append((-_priority_of(fm), path.stem, _task_identity(path.stem, fm)))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [task for _p, _s, task in rows[:limit]]


def top_open_tasks(root: Path | None = None, *, limit: int = DEFAULT_TASKS) -> list[dict[str, Any]]:
    """The ``limit`` task identities the prompt sections are built for. Snapshot
    first, frontmatter scan as the fallback; ``[]`` on any failure."""
    base = Path(root) if root is not None else vault_root()
    if limit <= 0:
        return []
    try:
        rows = _snapshot_tasks(base, limit)
        return rows if rows else _items_tasks(base, limit)
    except Exception:       # noqa: BLE001 - fail safe: no tasks ⇒ no section
        return []


# -- the three entry points ---------------------------------------------------

def write_related(run_dir: Path, task: Mapping[str, Any], *, run_id: str | None = None,
                  limit: int = MAX_ITEMS) -> str | None:
    """Write ``<run_dir>/related.md`` and return the one progress line, or ``None``.

    ``None`` means "no file" and is the normal answer for:
    no DB, no ``edges`` table, a query failure, or simply zero related records
    (the ``record_orphaned_commits`` rule — nothing to say, so nothing written).
    The caller must treat ``None`` as success; AC#1 forbids blocking the
    pipeline on it. Returns the line rather than the path because the count and
    the degradation mode are only knowable here.

    The reader is the worker of ``task``, so that task decides whether personal
    auto-memories may be in the file (:func:`memory_access`).
    """
    try:
        root = vault_root()
        items = related_items(task, limit=limit,
                              access=memory_access(root, str(task.get("slug") or "")))
        if not items:
            return None
        text = render_related_md(task, items, root=root, run_id=run_id)
        path = Path(run_dir) / RELATED_FILENAME
        path.write_text(text, encoding="utf-8")
        return f"related: {len(items)} record(s) → {RELATED_FILENAME} ({mode_of(items)})"
    except Exception:       # noqa: BLE001 - second belt; related_items has the first
        return None


def emit_context(*, limit: int = DEFAULT_TASKS, per_task: int = MAX_ITEMS,
                 root: Path | None = None, heading: str = PROMPT_HEADING) -> str:
    """The prompt block for the top ``limit`` open tasks; ``""`` when there is
    nothing to say (so both shell callers keep a byte-identical prompt). Never a
    personal auto-memory, whatever the tasks are: ``related_items``' default."""
    base = Path(root) if root is not None else vault_root()
    tasks = top_open_tasks(base, limit=limit)
    if not tasks:
        return ""
    # db_path(root), not db_path(): an explicit --vault-root has to move the DB
    # too, or the block would pair one vault's tasks with another vault's edges.
    con = _connect_ro(db_path(root))
    if con is None:
        return ""
    try:
        rows = [(task, related_items(task, limit=per_task, con=con, root=base))
                for task in tasks]
    finally:
        try:
            con.close()
        except Exception:   # noqa: BLE001 - closing is best-effort
            pass
    return render_prompt_section(rows, root=base, heading=heading)


# -- CLI ----------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m todo_system.orchestrator.related_context",
        description="Related past records for the top open tasks, as a prompt block.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    emit = sub.add_parser("emit-context", help="print the related-records block (empty on error)")
    emit.add_argument("--limit", type=int, default=DEFAULT_TASKS,
                      help=f"how many top open tasks to query (default {DEFAULT_TASKS})")
    emit.add_argument("--per-task", type=int, default=MAX_ITEMS,
                      help=f"max records per task (default {MAX_ITEMS})")
    emit.add_argument("--vault-root", type=Path, default=None,
                      help="query this vault instead of the resolved one")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Always 0 — the callers inject the stdout verbatim and must never see a
    failure turn into a dead tick. Any error is one stderr line they drop."""
    args = build_parser().parse_args(argv)
    try:
        sys.stdout.write(emit_context(limit=args.limit, per_task=args.per_task,
                                      root=args.vault_root))
    except Exception as exc:    # noqa: BLE001 - fail safe: print nothing, exit 0
        print(f"related-context: error ({type(exc).__name__}: {exc})"[:300], file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
