"""The auto-merge path of a light or standard task — `StagedExecutor._execute`, for real.

D5 removed the per-repo quick-verify gate. What it did for a light or standard
task (judge whether the tree may merge, then merge it) is back with the path
every auto-merge run always had: an individual full Verify, then the Report
stage merges and the runner's landed gate confirms it. A vault may still hold
that gate's old config file, so the test writes one that registers this repo
and pins that it changes nothing: the verify prompt carries no QUICK mode, the
report stage is told `auto_merge: true`, the merge is checked, and the RESULT
carries no key of the deleted feature.

The pipeline is not mocked: branch prep and the implement checkpoint push are
real git against a throwaway bare origin, and the real
`ClaudeAgentBackend.run_stage` builds each stage through `build_stage_argv`.
Only that builder is swapped, for a stub that records the keywords it was
handed, renders the REAL prompt from them and returns a `/bin/sh` that writes
the stage's artifact. Nothing leaves tmp_path, and the global git config is
switched off for the test.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from todo_system.orchestrator import beta_publish, repos, stages
from todo_system.orchestrator import message as m
from todo_system.orchestrator.registry import Agent
from todo_system.orchestrator.runner import StagedExecutor

REPO_URL = "https://example.test/acme/lightrepo.git"
PR_URL = "https://example.test/acme/lightrepo/pull/7"
SLUG = "light-task"
# The deleted gate's per-repo config file, as a vault may still hold it (D5).
LEFTOVER_CONFIG_REL = Path(".macp") / "batch_gate.json"
LEFTOVER_CONFIG = {"enabled": True,
                   "repos": {"lightrepo": {"full_gate": [["./gradlew", ":app:testDebugUnitTest"]]}}}

VERIFY_PASS = "---\noverall_status: pass\nconfidence: medium\n---\n\n# verify\n"
REPORT_PASS = f"---\noverall_status: pass\nmerged: true\npr_url: {PR_URL}\n---\n\n# report\n"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(cwd), *args],
                          check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _identify(repo: Path) -> None:
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "t")


class _Sandbox:
    """A bare origin, a clone the run works in, and a vault stand-in — plus the
    stage stub. `execute()` runs one dispatch through the real `_execute`."""

    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        self.monkeypatch = monkeypatch
        # No global/system git config: a host-wide hooksPath or commit signing
        # must not decide whether these tests pass.
        (tmp / "gitconfig").write_text("", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp / "gitconfig"))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

        self.origin = tmp / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.origin)],
                       check=True, capture_output=True)
        self.seed = tmp / "seed"
        subprocess.run(["git", "clone", str(self.origin), str(self.seed)],
                       check=True, capture_output=True)
        _identify(self.seed)
        self.publish_to_main("main.txt", "v1\n")
        self.clone = tmp / "clone"
        subprocess.run(["git", "clone", str(self.origin), str(self.clone)],
                       check=True, capture_output=True)
        _identify(self.clone)

        # The vault stand-in: stages run with cwd = the vault and it is
        # restore_main'd, so it has to be a git repo with a `main`.
        self.vault = tmp / "vault"
        subprocess.run(["git", "init", "-b", "main", str(self.vault)],
                       check=True, capture_output=True)
        _identify(self.vault)
        (self.vault / "seed.txt").write_text("x", encoding="utf-8")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-m", "init")
        self.runs = tmp / "runs"
        self.runs.mkdir()
        monkeypatch.setattr(stages, "_VAULT_DATA_ROOT", self.vault)
        monkeypatch.setattr(stages, "RUNS_DIR", self.runs)

        # The real prompt is rendered in the stub below, so pin what it would
        # otherwise resolve from the host: the model ladder, effort and MCP server.
        monkeypatch.setattr(stages, "stage_model", lambda stage="implement", tier=None: "MODEL")
        monkeypatch.setattr(stages, "stage_effort", lambda stage="implement", tier=None: "EFFORT")
        monkeypatch.setattr(stages, "browser_mcp_server", lambda stage: None)

        self.artifacts = {"verify": VERIFY_PASS, "report": REPORT_PASS}
        self.implement_commits = True      # the implement stub commits one file
        self.implement_text = "changed"    # …with this content (a re-run needs new bytes)
        self.calls: list[tuple[str, dict]] = []
        self.prompts: dict[str, str] = {}
        self.lines: list[str] = []
        self._real_build = stages.build_stage_argv
        monkeypatch.setattr(stages, "build_stage_argv", self._stub_argv)

        self.merge_landed = mock.Mock(return_value=True)
        monkeypatch.setattr(stages, "merge_landed", self.merge_landed)
        monkeypatch.setattr(repos, "ensure_worktree", lambda *a, **k: self.clone)
        monkeypatch.setattr(stages, "remove_worktree", mock.Mock(return_value=False))
        monkeypatch.setattr(stages, "record_related", lambda *a, **k: None)
        monkeypatch.setattr(beta_publish, "repo_config", lambda *a, **k: None)
        monkeypatch.setattr(StagedExecutor, "_account_env",
                            staticmethod(lambda msg, repo, **k: (None, "")))
        monkeypatch.setattr(StagedExecutor, "_live_sibling_hold",
                            staticmethod(lambda msg, agent: None))
        # Belt and braces: the clone is not an app repo, but no test may ever
        # reach the billed emulator node.
        monkeypatch.setattr(StagedExecutor, "_app_screen_check",
                            lambda self, *a, **k: None)

    # -- setup helpers -----------------------------------------------------
    def publish_to_main(self, rel: str, text: str) -> None:
        """Commit one file on origin/main (branch prep cuts the run's branch there)."""
        path = self.seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        _git(self.seed, "add", "-A")
        _git(self.seed, "commit", "-m", f"add {rel}")
        _git(self.seed, "push", "origin", "main")

    def write_leftover_config(self) -> None:
        """Commit the old config into the vault stand-in — committed, so the
        run's restore_main cannot drop it before anything reads the vault."""
        path = self.vault / LEFTOVER_CONFIG_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(LEFTOVER_CONFIG), encoding="utf-8")
        _git(self.vault, "add", "-A")
        _git(self.vault, "commit", "-m", "leftover gate config")

    # -- the stage stub ----------------------------------------------------
    def _stub_argv(self, stage, **kw):
        self.calls.append((stage, dict(kw)))
        self.prompts[stage] = self._real_build(stage, **kw)[2]
        artifact = Path(kw["run_dir"]) / stages.STAGE_ARTIFACT[stage]
        script = (f"printf '%s' {shlex.quote(self.artifacts.get(stage, 'ok'))} "
                  f"> {shlex.quote(str(artifact))}")
        if stage == "implement" and self.implement_commits:
            clone = shlex.quote(str(self.clone))
            script = (f"printf %s {shlex.quote(self.implement_text)} > {clone}/impl.txt "
                      f"&& git -C {clone} add impl.txt "
                      f"&& git -C {clone} commit -q -m implement && {script}")
        return ["/bin/sh", "-c", script]

    # -- run + read back ---------------------------------------------------
    def execute(self, **payload_extra):
        payload = {"repo": REPO_URL, "worker_mode": "auto", "auto_merge": True,
                   "task_path": "", **payload_extra}
        msg = m.Envelope(to="w", type=m.TASK_ASSIGN, task_id=SLUG, corr_id="C",
                         payload=payload)
        agent = Agent(id="w", kind="ai-local", capabilities=["git"], repo="~/Worker/x")
        return StagedExecutor().execute(msg, agent, self.lines.append)

    def kw(self, stage: str) -> dict:
        [kwargs] = [k for s, k in self.calls if s == stage]
        return kwargs

    def stages_run(self) -> list[str]:
        return [s for s, _ in self.calls]


@pytest.fixture
def box(tmp_path, monkeypatch) -> _Sandbox:
    return _Sandbox(tmp_path, monkeypatch)


@pytest.mark.parametrize("tier", ["light", "standard"])
def test_leftover_gate_config_keeps_full_verify_and_report_merge(box, tier):
    box.write_leftover_config()
    out = box.execute(model_tier=tier)
    assert out.ok, out.summary
    assert box.stages_run() == list(stages.STAGES_AUTO)
    # an individual full Verify: no QUICK instruction reached the verify stage
    assert "Verify mode: QUICK" not in box.prompts["verify"]
    assert "**Batch gate**" not in box.prompts["report"]
    # the Report stage merges, and the runner's landed gate checks it
    assert box.kw("verify")["auto_merge"] is True
    assert box.kw("report")["auto_merge"] is True
    assert "- auto_merge: `true`" in box.prompts["report"]
    box.merge_landed.assert_called_once()
    assert out.payload["review_required"] is False
    assert out.payload["pr_url"] == PR_URL
    # the RESULT carries no key of the deleted feature
    assert [k for k in out.payload if k.startswith("batch")] == []


# -- a re-run whose branch still has an OLDER merged PR -----------------------
#
# `gh pr view <branch>` answers about the branch's latest PR, whatever run opened
# it. A task run again after its PR merged reuses the branch name, so until the
# new PR exists that answer is about the old one. These runs use the real
# `merge_landed` and `branch_missing_on_origin`, and a fake `gh` on PATH.

BRANCH = f"worker/{SLUG}"
OLD_MERGED_AT = "2026-01-02T03:04:05Z"      # before every commit these tests make
OLD_HEAD = "1" * 40                          # the old PR's head: not in this clone
REPORT_NO_PR = "---\noverall_status: pass\nmerged: no\npr_url: null\n---\n\n# report\n"
DELEGATE_PASS = "---\nstatus: pass\n---\n\n# delegate\n"

# `pr view` prints the branch's PR if there is one. `pr create` and `pr merge`
# fail. With $GH_DIR/no-head present, a query that asks for `headRefOid` fails
# too: the hiccup that hits only the second question.
FAKE_GH = """#!/bin/sh
[ "$1 $2" = "pr view" ] || { echo "$1 $2: refused" >&2; exit 1; }
case "$*" in *headRefOid*) [ -e "$GH_DIR/no-head" ] && exit 1 ;; esac
cat "$GH_DIR/$(printf %s "$3" | tr / _).json" 2>/dev/null
"""


class _RerunBox(_Sandbox):
    def __init__(self, tmp: Path, monkeypatch):
        real_merge_landed = stages.merge_landed
        super().__init__(tmp, monkeypatch)
        monkeypatch.setattr(stages, "merge_landed", real_merge_landed)
        self.gh = tmp / "gh"
        (self.gh / "bin").mkdir(parents=True)
        exe = self.gh / "bin" / "gh"
        exe.write_text(FAKE_GH, encoding="utf-8")
        exe.chmod(0o755)
        monkeypatch.setenv("GH_DIR", str(self.gh))
        monkeypatch.setenv("PATH", f"{self.gh / 'bin'}{os.pathsep}{os.environ['PATH']}")
        self.betas: list[str] = []
        monkeypatch.setattr(
            StagedExecutor, "_publish_beta",
            lambda _self, repo, repo_url, branch, *a, **k: self.betas.append(branch) or "")
        self.artifacts.update(report=REPORT_NO_PR, delegate=DELEGATE_PASS)
        self.report_merges = False           # the report stub pushes, merges, deletes
        self.implement_rebases = False       # implement restarts its branch from main

    def _pr_file(self, branch: str) -> Path:
        return self.gh / (branch.replace("/", "_") + ".json")

    def old_merged_pr(self) -> None:
        self._pr_file(BRANCH).write_text(json.dumps(
            {"state": "MERGED", "mergedAt": OLD_MERGED_AT, "headRefOid": OLD_HEAD}),
            encoding="utf-8")

    def refuse_branch_pushes(self) -> None:
        hook = self.origin / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nwhile read old new ref; do\n"
                        "  case $ref in refs/heads/worker/*) echo refused >&2; exit 1;; esac\n"
                        "done\n", encoding="utf-8")
        hook.chmod(0o755)

    def on_origin(self) -> bool:
        return bool(_git(self.clone, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}"))

    def _stub_argv(self, stage, **kw):
        argv = super()._stub_argv(stage, **kw)
        clone, branch = shlex.quote(str(self.clone)), shlex.quote(kw["branch"])
        if stage == "implement" and self.implement_rebases:
            argv[2] = f"git -C {clone} checkout -q -B {branch} origin/main && {argv[2]}"
        elif stage == "delegate":
            argv[2] = (f"printf work > {clone}/impl.txt && git -C {clone} add impl.txt "
                       f"&& git -C {clone} commit -q -m delegate && {argv[2]}")
        elif stage == "report" and self.report_merges:
            # What `gh pr merge --squash --delete-branch` leaves behind.
            pr = shlex.quote(str(self._pr_file(kw["branch"])))
            shape = shlex.quote('{"state":"MERGED","mergedAt":"%s","headRefOid":"%s"}')
            argv[2] = (
                f"set -e; cd {clone}; git push -q origin {branch}; "
                f"tree=$(git rev-parse {branch}:); "
                "new=$(git commit-tree $tree -p origin/main -m squash); "
                "git push -q origin $new:refs/heads/main; "
                f"git -C {shlex.quote(str(self.origin))} update-ref -d refs/heads/{branch}; "
                f"printf {shape} $(date -u +%Y-%m-%dT%H:%M:%SZ) $(git rev-parse {branch}) "
                f"> {pr}; {argv[2]}")
        return argv


@pytest.fixture
def rerun(tmp_path, monkeypatch) -> _RerunBox:
    return _RerunBox(tmp_path, monkeypatch)


def test_rerun_with_a_failed_push_is_not_closed_by_the_old_pr(rerun):
    rerun.old_merged_pr()
    rerun.refuse_branch_pushes()
    out = rerun.execute()
    assert not rerun.on_origin()
    assert out.payload["review_required"] is True, out.summary
    assert stages.branch_not_on_origin_note() in out.summary
    assert stages.merge_blocker_note(stages.MERGE_BLOCKER_OLDER_PR) not in out.summary
    assert out.payload["older_pr_merged_at"] == OLD_MERGED_AT
    assert rerun.betas == []


@pytest.mark.parametrize("lang, says", [
    ("en", "the merged PR is older than this run"),
    ("ko", "머지된 PR이 이번 실행보다 오래됨")])
def test_rerun_pushed_without_a_new_pr_is_not_closed_by_the_old_pr(rerun, monkeypatch,
                                                                   lang, says):
    monkeypatch.setenv("MACP_LANGUAGE", lang)
    rerun.old_merged_pr()
    out = rerun.execute()
    assert rerun.on_origin()                 # the checkpoint push went through
    assert out.payload["review_required"] is True, out.summary
    assert stages.branch_not_on_origin_note() not in out.summary
    assert says in out.summary
    assert stages.merge_blocker_note(None) not in out.summary
    assert out.payload["older_pr_merged_at"] == OLD_MERGED_AT
    assert rerun.betas == []


@pytest.mark.parametrize("line, note", [
    ("merge_blocker: perm", "no permission — gh pr merge was refused"),
    ("rebase_conflict: true", "rebase 충돌"),
    ("worker_mode_recommendation: review", "merge withheld for human review")])
def test_a_cause_the_report_named_keeps_its_note_and_the_mark(rerun, monkeypatch, line, note):
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    rerun.old_merged_pr()
    rerun.artifacts["report"] = REPORT_NO_PR.replace("merged: no\n", f"merged: no\n{line}\n")
    out = rerun.execute()
    assert out.payload["review_required"] is True
    assert note in out.summary
    assert stages.merge_blocker_note(stages.MERGE_BLOCKER_OLDER_PR) not in out.summary
    assert out.payload["older_pr_merged_at"] == OLD_MERGED_AT


def test_a_report_that_failed_still_carries_the_mark(rerun):
    rerun.old_merged_pr()
    rerun.artifacts["report"] = REPORT_NO_PR.replace("overall_status: pass",
                                                     "overall_status: fail")
    out = rerun.execute()
    assert not out.ok
    assert out.payload["older_pr_merged_at"] == OLD_MERGED_AT


@pytest.mark.parametrize("push_refused", [True, False])
def test_delegate_rerun_is_not_closed_by_the_old_pr(rerun, push_refused):
    """The runner pushes a delegate's branch itself; `gh pr create` fails here."""
    rerun.old_merged_pr()
    if push_refused:
        rerun.refuse_branch_pushes()
    out = rerun.execute(worker_mode="delegate")
    assert rerun.stages_run() == ["delegate"]
    assert rerun.on_origin() is not push_refused
    assert out.payload["review_required"] is True, out.summary
    assert (stages.branch_not_on_origin_note() in out.summary) is push_refused
    assert rerun.betas == []


@pytest.mark.parametrize("had_old_pr", [True, False])
def test_this_runs_own_merge_still_closes(rerun, had_old_pr):
    """Squash-merged with the remote branch deleted, first run or re-run."""
    if had_old_pr:
        rerun.old_merged_pr()
    rerun.report_merges = True
    out = rerun.execute()
    assert out.ok and not rerun.on_origin()
    assert out.payload["review_required"] is False, out.summary
    assert "older_pr_merged_at" not in out.payload
    assert rerun.betas == [BRANCH]


def test_own_merge_of_a_renamed_branch_still_closes(rerun):
    """origin/<branch> holds an older lineage, so the run moved to `-r2`."""
    _git(rerun.seed, "checkout", "-q", "-b", BRANCH)
    (rerun.seed / "old.txt").write_text("old run\n", encoding="utf-8")
    _git(rerun.seed, "add", "-A")
    _git(rerun.seed, "commit", "-q", "-m", "old run")
    _git(rerun.seed, "push", "-q", "origin", BRANCH)
    rerun.old_merged_pr()
    rerun.implement_rebases = True
    rerun.report_merges = True
    out = rerun.execute()
    assert out.payload["branch"] == f"{BRANCH}-r2"
    assert out.payload["review_required"] is False, out.summary
    assert rerun.betas == [f"{BRANCH}-r2"]


def test_rerun_with_nothing_new_still_closes_on_the_old_pr(rerun):
    rerun.old_merged_pr()
    rerun.implement_commits = False
    out = rerun.execute()
    assert out.payload["review_required"] is False, out.summary
    assert rerun.betas == [BRANCH]


def test_unreadable_merge_details_keep_the_merged_answer(rerun):
    rerun.old_merged_pr()
    (rerun.gh / "no-head").touch()
    out = rerun.execute()
    assert out.payload["review_required"] is False, out.summary
    assert rerun.betas == [BRANCH]
