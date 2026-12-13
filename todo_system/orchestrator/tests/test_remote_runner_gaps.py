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
        root = Path(__file__).resolve().parents[3]
        self.assertTrue((root / ".macp" / "requires_tools").is_file())
        self.assertEqual(required_tools({}, root), {"zsh"})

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
            f"{stages.BRANCH_NOT_ON_ORIGIN_NOTE}({REMOTE})"), row.last_note)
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
        self.assertNotIn(stages.BRANCH_NOT_ON_ORIGIN_NOTE, row.last_note)

    def test_runner_note_that_already_names_it_is_not_doubled(self):
        own = f"auto_merge did NOT land: {stages.BRANCH_NOT_ON_ORIGIN_NOTE}; needs review"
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


if __name__ == "__main__":
    unittest.main()
