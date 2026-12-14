"""Shared harness for the notification shell-script tests.

* :class:`SlackRecorder` — a local 127.0.0.1 HTTP endpoint that stands in for a
  Slack incoming webhook: it records every POST body and replays a scripted
  response queue, so no test can reach Slack.
* :class:`NotifyVault` — a throwaway vault the scripts are pointed at through
  ``NOTIFY_VAULT_DIR`` (the historical test seam), with a from-scratch env so an
  ambient ``NOTIFY_*`` / ``SLACK_*`` variable on the developer's shell cannot
  leak into a case.

The scripts are ``#!/bin/zsh`` but are invoked with ``bash`` (and with zsh too
when it is installed, see :data:`SHELLS`): both shells must keep working.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"

TEST_REPO_SLUG = "acme/MaestroACP"
DEFAULT_LINK = f"https://github.com/{TEST_REPO_SLUG}"

SHELLS = ["bash"] + (["zsh"] if shutil.which("zsh") else [])


class SlackRecorder:
    """Local webhook: records POST bodies, replays a scripted response queue."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[tuple[int, str, dict]] = [(200, "ok", {})]
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = None
                server.requests.append({"path": self.path, "json": body})
                idx = min(len(server.requests) - 1, len(server.responses) - 1)
                code, resp_body, headers = server.responses[idx]
                payload = resp_body.encode("utf-8")
                self.send_response(code)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self, channel: str) -> str:
        return f"http://127.0.0.1:{self.port}/hook/{channel}"

    def texts(self) -> list[str]:
        return [r["json"]["text"] for r in self.requests if r["json"]]

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def write_slack_secret(vault: Path, mapping: dict[str, str]) -> Path:
    """Create ``<vault>/.secrets/notify-slack.json`` (webhook shape)."""
    secrets = vault / ".secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    path = secrets / "notify-slack.json"
    path.write_text(json.dumps({"webhooks": mapping}, ensure_ascii=False), encoding="utf-8")
    return path


def write_vault_marker(vault: Path) -> Path:
    (vault / ".macp").mkdir(parents=True, exist_ok=True)
    (vault / ".macp" / "config.toml").write_text(
        f'repo_slug = "{TEST_REPO_SLUG}"\n', encoding="utf-8")
    return vault


def run_script(script: Path, *args: str, home: Path, shell: str = "bash",
               **env_extra: str | None) -> subprocess.CompletedProcess:
    """Run a script under a from-scratch env. ``None`` values drop a key."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    for key, value in env_extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    # errors="replace": the scripts' log lines use `${MESSAGE:0:80}`, which cuts
    # by bytes under the C locale this minimal env produces and can split a UTF-8
    # sequence — a cosmetic quirk of the log line only.
    return subprocess.run(
        [shell, str(script), *args],
        env=env, capture_output=True, text=True, errors="replace",
        timeout=120, check=False,
    )


class NotifyVault:
    """A throwaway vault the notify scripts are pointed at via NOTIFY_VAULT_DIR."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.secrets = root / ".secrets"
        self.secrets.mkdir(parents=True)
        write_vault_marker(root)

    def write_slack(self, mapping: dict[str, str]) -> Path:
        return write_slack_secret(self.root, mapping)

    def log(self, name: str = "notify_send.out.log") -> str:
        path = self.root / "logs" / name
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def run(self, script: Path, *args: str, shell: str = "bash", **env_extra: str | None):
        env = {"NOTIFY_VAULT_DIR": str(self.root), **env_extra}
        return run_script(script, *args, home=self.root, shell=shell, **env)
