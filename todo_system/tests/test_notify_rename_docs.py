"""Pins the notification names in the places a person or the planner reads it.

* The planner prompt reads only the ``notify_on_*`` policy keys (the pre-Slack
  key fallback was removed with the old-name shims, old-name removal 2026-12-15) and
  calls the entry point with the ``NOTIFY_*`` env names.
* docs/configuration.md and scripts/NOTIFICATIONS.md name the entry points and
  say the old names were removed.
* The old-channel-only files are gone.
"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PLANNER = REPO / "todo_system" / "prompts" / "worker-planner.md"
# The pre-Slack channel name, built so this file is not itself an old-name grep hit.
_OLD = "ka" + "kao"


def test_planner_prompt_reads_only_notify_on_keys():
    text = PLANNER.read_text(encoding="utf-8")
    for key in ("notify_on_tasks_created", "notify_on_error", "notify_on_exhausted"):
        assert f"`{key}" in text, key
    assert "scripts/notify_send.sh" in text
    assert "NOTIFY_LEVEL=digest NOTIFY_EVENT_KEY=planner-loaded" in text
    assert _OLD not in text.lower()


def test_docs_name_the_entry_points_and_the_removal():
    for rel in ("docs/configuration.md", "scripts/NOTIFICATIONS.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        for name in ("notify_send.sh", "notify_brief.sh", "notify_format",
                     "NOTIFY_LEVEL", "NOTIFY_EVENT_KEY", "NOTIFY_PROFILE", "notify_on_error",
                     "scripts/NOTIFY_ALERTS.md"):
            assert name in text, (rel, name)
        assert "removed on 2026-12-15" in text, rel
    for rel in ("README.md", "README.ko.md"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert f"{_OLD.title()}Talk" not in text and "카카오톡" not in text, rel


def test_old_channel_only_files_are_deleted():
    for rel in (f"scripts/{_OLD}_oauth_helper.sh", f"scripts/{_OLD}_token_refresh.sh",
                f"scripts/install_{_OLD}_refresh_launchagent.sh",
                f"scripts/{_OLD.upper()}_SETUP.md", f"scripts/{_OLD.upper()}_ALERTS.md",
                f"scripts/{_OLD}_route.py", f"scripts/{_OLD}_digest_send.py"):
        assert not (REPO / rel).exists(), rel
