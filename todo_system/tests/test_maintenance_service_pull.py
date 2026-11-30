"""cmd_maintenance() → pull_service_checkouts(): the maintenance tick fast-forwards
every repo listed in MACP_SERVICE_CHECKOUTS (services a timer runs in place).

Driven from the maintenance entry point with real git: a local bare origin, an
upstream clone that pushes new commits, and one or two service clones. Every
other upkeep step is stubbed so the tick's rc and output come from this step.

Contract under test:
  * unset / empty env → no-op, zero subprocess calls,
  * a clean clone on main that is behind origin/main fast-forwards,
  * HEAD off main, a modified tracked file, a local commit (diverged), an
    untracked file where an incoming commit writes, or a missing path → skipped
    with one log line, HEAD unchanged, rc stays 0; untracked files alone never block,
  * the Nth consecutive skip of one checkout (N = the engine-pull threshold)
    opens one ops task for it and sends one Slack page; the next pull that goes
    through clears the count and closes the task,
  * a fetch failure raises the tick rc, does not reset the streak, and does not
    stop the next checkout from being pulled.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from todo_system import ops_alerts, worker


def _g(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True)


def _head(repo):
    return _g(repo, "rev-parse", "HEAD").stdout.strip()


class Fleet:
    """A bare origin per service, an upstream clone of it, and the service clone
    the tick should keep up to date."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.upstreams: dict[str, object] = {}
        self.clones: dict[str, object] = {}

    def add(self, name):
        origin = self.tmp / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        upstream = self.tmp / f"{name}-upstream"
        subprocess.run(["git", "clone", "-q", str(origin), str(upstream)],
                       check=True, capture_output=True)
        _g(upstream, "checkout", "-q", "-b", "main")
        (upstream / "README.md").write_text("v1\n")
        _g(upstream, "add", "README.md")
        _g(upstream, "commit", "-q", "-m", "v1")
        _g(upstream, "push", "-q", "origin", "main")
        clone = self.tmp / "services" / name
        subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(clone)], check=True)
        self.upstreams[name] = upstream
        self.clones[name] = clone
        return clone

    def push(self, name, rel="README.md", text="v2\n"):
        upstream = self.upstreams[name]
        path = upstream / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        _g(upstream, "add", rel)
        _g(upstream, "commit", "-q", "-m", f"change {rel}")
        _g(upstream, "push", "-q", "origin", "main")
        return _head(upstream)


@pytest.fixture
def tick(tmp_path, monkeypatch):
    """(fleet, vault, pages, run_tick). ``run_tick()`` runs cmd_maintenance once
    with every other upkeep step stubbed and returns its rc."""
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setattr(worker, "ROOT", vault)
    for name, value in (("sync_vault_state", lambda: 0),
                        ("rotate_logs", lambda: []),
                        ("pull_engine_checkout", lambda: []),
                        ("bump_vault_engine_pin", lambda: []),
                        ("sync_wrappers", lambda: []),
                        ("pull_browser_checkout", lambda: []),
                        ("restart_stale_daemons", lambda: []),
                        ("check_dispatch_silence", lambda: None),
                        ("check_work_starvation", lambda: None)):
        monkeypatch.setattr(worker, name, value)
    monkeypatch.setattr(worker.browser_watch, "check_login_watch", lambda **kw: None)
    monkeypatch.setattr(worker.maintenance_disk, "check_and_prune", lambda **kw: None)
    pages: list[str] = []
    monkeypatch.setattr(worker, "kakao_notify", lambda msg, *a, **kw: pages.append(msg))
    fleet = Fleet(tmp_path)

    def run_tick(*names):
        monkeypatch.setenv(worker.SERVICE_CHECKOUTS_ENV,
                           os.pathsep.join(str(fleet.clones.get(n, tmp_path / "services" / n))
                                           for n in names))
        return worker.cmd_maintenance()

    return fleet, vault, pages, run_tick


def _ops_task(name):
    return ops_alerts.vault_root() / "Todo" / "items" / f"ops-service-pull-stalled-{name}.md"


def _skips(vault, name):
    return vault / "Worker" / "_state" / "service-pull-skips" / name


# --- ① fast-forward -----------------------------------------------------------


def test_behind_clones_fast_forward(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a, b = fleet.add("svc-a"), fleet.add("svc-b")
    new_a, new_b = fleet.push("svc-a"), fleet.push("svc-b", "lib/x.py", "x = 1\n")

    assert run_tick("svc-a", "svc-b") == 0

    assert _head(a) == new_a
    assert _head(b) == new_b
    out = capsys.readouterr().out
    assert "service-pull: svc-a pulled" in out
    assert "service-pull: svc-b pulled" in out
    assert pages == []


def test_up_to_date_clone_is_silent(tick, capsys):
    fleet, vault, pages, run_tick = tick
    fleet.add("svc-a")

    assert run_tick("svc-a") == 0
    assert "service-pull" not in capsys.readouterr().out


def test_untracked_files_alone_do_not_block(tick):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    (a / "logs").mkdir()
    (a / "logs" / "run.log").write_text("x\n")
    new = fleet.push("svc-a")

    assert run_tick("svc-a") == 0
    assert _head(a) == new
    assert (a / "logs" / "run.log").exists()


# --- ② skips --------------------------------------------------------------------


def test_dirty_clone_skips_and_others_still_pull(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a, b = fleet.add("svc-a"), fleet.add("svc-b")
    before_a = _head(a)
    (a / "README.md").write_text("local edit\n")
    fleet.push("svc-a", "other.txt", "o\n")
    new_b = fleet.push("svc-b")

    assert run_tick("svc-a", "svc-b") == 0

    assert _head(a) == before_a
    assert (a / "README.md").read_text() == "local edit\n"
    assert _head(b) == new_b
    out = capsys.readouterr().out
    skip_lines = [ln for ln in out.splitlines() if ln.startswith("service-pull: svc-a: skip")]
    assert len(skip_lines) == 1 and "dirty" in skip_lines[0]
    assert _skips(vault, "svc-a").read_text(encoding="utf-8").startswith("1 ")


def test_diverged_clone_skips(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    (a / "local.txt").write_text("l\n")
    _g(a, "add", "local.txt")
    _g(a, "commit", "-q", "-m", "local")
    local = _head(a)
    fleet.push("svc-a")

    assert run_tick("svc-a") == 0

    assert _head(a) == local
    assert "service-pull: svc-a: skip — origin/main과 갈라짐" in capsys.readouterr().out


def test_head_off_main_skips(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    _g(a, "checkout", "-q", "-b", "feature")
    before = _head(a)
    fleet.push("svc-a")

    assert run_tick("svc-a") == 0
    assert _head(a) == before
    assert "service-pull: svc-a: skip — HEAD가 main이 아님" in capsys.readouterr().out


def test_untracked_file_in_incoming_path_skips(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    before = _head(a)
    (a / "data").mkdir()
    (a / "data" / "seed.json").write_text("mine\n")
    fleet.push("svc-a", "data/seed.json", "theirs\n")

    assert run_tick("svc-a") == 0
    assert _head(a) == before
    assert (a / "data" / "seed.json").read_text() == "mine\n"
    assert "겹침" in capsys.readouterr().out


def test_missing_path_skips(tick, capsys):
    fleet, vault, pages, run_tick = tick

    assert run_tick("svc-gone") == 0
    assert "service-pull: svc-gone: skip — git 체크아웃이 아님" in capsys.readouterr().out


# --- ③ consecutive skips → one alert --------------------------------------------


def test_consecutive_skips_alert_once_then_resolve(tick, monkeypatch):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    opened = []
    real_open = ops_alerts.open_alert
    monkeypatch.setattr(ops_alerts, "open_alert",
                        lambda *x, **kw: (opened.append(x[0]), real_open(*x, **kw)))
    (a / "README.md").write_text("local edit\n")
    fleet.push("svc-a", "other.txt", "o\n")

    for _ in range(worker.ENGINE_PULL_SKIP_ALERT_AFTER - 1):
        assert run_tick("svc-a") == 0
    assert opened == [] and pages == []          # below the threshold: quiet

    assert run_tick("svc-a") == 0                # the Nth skip
    assert opened == ["service-pull-stalled-svc-a"]
    assert len(pages) == 1 and "svc-a" in pages[0]
    assert "status: open" in _ops_task("svc-a").read_text(encoding="utf-8")

    run_tick("svc-a")
    run_tick("svc-a")
    assert opened == ["service-pull-stalled-svc-a"] and len(pages) == 1  # no repeat

    _g(a, "checkout", "--", "README.md")         # the human cleans up
    new = fleet.push("svc-a")
    assert run_tick("svc-a") == 0
    assert _head(a) == new
    assert not _skips(vault, "svc-a").exists()
    assert "status: done" in _ops_task("svc-a").read_text(encoding="utf-8")


def test_streaks_are_per_checkout(tick):
    fleet, vault, pages, run_tick = tick
    a = fleet.add("svc-a")
    fleet.add("svc-b")
    (a / "README.md").write_text("local edit\n")
    for _ in range(worker.ENGINE_PULL_SKIP_ALERT_AFTER):
        run_tick("svc-a", "svc-b")
    assert _ops_task("svc-a").exists()
    assert not _ops_task("svc-b").exists()
    assert not _skips(vault, "svc-b").exists()
    assert len(pages) == 1


# --- failures ---------------------------------------------------------------------


def test_fetch_failure_raises_rc_keeps_streak_and_continues(tick, capsys):
    fleet, vault, pages, run_tick = tick
    a, b = fleet.add("svc-a"), fleet.add("svc-b")
    _g(a, "checkout", "-q", "-b", "feature")
    run_tick("svc-a")                            # one skip on the books
    _g(a, "checkout", "-q", "main")
    _g(a, "remote", "set-url", "origin", str(fleet.tmp / "nowhere.git"))
    new_b = fleet.push("svc-b")

    assert run_tick("svc-a", "svc-b") == 1

    assert "service-pull: svc-a fetch 실패" in capsys.readouterr().out
    assert _skips(vault, "svc-a").read_text(encoding="utf-8").startswith("1 ")
    assert _head(b) == new_b


# --- configuration ----------------------------------------------------------------


def test_unset_env_is_a_zero_call_noop(tmp_path, monkeypatch):
    calls = []
    monkeypatch.delenv(worker.SERVICE_CHECKOUTS_ENV, raising=False)
    assert worker.pull_service_checkouts(vault=tmp_path, run=lambda *a, **k: calls.append(a)) == []
    monkeypatch.setenv(worker.SERVICE_CHECKOUTS_ENV, "")
    assert worker.pull_service_checkouts(vault=tmp_path, run=lambda *a, **k: calls.append(a)) == []
    assert calls == []


def test_env_parsing_expands_home_and_drops_blanks_and_repeats(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(worker.SERVICE_CHECKOUTS_ENV,
                       os.pathsep.join(["~/Projects/my-service", "", " /srv/bot ",
                                        "~/Projects/my-service"]))
    assert worker.service_checkouts_from_env() == [
        tmp_path / "Projects" / "my-service",
        worker.Path("/srv/bot"),
    ]
