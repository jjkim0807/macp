"""A sub-task an automatic split wrote stays on the dispatching host: it points at
the parent's plan under `Worker/runs/`, which is not in git, so a remote runner
cannot read it (2026-12-23: one parked twice on a remote, another redesigned from
scratch what the plan had already decided).

From the split's own generator, through the real loader, to `Orchestrator.tick()`.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from todo_system.orchestrator import repos, rescope, tasks
from todo_system.orchestrator.orchestrator import Task
from todo_system.orchestrator.tests.test_remote_overlap import (
    HQ, OTHER, REMOTE, REMOTE2, REPO, _Base,
)
from todo_system.tests.test_orchestrator_tasks import _make_db, _row

TEMPLATES = Path(__file__).resolve().parents[3] / "vault-template" / "Todo" / "templates"


class SplitChildStaysHomeTest(_Base):
    """From the split's own generator, through the real loader, to the tick."""

    def child(self, **parent_fm) -> Task:
        items = self.tmp / "items"
        plan = {"subtasks": [
            {"slug": f"parent-{i}", "title": f"part {i}", "outcome": f"part {i} is merged",
             "acceptance_criteria": ["tests pass"]} for i in (1, 2)]}
        paths = rescope.generate_subtasks(
            plan, parent_slug="parent",
            parent_fm={"repo": REPO, "auto_merge": True, **parent_fm},
            items_dir=items, templates_dir=TEMPLATES, run_ref="Worker/runs/r/run.log")
        self.assertEqual(len(paths), 2)
        for p in paths:
            fm = repos.frontmatter_with_error(str(p))[0]
            self.assertIs(tasks._fm_bool(fm.get("local_only")), True, p)
        [t] = tasks.load_dispatchable(_make_db(self.tmp, [_row("parent-1", str(paths[0]))]))
        return t

    def fill_hq(self) -> None:
        for i in range(4):
            self.running(f"hq-{i}", HQ, repo=OTHER)

    def test_child_of_a_gradle_repo_is_not_routed_as_heavy(self):
        (self.clone / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
        child = self.child()
        hand_written = self.task("by-hand")
        self.assertEqual(self.tick(child)[0], ["parent-1"])
        row = self.ledger.load("parent-1")
        self.assertEqual((row.agent_id, row.fallback_agent), (HQ, ""))
        self.assertEqual(self.sent(REMOTE), [])
        # The same repo's hand-written task still goes to the heavy remote.
        self.assertEqual(self.tick(hand_written)[0], ["by-hand"])
        self.assertEqual(self.ledger.load("by-hand").agent_id, REMOTE)

    def test_child_waits_for_a_full_hq_instead_of_leaving(self):
        self.fill_hq()
        child = self.child()
        for gradle in (False, True):          # overflow, then heavy routing
            with self.subTest(gradle=gradle):
                if gradle:
                    (self.clone / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
                self.assertEqual(self.tick(child)[0], [])
                self.assertEqual(self.view(child)["parent-1"]["wait"], "no_slot")
                self.assertEqual(self.sent(REMOTE) + self.sent(REMOTE2), [])
        self.assertEqual(self.tick(self.task("by-hand"))[0], ["by-hand"])
        self.assertEqual(self.ledger.load("by-hand").agent_id, REMOTE)


if __name__ == "__main__":
    unittest.main()
