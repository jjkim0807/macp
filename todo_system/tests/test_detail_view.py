"""The detail screens' `view` and the routes that serve it (docs/dashboard-parity.md
"Detail screens"), through the real server over a tmp git vault."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from urllib.parse import quote

import pytest

from todo_system import detail_view as dv
from todo_system import task_validate
from todo_system.orchestrator import triage
from todo_system.tests import test_macp_dashboard_triage as base

M, TOKEN = base.M, base.TOKEN


def text(spans):
    return "".join(s["s"] for s in spans)


class _DetailVault(base._DecisionVault):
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


class DetailRoutes(_DetailVault):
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


class OneTodo(_DetailVault):
    """What the person does is said once, and only when it is their turn."""

    LINE = "- **무엇**: 새 판\n- **내가 할 일**: 폰에서 한 판 하고 답합니다.\n  - 재미있었나\n"

    def add(self, slug: str, mode: str = "manual", front: str = "", summary: str = LINE,
            **kw) -> dict:
        self._task(slug, mode, f'next_action: "워커가 베타를 낸다"\n{front}',
                   next_action="워커가 베타를 낸다", **kw)
        p = self.items / f"{slug}.md"
        p.write_text(p.read_text(encoding="utf-8").replace(
            "- [ ] step\n", f"## 한눈에\n\n{summary}\n## 단계\n\n- [ ] step\n"), encoding="utf-8")
        return self.view(slug)

    def everything(self, v: dict) -> str:
        return json.dumps(v, ensure_ascii=False)

    def test_the_summary_line_is_the_todo(self):
        v = self.add("play-one")
        self.assertEqual(text(v["todo"]), "폰에서 한 판 하고 답합니다. · 재미있었나")
        self.assertEqual([text(b["x"]) for b in v["summary"]], ["무엇: 새 판"])
        self.assertNotIn("워커가 베타를 낸다", self.everything(v))
        self.assertTrue(v["close"])

    def test_next_action_only_without_the_line(self):
        v = self.add("play-two", summary="- **무엇**: 새 판\n")
        self.assertEqual(text(v["todo"]), "워커가 베타를 낸다")
        self.assertEqual(len(v["summary"]), 1)

    def test_english_label(self):
        v = self.add("play-en", summary="- A new round\n- **What I have to do:** play it\n")
        self.assertEqual((text(v["todo"]), len(v["summary"])), ("play it", 1))

    def test_a_linked_report_does_not_say_nothing_to_do_next_to_it(self):
        (self.root / "Notes/cost.md").write_text(
            "# Cost\n\n## 한눈에\n\n- fine\n- **내가 할 일**: 없음\n", encoding="utf-8")
        v = self.add("play-read", summary=self.LINE + "- [[Notes/cost]]\n")
        self.assertEqual([text(b["x"]) for b in v["reports"][0]["blocks"]], ["fine"])

    def test_waiting_shows_what_it_waits_for_instead(self):
        dep = f"depends_on:\n  - {self.PLAIN}\n"
        for slug, mode, front in (("wait-manual", "manual", dep),
                                  ("wait-blocked", "blocked", dep + "on_unblock: manual\n")):
            v = self.add(slug, mode, front)
            self.assertEqual(v["state"]["who"], "waiting", slug)
            self.assertEqual((v["todo"], v["close"], v["decision"]), ([], None, None), slug)
            self.assertEqual([(d["slug"], d["done"]) for d in v["deps"]], [(self.PLAIN, False)])
            self.assertEqual([text(b["x"]) for b in v["summary"]], ["무엇: 새 판"])
            first = v["sections"][0]
            self.assertEqual((first["title"], first["open"]), ("준비가 끝나면 할 일", False))
            self.assertIn("폰에서 한 판", text(first["blocks"][0]["x"]))
            self.assertEqual(self.post({"task": slug, "action": "done"})[0], 409)
            row = {r["slug"]: r for r in self.status(self.port)["human"]}[slug]
            self.assertEqual((row["why"], row["waiting_on"], row["urgent"]),
                             ("blocked", [self.PLAIN], False))
            self.assertFalse(row.keys() & {"decision", "triage"})
        # the prerequisite closes: the same task is now the person's
        con = base.sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='done' WHERE slug=?", (self.PLAIN,))
        con.commit()
        con.close()
        v = self.view("wait-manual")
        self.assertEqual(v["state"]["who"], "you")
        self.assertIn("폰에서 한 판", text(v["todo"]))
        self.assertTrue(v["close"])
        self.assertNotIn("준비가 끝나면 할 일", [s["title"] for s in v["sections"]])

    def test_a_decision_waits_for_its_prerequisites_too(self):
        front = f"needs_decision: true\ndepends_on:\n  - {self.PLAIN}\n"
        v = self.add("wait-pick", front=front, summary="- 고르기\n")
        self.assertEqual((v["state"]["who"], v["decision"], v["todo"]), ("waiting", None, []))
        self.assertEqual(v["sections"][0]["title"], "준비가 끝나면 할 일")
        row = {r["slug"]: r for r in self.status(self.port)["human"]}["wait-pick"]
        self.assertNotIn("decision", row)

    def test_a_start_date_ahead_is_not_their_turn(self):
        v = self.add("play-later", front="not_before: 2099-01-01\n", not_before="2099-01-01")
        self.assertEqual((v["state"]["who"], v["todo"], v["close"]), ("waiting", [], None))
        self.assertEqual(v["sections"][0]["title"], "때가 되면 할 일")
        self.assertEqual(self.post({"task": "play-later", "action": "done"})[0], 409)

    def test_a_workers_task_never_gives_the_person_its_next_action(self):
        v = self.add("auto-none", "auto", summary="- 고침\n- **내가 할 일**: 없습니다. 자동으로 합니다.\n")
        self.assertEqual((v["state"]["who"], v["todo"], len(v["summary"])), ("worker", [], 1))
        self.assertEqual([s["title"] for s in v["sections"]], ["단계"])
        # parked: its card asks, the worker's next_action stays out
        v = self.view(self.REVIEW)
        self.assertEqual((v["state"]["who"], v["todo"]), ("you", []))
        self.assertTrue(v["triage"])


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
        self.assertFalse(self.ok(later=True))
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


def _person_warns(tmp_path: Path, front: str, body: str) -> list[str]:
    """Fields of the WARNs `cli validate` gives a person's task for work that is not theirs."""
    p = tmp_path / "t.md"
    p.write_text(f"---\nstatus: open\n{front}---\n\n# T\n\n{body}\n", encoding="utf-8")
    one = {i for i in task_validate.validate_file(p) if i.field in ("next_action", "body")}
    every = set(task_validate.validate_dir(tmp_path).get("t", []))     # `validate` with no slug
    assert one <= every
    assert all(i.level == task_validate.WARN for i in one)
    return sorted(i.field for i in one)


GLANCE = "## 한눈에\n\n- **내가 할 일**: 한 판 하고 답합니다.\n\n"


@pytest.mark.parametrize("front,body,want", [
    ("worker_mode: manual\nnext_action: 대화형 세션이 베타를 내고 사용자가 답한다\n", GLANCE, ["next_action"]),
    ("worker_mode: manual\n", GLANCE + "- [ ] 서버 재배포 (대화형 세션, 30분)\n- [ ] (사용자) 한 판\n", ["body"]),
    ("worker_mode: manual\n", GLANCE + "- [ ] (agent) build it\n  - [ ] (에이전트) 배포\n", ["body", "body"]),
    ("worker_mode: manual\n", GLANCE + "- [ ] the interactive session deploys it\n", ["body"]),
    ("worker_mode: blocked\non_unblock: manual\n", GLANCE + "- [ ] 배포 (대화형 세션)\n", ["body"]),
    ("worker_mode: manual\n", "## 한눈에\n\n- **내가 할 일**: 지금은 없습니다. 베타가 나오면 합니다.\n", ["body"]),
    ("worker_mode: manual\n", "## At a glance\n\n- **What I have to do**: nothing for now\n", ["body"]),
    # the person's own steps, and work that is already done or not theirs
    ("worker_mode: manual\nnext_action: 한 판 하고 답을 대화형 세션에 말한다\n",
     GLANCE + "- [ ] 엑셀을 내보내 대화 세션에 알려 준다 (사용자, 10분)\n- [ ] 답장 초안을 대화형 세션에서 확인한다\n", []),
    ("worker_mode: manual\nnext_action: 대화형 세션이 물으면 답한다\n",
     GLANCE + "- [ ] 대화형 세션이 만든 초안을 읽는다\n- [ ] tell the interactive session your pick\n", []),
    ("worker_mode: manual\n", GLANCE + "- [x] 서버 재배포 (대화형 세션, 30분)\n", []),
    ("worker_mode: manual\n", "## 한눈에\n\n- **내가 할 일**: 읽고 궁금한 것이 없으면 닫습니다.\n", []),
    ("worker_mode: auto\n", "- [ ] 배포 (agent)\n\n## 한눈에\n\n- **내가 할 일**: 없습니다.\n", []),
    ("worker_mode: blocked\n", "- [ ] 배포 (agent)\n", []),
])
def test_validate_keeps_agent_work_out_of_a_persons_task(tmp_path, front, body, want):
    assert _person_warns(tmp_path, front, body) == want


def test_validate_asks_human_tasks_for_a_plain_summary(tmp_path):
    assert _warns(tmp_path, "manual", "- [ ] x")
    assert _warns(tmp_path, "manual", "## At a glance\n\n<!-- fill in -->\n")
    assert not _warns(tmp_path, "manual", "## At a glance\n\n- a thing")
    assert not _warns(tmp_path, "auto", "- [ ] x")
