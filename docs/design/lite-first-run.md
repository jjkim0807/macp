---
title: 1인 모드 — 첫 실행에서 차이가 보이게 하는 설계
status: draft
created: 2026-11-30
related:
  - docs/design/lite-mode.md                                   # 1인 모드 자체의 설계 (D1~D14)
  - Todo/items/macp-lite-first-run-shows-difference-design.md  # 이 노트를 만든 태스크
  - Todo/items/macp-lite-up-readable-progress-and-result.md    # 자매 태스크: 도는 동안·끝난 뒤의 화면 문구
  - Notes/macp-onboarding-review/ledger.md                     # '첫 결과까지' 측정 원장
---

# 1인 모드 — 첫 실행에서 차이가 보이게 하는 설계

> **이 노트의 성격**: 설계 전용. 이 태스크는 코드를 바꾸지 않고 이 파일 하나만 더한다.
> 구현 태스크도 만들지 않는다 — [§6](#6-구현-분할안)의 분할안을 사람이 보고 게이트를 푼다.
> `파일:줄` 앵커는 전부 이 리포 HEAD 트리(`dad556c`)를 직접 읽어 확인한 것이다. **코드를
> 읽어 안 것**과 **실제로 돌려 본 것**을 구분했다: 돌려 본 것은 [§4](#4-측정)에만 있고, 그
> 밖의 동작 서술은 읽은 결과다. 모델이 쓰는 시간·사용량은 실제 계정으로 재지 않았고
> **추정**이다(추정마다 그렇게 적었다). 확인하지 못한 것은 [부록](#확인하지-못한-것)에 모았다.

이 문서에서 쓰는 말:

| 말 | 뜻 |
|---|---|
| 1인 모드 | `macp init`·`add`·`up`·`status`로 쓰는 형태. 볼트를 자동으로 만들고 프로세스 하나로 돈다 (`docs/design/lite-mode.md`) |
| 스테이지 | 워커가 띄우는 `claude -p` 호출 하나. 스테이지마다 프롬프트·도구 허용 목록·턴 한도가 다르다 (`todo_system/orchestrator/stages.py:355-390`) |
| 레인 | 태스크 하나가 거치는 스테이지 묶음. `quick`은 1스테이지, `auto`는 implement → verify → report 3스테이지 (`todo_system/orchestrator/stages.py:170-172`) |
| 대역 `claude` | 모델을 부르지 않고 정해진 답만 하는 가짜 `claude` 실행 파일. 엔진의 실제 오케스트레이터·러너를 모델 없이 끝까지 돌릴 때 쓴다 (`todo_system/tests/fixtures/lite_fake_claude/claude`) |
| 검토 대기 | 워커가 끝내고 사람의 머지를 기다리는 상태. 원장의 이름은 `awaiting_human`이다 |

## §1 문제

### 지금의 첫 실행은 `claude -p` 한 번과 무엇이 같은가

README의 5분 체험(`README.md:71-119`)은 명령 셋이다(`README.md:88-92`):
`macp init` → `macp add "<문장>"` → `macp up --once`. 2026-11-30에 깨끗한 HOME과 기존 Claude
로그인으로 처음 끝까지 돌린 값은 **약 1분**(설치 6초 · init 8초 · add 9초 · `up --once` 29초)이고
결과는 브랜치 `worker/<slug>` 하나였다. 잘 돈다. 문제는 그 1분이 사용자 눈에 어떻게 보이느냐다.

| | Claude Code 단독 (`claude -p "<문장>"`) | 지금의 `macp` 첫 실행 |
|---|---|---|
| 사용자가 주는 것 | 문장 하나 | 문장 하나 (`macp add "<문장>"`) |
| 무엇을 할지 정하는 주체 | 사용자 | 사용자. macp는 문장을 태스크 파일로 옮겨 적을 뿐이다 (`todo_system/lite.py:421-456`, `--max-turns 1`은 `:432`) |
| 모델 호출 | 1번 | 3번 — 로그인 확인 1턴(`todo_system/lite.py:290-305`), 문장→태스크 1턴, `quick` 스테이지 1번(`todo_system/orchestrator/runner.py:278-279`) |
| 일하는 곳 | 지금 디렉터리 | 워커 루트의 클론과 런별 워크트리(`todo_system/orchestrator/repos.py:391-445`). 사용자의 체크아웃은 그대로다(§4에서 확인) |
| 결과물 | 고친 파일 | 브랜치 `worker/<slug>`(GitHub 원격과 `gh`가 있으면 PR). 머지하지 않는다(`todo_system/prompts/lite-task-template.md:10`) |
| 끝난 뒤 화면 | 모델의 답 | 원장 상태 한 줄과 "`git diff ...worker/<slug>`로 보라"는 안내(`todo_system/lite.py:868-891`) |
| 검증 | 시키면 한다 | `quick` 스테이지가 스스로 검사를 돌리고 `quick.md`에 적는다(`todo_system/prompts/worker-quick.md:23-42`, `:80-85`). 화면에는 나오지 않는다 |

실제로 다른 점은 있다. 워커는 사용자의 작업 트리를 건드리지 않고, 완료 조건을 **일하기 전에** 태스크
파일에 적어 두며(`todo_system/lite.py:513`), 결과를 머지하지 않고 사람에게 넘긴다. 그러나 셋 다
화면에 드러나지 않는다. 사용자가 본 것은 **"문장 하나를 줬더니 브랜치 하나가 생겼다"**이고, 이것은
Claude Code를 직접 쓴 것과 구별되지 않는다. 호출은 세 배이고 화면은 내부 용어다
(`candidates=1 dispatched=1 …`, `[in_progress]` 네 줄, `awaiting_human … nudge#0` — §4의 실행 출력).

### macp만의 것 네 가지 — 1인 모드 명령으로 만날 수 있는가

README가 내세우는 것은 넷이다(`README.md:17-27`): 일을 스스로 찾아 큐를 채운다, 여러 건을 자원에
맞춰 동시에 돌린다, 검증이 변경을 거른다, 구독 사용량 안에서 페이스를 맞춘다. 각각이 엔진 어디에
있고, 1인 모드의 네 명령(`init`·`add`·`up`·`status`)으로 닿는지를 코드로 확인했다.

| macp만의 것 | 엔진에서의 실체 | 1인 모드 명령으로 | 근거 — 무엇이 막는가 |
|---|---|---|---|
| **큐를 채우는 플래너** | `scripts/planner_tick.sh`가 플래너 프롬프트로 `claude -p`를 부른다(`scripts/planner_tick.sh:355-358`). 큐 깊이·사용량·백오프 게이트를 지난 뒤다(`:117-205`) | **만날 수 없다** | 1인 모드가 부르는 엔진 호출은 틱·수거·러너 셋뿐이다(`todo_system/lite.py:637-649`). 여섯 동사에 플래너가 없고(`todo_system/lite.py:47`), 1인 모드 설계가 일부러 뺐다(`docs/design/lite-mode.md:610`). 손으로 부르려 해도 이 스크립트는 볼트를 환경변수로만 받는다(`scripts/planner_tick.sh:46`) |
| **discover** (리포를 실제로 돌려 보고 할 일을 찾는 스테이지) | `discovery.maybe_create`가 discover 태스크를 만든다(`todo_system/orchestrator/discovery.py:326-345`). 플래너 틱의 끝에서만 불리고(`scripts/planner_tick.sh:429-433`), 플래너가 '할 일 없음'을 낸 뒤에만(`todo_system/orchestrator/discovery.py:309-311`), 그 리포를 가리키는 살아 있는 태스크가 있을 때만(`:125-158`, `:313-315`) 만든다 | **명령으로는 만날 수 없다.** 다만 discover 태스크가 볼트에 있으면 `macp up`이 그것을 돌린다(`todo_system/orchestrator/runner.py:276-277`; §4에서 확인) | `macp add`가 만들 수 있는 태스크는 `quick`·`auto` 둘뿐이다(`todo_system/lite.py:499-501`). discover 태스크는 플래너 사슬만 만든다 |
| **여러 건 동시 처리** | 러너의 병렬 폴링(`todo_system/orchestrator/runner.py:2881`), 워커의 빈 슬롯만큼만 배정(`todo_system/orchestrator/orchestrator.py:689-714`, `:1321-1327`), 같은 리포는 건드리는 파일이 안 겹칠 때 2건까지(`:1138-1158`, `:4057`) | **만날 수 없다** | 1인 모드 볼트의 워커는 `concurrency: 1`이다(`vault-template/Worker/agents/registry.yaml:24`). `up --once`와 `up` 루프 모두 직렬 `poll_once`만 부른다(`todo_system/lite.py:646-649` → `todo_system/orchestrator/runner.py:3279`, `todo_system/lite.py:746`). 병렬 경로는 러너 데몬에만 있다(`todo_system/orchestrator/runner.py:3173-3183`). 게다가 슬롯은 사용량 여유의 **증거**가 있을 때만 늘어난다 — 창 자료가 없으면 1이고(`todo_system/usage_guard.py:712-713`), `up --once`는 가드를 끈다(`todo_system/lite.py:827-828`) |
| ↳ 여러 건을 차례로 | 틱이 빈 슬롯에 하나씩 배정한다 | **절반만.** `macp add`를 여러 번 한 뒤 `macp up`(루프)은 차례로 전부 처리한다. `macp up --once`는 **호출 한 번에 한 건**이다 | §4 측정: 세 건에 `up --once` 세 번. 한 건을 끝낸 뒤의 틱이 다음 건을 배정만 해 두고 끝난다(`todo_system/lite.py:707-713`) |
| **verify가 변경을 거른다** | `auto` 레인의 둘째 스테이지(`todo_system/orchestrator/stages.py:163-170`). 코드를 쓴 세션이 채점하지 않게 따로 띄운 세션이 완료 조건마다 판정과 근거를 `verify.md`에 적고(`todo_system/prompts/worker-verify.md:384-458`), FAIL이면 러너가 실패로 돌린다(`todo_system/orchestrator/runner.py:1866-1907`) | **조건부로 만난다 — 그러나 보이지 않는다** | `macp add`가 문장을 `auto`로 분류했을 때만 탄다(`todo_system/prompts/lite-add.md:32-33`). README의 예시 문장은 `quick`으로 간다. 타더라도 화면은 원장 상태 줄뿐이고(`todo_system/lite.py:879-891`, `todo_system/orchestrator/orchestrator.py:3722-3734`) `lite.py`는 `verify.md`를 읽지 않는다. §4 측정: 통과하면 `staged pipeline complete (3 stages)` 한 줄, 걸러내면 `failed` 한 줄 |
| **사용량 페이싱** | 구독의 5시간·주간 사용률을 읽어 페이스를 앞서면 새 일을 시작하지 않는다(`todo_system/usage_guard.py:1040-1086`, 기준값 `:106-165`). 틱이 한 번 판정하고(`todo_system/orchestrator/orchestrator.py:3477-3515`, `:3639`), 도는 중인 런은 다음 스테이지 앞에서 멈춘다(`todo_system/usage_guard.py:177-204`) | `macp up --once`: **꺼져 있다.** `macp up`·`--service`: 켜져 있다 | `--once`는 가드를 끈다(`todo_system/lite.py:827-828`; 이유는 `docs/design/lite-mode.md:634-666`). 루프에서도 보이는 것은 **막혔을 때** 틱 줄 끝의 `USAGE-HOLD (…)`뿐이다(`todo_system/orchestrator/orchestrator.py:3737-3744`, `:4291`). 창 사용률을 찍는 것은 모듈 진입점(`todo_system/usage_guard.py:1244-1283`)이지 `macp` 동사가 아니다(`todo_system/cli.py:1931-2078`) |

### 정리

README의 첫 실행 경로에서 넷 중 **화면에 보이는 것은 하나도 없다.** 플래너·discover·동시 처리는
1인 모드 명령으로 닿지 않고, verify는 닿을 수 있지만 결과가 화면에 오지 않고, 페이싱은 첫 실행에서
꺼져 있다. macp가 다른 것은 며칠을 켜 둬야 드러나게 돼 있다. 이 문서는 그 가운데 무엇을 **처음
5분 안에**, 사용자가 시키지 않은 일을 하지 않으면서 보여 줄 수 있는지를 정한다.

## §2 다른 도구의 첫 실행

널리 쓰이는 에이전트 도구 넷의 공식 시작 문서를 이 런에서 직접 열어 읽었다(2026-11-30, 로그인 없는
임시 브라우저). 따라 할 것을 찾는 것이 아니라 한 가지만 본다: **그 도구만의 것이 처음 5분에
보이는가.** 문서를 읽은 것이고, 도구를 설치해 돌려 보지는 않았다.

| 도구 | 공식 문서가 안내하는 처음 5분 | 처음에 보이는 차별점 | 읽은 문서 |
|---|---|---|---|
| Claude Code (터미널) | 설치 한 줄 → 프로젝트 디렉터리에서 `claude` → 브라우저 로그인 → 첫 입력은 질문이다: "what does this project do?" (파일을 읽어 요약하고 아무것도 바꾸지 않는다) → 작은 변경 하나("add a hello world function to the main file"), 바꾸기 전에 묻는다 → git 작업 | 설정 없이 **내 프로젝트를 읽고 답한다**는 것이 첫 입력에서 보인다. 첫 변경은 승인 뒤에 일어난다 | <https://code.claude.com/docs/en/quickstart> |
| Codex CLI | 설치 한 줄 → 프로젝트 디렉터리에서 `codex` → 로그인 → 첫 태스크의 예시가 "Tell me about this project" | 위와 같다. 첫 호출이 내 리포를 설명한다 | <https://learn.chatgpt.com/docs/codex/cli.md> |
| Codex Cloud | 로그인 → Cloud 선택 → 환경 선택 → 첫 태스크는 리포 없이도 되는 일("Write a Python script that finds duplicate files by content. Test it on sample files.") → "Review the script and test results" | 내 컴퓨터 밖에서 돌고, **결과가 테스트 결과와 함께 돌아온다**는 것이 첫 태스크의 문장에 들어 있다 | <https://learn.chatgpt.com/docs/cloud.md> |
| Orca | "Your first 3-agent session": 리포 추가 → 워크트리 → 에이전트 선택 → **같은 태스크로 에이전트 셋을 나란히** → 화면을 나눠 지켜보기 → 고른 것의 diff를 검토해 커밋. 문서가 스스로 "From empty app to three agents running in parallel in under five minutes", "the single most important page in the docs"라고 적는다 | 차별점(태스크마다 워크트리, 에이전트 병렬)이 첫 세션 **그 자체**다 | <https://orca.dev/docs/first-session> (개요: <https://orca.dev/docs>) |
| Grok Bot | 앱 설치 → 로그인 → 첫 Bot이 자동으로 만들어지고 대화가 열린다 → **시작 문구 넷 가운데 하나를 건넨다**(넷 다 "don't send it"·"don't book anything"으로 끝나는, 되돌릴 것이 없는 일) → 행동에 승인이 필요하면 승인 카드를 띄우고 기다린다 → 5단계 "Make it a routine"(같은 일을 일정으로 반복) | 무엇을 시킬지 **도구가 먼저 제안**한다. 첫 일은 되돌릴 것이 없다. 차별점(승인 카드, 반복 일정)이 첫 안내의 다섯 단계 안에 있다 | <https://docs.x.ai/grok-bot/get-started.md> |

### 여기서 얻는 기준

다섯 문서에 공통인 것이 넷이다. 지금의 macp 첫 실행을 그 옆에 놓으면:

| 기준 | 다른 도구 | 지금의 macp 첫 실행 |
|---|---|---|
| ① 첫 단계가 **내 리포(내 일)를 읽고** 그것에 대해 무언가를 보여 준다 — 아직 아무것도 바꾸지 않고 | Claude Code·Codex CLI의 첫 입력이 "이 프로젝트가 뭘 하지?"다 | 없다. `macp add`는 리포의 최상위 항목 이름만 프롬프트에 넣고(`todo_system/lite.py:393-402`) 리포에 대해 아무것도 말하지 않는다 |
| ② 무엇을 시킬지 **도구가 먼저 내놓는다** | Grok Bot의 시작 문구, 두 quickstart의 예시 질문 | 없다. 사용자가 문장을 지어내야 한다. README가 예시 문장 하나를 준다(`README.md:90`) |
| ③ **그 도구만의 것**이 첫 세션 안에 있다 | Orca는 병렬, Codex Cloud는 테스트 결과와 함께 돌아오는 것, Grok Bot은 승인 카드와 반복 일정 | 없다(§1) |
| ④ 첫 일은 **되돌릴 것이 없다** | 읽기 전용 질문, 승인 뒤 변경, "보내지 마라" | 대체로 있다 — 결과는 브랜치이고 머지하지 않는다. 다만 `macp init`이 사용자가 무엇을 고르기도 전에 리포에 파일을 남긴다(§4) |

가져오지 않는 것도 적어 둔다. Orca의 첫 세션처럼 같은 태스크를 에이전트 셋에게 경쟁시키는 것은
사용량이 세 배이고 고르는 사람이 필요하다. macp가 보여 줄 것은 "같은 일을 여러 번"이 아니라
"할 일을 찾고, 하나를 끝내고, 근거를 붙여 돌려준다"다.
