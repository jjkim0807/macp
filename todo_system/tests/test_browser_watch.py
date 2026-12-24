"""Browser login watch: transitions, unknown streak, interval gate, fail-open.

No node is needed: every test injects the subprocess runner. The conftest
fixture already points MACP_BROWSER_DIR / MACP_BROWSER_WATCH_DIR at tmp_path;
tests that want the probe to "exist" create the script file there.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from todo_system import browser_watch as bw
from todo_system import cli
from todo_system import ops_alerts as oa
from todo_system import worker

T0 = 1_000_000.0
HOUR = 3600.0
TICK = 300.0  # the maintenance timer


@pytest.fixture
def probe(tmp_path, monkeypatch):
    d = tmp_path / "browser"
    d.mkdir()
    (d / "login-check.mjs").write_text("// stub\n")
    monkeypatch.setenv("MACP_BROWSER_DIR", str(d))
    monkeypatch.delenv("MACP_HQ_SSH_HINT", raising=False)
    return d / "login-check.mjs"


def fake_run(stdout="", returncode=0, calls=None):
    def _run(cmd, **kwargs):
        if calls is not None:
            calls.append(cmd)
        return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)
    return _run


def state_run(state, calls=None):
    return fake_run(json.dumps({"state": state, "checked_at": "x"}), 0, calls)


def raising_run(exc):
    def _run(cmd, **kwargs):
        raise exc
    return _run


def check(state_or_run, now, sent):
    run = state_or_run if callable(state_or_run) else state_run(state_or_run)
    return bw.check_login_watch(now, notify=sent.append, run=run)


# -- decide (pure) -----------------------------------------------------------

def _seq(observations, start=None):
    st = start or bw._default_state()
    kinds = []
    for obs in observations:
        st, kind = bw.decide(st, obs)
        kinds.append(kind)
    return st, kinds


def test_logged_in_to_logged_out_alerts_once_then_recovers_once():
    _, kinds = _seq(["logged_in", "logged_out", "logged_out", "logged_out",
                     "logged_in", "logged_in"])
    assert kinds == [None, "alert:logged_out", None, None, "recover", None]


def test_no_chrome_alerts_and_move_between_bad_states_alerts_once():
    _, kinds = _seq(["no_chrome", "no_chrome", "logged_out", "logged_out"])
    assert kinds == ["alert:no_chrome", None, "alert:logged_out", None]


def test_unknown_alerts_only_on_third_in_a_row():
    st, kinds = _seq(["unknown"] * 5 + ["logged_in"])
    assert kinds == [None, None, "alert:unknown", None, None, "recover"]
    assert st["unknown_streak"] == 0


def test_unknown_twice_then_logged_in_is_silent_and_resets_streak():
    st, kinds = _seq(["unknown", "unknown", "logged_in", "unknown", "unknown"])
    assert kinds == [None] * 5
    assert st["unknown_streak"] == 2


def test_unknown_twice_then_logged_out_alerts_as_logged_out():
    st, kinds = _seq(["unknown", "unknown", "logged_out"])
    assert kinds == [None, None, "alert:logged_out"]
    assert st["unknown_streak"] == 0


# -- check_login_watch: first run, interval gate, skip -----------------------

def test_first_run_bad_state_alerts_once(probe):
    sent = []
    assert check("logged_out", T0, sent)
    assert len(sent) == 1
    assert check("logged_out", T0 + HOUR + 1, sent) is None
    assert len(sent) == 1


def test_first_run_logged_in_is_silent(probe):
    sent = []
    assert check("logged_in", T0, sent) is None
    assert sent == []
    assert bw.state_path().is_file()


def test_interval_gate_skips_the_probe(probe):
    calls, sent = [], []
    check(state_run("logged_in", calls), T0, sent)
    check(state_run("logged_in", calls), T0 + 10, sent)
    assert len(calls) == 1
    check(state_run("logged_in", calls), T0 + HOUR + 1, sent)
    assert len(calls) == 2


def test_clock_stepped_back_does_not_suppress(probe):
    calls, sent = [], []
    check(state_run("logged_in", calls), T0, sent)
    check(state_run("logged_in", calls), T0 - 100, sent)
    assert len(calls) == 2


def test_missing_script_skips_silently(tmp_path, monkeypatch):
    monkeypatch.setenv("MACP_BROWSER_DIR", str(tmp_path / "absent"))
    calls, sent = [], []
    assert check(state_run("logged_out", calls), T0, sent) is None
    assert calls == [] and sent == []
    assert not bw.state_path().exists()


def test_unknown_streak_survives_across_ticks(probe):
    sent = []
    for i in range(2):
        assert check("unknown", T0 + i * (HOUR + 1), sent) is None
    assert check("unknown", T0 + 2 * (HOUR + 1), sent)
    assert check("unknown", T0 + 3 * (HOUR + 1), sent) is None
    assert len(sent) == 1
    assert check("logged_in", T0 + 4 * (HOUR + 1), sent)
    assert "복구" in sent[-1]


# -- parsing -----------------------------------------------------------------

def test_parse_uses_last_stdout_line(probe):
    out = 'noise\n{"state":"logged_in"}\n{"state":"no_chrome","checked_at":"x"}\n\n'
    assert bw.run_login_check(probe, run=fake_run(out, 0)) == "no_chrome"


@pytest.mark.parametrize("rc,expected", [(0, "logged_in"), (1, "logged_out"),
                                         (2, "no_chrome"), (3, "unknown"), (7, "unknown")])
def test_garbage_stdout_falls_back_to_exit_code(probe, rc, expected):
    assert bw.run_login_check(probe, run=fake_run("not json", rc)) == expected


def test_json_state_wins_over_exit_code(probe):
    assert bw.run_login_check(probe, run=fake_run('{"state":"logged_in"}', 1)) == "logged_in"


def test_out_of_contract_state_is_unknown(probe):
    assert bw.run_login_check(probe, run=fake_run('{"state":"weird"}', 0)) == "unknown"


def test_timeout_counts_as_unknown(probe):
    run = raising_run(subprocess.TimeoutExpired(["node"], bw.RUN_TIMEOUT_S))
    assert bw.run_login_check(probe, run=run) == "unknown"
    check(run, T0, [])
    assert json.loads(bw.state_path().read_text())["unknown_streak"] == 1


def test_probe_invoked_with_node_and_timeout(probe, monkeypatch):
    monkeypatch.setenv("MACP_BROWSER_NODE", "/opt/node/bin/node")
    seen = {}

    def _run(cmd, **kwargs):
        seen["cmd"], seen["kw"] = cmd, kwargs
        return SimpleNamespace(stdout='{"state":"logged_in"}', stderr="", returncode=0)

    bw.run_login_check(probe, run=_run)
    assert seen["cmd"] == ["/opt/node/bin/node", str(probe)]
    assert seen["kw"]["timeout"] > 60


# -- fail-open (injection) ---------------------------------------------------

def test_run_raising_never_escapes(probe):
    assert bw.check_login_watch(T0, notify=[].append,
                                run=raising_run(RuntimeError("boom"))) is None


def test_notify_raising_never_escapes_and_state_is_saved(probe):
    def bad_notify(msg):
        raise RuntimeError("slack down")

    msg = bw.check_login_watch(T0, notify=bad_notify, run=state_run("logged_out"))
    assert msg
    assert json.loads(bw.state_path().read_text())["notified"] == "logged_out"
    sent = []
    assert check("logged_out", T0 + HOUR + 1, sent) is None
    assert sent == []


def test_node_missing_logs_only(probe, capsys):
    sent = []
    check(raising_run(FileNotFoundError("node")), T0, sent)
    assert sent == []
    st = json.loads(bw.state_path().read_text())
    assert st["unknown_streak"] == 0 and st["notified"] == "logged_in"
    assert st["last_checked_at"] == T0
    assert "node binary not found" in capsys.readouterr().out


def test_cmd_maintenance_continues_when_watch_raises(monkeypatch):
    called = []

    def rec(name, ret):
        def _f(*a, **k):
            called.append(name)
            return ret
        return _f

    monkeypatch.setattr(worker, "sync_vault_state", rec("sync", 0))
    monkeypatch.setattr(worker, "rotate_logs", rec("rotate", []))
    monkeypatch.setattr(worker, "bump_vault_engine_pin", rec("vault-pin", []))
    monkeypatch.setattr(worker, "sync_wrappers", rec("wrappers", []))
    monkeypatch.setattr(worker, "restart_stale_daemons", rec("restart", []))
    monkeypatch.setattr(worker, "check_dispatch_silence", rec("silence", None))
    monkeypatch.setattr(worker, "check_work_starvation", rec("starvation", None))

    def boom(*a, **k):
        raise RuntimeError("watch exploded")

    monkeypatch.setattr(worker.browser_watch, "check_login_watch", boom)
    monkeypatch.setattr(worker.maintenance_disk, "check_and_prune", rec("disk-prune", None))
    assert worker.cmd_maintenance() == 1
    assert called == ["sync", "rotate",
                      "vault-pin", "wrappers", "restart", "silence", "starvation",
                      "disk-prune"]


def test_cmd_maintenance_pages_through_notify_send(probe, monkeypatch):
    monkeypatch.setattr(worker, "sync_vault_state", lambda: 0)
    for name in ("rotate_logs", "restart_stale_daemons",
                 "sync_wrappers", "bump_vault_engine_pin"):
        monkeypatch.setattr(worker, name, lambda: [])
    for name in ("check_dispatch_silence", "check_work_starvation"):
        monkeypatch.setattr(worker, name, lambda: None)
    monkeypatch.setattr(worker.maintenance_disk, "check_and_prune", lambda **k: None)
    sent = []
    monkeypatch.setattr(worker, "notify_send", lambda msg, *a, **k: sent.append(msg))
    # check_login_watch's default `run` is bound at import; patch the probe call.
    real = bw.run_login_check
    monkeypatch.setattr(bw, "run_login_check",
                        lambda script, run=None: real(script, run=state_run("logged_out")))
    assert worker.cmd_maintenance() == 0
    assert len(sent) == 1 and "로그인 풀림" in sent[0]


# -- ops human task wiring (ops-hq-browser) ----------------------------------

def _ops_task(tmp_path, monkeypatch, day="2049-01-10"):
    """Point ops_alerts at a readable tmp vault (overriding the autouse isolation)
    and freeze the day; return the ops-hq-browser.md path."""
    root = tmp_path / "ops-vault"
    monkeypatch.setattr(oa, "VAULT_ROOT", root)
    monkeypatch.setattr(oa, "_today", lambda: day)
    return root / "Todo" / "items" / "ops-hq-browser.md"


def _status(path):
    return cli.parse_frontmatter(path.read_text(encoding="utf-8"))[0]["status"]


def test_logged_out_opens_the_browser_ops_task(probe, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    assert check("logged_out", T0, [])
    assert path.is_file()
    fm, _ = cli.parse_frontmatter(path.read_text(encoding="utf-8"))
    assert fm["status"] == "open"
    assert fm["worker_mode"] == "manual"
    assert fm["due"] == "2049-01-10"
    assert "ops" in fm["tags"]


def test_logged_in_first_run_opens_no_ops_task(probe, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    assert check("logged_in", T0, []) is None
    assert not path.exists()


def test_recovery_resolves_the_browser_ops_task(probe, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    check("logged_out", T0, [])
    assert _status(path) == "open"
    check("logged_in", T0 + HOUR + 1, [])
    assert _status(path) == "done"


def test_unknown_third_streak_opens_the_browser_ops_task(probe, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    for i in range(2):
        check("unknown", T0 + i * (HOUR + 1), [])
    assert not path.exists()                       # 1st/2nd are blips — no task yet
    assert check("unknown", T0 + 2 * (HOUR + 1), [])
    assert _status(path) == "open"                 # the 3rd opens it


# -- message content ---------------------------------------------------------

@pytest.mark.parametrize("state", ["logged_out", "no_chrome", "unknown"])
def test_alert_carries_relogin_steps(state):
    msg = bw.compose_login_alert(state)
    for needle in ("browser.sh start", "gcloud compute ssh",
                   "-L 6080:localhost:6080", "localhost:6080/vnc.html"):
        assert needle in msg


def test_ssh_hint_is_configurable(monkeypatch):
    monkeypatch.setenv("MACP_HQ_SSH_HINT", "hq-box --zone z1 --project p1")
    assert "gcloud compute ssh hq-box --zone z1 --project p1 -- -L" in bw.compose_login_alert("logged_out")


def test_alert_never_carries_probe_output_or_secrets(probe):
    secret_out = json.dumps({"state": "logged_out", "account": "someone@example.com",
                             "cookie": "SID=abc123secret", "token": "ya29.zzz"})
    sent = []
    check(fake_run(secret_out, 1), T0, sent)
    assert len(sent) == 1
    msg = sent[0]
    for leaked in ("someone@example.com", "SID=abc123secret", "ya29.zzz", "account"):
        assert leaked not in msg
    for word in ("cookie", "token", "password", "비번"):
        assert word not in msg.lower()
    assert "account" not in bw.state_path().read_text()


def test_recovery_message_says_no_action():
    assert "조치 불필요" in bw.compose_login_recovered()


# -- state file location / permissions / defaults ----------------------------

def test_state_file_is_private_and_under_configured_dir(probe, tmp_path, monkeypatch):
    d = tmp_path / "custom-state"
    monkeypatch.setenv("MACP_BROWSER_WATCH_DIR", str(d))
    check("logged_in", T0, [])
    p = d / "login_watch.json"
    assert p.is_file()
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_corrupt_state_file_falls_back_to_defaults(probe):
    bw.state_dir().mkdir(parents=True, exist_ok=True)
    bw.state_path().write_text("{not json")
    sent = []
    check("logged_out", T0, sent)
    assert len(sent) == 1


def test_state_round_trip_keeps_last_restart_at(probe):
    assert bw._default_state()["last_restart_at"] == 0.0
    st = {**bw._default_state(), "last_restart_at": T0 + 5}
    bw._write_state(st)
    assert bw._read_state()["last_restart_at"] == T0 + 5
    bw.state_path().write_text(json.dumps({"last_restart_at": "abc"}))
    assert bw._read_state()["last_restart_at"] == 0.0


# -- self-restart on no_chrome ------------------------------------------------

def seq_run(states, calls=None):
    """Probe runner answering states[i] on call i, then repeating the last."""
    i = {"n": 0}

    def _run(cmd, **kwargs):
        if calls is not None:
            calls.append(cmd)
        state = states[min(i["n"], len(states) - 1)]
        i["n"] += 1
        return SimpleNamespace(stdout=json.dumps({"state": state, "checked_at": "x"}),
                               stderr="", returncode=0)
    return _run


def restart_runner(rc=0, calls=None, exc=None, stdout=""):
    def _run(cmd, **kwargs):
        if calls is not None:
            calls.append((cmd, kwargs))
        if exc is not None:
            raise exc
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    return _run


@pytest.fixture
def browser_sh(probe):
    p = probe.parent / "browser.sh"
    p.write_text("# stub\n")
    return p


def write_lease(d, owner, expires_epoch, raw=None):
    text = raw if raw is not None else json.dumps(
        {"owner": owner, "purpose": "x", "acquired_at": "x", "expires_at": "x",
         "expires_epoch": expires_epoch})
    (d / "lease.json").write_text(text + "\n")


def check_r(probe_run, restart, now, sent):
    return bw.check_login_watch(now, notify=sent.append, run=probe_run, restart_run=restart)


def _state():
    return json.loads(bw.state_path().read_text())


def test_restart_then_logged_in_is_silent(browser_sh, tmp_path, monkeypatch, capsys):
    path = _ops_task(tmp_path, monkeypatch)
    pcalls, rcalls, sent = [], [], []
    out = check_r(seq_run(["no_chrome", "logged_in"], pcalls),
                  restart_runner(0, rcalls), T0, sent)
    assert out is None and sent == []
    assert not path.exists()
    assert len(rcalls) == 1
    cmd, kw = rcalls[0]
    assert cmd == ["bash", str(browser_sh), "up"]
    assert kw["timeout"] == bw.RESTART_TIMEOUT_S
    assert len(pcalls) == 2
    assert "browser-watch: chrome restarted, logged_in" in capsys.readouterr().out
    st = _state()
    assert st["notified"] == "logged_in"
    assert st["last_restart_at"] == T0


@pytest.mark.parametrize("rc,exc,logged", [
    (1, None, "chrome restart failed — rc 1"),
    (0, subprocess.TimeoutExpired(["bash"], 120), "chrome restart timed out after 120s"),
    (0, OSError("secret"), "chrome restart failed — OSError"),
    (0, RuntimeError("secret"), "chrome restart failed — RuntimeError"),
])
def test_failed_restart_pages_after_two_rechecks(browser_sh, tmp_path, monkeypatch, capsys,
                                                 rc, exc, logged):
    path = _ops_task(tmp_path, monkeypatch)
    pcalls, rcalls, sent = [], [], []
    probe_run = seq_run(["no_chrome"], pcalls)
    restart = restart_runner(rc, rcalls, exc=exc)
    assert check_r(probe_run, restart, T0, sent) is None
    assert len(pcalls) == 1
    out = capsys.readouterr().out
    assert f"browser-watch: {logged}" in out and "secret" not in out
    check_r(probe_run, restart, T0 + TICK, sent)
    assert sent == [] and not path.exists()
    check_r(probe_run, restart, T0 + 2 * TICK, sent)
    assert len(sent) == 1 and "Chrome 미기동" in sent[0]
    assert _status(path) == "open"
    assert len(rcalls) == 1
    assert _state()["last_restart_at"] == T0


# -- rechecks after a restart: hold the page, look again on the next ticks -----

@pytest.mark.parametrize("again", ["no_chrome", "unknown"])
@pytest.mark.parametrize("bad_rechecks", [0, 1])
def test_browser_that_comes_back_on_a_recheck_is_silent(browser_sh, tmp_path, monkeypatch,
                                                        capsys, again, bad_rechecks):
    path = _ops_task(tmp_path, monkeypatch)
    pcalls, rcalls, sent = [], [], []
    probe_run = seq_run(["no_chrome", again] + [again] * bad_rechecks + ["logged_in"], pcalls)
    restart = restart_runner(0, rcalls)
    assert check_r(probe_run, restart, T0, sent) is None
    assert f"chrome restarted, but the check says {again}" in capsys.readouterr().out
    for i in range(bad_rechecks):
        assert check_r(probe_run, restart, T0 + (i + 1) * TICK, sent) is None
    capsys.readouterr()
    done = T0 + (bad_rechecks + 1) * TICK
    assert check_r(probe_run, restart, done, sent) is None
    assert capsys.readouterr().out.splitlines() == [
        "browser-watch: logged_in on a recheck after the chrome restart"]
    assert sent == [] and not path.exists()
    assert len(rcalls) == 1
    st = _state()
    assert st["notified"] == "logged_in"
    assert st["rechecks_left"] == 0 and st["unknown_streak"] == 0
    # back to the hourly interval
    n = len(pcalls)
    check_r(probe_run, restart, done + TICK, sent)
    assert len(pcalls) == n


@pytest.mark.parametrize("states,needle", [
    (["no_chrome", "no_chrome", "no_chrome", "no_chrome"], "Chrome 미기동"),
    (["no_chrome", "unknown", "unknown", "unknown"], "판정 불가"),
    (["no_chrome", "no_chrome", "no_chrome", "unknown"], "판정 불가"),
    (["no_chrome", "unknown", "unknown", "no_chrome"], "Chrome 미기동"),
])
def test_still_bad_after_two_rechecks_pages_once(browser_sh, tmp_path, monkeypatch,
                                                 states, needle):
    path = _ops_task(tmp_path, monkeypatch)
    pcalls, rcalls, sent = [], [], []
    probe_run, restart = seq_run(states, pcalls), restart_runner(0, rcalls)
    for i in range(2):
        assert check_r(probe_run, restart, T0 + i * TICK, sent) is None
        assert not path.exists()
    assert check_r(probe_run, restart, T0 + 2 * TICK, sent)
    assert len(sent) == 1 and needle in sent[0]
    assert _status(path) == "open"
    # the rechecks are used up: quiet until the hour is over, no second restart
    for i in range(3, 8):
        check_r(probe_run, restart, T0 + i * TICK, sent)
    assert len(pcalls) == 4 and len(rcalls) == 1 and len(sent) == 1


def test_logged_out_right_after_the_restart_pages_at_once(browser_sh, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    sent = []
    check_r(seq_run(["no_chrome", "logged_out"]), restart_runner(0), T0, sent)
    assert len(sent) == 1 and "로그인 풀림" in sent[0]
    assert _status(path) == "open"
    st = _state()
    assert st["notified"] == "logged_out" and st["rechecks_left"] == 0


def test_logged_out_on_the_first_recheck_pages_at_once(browser_sh):
    probe_run, sent = seq_run(["no_chrome", "unknown", "logged_out"]), []
    check_r(probe_run, restart_runner(0), T0, sent)
    assert sent == []
    check_r(probe_run, restart_runner(0), T0 + TICK, sent)
    assert len(sent) == 1 and "로그인 풀림" in sent[0]
    assert _state()["rechecks_left"] == 0


def test_open_alert_closes_on_a_good_recheck(browser_sh, tmp_path, monkeypatch):
    path = _ops_task(tmp_path, monkeypatch)
    probe_run, rcalls, sent = seq_run(["no_chrome"] * 6 + ["logged_in"]), [], []
    restart = restart_runner(0, rcalls)
    for i in range(3):
        check_r(probe_run, restart, T0 + i * TICK, sent)
    assert len(sent) == 1 and _status(path) == "open"
    later = T0 + 2 * TICK + HOUR
    check_r(probe_run, restart, later, sent)      # hourly probe: restart, still down
    assert len(sent) == 1 and len(rcalls) == 2
    assert check_r(probe_run, restart, later + TICK, sent)
    assert "복구" in sent[-1] and len(sent) == 2
    assert _status(path) == "done"
    assert len(rcalls) == 2


def test_node_missing_on_the_rechecks_still_pages(browser_sh):
    sent = []
    check_r(seq_run(["no_chrome"]), restart_runner(0), T0, sent)
    gone = raising_run(FileNotFoundError("node"))
    check_r(gone, restart_runner(0), T0 + TICK, sent)
    assert sent == []
    check_r(gone, restart_runner(0), T0 + 2 * TICK, sent)
    assert len(sent) == 1 and "Chrome 미기동" in sent[0]


def test_recheck_left_over_from_an_hour_ago_is_a_normal_probe(browser_sh):
    rcalls, sent = [], []
    check_r(seq_run(["no_chrome"]), restart_runner(1, rcalls), T0, sent)
    check_r(seq_run(["no_chrome", "logged_in"]), restart_runner(0, rcalls),
            T0 + 2 * HOUR, sent)
    assert len(rcalls) == 2 and sent == []


def test_page_is_not_held_when_the_state_cannot_be_written(browser_sh, tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("MACP_BROWSER_WATCH_DIR", str(blocker / "state"))
    sent = []
    check_r(seq_run(["no_chrome"]), restart_runner(0), T0, sent)
    assert len(sent) == 1 and "Chrome 미기동" in sent[0]


@pytest.mark.parametrize("raw,kept", [(2, 2), (99, 2), (-1, 0), (True, 0), ("2", 0), (None, 0)])
def test_rechecks_left_is_read_within_bounds(probe, raw, kept):
    bw.state_dir().mkdir(parents=True, exist_ok=True)
    bw.state_path().write_text(json.dumps({"rechecks_left": raw}))
    assert bw._read_state()["rechecks_left"] == kept


def test_restart_backoff_thirty_minutes(browser_sh, monkeypatch):
    monkeypatch.setattr(bw, "INTERVAL_S", 60.0)
    rcalls, sent = [], []
    check_r(seq_run(["no_chrome"]), restart_runner(1, rcalls), T0, sent)
    assert len(rcalls) == 1 and sent == []
    # a normal probe inside the backoff: no restart, so nothing to wait for
    check_r(seq_run(["no_chrome"]), restart_runner(1, rcalls), T0 + 61, sent)
    assert len(rcalls) == 1 and len(sent) == 1
    assert _state()["last_restart_at"] == T0
    check_r(seq_run(["no_chrome"]), restart_runner(1, rcalls), T0 + 1801, sent)
    assert len(rcalls) == 2
    assert _state()["last_restart_at"] == T0 + 1801


def test_live_lease_blocks_the_restart(browser_sh):
    write_lease(browser_sh.parent, "human-vnc", T0 + 600)
    rcalls, sent = [], []
    check_r(seq_run(["no_chrome", "logged_in"]), restart_runner(0, rcalls), T0, sent)
    assert rcalls == []
    assert len(sent) == 1 and "Chrome 미기동" in sent[0]
    assert _state()["last_restart_at"] == 0.0
    # read-only: the lease file is untouched
    assert json.loads(bw.lease_path().read_text())["owner"] == "human-vnc"


@pytest.mark.parametrize("owner,expires,raw", [
    ("some-run", T0 - 1, None),
    ("some-run", T0 + 600, "{not json"),
    ("bad owner!", T0 + 600, None),
])
def test_free_lease_variants_allow_the_restart(browser_sh, owner, expires, raw):
    write_lease(browser_sh.parent, owner, expires, raw)
    rcalls, sent = [], []
    check_r(seq_run(["no_chrome", "logged_in"]), restart_runner(0, rcalls), T0, sent)
    assert len(rcalls) == 1
    assert sent == []


@pytest.mark.parametrize("state", ["logged_out", "unknown"])
def test_logged_out_and_unknown_never_restart(browser_sh, state):
    rcalls, sent = [], []
    check_r(seq_run([state]), restart_runner(0, rcalls), T0, sent)
    assert rcalls == []
    if state == "logged_out":
        assert len(sent) == 1 and "로그인 풀림" in sent[0]
    assert _state()["last_restart_at"] == 0.0


def test_missing_browser_sh_falls_back(probe):
    rcalls, sent = [], []
    check_r(seq_run(["no_chrome", "logged_in"]), restart_runner(0, rcalls), T0, sent)
    assert rcalls == []
    assert len(sent) == 1 and "Chrome 미기동" in sent[0]
    assert _state()["last_restart_at"] == 0.0


def test_later_successful_restart_recovers(browser_sh, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bw, "INTERVAL_S", 60.0)
    path = _ops_task(tmp_path, monkeypatch)
    probe_run = seq_run(["no_chrome", "no_chrome", "no_chrome", "no_chrome", "logged_in"])
    sent = []
    for i in range(3):
        check_r(probe_run, restart_runner(1), T0 + i * 10, sent)
    assert len(sent) == 1 and _status(path) == "open"
    capsys.readouterr()
    msg = check_r(probe_run, restart_runner(0), T0 + 1801, sent)
    assert msg and "복구" in msg and "복구" in sent[-1]
    assert _status(path) == "done"
    assert "browser-watch: chrome restarted, logged_in" in capsys.readouterr().out


def test_default_restart_runner_is_bound_at_call_time(browser_sh, monkeypatch):
    rcalls = []
    monkeypatch.setattr(bw.subprocess, "run", restart_runner(0, rcalls))
    sent = []
    bw.check_login_watch(T0, notify=sent.append, run=seq_run(["no_chrome", "logged_in"]))
    assert [c for c, _ in rcalls] == [["bash", str(browser_sh), "up"]]
    assert sent == []


@pytest.mark.parametrize("rc", [0, 1])
def test_restart_output_never_leaks(browser_sh, capsys, rc):
    secret = "someone@example.com SID=abc123secret"
    sent = []
    for i in range(3):
        check_r(seq_run(["no_chrome"]), restart_runner(rc, stdout=secret), T0 + i * TICK, sent)
    assert len(sent) == 1
    out = capsys.readouterr().out
    for leaked in ("someone@example.com", "SID=abc123secret"):
        assert leaked not in sent[0]
        assert leaked not in out
        assert leaked not in bw.state_path().read_text()


def test_defaults_are_home_relative(monkeypatch):
    for name in ("MACP_BROWSER_DIR", "MACP_BROWSER_WATCH_DIR", "MACP_BROWSER_NODE"):
        monkeypatch.delenv(name, raising=False)
    home = Path.home()
    assert bw.script_path() == home / ".config" / "macp-browser" / "login-check.mjs"
    assert bw.state_dir() == home / ".local" / "share" / "macp" / "browser"
    assert bw.node_bin() == "node"
    assert worker.ROOT not in bw.state_path().parents
