"""reconcile_merged isolates each ledger row, like the other reconcile sweeps.

The sweep used to wrap its whole row loop in one `try` ending in a bare
`except Exception: pass`, so a single row raising (gh, todo.db, ledger write)
silently dropped every merged-PR row sorted after it from that tick. These
tests pin the per-row net: the bad row is skipped and named, the rows behind
it still close, and a broken sweep scaffold is logged instead of swallowed.

Ledger.all() returns rows in filename order, so `a-bad` is always visited
before `b-good`.
"""

from __future__ import annotations

import contextlib
import io
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import message as m
from todo_system.orchestrator import stages, tasks
from todo_system.orchestrator.assignment import Assignment, Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import _MERGED_BUT_BLOCKED, Orchestrator
from todo_system.orchestrator.registry import Agent, Registry
from todo_system.orchestrator.tests.test_resume import _HalfMergedLane


class _ReconcileHarness:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ledger = Ledger(self.tmp / "assignments")
        self.sent: list = []
        self.orch = Orchestrator(
            FileMailbox(self.tmp / "agents"),
            Registry([Agent(id="w", kind="ai-local", projects=["*"], repo="~/x")]),
            self.ledger,
            notify=lambda t, level=None: self.sent.append(t))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _row(self, tid: str, state: str = A.AWAITING_HUMAN, blocked_on: str = "") -> None:
        # last_alert_kind left empty on purpose: _record_false_alarm then never
        # writes an episode (it would land outside the tmp vault).
        self.ledger.save(Assignment(task_id=tid, agent_id="w", corr_id=f"c-{tid}",
                                    kind="ai-local", state=state, blocked_on=blocked_on))

    def _sweep(self, merged, **extra):
        """Run reconcile_merged with gh/todo/close all mocked; capture stdout."""
        buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(stages, "gh_pr_merged",
                                                  side_effect=merged))
            stack.enter_context(mock.patch.object(stages, "gh_pr_state",
                                                  return_value=None))
            if "task_status" not in extra:
                stack.enter_context(mock.patch.object(tasks, "task_status",
                                                      return_value="open"))
            for patcher in extra.values():
                stack.enter_context(patcher)
            close = stack.enter_context(
                mock.patch.object(self.orch, "_close_with_evidence"))
            stack.enter_context(contextlib.redirect_stdout(buf))
            out = self.orch.reconcile_merged()
        return out, buf.getvalue(), close


class ReconcileMergedRowIsolationTest(_ReconcileHarness, unittest.TestCase):
    def test_gh_error_on_one_row_still_closes_the_merged_row_behind_it(self):
        self._row("a-bad")
        self._row("b-good")

        def merged(branch, repo=None):
            if branch == "worker/a-bad":
                raise RuntimeError("gh boom")
            return True

        out, printed, close = self._sweep(merged)
        self.assertEqual([a.task_id for a in out], ["b-good"])
        self.assertEqual(self.ledger.load("b-good").state, A.DONE)
        self.assertEqual(self.ledger.load("a-bad").state, A.AWAITING_HUMAN)
        self.assertIn("[orchestrator] reconcile_merged: a-bad skipped: gh boom", printed)
        close.assert_called_once()
        self.assertEqual(close.call_args.args[0].task_id, "b-good")

    def test_todo_db_error_on_one_row_still_closes_the_merged_row_behind_it(self):
        self._row("a-bad")
        self._row("b-good")

        def merged(branch, repo=None):
            return None if branch == "worker/a-bad" else True

        locked = mock.patch.object(
            tasks, "task_status",
            side_effect=sqlite3.OperationalError("database is locked"))
        out, printed, _ = self._sweep(merged, task_status=locked)
        self.assertEqual([a.task_id for a in out], ["b-good"])
        self.assertEqual(self.ledger.load("b-good").state, A.DONE)
        self.assertIn("reconcile_merged: a-bad skipped: database is locked", printed)

    def test_ledger_write_error_on_one_row_still_closes_the_merged_row_behind_it(self):
        self._row("a-bad")
        self._row("b-good")
        orig = self.ledger.save

        def save(a):
            if a.task_id == "a-bad":
                raise OSError("disk full")
            return orig(a)

        failing = mock.patch.object(self.ledger, "save", side_effect=save)
        out, printed, _ = self._sweep(lambda branch, repo=None: True, save=failing)
        self.assertEqual([a.task_id for a in out], ["b-good"])
        self.assertEqual(self.ledger.load("b-good").state, A.DONE)
        self.assertIn("reconcile_merged: a-bad skipped: disk full", printed)

    def test_broken_sweep_scaffold_is_logged_not_swallowed(self):
        broken = mock.patch.object(self.ledger, "all",
                                   side_effect=OSError("ledger gone"))
        out, printed, _ = self._sweep(lambda branch, repo=None: True, all=broken)
        self.assertEqual(out, [])                     # never raises into tick()
        self.assertIn("reconcile_merged: sweep aborted: ledger gone", printed)

    def test_clean_merged_rows_all_close_with_no_skip_lines(self):
        self._row("a-bad")
        self._row("b-good")
        out, printed, close = self._sweep(lambda branch, repo=None: True)
        self.assertEqual(sorted(a.task_id for a in out), ["a-bad", "b-good"])
        self.assertEqual(self.ledger.load("a-bad").state, A.DONE)
        self.assertEqual(self.ledger.load("b-good").state, A.DONE)
        self.assertEqual(close.call_count, 2)
        self.assertNotIn("skipped:", printed)


class ReconcileMergedClosedSpellingTest(_ReconcileHarness, unittest.TestCase):
    """Both "todo already closed" checks accept every closed spelling.

    tasks.task_status only lowercases the md value, so `status: canceled` (one
    l) arrives as written. Both checks used to look for ("done", "cancelled")
    only, leaving a canceled row parked forever (no-PR branch) or re-parked as
    merged-but-blocked (blocked_on branch) — unlike _retry, which already accepts
    all three.
    """

    _CLOSED = ("done", "cancelled", "canceled")

    def _closed(self, close, tid):
        return [c for c in close.call_args_list if c.args[0].task_id == tid]

    def test_no_pr_row_with_closed_todo_closes_for_every_spelling(self):
        for status in self._CLOSED:
            for state in (A.AWAITING_HUMAN, A.FAILED):
                with self.subTest(status=status, state=state):
                    tid = f"nopr-{status}-{state}"
                    self._row(tid, state=state)
                    out, _, close = self._sweep(
                        lambda branch, repo=None: None,
                        task_status=mock.patch.object(tasks, "task_status",
                                                      return_value=status))
                    row = self.ledger.load(tid)
                    self.assertEqual(row.state, A.DONE)
                    self.assertIn("no PR of its own", row.last_note)
                    self.assertEqual([a.task_id for a in out], [tid])
                    self.assertEqual(len(self._closed(close, tid)), 1)

    def test_merged_blocked_row_with_closed_todo_closes_for_every_spelling(self):
        for status in self._CLOSED:
            for state in (A.AWAITING_HUMAN, A.FAILED):
                with self.subTest(status=status, state=state):
                    tid = f"blocked-{status}-{state}"
                    self._row(tid, state=state, blocked_on="human step")
                    out, _, close = self._sweep(
                        lambda branch, repo=None: True,
                        task_status=mock.patch.object(tasks, "task_status",
                                                      return_value=status))
                    row = self.ledger.load(tid)
                    self.assertEqual(row.state, A.DONE)
                    self.assertIn("blocked_on step was finished by a human",
                                  row.last_note)
                    self.assertFalse(any(h.get("type") == _MERGED_BUT_BLOCKED
                                         for h in row.history))
                    self.assertEqual([a.task_id for a in out], [tid])
                    self.assertEqual(len(self._closed(close, tid)), 1)

    def test_open_todo_still_parks_both_branches(self):
        self._row("a-nopr", state=A.FAILED)
        self._row("b-blocked", state=A.FAILED, blocked_on="human step")

        def merged(branch, repo=None):
            return True if branch == "worker/b-blocked" else None

        out, _, close = self._sweep(merged)          # task_status → "open"
        self.assertEqual(out, [])
        close.assert_not_called()
        self.assertEqual(self.ledger.load("a-nopr").state, A.FAILED)
        blocked = self.ledger.load("b-blocked")
        self.assertEqual(blocked.state, A.AWAITING_HUMAN)
        self.assertTrue(any(h.get("type") == _MERGED_BUT_BLOCKED
                            for h in blocked.history))


class ParkedOverAnOlderPrTest(_HalfMergedLane):
    """The runner parked a re-run because the branch's merged PR was an earlier
    run's. Nobody resumed or rejected the task, so the row has no restart record;
    the sweep must not close it on the PR the runner had just ruled out."""

    OLD = "2026-12-24T01:00:00Z"            # when the earlier run's PR merged

    def _collect_result(self, **payload):
        """A re-run of `t` ends the way the runner reports it, and one tick reads it."""
        self._start()
        self.merged, self.merged_at = True, self.OLD
        self.mb.send(m.Envelope(
            to=m.ORCHESTRATOR, type=m.RESULT, frm="w", task_id="t",
            corr_id=self.ledger.load("t").corr_id,
            payload={"summary": "staged pipeline complete (3 stages) — needs review",
                     "branch": "worker/t", "review_required": True, **payload}))
        return self._tick()

    def _park(self):
        self._collect_result(older_pr_merged_at=self.OLD)

    # -- the reproduction ------------------------------------------------------
    def test_the_old_pr_does_not_close_it_however_many_ticks_run(self):
        with mock.patch.object(self.orch, "_notify_routed",
                               wraps=self.orch._notify_routed) as alerts:
            self._park()
            self._assert_still_open()
            row, sent = self.ledger.load("t"), alerts.call_count
            self.assertEqual(row.state, A.AWAITING_HUMAN)
            for _ in range(3):
                self.assertEqual(self._tick()["reconciled"], [])
                self._assert_still_open()
            self.assertEqual(self.ledger.load("t"), row)    # no new record of any kind
            self.assertEqual(alerts.call_count, sent)

    def test_a_failed_reply_with_the_mark_stays_open_through_its_retry(self):
        """A run whose report declares a failure carries the mark on a FAIL. The
        retry's own replies have none, and neither does the next row."""
        self._start()
        self.merged, self.merged_at = True, self.OLD

        def reply(kind, **payload):
            self.mb.send(m.Envelope(to=m.ORCHESTRATOR, type=kind, frm="w", task_id="t",
                                    corr_id=self.ledger.load("t").corr_id,
                                    payload={"reason": "report declared the run failed",
                                             **payload}))
            return self._tick()

        reply(m.FAIL, older_pr_merged_at=self.OLD)
        while self.ledger.load("t").state != A.FAILED:
            reply(m.ACCEPT)
            reply(m.FAIL)
            self._assert_still_open()
        self._age_row(7)
        self.assertEqual(len(self._tick()["dispatched"]), 1)    # a new row
        reply(m.FAIL)
        while self.ledger.load("t").state != A.FAILED:
            reply(m.FAIL)
        self._assert_still_open()

    # -- what still closes it --------------------------------------------------
    def test_only_a_pr_merged_later_closes_it(self):
        for merged_at, closes in ((self.OLD, False),
                                  ("2026-12-24T10:00:00+09:00", False),   # the same instant
                                  ("2026-12-24T09:59:59+09:00", False),
                                  ("2026-12-24T10:00:01+09:00", True),
                                  ("2026-12-24T01:00:01Z", True)):
            with self.subTest(merged_at=merged_at):
                self.setUp()
                self._park()
                self.merged_at = merged_at
                out = self._tick()
                self.assertEqual([a.task_id for a in out["reconciled"]],
                                 ["t"] if closes else [])
                self.assertEqual(tasks.task_status("t"), "done" if closes else "open")
                self.assertEqual(self._unblocked(), [("next", "auto")] if closes else [])

    def test_a_task_a_person_closed_ends(self):
        self._park()
        self._edit("t", status="done")
        self.assertEqual(self._sweep()[0], ["t"])
        self.assertEqual(self.ledger.load("t").state, A.DONE)

    def test_the_later_of_the_old_merge_and_a_resume_counts(self):
        for resumed_ts, merged_at, closes in (
                ("2026-12-24T12:00:00+09:00", "2026-12-24T02:00:00Z", False),
                ("2026-12-24T12:00:00+09:00", "2026-12-24T03:00:01Z", True),
                ("2026-12-23T12:00:00+09:00", "2026-12-24T00:30:00Z", False),
                ("2026-12-23T12:00:00+09:00", "2026-12-24T01:00:01Z", True)):
            with self.subTest(resumed_ts=resumed_ts, merged_at=merged_at):
                self.setUp()
                self._park()
                row = self.ledger.load("t")
                row.history.append({"ts": resumed_ts, "type": A.RESUMED_SCHEDULED})
                self.ledger.save(row)
                self.merged_at = merged_at
                self.assertEqual(self._sweep()[0], ["t"] if closes else [])

    # -- when a time cannot be read --------------------------------------------
    def test_an_unknown_merge_time_waits_for_the_next_tick(self):
        self._park()
        for unknown in (None, "not a time"):
            self.merged_at = unknown
            self.assertEqual(self._sweep()[0], [])
            self._assert_still_open()
        self.merged_at = "2026-12-24T02:00:00Z"
        self.assertEqual(self._sweep()[0], ["t"])

    def test_an_unreadable_mark_never_counts_as_no_mark(self):
        self._collect_result(older_pr_merged_at="not a time")
        self._assert_still_open()

    # -- what the mark leaves alone --------------------------------------------
    def test_a_result_without_the_mark_closes_as_before(self):
        """Also what a runner older than the mark sends."""
        for extra in ({}, {"older_pr_merged_at": None}, {"older_pr_merged_at": ""}):
            with self.subTest(extra=extra):
                self.setUp()
                with mock.patch.object(stages, "gh_pr_merged_at") as spare:
                    spare.side_effect = AssertionError("an extra gh call")
                    out = self._collect_result(**extra)
                self.assertEqual([a.task_id for a in out["reconciled"]], ["t"])
                self.assertEqual(tasks.task_status("t"), "done")

    def test_an_unmarked_row_costs_no_merge_time_lookup(self):
        self._row(A.AWAITING_HUMAN)
        self.assertEqual(self._sweep(), (["t"], 0))


if __name__ == "__main__":
    unittest.main()
