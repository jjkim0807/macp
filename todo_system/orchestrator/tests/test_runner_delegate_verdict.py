"""A delegate run that says it failed must not close its task.

worker-delegate.md tells the agent to write `status: fail` when it could not
finish. The runner read a verdict from verify/quick/discover only, so such a run
ended `staged pipeline complete` and the task closed `done` with the rest of its
work unrecorded (2026-12-13 a measurement that never started, 2026-12-24 a
setting that was never applied).

`_Lane` drives the whole path for one task: `Orchestrator.dispatch` → the real
`Runner` and `StagedExecutor` → `Orchestrator.collect` → `reconcile_merged`, with
the task md, todo.db, ledger and mailbox in a temporary vault. Only the agent,
git publishing and GitHub are faked; the fake GitHub answers "merged" exactly
when the runner merged.
"""
from __future__ import annotations

import contextlib
import io
import subprocess
import unittest
from unittest import mock

from todo_system import task_deps
from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import dashboard, repos, stages, tasks
from todo_system.orchestrator import runner as runner_mod
from todo_system.orchestrator.orchestrator import Task
from todo_system.orchestrator.runner import Runner, StagedExecutor
from todo_system.orchestrator.tests import test_orchestrator as orch_tests
from todo_system.orchestrator.tests.test_decision_request import SEND, block

BLOCKER = "설정 폴더에 쓰려면 사람의 승인이 필요하다"
PR_URL = "https://github.com/o/r/pull/9"
REPO_URL = "https://github.com/o/r.git"


def delegate_md(status: str | None = "pass", blocked_on: str | None = None,
                body: str = "") -> str:
    fm = ["---", "stage: delegate", "run_id: R", "slug: t"]
    if status is not None:
        fm.append(f"status: {status}")
    if blocked_on is not None:
        fm.append(f'blocked_on: "{blocked_on}"')
    return "\n".join([*fm, "---", "", "# Delegate Run — t", "", body, ""])


class _Lane(orch_tests._TmpVaultCase):
    def setUp(self):
        super().setUp()
        self.runs = self.tmp / "Worker" / "runs"
        self.runs.mkdir(parents=True)
        self.bodies: list[str] = []
        self.merged = False
        self.merge_lands = True
        self.replies: list = []

    # -- fakes ---------------------------------------------------------------
    def _publish(self, _repo, _branch, body="", **_kw):
        self.bodies.append(body)
        return {"commits": 1, "pushed": True, "pr_url": PR_URL, "note": "opened"}

    def _merge(self, *_a, **_kw):
        self.merged = self.merge_lands
        return {"merged": self.merge_lands,
                "note": "squash-merged" if self.merge_lands else "CONFLICTING"}

    def _start(self, *, repo: str | None = None, auto_merge: bool = True):
        """Task `t`, a task `next` waiting for it, and the dispatch of `t`."""
        self._p("t")
        (self.items / "next.md").write_text(
            "---\ntags:\n  - todo\nstatus: open\nworker_mode: blocked\n"
            "on_unblock: auto\ndepends_on: [t]\n---\n\n# next\n", encoding="utf-8")
        payload = {"summary": "t", "branch": "worker/t", "task_path": "",
                   "worker_mode": "delegate", "auto_merge": auto_merge}
        if repo:
            payload["repo"] = repo
        self.assertIsNotNone(self.orch.dispatch(Task("t", payload)))

    def _run(self, text: str | None, effect=None):
        """The runner takes `t` from its mailbox; the agent writes `text` as
        delegate.md (None: nothing). Returns the reply that ended the run."""
        prep = subprocess.CompletedProcess([], 0, "", "")
        prep.problem = prep.orphaned_commits = None

        def stage(argv, **_kw):
            if effect is not None:
                raise effect
            if text is not None:
                rd = max(self.runs.iterdir(), key=lambda p: p.stat().st_mtime_ns)
                (rd / "delegate.md").write_text(text, encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        self.merge_mock = mock.Mock(side_effect=self._merge)
        with contextlib.ExitStack() as st:
            for p in (
                mock.patch.object(repos, "ensure_local", return_value=self.tmp / "clone"),
                mock.patch.object(repos, "ensure_worktree", return_value=self.tmp / "clone"),
                mock.patch.object(stages, "restore_main"),
                mock.patch.object(stages, "install_push_guard"),
                mock.patch.object(stages, "default_branch", return_value="main"),
                mock.patch.object(stages, "prepare_vault_branch", return_value=prep),
                mock.patch.object(stages, "prepare_external_branch", return_value=prep),
                mock.patch.object(stages, "remote_branch_exists", return_value=False),
                mock.patch.object(stages, "checkpoint_push", return_value={}),
                mock.patch.object(stages, "remove_worktree"),
                mock.patch.object(stages, "merge_landed", side_effect=lambda *a, **k: self.merged),
                mock.patch.object(stages, "RUNS_DIR", self.runs),
                mock.patch.object(stages, "build_stage_argv", return_value=["true"]),
                mock.patch.object(stages, "cleanup_build_daemons", return_value={}),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=stage),
                mock.patch.object(stages, "publish_branch", side_effect=self._publish),
                mock.patch.object(stages, "merge_pr", self.merge_mock),
                mock.patch.object(StagedExecutor, "_account_env", return_value=(None, "")),
                mock.patch.object(StagedExecutor, "_live_sibling_hold", return_value=None),
                mock.patch.object(StagedExecutor, "_acquire_checkout_lease", return_value=None),
                mock.patch.object(StagedExecutor, "_superseded_exit", return_value=None),
                mock.patch.object(StagedExecutor, "_move_off_diverged_remote",
                                  side_effect=lambda _r, branch, *_a: branch),
                mock.patch.object(StagedExecutor, "_publish_beta", return_value=""),
                mock.patch.object(runner_mod.disk_guard, "ensure_free_space", return_value={}),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                mock.patch("todo_system.worker.runner_heartbeat_clear"),
            ):
                st.enter_context(p)
            st.enter_context(contextlib.redirect_stdout(io.StringIO()))
            Runner(self.mb, self.reg.get("w"), StagedExecutor(), log=lambda _m: None,
                   code_time_fn=lambda: None, ledger_root=self.ledger.root).poll_once()
        ends = [x for x in self.mb.receive("orchestrator") if x.type in ("RESULT", "FAIL")]
        self.assertEqual(len(ends), 1, ends)
        return ends[0]

    def _reconcile(self):
        with mock.patch.object(stages, "gh_pr_merged", side_effect=lambda *a, **k: self.merged), \
                mock.patch.object(stages, "gh_pr_state",
                                  side_effect=lambda *a, **k: "MERGED" if self.merged else "OPEN"), \
                contextlib.redirect_stdout(io.StringIO()):
            return [a.task_id for a in self.orch.reconcile_merged()]

    def _unblocked(self) -> list:
        flips, _cyclic = task_deps.resolve_unblocks(
            task_deps.scan_items(self.items), self.db)
        return flips

    def _assert_still_open(self):
        self.assertEqual(tasks.task_status("t"), "open")
        self.assertEqual(self._unblocked(), [])


class FailIsNotSuccess(_Lane):
    """The reproduction: both shapes ended `staged pipeline complete` before."""

    def test_fail_without_a_blocker_is_a_fail(self):
        self._start()
        end = self._run(delegate_md("fail"))
        self.assertEqual(end.type, "FAIL", end.payload)
        self.assertNotIn("blocked_on", end.payload)

    def test_fail_with_a_blocker_is_a_fail_that_names_it(self):
        self._start()
        end = self._run(delegate_md("fail", BLOCKER))
        self.assertEqual(end.type, "FAIL", end.payload)
        self.assertEqual(end.payload["blocked_on"], BLOCKER)


class Blocked(_Lane):
    def test_it_waits_for_a_person_even_after_its_pr_merged(self):
        self._start()
        self._run(delegate_md("fail", BLOCKER))
        self._collect()
        row = self.ledger.load("t")
        self.assertEqual((row.state, row.blocked_on), (A.AWAITING_HUMAN, BLOCKER))
        self.assertEqual(row.last_alert_kind, "blocked")
        self.assertIn(BLOCKER, row.last_note)
        self.assertIn(f"blocked_on: {BLOCKER}", dashboard.render(self.ledger, self.reg))
        self._assert_still_open()
        # what the run wrote into the task (the person's instructions) is on main
        self.merge_mock.assert_called_once()
        self.assertTrue(self.merged)
        for _ in range(2):
            self.assertEqual(self._reconcile(), [])
            self.assertEqual(self.ledger.load("t").state, A.AWAITING_HUMAN)
            self._assert_still_open()

    def test_closing_the_task_by_hand_still_ends_it_and_frees_the_next(self):
        self._start()
        self._run(delegate_md("fail", BLOCKER))
        self._collect()
        self._edit("t", status="done")
        self.assertEqual(self._reconcile(), ["t"])
        self.assertEqual(self._unblocked(), [("next", "auto")])

    def test_a_merge_that_did_not_land_keeps_the_blocker_as_the_reason(self):
        self._start()
        self.merge_lands = False
        end = self._run(delegate_md("fail", BLOCKER))
        self.assertIn(BLOCKER, end.payload["reason"])
        self.assertNotIn("review_required", end.payload)
        self._collect()
        self.assertEqual(self.ledger.load("t").state, A.AWAITING_HUMAN)

    def test_auto_merge_false_is_not_merged(self):
        self._start(auto_merge=False)
        self._run(delegate_md("fail", BLOCKER))
        self._collect()
        self.merge_mock.assert_not_called()
        self.assertEqual(self.ledger.load("t").state, A.AWAITING_HUMAN)


class PlainFail(_Lane):
    def test_the_pr_stays_open_and_the_task_is_retried_up_to_the_cap(self):
        self._start()
        for attempt in range(1, self.orch.max_attempts + 1):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.ledger.load("t").attempts, attempt)
                self._run(delegate_md("fail"))
                self.merge_mock.assert_not_called()
                self._collect()
                self.assertEqual(self._reconcile(), [])
                self._assert_still_open()
        self.assertEqual(self.ledger.load("t").state, A.FAILED)
        self.assertIn("런이 실패했다", self.bodies[0])

    def test_a_retry_that_passes_merges_and_closes(self):
        self._start()
        self._run(delegate_md("fail"))
        self._collect()
        self.assertEqual(self._run(delegate_md("pass")).type, "RESULT")
        self._collect()
        self.assertTrue(self.merged)
        self.assertEqual(tasks.task_status("t"), "done")
        self.assertEqual(self._unblocked(), [("next", "auto")])

    def test_a_run_that_never_reported_is_not_merged_either(self):
        # Same `finally`, same consequence: a merged PR of a FAILED row is what
        # reconcile_merged closes as done.
        timeout = subprocess.TimeoutExpired(cmd=["true"], timeout=1, output="")
        for name, effect in (("no delegate.md", None), ("timeout", timeout)):
            with self.subTest(name):
                self.setUp()
                self._start()
                self.assertEqual(self._run(None, effect).type, "FAIL")
                self.merge_mock.assert_not_called()
                self._collect()
                self.assertEqual(self._reconcile(), [])
                self._assert_still_open()


class ExternalRepo(_Lane):
    def test_a_fail_is_published_without_a_merge(self):
        for blocked_on in (None, BLOCKER):
            with self.subTest(blocked_on=blocked_on):
                self.setUp()
                self._start(repo=REPO_URL)
                end = self._run(delegate_md("fail", blocked_on))
                self.assertEqual(end.type, "FAIL")
                self.assertEqual(end.payload.get("pr_url"), PR_URL)
                self.assertEqual(len(self.bodies), 1)
                self.assertIn("런이 실패했다", self.bodies[0])
                self.merge_mock.assert_not_called()
                self._collect()
                self._assert_still_open()

    def test_a_pass_is_still_merged(self):
        self._start(repo=REPO_URL)
        self.assertEqual(self._run(delegate_md("pass")).type, "RESULT")
        self.merge_mock.assert_called_once()


class Decision(_Lane):
    def test_a_reversible_choice_is_recorded_and_retried_not_parked(self):
        self._start()
        end = self._run(delegate_md("fail", BLOCKER, block({**SEND, "gate": "none"})))
        self.assertEqual(end.payload["decided"]["choice"], "내일 아침에 다시 보기")
        self.assertNotIn("blocked_on", end.payload)
        self.merge_mock.assert_not_called()       # not finished: nothing to merge yet
        self._collect()
        self.assertNotEqual(self.ledger.load("t").state, A.AWAITING_HUMAN)
        self.assertIn("내일 아침에 다시 보기", (self.items / "t.md").read_text(encoding="utf-8"))
        self._assert_still_open()

    def test_an_irreversible_one_asks_the_person(self):
        self._start()
        self._run(delegate_md("fail", BLOCKER, block(SEND)))
        self._collect()
        row = self.ledger.load("t")
        self.assertEqual(row.state, A.AWAITING_HUMAN)
        self.assertEqual(row.decision["question"], SEND["question"])


class UnchangedSuccess(_Lane):
    def test_pass_or_no_status_closes_as_before(self):
        # the last one quotes a failure in its body only
        quoted = "```yaml\nstatus: fail\nblocked_on: x\n```\n\nstatus: fail\nblocked_on: x\n"
        for text in (delegate_md("pass"), delegate_md(None), "# delegate\n",
                     delegate_md("pass", body=quoted), delegate_md(None, body=quoted)):
            with self.subTest(text=text):
                self.setUp()
                self._start()
                end = self._run(text)
                self.assertEqual(end.type, "RESULT", end.payload)
                self.assertIn("staged pipeline complete (1 stages)", end.payload["summary"])
                self.merge_mock.assert_called_once()
                self._collect()
                self.assertEqual(tasks.task_status("t"), "done")


class ReadingDelegateMd(unittest.TestCase):
    def test_how_the_status_line_may_be_written(self):
        for value, want in (("fail", "FAIL"), ('"fail"', "FAIL"), ("FAILED", "FAIL"),
                            ("fail  # why", "FAIL"), ("pass", "PASS"), ("", None),
                            ("failure-prone", None)):
            with self.subTest(value=value):
                self.assertEqual(stages.parse_stage_verdict("delegate", delegate_md(value))[0], want)

    def test_only_the_leading_frontmatter_counts(self):
        for text in ("status: fail\nblocked_on: x\n", "# t\n\n---\nstatus: fail\n---\n",
                     "---\nstatus: fail\n(never closed)", ""):
            with self.subTest(text=text):
                self.assertEqual(stages.parse_stage_verdict("delegate", text), (None, None))

    def test_other_stages_read_overall_status_as_before(self):
        text = "---\nstatus: fail\noverall_status: pass\n---\n"
        self.assertEqual(stages.parse_stage_verdict("verify", text), ("PASS", None))

    def test_the_prompt_teaches_the_fields_the_engine_reads(self):
        text = (stages.COMMANDS_DIR / "worker-delegate.md").read_text(encoding="utf-8")
        template = text.split("```markdown\n", 1)[1].split("```", 1)[0]
        filled = template.replace("pass | fail", "fail")
        verdict, blocker = stages.parse_stage_verdict("delegate", filled)
        self.assertEqual(verdict, "FAIL")
        self.assertIn("<what has to happen first>", blocker)


if __name__ == "__main__":
    unittest.main()
