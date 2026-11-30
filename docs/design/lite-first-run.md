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

## 요약

- **문제.** 1인 모드의 첫 실행은 약 1분 만에 실제 브랜치를 낸다. 그러나 사용자 눈에는 "문장 하나를
  줬더니 브랜치 하나가 생겼다"이고, Claude Code를 직접 쓴 것과 구별되지 않는다. macp만의 것 넷(큐를
  채우는 일, 여러 건 동시 처리, verify, 사용량 페이싱) 가운데 그 화면에 보이는 것은 없다([§1](#1-문제)).
- **권장안.** `macp add`를 문장 없이 치면 리포를 **읽기만** 하고 작은 할 일 몇 개를 근거와 함께
  제안한다. 고른 것만 태스크가 되고, `macp up --once`의 결과에 완료 조건·확인 근거·걸린 시간·사용량
  선·남은 제안이 실린다. 치는 명령은 지금과 같은 셋이고 모델 호출도 지금과 같은 셋이다(사용량은 추정
  1.6배 — [§5](#5-권장안)).
- **세 조건.** 첫 실행은 추정 45초~5.3분이고, 제안을 작은 일로 묶으면 3.4분 안쪽이다. 고르기 전에는
  리포가 그대로다 — `macp init`이 리포에 쓰던 것도 첫 태스크를 만들 때로 옮긴다. 새 환경변수·설정 키는
  없다.
- **버린 것.** 본부의 플래너 → discover 사슬을 그대로 쓰기(대역으로 잰 값: 명령 11개와 환경변수 1개,
  추정 31분), 첫 태스크를 세 스테이지로 돌리기(실제 일에서 7~12분, 사용량 약 3배), 문장을 여러 개
  받기, 동시 실행([§3](#3-후보-흐름)·[§4](#4-측정)).
- **구현.** leaf 여섯 개를 차례로 잇는 분할안과 격리 게이트 수준의 완료 조건이 [§6](#6-구현-분할안)에
  있다. 태스크는 만들지 않았다. 사람이 정할 것 셋이 §6 끝에 있다.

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

(Claude Code 쪽 칸은 그 도구의 quickstart가 말하는 쓰임새다 — §2. 이 런에서 돌려 본 것이 아니다.)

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
| **큐를 채우는 플래너** | `scripts/planner_tick.sh`가 플래너 프롬프트로 `claude -p`를 부른다(`scripts/planner_tick.sh:355-358`). 큐 깊이·사용량·백오프 게이트를 지난 뒤다(`:117-205`) | **만날 수 없다** | 1인 모드가 부르는 엔진 진입점은 틱·수거·러너 셋이고(`todo_system/lite.py:637-649`) 그 셋은 플래너 틱을 띄우지 않는다 — 본부에서는 30분 타이머 유닛이 띄운다(`scripts/systemd/gen_units.py:209-212`). 여섯 동사에 플래너가 없고(`todo_system/lite.py:47`), 1인 모드 설계가 일부러 뺐다(`docs/design/lite-mode.md:610`). 손으로 부르려 해도 이 스크립트는 볼트를 환경변수로만 받는다(`scripts/planner_tick.sh:46`) |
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
| Grok Bot | 앱 설치 → 로그인 → 첫 Bot이 자동으로 만들어지고 대화가 열린다 → **시작 문구 넷 가운데 하나를 건넨다**(셋은 "don't send it"·"don't book anything" 같은 말로 끝나고 나머지 하나는 조사만 한다. 넷 다 되돌릴 것이 없는 일이다) → 행동에 승인이 필요하면 승인 카드를 띄우고 기다린다 → 5단계 "Make it a routine"(같은 일을 일정으로 반복) | 무엇을 시킬지 **도구가 먼저 제안**한다. 첫 일은 되돌릴 것이 없다. 차별점(승인 카드, 반복 일정)이 첫 안내의 다섯 단계 안에 있다 | <https://docs.x.ai/grok-bot/get-started.md> |

### 여기서 얻는 기준

다섯 문서에서 거듭 보이는 것이 넷이다. 지금의 macp 첫 실행을 그 옆에 놓으면:

| 기준 | 다른 도구 | 지금의 macp 첫 실행 |
|---|---|---|
| ① 첫 단계가 **내 리포(내 일)를 읽고** 그것에 대해 무언가를 보여 준다 — 아직 아무것도 바꾸지 않고 | Claude Code·Codex CLI의 첫 입력이 "이 프로젝트가 뭘 하지?"다 | 없다. `macp add`는 리포의 최상위 항목 이름만 프롬프트에 넣고(`todo_system/lite.py:393-402`) 리포에 대해 아무것도 말하지 않는다 |
| ② 무엇을 시킬지 **도구가 먼저 내놓는다** | Grok Bot의 시작 문구, 두 quickstart의 예시 질문 | 없다. 사용자가 문장을 지어내야 한다. README가 예시 문장 하나를 준다(`README.md:90`) |
| ③ **그 도구만의 것**이 첫 세션 안에 있다 | Orca는 병렬, Codex Cloud는 테스트 결과와 함께 돌아오는 것, Grok Bot은 승인 카드와 반복 일정 | 없다(§1) |
| ④ 첫 일은 **되돌릴 것이 없다** | 읽기 전용 질문, 승인 뒤 변경, "보내지 마라" | 대체로 있다 — 결과는 브랜치이고 머지하지 않는다. 다만 `macp init`이 사용자가 무엇을 고르기도 전에 리포에 파일을 남긴다(§4) |

가져오지 않는 것도 적어 둔다. Orca의 첫 세션처럼 같은 태스크를 에이전트 셋에게 경쟁시키는 것은
사용량이 세 배이고 고르는 사람이 필요하다. macp가 보여 줄 것은 "같은 일을 여러 번"이 아니라
"할 일을 찾고, 하나를 끝내고, 근거를 붙여 돌려준다"다.

## §3 후보 흐름

후보는 셋이다. 각각에 대해 사용자가 치는 것, 이미 엔진에 있는 부품, 새로 필요한 것을 적는다.
명령 수는 결과를 볼 때까지 치는 `macp`·`git` 명령의 수다(설치 줄과 마지막 `macp status`는 뺀다).

### 후보 (가) — 리포를 읽고 할 일을 제안 → 고르면 실행 → 근거와 함께 돌아옴

보여 주는 것: 큐를 채우는 일(§2의 기준 ①②), 그리고 결과에 붙는 검증 근거.

"제안" 단계를 만드는 길이 둘이다.

**(가-1) 지금의 사슬을 그대로 쓴다: 플래너 → discover 스테이지 → 플래너.** 본부가 큐를 채우는
방식이다. 플래너가 '할 일 없음'을 내면 discover 태스크가 생기고, 워커가 리포를 클론해 테스트·빌드를
실제로 돌리고 전체 트리를 훑어 후보 목록을 볼트에 쓰고, 다음 플래너 호출이 그 목록으로 태스크를
만든다(`todo_system/orchestrator/discovery.py:1-31`).

| | |
|---|---|
| 기존 부품 | 플래너 틱(`scripts/planner_tick.sh`), discover 태스크 생성과 리포트 파싱(`todo_system/orchestrator/discovery.py:188-245`, `:350-362`), discover 스테이지(`todo_system/prompts/worker-discover.md`, `todo_system/orchestrator/stages.py:177`, 도구 목록 `:381-384`). **전부 있다** |
| 새로 필요한 것 | 1인 모드에서 이 사슬을 부르는 입구, 볼트를 환경변수 없이 넘기기(`scripts/planner_tick.sh:46`), 태스크가 하나도 없는 볼트에서 시작하기(`todo_system/orchestrator/discovery.py:313-315`), 24시간 백오프를 건너뛰기(`scripts/planner_tick.sh:77`, `:191-205`), 리포트가 어디 있는지 알려 주기 |
| 명령 수 | 지금 있는 진입점만으로 **11개 + 환경변수 1개**(§4에서 잼) |

**(가-2) 작은 제안 호출 하나를 `macp add`에 붙인다.** `macp add`를 문장 없이 치면, 모델이 리포를
**읽기만** 하고 작은 할 일 3~5개를 근거(`파일:줄`)와 함께 내놓는다. 사용자가 번호로 고른 것만 태스크
파일이 되고, 그 뒤는 지금과 같다(`macp up --once`). 문장을 직접 주는 지금의 방식도 그대로 남는다.

| | |
|---|---|
| 기존 부품 | 모델 호출의 꼴·자격증명·모델 단계(`todo_system/lite.py:421-456`), 답에서 JSON 객체를 꺼내는 함수(`:405-418`), 태스크 필드 검사(`:459-518`), 슬러그 중복 처리·파일 렌더·검증·DB 반영·볼트 커밋(`:521-525`, `:536-559`, `:594-611`), 읽기 전용을 도구 허용 목록으로 보장하는 방식(verify·discover의 선례 `todo_system/orchestrator/stages.py:179-187`, 인자 `:934`), 워커 루트의 클론(`todo_system/orchestrator/repos.py:318-371`), 후보 한 줄의 모양(근거·왜·규모·레인 — `todo_system/prompts/worker-discover.md:116-118`), `quick`·`auto` 레인과 런 기록 전부 |
| 새로 필요한 것 | 제안 프롬프트(데이터 파일 하나), `macp add`의 '문장 없음' 분기 — 지금은 사용법을 찍고 rc 2로 끝난다(`todo_system/lite.py:574-576`) —, 번호로 고르기, 제안 목록을 볼트에 잠시 두는 파일 하나 |
| 명령 수 | **3개**(터미널: `macp init` · `macp add`에서 번호 입력 · `macp up --once`) 또는 4개(입력을 받을 수 없는 곳: `macp add` 뒤에 `macp add <번호>`) |

### 후보 (나) — 문장 하나 → 구현·검증·보고 세 스테이지 → 검증표가 붙어 돌아옴

보여 주는 것: verify. 명령은 지금과 같은 셋이고, 첫 태스크가 `quick` 대신 `auto` 레인을 탄다.

| | |
|---|---|
| 기존 부품 | `auto` 레인(`todo_system/orchestrator/stages.py:170`), 계획 파일(`:2614`), `verify.md`의 완료 조건별 판정·근거 표(`todo_system/prompts/worker-verify.md:421-427`), `report.md`의 한 줄 요약·검증 결과·변경 파일(`todo_system/prompts/worker-report.md:60-76`), FAIL 판정과 재시도(`todo_system/orchestrator/runner.py:1873-1907`, `todo_system/orchestrator/orchestrator.py:1580-1582`), 스테이지별 시간·턴·토큰 기록(`todo_system/orchestrator/stages.py:527-529`, 적는 곳 `todo_system/orchestrator/runner.py:1635-1637`). **실행 쪽은 전부 있다** |
| 새로 필요한 것 | 첫 태스크를 `auto`로 보내는 규칙(지금은 모델이 고르고, 작은 일은 `quick`으로 간다 — `todo_system/prompts/lite-add.md:32-33`), 결과 화면에 검증표를 싣는 일, 실패했을 때 이유를 보여 주는 일 |
| 명령 수 | **3개** |

### 후보 (다) — 문장 여러 개를 큐에 넣고 한 번에 돌림

보여 주는 것: 큐(여러 건을 맡겨 두면 차례로 끝난다).

| | |
|---|---|
| 기존 부품 | 틱의 배정 — 우선순위 순으로, 빈 슬롯만큼, 같은 체크아웃은 겹치지 않게(`todo_system/orchestrator/orchestrator.py:1260-1338`) |
| 새로 필요한 것 | `macp up --once`가 큐에 있던 것을 전부 처리하기(지금은 한 번에 한 건 — §4), 여러 건의 결과를 한 화면에 |
| 명령 수 | 문장 셋이면 **5개**가 목표(`init` · `add` ×3 · `up --once`), 지금은 7개(`up --once` ×3) |

### 한눈에

| | (가-1) 지금의 사슬 | (가-2) 제안 호출 | (나) 세 스테이지 | (다) 문장 여러 개 |
|---|---|---|---|---|
| 처음에 보이는 macp만의 것 | 큐 채우기(깊게) | 큐 채우기(얕게) + 결과의 검증 근거 | verify | 큐 |
| 사용자가 문장을 지어내야 하나 | 아니다(씨앗 하나는 필요) | **아니다** | 그렇다 | 그렇다, 여러 개 |
| 결과까지 명령 수 | 11 + 환경변수 1 | **3** (비대화 4) | 3 | 5 (지금 7) |
| 모델 호출 수 (로그인 확인 제외) | 7 — 플래너 2 · discover 1 · add 1 · quick 3 | **2** — 제안 1 · quick 1 | 4 — add 1 · 스테이지 3 | 6 — add 3 · quick 3 |
| 엔진에 새로 드는 것 | 입구·환경·백오프·빈 볼트 — 여러 곳 | `lite.py` 안의 분기와 프롬프트 하나 | 레인 규칙과 화면 | `up --once`의 반복 |

**동시에 돌리는 것은 어느 후보에도 넣지 않았다.** 1인 모드에서 두 건을 나란히 돌리려면 네 가지가
함께 바뀌어야 한다: 워커의 `concurrency`(`vault-template/Worker/agents/registry.yaml:24`), `macp up`이
병렬 폴링을 쓰는 것(`todo_system/orchestrator/runner.py:2881`), 사용량 여유의 증거 없이는 슬롯이
1이라는 규칙(`todo_system/usage_guard.py:692-723`) — 곧 `--once`에서 가드를 끄는 결정과의 충돌 —,
둘째 런의 여유 메모리 조건(`todo_system/orchestrator/runner.py:3019-3031`). 프로필이 없는 볼트에서는
계정별 슬롯 합이 0으로 나오는데(`todo_system/usage_guard.py:1129-1131`; §4에서 값을 확인), 러너 데몬은
그 합을 그대로 자기 슬롯 수로 알린다(`todo_system/orchestrator/runner.py:3177-3188`). 읽은 대로라면
프로필 없이 `concurrency`만 올린 볼트는 아무것도 배정받지 못한다 — 돌려 보지는 않았다. 작은 태스크
둘을 차례로 돌리는 것과 나란히 돌리는 것의 차이는 수십 초이고, 첫 5분에 그것을 위해 바꿀 양이 아니다.

## §4 측정

### 방법

후보마다 **오늘의 엔진**으로 끝까지 돌렸다(2026-11-30). 격리 게이트의 README 구간(leg T,
`scripts/check_engine_isolation.sh:159-291`)과 같은 조건이다.

- **엔진**: HEAD(`dad556c`)를 `git archive`로 뽑은 사본(게이트와 같은 경로 목록 —
  `scripts/check_engine_isolation.sh:82-84`)과 그 가상환경의 콘솔 스크립트 `macp`.
- **환경**: 흐름마다 새 임시 HOME. `MACP_*`·`USAGE_GUARD_*`·`CLAUDE_*`를 비롯한 엔진·Claude 쪽 변수를
  전부 지웠다(이 호스트에서 30개). 원격이 없는 합성 리포(파일 4개, 커밋 1개) 안에서 명령을 쳤다.
- **대역 `claude`**: PATH 맨 앞에 뒀다. 리포의 픽스처는 `quick` 스테이지만 안다
  (`todo_system/tests/fixtures/lite_fake_claude/claude:76-78`). 측정에는 그것을 넓혀 implement·verify·
  report·discover 스테이지와 플래너 호출에도 답하게 한 것을 썼다. 리포에는 넣지 않았다(§6의 leaf가
  픽스처를 넓힌다). 모델 호출은 한 번도 없었고 실제 계정으로는 돌리지 않았다.
- **잰 것**: 친 명령과 rc, 엔진이 쓴 시간(대역은 바로 답하므로 걸린 시간이 곧 엔진 시간이다), 명령마다
  대역이 불린 횟수와 종류(= 실제였다면 모델 호출), 명령 뒤 사용자 리포의 `git status`와 브랜치.
- (가-2)의 새 부분(제안 호출, 번호로 고르기)은 아직 없다. 그 자리에는 **`lite.py`에 지금 있는
  함수만 부르는** 시제품 스크립트를 세웠다(리포 밖). 읽기 전용 도구와 턴 예산은 시제품에 없다.
- 엔진 시간은 같은 흐름을 여러 번(흐름에 따라 1~5번) 돌린 범위다. 이 호스트는 다른 워커와 함께
  쓰여 두 배쯤 흔들렸다. 명령 수·rc·호출 수는 매번 같았다.

흐름마다 친 명령(순서대로):

| 흐름 | 명령 |
|---|---|
| 지금의 README | `macp init` → `macp add "Add an install section to the README"` → `macp up --once` |
| (나) | `macp init` → `macp add "Add a greet function with a test"`(대역이 `auto`로 답한다) → `macp up --once`. 걸러 내는 경우: 대역의 verify가 FAIL을 내게 하고 `macp up --once`를 한 번 더 |
| (다) | `macp init` → `macp add "<문장>"` 세 번 → `macp up --once` 세 번 |
| (가-1) | `macp init` → `macp add "<씨앗 문장>"` → `macp up --once` → 플래너 틱 → `macp up --once` → 플래너 틱(백오프에 걸림) → `git merge worker/<씨앗>` → `macp complete <씨앗>` → 플래너 틱 → `macp up --once` 두 번 |
| (가-2) 시제품 | `macp init` → 제안 단계(`macp add`의 자리) → 고르기 단계(`macp add 1`의 자리) → `macp up --once` |

플래너 틱은 `python -m todo_system.engine_script planner_tick.sh`이고 볼트를 환경변수로 줘야 한다.
흐름마다 끝에 `macp status`도 쳤다(표의 명령 수에는 넣지 않았다).

### 결과

| 흐름 | 결과까지 친 명령 | 환경변수 | 엔진 시간 | 대역 호출 = 모델 호출 | 끝 상태 |
|---|---:|---:|---:|---|---|
| 지금의 README | 3 | 0 | 2.8~4.9초 | 확인 1 · add 1 · quick 1 | 검토 대기 1건, 사용자 리포에 브랜치 1개 |
| (나) `auto` 레인, 통과 | 3 | 0 | 2.7~4.3초 | 확인 1 · add 1 · implement 1 · verify 1 · report 1 | 검토 대기 1건 |
| (나) `auto` 레인, verify가 걸러 냄 | 4 (`up --once` 2번) | 0 | 4.0~6.2초 | 확인 1 · add 1 · implement 2 · verify 2 | `failed`. 걸러진 변경의 브랜치는 사용자 리포에 있다 |
| (다) 문장 셋 | 7 (`up --once` 3번) | 0 | 7.8~12.4초 | 확인 1 · add 3 · quick 3 | 검토 대기 3건 |
| (가-1) 지금의 사슬 | 11 | 1 (`MACP_VAULT_ROOT`) | 15.5~20.3초 | 확인 2 · add 1 · 플래너 2 · discover 1 · quick 3 | 검토 대기 2건(찾아낸 것) + 씨앗 1건 완료 |
| (가-2) 시제품 | 4 (비대화) | 0 | 2.8초 | 확인 1 · 제안 1 · quick 1 | 검토 대기 1건, 제안 1개 남음 |

모든 명령이 rc 0이었다(아래 9번의 관찰용 한 번은 예외). 모든 흐름에서 사용자의 체크아웃은 `main`에
그대로였고 워커의 변경은 브랜치로만 들어왔다.

지금의 `macp up --once`가 찍는 것(합성 리포, 대역. 되풀이되는 줄과 경로만 줄였다):

```
== dispatch ==
candidates=1 dispatched=1 updated=0 reaped=0 reconciled=0 closed=0 split_parents=0 parents=0 requeued=0 human_ready=0
  dispatched readme-install-line -> worker-default
== worker (this can take a few minutes) ==
recv TASK_ASSIGN task=readme-install-line from=orchestrator
  RESULT: staged pipeline complete (1 stages)
processed 1 message(s) for worker-default (mode=live-staged)
== collect results ==
readme-install-line -> worker-default [accepted]
readme-install-line -> worker-default [in_progress]      (이 줄이 네 번)
readme-install-line -> worker-default [awaiting_human]

tasks:
  awaiting_human readme-install-line                      worker-default nudge#0
    -> waiting for your review — branch worker/readme-install-line in …: look with `git diff ...worker/readme-install-line`, merge it, then `macp complete readme-install-line`
```

### 막히는 곳

흐름을 가리지 않는 것:

1. **`macp init`이 고르기 전에 리포를 바꾼다.** `init` 직후 사용자 리포의 `git status`가
   `?? .macp/`, `?? AGENTS.md`다. 사용자가 아직 아무 일도 맡기지 않았을 때다
   (`todo_system/lite.py:319-323`, 쓰는 곳 `:261-287`). 그 뒤 `macp add`마다 "uncommitted changes" 안내가
   붙는다(`:364-365`).
2. **화면에 결과의 내용이 없다.** `up --once`의 19~24줄 가운데 무엇이 바뀌었는지, 어떻게 확인했는지,
   얼마나 썼는지를 말하는 줄은 0줄이다. 문구를 고치는 일은 자매 태스크의 몫이고, 이 문서는 그 화면에
   **무엇이 더 실려야 하는지**만 정한다(§5).

(나)에서:

3. **통과한 검증이 보이지 않는다.** 세 스테이지가 돌았다는 흔적은 `RESULT: staged pipeline complete
   (3 stages)` 한 줄이다. `implementation_plan.md`·`verify.md`·`report.md`는 볼트의 런 디렉터리에
   생기지만, `up --once`와 `status`의 출력 어디에도 `verify`·`PASS`·완료 조건·그 디렉터리의 경로가
   나오지 않는다(출력 전체를 검색해 0건).
4. **걸러 낸 검증은 더 보이지 않는다.** verify가 FAIL을 내면 첫 `up --once`는
   `FAIL: verify FAIL — not merged` 한 줄을 찍고 **`dispatched`로 끝난다.** 수거가 한도(2회) 안에서
   곧바로 다시 보내기 때문이다(`todo_system/orchestrator/orchestrator.py:1580-1582`, 한도 `:500`).
   둘째 `up --once`가 implement와 verify를 처음부터 다시 돌리고(모델 호출 2번 더) `failed`로 끝난다.
   `macp status`가 보여 주는 것은 `failed  <slug>  worker-default` 한 줄이다. 이유도, `verify.md`의
   경로도 없다. 그리고 걸러진 변경의 브랜치는 사용자 리포에 이미 와 있다 — 러너가 implement 직후,
   verify보다 먼저 브랜치를 origin으로 밀어 두기 때문이다(`todo_system/orchestrator/runner.py:1731-1790`).
   macp가 실제로 한 일(잘못된 변경을 걸렀다)과 화면이 말하는 것(실패했다)이 다르다.

(다)에서:

5. **`macp up --once`는 한 번에 한 건이다.** 세 건을 넣고 치면 한 건을 배정하고
   (`2 task(s) wait in the queue — worker-default 빈 슬롯 없음 (1/1 사용 중)`), 돌리고, 수거한 뒤의 틱이
   다음 건을 배정만 해 두고 끝난다. 그 건은 `dispatched`로 남아 있고 아무도 돌리지 않는다. 사용자는
   그 말의 뜻을 모른 채 `up --once`를 두 번 더 쳐야 한다. (슬롯 문구는 UI 언어와 상관없이 한국어로
   고정돼 있다 — `todo_system/orchestrator/orchestrator.py:1341-1346`.)

(가-1)에서:

6. **빈 볼트에서는 찾을 것이 없다.** 태스크가 하나도 없는 1인 모드 볼트에서 플래너 틱을 치면 게이트를
   모두 지나 플래너를 **가장 무거운 모델 사다리로** 부르고(`scripts/planner_tick.sh:213-220`),
   `discovery: skip: no active project repos`로 끝난다. discover는 그 리포를 가리키는 열린 태스크가
   있어야 생긴다. 그래서 씨앗 태스크 하나를 먼저 만들어 돌려야 했다.
7. 씨앗 뒤의 틱은 기대대로다: 플래너 '할 일 없음' → discover 태스크 생성 → `macp up --once`가 discover
   스테이지를 돌려 `done`. **1인 모드 볼트에서도 사슬 자체는 돈다.** 다만 리포트는 볼트의
   `Memory/episodes/` 아래에 생기고, 어떤 출력도 그 경로를 말하지 않는다.
8. **다음 틱은 24시간 백오프에 걸린다**: `open-task state unchanged and last run < 24h ago; skip
   (exhausted)`. 열린 태스크의 집합이 바뀌어야 풀린다(`scripts/planner_tick.sh:191-205`). 측정에서는
   씨앗의 브랜치를 머지하고 `macp complete`로 닫아서 풀었다. 그 뒤의 틱에서 플래너가 리포트의 후보로
   태스크 둘을 만들었고, `up --once` 두 번으로 처리했다.
9. 이 측정의 배치(체크아웃 레이아웃)에서는 `macp complete`가 리포 안에서 볼트를 찾지 못하고 rc 2로
   끝났다. 엔진 모듈이 볼트를 현재 디렉터리가 아니라 엔진 루트에서부터 찾기 때문이다
   (`todo_system/paths.py:223-243`). 설치본은 현재 디렉터리에서 찾는다고 코드가 말하지만 이 런에서
   설치본으로는 돌리지 않았다. 측정에서는 그 한 명령에만 볼트 변수를 줬다.

(가-2) 시제품에서:

10. **기존 함수만으로 된다.** 제안 호출 한 번이 후보 셋을 내고, 근거가 리포에 없는 파일을 가리킨 하나를
    CLI가 버리고, 둘을 번호와 함께 보여 줬다. 그 단계에서 사용자 리포는 바뀌지 않았고 태스크 파일도
    생기지 않았다. `macp add 1`에 해당하는 단계는 **모델 호출 없이** 태스크 파일을 만들었다 — 제안이
    이미 `macp add`와 같은 필드를 갖고 있어서 같은 검사·렌더·검증 함수를 그대로 탔다. 그 뒤는 지금의
    흐름과 한 글자도 다르지 않다. 모델 호출 수는 지금과 같은 셋(확인·제안·quick)이다.

병렬에 관한 값(1인 모드 볼트, 깨끗한 HOME):

11. 사용량 가드를 켠 채로도 끈 채로도 `usage_guard.parallel_slots(check(), 2)`는 **1**이다(창 자료가
    없다: `no usage data … fail-open`). `usage_guard.account_slots(2)`의 합계는 **0**이다(프로필이
    없다). 레지스트리는 `concurrency: 1`이다.

### 모델이 쓰는 시간과 사용량 — 추정

대역은 모델의 시간을 재지 못한다. 실제 값은 2026-11-30의 한 번뿐이다: `macp init` 8초(1턴 확인 호출
포함), `macp add`의 모델 호출 7.5초, `quick` 스테이지 1번 29초(README 예시 문장, light 단계). 아래는
전부 **추정**이다.

**규칙**: 1턴 호출은 7.5초, 워커 스테이지는 스테이지당 29초로 친다. 29초는 문서 한 줄을 고치는 일의
값이므로 **하한**이다. 플래너 호출과 discover 스테이지는 이 규칙으로 셀 수 없어(턴 한도가 30과
120이고 모델 단계가 더 무겁다 — `scripts/planner_tick.sh:356`, `todo_system/orchestrator/stages.py:386-390`,
`todo_system/orchestrator/discovery.py:207`) 옆 칸의 기록으로만 적는다.

**곁눈질할 기록**: 엔진 작성자 인스턴스의 런 기록에 스테이지마다 걸린 시간이 남아 있다(런
디렉터리의 `stages.json`, `usage.<stage>` — `todo_system/orchestrator/stages.py:527-529`; 플래너 호출은
`scripts/planner_tick.sh:360-364`가 따로 적는다). 스테이지 기록이 있는 1,532개 런과 플래너 호출
821번을 집계했다. 태스크 이름 없이 수치만 쓴다. 실제 리포의 실제 일이라 README 예시보다 크다. 그래서
**상한 쪽**으로 읽는다.

| 스테이지 (단계) | 건수 | p25 / 중앙값 / p75 (초) | 최소 (초) |
|---|---:|---|---:|
| quick (light) | 193 | 131 / 245 / 493 | 16 |
| implement (light) | 86 | 185 / 378 / 625 | 20 |
| verify (light) | 85 | 148 / 233 / 359 | 30 |
| report (light) | 81 | 77 / 95 / 107 | 31 |
| 읽기만 하는 조사 스테이지 (light, 2026-11-23에 없앤 `research`) | 85 | 50 / 62 / 82 | 21 |
| discover (standard) | 36 | 479 / 722 / 1,042 | 189 |
| 플래너 호출 1번 | 821 | 137 / 193 / 279 | 44 |

지금의 세 스테이지 구성(2026-11-24부터)으로 끝난 light 런은 1건뿐이고 163초였다(implement 78초,
verify 30초, report 54초 — 반올림한 값).

| 흐름 | 모델 호출 | 규칙으로 (하한) | 기록으로 (상한 쪽) | 첫 실행 전체 = `init` 8초 + 왼쪽 |
|---|---|---:|---:|---|
| 지금의 README | add 1 · quick 1 | 37초 (= 실측) | 4분 (quick 중앙값 245초) | 45초 ~ 4.3분 |
| (나) | add 1 · 스테이지 3 | 95초 | 163초(1건) ~ 12분(중앙값의 합 706초) | 1.7분 ~ 12분 |
| (다) 문장 셋 | add 3 · quick 3 | 110초 | 12분 (245×3) | 2분 ~ 13분 |
| (가-1) | add 1 · quick 3 · 플래너 2 · discover 1 | 셀 수 없음 | 31분 (193×2 + 722 + 245×3) + 백오프 24시간 | 31분 이상 |
| (가-2) | 제안 1 · quick 1 | 제안을 1턴으로 치면 37초, 스테이지 하나로 치면 58초 | 5분 (62 + 245) | 45초 ~ 5.3분 |

**사용량**은 호출 수와, 같은 기록의 스테이지별 API 환산 비용 중앙값으로 어림한다. 구독에서는 돈이
아니라 한도에서 차지하는 몫의 대용치다: light 단계에서 quick 0.63달러, implement·verify·report
0.81·0.60·0.55달러, 조사 스테이지 0.35달러. discover(standard 단계) 3.42달러, 플래너 호출(가장 무거운
사다리) 1.81달러. 지금의 첫 실행을 1로 놓으면 (가-2)는 약 1.6, (나)는 약 3.1, (다)는 3, (가-1)은 약 14다
(1턴짜리 호출은 작아서 뺐다).

읽는 법은 둘이다. **첫째, 5분은 흐름이 아니라 첫 태스크의 크기가 정한다.** 지금의 흐름도 실제 리포의
평범한 작은 일이면 4분이 걸린다. README가 문서 한 줄짜리 예시 문장을 주는 덕에 1분이다. **둘째, 5분
안에 독립된 verify 스테이지까지 넣을 자리는 문서 한 줄 크기의 일에만 있다**((나)의 하한 1.7분). 실제
코드 변경에서는 7~12분이다.

## §5 권장안

**(가-2)를 뼈대로 한다. (나)에서는 '검증 근거를 결과에 싣는 것'을, (다)에서는 '`macp up --once`가 받은
큐를 다 비우는 것'을 가져온다.**

### 흐름

```bash
macp init          # 볼트를 만들고 로그인을 확인한다. 리포에는 아무것도 쓰지 않는다
macp add           # 리포를 읽고 작은 할 일 3~5개를 근거와 함께 제안한다. 번호로 고른다
macp up --once     # 고른 것을 돌리고, 결과를 근거와 함께 보여 준다
```

- 명령은 지금과 같은 셋이고 첫 두 낱말도 같다. 게이트가 README 블록을 세는 방식
  (`scripts/check_engine_isolation.sh:248-267`)이 그대로 통한다.
- `macp add "<문장>"`은 지금 그대로다. 문장이 **없을 때**만 제안으로 간다 — 지금은 사용법을 찍고 rc 2로
  끝나는 자리다(`todo_system/lite.py:574-576`).
- 터미널에서는 `macp add`가 목록 아래에서 번호를 묻는다. 입력을 받을 수 없는 곳(Claude Code 플러그인의
  `/macp add`, 스크립트, 게이트)에서는 목록만 찍고 0으로 끝나며, `macp add 2`처럼 **숫자만 준 인자**가
  고르기다. 숫자뿐인 문장은 지금 뜻이 없으므로 기존 사용과 겹치지 않는다.
- 고른 것만 태스크 파일이 된다. 고르지 않은 제안은 볼트의 상태 파일에 남고 리포 어디에도 없다.

**제안 호출의 계약.**

| 항목 | 정하는 것 | 근거 |
|---|---|---|
| 호출 | `claude -p` 한 번. 자격증명·모델 단계·effort는 `macp add`와 같다(light) | `todo_system/lite.py:421-456` |
| 도구 | 읽기만: `Read`·`Grep`·`Glob`. 쓰기·셸 도구가 없다 | verify·discover가 읽기 전용을 보장하는 방식과 같다(`todo_system/orchestrator/stages.py:179-187`) |
| 도는 곳 | 사용자의 작업 트리가 **아니라** 워커 루트의 클론. 없으면 만들고, 있으면 최신 커밋을 가져온 뒤 기본 브랜치의 끝을 읽는다 | `todo_system/orchestrator/repos.py:318-371`. 워커가 볼 것(커밋된 것)과 제안이 본 것이 같아진다. 클론은 지금 첫 `up`이 만든다 — 그 시간이 `add`로 옮겨 올 뿐 늘지 않는다 |
| 답 | JSON 객체 하나: `{"proposals": [ … ]}`. 항목은 `macp add`의 태스크 필드에 `evidence`(리포의 `경로:줄`, 또는 명령과 그 출력)와 `why`를 더한 것 | 객체 하나라야 지금의 추출 함수가 그대로 쓰인다(`todo_system/lite.py:405-418`). 항목 모양은 discover 리포트의 후보 줄과 같은 정보다(`todo_system/prompts/worker-discover.md:116-118`) |
| 크기 | 2~5개, 작은 것부터. `quick` 크기만(한두 파일, 설계 결정 없음) — `estimate_p90`이 모듈 상수(예: 20분)를 넘는 항목은 CLI가 버린다 | `quick`의 기준 문구는 `todo_system/prompts/lite-add.md:32-33`, 단계 판정선 45분은 `todo_system/orchestrator/model_select.py:84` |
| CLI의 검사 | 항목마다 지금의 필드 검사(`todo_system/lite.py:459-518`)를 하고 틀린 항목만 버린다. `evidence`가 가리키는 경로가 클론에 없으면 버린다. 이미 열린 태스크와 같은 것은 뺀다 | §4의 시제품이 앞의 둘을 했다 |
| 제안하지 않는 것 | 리포 밖의 행동(보내기·배포·결제), 지우는 일, 사람의 결정이 필요한 일 | 플래너의 금지 목록과 같은 선(`todo_system/prompts/worker-planner.md:92-105`) |
| 한도 | 턴 상한·제한 시간·개수는 모듈 상수. 깨진 답은 한 번만 다시 묻는다 | 선례 `todo_system/lite.py:50-51` |
| 둘 곳 | 볼트의 `Worker/_state/` 아래 파일 하나(리포별). 1인 모드 볼트에서는 git 밖이다 | `todo_system/lite.py:85` |

**결과에 실리는 것.** 화면의 틀과 문구(진행 문장, 바뀐 파일, 한 줄 요약, 다음 명령, 실패 이유)는 자매
태스크가 만든다. 이 설계가 그 블록에 **더하는 정보**는 여섯 가지다. 마지막 것만 새 파일에서 오고
나머지는 지금도 기록되고 있다.

| 줄 | 어디서 읽나 | 보여 주는 macp만의 것 |
|---|---|---|
| 완료 조건 — 일하기 **전에** 적어 둔 것 | 태스크 파일의 `acceptance_criteria`(`todo_system/prompts/lite-task-template.md:17-18`) | 검증 |
| 확인 근거 — `quick`이면 워커가 스스로 돌린 검사(`quick.md`의 `checks` 줄, `todo_system/prompts/worker-quick.md:83`), `auto`면 따로 띄운 세션의 조건별 판정과 근거(`verify.md`의 표, `todo_system/prompts/worker-verify.md:421-427`). 둘을 **다른 말로** 적는다 | 런 디렉터리 | 검증 |
| 걸러 냈을 때 — "검증을 통과하지 못했다"와 걸린 조건. 브랜치가 남아 있어도 통과한 것처럼 보이지 않게 | `verify.md` | 검증 |
| 이 실행 — 스테이지 수, 걸린 시간, 턴 수 | `stages.json`(`todo_system/orchestrator/stages.py:527-529`). 기록이 없으면 줄을 뺀다 | 자원 배분 |
| 사용량 — 5시간·주간 창의 사용률과 "계속 돌리면(`macp up`) 이 선에서 멈춘다" | 기존 가드의 판정(`todo_system/usage_guard.py:1040-1086`). 읽기만 하고 `--once`의 판정은 지금처럼 꺼 둔다. 로그인 정보가 없으면 줄을 뺀다(`:726-785`) | 페이싱 |
| 남은 제안 — "아직 고르지 않은 제안 N개, `macp add <번호>`" | 볼트의 제안 파일 | 큐 |

실리는 정보를 보이기 위한 예시다(합성 리포이고 숫자는 지어낸 것이다. 문구는 자매 태스크가 정한다):

```
$ macp add
이 리포에서 찾은 작은 할 일 — 아직 아무것도 바꾸지 않았어요
  1. main()이 이름 인자를 받게          quick · 약 10분 · src/app.py, tests/test_app.py
     근거: src/app.py:2 — "TODO: accept a name argument"
  2. 사용 예시 문서 추가                quick · 약 10분 · docs/usage.md
     근거: README.md:1 — 사용법 절이 없다
고를 번호 (여러 개는 띄어 쓰기, 엔터 = 고르지 않음): 1
태스크 추가: app-name-argument (quick)

$ macp up --once
app-name-argument — 검토 대기
  브랜치     worker/app-name-argument (내 체크아웃은 그대로)
  바뀐 파일   src/app.py, tests/test_app.py
  완료 조건   일하기 전에 적어 둔 것 2개
    · `python -m pytest -q` 통과
    · main('Ada')가 'Hello, Ada!'를 찍는다
  확인       워커가 스스로 돌림: `python -m pytest -q` → 2 passed
  이 실행    1스테이지 · 41초 · 14턴
  사용량     5시간 창 12% · 주간 31% — `macp up`으로 계속 돌리면 페이스 선을 넘을 때 새 일을 멈춰요
아직 고르지 않은 제안 1개 — macp add 2
```

### 세 조건

**① 첫 실행이 5분 안에 끝난다.** 추정으로 45초~5.3분이다(§4). 위쪽 끝은 운영 기록의 `quick` 중앙값
(245초)을 쓴 값이고, 그 기록의 작은 쪽 사분위(131초)로는 3.4분이다(8 + 62 + 131초). 어느 쪽이 되느냐는
고른 일의 크기가 정한다. 그래서 장치가 셋이다: 제안을 `quick` 크기의 작은 일로 묶고 작은 것부터 번호를
매긴다, README가 하나만 골라 보라고 안내한다, 제안 호출에 턴 상한과 제한 시간이 있다. 5분은 약속이
아니라 목표다 — 1인 모드 설계와 같은 입장이고(`docs/design/lite-mode.md:744`), 실제 값은 주간 온보딩
점검이 원장에 적는다. 사용자가 큰 문장을 직접 주면 넘는다. 그것은 지금도 같다.

**② 사용자가 고르기 전에는 리포를 바꾸지 않는다.** 세 겹이다.

- 제안 호출은 사용자의 작업 트리에서 돌지 않고 쓰기 도구도 없다. 바꿀 방법이 구조적으로 없다.
- 제안 목록은 볼트에 있다.
- **`macp init`이 리포에 쓰던 것을 첫 태스크를 만드는 순간으로 옮긴다.** 지금 `init`은 `.macp/`와
  `AGENTS.md`를 남긴다(§4의 1번). 그 일을 하는 함수(`todo_system/lite.py:261-287`)를 부르는 자리를
  `init`(`:319`)에서, `macp add`가 태스크 파일을 쓰기 직전으로 옮긴다. `macp add`는 등록되지 않은 리포를
  거절하던 것(`:582-584`)을 그 자리에서 등록하는 것으로 바꾼다. 고르기 전의 `macp init`과 제안은 리포 쪽
  표식이 없어도 볼트를 찾는다 — 환경변수가 없고 표식도 없으면 기본 볼트다(`:120-139`).
  고른 **뒤에** 리포에 무엇이 남는지는 지금과 같다. 그 흔적 자체를 줄이는 일은 이 설계 밖이다.

**③ 새 환경변수·설정 키가 없다.** 새로 생기는 것은 프롬프트 데이터 파일 하나, 볼트 안의 상태 파일 하나,
모듈 상수 몇 개다. `macp add`가 인자를 읽는 방식이 늘 뿐이다(없음 → 제안, 숫자만 → 고르기).
사용량 줄은 기존 가드를 읽기만 한다.

### 무엇이 달라 보이나

| | 지금 | 권장안 |
|---|---|---|
| §2의 기준 ① 내 리포를 먼저 읽는다 | ✗ | ✓ 제안이 `파일:줄`을 댄다 |
| ② 도구가 먼저 내놓는다 | ✗ | ✓ |
| ③ 그 도구만의 것이 첫 세션에 | ✗ | ✓ 아래 넷 가운데 셋 |
| ④ 되돌릴 것이 없다 | 대체로 | ✓ 고르기 전에는 리포가 그대로다 |
| 큐를 채우는 일 | 보이지 않음 | **보인다, 얕게.** 읽기만 한 제안이고, 돌려 보고 찾는 discover가 아니다. README가 그 차이를 한 문장으로 말한다 |
| verify | 보이지 않음 | **근거가 보인다.** 첫 실행은 `quick`이라 워커 스스로의 확인이고, `auto`를 탄 태스크는 독립 검증의 표다. 화면이 둘을 구분해 말한다 |
| 사용량 페이싱 | 꺼져 있고 보이지 않음 | **선이 보인다**(한 줄). 판정은 여전히 루프에서만 한다 |
| 여러 건 동시 처리 | 없음 | **없음.** 여러 개를 고르면 차례로 돈다 |
| 모델 호출(확인 포함) | 3 | 3 |

지키려는 정직함이 둘 있다. 제안은 얕다 — 한 번의 읽기 호출이고, 그 질은 실제 모델로만 확인된다
(부록). 그리고 첫 실행의 확인은 독립 검증이 아니다. 그래서 화면이 "워커가 스스로 돌림"이라고 적는다.

### 버린 후보와 이유

| 버린 것 | 이유 |
|---|---|
| **(가-1) 지금의 사슬을 1인 모드에 그대로** | 명령 11개와 환경변수 1개(§4). 가장 무거운 모델로 플래너를 두 번 부르고 discover의 중앙값이 12분이라 추정 31분, 사용량 약 14배. 24시간 백오프가 사이에 있다. 이 사슬은 한도가 빠듯한 상시 운영에 맞춰 일부러 느리다(`todo_system/orchestrator/planner_mode.py:3-7`). 상시 운영의 길로 그대로 둔다 |
| **(나)를 첫 실행의 기본으로** | 5분 조건을 문서 한 줄 크기에서만 지킨다(하한 1.7분, 실제 일 7~12분). 사용량 약 3배. 사용자가 문장을 지어내야 하는 것은 그대로다. 넷 가운데 하나만 보인다. **가져오는 것**: `auto`를 탄 태스크의 결과에는 검증표가 실리고, 걸러 냈을 때 그렇게 말한다 |
| **(다) 문장 여러 개** | 사용자가 문장 셋을 지어내야 한다. 그것이 큐를 채우는 쪽이 대신할 일이다. **가져오는 것**: `macp up --once`가 받은 큐를 다 비운다 — 제안에서 둘 이상 고르면 필요하다 |
| 동시 실행 | 네 군데가 함께 바뀌어야 하고 `--once`가 가드를 끄는 결정과 부딪친다(§3). 얻는 것은 수십 초다 |
| 제안을 `macp init`에 붙이기 | `init`은 몇 번을 쳐도 같은 결과여야 하는데(`docs/design/lite-mode.md:303-305`) 칠 때마다 모델을 부르게 된다 |
| 새 동사(`macp suggest` 같은 것) | README의 명령 블록과 게이트의 0단계가 바뀌고 동사가 일곱이 된다. `macp add`의 빈 인자 자리가 이미 비어 있다 |
| 루프가 큐가 비면 제안을 스스로 태스크로 만들기 | 사용자가 시키지 않은 일이다. 1인 모드가 플래너를 띄우지 않기로 한 이유 그대로다(`docs/design/lite-mode.md:610`) |
| discover 스테이지를 짧게 돌리는 프롬프트 변형 | 스테이지가 하나 더 생긴다. 새 파이프라인은 범위 밖이다 |

### 범위와 경계

- **자매 태스크**(`macp-lite-up-readable-progress-and-result`)가 만드는 것: 진행 문장, 결과 블록의 틀
  (브랜치·PR, 바뀐 파일, 한 줄 요약, 다음 명령), 실패 이유 한 줄과 런 기록 경로, 내부 용어 숨기기,
  상세 출력 옵션. §4의 4번(걸러 낸 뒤 `dispatched`로 끝나는 화면)과 5번의 슬롯 문구는 그 태스크의
  실패·진행 표시가 다룰 화면이라 넘긴다.
- **이 설계**가 정하는 것: 그 블록에 무엇이 더 실리는가, 그리고 그 앞의 단계(제안, 고르기, 등록 시점,
  큐 비우기). 아래 leaf들은 자매 태스크가 머지된 뒤에 시작한다.
- **하지 않는 것**: 채팅 화면·모바일·데스크탑 앱, 새 스테이지, 봇 페르소나, 1인 모드 루프에 플래너나
  discover를 들이는 일. 마지막 것은 이 흐름을 실제로 써 본 뒤 따로 정한다.

## §6 구현 분할안

구현 태스크는 이 문서가 머지된 뒤 **사람이 §5를 보고** 만든다(아래 '사람이 정할 것'). 만든다면 아래
여섯 개를 차례로 잇는다. 앞의 것이 머지돼야 다음 것이 시작한다(`depends_on`). 여섯 모두 엔진 리포의
태스크이고 `todo_system/lite.py`를 함께 건드리므로 나란히 돌리지 않는다.

모든 leaf의 로컬 검증 명령은 README의 셋(`README.md:171-175`)과 공개 식별자 게이트다.

```bash
MACP_VAULT_ROOT=vault-template uv run --with pytest python -m pytest -q todo_system scripts/systemd
uv run --with ruff ruff check .
bash scripts/check_engine_isolation.sh
# + 공개 식별자 게이트(엔진 리포 밖의 운영 스크립트, 감사 대상 = 이 체크아웃, --export)
```

| # | leaf (슬러그) | 닫는 조건 한 줄 | 건드리는 곳 | `depends_on` | 그 leaf만의 검증 |
|---|---|---|---|---|---|
| 1 | `macp-lite-first-run-1-register-on-first-task` | `macp init`이 리포에 아무것도 쓰지 않고, 등록은 첫 태스크를 만들 때 일어난다 | `todo_system/lite.py`, `todo_system/i18n.py`, `todo_system/tests/test_lite.py`, `README.md`, `README.ko.md`, `scripts/check_engine_isolation.sh` | 자매 태스크 | 명령 수준 테스트: 깨끗한 HOME에서 `macp init` 뒤 리포의 `git status --porcelain`이 비어 있다 → `macp add "<문장>"`이 지금과 같은 파일을 남기고 태스크를 만든다. leg T의 1단계에 같은 단언 |
| 2 | `macp-lite-first-run-2-propose-and-pick` | `macp add`(문장 없음)가 읽기 전용으로 제안하고 `macp add <번호…>`가 고른 것만 태스크로 만든다 | `todo_system/lite.py`, `todo_system/prompts/lite-propose.md`(새 데이터 파일), `todo_system/i18n.py`, `todo_system/tests/`, 대역 픽스처 | 1 | 명령 수준 테스트(대역): 제안 뒤 리포의 상태·참조가 그대로다, 태스크 파일 0개, 호출 인자의 허용 도구가 `Read Grep Glob`뿐이고 작업 디렉터리가 사용자 체크아웃이 아니다, 근거가 없는 파일을 가리키는 항목이 빠진다, 고르기에 모델 호출이 0번이다, 범위 밖 번호는 한 줄 오류다, `macp add "<문장>"`의 기존 테스트가 그대로 통과한다 |
| 3 | `macp-lite-first-run-3-up-once-drains` | `macp up --once` 한 번이 시작할 때 큐에 있던 것을 전부 끝낸다 | `todo_system/lite.py`, `todo_system/tests/` | 2 | 명령 수준 테스트(대역): 세 건을 넣고 한 번 → 셋 다 검토 대기, `dispatched`로 남은 행 0개. 수거가 틱보다 먼저라는 기존 순서 테스트가 그대로 통과한다. 반복 횟수의 상한은 모듈 상수 |
| 4 | `macp-lite-first-run-4-result-evidence` | 결과 블록에 완료 조건·확인 근거·스테이지와 시간·남은 제안이 실린다 | `todo_system/lite.py`, `todo_system/i18n.py`, `todo_system/tests/`, 대역 픽스처(implement·verify·report) | 3, 자매 태스크 | 명령 수준 테스트(대역) 셋: `quick` 런 → 조건 문장과 `quick.md`의 확인 줄이 '스스로 확인'으로 나온다 / `auto` 런 → `verify.md` 표의 조건별 판정과 근거가 '독립 검증'으로 나온다 / verify FAIL → 통과하지 못했다는 말과 걸린 조건이 나오고 성공처럼 보이지 않는다. 사용 기록이 없으면 시간 줄이 빠진다(0으로 찍지 않는다) |
| 5 | `macp-lite-first-run-5-usage-line` | 결과에 사용량 한 줄이 실린다(표시만) | `todo_system/lite.py`, `todo_system/i18n.py`, `todo_system/tests/`, `README.md`, `README.ko.md` | 4 | 테스트: 준비해 둔 사용량 스냅숏이면 두 창의 사용률과 페이스 문장이 나온다 / 로그인 정보가 없으면 줄이 없고 오류도 네트워크 호출도 없다 / 스냅숏이 '막힘'이어도 `--once`는 그대로 돈다. README에 무엇을 읽는지 한 문장 |
| 6 | `macp-lite-first-run-6-readme-and-gate` | README의 5분 체험과 격리 게이트의 leg T가 권장 흐름이다 | `README.md`, `README.ko.md`, `docs/getting-started.md`, `scripts/check_engine_isolation.sh`, 대역 픽스처, `plugins/macp/README.md` | 5 | 아래 '완료 조건' 표 전체 |

leaf마다 완료 조건에 함께 넣을 것: 부품 테스트가 아니라 **`macp` 명령을 대역으로 끝까지 돌리는
테스트**, 새 코드의 호출 위치를 verify 기록에 적기, 새 환경변수·설정 키 0개, 본부 경로(오케스트레이터·
러너 유닛)의 출력과 인자가 그대로라는 기존 골든의 통과.

### 완료 조건 — 격리 게이트 수준

"깨끗한 HOME에서 권장 흐름이 끝까지 돌고 결과 화면에 차별점이 보인다"를 `scripts/check_engine_isolation.sh`의
leg T가 요구한다. 환경은 지금과 같다: 새 HOME, 아무것도 export하지 않음, PATH 앞의 대역 `claude`,
원격 없는 리포(`scripts/check_engine_isolation.sh:159-194`). 단계 하나라도 어긋나면 `RESULT: FAIL`이다.

| 단계 | 명령 | 통과 조건 |
|---|---|---|
| 0 | README의 명령 블록 | 여전히 `macp init` / `macp add` / `macp up` 세 줄이다 |
| 1 | `macp init` | rc 0, `vault created: <HOME>/.macp/vault`. **사용자 리포의 `git status --porcelain`이 비어 있다** |
| 2 | `macp add` (문장도 입력도 없음) | rc 0. 번호가 붙은 제안이 2개 이상이고 각각 `경로:줄` 근거가 있다. **리포의 `git status`와 참조 목록이 1단계와 같다.** 볼트의 태스크 파일은 0개다 |
| 3 | `macp add 1` | rc 0, `task added: <slug> (quick)`. 이 단계에서 대역이 불린 횟수는 0이다 |
| 4 | `macp up --once` | rc 0. 결과 블록에 ① 브랜치 `worker/<slug>` ② 그 태스크의 완료 조건 문장 ③ 대역이 `quick.md`에 적은 확인 줄 ④ 스테이지 수 ⑤ 남은 제안 수가 **모두** 있다 |
| 5 | `macp status` | 검토 대기 한 건 |
| 6 | `git log main..worker/<slug>` | 대역이 만든 커밋 |
| 7 | 사용자의 체크아웃 | 브랜치가 `main` 그대로이고, 작업 트리에서 달라진 것은 3단계의 등록 파일뿐이다 |

2단계의 제안과 4단계의 ②~⑤가 "차별점이 보인다"의 기계 판정이다. 내부 집계 줄과 원장 상태 이름이
기본 출력에 없다는 것은 자매 태스크의 조건이고 같은 구간이 함께 본다.

대역으로는 잡을 수 없는 것이 있다. **제안이 실제 리포에서 쓸 만한가**와 **실제로 몇 분이 걸리는가**다.
둘 다 실제 로그인으로만 알 수 있고, 사람의 승인을 기다릴 일이 아니다. leaf는 대역으로 통과하면 머지하고,
주간 온보딩 점검이 실제 실행의 값을 원장에 적는다(지금의 '첫 결과까지' 표에 '제안 호출 초'와 '제안 가운데
고를 만했던 수'를 더한다). 제안이 쓸모없다는 기록이 쌓이면 그때 프롬프트를 고치거나 이 흐름을 접는다.

### 사람이 정할 것

구현을 시작하기 전에 정할 것은 셋이다. 어느 것도 되돌릴 수 없는 일은 아니다. 각 항목에 이 문서의
권고를 적는다.

1. **첫 실행의 기본을 '문장'에서 '제안'으로 바꾸는가.** 권고: 바꾼다. README의 예시 문장은 "직접 시키려면"
   한 줄로 남긴다.
2. **`macp init`이 리포에 쓰지 않게 하는가(leaf 1).** 권고: 그렇게 한다. 다른 길은 `init`을 그대로 두고
   README에 적는 것인데, 그러면 "고르기 전에는 리포를 바꾸지 않는다"가 문서의 문장으로만 남는다.
3. **`macp up --once`가 끝에 사용량을 읽어 보여 주는가(leaf 5).** 권고: 보여 준다. 구독 계정의 사용량
   조회를 한 번 하는 것이고 루프는 이미 하고 있는 일이다. 원하지 않으면 leaf 5만 빼도 나머지는 선다.

## 부록

### 확인하지 못한 것

| 무엇 | 왜 | 누가 확정하나 |
|---|---|---|
| 제안의 질 — 실제 리포에서 구체적인가, 근거가 맞는가 | 실제 모델이 필요하다 | leaf 2 머지 뒤의 주간 온보딩 점검(기록 항목이고 머지 조건이 아니다) |
| 제안 호출의 실제 시간(추정 7.5~62초)과 첫 실행 전체의 분 | 위와 같다 | 위와 같다 |
| 읽기 도구만 허용한 헤드리스 호출이 쓰기를 실제로 거절하는지, 처음 보는 디렉터리에서 묻지 않고 도는지 | Claude Code의 동작이다 | leaf 2의 첫 실제 사용 |
| 1인 모드의 실제 런에서 `stages.json`에 시간·턴이 채워지는지 | 대역에서는 대화 기록이 없어 `unavailable`이었다 | leaf 4의 첫 실제 사용 |
| 로그인된 계정에서 사용량 조회가 되는지, 그 한 번의 지연 | 실제 계정이 필요하다 | leaf 5의 첫 실제 사용 |
| 설치본(wheel)에서의 흐름 전체, 특히 리포 안에서의 `macp complete` | 이 런은 게이트와 같은 체크아웃 레이아웃이었다(§4의 9번) | leaf 6, 주간 점검 |
| 프로필 없는 볼트에서 `concurrency`를 올리면 배정이 멈추는지 | 코드를 읽기만 했다(§3) | 동시 실행을 다시 볼 때 |
| 다른 도구들의 실제 첫 실행 | 공식 문서만 읽었다(§2) | — |
| 표의 운영 기록이 다른 사람의 리포에서도 비슷한지 | 한 인스턴스의 기록이다 | 주간 점검의 실제 값이 대신한다 |

### 대역이 답해야 하는 호출

leaf 2·4·6이 리포의 대역 픽스처를 넓힌다. 측정에 쓴 대역이 답한 꼴이다.

| 호출 | 알아보는 법 | 할 일 |
|---|---|---|
| 모델 확인 | 프롬프트가 `Reply with just: ok` | `ok` |
| `macp add "<문장>"` | 프롬프트에 `## The request (verbatim)` | 태스크 JSON 하나 |
| 제안 (새로) | 제안 프롬프트의 표식 | `{"proposals": [...]}` — 하나는 없는 파일을 근거로 대서 CLI가 버리는지 본다 |
| `quick` 스테이지 | 실행 메타데이터의 `stage` | 지금처럼 커밋·push·`quick.md`, 그리고 `quick.md`에 확인 줄 |
| implement · verify · report (새로) | 위와 같다 | 커밋과 `implementation_plan.md` / 조건 표가 든 `verify.md`(환경변수 하나로 FAIL도) / `report.md` |

함정 하나: 실행 메타데이터는 **`# Run metadata` 표식 뒤에서만** 읽어야 한다. report 프롬프트의 본문에 같은
모양의 예시 줄이 있어서(`todo_system/prompts/worker-report.md:176-177`), 프롬프트 전체에서 첫 일치를 찾는
지금 픽스처의 정규식(`todo_system/tests/fixtures/lite_fake_claude/claude:41-43`)은 `quick`에서만 맞는다.
측정용 대역의 첫 판이 여기서 report 스테이지를 실패시켰다.

### 측정을 다시 하려면

§4의 값은 leg T와 같은 환경을 손으로 만들면 다시 나온다: `git archive HEAD`로 엔진을 뽑아 그 가상환경의
`macp`를 쓰고, 새 HOME과 원격 없는 리포를 만들고, 엔진·Claude 쪽 환경변수를 지우고, 위 표대로 답하는
대역을 PATH 앞에 두고, §4의 '흐름마다 친 명령' 표의 순서로 명령을 친다. 임시 디렉터리는 실제 볼트의
하위나, 볼트를 가리키는 `.macp/config.toml`이 상위에 있는 곳에 두지 않는다 — `macp init`은 볼트를 현재
디렉터리의 상위에서 먼저 찾는다(`todo_system/paths.py:151-156`).
