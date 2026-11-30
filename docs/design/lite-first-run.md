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

후보마다 **오늘의 엔진**으로 끝까지 돌렸다. 격리 게이트의 README 구간(leg T,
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

지금의 `macp up --once`가 찍는 것(합성 리포, 대역):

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

지금의 세 스테이지 구성(2026-11-24부터)으로 끝난 light 런은 1건뿐이고 163초였다(78 + 30 + 54).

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
