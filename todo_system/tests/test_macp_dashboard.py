"""Tests for scripts/macp_dashboard.py — the human-list dev / 현생(life) split.

The dashboard sorts people-owned open tasks into '🛠 개발 프로젝트' (dev) and
'🎓 현생' (life). Classification is a 3-signal hybrid (see `_category`): a `repo:`
anywhere in the ancestor chain → dev; else a registry human-owner → life; else the
DEV_TAGS tag fallback. These tests pin that truth table, the ancestor-repo resolver
(cache / cycle / depth), and a few real-vault oracles including the reported bug
class (a worker-made review-* child inheriting its project's repo).

scripts/ has no __init__.py, so the module is loaded by path via importlib (its
top level is stdlib-only + a lazy todo_system import, so import is side-effect free
— the server only starts under `__main__`).
"""
from __future__ import annotations

import base64
import datetime as dt
import email.message
import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import types
import time
import unittest
import xml.etree.ElementTree as ET
from unittest import mock
from pathlib import Path

VAULT = Path(__file__).resolve().parents[2]
_SRC = VAULT / "scripts" / "macp_dashboard.py"


def _load():
    spec = importlib.util.spec_from_file_location("macp_dashboard", _SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M = _load()

try:                                     # read_task_repo needs PyYAML to parse frontmatter
    import yaml  # noqa: F401
    _HAVE_YAML = True
except Exception:
    _HAVE_YAML = False

_REPO_URL = "https://github.com/x/y.git"


class CategoryTruthTable(unittest.TestCase):
    """Pure _category(tags, repo_present, human_owned) — no file/db/yaml deps."""

    def test_repo_signal_wins_over_nondev_tags(self):
        # a declared coding project → dev even with worldgraph-style non-dev tags
        self.assertEqual(M._category("todo,work,worldgraph", repo_present=True), "dev")

    def test_repo_beats_human_owner(self):
        self.assertEqual(M._category("todo", repo_present=True, human_owned=True), "dev")

    def test_human_owner_is_life_even_with_dev_tag(self):
        # personal admin (withdrawal/job/email) stays 현생 even if a stray dev tag exists
        self.assertEqual(M._category("app", human_owned=True), "life")

    def test_tag_fallback_dev(self):
        # repo-less dev leaves (dancemirror/tennis-macro/ai-stock) stay dev via tags
        for t in ("side-project", "app", "game", "bug", "sideproject", "project", "meta"):
            self.assertEqual(M._category(t), "dev", t)

    def test_tag_fallback_life(self):
        self.assertEqual(M._category("todo,private,cv"), "life")
        self.assertEqual(M._category(""), "life")
        self.assertEqual(M._category(None), "life")

    def test_worldgraph_tags_without_repo_are_life(self):
        # documents the residual: repo-less, non-human worldgraph tags fall to life
        self.assertEqual(M._category("todo,work,worldgraph"), "life")


@unittest.skipUnless(_HAVE_YAML, "PyYAML required for the repo-frontmatter resolver")
class RepoInChain(unittest.TestCase):
    """_repo_in_chain / _task_repo over a tmp Todo/items — child inherits an
    ancestor's repo, with cycle guard, depth cap, and (path,mtime) caching."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_items = M.ITEMS
        M.ITEMS = self.tmp                         # point the resolver at the fixture dir
        M._REPO_CACHE.clear()

    def tearDown(self):
        M.ITEMS = self._orig_items
        M._REPO_CACHE.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _w(self, slug, repo=None):
        fm = ["---", "status: open"]
        if repo:
            fm.append('repo: "%s"' % repo)
        fm += ["---", "", "# t", ""]
        (self.tmp / ("%s.md" % slug)).write_text("\n".join(fm), encoding="utf-8")

    def test_child_inherits_parent_repo(self):
        self._w("parent", repo=_REPO_URL)
        self._w("child")                          # no own repo — the review-* case
        pm = {"child": "parent", "parent": ""}
        self.assertIsNone(M._task_repo("child"))  # child itself declares none
        self.assertTrue(M._repo_in_chain("child", pm))

    def test_no_repo_anywhere_is_false(self):
        self._w("a")
        self._w("b")
        self.assertFalse(M._repo_in_chain("a", {"a": "b", "b": ""}))

    def test_cycle_guard_terminates(self):
        self._w("a")
        self._w("b")                              # a <-> b cycle, no repo
        self.assertFalse(M._repo_in_chain("a", {"a": "b", "b": "a"}))

    def test_depth_cap_bounds_the_walk(self):
        chain = {}
        for i in range(12):                       # repo only at n11, beyond the cap of 8
            self._w("n%d" % i, repo=_REPO_URL if i == 11 else None)
            chain["n%d" % i] = "n%d" % (i + 1) if i < 11 else ""
        self.assertFalse(M._repo_in_chain("n0", chain))

    def test_missing_file_is_none(self):
        self.assertIsNone(M._task_repo("does-not-exist"))
        self.assertFalse(M._repo_in_chain("does-not-exist", {}))

    def test_mtime_cache_refreshes_on_change(self):
        p = self.tmp / "c.md"
        self._w("c")                              # no repo
        os.utime(p, (1000, 1000))
        M._REPO_CACHE.clear()
        self.assertIsNone(M._task_repo("c"))      # caches (mtime=1000, None)
        p.write_text('---\nstatus: open\nrepo: "%s"\n---\n' % _REPO_URL, encoding="utf-8")
        os.utime(p, (2000, 2000))                 # distinct mtime invalidates the cache
        self.assertEqual(M._task_repo("c"), _REPO_URL)


def _install_status_fixture(tc: unittest.TestCase) -> Path:
    """Point every path collect_status() reads at a temp tree, restored on cleanup.

    Todo/todo.db is a gitignored derived cache, so a worker worktree or fresh clone
    has none — tests that read the real DB were silently skipped at the PR gate.
    The seeded rows reach each triage section: fx-active-1-run (ledger in_progress)
    → active, fx-attn-2-fail (ledger failed, todo open) → attention, fx-dev-3-manual
    (manual, DEV_TAGS `app`) → human/dev, fx-life-4-admin (no worker_mode, private)
    → human/life. Dev comes from the tag fallback, not a `repo:` item file, so the
    result does not depend on PyYAML. Memory/sessions points at an empty tmp dir so
    project last_activity never reads the real vault journals."""
    tmp = Path(tempfile.mkdtemp())
    tc.addCleanup(shutil.rmtree, tmp, True)
    for d in ("assign", "runs", "state", "items", "sessions"):
        (tmp / d).mkdir()
    db = tmp / "todo.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                "is_parent INTEGER, worker_mode TEXT)")
    rows = [  # slug, tags, worker_mode
        ("fx-active-1-run", "todo,work", "auto"),
        ("fx-attn-2-fail", "todo,work", "auto"),
        ("fx-dev-3-manual", "todo,app", "manual"),
        ("fx-life-4-admin", "todo,private", None),
    ]
    con.executemany("INSERT INTO tasks VALUES (?,?,'open','-',NULL,'',?,NULL,0,?)",
                    [(s, s, tags, wm) for s, tags, wm in rows])
    con.commit()
    con.close()
    for slug, extra in (("fx-active-1-run", {"state": "in_progress",
                                             "updated_ts": "2026-01-01T00:00:00"}),
                        ("fx-attn-2-fail", {"state": "failed", "refail_count": 1,
                                            "last_note": "boom",
                                            "updated_ts": "2026-01-01T00:00:01"})):
        (tmp / "assign" / ("%s.json" % slug)).write_text(json.dumps(
            {"task_id": slug, "agent_id": "w1", **extra}), encoding="utf-8")
    for p in (mock.patch.object(M, "ASSIGN", tmp / "assign"),
              mock.patch.object(M, "RUNS", tmp / "runs"),
              mock.patch.object(M, "STATE", tmp / "state"),
              mock.patch.object(M, "TODO_DB", db),
              mock.patch.object(M, "ITEMS", tmp / "items"),
              mock.patch.object(M, "SESSIONS", tmp / "sessions"),
              mock.patch.object(M, "REGISTRY", tmp / "missing.yaml"),
              mock.patch.object(M, "collect_deps", return_value=[]),
              mock.patch.object(M, "_worker_running", return_value=[]),
              mock.patch.dict(M._REPO_CACHE, clear=True),
              mock.patch.dict(M._SESSION_CACHE, clear=True)):
        p.start()
        tc.addCleanup(p.stop)
    return tmp


class Smoke(unittest.TestCase):
    """End-to-end: the JSON the page polls builds, and every human item is dev|life.
    Runs over the hermetic tmp fixture (_install_status_fixture), not the vault DB."""

    def setUp(self):
        _install_status_fixture(self)

    def test_collect_status_renders_and_categorizes(self):
        d = M.collect_status()
        for key in ("human", "active", "runs", "todo"):
            self.assertIn(key, d)
        for it in d["human"]:
            self.assertIn(it["category"], ("dev", "life"), it.get("slug"))
        # positive coverage — an empty human list would pass the loop vacuously
        self.assertEqual({it["category"] for it in d["human"]}, {"dev", "life"})



class ProjectsSectionTests(unittest.TestCase):
    """Top-level parents (is_parent=1 or named as someone's parent_slug) get their own
    `projects` rows and leave the human list — e.g. advote-voting (manual, is_parent=0,
    kids linked by parent:) used to sit among the hand-dev todos."""

    def setUp(self):
        tmp = _install_status_fixture(self)
        con = sqlite3.connect(tmp / "todo.db")
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'',?,?,?,?)", [
                # slug, title, status, tags, parent, is_parent, worker_mode
                ("fxp", "FX 프로젝트 (부모)", "open", "todo,fxp", None, 0, "manual"),
                ("fxp-mid", "mid", "open", "todo", "fxp", 1, None),
                ("fxp-a", "a", "done", "todo", "fxp-mid", 0, "auto"),
                ("fxp-b", "b", "open", "todo", "fxp-mid", 0, "auto"),
                ("fxp-c", "c", "cancelled", "todo", "fxp", 0, None),
                ("fxp-d", "d", "open", "todo", "fxp", 0, "manual"),
                ("fxq", "waiting umbrella", "waiting", "todo", None, 1, None),
                ("fxq-a", "qa", "open", "todo", "fxq", 0, None),
                ("fxdone", "closed umbrella", "done", "todo", None, 1, None),
                ("fxdone-a", "x", "done", "todo", "fxdone", 0, None),
            ])
        con.commit()
        con.close()
        (tmp / "assign" / "fxp-b.json").write_text(json.dumps(
            {"task_id": "fxp-b", "agent_id": "w1", "state": "in_progress",
             "updated_ts": "2026-01-01T00:00:02"}), encoding="utf-8")

    def test_top_level_parents_listed_with_leaf_progress(self):
        d = M.collect_status()
        by = {p["slug"]: p for p in d["projects"]}
        self.assertEqual(set(by), {"fxp", "fxq"})      # no mid-level, no closed one
        p = by["fxp"]
        self.assertEqual(p["title"], "FX 프로젝트")       # "(부모)" suffix stripped
        # leaves a(done), b(open), d(open); c cancelled and mid (has kids) not counted
        self.assertEqual((p["leaves_done"], p["leaves_total"]), (1, 3))
        self.assertEqual((p["active"], p["attention"]), (1, 0))
        self.assertEqual(by["fxq"]["status"], "waiting")
        self.assertEqual(d["projects"][0]["slug"], "fxp")  # running work sorts first

    def test_canceled_one_l_leaf_not_counted_in_progress(self):
        """`canceled` (one l) and a capitalised `Cancelled` leave the total too."""
        con = sqlite3.connect(M.TODO_DB)
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'',?,?,?,?)", [
                ("fxp-e", "e", "canceled", "todo", "fxp", 0, None),
                ("fxp-f", "f", "Cancelled", "todo", "fxp", 0, None),
            ])
        con.commit()
        con.close()
        by = {p["slug"]: p for p in M.collect_status()["projects"]}
        self.assertEqual((by["fxp"]["leaves_done"], by["fxp"]["leaves_total"]), (1, 3))

    def test_order_running_then_priority_then_recent(self):
        tmp = Path(M.TODO_DB).parent
        (tmp / "assign" / "fxp-b.json").unlink()             # nothing running now
        con = sqlite3.connect(M.TODO_DB)
        con.execute("ALTER TABLE tasks ADD COLUMN priority REAL")
        con.executemany(
            "INSERT INTO tasks (slug,title,status,due,next_action,tags,parent_slug,"
            "is_parent,worker_mode,priority) VALUES (?,?,'open','-','','todo',?,0,NULL,?)",
            [("fxr", "r", None, 90), ("fxr-a", "ra", "fxr", None)])
        con.execute("UPDATE tasks SET priority=10 WHERE slug='fxq'")
        con.execute("UPDATE tasks SET priority=50 WHERE slug='fxp'")
        con.commit()
        con.close()
        today = dt.datetime.now().strftime("%Y%m%d")
        for n in ("20200101T000000-fxp-a",                    # fxp: prio 50, old
                  today + "T000100-fxq-a",                    # fxq: prio 10, today
                  today + "T000000-fxr-a"):                   # fxr: prio 90, today
            (tmp / "runs" / n).mkdir()
        order = [p["slug"] for p in M.collect_status()["projects"]]
        self.assertEqual(order, ["fxr", "fxp", "fxq"])        # priority beats recency
        con = sqlite3.connect(M.TODO_DB)
        con.execute("UPDATE tasks SET priority=50 WHERE slug='fxq'")
        con.commit()
        con.close()
        order = [p["slug"] for p in M.collect_status()["projects"]]
        self.assertEqual(order, ["fxr", "fxq", "fxp"])        # tie → newer activity
        by = {p["slug"]: p for p in M.collect_status()["projects"]}
        self.assertTrue(by["fxq"]["last_activity"].startswith(today[:4]))
        self.assertTrue(by["fxq"]["last_age"])

    def test_split_umbrella_with_open_children_is_not_waiting_on_a_person(self):
        # fxp-mid has an open child (fxp-b). Its own ledger row reads awaiting_human —
        # the shape a 0-commit run leaves when its only output was the split
        # (mulkko-95, 2026-10-13) — but nobody has anything to do on it yet.
        tmp = Path(M.TODO_DB).parent
        for slug in ("fxp-mid", "fxp-d"):          # fxp-d: a real leaf, the control
            (tmp / "assign" / f"{slug}.json").write_text(json.dumps(
                {"task_id": slug, "agent_id": "w1", "state": "awaiting_human",
                 "last_note": "merge withheld for human review",
                 "updated_ts": "2026-01-01T00:00:03"}), encoding="utf-8")
        d = M.collect_status()
        attention = {r["task"] for r in d["attention"]}
        human = {r["slug"] for r in d["human"] + d["human_later"] if r["why"] == "parked"}
        self.assertNotIn("fxp-mid", attention)
        self.assertNotIn("fxp-mid", human)
        # a parked leaf still surfaces — once, in the person's list (one task, one
        # place: docs/dashboard-parity.md "Page layout")
        self.assertIn("fxp-d", human)
        self.assertNotIn("fxp-d", attention)
        by = {p["slug"]: p for p in d["projects"]}
        self.assertEqual(by["fxp"]["attention"], 1)   # fxp-d only, not the umbrella

    def test_split_umbrella_surfaces_again_once_children_are_done(self):
        # With every child closed it is no longer in progress: if the orchestrator
        # has not closed it yet, it is a person's to look at again.
        tmp = Path(M.TODO_DB).parent
        con = sqlite3.connect(M.TODO_DB)
        con.execute("UPDATE tasks SET status='done' WHERE slug='fxp-b'")
        con.commit()
        con.close()
        (tmp / "assign" / "fxp-mid.json").write_text(json.dumps(
            {"task_id": "fxp-mid", "agent_id": "w1", "state": "awaiting_human",
             "updated_ts": "2026-01-01T00:00:03"}), encoding="utf-8")
        d = M.collect_status()
        parked = {r["slug"] for r in d["human"] if r["why"] == "parked"}
        self.assertIn("fxp-mid", parked)           # the person's list, and only there
        self.assertNotIn("fxp-mid", {r["task"] for r in d["attention"]})

    def test_projects_leave_the_human_list(self):
        d = M.collect_status()
        human = {r["slug"] for r in d["human"] + d["human_later"]}
        self.assertNotIn("fxp", human)
        self.assertIn("fxp-d", human)                    # its manual leaf still shows
        self.assertIn("fxq-a", human)

    def test_chip_is_the_root_project_everywhere(self):
        # the card chip comes from the root slug (not a tag), and every descendant
        # shown elsewhere carries the same chip so the colours line up.
        d = M.collect_status()
        by = {p["slug"]: p for p in d["projects"]}
        self.assertEqual(by["fxp"]["project"], "fxp")
        human = {r["slug"]: r for r in d["human"] + d["human_later"]}
        self.assertEqual(human["fxp-d"]["project"], "fxp")
        self.assertEqual(human["fxq-a"]["project"], "fxq")
        active = {r["task"]: r for r in d["active"]}
        self.assertEqual(active["fxp-b"]["project"], "fxp")

    def test_parent_under_closed_root_is_a_project_not_a_human_todo(self):
        # mulkko-121-block-editor (2026-10-19): a hand-split parent (is_parent=0,
        # worker_mode off, three open leaves) whose own root is already done. It is
        # an umbrella, so it belongs in the 프로젝트 card — not in "사람 몫 · 미설정".
        con = sqlite3.connect(M.TODO_DB)
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'',?,?,?,?)", [
                ("fxz-project", "closed root", "done", "todo", None, 0, "off"),
                ("fxz-121", "블록 편집기 (부모)", "open", "todo", "fxz-project", 0, "off"),
                ("fxz-121a", "core", "open", "todo", "fxz-121", 0, "auto"),
                ("fxz-121b", "ui", "done", "todo", "fxz-121", 0, "auto"),
                ("fxz-120", "sibling leaf", "open", "todo", "fxz-project", 0, "manual"),
            ])
        con.commit()
        con.close()
        d = M.collect_status()
        by = {p["slug"]: p for p in d["projects"]}
        self.assertIn("fxz-121", by)
        self.assertNotIn("fxz-project", by)              # closed root stays out
        p = by["fxz-121"]
        self.assertEqual(p["title"], "블록 편집기")
        self.assertEqual((p["leaves_done"], p["leaves_total"]), (1, 2))
        self.assertEqual(p["project"], "fxz")           # chip = top ancestor's label
        human = {r["slug"]: r for r in d["human"] + d["human_later"]}
        self.assertNotIn("fxz-121", human)
        self.assertIn("fxz-120", human)                  # a plain leaf under the closed root still shows
        self.assertEqual(human["fxz-120"]["project"], "fxz")

    def test_mid_level_parent_with_open_children_leaves_the_human_list(self):
        # A hand-split parent under a LIVE root is not a project row (its root is),
        # and not a person's todo either — its open children carry the work.
        con = sqlite3.connect(M.TODO_DB)
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'',?,?,?,?)", [
                ("fxp-hand", "hand split (부모)", "open", "todo", "fxp", 0, "off"),
                ("fxp-hand-a", "ha", "open", "todo", "fxp-hand", 0, "auto"),
            ])
        con.commit()
        con.close()
        d = M.collect_status()
        self.assertEqual({p["slug"] for p in d["projects"]}, {"fxp", "fxq"})
        human = {r["slug"] for r in d["human"] + d["human_later"]}
        self.assertNotIn("fxp-hand", human)
        self.assertIn("fxp-d", human)                    # control: a real leaf stays

    def test_root_label_strips_generic_parent_suffix(self):
        self.assertEqual(M._root_label("ai-stock-trading-agent"), "ai-stock-trading")
        self.assertEqual(M._root_label("worldgraph-project"), "worldgraph")
        self.assertEqual(M._root_label("advote-voting"), "advote-voting")

    def test_page_has_projects_card(self):
        self.assertIn('id="c-projects"', M.HTML)
        self.assertIn("fill('projects'", M.HTML)

    def test_waiting_blocked_projects_are_on_hold(self):
        # on_hold (additive, server-decided): waiting/blocked umbrellas carry it so the
        # client folds them under a collapsed 보류 toggle; open ones stay on screen.
        con = sqlite3.connect(M.TODO_DB)
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'',?,?,?,?)", [
                # slug, title, status, tags, parent, is_parent, worker_mode
                ("fxb", "blocked umbrella", "blocked", "todo", None, 1, None),
                ("fxb-a", "ba", "open", "todo", "fxb", 0, None),
            ])
        con.commit()
        con.close()
        by = {p["slug"]: p for p in M.collect_status()["projects"]}
        self.assertTrue(by["fxq"]["on_hold"])     # waiting
        self.assertTrue(by["fxb"]["on_hold"])     # blocked
        self.assertFalse(by["fxp"]["on_hold"])    # open


class ProjectLastActivityTests(unittest.TestCase):
    """A project row's last_activity/last_age is the newest of run dir, ledger
    update, the subtree's task md `updated` and linked Memory/sessions journal
    `updated` — so a project worked by hand today reads as today even when its
    worker runs are weeks old (research-staff-job-search showed 「41d 전」)."""

    def setUp(self):
        self.tmp = _install_status_fixture(self)
        con = sqlite3.connect(M.TODO_DB)
        con.execute("ALTER TABLE tasks ADD COLUMN updated TEXT")
        con.executemany(
            "INSERT INTO tasks (slug,title,status,due,next_action,tags,parent_slug,"
            "is_parent,worker_mode) VALUES (?,?,'open','-','','todo',?,?,NULL)",
            [("fxm", "m", None, 1), ("fxm-a", "ma", "fxm", 0), ("fxm-b", "mb", "fxm", 0)])
        con.commit()
        con.close()
        self.now = dt.datetime.now().replace(microsecond=0)
        self.today = self.now.date()

    def _set_updated(self, slug, value):
        con = sqlite3.connect(M.TODO_DB)
        con.execute("UPDATE tasks SET updated=? WHERE slug=?", (value, slug))
        con.commit()
        con.close()

    def _ledger(self, slug, when: dt.datetime):
        (self.tmp / "assign" / f"{slug}.json").write_text(json.dumps(
            {"task_id": slug, "agent_id": "w1", "state": "awaiting_human",
             "updated_ts": when.astimezone().isoformat(timespec="seconds")}),
            encoding="utf-8")

    def _journal(self, name, text):
        p = M.SESSIONS / name
        p.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        return p

    def _row(self, slug="fxm"):
        return {p["slug"]: p for p in M.collect_status()["projects"]}[slug]

    def _assert_same_day_age(self, row):
        age = row["last_age"]
        self.assertTrue(age, row)
        self.assertFalse(age.startswith("-"), row)
        self.assertFalse(age.endswith("d"), row)

    def test_md_updated_today_without_runs_or_ledger(self):
        self._set_updated("fxm-a", self.today.isoformat())
        r = self._row()
        self.assertTrue(r["last_activity"].startswith(self.today.isoformat()), r)
        self._assert_same_day_age(r)

    def test_md_today_beats_ledger_yesterday(self):
        yesterday = dt.datetime.combine(self.today - dt.timedelta(days=1), dt.time(12))
        self._ledger("fxm-b", yesterday)
        self.assertEqual(self._row()["last_activity"],
                         yesterday.isoformat(timespec="seconds"))    # ledger alone
        self._set_updated("fxm-a", self.today.isoformat())
        r = self._row()
        self.assertTrue(r["last_activity"].startswith(self.today.isoformat()), r)
        self._assert_same_day_age(r)

    def test_no_activity_is_empty(self):
        self._set_updated("fxm", "-")
        self._set_updated("fxm-a", "")
        r = self._row()                                  # fxm-b stays NULL
        self.assertEqual((r["last_activity"], r["last_age"]), ("", ""))

    def test_run_time_is_not_lowered_by_same_day_md(self):
        run = dt.datetime.combine(self.today, dt.time(0, 0, 1))
        (self.tmp / "runs" / (run.strftime("%Y%m%dT%H%M%S") + "-fxm-a")).mkdir()
        self._set_updated("fxm-a", self.today.isoformat())   # md reads as 00:00:00
        self.assertEqual(self._row()["last_activity"], run.isoformat(timespec="seconds"))

    def test_future_md_updated_ignored(self):
        self._set_updated("fxm-a", (self.today + dt.timedelta(days=1)).isoformat())
        self.assertEqual(self._row()["last_activity"], "")

    def test_session_journal_updated_joins_max(self):
        t1 = self.now - dt.timedelta(minutes=10)
        t2 = self.now - dt.timedelta(minutes=20)
        p1 = self._journal(f"{t1.date()}-fxm.testhost.md",
                           f"---\nproject: fxm\nupdated: {t1.astimezone().isoformat()}\n"
                           "status: active\n---\n\n# fxm\n")
        self._journal(f"{t2.date()}-other.md",            # legacy name, linked by task
                      f"---\nproject: unrelated\nupdated: {t2.astimezone().isoformat()}\n"
                      'related_tasks:\n  - "[[fxm-b]]"\n---\n\n# other\n')
        self._set_updated("fxm-a", (self.today - dt.timedelta(days=3)).isoformat())
        r = self._row()
        self.assertEqual(r["last_activity"], t1.isoformat(timespec="seconds"))
        self.assertTrue(r["last_age"].endswith("m"), r)
        p1.unlink()                                       # related_tasks mapping alone
        self.assertEqual(self._row()["last_activity"], t2.isoformat(timespec="seconds"))

    def test_session_journal_fail_soft(self):
        future = (self.now + dt.timedelta(days=1)).astimezone().isoformat()
        self._journal("2026-01-01-garbage.md", "no frontmatter at all\n")
        self._journal("2026-01-01-baddate.md", "---\nproject: fxm\nupdated: not-a-date\n---\n")
        self._journal("2026-01-01-future.md", f"---\nproject: fxm\nupdated: {future}\n---\n")
        self._journal("2026-01-01-binary.md", b"---\nproject: fxm\nupdated: \xff\xfe\n---\n")
        self.assertEqual(self._row()["last_activity"], "")
        with mock.patch.object(M, "SESSIONS", self.tmp / "no-such-dir"):
            self.assertEqual(self._row()["last_activity"], "")

    def test_projects_row_keys_unchanged(self):
        self._set_updated("fxm-a", self.today.isoformat())
        self.assertEqual(set(self._row()), {
            "slug", "title", "project", "status", "worker_mode", "on_hold", "action",
            "due", "leaves_done", "leaves_total", "active", "attention", "priority",
            "last_activity", "last_age"})

    def test_tooltip_names_sources(self):
        self.assertIn("최근 활동 ${esca(r.last_activity)} (run·ledger·md·session 중 최신)",
                      M.HTML)
        self.assertNotIn('title="최근 실행', M.HTML)


class ActiveAgentDefaultTests(unittest.TestCase):
    """active[].agent_is_default (additive, server-decided): the client hides the
    'agent …' line when the runner is the default one. True when the agent is empty
    or equals DEFAULT_RUNNER_AGENT; False for a named non-default agent."""

    def setUp(self):
        self.tmp = _install_status_fixture(self)

    def _active(self, slug, agent):
        d = {"task_id": slug, "state": "in_progress", "updated_ts": "2026-01-01T00:00:05"}
        if agent is not None:
            d["agent_id"] = agent                    # absent key → collect_assignments ''
        (self.tmp / "assign" / ("%s.json" % slug)).write_text(
            json.dumps(d), encoding="utf-8")

    def test_default_or_missing_agent_is_default_true(self):
        self._active("fx-def", M.DEFAULT_RUNNER_AGENT)
        self._active("fx-empty", "")
        self._active("fx-none", None)                 # no agent_id key at all
        active = {r["task"]: r for r in M.collect_status()["active"]}
        for slug in ("fx-def", "fx-empty", "fx-none"):
            self.assertTrue(active[slug]["agent_is_default"], slug)

    def test_named_non_default_agent_is_not_default(self):
        # the base fixture's fx-active-1-run runs under agent 'w1'
        active = {r["task"]: r for r in M.collect_status()["active"]}
        self.assertFalse(active["fx-active-1-run"]["agent_is_default"])


class InfoDietShell(unittest.TestCase):
    """Info-diet contract (2026-10-17) pinned on the static HTML string, mirroring
    DashboardShellTests/GroupFoldShell. Live heights/button-count/390px-no-scroll are
    gated by the run's playwright after-metrics.json, not here."""

    HTML = M.HTML

    def test_copy_button_left_the_list_rows(self):
        # tlabel (list rows) has no ⧉ id button; it sits in the detail view's 기술 정보 (idLine).
        self.assertNotIn("</span> ${copyBtn(slug)}", self.HTML)
        self.assertEqual(self.HTML.count("${copyBtn("), 1)
        self.assertIn("${copyBtn(slug)}</div>`;", self.HTML)
        self.assertIn("${idLine(d.slug)}", self.HTML)
        self.assertIn("${idLine(d.run)}", self.HTML)

    def test_active_agent_line_is_gated(self):
        # the 'agent …' line renders only for a named non-default agent.
        self.assertIn("r.agent&&!r.agent_is_default", self.HTML)

    def test_project_row_has_no_action_prose(self):
        # projRow main is just the title (no next_action .note second line).
        self.assertIn(
            'prj" data-open="task:${esca(r.slug)}">'
            '<div class="main"><div>${tlabel(r.slug,r.title,r.project)}</div></div>',
            self.HTML)

    def test_system_detail_card_and_unified_history(self):
        self.assertIn('id="d-sys"', self.HTML)                     # collapsed 시스템 상세
        self.assertIn("function renderHistory(", self.HTML)        # runs ∪ recent
        # unified row keeps both click targets (run→runRow, task→recentRow).
        self.assertIn("h.k==='run'?runRow(h.row):recentRow(h.row)", self.HTML)
        # runs id anchors preserved (absorbed into 이력, kept as hidden placeholder).
        for anchor in ('id="d-runs"', 'id="cnt-runs"', 'id="recent"', 'id="d-recent"',
                       'id="d-agents"', 'id="d-mode"', 'id="d-deps"'):
            self.assertIn(anchor, self.HTML, anchor)

    def test_projects_split_open_and_hold(self):
        self.assertIn("fill('projects'", self.HTML)                # open projects
        self.assertIn("fill('projects-hold'", self.HTML)           # 보류
        self.assertIn('id="d-projhold"', self.HTML)

    def test_first_screen_lists_are_capped_and_one_line(self):
        # open projects + 진행 중 are bounded (top N + 더보기) so the first screen height
        # stays under the metric thresholds regardless of data volume.
        self.assertIn("PROJLIM", self.HTML)
        self.assertIn("ACTLIM", self.HTML)
        self.assertIn('data-sec="projects"', self.HTML)
        self.assertIn('data-sec="active"', self.HTML)
        self.assertIn("foldFill('active','active'", self.HTML)     # fold kept on the slice
        # project rows are one physical line (no 2-line wrap on 390px).
        self.assertIn(".prj .main>div{white-space:nowrap", self.HTML)

    def test_status_card_three_counts_and_moved_metrics(self):
        for label in ("<span>결정·급한 것</span>", "<span>깨진 것</span>", "<span>실행 중</span>"):
            self.assertIn(label, self.HTML, label)
        # the counts read in section order (docs/dashboard-parity.md "Page layout")
        self.assertLess(self.HTML.index('id="mv-human"'), self.HTML.index('id="mv-attn"'))
        self.assertLess(self.HTML.index('id="mv-attn"'), self.HTML.index('id="mv-active"'))
        # the 3 action counts stay on the first screen (before 시스템 상세); runs today /
        # usage / slots moved into it (after d-sys).
        d_sys = self.HTML.index('id="d-sys"')
        self.assertLess(self.HTML.index('id="mv-attn"'), d_sys)
        self.assertLess(d_sys, self.HTML.index('id="mv-runs"'))
        self.assertLess(d_sys, self.HTML.index('id="usage"'))
        self.assertIn('id="sys-slots"', self.HTML)

    def test_empty_sections_fold_away(self):
        self.assertIn("$('c-attention').hidden=", self.HTML)
        for sub in ("d-humanlife", "d-humandev", "d-humanblocked", "d-humanlater"):
            self.assertIn("$('%s').hidden=" % sub, self.HTML, sub)

    def test_no_external_urls_in_diet(self):
        self.assertNotIn("https://", self.HTML)
        self.assertNotIn("http://", self.HTML)


if __name__ == "__main__":
    unittest.main()


# ---- remote-access gate: --host + MACP_DASHBOARD_TOKEN -----------------------
# The dashboard used to be loopback-only. Making it reachable from a phone
# (tailscale serve / any other exposure) means the token gate is the only thing
# between the public and the vault, so pin its exact behaviour end to end over
# a real socket — not by poking Handler internals.


class _LiveServer:
    """Bind on an ephemeral loopback port with a fixed token, serve in a thread."""

    def __init__(self, token):
        self.srv = M.serve("127.0.0.1", 0, token)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.t.start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()

    def get(self, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, dict(r.getheaders()), body


class RemoteAccessGateTests(unittest.TestCase):
    TOKEN = "s3cret-token"

    def setUp(self):
        # /api/status walks the real vault; stub it so the test is hermetic + fast.
        p = mock.patch.object(M, "collect_status", return_value={"ok": True})
        p.start()
        self.addCleanup(p.stop)

    def test_non_loopback_bind_without_token_refused(self):
        with self.assertRaises(SystemExit):
            M.serve("0.0.0.0", 0, "")
        with self.assertRaises(SystemExit):
            M.serve("0.0.0.0", 0, None)

    def test_loopback_without_token_stays_open(self):
        srv = M.serve("127.0.0.1", 0, "")
        try:
            self.assertIsNone(srv.RequestHandlerClass.token)
        finally:
            srv.server_close()

    def test_no_credential_is_401_for_page_and_api(self):
        with _LiveServer(self.TOKEN) as s:
            for path in ("/", "/api/status"):
                status, _, body = s.get(path)
                self.assertEqual(status, 401, path)
                self.assertNotIn(b"MaestroACP", body[:200] if path == "/" else b"")

    def test_wrong_token_is_401_and_sets_no_cookie(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, _ = s.get("/?token=nope")
            self.assertEqual(status, 401)
            self.assertNotIn("Set-Cookie", hdrs)
            status, _, _ = s.get("/api/status", {"Cookie": f"{M.COOKIE}=nope"})
            self.assertEqual(status, 401)
            status, _, _ = s.get("/api/status", {"Authorization": "Bearer nope"})
            self.assertEqual(status, 401)

    def test_query_token_serves_page_and_sets_httponly_cookie(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, body = s.get(f"/?token={self.TOKEN}")
            self.assertEqual(status, 200)
            self.assertIn(b"<html", body[:100].lower())
            # the favicon rides in the page itself (data URI) — no separate authed request
            self.assertIn(b'<link rel="icon" type="image/svg+xml" href="data:', body)
            ck = hdrs.get("Set-Cookie", "")
            self.assertIn(f"{M.COOKIE}={self.TOKEN}", ck)
            self.assertIn("HttpOnly", ck)
            self.assertIn("SameSite=Strict", ck)
            self.assertIn("Path=/", ck)

    def test_cookie_and_bearer_reach_api_without_resetting_cookie(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, body = s.get("/api/status", {"Cookie": f"{M.COOKIE}={self.TOKEN}"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True})
            self.assertNotIn("Set-Cookie", hdrs)   # only the ?token= landing sets it
            status, _, body = s.get("/api/status", {"Authorization": f"Bearer {self.TOKEN}"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True})

    def test_fresh_query_token_overrides_stale_cookie(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, _ = s.get(f"/?token={self.TOKEN}", {"Cookie": f"{M.COOKIE}=stale"})
            self.assertEqual(status, 200)
            self.assertIn(f"{M.COOKIE}={self.TOKEN}", hdrs.get("Set-Cookie", ""))

    # -- public exposure + auth-failure rate limit (macp-dashboard-public-access) --

    def test_public_exposure_without_token_refused(self):
        # A public tunnel (Funnel/cloudflared) forwards to loopback, so the
        # non-loopback guard can't see it — public_exposure must refuse a tokenless
        # bind even on 127.0.0.1. Both "" and None count as "no token".
        with self.assertRaises(SystemExit):
            M.serve("127.0.0.1", 0, "", public_exposure=True)
        with self.assertRaises(SystemExit):
            M.serve("127.0.0.1", 0, None, public_exposure=True)

    def test_public_exposure_with_token_binds(self):
        srv = M.serve("127.0.0.1", 0, self.TOKEN, public_exposure=True)
        try:
            self.assertEqual(srv.RequestHandlerClass.token, self.TOKEN)
        finally:
            srv.server_close()

    def test_auth_failures_rate_limited_to_429(self):
        n = M.Handler.RL_MAX_FAILS + 1
        with _LiveServer(self.TOKEN) as s:
            results = [s.get("/?token=nope") for _ in range(n)]
        codes = [r[0] for r in results]
        self.assertEqual(codes[0], 401)                    # early failures: plain 401
        self.assertEqual(codes[-1], 429)                   # past the threshold: throttled
        self.assertEqual(set(codes), {401, 429})           # nothing else leaks through
        self.assertEqual(codes.count(429), n - (M.Handler.RL_MAX_FAILS - 1))
        self.assertIn("retry-after", {k.lower() for k in results[-1][1]})   # 429 carries Retry-After

    def test_auth_failure_is_logged_without_the_secret(self):
        secret_guess = "sup3r-secret-guess"
        with self.assertLogs("macp.dashboard", "WARNING") as cm:
            with _LiveServer(self.TOKEN) as s:
                s.get(f"/?token={secret_guess}")
        joined = "\n".join(cm.output)
        self.assertIn("auth failure", joined)
        self.assertIn("client=", joined)
        self.assertNotIn(secret_guess, joined)             # presented secret never logged

    # -- refuse while throttled + per-client buckets
    #    (macp-dashboard-auth-limiter-refuse-while-throttled) --------------------

    def _trip(self, s, headers=None):
        """Send RL_MAX_FAILS wrong guesses; the last one must already be 429."""
        codes = [s.get("/?token=nope", headers)[0] for _ in range(M.Handler.RL_MAX_FAILS)]
        self.assertEqual(codes[-1], 429, codes)

    def test_correct_token_refused_while_throttled(self):
        # The bug: the limit only changed the status code of WRONG guesses; a right
        # token still got 200, so a guesser was never actually blocked.
        with _LiveServer(self.TOKEN) as s:
            self._trip(s)
            for path, hdrs in ((f"/?token={self.TOKEN}", None),
                               ("/api/status", {"Cookie": f"{M.COOKIE}={self.TOKEN}"}),
                               ("/api/status", {"Authorization": f"Bearer {self.TOKEN}"})):
                status, h, body = s.get(path, hdrs)
                self.assertEqual(status, 429, (path, hdrs))
                self.assertIn("retry-after", {k.lower() for k in h})
                self.assertNotIn("Set-Cookie", h)
                self.assertNotIn(b"<html", body.lower())
                self.assertNotIn(b'"ok"', body)

    def test_correct_token_while_throttled_does_not_extend_window(self):
        with _LiveServer(self.TOKEN) as s:
            self._trip(s)
            for _ in range(3):
                self.assertEqual(s.get(f"/?token={self.TOKEN}")[0], 429)
            fails = s.srv.RequestHandlerClass._auth_failures["127.0.0.1"]
            self.assertEqual(len(fails), M.Handler.RL_MAX_FAILS)

    def test_wrong_token_while_throttled_still_counts(self):
        with _LiveServer(self.TOKEN) as s:
            self._trip(s)
            self.assertEqual(s.get("/?token=nope")[0], 429)
            fails = s.srv.RequestHandlerClass._auth_failures["127.0.0.1"]
            self.assertEqual(len(fails), M.Handler.RL_MAX_FAILS + 1)

    def test_access_restored_after_window(self):
        with _LiveServer(self.TOKEN) as s:
            with mock.patch.object(s.srv.RequestHandlerClass, "RL_WINDOW_S", 0.5):
                self._trip(s)
                status, h, _ = s.get(f"/?token={self.TOKEN}")
                self.assertEqual(status, 429)
                retry = {k.lower(): v for k, v in h.items()}["retry-after"]
                self.assertGreaterEqual(int(retry), 1)       # integer seconds, never "0.5"
                time.sleep(0.6)
                self.assertEqual(s.get(f"/?token={self.TOKEN}")[0], 200)

    def test_failures_are_keyed_per_forwarded_client(self):
        # Behind `tailscale serve` everything arrives from 127.0.0.1; one device's
        # typos must not lock out another device (the phone).
        attacker = {"X-Forwarded-For": "100.64.0.9"}
        phone = {"X-Forwarded-For": "100.64.0.2"}
        with _LiveServer(self.TOKEN) as s:
            self._trip(s, attacker)
            self.assertEqual(s.get(f"/?token={self.TOKEN}", phone)[0], 200)
            self.assertEqual(s.get("/?token=nope", phone)[0], 401)
            self.assertEqual(s.get(f"/?token={self.TOKEN}", attacker)[0], 429)

    def test_forwarded_for_uses_rightmost_hop(self):
        # The left part of X-Forwarded-For is client-controlled; rotating it must
        # not escape the bucket keyed on the proxy-appended rightmost hop.
        with _LiveServer(self.TOKEN) as s:
            codes = [s.get("/?token=nope", {"X-Forwarded-For": f"203.0.113.{i}, 100.64.0.9"})[0]
                     for i in range(M.Handler.RL_MAX_FAILS)]
            self.assertEqual(codes[-1], 429, codes)
            status = s.get(f"/?token={self.TOKEN}",
                           {"X-Forwarded-For": "198.51.100.7, 100.64.0.9"})[0]
            self.assertEqual(status, 429)

    def test_tailscale_login_keys_when_no_forwarded_for(self):
        alice = {"Tailscale-User-Login": "alice@example.com"}
        bob = {"Tailscale-User-Login": "bob@example.com"}
        with _LiveServer(self.TOKEN) as s:
            self._trip(s, alice)
            self.assertEqual(s.get(f"/?token={self.TOKEN}", alice)[0], 429)
            self.assertEqual(s.get(f"/?token={self.TOKEN}", bob)[0], 200)
            self.assertIn("user:alice@example.com", s.srv.RequestHandlerClass._auth_failures)

    def test_client_key_ignores_headers_from_non_loopback_peer(self):
        h = M.Handler.__new__(M.Handler)
        hdrs = email.message.Message()
        hdrs["X-Forwarded-For"] = "100.64.0.9"
        hdrs["Tailscale-User-Login"] = "alice@example.com"
        h.headers = hdrs
        h.client_address = ("100.64.0.5", 40000)
        self.assertEqual(h._client_key(), "100.64.0.5")      # remote peer: headers untrusted
        h.client_address = ("127.0.0.1", 1)
        self.assertEqual(h._client_key(), "100.64.0.9")      # loopback proxy: trusted
        h.headers = email.message.Message()
        self.assertEqual(h._client_key(), "127.0.0.1")       # no header: peer IP as before
        long = email.message.Message()
        long["X-Forwarded-For"] = "x" * 500
        h.headers = long
        self.assertEqual(len(h._client_key()), 128)          # bounded dict key / log field

    def test_open_loopback_dashboard_never_throttled(self):
        # Token None = intentionally open loopback page; SMS-ingest failures share
        # the bucket and must not 429 it.
        with _LiveServer(None) as s:
            s.srv.RequestHandlerClass._auth_failures["127.0.0.1"] = (
                [time.monotonic()] * (M.Handler.RL_MAX_FAILS + 1))
            self.assertEqual(s.get("/api/status")[0], 200)

    def test_throttled_refusal_logged_without_the_secret(self):
        with self.assertLogs("macp.dashboard", "WARNING") as cm:
            with _LiveServer(self.TOKEN) as s:
                self._trip(s)
                s.get(f"/?token={self.TOKEN}")
        joined = "\n".join(cm.output)
        self.assertIn("refused while throttled", joined)
        self.assertNotIn(self.TOKEN, joined)


class HealthzTests(unittest.TestCase):
    """`GET /healthz`: a tokenless liveness answer that is outside the auth gate and
    its failure counter, and opens nothing else."""

    TOKEN = "s3cret-token"

    def setUp(self):
        p = mock.patch.object(M, "collect_status", return_value={"ok": True})
        self.collect = p.start()
        self.addCleanup(p.stop)

    def _fails(self, s):
        return list(s.srv.RequestHandlerClass._auth_failures.get("127.0.0.1", ()))

    def test_tokenless_200_with_a_fixed_body_and_nothing_else(self):
        with _LiveServer(self.TOKEN) as s, \
                self.assertNoLogs("macp.dashboard", "WARNING"):
            replies = [s.get("/healthz"),
                       s.get("/healthz", {"Cookie": f"{M.COOKIE}=nope"}),
                       s.get("/healthz", {"Authorization": "Bearer nope"}),
                       s.get("/healthz", {"Authorization": f"Bearer {self.TOKEN}"})]
            self.assertEqual(self._fails(s), [])
        for status, hdrs, body in replies:
            self.assertEqual((status, body), (200, b"ok\n"))
            # No Server (it names the Python version), no Set-Cookie.
            self.assertEqual({k.lower() for k in hdrs},
                             {"content-type", "content-length", "cache-control"})
        self.collect.assert_not_called()

    def test_many_calls_never_throttle_the_client(self):
        with _LiveServer(self.TOKEN) as s:
            for _ in range(M.Handler.RL_MAX_FAILS + 2):
                self.assertEqual(s.get("/healthz")[0], 200)
            self.assertEqual(s.get(f"/?token={self.TOKEN}")[0], 200)

    def test_throttled_client_gets_200_and_stays_throttled(self):
        with _LiveServer(self.TOKEN) as s:
            for _ in range(M.Handler.RL_MAX_FAILS):
                s.get("/?token=nope")
            before = self._fails(s)
            self.assertEqual(len(before), M.Handler.RL_MAX_FAILS)
            with self.assertNoLogs("macp.dashboard", "WARNING"):
                self.assertEqual(s.get("/healthz")[0], 200)
            self.assertEqual(self._fails(s), before)
            self.assertEqual(s.get(f"/?token={self.TOKEN}")[0], 429)

    def test_call_between_failures_does_not_reset_the_count(self):
        with _LiveServer(self.TOKEN) as s:
            codes = []
            for _ in range(M.Handler.RL_MAX_FAILS):
                codes.append(s.get("/api/status")[0])
                self.assertEqual(s.get("/healthz")[0], 200)
        self.assertEqual(codes, [401] * (M.Handler.RL_MAX_FAILS - 1) + [429])

    def test_variants_still_need_the_token(self):
        for path in ("/", "/api/status", "/healthz/", "/healthz/../api/status",
                     "/healthz/..", "/healthz?x=1", "/healthz?token=nope", "/healthz;x",
                     "/healthz%2f..%2fapi%2fstatus", "/%68ealthz", "/HEALTHZ",
                     "/healthzz", "/api/healthz", "/api/status?/healthz",
                     "/api/status#/healthz"):
            with self.subTest(path=path), _LiveServer(self.TOKEN) as s, \
                    self.assertLogs("macp.dashboard", "WARNING") as cm:
                status, _, body = s.get(path)
                self.assertEqual(status, 401)
                self.assertNotIn(b'"ok"', body)
                self.assertEqual(len(self._fails(s)), 1)
                self.assertIn("auth failure", cm.output[0])
        self.collect.assert_not_called()


class UnknownApiRoutingTests(unittest.TestCase):
    """Unknown /api/* paths must 404 as JSON, not fall through to the HTML page
    (macp-dashboard-unknown-api-404-json); /api/status must match exactly."""

    TOKEN = "s3cret-token"

    def setUp(self):
        p = mock.patch.object(M, "collect_status", return_value={"ok": True})
        p.start()
        self.addCleanup(p.stop)

    def test_unknown_api_path_is_404_json(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, body = s.get(f"/api/nope?token={self.TOKEN}")
        self.assertEqual(status, 404)
        self.assertEqual(hdrs.get("Content-Type"), "application/json")
        self.assertIn("error", json.loads(body))

    def test_status_prefix_without_exact_match_is_404(self):
        with _LiveServer(self.TOKEN) as s:
            status, _, _ = s.get(f"/api/statusXYZ?token={self.TOKEN}")
        self.assertEqual(status, 404)

    def test_exact_status_path_is_200_json(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, body = s.get(f"/api/status?token={self.TOKEN}")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("Content-Type"), "application/json")
        self.assertEqual(json.loads(body), {"ok": True})

    def test_root_path_is_200_html(self):
        with _LiveServer(self.TOKEN) as s:
            status, hdrs, body = s.get(f"/?token={self.TOKEN}")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body[:100].lower())


# ---- usage card: "when does the HOLD lift?" -----------------------------------

class UsageHoldTimingTests(unittest.TestCase):
    """collect_usage must surface the guard's absolute blocked_until AND a
    server-computed countdown, so the card can say "해제 2시간 10분 뒤" instead of
    only OPEN/HOLD. Reads a synthetic latest.json under a temp STATE dir."""

    def _with_state(self, decision, fetched_ago=60):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (Path(d) / "usage_guard").mkdir()
        now = M.dt.datetime.now().timestamp()
        (Path(d) / "usage_guard" / "latest.json").write_text(json.dumps(
            {"fetched_at": now - fetched_ago, "decision": decision}))
        p = mock.patch.object(M, "STATE", Path(d))
        p.start()
        self.addCleanup(p.stop)
        return now

    def test_hold_exposes_blocked_until_and_countdown(self):
        now = self._with_state({
            "allowed": False, "reason": "weekly ahead of pace",
            "blocked_until": None, "windows": [
                {"name": "session", "utilization": 8.0, "resets_at": None, "blocked": False},
                {"name": "weekly", "utilization": 52.0, "resets_at": None, "blocked": True}]})
        # fill epochs relative to the same clock the collector uses
        until, s_reset, w_reset = now + 2 * 3600 + 600, now + 1800, now + 4 * 86400
        st = json.loads((M.STATE / "usage_guard" / "latest.json").read_text())
        st["decision"]["blocked_until"] = until
        st["decision"]["windows"][0]["resets_at"] = s_reset
        st["decision"]["windows"][1]["resets_at"] = w_reset
        (M.STATE / "usage_guard" / "latest.json").write_text(json.dumps(st))

        u = M.collect_usage()
        self.assertFalse(u["allowed"])
        self.assertAlmostEqual(u["blocked_until"], until, places=3)
        self.assertTrue(2 * 3600 + 590 <= u["blocked_in_s"] <= 2 * 3600 + 600, u["blocked_in_s"])
        self.assertTrue(1790 <= u["session_resets_in_s"] <= 1800)
        self.assertTrue(4 * 86400 - 10 <= u["weekly_resets_in_s"] <= 4 * 86400)
        self.assertAlmostEqual(u["weekly_resets_at"], w_reset, places=3)

    def test_open_has_no_hold_but_still_reports_resets(self):
        now = self._with_state({"allowed": True, "reason": None, "blocked_until": None,
                                "windows": [{"name": "session", "utilization": 3.0,
                                             "resets_at": 0}]})
        st = json.loads((M.STATE / "usage_guard" / "latest.json").read_text())
        st["decision"]["windows"][0]["resets_at"] = now + 900
        (M.STATE / "usage_guard" / "latest.json").write_text(json.dumps(st))
        u = M.collect_usage()
        self.assertTrue(u["allowed"])
        self.assertIsNone(u["blocked_until"])
        self.assertIsNone(u["blocked_in_s"])
        self.assertTrue(890 <= u["session_resets_in_s"] <= 900)
        self.assertIsNone(u["weekly_resets_at"])

    def test_expired_hold_reports_negative_countdown(self):
        # guard tick hasn't run yet; the card must say "예정 시각 지남", not a bogus wait
        now = self._with_state({"allowed": False, "reason": "x", "blocked_until": 1, "windows": []})
        st = json.loads((M.STATE / "usage_guard" / "latest.json").read_text())
        st["decision"]["blocked_until"] = now - 120
        (M.STATE / "usage_guard" / "latest.json").write_text(json.dumps(st))
        u = M.collect_usage()
        self.assertLess(u["blocked_in_s"], 0)

    def test_garbage_blocked_until_is_none_not_crash(self):
        self._with_state({"allowed": False, "reason": "x", "blocked_until": "soon", "windows": []})
        u = M.collect_usage()
        self.assertIsNone(u["blocked_until"])
        self.assertIsNone(u["blocked_in_s"])


# ---- usage card: idle / HOLD / blind must stay distinguishable on 429/no-data --


class UsageNoDataVisibilityTests(unittest.TestCase):
    """collect_usage must still surface last-good utilization + staleness, the
    last fetch error, and the next-retry time when the decision has no fresh
    windows (429/no-data) — reading the state file only, never the network."""

    def _with_state(self, state):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (Path(d) / "usage_guard").mkdir()
        (Path(d) / "usage_guard" / "latest.json").write_text(json.dumps(state))
        p = mock.patch.object(M, "STATE", Path(d))
        p.start()
        self.addCleanup(p.stop)

    def test_collect_usage_exposes_stale_error_next_retry(self):
        now = M.dt.datetime.now().timestamp()
        self._with_state({
            "fetched_at": now - 7200,
            "usage": {"five_hour": {"utilization": 42.0},
                      "seven_day": {"utilization": 63.0}},
            "error": "HTTPError: HTTP Error 429: Too Many Requests",
            "next_retry_at": now + 300,
            "decision": {                       # no-data decision -> empty windows
                "allowed": True,
                "reason": "no usage data (HTTPError: 429) — fail-open",
                "windows": [], "stale": True,
            },
        })
        u = M.collect_usage()
        # last-good utilization survives the empty decision windows
        self.assertEqual(u["session"], 42.0)
        self.assertEqual(u["weekly"], 63.0)
        self.assertTrue(u["stale"])
        self.assertIn("429", u["last_error"])
        self.assertAlmostEqual(u["next_retry_at"], now + 300, places=3)
        self.assertTrue(250 <= u["next_retry_in_s"] <= 300, u["next_retry_in_s"])

    def test_fresh_window_util_wins_over_snapshot_fallback(self):
        # a fresh decision window is authoritative over the stored snapshot
        now = M.dt.datetime.now().timestamp()
        self._with_state({
            "fetched_at": now - 30,
            "usage": {"five_hour": {"utilization": 42.0}},
            "decision": {"allowed": True, "reason": None, "stale": False,
                         "windows": [{"name": "session", "utilization": 7.0,
                                      "resets_at": None, "blocked": False}]},
        })
        u = M.collect_usage()
        self.assertEqual(u["session"], 7.0)     # fresh window, not the 42 snapshot
        self.assertFalse(u["stale"])
        self.assertIsNone(u["last_error"])


# ---- redesigned shell: mobile-first triage, no full re-render, offline-capable --
# The 2026-09-13 UX redesign is a front-end rewrite of the `HTML` constant only —
# these pin the acceptance criteria that need no browser (the height / scroll /
# contrast criteria are gated by the run's playwright shots, recorded in run.log).
# All assertions read the static string, so they pass with or without a vault.


class DashboardShellTests(unittest.TestCase):
    HTML = M.HTML

    def test_doctype_and_html_lead_the_document(self):
        # the token gate reads `<html` in the first bytes — keep it leading, no
        # preceding comment (RemoteAccessGateTests asserts this over a socket too).
        self.assertIn(b"<html", self.HTML.encode("utf-8")[:100].lower())

    def test_no_external_urls(self):
        # AC#5: offline-near — no CDN, external font, or external script/style ref.
        self.assertNotIn("https://", self.HTML)
        self.assertNotIn("http://", self.HTML)
        self.assertNotIn("<script src", self.HTML)
        # the only <link> is the inline data-URI favicon — data: is not external.
        links = re.findall(r"<link\b[^>]*>", self.HTML)
        self.assertEqual(len(links), 1, links)
        self.assertIn('rel="icon"', links[0])
        self.assertIn('href="data:image/svg+xml;base64,', links[0])

    def test_full_rerender_removed(self):
        # AC#9: the 3s poll must not wipe #app wholesale (that reset every open
        # <details> / page scroll / 더보기). Both quote styles, plus the positive
        # signal that the mount()/update() split exists.
        self.assertNotIn("app.innerHTML=''", self.HTML)
        self.assertNotIn('app.innerHTML=""', self.HTML)
        self.assertIn("function mount(", self.HTML)
        self.assertIn("function update(", self.HTML)

    def test_required_section_ids(self):
        # first-screen triage anchors the JS updates in place.
        for anchor in ('id="app"', 'id="c-status"', 'id="c-human"',
                       'id="c-attention"', 'id="c-recent"'):
            self.assertIn(anchor, self.HTML, anchor)

    def test_header_and_footer_anchors(self):
        for anchor in ('id="hstate"', 'id="hdot"', 'id="clock"', 'id="upd"'):
            self.assertIn(anchor, self.HTML, anchor)

    def test_base_font_ge_13px(self):
        # AC#8: base font >=13px (the body shorthand font size).
        m = re.search(r"body\{[^}]*font:(\d+)px", self.HTML)
        self.assertIsNotNone(m, "body{...font:NNpx...} rule not found")
        self.assertGreaterEqual(int(m.group(1)), 13)

    def test_status_top_level_keys_preserved(self):
        # AC#3: /api/status contract — the front-end rewrite adds no backend change,
        # so every documented top-level key must still be produced.
        _install_status_fixture(self)
        d = M.collect_status()
        for key in ("now", "worker_busy", "paused", "runs_today", "active",
                    "attention", "human", "deps", "recent", "runs", "agents",
                    "todo", "usage"):
            self.assertIn(key, d, key)


class ThemeShellTests(unittest.TestCase):
    """Light/dark theme (docs/dashboard-parity.md §"테마"): default auto follows
    prefers-color-scheme, a header button cycles auto→light→dark, the choice is
    stored under localStorage['mdash.theme'] and applied pre-paint to
    <html data-theme> so an explicit light choice never flashes the dark default."""

    HTML = M.HTML

    # Contract §2 light palette — 11 tokens, exact hex.
    LIGHT_HEX = ("#f6f8fa", "#ffffff", "#d0d7de", "#eaeef2", "#1f2328",
                 "#59636e", "#1a7f37", "#cf222e", "#9a6700", "#0969da", "#8250df")

    def test_theme_plumbing_strings_present(self):
        # storage key, the data-theme attribute selector, the auto media query,
        # and the color-scheme meta all exist.
        self.assertIn("mdash.theme", self.HTML)
        self.assertIn("data-theme", self.HTML)
        self.assertIn("prefers-color-scheme", self.HTML)
        self.assertIn('<meta name="color-scheme"', self.HTML)

    def test_prepaint_script_runs_before_css(self):
        # AC: the saved theme is applied before first paint — the inline <script>
        # that reads mdash.theme must precede <style> (and have no src: offline).
        style_at = self.HTML.index("<style>")
        head = self.HTML[:style_at]
        self.assertIn("mdash.theme", head)
        self.assertIn("dataset.theme", head)
        self.assertIn("<script>", head)
        self.assertNotIn("<script src", head)

    def test_light_palette_hex_present(self):
        for hexv in self.LIGHT_HEX:
            self.assertIn(hexv, self.HTML, hexv)

    def test_dark_palette_preserved(self):
        # the dark :root defaults stay byte-for-byte (contract §2 다크 현행).
        for hexv in ("#0d1117", "#161b22", "#30363d", "#242b34", "#e6edf3",
                     "#9ba5b0", "#3fb950", "#f85149", "#d29922", "#58a6ff", "#bc8cff"):
            self.assertIn(hexv, self.HTML, hexv)

    def test_hardcoded_surface_hex_removed(self):
        # the dark-only hardcoded surfaces/badge hex are gone (replaced by tokens /
        # color-mix) so light has no black-background residue (parity §2 하드코딩 금지).
        for stale in ("#21262d", "#1c2129", "#12321f", "#56d364", "#3d1a1a",
                      "#ff9a92", "#122b40", "#79c0ff", "#3a2d10", "#e3b341",
                      "#262c34", "#1f2a36", "#a5b4c7", "#2a2140", "#d2b4ff", "#132a3d"):
            self.assertNotIn(stale, self.HTML, stale)

    def test_header_toggle_button(self):
        # one header button, cyclable, with an aria-label and the 3 state labels.
        self.assertIn('id="theme"', self.HTML)
        m = re.search(r'<button id="theme"[^>]*aria-label="[^"]+"', self.HTML)
        self.assertIsNotNone(m, "header #theme button with aria-label not found")
        self.assertIn("'auto','light','dark'", self.HTML)
        for lbl in ("자동", "라이트", "다크"):
            self.assertIn(lbl, self.HTML, lbl)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _path_points(d):
    """Vertices of an SVG path built from line commands only (M L H V Z, both
    cases, implicit repeats). Any other command fails the test, so a future curve
    forces this walker to be updated rather than silently passing."""
    tokens = re.findall(r"[A-Za-z]|-?(?:\d+\.?\d*|\.\d+)", d)
    pts, x, y, sx, sy, cmd, i = [], 0.0, 0.0, 0.0, 0.0, None, 0
    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
            if cmd in "Zz":
                x, y = sx, sy
                continue
        if cmd is None or cmd not in "MmLlHhVv":
            raise AssertionError(f"unsupported path command {cmd!r} in {d!r}")
        rel = cmd.islower()
        if cmd in "Hh":
            v = float(tokens[i])
            x = x + v if rel else v
            i += 1
        elif cmd in "Vv":
            v = float(tokens[i])
            y = y + v if rel else v
            i += 1
        else:
            px, py = float(tokens[i]), float(tokens[i + 1])
            x, y = (x + px, y + py) if rel else (px, py)
            i += 2
            if cmd in "Mm":
                sx, sy = x, y
                cmd = "l" if rel else "L"  # implicit pairs after a moveto are linetos
        pts.append((x, y))
    return pts


class LogoFaviconTests(unittest.TestCase):
    """The canonical logo is the engine's own `LOGO_SVG` constant — the web
    favicon and the app's adaptive-icon source. The engine ships the logo only as
    this constant, so every property below is pinned against it (no vault file)."""

    def _root(self):
        return ET.fromstring(M.LOGO_SVG)

    def test_head_favicon_decodes_to_canonical_svg(self):
        m = re.search(r'<link rel="icon" type="image/svg\+xml" '
                      r'href="data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)">', M.HTML)
        self.assertIsNotNone(m, "favicon <link> not found")
        self.assertLess(m.start(), M.HTML.index("</head>"))
        self.assertEqual(base64.b64decode(m.group(1)).decode("utf-8"), M.LOGO_SVG)

    def test_svg_is_pure_vector_two_colors(self):
        root = self._root()
        self.assertEqual(_local(root.tag), "svg")
        self.assertEqual(root.get("viewBox"), "0 0 24 24")
        colors = set()
        for el in root.iter():
            self.assertIn(_local(el.tag), {"svg", "rect", "path", "circle"}, el.tag)
            for attr, val in el.attrib.items():
                self.assertNotEqual(_local(attr), "href", el.tag)
                if _local(attr) in ("fill", "stroke") and val != "none":
                    colors.add(val.lower())
        self.assertEqual(colors, {"#0d1117", "#58a6ff"})

    def test_foreground_within_adaptive_safe_zone(self):
        # adaptive icon: 66dp safe zone of the 108dp canvas, centred → 61% of 24.
        lo = 24 * (1 - 66 / 108) / 2
        hi = 24 - lo
        checked = 0
        for el in self._root().iter():
            tag = _local(el.tag)
            half = float(el.get("stroke-width", "0")) / 2
            if tag == "circle":
                cx, cy, r = (float(el.get(k)) for k in ("cx", "cy", "r"))
                box = (cx - r - half, cy - r - half, cx + r + half, cy + r + half)
            elif tag == "path":
                pts = _path_points(el.get("d"))
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                box = (min(xs) - half, min(ys) - half, max(xs) + half, max(ys) + half)
            else:
                continue  # svg root + the full-canvas background rect
            checked += 1
            for edge in box:
                self.assertGreaterEqual(edge, lo, (tag, box))
                self.assertLessEqual(edge, hi, (tag, box))
        self.assertGreaterEqual(checked, 2)

    def test_strokes_are_bold(self):
        # 16px legibility proxy: stroke >= 2 of 24 units renders >= ~1.3px.
        widths = [float(el.get("stroke-width")) for el in self._root().iter()
                  if el.get("stroke-width") is not None]
        self.assertTrue(widths, "no foreground stroke")
        for w in widths:
            self.assertGreaterEqual(w, 2)

    def test_path_walker_rejects_curves(self):
        self.assertEqual(_path_points("M1 2h3v4l-1-1z"), [(1, 2), (4, 2), (4, 6), (3, 5)])
        with self.assertRaises(AssertionError):
            _path_points("M0 0C1 1 2 2 3 3")


class WorkerRunningDetection(unittest.TestCase):
    """`_worker_running()` — the source of the header's 워커 실행중 / 유휴 badge.

    2026-09-20: the badge read "유휴 (idle)" while an Implement stage had been running
    for 28 minutes. Cause: `pgrep -fl` prints the process NAME only (procps-ng), so
    every line was "1696592 claude" and the `"claude -p" in line` filter matched
    nothing — `worker_busy` could never be True. These tests pin the flags and both
    output shapes so a revert to `-l` fails here instead of silently on the dashboard.

    2026-10-25: scoped to THIS vault. pgrep sees every `claude -p` on the host, so an
    empty scratch vault read "worker running — 3 claude stage(s)" from other vaults'
    stages. A process now counts only if its argv carries this vault's absolute
    run_dir prefix. Hermetic: VAULT/RUNS point at a temp dir.
    """

    # What `pgrep -fl "claude -p"` printed instead — name only, no flags, no prompt.
    FL_LINE = "1696592 claude"
    RUN_ID = "20490102T030000-demo"

    def setUp(self):
        self.vault = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.vault, True)
        self.runs = self.vault / "Worker" / "runs"
        for name, val in (("VAULT", self.vault), ("RUNS", self.runs)):
            p = mock.patch.object(M, name, val)
            p.start()
            self.addCleanup(p.stop)

    def af_line(self, pid=1696592, runs=None):
        """What `pgrep -af "claude -p"` prints when argv newlines are escaped:
        one line per process, prompt truncated here, run metadata at the end."""
        runs = self.runs if runs is None else runs
        return (f"{pid} claude -p You are the **Implement agent (I)** of an autonomous "
                f"implementation worker pipeline. # Run metadata - run_id: `{self.RUN_ID}` "
                f"- run_dir: `{runs}/{self.RUN_ID}` - stage: `implement`")

    def af_multiline(self, pid=1696592, runs=None):
        """Raw-newline form: the run_dir line sits many lines after the head line,
        and some prompt lines start with a digit (must not open a new record)."""
        runs = self.runs if runs is None else runs
        return "\n".join([
            f"{pid} claude -p You are the **Implement agent (I)** of an autonomous",
            "implementation worker pipeline.",
            "1. Read requirements",
            "2. Read the plan",
            "# Run metadata (injected by orchestrator)",
            f"- run_id: `{self.RUN_ID}`",
            f"- run_dir: `{runs}/{self.RUN_ID}`",
            "- stage: `implement`",
        ])

    def _run_with(self, stdout):
        captured = {}

        def fake_run(argv, **kw):
            captured["argv"] = argv
            return types.SimpleNamespace(stdout=stdout)

        with mock.patch.object(M.subprocess, "run", side_effect=fake_run):
            return M._worker_running(), captured["argv"]

    def test_uses_a_not_l_so_the_full_command_line_is_matched(self):
        _, argv = self._run_with("")
        self.assertEqual(argv[0], "pgrep")
        flags = argv[1]
        self.assertIn("a", flags, f"pgrep needs -a to print full command lines, got {flags!r}")
        self.assertIn("f", flags, f"pgrep needs -f to match the full command line, got {flags!r}")
        self.assertNotIn("l", flags, "-l prints the process NAME only — the 2026-09-20 idle-badge bug")

    def test_running_stage_is_detected(self):
        found, _ = self._run_with(self.af_line() + "\n")
        self.assertTrue(found, "a live `claude -p` stage must make worker_busy truthy")
        self.assertEqual(found, ["claude -p"], "prompt text must not leak into the return value")

    def test_two_stages_counted_separately(self):
        found, _ = self._run_with(self.af_line() + "\n" + self.af_line(1696593) + "\n")
        self.assertEqual(len(found), 2)

    def test_multiline_argv_stage_is_detected(self):
        found, _ = self._run_with(self.af_multiline() + "\n")
        self.assertEqual(found, ["claude -p"])

    def test_two_multiline_stages_counted_separately(self):
        found, _ = self._run_with(self.af_multiline() + "\n" + self.af_multiline(1696593) + "\n")
        self.assertEqual(len(found), 2)

    def test_other_vault_stage_does_not_count(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        other_runs = other / "Worker" / "runs"
        found, _ = self._run_with(self.af_line(runs=other_runs) + "\n"
                                  + self.af_multiline(1696593, runs=other_runs) + "\n")
        self.assertEqual(found, [])

    def test_prefix_sibling_vault_does_not_count(self):
        sibling_runs = Path(str(self.vault) + "2") / "Worker" / "runs"
        found, _ = self._run_with(self.af_line(runs=sibling_runs) + "\n")
        self.assertEqual(found, [])

    def test_brief_and_probe_without_run_dir_do_not_count(self):
        found, _ = self._run_with(
            "4242 claude -p ok\n"
            "4243 claude -p Write today's daily brief to Todo/Briefings/2049-01-02.md\n")
        self.assertEqual(found, [])

    def test_mixed_counts_only_this_vault(self):
        other_runs = Path(str(self.vault) + "-other") / "Worker" / "runs"
        probe = "4242 claude -p ok"
        single = "\n".join([self.af_line(), self.af_line(1696593, runs=other_runs), probe])
        found, _ = self._run_with(single + "\n")
        self.assertEqual(len(found), 1)
        # Multi-line: our record first, the other vault's AFTER it — its continuation
        # lines must not be credited to our record, nor ours to theirs.
        multi = "\n".join([probe, self.af_multiline(), self.af_multiline(1696593, runs=other_runs)])
        found, _ = self._run_with(multi + "\n")
        self.assertEqual(len(found), 1)
        # Reverse order: the other vault first, then a probe, then nothing of ours.
        multi = "\n".join([self.af_multiline(1696593, runs=other_runs), probe])
        found, _ = self._run_with(multi + "\n")
        self.assertEqual(found, [])

    def test_v1_vault_root_line_alone_does_not_count(self):
        # The v1 worker.py stage metadata (relative run_dir + "- vault_root:" line)
        # has no live writer since the v1 worker was deleted (D6); only the absolute
        # run_dir prefix ties a stage to this vault now.
        legacy = (f"1696592 claude -p You are the Implement agent. - run_dir: "
                  f"`Worker/runs/{self.RUN_ID}` - vault_root: `{self.vault}` - stage: `implement`")
        found, _ = self._run_with(legacy + "\n")
        self.assertEqual(found, [])

    def test_markers_include_resolved_form(self):
        link_parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, link_parent, True)
        link = link_parent / "vault-link"
        link.symlink_to(self.vault)
        markers = M._vault_stage_markers(link / "Worker" / "runs")
        self.assertIn(f"{link}/Worker/runs/", markers)
        self.assertIn(f"{self.vault.resolve()}/Worker/runs/", markers)
        self.assertEqual(len(markers), 2)
        self.assertEqual(len(markers), len(set(markers)))

    def test_name_only_output_does_not_count(self):
        # The shape the old flags produced. Kept as documentation of the failure mode:
        # if the flags regress, test_uses_a_not_l fails and this one shows why.
        found, _ = self._run_with(self.FL_LINE + "\n")
        self.assertEqual(found, [])

    def test_no_process_is_idle(self):
        found, _ = self._run_with("")
        self.assertEqual(found, [])

    def test_pgrep_failure_is_not_busy(self):
        with mock.patch.object(M.subprocess, "run", side_effect=OSError("pgrep missing")):
            self.assertEqual(M._worker_running(), [])


# ---- /api/run: one run's tap-through detail ------------------------------------


class RunDetailTests(unittest.TestCase):
    """Hermetic: RUNS/ASSIGN/TODO_DB point at a temp tree, never the live vault."""

    RUN = "20490102T030000-demo-task"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name, val in (("RUNS", self.tmp / "runs"), ("ASSIGN", self.tmp / "assign"),
                          ("TODO_DB", self.tmp / "todo.db")):
            p = mock.patch.object(M, name, val)
            p.start()
            self.addCleanup(p.stop)
        rd = self.tmp / "runs" / self.RUN
        rd.mkdir(parents=True)
        (rd / "run.log").write_text(
            "x" * 9000 + "\n=== research (rc=0) ===\n=== implement (rc=1) ===\ntail-marker\n",
            encoding="utf-8")
        (rd / "report.md").write_text("# report", encoding="utf-8")
        (rd / "requirements.md").write_text("# req", encoding="utf-8")
        (rd / "notes.md").write_text("n", encoding="utf-8")
        (rd / "stages.json").write_text("{}", encoding="utf-8")
        (self.tmp / "assign").mkdir()
        (self.tmp / "assign" / "demo-task.json").write_text(json.dumps(
            {"task_id": "demo-task", "state": "failed", "agent_id": "w1",
             "refail_count": 2, "last_note": "boom"}), encoding="utf-8")

    def test_detail_shape_and_artifact_order(self):
        d = M.collect_run_detail(self.RUN)
        self.assertEqual(d["slug"], "demo-task")
        self.assertEqual(d["date"], "2049-01-02")
        self.assertEqual(d["when"], "030000")
        self.assertEqual(d["stages"], [{"name": "research", "rc": 0},
                                       {"name": "implement", "rc": 1}])
        self.assertEqual([a["name"] for a in d["artifacts"]],
                         ["requirements.md", "report.md", "notes.md"])
        self.assertEqual(d["artifacts"][0]["content"], "# req")
        self.assertEqual(d["ledger"]["state"], "failed")
        self.assertEqual(d["ledger"]["refail"], 2)
        self.assertEqual(d["task"], {})          # no todo.db → empty, not a crash

    def test_log_tail_keeps_the_end(self):
        d = M.collect_run_detail(self.RUN)
        self.assertTrue(d["log_truncated"])
        self.assertEqual(len(d["log_tail"]), M.LOG_TAIL_MAX)
        self.assertTrue(d["log_tail"].rstrip().endswith("tail-marker"))

    def test_large_artifact_is_capped(self):
        (self.tmp / "runs" / self.RUN / "verify.md").write_text(
            "v" * (M.ARTIFACT_MAX + 10), encoding="utf-8")
        a = {x["name"]: x for x in M.collect_run_detail(self.RUN)["artifacts"]}["verify.md"]
        self.assertTrue(a["truncated"])
        self.assertEqual(len(a["content"]), M.ARTIFACT_MAX)
        self.assertEqual(a["size"], M.ARTIFACT_MAX + 10)

    def test_malformed_or_traversal_ids_are_rejected(self):
        (self.tmp / "secret").mkdir()
        for bad in ("", "../secret", "20490102T030000-../../secret", "demo-task",
                    "20490102T030000-a/b", "20490102T030000-.hidden",
                    "20490102T030000-missing"):
            self.assertIsNone(M.collect_run_detail(bad), bad)

    def test_endpoint_200_404_and_token_gate(self):
        with _LiveServer("tok") as s:
            status, _, _ = s.get(f"/api/run?id={self.RUN}")
            self.assertEqual(status, 401)
            auth = {"Authorization": "Bearer tok"}
            status, _, body = s.get(f"/api/run?id={self.RUN}", auth)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["run"], self.RUN)
            status, _, _ = s.get("/api/run?id=..%2Fsecret", auth)
            self.assertEqual(status, 404)
            status, _, _ = s.get("/api/run", auth)
            self.assertEqual(status, 404)


# ---- /api/task: one task's tap-through detail ----------------------------------


class TaskDetailTests(unittest.TestCase):
    """Hermetic like RunDetailTests; ITEMS points at a temp tree too."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name, val in (("RUNS", self.tmp / "runs"), ("ASSIGN", self.tmp / "assign"),
                          ("TODO_DB", self.tmp / "todo.db"), ("ITEMS", self.tmp / "items")):
            p = mock.patch.object(M, name, val)
            p.start()
            self.addCleanup(p.stop)
        for d in ("runs", "assign", "items"):
            (self.tmp / d).mkdir()
        (self.tmp / "items" / "demo.md").write_text(
            "---\nstatus: open\n---\n\n# Demo\n\n- [ ] step\n", encoding="utf-8")
        for run in ("20490101T010000-demo", "20490102T020000-demo",
                    "20490103T030000-other-demo"):     # suffix-alike, NOT demo's
            (self.tmp / "runs" / run).mkdir()
        (self.tmp / "runs" / "20490102T020000-demo" / "run.log").write_text(
            "=== quick (rc=0) ===\n", encoding="utf-8")
        (self.tmp / "assign" / "demo.json").write_text(json.dumps(
            {"task_id": "demo", "state": "done", "last_note": "ok"}), encoding="utf-8")

    def test_detail_shape_runs_exact_and_newest_first(self):
        d = M.collect_task_detail("demo")
        self.assertEqual(d["slug"], "demo")
        self.assertEqual(d["body"], "# Demo\n\n- [ ] step")    # frontmatter stripped
        self.assertFalse(d["body_truncated"])
        self.assertEqual([r["run"] for r in d["runs"]],
                         ["20490102T020000-demo", "20490101T010000-demo"])
        self.assertEqual(d["runs"][0]["stages"], [{"name": "quick", "rc": 0}])
        self.assertEqual(d["ledger"]["state"], "done")
        self.assertEqual(d["task"], {})

    def test_ledger_only_task_still_resolves(self):
        (self.tmp / "assign" / "orphan.json").write_text(
            json.dumps({"state": "failed"}), encoding="utf-8")
        self.assertEqual(M.collect_task_detail("orphan")["ledger"]["state"], "failed")

    def test_unknown_malformed_and_traversal_slugs_are_none(self):
        for bad in ("", "nope", "../items/demo", "a/b", ".hidden", "demo.md/.."):
            self.assertIsNone(M.collect_task_detail(bad), bad)

    def test_endpoint_200_404_and_token_gate(self):
        with _LiveServer("tok") as s:
            self.assertEqual(s.get("/api/task?slug=demo")[0], 401)
            auth = {"Authorization": "Bearer tok"}
            status, _, body = s.get("/api/task?slug=demo", auth)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["slug"], "demo")
            self.assertEqual(s.get("/api/task?slug=nope", auth)[0], 404)
            self.assertEqual(s.get("/api/task", auth)[0], 404)


# ---- task grouping (fold): server _group_of + collect_status stamp + client shell --
# 2026-09-25 feature: a section with many rows of the same project (e.g. 21 "사람 몫"
# rows of research-staff-job-search) collapses same-project rows under one folded
# header. The grouping key is computed by ONE server helper (_group_of); the web
# client folds and persists the open/closed state. These pin the server contract and
# the static-HTML client contract; the live fold/expand + 390px no-scroll are gated by
# the run's playwright shots (recorded in run.log). Appended — no existing test touched.


class GroupOf(unittest.TestCase):
    """Pure _group_of(row): the single grouping-key rule — row['project'] or ''."""

    def test_project_present_is_the_group(self):
        self.assertEqual(M._group_of({"project": "advote"}), "advote")

    def test_missing_project_is_no_group(self):
        self.assertEqual(M._group_of({}), "")

    def test_empty_string_project_is_no_group(self):
        self.assertEqual(M._group_of({"project": ""}), "")

    def test_none_project_is_no_group(self):
        self.assertEqual(M._group_of({"project": None}), "")

    def test_only_project_matters(self):
        self.assertEqual(M._group_of({"project": "x", "slug": "y", "state": "z"}), "x")


class WorkerBusyScopedToVaultStatus(unittest.TestCase):
    """/api/status for an EMPTY vault while another vault's stages run on the host
    (discovery 2026-10-25 smoke 2: a scratch vault read "worker running — 3 claude
    stage(s)"). `_worker_running` is NOT stubbed — only pgrep's stdout is canned —
    so the real filter feeds worker_busy and the worker_state ladder. Hermetic:
    every vault path points at a temp dir; the host profile's budget is forced off."""

    def setUp(self):
        self.vault = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.vault, True)
        self.runs = self.vault / "Worker" / "runs"
        paths = {"VAULT": self.vault, "RUNS": self.runs,
                 "ASSIGN": self.vault / "Worker" / "assignments",
                 "STATE": self.vault / "Worker" / "_state",
                 "TODO_DB": self.vault / "Todo" / "todo.db",
                 "ITEMS": self.vault / "Todo" / "items",
                 "SESSIONS": self.vault / "Memory" / "sessions",
                 "REGISTRY": self.vault / "Worker" / "agents" / "registry.yaml"}
        stubs = {"collect_assignments": [], "_todo_status_map": {}, "_title_map": {},
                 "_project_map": {}, "collect_human": [], "collect_runs": [],
                 "collect_deps": [], "collect_agents": [], "collect_todo": {},
                 "collect_usage": None, "collect_account": {},
                 "collect_account_runtime": {}, "collect_account_slots": {},
                 "collect_queue": {}}
        patches = [mock.patch.object(M, k, v) for k, v in paths.items()]
        patches += [mock.patch.object(M, k, return_value=v) for k, v in stubs.items()]
        patches.append(mock.patch("todo_system.macp.config.load_profile",
                                  side_effect=RuntimeError("no profile in tests")))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _stage(self, pid, runs):
        return (f"{pid} claude -p You are the **Implement agent (I)**. # Run metadata "
                f"- run_dir: `{runs}/20490102T030000-demo` - stage: `implement`")

    def _status_with_pgrep(self, stdout):
        real_run = M.subprocess.run

        def fake_run(argv, *a, **kw):
            if argv and argv[0] == "pgrep":
                return types.SimpleNamespace(stdout=stdout)
            return real_run(argv, *a, **kw)

        with mock.patch.object(M.subprocess, "run", side_effect=fake_run):
            return M.collect_status()

    def test_other_vault_stage_leaves_empty_vault_idle(self):
        other_runs = Path(str(self.vault) + "-other") / "Worker" / "runs"
        sibling_runs = Path(str(self.vault) + "2") / "Worker" / "runs"
        d = self._status_with_pgrep("\n".join([self._stage(101, other_runs),
                                               self._stage(102, sibling_runs),
                                               "103 claude -p ok"]) + "\n")
        self.assertIs(d["worker_busy"], False)
        self.assertNotEqual(d["worker_state"], "running", d["worker_state_detail"])

    def test_this_vault_stage_still_reads_running(self):
        # Positive control: the same path through collect_status DOES see our stage.
        d = self._status_with_pgrep(self._stage(101, self.runs) + "\n")
        self.assertIs(d["worker_busy"], True)
        self.assertEqual(d["worker_state"], "running", d["worker_state_detail"])


class GroupStampingHermetic(unittest.TestCase):
    """collect_status() stamps a str `group` (computed by _group_of) on EVERY
    human/attention/active row. Injected rows guarantee the three sections are
    non-empty so this can't pass vacuously, and prove the add is additive (top-level
    keys + existing row fields survive). Hermetic: every collector is stubbed, so it
    runs with or without a vault DB."""

    def test_group_stamped_on_all_three_sections_from_helper(self):
        active_row = {"task": "advote-1-x", "state": "in_progress", "agent": "w1", "age": "1m"}
        attn_row = {"task": "moksori-2-y", "state": "failed", "note": "boom", "age": "2m"}
        human_row = {"slug": "moksori-3-z", "category": "dev", "why": "backlog",
                     "action": "do it", "project": "moksori"}
        pmap = {"advote-1-x": "advote", "moksori-2-y": "moksori"}
        with mock.patch.object(M, "collect_assignments", return_value=[active_row, attn_row]), \
                mock.patch.object(M, "_todo_status_map", return_value={}), \
                mock.patch.object(M, "_title_map", return_value={}), \
                mock.patch.object(M, "_project_map", return_value=pmap), \
                mock.patch.object(M, "collect_human", return_value=[human_row]), \
                mock.patch.object(M, "collect_runs", return_value=[]), \
                mock.patch.object(M, "collect_deps", return_value=[]), \
                mock.patch.object(M, "collect_agents", return_value=[]), \
                mock.patch.object(M, "collect_todo", return_value={}), \
                mock.patch.object(M, "collect_usage", return_value=None), \
                mock.patch.object(M, "_worker_running", return_value=[]):
            d = M.collect_status()
        # positive coverage — each triage section actually has a row
        self.assertEqual(len(d["active"]), 1)
        self.assertEqual(len(d["attention"]), 1)
        self.assertEqual(len(d["human"]), 1)
        for sec in ("active", "attention", "human"):
            for r in d[sec]:
                self.assertIsInstance(r["group"], str, sec)
                self.assertEqual(r["group"], M._group_of(r), sec)   # one helper computes it
        self.assertEqual(d["active"][0]["group"], "advote")
        self.assertEqual(d["attention"][0]["group"], "moksori")
        self.assertEqual(d["human"][0]["group"], "moksori")
        # additive: existing row fields untouched
        self.assertEqual(d["active"][0]["task"], "advote-1-x")
        self.assertEqual(d["human"][0]["category"], "dev")
        # top-level contract preserved
        for key in ("now", "worker_busy", "paused", "runs_today", "active",
                    "attention", "human", "deps", "recent", "runs", "agents",
                    "todo", "usage"):
            self.assertIn(key, d, key)


class GroupStampingLive(unittest.TestCase):
    """Same contract through the real collectors (not stubbed, unlike
    GroupStampingHermetic) over the hermetic tmp todo.db/ledger fixture, so the
    field lands on rows the real SQL/ledger path produced; runs without a vault DB."""

    def setUp(self):
        _install_status_fixture(self)

    def test_three_sections_carry_helper_computed_group(self):
        d = M.collect_status()
        for sec in ("human", "attention", "active"):
            self.assertTrue(d[sec], f"{sec} empty — loop would pass vacuously")
        for sec in ("human", "attention", "active"):
            for r in d[sec]:
                self.assertIn("group", r, f"{sec}: {r.get('slug') or r.get('task')}")
                self.assertIsInstance(r["group"], str)
                self.assertEqual(r["group"], M._group_of(r))


class GroupFoldShell(unittest.TestCase):
    """Client fold contract pinned on the static HTML string (no browser), mirroring
    DashboardShellTests. The live fold/expand + 390px no-scroll are gated by the run's
    playwright shots."""

    HTML = M.HTML

    def test_foldfill_wraps_all_four_sections(self):
        self.assertIn("function foldFill(", self.HTML)
        for call in ("foldFill('human-life','human-life'",
                     "foldFill('human-dev','human-dev'",
                     "foldFill('attention','attention'",
                     "foldFill('active','active'"):
            self.assertIn(call, self.HTML, call)

    def test_fold_threshold_is_two(self):
        # only groups with >=2 rows in a section collapse; singletons stay standalone.
        self.assertIn("cnt[g]>=2", self.HTML)

    def test_group_header_markup_and_default_collapsed(self):
        for tok in ("data-grp=", "data-gsec=", "grphead", "grpkids", "건"):
            self.assertIn(tok, self.HTML, tok)
        self.assertIn("op?'▾':'▸'", self.HTML)        # arrow reflects open state
        self.assertIn("op?'':' hidden'", self.HTML)   # kids hidden when op=false → default collapsed

    def test_localstorage_state_is_section_scoped(self):
        # keyed per <section>.<group> so human-life / human-dev / attention / active
        # never share fold state, and it survives a reload.
        self.assertIn("'mdash.grp.'+sec+'.'+g", self.HTML)
        self.assertIn("localStorage", self.HTML)
        for fn in ("grpOpen", "grpSet"):
            self.assertIn(fn, self.HTML, fn)

    def test_toggle_is_delegated_so_it_survives_rerender(self):
        # a delegated document handler on data-grp (not a per-node listener) lives
        # through every 3s leaf innerHTML swap.
        self.assertIn("closest('[data-grp]')", self.HTML)

    def test_section_counts_stay_task_based(self):
        # AC: header counts are task counts, not group counts — unchanged by folding.
        self.assertIn("$('cnt-attn').textContent=d.attention.length", self.HTML)
        self.assertIn("$('cnt-active').textContent=run.length", self.HTML)

    def test_no_external_urls_in_fold_additions(self):
        self.assertNotIn("https://", self.HTML)
        self.assertNotIn("http://", self.HTML)


# ---- "사람 몫" triage: discover excluded, not_before → human_later, urgent flag ----
# 2026-09-25: the section showed 23 rows — 11 had a future not_before (job-search
# leaves not actionable until 09-28) and one was a worker `discover` task.


class HumanTriage(unittest.TestCase):
    """Hermetic: TODO_DB is a temp sqlite; registry load is stubbed out."""

    TODAY = dt.date(2049, 1, 10)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        rows = [  # slug, due, not_before, worker_mode
            ("disc", "-", None, "discover"),
            ("auto1", "-", None, "auto"),
            ("soon", "2049-01-12", None, "manual"),       # today+2 → urgent
            ("overdue", "2049-01-01", None, None),          # overdue → urgent
            ("far", "2049-02-01", None, "manual"),          # not urgent
            ("nodue", "-", None, "blocked"),                # not urgent
            ("blockedsoon", "2049-01-11", None, "blocked"), # blocked never urgent
            ("snoozed", "2049-01-11", "2049-01-15", None),  # future not_before → later
            ("started", "-", "2049-01-10", None),           # not_before today → shown
        ]
        con.executemany("INSERT INTO tasks VALUES (?,?,'open',?,?,'',?,NULL,0,?)",
                        [(s, s, d, nb, "todo", wm) for s, d, nb, wm in rows])
        con.commit()
        con.close()
        for p in (mock.patch.object(M, "TODO_DB", db),
                  mock.patch.object(M, "REGISTRY", self.tmp / "missing.yaml"),
                  mock.patch.object(M, "_repo_in_chain", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def _rows(self):
        return {r["slug"]: r for r in M.collect_human([], today=self.TODAY)}

    def test_worker_dispatched_modes_are_not_human(self):
        rows = self._rows()
        self.assertNotIn("disc", rows)
        self.assertNotIn("auto1", rows)

    def test_urgent_is_due_within_window_or_overdue(self):
        rows = self._rows()
        self.assertTrue(rows["soon"]["urgent"])
        self.assertTrue(rows["overdue"]["urgent"])
        self.assertFalse(rows["far"]["urgent"])
        self.assertFalse(rows["nodue"]["urgent"])
        self.assertFalse(rows["blockedsoon"]["urgent"])
        self.assertEqual(rows["nodue"]["due"], "")          # "-" normalised away

    def test_future_not_before_is_later(self):
        rows = self._rows()
        self.assertTrue(rows["snoozed"]["later"])
        self.assertFalse(rows["started"]["later"])
        self.assertEqual(rows["snoozed"]["not_before"], "2049-01-15")

    def test_urgent_rows_sort_first(self):
        order = [r["slug"] for r in M.collect_human([], today=self.TODAY)]
        n_urgent = sum(1 for s in order if s in ("soon", "overdue", "snoozed"))
        self.assertEqual(set(order[:n_urgent]), {"soon", "overdue", "snoozed"})

    def test_parked_is_urgent(self):
        a = [{"task": "p1", "state": "awaiting_human", "note": "", "project": "x"}]
        self.assertTrue(M.collect_human(a, today=self.TODAY)[0]["urgent"])

    def test_status_splits_later_out_of_human(self):
        with mock.patch.object(M, "collect_human",
                               return_value=[{"slug": "a", "later": False},
                                             {"slug": "b", "later": True}]):
            d = M.collect_status()
        self.assertEqual([r["slug"] for r in d["human"]], ["a"])
        self.assertEqual([r["slug"] for r in d["human_later"]], ["b"])

    def test_infra_and_ops_tags_are_dev(self):
        for t in ("todo,private,infra,macp", "todo,private,ai-stock-trading,ops"):
            self.assertEqual(M._category(t), "dev", t)

    def test_shell_renders_urgent_and_later_sections(self):
        for tok in ("foldFill('human-urgent','human-urgent'",
                    "foldFill('human-later','human-later'",
                    "d.human_later", "r.urgent"):
            self.assertIn(tok, M.HTML, tok)


class HumanBlockedBeatsOwned(HumanTriage):
    """A human-owned task marked worker_mode: blocked shows as 블록, not 결정필요/직접 할 일."""

    def test_blocked_wins_over_owned(self):
        reg = types.SimpleNamespace(
            agents=[types.SimpleNamespace(id="me", kind="human")],
            for_project=lambda slug: types.SimpleNamespace(id="me"))
        with mock.patch("todo_system.orchestrator.registry.load_registry", return_value=reg):
            rows = self._rows()
        self.assertEqual(rows["nodue"]["why"], "blocked")
        # 10-27 contract: human-owned without a decision marker is a to-do, not 결정필요
        self.assertEqual(rows["soon"]["why"], "todo")


class HumanWhyDecisionVsTodo(unittest.TestCase):
    """docs/dashboard-parity.md "human why": first match wins — parked → blocked →
    owned (a `decision` tag or `needs_decision: true`, any owner) → todo (registry
    human owner, not a decision) → manual → backlog. Explicit markers only."""

    TODAY = dt.date(2049, 1, 10)
    KEYS = {"slug", "title", "action", "why", "due", "not_before", "urgent", "later",
            "category", "project", "waiting_on", "ready_since"}
    # slug, title, next_action, tags, due, worker_mode, expected why
    ROWS = [
        ("h_tag", "h_tag", "", "todo,decision", "-", None, "owned"),
        ("h_tagmanual", "h_tagmanual", "", "todo, Decision ", "-", "manual", "owned"),
        ("h_fm", "h_fm", "", "todo", "-", None, "owned"),
        ("h_fmfalse", "h_fmfalse", "", "todo", "-", None, "todo"),
        ("h_title", "진로 결정하기", "방향 결정", "todo", "-", None, "todo"),
        ("h_soon", "h_soon", "", "todo", "2049-01-12", None, "todo"),
        ("h_far", "h_far", "", "todo", "2049-02-01", None, "todo"),
        ("x_dec", "x_dec", "", "todo,decision", "-", None, "owned"),
        ("n_dec", "n_dec", "", "decision", "-", "manual", "owned"),
        ("h_blockdec", "h_blockdec", "", "todo,decision", "2049-01-11", "blocked", "blocked"),
        ("n_manual", "n_manual", "", "todo", "-", "manual", "manual"),
        ("n_backlog", "n_backlog", "", "todo", "-", None, "backlog"),
        ("h_badmd", "h_badmd", "", "todo", "-", None, "todo"),
    ]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        items = self.tmp / "items"
        items.mkdir()
        (items / "h_fm.md").write_text("---\nstatus: open\nneeds_decision: true\n---\n# x\n",
                                       encoding="utf-8")
        (items / "h_fmfalse.md").write_text("---\nneeds_decision: false\n---\n# x\n",
                                            encoding="utf-8")
        (items / "h_badmd.md").write_bytes(b"\xff\xfe not frontmatter ---\n: :\n")
        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        con.executemany("INSERT INTO tasks VALUES (?,?,'open',?,NULL,?,?,NULL,0,?)",
                        [(s, t, d, na, tags, wm) for s, t, na, tags, d, wm, _ in self.ROWS])
        con.commit()
        con.close()

        def for_project(slug):
            if slug.startswith("h_"):
                return types.SimpleNamespace(id="me")
            if slug.startswith("x_"):
                return types.SimpleNamespace(id="bot")
            return None

        reg = types.SimpleNamespace(
            agents=[types.SimpleNamespace(id="me", kind="human"),
                    types.SimpleNamespace(id="bot", kind="ai")],
            for_project=for_project)
        M._DECISION_CACHE.clear()
        self.addCleanup(M._DECISION_CACHE.clear)
        for p in (mock.patch.object(M, "TODO_DB", db),
                  mock.patch.object(M, "ITEMS", items),
                  mock.patch.object(M, "_repo_in_chain", return_value=False),
                  mock.patch("todo_system.orchestrator.registry.load_registry",
                             return_value=reg)):
            p.start()
            self.addCleanup(p.stop)

    def _rows(self, assignments=()):
        return {r["slug"]: r for r in M.collect_human(list(assignments), today=self.TODAY)}

    def test_why_per_contract(self):
        rows = self._rows()
        for slug, *_, want in self.ROWS:
            self.assertEqual(rows[slug]["why"], want, slug)

    def test_title_prose_is_not_a_decision_marker(self):
        rows = self._rows()
        self.assertEqual(rows["h_title"]["why"], "todo")
        self.assertFalse(M._is_decision("todo", "h_title"))

    def test_blocked_decision_is_not_urgent(self):
        row = self._rows()["h_blockdec"]
        self.assertEqual(row["why"], "blocked")
        self.assertFalse(row["urgent"])

    def test_parked_unchanged(self):
        a = [{"task": "h_tag", "state": "awaiting_human", "note": "", "project": "x"}]
        out = M.collect_human(a, today=self.TODAY)
        mine = [r for r in out if r["slug"] == "h_tag"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["why"], "parked")
        self.assertTrue(mine[0]["urgent"])

    def test_why_order(self):
        self.assertEqual(M.WHY_ORDER, {"parked": 0, "owned": 1, "todo": 2, "blocked": 3,
                                       "manual": 4, "backlog": 5})
        order = [r["why"] for r in M.collect_human([], today=self.TODAY) if not r["urgent"]]
        ranks = [M.WHY_ORDER[w] for w in order]
        self.assertEqual(ranks, sorted(ranks))
        self.assertLess(order.index("owned"), order.index("todo"))
        self.assertLess(order.index("todo"), order.index("blocked"))

    def test_todo_urgent_when_due_soon(self):
        rows = self._rows()
        self.assertEqual(rows["h_soon"]["why"], "todo")
        self.assertTrue(rows["h_soon"]["urgent"])
        self.assertEqual(rows["h_far"]["why"], "todo")
        self.assertFalse(rows["h_far"]["urgent"])

    def test_category_and_row_keys_unchanged(self):
        rows = self._rows()
        self.assertEqual(rows["h_title"]["category"], "life")    # still human_owned-driven
        for r in rows.values():
            self.assertEqual(set(r), self.KEYS, r["slug"])

    def test_decision_tag_skips_file_read(self):
        with mock.patch.object(M, "_needs_decision", wraps=M._needs_decision) as nd:
            rows = self._rows()
        self.assertEqual(rows["h_tag"]["why"], "owned")
        called = {c.args[0] for c in nd.call_args_list}
        self.assertNotIn("h_tag", called)
        self.assertNotIn("h_tagmanual", called)
        self.assertIn("h_fm", called)

    def test_needs_decision_cached_by_mtime(self):
        import todo_system.session_log as SL
        with mock.patch.object(SL, "parse_frontmatter", wraps=SL.parse_frontmatter) as pf:
            self.assertTrue(M._needs_decision("h_fm"))
            self.assertTrue(M._needs_decision("h_fm"))
        self.assertEqual(pf.call_count, 1)


class OpsTaskSurfacesAsManualDevRow(unittest.TestCase):
    """An ops_alerts task (`worker_mode: manual`, `due: 오늘`, tags `ops`) reaches the
    person's list as '직접 할 일' (why=manual), is urgent (due today), and classifies
    as dev — all with NO change to macp_dashboard.py (`manual`∉AUTO_MODES, `ops`∈DEV_TAGS).
    The frozen 12-key row set is unchanged."""

    TODAY = dt.date(2049, 1, 10)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        items = self.tmp / "items"
        items.mkdir()
        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        con.execute("INSERT INTO tasks VALUES "
                    "('ops-hq-disk','본부 루트 디스크 여유 부족','open',?,NULL,"
                    "'df -h /','todo,ops',NULL,0,'manual')", (self.TODAY.isoformat(),))
        con.commit()
        con.close()
        reg = types.SimpleNamespace(
            agents=[types.SimpleNamespace(id="me", kind="human")],
            for_project=lambda slug: None)          # no registry owner → tag-driven category
        M._DECISION_CACHE.clear()
        self.addCleanup(M._DECISION_CACHE.clear)
        for p in (mock.patch.object(M, "TODO_DB", db),
                  mock.patch.object(M, "ITEMS", items),
                  mock.patch.object(M, "_repo_in_chain", return_value=False),
                  mock.patch("todo_system.orchestrator.registry.load_registry",
                             return_value=reg)):
            p.start()
            self.addCleanup(p.stop)

    def test_ops_task_is_manual_urgent_dev_with_frozen_keys(self):
        rows = {r["slug"]: r for r in M.collect_human([], today=self.TODAY)}
        self.assertIn("ops-hq-disk", rows)
        row = rows["ops-hq-disk"]
        self.assertEqual(row["why"], "manual")      # '직접 할 일'
        self.assertTrue(row["urgent"])              # due today
        self.assertEqual(row["category"], "dev")    # ops ∈ DEV_TAGS
        self.assertEqual(set(row), HumanWhyDecisionVsTodo.KEYS)

    def test_needs_decision_truthy_values(self):
        items = M.ITEMS
        for i, (val, want) in enumerate([("true", True), ("yes", True), ("1", True),
                                         ("on", True), ("'True'", True), ("false", False),
                                         ("no", False), ("", False), ("maybe", False)]):
            slug = f"h_v{i}"
            (items / f"{slug}.md").write_text(f"---\nneeds_decision: {val}\n---\n",
                                              encoding="utf-8")
            self.assertIs(M._needs_decision(slug), want, val)
        self.assertFalse(M._needs_decision("h_missing"))


class HumanDepsWaitingVsReady(unittest.TestCase):
    """A human row's `depends_on` splits "not yet" from "your turn".

    The dashboard half of macp-human-action-ready-alerts (2026-11-09): a
    human-owned task waiting on an upstream leaf used to look identical to one
    that was actionable right now, so the chain closing changed nothing a person
    could see. Open deps → the waiting (`blocked`) family, never urgent; a
    complete chain → `urgent` with `ready_since`.

    No new `why` value on purpose — see collect_human's "Human-row contract".
    """

    TODAY = dt.date(2049, 1, 10)
    # slug, worker_mode, tags, depends_on, expected (why, urgent)
    ROWS = [
        ("w_open", "manual", "todo", ["up_done", "up_open"], ("blocked", False)),
        ("w_ready", "manual", "todo", ["up_done"], ("manual", True)),
        ("w_decopen", None, "todo,decision", ["up_open"], ("blocked", False)),
        ("w_decready", None, "todo,decision", ["up_done"], ("owned", True)),
        ("w_nodeps", "manual", "todo", [], ("manual", False)),
        ("w_missingdep", "manual", "todo", ["no_such"], ("blocked", False)),
        # 2026-11-17: a blocked leaf a WORKER takes over (on_unblock default auto)
        # is nobody's turn when its chain completes; a person's blocked task is.
        ("w_blk_auto", "blocked", "todo", ["up_done"], ("blocked", False)),
        ("w_blk_manual", "blocked", "todo", ["up_done"], ("blocked", True)),
        ("w_blk_gate", "blocked", "todo", ["up_done"], ("blocked", True)),
    ]
    EXTRA_FM = {"w_blk_manual": ["on_unblock: manual"],
                "w_blk_gate": ["on_unblock: auto", "human_gate: true"]}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        items = self.tmp / "items"
        items.mkdir()
        for slug, _wm, _tags, deps, _want in self.ROWS:
            body = ["---", "status: open"] + self.EXTRA_FM.get(slug, [])
            if deps:
                body.append("depends_on:")
                body += [f"  - {d}" for d in deps]
            body += ["---", "", "# x", ""]
            (items / f"{slug}.md").write_text("\n".join(body), encoding="utf-8")

        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT, updated TEXT)")
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,'open','-',NULL,'',?,NULL,0,?,NULL)",
            [(s, s, tags, wm) for s, wm, tags, _d, _w in self.ROWS])
        # the upstream leaves: one finished, one still running
        con.executemany(
            "INSERT INTO tasks VALUES (?,?,?,'-',NULL,'','auto',NULL,0,'auto',?)",
            [("up_done", "up_done", "done", "2049-01-08"),
             ("up_open", "up_open", "open", "2049-01-09")])
        con.commit()
        con.close()
        self.db = db
        self.items = items
        self._patch(db, items)

    def _patch(self, db, items):
        # Only the w_dec* rows get a human owner, so the others keep the `why`
        # their worker_mode gives them (a registry owner would outrank `manual`
        # as `todo` — the pre-existing first-match-wins order).
        reg = types.SimpleNamespace(
            agents=[types.SimpleNamespace(id="me", kind="human")],
            for_project=lambda slug: (types.SimpleNamespace(id="me")
                                      if slug.startswith("w_dec") else None))
        M._DEPS_CACHE.clear()
        M._DECISION_CACHE.clear()
        getattr(M, "_UNBLOCK_CACHE", {}).clear()
        self.addCleanup(getattr(M, "_UNBLOCK_CACHE", {}).clear)
        self.addCleanup(M._DEPS_CACHE.clear)
        self.addCleanup(M._DECISION_CACHE.clear)
        for p in (mock.patch.object(M, "TODO_DB", db),
                  mock.patch.object(M, "ITEMS", items),
                  mock.patch.object(M, "_repo_in_chain", return_value=False),
                  mock.patch("todo_system.orchestrator.registry.load_registry",
                             return_value=reg)):
            p.start()
            self.addCleanup(p.stop)

    def _rows(self):
        return {r["slug"]: r for r in M.collect_human([], today=self.TODAY)}

    def test_why_and_urgency_per_contract(self):
        rows = self._rows()
        for slug, _wm, _tags, _deps, (why, urgent) in self.ROWS:
            self.assertEqual(rows[slug]["why"], why, slug)
            self.assertIs(rows[slug]["urgent"], urgent, slug)

    def test_open_deps_are_listed_in_waiting_on(self):
        rows = self._rows()
        self.assertEqual(rows["w_open"]["waiting_on"], ["up_open"])
        self.assertEqual(rows["w_ready"]["waiting_on"], [])
        self.assertEqual(rows["w_nodeps"]["waiting_on"], [])

    def test_a_dep_missing_from_the_db_counts_as_open(self):
        """Not-done is the safe reading: a typo'd or deleted upstream must not
        announce someone's turn. Same direction as task_deps' unknown-dep warning."""
        rows = self._rows()
        self.assertEqual(rows["w_missingdep"]["waiting_on"], ["no_such"])
        self.assertFalse(rows["w_missingdep"]["urgent"])

    def test_ready_since_is_the_newest_dep_update(self):
        rows = self._rows()
        self.assertEqual(rows["w_ready"]["ready_since"], "2049-01-08")
        self.assertEqual(rows["w_open"]["ready_since"], "")      # chain incomplete

    def test_a_ready_row_is_urgent_without_any_due_date(self):
        """Most deps-ready human tasks carry no `due`; gating urgency on one would
        leave the alert's dashboard half silent."""
        rows = self._rows()
        self.assertEqual(rows["w_ready"]["due"], "")
        self.assertTrue(rows["w_ready"]["urgent"])

    def test_an_open_dep_beats_a_decision_marker(self):
        """A decision whose inputs have not landed is not a decision yet — the
        same direction as the existing blocked-beats-owned rule."""
        rows = self._rows()
        self.assertEqual(rows["w_decopen"]["why"], "blocked")
        self.assertFalse(rows["w_decopen"]["urgent"])

    def test_every_row_carries_the_new_keys(self):
        keys = {"slug", "title", "action", "why", "due", "not_before", "urgent",
                "later", "category", "project", "waiting_on", "ready_since"}
        for r in self._rows().values():
            self.assertEqual(set(r), keys, r["slug"])

    def test_parked_rows_carry_them_too(self):
        a = [{"task": "p1", "state": "awaiting_human", "note": "", "project": "x"}]
        [row] = [r for r in M.collect_human(a, today=self.TODAY) if r["slug"] == "p1"]
        self.assertEqual(row["why"], "parked")
        self.assertEqual(row["waiting_on"], [])
        self.assertEqual(row["ready_since"], "")

    def test_a_db_without_an_updated_column_still_lists_people_work(self):
        """The guard that matters: an unguarded `SELECT updated` raises
        OperationalError into collect_human's broad except and empties the whole
        human list — the rows would vanish, not degrade."""
        db = self.tmp / "old.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        con.executemany("INSERT INTO tasks VALUES (?,?,?,'-',NULL,'','todo',NULL,0,?)",
                        [("w_ready", "w_ready", "open", "manual"),
                         ("up_done", "up_done", "done", "auto")])
        con.commit()
        con.close()
        with mock.patch.object(M, "TODO_DB", db):
            rows = {r["slug"]: r for r in M.collect_human([], today=self.TODAY)}
        self.assertIn("w_ready", rows)
        self.assertTrue(rows["w_ready"]["urgent"])
        self.assertEqual(rows["w_ready"]["ready_since"], "")     # unknowable, not fatal

    def test_depends_on_is_cached_by_mtime(self):
        from todo_system.orchestrator import repos
        with mock.patch.object(repos, "read_task_depends_on",
                               wraps=repos.read_task_depends_on) as rd:
            self.assertEqual(M._task_depends_on("w_ready"), ["up_done"])
            self.assertEqual(M._task_depends_on("w_ready"), ["up_done"])
        self.assertEqual(rd.call_count, 1)

    def test_a_wikilink_dep_resolves_to_the_bare_slug(self):
        (self.items / "w_link.md").write_text(
            "---\nstatus: open\ndepends_on:\n  - \"[[up_done|표시 이름]]\"\n---\n# x\n",
            encoding="utf-8")
        self.assertEqual(M._task_depends_on("w_link"), ["up_done"])

    def test_an_unreadable_task_file_degrades_to_no_deps(self):
        (self.items / "w_bad.md").write_bytes(b"\xff\xfe not frontmatter ---\n: :\n")
        self.assertEqual(M._task_depends_on("w_bad"), [])
        self.assertEqual(M._task_depends_on("w_absent"), [])

    def test_why_order_and_unknown_why_sort_stay_intact(self):
        """No new why key, and an unknown one still sorts last (9) — that is what
        keeps the Android app safe from a value it does not know."""
        self.assertEqual(M.WHY_ORDER, {"parked": 0, "owned": 1, "todo": 2,
                                       "blocked": 3, "manual": 4, "backlog": 5})
        self.assertEqual(
            M._human_sort_key({"why": "nope", "urgent": False, "due": "", "slug": "z"}),
            (True, 9, "9999", "z"))


class HumanWhyTodoBadge(unittest.TestCase):
    """Web badge: todo = 직접 할 일 in the info tone (b-blu), owned keeps 결정필요 (b-pur)."""

    def test_template_entries(self):
        t = M._HTML_TEMPLATE
        self.assertIn("todo:['@@dash.js.why_todo@@','b-blu']", t)
        self.assertIn("owned:['@@dash.js.why_owned@@','b-pur']", t)
        self.assertNotIn("todo:['@@dash.js.why_todo@@','b-pur']", t)

    def test_rendered_pages(self):
        self.assertIn("todo:['직접 할 일','b-blu']", M.HTML)
        self.assertIn("owned:['결정필요','b-pur']", M.HTML)
        self.assertIn("todo:['to do','b-blu']", M.render_html("en"))

    def test_i18n_keys(self):
        from todo_system import i18n
        self.assertEqual(i18n.DASHBOARD["ko"]["dash.js.why_todo"], "직접 할 일")
        self.assertEqual(i18n.DASHBOARD["en"]["dash.js.why_todo"], "to do")
        self.assertEqual(i18n.DASHBOARD["ko"]["dash.js.why_owned"], "결정필요")


class HumanTriageTimeOfDay(unittest.TestCase):
    """`not_before` with a time: `later` flips at that minute and the wire field
    keeps the time (`YYYY-MM-DDTHH:MM`) for the web and the app."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        rows = [("timed", "2049-01-10 17:00"), ("timedT", "2049-01-10T17:00"),
                ("dated", "2049-01-11")]
        con.executemany("INSERT INTO tasks VALUES (?,?,'open','-',?,'',?,NULL,0,NULL)",
                        [(s, s, nb, "todo") for s, nb in rows])
        con.commit()
        con.close()
        for p in (mock.patch.object(M, "TODO_DB", db),
                  mock.patch.object(M, "REGISTRY", self.tmp / "missing.yaml"),
                  mock.patch.object(M, "_repo_in_chain", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def _rows(self, **kw):
        return {r["slug"]: r for r in M.collect_human([], **kw)}

    def test_later_until_the_minute(self):
        before = self._rows(now=dt.datetime(2049, 1, 10, 16, 59))
        at = self._rows(now=dt.datetime(2049, 1, 10, 17, 0))
        for slug in ("timed", "timedT"):
            self.assertTrue(before[slug]["later"], slug)
            self.assertFalse(at[slug]["later"], slug)
        self.assertTrue(at["dated"]["later"])

    def test_wire_field_keeps_the_time(self):
        rows = self._rows(now=dt.datetime(2049, 1, 10, 16, 59))
        self.assertEqual(rows["timed"]["not_before"], "2049-01-10T17:00")
        self.assertEqual(rows["timedT"]["not_before"], "2049-01-10T17:00")
        self.assertEqual(rows["dated"]["not_before"], "2049-01-11")

    def test_today_alone_means_midnight(self):
        rows = self._rows(today=dt.date(2049, 1, 10))
        self.assertTrue(rows["timed"]["later"])

    def test_web_md_renders_the_time(self):
        self.assertIn("const md=s=>s?String(s).slice(5).replace('-','/').replace('T',' '):'';",
                      M.HTML)


class HumanBlockedSectionShell(unittest.TestCase):
    """Blocked rows render in their own folded ⛔ section, out of life/dev."""

    def test_blocked_section_present_and_split(self):
        for tok in ("id=\"d-humanblocked\"", "foldFill('human-blocked','human-blocked'",
                    "r.why==='blocked'", "r.why!=='blocked'"):
            self.assertIn(tok, M.HTML, tok)


class AgentsExcludeHumans(unittest.TestCase):
    """`/api/status` `agents` carries runners only — a `kind: human` registry entry is
    never a row, because humans send no heartbeat and a stale `10d 전` read as "did a
    person die?". The ai rows keep every key/value they had."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_state, self._orig_registry = M.STATE, M.REGISTRY
        M.STATE = self.tmp
        M.REGISTRY = self.tmp / "registry.yaml"
        fresh = dt.datetime.now(dt.timezone.utc).isoformat()
        # alice is the stale human key left in agent_seen.json by the old behaviour
        # (2026-09-14) — it must stay harmless without any migration.
        (self.tmp / "agent_seen.json").write_text(
            json.dumps({"alice": fresh, "worker-default": fresh}), encoding="utf-8")
        M.REGISTRY.write_text(
            "agents:\n"
            "  - id: alice\n"
            "    kind: human\n"
            "    host: mac\n"
            "  - id: worker-default\n"
            "    kind: ai-local\n"
            "    host: acme-hq\n"
            "    projects: [macp, dripcoffee]\n", encoding="utf-8")

    def tearDown(self):
        M.STATE, M.REGISTRY = self._orig_state, self._orig_registry
        shutil.rmtree(self.tmp, ignore_errors=True)

    @unittest.skipUnless(_HAVE_YAML, "PyYAML required to parse the agent registry")
    def test_human_row_is_absent_even_with_a_stale_seen_key(self):
        ids = {a["id"] for a in M.collect_agents()}
        self.assertEqual(ids, {"worker-default"})

    @unittest.skipUnless(_HAVE_YAML, "PyYAML required to parse the agent registry")
    def test_ai_row_keys_and_values_are_unchanged(self):
        rows = M.collect_agents()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # 2026-11-16: + mode / mode_since / mode_reason (agent work|game mode,
        # desktop-worker-3-game-mode-engine) — added keys only, none renamed.
        self.assertEqual(set(row), {"id", "kind", "host", "projects",
                                    "last_seen", "age", "alive",
                                    "mode", "mode_since", "mode_reason"})
        self.assertEqual(row["kind"], "ai-local")
        self.assertEqual(row["host"], "acme-hq")
        self.assertEqual(row["projects"], ["macp", "dripcoffee"])
        self.assertTrue(row["last_seen"])
        self.assertIs(row["alive"], True)

    def test_registry_unreadable_falls_back_to_every_seen_key(self):
        # No registry -> load_registry raises -> we cannot tell who is human, so the
        # fallback exposes every seen key (runner liveness beats hiding one human row).
        M.REGISTRY = self.tmp / "does-not-exist.yaml"
        rows = M.collect_agents()
        self.assertEqual({a["id"] for a in rows}, {"alice", "worker-default"})


class RoConnHelper(unittest.TestCase):
    """`_ro_conn` backs all 6 read-only sqlite call sites in macp_dashboard.py.
    It must (a) yield None instead of connecting when the db file is absent, and
    (b) always close the connection, even when the caller's query raises —
    the bug the dedup was meant to fix (the old per-site `con.close()` sat after
    the query, so an exception mid-query left the connection open)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_missing_db_yields_none_without_connecting(self):
        missing = self.tmp / "no-such.db"
        with M._ro_conn(missing) as con:
            self.assertIsNone(con)

    def test_connection_closes_on_normal_exit(self):
        db = self.tmp / "todo.db"
        sqlite3.connect(db).close()
        with M._ro_conn(db) as con:
            captured = con
        with self.assertRaises(sqlite3.ProgrammingError):
            captured.execute("SELECT 1")  # closed connections raise on use

    def test_connection_closes_even_if_query_raises(self):
        db = self.tmp / "todo.db"
        sqlite3.connect(db).close()
        captured = {}
        with self.assertRaises(sqlite3.OperationalError):
            with M._ro_conn(db) as con:
                captured["con"] = con
                con.execute("SELECT * FROM no_such_table")  # raises mid-query
        with self.assertRaises(sqlite3.ProgrammingError):
            captured["con"].execute("SELECT 1")  # still closed despite the raise


# ---- Queue (docs/dashboard-parity.md "큐") ----------------------------------

_QUEUE_ROW_KEYS = ["slug", "title", "project", "group", "worker_mode", "priority",
                   "checkout", "wait", "wait_text", "holder", "since"]
_QUEUE_REPO = "https://github.com/example-org/app.git"


def _install_queue_fixture(tc: unittest.TestCase) -> Path:
    """A real-schema todo.db (cli.init_db) + registry + ledger under one tmp vault:
    two auto tasks on one repo (the 2nd is held behind the 1st in the same tick),
    one in flight, one with a future not_before, one blocked on an open task."""
    from todo_system import cli
    tmp = Path(tempfile.mkdtemp())
    tc.addCleanup(shutil.rmtree, tmp, True)
    for d in ("Todo/items", "Worker/assignments", "Worker/agents", "Worker/runs",
              "Worker/_state"):
        (tmp / d).mkdir(parents=True)
    (tmp / "Worker/agents/registry.yaml").write_text(
        "agents:\n  - id: w\n    kind: ai-local\n    projects: ['*']\n    concurrency: 4\n",
        encoding="utf-8")
    items = tmp / "Todo" / "items"

    def md(slug, extra=""):
        p = items / f"{slug}.md"
        p.write_text(f"---\nstatus: open\n{extra}---\n\n# {slug}\n", encoding="utf-8")
        return str(p)

    db = tmp / "Todo" / "todo.db"
    con = cli.db_connect(db)
    cli.init_db(con)
    rows = [
        ("qa-1-first", "First", "auto", md("qa-1-first", f"repo: {_QUEUE_REPO}\n"),
         None, 70.0, "2026-01-02"),
        ("qa-2-second", "Second", "auto", md("qa-2-second", f"repo: {_QUEUE_REPO}\n"),
         None, None, "2026-01-03"),
        ("qa-3-running", "Running", "auto", md("qa-3-running"), None, None, None),
        ("qa-4-later", "Later", "auto", md("qa-4-later"), "2999-01-01 09:00", None, None),
        ("qa-5-dep", "Dep", "manual", md("qa-5-dep"), None, None, None),
        ("qa-6-blocked", "Blocked", "blocked",
         md("qa-6-blocked", "worker_mode: blocked\ndepends_on:\n  - qa-5-dep\n"),
         None, None, None),
    ]
    for slug, title, mode, path, nb, prio, upd in rows:
        con.execute("INSERT INTO tasks (slug, title, path, status, worker_mode, not_before, "
                    "priority, updated, imported_at, tags) "
                    "VALUES (?,?,?,'open',?,?,?,?,'2026-01-01T00:00:00','todo')",
                    (slug, title, path, mode, nb, prio, upd))
    con.commit()
    con.close()
    (tmp / "Worker/assignments/qa-3-running.json").write_text(json.dumps(
        {"task_id": "qa-3-running", "agent_id": "w", "corr_id": "c",
         "state": "in_progress", "payload": {}}), encoding="utf-8")
    for p in (mock.patch.object(M, "ASSIGN", tmp / "Worker/assignments"),
              mock.patch.object(M, "RUNS", tmp / "Worker/runs"),
              mock.patch.object(M, "STATE", tmp / "Worker/_state"),
              mock.patch.object(M, "TODO_DB", db),
              mock.patch.object(M, "ITEMS", items),
              mock.patch.object(M, "SESSIONS", tmp / "Worker/_state"),
              mock.patch.object(M, "REGISTRY", tmp / "Worker/agents/registry.yaml"),
              mock.patch.object(M, "collect_deps", return_value=[]),
              mock.patch.object(M, "_worker_running", return_value=[]),
              mock.patch("todo_system.orchestrator.orchestrator.resolve_dispatch_limits",
                         return_value=(40, 2, 0))):
        p.start()
        tc.addCleanup(p.stop)
    return tmp


class QueueCollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _install_queue_fixture(self)

    def test_rows_carry_exactly_the_contract_fields(self):
        q = M.collect_queue()
        self.assertEqual(sorted(q), sorted(M.QUEUE_KEYS))
        self.assertEqual([r["slug"] for r in q["queue"]], ["qa-1-first", "qa-2-second"])
        for r in q["queue"]:
            self.assertEqual(list(r), _QUEUE_ROW_KEYS)
        first, second = q["queue"]
        self.assertEqual((first["wait"], first["priority"], first["since"]),
                         ("next_tick", 70.0, "2026-01-02"))
        self.assertEqual((second["wait"], second["holder"], second["checkout"]),
                         ("checkout_busy", "qa-1-first", "app"))
        self.assertEqual((first["project"], first["group"]), ("qa", "qa"))
        self.assertEqual(q["queue_upcoming"], [
            {"slug": "qa-4-later", "title": "Later", "project": "qa", "group": "qa",
             "not_before": "2999-01-01 09:00"}])
        self.assertEqual(q["queue_blocked"], [
            {"slug": "qa-6-blocked", "title": "Blocked", "project": "qa", "group": "qa",
             "waiting_on": ["qa-5-dep"]}])

    def test_in_flight_task_is_not_in_the_queue(self):
        slugs = {r["slug"] for r in M.collect_queue()["queue"]}
        self.assertNotIn("qa-3-running", slugs)

    def test_paused_and_usage_hold_come_from_state_reads(self):
        (self.tmp / "Worker/_state/PAUSED").write_text("", encoding="utf-8")
        self.assertEqual({r["wait"] for r in M.collect_queue()["queue"]}, {"paused"})
        (self.tmp / "Worker/_state/PAUSED").unlink()
        q = M.collect_queue(usage={"allowed": False, "reason": "weekly 97%"})
        self.assertEqual({r["wait"] for r in q["queue"]}, {"usage_hold"})
        self.assertIn("weekly 97%", q["queue"][0]["wait_text"])

    def test_status_carries_the_three_keys_and_keeps_dispatchable(self):
        d = M.collect_status()
        for k in M.QUEUE_KEYS:
            self.assertIsInstance(d[k], list)
        self.assertEqual(len(d["queue"]), 2)
        # todo.dispatchable keeps its meaning: load_dispatchable's count, in-flight included
        self.assertEqual(d["todo"]["dispatchable"], 3)
        for k in ("active", "attention", "human", "runs", "usage", "account"):
            self.assertIn(k, d)

    def test_exception_yields_empty_lists_for_all_three(self):
        with mock.patch.object(M, "_compute_queue", side_effect=RuntimeError("boom")):
            self.assertEqual(M.collect_queue(), {k: [] for k in M.QUEUE_KEYS})
            d = M.collect_status()
        for k in M.QUEUE_KEYS:
            self.assertEqual(d[k], [])
        self.assertIn("todo", d)
        self.assertIn("active", d)

    def test_queue_html_section_shell(self):
        html = M.HTML
        self.assertIn('id="c-queue"', html)
        # right under 진행 중, before the 시스템 상세 card
        self.assertLess(html.index('id="c-active"'), html.index('id="c-queue"'))
        self.assertLess(html.index('id="c-queue"'), html.index('id="c-recent"'))
        # collapsed by default: none of the three <details> carries `open`
        for did in ("d-queue", "d-queue-upcoming", "d-queue-blocked"):
            tag = re.search(r'<details id="%s"[^>]*>' % did, html).group(0)
            self.assertNotIn(" open", tag, tag)
        for sub in ("d-queue-upcoming", "d-queue-blocked"):
            self.assertIn("$('%s').hidden=" % sub, html, sub)      # hidden when empty
        for key in ("'queue'", "'queue-upcoming'", "'queue-blocked'"):
            self.assertIn(key, html)
        self.assertIn("'mdash.sec.'+s", html)
        self.assertIn("fill('queue',q,queueRow,'대기 중인 태스크 없음')", html)   # no foldFill
        self.assertNotIn("foldFill('queue'", html)
        self.assertIn('data-open="task:${esca(r.slug)}"', html)
        for w in ("next_tick", "checkout_busy", "gradle_cap", "usage_hold", "paused",
                  "budget", "cooldown", "capacity", "no_slot", "assigned",
                  "low_memory", "host_in_use"):
            self.assertIn(w + ":[", html, w)                          # one badge per wait
        self.assertNotIn("https://", html)
        self.assertNotIn("http://", html)

    # -- running / waiting (docs/dashboard-parity.md "Running and waiting") ----
    def _ledger(self, slug, state, **extra):
        (self.tmp / f"Worker/assignments/{slug}.json").write_text(json.dumps(
            {"task_id": slug, "agent_id": "w", "corr_id": "c", "state": state,
             "payload": {}, **extra}), encoding="utf-8")

    def test_status_splits_running_from_waiting_with_a_reason(self):
        self._ledger("qa-7-accepted", "accepted")
        self._ledger("qa-8-assigned", "dispatched", updated_ts="2026-01-05T10:00:00")
        d = M.collect_status()
        # running = a worker is executing it: accepted + in_progress, never dispatched
        self.assertEqual(sorted(r["task"] for r in d["running"]),
                         ["qa-3-running", "qa-7-accepted"])
        for r in d["running"]:
            self.assertIn("agent_is_default", r)
            self.assertIn("group", r)
        # waiting = assigned-but-not-started first, then the queue in tick order
        self.assertEqual([r["slug"] for r in d["waiting"]],
                         ["qa-8-assigned", "qa-1-first", "qa-2-second"])
        for r in d["waiting"]:
            self.assertEqual(list(r), ["slug", "title", "project", "group", "wait",
                                       "reason", "agent", "since"])
            self.assertTrue(r["reason"])                  # one line, always
        assigned, first, second = d["waiting"]
        self.assertEqual((assigned["wait"], assigned["agent"]), ("assigned", "w"))
        self.assertIn("`w`", assigned["reason"])
        # `w` has 4 slots and 3 rows on it: one more goes out, its repo sibling waits
        self.assertEqual((first["wait"], second["wait"]), ("next_tick", "checkout_busy"))
        self.assertEqual(first["reason"], d["queue"][0]["wait_text"])
        # the old keys keep their meaning for a client that predates the split
        self.assertEqual(sorted(r["task"] for r in d["active"]),
                         ["qa-3-running", "qa-8-assigned"])
        self.assertEqual(len(d["queue"]), 2)

    def test_waiting_says_no_slot_when_the_worker_is_full_and_follows_a_hold(self):
        for i in range(3):                                # qa-3-running + 3 = `w` is full
            self._ledger(f"qa-9-busy-{i}", "in_progress")
        d = M.collect_status()
        self.assertEqual([r["wait"] for r in d["waiting"]], ["no_slot", "no_slot"])
        self.assertIn("`w` 빈 슬롯 없음 (4/4", d["waiting"][0]["reason"])
        (self.tmp / "Worker/_state/PAUSED").write_text("", encoding="utf-8")
        d = M.collect_status()
        self.assertEqual({r["wait"] for r in d["waiting"]}, {"paused"})
        self.assertTrue(all("PAUSED" in r["reason"] for r in d["waiting"]))

    def test_web_page_draws_the_two_groups_from_the_new_fields(self):
        html = M.HTML
        self.assertIn("const run=d.running||d.active;", html)
        self.assertIn("const q=d.waiting||d.queue||[]", html)
        self.assertIn("r.reason||r.wait_text", html)
        self.assertIn(">실행 중 <span class=\"cnt\" id=\"cnt-active\">", html)
        self.assertIn("<summary>대기 중 <span class=\"cnt\" id=\"cnt-queue\">", html)

    def test_collect_queue_writes_nothing(self):
        def tree():
            return sorted((p.relative_to(self.tmp).as_posix(),
                           p.read_bytes() if p.is_file() else b"")
                          for p in self.tmp.rglob("*"))
        before = tree()
        M.collect_queue()
        self.assertEqual(tree(), before)


class StatusSingleFlightTests(unittest.TestCase):
    """2026-10-22: concurrent /api/status polls each ran collect_status() (5-13 s on
    a loaded host); requests outpaced completions, the server hit 110 threads and
    the app could not connect. One compute per server at a time, short TTL reuse."""

    def test_concurrent_callers_share_one_compute(self):
        import threading as th
        cache = M._StatusCache(ttl=5.0)
        calls = []

        def compute():
            calls.append(1)
            time.sleep(0.3)
            return b"body"

        out = []
        ts = [th.Thread(target=lambda: out.append(cache.get(compute))) for _ in range(20)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(len(calls), 1)
        self.assertEqual(out, [b"body"] * 20)

    def test_ttl_expiry_recomputes(self):
        cache = M._StatusCache(ttl=0.05)
        n = iter(range(10))
        self.assertEqual(cache.get(lambda: str(next(n)).encode()), b"0")
        self.assertEqual(cache.get(lambda: str(next(n)).encode()), b"0")   # within ttl
        time.sleep(0.08)
        self.assertEqual(cache.get(lambda: str(next(n)).encode()), b"1")

    def test_failed_compute_releases_and_next_call_retries(self):
        cache = M._StatusCache(ttl=5.0)

        def boom():
            raise RuntimeError("x")

        with self.assertRaises(RuntimeError):
            cache.get(boom)
        self.assertEqual(cache.get(lambda: b"ok"), b"ok")

    def test_http_concurrent_polls_compute_once(self):
        import threading as th
        import urllib.request
        calls = []

        def slow_status():
            calls.append(1)
            time.sleep(0.4)
            return {"ok": True}

        srv = M.serve("127.0.0.1", 0, None)
        port = srv.server_address[1]
        th.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(M, "collect_status", slow_status):
                codes = []

                def hit():
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status",
                                                timeout=10) as r:
                        codes.append((r.status, r.read()))

                ts = [th.Thread(target=hit) for _ in range(12)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(15)
            self.assertEqual(len(calls), 1)
            self.assertEqual([c for c, _ in codes], [200] * 12)
            self.assertTrue(all(b == b'{"ok": true}' for _, b in codes))
        finally:
            srv.shutdown()
            srv.server_close()


def _wait_until(tc: unittest.TestCase, pred, timeout: float = 5.0, msg: str = "") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    tc.fail(f"timed out waiting: {msg}")


class StatusBackgroundRefreshTests(unittest.TestCase):
    """2026-11-17: even single-flight, a request after the TTL waited a whole
    compute (3-21 s under load) and the app's 8 s timeout showed "disconnected".
    main() now precomputes the body in a background thread; requests return it
    at once with `generated_at`/`age_s`. serve() alone keeps the TTL behaviour."""

    def _serve(self):
        srv = M.serve("127.0.0.1", 0, None)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def _close():
            srv.shutdown()
            srv.server_close()
        self.addCleanup(_close)
        return srv, srv.server_address[1]

    @staticmethod
    def _get(port):
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=10) as r:
            return r.status, r.read()

    def test_http_background_serves_body_without_compute(self):
        srv, port = self._serve()
        cache = srv.RequestHandlerClass._status_cache
        calls = []

        def compute():
            calls.append(1)
            if len(calls) > 1:
                time.sleep(2)
            return json.dumps({"ok": True, "n": len(calls)}).encode()

        cache.start_background(compute, 0.05)
        self.addCleanup(cache.stop_background, 5)
        _wait_until(self, lambda: cache._body is not None, msg="first body")
        req = mock.Mock(side_effect=AssertionError("request path computed"))
        with mock.patch.object(M, "collect_status", req):
            for _ in range(3):
                t0 = time.perf_counter()
                code, body = self._get(port)
                took = time.perf_counter() - t0
                self.assertEqual(code, 200)
                self.assertLess(took, 0.3)
                self.assertEqual(json.loads(body)["ok"], True)
        self.assertEqual(req.call_count, 0)

    def test_http_background_adds_only_generated_at_and_age_s(self):
        srv, port = self._serve()
        cache = srv.RequestHandlerClass._status_cache
        orig = {"now": "2026-11-17 18:00:00", "active": [{"slug": "a", "state": "x"}],
                "usage": {"age_s": 3, "session": 0.5}, "paused": False}
        cache.start_background(lambda: json.dumps(orig).encode(), 60)
        self.addCleanup(cache.stop_background, 5)
        _wait_until(self, lambda: cache._body is not None, msg="first body")
        code, body = self._get(port)
        self.assertEqual(code, 200)
        d = json.loads(body)
        self.assertEqual(set(d), set(orig) | {"generated_at", "age_s"})
        for k, v in orig.items():
            self.assertEqual(d[k], v)
        self.assertEqual(d["usage"]["age_s"], 3)
        gen = dt.datetime.fromisoformat(d["generated_at"])
        self.assertIsNotNone(gen.tzinfo)
        self.assertIsInstance(d["age_s"], (int, float))
        self.assertGreaterEqual(d["age_s"], 0)

    def test_with_freshness_edge_cases(self):
        out = json.loads(M._with_freshness(b"{}", "2026-11-17T18:00:00+09:00", time.monotonic()))
        self.assertEqual(set(out), {"generated_at", "age_s"})
        self.assertEqual(M._with_freshness(b"[1]", "2026-11-17T18:00:00+09:00", 0.0), b"[1]")
        self.assertEqual(M._with_freshness(b'{"a": 1}', None, 0.0), b'{"a": 1}')

    def test_background_failure_keeps_last_body_and_retries(self):
        cache = M._StatusCache()
        calls = []
        release = threading.Event()

        def compute():
            calls.append(1)
            n = len(calls)
            if n == 1:
                return b'{"n": 1}'
            if n in (2, 3):
                raise RuntimeError("secret-message /private/path")
            if n == 4:
                release.wait(10)
            return b'{"n": 2}'

        def req():
            raise AssertionError("request path computed")

        with self.assertLogs(M.logger, "WARNING") as cm:
            cache.start_background(compute, 0.05)
            self.addCleanup(cache.stop_background, 5)
            _wait_until(self, lambda: len(calls) >= 4, msg="two failures then a retry")
            self.assertEqual(cache.get(req), b'{"n": 1}')   # failures kept the last body
            release.set()
            _wait_until(self, lambda: cache.get(req) == b'{"n": 2}', msg="retry succeeded")
        logs = "\n".join(cm.output)
        self.assertIn("RuntimeError", logs)
        self.assertNotIn("secret-message", logs)
        self.assertNotIn("/private/path", logs)

    def test_first_request_waits_for_background_compute(self):
        cache = M._StatusCache()
        bg_calls, req_calls = [], []

        def bg():
            bg_calls.append(1)
            time.sleep(0.3)
            return b"bg"

        def req():
            req_calls.append(1)
            return b"req"

        cache.start_background(bg, 60)
        self.addCleanup(cache.stop_background, 5)
        out = []
        ts = [threading.Thread(target=lambda: out.append(cache.get(req))) for _ in range(10)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(out, [b"bg"] * 10)
        self.assertEqual(len(bg_calls), 1)
        self.assertEqual(req_calls, [])

    def test_invalidate_wakes_background_thread(self):
        cache = M._StatusCache()
        calls = []

        def bg():
            calls.append(1)
            return json.dumps({"n": len(calls)}).encode()

        def req():
            raise AssertionError("request path computed")

        cache.start_background(bg, 60)
        self.addCleanup(cache.stop_background, 5)
        _wait_until(self, lambda: len(calls) == 1, msg="first compute")
        cache.invalidate()
        self.assertIn(cache.get(req), (b'{"n": 1}', b'{"n": 2}'))  # no wait, no request compute
        _wait_until(self, lambda: len(calls) == 2, timeout=2.0, msg="invalidate woke the thread")
        _wait_until(self, lambda: cache.get(req) == b'{"n": 2}', timeout=2.0, msg="new body")

    def test_serve_alone_is_not_background(self):
        before = {t.ident for t in threading.enumerate() if t.name == "macp-status-refresh"}
        srv = M.serve("127.0.0.1", 0, None)
        self.addCleanup(srv.server_close)
        self.assertFalse(srv.RequestHandlerClass._status_cache.background)
        after = {t.ident for t in threading.enumerate() if t.name == "macp-status-refresh"}
        self.assertEqual(after - before, set())

    def _run_main(self, refresh: str):
        real_serve = M.serve
        seen = {}

        def fake_serve(*a, **kw):
            srv = real_serve(*a, **kw)
            self.addCleanup(srv.server_close)
            cache = srv.RequestHandlerClass._status_cache
            seen["cache"] = cache

            def fake_forever(*_a, **_kw):
                bg = cache._bg
                seen["state"] = (cache.background, cache.interval,
                                 bool(bg and bg.is_alive()))
                raise KeyboardInterrupt
            srv.serve_forever = fake_forever
            return srv

        with mock.patch.dict(os.environ), \
                mock.patch.object(M, "STATUS_REFRESH_S", float(refresh)), \
                mock.patch.object(M, "serve", side_effect=fake_serve), \
                mock.patch.object(M.os, "chdir"), \
                mock.patch.object(M, "collect_status", return_value={"ok": True}), \
                mock.patch("sys.argv", ["macp_dashboard", "--no-open", "--port", "0"]):
            os.environ.pop("MACP_DASHBOARD_TOKEN", None)
            os.environ.pop("MACP_PUBLIC_EXPOSURE", None)
            rc = M.main()
        self.assertEqual(rc, 0)
        return seen

    def test_main_starts_background_refresh(self):
        seen = self._run_main("7")
        self.assertEqual(seen["state"], (True, 7.0, True))
        bg = seen["cache"]._bg
        self.assertFalse(bg.is_alive())          # main() stopped it on exit

    def test_main_refresh_zero_disables_background(self):
        seen = self._run_main("0")
        self.assertEqual(seen["state"], (False, 0.0, False))

    def test_tick_disconnect_grace_45s(self):
        """Web: one failed poll is not "disconnected" — only 45 s after the last
        success (at once on 401 or before any success). Parity doc contract."""
        t = M._HTML_TEMPLATE
        self.assertIn("DISCONNECT_AFTER_MS=45000", t)
        self.assertIn("lastOk=Date.now()", t)
        self.assertIn("Date.now()-lastOk>DISCONNECT_AFTER_MS", t)
        self.assertIn("!lastOk||", t)
        self.assertIn("r.status===401", t)
        self.assertNotIn("catch(e){const hs=$('hstate')", t)
        self.assertIn("tick();setInterval(tick,3000);", t)


# ---- UI language (macp-ui-language-2-dashboard) -----------------------------
# The ko goldens were captured from the pre-i18n page, before any string moved
# into todo_system/i18n.py: with `language = "ko"` the dashboard must serve the
# exact same bytes. Each test sets MACP_LANGUAGE itself rather than leaning on
# the conftest pin.

# 2026-10-30: +32 bytes = the `todo:['직접 할 일','b-blu'],` WHY entry (human why
# decision-vs-todo); the rest of the page is byte-identical to the previous golden.
# 2026-11-09: +298 bytes = the `⛓ N` open-depends_on chip in `humanRow` and its
# two comment lines (macp-human-action-ready-alerts). A symbol + a count, so no
# new i18n key and no WHY/badge change; the rest of the page is byte-identical.
# 2026-11-13: +104 bytes = the header's `<a id="graph-link" class="pill" href="graph">`
# link to the new /graph page (one new i18n key) and its `a.pill` reset rule; the
# rest of the page is byte-identical to the previous golden.
# 2026-11-16: +1477 bytes = the agent card's work|game mode badge + [게임 모드]/
# [작업 재개] button (`agentModeBadge`/`agentModeBtn`/`setAgentMode`, five new
# i18n keys), its `.amode` CSS and one delegated click line
# (desktop-worker-3-game-mode-engine); the rest of the page is byte-identical.
# 2026-11-17: +432 bytes = tick()'s 45 s disconnect grace (DISCONNECT_AFTER_MS /
# lastOk / showDisconnected / 401 branch, macp-dashboard-status-background-refresh);
# no new i18n key; the rest of the page is byte-identical.
# 2026-11-21: +4911 bytes = the attention triage card (macp-attention-triage-and-actions):
# its CSS, the #tri-toast line, triBlock/triToast/triAct/triSend/triClick, the
# triBlock() call in attnRow and humanRow, the [data-act]/.tri click guard, the
# keydown/input handlers and update()'s typing guard (five new i18n keys); the rest of
# the page is byte-identical.
# 2026-11-22: +1542 bytes = the usage-vs-results card (macp-weekly-usage-value-report):
# the #c-uv section, uvRow/uvPeriod/setUsageValue, the setUsageValue() call that ends
# update() and the QSEC entry with its comment line; no new i18n key; the rest of the
# page is byte-identical.
# 2026-11-23: +2430 bytes = the decision card (macp-decision-tasks-answer-in-dashboard):
# decBlock/decSend/decClick and their comment, the decBlock() call in humanRow, one
# `.dec .tbtn` CSS rule, triAct's option argument and its separate answer reply line
# (st.ans / st.amsg / st.adraft), the [data-dec] click line, the answer branch of the
# keydown/input handlers and the instruction box's focus filter (two new i18n keys);
# the rest of the page is byte-identical.
# 2026-11-25: +566 bytes = running / waiting (macp-dispatch-only-to-free-slots): the
# two card titles (진행 중 → 실행 중, 큐 → 대기 중) and the empty line of the second,
# `const run=d.running||d.active` and its comment feeding the running card,
# `d.waiting||d.queue` feeding the waiting list, queueRow reading `reason`, two QW
# badges (assigned, no_slot — two new i18n keys) and `accepted` in the state badge map;
# the rest of the page is byte-identical.
# 2026-11-27: +1317 bytes = a parked run's decision card (macp-decision-card-plain-
# question): decBlock draws the optional background / consequences / recommended /
# reason keys and the folded `detail` behind a toggle (three new i18n keys), its comment,
# decClick's toggle branch and three CSS rules (.dopt, .tlink, .ddet); the rest of the
# page is byte-identical.
# 2026-11-29: +246 bytes = the triage card's button hints (macp-review-pr-blocked-card-
# plain-reason): triBlock draws one `.note.thint` line per action's `hint`, its comment
# and one CSS rule (.thint); the rest of the page is byte-identical.
# 2026-12-04: +2480 bytes = the UI·UX pass (macp-dashboard-uiux-pass-with-screenshots,
# docs/dashboard-parity.md "Page layout"): sections in the order 결정할 것 → 깨진 것 →
# 실행 중 → 대기 중 → 프로젝트 and the status counts in that order; one word per state
# (선행 대기 and 시작일 전 shared by the person's and the queue's folds, 선행 대기 gray);
# the ledger-state badge map (ST: Korean label, raw state in the tooltip); no in_progress
# badge under 실행 중; noteLine (skips a note the card says, `note_in_card`); the cards on
# their own line under a row (.hascard / .cards); a broken row's retry line (wait_text); the
# theme-aware project chip (--h); a project's ⚠ in the attention colour and its comment;
# the 390px header and project-row rules; the filled buttons' text colour; the 시스템 상세
# count gone (6 new i18n keys, 5 removed); the rest of the page is byte-identical.
# 2026-12-22: +7041 bytes = the detail screens draw the server's `view`
# (docs/dashboard-parity.md "Detail screens"): 한눈에 → 내가 할 일 → 나온 결과 → 읽을 보고서 →
# background → folded record and 기술 정보, a report screen (/api/doc), the row's cards and a
# "done" button on the task screen; ctxCard and tlabelCp gone; lists, status and queue unchanged.
# 2026-12-22 (later): +137 bytes = a waiting task's prerequisites take the place of 내가 할 일,
# and 기술 정보 leaves next_action out when the screen already says what the person does.
# 2026-12-24: +87 bytes = two QW badges, low_memory and host_in_use (two new i18n keys),
# for a heavy build this host puts off; the rest of the page is byte-identical.
_KO_HTML_SHA256 = "24606e0a9d040ff167c1c6e46c2267cde6b43b048167de905ab03ae307f910c2"
_KO_HTML_LEN = 67238
_HANGUL = re.compile("[가-힣]")


def _worker_state_cases(label_a="a", label_b="b", note="note"):
    """(kwargs, expected worker_state) for every branch of determine_worker_state."""
    base = dict(stage_count=0, in_flight=[], dispatchable_checkouts=[], paused=False,
                usage_allowed=True, runs_today=0, budget=None, cap=1)
    url_a = f"https://github.com/x/{label_a}.git"
    url_b = f"https://github.com/x/{label_b}.git"
    return [
        ("paused", {**base, "paused": True}),
        ("hold", {**base, "usage_allowed": False}),
        ("budget", {**base, "runs_today": 3, "budget": 3}),
        ("running", {**base, "stage_count": 2}),
        ("post_run_note", {**base, "in_flight": [{"label": label_a, "note": note}]}),
        ("post_run_bare", {**base, "in_flight": [{"label": label_a, "note": ""}]}),
        ("post_run_many", {**base, "in_flight": [{"label": label_b}, {"label": label_a}]}),
        ("contended", {**base, "dispatchable_checkouts": [url_a, url_a]}),
        ("transition", {**base, "dispatchable_checkouts": [url_a, url_b]}),
        ("no_work", base),
    ]


def _sms_handler(host="127.0.0.1:8787"):
    h = object.__new__(M.Handler)
    h.headers = {"Host": host}
    return h


class KoGolden(unittest.TestCase):
    """ko output pinned byte for byte (captured before the i18n refactor)."""

    def setUp(self):
        p = mock.patch.dict(os.environ, {"MACP_LANGUAGE": "ko"})
        p.start()
        self.addCleanup(p.stop)

    def test_html_bytes_pinned(self):
        b = M.HTML.encode("utf-8")
        self.assertEqual(len(b), _KO_HTML_LEN)
        self.assertEqual(hashlib.sha256(b).hexdigest(), _KO_HTML_SHA256)

    def test_worker_state_details_ko(self):
        want = {
            "paused": ("paused", "일시정지(PAUSED) — 새 작업 디스패치 중단"),
            "hold": ("hold", "usage guard HOLD — 사용량 한도로 대기"),
            "budget": ("budget", "일일 실행 예산 도달 (3/3) — 리셋까지 대기"),
            "running": ("running", "워커 실행 중 — claude 스테이지 2개"),
            "post_run_note": ("post_run", "a 후처리 중 — note"),
            "post_run_bare": ("post_run", "a 후처리 중"),
            "post_run_many": ("post_run", "2건 후처리 중 (a, b)"),
            "contended": ("waiting_serial",
                          "직렬 대기 — a 2건가 한 체크아웃을 공유 (repo당 최대 1개)"),
            "transition": ("waiting_serial", "다음 틱에 디스패치 예정 (2건 대기)"),
            "no_work": ("no_work", "디스패치 가능한 태스크 없음"),
        }
        for name, kw in _worker_state_cases():
            self.assertEqual(M.determine_worker_state(**kw), want[name], name)

    def test_collect_human_parked_fallback_ko(self):
        a = [{"task": "p1", "state": "awaiting_human", "note": "", "project": "x"}]
        with mock.patch.object(M, "TODO_DB", Path(tempfile.mkdtemp()) / "missing.db"), \
                mock.patch.object(M, "REGISTRY", Path("/nonexistent/registry.yaml")):
            rows = M.collect_human(a, today=dt.date(2049, 1, 10))
        self.assertEqual(rows[0]["action"], "검토/승인 대기")

    def test_sms_setup_page_ko(self):
        with mock.patch.dict(os.environ, {"MACP_SMS_TOKEN": "tok"}):
            page = _sms_handler()._sms_setup_page()
        self.assertEqual(page, (
            "<!doctype html><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            "<title>SMS relay setup</title><body style='font-family:sans-serif;padding:1em'>"
            "<h2>SMS 릴레이 설정</h2>"
            '<p><a style="font-size:1.4em" href="macpsms://setup?url=http%3A%2F%2F127.0.0.1'
            '%3A8787%2Fapi%2Fsms&amp;token=tok">SMS 릴레이 앱에 설정 적용</a></p>'
            "<p>endpoint: <code>http://127.0.0.1:8787/api/sms</code></p></body>"))
        with mock.patch.dict(os.environ, {"MACP_SMS_TOKEN": ""}):
            page = _sms_handler()._sms_setup_page()
        self.assertEqual(page, (
            "<!doctype html><meta charset=utf-8>"
            '<meta name=viewport content="width=device-width,initial-scale=1">'
            "<title>SMS relay setup</title><body style='font-family:sans-serif;padding:1em'>"
            "<h2>SMS 릴레이 설정</h2><p>MACP_SMS_TOKEN is not set on the host.</p></body>"))

    def test_served_root_equals_html_ko(self):
        with _LiveServer(None) as s:
            status, _, body = s.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(body, M.HTML.encode("utf-8"))
        self.assertEqual(hashlib.sha256(body).hexdigest(), _KO_HTML_SHA256)


class EnServerStrings(unittest.TestCase):
    """With language = en the strings the server builds carry no Hangul."""

    def setUp(self):
        p = mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"})
        p.start()
        self.addCleanup(p.stop)

    def test_worker_state_details_en(self):
        got = {name: M.determine_worker_state(**kw) for name, kw in _worker_state_cases()}
        for name, (_, detail) in got.items():
            self.assertIsNone(_HANGUL.search(detail), (name, detail))
        # the enum values are the JSON contract — language never touches them
        self.assertEqual([s for s, _ in got.values()],
                         ["paused", "hold", "budget", "running", "post_run", "post_run",
                          "post_run", "waiting_serial", "waiting_serial", "no_work"])
        self.assertEqual(got["budget"][1],
                         "daily run budget reached (3/3) — waiting for reset")
        self.assertEqual(got["post_run_note"][1], "a post-processing — note")
        self.assertEqual(got["contended"][1],
                         "waiting in series — a ×2 share one checkout (max 1 per repo)")
        self.assertEqual(got["no_work"][1], "no dispatchable tasks")

    def test_collect_human_parked_fallback_en(self):
        a = [{"task": "p1", "state": "awaiting_human", "note": "", "project": "x"}]
        with mock.patch.object(M, "TODO_DB", Path(tempfile.mkdtemp()) / "missing.db"), \
                mock.patch.object(M, "REGISTRY", Path("/nonexistent/registry.yaml")):
            rows = M.collect_human(a, today=dt.date(2049, 1, 10))
        self.assertEqual(rows[0]["action"], "awaiting review/approval")

    def test_sms_setup_page_en(self):
        for tok in ("tok", ""):
            with mock.patch.dict(os.environ, {"MACP_SMS_TOKEN": tok}):
                page = _sms_handler()._sms_setup_page()
            self.assertIsNone(_HANGUL.search(page), page)
            self.assertIn("<h2>SMS relay setup</h2>", page)
        with mock.patch.dict(os.environ, {"MACP_SMS_TOKEN": "tok"}):
            self.assertIn(">Apply settings in the SMS Relay app</a>",
                          _sms_handler()._sms_setup_page())


class RenderHtmlByLanguage(unittest.TestCase):
    """The page template carries @@key@@ markers; render_html(lang) fills them."""

    def test_render_html_ko_is_html(self):
        self.assertEqual(M.render_html("ko"), M.HTML)

    def test_template_has_no_hangul(self):
        # every Korean word on the page lives in i18n.DASHBOARD, none in the template
        self.assertIsNone(_HANGUL.search(M._HTML_TEMPLATE))

    def test_render_html_en_has_no_hangul(self):
        en = M.render_html("en")
        bad = [ln for ln in en.splitlines() if _HANGUL.search(ln)]
        self.assertEqual(bad, [])

    def test_render_html_no_leftover_markers(self):
        from todo_system import i18n
        used = set(M._MARKER_RE.findall(M._HTML_TEMPLATE))
        self.assertTrue(used)
        graph_used = set(M._MARKER_RE.findall(M._GRAPH_TEMPLATE))
        for lang in ("ko", "en"):
            self.assertNotIn("@@", M.render_html(lang), lang)
            self.assertNotIn("@@", M.render_graph_html(lang), lang)
            self.assertEqual((used | graph_used) - set(i18n.DASHBOARD[lang]), set(), lang)
        # and no table entry is dead weight (the /graph page shares the table)
        self.assertEqual(set(i18n.DASHBOARD["ko"]) - used - graph_used, set())

    def test_render_html_en_sets_lang_and_locale(self):
        en = M.render_html("en")
        self.assertIn('<html lang="en">', en)
        self.assertIn("toLocaleString('en-US',", en)
        self.assertIn('<html lang="ko">', M.HTML)
        self.assertIn("toLocaleString('ko-KR',", M.HTML)

    def test_render_html_en_keeps_the_shell_hooks(self):
        # ids, data-* hooks and the favicon are language-neutral
        en, ko = M.render_html("en"), M.HTML
        for pat in (r'id="[^"]+"', r'data-sec="[^"]+"', r"\$\('[^']+'\)"):
            self.assertEqual(re.findall(pat, en), re.findall(pat, ko), pat)
        self.assertNotIn("__FAVICON__", en)

    def test_served_root_follows_language(self):
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}), _LiveServer(None) as s:
            status, _, body = s.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(body, M.render_html("en").encode("utf-8"))
        self.assertIsNone(_HANGUL.search(body.decode("utf-8")))
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "ko"}), _LiveServer(None) as s:
            _, _, body = s.get("/")
        self.assertEqual(hashlib.sha256(body).hexdigest(), _KO_HTML_SHA256)


class HumanPlannedBlockNotUrgent(unittest.TestCase):
    """A to-do due soon whose `scheduled:` time block is still ahead is planned,
    not urgent (2026-11-04: the header 결정 counter showed six study blocks already
    booked in the calendar). Once the block ends with the task open → urgent again.
    Date-only `scheduled:` keeps the due-date rule."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        items = self.tmp / "items"
        items.mkdir()
        db = self.tmp / "todo.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE tasks (slug TEXT, title TEXT, status TEXT, due TEXT, "
                    "not_before TEXT, next_action TEXT, tags TEXT, parent_slug TEXT, "
                    "is_parent INTEGER, worker_mode TEXT)")
        sched = {"block": '"2049-01-11 10:00~12:00"', "dateonly": "2049-01-11", "plain": None}
        for slug, val in sched.items():
            con.execute("INSERT INTO tasks VALUES (?,?,'open','2049-01-11',NULL,'','todo',"
                        "NULL,0,'manual')", (slug, slug))
            fm = "---\nstatus: open\ndue: 2049-01-11\n" + (f"scheduled: {val}\n" if val else "") + "---\n\n# t\n"
            (items / f"{slug}.md").write_text(fm, encoding="utf-8")
        con.commit()
        con.close()
        M._PLANNED_CACHE.clear()
        for p in (mock.patch.object(M, "TODO_DB", db), mock.patch.object(M, "ITEMS", items),
                  mock.patch.object(M, "REGISTRY", self.tmp / "missing.yaml"),
                  mock.patch.object(M, "_repo_in_chain", return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def _rows(self, now):
        return {r["slug"]: r for r in M.collect_human([], now=now)}

    def test_block_ahead_is_not_urgent(self):
        rows = self._rows(dt.datetime(2049, 1, 10, 9, 0))
        self.assertFalse(rows["block"]["urgent"])
        self.assertTrue(rows["dateonly"]["urgent"])
        self.assertTrue(rows["plain"]["urgent"])

    def test_block_passed_is_urgent_again(self):
        rows = self._rows(dt.datetime(2049, 1, 11, 12, 0))
        self.assertTrue(rows["block"]["urgent"])

    def test_row_keys_unchanged(self):
        rows = self._rows(dt.datetime(2049, 1, 10, 9, 0))
        self.assertNotIn("planned", rows["block"])
