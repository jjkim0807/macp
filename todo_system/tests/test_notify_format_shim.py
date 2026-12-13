"""``todo_system.kakao_format`` is a shim for ``todo_system.notify_format``.

The old name must keep working for external callers until the shim-removal
task, and it must be the SAME module object — not a copy — so a monkeypatch
through either name changes what the other sees.
"""

from __future__ import annotations

from unittest import mock

import todo_system.notify_format as notify_format


def test_old_import_name_is_the_same_module_object():
    from todo_system import kakao_format
    import todo_system.kakao_format as kakao_format_dotted

    assert kakao_format is notify_format
    assert kakao_format_dotted is notify_format
    assert kakao_format.route is notify_format.route
    assert kakao_format.compose_alert is notify_format.compose_alert


def test_old_from_import_names_still_resolve():
    from todo_system.kakao_format import (  # noqa: F401
        KAKAO_TEXT_LIMIT,
        LEVEL_DIGEST,
        compose_alert,
        route,
        sender_env,
    )

    assert KAKAO_TEXT_LIMIT == notify_format.NOTIFY_TEXT_LIMIT == 4000
    assert LEVEL_DIGEST == notify_format.LEVEL_DIGEST


def test_patch_through_old_name_reaches_the_new_module():
    with mock.patch("todo_system.kakao_format.route") as route:
        assert notify_format.route is route


def test_bare_engine_tree_is_recognised_by_either_module_name(tmp_path):
    for name in ("notify_format.py", "kakao_format.py"):
        root = tmp_path / name
        (root / "todo_system").mkdir(parents=True)
        (root / "todo_system" / name).write_text("# engine\n", encoding="utf-8")
        assert notify_format._is_bare_engine_tree(root)
        (root / ".macp").mkdir()
        (root / ".macp" / "config.toml").write_text("", encoding="utf-8")
        assert not notify_format._is_bare_engine_tree(root)
