"""Tests for todo_system.applog (beta-app log inbox) and the dashboard's
POST /api/applog.

The ingest endpoint is reachable from the internet through the dashboard tunnel
and its token ships inside beta APKs, so auth is pinned over a real socket: only
MACP_APPLOG_TOKEN may write, the dashboard and SMS tokens may not, and the
applog token grants no GET access.
"""
from __future__ import annotations

import datetime as dt
import http.client
import importlib.util
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from todo_system import applog, sms

VAULT = Path(__file__).resolve().parents[2]
UTC = dt.timezone.utc
# str.splitlines() breaks on these, and json.dumps(ensure_ascii=False) writes them raw.
ODD_BREAKS = ("\u2028", "\u2029", "\u0085")


def _load_dashboard():
    spec = importlib.util.spec_from_file_location("macp_dashboard_applog",
                                                  VAULT / "scripts" / "macp_dashboard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def _batch(*entries, app="dancemirror", session="s-1", **extra):
    b = {"app": app, "version": "1.4.0", "build": 67,
         "device": {"model": "Pixel 8", "sdk": 35}, "session_id": session,
         "entries": list(entries)}
    b.update(extra)
    return b


def _entry(eid, msg="hello", level="info", tag="Main", ts=None, **extra):
    e = {"id": eid, "ts": _ms(ts or dt.datetime.now(UTC)), "level": level, "tag": tag, "msg": msg}
    e.update(extra)
    return e


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict(os.environ, {"MACP_APPLOG_DIR": self.tmp.name + "/applog",
                                         "MACP_SMS_DIR": self.tmp.name + "/sms"})
        p.start()
        self.addCleanup(p.stop)
        for mem in (applog._ALERT_MEMORY, sms._ALERT_MEMORY):
            p = mock.patch.dict(mem, clear=True)
            p.start()
            self.addCleanup(p.stop)

    def _store(self, batch, now=None):
        app, recs = applog.normalize_batch(batch, now=now)
        return applog.append(app, recs, now=now)


class NormalizeTests(_StoreCase):
    def test_batch_fields_flatten_onto_each_entry(self):
        t = dt.datetime(2026, 12, 4, 10, 0, 0, 500000, tzinfo=UTC)
        app, recs = applog.normalize_batch(
            _batch(_entry("e1", "boom", level="E", tag="Export", ts=t, attrs={"code": 3})),
            now=t + dt.timedelta(seconds=5))
        self.assertEqual(app, "dancemirror")
        self.assertEqual(recs, [{
            "id": "e1", "ts": "2026-12-04T10:00:00.500+00:00", "level": "error",
            "tag": "Export", "msg": "boom", "attrs": {"code": 3}, "app": "dancemirror",
            "version": "1.4.0", "build": "67", "device": {"model": "Pixel 8", "sdk": "35"},
            "session_id": "s-1", "received_at": "2026-12-04T10:00:05.500+00:00"}])

    def test_levels(self):
        for raw, want in (("W", "warn"), ("warning", "warn"), (6, "error"), ("assert", "fatal"),
                          ("debug", "debug"), (None, "info"), ("nonsense", "info")):
            with self.subTest(raw=raw):
                self.assertEqual(applog.normalize_level(raw), want)

    def test_rejects_bad_input(self):
        bad = [
            "str", {}, _batch(), {"entries": [_entry("a")]},
            _batch(_entry("a"), app="../etc"), _batch(_entry("a"), app="A B"),
            _batch("not-an-object"), _batch({"id": "a", "ts": 1}),
            _batch(_entry("a", attrs=["x"])), _batch(_entry("a"), device="pixel"),
            {**_batch(), "entries": "x"},
        ]
        for b in bad:
            with self.subTest(b=b), self.assertRaises(ValueError):
                applog.normalize_batch(b)

    def test_too_many_entries(self):
        with mock.patch.object(applog, "MAX_ENTRIES", 2), self.assertRaises(ValueError):
            applog.normalize_batch(_batch(_entry("a"), _entry("b"), _entry("c")))

    def test_ts_fallbacks_to_receive_time(self):
        now = dt.datetime(2026, 12, 4, 12, tzinfo=UTC)
        for ts in (None, "garbage", _ms(now + dt.timedelta(days=3)), True):
            with self.subTest(ts=ts):
                e = _entry("a")
                e["ts"] = ts
                _, recs = applog.normalize_batch(_batch(e), now=now)
                self.assertEqual(recs[0]["ts"], applog._iso(now))
        _, recs = applog.normalize_batch(_batch({**_entry("a"), "ts": "2026-12-03T09:00:00+09:00"}), now=now)
        self.assertEqual(recs[0]["ts"], "2026-12-03T00:00:00.000+00:00")

    def test_missing_id_is_derived_so_retries_still_dedup(self):
        e = _entry("x")
        del e["id"]
        self.assertEqual(self._store(_batch(e)), 1)
        self.assertEqual(self._store(_batch(e)), 0)

    def test_message_is_capped(self):
        _, recs = applog.normalize_batch(_batch(_entry("a", msg="x" * (applog.MAX_MSG + 10))))
        self.assertEqual(len(recs[0]["msg"]), applog.MAX_MSG)


class StoreTests(_StoreCase):
    def test_path_layout_and_private_modes(self):
        t = dt.datetime(2026, 12, 4, 23, 59, tzinfo=UTC)
        self.assertEqual(self._store(_batch(_entry("a", ts=t)), now=t), 1)
        root = applog.store_dir()
        f = root / "dancemirror" / "2026-12-04.jsonl"
        self.assertTrue(f.is_file())
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((root / "dancemirror").stat().st_mode), 0o700)

    def test_default_dir_is_outside_any_repo(self):
        with mock.patch.dict(os.environ, {"MACP_APPLOG_DIR": ""}):
            self.assertEqual(applog.store_dir(),
                             Path.home() / ".local" / "share" / "macp" / "applog")

    def test_entry_is_filed_by_its_own_day_and_retry_is_stored_once(self):
        now = dt.datetime(2026, 12, 5, 0, 30, tzinfo=UTC)
        yesterday = now - dt.timedelta(hours=2)
        b = _batch(_entry("old", ts=yesterday), _entry("new", ts=now))
        self.assertEqual(self._store(b, now=now), 2)
        # the phone retries the same batch the next day: nothing new
        self.assertEqual(self._store(b, now=now + dt.timedelta(days=1)), 0)
        names = sorted(p.name for p in (applog.store_dir() / "dancemirror").iterdir())
        self.assertEqual(names, ["2026-12-04.jsonl", "2026-12-05.jsonl"])
        self.assertEqual([r["id"] for r in applog.query("dancemirror")], ["old", "new"])

    def test_duplicate_ids_inside_one_batch(self):
        self.assertEqual(self._store(_batch(_entry("a"), _entry("a"))), 1)

    def test_retention_deletes_old_files_on_write_for_every_app(self):
        now = dt.datetime(2026, 12, 20, tzinfo=UTC)
        old = now - dt.timedelta(days=15)
        self._store(_batch(_entry("o1", ts=old), app="mulkko"), now=old)
        self._store(_batch(_entry("o2", ts=old)), now=old)
        keep = now - dt.timedelta(days=13)
        self._store(_batch(_entry("k", ts=keep)), now=keep)
        self.assertEqual(len(applog.query("mulkko")), 1)
        self._store(_batch(_entry("n", ts=now)), now=now)
        self.assertEqual(applog.query("mulkko"), [])
        self.assertEqual([r["id"] for r in applog.query("dancemirror")], ["k", "n"])

    def test_entry_already_past_retention_is_not_stored(self):
        now = dt.datetime(2026, 12, 20, tzinfo=UTC)
        b = _batch(_entry("ancient", ts=now - dt.timedelta(days=20)), _entry("fresh", ts=now))
        self.assertEqual(self._store(b, now=now), 1)
        self.assertEqual([p.name for p in (applog.store_dir() / "dancemirror").iterdir()],
                         ["2026-12-20.jsonl"])

    def test_unicode_line_breaks_survive_and_a_retry_adds_no_line(self):
        now = dt.datetime(2026, 12, 20, tzinfo=UTC)
        b = _batch(*(_entry(f"e{i}", f"one{ch}two", ts=now, attrs={"k": f"a{ch}b"})
                     for i, ch in enumerate(ODD_BREAKS)))
        f = applog.store_dir() / "dancemirror" / "2026-12-20.jsonl"
        self.assertEqual(self._store(b, now=now), 3)
        self.assertEqual(f.read_bytes().count(b"\n"), 3)
        self.assertEqual(self._store(b, now=now), 0)
        self.assertEqual(f.read_bytes().count(b"\n"), 3)
        self.assertEqual([(r["msg"], r["attrs"]["k"]) for r in applog.query("dancemirror")],
                         [(f"one{ch}two", f"a{ch}b") for ch in ODD_BREAKS])

    def test_lone_surrogates_become_the_replacement_character(self):
        b = _batch(_entry("i\ud83d", "cut \ud83d 😀", tag="t\ude00",
                          attrs={"k\ud83d": "v\ud83d", "nested": {"a": ["x\ud83d", "😀"]}, "n": 3}),
                   session="s\ud83d", version="v\ud83d", build="b\ud83d",
                   device={"model": "m\ud83d", "sdk": "k\ud83d"})
        self.assertEqual(self._store(b), 1)
        self.assertEqual(self._store(b), 0)
        r = applog.query("dancemirror")[0]
        self.assertEqual({k: r[k] for k in ("id", "msg", "tag", "attrs", "session_id", "version",
                                            "build", "device")},
                         {"id": "i\ufffd", "msg": "cut \ufffd 😀", "tag": "t\ufffd",
                          "attrs": {"k\ufffd": "v\ufffd", "nested": '{"a": ["x\ufffd", "😀"]}', "n": 3},
                          "session_id": "s\ufffd", "version": "v\ufffd", "build": "b\ufffd",
                          "device": {"model": "m\ufffd", "sdk": "k\ufffd"}})

    def test_lone_surrogate_without_an_id_is_stored_once(self):
        # the derived id hashes the raw ts too, so a broken ts must not fail it
        for ts in (_ms(dt.datetime.now(UTC)), "bad \ud83d"):
            with self.subTest(ts=ts):
                e = {"ts": ts, "msg": "cut \ud83d"}
                self.assertEqual(self._store(_batch(e)), 1)
                self.assertEqual(self._store(_batch(e)), 0)
        self.assertEqual([r["msg"] for r in applog.query("dancemirror")], ["cut \ufffd"] * 2)


class QueryTests(_StoreCase):
    def setUp(self):
        super().setUp()
        now = dt.datetime.now(UTC)
        self.now = now
        self._store(_batch(
            _entry("1", "started", "info", "Main", now - dt.timedelta(hours=30)),
            _entry("2", "slow frame", "warn", "Ui", now - dt.timedelta(minutes=20)),
            session="s-old"))
        self._store(_batch(
            _entry("3", "ffmpeg exit 1", "error", "Export", now - dt.timedelta(minutes=5)),
            _entry("4", "tap", "debug", "Ui", now - dt.timedelta(minutes=4)),
            session="s-new", version="1.5.0"))

    def ids(self, **kw):
        return [r["id"] for r in applog.query("dancemirror", **kw)]

    def test_filters(self):
        self.assertEqual(self.ids(), ["1", "2", "3", "4"])
        self.assertEqual(self.ids(since=self.now - dt.timedelta(days=1)), ["2", "3", "4"])
        self.assertEqual(self.ids(level="warn"), ["2", "3"])
        self.assertEqual(self.ids(pattern="ffmpeg|Main"), ["1", "3"])
        self.assertEqual(self.ids(session="s-new"), ["3", "4"])
        self.assertEqual(applog.query("unknown-app"), [])

    def test_sessions_summary(self):
        rows = applog.sessions("dancemirror")
        self.assertEqual([r["session_id"] for r in rows], ["s-new", "s-old"])
        self.assertEqual({k: rows[0][k] for k in ("version", "build", "entries", "warn", "error")},
                         {"version": "1.5.0", "build": "67", "entries": 2, "warn": 0, "error": 1})
        self.assertEqual(rows[0]["device"], {"model": "Pixel 8", "sdk": "35"})
        self.assertEqual((rows[1]["entries"], rows[1]["warn"]), (2, 1))

    def test_list_apps(self):
        self.assertEqual([a["app"] for a in applog.list_apps()], ["dancemirror"])


class CliTests(QueryTests):
    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = applog.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_list_text_and_json(self):
        rc, out, _ = self._run("list", "--app", "dancemirror", "--since", "1d", "--level", "warn")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("W/Ui (s-old v1.4.0): slow frame", lines[0])
        self.assertIn("E/Export (s-new v1.5.0): ffmpeg exit 1", lines[1])
        rc, out, _ = self._run("list", "--app", "dancemirror", "--grep", "ffmpeg", "--json")
        self.assertEqual(json.loads(out)["id"], "3")
        rc, out, _ = self._run("list", "--app", "dancemirror", "--session", "s-new", "--limit", "1")
        self.assertIn("tap", out)
        self.assertEqual(len(out.splitlines()), 1)

    def test_sessions_and_apps(self):
        rc, out, _ = self._run("sessions", "--app", "dancemirror")
        self.assertEqual(rc, 0)
        self.assertTrue(out.splitlines()[0].startswith("s-new "))
        self.assertIn("Pixel 8 sdk35  v1.5.0(67)  entries=2 warn=0 error=1", out)
        rc, out, _ = self._run("sessions", "--app", "dancemirror", "--json")
        self.assertEqual(len(out.splitlines()), 2)
        rc, out, _ = self._run("apps")
        self.assertTrue(out.startswith("dancemirror "))

    def test_bad_args_exit_2_without_traceback(self):
        rc, _, err = self._run("list", "--app", "../x")
        self.assertEqual(rc, 2)
        self.assertIn("applog:", err)
        rc, _, err = self._run("list", "--app", "dancemirror", "--grep", "(")
        self.assertEqual(rc, 2)


class AlertThrottleTests(_StoreCase):
    T0 = dt.datetime(2026, 12, 4, tzinfo=UTC)

    def test_once_per_kind_per_6h_and_separate_from_sms(self):
        self.assertTrue(applog.should_alert("auth", now=self.T0))
        self.assertFalse(applog.should_alert("auth", now=self.T0 + dt.timedelta(hours=5)))
        self.assertTrue(applog.should_alert("too_large", now=self.T0))
        self.assertTrue(applog.should_alert("auth", now=self.T0 + dt.timedelta(hours=6)))
        self.assertTrue(sms.should_alert("auth", now=self.T0))  # its own window
        self.assertEqual(stat.S_IMODE(applog.alert_state_path().stat().st_mode), 0o600)

    def test_compose_has_no_secrets_and_fits(self):
        for kind, code in (("auth", 401), ("bad_payload", 400), ("too_large", 413), ("x", 500)):
            msg = applog.compose_ingest_alert(kind, code)
            self.assertLessEqual(len(msg), applog.ALERT_MAX_CHARS)
            self.assertIn(str(code), msg)
            self.assertIn("앱 로그", msg)

    def test_compose_follows_the_ui_language(self):
        """ko: the old Korean alert byte for byte; en (the engine default): no
        Hangul, still within ALERT_MAX_CHARS with the status code in it."""
        import re

        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "ko"}):
            self.assertEqual(
                applog.compose_ingest_alert("bad_payload", 400),
                "📵 앱 로그 수신 거부 (HTTP 400): 잘못된 배치 — 앱 로그 업로더 버전·전송 형식 확인"
                " · 같은 종류 6시간 1회")
            self.assertIn("수신 실패 — 대시보드 저널 확인",
                          applog.compose_ingest_alert("x", 500))
        with mock.patch.dict(os.environ, {"MACP_LANGUAGE": "en"}):
            for kind, code in (("auth", 401), ("bad_payload", 400), ("too_large", 413),
                               ("x", 500)):
                msg = applog.compose_ingest_alert(kind, code)
                self.assertTrue(msg.startswith(f"📵 app log upload refused (HTTP {code}): "),
                                msg)
                self.assertTrue(msg.endswith(" · once per kind per 6 h"), msg)  # not cut
                self.assertLessEqual(len(msg), applog.ALERT_MAX_CHARS)
                self.assertIsNone(re.search(r"[가-힣]", msg), msg)


class IngestEndpointTests(_StoreCase):
    """The real route: a socket, the dashboard's do_POST, the store on disk."""
    DASH = "dash-token"
    SMS = "sms-token"
    APPLOG = "applog-token"

    def setUp(self):
        super().setUp()
        self.M = _load_dashboard()
        p = mock.patch.dict(os.environ, {"MACP_APPLOG_TOKEN": self.APPLOG,
                                         "MACP_SMS_TOKEN": self.SMS})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.M, "collect_status", return_value={"ok": True})
        p.start()
        self.addCleanup(p.stop)
        self.srv = self.M.serve("127.0.0.1", 0, self.DASH, public_exposure=True)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.alerts, self.sms_alerts = [], []
        for name, sink in (("APPLOG_ALERT_NOTIFY", self.alerts.append),
                           ("SMS_ALERT_NOTIFY", self.sms_alerts.append)):
            p = mock.patch.object(self.M, name, sink)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.M.wait_ingest_alerts)

    def _settle(self):
        self.assertTrue(self.M.wait_ingest_alerts(5))

    def _req(self, method, path, body=None, token=None, headers=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json", **(headers or {})}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, body=data, headers=headers)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, out

    def _ids(self):
        return [r["id"] for r in applog.query("dancemirror")]

    def test_stores_batch_and_retry_is_idempotent(self):
        b = _batch(_entry("a", "export failed", "error", "Export"), _entry("b"))
        st, data = self._req("POST", "/api/applog", b, token=self.APPLOG)
        self.assertEqual((st, json.loads(data)), (200, {"received": 2, "stored": 2}))
        st, data = self._req("POST", "/api/applog", b, token=self.APPLOG)
        self.assertEqual((st, json.loads(data)), (200, {"received": 2, "stored": 0}))
        self.assertEqual(self._ids(), ["a", "b"])
        rec = applog.query("dancemirror", level="error")[0]
        self.assertEqual((rec["session_id"], rec["device"]["model"]), ("s-1", "Pixel 8"))

    def test_odd_line_breaks_and_lone_surrogates_are_stored_and_read_back(self):
        now = dt.datetime.now(UTC)
        b = _batch(*(_entry(f"b{i}", f"one{ch}two", ts=now) for i, ch in enumerate(ODD_BREAKS)),
                   _entry("cut", "cut \ud83d 😀", ts=now, attrs={"k\ud83d": "v\ud83d"}))
        st, data = self._req("POST", "/api/applog", b, token=self.APPLOG)
        self.assertEqual((st, json.loads(data)), (200, {"received": 4, "stored": 4}))
        st, data = self._req("POST", "/api/applog", b, token=self.APPLOG)
        self.assertEqual((st, json.loads(data)), (200, {"received": 4, "stored": 0}))
        rows = applog.query("dancemirror")
        self.assertEqual([r["msg"] for r in rows],
                         [*(f"one{ch}two" for ch in ODD_BREAKS), "cut \ufffd 😀"])
        self.assertEqual(rows[-1]["attrs"], {"k\ufffd": "v\ufffd"})

    def test_only_the_applog_token_writes_and_it_cannot_read(self):
        # one forwarded client per probe, so the per-client failure throttle
        # (5 strikes) never turns an expected 401 into a 429
        clients = (f"100.64.0.{i}" for i in range(1, 20))

        def req(*a, **kw):
            return self._req(*a, headers={"X-Forwarded-For": next(clients)}, **kw)

        b = _batch(_entry("a"))
        for tok in (self.DASH, self.SMS, None, "wrong"):
            with self.subTest(tok=tok):
                st, _ = req("POST", "/api/applog", b, token=tok)
                self.assertEqual(st, 401)
        self.assertEqual(self._ids(), [])
        for path in ("/api/status", "/", "/sms-setup"):
            st, _ = req("GET", path, token=self.APPLOG)
            self.assertEqual(st, 401, path)
        # and the applog token is not an SMS token either
        st, _ = req("POST", "/api/sms", {"from": "1", "body": "x"}, token=self.APPLOG)
        self.assertEqual(st, 401)

    def test_disabled_without_token_is_503(self):
        with mock.patch.dict(os.environ, {"MACP_APPLOG_TOKEN": ""}):
            st, data = self._req("POST", "/api/applog", _batch(_entry("a")), token=self.APPLOG)
        self.assertEqual(st, 503)
        self.assertIn(b"MACP_APPLOG_TOKEN", data)
        self._settle()
        self.assertEqual(self.alerts, [])

    def test_body_size_limit_is_413(self):
        self.assertEqual(self.M.Handler.APPLOG_MAX_BYTES, 256 * 1024)
        big = _batch(_entry("a", "x" * (256 * 1024)))
        st, _ = self._req("POST", "/api/applog", big, token=self.APPLOG)
        self.assertEqual(st, 413)
        self.assertEqual(self._ids(), [])

    def test_malformed_is_400(self):
        for raw in ("{not json", json.dumps({"app": "dancemirror"}),
                    json.dumps(_batch(_entry("a"), app="../../etc")), json.dumps([1, 2])):
            with self.subTest(raw=raw):
                st, _ = self._req("POST", "/api/applog", token=self.APPLOG, raw=raw)
                self.assertEqual(st, 400)
        st, _ = self._req("POST", "/api/applog", token=self.APPLOG, raw="")
        self.assertEqual(st, 400)
        self.assertFalse((applog.store_dir().parent / "etc").exists())

    def test_rejections_alert_once_per_kind_without_secrets(self):
        secret = _batch(_entry("a", "SECRET-MSG-123"))
        for _ in range(2):
            self._req("POST", "/api/applog", secret, token="SECRET-TOKEN-XYZ")
        for _ in range(2):
            self._req("POST", "/api/applog", token=self.APPLOG, raw='{"app": "SECRET-APP"}')
        with mock.patch.object(self.M.Handler, "APPLOG_MAX_BYTES", 64):
            self._req("POST", "/api/applog", secret, token=self.APPLOG)
        st, _ = self._req("POST", "/api/applog", _batch(_entry("ok")), token=self.APPLOG)
        self.assertEqual(st, 200)
        self._settle()
        self.assertEqual(sorted(m.split("HTTP ")[1][:3] for m in self.alerts), ["400", "401", "413"])
        for m in self.alerts:
            self.assertIn("앱 로그", m)
            for s in ("SECRET-TOKEN-XYZ", "SECRET-MSG-123", "SECRET-APP", self.APPLOG):
                self.assertNotIn(s, m)
        self.assertEqual(self.sms_alerts, [])   # its own channel, not the SMS one

    def test_throttled_client_gets_429_even_with_right_token(self):
        for _ in range(self.M.Handler.RL_MAX_FAILS):
            st, _ = self._req("POST", "/api/applog", _batch(_entry("x")), token="wrong")
        self.assertEqual(st, 429)
        st, _ = self._req("POST", "/api/applog", _batch(_entry("late")), token=self.APPLOG)
        self.assertEqual(st, 429)
        self.assertEqual(self._ids(), [])

    def test_sms_route_still_works(self):
        st, data = self._req("POST", "/api/sms", {"id": "m1", "from": "1588", "body": "hi"},
                             token=self.SMS)
        self.assertEqual((st, json.loads(data)), (200, {"received": 1, "stored": 1}))
        self.assertEqual(self.alerts, [])

    def test_default_sender_goes_through_worker_notify_send(self):
        from todo_system import worker
        with mock.patch.object(worker, "notify_send") as kn:
            self.M._send_ingest_alert("x")
        kn.assert_called_once_with("x")


if __name__ == "__main__":
    unittest.main()
