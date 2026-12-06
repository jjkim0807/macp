"""More than twelve broken rows: no task falls off /api/status.

Until 2026-12-06 `collect_status` cut `attention` to its first twelve rows
*after* the one-task-one-place step (docs/dashboard-parity.md "Page layout"
§2). The placement had already taken a task out of every other list because
`attention` held it, so the cut left these tasks in no list at all:

* a failed run the orchestrator retries (its `waiting` row went to `attention`),
* a failed task someone took over by hand (its person's row went to `attention`),
* a park the engine carries on by itself (its person's row went to `attention`).

Those are exactly the rows of a bad day (an engine regression, a usage wall),
when the page is needed most. The cut is gone: every broken row is sent, the
web folds same-group rows and counts `attention.length`.

The fixture is a synthetic vault written with the screenshot tool's `Vault`
(scripts/dashboard_screens/cases.py) and imported with the engine's own
import-md: twelve recent failures plus the three kinds above, older, so they
sort past row twelve. The real serve() answers /api/status over HTTP; only
what reaches outside the vault is stubbed (as in test_macp_dashboard_one_place).
"""
from __future__ import annotations

import contextlib
import http.client
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parents[2]
TOKEN = "attention-cap-test-token"
PLACEMENT = ("human", "human_later", "attention", "running", "waiting",
             "queue_upcoming", "queue_blocked")
WEB = "https://github.com/example/web-front.git"

FILLERS = [f"web-front-f{i:02d}-broken" for i in range(1, 13)]   # the newest twelve
RETRY = "web-front-retry-later"        # failed, the orchestrator retries it
BY_HAND = "web-front-taken-by-hand"    # failed, then worker_mode: manual
ENGINE = "web-front-rescope-pending"   # parked, the engine splits it by itself
PAST_THE_CUT = (RETRY, BY_HAND, ENGINE)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Loaded under their own names, so patches here never leak into other test modules.
M = _load("macp_dashboard_attention_cap", _REPO / "scripts" / "macp_dashboard.py")
CASES = _load("dashboard_screens_cases_attention_cap",
              _REPO / "scripts" / "dashboard_screens" / "cases.py")


def _slug(row: dict) -> str:
    return row.get("slug") or row.get("task") or ""


def placements(d: dict) -> dict[str, list[str]]:
    """slug → every placement list that holds it (a list twice if it holds it twice)."""
    where: dict[str, list[str]] = {}
    for key in PLACEMENT:
        for r in d.get(key) or []:
            where.setdefault(_slug(r), []).append(key)
    return where


def _build(root: Path) -> None:
    v = CASES.Vault(root)
    v.task("web-front", "웹 프런트 (부모)", is_parent=True, tags=("todo", "web-front"),
           repo=WEB)
    for i, slug in enumerate(FILLERS):
        v.task(slug, f"깨진 작업 {i + 1}", mode="auto", parent="web-front", repo=WEB)
        v.ledger(slug, "failed", minutes_ago=2 + i, repo=WEB, refail=1,
                 note=f"verify: check {i + 1} failed")
    # older than all twelve, so each sorts past the twelfth broken row
    v.task(RETRY, "재시도 대기 실패", mode="auto", parent="web-front", repo=WEB)
    v.ledger(RETRY, "failed", minutes_ago=300, repo=WEB, refail=1,
             note="verify: 2 tests failed (upload size limit)")
    v.task(BY_HAND, "손으로 넘긴 실패", mode="manual", parent="web-front", repo=WEB,
           next_action="직접 재현해 본다")
    v.ledger(BY_HAND, "failed", minutes_ago=310, repo=WEB, refail=3,
             note="implement: could not reproduce", mode="manual")
    v.task(ENGINE, "엔진이 쪼개는 중", mode="auto", parent="web-front", repo=WEB)
    v.ledger(ENGINE, "awaiting_human", minutes_ago=320, repo=WEB,
             note="rescope: split into sub-tasks pending", last_alert_kind="rescope-pending")
    v.run(ENGINE, minutes_ago=340, stages=(("implement", 0),))
    v.finish()


@contextlib.contextmanager
def _cwd(path: Path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


class BrokenRowsPastTwelve(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="dash-attention-cap-"))
        cls.root = cls.tmp / "vault"
        _build(cls.root)
        cls.placed = cls._serve_once()
        # the same vault with the placement step switched off: what each list held
        # before one-task-one-place settled the owners
        with mock.patch.object(M, "_one_place", return_value={}), \
                mock.patch.object(M, "_settle_owners"):
            cls.raw = cls._serve_once()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _serve_once(cls) -> dict:
        from todo_system.orchestrator import triage
        root = cls.root
        for cache in (M._REPO_CACHE, M._DEPS_CACHE, M._DECISION_CACHE, M._UNBLOCK_CACHE,
                      M._PLANNED_CACHE, M._SESSION_CACHE, triage._CACHE):
            cache.clear()
        paths = {"VAULT": root, "ITEMS": root / "Todo/items",
                 "ASSIGN": root / "Worker/assignments", "RUNS": root / "Worker/runs",
                 "STATE": root / "Worker/_state", "TODO_DB": root / "Todo/todo.db",
                 "SESSIONS": root / "Memory/sessions",
                 "REGISTRY": root / "Worker/agents/registry.yaml"}
        stubs = {"_worker_running": [], "collect_usage": None,
                 "collect_deps": [], "collect_agents": [], "collect_account": {},
                 "collect_account_runtime": {}, "collect_account_slots": {}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(_cwd(root))
            stack.enter_context(mock.patch.dict(
                os.environ, {"MACP_LANGUAGE": "ko", "MACP_VAULT_ROOT": str(root)}))
            for k, v in paths.items():
                stack.enter_context(mock.patch.object(M, k, v))
            for k, v in stubs.items():
                stack.enter_context(mock.patch.object(M, k, return_value=v))
            stack.enter_context(mock.patch("todo_system.macp.config.load_profile",
                                           side_effect=RuntimeError("no profile in tests")))
            stack.enter_context(mock.patch(
                "todo_system.orchestrator.orchestrator.resolve_dispatch_limits",
                return_value=(40, 2, 0)))
            srv = M.serve("127.0.0.1", 0, TOKEN)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=120)
                try:
                    c.request("GET", "/api/status",
                              headers={"Authorization": f"Bearer {TOKEN}"})
                    r = c.getresponse()
                    code, body = r.status, r.read()
                finally:
                    c.close()
            finally:
                srv.shutdown()
                srv.server_close()
        assert code == 200, code
        return json.loads(body)

    def test_the_fixture_has_more_than_twelve_broken_rows_and_overlaps(self):
        # not vacuous: fifteen broken rows, and each of the three past the cut is
        # also held by the list it would fall back to
        raw = placements(self.raw)
        self.assertEqual(len(self.raw["attention"]), 15)
        self.assertEqual([_slug(r) for r in self.raw["attention"]][-3:], list(PAST_THE_CUT))
        self.assertIn("waiting", raw[RETRY])
        self.assertIn("human", raw[BY_HAND])
        self.assertIn("human", raw[ENGINE])
        for slug in PAST_THE_CUT:
            self.assertIn("attention", raw[slug], slug)

    def test_rows_past_the_twelfth_sit_in_exactly_one_list(self):
        where = placements(self.placed)
        for slug in PAST_THE_CUT:
            self.assertEqual(len(where.get(slug, [])), 1, (slug, where.get(slug)))
            self.assertIn(where[slug][0], ("attention", "waiting", "human"), slug)

    def test_they_stay_broken_rows_with_their_cards(self):
        att = {_slug(r): r for r in self.placed["attention"]}
        where = placements(self.placed)
        for slug in PAST_THE_CUT:
            self.assertEqual(where.get(slug), ["attention"], slug)
        self.assertEqual(att[RETRY]["state"], "failed")
        self.assertIn("wait", att[RETRY])             # the queue's verdict rode along
        self.assertEqual(att[BY_HAND]["state"], "failed")
        self.assertEqual(att[ENGINE]["triage"]["rule"], "rescope_pending")

    def test_no_task_falls_off_the_page(self):
        self.assertEqual(set(placements(self.placed)), set(placements(self.raw)))
        self.assertEqual(len(self.placed["attention"]), 15)
        twice = {s: w for s, w in placements(self.placed).items() if len(w) > 1}
        self.assertEqual(twice, {})


if __name__ == "__main__":
    unittest.main()
