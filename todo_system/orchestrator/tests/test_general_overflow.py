"""Overflow routing: when the dispatching host's catch-all agent (worker-default)
has no free slot, an ORDINARY task goes to an idle `general` remote instead of
waiting in the queue — and comes back through the heavy fallback path when that
remote goes quiet.

2026-12-11: worker-default 1/1 busy, macbook and desktop-wsl each 0/1, and five
ordinary tasks all waited as `no_slot worker-default`, because _route_decision
only ever looked at a remote for a heavy task.

Every case drives the real `Orchestrator.tick()` (and so the real dispatch pass
and dispatch()) with an injected registry and liveness file; only the sweeps
that read machine state outside the tmp dir are stubbed (test_heavy_routing._tick).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from todo_system.orchestrator import agent_mode, orchestrator
from todo_system.orchestrator import assignment as A
from todo_system.orchestrator import message as m
from todo_system.orchestrator import repos, tasks
from todo_system.orchestrator.assignment import Assignment, Ledger
from todo_system.orchestrator.mailbox import FileMailbox
from todo_system.orchestrator.orchestrator import Orchestrator, Task, overflow_eligible
from todo_system.orchestrator.registry import Agent, Registry
from todo_system.orchestrator.tests.test_heavy_routing import _iso_ago, _tick
from todo_system.tests.test_orchestrator_tasks import _make_db, _row

DEFAULT = "worker-default"
REMOTE = "desktop-wsl"
REMOTE2 = "macbook"
REPO = "https://example.invalid/acme/plain-app.git"


class _Base(unittest.TestCase):
    REMOTE_CAPS = ["general"]          # overflow only: the heavy branch never picks it

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.uri = f"file://{self.tmp / 'agents'}"
        self.mb = FileMailbox(self.tmp / "agents")
        self.ledger = Ledger(self.tmp / "assignments")
        self.reg = self.registry()
        self.orch = Orchestrator(self.mb, self.reg, self.ledger,
                                 notify=lambda *a, **k: None, default_uri=self.uri)
        # A shared clone with NO gradlew → an external-repo task that is not heavy.
        self.clone = self.tmp / "clone"
        self.clone.mkdir()
        for p in (mock.patch.object(repos, "local_path", return_value=self.clone),
                  mock.patch.object(Orchestrator, "_job_state", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def registry(self, *extra: Agent) -> Registry:
        return Registry([
            Agent(id=DEFAULT, kind="ai-local", projects=["*"], concurrency=1,
                  capabilities=["general"], mailbox=self.uri),
            Agent(id=REMOTE, kind="ai-remote", projects=[], capabilities=list(self.REMOTE_CAPS),
                  concurrency=1, mailbox=self.uri),
            *extra,
        ])

    # -- fixtures -------------------------------------------------------------
    def seen(self, agent_id: str, age_s: float | None) -> None:
        p = self.tmp / "_state" / "agent_seen.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        if age_s is None:
            data.pop(agent_id, None)
        else:
            data[agent_id] = _iso_ago(age_s)
        p.write_text(json.dumps(data), encoding="utf-8")

    def hq_full(self) -> None:
        """worker-default 1/1 in use (an ACCEPTED run of another task)."""
        self.ledger.save(Assignment(task_id="hq-busy", agent_id=DEFAULT, corr_id="c0",
                                    state=A.IN_PROGRESS, kind="ai-local",
                                    payload={"repo": "https://example.invalid/o.git"}))

    def hq_free(self) -> None:
        row = self.ledger.load("hq-busy")
        row.state = A.DONE
        self.ledger.save(row)

    def task(self, slug: str = "plain", **extra) -> Task:
        return Task(slug, {"summary": slug, "branch": f"worker/{slug}",
                           "repo": REPO, **extra})

    def assign_envs(self, agent_id: str) -> list[m.Envelope]:
        return [e for e in self.mb.receive(agent_id) if e.type == m.TASK_ASSIGN]

    def wait_row(self, task_list, slug: str) -> dict:
        return {r["slug"]: r for r in self.orch.queue_snapshot(task_list)}[slug]


class OverflowDispatchTest(_Base):
    def test_full_hq_sends_an_ordinary_task_to_the_idle_general_remote(self):
        # ① HQ 1/1 + remote 0/1 → the remote takes it; fallback = worker-default.
        self.hq_full()
        self.seen(REMOTE, 60)
        t = self.task()
        res = _tick(self.orch, [t])
        self.assertEqual([a.task_id for a in res["dispatched"]], ["plain"])
        [env] = self.assign_envs(REMOTE)
        self.assertNotIn("requires", env.payload)        # an ordinary task: no `heavy`
        self.assertEqual(env.payload, t.payload)
        self.assertEqual(self.assign_envs(DEFAULT), [])
        row = self.ledger.load("plain")
        self.assertEqual((row.agent_id, row.kind, row.fallback_agent),
                         (REMOTE, "ai-remote", DEFAULT))

    def test_free_hq_slot_keeps_the_task_on_hq(self):
        # ② Overflow only when HQ is full.
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task()])
        self.assertEqual([e.task_id for e in self.assign_envs(DEFAULT)], ["plain"])
        self.assertEqual(self.assign_envs(REMOTE), [])
        row = self.ledger.load("plain")
        self.assertEqual((row.agent_id, row.fallback_agent), (DEFAULT, ""))

    def test_one_free_remote_slot_takes_one_task_the_rest_wait(self):
        self.hq_full()
        self.seen(REMOTE, 60)
        ts = [self.task("a1"), self.task("a2")]
        res = _tick(self.orch, ts)
        self.assertEqual([a.task_id for a in res["dispatched"]], ["a1"])
        self.assertIsNone(self.ledger.load("a2"))
        self.assertEqual(self.wait_row(ts, "a2")["wait"], "no_slot")

    def test_remote_in_game_mode_leaves_the_task_waiting_for_hq(self):
        # ③ A game remote counts as offline: the task waits for HQ's slot.
        self.hq_full()
        self.seen(REMOTE, 60)
        agent_mode.set_mode(self.orch._agent_mode_path(), REMOTE, "game")
        t = self.task()
        res = _tick(self.orch, [t])
        self.assertEqual(res["dispatched"], [])
        self.assertIsNone(self.ledger.load("plain"))
        self.assertEqual(self.assign_envs(REMOTE), [])
        row = self.wait_row([t], "plain")
        self.assertEqual(row["wait"], "no_slot")
        self.assertIn(DEFAULT, row["wait_text"])

    def test_offline_remote_leaves_the_task_waiting_for_hq(self):
        self.hq_full()
        self.seen(REMOTE, 1000)
        res = _tick(self.orch, [self.task()])
        self.assertEqual(res["dispatched"], [])
        self.assertEqual(self.assign_envs(REMOTE), [])

    def test_never_overflowed_tasks_wait_for_hq(self):
        # ④ vault task · long_job · local_only · decision → wait for HQ.
        self.hq_full()
        self.seen(REMOTE, 60)
        vault = Task("vault-task", {"summary": "v", "branch": "worker/vault-task"})
        ts = [vault,
              self.task("lj", long_job={"cmd": "python collect.py"}),
              self.task("local", local_only=True),
              self.task("decide", tags=["todo", "decision"]),
              self.task("decide2", needs_decision=True)]
        res = _tick(self.orch, ts)
        self.assertEqual(res["dispatched"], [])
        self.assertEqual(self.assign_envs(REMOTE), [])
        for t in ts:
            self.assertIsNone(self.ledger.load(t.slug), t.slug)
            self.assertEqual(self.wait_row(ts, t.slug)["wait"], "no_slot", t.slug)

    def test_only_the_catch_all_owner_overflows(self):
        reg = self.registry(Agent(id="godot-box", kind="ai-local", projects=["game-*"],
                                  concurrency=1, mailbox=self.uri))
        orch = Orchestrator(self.mb, reg, self.ledger, notify=lambda *a, **k: None,
                            default_uri=self.uri)
        self.ledger.save(Assignment(task_id="game-0", agent_id="godot-box", corr_id="g0",
                                    state=A.IN_PROGRESS, kind="ai-local",
                                    payload={"repo": "https://example.invalid/g.git"}))
        self.seen(REMOTE, 60)
        res = _tick(orch, [self.task("game-1")])
        self.assertEqual(res["dispatched"], [])
        self.assertEqual(self.assign_envs(REMOTE), [])

    def test_queue_view_shows_the_remote_not_no_slot(self):
        # The queue view (cli queue · dashboard) runs the same route decision.
        self.hq_full()
        self.seen(REMOTE, 60)
        t = self.task()
        row = self.wait_row([t], "plain")
        self.assertEqual(row["wait"], "next_tick")
        self.assertIn(REMOTE, row["wait_text"])
        self.assertNotIn(DEFAULT, row["wait_text"])


class RepoLocalOnlyTest(_Base):
    """A repo whose shared clone declares `.macp/local_only` (the engine repo)
    never overflows — #288 (2026-12-13) went to macbook this way and its full
    pytest overran the remote's tool cap. Heavy routing ignores the file."""

    REMOTE_CAPS = ["general", "heavy"]      # desktop-wsl / macbook as registered

    def declare_local_only(self) -> None:
        (self.clone / ".macp").mkdir(exist_ok=True)
        (self.clone / ".macp" / "local_only").write_text("# engine repo\n",
                                                         encoding="utf-8")

    def test_engine_repo_task_waits_for_hq_instead_of_overflowing(self):
        self.declare_local_only()
        self.hq_full()
        self.seen(REMOTE, 60)
        t = self.task("engine-quick", worker_mode="quick")
        res = _tick(self.orch, [t])
        self.assertEqual(res["dispatched"], [])
        self.assertEqual(self.assign_envs(REMOTE), [])
        self.assertIsNone(self.ledger.load("engine-quick"))
        row = self.wait_row([t], "engine-quick")
        self.assertEqual(row["wait"], "no_slot")
        self.assertIn(DEFAULT, row["wait_text"])
        # The slot frees → it runs on HQ.
        self.hq_free()
        res = _tick(self.orch, [t])
        self.assertEqual([a.task_id for a in res["dispatched"]], ["engine-quick"])
        self.assertEqual(self.ledger.load("engine-quick").agent_id, DEFAULT)

    def test_engine_repo_delegate_task_is_not_a_remote_candidate(self):
        self.declare_local_only()
        self.hq_full()
        self.seen(REMOTE, 60)
        t = self.task("engine-delegate", worker_mode="delegate")
        self.assertEqual(self.orch.route(t.slug, t.payload).id, DEFAULT)

    def test_engine_repo_heavy_task_still_goes_remote(self):
        self.declare_local_only()
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task("engine-heavy", heavy=True)])
        [env] = self.assign_envs(REMOTE)
        self.assertEqual(env.payload["requires"], ["heavy"])
        self.assertEqual(self.ledger.load("engine-heavy").fallback_agent, DEFAULT)

    def test_repo_without_the_file_still_overflows(self):
        self.hq_full()
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task()])
        self.assertEqual([e.task_id for e in self.assign_envs(REMOTE)], ["plain"])

    def test_this_repo_declares_local_only(self):
        # The engine repo itself carries the declaration — without it the
        # routing rule above never applies to the tasks it exists for.
        root = Path(__file__).resolve().parents[3]
        self.assertTrue((root / "pyproject.toml").is_file(), root)
        self.assertTrue((root / ".macp" / "local_only").is_file())


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True).stdout


class StaleSharedCloneTest(_Base):
    """The shared clone's working tree is behind origin/main (per-run worktrees
    never move it): what counts is the declaration on origin's default branch.

    2026-12-24: the engine's clone sat 416 commits behind, its tree had no
    `.macp/`, and engine tasks overflowed to macbook. A real clone, the real tick."""

    REMOTE_CAPS = ["general", "heavy"]

    def setUp(self):
        super().setUp()
        self.upstream = self.tmp / "upstream"
        self.upstream.mkdir()
        _git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "README.md").write_text("r\n", encoding="utf-8")

    def commit(self, **files: str | None) -> None:
        """One upstream commit; `files` = name under `.macp/` → text (None = delete)."""
        for name, text in files.items():
            f = self.upstream / ".macp" / name
            if text is None:
                f.unlink()
            else:
                f.parent.mkdir(exist_ok=True)
                f.write_text(text, encoding="utf-8")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-q", "--allow-empty", "-m", "c")

    def clone_then(self, **files: str | None) -> None:
        """Clone now, commit `files` upstream, fetch: the tree stays behind."""
        self.clone.rmdir()
        _git(self.tmp, "clone", "-q", str(self.upstream), str(self.clone))
        self.commit(**files)
        _git(self.clone, "fetch", "-q", "origin")
        self.assertNotEqual(_git(self.clone, "rev-parse", "HEAD"),
                            _git(self.clone, "rev-parse", "origin/main"))

    def missing_tools(self, *tools: str) -> None:
        self.mb.send(m.Envelope(to=m.ORCHESTRATOR, type=m.HEARTBEAT, frm=REMOTE,
                                payload={"slots": {"max": 1, "used": 0},
                                         "missing_tools": list(tools)}))
        self.orch.collect()

    def ready(self) -> None:
        self.hq_full()
        self.seen(REMOTE, 60)

    def assert_waits_for_hq(self, t: Task) -> None:
        res = _tick(self.orch, [t])
        self.assertEqual([a.agent_id for a in res["dispatched"]], [])
        self.assertEqual(self.assign_envs(REMOTE), [])
        self.assertEqual(self.wait_row([t], t.slug)["wait"], "no_slot")

    def assert_overflows(self, t: Task) -> None:
        _tick(self.orch, [t])
        self.assertEqual([e.task_id for e in self.assign_envs(REMOTE)], [t.slug])

    def test_local_only_on_origin_main_waits_for_hq(self):
        self.commit()
        self.clone_then(local_only="# engine\n")
        self.assertFalse((self.clone / ".macp").exists())
        head = _git(self.clone, "rev-parse", "HEAD")
        self.ready()
        t = self.task()
        self.assert_waits_for_hq(t)
        self.hq_free()
        _tick(self.orch, [t])
        self.assertEqual(self.ledger.load("plain").agent_id, DEFAULT)
        # Routing only looked: the shared clone is where it was.
        self.assertEqual(_git(self.clone, "rev-parse", "HEAD"), head)
        self.assertEqual(_git(self.clone, "status", "--porcelain"), "")

    def test_requires_tools_on_origin_main_skips_the_remote(self):
        self.commit()
        self.clone_then(requires_tools="# smoke tests\nzsh\n")
        self.ready()
        self.missing_tools("zsh")
        self.assert_waits_for_hq(self.task())
        self.missing_tools()                      # zsh installed → it goes
        self.assert_overflows(self.task())

    def test_requires_tools_on_origin_main_counts_for_a_heavy_task(self):
        self.commit()
        self.clone_then(requires_tools="zsh\n")
        self.seen(REMOTE, 60)
        self.missing_tools("zsh")
        _tick(self.orch, [self.task("hv", heavy=True)])
        self.assertEqual(self.ledger.load("hv").agent_id, DEFAULT)

    def test_heavy_task_of_a_local_only_repo_still_goes_remote(self):
        self.commit()
        self.clone_then(local_only="")
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task("hv", heavy=True)])
        [env] = self.assign_envs(REMOTE)
        self.assertEqual(env.payload["requires"], ["heavy"])

    def test_files_deleted_on_origin_main_declare_nothing(self):
        self.commit(local_only="", requires_tools="zsh\n")
        self.clone_then(local_only=None, requires_tools=None)
        self.assertTrue((self.clone / ".macp" / "local_only").is_file())
        self.ready()
        self.missing_tools("zsh")
        self.assert_overflows(self.task())

    def test_default_branch_other_than_main(self):
        _git(self.upstream, "checkout", "-q", "-b", "trunk")
        self.commit()
        self.clone.rmdir()
        _git(self.tmp, "clone", "-q", str(self.upstream), str(self.clone))
        self.commit(local_only="")
        _git(self.clone, "fetch", "-q", "origin")
        self.ready()
        self.assert_waits_for_hq(self.task())

    def test_no_origin_head_reads_origin_main(self):
        self.commit()
        self.clone_then(local_only="")
        _git(self.clone, "remote", "set-head", "origin", "--delete")
        self.ready()
        self.assert_waits_for_hq(self.task())

    def test_repo_without_origin_reads_its_working_tree(self):
        _git(self.clone, "init", "-q", "-b", "main")
        (self.clone / ".macp").mkdir()
        (self.clone / ".macp" / "local_only").write_text("", encoding="utf-8")
        self.ready()
        self.assert_waits_for_hq(self.task())

    def _fake_git(self, body: str) -> None:
        bindir = self.tmp / "bin"
        bindir.mkdir()
        (bindir / "git").write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bindir / "git").chmod(0o755)
        p = mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)

    def test_failing_git_falls_back_to_the_working_tree(self):
        self.commit(local_only="")
        self.clone_then(local_only=None)          # tree: declared, origin: not
        self.ready()
        self._fake_git("exit 128")
        self.assert_waits_for_hq(self.task())

    def test_hung_git_falls_back_within_one_short_timeout(self):
        self.commit(local_only="")
        self.clone_then(local_only=None)
        self.ready()
        self._fake_git("exec sleep 60")
        self.assertLessEqual(orchestrator.ROUTING_GIT_TIMEOUT_S, 5)
        with mock.patch.object(orchestrator, "ROUTING_GIT_TIMEOUT_S", 0.3):
            t0 = time.monotonic()
            res = _tick(self.orch, [self.task("a1"), self.task("a2"), self.task("a3")])
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(res["dispatched"], [])

    def test_one_read_per_repo_and_tick_and_no_network(self):
        self.commit()
        self.clone_then(requires_tools="zsh\n")
        self.ready()
        self.missing_tools("zsh")
        calls: list[list[str]] = []
        real = subprocess.run

        def spy(args, *a, **kw):
            if args[0] == "git" and str(self.clone) in args:
                calls.append(list(args))
            return real(args, *a, **kw)

        ts = [self.task(f"t{i}") for i in range(4)]
        with mock.patch.object(orchestrator.subprocess, "run", spy):
            _tick(self.orch, ts)
            self.assertEqual([c[3] for c in calls], ["ls-tree", "cat-file"])
            # The next tick reads again: a fetch in between must count.
            self.commit(requires_tools=None)
            _git(self.clone, "fetch", "-q", "origin")
            calls.clear()
            res = _tick(self.orch, ts)
        self.assertEqual([c[3] for c in calls], ["ls-tree"])
        self.assertEqual([a.agent_id for a in res["dispatched"]], [REMOTE])


class OverflowFallbackTest(_Base):
    """⑤ An overflowed task comes back to worker-default like a heavy one."""

    def _overflow(self) -> Assignment:
        self.hq_full()
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task()])
        row = self.ledger.load("plain")
        self.assertEqual((row.agent_id, row.fallback_agent), (REMOTE, DEFAULT))
        return row

    def _reply(self, row: Assignment, typ: str, payload=None, frm=REMOTE):
        self.mb.send(m.Envelope(to=m.ORCHESTRATOR, type=typ, frm=frm,
                                task_id=row.task_id, corr_id=row.corr_id,
                                payload=payload or {}))

    def _assert_back_on_hq(self, before: Assignment, reason: str) -> Assignment:
        row = self.ledger.load("plain")
        self.assertEqual((row.agent_id, row.kind, row.state),
                         (DEFAULT, "ai-local", A.DISPATCHED))
        self.assertEqual(row.rerouted_from["agent"], REMOTE)
        self.assertEqual(row.rerouted_from["reason"], reason)
        self.assertEqual(row.fallback_agent, "")
        self.assertEqual(row.refail_count, before.refail_count)
        cancels = [e for e in self.mb.receive(REMOTE) if e.type == m.CANCEL]
        self.assertEqual([e.corr_id for e in cancels], [before.corr_id])
        [env] = self.assign_envs(DEFAULT)
        self.assertEqual(env.corr_id, row.corr_id)
        self.assertNotIn("requires", env.payload)
        return row

    def test_stale_remote_brings_the_task_back_to_hq(self):
        row = self._overflow()
        self._reply(row, m.ACCEPT)
        _tick(self.orch, [self.task()], live=("collect",))
        self.assertEqual(self.ledger.load("plain").state, A.ACCEPTED)
        self.hq_free()
        self.seen(REMOTE, 1000)                     # went quiet mid-run
        before = self.ledger.load("plain")
        res = _tick(self.orch, [self.task()])
        self.assertEqual([a.task_id for a in res["rerouted"]], ["plain"])
        self._assert_back_on_hq(before, "agent-stale")

    def test_accept_timeout_brings_the_task_back_to_hq(self):
        row = self._overflow()
        self.hq_free()
        t0 = dt.datetime.fromisoformat(row.updated_ts).timestamp()
        res = _tick(self.orch, [self.task()], now=t0 + 601)
        self.assertEqual([a.task_id for a in res["rerouted"]], ["plain"])
        self._assert_back_on_hq(row, "accept-timeout")

    def test_game_mode_brings_the_task_back_to_hq(self):
        row = self._overflow()
        self.hq_free()
        agent_mode.set_mode(self.orch._agent_mode_path(), REMOTE, "game")
        _tick(self.orch, [self.task()])
        self._assert_back_on_hq(row, "paused:game")

    def test_rejected_task_is_never_overflowed_again(self):
        # A remote REJECTed it: back to HQ (full → the queue), and not out to the
        # other idle general remote either — it waits for HQ's slot.
        self.reg = self.registry(Agent(id=REMOTE2, kind="ai-remote", projects=[],
                                       capabilities=["general"], concurrency=1,
                                       mailbox=self.uri))
        self.orch = Orchestrator(self.mb, self.reg, self.ledger,
                                 notify=lambda *a, **k: None, default_uri=self.uri)
        self.seen(REMOTE2, 60)
        row = self._overflow()
        self._reply(row, m.REJECT, {"reason": "missing capability"})
        _tick(self.orch, [self.task()], live=("collect",))
        _tick(self.orch, [self.task()])
        back = self.ledger.load("plain")
        self.assertTrue(A.is_requeued(back))
        self.assertEqual(back.rerouted_from["reason"], "rejected")
        self.seen(REMOTE, 60)
        self.seen(REMOTE2, 60)
        res = _tick(self.orch, [self.task()])
        self.assertEqual(res["dispatched"], [])
        self.assertEqual(self.assign_envs(REMOTE2), [])
        self.assertEqual(self.wait_row([self.task()], "plain")["wait"], "no_slot")
        self.hq_free()
        res = _tick(self.orch, [self.task()])
        self.assertEqual([a.task_id for a in res["dispatched"]], ["plain"])
        self.assertEqual(self.ledger.load("plain").agent_id, DEFAULT)


class HeavyStillHeavyTest(_Base):
    """⑥ With `general` and `heavy` on the same remote, a heavy task still goes
    out as heavy (envelope `requires: [heavy]`), HQ full or not."""

    REMOTE_CAPS = ["general", "heavy"]

    def test_heavy_task_keeps_requires_heavy(self):
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task("hv", heavy=True)])
        [env] = self.assign_envs(REMOTE)
        self.assertEqual(env.payload["requires"], ["heavy"])
        self.assertEqual(self.ledger.load("hv").fallback_agent, DEFAULT)

    def test_overflowed_task_on_a_heavy_remote_carries_no_requires(self):
        self.hq_full()
        self.seen(REMOTE, 60)
        _tick(self.orch, [self.task()])
        [env] = self.assign_envs(REMOTE)
        self.assertNotIn("requires", env.payload)


class OverflowEligibleTableTest(unittest.TestCase):
    def test_table(self):
        rejected = Assignment(task_id="x", agent_id=DEFAULT, corr_id="c",
                              rerouted_from={"agent": REMOTE, "reason": "rejected"})
        rejected_then_stale = Assignment(
            task_id="x", agent_id=DEFAULT, corr_id="c",
            rerouted_from={"agent": REMOTE2, "reason": "agent-stale"},
            history=[{"type": "rerouted", "reason": "rejected", "agent": REMOTE}])
        timed_out = Assignment(task_id="x", agent_id=DEFAULT, corr_id="c",
                               rerouted_from={"agent": REMOTE, "reason": "accept-timeout"})
        cases = [
            ({"repo": REPO}, None, True),
            ({"repo": REPO}, timed_out, True),
            ({}, None, False),                                     # vault task
            ({"repo": REPO, "long_job": {"cmd": "x"}}, None, False),
            ({"repo": REPO, "local_only": True}, None, False),
            ({"repo": REPO, "local_only": "true"}, None, False),
            ({"repo": REPO, "local_only": False}, None, True),
            ({"repo": REPO, "tags": ["decision"]}, None, False),
            ({"repo": REPO, "tags": "todo,decision"}, None, False),
            ({"repo": REPO, "needs_decision": True}, None, False),
            ({"repo": REPO}, rejected, False),
            ({"repo": REPO}, rejected_then_stale, False),
            (None, None, False),
        ]
        for payload, existing, want in cases:
            with self.subTest(payload=payload, existing=existing):
                self.assertIs(overflow_eligible(payload, existing), want)

    def test_repo_dir_declaration(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        plain = tmp / "plain"
        plain.mkdir()
        engine = tmp / "engine"
        (engine / ".macp").mkdir(parents=True)
        (engine / ".macp" / "local_only").write_text("", encoding="utf-8")
        self.assertTrue(overflow_eligible({"repo": REPO}, repo_dir=plain))
        self.assertTrue(overflow_eligible({"repo": REPO}, repo_dir=None))
        self.assertTrue(overflow_eligible({"repo": REPO}, repo_dir=tmp / "absent"))
        self.assertFalse(overflow_eligible({"repo": REPO}, repo_dir=engine))


class LocalOnlyLoaderWiringTest(unittest.TestCase):
    """`local_only: true` reaches the dispatch payload through the REAL loader."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _md(self, name: str, fm: str) -> str:
        p = self.tmp / f"{name}.md"
        p.write_text(f"---\nstatus: open\nworker_mode: auto\nrepo: \"{REPO}\"\n{fm}---\n"
                     f"# {name}\n", encoding="utf-8")
        return str(p)

    def test_loader_carries_local_only_only_when_true(self):
        rows = [_row("on", self._md("on", "local_only: true\n")),
                _row("off", self._md("off", "local_only: false\n")),
                _row("none", self._md("none", ""))]
        got = {t.slug: t.payload
               for t in tasks.load_dispatchable(_make_db(self.tmp, rows))}
        self.assertIs(got["on"]["local_only"], True)
        self.assertNotIn("local_only", got["off"])
        self.assertNotIn("local_only", got["none"])
        self.assertFalse(overflow_eligible(got["on"]))
        self.assertTrue(overflow_eligible(got["none"]))


if __name__ == "__main__":
    unittest.main()
