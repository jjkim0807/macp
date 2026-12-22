#!/usr/bin/env python3
"""Synthetic vaults for looking at the dashboard.

Each case writes a small vault (task files, ledger rows, run directories, a
registry and state files) and builds its `Todo/todo.db` with the engine's own
importer, so the dashboard reads it exactly as it reads a real vault. Every
name, title and URL here is made up: nothing comes from a real vault.

    from cases import CASES, build
    info = build("usual", Path("/tmp/vault"))

`capture.py` (next to this file) serves each case and takes the screenshots;
`todo_system/tests/test_macp_dashboard_one_place.py` runs `collect_status()` on
the same vaults. Dates are relative to the moment of the build, so a case looks
the same whenever it is built.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[2]

SHOP = "https://github.com/example/shop-app.git"
NOTES = "https://github.com/example/notes-site.git"
API = "https://github.com/example/orders-api.git"
WEB = "https://github.com/example/web-front.git"

REGISTRY = """\
agents:
  - id: me
    kind: human
    projects: ["life-*", "taxes-*", "trip-*"]
    mailbox: file://Worker/agents
    notify: []
    sla: none
  - id: worker-default
    kind: ai-local
    projects: ["*"]
    mailbox: file://Worker/agents
    repo: null
    wake: claude
    concurrency: 2
    capabilities: [general]
"""


def _q(value: str) -> str:
    """A YAML double-quoted scalar."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Vault:
    """One synthetic vault under `root`."""

    def __init__(self, root: Path, now: dt.datetime | None = None):
        self.root = Path(root)
        self.now = (now or dt.datetime.now()).replace(microsecond=0)
        self.stage_records: list[str] = []   # what `pgrep -af "claude -p"` would print
        self.slots_used = 0
        self.usage_allowed = True
        self.usage_reason = ""
        for d in ("Todo/items", "Worker/agents", "Worker/assignments", "Worker/runs",
                  "Worker/_state/usage_guard", "Memory/sessions", ".macp"):
            (self.root / d).mkdir(parents=True, exist_ok=True)

    # -- time --------------------------------------------------------------
    def day(self, offset: int = 0) -> str:
        return (self.now.date() + dt.timedelta(days=offset)).isoformat()

    def ts(self, minutes_ago: float = 0) -> str:
        """A ledger timestamp: local ISO with offset, as message.now_iso() writes."""
        when = self.now - dt.timedelta(minutes=minutes_ago)
        return when.astimezone().isoformat(timespec="seconds")

    # -- task files --------------------------------------------------------
    def task(self, slug: str, title: str, *, mode: str | None = None,
             tags: tuple[str, ...] = ("todo",), status: str = "open", due: str = "-",
             not_before: str | None = None, parent: str | None = None,
             is_parent: bool = False, repo: str | None = None,
             depends_on: tuple[str, ...] = (), on_unblock: str | None = None,
             human_gate: bool = False, auto_activate: bool | None = None,
             needs_decision: bool = False, options: tuple[str, ...] = (),
             next_action: str = "", priority: int | None = None,
             auto_merge: bool | None = None, updated: int = 0) -> None:
        fm = ["---", "tags:"] + [f"  - {t}" for t in tags]
        fm += [f"status: {status}", f"due: {_q(due)}", f"updated: {self.day(-updated)}"]
        if priority is not None:
            fm.append(f"priority: {priority}")
        fm.append(f"outcome: {_q(title + ' — done')}")
        fm.append(f"next_action: {_q(next_action or 'start the first step')}")
        fm.append(f"if_then: {_q('when opened, do the first unchecked step')}")
        if mode:
            fm.append(f"worker_mode: {mode}")
        if not_before:
            fm.append(f"not_before: {_q(not_before)}")
        if parent:
            fm.append(f"parent: {_q('[[' + parent + ']]')}")
        if is_parent:
            fm.append("is_parent: true")
        if repo:
            fm.append(f"repo: {_q(repo)}")
        if auto_merge is not None:
            fm.append(f"auto_merge: {'true' if auto_merge else 'false'}")
        if depends_on:
            fm += ["depends_on:"] + [f"  - {d}" for d in depends_on]
        if on_unblock:
            fm.append(f"on_unblock: {on_unblock}")
        if human_gate:
            fm.append("human_gate: true")
        if auto_activate is not None:
            fm.append(f"auto_activate: {'true' if auto_activate else 'false'}")
        if needs_decision:
            fm.append("needs_decision: true")
        if options:
            fm += ["decision_options:"] + [f"  - {_q(o)}" for o in options]
        fm.append("---")
        body = ["", f"# {title}", "", "- [ ] first step", "- [ ] second step", "",
                "## Progress Log", "", f"- {self.day(-updated)}: created (synthetic)", ""]
        (self.root / "Todo" / "items" / f"{slug}.md").write_text(
            "\n".join(fm + body), encoding="utf-8")

    # -- ledger and runs ----------------------------------------------------
    def ledger(self, slug: str, state: str, *, minutes_ago: float = 5,
               agent: str = "worker-default", kind: str = "ai-local", note: str = "",
               refail: int = 0, repo: str | None = None, mode: str = "auto",
               **extra) -> None:
        payload = {"summary": slug, "worker_mode": mode, "branch": f"worker/{slug}",
                   "task_path": f"Todo/items/{slug}.md", "auto_merge": True}
        if repo:
            payload["repo"] = repo
        row = {"task_id": slug, "agent_id": agent, "corr_id": f"c-{slug}", "state": state,
               "kind": kind, "attempts": 1 + refail, "refail_count": refail,
               "created_ts": self.ts(minutes_ago + 30), "updated_ts": self.ts(minutes_ago),
               "last_note": note, "history": [], "payload": payload}
        row.update(extra)
        (self.root / "Worker" / "assignments" / f"{slug}.json").write_text(
            json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")

    def run(self, slug: str, *, minutes_ago: float,
            stages: tuple[tuple[str, int], ...] = (("implement", 0), ("verify", 0),
                                                   ("report", 0)),
            files: dict[str, str] | None = None) -> str:
        when = self.now - dt.timedelta(minutes=minutes_ago)
        run_id = f"{when.strftime('%Y%m%dT%H%M%S')}-{slug}"
        rd = self.root / "Worker" / "runs" / run_id
        rd.mkdir(parents=True, exist_ok=True)
        log = "".join(f"=== {name} (rc={rc}) ===\nsynthetic stage output\n"
                      for name, rc in stages)
        (rd / "run.log").write_text(log, encoding="utf-8")
        for name, text in (files or {}).items():
            (rd / name).write_text(text, encoding="utf-8")
        return run_id

    def running(self, slug: str, *, minutes_ago: float, repo: str | None = None,
                agent: str = "worker-default") -> None:
        """A worker is executing `slug` now: ledger in_progress, a run directory
        and one live stage process."""
        self.ledger(slug, "in_progress", minutes_ago=0.5, repo=repo, agent=agent,
                    note="implement stage running")
        run_id = self.run(slug, minutes_ago=minutes_ago, stages=())
        runs = self.root / "Worker" / "runs"
        self.stage_records.append(
            f"{4200 + len(self.stage_records)} claude -p implement\n- run_dir: `{runs}/{run_id}`")
        self.slots_used += 1

    def finished(self, slug: str, *, minutes_ago: float, repo: str | None = None,
                 pr: int | None = None) -> None:
        """A run that ended well: ledger done and a run directory with a report."""
        self.ledger(slug, "done", minutes_ago=minutes_ago, repo=repo, note="merged")
        report = "---\nmerged: yes\n"
        if pr:
            report += f"pr_url: https://github.com/example/demo/pull/{pr}\n"
        self.run(slug, minutes_ago=minutes_ago + 20,
                 files={"implementation_plan.md": "# plan\n",
                        "verify.md": "---\noverall_status: pass\n---\n",
                        "report.md": report + "---\n"})

    # -- state files, registry, database ------------------------------------
    def finish(self, python: str | None = None) -> None:
        (self.root / ".macp" / "config.toml").write_text(
            '# synthetic vault for dashboard screenshots\nlanguage = "ko"\n', encoding="utf-8")
        (self.root / "Worker" / "agents" / "registry.yaml").write_text(
            REGISTRY, encoding="utf-8")
        state = self.root / "Worker" / "_state"
        (state / "agent_seen.json").write_text(
            json.dumps({"worker-default": self.ts(0.3)}), encoding="utf-8")
        (state / "agent_slots.json").write_text(json.dumps(
            {"worker-default": {"max": 2, "used": self.slots_used, "ts": self.ts(0.3)}}),
            encoding="utf-8")
        (state / "runner_slots.json").write_text(json.dumps(
            {"total_used": self.slots_used, "total_max": 2,
             "per_account": {"main": {"used": self.slots_used, "max": 2}}}),
            encoding="utf-8")
        epoch = self.now.timestamp()
        decision = {"allowed": self.usage_allowed, "reason": self.usage_reason or None,
                    "windows": [
                        {"name": "session", "utilization": 41, "resets_at": epoch + 2.5 * 3600},
                        {"name": "weekly", "utilization": 63, "resets_at": epoch + 3 * 86400}]}
        if not self.usage_allowed:
            decision["blocked_until"] = epoch + 95 * 60
        (state / "usage_guard" / "latest.json").write_text(json.dumps(
            {"fetched_at": epoch - 120, "account": "main",
             "usage": {"five_hour": {"utilization": 41}, "seven_day": {"utilization": 63}},
             "decision": decision}), encoding="utf-8")
        env = dict(os.environ, MACP_VAULT_ROOT=str(self.root))
        done = subprocess.run([python or sys.executable, "-m", "todo_system.cli", "import-md"],
                              cwd=str(ENGINE_ROOT), env=env, capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"import-md failed for {self.root}: {done.stderr[-2000:]}")


# ---- cases -----------------------------------------------------------------

def _case_empty(v: Vault) -> None:
    """A vault that was just created: no tasks, no runs."""


def _case_usual(v: Vault) -> None:
    """An ordinary day: 1 decision, 2 urgent, 2 running, 5 in the queue."""
    v.task("shop-app", "가게 앱 (부모)", is_parent=True, tags=("todo", "shop-app"),
           priority=80, repo=SHOP)
    v.task("notes-site", "노트 사이트 (부모)", is_parent=True, tags=("todo", "notes-site"),
           priority=60, repo=NOTES)
    v.task("blog", "블로그 정리 (부모)", is_parent=True, status="waiting", tags=("todo", "blog"))
    v.task("blog-1-move-posts", "옛 글 옮기기", mode="manual", parent="blog")
    for slug, title in (("shop-app-1-catalog", "상품 목록 화면"),
                        ("shop-app-2-product-detail", "상품 상세 화면")):
        v.task(slug, title, mode="auto", parent="shop-app", status="done", repo=SHOP)
    v.task("notes-site-1-editor", "노트 편집기", mode="auto", parent="notes-site",
           status="done", repo=NOTES)
    v.finished("shop-app-2-product-detail", minutes_ago=190, repo=SHOP, pr=31)
    v.finished("notes-site-1-editor", minutes_ago=420, repo=NOTES, pr=12)
    # running 2
    v.task("shop-app-3-cart-api", "장바구니 API", mode="auto", parent="shop-app", repo=SHOP)
    v.task("notes-site-2-search", "노트 검색", mode="auto", parent="notes-site", repo=NOTES)
    v.running("shop-app-3-cart-api", minutes_ago=12, repo=SHOP)
    v.running("notes-site-2-search", minutes_ago=3, repo=NOTES)
    # queue 5
    v.task("shop-app-4-checkout-ui", "결제 화면", mode="auto", parent="shop-app", repo=SHOP,
           priority=70, updated=1)
    v.task("shop-app-5-receipt-email", "영수증 메일 보내기", mode="auto", parent="shop-app",
           repo=SHOP, updated=1)
    v.task("notes-site-3-tags", "노트 태그", mode="auto", parent="notes-site", repo=NOTES,
           updated=2)
    v.task("notes-site-4-export", "노트 내보내기 (PDF)", mode="auto", parent="notes-site",
           repo=NOTES, updated=2)
    v.task("report-1-weekly-draft", "주간 보고서 초안", mode="delegate", updated=3)
    # scheduled, and waiting on a prerequisite
    v.task("notes-site-5-share-link", "공유 링크", mode="auto", parent="notes-site", repo=NOTES,
           not_before=v.day(4))
    v.task("shop-app-6-order-history", "주문 내역 화면", mode="blocked", parent="shop-app",
           repo=SHOP, depends_on=("shop-app-4-checkout-ui",))
    # 1 decision
    v.task("shop-app-7-pick-payment", "결제 대행사 고르기", mode="manual", parent="shop-app",
           needs_decision=True, next_action="결제 대행사를 어디로 할까요?",
           options=("(a) 수수료가 낮은 A사", "(b) 연동이 쉬운 B사", "(c) 출시 뒤로 미루기"))
    # 2 urgent
    v.task("life-1-renew-passport", "여권 갱신 신청", tags=("todo", "private"), due=v.day(1),
           next_action="사진 파일을 준비해 온라인으로 신청한다")
    v.task("taxes-2-file-vat", "부가세 신고", tags=("todo", "private"), due=v.day(2),
           next_action="매출 자료를 내려받아 신고서를 작성한다")
    # not urgent
    v.task("life-2-dentist", "치과 예약", tags=("todo", "private"), due=v.day(12),
           next_action="다음 주 평일 오후로 예약 전화")
    v.task("life-3-flu-shot", "독감 예방접종", tags=("todo", "private"), not_before=v.day(9),
           next_action="가까운 의원에 접종 가능일 문의")
    v.task("shop-app-8-store-listing", "스토어 등록 문구 다듬기", mode="manual",
           parent="shop-app", next_action="소개 문구 초안을 읽고 고친다")
    v.task("notes-site-6-logo", "로고 시안 고르기", mode="manual", parent="notes-site",
           next_action="시안 세 개 중 하나를 고른다")


def _case_decisions(v: Vault) -> None:
    """Many decisions at once: six task-file cards, a parked run's question and
    a PR that waits for review."""
    v.task("shop-app", "가게 앱 (부모)", is_parent=True, tags=("todo", "shop-app"), repo=SHOP)
    v.task("decide-1-domain", "도메인 이름 정하기", mode="manual", needs_decision=True,
           next_action="서비스 도메인을 무엇으로 할까요?",
           options=("(a) shop.example", "(b) store.example", "(c) 기존 주소 유지"))
    v.task("decide-2-pricing", "요금제 구성", mode="manual", parent="shop-app",
           needs_decision=True, next_action="요금제를 어떻게 나눌까요?",
           options=("(a) 무료 + 유료 한 가지 — 가장 단순하고 설명이 쉽다",
                    "(b) 무료 + 유료 두 가지 — 큰 고객을 따로 받을 수 있지만 표가 복잡해진다",
                    "(c) 유료만 — 첫 달 무료 체험을 주고 그 뒤 과금",
                    "(d) 출시 후 사용량을 보고 다시 정한다"))
    v.task("decide-3-launch-date", "출시일", mode="manual", parent="shop-app",
           needs_decision=True, next_action="출시일을 언제로 잡을까요?",
           options=("(a) 이번 달 말", "(b) 다음 달 둘째 주"))
    v.task("decide-4-analytics", "분석 도구", tags=("todo", "decision"),
           next_action="방문 분석 도구로 무엇을 쓸지 한 줄로 적어 주세요")
    v.task("decide-5-refund-policy", "환불 정책", mode="manual", parent="shop-app",
           needs_decision=True, next_action="환불 기간을 며칠로 할까요?",
           options=("(a) 7일", "(b) 14일", "(c) 30일"))
    v.task("decide-6-support-hours", "문의 응대 시간", mode="manual", needs_decision=True,
           next_action="문의 응대 시간을 어떻게 둘까요?",
           options=("(a) 평일 10–18시", "(b) 평일 9–21시", "(c) 매일 10–18시",
                    "(d) 메일만 받고 하루 안에 답", "(e) 자동 응답만", "(f) 나중에 정함"))
    # a parked run that asks an irreversible question
    v.task("shop-app-9-publish-page", "소개 페이지 공개", mode="auto", parent="shop-app",
           repo=SHOP)
    question = {"question": "만든 소개 페이지를 지금 공개로 바꿀까요?",
                "background": ["페이지는 다 만들었고, 공개하면 검색에 잡혀요."],
                "options": [{"label": "지금 공개", "consequence": "바로 누구나 볼 수 있어요."},
                            {"label": "비공개로 두기", "consequence": "링크를 아는 사람만 봐요."}],
                "recommended": 2, "reason": "공개는 되돌려도 이미 퍼진 건 못 거둬요.",
                "gate": "public"}
    v.ledger("shop-app-9-publish-page", "awaiting_human", minutes_ago=40, repo=SHOP,
             note="blocked: needs a publish decision", blocked_on="publish visibility not decided",
             decision=question, last_alert_kind="blocked")
    v.run("shop-app-9-publish-page", minutes_ago=55,
          files={"verify.md": "---\noverall_status: pass\n---\n"})
    # a PR that waits for a person to merge it
    v.task("shop-app-10-coupon", "쿠폰 코드 입력", mode="auto", parent="shop-app", repo=SHOP,
           auto_merge=False)
    v.ledger("shop-app-10-coupon", "awaiting_human", minutes_ago=75, repo=SHOP,
             note="PR opened — merge withheld for human review", last_alert_kind="review-pr")
    v.run("shop-app-10-coupon", minutes_ago=95,
          files={"verify.md": "---\noverall_status: pass\n---\n",
                 "report.md": "---\npr_url: https://github.com/example/shop-app/pull/44\n"
                              "merged: no\n---\n"})
    v.task("life-1-renew-passport", "여권 갱신 신청", tags=("todo", "private"), due=v.day(0),
           next_action="사진 파일을 준비해 온라인으로 신청한다")
    v.task("taxes-2-file-vat", "부가세 신고", tags=("todo", "private"), due=v.day(2),
           next_action="매출 자료를 내려받아 신고서를 작성한다")
    v.task("shop-app-3-cart-api", "장바구니 API", mode="auto", parent="shop-app", repo=SHOP)
    v.running("shop-app-3-cart-api", minutes_ago=25, repo=SHOP)
    v.task("shop-app-4-checkout-ui", "결제 화면", mode="auto", parent="shop-app", repo=SHOP)
    v.task("report-1-weekly-draft", "주간 보고서 초안", mode="delegate")


def _case_blocked_mix(v: Vault) -> None:
    """Blocked and prerequisite-waiting tasks of both owners, mixed: the case
    that used to show one task in two (or three) lists."""
    v.task("orders-api", "주문 API (부모)", is_parent=True, tags=("todo", "orders-api"),
           repo=API)
    v.task("orders-api-1-schema", "주문 스키마", mode="auto", parent="orders-api",
           status="done", repo=API)
    v.task("orders-api-2-auth", "인증", mode="auto", parent="orders-api", repo=API)
    # a chain the worker carries on by itself
    v.task("orders-api-3-sessions", "세션 저장", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-2-auth",))
    v.task("orders-api-4-rate-limit", "요청 한도", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-3-sessions",), on_unblock="auto")
    v.task("orders-api-5-docs", "API 문서", mode="blocked", parent="orders-api", repo=API,
           depends_on=("orders-api-4-rate-limit",), on_unblock="delegate")
    # the same shape, but a person takes it when the chain completes
    v.task("orders-api-6-prod-cutover", "운영 전환", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-5-docs",), on_unblock="manual",
           next_action="전환 점검표를 보고 직접 전환한다")
    v.task("orders-api-7-billing-switch", "결제 연동 켜기", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-2-auth",), human_gate=True,
           next_action="실결제 키를 넣고 켠다")
    v.task("orders-api-8-pick-db", "DB 고르기", mode="blocked", parent="orders-api", repo=API,
           depends_on=("orders-api-2-auth",), needs_decision=True,
           next_action="운영 DB를 무엇으로 할까요?", options=("(a) 관리형", "(b) 직접 운영"))
    # blocked by hand, no prerequisite
    v.task("trip-1-book-hotel", "숙소 예약", mode="blocked", tags=("todo", "private"),
           next_action="일정이 정해지면 예약한다")
    # a person's task with an open prerequisite, and one whose prerequisite just closed
    v.task("life-4-pick-photos", "앨범 사진 고르기", tags=("todo", "private"), due=v.day(8),
           next_action="폴더에서 서른 장을 고른다")
    v.task("life-5-print-photos", "앨범 인쇄 주문", tags=("todo", "private"),
           depends_on=("life-4-pick-photos",), next_action="고른 사진으로 주문한다")
    v.task("life-6-measure-wall", "벽 치수 재기", tags=("todo", "private"), status="done",
           updated=1)
    v.task("life-7-order-shelf", "선반 주문", tags=("todo", "private"),
           depends_on=("life-6-measure-wall",), next_action="잰 치수로 선반을 주문한다")
    # start date ahead, both owners
    v.task("orders-api-9-load-test", "부하 시험", mode="auto", parent="orders-api", repo=API,
           not_before=v.day(3))
    v.task("life-8-renew-lease", "임대 계약 갱신", tags=("todo", "private"),
           not_before=v.day(7), next_action="갱신 조건을 확인한다")
    v.task("orders-api-10-cleanup", "임시 테이블 정리", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-9-load-test",), not_before=v.day(2))
    # parked by a run, then blocked on a fix task
    v.task("orders-api-11-migrate", "데이터 옮기기", mode="blocked", parent="orders-api",
           repo=API, depends_on=("orders-api-2-auth",))
    v.ledger("orders-api-11-migrate", "awaiting_human", minutes_ago=300, repo=API,
             note="verify: migration needs the new auth tables", mode="blocked",
             blocked_on="orders-api-2-auth has not landed")
    v.run("orders-api-11-migrate", minutes_ago=320, stages=(("implement", 0), ("verify", 1)))
    v.task("report-1-weekly-draft", "주간 보고서 초안", mode="delegate")


def _case_failed_parked(v: Vault) -> None:
    """Failed runs and tasks that wait for a person."""
    v.task("web-front", "웹 프런트 (부모)", is_parent=True, tags=("todo", "web-front"),
           repo=WEB)
    v.task("web-front-1-layout", "기본 레이아웃", mode="auto", parent="web-front",
           status="done", repo=WEB)
    # failed, the orchestrator retries after a cooldown
    v.task("web-front-2-image-upload", "이미지 올리기", mode="auto", parent="web-front",
           repo=WEB)
    v.ledger("web-front-2-image-upload", "failed", minutes_ago=4, repo=WEB, refail=1,
             note="verify: 2 tests failed (upload size limit)")
    v.run("web-front-2-image-upload", minutes_ago=30,
          stages=(("implement", 0), ("verify", 1)),
          files={"verify.md": "---\noverall_status: fail\n---\n"})
    # failed on a usage limit
    v.task("web-front-3-thumbnail", "썸네일 만들기", mode="auto", parent="web-front",
           repo=WEB)
    v.ledger("web-front-3-thumbnail", "failed", minutes_ago=9, repo=WEB,
             note="usage limit reached", capacity_limited=True, capacity_retry_count=1)
    # failed, then taken over by hand
    v.task("web-front-4-legacy-fix", "옛 브라우저 깨짐 고치기", mode="manual",
           parent="web-front", repo=WEB, next_action="직접 재현해 본다")
    v.ledger("web-front-4-legacy-fix", "failed", minutes_ago=130, repo=WEB, refail=3,
             note="implement: could not reproduce", mode="manual")
    # not a failure: the run never started because a sibling held the checkout
    v.task("web-front-5-footer", "바닥글", mode="auto", parent="web-front", repo=WEB)
    v.ledger("web-front-5-footer", "failed", minutes_ago=2, repo=WEB,
             note="checkout busy", checkout_busy=True)
    # waiting for a person: a PR to merge
    v.task("web-front-6-login-form", "로그인 폼", mode="auto", parent="web-front", repo=WEB,
           auto_merge=False)
    v.ledger("web-front-6-login-form", "awaiting_human", minutes_ago=50, repo=WEB,
             note="PR opened — merge withheld for human review", last_alert_kind="review-pr")
    v.run("web-front-6-login-form", minutes_ago=70,
          files={"verify.md": "---\noverall_status: pass\n---\n",
                 "report.md": "---\npr_url: https://github.com/example/web-front/pull/18\n"
                              "merged: no\n---\n"})
    # waiting for a person: two stage time-outs in a row
    v.task("web-front-7-big-refactor", "상태 관리 갈아엎기", mode="auto", parent="web-front",
           repo=WEB)
    v.ledger("web-front-7-big-refactor", "awaiting_human", minutes_ago=200, repo=WEB,
             note="implement timed out twice", timeout_streak=2, timed_out=True,
             last_alert_kind="timeout-park")
    # waiting for a person: the run asked an irreversible question
    v.task("web-front-8-delete-old-assets", "옛 이미지 지우기", mode="auto",
           parent="web-front", repo=WEB)
    question = {"question": "옛 이미지 폴더를 지금 지울까요?",
                "background": ["새 이미지로 모두 바꿨고, 옛 폴더는 1.2GB예요."],
                "options": [{"label": "지금 지우기", "consequence": "되살릴 수 없어요."},
                            {"label": "한 달 뒤 지우기", "consequence": "그동안 용량을 차지해요."}],
                "recommended": 2, "reason": "지운 파일은 되살릴 수 없어요.", "gate": "delete"}
    v.ledger("web-front-8-delete-old-assets", "awaiting_human", minutes_ago=15, repo=WEB,
             note="blocked: delete needs a decision", blocked_on="old assets deletion not decided",
             decision=question, last_alert_kind="blocked")
    v.run("web-front-8-delete-old-assets", minutes_ago=35,
          files={"verify.md": "---\noverall_status: pass\n---\n"})
    v.task("web-front-9-dark-mode", "다크 모드", mode="auto", parent="web-front", repo=WEB)
    v.running("web-front-9-dark-mode", minutes_ago=18, repo=WEB)
    v.task("web-front-10-search-box", "검색 상자", mode="auto", parent="web-front", repo=WEB)
    v.task("report-1-weekly-draft", "주간 보고서 초안", mode="delegate")
    v.task("life-1-renew-passport", "여권 갱신 신청", tags=("todo", "private"), due=v.day(1),
           next_action="사진 파일을 준비해 온라인으로 신청한다")


def _case_mobile(v: Vault) -> None:
    """The ordinary day plus long titles, long options and crowded rows: what a
    390 px wide screen has to wrap."""
    _case_usual(v)
    v.task("shop-app-11-accessibility-audit",
           "접근성 점검: 모든 화면의 대비·글자 크기·터치 영역을 표로 정리하고 고칠 것 고르기",
           mode="manual", parent="shop-app", due=v.day(3), needs_decision=True,
           next_action="접근성 점검에서 나온 열두 건 가운데 이번 출시 전에 무엇까지 고칠까요?",
           options=("(a) 대비·글자 크기만 먼저 고친다 — 사흘쯤 걸리고 출시일은 그대로다",
                    "(b) 열두 건을 모두 고친다 — 두 주가 걸려 출시가 그만큼 늦어진다",
                    "(c) 출시 뒤 첫 업데이트로 미룬다"))
    v.task("life-9-long-errand",
           "이사 준비: 인터넷 이전 신청하고 관리사무소에 엘리베이터 사용 예약하기",
           tags=("todo", "private"), due=v.day(0),
           next_action="통신사 고객센터에 이전 날짜를 말하고 관리사무소에 사용 시간을 예약한다")
    v.task("notes-site-7-very-long-title-for-wrapping-check",
           "노트 가져오기: 다른 서비스에서 내보낸 파일(마크다운·HTML·일반 텍스트)을 한꺼번에 읽어 오기",
           mode="auto", parent="notes-site", repo=NOTES)
    v.task("shop-app-12-refund-flow", "환불 흐름", mode="auto", parent="shop-app", repo=SHOP)
    v.ledger("shop-app-12-refund-flow", "failed", minutes_ago=6, repo=SHOP, refail=2,
             note="verify: refund amount rounding differs from the expected value in 3 cases")
    v.run("shop-app-12-refund-flow", minutes_ago=40,
          stages=(("implement", 0), ("verify", 1)),
          files={"verify.md": "---\noverall_status: fail\n---\n"})
    v.task("shop-app-13-receipt-pdf", "영수증 PDF", mode="auto", parent="shop-app", repo=SHOP,
           auto_merge=False)
    v.ledger("shop-app-13-receipt-pdf", "awaiting_human", minutes_ago=22, repo=SHOP,
             note="PR opened — merge withheld for human review", last_alert_kind="review-pr")
    v.run("shop-app-13-receipt-pdf", minutes_ago=45,
          files={"verify.md": "---\noverall_status: pass\n---\n",
                 "report.md": "---\npr_url: https://github.com/example/shop-app/pull/52\n"
                              "merged: no\n---\n"})
    v.task("life-10-wait-for-quote", "이삿짐 견적 비교", tags=("todo", "private"),
           depends_on=("life-9-long-errand",), due=v.day(5),
           next_action="견적 세 곳을 받아 비교한다")


def _case_detail(v: Vault) -> None:
    """The detail screens (DETAIL_REFS): a card asking for reports to be read, a
    decision, a finished worker task with its run, a task without a summary, and a
    person's task that still waits for a worker's."""
    _case_usual(v)
    notes = v.root / "Notes" / "weekly"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "cost.md").write_text(
        "# 비용 점검 — 이번 주\n\n## 한눈에\n\n- **결과**: 이번 주에 24,000원을 썼습니다. "
        "지난주보다 4분의 1쯤 줄었습니다.\n- **내가 할 일**: 없음\n\n## 출처별\n\n"
        "| 출처 | 이번 주 | 지난주 | 까닭 |\n|---|---|---|---|\n"
        "| 서버 | 18,000원 | 18,000원 | 늘 켜 둠 |\n| 그림 만들기 | **800원** | 8,300원 | 한 번에 끝난 일 |\n",
        encoding="utf-8")
    (notes / "security.md").write_text(
        "# 보안 점검 — 이번 주\n\n## TL;DR\n\n- Critical 0 · High 0, `L22` 하나 신규\n",
        encoding="utf-8")
    v.task("weekly-read", "이번 주 점검 보고서 읽기", mode="manual", due=v.day(1),
           next_action="아래 두 보고서의 요약을 읽는다")
    item = v.root / "Todo" / "items" / "weekly-read.md"
    head, _, _ = item.read_text(encoding="utf-8").partition("\n# ")
    item.write_text(head + "\n# 이번 주 점검 보고서 읽기\n\n## 한눈에\n\n"
                    "- 일요일에 돈 점검 두 건의 결과를 확인하는 할 일입니다.\n"
                    "- 궁금한 것이 없으면 읽고 닫으면 됩니다.\n\n## 할 일\n\n- [ ] 요약 두 개 읽기\n"
                    "  - [x] 비용\n\n## Progress Log\n\n"
                    f"- {v.day(-2)}: 비용 점검 결과 — [[Notes/weekly/cost]]\n"
                    f"- {v.day(-2)}: 보안 점검 결과 — [[Notes/weekly/security]]\n"
                    f"- {v.day(-1)}: 지난 블록이 끝나 자동 재배치 (2번째) (calendar sync)\n",
                    encoding="utf-8")
    v.task("quiz-game-2-beta", "퀴즈 게임 새 베타 내기", mode="auto", repo=SHOP)
    v.task("quiz-game-3-play", "퀴즈 게임 새 베타 해 보기", mode="blocked", on_unblock="manual",
           depends_on=("quiz-game-2-beta",), next_action="베타를 내고 답을 받는다")
    item = v.root / "Todo" / "items" / "quiz-game-3-play.md"
    head, _, _ = item.read_text(encoding="utf-8").partition("\n# ")
    item.write_text(head + "\n# 퀴즈 게임 새 베타 해 보기\n\n## 한눈에\n\n"
                    "- **무엇**: 새 문제 묶음이 재미있는지 직접 해 보고 정합니다.\n"
                    "- **내가 할 일**: 폰에서 한 판 하고 두 가지에 답합니다.\n"
                    "  - 문제가 너무 쉬웠나\n  - 또 하고 싶나\n", encoding="utf-8")
    v.task("shop-app-20-search", "상품 검색이 오타도 찾아 주기", mode="auto", status="done", repo=SHOP)
    v.ledger("shop-app-20-search", "done", minutes_ago=30, repo=SHOP)
    v.run("shop-app-20-search", minutes_ago=50,
          files={"verify.md": "---\noverall_status: pass\n---\n# 검사\n\n- [x] 전체 테스트 통과\n",
                 "report.md": "---\noverall_status: pass\n---\n# 보고\n\n## 한눈에\n\n"
                              "- **결과**: 상품 이름을 한두 글자 틀리게 써도 검색됩니다.\n"
                              "- **내가 할 일**: 없음\n\n## 변경 파일\n\n- `search.py` — 비교 방식\n"})


# What capture.py opens for a case, as the page's own refs. "run:<slug>" stands
# for that task's newest run.
DETAIL_REFS = {"detail": ("task:weekly-read", "doc:weekly-read|Notes/weekly/cost.md",
                          "task:shop-app-20-search", "run:shop-app-20-search",
                          "task:shop-app-7-pick-payment", "task:quiz-game-3-play")}

CASES = {
    "empty": _case_empty,
    "usual": _case_usual,
    "decisions": _case_decisions,
    "blocked-mix": _case_blocked_mix,
    "failed-parked": _case_failed_parked,
    "mobile": _case_mobile,
    "detail": _case_detail,
}


def build(name: str, root: Path, *, now: dt.datetime | None = None,
          python: str | None = None) -> dict:
    """Write case `name` under `root` (created if missing) and build its todo.db.

    Returns `{"case", "vault", "description", "stage_records"}`; `stage_records`
    are the lines a `pgrep -af "claude -p"` would print for the case's running
    stages (capture.py feeds them to the dashboard through a stand-in pgrep)."""
    fn = CASES[name]
    vault = Vault(Path(root), now)
    fn(vault)
    vault.finish(python)
    return {"case": name, "vault": str(vault.root),
            "description": " ".join((fn.__doc__ or "").split()),
            "stage_records": list(vault.stage_records)}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in CASES:
        raise SystemExit(f"usage: cases.py <{'|'.join(CASES)}> <empty directory>")
    print(json.dumps(build(sys.argv[1], Path(sys.argv[2])), ensure_ascii=False, indent=2))
