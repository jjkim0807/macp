"""Beta-app log inbox for macp workers and Claude Code agents on this host.

Purpose
-------
A bug that only shows on the phone (an export that fails on the device but not
in the emulator) is hard to chase without the phone's logcat. Beta builds of the
owner's apps batch their own log lines and POST them to the dashboard's
`POST /api/applog` (see `scripts/macp_dashboard.py`), which calls
`normalize_batch()` + `append()` here. Agents on this host then read the logs
with this CLI — no phone, no adb, no vault access needed.

Design notes (the same shape as `todo_system.sms`)
--------------------------------------------------
- **Stdlib only**, so `python3 -m todo_system.applog` works without `uv`.
- **Never in git.** Logs can carry personal data, so the store lives outside the
  vault: `$MACP_APPLOG_DIR` or `~/.local/share/macp/applog/`, one directory per
  app, one `<YYYY-MM-DD>.jsonl` per UTC day. Directories 0700, files 0600.
- **Short retention.** Every append deletes day files older than
  `RETENTION_DAYS` (14), for every app.
- **Idempotent.** The app retries a batch until it gets a 2xx, so an entry with
  the same `id` is stored once. An entry is filed under the UTC date of its own
  `ts`, so a retry always lands on the same file and the check reads only that
  file. An entry with no `ts`, an unreadable one, or one more than a day in the
  future is filed at its receive time instead.
- **Ingest-failure alert throttle.** The dashboard alerts when it rejects an
  upload (401/429/400/413), at most once per kind per 6h; the window lives in
  `alert_state.json` (0600) beside the logs so a restart can't reset it.

Batch format (one POST)
-----------------------
    {"app": "dancemirror", "version": "1.4.0", "build": 67,
     "device": {"model": "Pixel 8", "sdk": 35}, "session_id": "…",
     "entries": [{"id": "…", "ts": 1764900000000, "level": "warn",
                  "tag": "Export", "msg": "…", "attrs": {"k": "v"}}]}

`ts` is epoch milliseconds or ISO-8601. `level` is verbose|debug|info|warn|
error|fatal (Android's one-letter and numeric priorities are accepted too; an
unknown level is stored as `info` rather than failing the whole batch).

Usage
-----
    python3 -m todo_system.applog list --app dancemirror --since 1d --level warn
    python3 -m todo_system.applog list --app dancemirror --grep 'Export|ffmpeg' --json
    python3 -m todo_system.applog sessions --app dancemirror
    python3 -m todo_system.applog apps
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path

from todo_system import i18n
from todo_system.sms import parse_duration, replace_surrogates

RETENTION_DAYS = 14
MAX_ENTRIES = 2000
MAX_MSG = 8000
MAX_TAG = 64
MAX_ATTRS_CHARS = 4000
FUTURE_SLACK = dt.timedelta(days=1)

LEVELS = ("verbose", "debug", "info", "warn", "error", "fatal")
_LEVEL_RANK = {name: i for i, name in enumerate(LEVELS)}
_LEVEL_ALIASES = {
    "v": "verbose", "trace": "verbose",
    "d": "debug",
    "i": "info",
    "w": "warn", "warning": "warn",
    "e": "error", "err": "error",
    "f": "fatal", "a": "fatal", "assert": "fatal", "wtf": "fatal", "critical": "fatal",
    # android.util.Log priorities
    "2": "verbose", "3": "debug", "4": "info", "5": "warn", "6": "error", "7": "fatal",
}

_APP_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_DAY_FILE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")


def store_dir() -> Path:
    env = os.environ.get("MACP_APPLOG_DIR", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".local" / "share" / "macp" / "applog"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse_ts(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds")


def check_app(app) -> str:
    """The app name doubles as a directory name, so it must be a plain slug."""
    name = str(app or "").strip().lower()
    if not _APP_RE.fullmatch(name):
        raise ValueError("'app' must match [a-z0-9][a-z0-9._-]{0,63}")
    return name


def app_dir(app: str) -> Path:
    return store_dir() / check_app(app)


def _mkdir_private(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)


@contextlib.contextmanager
def _locked():
    d = store_dir()
    _mkdir_private(d)
    with open(d / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# -- normalize ---------------------------------------------------------------
def _short(v, n: int) -> str | None:
    if v is None:
        return None
    s = replace_surrogates(str(v)).strip()[:n]
    return s or None


def normalize_level(raw) -> str:
    key = str(raw if raw is not None else "info").strip().lower()
    if key in _LEVEL_RANK:
        return key
    return _LEVEL_ALIASES.get(key, "info")


def _entry_ts(raw, now: dt.datetime) -> dt.datetime:
    t = None
    if isinstance(raw, bool):
        t = None
    elif isinstance(raw, (int, float)) and raw > 0:
        try:
            t = dt.datetime.fromtimestamp(raw / 1000, dt.timezone.utc)  # epoch ms
        except (OverflowError, OSError, ValueError):
            t = None
    elif isinstance(raw, str):
        t = _parse_ts(raw.strip())
    if t is None or t - now > FUTURE_SLACK:
        return now
    return t


def _attrs(raw) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("entry 'attrs' must be an object")
    out = {replace_surrogates(str(k))[:64]:
           replace_surrogates(v) if isinstance(v, str) else
           v if isinstance(v, (int, float, bool)) or v is None else
           replace_surrogates(json.dumps(v, ensure_ascii=False))[:500]
           for k, v in list(raw.items())[:32]}
    if len(json.dumps(out, ensure_ascii=False)) > MAX_ATTRS_CHARS:
        out = {"_truncated": json.dumps(out, ensure_ascii=False)[:MAX_ATTRS_CHARS]}
    return out or None


def normalize_batch(raw, now: dt.datetime | None = None) -> tuple[str, list[dict]]:
    """Validate one upload. Returns (app, records). Raises ValueError on bad input."""
    now = now or _now()
    if not isinstance(raw, dict):
        raise ValueError("batch must be an object")
    app = check_app(raw.get("app"))
    entries = raw.get("entries")
    if not isinstance(entries, list) or not entries:
        raise ValueError("batch needs a non-empty 'entries' list")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"at most {MAX_ENTRIES} entries per batch")
    device = raw.get("device")
    if device is not None and not isinstance(device, dict):
        raise ValueError("'device' must be an object")
    device = device or {}
    common = {
        "app": app,
        "version": _short(raw.get("version"), 32),
        "build": _short(raw.get("build"), 32),
        "device": {"model": _short(device.get("model"), 64),
                   "sdk": _short(device.get("sdk"), 16)},
        "session_id": _short(raw.get("session_id"), 64),
    }
    received = _iso(now)
    out = []
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError("each entry must be an object")
        msg = e.get("msg")
        if not isinstance(msg, str):
            raise ValueError("each entry needs a string 'msg'")
        msg = replace_surrogates(msg)
        ts = _entry_ts(e.get("ts"), now)
        tag = _short(e.get("tag"), MAX_TAG)
        eid = _short(e.get("id"), 128)
        if not eid:
            seed = f"{common['session_id']}\0{e.get('ts')}\0{tag}\0{msg}"
            eid = hashlib.sha256(replace_surrogates(seed).encode()).hexdigest()[:24]
        rec = {"id": eid, "ts": _iso(ts), "level": normalize_level(e.get("level")),
               "tag": tag, "msg": msg[:MAX_MSG]}
        attrs = _attrs(e.get("attrs"))
        if attrs:
            rec["attrs"] = attrs
        rec.update(common)
        rec["received_at"] = received
        out.append(rec)
    return app, out


# -- store -------------------------------------------------------------------
def _day_of(path: Path) -> dt.date | None:
    m = _DAY_FILE_RE.fullmatch(path.name)
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _cutoff_day(now: dt.datetime) -> dt.date:
    return (now - dt.timedelta(days=RETENTION_DAYS)).date()


def prune(now: dt.datetime | None = None) -> int:
    """Delete day files older than RETENTION_DAYS, for every app. Returns the count."""
    cutoff = _cutoff_day(now or _now())
    root = store_dir()
    if not root.is_dir():
        return 0
    removed = 0
    for d in root.iterdir():
        if not d.is_dir():
            continue
        for f in d.iterdir():
            day = _day_of(f)
            if day is not None and day < cutoff:
                with contextlib.suppress(FileNotFoundError):
                    f.unlink()
                    removed += 1
    return removed


def _read_file(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    # "\n" only, not splitlines() — see todo_system.sms._read_all.
    for line in p.read_text(encoding="utf-8").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def append(app: str, records: list[dict], now: dt.datetime | None = None) -> int:
    """Store normalized records, drop expired files. Returns how many were new.
    A record whose own day is already past retention is not stored."""
    now = now or _now()
    cutoff = _cutoff_day(now)
    by_day: dict[dt.date, list[dict]] = {}
    for r in records:
        day = (_parse_ts(r.get("ts")) or now).astimezone(dt.timezone.utc).date()
        if day >= cutoff:
            by_day.setdefault(day, []).append(r)
    added = 0
    with _locked():
        prune(now)
        d = app_dir(app)
        _mkdir_private(d)
        for day, recs in sorted(by_day.items()):
            p = d / f"{day.isoformat()}.jsonl"
            seen = {r.get("id") for r in _read_file(p)}
            new = []
            for r in recs:
                if r["id"] in seen:
                    continue
                seen.add(r["id"])
                new.append(r)
            if not new:
                continue
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                for r in new:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.chmod(p, 0o600)
            added += len(new)
    return added


# -- query -------------------------------------------------------------------
def list_apps() -> list[dict]:
    root = store_dir()
    if not root.is_dir():
        return []
    out = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or not _APP_RE.fullmatch(d.name):
            continue
        days = sorted(day for day in (_day_of(f) for f in d.iterdir()) if day)
        if days:
            out.append({"app": d.name, "days": len(days),
                        "first_day": days[0].isoformat(), "last_day": days[-1].isoformat()})
    return out


def query(app: str, since: dt.datetime | None = None, level: str | None = None,
          pattern: str | None = None, session: str | None = None) -> list[dict]:
    """Entries of one app in time order. `level` is a minimum (warn = warn+error+fatal);
    `pattern` is a regex searched in the tag and the message."""
    d = app_dir(app)
    if not d.is_dir():
        return []
    rx = re.compile(pattern) if pattern else None
    floor = _LEVEL_RANK[normalize_level(level)] if level else None
    since_day = since.astimezone(dt.timezone.utc).date() if since else None
    out = []
    for f in sorted(d.iterdir()):
        day = _day_of(f)
        if day is None or (since_day and day < since_day):
            continue
        for r in _read_file(f):
            t = _parse_ts(r.get("ts"))
            if since and (t is None or t < since):
                continue
            if floor is not None and _LEVEL_RANK.get(r.get("level"), 2) < floor:
                continue
            if session and r.get("session_id") != session:
                continue
            if rx and not (rx.search(r.get("msg") or "") or rx.search(r.get("tag") or "")):
                continue
            out.append(r)
    out.sort(key=lambda r: (r.get("ts") or "", r.get("received_at") or ""))
    return out


def sessions(app: str, since: dt.datetime | None = None) -> list[dict]:
    """One row per session_id, most recent first."""
    rows: dict[str, dict] = {}
    for r in query(app, since):
        sid = r.get("session_id") or "-"
        s = rows.get(sid)
        if s is None:
            s = rows[sid] = {"session_id": sid, "first_ts": r.get("ts"), "last_ts": r.get("ts"),
                             "version": r.get("version"), "build": r.get("build"),
                             "device": r.get("device") or {}, "entries": 0,
                             "warn": 0, "error": 0}
        s["last_ts"] = r.get("ts")
        s["entries"] += 1
        rank = _LEVEL_RANK.get(r.get("level"), 2)
        if rank == _LEVEL_RANK["warn"]:
            s["warn"] += 1
        elif rank >= _LEVEL_RANK["error"]:
            s["error"] += 1
    return sorted(rows.values(), key=lambda s: s["last_ts"] or "", reverse=True)


# -- ingest-failure alert throttle (used by the dashboard's POST /api/applog) ---
ALERT_COOLDOWN = dt.timedelta(hours=6)
ALERT_MAX_CHARS = 180

_ALERT_MEMORY: dict[str, dt.datetime] = {}
_ALERT_MEMORY_LOCK = threading.Lock()

# Refusal kind -> the i18n key of its hint (the text follows the UI language;
# the kind itself is the throttle key and stays as is).
INGEST_ALERT_HINTS = {
    "auth": "applog.hint.auth",
    "bad_payload": "applog.hint.bad_payload",
    "too_large": "applog.hint.too_large",
}


def alert_state_path() -> Path:
    return store_dir() / "alert_state.json"


def _read_alert_state() -> dict:
    p = alert_state_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_alert_state(state: dict) -> None:
    p = alert_state_path()
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def _within(last: dt.datetime | None, now: dt.datetime, cooldown: dt.timedelta) -> bool:
    return last is not None and dt.timedelta(0) <= now - last < cooldown


def should_alert(kind: str, now: dt.datetime | None = None,
                 cooldown: dt.timedelta = ALERT_COOLDOWN) -> bool:
    """True at most once per `kind` per `cooldown` (see todo_system.sms.should_alert)."""
    now = now or _now()
    try:
        with _locked():
            state = _read_alert_state()
            if _within(_parse_ts(state.get(kind, "")), now, cooldown):
                return False
            state[kind] = now.isoformat(timespec="seconds")
            _write_alert_state(state)
            return True
    except OSError:
        with _ALERT_MEMORY_LOCK:
            if _within(_ALERT_MEMORY.get(kind), now, cooldown):
                return False
            _ALERT_MEMORY[kind] = now
            return True


def compose_ingest_alert(kind: str, code: int) -> str:
    """Fixed per-kind template + status code only — never the body, app data,
    token or parse-error text."""
    hint = i18n.t(INGEST_ALERT_HINTS.get(kind, "applog.hint.default"))
    msg = i18n.t("applog.alert", code=int(code), hint=hint)
    return msg[:ALERT_MAX_CHARS]


# -- CLI ---------------------------------------------------------------------
_LEVEL_LETTER = {"verbose": "V", "debug": "D", "info": "I", "warn": "W", "error": "E", "fatal": "F"}


def _fmt(r: dict) -> str:
    sid = (r.get("session_id") or "-")[:8]
    line = (f"[{r.get('ts')}] {_LEVEL_LETTER.get(r.get('level'), '?')}/{r.get('tag') or '-'} "
            f"({sid} v{r.get('version') or '?'}): {r.get('msg')}")
    if r.get("attrs"):
        line += " " + json.dumps(r["attrs"], ensure_ascii=False)
    return line


def _since(args) -> dt.datetime | None:
    return _now() - args.since if args.since else None


def cmd_list(args: argparse.Namespace) -> int:
    rows = query(args.app, _since(args), args.level, args.grep, args.session)
    if args.limit:
        rows = rows[-args.limit:]
    for r in rows:
        print(json.dumps(r, ensure_ascii=False) if args.json else _fmt(r))
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    rows = sessions(args.app, _since(args))
    if args.limit:
        rows = rows[:args.limit]
    for s in rows:
        if args.json:
            print(json.dumps(s, ensure_ascii=False))
            continue
        dev = s["device"]
        print(f"{s['session_id']}  {s['first_ts']} ~ {s['last_ts']}  "
              f"{dev.get('model') or '?'} sdk{dev.get('sdk') or '?'}  "
              f"v{s['version'] or '?'}({s['build'] or '?'})  "
              f"entries={s['entries']} warn={s['warn']} error={s['error']}")
    return 0


def cmd_apps(args: argparse.Namespace) -> int:
    for a in list_apps():
        print(json.dumps(a) if args.json else
              f"{a['app']}  {a['first_day']} ~ {a['last_day']}  ({a['days']} days)")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    app, recs = normalize_batch(json.load(sys.stdin))
    print(append(app, recs))
    return 0


def _level_arg(s: str) -> str:
    key = s.strip().lower()
    if key not in _LEVEL_RANK and key not in _LEVEL_ALIASES:
        raise argparse.ArgumentTypeError(f"bad level {s!r} (use {'|'.join(LEVELS)})")
    return normalize_level(key)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m todo_system.applog",
                                description="Read log lines uploaded by beta app builds.")
    sub = p.add_subparsers(dest="cmd", required=True)

    ls = sub.add_parser("list", help="print log entries (oldest first)")
    ls.add_argument("--app", required=True, help="app name, e.g. dancemirror")
    ls.add_argument("--since", type=parse_duration, help="only the last e.g. 30m / 2h / 1d")
    ls.add_argument("--level", type=_level_arg, help="minimum level: verbose|debug|info|warn|error|fatal")
    ls.add_argument("--grep", help="regex on the tag and message")
    ls.add_argument("--session", help="only this session_id")
    ls.add_argument("--limit", type=int, default=200, help="last N (0 = all; default 200)")
    ls.add_argument("--json", action="store_true", help="one JSON object per line")
    ls.set_defaults(func=cmd_list)

    ss = sub.add_parser("sessions", help="recent sessions: device, version, warn/error counts")
    ss.add_argument("--app", required=True, help="app name, e.g. dancemirror")
    ss.add_argument("--since", type=parse_duration, help="only sessions active in e.g. 1d")
    ss.add_argument("--limit", type=int, default=20, help="most recent N (0 = all; default 20)")
    ss.add_argument("--json", action="store_true", help="one JSON object per line")
    ss.set_defaults(func=cmd_sessions)

    ap = sub.add_parser("apps", help="apps that have stored logs")
    ap.add_argument("--json", action="store_true", help="one JSON object per line")
    ap.set_defaults(func=cmd_apps)

    ing = sub.add_parser("ingest", help="store one batch JSON from stdin (testing; apps use POST /api/applog)")
    ing.set_defaults(func=cmd_ingest)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, re.error) as e:  # bad --app name, bad --grep regex, bad ingest batch
        print(f"applog: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
