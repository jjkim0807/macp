"""A vault AUTO task (implement → verify → report) whose Report stage could not
merge because of the engine's own sync commits is rebuilt and merged by the
runner — the same gate and the same vault_pr_rebuild.rebuild_and_merge the
delegate path already uses (test_vault_pr_rebuild.DelegateFinallyRebuildTest).

The 2026-11-27 case: macp-recur-migrate-existing-chains' report said `merged: no`
+ `rebase_conflict: true` (PR #433, conflicts only on `Memory/index.md`, other
tasks' md, `Worker/assignments/*.json`, `Worker/agents/orchestrator/inbox/*.json`)
and the run closed `done` on a PR that was still open. A person moved the one
real commit by hand.

Each scenario runs the whole three-stage pipeline through StagedExecutor.execute
against REAL git (a bare origin, a vault clone with the FF-only pre-push guard);
only the stage subprocesses, `gh` and the account/lease plumbing are stubbed.
"""
from __future__ import annotations

import contextlib
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import message as m
from todo_system.orchestrator import repos, stages
from todo_system.orchestrator import runner as runner_mod
from todo_system.orchestrator import vault_pr_rebuild as vpr
from todo_system.orchestrator.runner import StagedExecutor
from todo_system.orchestrator.tests.test_vault_pr_rebuild import (
    BRANCH, _agent, _git, _GitHubMerge, _rc, _VaultRepo)

PR = "https://github.com/example/vault/pull/433"
PIPELINE = ("implement", "verify", "report")


def _report(merged: str = "no", rebase_conflict: bool = True,
            recommendation: str = "auto", overall: str = "pass") -> str:
    return ("---\nstage: report\n"
            f"overall_status: {overall}\n"
            f"pr_url: {PR}\n"
            f"merged: {merged}\n"
            f"rebase_conflict: {'true' if rebase_conflict else 'false'}\n"
            "no_op: false\n"
            f"worker_mode_recommendation: {recommendation}\n"
            "---\n\n# Worker Run Report\n")


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.r = _VaultRepo(self.tmp)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()

    def _run_dir(self) -> Path:
        dirs = list(self.runs.iterdir())
        self.assertEqual(len(dirs), 1, dirs)
        return dirs[0]

    def _run(self, report_md: str, merge, *, payload_extra=None, pr_state="OPEN",
             mergeable=None, extra_patches=()):
        """One vault auto run. The report stage's own merge attempt is the
        agent's (not modelled); `merge` is what `stages.merge_pr` answers when
        the runner's rebuild asks GitHub to merge."""
        vp = subprocess.CompletedProcess([], 0, "", "")
        vp.problem = None
        vp.orphaned_commits = None

        def fake_stage(argv, **kw):
            stage = argv[0]
            d = self._run_dir()
            if stage == "verify":
                (d / "verify.md").write_text("---\noverall_status: pass\n---\n",
                                             encoding="utf-8")
            elif stage == "report":
                (d / "report.md").write_text(report_md, encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        payload = {"worker_mode": "auto", "auto_merge": True}
        payload.update(payload_extra or {})
        msg = m.Envelope(to="w", type=m.TASK_ASSIGN, task_id="t", payload=payload)
        progress: list[str] = []
        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(repos, "ensure_local", return_value=self.tmp / "clone"),
                mock.patch.object(stages, "restore_main"),
                mock.patch.object(stages, "install_push_guard"),
                mock.patch.object(stages, "default_branch", return_value="main"),
                mock.patch.object(stages, "prepare_vault_branch", return_value=vp),
                mock.patch.object(stages, "remote_branch_exists", return_value=False),
                mock.patch.object(stages, "RUNS_DIR", self.runs),
                mock.patch.object(stages, "build_stage_argv",
                                  side_effect=lambda stage, **kw: [stage]),
                mock.patch.object(stages, "cleanup_build_daemons",
                                  return_value={"ran": True, "note": ""}),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=fake_stage),
                mock.patch.object(stages, "publish_branch"),
                mock.patch.object(stages, "merge_pr", merge),
                mock.patch.object(stages, "gh_pr_state", return_value=pr_state),
                mock.patch.object(StagedExecutor, "_vault_pr_mergeable",
                                  return_value=mergeable),
                mock.patch.object(StagedExecutor, "_prepare_vault_worktree",
                                  return_value=(self.r.vault, None)),
                mock.patch.object(StagedExecutor, "_rescue_vault_worktree"),
                mock.patch.object(StagedExecutor, "_remove_vault_worktree"),
                mock.patch.object(StagedExecutor, "_vault_head", return_value=""),
                mock.patch.object(StagedExecutor, "_superseded_exit", return_value=None),
                mock.patch.object(StagedExecutor, "_account_env", return_value=(None, "")),
                mock.patch.object(StagedExecutor, "_live_sibling_hold", return_value=None),
                mock.patch.object(StagedExecutor, "_acquire_checkout_lease",
                                  return_value=None),
                mock.patch.object(StagedExecutor, "_pipeline_for", return_value=PIPELINE),
                mock.patch.object(runner_mod.disk_guard, "ensure_free_space", return_value={}),
                mock.patch.object(runner_mod.followups, "append_followups"),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                *extra_patches,
            ):
                stack.enter_context(p)
            out = StagedExecutor().execute(msg, _agent(), progress=progress.append)
        return out, progress

    def assert_rebuilt_onto_main(self, old_tip: str) -> None:
        self.r.fetch()
        tip = _git(self.r.vault, "rev-parse", f"origin/{BRANCH}")
        # fast-forward over the old tip, diff vs main = the run's own work only
        self.assertEqual(_rc(self.r.vault, "merge-base", "--is-ancestor", old_tip, tip), 0)
        self.assertEqual(_git(self.r.vault, "diff", "--name-only", "origin/main", tip).split(),
                         ["Notes/work.md"])


class ReportPathRebuildTest(_Case):
    def test_sync_commit_conflict_is_rebuilt_and_merged_closes_done(self):
        shas = self.r.branch_with_mixed_commits()
        self.assertFalse(self.r.mergeable())          # PR #433, reproduced
        gh = _GitHubMerge(self.r)
        out, progress = self._run(_report(), gh)
        self.assertEqual(len(gh.calls), 1, progress)   # the rebuild's merge, landed
        self.assertTrue(out.ok, out.summary)
        self.assertFalse(out.payload.get("review_required"), out.summary)
        self.assertIn("staged pipeline complete", out.summary)
        self.assertIn("재배치 후 머지", out.summary)
        self.assertEqual(out.payload.get("pr_url"), PR)
        self.assert_rebuilt_onto_main(shas["w0"])
        self.assertTrue(any("rebuild: report path" in p for p in progress), progress)

    def test_conflicting_pr_without_the_marker_is_rebuilt_too(self):
        # `merged: no`, no `rebase_conflict:` line, GitHub says CONFLICTING.
        shas = self.r.branch_with_mixed_commits()
        gh = _GitHubMerge(self.r)
        out, progress = self._run(_report(rebase_conflict=False), gh,
                                  mergeable="CONFLICTING")
        self.assertEqual(len(gh.calls), 1, progress)
        self.assertFalse(out.payload.get("review_required"), out.summary)
        self.assert_rebuilt_onto_main(shas["w0"])

    def test_real_conflict_parks_with_the_conflicting_files(self):
        self.r.branch_with_mixed_commits(real_conflicts_with_main=True)
        before = _git(self.r.vault, "ls-remote", "origin", BRANCH)
        gh = _GitHubMerge(self.r)
        out, _ = self._run(_report(), gh)
        self.assertEqual(gh.calls, [])                 # nothing merged, nothing pushed
        self.assertEqual(_git(self.r.vault, "ls-remote", "origin", BRANCH), before)
        self.assertTrue(out.payload.get("review_required"))
        parsed = vpr.parse_park_note(out.summary)
        self.assertIsNotNone(parsed, out.summary)
        self.assertEqual(parsed["target"], PR)
        self.assertEqual(parsed["conflict_files"], ["Notes/work.md"])
        self.assertEqual(out.payload.get("pr_url"), PR)
        # the run's own file → a person's call, not the engine retry's
        self.assertFalse(vpr.retry_eligible(out.summary, "t", None))

    def test_sync_file_only_conflict_parks_as_the_engine_retry_target(self):
        # The run's own commit also touched a ledger file main changed since:
        # the rebuild stops on engine state only → reconcile_vault_conflicts.
        self.r.branch_with_mixed_commits()
        self.r.write(self.r.vault, "Worker/assignments/q.json", '{"state": "mine"}\n')
        self.r.commit(self.r.vault, "chore(worker): t WIP rescue after implement")
        _git(self.r.vault, "push", "-q", "origin", BRANCH)
        gh = _GitHubMerge(self.r)
        out, _ = self._run(_report(), gh)
        self.assertEqual(gh.calls, [])
        self.assertTrue(out.payload.get("review_required"))
        parsed = vpr.parse_park_note(out.summary)
        self.assertEqual(parsed["conflict_files"], ["Worker/assignments/q.json"], out.summary)
        self.assertTrue(vpr.retry_eligible(out.summary, "t", None))

    def test_old_git_without_merge_tree_write_tree_parks_as_before(self):
        # git < 2.40 has no `merge-tree --write-tree`: the rebuild fails and the
        # run parks (no merge, no push, not an engine-retry target).
        self.r.branch_with_mixed_commits()
        before = _git(self.r.vault, "ls-remote", "origin", BRANCH)
        real_git = vpr._git

        def old_git(repo_dir, *args, **kw):
            if args and args[0] == "merge-tree":
                return subprocess.CompletedProcess(
                    args, 129, "", "error: unknown option `write-tree'")
            return real_git(repo_dir, *args, **kw)

        gh = _GitHubMerge(self.r)
        out, _ = self._run(_report(), gh,
                           extra_patches=(mock.patch.object(vpr, "_git", old_git),))
        self.assertEqual(gh.calls, [])
        self.assertEqual(_git(self.r.vault, "ls-remote", "origin", BRANCH), before)
        self.assertTrue(out.payload.get("review_required"))
        self.assertIn("재배치 실패", out.summary)
        self.assertFalse(vpr.retry_eligible(out.summary, "t", None))


class ReportPathLeavesOtherRunsAloneTest(_Case):
    """No rebuild unless it is exactly the sync-conflict case."""

    def _assert_untouched(self, report_md, **kw):
        self.r.branch_with_mixed_commits()
        before = _git(self.r.vault, "ls-remote", "origin", BRANCH)
        merge = mock.Mock()
        with mock.patch.object(vpr, "rebuild_and_merge") as rebuild:
            out, _ = self._run(report_md, merge, **kw)
        rebuild.assert_not_called()
        merge.assert_not_called()
        self.assertEqual(_git(self.r.vault, "ls-remote", "origin", BRANCH), before)
        return out

    def test_merged_report(self):
        out = self._assert_untouched(_report(merged="yes", rebase_conflict=False))
        self.assertFalse(out.payload.get("review_required"))

    def test_unmerged_but_not_conflicting(self):
        # Today's path is kept for a non-conflict `merged: no`.
        self._assert_untouched(_report(rebase_conflict=False), mergeable="MERGEABLE")

    def test_pr_already_merged_on_github(self):
        self._assert_untouched(_report(), pr_state="MERGED")

    def test_deliberate_review_hold(self):
        self._assert_untouched(_report(recommendation="review"))

    def test_auto_merge_false(self):
        out = self._assert_untouched(_report(), payload_extra={"auto_merge": False})
        self.assertTrue(out.payload.get("review_required"))


class ExternalAutoRunNeverRebuildsTest(unittest.TestCase):
    """A code repo's auto task with `rebase_conflict: true` keeps its own park."""

    def test_external_report_conflict_parks_without_rebuild(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        runs = tmp / "runs"
        runs.mkdir()
        clone = tmp / "clone"
        clone.mkdir()

        def fake_stage(argv, **kw):
            d = next(runs.iterdir())
            if argv[0] == "verify":
                (d / "verify.md").write_text("---\noverall_status: pass\n---\n",
                                             encoding="utf-8")
            elif argv[0] == "report":
                (d / "report.md").write_text(_report(), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        payload = {"worker_mode": "auto", "auto_merge": True,
                   "repo": "https://github.com/o/r.git"}
        msg = m.Envelope(to="w", type=m.TASK_ASSIGN, task_id="t", payload=payload)
        merge = mock.Mock()
        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(repos, "ensure_worktree", return_value=clone),
                mock.patch.object(stages, "restore_main"),
                mock.patch.object(stages, "install_push_guard"),
                mock.patch.object(stages, "default_branch", return_value="main"),
                mock.patch.object(stages, "prepare_external_branch",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")),
                mock.patch.object(stages, "remote_branch_exists", return_value=False),
                mock.patch.object(stages, "RUNS_DIR", runs),
                mock.patch.object(stages, "record_playbook", return_value=""),
                mock.patch.object(stages, "build_stage_argv",
                                  side_effect=lambda stage, **kw: [stage]),
                mock.patch.object(stages, "cleanup_build_daemons",
                                  return_value={"ran": True, "note": ""}),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=fake_stage),
                mock.patch.object(stages, "checkpoint_push",
                                  return_value={"pushed": False, "tip": None, "commits": 0,
                                                "note": ""}),
                mock.patch.object(stages, "rescue_uncommitted",
                                  return_value={"committed": False, "sha": None, "note": ""}),
                mock.patch.object(stages, "remove_worktree"),
                mock.patch.object(stages, "merge_pr", merge),
                mock.patch.object(stages, "merge_landed", return_value=False),
                mock.patch.object(stages, "no_op_run", return_value=False),
                mock.patch.object(StagedExecutor, "_move_off_diverged_remote",
                                  side_effect=lambda repo, branch, *a, **k: branch),
                mock.patch.object(StagedExecutor, "_app_screen_check"),
                mock.patch.object(StagedExecutor, "_superseded_exit", return_value=None),
                mock.patch.object(StagedExecutor, "_account_env", return_value=(None, "")),
                mock.patch.object(StagedExecutor, "_live_sibling_hold", return_value=None),
                mock.patch.object(StagedExecutor, "_acquire_checkout_lease",
                                  return_value=None),
                mock.patch.object(StagedExecutor, "_pipeline_for", return_value=PIPELINE),
                mock.patch.object(runner_mod.disk_guard, "ensure_free_space", return_value={}),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                mock.patch.object(runner_mod.followups, "append_followups"),
            ):
                stack.enter_context(p)
            rebuild = stack.enter_context(mock.patch.object(vpr, "rebuild_and_merge"))
            report_rebuild = stack.enter_context(
                mock.patch.object(StagedExecutor, "_vault_report_rebuild"))
            out = StagedExecutor().execute(msg, _agent(), progress=lambda _: None)
        rebuild.assert_not_called()
        report_rebuild.assert_not_called()
        merge.assert_not_called()
        self.assertTrue(out.payload.get("review_required"))
        self.assertIn("동시 실행 충돌", out.summary)


if __name__ == "__main__":
    unittest.main()
