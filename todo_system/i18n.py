"""Engine log/CLI, alert and dashboard text in the configured UI language (``paths.ui_language()``).

``t(key, **fmt)`` is the one entry point for messages — log/CLI lines and the
Slack alert texts alike; the dashboard page's fragments live
in :data:`DASHBOARD` (see :func:`dashboard_phrases`). Scope is human-facing text
only — strings a parser reads back (stage-artifact headings, the ``없음``
sentinel, alert event keys, ledger ``last_note`` texts) stay out of these
tables. Callers resolve a message when they compose it, never at import, so a
long-lived daemon follows a language change.

There is no ko fallback: a key missing from the active language comes back as
the key itself, so a gap shows up instead of silently printing Korean.
``tests/test_i18n.py`` checks that both languages carry the same keys and
placeholders.

Stdlib-only and never raises, like ``paths``: bare-``python3`` daemons import it.
"""

from __future__ import annotations

from . import paths

MESSAGES: dict[str, dict[str, str]] = {
    "ko": {
        "hold.cap": "상한 도달 — repo당 동시 실행 최대 {cap}개",
        "hold.no_touches": "겹침 미판정 (touches 없음)",
        "hold.depends_on": "depends_on 직렬",
        "hold.overlap": "겹침 있음",
        "hold.serial": "직렬 대기",
        "hold.other_task": "다른 태스크",
        "hold.note": "대기 — 같은 체크아웃({label})에서 {other} 실행 중; 사유: {reason}",
        "resume.refused": "resume 예약 거부: {error}",
        "resume.reserved": "resume 예약: {path}",
        "resume.ancestry_sha": "{sha}가 HEAD의 조상",
        "resume.ancestry_none": "커밋 조건 없음",
        "resume.condition": "  조건: 라이브 체크아웃 HEAD가 main + {ancestry} + state가 awaiting_human/failed",
        "resume.expiry": "  만료: {hours}h 뒤 (만료되면 예약만 지워지고 경보 1회)",
        "resume.next_tick": "  다음 오케스트레이터 틱이 조건을 판정합니다 — assignment json은 건드리지 마세요.",
        # resume.schedule() refusals (orchestrator/resume.py ResumeError)
        "resume.err.empty_slug": "slug가 비어 있습니다",
        "resume.err.no_task": "태스크 파일이 없습니다: {path} — slug 오타인지 확인하세요",
        "resume.err.no_assignment": (
            "assignment가 없습니다: {path} — 아직 디스패치되지 않은 태스크는 "
            "재개할 것이 없습니다(worker_mode를 auto로 두면 그냥 큐에 들어갑니다)"),
        "resume.err.expire_hours": "--expire-hours는 0보다 커야 합니다: {hours}",
        # `cli session-end` summary (session_end._format_summary)
        "session_end.title": "=== 세션 마무리 (CLAUDE.md §10) ===",
        "session_end.counts": "무시 {ignored} / 커밋 {committed} / 처리할 것 {must}",
        "session_end.committed": "커밋됨(저널): {files}",
        "session_end.must_head": (
            "처리할 것 (반드시 커밋 — 안 하면 워커 worktree·원격에 안 보이고, "
            "원격이 같은 파일을 바꾸면 pull 보류·push 막힘):"),
        "session_end.must_none": "처리할 것: 없음 (must_commit 잔여 없음).",
        "session_end.sync_none": "동기화: origin/main 원격추적 ref 없음 — 상태 미확인.",
        "session_end.sync": (
            "동기화: behind {behind} / ahead {ahead} "
            "— ahead>0은 정상(todo-sync 데몬이 push). 수동 push 불필요."),
        "session_end.daemons_unavailable": "데몬: launchctl 사용 불가 — 생존 확인 생략.",
        "session_end.daemons_none": "데몬: secondbrain 항목 없음 — 로드되지 않음(주의).",
        "session_end.daemons": "데몬: {daemons}",
        "session_end.not_running": "미실행",
        "session_end.not_running_hint": (
            "  ↳ '미실행'은 주기 작업(brief/health 등)이면 정상. "
            "todo-sync·runner가 미실행이면 사람이 확인(재시작 금지 — auto-kickstart)."),
        "dash.state.paused": "일시정지(PAUSED) — 새 작업 디스패치 중단",
        "dash.state.hold": "usage guard HOLD — 사용량 한도로 대기",
        "dash.state.budget": "일일 실행 예산 도달 ({runs_today}/{budget}) — 리셋까지 대기",
        "dash.state.running": "워커 실행 중 — claude 스테이지 {n}개",
        "dash.state.post_run_one": "{label} 후처리 중{tail}",
        "dash.state.post_run_many": "{n}건 후처리 중 ({labels})",
        "dash.state.contended_part": "{label} {n}건",
        "dash.state.contended": "직렬 대기 — {parts}가 한 체크아웃을 공유 (repo당 최대 {cap}개)",
        "dash.state.next_tick": "다음 틱에 디스패치 예정 ({n}건 대기)",
        "dash.state.no_work": "디스패치 가능한 태스크 없음",
        "dash.waiting.assigned": "`{agent}`에 배정됨 — 곧 시작",
        "dash.human.parked": "검토/승인 대기",
        # detail screens (detail_view.py)
        "dash.view.you": "내가 할 일",
        "dash.view.working": "워커가 하는 중",
        "dash.view.queued": "워커 차례를 기다리는 중",
        "dash.view.waiting_deps": "다른 일이 끝나기를 기다리는 중",
        "dash.view.later": "{day}부터 시작",
        "dash.view.failed": "실패 — 다시 시도할 예정",
        "dash.view.done": "끝난 일",
        "dash.view.cancelled": "취소한 일",
        "dash.view.background": "배경",
        "dash.view.steps": "할 일 목록",
        "dash.view.todo_after": "준비가 끝나면 할 일",
        "dash.view.todo_later": "때가 되면 할 일",
        "dash.view.due": "마감",
        "dash.view.scheduled": "예정 시간",
        "dash.view.close": "다 했어요 — 닫기",
        "dash.view.close_hint": "이 할 일을 완료로 바꿉니다. 다른 것은 실행하지 않습니다.",
        "dash.view.stage.implement": "만들기",
        "dash.view.stage.verify": "검사",
        "dash.view.stage.report": "마무리",
        "dash.view.stage.quick": "한 번에 처리",
        "dash.view.stage.delegate": "조사·정리",
        "dash.view.stage.discover": "할 일 찾기",
        "dash.view.stage.research": "조사",
        "dash.view.stage.plan": "계획",
        "dash.view.file.report": "최종 보고",
        "dash.view.file.verify": "검사 결과",
        "dash.view.file.implementation_plan": "작업 계획",
        "dash.view.file.quick": "처리 기록",
        "dash.view.file.delegate": "처리 기록",
        "dash.view.file.requirements": "요구 사항",
        "dash.view.file.related": "참고한 지난 기록",
        "dash.sms.apply": "SMS 릴레이 앱에 설정 적용",
        "dash.sms.title": "SMS 릴레이 설정",
        # sms ingest-rejection alert (sms.py) + ff-only pull failures + vault push stall (worker.py)
        "sms.alert.msg": "📵 SMS 릴레이 수신 거부 (HTTP {code}): {hint} · 같은 종류 6시간 1회",
        "sms.alert.auth": "SMS 토큰 불일치·누락 — 폰이면 /sms-setup 재적용(외부 스캔일 수도 있음)",
        "sms.alert.bad_payload": "잘못된 payload — 릴레이 앱 버전·전송 형식 확인",
        "sms.alert.too_large": "본문 크기 초과 — 릴레이 앱 배치 크기 확인",
        "sms.alert.default": "수신 실패 — 대시보드 저널 확인",
        "pull.ff_only_failed": "ff-only pull 실패 (로컬 커밋?)",
        "alert.vault_push_stall": (
            "🤖⚠️ macp 볼트 push 정지: {stalled_min}분째 원격에 못 올림 "
            "(로컬 앞섬 {ahead} · 원격 앞섬 {behind}) — 볼트 체크아웃 수동 확인 필요"),
        "alert.vault_push_stall_tail": "원인: {reason}",
        # beta build that ran out of time twice in a row (orchestrator/beta_publish.py)
        "alert.beta_build_timeout": (
            "⏳ 컴퓨터가 바빠 {repo} 베타 빌드가 두 번 이어서 끝나지 못했어요 — "
            "{hours}시간 안에 다시 시도합니다"),
        # daily digest + route() merge suffix (notify_format)
        "digest.headline_fyi": "📮 macp 알림 요약 {n}건 — 조치 불필요",
        "digest.empty_entry": "(빈 항목)",
        "digest.merged": "외 {n}건 합침",
        # human inbox nudges (orchestrator/human.py)
        "human.head.assign": "🙋 새 할당이 도착했어요",
        "human.head.query": "❓ 확인이 필요한 질문이 있어요",
        "human.head.cancel": "🚫 할당이 취소됐어요",
        "human.head.wake": "🔔 확인 요청 알림이에요",
        "human.head.ping": "📡 핑",
        "human.head.other": "✉️ 메시지가 도착했어요",
        "human.headline": "{head} — 확인해주세요",
        # orchestrator alerts (Orchestrator._notify_* and reconcile_merged)
        "alert.reason": "사유: {reason}",
        "alert.account_switch": (
            "🔁 Claude 계정 전환 {frm} → {to} ({reason}) — "
            "다음 틱부터 새 계정으로 재디스패치됩니다"),
        "alert.account_paused": (
            "⏸ 모든 Claude 계정 사용 불가 ({frm}: {reason}) — 디스패치 PAUSED. "
            "윈도 리셋·재로그인·macp account use 중 하나로 자동 해제"),
        "alert.review_blocked": (
            "⛔ 파이프라인이 선행 조건 미충족으로 멈췄어요 — "
            "조건을 갖추거나 이 태스크를 접을지 판단해주세요"),
        "alert.review_pr": "✅ 파이프라인 완료 · PR 열림(미머지) — 리뷰 후 머지해주세요",
        "alert.vault_conflict_human": (
            "⚠️ 볼트 PR 충돌이 자동 재시도로 풀리지 않았어요 — 대시보드 카드에서 푸는 방향을 정해 주세요"),
        "alert.review_result_no_pr": (
            "✅ 정상 완료 · 머지할 PR 없음(0-commit) — 결과 확인 후 태스크를 닫아주세요"),
        "alert.review_failure": "❌ PR 없음 · 머지할 것이 없어요 — 실패 원인 확인이 필요합니다",
        "alert.result": "결과: {hint}",
        "alert.no_pr_hint": "Worker/runs/ 아래 {task} 최신 run",
        "alert.no_pr_hint_art": "Worker/runs/ 아래 {task} 최신 run 의 {art}",
        "alert.orphaned": (
            "🧨 이전 시도의 미푸시 커밋 {count}개가 되감겼어요 — "
            "되살릴지 무시할지 판단해주세요"),
        "alert.poison": (
            "🚧 {n}회 재실패로 자동 재시도를 멈췄어요 — "
            "원인 확인 후 수동 처리가 필요합니다"),
        "alert.recent_reason": "최근 사유: {note}",
        "alert.close_failed": (
            "🔒 {slug} 닫기 실패(mark_done=False) — md 없음 또는 CAS 재시도 소진; "
            "원장과 md가 어긋났을 수 있어 확인이 필요합니다"),
        "alert.timeout_park": (
            "⏱️ {n}회 연속 stage timeout으로 대기 전환 — "
            "더 잘게 쪼개거나 long_job으로 돌릴지 판단이 필요합니다"),
        "alert.timeout_checkpointed": "작업은 origin worker 브랜치에 checkpoint됨(유실 아님)",
        "alert.propagate": (
            "🔗 상류 '{proj}' 변경으로 하류 통합검증 {n}개를 만들었어요 — "
            "검증 결과를 확인해주세요"),
        "alert.parent_complete": (
            "🧭 하위 작업이 모두 끝난 상위 태스크 {n}건이 아직 open이에요 — "
            "닫을지 후속 작업을 추가할지 확인해주세요"),
        "alert.human_ready": (
            "🙋 사람이 할 차례가 됐어요 — 기다리던 선행 작업이 모두 끝났습니다"),
        "alert.human_ready_dep": "마지막 선행: {dep}",
        "alert.human_ready_next": "다음 행동: {next_action}",
        "alert.human_ready_ifthen": "If-Then: {if_then}",
        "alert.closed_unmerged": (
            "⚠️ delegate PR이 머지 없이 닫혔어요 — "
            "다시 열지·재작업할지·접을지 판단해주세요"),
        # orchestrator trace view (orchestrator/trace.py render())
        "trace.title": "# 🔎 trace — `{slug}`",
        "trace.summary": "> 런 {n}개 · runs_dir `{runs_dir}` · 읽기 전용 (상태를 바꾸지 않음)",
        "trace.latest.heading": "## 최신 런",
        "trace.latest.no_runs": "- 런 없음 (`*-{slug}` 디렉터리가 하나도 없음)",
        "trace.latest.position": "- 런 {n}개 중 마지막 ({n}/{n})",
        "trace.latest.none": "(없음)",
        "trace.latest.provenance_heading": (
            "### 산출물 출처 (판정 근거는 stages.json이 아니라 파일 자체의 스탬프)"),
        "trace.origin.own": "이번 런",
        "trace.origin.missing": "없음",
        "trace.origin.inherited": "- `{name}` ({stage}) — **상속본** ← `{detail}`",
        "trace.origin.foreign_author": (
            "- `{name}` ({stage}) — ⚠ **출처 불명**: 파일의 run_id는 `{detail}` "
            "(스탬프 도입 이전의 상속본이거나 잘못 쓰인 run_id)"),
        "trace.origin.presumed_own": (
            "- `{name}` ({stage}) — 출처 표시 없음: **이번 런 생성으로 추정** "
            "(상속이면 스탬프가 남으므로 — 단 스탬프 도입 이전 런이면 확증 불가)"),
        "trace.verify.heading": (
            "## verify 판정 (⚠ verify는 상속되지 않음 — 판정은 그 런의 디렉터리에만 남는다)"),
        "trace.verify.no_verdict": "판정 없음",
        "trace.verify.stale": " — ⚠ 이 판정은 이후 {after}번의 런 **이전** 상태",
        "trace.verify.latest": " — 최신 런의 판정",
        "trace.verify.line": "- 런 {i}/{n} `{run}`: **{verdict}**{stale}",
        "trace.verify.none": (
            "- verify.md 를 남긴 런이 하나도 없음 (런 {n}개 전부) "
            "— 이 태스크는 아직 검증된 적이 없다"),
        "trace.ledger.heading": "## 원장 (assignment ledger)",
        "trace.ledger.not_injected": "- 원장 조회 안 함 (ledger 미주입)",
        "trace.ledger.no_assignment": "- `{slug}` 에 대한 assignment 없음 (미할당이거나 이미 정리됨)",
        "trace.ledger.stored": " (원장 저장값: {state} — 실패 아님, 자동 재시도)",
        "trace.ledger.parked": (
            "- ⛔ 원장이 **파킹** 상태 — todo.db/`load_dispatchable`가 이 태스크를 "
            "후보로 올려도 `dispatch()`가 라우팅 전에 즉시 None을 반환한다"),
        "trace.ledger.merged_exit": (
            "  - 종결: PR은 이미 머지됨 — 남은 사람 단계를 마친 뒤 태스크 md를 "
            "`status: done`으로 닫으면 다음 틱에 `reconcile_merged()`가 "
            "\"todo already closed\" 경로로 자동 종결한다 — 재큐 불필요 "
            "(원장 수기 편집도 불필요)"),
        "trace.ledger.unpark": (
            "  - 해제: 블로커를 해소하고 태스크 md 수정을 커밋한 뒤 "
            "`python -m todo_system.cli resume <slug> --after-commit <sha>`로 재개를 "
            "예약하면 다음 틱에 `reconcile_resumes()`가 재큐한다 — 원장 수기 편집 불필요"),
        "trace.ledger.long_job": "- long_job 실행 중",
        "trace.ledger.checkout_busy": "- 체크아웃 대기 (다른 런이 같은 체크아웃 사용 중 — 끝나면 자동 재시도)",
        "trace.ledger.heavy_routed": (
            "- 무거운 태스크로 원격 `{agent}`에 보냄 — 응답이 없거나 오프라인이면 "
            "`{fallback}`로 되돌림"),
        "trace.ledger.rerouted_from": (
            "- 되돌림: `{agent}`에서 옮겨 옴 (사유 {reason}, {ts}) — 실패가 아니라 "
            "refail_count는 그대로"),
        "trace.ledger.run_dir": "- 원장이 가리키는 run_dir: `{run_dir}`",
        "trace.branch.heading": "## 브랜치 · PR",
        "trace.branch.origin_unknown": "- origin에 존재: unknown (git 조회 실패 — 실패가 아님)",
        "trace.branch.origin_yes": "- origin에 존재: 예",
        "trace.branch.origin_no": "- origin에 존재: 아니오 (미push, 또는 머지 후 삭제됨)",
        "trace.branch.pr_merged": "- PR: 머지됨",
        "trace.branch.pr_open": "- PR: 존재하지만 아직 머지 안 됨 (open/closed)",
        "trace.branch.pr_unknown": "- PR: unknown (gh 없음/미인증/PR 없음 — 실패가 아님)",
        # attention triage cards (orchestrator/triage.py): why a parked/failed task
        # stopped and what one click can do. Data values (notes, URLs) stay raw.
        "triage.action.merge": "머지",
        "triage.action.resume": "재개",
        "triage.action.cancel": "취소",
        "triage.action.instruct": "지시 추가",
        "triage.action.answer": "답하기",
        # one line under the buttons: what each one does (triage._post_filter)
        "triage.hint.merge": "[머지] = PR을 squash 머지해요 — 다음 틱에 태스크가 닫혀요",
        "triage.hint.resume": "[재개] = 이미 push된 브랜치에서 파이프라인을 처음부터 다시 돌려요",
        "triage.hint.instruct": "[지시 추가] = 적은 한 줄을 태스크 md에 남기고 그 지시대로 다시 돌려요",
        "triage.hint.cancel": "[취소] = 태스크를 cancelled로 닫아요 — PR과 브랜치는 그대로 남아요",
        "triage.hint.answer": "[답하기] = 고른 답을 태스크 md에 기록해요",
        "triage.merged_blocked.reason": "PR은 이미 머지됐고 사람이 할 단계만 남았어요",
        "triage.merged_blocked.advice": (
            "남은 단계를 마친 뒤 태스크 md를 status: done으로 닫으면 다음 틱에 자동 종결돼요 "
            "— 재개하면 머지된 작업이 다시 돌아요"),
        "triage.orphan_redelivery.reason": (
            "러너가 재시작되거나 꺼지면서 실행 중이던 런이 끊겼어요 — 사람이 판단할 것은 없어요"),
        "triage.orphan_redelivery.advice": (
            "[재개]하면 다음 틱에 다시 디스패치되고 푸시된 브랜치를 이어받아요"),
        "triage.workflow_scope.reason": (
            "gh 토큰에 workflow 권한이 없어 .github/workflows를 바꾼 push가 거부됐어요"),
        "triage.workflow_scope.advice": (
            "본부(HQ)에서 그 브랜치를 push·머지하거나, 그 기기에서 gh auth refresh -s workflow를 "
            "승인한 뒤 [재개]하세요"),
        "triage.nonff_push.reason": (
            "원격 worker 브랜치에 이전 런 커밋이 남아 push가 거부됐어요(non-fast-forward)"),
        "triage.nonff_push.advice": (
            "옛 원격 브랜치는 그대로 두고 worker/{slug}-r2 같은 새 브랜치로 push해 PR을 여세요"
            "(force push 금지) — [지시 추가]로 그렇게 지시하고 재개할 수 있어요"),
        "triage.remote_no_pr.reason": (
            "원격 러너 {agent}에서 끝났지만 PR이 없어요 — 산출물은 그 기기에만 있어요"),
        "triage.remote_no_pr.advice": (
            "원격 러너는 gh workflow 권한이 없어 .github/workflows를 바꾼 push가 거부되곤 해요 "
            "— 본부(HQ)에서 브랜치를 push·머지하거나 [재개]로 다시 돌리세요"),
        "triage.human_misroute.reason": "워커가 할 태스크인데 사람 담당 패턴에 걸려 사람에게 배정됐어요",
        "triage.human_misroute.advice": (
            "[재개]하면 다시 라우팅돼 워커에게 가요 — 또 사람에게 가면 registry.yaml 워커 "
            "projects에 이 slug를 정확히 넣으세요"),
        "triage.reaped_off.reason": (
            "일시정지(worker_mode: {mode})된 태스크라 러너가 건너뛰었고 오래돼 정리됐어요 "
            "— 실행된 적 없음"),
        "triage.reaped_off.advice": (
            "할 일은 없어요 — 다시 돌리려면 md worker_mode를 auto로 바꾸고, 접으려면 [취소]하세요"),
        "triage.ui_merge_hold.reason": (
            "UI 미확인 머지 보류는 폐지된 규칙이에요 — 기기 확인은 머지 조건이 아니에요"),
        "triage.ui_merge_hold.advice": "검증이 통과했으니 [머지]하세요",
        "triage.ui_merge_hold.advice_nopr": "머지할 PR을 찾지 못했어요 — [재개]로 다시 돌리세요",
        "triage.device_unverified.reason": (
            "기기·에뮬레이터 확인만 남아 멈췄어요 — 기기 확인은 머지 조건이 아니에요"),
        "triage.device_unverified.advice": "[머지]하고 기기 확인은 「확인 못 함」으로 기록하면 돼요",
        "triage.device_unverified.advice_nopr": (
            "[지시 추가]로 '기기 확인은 확인 못 함으로 기록하고 진행'을 적고 재개하세요"),
        "triage.review_pr.reason": "PR이 열려 있고 머지만 남았어요",
        "triage.review_pr.advice": "검토하고 [머지]하세요",
        # review_pr without [머지]: one cause per key (triage._review_blocked_why)
        "triage.review_pr.reason_nopr": "머지할 PR 주소를 찾지 못했어요",
        "triage.review_pr.advice_nopr": (
            "PR이 있는지 확인해 주실래요? — 상세에서 PR을 찾았으면 직접 머지하고, 없으면 [재개]로 "
            "다시 돌리세요"),
        "triage.review_pr.reason_conflict": "PR이 main과 충돌해 머지되지 않았어요 (충돌 파일 {n}개)",
        "triage.review_pr.advice_conflict": (
            "충돌 파일 {n}개(첫 파일 {first})를 어느 쪽에 맞출까요? — [지시 추가]에 푸는 방향"
            "(예: 'main 쪽을 따르라')을 적으면 그대로 다시 돌려요"),
        "triage.review_pr.reason_conflict_nofiles": "PR이 main과 충돌해 머지되지 않았어요",
        "triage.review_pr.advice_conflict_nofiles": (
            "충돌을 어느 쪽에 맞출까요? — 충돌 파일 목록은 기록되지 않아 상세의 PR에서 봐야 해요. "
            "[지시 추가]에 푸는 방향을 적으면 그대로 다시 돌려요"),
        "triage.review_pr.reason_verify": "검증이 {verdict}로 끝나 머지하지 않았어요",
        "triage.review_pr.advice_verify": (
            "실패한 검사 {check} — 어떻게 고칠까요? [지시 추가]에 방향을 적으면 그대로 다시 돌려요"),
        "triage.review_pr.reason_verify_unknown": "검증이 {verdict}로 끝나 머지하지 않았어요",
        "triage.review_pr.advice_verify_unknown": (
            "verify.md 표에 실패한 검사가 적혀 있지 않아요 — 상세에서 최신 실행의 verify.md를 보고 "
            "[지시 추가]에 고칠 방향을 적어 주세요"),
        "triage.review_pr.reason_refused": "머지 요청이 거부돼 PR이 열려 있어요",
        "triage.review_pr.advice_refused": (
            "거부 이유: {reason} — 이 원인을 없앴나요? 없앴으면 [재개], 방향을 바꾸려면 [지시 추가]"),
        "triage.review_pr.reason_noverify": "검증 판정이 없어 머지하지 않았어요",
        "triage.review_pr.advice_noverify": (
            "다시 돌려 검증받을까요? — [재개]하면 검증 단계까지 다시 해요"),
        "triage.vault_conflict_retry.reason": (
            "볼트 동기화 커밋 때문에 생긴 충돌이에요 — 사람이 정할 것은 없어요"),
        "triage.vault_conflict_retry.advice": (
            "엔진이 {minutes}분마다 재배치·머지를 다시 시도해요 — 기다리면 돼요. {max}번 안에 "
            "안 풀리면 다시 알려 드려요"),
        "triage.rescope_pending.reason": "한 스테이지를 넘는 일이라 분할 계획이 준비됐어요",
        "triage.rescope_pending.advice": "다음 틱에 자동으로 나눠져요 — 기다리면 돼요",
        "triage.timeout_park.reason": (
            "스테이지가 {n}번 연속 시간 초과로 멈췄어요 — 작업은 원격 브랜치에 체크포인트됐어요"),
        "triage.timeout_park.advice": (
            "더 잘게 나누거나 long_job으로 돌리세요 — [지시 추가]로 방향을 적고 재개할 수 있어요"),
        "triage.blocked.reason": "선행 조건이 막혀 멈췄어요",
        "triage.blocked.advice": "막힌 것을 해결한 뒤 [재개]하세요 — 방향을 바꾸려면 [지시 추가]",
        "triage.result_no_pr.reason": "정상 끝났지만 머지할 PR이 없어요(0커밋)",
        "triage.result_no_pr.advice": (
            "결과를 보고 남은 일이 있으면 [지시 추가]로 다시 시키고, 끝난 일이면 [취소]로 접으세요"),
        "triage.fallback.reason": "멈춘 이유: {note}",
        "triage.fallback.reason_none": "멈춘 이유가 기록되지 않았어요",
        "triage.fallback.advice": "상세에서 최신 실행을 확인하세요 — 다시 돌리려면 [재개]",
        "triage.gate.advice": (
            "되돌릴 수 없는 단계가 남은 태스크(human_gate)라 버튼으로 진행하지 않아요 — 직접 처리하세요"),
        "triage.ev.note": "워커 메모: {note}",
        "triage.ev.blocked_on": "막힌 것: {blocked_on}",
        "triage.ev.pr": "PR: {pr}",
        "triage.ev.pr_merged": "PR 머지됨",
        "triage.ev.verify": "검증: {verdict} ({run})",
        "triage.ev.agent": "실행 기기: {agent}",
        "triage.ev.redelivered": "재전달 판정: {verdict}",
        "triage.ev.workflow": ".github/workflows를 바꾼 push에는 workflow 권한이 필요해요",
        "triage.ev.nonff": "원격 브랜치가 로컬 HEAD의 조상이 아님",
        "triage.ev.remote_artifacts": "산출물은 원격 기기의 Worker/runs에만 있어요",
        "triage.ev.agent_human": "배정: {agent}(사람)",
        "triage.ev.pattern": "걸린 패턴: {pattern}",
        "triage.ev.worker_mode": "md worker_mode: {mode}",
        "triage.ev.reaped": "러너가 응답 없이 건너뛰어 정리됨(reaped-stale)",
        "triage.ev.auto_merge_off": "auto_merge: false — 사람 머지를 기다리는 설정",
        "triage.ev.review_hold": "Report가 사람 검토를 권했어요(review)",
        "triage.ev.rebase_conflict": "동시 실행 PR과 리베이스 충돌",
        "triage.ev.conflict_files": "충돌 파일 {n}개: {files}",
        "triage.ev.vault_retry": "자동 재시도 {n}/{max}회",
        "triage.ev.vault_retry_done": "자동 재시도 {n}회 뒤에도 충돌",
        "triage.ev.timeouts": "연속 시간 초과 {n}회",
        "triage.ev.refail": "재실패 {n}회",
        "triage.ev.alert": "마지막 알림: {kind}",
        "triage.ev.not_dispatchable": "md worker_mode가 {mode}라 재개해도 디스패치되지 않아요",
        "triage.ev.resume_reserved": "재개 예약됨 — 다음 틱에 다시 디스패치돼요",
        "triage.ev.human_gate": "human_gate: 되돌릴 수 없는 단계가 남은 태스크",
        "triage.ev.md_missing": "태스크 md가 없어요",
        # what a card's button did (orchestrator/triage_actions.py, POST /api/action)
        "triage.result.merged": "머지했어요 — 다음 틱(5분 안)에 태스크가 닫혀요",
        "triage.result.already_merged": "이미 머지된 PR이에요 — 다음 틱에 태스크가 정리돼요",
        "triage.result.pr_closed": "PR이 닫혀 있어 머지하지 않았어요 — 다시 열거나 재개하세요",
        "triage.result.pr_not_task": "이 태스크의 PR이 아니라서 머지하지 않았어요",
        "triage.result.pr_lookup_failed": "PR 상태를 확인하지 못했어요 — gh 로그인이나 네트워크를 확인하세요",
        "triage.result.merge_conflict": (
            "충돌이 있어 머지하지 못했어요 — [지시 추가]로 리베이스를 지시하고 재개하세요"),
        "triage.result.merge_failed": "머지하지 못했어요 — 상세를 열어 PR 상태를 확인하세요",
        "triage.result.resumed": "재개를 예약했어요 — 다음 틱(5분 안)에 다시 디스패치돼요",
        "triage.result.resume_failed": "재개 예약을 만들지 못했어요 — 태스크 파일이나 원장 행이 없어요",
        "triage.result.cancelled": "취소했어요 — 태스크를 cancelled로 닫고 커밋했어요",
        "triage.result.done": "완료로 닫았어요 — 잠시 뒤 목록에서 사라져요",
        "triage.result.instructed": "지시를 남기고 재개를 예약했어요 — 다음 틱에 반영돼요",
        "triage.result.instructed_no_resume": (
            "지시는 커밋했지만 재개 예약은 못 했어요 — [재개]를 다시 눌러 주세요"),
        "triage.result.vault_busy": "볼트가 다른 git 작업 중이에요 — 잠시 뒤 다시 눌러 주세요",
        "triage.result.vault_not_main": (
            "볼트 체크아웃이 main이 아니라 지금은 바꿀 수 없어요 — 잠시 뒤 다시 눌러 주세요"),
        "triage.result.md_missing": "태스크 파일이 없어 바꾸지 못했어요",
        "triage.result.md_untracked": "태스크 파일이 아직 커밋되지 않았어요 — 잠시 뒤 다시 눌러 주세요",
        "triage.result.md_changed": (
            "태스크 파일이 계속 바뀌는 중이라 쓰지 않았어요 — 잠시 뒤 다시 눌러 주세요"),
        "triage.result.commit_failed": "커밋하지 못해 변경을 되돌렸어요 — 볼트 상태를 확인하세요",
        "triage.result.not_offered": "지금 상태에서는 할 수 없는 처리예요 — 화면을 새로고침하세요",
        "triage.result.bad_request": "요청 형식이 잘못됐어요",
        "triage.result.bad_text": "지시는 한 줄, 500자 이하로 적어 주세요",
        "triage.result.unknown_task": "그런 태스크가 없어요",
        "triage.result.internal": "처리 중 오류가 났어요 — 대시보드 로그를 확인하세요",
        # what answering a decision card did (the answer only records)
        "triage.result.answered": (
            "결정을 기록했어요: {choice} — 태스크는 열려 있고 다음 행동에 반영했어요"),
        "triage.result.answered_no_reply": (
            "결정은 커밋했지만 오케스트레이터 회신은 보내지 못했어요 — 대시보드 로그를 확인하세요"),
        "triage.result.bad_option": "없는 선택지예요 — 화면을 새로고침하세요",
        "triage.result.bad_answer": "답은 한 줄, 500자 이하로 적어 주세요",
        # answering the question a parked run asked: record, then carry on
        "triage.result.answered_resume": (
            "「{choice}」로 기록하고 다시 진행하도록 예약했어요 — 다음 틱(5분 안)에 이어서 돌아요"),
        "triage.result.answered_no_resume": (
            "답은 기록했지만 재개 예약을 못 했어요 — 잠시 뒤 다시 눌러 주세요"),
        # the decision card of a parked run (triage.run_decision_card)
        "triage.decision.reason": "사람이 정해야 할 것이 있어 멈췄어요",
        "triage.decision.advice": "위 질문에서 고르면 기록되고 다시 진행돼요 — 그만두려면 [취소]",
        "triage.decision.unparsed": (
            "무엇을 정해야 하는지 질문을 만들지 못했어요 — 워커가 남긴 원문은 '자세히'에 있어요"),
        "triage.blocked.advice_decision": (
            "위 칸에 답을 적으면 기록되고 다시 진행돼요 — 그대로 다시 돌리려면 [재개]"),
        # Progress Log lines a click writes into the task md
        "triage.md.cancel": "- {today}: 대시보드에서 취소(사용자)",
        "triage.md.done": "- {today}: 완료 — 대시보드에서 닫음(사용자)",
        "triage.md.instruction": "- {today}: 사용자 지시(대시보드): {text}",
        "triage.md.answer": "- {today}: 결정(대시보드): {text}",
        "triage.md.answer_run": "- {today}: 결정(대시보드): {text} — 질문: {question}",
        # the line the orchestrator writes for a reversible choice a run made itself
        "triage.md.worker_decided": (
            "- {today}: 워커 결정(되돌릴 수 있는 선택이라 묻지 않음): {choice} — 질문: {question}{reason}"),
        "triage.md.worker_decided_reason": " · 이유: {reason}",
        # the next_action an answered decision task is left with
        "triage.md.answer_next": "결정 반영 — {text}",
        # the one Progress Log line a `recur:` round starts with (recur.py)
        "recur.md.created": "- {today}: 생성 — {prev}에서 recur",
        # usage vs results (usage_value.py): the dashboard card and the brief table
        "usage_value.title": "사용량 대비 결과",
        "usage_value.basis": (
            "본부 run dir 기준 — 원격 러너 런과 정리된 run dir는 빠져 있어 출력 토큰은 하한이에요"),
        "usage_value.period.week": "지난 7일",
        "usage_value.period.month": "이번 달",
        "usage_value.kind.discovery": "발굴",
        "usage_value.kind.self": "macp 자기개선",
        "usage_value.kind.feature": "기능",
        "usage_value.kind.bug": "버그",
        "usage_value.kind.security": "보안",
        "usage_value.kind.research": "연구",
        "usage_value.kind.ops": "운영",
        "usage_value.kind.other": "기타",
        "usage_value.cell": (
            "런 {runs} · 머지 PR {merged} · 완료 {done} · 취소 {cancelled} · 실패 {failed}"
            " · 머지당 {per_merge}"),
        "usage_value.cell_unmetered": " · 미계측 런 {n}",
        "usage_value.total": "합계",
        "usage_value.col.row": "프로젝트 · 종류",
        "usage_value.col.out": "출력 토큰",
        "usage_value.col.runs": "런",
        "usage_value.col.merged": "머지 PR",
        "usage_value.col.status": "완료/취소/실패",
        "usage_value.col.per_merge": "머지당 토큰",
        "usage_value.more_rows": "외 {n}행은 대시보드에 있어요",
        "usage_value.no_runs": "런 없음",
        # repo playbooks (playbooks.py): the keep/delete measure, one line a week
        "playbooks.brief_line": (
            "리포 플레이북 — 같은 원인 FAIL 재발/전체 FAIL(skip 포함), 주별 최근 {weeks}주: "
            "{cells}. 4주 동안 재발이 줄지 않으면 플레이북을 지운다 "
            "(`python -m todo_system.playbooks recurrence`)"),
        # lite mode (todo_system/lite.py): macp init | add | up | status
        "lite.common.no_vault": "볼트가 아직 없어요({path}) — 내 git 리포 안에서 `macp init`을 먼저 실행하세요",
        "lite.common.no_claude": "Claude Code CLI `claude`를 PATH에서 찾지 못했어요 — 설치한 뒤 `claude`를 한 번 실행해 로그인하세요",
        "lite.common.unexpected": "예상하지 못한 오류 — {kind}: {detail} ({where})",
        "lite.help.init": "~/.macp/vault 볼트를 만들고 로그인을 확인한다 (리포에는 아무것도 쓰지 않는다)",
        "lite.help.up": "태스크를 디스패치하고 워커를 돌린다 (기본: 포그라운드 루프)",
        "lite.help.up_once": "대기 중인 태스크를 지금 한 번 처리하고 끝낸다 (사용량 페이싱 없음)",
        "lite.help.up_service": "루프를 systemd --user 유닛 하나로 설치한다",
        "lite.help.status": "볼트·리포·인증·태스크 상태를 보여 준다",
        "lite.help.add": "문장 하나를 검증된 태스크 파일로 만든다 (문장 없이: 리포를 읽고 할 일을 제안, 번호: 고르기)",
        "lite.help.dashboard": "볼트 대시보드를 로컬에서 띄운다",
        "lite.help.memory": "이 리포의 .macp/memory/를 관리한다",
        "lite.help.usage": "사용법: macp <명령> [인자…]\n\n시작하기 (내 git 리포 안에서):",
        "lite.help.task_cli": "태스크 CLI 명령 (볼트 필요):",
        "lite.help.no_vault": "다른 명령(태스크 CLI: list·complete·resume …)은 볼트가 필요해요 — 먼저 `macp init`을 실행하거나 MACP_VAULT_ROOT를 지정하세요.",
        "lite.init.not_a_vault": "{path}가 이미 있는데 macp 볼트가 아니에요(Todo/items 없음) — 옮기거나 MACP_VAULT_ROOT로 다른 곳을 지정하세요",
        "lite.init.no_template": "볼트 템플릿을 찾지 못했어요: {path} — macp를 다시 설치하세요",
        "lite.init.git_failed": "볼트 {path}의 첫 git 커밋을 만들지 못했어요 — git이 설치돼 있는지 확인하세요",
        "lite.init.vault_created": "볼트를 만들었어요: {path}",
        "lite.init.vault_exists": "볼트가 이미 있어요: {path}",
        "lite.init.no_repo": "git 리포 안이 아니라서 볼트만 준비했어요 — 내 리포 안에서 `macp add \"<바꿀 것 한 문장>\"`을 실행하세요",
        "lite.memory.no_project": "error: not inside a .macp-managed project — 이 리포는 첫 `macp add \"<할 일>\"`으로 등록돼요 (`macp init`은 리포를 등록하지 않아요)",
        # files macp writes into the user's repository (macp/memory.py)
        "memory.index_intro": (
            "이 프로젝트를 개발할 때 필요한 컨텍스트·결정·사실을 여기 누적한다. "
            "`.macp/memory/` 파일들은 프로젝트 repo와 함께 커밋/푸시되어 다른 환경에서도 "
            "동일한 컨텍스트로 이어진다."),
        "memory.prelude": "프로젝트 개발 컨텍스트·결정·사실 누적.",
        "memory.items_header": "## 항목",
        "memory.agents_guide": (
            "이 프로젝트는 MaestroACP(`macp`)로 관리됩니다. 작업하며 의미있는 결정·컨텍스트·"
            "gotcha가 생기면 `macp memory add <name> --content \"...\"`로 `.macp/memory/`에 "
            "남기세요 — 프로젝트 repo와 함께 커밋되어 다른 환경/에이전트가 그대로 이어받습니다. "
            "(등록/진행상황 업데이트는 `/macp` 슬래시 커맨드로도 가능.)"),
        "lite.init.repo_untouched": "리포는 그대로예요: {repo} — 첫 태스크를 만들 때 등록해요",
        "lite.init.already_registered": "이미 등록된 리포예요: {repo}",
        "lite.init.claude_ok": "Claude Code 응답 확인: {model} ({source})",
        "lite.init.claude_unknown": "Claude Code가 응답하지 않았어요 — `claude`를 한 번 실행해 로그인하세요",
        "lite.init.next": "다음: macp add (리포를 읽고 작은 할 일을 제안) — 직접 맡기려면 macp add \"<바꿀 것 한 문장>\"",
        "lite.add.usage": "사용법: macp add \"<바꿀 것 한 문장>\" | macp add (리포를 읽고 할 일 제안) | macp add <번호…> (제안 고르기)",
        "lite.add.no_repo": "git 리포 안이 아니에요 — 태스크를 맡길 리포 안에서 실행하세요",
        "lite.add.registered": "첫 태스크라 리포를 등록했어요: {repo}",
        "lite.add.changed": "  리포에서 바뀐 파일(커밋하지 않음): {files}",
        "lite.add.commit_hint": "  워커는 커밋된 것만 봐요 — .macp/를 커밋하면 프로젝트 메모리도 함께 읽어요",
        "lite.add.clone_conflict": "{path}에 다른 리포({other})의 클론이 이미 있어요 — 워커가 그걸 쓰게 되니 먼저 옮겨 두세요",
        "lite.add.dirty": "참고: {repo}에 커밋하지 않은 변경이 있어요 — 워커는 커밋된 것만 봐요",
        "lite.add.ahead": "참고: origin에 push하지 않은 로컬 커밋이 {n}개 있어요 — 워커는 push된 것만 봐요",
        "lite.add.asking": "Claude Code에게 태스크 작성을 맡기는 중…",
        "lite.add.timeout": "Claude Code가 {seconds}초 안에 답하지 않았어요 — 다시 시도하세요",
        "lite.add.not_logged_in": "Claude Code에 로그인돼 있지 않아요 — `claude`를 한 번 실행해 로그인한 뒤 다시 시도하세요",
        "lite.add.limit": "Claude Code 사용량 한도에 걸렸어요 — 한도가 풀린 뒤 다시 시도하세요",
        "lite.add.failed": "Claude Code가 코드 {rc}로 끝났어요: {detail}",
        "lite.add.not_json": "Claude Code의 답이 태스크(JSON)가 아니었어요 — 다시 시도하거나 문장을 바꿔 보세요",
        "lite.add.schema": "만들어진 태스크가 올바르지 않아요({field}: {problem}) — 다시 시도하거나 문장을 바꿔 보세요",
        "lite.schema.missing": "값이 없음",
        "lite.schema.multiline": "한 줄이 아님",
        "lite.schema.too_long": "{max}자를 넘음",
        "lite.schema.not_list": "목록이 아님",
        "lite.schema.empty_item": "빈 항목이 있음",
        "lite.schema.bad_value": "허용되지 않는 값 '{value}'",
        "lite.schema.count": "항목 수는 {lo}~{hi}개여야 함",
        "lite.add.invalid": "만들어진 태스크가 검증을 통과하지 못해 저장하지 않았어요 ({detail})",
        "lite.add.created": "태스크 추가: {slug} ({mode}) — {outcome}",
        "lite.add.file": "  파일: {path}",
        "lite.add.warnings": "  검증 경고 {n}건 — macp validate {slug}",
        "lite.add.took": "  모델 호출: {seconds}초",
        "lite.add.next": "다음: macp up --once",
        "lite.propose.asking": "리포를 읽고 작은 할 일을 찾는 중… (읽기만 하고 아무것도 바꾸지 않아요)",
        "lite.propose.no_clone": "워커가 읽을 클론을 준비하지 못했어요({repo}): {detail}",
        "lite.propose.no_commit": "{repo}에 커밋이 없어서 읽을 것이 없어요 — 먼저 커밋하세요",
        "lite.propose.not_json": "Claude Code의 답이 제안 목록(JSON)이 아니었어요 — 다시 시도하세요",
        "lite.propose.none": "쓸 만한 제안을 얻지 못했어요(받은 {n}개 모두 근거를 확인할 수 없거나 너무 컸어요) — 다시 시도하거나 macp add \"<문장>\"으로 직접 맡기세요",
        "lite.propose.head": "이 리포에서 찾은 작은 할 일 — 아직 아무것도 바꾸지 않았어요",
        "lite.propose.item": "  {n}. {title} — {mode} · 약 {p50} · {touches}",
        "lite.propose.evidence": "     근거: {text}",
        "lite.propose.why": "     이유: {text}",
        "lite.propose.dropped": "  (근거를 확인할 수 없거나 너무 큰 제안 {n}개는 뺐어요)",
        "lite.propose.ask": "고를 번호 (여러 개는 띄어 쓰기, 엔터 = 고르지 않음): ",
        "lite.propose.hint": "고르려면: macp add <번호…> (고를 수 있는 번호: {numbers}) — 직접 맡기려면 macp add \"<문장>\"",
        "lite.pick.no_list": "고를 제안이 없어요 — 먼저 문장 없이 macp add를 실행하세요",
        "lite.pick.bad_number": "{n}번 제안은 없어요 — 고를 수 있는 번호: {numbers}",
        "lite.pick.not_numbers": "번호가 아니에요: '{text}' — 고를 수 있는 번호: {hint}",
        "lite.pick.request": "macp add가 제안한 {n}번 — {why} (근거: {evidence})",
        "lite.pick.left": "아직 고르지 않은 제안 {n}개 — macp add {numbers}",
        "lite.up.pushed": "브랜치 {branch}를 {repo}에 넣었어요",
        "lite.up.dispatch": "== 디스패치 ==",
        "lite.up.worker": "== 워커 실행 (몇 분 걸릴 수 있어요) ==",
        "lite.up.collect": "== 결과 수거 ==",
        "lite.up.loop": "macp up: {poll}초마다 우편함 확인, {tick}초마다 틱 — Ctrl-C로 멈춤",
        "lite.up.cycle_error": "이번 회차 오류(루프는 계속): {kind}: {detail}",
        "lite.up.stopped": "macp up: 멈췄어요",
        "lite.up.busy": "다른 `macp up`이 이미 돌고 있어요({holder}) — 그쪽이 처리해요",
        "lite.service.no_renderer": "유닛 생성기를 찾지 못했어요: {path}",
        "lite.service.unsupported": "systemd --user를 쓸 수 없는 환경이에요 — 터미널에서 `macp up`을 실행하세요",
        "lite.service.wrote": "유닛 파일: {path}",
        "lite.service.systemctl_failed": "`{cmd}` 실패: {detail}",
        "lite.service.enabled": "켰어요: {unit} (로그: 볼트의 logs/)",
        "lite.service.path_hint": "참고: 서비스 PATH에 {dir}가 없어요 — {env}의 PATH에 추가하세요",
        "lite.service.linger": "로그아웃 뒤에도 돌리려면: loginctl enable-linger",
        "lite.service.stop": "끄려면: systemctl --user disable --now {unit}",
        "lite.status.review_pr": "검토 대기 — PR: {url}",
        "lite.status.review_local": "검토 대기 — {repo}의 브랜치 {branch}: `git diff ...{branch}`로 보고 머지한 뒤 `macp complete {slug}`",
        "lite.status.review_branch": "검토 대기 — 원격 브랜치 {branch}: PR을 열거나 머지한 뒤 `macp complete {slug}`",
        "lite.status.empty": "아직 실행된 태스크가 없어요",
        "lite.status.tasks": "태스크:",
        "lite.status.vault": "볼트: {path}",
        "lite.status.repo": "리포: {repo} (등록됨)",
        "lite.status.no_repo": "리포: (등록된 리포 안이 아님)",
        "lite.status.auth": "Claude Code 자격증명: {source}",
        "lite.status.auth_none": "Claude Code 자격증명: 로그인을 찾지 못했어요 — `claude`를 한 번 실행해 로그인하세요",
        "lite.auth.none": "저장된 로그인을 찾지 못함",
        "lite.status.row": "{label}: {title} ({slug})",
        "lite.help.up_verbose": "엔진의 상세 출력(틱 집계·우편함·원장 상태)을 그대로 보여 준다",
        "lite.up.sent": "태스크 {n}개를 워커에 보냈어요",
        "lite.up.nothing_sent": "워커에 보낼 태스크가 없어요 — `macp add \"<바꿀 것 한 문장>\"`으로 추가하세요",
        "lite.up.working": "워커가 “{title}” 작업 중…",
        "lite.up.working_for": "워커가 “{title}” 작업 중… ({elapsed})",
        "lite.up.working_n": "워커가 {n}개를 하나씩 처리해요",
        "lite.up.finished": "워커가 끝났어요 ({elapsed})",
        "lite.up.elapsed_s": "{s}초",
        "lite.up.elapsed_m": "{m}분 {s}초",
        "lite.up.tick_failed": "디스패치가 코드 {rc}로 실패했어요 — 엔진이 남긴 이유는 위에 있어요",
        "lite.up.worker_rc": "워커가 코드 {rc}로 끝났어요 — 자세한 내용은 `macp up --once --verbose`",
        "lite.state.review": "검토 대기",
        "lite.state.done": "끝남",
        "lite.state.question": "답 필요 — 워커가 물어요",
        "lite.state.blocked": "막힘 — 밖에서 무언가 바뀌어야 해요",
        "lite.state.failed": "실패",
        "lite.state.running": "작업 중",
        "lite.state.queued": "워커 대기 중",
        "lite.result.head": "결과: {title} ({slug})",
        "lite.result.status": "  상태: {label}",
        "lite.result.pr": "  PR: {url}",
        "lite.result.branch_local": "  브랜치: {repo}의 {branch}",
        "lite.result.branch_remote": "  브랜치: {branch} ({repo}에 push됨)",
        "lite.result.changes": "  바뀐 파일: {summary}",
        "lite.result.more": "… 외 {n}개",
        "lite.result.summary": "  요약: {text}",
        "lite.result.next": "  다음에 칠 명령:",
        "lite.result.next_pr": "PR을 검토하고 머지하세요: {url}",
        "lite.result.why": "  이유: {text}",
        "lite.result.question": "  질문: {text}",
        "lite.result.record": "  런 기록: {path}",
        "lite.result.retry": "  다음 `macp up`에서 다시 시도해요 — 이유가 태스크 쪽이면 먼저 고치세요: {path}",
        "lite.result.criteria": "  완료 조건: 일하기 전에 적어 둔 것 {n}개",
        "lite.result.self_check": "  확인: 스스로 확인 — 워커가 직접 돌림: {text}",
        "lite.result.self_check_none": "  확인: 스스로 확인 — 워커가 돌린 검사의 기록이 없어요",
        "lite.result.verified": "  확인: 독립 검증 — 따로 띄운 검증 세션이 조건마다 판정했어요",
        "lite.result.verify_failed": "  검증: 통과하지 못했어요 — 따로 띄운 검증 세션이 걸러 냈어요",
        "lite.result.held_on": "  걸린 조건:",
        "lite.result.stages": "  이 실행: 스테이지 {n}개",
        "lite.result.time": "  걸린 시간: {elapsed}",
        "lite.result.time_turns": "  걸린 시간: {elapsed} · {turns}턴",
        "lite.usage.session": "5시간 창 {pct}",
        "lite.usage.weekly": "주간 {pct}",
        "lite.usage.sep": " · ",
        "lite.usage.line": "사용량: {now} — `macp up`으로 계속 돌리면 페이스 선({line})을 넘을 때 새 일을 멈춰요",
        "lite.usage.now": "사용량: {now}",
        "lite.usage.blocked": "사용량: {now} — 페이스 선을 넘었어요. `macp up`이면 {until}까지 새 일을 시작하지 않아요(`--once`는 상관없이 돌아요)",
        "lite.verdict.pass": "통과",
        "lite.verdict.fail": "못 미침",
        "lite.verdict.unverified": "확인 못 함",
        "lite.status.head": "{title} ({slug})",
        # `cli queue` (cli.py cmd_queue)
        "queue.head": "큐 ({n})",
        "queue.col_reason": "사유",
        "queue.none": "(없음)",
        "queue.upcoming": "⏳ 예약됨 ({n})",
        "queue.blocked": "🔗 선행 대기 ({n})",
        "queue.deps_done": "(선행 완료)",
        # `cli now` / `cli focus` notes (cli.py render_now_markdown / render_focus_markdown_sqlite)
        "now.title": "⚡ NOW (지금 실행할 1개)",
        "now.empty": "실행할 open task가 없습니다.",
        "now.no_next_action": "(next_action 미설정)",
        "now.no_subtask": "(남은 subtask 없음)",
        "now.no_if_then": "(if_then 미설정)",
        "focus.none": "없음",
        "focus.worker_excluded": (
            "worker_mode: auto/delegate 태스크는 사람 섹션에서 제외 — 아래 별도 섹션 또는 "
            "Dashboard의 '🤖 Worker Agent 현황' 참고"
        ),
        "focus.worker_section": "🤖 Worker 대기열 (사람 액션 불필요, 큐 미등록 포함)",
        # why an expected auto-merge did not land (stages.merge_blocker_note), the
        # missing-branch note (stages.branch_not_on_origin_note), the remote park
        # diagnosis (orchestrator._explain_remote_park) and the failed-run PR body
        # (runner._publish_failed_external_delegate)
        "runner.merge_blocker.timeout": (
            "검사가 시간 상한 안에 끝나지 않음 — 검증 안 돼 머지 보류"
            "(러너 시간 부족, 코드 결함 아님)"
        ),
        "runner.merge_blocker.conflict": "PR 충돌 — 기본 브랜치와 겹쳐 머지 안 됨",
        "runner.merge_blocker.red_check": "검사 실패 — 실패한 검사가 있어 머지 안 됨",
        "runner.merge_blocker.perm": "권한 없음 — gh pr merge가 거부됨",
        "runner.merge_blocker.older_pr": "머지된 PR이 이번 실행보다 오래됨 — 이번에 한 일은 아직 머지 안 됨",
        "runner.merge_blocker.unknown": "원인 미상(충돌·검사 실패·권한 중 무엇인지 기록 없음)",
        "runner.branch_not_on_origin": "브랜치가 원격에 없음 — 러너 push 실패",
        "runner.env_missing_tools": (
            "러너 환경: {agent}에 {tools} 없음 — "
            "테스트 실패면 환경 탓일 수 있어 본부 재검증 필요"
        ),
        "runner.failed_pr_lead": "런이 실패했다 — 자동 머지하지 않음. (This run failed — not auto-merged.)",
        # why a queued task is not out yet (orchestrator _wait_text / _slot_text)
        "wait.paused": "PAUSED — 수동 정지 중",
        "wait.usage_hold": "사용량 HOLD — {hold}",
        "wait.budget": "일일 실행 예산 도달 ({runs}/{budget})",
        "wait.poison": "반복 실패 — 다음 틱에 격리 예정",
        "wait.poll": "재확인 대기 — {clock}",
        "wait.cooldown": "실패 쿨다운 — {clock} 재시도 예정 (↻{n})",
        "wait.capacity": "capacity 재시도 대기 — {clock}",
        "wait.checkout_busy": "같은 체크아웃({label})에서 `{holder}` 실행 중; 사유: {reason}",
        "wait.gradle_cap": "gradle 동시 빌드 상한 {cap} 도달 ({n} 실행 중)",
        "wait.gradle_cap_sweep": "gradle 동시 빌드 상한 {cap} 도달 (베타 빌드 포함 {n}건)",
        "wait.low_memory": "남은 메모리 {free}MB — {floor}MB 이상이 되면 빌드 시작",
        "wait.host_in_use": "사람이 이 컴퓨터를 쓰는 중 ({minutes}분 전 사용) — 길어도 {clock}까지만 기다림",
        "wait.next_tick": "다음 틱에 디스패치",
        "wait.next_tick_remote": "다음 틱에 원격 `{agent}`로 디스패치",
        "wait.slot_silent": "`{agent}` 슬롯 하트비트 없음 ({minutes}분) — 러너가 다시 알리면 배정",
        "wait.no_slot": "`{agent}` 빈 슬롯 없음 ({used}/{cap} 사용 중)",
        # unit failure page + recovery line (unit_health.py)
        "unit_health.recovered": "unit-health: {unit} 복구 — {streak}회 연속 실패 ({minutes}분) 뒤 성공",
        "unit_health.line": "• {unit}: {streak}회 연속 실패({minutes}분째) · 단계 {stages} · 마지막 오류: {err}",
        "unit_health.headline": "🤖⚠️ macp 유닛 연속 실패: {names} — 본부에서 로그 확인 필요",
        # orphaned index.lock self-heal (worker.heal_stale_index_lock)
        "lock_heal.young": "{label}: index.lock 있음 ({minutes}분째, 1시간 미만) — 그대로 둠",
        "lock_heal.git_unknown": "{label}: 오래된 index.lock 있음 — git 프로세스를 확인할 수 없어 그대로 둠",
        "lock_heal.git_running": "{label}: 오래된 index.lock 있음 — 이 리포에서 git이 돌고 있어 그대로 둠",
        "lock_heal.deleted": "{label}: 고아 index.lock 삭제 ({hours}시간 묵음, 실행 중 git 없음) — {lock} · pull 재시도",
        "lock_heal.failed": "{label}: index.lock 확인 실패 — {exc}",
        # app log ingest refusal alert (applog.compose_ingest_alert)
        "applog.alert": "📵 앱 로그 수신 거부 (HTTP {code}): {hint} · 같은 종류 6시간 1회",
        "applog.hint.auth": "앱 로그 토큰 불일치·누락 — 베타 빌드의 MACP_APPLOG_TOKEN 확인(외부 스캔일 수도 있음)",
        "applog.hint.bad_payload": "잘못된 배치 — 앱 로그 업로더 버전·전송 형식 확인",
        "applog.hint.too_large": "배치 크기 초과 — 앱 로그 업로더 배치 크기 확인",
        "applog.hint.default": "수신 실패 — 대시보드 저널 확인",
        # Todo/Metrics.md, the page orchestrator/metrics.py renders and prints
        "metrics.title": "📊 자율 시스템 메트릭",
        "metrics.lead": "이 시스템이 실제로 남는 장사인지 보는 지표. rework율이 핵심 품질 신호.",
        "metrics.throughput": "처리량 (throughput)",
        "metrics.ledger": "렛저 done: {done} · 실패: {failed} · 진행중: {active}",
        "metrics.reliability": "실행 신뢰성 (얼마나 매끄럽게 되나)",
        "metrics.retried": "재시도 필요(attempts>1): {n}",
        "metrics.refailed": "실패 후 재dispatch된 태스크: {n} (총 재dispatch {total}회)",
        "metrics.fail_ratio": "실패율(failed/(done+failed)): **{ratio}**",
        "metrics.cost": "비용 proxy",
        "metrics.stage_runs": (
            "스테이지 실행(≈ claude -p 콜): **{n}** (run_dir {runs}개, 태스크당 ~{per_task} 스테이지)"),
        "metrics.single_call": "단발 실행이면 태스크당 1콜 → {n}스테이지는 ~{n}배. right-sizing 여지.",
        "metrics.rework": "rework proxy (품질 신호 — 낮을수록 좋음)",
        "metrics.ci_fix": "ci-fix 태스크(직전 작업이 CI 깬 흔적): {n}",
        "metrics.reverts": "vault revert(되돌린 머지): {n}",
        "metrics.rework_ratio": "**rework율 ≈ {ratio}** ((ci-fix+revert)/done)",
        "metrics.rework_external": "외부 repo의 rework(머지 후 수정)는 여기서 미측정 — 별도 추적 필요.",
        "metrics.reading": "해석",
        "metrics.reading_now": "실패율 {fail} · rework {rework} · 태스크당 {per_task}스테이지.",
        "metrics.reading_hint": (
            "실패율↑이면 flake/모델품질, rework↑이면 검증부족(CI만으론 부족), 스테이지수↑이면 비용과잉."),
        "metrics.breakdown": "스테이지별 분해 (pipeline breakdown)",
        "metrics.breakdown_note": (
            "라우팅·rework 는 렛저 전수(**{ledger}건**), 스테이지 콜/바이트/판정은 "
            "디스크 run_dir 표본(**{runs}개**; `Worker/runs/` 는 gitignored·휘발이라 "
            "전체 이력이 아니다)."),
        "metrics.routing": "라우팅 분포 (worker_mode × 결과)",
        "metrics.stage_calls": "스테이지별 콜 수 · 재입력량(아티팩트 바이트)",
        "metrics.stage_call_row": "{stage}: 콜 {calls} · {bytes} bytes",
        "metrics.verdicts": "verify 판정 tally",
        "metrics.none": "없음",
        "metrics.redispatch": "재디스패치 다중도 · rework",
        "metrics.redispatch_row": "run_dir {runs} / 고유 slug {slugs} / 2회 이상 실행 태스크 {again}",
        "metrics.ledger_rework": (
            "렛저 rework: 재시도(attempts>1) {retried} · refail>0 {refailed} · "
            "총 refail {total} · ci-fix {ci_fix}"),
        "metrics.usage": "스테이지별 토큰 usage (stages.json `usage`)",
        "metrics.usage_none": (
            "아직 usage 가 기록된 run_dir 이 없다 (표본 run_dir {runs}개 전부 계측 이전)"),
        "metrics.usage_note": (
            "run_dir {runs}개 중 usage 보유 {with_usage}개 "
            "— 계측 이전 run_dir 은 표본 제외. 쿼터 = input + cache_creation + output "
            "(cache_read 제외). 비용은 CLI 가 API 정가로 환산한 추정치이지 청구액이 아니다."),
        "metrics.usage_head": (
            "| stage | N | unavailable | 쿼터 Σ (중앙값) | input Σ (중앙값) | output Σ (중앙값) "
            "| cache_creation Σ (중앙값) | cache_read Σ (중앙값) | 비용 추정 Σ |"),
        "metrics.lower_bound": (
            "시간 초과로 끊긴 스테이지의 최소값(위 표의 합계·중앙값에 없음): "
            "{n}건 · output 최소 {tokens} ({by_stage})"),
        "metrics.lower_bound_stage": "{stage} {n}건 {tokens}",
        # last line of `cli new` for a task a person does (cli.cmd_new)
        "new.next_person": (
            "`## At a glance`(대시보드가 먼저 보여 주는 요약)와 outcome / next_action / if_then을 채운 뒤 "
            "실행하세요: import-md"),
        # head of a new manual-session journal (session_log.cmd_log)
        "session_log.intro": (
            "> 사람/외부 에이전트가 second-brain 워커 자동화 **밖에서** 수동 작업한 기록. "
            "`todo_system.session_log`가 주기적으로 체크포인트를 append한다."),
        # past records handed to a run or a session (orchestrator/related_context.py, recall.py)
        "related.personal_mark": "개인 — 공개 리포·PR·외부로 옮기지 않는다",
        "related.title": "관련 과거 기록 — {slug}",
        "related.no_slug": "(slug 없음)",
        "related.intro": (
            "이 런이 시작되기 **전에** 엔진이 뽑아 둔 목록이다. **메타데이터만** 적혀 있다 — 본문 발췌는 없다.\n"
            "더 필요하면 아래 `source` 경로를 직접 읽어라. `macp-recall` 명령이 있는 스테이지는\n"
            "`macp-recall \"<질문>\"`으로 더 찾을 수 있다. 이 파일이 아예 없으면 엔진이 만들지\n"
            "못한 것이고 실패가 아니다 — 그냥 진행하면 된다."),
        # task frontmatter validation (task_validate.validate_frontmatter → cli validate / macp add)
        "validate.plain_summary": (
            "사람이 보는 태스크에 쉬운 요약이 없어요. 본문을 `## 한눈에`(무엇인지·왜·무엇을 하면 되는지 "
            "2~4줄)로 시작하세요 — 대시보드가 이것을 먼저 보여 줍니다"),
        "validate.plain_summary_empty": (
            "`## {heading}` 절이 아직 비어 있어요. 그 절을 채우세요(무엇인지·왜·무엇을 하면 되는지 "
            "2~4줄) — 대시보드가 이것을 먼저 보여 줍니다"),
        "validate.agent_step": (
            "사람 태스크에 에이전트가 할 일이 섞여 있어요: 「{step}」. 별도 워커 태스크로 떼어 내세요 — "
            "준비라면 이 태스크가 `depends_on`으로 기다리고, 뒷일이라면 그 태스크가 이 태스크를 기다립니다"),
        "validate.not_yet": (
            "요약이 지금은 할 일이 없다고 말해요. 차례가 왔을 때 읽을 글로 쓰세요 — 무엇을 기다리는지는 "
            "대시보드가 `depends_on`·`not_before`를 보고 보여 줍니다"),
        "validate.keystore_no_keytool": (
            "spec 본문이 키스토어/서명을 언급하지만 allowed_tools에 keytool이 없다. "
            "릴리즈 서명 단계에서 워커가 debug 키로 폴백하고 Verify가 blocked_on으로 "
            "되돌린다 (macp-dashboard-android-1-app 사례) — Bash(keytool:*)를 추가할 것."
        ),
        "validate.ci_dependency": (
            "GitHub Actions/CI에 기대는 문구가 있다. Actions는 모든 프로젝트에서 "
            "쓰지 않으므로(Decisions/2026-09-11-no-github-actions-local-release-lane) "
            "Verify가 돌릴 로컬 명령으로 적을 것. 사용자가 이 프로젝트에 Actions를 "
            "명시적으로 요청했다면 `ci: actions`를 추가한다."
        ),
        "validate.touches_glob": "{glob}: 파일명 컴포넌트에 와일드카드가 있어 디스패처(_static_prefix)는 {reach}",
        "validate.touches_glob.reach_prefix": (
            "정적 접두 `{prefix}`로 읽는다 — `{prefix}` 아래 전부(형제 파일 "
            "포함)와 겹쳐 직렬화된다. 디렉토리 의도면 "
            "`{prefix}/**`, 아니면 파일 경로를 하나씩 열거할 것."
        ),
        "validate.touches_glob.reach_root": (
            "정적 접두를 빈 문자열로 읽는다 — 같은 repo의 모든 태스크와 겹쳐 "
            "직렬화된다. 리포 루트 기준 경로를 적을 것."
        ),
        "validate.touches_missing": (
            "repo 태스크인데 touches가 없다 — 디스패처가 겹침을 판정할 수 없어"
            "(`겹침 미판정 (touches 없음)`) 같은 repo의 다른 태스크와 항상 "
            "직렬화된다. 이 태스크가 건드릴 경로 glob 리스트를 적을 것 "
            "(예: `src/feature/**`)."
        ),
        "validate.location_not_text": (
            "must be one line of text (e.g. `location: \"서울 강남구 …, 5층\"`); "
            "calendar sync ignores {kind} values, so the event "
            "gets no location."
        ),
    },
    "en": {
        "hold.cap": "cap reached — at most {cap} concurrent runs per repo",
        "hold.no_touches": "overlap undetermined (no touches)",
        "hold.depends_on": "serial via depends_on",
        "hold.overlap": "touches overlap",
        "hold.serial": "waiting in series",
        "hold.other_task": "another task",
        "hold.note": "waiting — {other} is running in the same checkout ({label}); reason: {reason}",
        "resume.refused": "resume reservation refused: {error}",
        "resume.reserved": "resume reserved: {path}",
        "resume.ancestry_sha": "{sha} is an ancestor of HEAD",
        "resume.ancestry_none": "no commit condition",
        "resume.condition": "  condition: live checkout HEAD is main + {ancestry} + state is awaiting_human/failed",
        "resume.expiry": "  expires: in {hours}h (on expiry only the reservation is removed, with one alert)",
        "resume.next_tick": "  the next orchestrator tick checks the conditions — do not edit the assignment json.",
        # resume.schedule() refusals (orchestrator/resume.py ResumeError)
        "resume.err.empty_slug": "the slug is empty",
        "resume.err.no_task": "no task file: {path} — check the slug for a typo",
        "resume.err.no_assignment": (
            "no assignment: {path} — a task that was never dispatched has nothing to "
            "resume (with worker_mode: auto it simply joins the queue)"),
        "resume.err.expire_hours": "--expire-hours must be greater than 0: {hours}",
        # `cli session-end` summary (session_end._format_summary)
        "session_end.title": "=== session end ===",
        "session_end.counts": "ignored {ignored} / committed {committed} / to handle {must}",
        "session_end.committed": "committed (journal): {files}",
        "session_end.must_head": (
            "to handle (commit these — until then worker worktrees and the remote "
            "don't see them, and a remote change to the same file holds the pull "
            "and blocks the push):"),
        "session_end.must_none": "to handle: none (no must_commit files left).",
        "session_end.sync_none": "sync: no origin/main remote-tracking ref — state unknown.",
        "session_end.sync": (
            "sync: behind {behind} / ahead {ahead} "
            "— ahead>0 is normal (the todo-sync daemon pushes). No manual push needed."),
        "session_end.daemons_unavailable": (
            "daemons: service manager unavailable — liveness check skipped."),
        "session_end.daemons_none": "daemons: no secondbrain entries — not loaded (check this).",
        "session_end.daemons": "daemons: {daemons}",
        "session_end.not_running": "not running",
        "session_end.not_running_hint": (
            "  ↳ 'not running' is normal for periodic jobs (brief/health, …). "
            "If todo-sync or the runner is not running, check it by hand "
            "(do not restart it — the daemons auto-kickstart)."),
        "dash.state.paused": "paused (PAUSED) — no new dispatches",
        "dash.state.hold": "usage guard HOLD — waiting on the usage limit",
        "dash.state.budget": "daily run budget reached ({runs_today}/{budget}) — waiting for reset",
        "dash.state.running": "worker running — {n} claude stage(s)",
        "dash.state.post_run_one": "{label} post-processing{tail}",
        "dash.state.post_run_many": "{n} post-processing ({labels})",
        "dash.state.contended_part": "{label} ×{n}",
        "dash.state.contended": "waiting in series — {parts} share one checkout (max {cap} per repo)",
        "dash.state.next_tick": "dispatch on the next tick ({n} waiting)",
        "dash.state.no_work": "no dispatchable tasks",
        "dash.waiting.assigned": "assigned to `{agent}` — starting shortly",
        "dash.human.parked": "awaiting review/approval",
        # detail screens (detail_view.py)
        "dash.view.you": "Your turn",
        "dash.view.working": "A worker is on it",
        "dash.view.queued": "Waiting for a worker",
        "dash.view.waiting_deps": "Waiting for other tasks to finish",
        "dash.view.later": "Starts {day}",
        "dash.view.failed": "Failed — will be retried",
        "dash.view.done": "Done",
        "dash.view.cancelled": "Cancelled",
        "dash.view.background": "Background",
        "dash.view.steps": "Steps",
        "dash.view.todo_after": "Yours once that is done",
        "dash.view.todo_later": "Yours when the day comes",
        "dash.view.due": "Due",
        "dash.view.scheduled": "Planned",
        "dash.view.close": "Done — close it",
        "dash.view.close_hint": "Marks this to-do as done. Nothing else runs.",
        "dash.view.stage.implement": "Build",
        "dash.view.stage.verify": "Check",
        "dash.view.stage.report": "Wrap-up",
        "dash.view.stage.quick": "One pass",
        "dash.view.stage.delegate": "Research and writing",
        "dash.view.stage.discover": "Find work",
        "dash.view.stage.research": "Research",
        "dash.view.stage.plan": "Plan",
        "dash.view.file.report": "Final report",
        "dash.view.file.verify": "Check results",
        "dash.view.file.implementation_plan": "Plan",
        "dash.view.file.quick": "Work record",
        "dash.view.file.delegate": "Work record",
        "dash.view.file.requirements": "Requirements",
        "dash.view.file.related": "Related past records",
        "dash.sms.apply": "Apply settings in the SMS Relay app",
        "dash.sms.title": "SMS relay setup",
        "sms.alert.msg": "📵 SMS relay rejected an ingest (HTTP {code}): {hint} · once per 6 h per kind",
        "sms.alert.auth": "SMS token mismatch or missing — re-apply /sms-setup on the phone (could be an outside scan)",
        "sms.alert.bad_payload": "Bad payload — check the relay app version and send format",
        "sms.alert.too_large": "Body too large — check the relay app batch size",
        "sms.alert.default": "Ingest failed — check the dashboard journal",
        "pull.ff_only_failed": "ff-only pull failed (local commits?)",
        "alert.vault_push_stall": (
            "🤖⚠️ macp vault push stalled: could not push to the remote for {stalled_min} min "
            "(local ahead {ahead} · remote ahead {behind}) — check the vault checkout by hand"),
        "alert.vault_push_stall_tail": "Cause: {reason}",
        "alert.beta_build_timeout": (
            "⏳ The computer was busy, so the {repo} beta build did not finish, twice in a row — "
            "it will be tried again within {hours} h"),
        "digest.headline_fyi": "📮 macp digest — {n} alert(s), no action needed",
        "digest.empty_entry": "(empty entry)",
        "digest.merged": "+{n} more merged",
        "human.head.assign": "🙋 New assignment arrived",
        "human.head.query": "❓ A question needs your answer",
        "human.head.cancel": "🚫 Assignment cancelled",
        "human.head.wake": "🔔 Reminder to check in",
        "human.head.ping": "📡 Ping",
        "human.head.other": "✉️ A message arrived",
        "human.headline": "{head} — please take a look",
        "alert.reason": "reason: {reason}",
        "alert.account_switch": (
            "🔁 Claude account switched {frm} → {to} ({reason}) — "
            "re-dispatching on the new account from the next tick"),
        "alert.account_paused": (
            "⏸ No Claude account usable ({frm}: {reason}) — dispatch PAUSED. "
            "Lifts on its own after a window reset, a re-login or macp account use"),
        "alert.review_blocked": (
            "⛔ Pipeline stopped on an unmet precondition — "
            "meet it or decide whether to drop this task"),
        "alert.review_pr": "✅ Pipeline done · PR open (not merged) — review and merge it",
        "alert.vault_conflict_human": (
            "⚠️ Automatic retries did not clear a vault PR conflict — decide how to resolve it "
            "on the dashboard card"),
        "alert.review_result_no_pr": (
            "✅ Finished cleanly · no PR to merge (0 commits) — check the result and close the task"),
        "alert.review_failure": "❌ No PR · nothing to merge — the failure cause needs a look",
        "alert.result": "result: {hint}",
        "alert.no_pr_hint": "latest run of {task} under Worker/runs/",
        "alert.no_pr_hint_art": "{art} of the latest run of {task} under Worker/runs/",
        "alert.orphaned": (
            "🧨 {count} unpushed commit(s) from an earlier attempt were rewound — "
            "decide whether to restore or ignore them"),
        "alert.poison": (
            "🚧 Auto-retry stopped after {n} repeated failures — "
            "find the cause and handle it by hand"),
        "alert.recent_reason": "last reason: {note}",
        "alert.close_failed": (
            "🔒 Closing {slug} failed (mark_done=False) — md missing or CAS retries "
            "exhausted; the ledger and md may disagree, so check it"),
        "alert.timeout_park": (
            "⏱️ Parked after {n} consecutive stage timeouts — "
            "decide whether to split it further or run it as a long_job"),
        "alert.timeout_checkpointed": "work is checkpointed on the origin worker branch (not lost)",
        "alert.propagate": (
            "🔗 Upstream '{proj}' changed, so {n} downstream integration check(s) "
            "were created — check their results"),
        "alert.parent_complete": (
            "🧭 {n} parent task(s) have all subtasks finished but are still open — "
            "close them or add follow-up work"),
        "alert.human_ready": (
            "🙋 Your turn — every upstream task this one waited on is done"),
        "alert.human_ready_dep": "last upstream: {dep}",
        "alert.human_ready_next": "next: {next_action}",
        "alert.human_ready_ifthen": "If-Then: {if_then}",
        "alert.closed_unmerged": (
            "⚠️ delegate PR was closed without merging — "
            "decide whether to reopen, redo or drop it"),
        # orchestrator trace view (orchestrator/trace.py render())
        "trace.title": "# 🔎 trace — `{slug}`",
        "trace.summary": "> {n} run(s) · runs_dir `{runs_dir}` · read-only (changes no state)",
        "trace.latest.heading": "## Latest run",
        "trace.latest.no_runs": "- no runs (no `*-{slug}` directory at all)",
        "trace.latest.position": "- last of {n} run(s) ({n}/{n})",
        "trace.latest.none": "(none)",
        "trace.latest.provenance_heading": (
            "### Artifact provenance (judged from each file's own stamp, not stages.json)"),
        "trace.origin.own": "this run",
        "trace.origin.missing": "missing",
        "trace.origin.inherited": "- `{name}` ({stage}) — **inherited** ← `{detail}`",
        "trace.origin.foreign_author": (
            "- `{name}` ({stage}) — ⚠ **unknown origin**: the file's run_id is `{detail}` "
            "(a copy from before stamping existed, or a wrongly written run_id)"),
        "trace.origin.presumed_own": (
            "- `{name}` ({stage}) — no origin mark: **presumed written by this run** "
            "(an inheritance leaves a stamp — but for a run from before stamping "
            "this cannot be confirmed)"),
        "trace.verify.heading": (
            "## verify verdicts (⚠ verify is not inherited — a verdict stays only in "
            "its own run's directory)"),
        "trace.verify.no_verdict": "no verdict",
        "trace.verify.stale": " — ⚠ this verdict is from **before** the {after} later run(s)",
        "trace.verify.latest": " — verdict of the latest run",
        "trace.verify.line": "- run {i}/{n} `{run}`: **{verdict}**{stale}",
        "trace.verify.none": (
            "- no run left a verify.md (all {n} run(s)) "
            "— this task has never been verified"),
        "trace.ledger.heading": "## Assignment ledger",
        "trace.ledger.not_injected": "- ledger not consulted (no ledger injected)",
        "trace.ledger.no_assignment": (
            "- no assignment for `{slug}` (never assigned, or already cleaned up)"),
        "trace.ledger.stored": " (stored in the ledger as {state} — not a failure, retries automatically)",
        "trace.ledger.parked": (
            "- ⛔ the ledger row is **parked** — even when todo.db/`load_dispatchable` "
            "lists this task as a candidate, `dispatch()` returns None right away, "
            "before routing"),
        "trace.ledger.merged_exit": (
            "  - exit: the PR already merged — finish the remaining human step, then "
            "close the task md with `status: done`; on the next tick "
            "`reconcile_merged()` closes the row via the \"todo already closed\" path "
            "— no requeue needed (no hand edit of the ledger either)"),
        "trace.ledger.unpark": (
            "  - release: once the blocker is resolved, commit the task md change and "
            "reserve a resume with `python -m todo_system.cli resume <slug> --after-commit "
            "<sha>`; on the next tick `reconcile_resumes()` requeues it — no hand edit "
            "of the ledger needed"),
        "trace.ledger.long_job": "- long_job running",
        "trace.ledger.checkout_busy": (
            "- waiting for the checkout (another run is using the same checkout "
            "— retries automatically when it finishes)"),
        "trace.ledger.heavy_routed": (
            "- sent to heavy remote `{agent}` — comes back to `{fallback}` if it "
            "goes silent or offline"),
        "trace.ledger.rerouted_from": (
            "- rerouted: moved here from `{agent}` (reason {reason}, {ts}) — not a "
            "failure, refail_count unchanged"),
        "trace.ledger.run_dir": "- run_dir the ledger points at: `{run_dir}`",
        "trace.branch.heading": "## Branch · PR",
        "trace.branch.origin_unknown": "- exists on origin: unknown (git lookup failed — not a failure)",
        "trace.branch.origin_yes": "- exists on origin: yes",
        "trace.branch.origin_no": "- exists on origin: no (not pushed, or deleted after merge)",
        "trace.branch.pr_merged": "- PR: merged",
        "trace.branch.pr_open": "- PR: exists but not merged yet (open/closed)",
        "trace.branch.pr_unknown": "- PR: unknown (no gh / not authenticated / no PR — not a failure)",
        "triage.action.merge": "Merge",
        "triage.action.resume": "Resume",
        "triage.action.cancel": "Cancel",
        "triage.action.instruct": "Add instruction",
        "triage.action.answer": "Answer",
        "triage.hint.merge": "[Merge] = squash-merges the PR — the task closes on the next tick",
        "triage.hint.resume": (
            "[Resume] = runs the pipeline again from the start, on the branch already pushed"),
        "triage.hint.instruct": (
            "[Add instruction] = writes your line into the task md and runs it again with it"),
        "triage.hint.cancel": (
            "[Cancel] = closes the task as cancelled — the PR and the branch stay as they are"),
        "triage.hint.answer": "[Answer] = records the chosen answer in the task md",
        "triage.merged_blocked.reason": "The PR is already merged; only a human step is left",
        "triage.merged_blocked.advice": (
            "Finish that step, then close the task md with status: done and the next tick "
            "ends it — resuming would rerun work that already merged"),
        "triage.orphan_redelivery.reason": (
            "The runner restarted or went away mid-run, so the run was cut off — nothing for "
            "a person to decide"),
        "triage.orphan_redelivery.advice": (
            "[Resume] dispatches it again on the next tick and it picks up the pushed branch"),
        "triage.workflow_scope.reason": (
            "The push was refused: the gh token has no workflow scope for changes under "
            ".github/workflows"),
        "triage.workflow_scope.advice": (
            "Push and merge that branch from HQ, or approve gh auth refresh -s workflow on "
            "that machine, then [Resume]"),
        "triage.nonff_push.reason": (
            "The push was refused because the remote worker branch still holds an earlier "
            "run's commits (non-fast-forward)"),
        "triage.nonff_push.advice": (
            "Leave the old remote branch alone and push to a new branch such as "
            "worker/{slug}-r2, then open the PR (no force push) — [Add instruction] can say "
            "so and resume"),
        "triage.remote_no_pr.reason": (
            "It finished on remote runner {agent} without a PR — its artifacts are on that "
            "machine only"),
        "triage.remote_no_pr.advice": (
            "Remote runners lack the gh workflow scope, so pushes that touch "
            ".github/workflows get refused — push and merge the branch from HQ, or [Resume] "
            "to run it again"),
        "triage.human_misroute.reason": (
            "A worker task matched a human-owned pattern and went to a person"),
        "triage.human_misroute.advice": (
            "[Resume] routes it again, to a worker — if it lands on a person again, add the "
            "exact slug to the worker projects in registry.yaml"),
        "triage.reaped_off.reason": (
            "Paused (worker_mode: {mode}), so the runner skipped it and it was cleaned up as "
            "stale — it never ran"),
        "triage.reaped_off.advice": (
            "Nothing to do — set the md worker_mode to auto to run it, or [Cancel] to fold it"),
        "triage.ui_merge_hold.reason": (
            "The unverified-UI merge hold is abolished — a device check is not a merge "
            "condition"),
        "triage.ui_merge_hold.advice": "Verification passed, so [Merge]",
        "triage.ui_merge_hold.advice_nopr": "No mergeable PR was found — [Resume] to run it again",
        "triage.device_unverified.reason": (
            "It stopped with only a device or emulator check left — a device check is not a "
            "merge condition"),
        "triage.device_unverified.advice": "[Merge] and record the device check as not verified",
        "triage.device_unverified.advice_nopr": (
            "[Add instruction] saying to record the device check as not verified and go on, "
            "then it resumes"),
        "triage.review_pr.reason": "The PR is open and only the merge is left",
        "triage.review_pr.advice": "Review it and [Merge]",
        "triage.review_pr.reason_nopr": "The PR to merge could not be found",
        "triage.review_pr.advice_nopr": (
            "Is there a PR? — if the detail view shows one, merge it by hand; if not, [Resume] "
            "to run it again"),
        "triage.review_pr.reason_conflict": "The PR conflicts with main ({n} conflicting files)",
        "triage.review_pr.advice_conflict": (
            "Which side should the {n} conflicting files (first: {first}) follow? — [Add "
            "instruction] with how to resolve them (e.g. 'take main's side') and it runs again"),
        "triage.review_pr.reason_conflict_nofiles": "The PR conflicts with main",
        "triage.review_pr.advice_conflict_nofiles": (
            "Which side should the conflict follow? — the conflicting files were not recorded, "
            "see the PR in the detail view. [Add instruction] with how to resolve it"),
        "triage.review_pr.reason_verify": "Verification ended {verdict}, so it was not merged",
        "triage.review_pr.advice_verify": (
            "Failed check {check} — how should it be fixed? [Add instruction] and it runs again"),
        "triage.review_pr.reason_verify_unknown": "Verification ended {verdict}, so it was not merged",
        "triage.review_pr.advice_verify_unknown": (
            "verify.md's table names no failed check — read the latest run's verify.md in the "
            "detail view and [Add instruction] with how to fix it"),
        "triage.review_pr.reason_refused": "The merge was refused, so the PR is still open",
        "triage.review_pr.advice_refused": (
            "Refused because: {reason} — is that cause gone? Then [Resume]; to change course, "
            "[Add instruction]"),
        "triage.review_pr.reason_noverify": "There is no verification verdict, so it was not merged",
        "triage.review_pr.advice_noverify": (
            "Run it again to get it verified? — [Resume] runs the verify stage again too"),
        "triage.vault_conflict_retry.reason": (
            "The conflict comes from the vault's sync commits — nothing for a person to decide"),
        "triage.vault_conflict_retry.advice": (
            "The engine retries the rebuild and merge every {minutes} minutes — just wait. You "
            "hear again if {max} tries do not clear it"),
        "triage.rescope_pending.reason": "Too big for one stage, so a split plan is ready",
        "triage.rescope_pending.advice": "The next tick splits it automatically — just wait",
        "triage.timeout_park.reason": (
            "A stage timed out {n} times in a row — the work is checkpointed on the remote "
            "branch"),
        "triage.timeout_park.advice": (
            "Split it smaller or run it as a long_job — [Add instruction] can set the "
            "direction and resume"),
        "triage.blocked.reason": "Stopped on an unmet precondition",
        "triage.blocked.advice": (
            "Clear the blocker, then [Resume] — to change direction, [Add instruction]"),
        "triage.result_no_pr.reason": "Finished normally, but there is no PR to merge (0 commits)",
        "triage.result_no_pr.advice": (
            "Read the result: if work is left, [Add instruction] to run it again; if it is "
            "done, [Cancel] to fold it"),
        "triage.fallback.reason": "Why it stopped: {note}",
        "triage.fallback.reason_none": "No reason was recorded for the stop",
        "triage.fallback.advice": (
            "Check the latest run in the detail view — [Resume] to run it again"),
        "triage.gate.advice": (
            "An irreversible step is left (human_gate), so no button moves it on — do it by "
            "hand"),
        "triage.ev.note": "worker note: {note}",
        "triage.ev.blocked_on": "blocked on: {blocked_on}",
        "triage.ev.pr": "PR: {pr}",
        "triage.ev.pr_merged": "PR merged",
        "triage.ev.verify": "verify: {verdict} ({run})",
        "triage.ev.agent": "ran on: {agent}",
        "triage.ev.redelivered": "redelivery verdict: {verdict}",
        "triage.ev.workflow": "a push that changes .github/workflows needs the workflow scope",
        "triage.ev.nonff": "the remote branch is not an ancestor of the local HEAD",
        "triage.ev.remote_artifacts": "the artifacts are only in Worker/runs on the remote machine",
        "triage.ev.agent_human": "assigned to: {agent} (a person)",
        "triage.ev.pattern": "matched pattern: {pattern}",
        "triage.ev.worker_mode": "md worker_mode: {mode}",
        "triage.ev.reaped": "the runner skipped it without a reply; reaped as stale (reaped-stale)",
        "triage.ev.auto_merge_off": "auto_merge: false — set to wait for a human merge",
        "triage.ev.review_hold": "Report recommended a human review (review)",
        "triage.ev.rebase_conflict": "rebase conflict with a concurrent PR",
        "triage.ev.conflict_files": "{n} conflicting files: {files}",
        "triage.ev.vault_retry": "automatic retry {n}/{max}",
        "triage.ev.vault_retry_done": "still conflicting after {n} automatic retries",
        "triage.ev.timeouts": "{n} stage timeouts in a row",
        "triage.ev.refail": "failed again {n} times",
        "triage.ev.alert": "last alert: {kind}",
        "triage.ev.not_dispatchable": "md worker_mode is {mode}, so a resume would not dispatch it",
        "triage.ev.resume_reserved": "resume reserved — it dispatches again on the next tick",
        "triage.ev.human_gate": "human_gate: an irreversible step is left",
        "triage.ev.md_missing": "the task md is missing",
        "triage.result.merged": "Merged — the task closes on the next tick (within 5 minutes)",
        "triage.result.already_merged": "That PR is already merged — the next tick tidies the task up",
        "triage.result.pr_closed": "The PR is closed, so nothing was merged — reopen it or resume",
        "triage.result.pr_not_task": "That PR is not this task's, so nothing was merged",
        "triage.result.pr_lookup_failed": "Could not check the PR — check the gh login or the network",
        "triage.result.merge_conflict": (
            "Could not merge because of a conflict — [Add instruction] to ask for a rebase, "
            "then it resumes"),
        "triage.result.merge_failed": "Could not merge — open the details and check the PR",
        "triage.result.resumed": (
            "Resume reserved — it dispatches again on the next tick (within 5 minutes)"),
        "triage.result.resume_failed": (
            "Could not reserve the resume — the task file or its ledger row is missing"),
        "triage.result.cancelled": "Cancelled — the task is closed as cancelled and committed",
        "triage.result.done": "Closed as done — it leaves the list in a moment",
        "triage.result.instructed": (
            "Instruction recorded and resume reserved — it applies on the next tick"),
        "triage.result.instructed_no_resume": (
            "The instruction is committed, but the resume could not be reserved — press "
            "[Resume]"),
        "triage.result.vault_busy": "The vault is busy with another git operation — try again in a moment",
        "triage.result.vault_not_main": (
            "The vault checkout is not on main, so nothing can change now — try again in a "
            "moment"),
        "triage.result.md_missing": "The task file is missing, so nothing changed",
        "triage.result.md_untracked": "The task file is not committed yet — try again in a moment",
        "triage.result.md_changed": (
            "The task file kept changing, so nothing was written — try again in a moment"),
        "triage.result.commit_failed": "Could not commit, so the change was rolled back — check the vault",
        "triage.result.not_offered": "That is not available in the current state — refresh the page",
        "triage.result.bad_request": "The request was malformed",
        "triage.result.bad_text": "Write the instruction as one line of at most 500 characters",
        "triage.result.unknown_task": "No such task",
        "triage.result.internal": "Something went wrong — check the dashboard log",
        "triage.result.answered": (
            "Decision recorded: {choice} — the task stays open and its next action now says so"),
        "triage.result.answered_no_reply": (
            "The decision is committed, but the reply to the orchestrator could not be sent — "
            "check the dashboard log"),
        "triage.result.bad_option": "That option does not exist — refresh the page",
        "triage.result.bad_answer": "Write the answer as one line of at most 500 characters",
        "triage.result.answered_resume": (
            "Recorded: {choice} — the task is scheduled to carry on at the next tick "
            "(within 5 minutes)"),
        "triage.result.answered_no_resume": (
            "The answer is recorded, but the resume could not be scheduled — try again in a moment"),
        "triage.decision.reason": "Stopped on a choice a person has to make",
        "triage.decision.advice": (
            "Pick an answer above: it is recorded and the task carries on — [Cancel] to drop it"),
        "triage.decision.unparsed": (
            "Could not turn this into a question — the worker's own words are under Details"),
        "triage.blocked.advice_decision": (
            "Write an answer above: it is recorded and the task carries on — "
            "[Resume] to run it again as it is"),
        "triage.md.cancel": "- {today}: cancelled from the dashboard (user)",
        "triage.md.done": "- {today}: done — closed from the dashboard (user)",
        "triage.md.instruction": "- {today}: user instruction (dashboard): {text}",
        "triage.md.answer": "- {today}: decision (dashboard): {text}",
        "triage.md.answer_run": "- {today}: decision (dashboard): {text} — question: {question}",
        "triage.md.worker_decided": (
            "- {today}: worker decision (a reversible choice, so nobody was asked): {choice} — "
            "question: {question}{reason}"),
        "triage.md.worker_decided_reason": " · why: {reason}",
        "triage.md.answer_next": "Carry out the decision — {text}",
        "recur.md.created": "- {today}: created — recur from {prev}",
        "usage_value.title": "Usage vs results",
        "usage_value.basis": (
            "Counted from this host's run dirs — remote-runner runs and pruned run dirs are "
            "missing, so output tokens are a lower bound"),
        "usage_value.period.week": "Last 7 days",
        "usage_value.period.month": "This month",
        "usage_value.kind.discovery": "Discovery",
        "usage_value.kind.self": "macp self-improvement",
        "usage_value.kind.feature": "Feature",
        "usage_value.kind.bug": "Bug",
        "usage_value.kind.security": "Security",
        "usage_value.kind.research": "Research",
        "usage_value.kind.ops": "Ops",
        "usage_value.kind.other": "Other",
        "usage_value.cell": (
            "runs {runs} · merged PRs {merged} · done {done} · cancelled {cancelled} · "
            "failed {failed} · {per_merge} per merge"),
        "usage_value.cell_unmetered": " · {n} unmetered run(s)",
        "usage_value.total": "Total",
        "usage_value.col.row": "Project · kind",
        "usage_value.col.out": "Output tokens",
        "usage_value.col.runs": "Runs",
        "usage_value.col.merged": "Merged PRs",
        "usage_value.col.status": "Done/cancelled/failed",
        "usage_value.col.per_merge": "Tokens per merge",
        "usage_value.more_rows": "{n} more row(s) on the dashboard",
        "usage_value.no_runs": "no runs",
        # repo playbooks (playbooks.py): the keep/delete measure, one line a week
        "playbooks.brief_line": (
            "Repo playbooks — same-cause FAIL repeats / all FAILs (skip included), weekly, "
            "last {weeks} weeks: {cells}. If repeats do not fall over 4 weeks, delete the "
            "playbooks (`python -m todo_system.playbooks recurrence`)"),
        # lite mode (todo_system/lite.py): macp init | add | up | status
        "lite.common.no_vault": "no vault yet ({path}) — run `macp init` inside your git repository first",
        "lite.common.no_claude": "the Claude Code CLI `claude` is not on PATH — install it, then run `claude` once to log in",
        "lite.common.unexpected": "unexpected error — {kind}: {detail} ({where})",
        "lite.help.init": "create the vault ~/.macp/vault and check the login (writes nothing to your repository)",
        "lite.help.up": "dispatch tasks and run the worker (default: a foreground loop)",
        "lite.help.up_once": "handle what is queued now, once, then exit (no usage pacing)",
        "lite.help.up_service": "install the loop as one systemd --user unit",
        "lite.help.status": "show the vault, repository, credentials and tasks",
        "lite.help.add": "turn one sentence into a validated task file (no sentence: read the repository and propose tasks; numbers: pick)",
        "lite.help.dashboard": "serve the vault dashboard locally",
        "lite.help.memory": "manage this repository's .macp/memory/",
        "lite.help.usage": "usage: macp <command> [args...]\n\nGetting started (inside a git repository of yours):",
        "lite.help.task_cli": "Task CLI commands (need a vault):",
        "lite.help.no_vault": "The other commands (the task CLI: list, complete, resume ...) need a vault — run `macp init` first, or set MACP_VAULT_ROOT.",
        "lite.init.not_a_vault": "{path} exists but is not a macp vault (no Todo/items) — move it aside or set MACP_VAULT_ROOT to another place",
        "lite.init.no_template": "the vault template is missing: {path} — reinstall macp",
        "lite.init.git_failed": "could not make the first git commit in the vault {path} — check that git is installed",
        "lite.init.vault_created": "vault created: {path}",
        "lite.init.vault_exists": "vault already exists: {path}",
        "lite.init.no_repo": "not inside a git repository, so only the vault was prepared — run `macp add \"<one sentence: what should change>\"` inside your repository",
        "lite.memory.no_project": "error: not inside a .macp-managed project — this repository is registered by its first `macp add \"<task>\"` (`macp init` does not register it)",
        # files macp writes into the user's repository (macp/memory.py)
        "memory.index_intro": (
            "Context, decisions and facts needed to develop this project accumulate here. "
            "The `.macp/memory/` files are committed and pushed with the project repository, "
            "so another environment continues with the same context."),
        "memory.prelude": "Accumulated project development context, decisions and facts.",
        "memory.items_header": "## Memory files",
        "memory.agents_guide": (
            "This project is managed with MaestroACP (`macp`). When a meaningful decision, "
            "piece of context or gotcha comes up while you work, record it in `.macp/memory/` "
            "with `macp memory add <name> --content \"...\"` — it is committed with the "
            "project repository, so other environments and agents pick it up as is. "
            "(Registration and progress updates also work through the `/macp` slash command.)"),
        "lite.init.repo_untouched": "your repository is untouched: {repo} — it is registered when you add its first task",
        "lite.init.already_registered": "repository already registered: {repo}",
        "lite.init.claude_ok": "Claude Code answers: {model} ({source})",
        "lite.init.claude_unknown": "Claude Code did not answer — run `claude` once and log in",
        "lite.init.next": "next: macp add (reads the repository and proposes small tasks) — to hand one over yourself: macp add \"<one sentence: what should change>\"",
        "lite.add.usage": "usage: macp add \"<one sentence: what should change>\" | macp add (read the repository, propose tasks) | macp add <number…> (pick proposals)",
        "lite.add.no_repo": "not inside a git repository — run it inside the repository the task is for",
        "lite.add.registered": "first task here, so the repository is now registered: {repo}",
        "lite.add.changed": "  files changed in your repository (not committed): {files}",
        "lite.add.commit_hint": "  the worker sees committed work only — commit .macp/ and it reads the project memory too",
        "lite.add.clone_conflict": "{path} already holds a clone of another repository ({other}) — the worker would use it; move it aside first",
        "lite.add.dirty": "note: {repo} has uncommitted changes — the worker sees committed work only",
        "lite.add.ahead": "note: {n} local commit(s) are not pushed to origin — the worker sees pushed work only",
        "lite.add.asking": "asking Claude Code to write the task…",
        "lite.add.timeout": "Claude Code did not answer within {seconds}s — try again",
        "lite.add.not_logged_in": "Claude Code is not logged in — run `claude` once, log in, then try again",
        "lite.add.limit": "Claude Code hit its usage limit — try again once it resets",
        "lite.add.failed": "Claude Code exited with code {rc}: {detail}",
        "lite.add.not_json": "Claude Code's answer was not a task (JSON) — try again, or rephrase the sentence",
        "lite.add.schema": "the generated task is not valid ({field}: {problem}) — try again, or rephrase the sentence",
        "lite.schema.missing": "missing",
        "lite.schema.multiline": "not a single line",
        "lite.schema.too_long": "longer than {max} characters",
        "lite.schema.not_list": "not a list",
        "lite.schema.empty_item": "has an empty item",
        "lite.schema.bad_value": "value not allowed: '{value}'",
        "lite.schema.count": "needs {lo} to {hi} items",
        "lite.add.invalid": "the generated task failed validation, nothing was saved ({detail})",
        "lite.add.created": "task added: {slug} ({mode}) — {outcome}",
        "lite.add.file": "  file: {path}",
        "lite.add.warnings": "  {n} validation warning(s) — macp validate {slug}",
        "lite.add.took": "  model call: {seconds}s",
        "lite.add.next": "next: macp up --once",
        "lite.propose.asking": "reading the repository for small tasks… (read-only, nothing is changed)",
        "lite.propose.no_clone": "could not prepare the worker's clone to read ({repo}): {detail}",
        "lite.propose.no_commit": "{repo} has no commit to read yet — commit first",
        "lite.propose.not_json": "Claude Code's answer was not a list of proposals (JSON) — try again",
        "lite.propose.none": "no usable proposal came back (all {n} had evidence that could not be checked, or were too big) — try again, or hand one over with macp add \"<sentence>\"",
        "lite.propose.head": "small tasks found in this repository — nothing has been changed yet",
        "lite.propose.item": "  {n}. {title} — {mode} · ~{p50} · {touches}",
        "lite.propose.evidence": "     evidence: {text}",
        "lite.propose.why": "     why: {text}",
        "lite.propose.dropped": "  (left out {n} proposal(s) whose evidence could not be checked or that were too big)",
        "lite.propose.ask": "numbers to pick (space-separated, Enter = none): ",
        "lite.propose.hint": "to pick: macp add <number…> (numbers: {numbers}) — to hand one over yourself: macp add \"<sentence>\"",
        "lite.pick.no_list": "there are no proposals to pick — run macp add without a sentence first",
        "lite.pick.bad_number": "there is no proposal {n} — numbers you can pick: {numbers}",
        "lite.pick.not_numbers": "not a number: '{text}' — numbers you can pick: {hint}",
        "lite.pick.request": "proposal {n} from macp add — {why} (evidence: {evidence})",
        "lite.pick.left": "{n} proposal(s) not picked yet — macp add {numbers}",
        "lite.up.pushed": "branch {branch} copied into {repo}",
        "lite.up.dispatch": "== dispatch ==",
        "lite.up.worker": "== worker (this can take a few minutes) ==",
        "lite.up.collect": "== collect results ==",
        "lite.up.loop": "macp up: mailbox every {poll}s, tick every {tick}s — Ctrl-C stops it",
        "lite.up.cycle_error": "error in this cycle (the loop goes on): {kind}: {detail}",
        "lite.up.stopped": "macp up: stopped",
        "lite.up.busy": "another `macp up` is already running ({holder}) — it will handle this",
        "lite.service.no_renderer": "the unit renderer is missing: {path}",
        "lite.service.unsupported": "systemd --user is not available here — run `macp up` in a terminal instead",
        "lite.service.wrote": "unit file: {path}",
        "lite.service.systemctl_failed": "`{cmd}` failed: {detail}",
        "lite.service.enabled": "enabled: {unit} (logs: the vault's logs/)",
        "lite.service.path_hint": "note: {dir} is not on the service PATH — add it to PATH in {env}",
        "lite.service.linger": "to keep it running after you log out: loginctl enable-linger",
        "lite.service.stop": "to stop it: systemctl --user disable --now {unit}",
        "lite.status.review_pr": "waiting for your review — PR: {url}",
        "lite.status.review_local": "waiting for your review — branch {branch} in {repo}: look with `git diff ...{branch}`, merge it, then `macp complete {slug}`",
        "lite.status.review_branch": "waiting for your review — remote branch {branch}: open a PR or merge it, then `macp complete {slug}`",
        "lite.status.empty": "no task has run yet",
        "lite.status.tasks": "tasks:",
        "lite.status.vault": "vault: {path}",
        "lite.status.repo": "repository: {repo} (registered)",
        "lite.status.no_repo": "repository: (not inside a registered repository)",
        "lite.status.auth": "Claude Code credentials: {source}",
        "lite.status.auth_none": "Claude Code credentials: no login found — run `claude` once to log in",
        "lite.auth.none": "no saved login found",
        "lite.status.row": "{label}: {title} ({slug})",
        "lite.help.up_verbose": "show the engine's detailed output (tick counters, mailbox, ledger states) as it comes",
        "lite.up.sent": "sent {n} task(s) to the worker",
        "lite.up.nothing_sent": "no task is waiting for the worker — add one with `macp add \"<one sentence>\"`",
        "lite.up.working": "the worker is working on “{title}”…",
        "lite.up.working_for": "the worker is working on “{title}”… ({elapsed})",
        "lite.up.working_n": "the worker takes them one at a time ({n} tasks)",
        "lite.up.finished": "the worker finished ({elapsed})",
        "lite.up.elapsed_s": "{s}s",
        "lite.up.elapsed_m": "{m}m {s}s",
        "lite.up.tick_failed": "dispatch failed with code {rc} — the engine's reason is above",
        "lite.up.worker_rc": "the worker exited with code {rc} — `macp up --once --verbose` shows the details",
        "lite.state.review": "waiting for your review",
        "lite.state.done": "done",
        "lite.state.question": "needs your answer — the worker asks",
        "lite.state.blocked": "blocked — something outside the run has to change",
        "lite.state.failed": "failed",
        "lite.state.running": "in progress",
        "lite.state.queued": "waiting for the worker",
        "lite.result.head": "result: {title} ({slug})",
        "lite.result.status": "  status: {label}",
        "lite.result.pr": "  pull request: {url}",
        "lite.result.branch_local": "  branch: {branch} in {repo}",
        "lite.result.branch_remote": "  branch: {branch} (pushed to {repo})",
        "lite.result.changes": "  changes: {summary}",
        "lite.result.more": "… and {n} more",
        "lite.result.summary": "  summary: {text}",
        "lite.result.next": "  next:",
        "lite.result.next_pr": "review and merge the pull request: {url}",
        "lite.result.why": "  why: {text}",
        "lite.result.question": "  question: {text}",
        "lite.result.record": "  run record: {path}",
        "lite.result.retry": "  it runs again on the next `macp up` — if the reason is in the task, fix it first: {path}",
        "lite.result.criteria": "  done when: {n} condition(s) written down before the work",
        "lite.result.self_check": "  checked: self-check — the worker ran it itself: {text}",
        "lite.result.self_check_none": "  checked: self-check — the worker left no record of the checks it ran",
        "lite.result.verified": "  checked: independent verification — a separate verify session judged each condition",
        "lite.result.verify_failed": "  verification: did not pass — a separate verify session held it back",
        "lite.result.held_on": "  conditions it did not meet:",
        "lite.result.stages": "  this run: {n} stage(s)",
        "lite.result.time": "  time: {elapsed}",
        "lite.result.time_turns": "  time: {elapsed} · {turns} turns",
        "lite.usage.session": "5-hour window {pct}",
        "lite.usage.weekly": "week {pct}",
        "lite.usage.sep": " · ",
        "lite.usage.line": "usage: {now} — `macp up` keeps running until the pace line ({line}), then stops starting new work",
        "lite.usage.now": "usage: {now}",
        "lite.usage.blocked": "usage: {now} — ahead of the pace line; `macp up` would start no new work until {until} (`--once` runs regardless)",
        "lite.verdict.pass": "passed",
        "lite.verdict.fail": "not met",
        "lite.verdict.unverified": "not checked",
        "lite.status.head": "{title} ({slug})",
        # `cli queue` (cli.py cmd_queue)
        "queue.head": "Queue ({n})",
        "queue.col_reason": "REASON",
        "queue.none": "(none)",
        "queue.upcoming": "⏳ Before start date ({n})",
        "queue.blocked": "🔗 Waiting on prerequisites ({n})",
        "queue.deps_done": "(prerequisites done)",
        # `cli now` / `cli focus` notes (cli.py render_now_markdown / render_focus_markdown_sqlite)
        "now.title": "⚡ NOW (the one task to do now)",
        "now.empty": "No open task to work on.",
        "now.no_next_action": "(next_action not set)",
        "now.no_subtask": "(no open subtask left)",
        "now.no_if_then": "(if_then not set)",
        "focus.none": "none",
        "focus.worker_excluded": (
            "worker_mode: auto/delegate tasks are left out of the human sections — see "
            "the separate section below or the Dashboard's worker agent section"
        ),
        "focus.worker_section": "🤖 Worker queue (no human action needed, unqueued tasks included)",
        # why an expected auto-merge did not land (stages.merge_blocker_note), the
        # missing-branch note (stages.branch_not_on_origin_note), the remote park
        # diagnosis (orchestrator._explain_remote_park) and the failed-run PR body
        # (runner._publish_failed_external_delegate)
        "runner.merge_blocker.timeout": (
            "checks did not finish within the time cap — merge held, nothing verified "
            "(the runner ran short of time, not a code defect)"
        ),
        "runner.merge_blocker.conflict": "PR conflict — it overlaps the default branch and was not merged",
        "runner.merge_blocker.red_check": "check failed — a failing check kept it from merging",
        "runner.merge_blocker.perm": "no permission — gh pr merge was refused",
        "runner.merge_blocker.older_pr": "the merged PR is older than this run — this run's work is not merged yet",
        "runner.merge_blocker.unknown": "cause unknown (nothing recorded whether a conflict, a failed check or permissions)",
        "runner.branch_not_on_origin": "branch is not on origin — the runner's push failed",
        "runner.env_missing_tools": (
            "runner environment: {agent} lacks {tools} — a test failure may be the "
            "host's, re-verify on the dispatching host"
        ),
        "runner.failed_pr_lead": "This run failed — not auto-merged.",
        # why a queued task is not out yet (orchestrator _wait_text / _slot_text)
        "wait.paused": "PAUSED — stopped by hand",
        "wait.usage_hold": "usage HOLD — {hold}",
        "wait.budget": "daily run budget reached ({runs}/{budget})",
        "wait.poison": "repeated failures — quarantined on the next tick",
        "wait.poll": "waiting to re-check — {clock}",
        "wait.cooldown": "failure cooldown — retry at {clock} (↻{n})",
        "wait.capacity": "capacity retry wait — {clock}",
        "wait.checkout_busy": "`{holder}` is running in the same checkout ({label}); reason: {reason}",
        "wait.gradle_cap": "gradle concurrent build cap {cap} reached ({n} running)",
        "wait.gradle_cap_sweep": "gradle concurrent build cap {cap} reached ({n} counting the beta build)",
        "wait.low_memory": "{free}MB of memory free — the build starts at {floor}MB or more",
        "wait.host_in_use": "someone is using this computer (last sign {minutes} min ago) — waits until {clock} at most",
        "wait.next_tick": "dispatched on the next tick",
        "wait.next_tick_remote": "dispatched to remote `{agent}` on the next tick",
        "wait.slot_silent": "`{agent}` slot heartbeat missing ({minutes} min) — assigned once the runner reports again",
        "wait.no_slot": "`{agent}` has no free slot ({used}/{cap} in use)",
        # unit failure page + recovery line (unit_health.py)
        "unit_health.recovered": "unit-health: {unit} recovered — succeeded after {streak} failures in a row ({minutes} min)",
        "unit_health.line": "• {unit}: {streak} failures in a row ({minutes} min) · steps {stages} · last error: {err}",
        "unit_health.headline": "🤖⚠️ macp unit keeps failing: {names} — check the logs on the host",
        # orphaned index.lock self-heal (worker.heal_stale_index_lock)
        "lock_heal.young": "{label}: index.lock present ({minutes} min old, under 1 h) — left in place",
        "lock_heal.git_unknown": "{label}: stale index.lock — cannot check for git processes, left in place",
        "lock_heal.git_running": "{label}: stale index.lock — git is running in this repository, left in place",
        "lock_heal.deleted": "{label}: orphaned index.lock deleted ({hours} h old, no git running) — {lock} · retrying the pull",
        "lock_heal.failed": "{label}: index.lock check failed — {exc}",
        # app log ingest refusal alert (applog.compose_ingest_alert)
        "applog.alert": "📵 app log upload refused (HTTP {code}): {hint} · once per kind per 6 h",
        "applog.hint.auth": "app log token wrong or missing — check MACP_APPLOG_TOKEN in the beta build (may be an outside scan)",
        "applog.hint.bad_payload": "malformed batch — check the app log uploader's version and format",
        "applog.hint.too_large": "batch too large — check the app log uploader's batch size",
        "applog.hint.default": "upload failed — check the dashboard journal",
        # Todo/Metrics.md, the page orchestrator/metrics.py renders and prints
        "metrics.title": "📊 Autonomous system metrics",
        "metrics.lead": "Does this system pay for itself? The rework rate is the main quality signal.",
        "metrics.throughput": "Throughput",
        "metrics.ledger": "ledger done: {done} · failed: {failed} · in progress: {active}",
        "metrics.reliability": "Reliability (how smoothly runs go)",
        "metrics.retried": "needed a retry (attempts>1): {n}",
        "metrics.refailed": "tasks dispatched again after a failure: {n} ({total} re-dispatches in total)",
        "metrics.fail_ratio": "failure rate (failed/(done+failed)): **{ratio}**",
        "metrics.cost": "Cost proxy",
        "metrics.stage_runs": (
            "stage runs (≈ claude -p calls): **{n}** ({runs} run_dirs, ~{per_task} stages per task)"),
        "metrics.single_call": (
            "a single-shot run is one call per task → {n} stages cost ~{n}x. Room for right-sizing."),
        "metrics.rework": "Rework proxy (quality signal — lower is better)",
        "metrics.ci_fix": "ci-fix tasks (the work before them broke CI): {n}",
        "metrics.reverts": "vault reverts (merges taken back): {n}",
        "metrics.rework_ratio": "**rework rate ≈ {ratio}** ((ci-fix+revert)/done)",
        "metrics.rework_external": (
            "rework in other repositories (fixes after a merge) is not measured here — track it separately."),
        "metrics.reading": "Reading the numbers",
        "metrics.reading_now": "failure rate {fail} · rework {rework} · {per_task} stages per task.",
        "metrics.reading_hint": (
            "failure rate up: flaky tests or model quality; rework up: too little verification "
            "(CI alone is not enough); stages per task up: overspending."),
        "metrics.breakdown": "Pipeline breakdown by stage",
        "metrics.breakdown_note": (
            "Routing and rework cover the whole ledger (**{ledger} rows**); stage calls, bytes and "
            "verdicts cover the run_dirs on this disk (**{runs}**; `Worker/runs/` is gitignored and "
            "gets cleaned up, so this is not the full history)."),
        "metrics.routing": "Routing (worker_mode × result)",
        "metrics.stage_calls": "Calls and re-read input per stage (artifact bytes)",
        "metrics.stage_call_row": "{stage}: {calls} calls · {bytes} bytes",
        "metrics.verdicts": "Verify verdicts",
        "metrics.none": "none",
        "metrics.redispatch": "Repeat dispatches · rework",
        "metrics.redispatch_row": "run_dirs {runs} / distinct slugs {slugs} / tasks run more than once {again}",
        "metrics.ledger_rework": (
            "ledger rework: retried (attempts>1) {retried} · refail>0 {refailed} · "
            "refails in total {total} · ci-fix {ci_fix}"),
        "metrics.usage": "Token usage per stage (stages.json `usage`)",
        "metrics.usage_none": "no run_dir has recorded usage yet (run_dirs in the sample: {runs})",
        "metrics.usage_note": (
            "{with_usage} of {runs} run_dirs carry usage — the ones from before it was recorded are "
            "left out. Quota = input + cache_creation + output (cache_read left out). Cost is the "
            "CLI's estimate at API list prices, not a bill."),
        "metrics.usage_head": (
            "| stage | N | unavailable | quota Σ (median) | input Σ (median) | output Σ (median) "
            "| cache_creation Σ (median) | cache_read Σ (median) | estimated cost Σ |"),
        "metrics.lower_bound": (
            "at least this much was spent by stages cut off at the time limit (not in the sums and "
            "medians above): {n} stage run(s) · output at least {tokens} ({by_stage})"),
        "metrics.lower_bound_stage": "{stage} ×{n} {tokens}",
        # last line of `cli new` for a task a person does (cli.cmd_new)
        "new.next_person": (
            "Fill in `## At a glance` (the summary the dashboard shows first) and "
            "outcome / next_action / if_then, then run: import-md"),
        # head of a new manual-session journal (session_log.cmd_log)
        "session_log.intro": (
            "> Work a person or another agent did by hand, **outside** the macp worker automation. "
            "`todo_system.session_log` appends a checkpoint each time it is called."),
        # past records handed to a run or a session (orchestrator/related_context.py, recall.py)
        "related.personal_mark": "personal — do not copy into a public repository, a PR or anywhere outside",
        "related.title": "Related past records — {slug}",
        "related.no_slug": "(no slug)",
        "related.intro": (
            "The engine picked this list **before** the run started. It holds **metadata only** — no\n"
            "excerpt of any document. If you need more, read the `source` path below; a stage that has\n"
            "the `macp-recall` command can also search with `macp-recall \"<question>\"`. When this file\n"
            "does not exist, the engine could not make it; that is not a failure, so carry on."),
        # task frontmatter validation (task_validate.validate_frontmatter → cli validate / macp add)
        "validate.plain_summary": (
            "a task for a person has no plain summary; start the body with `## At a glance` "
            "(2-4 bullets: what this is, why, what to do) — the dashboard shows it first"),
        "validate.plain_summary_empty": (
            "the `## {heading}` section is still empty; fill it in "
            "(2-4 bullets: what this is, why, what to do) — the dashboard shows it first"),
        "validate.agent_step": (
            "a person's task holds work an agent does: \"{step}\". Move it to a worker task of its "
            "own — preparation is something this task waits for with `depends_on`; work that "
            "comes after waits for this task"),
        "validate.not_yet": (
            "the summary says there is nothing to do for now. Write it for the moment their turn "
            "comes — the dashboard shows what it waits for from `depends_on` / `not_before`"),
        "validate.keystore_no_keytool": (
            "the spec body mentions a keystore/signing but allowed_tools has no keytool. "
            "At the release-signing step the worker falls back to a debug key and Verify "
            "sends the run back with blocked_on (the macp-dashboard-android-1-app case) — "
            "add Bash(keytool:*)."
        ),
        "validate.ci_dependency": (
            "the wording relies on GitHub Actions/CI. Actions is not used in any project "
            "(Decisions/2026-09-11-no-github-actions-local-release-lane), so write the "
            "local command Verify will run instead. If the user explicitly asked for "
            "Actions on this project, add `ci: actions`."
        ),
        "validate.touches_glob": "{glob}: the filename component has a wildcard, so the dispatcher (_static_prefix) {reach}",
        "validate.touches_glob.reach_prefix": (
            "reads it as the static prefix `{prefix}` — it overlaps everything under "
            "`{prefix}` (sibling files included) and runs serialised. For a directory, "
            "write `{prefix}/**`; otherwise list the file paths one by one."
        ),
        "validate.touches_glob.reach_root": (
            "reads its static prefix as the empty string — it overlaps every task on "
            "the same repo and runs serialised. Write paths relative to the repo root."
        ),
        "validate.touches_missing": (
            "repo task without touches — the dispatcher cannot judge overlap "
            "(`overlap undetermined (no touches)`), so it always runs serialised "
            "against the other tasks on the same repo. List the path globs this task "
            "will change (e.g. `src/feature/**`)."
        ),
        "validate.location_not_text": (
            "must be one line of text (e.g. `location: \"12 Example Street, 5th floor\"`); "
            "calendar sync ignores {kind} values, so the event "
            "gets no location."
        ),
    },
}

# Dashboard page fragments (scripts/macp_dashboard.py): the page template carries
# an ``@@key@@`` marker wherever it used to carry Korean text, and
# ``render_html(lang)`` fills them from this table. Unlike ``MESSAGES`` these are
# raw fragments, not ``str.format`` templates; they sit inside markup, JS string
# literals and comments, so a value never adds a quote, bracket or brace its ko
# counterpart lacks (``tests/test_i18n.py`` checks this). An en value may be
# empty where English needs no word (the ``건`` counter suffix). No ko fallback:
# a key missing from a language renders as the key itself.
DASHBOARD: dict[str, dict[str, str]] = {
    "ko": {
        "dash.html.lang": "ko",
        "dash.js.locale": "ko-KR",
        # header + first screen
        "dash.html.subtitle": "실행 현황",
        "dash.html.theme_aria": "테마 전환 (자동/라이트/다크)",
        "dash.js.theme_auto": "◐ 자동",
        "dash.js.theme_light": "☀ 라이트",
        "dash.js.theme_dark": "🌙 다크",
        "dash.html.decide": "결정·급한 것",
        "dash.html.in_progress": "실행 중",
        "dash.html.projects": "프로젝트",
        "dash.html.more": "더보기",
        "dash.html.on_hold": "보류",
        "dash.html.to_decide": "결정할 것 · 🔥 급한 것",
        "dash.html.life": "현생 (여유 있음)",
        "dash.html.dev": "개발 프로젝트 (사람 몫)",
        "dash.html.blocked": "선행 대기",
        "dash.html.later": "시작일 전",
        "dash.html.broken": "깨진 것",
        "dash.html.queue": "대기 중",
        "dash.html.system": "시스템 상세",
        "dash.html.history": "이력 (실행·태스크)",
        "dash.html.agents": "에이전트 (러너)",
        "dash.html.by_mode": "오픈 태스크 (worker_mode별)",
        "dash.html.deps": "크로스-프로젝트 의존성",
        "dash.html.footer": "자동 새로고침 3초",
        "dash.html.back": "뒤로 (Esc)",
        "dash.html.detail": "상세",
        "dash.html.reload": "새로고침",
        # script
        "dash.js.copy_id": "task id 복사:",
        "dash.js.project": "프로젝트:",
        "dash.js.now": "지금",
        "dash.js.hours": "시간",
        "dash.js.minutes": "분",
        "dash.js.why_parked": "검토대기",
        "dash.js.why_owned": "결정필요",
        "dash.js.why_todo": "직접 할 일",
        "dash.js.why_manual": "수동",
        "dash.js.why_backlog": "미설정",
        # ledger state badges (raw state in the tooltip); in_progress reuses dash.html.in_progress
        "dash.js.st_done": "완료",
        "dash.js.st_failed": "실패",
        "dash.js.st_deferred": "연기됨",
        "dash.js.st_accepted": "접수됨",
        "dash.js.st_awaiting_human": "사람 대기",
        "dash.js.capacity": "사용 한도",
        "dash.js.from": "부터",
        "dash.js.last_activity": "최근 활동",
        "dash.js.latest_of": "(run·ledger·md·session 중 최신)",
        "dash.js.ago": " 전",
        "dash.js.agent_game": "게임 중",
        "dash.js.agent_game_since": "{since}부터",
        "dash.js.agent_btn_game": "게임 모드",
        "dash.js.agent_btn_work": "작업 재개",
        "dash.js.agent_mode_failed": "모드 변경 실패",
        # triage card (attention / parked rows): the card's own sentences come from the server
        "dash.js.tri_sending": "처리 중…",
        "dash.js.tri_net_fail": "요청을 보내지 못했어요 — 연결을 확인하세요",
        "dash.js.tri_send": "보내기",
        "dash.js.tri_placeholder": "지시 한 줄 (500자 이하)",
        "dash.js.tri_need_text": "지시를 한 줄 적어 주세요",
        # decision card (human rows): question and options come from the server
        "dash.js.dec_placeholder": "직접 답 한 줄 (500자 이하)",
        "dash.js.dec_need_text": "답을 한 줄 적어 주세요",
        "dash.js.dec_recommended": "권장",
        "dash.js.dec_reason": "권장 이유",
        "dash.js.dec_detail": "자세히",
        "dash.js.done": " 완료",
        "dash.js.qw_next_tick": "다음 틱",
        "dash.js.qw_checkout_busy": "리포 사용중",
        "dash.js.qw_gradle_cap": "빌드 상한",
        "dash.js.qw_low_memory": "메모리 부족",
        "dash.js.qw_host_in_use": "사람이 사용 중",
        "dash.js.qw_budget": "예산",
        "dash.js.qw_retry": "재시도 대기",
        "dash.js.qw_no_slot": "슬롯 대기",
        "dash.js.qw_assigned": "배정됨",
        "dash.js.deps_done": "선행 완료 — 언블락 대기",
        "dash.js.count": "건",
        "dash.js.none": "없음",
        "dash.js.less": "접기",
        "dash.js.ws_budget": "예산 도달",
        "dash.js.ws_running": "워커 실행중",
        "dash.js.ws_running_hs": "실행중",
        "dash.js.ws_post_run": "후처리 중",
        "dash.js.ws_post_run_hs": "후처리",
        "dash.js.ws_serial": "직렬 대기",
        "dash.js.ws_serial_hs": "직렬대기",
        "dash.js.ws_idle": "유휴",
        "dash.js.account": "계정:",
        "dash.js.slots": "슬롯",
        "dash.js.hold_release": "HOLD 해제",
        "dash.js.later": " 뒤",
        "dash.js.hold_next_guard": "다음 guard 틱에 해제 예정",
        "dash.js.tasks_running": "태스크 실행 중",
        "dash.js.hold_overdue": "예정 시각 지남 — 다음 guard 틱에 해제",
        "dash.js.hold_unknown": "시각 미상",
        "dash.js.usage_data": "usage 데이터",
        "dash.js.min_ago_stale": "분 전 (stale)",
        "dash.js.last_update": "마지막 갱신",
        "dash.js.nothing_urgent": "지금 결정하거나 급하게 할 일 없음 ✓",
        "dash.js.no_projects": "진행 중인 프로젝트 없음",
        "dash.js.nothing_attention": "깨진 것 없음 ✓",
        "dash.js.no_active": "지금 실행 중인 태스크 없음",
        "dash.js.queue_empty": "대기 중인 태스크 없음",
        "dash.js.no_deps": "선언된 크로스-프로젝트 의존성 없음",
        "dash.js.outcome": "완료 조건",
        "dash.js.next_action": "다음 행동",
        "dash.js.worker_note": "워커 메모",
        "dash.js.task_detail_link": "태스크 상세 →",
        "dash.js.truncated": "서버 상한에서 잘림",
        "dash.js.no_artifacts": "산출물 없음",
        "dash.js.tail_only": "끝부분만",
        "dash.js.no_runlog": "run.log 없음",
        "dash.js.runs": "실행",
        "dash.js.run_detail": "실행 상세",
        "dash.js.task_detail": "태스크 상세",
        "dash.js.loading": "불러오는 중…",
        "dash.js.run_not_found": "실행 기록을 찾을 수 없음",
        "dash.js.task_not_found": "태스크를 찾을 수 없음",
        "dash.js.load_failed": "불러오기 실패 — ↻로 다시 시도",
        "dash.js.glance": "한눈에",
        "dash.js.my_todo": "내가 할 일",
        "dash.js.rep_mine": "읽을 보고서",
        "dash.js.rep_other": "관련 문서",
        "dash.js.rep_open": "보고서 전체 보기",
        "dash.js.rep_not_plain": "쉬운 요약이 없는 보고서라 첫 요약을 그대로 옮겼어요.",
        "dash.js.result": "나온 결과",
        "dash.js.result_open": "이 실행 자세히 보기",
        "dash.js.waits_for": "먼저 끝나야 하는 일",
        "dash.js.record": "지난 기록",
        "dash.js.record_auto": "자동으로 남은 기록",
        "dash.js.tech": "기술 정보",
        "dash.js.updated": "고친 날",
        "dash.js.doc_detail": "보고서",
        "dash.js.doc_not_found": "보고서를 찾을 수 없음",
        "dash.js.copied": "복사됨",
        "dash.js.disconnected": "연결 끊김",
        # comments served inside the page
        "dash.cmt.status": "현재 상태 (idle/실행중/PAUSED/usage HOLD)",
        "dash.cmt.action_counts": "결정·급한 것 · 깨진 것 · 실행 중",
        "dash.cmt.projects": "진행 중인 프로젝트 (최상위 부모 태스크)",
        "dash.cmt.human": "내가 결정할 것 (사람 몫)",
        "dash.cmt.broken": "깨진 것 (실패, 엔진이 스스로 이어 가는 멈춤)",
        "dash.cmt.active": "지금 실행 중",
        "dash.cmt.queue": "큐: 디스패치 대기 순서·사유 (서버 판정, 읽기 전용). 기본 접힘, 그룹 폴딩 없음.",
        "dash.cmt.system_1": "이하 이력·참고·계측: 기본 접힘 '시스템 상세' 한 카드로 합침. 안의 기존",
        "dash.cmt.system_2": "는 중첩으로 보존(id·cnt-* 앵커 불변). runs 는 '이력'에",
        "dash.cmt.system_3": "흡수되므로 cnt-runs/#runs 는 숨긴 자리표시로만 남긴다.",
        "dash.cmt.runs_placeholder": "id 보존용 자리표시(runs 는 이력에 흡수됨)",
        "dash.cmt.hide_broken": "깨진 것 0건이면 카드 자체 숨김",
        "dash.html.graph_link": "그래프",
        "dash.graph.title": "그래프 메모리",
        "dash.graph.back": "← 대시보드",
        "dash.graph.search_ph": "제목·slug 검색",
        "dash.graph.as_of": "기준일",
        "dash.graph.now": "현재",
        "dash.graph.load_failed": "불러오지 못했어요",
        "dash.graph.unavailable": "Memory/relations.sqlite 가 없어요. `python -m todo_system.graph_memory scan` 을 먼저 실행하세요.",
        "dash.graph.empty": "이 시점에 유효한 관계가 없어요.",
        "dash.graph.nodes": "노드",
        "dash.graph.edges": "관계",
        "dash.graph.truncated": "개 생략(연결 적은 순)",
        "dash.graph.links": "개 연결",
        "dash.graph.none": "연결 없음",
        "dash.graph.kind_task": "할 일",
        "dash.graph.kind_decision": "결정 기록",
        "dash.graph.kind_entity": "엔티티",
        "dash.graph.kind_episode": "에피소드",
        "dash.graph.kind_note": "노트",
        "dash.graph.kind_ref": "참조(파일 없음)",
    },
    "en": {
        "dash.html.lang": "en",
        "dash.js.locale": "en-US",
        "dash.html.subtitle": "live status",
        "dash.html.theme_aria": "Toggle theme (auto/light/dark)",
        "dash.js.theme_auto": "◐ auto",
        "dash.js.theme_light": "☀ light",
        "dash.js.theme_dark": "🌙 dark",
        "dash.html.decide": "Decide·urgent",
        "dash.html.in_progress": "Running",
        "dash.html.projects": "Projects",
        "dash.html.more": "More",
        "dash.html.on_hold": "On hold",
        "dash.html.to_decide": "To decide · 🔥 urgent",
        "dash.html.life": "Life (no rush)",
        "dash.html.dev": "Dev projects (human-owned)",
        "dash.html.blocked": "Waiting on prerequisites",
        "dash.html.later": "Before start date",
        "dash.html.broken": "Broken",
        "dash.html.queue": "Waiting",
        "dash.html.system": "System details",
        "dash.html.history": "History (runs·tasks)",
        "dash.html.agents": "Agents (runners)",
        "dash.html.by_mode": "Open tasks (by worker_mode)",
        "dash.html.deps": "Cross-project dependencies",
        "dash.html.footer": "Auto-refresh 3s",
        "dash.html.back": "Back (Esc)",
        "dash.html.detail": "Details",
        "dash.html.reload": "Reload",
        "dash.js.copy_id": "copy task id:",
        "dash.js.project": "project:",
        "dash.js.now": "now",
        "dash.js.hours": "h",
        "dash.js.minutes": "m",
        "dash.js.why_parked": "review",
        "dash.js.why_owned": "decide",
        "dash.js.why_todo": "to do",
        "dash.js.why_manual": "manual",
        "dash.js.why_backlog": "unset",
        "dash.js.st_done": "done",
        "dash.js.st_failed": "failed",
        "dash.js.st_deferred": "deferred",
        "dash.js.st_accepted": "accepted",
        "dash.js.st_awaiting_human": "awaiting human",
        "dash.js.capacity": "capacity",
        "dash.js.from": "~",
        "dash.js.last_activity": "last activity",
        "dash.js.latest_of": "(latest of run·ledger·md·session)",
        "dash.js.ago": " ago",
        "dash.js.agent_game": "in game",
        "dash.js.agent_game_since": "since {since}",
        "dash.js.agent_btn_game": "Game mode",
        "dash.js.agent_btn_work": "Resume work",
        "dash.js.agent_mode_failed": "Mode change failed",
        "dash.js.tri_sending": "Working…",
        "dash.js.tri_net_fail": "Could not send the request — check the connection",
        "dash.js.tri_send": "Send",
        "dash.js.tri_placeholder": "One-line instruction (max 500 chars)",
        "dash.js.tri_need_text": "Write a one-line instruction first",
        "dash.js.dec_placeholder": "One-line answer (max 500 chars)",
        "dash.js.dec_need_text": "Write a one-line answer first",
        "dash.js.dec_recommended": "recommended",
        "dash.js.dec_reason": "Why recommended",
        "dash.js.dec_detail": "Details",
        "dash.js.done": " done",
        "dash.js.qw_next_tick": "next tick",
        "dash.js.qw_checkout_busy": "repo busy",
        "dash.js.qw_gradle_cap": "build cap",
        "dash.js.qw_low_memory": "low memory",
        "dash.js.qw_host_in_use": "in use",
        "dash.js.qw_budget": "budget",
        "dash.js.qw_retry": "retry wait",
        "dash.js.qw_no_slot": "no slot",
        "dash.js.qw_assigned": "assigned",
        "dash.js.deps_done": "prerequisites done — awaiting unblock",
        "dash.js.count": "",
        "dash.js.none": "none",
        "dash.js.less": "Less",
        "dash.js.ws_budget": "budget reached",
        "dash.js.ws_running": "worker running",
        "dash.js.ws_running_hs": "running",
        "dash.js.ws_post_run": "post-processing",
        "dash.js.ws_post_run_hs": "post-run",
        "dash.js.ws_serial": "waiting in series",
        "dash.js.ws_serial_hs": "serial",
        "dash.js.ws_idle": "idle",
        "dash.js.account": "account:",
        "dash.js.slots": "slots",
        "dash.js.hold_release": "HOLD release:",
        "dash.js.later": "",
        "dash.js.hold_next_guard": "releases on the next guard tick",
        "dash.js.tasks_running": "task(s) running",
        "dash.js.hold_overdue": "past due — releases on the next guard tick",
        "dash.js.hold_unknown": "time unknown",
        "dash.js.usage_data": "usage data",
        "dash.js.min_ago_stale": "m old (stale)",
        "dash.js.last_update": "last update",
        "dash.js.nothing_urgent": "nothing to decide or do urgently ✓",
        "dash.js.no_projects": "no projects in progress",
        "dash.js.nothing_attention": "nothing broken ✓",
        "dash.js.no_active": "no task running right now",
        "dash.js.queue_empty": "nothing waiting",
        "dash.js.no_deps": "no cross-project dependencies declared",
        "dash.js.outcome": "Outcome",
        "dash.js.next_action": "Next action",
        "dash.js.worker_note": "Worker note",
        "dash.js.task_detail_link": "Task details →",
        "dash.js.truncated": "truncated at the server cap",
        "dash.js.no_artifacts": "no artifacts",
        "dash.js.tail_only": "tail only",
        "dash.js.no_runlog": "no run.log",
        "dash.js.runs": "Runs",
        "dash.js.run_detail": "Run details",
        "dash.js.task_detail": "Task details",
        "dash.js.loading": "Loading…",
        "dash.js.run_not_found": "run not found",
        "dash.js.task_not_found": "task not found",
        "dash.js.load_failed": "Load failed — retry with ↻",
        "dash.js.glance": "At a glance",
        "dash.js.my_todo": "Your turn",
        "dash.js.rep_mine": "Reports to read",
        "dash.js.rep_other": "Related documents",
        "dash.js.rep_open": "Open the full report",
        "dash.js.rep_not_plain": "This report has no plain summary, so its first summary is shown as written.",
        "dash.js.result": "What came out",
        "dash.js.result_open": "See this run",
        "dash.js.waits_for": "Has to finish first",
        "dash.js.record": "History",
        "dash.js.record_auto": "Automatic entries",
        "dash.js.tech": "Technical details",
        "dash.js.updated": "Updated",
        "dash.js.doc_detail": "Report",
        "dash.js.doc_not_found": "report not found",
        "dash.js.copied": "copied",
        "dash.js.disconnected": "disconnected",
        "dash.cmt.status": "current state (idle/running/PAUSED/usage HOLD)",
        "dash.cmt.action_counts": "decide·urgent · broken · running",
        "dash.cmt.projects": "projects in progress (top-level parent tasks)",
        "dash.cmt.human": "mine to decide (human-owned)",
        "dash.cmt.broken": "broken (failed, or a stop the engine resumes by itself)",
        "dash.cmt.active": "running now",
        "dash.cmt.queue": "queue: dispatch wait order·reason (server-judged, read-only). Collapsed by default, no group folding.",
        "dash.cmt.system_1": "history·reference·metrics below: merged into one collapsed 'System details' card. The existing",
        "dash.cmt.system_2": "stay nested inside it (id·cnt-* anchors unchanged). runs are absorbed into 'History',",
        "dash.cmt.system_3": "so cnt-runs/#runs remain only as a hidden placeholder.",
        "dash.cmt.runs_placeholder": "placeholder kept for the ids (runs are absorbed into History)",
        "dash.cmt.hide_broken": "hide the whole card when nothing is broken",
        "dash.html.graph_link": "Graph",
        "dash.graph.title": "Graph memory",
        "dash.graph.back": "← Dashboard",
        "dash.graph.search_ph": "Search title or slug",
        "dash.graph.as_of": "As of",
        "dash.graph.now": "Now",
        "dash.graph.load_failed": "Failed to load",
        "dash.graph.unavailable": "Memory/relations.sqlite not found. Run `python -m todo_system.graph_memory scan` first.",
        "dash.graph.empty": "No relations were live at this point in time.",
        "dash.graph.nodes": "nodes",
        "dash.graph.edges": "edges",
        "dash.graph.truncated": "hidden (least connected)",
        "dash.graph.links": "links",
        "dash.graph.none": "No links",
        "dash.graph.kind_task": "task",
        "dash.graph.kind_decision": "decision",
        "dash.graph.kind_entity": "entity",
        "dash.graph.kind_episode": "episode",
        "dash.graph.kind_note": "note",
        "dash.graph.kind_ref": "reference (no file)",
    },
}


def t(key: str, **fmt) -> str:
    """Message ``key`` in :func:`paths.ui_language`, formatted with ``fmt``.

    A key missing from the active language returns ``key`` itself (never the
    ko text); a template whose fields ``fmt`` does not fill comes back raw.
    """
    template = MESSAGES.get(paths.ui_language(), {}).get(key)
    if template is None:
        return key
    try:
        return template.format(**fmt) if fmt else template
    except (KeyError, IndexError, ValueError):
        return template


def dashboard_phrases(lang: str | None = None) -> dict[str, str]:
    """The :data:`DASHBOARD` fragment table for ``lang`` (default
    :func:`paths.ui_language`); an unknown language gets the en table."""
    if lang is None:
        lang = paths.ui_language()
    return DASHBOARD.get(lang) or DASHBOARD["en"]
