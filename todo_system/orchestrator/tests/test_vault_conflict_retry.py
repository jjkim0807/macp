"""A vault PR parked on a conflict that is only the vault sync's is retried by the
engine, not put in front of a person (Decisions/2026-11-20-human-gate-irreversible-only).

2026-11-28 compute-cost-review-20261128: the vault push stall left a delegate PR
CONFLICTING, the rebuild gave up, and the card asked the user to decide something
there was nothing to decide about. These pin:

* the park stamps `vault-conflict-retry` and sends no alert when every conflicting
  file is engine state or another task's md (_notify_review);
* the tick sweep (reconcile_vault_conflicts) retries the rebuild + merge at most
  once per RETRY_SPACING_S, RETRY_MAX times, and hands the row to a person with one
  alert when the conflict turns out to be the run's own or the retries run out;
* rebuild_and_merge(remote_tip=True) — the retry's mode, run in the LIVE vault —
  merges once main has caught up and never moves the live checkout.
"""
from __future__ import annotations

import datetime as dt
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import message as m
from todo_system.orchestrator import tasks
from todo_system.orchestrator import vault_pr_rebuild as vpr
from todo_system.orchestrator.assignment import Assignment, Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import (
    ALERT_REVIEW_PR, ALERT_VAULT_CONFLICT_RETRY, Orchestrator)
from todo_system.orchestrator.registry import Agent, Registry
from todo_system.orchestrator.tests.test_vault_pr_rebuild import (
    BRANCH, _git, _GitHubMerge, _rc, _VaultRepo)

PR = "https://github.com/example/vault/pull/441"
PARKED = "2026-11-28T12:00:00+09:00"
PARKED_EPOCH = dt.datetime.fromisoformat(PARKED).timestamp()
ENGINE_ONLY = ["Worker/assignments/q.json", "Memory/index.md", "Todo/items/other-task.md"]
OWN_WORK = ["Worker/assignments/q.json", "Notes/work.md"]


def _note(files) -> str:
    return vpr.park_note(PR, vpr.CONFLICT_NOTE_PREFIX + ", ".join(files))


class ParseAndEligibilityTest(unittest.TestCase):
    def test_park_note_round_trip(self):
        p = vpr.parse_park_note(_note(OWN_WORK))
        self.assertEqual((p["target"], p["complete"], p["conflict_files"]), (PR, True, OWN_WORK))
        self.assertIsNone(vpr.parse_park_note("staged pipeline complete"))
        self.assertEqual(vpr.parse_park_note(vpr.park_note(PR, "no permission"))["conflict_files"],
                         [])

    def test_which_files_are_not_the_runs_own(self):
        for p in ("Worker/agents/orchestrator/inbox/01M8.json", "Worker/assignments/x.json",
                  "Memory/index.md", "Memory/episodes/2026-11-28-x.md",
                  "Memory/playbooks/mindchat.md", "Memory/sessions/2026-11-28-p.md",
                  "Todo/items/someone-else.md"):
            self.assertTrue(vpr.not_the_runs_own(p, "t"), p)
        for p in ("Todo/items/t.md", "Notes/work.md", "Decisions/x.md", "Memory/entities/a.md",
                  "CLAUDE.md", ""):
            self.assertFalse(vpr.not_the_runs_own(p, "t"), p)

    def test_eligibility(self):
        self.assertTrue(vpr.retry_eligible(_note(ENGINE_ONLY), "t", None))
        self.assertFalse(vpr.retry_eligible(_note(ENGINE_ONLY), "t", "https://github.com/o/r.git"))
        self.assertFalse(vpr.retry_eligible(_note(OWN_WORK), "t", None))
        self.assertFalse(vpr.retry_eligible(vpr.park_note(PR, "no permission"), "t", None))
        clipped = _note([f"Worker/agents/orchestrator/inbox/{i:026d}.json" for i in range(6)])
        self.assertFalse(clipped.endswith(")"))
        self.assertFalse(vpr.retry_eligible(clipped, "t", None))


class _OrchCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / ".git").mkdir()                       # the sweep only runs in a repo
        self.ledger = Ledger(self.tmp / "Worker" / "assignments")
        self.alerts: list = []
        self.orch = Orchestrator(FileMailbox(self.tmp / "Worker" / "agents"),
                                 Registry([Agent(id="w", kind="ai-local", projects=["*"],
                                                 repo="~/x")]),
                                 self.ledger, notify=lambda *a, **k: self.alerts.append(a))
        p = mock.patch.object(tasks, "task_status", return_value="open")
        p.start()
        self.addCleanup(p.stop)

    def park(self, files=ENGINE_ONLY, *, alert=ALERT_VAULT_CONFLICT_RETRY, retries=0,
             **payload) -> Assignment:
        a = Assignment(task_id="t", agent_id="w", corr_id="C1", state=A.AWAITING_HUMAN,
                       kind="ai-local", payload={"branch": "worker/t", **payload})
        a.last_note = _note(files)
        a.last_alert_kind = alert
        a.updated_ts = PARKED
        a.history = [{"ts": PARKED, "type": "RESULT", "from": "w"}] + [
            {"ts": PARKED, "type": vpr.RETRY_HISTORY_TYPE, "from": "orchestrator"}
        ] * retries
        self.ledger.save(a)
        return a

    def sweep(self, rebuild, *, after_s: float = 3600):
        return self.orch.reconcile_vault_conflicts(PARKED_EPOCH + after_s, rebuild=rebuild)


class NotifyReviewTest(_OrchCase):
    def msg(self):
        return m.Envelope(to="orchestrator", type=m.RESULT, task_id="t",
                          payload={"pr_url": PR, "review_required": True})

    def test_sync_only_conflict_parks_without_an_alert(self):
        a = self.park(alert="")
        self.orch._notify_review(a, self.msg())
        self.assertEqual(a.last_alert_kind, ALERT_VAULT_CONFLICT_RETRY)
        self.assertEqual(self.alerts, [])

    def test_a_conflict_in_the_runs_own_work_alerts_as_before(self):
        a = self.park(OWN_WORK, alert="")
        self.orch._notify_review(a, self.msg())
        self.assertEqual(a.last_alert_kind, ALERT_REVIEW_PR)
        self.assertEqual(len(self.alerts), 1)

    def test_an_external_repo_alerts_as_before(self):
        a = self.park(alert="", repo="https://github.com/o/r.git")
        self.orch._notify_review(a, self.msg())
        self.assertEqual(a.last_alert_kind, ALERT_REVIEW_PR)


class ReconcileVaultConflictsTest(_OrchCase):
    def test_retry_merges_and_leaves_the_close_to_reconcile_merged(self):
        self.park()
        rebuild = mock.Mock(return_value={"merged": True, "rebuilt": True,
                                          "conflict_files": [], "note": "재배치 후 머지"})
        self.assertEqual(self.sweep(rebuild), ["t"])
        args, kw = rebuild.call_args
        self.assertEqual((args[0], args[1], kw["remote_tip"]), (self.tmp, "worker/t", True))
        a = self.ledger.load("t")
        self.assertEqual(a.state, A.AWAITING_HUMAN)       # reconcile_merged closes it
        self.assertIn("머지됨", a.last_note)
        self.assertEqual([h["type"] for h in a.history].count(vpr.RETRY_HISTORY_TYPE), 1)
        self.assertEqual(self.alerts, [])

    def test_waits_out_the_spacing_and_adopts_an_old_review_pr_park(self):
        self.park(alert=ALERT_REVIEW_PR)
        rebuild = mock.Mock()
        self.assertEqual(self.sweep(rebuild, after_s=60), [])
        rebuild.assert_not_called()
        self.assertEqual(self.ledger.load("t").last_alert_kind, ALERT_VAULT_CONFLICT_RETRY)

    def test_still_sync_only_keeps_waiting_quietly(self):
        self.park()
        rebuild = mock.Mock(return_value={"merged": False, "conflict_files": ENGINE_ONLY[:1],
                                          "note": vpr.CONFLICT_NOTE_PREFIX + ENGINE_ONLY[0]})
        self.assertEqual(self.sweep(rebuild), [])
        a = self.ledger.load("t")
        self.assertEqual(a.last_alert_kind, ALERT_VAULT_CONFLICT_RETRY)
        self.assertEqual(vpr.parse_park_note(a.last_note)["conflict_files"], ENGINE_ONLY[:1])
        self.assertEqual(self.alerts, [])
        # the next tick within the spacing does not retry again
        self.assertEqual(self.orch.reconcile_vault_conflicts(
            PARKED_EPOCH + 3600, rebuild=rebuild), [])

    def test_a_conflict_in_the_runs_own_work_goes_to_a_person_once(self):
        self.park()
        rebuild = mock.Mock(return_value={"merged": False, "conflict_files": OWN_WORK,
                                          "note": vpr.CONFLICT_NOTE_PREFIX + ", ".join(OWN_WORK)})
        self.sweep(rebuild)
        a = self.ledger.load("t")
        self.assertEqual(a.last_alert_kind, ALERT_REVIEW_PR)
        self.assertEqual(len(self.alerts), 1)
        self.sweep(rebuild, after_s=99999)                 # no longer eligible: left alone
        self.assertEqual(rebuild.call_count, 1)
        self.assertEqual(len(self.alerts), 1)

    def test_retries_run_out_then_a_person_is_told(self):
        self.park(retries=vpr.RETRY_MAX - 1)
        rebuild = mock.Mock(return_value={"merged": False, "conflict_files": ENGINE_ONLY,
                                          "note": vpr.CONFLICT_NOTE_PREFIX + ", ".join(ENGINE_ONLY)})
        self.sweep(rebuild)
        self.assertEqual(self.ledger.load("t").last_alert_kind, ALERT_REVIEW_PR)
        self.assertEqual(len(self.alerts), 1)
        self.sweep(rebuild, after_s=99999)
        self.assertEqual(rebuild.call_count, 1)

    def test_a_git_failure_keeps_the_file_list(self):
        self.park()
        rebuild = mock.Mock(return_value={"merged": False, "conflict_files": [],
                                          "note": "fetch origin main failed: offline"})
        self.sweep(rebuild)
        a = self.ledger.load("t")
        self.assertEqual(vpr.parse_park_note(a.last_note)["conflict_files"], ENGINE_ONLY)
        self.assertEqual(a.last_alert_kind, ALERT_VAULT_CONFLICT_RETRY)

    def test_rows_it_never_touches(self):
        rebuild = mock.Mock()
        self.park(repo="https://github.com/o/r.git")
        self.sweep(rebuild)
        self.park(OWN_WORK)
        self.sweep(rebuild)
        a = self.park()
        a.state = A.FAILED
        self.ledger.save(a)
        self.sweep(rebuild)
        self.park()
        with mock.patch.object(tasks, "task_status", return_value="done"):
            self.sweep(rebuild)
        rebuild.assert_not_called()

    def test_a_raising_rebuild_never_reaches_the_tick(self):
        self.park()
        self.assertEqual(self.sweep(mock.Mock(side_effect=RuntimeError("boom"))), [])


class RemoteTipRetryTest(unittest.TestCase):
    """Real git: the push stall that made the 11-28 conflict, then its healing.

    The vault's local main carries a sync commit origin never got; the run's own
    commit edits the same engine file on top of it. Replayed onto origin/main the
    rebuild conflicts on that file only. Once the stall heals (local main reaches
    origin) the same retry, run in the live vault on main, merges."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.r = _VaultRepo(self.tmp)
        v = self.r.vault
        self.r.write(v, "Worker/assignments/q.json", '{"state": "running"}\n')
        self.r.commit(v, "chore: sync vault state (1 files)")      # never pushed: the stall
        _git(v, "checkout", "-q", "-b", BRANCH)
        self.r.write(v, "Worker/assignments/q.json", '{"state": "done"}\n')
        self.r.write(v, "Notes/work.md", "work\n")
        self.r.commit(v, "chore(worker): t phase 1 — work + rescued ledger")
        _git(v, "push", "-q", "origin", BRANCH)
        _git(v, "checkout", "-q", "main")                         # the live vault, on main
        self.main_before = _git(v, "rev-parse", "main")

    def test_conflicts_on_the_engine_file_until_the_stall_heals_then_merges(self):
        gh = _GitHubMerge(self.r)
        first = vpr.rebuild_and_merge(self.r.vault, BRANCH, merge=gh, sleep=lambda _: None,
                                      remote_tip=True)
        self.assertFalse(first["merged"])
        self.assertEqual(first["conflict_files"], ["Worker/assignments/q.json"])
        self.assertTrue(vpr.retry_eligible(vpr.park_note(PR, first["note"]), "t", None))
        _git(self.r.vault, "push", "-q", "origin", "main")        # the stall heals
        second = vpr.rebuild_and_merge(self.r.vault, BRANCH, merge=gh, sleep=lambda _: None,
                                       remote_tip=True)
        self.assertTrue(second["merged"], second["note"])
        # the live checkout never moved: still on main, main where it was, clean
        self.assertEqual(_git(self.r.vault, "branch", "--show-current"), "main")
        self.assertEqual(_git(self.r.vault, "rev-parse", "main"), self.main_before)
        self.assertEqual(_git(self.r.vault, "status", "--porcelain"), "")

    def test_a_second_retry_builds_on_the_graft_the_first_one_pushed(self):
        # retry 1 rebuilt and pushed, but GitHub had not recomputed mergeability yet;
        # the local branch never saw that graft, so retry 2 must start from origin's
        _git(self.r.vault, "push", "-q", "origin", "main")        # the stall heals
        local_before = _git(self.r.vault, "rev-parse", BRANCH)
        unknown = {"merged": False, "note": "not mergeable yet (UNKNOWN)"}
        first = vpr.rebuild_and_merge(self.r.vault, BRANCH, merge=lambda *a, **k: unknown,
                                      sleep=lambda _: None, remote_tip=True)
        self.assertTrue(first["rebuilt"], first["note"])
        self.assertFalse(first["merged"])
        pushed = _git(self.r.vault, "rev-parse", f"origin/{BRANCH}")
        self.assertNotEqual(pushed, local_before)
        self.assertEqual(_git(self.r.vault, "rev-parse", BRANCH), local_before)   # not moved
        second = vpr.rebuild_and_merge(self.r.vault, BRANCH, merge=_GitHubMerge(self.r),
                                       sleep=lambda _: None, remote_tip=True)
        self.assertTrue(second["merged"], second["note"])
        self.assertEqual(_rc(self.r.vault, "merge-base", "--is-ancestor", pushed,
                             f"origin/{BRANCH}"), 0)                # a fast-forward again


if __name__ == "__main__":
    unittest.main()
