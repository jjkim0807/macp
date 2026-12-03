"""One task, one place: the /api/status invariant of docs/dashboard-parity.md
"Page layout".

The seven lists that draw a task as something to do or being done (human,
human_later, attention, running, waiting, queue_upcoming, queue_blocked) hold
each task at most once: a person's task in the person's section, a worker's in
the queue, a run that broke in 깨진 것. Before 2026-12-04 the same task could
show in two or three of them (a prerequisite chain under the person's "blocked"
fold and the queue's "waiting on prerequisites", a parked task under 결정할 것
and 깨진 것 with the same card, a failed retry under 깨진 것 and 대기 중).

The fixtures are the synthetic vaults of the screenshot tool
(scripts/dashboard_screens/cases.py), built once with the engine's own
import-md and served by the real serve() over HTTP, so every check reads the
/api/status body a client gets. Only what reaches outside the vault is stubbed:
the process list, usage, accounts, agents, cross-project deps and the host
profile.

Out of the invariant on purpose: `projects` (one overview card per parent
task), `recent` / `runs` (history) and `active` / `queue` (the pre-split
aliases of running / waiting, checked here to be subsets of them).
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
TOKEN = "one-place-test-token"
PLACEMENT = ("human", "human_later", "attention", "running", "waiting",
             "queue_upcoming", "queue_blocked")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Loaded under their own names, so patches here never leak into other test modules.
M = _load("macp_dashboard_one_place", _REPO / "scripts" / "macp_dashboard.py")
CASES = _load("dashboard_screens_cases", _REPO / "scripts" / "dashboard_screens" / "cases.py")


def _slug(row: dict) -> str:
    return row.get("slug") or row.get("task") or ""


@contextlib.contextmanager
def _cwd(path: Path):
    """Run inside the vault, as the dashboard does: todo.db stores vault-relative
    task paths, which the orchestrator's loaders open from the working directory
    (load_blocked reads `depends_on` from them)."""
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


def placements(d: dict) -> dict[str, list[str]]:
    """slug → every placement list that holds it (a list twice if it holds it twice)."""
    where: dict[str, list[str]] = {}
    for key in PLACEMENT:
        for r in d.get(key) or []:
            where.setdefault(_slug(r), []).append(key)
    return where


class _CaseVaults(unittest.TestCase):
    """Every case of cases.py built once per class; status(case) serves it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="dash-one-place-"))
        cls.info = {name: CASES.build(name, cls.tmp / name) for name in CASES.CASES}
        cls._seen: dict[str, dict] = {}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def status(self, case: str) -> dict:
        if case not in self._seen:
            self._seen[case] = self._serve_once(case)
        return self._seen[case]

    def _serve_once(self, case: str) -> dict:
        from todo_system.orchestrator import triage
        info = self.info[case]
        root = Path(info["vault"])
        for cache in (M._REPO_CACHE, M._DEPS_CACHE, M._DECISION_CACHE, M._UNBLOCK_CACHE,
                      M._PLANNED_CACHE, M._SESSION_CACHE, triage._CACHE):
            cache.clear()               # keyed by slug: the cases reuse slugs
        paths = {"VAULT": root, "ITEMS": root / "Todo/items",
                 "ASSIGN": root / "Worker/assignments", "RUNS": root / "Worker/runs",
                 "STATE": root / "Worker/_state", "TODO_DB": root / "Todo/todo.db",
                 "SESSIONS": root / "Memory/sessions",
                 "REGISTRY": root / "Worker/agents/registry.yaml"}
        stubs = {"_worker_running": list(info["stage_records"]), "collect_usage": None,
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
        self.assertEqual(code, 200, case)
        return json.loads(body)

    def rows(self, d: dict, key: str) -> dict[str, dict]:
        return {_slug(r): r for r in d.get(key) or []}

    def assertOnlyIn(self, d: dict, slug: str, key: str) -> dict:
        """`slug` sits in placement list `key` and in no other; returns its row."""
        self.assertEqual(placements(d).get(slug), [key], slug)
        return self.rows(d, key)[slug]


class OneTaskOnePlace(_CaseVaults):
    def test_no_task_sits_in_two_placement_lists_in_any_case(self):
        for case in CASES.CASES:
            with self.subTest(case=case):
                d = self.status(case)
                twice = {s: w for s, w in placements(d).items() if len(w) > 1}
                self.assertEqual(twice, {}, case)

    def test_the_aliases_are_subsets_of_running_and_waiting(self):
        for case in CASES.CASES:
            with self.subTest(case=case):
                d = self.status(case)
                live = {_slug(r) for r in d["running"] + d["waiting"]}
                self.assertLessEqual({_slug(r) for r in d["active"]}, live, case)
                queued = {_slug(r) for r in d["waiting"] if r["wait"] != "assigned"}
                self.assertLessEqual({_slug(r) for r in d["queue"]}, queued, case)

    def test_no_task_falls_off_the_page_and_the_check_is_not_vacuous(self):
        # The same vault with the placement step switched off is what the page drew
        # before 2026-12-04: every case but the empty one repeats some task, and the
        # placed lists still hold every task the raw lists held — just once.
        for case in CASES.CASES:
            with self.subTest(case=case):
                placed = placements(self.status(case))
                with mock.patch.object(M, "_one_place", return_value={}), \
                        mock.patch.object(M, "_settle_owners"):
                    raw = placements(self._serve_once(case))
                self.assertEqual(set(raw), set(placed), case)
                repeated = [s for s, w in raw.items() if len(w) > 1]
                if case == "empty":
                    self.assertEqual(repeated, [])
                else:
                    self.assertTrue(repeated, case)

    def test_every_case_places_something_but_the_empty_one(self):
        # the invariant must not hold by dropping rows: each case still shows its tasks
        sizes = {case: sum(len(self.status(case)[k]) for k in PLACEMENT)
                 for case in CASES.CASES}
        self.assertEqual(sizes["empty"], 0)
        for case, n in sizes.items():
            if case != "empty":
                self.assertGreater(n, 3, case)


class WhoseRowItIs(_CaseVaults):
    def test_a_chain_the_worker_takes_over_is_the_queues_row(self):
        d = self.status("blocked-mix")
        for slug in ("orders-api-3-sessions",          # on_unblock: default (auto)
                     "orders-api-4-rate-limit",        # on_unblock: auto
                     "orders-api-5-docs",              # on_unblock: delegate
                     "orders-api-10-cleanup"):         # …with a start date ahead too
            row = self.assertOnlyIn(d, slug, "queue_blocked")
            self.assertTrue(row["waiting_on"], slug)
        self.assertOnlyIn(self.status("usual"), "shop-app-6-order-history", "queue_blocked")

    def test_a_chain_a_person_takes_over_is_the_persons_row(self):
        d = self.status("blocked-mix")
        for slug in ("orders-api-6-prod-cutover",      # on_unblock: manual
                     "orders-api-7-billing-switch",    # human_gate: true
                     "orders-api-8-pick-db",           # needs_decision: true
                     "trip-1-book-hotel",              # blocked by hand, no depends_on
                     "life-5-print-photos"):           # a person's task, open dependency
            row = self.assertOnlyIn(d, slug, "human")
            self.assertEqual(row["why"], "blocked", slug)

    def test_a_parked_task_is_the_persons_row_with_its_title(self):
        d = self.status("decisions")
        titles = {"shop-app-9-publish-page": "소개 페이지 공개",
                  "shop-app-10-coupon": "쿠폰 코드 입력"}
        for slug, title in titles.items():
            row = self.assertOnlyIn(d, slug, "human")
            self.assertEqual((row["why"], row["title"]), ("parked", title))
            self.assertIn("triage", row)
        # a parked prerequisite chain: the ledger outranks the task file
        row = self.assertOnlyIn(self.status("blocked-mix"), "orders-api-11-migrate", "human")
        self.assertEqual(row["why"], "parked")

    def test_a_failed_run_is_broken_and_keeps_the_queues_retry_line(self):
        d = self.status("failed-parked")
        for slug, wait in (("web-front-2-image-upload", "cooldown"),
                           ("web-front-3-thumbnail", "capacity")):
            row = self.assertOnlyIn(d, slug, "attention")
            self.assertEqual(row["state"], "failed")
            self.assertEqual(row["wait"], wait)
            self.assertTrue(row["wait_text"], slug)
        # taken over by hand after it failed: broken until someone resumes or cancels it
        self.assertOnlyIn(d, "web-front-4-legacy-fix", "attention")
        for slug in ("web-front-6-login-form", "web-front-7-big-refactor",
                     "web-front-8-delete-old-assets"):
            self.assertEqual(self.assertOnlyIn(d, slug, "human")["why"], "parked")
        # a deferred row (checkout busy) is waiting, not broken
        self.assertEqual(self.assertOnlyIn(d, "web-front-5-footer", "waiting")["wait"],
                         "cooldown")

    def test_running_tasks_are_only_running(self):
        for case, slugs in (("usual", ("shop-app-3-cart-api", "notes-site-2-search")),
                            ("failed-parked", ("web-front-9-dark-mode",))):
            d = self.status(case)
            for slug in slugs:
                self.assertOnlyIn(d, slug, "running")

    def test_urgent_rows_are_never_folded(self):
        for case in CASES.CASES:
            with self.subTest(case=case):
                for r in self.status(case)["human"]:
                    if r["urgent"] or "decision" in r:
                        self.assertEqual(r["group"], "", r["slug"])


def _card_text(row: dict) -> list[str]:
    """Every sentence a row's decision or triage card shows."""
    d, t = row.get("decision") or {}, row.get("triage") or {}
    return [s for s in (d.get("question"), *(d.get("background") or ()),
                        t.get("reason"), *(t.get("evidence") or ()), t.get("advice")) if s]


class NoteSaidOnce(_CaseVaults):
    """A row note its own card already says carries `note_in_card` and the page draws
    the card alone (before: the decision question twice, and a stop reason both as
    the row note and quoted in the triage card). Any other note stays unmarked."""

    def test_a_decision_question_is_not_the_row_note_too(self):
        row = self.assertOnlyIn(self.status("usual"), "shop-app-7-pick-payment", "human")
        self.assertEqual(row["action"], row["decision"]["question"])
        self.assertIs(row["note_in_card"], True)

    def test_a_stop_reason_the_card_quotes_is_not_the_row_note_too(self):
        d = self.status("failed-parked")
        row = self.assertOnlyIn(d, "web-front-3-thumbnail", "attention")
        self.assertEqual(row["note"], "usage limit reached")
        self.assertIs(row["note_in_card"], True)
        # the PR row's ledger note is a sentence its card does not say: kept
        pr = self.assertOnlyIn(d, "web-front-6-login-form", "human")
        self.assertNotIn("note_in_card", pr)
        self.assertTrue(pr["action"])

    def test_every_mark_is_backed_by_its_card(self):
        marked = 0
        for case in CASES.CASES:
            d = self.status(case)
            for key, field in (("human", "action"), ("attention", "note")):
                for r in d[key]:
                    note = (r.get(field) or "").strip()
                    said = bool(note) and any(note in s for s in _card_text(r))
                    self.assertIs(r.get("note_in_card", False), said, (case, _slug(r)))
                    marked += said
        self.assertGreater(marked, 3)

    def test_the_rule_on_hand_made_rows(self):
        card = {"decision": {"question": "Q?", "background": ["bg line"]},
                "triage": {"reason": "why", "evidence": ["stop reason: boom"], "advice": "do x"}}
        for text, want in (("Q?", True), ("bg line", True), ("boom", True), ("do x", True),
                           ("other", False), ("", False), ("  ", False)):
            self.assertIs(M._said_in_card(text, card), want, text)
        self.assertFalse(M._said_in_card("boom", {}))


class PageOrder(unittest.TestCase):
    """What a person acts on comes first: decide · broken · running · waiting, then
    the project overview, usage and history (docs/dashboard-parity.md "Page layout")."""

    SECTIONS = ("c-status", "c-human", "c-attention", "c-active", "c-queue",
                "c-projects", "c-uv", "c-recent")

    def test_sections_in_order(self):
        for lang in ("ko", "en"):
            html = M.render_html(lang)
            at = [html.index(f'id="{s}"') for s in self.SECTIONS]
            self.assertEqual(at, sorted(at), lang)

    def test_status_counts_follow_the_sections(self):
        html = M.render_html("ko")
        at = [html.index(f'id="{m}"') for m in ("mv-human", "mv-attn", "mv-active")]
        self.assertEqual(at, sorted(at))
        for label in ("결정·급한 것", "깨진 것", "실행 중"):
            self.assertIn(f"<span>{label}</span>", html)

    def test_one_word_per_state(self):
        html = M.render_html("ko")
        # the person's fold and the queue's fold of one state read the same: the
        # section says whose it is
        for cnt in ("cnt-blocked", "cnt-queue-blocked"):
            self.assertIn(f'🔗 선행 대기 <span class="cnt" id="{cnt}">', html)
        for cnt in ("cnt-later", "cnt-queue-upcoming"):
            self.assertIn(f'⏳ 시작일 전 <span class="cnt" id="{cnt}">', html)
        for gone in ("대기 중 (블록)", "예약됨", "failed·사람대기", "task 없음", "task 실행",
                     "유휴 (idle)", "hs:'idle'", "'b-fail'],manual"):
            self.assertNotIn(gone, html)

    def test_a_projects_warning_is_not_the_failure_red(self):
        # ⚠ N counts parked and failed tasks; red stays with a broken row's 실패 badge
        html = M.render_html("ko")
        self.assertIn('<span class="badge b-wait">⚠ ${r.attention}</span>', html)
        self.assertIn("failed:['실패','b-fail']", html)


class PlacementRules(unittest.TestCase):
    """_one_place on hand-made lists: rank decides, ties keep list order."""

    def test_rank_order(self):
        lists = {"human": [{"slug": "a", "why": "todo"}, {"slug": "p", "why": "parked"}],
                 "human_later": [{"slug": "b"}],
                 "attention": [{"task": "p"}, {"task": "f"}],
                 "running": [{"task": "r"}],
                 "waiting": [{"slug": "r", "wait": "next_tick"}, {"slug": "f", "wait": "cooldown"},
                             {"slug": "q", "wait": "assigned"}],
                 "queue_upcoming": [{"slug": "b"}],
                 "queue_blocked": [{"slug": "a"}, {"slug": "q"}]}
        dropped = M._one_place(lists)
        self.assertEqual([r["slug"] for r in lists["human"]], ["p"])
        self.assertEqual(lists["human_later"], [])
        self.assertEqual([r["task"] for r in lists["attention"]], ["f"])
        self.assertEqual([r["task"] for r in lists["running"]], ["r"])
        self.assertEqual([r["slug"] for r in lists["waiting"]], ["q"])
        self.assertEqual([r["slug"] for r in lists["queue_upcoming"]], ["b"])
        self.assertEqual([r["slug"] for r in lists["queue_blocked"]], ["a"])
        self.assertEqual(sorted((k, s) for k, v in dropped.items() for s in v),
                         [("attention", "p"), ("human", "a"), ("human_later", "b"),
                          ("queue_blocked", "q"), ("waiting", "f"), ("waiting", "r")])


if __name__ == "__main__":
    unittest.main()
