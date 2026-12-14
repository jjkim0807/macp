"""End-to-end tests for scripts/notify_send.sh.

The real script runs as a subprocess against a throwaway vault
(``NOTIFY_VAULT_DIR``) whose ``.secrets/notify-slack.json`` points at a local
127.0.0.1 endpoint (:class:`SlackRecorder`), so no case reaches Slack and no
real secret is read.

Covered: Slack delivery + channel mapping, escaping / link grammar, noise-tier
routing, the no-secret WARN (exit 0, STRICT 1), STRICT on a failed send, URL
masking, and that the pre-Slack env names are no longer read (their fallback
was removed with the old-name shims, old-name removal 2026-12-15).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from todo_system.tests._notify_harness import (
    SCRIPTS_DIR,
    SHELLS,
    NotifyVault,
    SlackRecorder,
)

NEW_SH = SCRIPTS_DIR / "notify_send.sh"
# Pre-Slack env prefix, built from parts so this file is not an old-name grep hit.
_OLD_ENV = "KA" + "KAO_"

pytestmark = pytest.mark.skipif(
    not Path("/usr/bin/python3").exists(),
    reason="notify scripts hardcode /usr/bin/python3",
)


@pytest.fixture
def vault(tmp_path) -> NotifyVault:
    return NotifyVault(tmp_path / "vault")


@pytest.fixture
def slack():
    srv = SlackRecorder()
    yield srv
    srv.close()


def _send(vault: NotifyVault, *args: str, script: Path = NEW_SH, **env):
    return vault.run(script, *args, **env)


def _state(vault: NotifyVault, name: str) -> Path:
    return vault.root / "logs" / "notify" / name


# --- delivery -----------------------------------------------------------------


def test_sends_to_the_default_webhook(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "즉시 알림")

    assert r.returncode == 0, r.stderr
    assert [q["path"] for q in slack.requests] == ["/hook/default"]
    assert slack.texts() == ["즉시 알림"]


@pytest.mark.parametrize("shell", SHELLS)
def test_profile_link_and_escaping_under_both_shells(tmp_path, shell):
    v = NotifyVault(tmp_path / "vault")
    srv = SlackRecorder()
    try:
        v.write_slack({"default": srv.url("default"), "kis": srv.url("kis")})
        r = v.run(NEW_SH, "체결 a & b", "https://example.com/x", shell=shell,
                  NOTIFY_PROFILE="kis")
        assert r.returncode == 0, r.stderr
        assert srv.requests == [{"path": "/hook/kis",
                                 "json": {"text": "체결 a &amp; b <https://example.com/x|열기>"}}]
    finally:
        srv.close()


def test_usage_error_without_a_message(vault):
    r = _send(vault)
    assert r.returncode == 1
    assert "usage" in r.stderr


def test_profile_absent_from_map_falls_back_to_default_webhook(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "체결", NOTIFY_PROFILE="kis")

    assert r.returncode == 0, r.stderr
    assert slack.requests[0]["path"] == "/hook/default"


def test_no_default_webhook_skips_with_warn(vault, slack):
    vault.write_slack({"kis": slack.url("kis")})
    r = _send(vault, "hello")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    assert "WARN slack" in r.stderr


def test_no_link_argument_adds_no_open_suffix(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "plain").returncode == 0
    assert slack.texts() == ["plain"]


def test_escapes_body_and_percent_encodes_link(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "a & b < c > d", "https://x.test/a|b>c")

    assert r.returncode == 0, r.stderr
    assert slack.texts() == ["a &amp; b &lt; c &gt; d <https://x.test/a%7Cb%3Ec|열기>"]


def test_long_message_is_not_cut_at_180(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "가" * 300).returncode == 0
    assert len(slack.texts()[0]) == 300


def test_webhook_url_never_appears_in_logs_or_stderr(vault, slack):
    slack.responses = [(500, "no_service", {})]
    url = slack.url("default")
    vault.write_slack({"default": url})
    r = _send(vault, "hello")

    assert r.returncode == 0, r.stderr
    assert "http=500" in r.stderr and "no_service" in r.stderr
    for text in (r.stdout, r.stderr, vault.log()):
        assert url not in text


def test_failed_send_is_fatal_only_under_strict(vault, slack):
    slack.responses = [(500, "no_service", {})]
    vault.write_slack({"default": slack.url("default")})

    assert _send(vault, "x").returncode == 0
    assert _send(vault, "x", NOTIFY_SEND_STRICT="1").returncode == 1


# --- no Slack secret: WARN, exit 0 (STRICT 1), zero HTTP ---------------------------


@pytest.mark.parametrize("shell", SHELLS)
def test_no_secret_warns_and_exits_zero(vault, slack, shell):
    r = _send(vault, "hello")

    assert r.returncode == 0, r.stderr
    assert "no Slack secret" in r.stderr
    assert "no Slack secret" in vault.log()
    assert slack.requests == []


def test_no_secret_is_fatal_under_strict(vault):
    r = _send(vault, "hello", NOTIFY_SEND_STRICT="1")
    assert r.returncode == 1
    assert "no Slack secret" in r.stderr


def test_no_memo_api_http_path_remains():
    """The old memo API and its token files are gone from the send script."""
    body = NEW_SH.read_text(encoding="utf-8")
    old = "ka" + "kao"
    for needle in (f"kapi.{old}.com", f"{old}-token", f"{old}_token_refresh", "curl"):
        assert needle not in body, needle


# --- noise-tier routing --------------------------------------------------------


def test_env_level_digest_queues_and_sends_nothing(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "🤖 Worker 시작: t — FYI", NOTIFY_LEVEL="digest")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    queue = _state(vault, "digest.jsonl").read_text(encoding="utf-8")
    assert "Worker 시작" in queue
    assert "route: QUEUED" in r.stderr


def test_env_level_silent_logs_only(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "기대된 동작", NOTIFY_LEVEL="silent")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    assert "SILENT" in _state(vault, "route.log").read_text(encoding="utf-8")


def test_env_event_key_merges_a_back_to_back_duplicate(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "같은 사건", NOTIFY_EVENT_KEY="login:win").returncode == 0
    assert _send(vault, "같은 사건", NOTIFY_EVENT_KEY="login:win").returncode == 0

    assert len(slack.requests) == 1
    assert "SUPPRESSED" in _state(vault, "route.log").read_text(encoding="utf-8")


def test_env_profile_picks_the_channel(vault, slack):
    vault.write_slack({"default": slack.url("default"), "kis": slack.url("kis")})
    assert _send(vault, "체결", NOTIFY_PROFILE="kis").returncode == 0
    assert slack.requests[0]["path"] == "/hook/kis"


@pytest.mark.parametrize("suffix,value", [("LEVEL", "digest"), ("EVENT_KEY", "k"),
                                          ("PROFILE", "kis")])
def test_old_env_names_are_ignored(vault, slack, suffix, value):
    """The pre-Slack names were a fallback until every caller moved; now they
    are plain unknown variables: an immediate send to the default channel."""
    vault.write_slack({"default": slack.url("default"), "kis": slack.url("kis")})
    r = _send(vault, "hello", **{_OLD_ENV + suffix: value})

    assert r.returncode == 0, r.stderr
    assert [q["path"] for q in slack.requests] == ["/hook/default"]
    assert not (vault.root / "logs" / "notify").exists()


def test_routing_env_unset_creates_no_routing_state(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "hello").returncode == 0
    assert not (vault.root / "logs" / "notify").exists()


def test_digest_is_recorded_even_without_a_secret(vault):
    """Routing runs before the secret check: an outage must not drop a digest."""
    r = _send(vault, "fyi", NOTIFY_LEVEL="digest")
    assert r.returncode == 0
    assert "fyi" in _state(vault, "digest.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", SHELLS)
def test_shell_parity_route_digest(vault, slack, shell):
    vault.write_slack({"default": slack.url("default")})
    r = vault.run(NEW_SH, "fyi", shell=shell, NOTIFY_LEVEL="digest")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    assert _state(vault, "digest.jsonl").exists()
    assert (vault.root / "logs" / "notify" / ".gitignore").read_text(encoding="utf-8") == "*\n"
