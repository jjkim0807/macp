"""Two same-repo tasks whose declared `touches` overlap never run at the same
time, whichever side is remote. The clones are separate, the merge is not: on
2026-12-23 one run on the dispatching host and one on a remote both claimed the
same schema version, and the second PR conflicted in eight files.

Every case drives the real `Orchestrator.tick()` and compares it with the queue
view (`queue_snapshot`, what the dashboard shows).
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system import i18n
from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import message as m
from todo_system.orchestrator import repos
from todo_system.orchestrator.assignment import Assignment, Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import Orchestrator, Task
from todo_system.orchestrator.registry import Agent, Registry
from todo_system.orchestrator.tests.test_heavy_routing import _iso_ago, _tick

HQ = "worker-default"
REMOTE = "remote-a"
REMOTE2 = "remote-b"
REPO = "https://example.invalid/acme/app.git"
OTHER = "https://example.invalid/acme/other.git"
SCHEMA = ["data/Schema.kt", "data/Backup.kt"]


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.uri = f"file://{self.tmp / 'agents'}"
        self.mb = FileMailbox(self.tmp / "agents")
        self.ledger = Ledger(self.tmp / "assignments")
        self.orch = self.make()
        self.clone = self.tmp / "clone"          # no gradlew: heavy only when asked
        self.clone.mkdir()
        for p in (mock.patch.object(repos, "local_path", return_value=self.clone),
                  mock.patch.object(Orchestrator, "_job_state", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        self.online(REMOTE, REMOTE2)

    def make(self, **kw) -> Orchestrator:
        # HQ has room for several runs, so only the gate under test can hold a task.
        reg = Registry([
            Agent(id=HQ, kind="ai-local", projects=["*"], concurrency=4,
                  capabilities=["general"], mailbox=self.uri),
            *(Agent(id=r, kind="ai-remote", projects=[], concurrency=1,
                    capabilities=["general", "heavy"], mailbox=self.uri)
              for r in (REMOTE, REMOTE2)),
        ])
        return Orchestrator(self.mb, reg, self.ledger, notify=lambda *a, **k: None,
                            default_uri=self.uri, **kw)

    def online(self, *agents: str) -> None:
        p = self.tmp / "_state" / "agent_seen.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({a: _iso_ago(60) for a in agents}), encoding="utf-8")

    def running(self, slug: str, agent: str, repo: str = REPO, **payload) -> None:
        self.ledger.save(Assignment(
            task_id=slug, agent_id=agent, corr_id=f"c-{slug}", state=A.IN_PROGRESS,
            kind="ai-local" if agent == HQ else "ai-remote",
            payload={"repo": repo, **payload}))

    def finish(self, slug: str) -> None:
        row = self.ledger.load(slug)
        row.state = A.DONE
        self.ledger.save(row)

    def task(self, slug: str, **extra) -> Task:
        return Task(slug, {"summary": slug, "branch": f"worker/{slug}", "repo": REPO, **extra})

    def sent(self, agent: str) -> list[str]:
        return [e.task_id for e in self.mb.receive(agent) if e.type == m.TASK_ASSIGN]

    def view(self, *ts: Task) -> dict:
        return {r["slug"]: r for r in self.orch.queue_snapshot(list(ts))}

    def tick(self, *ts: Task) -> tuple[list[str], str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = _tick(self.orch, list(ts))
        return [a.task_id for a in res["dispatched"]], out.getvalue()


class OverlapAcrossHostsTest(_Base):
    def assert_held_until_done(self, t: Task, holder: str, then_agent: str) -> None:
        """Held for overlap — same verdict in the queue view and the tick — and
        sent to `then_agent` once the holder is done."""
        row = self.view(t)[t.slug]
        self.assertEqual((row["wait"], row["holder"]), ("checkout_busy", holder))
        self.assertIn(i18n.t("hold.overlap"), row["wait_text"])
        dispatched, log = self.tick(t)
        self.assertEqual(dispatched, [])
        self.assertIn(i18n.t("hold.overlap"), log)
        self.assertIsNone(self.ledger.load(t.slug))
        for agent in (HQ, REMOTE, REMOTE2):
            self.assertNotIn(t.slug, self.sent(agent))
        self.finish(holder)
        self.assertEqual(self.view(t)[t.slug]["wait"], "next_tick")
        self.assertEqual(self.tick(t)[0], [t.slug])
        self.assertEqual(self.ledger.load(t.slug).agent_id, then_agent)

    def test_local_run_holds_a_remote_bound_task(self):
        self.running("on-hq", HQ, touches=SCHEMA)
        self.assert_held_until_done(
            self.task("next", heavy=True, touches=["data/**"]), "on-hq", REMOTE)

    def test_remote_run_holds_a_local_task(self):
        self.running("on-remote", REMOTE, touches=SCHEMA)
        self.assert_held_until_done(
            self.task("next", touches=["data/Schema.kt"]), "on-remote", HQ)

    def test_remote_run_holds_a_task_bound_for_another_remote(self):
        self.running("on-remote", REMOTE, touches=SCHEMA)
        self.assert_held_until_done(
            self.task("next", heavy=True, touches=["data/Backup.kt"]), "on-remote", REMOTE)

    def test_overlapping_pairs_in_one_tick_send_only_the_first(self):
        first = self.task("first", heavy=True, touches=SCHEMA)
        for second in (self.task("second", heavy=True, touches=SCHEMA),
                       self.task("second", touches=SCHEMA)):
            with self.subTest(heavy=second.payload.get("heavy")):
                view = self.view(first, second)
                self.assertEqual(view["first"]["wait"], "next_tick")
                self.assertEqual((view["second"]["wait"], view["second"]["holder"]),
                                 ("checkout_busy", "first"))
        self.assertEqual(self.tick(first, second)[0], ["first"])
        self.assertEqual(self.ledger.load("first").agent_id, REMOTE)

    def test_local_first_then_remote_bound_in_one_tick(self):
        first = self.task("first", touches=SCHEMA)
        second = self.task("second", heavy=True, touches=SCHEMA)
        self.assertEqual(self.view(first, second)["second"]["wait"], "checkout_busy")
        self.assertEqual(self.tick(first, second)[0], ["first"])
        self.assertEqual(self.ledger.load("first").agent_id, HQ)

    def test_a_deferred_row_says_overlap_in_its_note(self):
        self.running("on-remote", REMOTE, touches=SCHEMA)
        self.ledger.save(Assignment(task_id="next", agent_id=HQ, corr_id="c", state=A.FAILED,
                                    kind="ai-local", checkout_busy=True, last_note="old",
                                    payload={"repo": REPO, "touches": SCHEMA}))
        self.tick(self.task("next", touches=SCHEMA))
        note = self.ledger.load("next").last_note
        self.assertIn("`on-remote`", note)
        self.assertIn(i18n.t("hold.overlap"), note)

    def test_overlap_in_another_repo_holds_nothing(self):
        self.running("on-remote", REMOTE, repo=OTHER, touches=SCHEMA)
        self.assertEqual(self.tick(self.task("next", touches=SCHEMA))[0], ["next"])


class NoDeclaredOverlapGoesOutTest(_Base):
    """Without an overlap both sides declared, a pair with a remote in it goes
    out as before, and a remote run counts toward no cap of this host."""

    PAIRS = (
        ("disjoint", {"touches": SCHEMA}, {"touches": ["ui/Screen.kt"]}),
        ("running has none", {}, {"touches": SCHEMA}),
        ("next has none", {"touches": SCHEMA}, {}),
        ("neither", {}, {}),
        ("depends_on only", {"touches": SCHEMA},
         {"touches": ["ui/Screen.kt"], "depends_on": ["busy"]}),
    )

    def test_every_direction(self):
        for name, held, mine in self.PAIRS:
            for running_on, heavy, goes_to in ((HQ, True, REMOTE), (REMOTE, False, HQ),
                                               (REMOTE, True, REMOTE2)):
                with self.subTest(pair=name, running_on=running_on, goes_to=goes_to):
                    self.running("busy", running_on, **held)
                    slug = f"t{len(self.ledger.all())}"
                    t = self.task(slug, **mine, **({"heavy": True} if heavy else {}))
                    self.assertEqual(self.view(t)[slug]["wait"], "next_tick")
                    self.assertEqual(self.tick(t)[0], [slug])
                    self.assertEqual(self.ledger.load(slug).agent_id, goes_to)
                    self.finish(slug)

    def test_remote_runs_do_not_fill_the_per_repo_cap(self):
        self.orch = self.make(max_parallel_per_repo=1)
        self.running("r1", REMOTE, touches=["a/**"])
        self.running("r2", REMOTE2, touches=["b/**"])
        t = self.task("next", touches=["c/**"])
        self.assertEqual(self.view(t)["next"]["wait"], "next_tick")
        self.assertEqual(self.tick(t)[0], ["next"])
        # ... while a run on this host still does.
        t2 = self.task("after", touches=["d/**"])
        self.assertEqual(self.tick(t2)[0], [])
        self.assertIn(i18n.t("hold.cap", cap=1), self.view(t2)["after"]["wait_text"])

    def test_remote_runs_do_not_fill_the_gradle_cap(self):
        self.orch = self.make(max_parallel_gradle_builds=1)
        with mock.patch.object(self.orch, "_is_gradle_checkout", return_value=True):
            self.running("r1", REMOTE, touches=["a/**"])
            t = self.task("next", touches=["c/**"])
            self.assertEqual(self.view(t)["next"]["wait"], "next_tick")
            self.assertEqual(self.tick(t)[0], ["next"])
            t2 = self.task("after", touches=["d/**"])
            self.assertEqual(self.view(t2)["after"]["wait"], "gradle_cap")
            self.assertEqual(self.tick(t2)[0], [])


if __name__ == "__main__":
    unittest.main()
