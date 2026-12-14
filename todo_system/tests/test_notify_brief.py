"""scripts/notify_brief.sh (morning brief → Slack).

Each case runs a *copy* of the engine files under tmp_path (scripts copied,
todo_system symlinked) against a throwaway vault whose Slack secret points at a
local fake endpoint — never the real checkout, vault or Slack. Split install
(engine != vault, MACP_VAULT_ROOT), the NOTIFY_VAULT_DIR seam and the combined
layout are each pinned, and so is the absence of any old memo-API token: the
brief goes out on the Slack secret alone.
"""
from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path

import pytest

from todo_system.tests._notify_harness import (
    DEFAULT_LINK,
    SHELLS,
    SlackRecorder,
    run_script,
    write_slack_secret,
    write_vault_marker,
)

_REAL_ENGINE = Path(__file__).resolve().parents[2]
_ENGINE_SCRIPTS = ("notify_brief.sh", "_build_brief_message.py", "slack_send.py")
_OLD = "ka" + "kao"  # pre-Slack channel name, built so this file is no grep hit

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/python3").exists(),
    reason="notify scripts hardcode /usr/bin/python3",
)


def _engine_files(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    for name in _ENGINE_SCRIPTS:
        shutil.copy2(_REAL_ENGINE / "scripts" / name, root / "scripts" / name)
    (root / "todo_system").symlink_to(_REAL_ENGINE / "todo_system")
    return root


def _brief(root: Path) -> Path:
    """Today's brief. The script picks the file by `date +%F`; every call runs
    with TZ=UTC and both UTC today and tomorrow exist, so a run that straddles
    midnight still finds its file."""
    briefings = root / "Todo" / "Briefings"
    briefings.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.timezone.utc).date()
    body = "# Brief\n\n> brief-summary-marker\n\n## 🎯 Top 3\n\n1. **alpha** — why\n\n## Next\n"
    for day in (today, today + dt.timedelta(days=1)):
        (briefings / f"{day.isoformat()}.md").write_text(body, encoding="utf-8")
    return root


def _log(root: Path) -> str:
    path = root / "logs" / "notify_brief.out.log"
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


@pytest.fixture
def slack():
    srv = SlackRecorder()
    yield srv
    srv.close()


@pytest.fixture
def split(tmp_path, slack):
    engine = _engine_files(tmp_path / "engine")
    vault = _brief(write_vault_marker(tmp_path / "vault"))
    write_slack_secret(vault, {"default": slack.url("default"), "kis": slack.url("kis")})
    return tmp_path / "home", engine, vault


def _run(home: Path, script: Path, shell: str = "bash", **env: str):
    home.mkdir(exist_ok=True)
    return run_script(script, home=home, shell=shell, TZ="UTC", **env)


@pytest.mark.parametrize("shell", SHELLS)
def test_split_brief_reads_vault_brief_and_secret_without_old_token(split, slack, shell):
    home, engine, vault = split
    assert not list((vault / ".secrets").glob(f"{_OLD}-*"))

    r = _run(home, engine / "scripts" / "notify_brief.sh", shell, MACP_VAULT_ROOT=str(vault))

    assert r.returncode == 0, r.stdout + r.stderr
    assert [q["path"] for q in slack.requests] == ["/hook/default"]
    text = slack.texts()[0]
    # _build_brief_message.py ran from the engine and read the vault brief.
    assert "brief-summary-marker" in text and "1. alpha" in text
    # Two-arg repo_slug: engine import, vault config.
    assert text.endswith(f"<{DEFAULT_LINK}|열기>")
    assert "slack brief sent (default channel)" in _log(vault)
    assert not (engine / "logs").exists()


def test_old_brief_shim_is_deleted():
    assert not (_REAL_ENGINE / "scripts" / f"notify_{_OLD}.sh").exists()


def test_profile_env_does_not_move_the_brief_off_the_default_channel(split, slack):
    home, engine, vault = split
    r = _run(home, engine / "scripts" / "notify_brief.sh", MACP_VAULT_ROOT=str(vault),
             NOTIFY_PROFILE="kis")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [q["path"] for q in slack.requests] == ["/hook/default"]


def test_notify_vault_dir_wins_for_brief(tmp_path, slack):
    engine = _engine_files(tmp_path / "engine")
    other = write_vault_marker(tmp_path / "vault-a")
    chosen = _brief(write_vault_marker(tmp_path / "vault-b"))
    write_slack_secret(chosen, {"default": slack.url("default")})

    r = _run(tmp_path / "home", engine / "scripts" / "notify_brief.sh",
             MACP_VAULT_ROOT=str(other), NOTIFY_VAULT_DIR=str(chosen))

    assert r.returncode == 0, r.stdout + r.stderr
    assert len(slack.requests) == 1
    assert "slack brief sent" in _log(chosen)
    assert not (other / "logs").exists()


def test_combined_layout_brief_resolves_to_script_parent(tmp_path, slack):
    combined = _brief(write_vault_marker(_engine_files(tmp_path / "combined")))
    write_slack_secret(combined, {"default": slack.url("default")})

    r = _run(tmp_path / "home", combined / "scripts" / "notify_brief.sh")

    assert r.returncode == 0, r.stdout + r.stderr
    assert len(slack.requests) == 1
    assert "brief-summary-marker" in slack.texts()[0]


def test_no_slack_secret_warns_and_exits_zero(tmp_path, slack):
    engine = _engine_files(tmp_path / "engine")
    vault = _brief(write_vault_marker(tmp_path / "vault"))

    r = _run(tmp_path / "home", engine / "scripts" / "notify_brief.sh", MACP_VAULT_ROOT=str(vault))

    assert r.returncode == 0, r.stdout + r.stderr
    assert slack.requests == []
    assert "no Slack secret" in _log(vault)


def test_failed_slack_send_is_non_fatal(split, slack):
    slack.responses = [(500, "no_service", {})]
    home, engine, vault = split

    r = _run(home, engine / "scripts" / "notify_brief.sh", MACP_VAULT_ROOT=str(vault))

    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARN slack brief" in _log(vault)
    assert slack.url("default") not in _log(vault) + r.stdout + r.stderr


def test_missing_brief_is_an_error(tmp_path, slack):
    engine = _engine_files(tmp_path / "engine")
    vault = write_vault_marker(tmp_path / "vault")
    write_slack_secret(vault, {"default": slack.url("default")})

    r = _run(tmp_path / "home", engine / "scripts" / "notify_brief.sh", MACP_VAULT_ROOT=str(vault))

    assert r.returncode == 1
    assert slack.requests == []


def test_brief_body_has_no_memo_api_send_path():
    body = (_REAL_ENGINE / "scripts" / "notify_brief.sh").read_text(encoding="utf-8")
    for needle in (f"kapi.{_OLD}.com", f"{_OLD}-token", f"{_OLD}_token_refresh", "curl"):
        assert needle not in body, needle


def test_brief_sh_gate_is_the_slack_secret_not_an_old_token():
    """brief.sh pushes when notify-slack.json exists — deleting the old memo-API
    token files must not silence the morning brief."""
    body = (_REAL_ENGINE / "scripts" / "brief.sh").read_text(encoding="utf-8")
    assert 'if [[ -f "$VAULT_DIR/.secrets/notify-slack.json" ]]; then' in body
    assert '"$ENGINE_DIR/scripts/notify_brief.sh"' in body
    assert f"{_OLD}-token" not in body
