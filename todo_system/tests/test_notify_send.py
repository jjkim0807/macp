"""End-to-end tests for scripts/notify_send.sh and its old-name shim kakao_send.sh.

The real scripts run as subprocesses against a throwaway vault
(``KAKAO_VAULT_DIR``) whose ``.secrets/notify-slack.json`` points at a local
127.0.0.1 endpoint (:class:`SlackRecorder`), so no case reaches Slack and no
real secret is read.

Covered: Slack delivery + channel mapping, escaping / link grammar, noise-tier
routing (new and old env names), the no-secret WARN (exit 0, STRICT 1), STRICT
on a failed send, URL masking, and old-name/new-name parity — the shim must
produce the same Slack request as the body.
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
OLD_SH = SCRIPTS_DIR / "kakao_send.sh"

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


# --- delivery -----------------------------------------------------------------


def test_sends_to_the_default_webhook(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "즉시 알림")

    assert r.returncode == 0, r.stderr
    assert [q["path"] for q in slack.requests] == ["/hook/default"]
    assert slack.texts() == ["즉시 알림"]


@pytest.mark.parametrize("shell", SHELLS)
def test_old_and_new_names_make_the_same_slack_request(tmp_path, shell):
    """AC: the shim (kakao_send.sh) and the body (notify_send.sh) produce the
    same request at the fake endpoint, under both shells."""
    seen = {}
    for name, path in (("new", NEW_SH), ("old", OLD_SH)):
        v = NotifyVault(tmp_path / f"vault-{name}")
        srv = SlackRecorder()
        try:
            v.write_slack({"default": srv.url("default"), "kis": srv.url("kis")})
            r = v.run(path, "체결 a & b", "https://example.com/x", shell=shell,
                      NOTIFY_PROFILE="kis")
            assert r.returncode == 0, r.stderr
            seen[name] = srv.requests
        finally:
            srv.close()
    assert seen["old"] == seen["new"]
    assert seen["new"] == [{"path": "/hook/kis",
                            "json": {"text": "체결 a &amp; b <https://example.com/x|열기>"}}]


def test_shim_passes_strict_exit_code_through(vault, slack):
    slack.responses = [(500, "no_service", {})]
    vault.write_slack({"default": slack.url("default")})

    assert _send(vault, "x", script=OLD_SH, KAKAO_SEND_STRICT="1").returncode == 1
    assert _send(vault, "x", script=OLD_SH).returncode == 0


def test_shim_usage_error_is_the_bodys(vault):
    r = _send(vault, script=OLD_SH)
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
    assert _send(vault, "x", KAKAO_SEND_STRICT="1").returncode == 1


# --- no Slack secret: WARN, exit 0 (STRICT 1), zero HTTP ---------------------------


@pytest.mark.parametrize("shell", SHELLS)
def test_no_secret_warns_and_exits_zero(vault, slack, shell):
    r = _send(vault, "hello")

    assert r.returncode == 0, r.stderr
    assert "no Slack secret" in r.stderr
    assert "no Slack secret" in vault.log()
    assert slack.requests == []


def test_no_secret_is_fatal_under_strict(vault):
    r = _send(vault, "hello", KAKAO_SEND_STRICT="1")
    assert r.returncode == 1
    assert "no Slack secret" in r.stderr


def test_no_kakao_http_path_remains():
    """The Kakao memo API and its token files are gone from the send script."""
    body = NEW_SH.read_text(encoding="utf-8")
    for needle in ("kapi.kakao.com", "kakao-token", "kakao_token_refresh", "curl"):
        assert needle not in body, needle


# --- noise-tier routing: NOTIFY_* first, KAKAO_* fallback -------------------------


@pytest.mark.parametrize("var", ["NOTIFY_LEVEL", "KAKAO_LEVEL"])
def test_env_level_digest_queues_and_sends_nothing(vault, slack, var):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "🤖 Worker 시작: t — FYI", **{var: "digest"})

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    queue = (vault.root / "logs" / "kakao_digest.jsonl").read_text(encoding="utf-8")
    assert "Worker 시작" in queue
    assert "route: QUEUED" in r.stderr


def test_env_new_level_wins_over_old(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "기대된 동작", NOTIFY_LEVEL="silent", KAKAO_LEVEL="immediate")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    assert "SILENT" in (vault.root / "logs" / "kakao_route.log").read_text(encoding="utf-8")


def test_env_new_immediate_wins_over_old_digest(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    r = _send(vault, "hello", NOTIFY_LEVEL="immediate", KAKAO_LEVEL="digest")

    assert r.returncode == 0, r.stderr
    assert slack.texts() == ["hello"]
    assert not (vault.root / "logs" / "kakao_digest.jsonl").exists()


@pytest.mark.parametrize("var", ["NOTIFY_EVENT_KEY", "KAKAO_EVENT_KEY"])
def test_env_event_key_merges_a_back_to_back_duplicate(vault, slack, var):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "같은 사건", **{var: "login:win"}).returncode == 0
    assert _send(vault, "같은 사건", **{var: "login:win"}).returncode == 0

    assert len(slack.requests) == 1
    assert "SUPPRESSED" in (vault.root / "logs" / "kakao_route.log").read_text(encoding="utf-8")


def test_env_new_event_key_wins_over_old(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "a", NOTIFY_EVENT_KEY="k1", KAKAO_EVENT_KEY="same").returncode == 0
    assert _send(vault, "a", NOTIFY_EVENT_KEY="k2", KAKAO_EVENT_KEY="same").returncode == 0
    # Different NOTIFY_EVENT_KEYs → two sends, though the old key is identical.
    assert len(slack.requests) == 2


@pytest.mark.parametrize("var", ["NOTIFY_PROFILE", "KAKAO_PROFILE"])
def test_env_profile_picks_the_channel(vault, slack, var):
    vault.write_slack({"default": slack.url("default"), "kis": slack.url("kis")})
    assert _send(vault, "체결", **{var: "kis"}).returncode == 0
    assert slack.requests[0]["path"] == "/hook/kis"


def test_env_new_profile_wins_over_old(vault, slack):
    vault.write_slack({"default": slack.url("default"), "kis": slack.url("kis"),
                       "cgv": slack.url("cgv")})
    assert _send(vault, "x", NOTIFY_PROFILE="cgv", KAKAO_PROFILE="kis").returncode == 0
    assert slack.requests[0]["path"] == "/hook/cgv"


def test_routing_env_unset_creates_no_routing_state(vault, slack):
    vault.write_slack({"default": slack.url("default")})
    assert _send(vault, "hello").returncode == 0
    logs = vault.root / "logs"
    for name in ("kakao_digest.jsonl", "kakao_dedup.json", "kakao_route.log"):
        assert not (logs / name).exists(), name


def test_digest_is_recorded_even_without_a_secret(vault):
    """Routing runs before the secret check: an outage must not drop a digest."""
    r = _send(vault, "fyi", NOTIFY_LEVEL="digest")
    assert r.returncode == 0
    assert "fyi" in (vault.root / "logs" / "kakao_digest.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", SHELLS)
def test_shell_parity_route_digest_through_the_shim(vault, slack, shell):
    vault.write_slack({"default": slack.url("default")})
    r = vault.run(OLD_SH, "fyi", shell=shell, KAKAO_LEVEL="digest")

    assert r.returncode == 0, r.stderr
    assert slack.requests == []
    assert (vault.root / "logs" / "kakao_digest.jsonl").exists()
