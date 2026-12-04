"""Worker stages may read the beta-app log inbox (`macp-applog`) without a task
`allowed_tools` edit.

The whitelist splits on spaces, so the CLI is granted through one space-free
PATH wrapper rule, stages.APPLOG_TOOL_RULE == `Bash(macp-applog:*)` — the same
standing-rule shape as `macp-sms`. Pinned here: which stages hold it (in the
argv a stage really starts with), that a task list neither drops it nor hands
it elsewhere, that the maintenance tick installs the wrapper, and that the
wrapper runs from any directory against the store the dashboard writes.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from todo_system import task_validate, worker
from todo_system.orchestrator import stages

REPO_ROOT = Path(stages.__file__).resolve().parents[2]
WRAPPER = REPO_ROOT / "scripts" / "macp-applog"
RULE = stages.APPLOG_TOOL_RULE
GRANTED = ("implement", "verify", "quick", "delegate")
TASK = "demo-task"
RUN_ID = "20260101T000000-demo-task"


def _others() -> list[str]:
    return [stage for stage in stages.STAGE_TOOLS if stage not in GRANTED]


def _allowed(argv: list[str]) -> list[str]:
    tools = argv[argv.index("--allowed-tools") + 1:]
    return tools[:tools.index("--add-dir")] if "--add-dir" in tools else tools


class ApplogToolRuleTest(unittest.TestCase):

    def test_rule_is_one_space_free_safe_token(self):
        self.assertEqual(RULE, "Bash(macp-applog:*)")
        self.assertEqual(stages.APPLOG_CLI, WRAPPER.name)
        self.assertNotIn(" ", RULE)
        for bad in stages.FORBIDDEN_TOOL_SUBSTRINGS:
            self.assertNotIn(bad, RULE)
        self.assertEqual(task_validate._check_bash_patterns(RULE), [])

    def test_four_stages_hold_it_as_a_standing_rule(self):
        self.assertEqual(stages.APPLOG_TOOL_STAGES, GRANTED)
        self.assertIn((RULE, stages.APPLOG_TOOL_STAGES), stages._STANDING_RULES)
        for stage in GRANTED:
            with self.subTest(stage=stage):
                self.assertEqual(stages._safe_tools(stage).count(RULE), 1)

    def test_no_other_stage_gets_it_even_from_a_task_list(self):
        self.assertEqual(sorted(_others()), ["discover", "report"])
        for stage in _others():
            with self.subTest(stage=stage):
                self.assertNotIn(RULE, stages._safe_tools(stage))
                self.assertNotIn(RULE, stages._safe_tools(stage, f"Read,{RULE}"))
        self.assertNotIn(RULE, stages.FALLBACK_RUNNER_TOOLS)

    def test_delegate_gets_no_broad_runner_with_it(self):
        granted = stages.STAGE_TOOLS["delegate"].split()
        self.assertIn(RULE, granted)
        for broad in ("Bash(uv:*)", "Bash(python3:*)", "Bash(python:*)", "Bash(bash:*)"):
            self.assertNotIn(broad, granted)

    def test_task_allowed_tools_keep_it(self):
        default = stages.STAGE_TOOLS["implement"].split()
        self.assertEqual(stages._safe_tools("implement", "Read,Bash(gcloud:*)"),
                         [*default, "Bash(gcloud:*)"])
        self.assertEqual(stages._safe_tools("implement", f"Read,{RULE}"), default)

    def test_the_argv_a_stage_starts_with(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / RUN_ID
            run_dir.mkdir()
            for stage in (*GRANTED, *_others()):
                argv = stages.build_stage_argv(
                    stage, task_id=TASK, run_id=RUN_ID, run_dir=run_dir,
                    branch=f"worker/{TASK}", worker_root=run_dir / "no-worker-root",
                    allowed_tools="Read,Bash(gcloud:*)")
                with self.subTest(stage=stage):
                    self.assertEqual(_allowed(argv).count(RULE), int(stage in GRANTED))

    def test_maintenance_tick_installs_the_wrapper(self):
        self.assertIn(stages.APPLOG_CLI, worker._WRAPPER_NAMES)


@unittest.skipUnless(WRAPPER.is_file(), "scripts/macp-applog not in this tree")
class ApplogWrapperTest(unittest.TestCase):

    def test_wrapper_runs_from_any_cwd(self):
        self.assertTrue(os.access(WRAPPER, os.X_OK), "scripts/macp-applog must be 0755")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "MACP_REPO": str(REPO_ROOT), "MACP_ENGINE_ROOT": str(REPO_ROOT),
                   "MACP_APPLOG_DIR": str(Path(tmp) / "applog")}
            env.pop("PYTHONPATH", None)
            batch = {"app": "demoapp", "version": "1.0", "build": 1,
                     "device": {"model": "Test", "sdk": 35}, "session_id": "s1",
                     "entries": [{"id": "e1", "ts": int(time.time() * 1000), "level": "error",
                                  "tag": "Export", "msg": "[TEST] export failed"}]}
            seed = subprocess.run(["bash", str(WRAPPER), "ingest"], cwd=tmp, env=env,
                                  input=json.dumps(batch), capture_output=True, text=True,
                                  timeout=60)
            self.assertEqual((seed.returncode, seed.stdout.strip()), (0, "1"), seed.stderr)
            out = subprocess.run(
                ["bash", str(WRAPPER), "list", "--app", "demoapp", "--since", "1h",
                 "--level", "warn"], cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("E/Export (s1 v1.0): [TEST] export failed", out.stdout)


if __name__ == "__main__":
    unittest.main()
