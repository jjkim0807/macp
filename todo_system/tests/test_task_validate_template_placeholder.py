"""`validate` flags outcome / next_action / if_then still holding template text."""
from __future__ import annotations

from pathlib import Path

from todo_system import task_validate as TV
from todo_system import worker

TEMPLATES = Path(__file__).resolve().parents[2] / "vault-template" / "Todo" / "templates"
FIELDS = ("outcome", "next_action", "if_then")


def _flagged(fm):
    return {i.field for i in TV.validate_frontmatter(fm) if "template placeholder" in i.message}


def test_every_task_template_is_flagged_per_field():
    tpls = sorted(TEMPLATES.glob("*-task-template.md"))
    assert tpls
    for tpl in tpls:
        fm, _ = worker.parse_frontmatter(tpl.read_text(encoding="utf-8"))
        assert set(FIELDS) <= _flagged(fm), tpl.name


def test_filled_fields_have_no_placeholder_issue():
    fm = {"outcome": "PR merged", "next_action": "read foo.py", "if_then": "when X, do Y"}
    assert not _flagged(fm)
