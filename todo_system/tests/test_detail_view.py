"""The detail screens' `view` and the routes that serve it (docs/dashboard-parity.md
"Detail screens"), through the real server over a tmp git vault."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from urllib.parse import quote

from todo_system import detail_view as dv
from todo_system import task_validate
from todo_system.orchestrator import triage
from todo_system.tests import test_macp_dashboard_triage as base

M, TOKEN = base.M, base.TOKEN


def text(spans):
    return "".join(s["s"] for s in spans)


class DetailRoutes(base._DecisionVault):
    READ = "weekly-reports-read"

    def setUp(self):
        super().setUp()
        for p, body in {
            "Notes/audit.md": "# Audit\n\n## 한눈에\n\n- nothing to do\n\n## Detail\n\nsee [[Notes/other]]\n",
            "Notes/jargon.md": "# Jargon\n\n## TL;DR\n\n- L22\n",
            "Notes/other.md": "# Other\n\nprivate\n",
        }.items():
            (self.root / p).parent.mkdir(exist_ok=True)
            (self.root / p).write_text(body, encoding="utf-8")
        self._task(self.READ, "manual", 'next_action: "Read [[plain-manual]]"\n',
                   next_action="Read [[plain-manual]]")
        p = self.items / f"{self.READ}.md"
        head = p.read_text(encoding="utf-8").split("\n---\n", 1)[0]
        p.write_text(head + "\n---\n\n# Read\n\n## 한눈에\n\n- two reports\n\n## Progress Log\n\n"
                     "- 2026-01-01: [[Notes/audit]] and [[Notes/jargon]]\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "read card")

    def get(self, path: str, token: str | None = TOKEN):
        code, body = self.request(self.port, "GET", path,
                                  headers={"Authorization": f"Bearer {token}"} if token else {})
        return code, json.loads(body) if code in (200, 404) else body

    def view(self, slug: str) -> dict:
        code, d = self.get(f"/api/task?slug={slug}")
        self.assertEqual(code, 200)
        self.assertIsNotNone(d["view"])
        return d["view"]

    def doc(self, path: str, slug: str | None = None, **kw):
        return self.get(f"/api/doc?slug={slug or self.READ}&path={quote(path)}", **kw)

    def test_a_read_card_explains_itself(self):
        v = self.view(self.READ)
        self.assertEqual(v["state"]["who"], "you")
        self.assertEqual(text(v["summary"][0]["x"]), "two reports")
        self.assertIn(f"task:{self.PLAIN}", [s.get("open") for s in v["todo"]])
        self.assertEqual([(r["title"], r["plain"]) for r in v["reports"]],
                         [("Audit", True), ("Jargon", False)])
        self.assertTrue(v["close"]["label"])

    def test_done_closes_the_task_once(self):
        code, res = self.post({"task": self.READ, "action": "done"})
        self.assertEqual(code, 200)
        self.assertSentence(res, ok=True)
        md = (self.items / f"{self.READ}.md").read_text(encoding="utf-8")
        self.assertIn("\nstatus: done\n", md)
        self.assertRegex(md, r"\n- \d{4}-\d{2}-\d{2}: 완료 — 대시보드에서 닫음\(사용자\)\n$")
        self.assertEqual(self.head_files(), [f"Todo/items/{self.READ}.md"])
        code, res = self.post({"task": self.READ, "action": "done"})
        self.assertEqual(code, 409)
        self.assertSentence(res, ok=False)

    def test_done_is_refused_where_it_is_not_offered(self):
        before = self.git("rev-parse", "HEAD")
        for slug, want in ((self.PICK, 409), (self.REVIEW, 409), (self.ACTIVE, 409),
                           (self.BLOCKED, 409), ("no-such-task", 404)):
            code, res = self.post({"task": slug, "action": "done"})
            self.assertEqual(code, want, slug)
            self.assertSentence(res, ok=False)
        self.assertEqual(self.post({"task": self.READ, "action": "done"}, token=None)[0], 401)
        self.assertEqual(self.git("rev-parse", "HEAD"), before)

    def test_the_row_cards_are_on_the_screen(self):
        v = self.view(self.PICK)
        self.assertEqual(v["decision"]["options"], self.OPTIONS)
        self.assertEqual((v["todo"], v["close"]), ([], None))
        v = self.view(self.REVIEW)
        self.assertEqual(v["triage"]["rule"], "review_pr")
        self.assertEqual(v["state"]["who"], "you")
        self.assertEqual(self.view(self.ACTIVE)["state"]["who"], "worker")
        self.assertEqual(self.view(self.BLOCKED)["state"]["who"], "waiting")

    def test_doc_opens_only_what_the_task_links_to(self):
        code, d = self.doc("Notes/audit.md")
        self.assertEqual(code, 200)
        self.assertEqual((d["title"], text(d["summary"][0]["x"])), ("Audit", "nothing to do"))
        self.assertEqual([s["title"] for s in d["sections"]], ["Detail"])
        # a link inside the report is named but does not open: the task does not link it
        self.assertNotIn("open", d["sections"][0]["blocks"][0]["x"][-1])
        for path in ("Notes/other.md", "../etc/passwd", "Todo/items/plain-manual.md", "",
                     "Notes/../Notes/audit.md"):
            self.assertEqual(self.doc(path)[0], 404, path)
        self.assertEqual(self.doc("Notes/audit.md", slug=self.PLAIN)[0], 404)
        self.assertEqual(self.doc("Notes/audit.md", token=None)[0], 401)

    def test_run_view_names_files_and_leads_with_the_result(self):
        run = next(p.name for p in (self.root / "Worker/runs").iterdir()
                   if p.name.endswith(self.REVIEW))
        (self.root / "Worker/runs" / run / "report.md").write_text(
            "---\na: b\n---\n# R\n\n## 한눈에\n\n- it works\n", encoding="utf-8")
        code, d = self.get(f"/api/run?id={run}")
        self.assertEqual(code, 200)
        self.assertEqual(text(d["view"]["result"]["blocks"][0]["x"]), "it works")
        self.assertIn(("report.md", "최종 보고"),
                      [(a["name"], a["label"]) for a in d["view"]["artifacts"]])

    def test_list_rows_name_tasks_instead_of_slugs(self):
        row = {r["slug"]: r for r in self.status(self.port)["human"]}[self.READ]
        self.assertNotIn("[[", row["action"])


class Closable(unittest.TestCase):
    MD = {"status": "open", "worker_mode": "manual"}

    def ok(self, md=None, ledger=None, **kw):
        return dv.closable({**self.MD, **(md or {})}, ledger or {},
                           **{"open_deps": False, "umbrella": False, **kw})

    def test_rules(self):
        self.assertTrue(self.ok())
        self.assertTrue(self.ok(ledger={"state": "awaiting_human"}))
        for md in ({"status": "done"}, {"worker_mode": "auto"}, {"needs_decision": "true"},
                   {"human_gate": "true"}):
            self.assertFalse(self.ok(md), md)
        self.assertFalse(self.ok(ledger={"state": "in_progress"}))
        self.assertFalse(self.ok(open_deps=True))
        self.assertFalse(self.ok(umbrella=True))

    def test_done_is_never_a_triage_button(self):
        self.assertIn("done", triage.ACTIONS)


def test_quick_run_falls_back_to_its_change_line(tmp_path):
    (tmp_path / "quick.md").write_text("---\na: b\n---\n# Q\n\n- change: fixed it\n", encoding="utf-8")
    from todo_system.readable import Links
    assert text(dv.run_result(tmp_path, Links())["blocks"][0]["x"]) == "fixed it"
    assert dv.run_result(tmp_path / "none", Links()) is None


def _warns(tmp_path: Path, mode: str, body: str) -> bool:
    p = tmp_path / "t.md"
    p.write_text(f"---\nstatus: open\nworker_mode: {mode}\n---\n\n# T\n\n{body}\n", encoding="utf-8")
    return any(i.field == "body" for i in task_validate.validate_file(p))


def test_validate_asks_human_tasks_for_a_plain_summary(tmp_path):
    assert _warns(tmp_path, "manual", "- [ ] x")
    assert _warns(tmp_path, "manual", "## At a glance\n\n<!-- fill in -->\n")
    assert not _warns(tmp_path, "manual", "## At a glance\n\n- a thing")
    assert not _warns(tmp_path, "auto", "- [ ] x")
