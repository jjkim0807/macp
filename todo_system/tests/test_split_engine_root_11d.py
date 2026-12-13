"""Split install (engine checkout != vault root): notify_send.sh data lives in the vault.

Notes/macp-public-split-inventory.md §11, leaf 11d (follow-up to 11c).

The send script keeps two anchors: VAULT_DIR = KAKAO_VAULT_DIR > MACP_VAULT_ROOT >
script parent for data (.secrets/, logs/), ENGINE_DIR = script parent for code
(kakao_route.py, slack_send.py, todo_system). In a split install MACP_VAULT_ROOT
names the vault; looking for the Slack secret under the engine checkout would
find none and skip the send.

Every case runs a *copy* of the engine (scripts/ files copied, todo_system/
symlinked) under tmp_path, never the real checkout, so a regression in the
anchor logic cannot read or log into the real .secrets/ and logs/. The copy is
made from the real files at test time. A local fake Slack endpoint keeps every
case off the network. The old name kakao_send.sh (a shim) is copied too and
exercised alongside the body.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from todo_system.tests._notify_harness import (
    SHELLS,
    SlackRecorder,
    run_script,
    write_slack_secret,
    write_vault_marker,
)

_REAL_ENGINE = Path(__file__).resolve().parents[2]
_ENGINE_SCRIPTS = ("notify_send.sh", "kakao_send.sh", "kakao_route.py", "slack_send.py")

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/python3").exists(),
    reason="notify scripts hardcode /usr/bin/python3",
)


def _engine_files(root: Path, names: tuple[str, ...] = _ENGINE_SCRIPTS) -> Path:
    """scripts/ (the notify engine files) + todo_system/ at root."""
    (root / "scripts").mkdir(parents=True)
    for name in names:
        shutil.copy2(_REAL_ENGINE / "scripts" / name, root / "scripts" / name)
    (root / "todo_system").symlink_to(_REAL_ENGINE / "todo_system")
    return root


class _Harness:
    """A fake Slack endpoint + a from-scratch env (KAKAO_VAULT_DIR absent unless
    passed; STRICT on by default so a skipped send fails the case)."""

    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.home.mkdir()
        self.slack = SlackRecorder()

    def send(self, script: Path, *args: str, shell: str = "bash", **env_extra: str):
        env = {"KAKAO_SEND_STRICT": "1", **env_extra}
        return run_script(script, *args, home=self.home, shell=shell, **env)

    def close(self) -> None:
        self.slack.close()


def _vault_data(root: Path, h: _Harness | None = None) -> Path:
    """Marker config and — when a harness is given — a Slack secret pointing at
    its fake endpoint. No engine files."""
    write_vault_marker(root)
    if h is not None:
        write_slack_secret(root, {"default": h.slack.url("default")})
    return root


def _log(root: Path) -> str:
    path = root / "logs" / "kakao_send.out.log"
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


@pytest.fixture
def harness(tmp_path):
    h = _Harness(tmp_path)
    yield h
    h.close()


@pytest.fixture
def split(tmp_path, harness):
    """(harness, engine, vault): engine has no data, vault has no scripts/."""
    engine = _engine_files(tmp_path / "engine")
    vault = _vault_data(tmp_path / "vault", harness)
    return harness, engine, vault


@pytest.mark.parametrize("name", ["notify_send.sh", "kakao_send.sh"])
@pytest.mark.parametrize("shell", SHELLS)
def test_split_reads_secret_and_logs_from_vault_root(split, shell, name):
    h, engine, vault = split
    marker = "split-11d-marker"

    r = h.send(engine / "scripts" / name, marker, shell=shell, MACP_VAULT_ROOT=str(vault))

    assert r.returncode == 0, r.stderr
    assert h.slack.texts() == [marker]
    assert "sent (slack)" in _log(vault) and marker in _log(vault)
    # Nothing landed in the engine tree.
    assert not (engine / ".secrets").exists()
    assert not (engine / "logs").exists()


def test_split_route_runs_from_engine(split):
    """kakao_route.py is an engine file; looked up in the vault it is missing and
    a silent alert would go out as an immediate send."""
    h, engine, vault = split

    r = h.send(engine / "scripts" / "notify_send.sh", "quiet",
               MACP_VAULT_ROOT=str(vault), NOTIFY_LEVEL="silent")

    assert r.returncode == 0, r.stderr
    assert h.slack.requests == []
    assert "route: SILENT" in _log(vault)
    # Routing state follows the data anchor too.
    assert (vault / "logs" / "kakao_route.log").exists()
    assert not (engine / "logs").exists()


def test_kakao_vault_dir_still_wins_over_macp_vault_root(tmp_path, harness):
    engine = _engine_files(tmp_path / "engine")
    empty = _vault_data(tmp_path / "vault-a")
    chosen = _vault_data(tmp_path / "vault-b", harness)

    r = harness.send(engine / "scripts" / "notify_send.sh", "hello",
                     MACP_VAULT_ROOT=str(empty), KAKAO_VAULT_DIR=str(chosen))

    assert r.returncode == 0, r.stderr
    assert harness.slack.texts() == ["hello"]
    assert "sent (slack)" in _log(chosen)
    assert not (empty / "logs").exists()


def test_combined_layout_resolves_to_script_parent(tmp_path, harness):
    """Neither env set: data and code both resolve to the script parent."""
    combined = _vault_data(_engine_files(tmp_path / "combined"), harness)

    r = harness.send(combined / "scripts" / "kakao_send.sh", "hello")

    assert r.returncode == 0, r.stderr
    assert harness.slack.texts() == ["hello"]
    assert "sent (slack)" in _log(combined)


def test_split_without_secret_is_skipped_not_sent(tmp_path, harness):
    """A vault with no Slack secret: one WARN, exit 0 when not strict."""
    engine = _engine_files(tmp_path / "engine")
    vault = _vault_data(tmp_path / "vault")

    r = harness.send(engine / "scripts" / "notify_send.sh", "hello",
                     MACP_VAULT_ROOT=str(vault), KAKAO_SEND_STRICT="0")

    assert r.returncode == 0, r.stderr
    assert harness.slack.requests == []
    assert "no Slack secret" in _log(vault)
