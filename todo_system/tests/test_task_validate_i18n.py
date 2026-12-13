"""`validate_frontmatter` messages follow the UI language (`i18n.t`).

The checks below used to emit Korean literals whatever the language was, so an
English user running `macp add` / `cli validate` saw Korean warnings. With no
language configured (the engine default, en) every message must be Hangul-free;
with `language: ko` each check must still say exactly what it said before —
the ko strings here are the pre-i18n literals, copied byte for byte.
"""

from __future__ import annotations

import re

import pytest

from todo_system import i18n
from todo_system import task_validate as tv

_HANGUL = re.compile("[가-힣]")
REPO = "https://example.invalid/r.git"

# name -> (frontmatter, body, field the WARN lands on). Each one trips exactly
# one check that used to carry a Korean literal.
CASES = {
    "keystore": ({"allowed_tools": "Read,Bash(flutter:*)"}, "android/app/x.keystore", "allowed_tools"),
    "ci": ({"acceptance_criteria": ["pytest + CI green"]}, "", "acceptance_criteria"),
    "glob_prefix": ({"touches": ["a/b/Foo*Test.kt"]}, "", "touches"),
    "glob_root": ({"touches": ["Foo*Test.kt"]}, "", "touches"),
    "touches_missing": ({"repo": REPO, "worker_mode": "auto"}, "", "touches"),
    "location": ({"location": ["a", "b"]}, "", "location"),
}

# The messages as they were before i18n (task_validate.py at ff83f5d).
KO = {
    "keystore": (
        "spec 본문이 키스토어/서명을 언급하지만 allowed_tools에 keytool이 없다. "
        "릴리즈 서명 단계에서 워커가 debug 키로 폴백하고 Verify가 blocked_on으로 "
        "되돌린다 (macp-dashboard-android-1-app 사례) — Bash(keytool:*)를 추가할 것."
    ),
    "ci": (
        "GitHub Actions/CI에 기대는 문구가 있다. Actions는 모든 프로젝트에서 "
        "쓰지 않으므로(Decisions/2026-09-11-no-github-actions-local-release-lane) "
        "Verify가 돌릴 로컬 명령으로 적을 것. 사용자가 이 프로젝트에 Actions를 "
        "명시적으로 요청했다면 `ci: actions`를 추가한다."
    ),
    "glob_prefix": (
        "'a/b/Foo*Test.kt': 파일명 컴포넌트에 와일드카드가 있어 디스패처"
        "(_static_prefix)는 정적 접두 `a/b`로 읽는다 — `a/b` 아래 전부(형제 파일 "
        "포함)와 겹쳐 직렬화된다. 디렉토리 의도면 `a/b/**`, 아니면 파일 경로를 하나씩 열거할 것."
    ),
    "glob_root": (
        "'Foo*Test.kt': 파일명 컴포넌트에 와일드카드가 있어 디스패처"
        "(_static_prefix)는 정적 접두를 빈 문자열로 읽는다 — 같은 repo의 모든 태스크와 겹쳐 "
        "직렬화된다. 리포 루트 기준 경로를 적을 것."
    ),
    "touches_missing": (
        "repo 태스크인데 touches가 없다 — 디스패처가 겹침을 판정할 수 없어"
        "(`겹침 미판정 (touches 없음)`) 같은 repo의 다른 태스크와 항상 "
        "직렬화된다. 이 태스크가 건드릴 경로 glob 리스트를 적을 것 "
        "(예: `src/feature/**`)."
    ),
    "location": (
        "must be one line of text (e.g. `location: \"서울 강남구 …, 5층\"`); "
        "calendar sync ignores list values, so the event gets no location."
    ),
}


def _run(name):
    fm, body, _ = CASES[name]
    return tv.validate_frontmatter(dict(fm), body=body)


@pytest.fixture
def no_language(monkeypatch, tmp_path):
    """Nothing configures a language: no MACP_LANGUAGE and no `.macp/config.toml`
    reachable from the vault root or cwd — the state a fresh English install is in."""
    monkeypatch.delenv("MACP_LANGUAGE", raising=False)
    monkeypatch.setenv("MACP_VAULT_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("name", sorted(CASES))
def test_default_language_messages_have_no_hangul(no_language, name):
    issues = _run(name)
    field = CASES[name][2]
    # The check really fired, with its level and field unchanged ...
    assert [(i.level, i.field) for i in issues] == [(tv.WARN, field)]
    # ... and says it in English.
    for issue in issues:
        assert not _HANGUL.search(issue.message), issue.message
        assert issue.message.strip()


def test_default_language_english_keeps_the_specifics(no_language):
    """en carries the same information: what is wrong and how to fix it."""
    msg = {name: _run(name)[0].message for name in CASES}
    assert "Bash(keytool:*)" in msg["keystore"]
    assert "`ci: actions`" in msg["ci"]
    assert "no-github-actions-local-release-lane" in msg["ci"]
    assert msg["glob_prefix"].startswith("'a/b/Foo*Test.kt': ")
    assert "`a/b`" in msg["glob_prefix"] and "`a/b/**`" in msg["glob_prefix"]
    assert "empty string" in msg["glob_root"]
    assert "`src/feature/**`" in msg["touches_missing"]
    assert "list values" in msg["location"]


@pytest.mark.parametrize("name", sorted(CASES))
def test_ko_messages_are_unchanged(monkeypatch, name):
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    issues = _run(name)
    assert [(i.level, i.field, i.message) for i in issues] == [
        (tv.WARN, CASES[name][2], KO[name])
    ]


def test_en_validate_catalogue_has_no_hangul():
    en = {k: v for k, v in i18n.MESSAGES["en"].items() if k.startswith("validate.")}
    assert en, "no validate.* keys in the en table"
    for key, text in en.items():
        assert not _HANGUL.search(text), key


def test_language_is_resolved_per_call(monkeypatch):
    """Messages are resolved when the Issue is built, not at import time."""
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    assert _run("touches_missing")[0].message == KO["touches_missing"]
    monkeypatch.setenv("MACP_LANGUAGE", "en")
    assert not _HANGUL.search(_run("touches_missing")[0].message)
    monkeypatch.setenv("MACP_LANGUAGE", "ko")
    assert _run("touches_missing")[0].message == KO["touches_missing"]
