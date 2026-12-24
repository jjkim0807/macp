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
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import message as m
from todo_system.orchestrator import repos, stages, tasks
from todo_system.orchestrator import runner as runner_mod
from todo_system.orchestrator.assignment import Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import Orchestrator, Task, required_tools
from todo_system.orchestrator.registry import Agent, Registry
from todo_system.orchestrator.runner import Runner, StagedExecutor
from todo_system.orchestrator.tests.test_heavy_routing import _tick
from todo_system.tests.test_orchestrator_tasks import _make_db, _row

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


class _ExecutorHarness(unittest.TestCase):
    """The real StagedExecutor with stages faked to write fixed artifacts."""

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
             pipeline=("delegate",), artifact=("delegate.md", "# delegate\n"),
             artifacts: dict | None = None):
        files = dict(artifacts or {artifact[0]: artifact[1]})

        def fake_stage(argv, **kw):
            for name, text in files.items():
                (self._run_dir() / name).write_text(text, encoding="utf-8")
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
                mock.patch.object(StagedExecutor, "_app_screen_check"),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=fake_stage),
                mock.patch("subprocess.run",
                           return_value=subprocess.CompletedProcess([], 0, "", "")),
            ):
                st.enter_context(p)
            out = StagedExecutor().execute(msg, _agent(), progress=lambda _: None)
        return out, pub, merge


class ExternalDelegatePublishTest(_ExecutorHarness):
    """An external-repo delegate run through the real StagedExecutor: its branch
    is published from the run checkout and merged when auto_merge is on."""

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
        self.assertIn(stages.branch_not_on_origin_note(), out.summary)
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
        self.assertIn(stages.branch_not_on_origin_note(), out.summary)
        self.assertNotIn("conflict/red check/perm", out.summary)

    def test_landed_gate_says_unknown_when_nothing_names_the_cause(self):
        out, _, _ = self._run(
            {"repo": REPO_URL, "auto_merge": True}, publish={}, landed=False,
            missing=False, pipeline=("report",),
            artifact=("report.md", "---\nmerged: no\n---\n"))
        self.assertIn(stages.merge_blocker_note(None), out.summary)
        self.assertNotIn(stages.branch_not_on_origin_note(), out.summary)
        self.assertTrue(out.payload.get("review_required"))


# #288 (macbook, 2026-12-13): the full engine pytest overran the remote's 25-minute
# tool cap, verify could not finish (overall_status: skip), report held the merge.
_VERIFY_SKIP = ("---\nstage: verify\noverall_status: skip\n---\n"
                "# Verification\n- pytest -q: 25분 도구 상한 초과로 미완 — 나머지 green\n")
_REPORT_HELD = ("---\nstage: report\noverall_status: pass\npr_url: https://gh/pr/288\n"
                "merged: no\nworker_mode_recommendation: auto\n---\n")
_VERIFY_PASS = "---\nstage: verify\noverall_status: pass\n---\n"


class MergeNotLandedCauseTest(_ExecutorHarness):
    """Each reason an expected auto-merge did not land gets its own park note
    through the real StagedExecutor — no more one 'conflict/red check/perm'."""

    def _park(self, verify: str, report: str):
        out, _, _ = self._run(
            {"repo": REPO_URL, "auto_merge": True}, publish={}, landed=False,
            missing=False, pipeline=("verify", "report"),
            artifacts={"verify.md": verify, "report.md": report})
        self.assertTrue(out.payload.get("review_required"))      # parked, not closed
        self.assertNotIn("conflict/red check/perm", out.summary)
        return out.summary

    def test_verify_timed_out_is_a_runner_time_shortage(self):
        s = self._park(_VERIFY_SKIP, _REPORT_HELD)
        self.assertIn(stages.merge_blocker_note("timeout"), s)
        self.assertIn("시간", s)

    def test_each_cause_reads_differently(self):
        notes = {}
        for cause in ("conflict", "red_check", "perm", "timeout"):
            with self.subTest(cause=cause):
                self.runs = self.tmp / f"runs-{cause}"
                self.runs.mkdir()
                s = self._park(_VERIFY_PASS,
                               _REPORT_HELD + f"merge_blocker: {cause}\n")
                self.assertIn(stages.merge_blocker_note(cause), s)
                notes[cause] = s
        self.assertEqual(len(set(notes.values())), 4, notes)

    def test_ci_failed_report_is_a_red_check(self):
        s = self._park(_VERIFY_PASS, _REPORT_HELD.replace(
            "overall_status: pass", "overall_status: ci_failed"))
        self.assertIn(stages.merge_blocker_note("red_check"), s)

    def test_each_cause_in_english_has_no_hangul(self):
        for cause in ("conflict", "red_check", "perm", "timeout"):
            with self.subTest(cause=cause):
                self.runs = self.tmp / f"runs-en-{cause}"
                self.runs.mkdir()
                with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
                    s = self._park(_VERIFY_PASS,
                                   _REPORT_HELD + f"merge_blocker: {cause}\n")
                    note = stages.merge_blocker_note(cause)
                self.assertIn(f"auto_merge did NOT land: {note}; needs review", s)
                self.assertIsNone(_HANGUL.search(note), note)

    def test_deliberate_hold_still_wins(self):
        out, _, _ = self._run(
            {"repo": REPO_URL, "auto_merge": True}, publish={}, landed=False,
            missing=False, pipeline=("verify", "report"),
            artifacts={"verify.md": _VERIFY_SKIP,
                       "report.md": _REPORT_HELD.replace("recommendation: auto",
                                                         "recommendation: review")})
        self.assertIn("merge withheld for human review", out.summary)


class MergeBlockerParseTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(stages.parse_merge_blocker("---\nmerge_blocker: perm\n---\n"), "perm")
        self.assertEqual(stages.parse_merge_blocker('merge_blocker: "Red_Check"\n'),
                         "red_check")
        self.assertIsNone(stages.parse_merge_blocker("merge_blocker: something\n"))
        self.assertIsNone(stages.parse_merge_blocker("the merge_blocker: perm in prose"))
        self.assertIsNone(stages.parse_merge_blocker(""))

    def test_missing_run_dir_is_unknown(self):
        self.assertIsNone(stages.merge_blocker(Path("/nonexistent/run"), "report"))


_REAL_RUN = subprocess.run
_REAL_PUBLISH = stages.publish_branch
_PR_URL = "https://github.com/acme/retro/pull/77"


class FailedExternalDelegatePushTest(_OriginFixture):
    """An external-repo delegate run that does NOT end on the success path —
    a stage FAIL, a stage timeout, any other exception — still gets its branch
    onto origin, from `_execute`'s `finally`, and is never merged.

    The real `StagedExecutor.execute` runs against a local bare origin with real
    git: only `gh` is faked (it records `pr create` and answers `pr view` for a
    PR it created), so `git ls-remote` on the bare repo is the proof."""

    def setUp(self):
        super().setUp()
        # Start each run's branch at main: the delegate stage makes the commits.
        _git(self.clone, "checkout", "-q", "-B", "worker/t", "main")
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.gh_calls: list[list[str]] = []
        self.open_prs: dict[str, str] = {}
        self.notes: list[str] = []

    # -- fakes -------------------------------------------------------------
    def _fake_run(self, argv, *a, **kw):
        argv = list(argv)
        if argv and argv[0] == "git":
            return _REAL_RUN(argv, *a, **kw)
        if argv and argv[0] == "gh":
            self.gh_calls.append(argv)
            if argv[1:3] == ["pr", "create"]:
                head = argv[argv.index("--head") + 1]
                self.open_prs[head] = _PR_URL
                return subprocess.CompletedProcess(argv, 0, _PR_URL + "\n", "")
            if argv[1:3] == ["pr", "view"] and argv[3] in self.open_prs:
                return subprocess.CompletedProcess(
                    argv, 0, '{"url": "%s", "state": "OPEN"}' % self.open_prs[argv[3]], "")
            return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _commit(self, name: str) -> None:
        (self.clone / name).write_text(name + "\n", encoding="utf-8")
        _git(self.clone, "add", name)
        _git(self.clone, "commit", "-q", "-m", f"delegate: {name}")

    def _run_dir(self) -> Path:
        return max((d for d in self.runs.iterdir() if d.is_dir()), key=lambda d: d.name)

    def _run(self, payload: dict, stage_effect, *, superseded: bool = False,
             cancel_after_stage: bool = False):
        state = {"stage_ran": False}

        def fake_stage(argv, **kw):
            state["stage_ran"] = True
            return stage_effect(argv)

        def cancel_now():
            return cancel_after_stage and state["stage_ran"]

        def superseded_exit(self_, payload, **kw):
            if not superseded:
                return None
            return runner_mod.ExecOutcome(
                True, "superseded", {runner_mod.superseded_mod.RESULT_KEY: "task closed",
                                     "branch": kw["branch"]})

        pub = mock.Mock(wraps=_REAL_PUBLISH)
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
                mock.patch.object(stages, "RUNS_DIR", self.runs),
                mock.patch.object(stages, "build_stage_argv", return_value=["true"]),
                mock.patch.object(stages, "cleanup_build_daemons", return_value={}),
                mock.patch.object(stages, "remove_worktree"),
                mock.patch.object(stages, "merge_landed", return_value=True),
                mock.patch.object(stages, "no_op_run", return_value=False),
                mock.patch.object(stages, "publish_branch", pub),
                mock.patch.object(stages, "merge_pr", merge),
                mock.patch.object(runner_mod.followups, "append_followups"),
                mock.patch.object(runner_mod, "_cancel_requested_now",
                                  side_effect=cancel_now),
                mock.patch.object(StagedExecutor, "_superseded_exit", superseded_exit),
                mock.patch.object(StagedExecutor, "_account_env", return_value=(None, "")),
                mock.patch.object(StagedExecutor, "_live_sibling_hold", return_value=None),
                mock.patch.object(StagedExecutor, "_acquire_checkout_lease",
                                  return_value=None),
                mock.patch.object(StagedExecutor, "_origin_repo_arg",
                                  return_value=REPO_URL),
                mock.patch.object(StagedExecutor, "_publish_beta", return_value=""),
                mock.patch.object(runner_mod.disk_guard, "ensure_free_space",
                                  return_value={}),
                mock.patch.object(StagedExecutor, "_pipeline_for",
                                  return_value=("delegate",)),
                mock.patch("todo_system.worker.runner_heartbeat_start"),
                mock.patch.object(stages, "run_stage_subprocess", side_effect=fake_stage),
                mock.patch("subprocess.run", side_effect=self._fake_run),
            ):
                st.enter_context(p)
            out = StagedExecutor().execute(msg, _agent(), progress=self.notes.append)
        return out, pub, merge

    def _on_origin(self, branch: str = "worker/t") -> str:
        """The sha origin has for `branch`, "" when it has none."""
        r = _REAL_RUN(["git", "ls-remote", str(self.origin), f"refs/heads/{branch}"],
                      capture_output=True, text=True, check=True)
        return r.stdout.split()[0] if r.stdout.strip() else ""

    def _tip(self, branch: str = "worker/t") -> str:
        return _git(self.clone, "rev-parse", branch)

    def _pr_creates(self) -> list[list[str]]:
        return [c for c in self.gh_calls if c[1:3] == ["pr", "create"]]

    @staticmethod
    def _payload(**kw) -> dict:
        p = {"repo": REPO_URL, "worker_mode": "delegate", "auto_merge": True}
        p.update(kw)
        return p

    # -- stage effects -------------------------------------------------------
    def _commits_no_artifact(self, argv):
        # A delegate that committed but never wrote delegate.md: `missing
        # delegate.md`, the delegate lane's stage FAIL.
        self._commit("work.txt")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _commits_then_times_out(self, argv):
        self._commit("work.txt")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1, output="")

    def _commits_then_crashes(self, argv):
        self._commit("work.txt")
        raise RuntimeError("stage blew up")

    def _commits_and_succeeds(self, argv):
        self._commit("work.txt")
        (self._run_dir() / "delegate.md").write_text("# delegate\n", encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _commits_nothing(self, argv):
        return subprocess.CompletedProcess(argv, 0, "", "")

    def _assert_failed_publish(self, pub, merge):
        self.assertEqual(self._on_origin(), self._tip())
        pub.assert_called_once()
        args, kw = pub.call_args
        self.assertEqual(args[0], self.clone)
        self.assertEqual(args[1], "worker/t")
        self.assertEqual(kw["count_base"], "origin/main")
        self.assertIn("런이 실패했다", kw["body"])
        self.assertIn("자동 머지하지 않음", kw["body"])
        merge.assert_not_called()
        [create] = self._pr_creates()
        self.assertIn("런이 실패했다", create[create.index("--body") + 1])

    # -- the three failure shapes -------------------------------------------
    def test_stage_fail_pushes_the_branch_and_opens_an_unmerged_pr(self):
        out, pub, merge = self._run(self._payload(), self._commits_no_artifact)
        self.assertFalse(out.ok)
        self.assertIn("missing delegate.md", out.summary)   # the real failure stands
        self._assert_failed_publish(pub, merge)
        self.assertEqual(out.payload.get("pr_url"), _PR_URL)
        self.assertFalse(out.payload.get("review_required"))

    def test_stage_timeout_pushes_the_branch_and_opens_an_unmerged_pr(self):
        out, pub, merge = self._run(self._payload(), self._commits_then_times_out)
        self.assertFalse(out.ok)
        self.assertTrue(out.payload.get("timed_out"))
        self.assertIn("timed out", out.summary)
        self._assert_failed_publish(pub, merge)

    def test_other_exception_pushes_the_branch_and_still_propagates(self):
        with self.assertRaisesRegex(RuntimeError, "stage blew up"):
            self._run(self._payload(), self._commits_then_crashes)
        self.assertEqual(self._on_origin(), self._tip())
        [create] = self._pr_creates()
        self.assertIn("런이 실패했다", create[create.index("--body") + 1])

    def test_failed_run_is_never_merged_even_with_auto_merge(self):
        for effect in (self._commits_no_artifact, self._commits_then_times_out):
            with self.subTest(effect=effect.__name__):
                _git(self.clone, "checkout", "-q", "-B", "worker/t", "main")
                out, pub, merge = self._run(self._payload(auto_merge=True), effect)
                self.assertFalse(out.ok)
                merge.assert_not_called()

    def test_failed_run_pr_body_in_english_is_one_english_sentence(self):
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
            out, pub, merge = self._run(self._payload(), self._commits_no_artifact)
        self.assertFalse(out.ok)
        body = pub.call_args.kwargs["body"]
        self.assertIn("This run failed — not auto-merged.", body)
        self.assertEqual(body.count("This run failed"), 1, body)
        self.assertIsNone(_HANGUL.search(body), body)
        merge.assert_not_called()

    def test_failed_run_with_no_commits_pushes_nothing(self):
        out, pub, merge = self._run(self._payload(), self._commits_nothing)
        self.assertFalse(out.ok)
        self.assertEqual(self._on_origin(), "")
        self.assertEqual(self._pr_creates(), [])
        merge.assert_not_called()

    # -- unchanged paths -----------------------------------------------------
    def test_success_path_publishes_once(self):
        out, pub, merge = self._run(self._payload(), self._commits_and_succeeds)
        self.assertTrue(out.ok, out.summary)
        pub.assert_called_once()                        # not again from `finally`
        self.assertNotIn("런이 실패했다", pub.call_args.kwargs["body"])
        merge.assert_called_once()
        self.assertEqual(self._on_origin(), self._tip())

    def test_cancelled_run_publishes_nothing(self):
        out, pub, merge = self._run(self._payload(), self._commits_no_artifact,
                                    cancel_after_stage=True)
        self.assertFalse(out.ok)
        pub.assert_not_called()
        self.assertEqual(self._on_origin(), "")
        self.assertIn("publish: skipped — cancelled by orchestrator", self.notes)

    def test_superseded_run_publishes_nothing(self):
        self._commit("earlier.txt")         # work already on the branch
        out, pub, merge = self._run(self._payload(), self._commits_and_succeeds,
                                    superseded=True)
        pub.assert_not_called()
        merge.assert_not_called()
        self.assertEqual(self._on_origin(), "")

    def test_auto_pipeline_failure_is_not_published_by_the_runner(self):
        out, pub, merge = self._run({"repo": REPO_URL, "auto_merge": True},
                                    self._commits_no_artifact)
        self.assertFalse(out.ok)
        pub.assert_not_called()
        self.assertEqual(self._on_origin(), "")

    # -- re-dispatch of the same slug ----------------------------------------
    def test_redispatch_fast_forwards_and_reuses_the_open_pr(self):
        self._run(self._payload(), self._commits_no_artifact)
        first = self._on_origin()
        self.assertTrue(first)
        # The retry continues origin/<branch> (prepare_external_branch), so its
        # commit sits on top: the push fast-forwards and the open PR is reused.
        out, pub, merge = self._run(
            self._payload(),
            lambda argv: (self._commit("more.txt"),
                          subprocess.CompletedProcess(argv, 0, "", ""))[1])
        self.assertFalse(out.ok)
        self.assertEqual(self._on_origin(), self._tip())
        self.assertNotEqual(self._on_origin(), first)
        self.assertEqual(len(self._pr_creates()), 1)    # no duplicate PR
        merge.assert_not_called()

    def test_redispatch_on_a_diverged_lineage_is_refused_not_forced(self):
        self._run(self._payload(), self._commits_no_artifact)
        first = self._on_origin()
        # A retry whose branch was cut fresh from main: its commit does not
        # contain origin/<branch>, so git refuses the non-fast-forward push.
        _git(self.clone, "checkout", "-q", "-B", "worker/t", "main")
        out, pub, merge = self._run(
            self._payload(),
            lambda argv: (self._commit("other.txt"),
                          subprocess.CompletedProcess(argv, 0, "", ""))[1])
        self.assertFalse(out.ok)
        self.assertEqual(self._on_origin(), first)       # untouched, never forced
        self.assertTrue(any("rejected" in n for n in self.notes), self.notes)
        self.assertEqual(len(self._pr_creates()), 1)
        merge.assert_not_called()


class ProbeToolsTest(unittest.TestCase):
    def test_reports_what_path_lacks(self):
        have = {"git", "gh", "uv", "bash"}
        out = runner_mod.probe_tools(which=lambda t: f"/usr/bin/{t}" if t in have else None)
        self.assertEqual(out["missing"], ["zsh"])
        self.assertIn("zsh", out["probed"])

    def test_env_adds_tools_to_probe(self):
        with mock.patch.dict(os.environ, {runner_mod.PROBE_TOOLS_ENV: "adb, node"}):
            out = runner_mod.probe_tools(which=lambda t: None if t == "adb" else "/x")
        self.assertEqual(out["missing"], ["adb"])
        self.assertIn("node", out["probed"])

    def test_a_broken_probe_reports_nothing_missing(self):
        def boom(_):
            raise RuntimeError("no PATH")
        self.assertEqual(runner_mod.probe_tools(which=boom),
                         {"probed": [], "missing": []})


REMOTE = "desktop-wsl"
DEFAULT = "worker-default"


class _OrchBase(unittest.TestCase):
    """A real Orchestrator + FileMailbox + Ledger, a `"*"` local default and a
    `general`+`heavy` remote, and a shared clone root for the repo."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.uri = f"file://{self.tmp / 'agents'}"
        self.mb = FileMailbox(self.tmp / "agents")
        self.ledger = Ledger(self.tmp / "assignments")
        self.reg = Registry([
            Agent(id=DEFAULT, kind="ai-local", projects=["*"], mailbox=self.uri),
            Agent(id=REMOTE, kind="ai-remote", projects=[],
                  capabilities=["heavy", "general"], concurrency=1, mailbox=self.uri),
        ])
        self.notes: list[str] = []
        self.orch = Orchestrator(self.mb, self.reg, self.ledger,
                                 notify=lambda *a, **k: self.notes.append(a[0] if a else ""),
                                 default_uri=self.uri)
        self.clone = self.tmp / "clone"
        self.clone.mkdir()
        (self.clone / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")  # → heavy
        p = mock.patch.object(repos, "local_path", return_value=self.clone)
        p.start()
        self.addCleanup(p.stop)

    def heartbeat(self, missing=None, **extra):
        """What a remote Runner's `_announce` sends, through the real mailbox."""
        payload = {"mode": "live-staged", "status": "idle",
                   "capabilities": ["heavy", "general"],
                   "slots": {"max": 1, "used": 0}, **extra}
        if missing is not None:
            payload["missing_tools"] = list(missing)
            payload["probed_tools"] = list(runner_mod.RUNNER_PROBE_TOOLS)
        self.mb.send(m.Envelope(to=m.ORCHESTRATOR, frm=REMOTE, type=m.HEARTBEAT,
                                payload=payload))
        self.orch.collect()

    def task(self, slug="app-build", **extra) -> Task:
        return Task(slug, {"summary": slug, "branch": f"worker/{slug}",
                           "repo": REPO_URL, **extra})


class RunnerHeartbeatReachesStateTest(_OrchBase):
    def test_real_runner_announce_lands_in_agent_slots(self):
        r = Runner(self.mb, self.reg.get(REMOTE), mock.Mock(mode="live-staged"),
                   log=lambda *_: None)
        with mock.patch.object(runner_mod, "probe_tools",
                               return_value={"probed": ["git", "zsh"], "missing": ["zsh"]}):
            self.assertTrue(r._announce(1))
        self.orch.collect()
        rec = self.orch.agent_slots()[REMOTE]
        self.assertEqual(rec["missing_tools"], ["zsh"])
        self.assertEqual(rec["probed_tools"], ["git", "zsh"])
        self.assertEqual(self.orch.agent_missing_tools(REMOTE), ["zsh"])

    def test_heartbeat_without_tools_keeps_the_last_report(self):
        self.heartbeat(missing=["zsh"])
        self.heartbeat()                    # an older-code beat: no tool keys
        self.assertEqual(self.orch.agent_missing_tools(REMOTE), ["zsh"])
        self.heartbeat(missing=[])          # zsh installed → cleared
        self.assertEqual(self.orch.agent_missing_tools(REMOTE), [])


class RequiredToolsTest(unittest.TestCase):
    def test_payload_and_repo_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.assertEqual(required_tools({"requires_tools": ["gh"]}, None), {"gh"})
        self.assertEqual(required_tools({"requires_tools": "gh, adb"}, tmp), {"gh", "adb"})
        (tmp / ".macp").mkdir()
        (tmp / ".macp" / "requires_tools").write_text(
            "# the LaunchAgent installer smoke tests\nzsh\n\n", encoding="utf-8")
        self.assertEqual(required_tools({}, tmp), {"zsh"})
        self.assertEqual(required_tools({"requires_tools": ["gh"]}, tmp), {"gh", "zsh"})
        self.assertEqual(required_tools(None, None), set())

    def test_this_repo_declares_zsh(self):
        # The engine's own suite needs zsh (#285); the tracked declaration says so.
        # Copied out of the checkout: there the answer would be origin/main's file,
        # not the one this branch carries.
        root = Path(__file__).resolve().parents[3]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / ".macp").mkdir()
        shutil.copy(root / ".macp" / "requires_tools", tmp / ".macp")
        self.assertEqual(required_tools({}, tmp), {"zsh"})

    def test_loader_carries_requires_tools_only_when_present(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

        def md(name, fm):
            p = tmp / f"{name}.md"
            p.write_text(f"---\nstatus: open\nworker_mode: auto\n{fm}---\n# {name}\n",
                         encoding="utf-8")
            return str(p)

        rows = [_row("lst", md("lst", "requires_tools:\n  - zsh\n  - gh\n")),
                _row("str", md("str", 'requires_tools: "zsh, gh"\n')),
                _row("none", md("none", ""))]
        got = {t.slug: t.payload for t in tasks.load_dispatchable(_make_db(tmp, rows))}
        self.assertEqual(got["lst"]["requires_tools"], ["zsh", "gh"])
        self.assertEqual(got["str"]["requires_tools"], ["zsh", "gh"])
        self.assertNotIn("requires_tools", got["none"])


class DispatchSkipsRunnerLackingToolsTest(_OrchBase):
    """Through the real tick: a heavy task that needs zsh does not go to the
    runner that reported zsh missing — and does go once it reports it present."""

    def _dispatched_to(self, task: Task) -> str:
        _tick(self.orch, [task])
        return self.ledger.load(task.slug).agent_id

    def test_task_needing_a_missing_tool_stays_home(self):
        self.heartbeat(missing=["zsh"])
        self.assertEqual(self._dispatched_to(self.task(requires_tools=["zsh"])), DEFAULT)
        self.assertEqual(self.mb.receive(REMOTE), [])

    def test_repo_declaration_counts_too(self):
        (self.clone / ".macp").mkdir()
        (self.clone / ".macp" / "requires_tools").write_text("zsh\n", encoding="utf-8")
        self.heartbeat(missing=["zsh"])
        self.assertEqual(self._dispatched_to(self.task()), DEFAULT)

    def test_control_runner_with_the_tool_gets_the_task(self):
        self.heartbeat(missing=[])
        self.assertEqual(self._dispatched_to(self.task(requires_tools=["zsh"])), REMOTE)

    def test_control_task_not_needing_it_still_goes_remote(self):
        self.heartbeat(missing=["zsh"])
        self.assertEqual(self._dispatched_to(self.task()), REMOTE)


GENERIC = ("staged pipeline complete (1 stages) — auto_merge did NOT land "
           "(conflict/red check/perm); needs review")


class RemoteResultParkNoteTest(_OrchBase):
    """A fake remote runner's RESULT through the real collect(): the park note
    names the cause HQ can see — the branch missing on origin, the runner's
    missing tools — instead of only the conflict/check/perm guess."""

    def setUp(self):
        super().setUp()
        # A real bare origin stands in for GitHub: ls-remote really runs.
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
                       check=True)
        gh = mock.patch.object(stages, "gh_pr_state", return_value=None)  # no PR
        gh.start()
        self.addCleanup(gh.stop)

    def _push_branch(self, branch: str) -> None:
        work = self.tmp / "work"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(work)],
                       check=True, capture_output=True)
        for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"),
                     ("commit.gpgsign", "false")):
            _git(work, "config", k, v)
        (work / "r.md").write_text("r\n", encoding="utf-8")
        _git(work, "add", "r.md")
        _git(work, "commit", "-q", "-m", "report")
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    def _dispatch_and_reply(self, *, missing=(), frm=REMOTE, summary=GENERIC):
        self.heartbeat(missing=list(missing))
        task = Task("retro", {"summary": "retro", "branch": "worker/retro",
                              "repo": str(self.origin), "heavy": True})
        _tick(self.orch, [task])
        row = self.ledger.load("retro")
        self.assertEqual(row.agent_id, REMOTE)
        self.mb.send(m.Envelope(
            to=m.ORCHESTRATOR, frm=frm, type=m.RESULT, task_id="retro",
            corr_id=row.corr_id,
            payload={"summary": summary, "review_required": True,
                     "branch": "worker/retro", "repo": str(self.origin),
                     "run_dir": "/remote/Worker/runs/20261213T140850-retro"}))
        self.orch.collect()
        return self.ledger.load("retro")

    def test_branch_missing_on_origin_is_named(self):
        row = self._dispatch_and_reply()
        self.assertEqual(row.state, A.AWAITING_HUMAN)
        self.assertTrue(row.last_note.startswith(
            f"{stages.branch_not_on_origin_note()}({REMOTE})"), row.last_note)
        self.assertIn("did NOT land", row.last_note)          # the runner's note stays
        self.assertEqual(row.history[-1]["type"], "remote-park-diagnosis")

    def test_branch_on_origin_keeps_the_runner_note(self):
        self._push_branch("worker/retro")
        row = self._dispatch_and_reply()
        self.assertEqual(row.state, A.AWAITING_HUMAN)
        self.assertEqual(row.last_note, GENERIC)

    def test_runner_missing_tool_is_classified_as_environment(self):
        self._push_branch("worker/retro")
        row = self._dispatch_and_reply(missing=["zsh"])
        self.assertIn(f"러너 환경: {REMOTE}에 zsh 없음", row.last_note)
        self.assertIn("본부 재검증", row.last_note)
        self.assertNotIn(stages.branch_not_on_origin_note(), row.last_note)

    def test_timeout_park_reaches_last_note_by_its_own_words(self):
        # #288's shape from a remote runner: the ledger note says the checks ran
        # out of time, not "conflict/red check/perm".
        self._push_branch("worker/retro")
        timeout = ("staged pipeline complete (2 stages) — auto_merge did NOT land: "
                   f"{stages.merge_blocker_note('timeout')}; needs review")
        row = self._dispatch_and_reply(summary=timeout)
        self.assertEqual(row.state, A.AWAITING_HUMAN)
        self.assertEqual(row.last_note, timeout[:200])
        self.assertIn("시간 상한", row.last_note)
        self.assertNotIn("conflict/red check/perm", row.last_note)

    def test_runner_note_that_already_names_it_is_not_doubled(self):
        own = f"auto_merge did NOT land: {stages.branch_not_on_origin_note()}; needs review"
        with mock.patch.object(stages, "branch_missing_on_origin") as probe:
            row = self._dispatch_and_reply(summary=own)
        probe.assert_not_called()
        self.assertEqual(row.last_note, own)

    def test_local_runner_result_is_not_probed(self):
        row = self.ledger.load("retro")
        self.assertIsNone(row)
        # The same RESULT from the HQ's own runner: its note already says what
        # it saw, and HQ must not spend a network call on it.
        self.heartbeat(missing=[])
        from todo_system.orchestrator.assignment import Assignment
        a = Assignment(task_id="local", agent_id=DEFAULT, corr_id="C1",
                       state=A.DISPATCHED, kind="ai-local")
        self.ledger.save(a)
        self.mb.send(m.Envelope(
            to=m.ORCHESTRATOR, frm=DEFAULT, type=m.RESULT, task_id="local",
            corr_id="C1",
            payload={"summary": GENERIC, "review_required": True,
                     "branch": "worker/local", "repo": str(self.origin)}))
        with mock.patch.object(stages, "branch_missing_on_origin") as probe:
            self.orch.collect()
        probe.assert_not_called()
        self.assertEqual(self.ledger.load("local").last_note, GENERIC)

    # -- UI language ---------------------------------------------------------
    def test_runner_missing_tool_note_in_english_has_no_hangul(self):
        self._push_branch("worker/retro")
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
            row = self._dispatch_and_reply(missing=["zsh"])
        self.assertIn(f"runner environment: {REMOTE} lacks zsh", row.last_note)
        self.assertIn("re-verify on the dispatching host", row.last_note)
        self.assertIsNone(_HANGUL.search(row.last_note), row.last_note)

    def test_branch_missing_note_in_english_has_no_hangul(self):
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
            row = self._dispatch_and_reply()
            expected = f"{stages.branch_not_on_origin_note()}({REMOTE})"
        self.assertTrue(row.last_note.startswith(expected), row.last_note)
        self.assertIsNone(_HANGUL.search(row.last_note), row.last_note)

    # The remote runner writes its note in ITS host's language; the dispatcher
    # may run in the other one. Neither direction adds the note twice.
    def _not_doubled(self, runner_lang: str, hq_lang: str) -> None:
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": runner_lang}):
            own = f"auto_merge did NOT land: {stages.branch_not_on_origin_note()}; needs review"
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": hq_lang}), \
                mock.patch.object(stages, "branch_missing_on_origin") as probe:
            row = self._dispatch_and_reply(summary=own)
        probe.assert_not_called()
        self.assertEqual(row.last_note, own)

    def test_english_runner_note_is_not_doubled_by_a_korean_dispatcher(self):
        self._not_doubled("en", "ko")

    def test_korean_runner_note_is_not_doubled_by_an_english_dispatcher(self):
        self._not_doubled("ko", "en")


_HANGUL = re.compile(r"[\uac00-\ud7a3]")


class RunnerNoteLanguageTest(unittest.TestCase):
    """The runner's human notes resolve in the UI language when composed; the
    machine-read parts (cause codes, `auto_merge did NOT land:`) never change."""

    KO = {
        "timeout": ("검사가 시간 상한 안에 끝나지 않음 — 검증 안 돼 머지 보류"
                    "(러너 시간 부족, 코드 결함 아님)"),
        "conflict": "PR 충돌 — 기본 브랜치와 겹쳐 머지 안 됨",
        "red_check": "검사 실패 — 실패한 검사가 있어 머지 안 됨",
        "perm": "권한 없음 — gh pr merge가 거부됨",
        None: "원인 미상(충돌·검사 실패·권한 중 무엇인지 기록 없음)",
    }

    def test_korean_notes_are_the_old_text(self):
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "ko"}):
            for cause, text in self.KO.items():
                self.assertEqual(stages.merge_blocker_note(cause), text)
            self.assertEqual(stages.merge_blocker_note("bogus"), self.KO[None])
            self.assertEqual(stages.branch_not_on_origin_note(),
                             "브랜치가 원격에 없음 — 러너 push 실패")

    def test_english_notes_have_no_hangul_and_differ(self):
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
            notes = [stages.merge_blocker_note(c) for c in self.KO]
            notes.append(stages.branch_not_on_origin_note())
        for note in notes:
            self.assertIsNone(_HANGUL.search(note), note)
            self.assertNotIn("conflict/red check/perm", note)
        self.assertEqual(len(set(notes)), len(notes), notes)

    def test_names_branch_not_on_origin_sees_both_languages(self):
        for lang in ("ko", "en"):
            with mock.patch.dict(os.environ, {"MACP_LANGUAGE": lang}):
                note = f"x · {stages.branch_not_on_origin_note()}(remote) · y"
            for other in ("ko", "en"):
                with mock.patch.dict(os.environ, {"MACP_LANGUAGE": other}):
                    self.assertTrue(stages.names_branch_not_on_origin(note), (lang, other))
        self.assertFalse(stages.names_branch_not_on_origin(GENERIC))
        self.assertFalse(stages.names_branch_not_on_origin(""))


if __name__ == "__main__":
    unittest.main()
