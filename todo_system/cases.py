"""Cases: tasks the other side answers by mail, found by their `case_keys`.

A *case* is a task file that declares its own identifying keys::

    case_keys: ["Acme", "아크미", "acme-recruit@", "posting-12345"]

mailroom (a separate repo) matches a mail's sender and subject against these
keys and links the mail to the case only when exactly one case matches. Two
tasks declaring the same key therefore make every mail of that case
ambiguous, and it is linked to nothing. This module keeps that rule in the
engine:

* `key_conflicts` — the uniqueness check `task_validate` wires into
  `cli validate` / `cli import-md` (an ERROR on both tasks).
* `find` / `children` — "which case is this, and what is open under it",
  also reachable as ``python -m todo_system.cases find <text>``.

The key parser follows mailroom's ``actions._parse_keys``/``_case_keys`` on
the raw frontmatter lines (inline list, single scalar, block list; keys under
two characters dropped), so both read the same keys from the same file. Task
files whose slug starts with ``mail-`` are mail tasks, never cases. Status is
not looked at: a closed application still receives its result mail.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from . import worker as _worker

MIN_KEY_LEN = 2
MAIL_TASK_PREFIX = "mail-"

_QUOTED_RE = re.compile(r'\s*(?:"((?:[^"\\]|\\.)*)"|\'([^\']*)\'|([^,]+))')
_PARENT_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


def parse_keys(inline: str, block: list[str]) -> list[str]:
    """`case_keys` as an inline list (`["a", 'b', c]`), a single scalar, or a
    YAML block list (the `- a` lines that follow the key). Same rules as
    mailroom's ``_parse_keys``: keys shorter than two characters and repeats
    are dropped."""
    raw: list[str] = []
    inline = inline.strip()
    if inline.startswith("[") and inline.endswith("]"):
        for m in _QUOTED_RE.finditer(inline[1:-1]):
            if m.group(1) is not None:
                raw.append(m.group(1).replace('\\"', '"').replace("\\\\", "\\"))
            elif m.group(2) is not None:
                raw.append(m.group(2))
            else:
                raw.append(m.group(3))
    elif inline:
        raw.append(inline.strip("\"'"))
    for line in block:
        raw.append(line.strip()[1:].strip().strip("\"'"))
    keys: list[str] = []
    for k in raw:
        k = k.strip()
        if len(k) >= MIN_KEY_LEN and k not in keys:
            keys.append(k)
    return keys


def _frontmatter_lines(text: str) -> list[str] | None:
    if not text.startswith("---\n"):
        return None
    parts = text.split("\n---\n", 1)
    if len(parts) != 2:
        return None
    return parts[0].splitlines()[1:]


def case_keys_from_text(text: str) -> list[str] | None:
    """The task's keys, or None when its frontmatter has no `case_keys:` line."""
    lines = _frontmatter_lines(text)
    if lines is None:
        return None
    for i, line in enumerate(lines):
        if line.startswith("case_keys:"):
            block: list[str] = []
            for nxt in lines[i + 1:]:
                if nxt.lstrip().startswith("- ") and nxt[:1] in (" ", "-", "\t"):
                    block.append(nxt)
                else:
                    break
            return parse_keys(line[len("case_keys:"):], block)
    return None


@dataclass(frozen=True)
class Case:
    slug: str
    keys: tuple[str, ...]
    title: str
    status: str


def _title(slug: str, body: str) -> str:
    m = _TITLE_RE.search(body)
    return m.group(1) if m else slug


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def load_cases(items_dir: Path) -> list[Case]:
    """Every case under `items_dir`, sorted by slug: a task file that declares
    at least one usable key and is not a mail task. Any status."""
    out: list[Case] = []
    for path in sorted(Path(items_dir).glob("*.md"), key=lambda p: p.stem):
        slug = path.stem
        if slug.startswith(MAIL_TASK_PREFIX):
            continue
        text = _read(path)
        if text is None or "case_keys:" not in text:
            continue
        keys = case_keys_from_text(text)
        if not keys:
            continue
        fm, body = _worker.parse_frontmatter(text)
        status = str(fm.get("status") or "").strip() or "-"
        out.append(Case(slug, tuple(keys), _title(slug, body), status))
    return out


def _overlap(a: str, b: str) -> bool:
    a, b = a.casefold(), b.casefold()
    return a in b or b in a


@dataclass(frozen=True)
class Conflict:
    """`key` of this case overlaps `other_key` of case `other`."""

    other: str
    key: str
    other_key: str


def key_conflicts(cases: list[Case]) -> dict[str, list[Conflict]]:
    """For each case whose key equals or is part of (case-insensitively)
    another case's key: the overlaps, keyed by slug. Both sides are listed.
    Keys of one case are never compared with each other."""
    found: dict[str, list[Conflict]] = {}
    for i, a in enumerate(cases):
        for b in cases[i + 1:]:
            for ka in a.keys:
                for kb in b.keys:
                    if _overlap(ka, kb):
                        found.setdefault(a.slug, []).append(Conflict(b.slug, ka, kb))
                        found.setdefault(b.slug, []).append(Conflict(a.slug, kb, ka))
    return found


def find(items_dir: Path, text: str) -> list[tuple[Case, list[str]]]:
    """Cases with a key that is a case-insensitive substring of `text` (the
    direction mailroom matches a mail's sender and subject), each with the
    keys that matched."""
    hay = text.casefold()
    out: list[tuple[Case, list[str]]] = []
    for case in load_cases(items_dir):
        hits = [k for k in case.keys if k.casefold() in hay]
        if hits:
            out.append((case, hits))
    return out


def parent_slug(raw: object) -> str | None:
    """Slug named by a `parent:` value (`[[slug]]`, `[[slug|title]]`,
    `[[Todo/items/slug]]` or a bare slug)."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().strip("\"'").strip()
    if not value or value == "-":
        return None
    m = _PARENT_RE.search(value)
    slug = (m.group(1) if m else value).strip()
    return slug.rsplit("/", 1)[-1] or None


def children(items_dir: Path, case_slug: str) -> list[tuple[str, str]]:
    """Open tasks whose `parent` is `case_slug`, as (slug, scheduled), ordered
    by scheduled then slug. A task with no block shows `-`."""
    out: list[tuple[str, str]] = []
    for path in sorted(Path(items_dir).glob("*.md"), key=lambda p: p.stem):
        if path.stem == case_slug:
            continue
        text = _read(path)
        if text is None or "parent:" not in text:
            continue
        fm, _ = _worker.parse_frontmatter(text)
        if parent_slug(fm.get("parent")) != case_slug:
            continue
        if str(fm.get("status") or "").strip().lower() != "open":
            continue
        scheduled = str(fm.get("scheduled") or "").strip() or "-"
        out.append((path.stem, scheduled))
    out.sort(key=lambda row: (row[1] == "-", row[1], row[0]))
    return out


def _case_line(case: Case, hits: list[str]) -> str:
    keys = ", ".join(hits)
    return f"case {case.slug} · {case.title} · status={case.status} · key={keys}"


def _cmd_find(items_dir: Path, text: str) -> int:
    matches = find(items_dir, text)
    if not matches:
        print(f"no case: no case_keys key appears in {text!r}")
        return 1
    if len(matches) > 1:
        print(f"ambiguous: {len(matches)} cases match {text!r}")
        for case, hits in matches:
            print(_case_line(case, hits))
        return 2
    case, hits = matches[0]
    print(_case_line(case, hits))
    for slug, scheduled in children(items_dir, case.slug):
        print(f"  child {slug} · scheduled={scheduled}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m todo_system.cases",
        description="Find the case (a task with case_keys) a piece of text belongs to.",
    )
    parser.add_argument(
        "--items-dir",
        type=Path,
        default=None,
        help="task directory (default: <vault root>/Todo/items)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_find = sub.add_parser(
        "find",
        help="the one case whose key appears in TEXT, and its open child tasks. "
        "exit 0 one case · 1 none · 2 more than one (all printed)",
    )
    p_find.add_argument("text", nargs="+", help="e.g. a mail sender or subject")
    args = parser.parse_args(argv)

    items_dir = args.items_dir
    if items_dir is None:
        from . import paths

        items_dir = paths.vault_root() / "Todo" / "items"
    return _cmd_find(items_dir, " ".join(args.text))


if __name__ == "__main__":
    sys.exit(main())
