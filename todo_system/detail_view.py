"""What the dashboard's detail screens say, decided once for the web and the app.

`/api/task`, `/api/run` and `/api/doc` carry a `view` next to their raw fields.
It is ordered the way a person reads: what state this is in, what (if anything)
they have to do, what came out of it, then the background and the record. The
contract is docs/dashboard-parity.md "Detail screens"; markdown is read by
readable.py, and both clients only draw what is here.

Pure functions over what the caller read (todo row, ledger row, md text), plus
local file reads of the notes a task links to. Nothing is written.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from . import i18n
from . import readable as rd
from .orchestrator.statuses import is_cancelled, is_closed

REPORTS_MAX = 8
_IN_FLIGHT = frozenset({"dispatched", "accepted", "in_progress"})
# Files a run leaves, most readable first: the first one with a summary speaks
# for the run.
RESULT_FILES = ("report.md", "delegate.md", "quick.md", "verify.md")


def _t(key: str, **fmt) -> str:
    return i18n.t(f"dash.view.{key}", **fmt)


def _day(value: str) -> str:
    """`2026-12-23 10:15` / `2026-12-23` as `12/23 10:15` / `12/23`."""
    s = str(value or "").strip().strip("'\"").replace("T", " ")
    return f"{s[5:7]}/{s[8:]}" if len(s) >= 10 and s[4] == "-" and s[7] == "-" else ""


def state_of(status: str, mode: str, ledger: dict, *, open_deps: bool, later: str,
             asks: bool) -> dict:
    """{"who": you|worker|waiting|closed, "label", "tone"}: one sentence for
    whose turn it is. `asks` = the task shows a card a person answers."""
    st = ledger.get("state") or ""
    if is_closed(status):
        if is_cancelled(status):
            return {"who": "closed", "label": _t("cancelled"), "tone": "gray"}
        return {"who": "closed", "label": _t("done"), "tone": "done"}
    if asks:
        return {"who": "you", "label": _t("you"), "tone": "wait"}
    if st in ("in_progress", "accepted"):
        return {"who": "worker", "label": _t("working"), "tone": "run"}
    if open_deps or mode == "blocked":
        return {"who": "waiting", "label": _t("waiting_deps"), "tone": "gray"}
    if later:
        return {"who": "waiting", "label": _t("later", day=_day(later)), "tone": "gray"}
    if st == "awaiting_human" or mode in ("manual", ""):
        return {"who": "you", "label": _t("you"), "tone": "wait"}
    if st == "failed":
        return {"who": "worker", "label": _t("failed"), "tone": "fail"}
    return {"who": "worker", "label": _t("queued"), "tone": "run"}


def closable(md: dict, ledger: dict, *, open_deps: bool, umbrella: bool,
             later: bool = False) -> bool:
    """A person may mark this task done from the screen: an open `manual` task
    that raises no question, waits for nothing (no unfinished prerequisite, no
    start date ahead) and has no run in flight. A task behind a `human_gate` is
    left out, since closing it releases what the gate holds back."""
    from .orchestrator.triage import _flag, _md_str, md_decision

    return (bool(md) and not is_closed(_md_str(md, "status"))
            and _md_str(md, "worker_mode").lower() == "manual"
            and not md_decision(md) and _flag(md.get("human_gate")) is not True
            and not open_deps and not later and not umbrella
            and ledger.get("state") not in _IN_FLIGHT)


def lands_on(md: dict) -> str:
    """The `worker_mode` a task has or, while it is `blocked`, the one its finished
    prerequisites give it (`on_unblock`, default `auto`, as task_deps reads it)."""
    def value(key: str) -> str:
        return str(md.get(key) or "").split("#")[0].strip().strip("'\"").lower()

    mode = value("worker_mode")
    return (value("on_unblock") or "auto") if mode == "blocked" else mode


def _persons(md: dict) -> bool:
    """The task is a person's, now or once what it waits for is over."""
    from .orchestrator.triage import md_decision
    from .task_deps import AUTO_WORKER_MODES

    return md_decision(md) or lands_on(md) not in AUTO_WORKER_MODES


def _one_todo(found: dict | None, *, drop: bool) -> dict | None:
    """A quoted summary (a run's, a report's) next to the person's own to-do: its
    "nothing for you to do" line goes, and with `drop` any to-do line does."""
    if not found:
        return found
    line, rest = rd.split_todo(found["blocks"])
    return {**found, "blocks": rest} if line and (drop or rd.says_nothing(line)) else found


def run_result(run_dir: Path, links: rd.Links) -> dict | None:
    """{"plain", "blocks"}: what the run says it delivered. A quick run has no
    summary section, so its `- change:` line stands in."""
    for name in RESULT_FILES:
        body = rd.strip_frontmatter(rd.read_text(run_dir / name))
        if not body:
            continue
        found = rd.summary_of(body, links)
        if found and found["blocks"]:
            return found
        for line in body.split("\n"):
            if line.startswith("- change:"):
                return {"plain": False,
                        "blocks": [{"t": "p", "x": rd.parse_inline(line[9:].strip(), links)}]}
    return None


def _sections(parts: list[tuple[str, str]], links: rd.Links, *, opened: bool) -> list[dict]:
    out = []
    for title, text in parts:
        blocks = rd.parse_blocks(text, links)
        if blocks:
            name = rd.plain(title, links)
            if not name:                     # the text before the first `## ` heading
                steps = all("check" in b for b in blocks)
                name = _t("steps" if steps else "background")
            out.append({"title": name, "blocks": blocks, "open": opened})
    return out


def task_view(slug: str, md_text: str, *, md: dict, task: dict, ledger: dict, vault: Path,
              titles: dict, dep_status: dict[str, str], later: str = "",
              run_dirs: list[Path] = (), umbrella: bool = False,
              decision: dict | None = None, triage: dict | None = None) -> dict:
    """The `view` of /api/task. `md` is the parsed frontmatter, `dep_status`
    {depends_on slug: todo status}, `run_dirs` newest first."""
    links = rd.Links(vault, titles, slug=slug)
    body = rd.strip_frontmatter(md_text)
    parts = rd.split_sections(body)
    status = str(task.get("status") or "")
    mode = str(task.get("worker_mode") or "").lower()
    deps = [{"slug": d, "title": rd.plain(titles.get(d) or d), "done": is_closed(s)}
            for d, s in dep_status.items()]
    open_deps = any(not d["done"] for d in deps)
    can_close = closable(md, ledger, open_deps=open_deps, umbrella=umbrella, later=bool(later))
    if open_deps and ledger.get("state") != "awaiting_human":
        decision = None                      # nothing to decide yet, as in the lists
    state = state_of(status, mode, ledger, open_deps=open_deps, later=later,
                     asks=bool(decision or triage))
    yours = state["who"] == "you"

    summary, log, rest = [], [], []
    for title, text in parts:
        if rd.is_summary(title):
            summary += rd.parse_blocks(text, links)
        elif rd.is_log(title):
            log += rd.parse_log(text, links)
        else:
            rest.append((title, text))

    # One source for what the person does: the summary's own line, else next_action.
    # On their turn it is `todo`, unless a card asks instead (a decision, or the
    # card of a worker's parked run, whose next_action was written for the worker).
    # Before their turn it waits in a folded section.
    line, summary = rd.split_todo(summary)
    persons = _persons(md)
    step = rd.parse_inline(task.get("next_action") or "", links)
    todo, sections = [], _sections(rest, links, opened=yours)
    if yours and not decision and (persons or not triage):
        todo = line or step
    elif not is_closed(status) and not decision:
        then = line if line and not rd.says_nothing(line) else step if persons else []
        if then:
            name = _t("todo_later" if persons and later and not open_deps else "todo_after")
            sections.insert(0, {"title": name, "blocks": [{"t": "p", "x": then}], "open": False})

    reports = []
    for path in rd.linked_docs(body, links)[:REPORTS_MAX]:
        text = rd.strip_frontmatter(rd.read_text(Path(vault) / path))
        found = rd.summary_of(text, links) or {"plain": False, "blocks": []}
        if yours:
            found = _one_todo(found, drop=False)
        reports.append({"open": f"doc:{slug}|{path}", "title": rd.doc_title(Path(vault) / path),
                        "plain": found["plain"], "blocks": found["blocks"]})

    result = None
    for d in run_dirs:                       # the newest run that left something to read
        found = run_result(d, links)
        if found:
            if yours:
                found = _one_todo(found, drop=bool(todo))
            result = {"open": f"run:{d.name}", **found}
            break

    facts = []
    if not is_closed(status):
        if _day(task.get("due") or ""):
            facts.append({"k": _t("due"), "v": _day(task["due"])})
        if _day(str(md.get("scheduled") or "")):
            facts.append({"k": _t("scheduled"), "v": _day(str(md["scheduled"]))})
    return {
        "state": state,
        "facts": facts,
        "summary": summary,
        "todo": todo,
        "goal": rd.parse_inline(task.get("outcome") or "", links),
        "result": result,
        "reports": reports,
        "deps": deps,
        # A person's own task is short and is the thing to read; a worker's is a
        # specification, folded until someone wants it.
        "sections": sections,
        "log": log,
        "decision": decision,
        "triage": triage,
        "close": {"label": _t("close"), "hint": _t("close_hint")} if can_close else None,
    }


def run_view(run_dir: Path, artifacts: list[dict], stages: list[dict], links: rd.Links) -> dict:
    """The `view` of /api/run: the result first, then each file by what it is."""
    def label(kind: str, name: str) -> str:
        key = f"dash.view.{kind}.{name}"
        text = i18n.t(key)
        return name if text == key else text

    return {
        "result": run_result(run_dir, links),
        "stages": [{"label": label("stage", s["name"]), "ok": s["rc"] == 0} for s in stages],
        "artifacts": [{"name": a["name"], "label": label("file", a["name"].removesuffix(".md")),
                       "blocks": rd.parse_blocks(rd.strip_frontmatter(a["content"]), links),
                       "truncated": a["truncated"]} for a in artifacts],
    }


def doc_view(slug: str, path: str, *, md_text: str, vault: Path, titles: dict) -> dict | None:
    """One note for /api/doc, or None. Only a note the task's own file links to is
    served (Links.doc_path confines it to Notes/ and Decisions/): the screen opens
    reports, it does not browse the vault."""
    links = rd.Links(vault, titles, slug=slug)
    allowed = set(rd.linked_docs(rd.strip_frontmatter(md_text), links))
    if path not in allowed:
        return None
    links.allowed = allowed
    full = Path(vault) / path
    raw = rd.read_text(full)
    body = rd.strip_frontmatter(raw)
    if not body:
        return None
    found = rd.summary_of(body, links)
    plain = bool(found and found["plain"])
    rest = [(t, x) for t, x in rd.split_sections(body) if not (plain and rd.is_summary(t))]
    return {
        "slug": slug, "path": path, "title": rd.doc_title(full),
        "updated": dt.date.fromtimestamp(full.stat().st_mtime).isoformat(),
        "summary": found["blocks"] if plain else [],
        "sections": _sections(rest, links, opened=not plain),
        "truncated": len(body) > rd.TEXT_MAX,
    }
