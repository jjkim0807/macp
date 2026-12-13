"""Pins the notification rename in the places a person or the planner reads it.

* The planner prompt reads ``notify_on_*`` policy keys first and falls back to
  ``kakao_on_*``, and calls the new entry point with the new env names.
* docs/configuration.md and scripts/NOTIFICATIONS.md name the new entry points
  and say the old names are shims deleted by the next clean-up task.
* The Kakao-only files are gone.
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLANNER = REPO / "todo_system" / "prompts" / "worker-planner.md"


def test_planner_prompt_reads_notify_on_keys_with_kakao_fallback():
    text = PLANNER.read_text(encoding="utf-8")
    for key in ("notify_on_tasks_created", "notify_on_error", "notify_on_exhausted"):
        assert f"`{key}" in text, key
    assert "read the old `kakao_on_*` key" in text
    assert "scripts/notify_send.sh" in text
    assert "NOTIFY_LEVEL=digest NOTIFY_EVENT_KEY=planner-loaded" in text
    assert "kakao_send.sh" not in text
    assert "KakaoTalk" not in text


def test_docs_name_new_entry_points_and_old_shims():
    for rel in ("docs/configuration.md", "scripts/NOTIFICATIONS.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        for name in ("notify_send.sh", "notify_brief.sh", "notify_format",
                     "NOTIFY_LEVEL", "NOTIFY_EVENT_KEY", "NOTIFY_PROFILE", "notify_on_error",
                     "kakao_send.sh", "notify_kakao.sh", "kakao_format", "KAKAO_LEVEL"):
            assert name in text, (rel, name)
        assert "next clean-up task" in text, rel
        assert "KakaoTalk/Slack" not in text, rel
    for rel in ("README.md", "README.ko.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "KakaoTalk" not in text and "카카오톡" not in text, rel


def test_kakao_only_files_are_deleted():
    for rel in ("scripts/kakao_oauth_helper.sh", "scripts/kakao_token_refresh.sh",
                "scripts/install_kakao_refresh_launchagent.sh", "scripts/KAKAO_SETUP.md"):
        assert not (REPO / rel).exists(), rel
