"""Remote-runner gaps seen on desktop-wsl, 2026-12-12~13.

1. An EXTERNAL-repo delegate run's branch was never pushed: worker-delegate.md
   tells the agent "the runner pushes", but the runner's publish covered vault
   delegates only (ai-stock-trading-research-retro-20261212). And the park note
   said "auto_merge did NOT land (conflict/red check/perm)" for a branch that was
   simply not on origin.
2. A runner without a tool the repo's tests need (zsh) failed them and held the
   merge (#285) — and HQ had no way to know the runner lacked it.

Runner-level cases drive the real `StagedExecutor.execute`; orchestrator-level
cases feed a fake remote runner's HEARTBEAT / RESULT through `collect()` and
`tick()`.
"""

from __future__ import annotations

import contextlib
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import message as m
from todo_system.orchestrator import repos, stages
from todo_system.orchestrator import runner as runner_mod
from todo_system.orchestrator.registry import Agent
from todo_system.orchestrator.runner import StagedExecutor

REPO_URL = "https://example.invalid/acme/retro.git"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                       text=True, check=True)
    return r.stdout.strip()


class _OriginFixture(unittest.TestCase):
    """A bare origin with `main`, and a clone that has `worker/t` one commit
    ahead of it, unpushed."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
                       check=True)
        self.clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)],
                       check=True, capture_output=True)
        for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"),
                     ("commit.gpgsign", "false")):
            _git(self.clone, "config", k, v)
        (self.clone / "a.txt").write_text("a\n", encoding="utf-8")
        _git(self.clone, "add", "a.txt")
        _git(self.clone, "commit", "-q", "-m", "base")
        _git(self.clone, "push", "-q", "origin", "main")
        _git(self.clone, "remote", "set-head", "origin", "main")
        _git(self.clone, "checkout", "-q", "-b", "worker/t")
        (self.clone / "b.txt").write_text("b\n", encoding="utf-8")
        _git(self.clone, "add", "b.txt")
        _git(self.clone, "commit", "-q", "-m", "work")


class RemoteBranchStateTest(_OriginFixture):
    def test_absent_present_and_unknown(self):
        self.assertIs(stages.remote_branch_state("worker/t", repo_dir=self.clone), False)
        self.assertIs(stages.remote_branch_state("worker/t", url=str(self.origin)), False)
        _git(self.clone, "push", "-q", "origin", "worker/t")
        self.assertIs(stages.remote_branch_state("worker/t", repo_dir=self.clone), True)
        self.assertIs(stages.remote_branch_state("worker/t", url=str(self.origin)), True)
        # An origin that cannot be reached is UNKNOWN, never "absent".
        self.assertIsNone(stages.remote_branch_state(
            "worker/t", url=str(self.tmp / "no-such-origin.git")))
        self.assertIsNone(stages.remote_branch_state("worker/t"))

    def test_missing_only_when_definitely_absent_and_not_merged(self):
        with mock.patch.object(stages, "gh_pr_state", return_value=None):
            self.assertTrue(stages.branch_missing_on_origin("worker/t", repo_dir=self.clone))
            self.assertTrue(stages.branch_missing_on_origin(
                "worker/t", url=str(self.origin)))
            self.assertFalse(stages.branch_missing_on_origin(
                "worker/t", url=str(self.tmp / "no-such-origin.git")))
        # Squash-merged with --delete-branch: origin lacks it but it LANDED.
        with mock.patch.object(stages, "gh_pr_state", return_value="MERGED"):
            self.assertFalse(stages.branch_missing_on_origin("worker/t", repo_dir=self.clone))
        _git(self.clone, "push", "-q", "origin", "worker/t")
        with mock.patch.object(stages, "gh_pr_state", return_value=None):
            self.assertFalse(stages.branch_missing_on_origin("worker/t", repo_dir=self.clone))

    def test_a_branch_with_no_commits_is_not_a_push_failure(self):
        _git(self.clone, "checkout", "-q", "-b", "worker/empty", "main")
        with mock.patch.object(stages, "gh_pr_state", return_value=None):
            self.assertFalse(stages.branch_missing_on_origin(
                "worker/empty", repo_dir=self.clone))

    def test_publish_counts_from_count_base(self):
        # No local `main` in this clone after renaming it away: counting from the
        # local default would be UNKNOWN (refuse to push); origin/main works.
        _git(self.clone, "branch", "-m", "main", "old-main")
        with mock.patch.object(stages, "_gh_open_pr_url", return_value="https://gh/pr/7"):
            refused = stages.publish_branch(self.clone, "worker/t", base="main")
            self.assertFalse(refused["pushed"])
            out = stages.publish_branch(self.clone, "worker/t", base="main",
                                        count_base="origin/main")
        self.assertTrue(out["pushed"], out)
        self.assertEqual(out["commits"], 1)
        self.assertIs(stages.remote_branch_state("worker/t", url=str(self.origin)), True)


def _agent(**kw) -> Agent:
    base = dict(id="desktop-wsl", kind="ai-remote", projects=[], capabilities=["general"])
    base.update(kw)
    return Agent(**base)


class ExternalDelegatePublishTest(unittest.TestCase):
    """An external-repo delegate run through the real StagedExecutor: its branch
    is published from the run checkout and merged when auto_merge is on."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.clone = self.tmp / "clone"

    def _run_dir(self) -> Path:
        [d] = [d for d in self.runs.iterdir() if d.is_dir()]
        return d

    def _run(self, payload: dict, *, publish: dict, landed, missing: bool = False,
             pipeline=("delegate",), artifact=("delegate.md", "# delegate\n")):
        def fake_stage(argv, **kw):
            (self._run_dir() / artifact[0]).write_text(artifact[1], encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "", "")

        pub = mock.Mock(return_value=publish)
        merge = mock.Mock(return_value={"merged": True, "note": "squash-merged"})
        msg = m.Envelope(to="desktop-wsl", type=m.TASK_ASSIGN, task_id="t",
                         payload=payload)
        with contextlib.ExitStack() as st:
            for p in (
                mock.patch.object(repos, "ensure_worktree", return_value=self.clone),
                mock.patch.object(stages, "restore_main"),
                mock.patch.object(stages, "install_push_guard"),
                mock.patch.object(stages, "default_branch", return_value="main"),
                mock.patch.object(stages, "prepare_external_branch",
                                  return_value=subprocess.CompletedProcess([], 0, "", "")),
                mock.patch.object(stages, "remote_branch_exists", return_value=False),
                mock.patch.object(stages, "RUNS_DIR", self.runs),
                mock.patch.object(stages, "build_stage_argv", return_value=["true"]),
                mock.patch.object(stages, "checkpoint_push",
                                  return_value={"pushed": False, "note": "", "tip": None}),
                mock.patch.object(stages, "cleanup_build_daemons", return_value={}),
                mock.patch.object(stages, "remove_worktree"),
                mock.patch.object(stages, "merge_landed", return_value=landed),
                mock.patch.object(stages, "no_op_run", return_value=False),
                mock.patch.object(stages, "branch_missing_on_origin", return_value=missing),
                mock.patch.object(stages, "publish_branch", pub),
                mock.patch.object(stages, "merge_pr", merge),
                mock.patch.object(runner_mod.followups, "append_followups"),
                mock.patch.object(StagedExecutor, "_account_env", return_value=(None, "")),
                mock.patch.object(StagedExecutor, "_live_sibling_hold", return_value=None),
                mock.patch.object(StagedExecutor, "_acquire_checkout_lease",
                                  return_value=None),
                mock.patch.object(StagedExecutor, "_origin_repo_arg",
                                  return_value=REPO_URL),
                mock.patch.object(runner_mod.disk_guard, "ensure_free_space",
                                  return_value={}),
                mock.patch.object(StagedExecutor, "_pipeline_for", return_value=pipeline),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=fake_stage),
                mock.patch("subprocess.run",
                           return_value=subprocess.CompletedProcess([], 0, "", "")),
            ):
                st.enter_context(p)
            out = StagedExecutor().execute(msg, _agent(), progress=lambda _: None)
        return out, pub, merge

    @staticmethod
    def _payload(**kw) -> dict:
        p = {"repo": REPO_URL, "worker_mode": "delegate", "auto_merge": True}
        p.update(kw)
        return p

    def test_external_delegate_is_pushed_and_merged(self):
        out, pub, merge = self._run(
            self._payload(),
            publish={"commits": 1, "pushed": True, "pr_url": "https://gh/pr/415",
                     "note": "opened"},
            landed=True)
        pub.assert_called_once()
        args, kw = pub.call_args
        self.assertEqual(args[0], self.clone)            # the run checkout, not the vault
        self.assertEqual(args[1], "worker/t")
        self.assertEqual(kw["count_base"], "origin/main")
        merge.assert_called_once()
        self.assertEqual(merge.call_args.kwargs["repo"], REPO_URL)
        self.assertTrue(out.ok, out.summary)
        self.assertFalse(out.payload.get("review_required"))
        self.assertEqual(out.payload.get("pr_url"), "https://gh/pr/415")

    def test_auto_merge_false_publishes_without_merging(self):
        out, pub, merge = self._run(
            self._payload(auto_merge=False),
            publish={"commits": 1, "pushed": True, "pr_url": "https://gh/pr/9",
                     "note": "opened"},
            landed=None)
        pub.assert_called_once()
        merge.assert_not_called()
        self.assertTrue(out.payload.get("review_required"))

    def test_refused_push_parks_naming_the_missing_branch(self):
        out, pub, merge = self._run(
            self._payload(),
            publish={"commits": 2, "pushed": False, "pr_url": None,
                     "note": "push of worker/t rejected: permission denied"},
            landed=False, missing=True)
        merge.assert_not_called()
        self.assertTrue(out.payload.get("review_required"))
        self.assertIn(stages.BRANCH_NOT_ON_ORIGIN_NOTE, out.summary)
        self.assertIn("permission denied", out.summary)       # git's own reason
        self.assertNotIn("conflict/red check/perm", out.summary)

    def test_auto_pipeline_does_not_publish_from_the_runner(self):
        # auto/quick pipelines push in their own stage; the runner must not.
        out, pub, merge = self._run(
            {"repo": REPO_URL, "auto_merge": True},
            publish={}, landed=True, pipeline=("report",),
            artifact=("report.md", "---\noverall_status: pass\n---\n"))
        pub.assert_not_called()
        merge.assert_not_called()
        self.assertTrue(out.ok, out.summary)

    def test_landed_gate_names_a_branch_missing_on_origin(self):
        out, _, _ = self._run(
            {"repo": REPO_URL, "auto_merge": True}, publish={}, landed=False,
            missing=True, pipeline=("report",),
            artifact=("report.md", "---\nmerged: no\n---\n"))
        self.assertTrue(out.payload.get("review_required"))
        self.assertIn(stages.BRANCH_NOT_ON_ORIGIN_NOTE, out.summary)
        self.assertNotIn("conflict/red check/perm", out.summary)

    def test_landed_gate_keeps_the_generic_note_when_the_branch_is_there(self):
        out, _, _ = self._run(
            {"repo": REPO_URL, "auto_merge": True}, publish={}, landed=False,
            missing=False, pipeline=("report",),
            artifact=("report.md", "---\nmerged: no\n---\n"))
        self.assertIn("conflict/red check/perm", out.summary)
        self.assertNotIn(stages.BRANCH_NOT_ON_ORIGIN_NOTE, out.summary)


if __name__ == "__main__":
    unittest.main()
