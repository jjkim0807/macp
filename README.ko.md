# macp — Maestro Agent Control Plane

**태스크만 쌓아 두면, macp가 코딩 에이전트를 24시간 일하게 합니다.**

[English README](README.md) · [시작하기](docs/getting-started.md) ·
[동작 원리](docs/concepts.md) · [태스크 파일](docs/tasks.md) ·
[상시 운영](docs/running.md) · [설정](docs/configuration.md) ·
[문제 해결](docs/troubleshooting.md) · [보안](SECURITY.md)

> 자세한 문서는 현재 영어로만 있습니다. 이 페이지는 개요와 빠른 시작입니다.

코딩 에이전트는 눈앞의 태스크 하나는 잘 풉니다. 하지만 여러 프로젝트를 계속 굴리려면
그 이상이 필요합니다. 다음에 무엇을 할지, 모델을 얼마나 쓸지, 어떤 도구를 허용할지,
정말 끝났는지, 언제 사람이 결정해야 하는지를 누군가 정해야 합니다. macp가 그 계층입니다.

태스크를 작은 마크다운 파일로 적어 두면 macp가 나머지를 합니다.

- **분석·분할** — 모든 태스크는 조사 → 계획 → 구현 → 검증 → 보고 단계를 거칩니다.
  구현 한 단계에 너무 큰 태스크는 의존 관계가 있는 하위 태스크 2~5개로 자동 분할됩니다.
- **자원 배분** — 난이도에 따라 모델 규모(heavy·standard·light), 허용 도구, 전용 git
  worktree, 저장소별 동시 실행 슬롯을 배정합니다. 사용량 페이싱으로 자동화가 구독 한도를
  넘지 않게 합니다.
- **24시간 운영** — 데몬이 사람 없이 디스패치·결과 수집·재시도·멈춘 실행 정리를 합니다.
  사람에게는 사람이 결정할 일만 묻습니다.
- **큐 보충** — 태스크 풀이 비면 플래너가 프로젝트를 직접 돌려 보고(테스트·빌드·문서)
  다시 읽어서 필요한 일을 찾아 새 태스크로 등록합니다.

macp는 **특정 코딩 에이전트에 묶이지 않는 운영 계층**을 지향합니다. 코드는 에이전트가
쓰고, 무엇을 어떤 자원으로 언제 할지는 macp가 정합니다. 에이전트는 `Executor`
인터페이스 뒤에 있고, 스테이지 실행은 `AgentBackend` 인터페이스 뒤에 있습니다.
[Claude Code](https://code.claude.com)(`claude -p`)가 모든 스테이지를 돌립니다. 디스패치 때
능력 게이트가 스테이지에 필요한 것(예: 읽기 전용 스테이지가 기대는 허용 도구 목록)을 지킬
수 없는 백엔드를 거절합니다. 조용히 제약을 약하게 만들지 않습니다.

**실사용** — 2026-07-20부터 2026-10-20까지 저자의 인스턴스가 **22개 독립 저장소**에서
**태스크 1,080개**를 자동으로 완료했습니다. 2026년 10월 기준으로 하루 평균 약 25개입니다
(작업 원장 기준).

## 구조

- **control plane**(결정): 오케스트레이터, 플래너, 작업 원장, 사용량 가드
- **data plane**(실행): 코딩 에이전트를 구동하는 러너, 그리고 사람

둘은 파일 메일박스의 메시지와 원장으로만 대화합니다. 개인 데이터(태스크·메모리·실행
기록·비밀값)는 모두 사용자가 소유한 **볼트(vault)** 디렉터리에 있고, 이 저장소는 개인
데이터가 없는 엔진입니다. 그림과 상세는 [동작 원리](docs/concepts.md)에 있습니다.

## 5분 체험

macp가 내 저장소를 읽고 작은 할 일 몇 개를 제안합니다. 하나를 고르면 실제 Claude Code
워커가 그것을 끝내고 풀 리퀘스트를 남깁니다. 저장소에 GitHub 원격이 없으면 로컬 브랜치를
남깁니다. 결과에는 일하기 전에 적어 둔 완료 조건과 그것을 어떻게 확인했는지가 함께 실립니다.
고르기 전에는 아무것도 바꾸지 않고, 머지는 하지 않습니다.

Linux 또는 macOS, Python ≥ 3.12, [`uv`](https://docs.astral.sh/uv/), `git`, 그리고
로그인된 [Claude Code](https://code.claude.com) CLI가 필요합니다. 저장소 원격이 GitHub이면
풀 리퀘스트를 열기 위해 로그인된 [`gh`](https://cli.github.com) CLI와 그 원격에 push할 권한도
필요합니다. `gh`가 없으면 결과는 원격에 push된 `worker/<slug>` 브랜치이고, 풀 리퀘스트와
그 링크는 없습니다. macp는 한 번만 설치합니다:

    uv tool install git+https://github.com/jjkim0807/macp

그다음 내 git 저장소 안에서:

```bash
macp init          # ~/.macp/vault 를 만든다. 저장소는 그대로
macp add           # 저장소를 읽고 작은 할 일 몇 개를 제안한다. 번호로 고른다
macp up --once     # 고른 것을 돌리고 결과를 근거와 함께 보여 준 뒤 끝낸다
```

- `macp init`은 `~/.macp/` 아래에 볼트(태스크·실행 기록·메모리)를 만들고 Claude Code가
  응답하는지 확인합니다. 설정할 환경변수도, 따로 만들 볼트 저장소도 없습니다. 저장소에는
  아무것도 쓰지 않습니다.
- 문장 없이 친 `macp add`는 저장소를 읽고 작은 할 일을 몇 개(많아야 다섯) 작은 것부터
  제안합니다. 항목마다 근거가 된 `파일:줄`이 붙습니다. 읽는 것은 워커가 볼 것과 같습니다 —
  `~/.macp/work` 아래 워커 자신의 클론에 있는 기본 브랜치의 커밋된 끝을, 읽기 전용 도구로,
  모델 호출 한 번에 읽습니다. 고르기 전에는 아무것도 바뀌지 않고 태스크도 생기지 않습니다.
  목록 아래에서 번호를 치거나 `macp add 2`처럼 고릅니다(입력을 받을 수 없는 곳 — 스크립트,
  Claude Code 플러그인 — 에서는 목록 끝에 그 안내가 나옵니다). 처음에는 하나만 골라 보세요.
  파일을 한 번 읽는 것이지 테스트를 돌려 보거나 24시간 운영의 플래너를 돌리는 것이 아니라서,
  제안의 질은 파일에 보이는 만큼입니다.
- 직접 맡기려면 한 문장으로 줍니다: `macp add "README에 설치 방법 절을 추가"`.
- 어느 쪽이든 태스크는 검증된 태스크 파일이 됩니다. frontmatter를 손으로 쓰지 않고, 고르기는
  모델을 더 부르지 않습니다. 저장소의 첫 태스크를 만들 때 이 저장소를 관리 대상으로
  표시합니다: 저장소의 `.macp/`(그리고 `CLAUDE.md`·`AGENTS.md`)만 바꾸고 아무것도 커밋하지
  않습니다. 이 변경을 커밋하면 워커가 프로젝트 메모리도 읽습니다. 커밋하지 않아도 다음
  `macp add`는 '커밋하지 않은 변경' 안내만 찍고 진행합니다.
  워커는 커밋된 것만 봅니다. 원격이 있는 저장소라면 push된 것만 봅니다.
- `macp up --once`는 24시간 운영과 같은 오케스트레이터와 러너를, 쌓아 둔 것이 모두 끝날
  때까지 돌리고 끝납니다. 여러 개를 골랐으면 차례로 돕니다. 워커는 자기 클론에서
  `worker/<slug>` 브랜치로 일합니다. 내 체크아웃은 건드리지 않습니다.

GitHub 원격이 없는 저장소라면 이렇게 나옵니다(볼트의 `.macp/config.toml`에
`language = "ko"`를 두거나 `MACP_LANGUAGE=ko`일 때; 기본은 영어. 저장소와 숫자는 지어낸
것입니다):

```text
$ macp add
리포를 읽고 작은 할 일을 찾는 중… (읽기만 하고 아무것도 바꾸지 않아요)
이 리포에서 찾은 작은 할 일 — 아직 아무것도 바꾸지 않았어요
  1. README에 설치 방법 절 추가 — quick · 약 10m · README.md
     근거: README.md:1 — 제목만 있고 설치 방법이 없다
     이유: 처음 온 사람이 설치 방법을 짐작해야 한다
  2. main()이 이름 인자를 받게 — quick · 약 15m · src/app.py, tests/test_app.py
     근거: src/app.py:2 — "TODO: accept a name argument"
     이유: 인사말이 고정돼 있다
  모델 호출: 24.3초
고를 번호 (여러 개는 띄어 쓰기, 엔터 = 고르지 않음): 1
첫 태스크라 리포를 등록했어요: /home/you/my-project
  리포에서 바뀐 파일(커밋하지 않음): .macp/config.toml, .macp/memory/index.md, AGENTS.md
  워커는 커밋된 것만 봐요 — .macp/를 커밋하면 프로젝트 메모리도 함께 읽어요
태스크 추가: readme-install-section (quick) — README.md에 설치 방법 절이 있다
  파일: /home/you/.macp/vault/Todo/items/readme-install-section.md
아직 고르지 않은 제안 1개 — macp add 2
다음: macp up --once

$ macp up --once
태스크 1개를 워커에 보냈어요
워커가 “README에 설치 방법 절 추가” 작업 중… (41초)
워커가 끝났어요 (41초)

결과: README에 설치 방법 절 추가 (readme-install-section)
  상태: 검토 대기
  브랜치: /home/you/my-project의 worker/readme-install-section
  바뀐 파일: 1 file changed, 6 insertions(+)
    README.md | 6 ++++++
  요약: README에 uv tool install 한 줄로 된 설치 절을 추가함
  완료 조건: 일하기 전에 적어 둔 것 2개
    · README.md에 "설치" 절이 있다
    · 그 절에 uv tool install 줄이 있다
  확인: 스스로 확인 — 워커가 직접 돌림: `grep -n "^## 설치" README.md` → 1 match
  이 실행: 스테이지 1개
  걸린 시간: 41초 · 14턴
  다음에 칠 명령:
    git -C /home/you/my-project diff 3f2c1a9 worker/readme-install-section
    git -C /home/you/my-project merge worker/readme-install-section
    macp complete readme-install-section

사용량: 5시간 창 12% · 주간 31% — `macp up`으로 계속 돌리면 페이스 선(5시간 창 64% · 주간 47%)을 넘을 때 새 일을 멈춰요
아직 고르지 않은 제안 1개 — macp add 2
```

결과가 "브랜치가 하나 생겼다"에 더하는 것:

- **완료 조건** — 일을 시작하기 전에 태스크에 적어 둔 조건.
- **확인** — 누가 확인했는지를 드러내는 말로 적은 확인 방법. 이 예처럼 작은(`quick`) 태스크는
  워커가 스스로 확인하고, 줄이 그렇게 말합니다. 큰 태스크는 따로 띄운 검증 세션을 거치고,
  블록이 조건마다 그 판정과 근거를 보여 줍니다(`확인: 독립 검증`). 검증 세션이 걸러 내면
  통과하지 못했다는 말과 걸린 조건이 나오므로, 실패한 브랜치가 성공처럼 보이지 않습니다.
- **이 실행** — 스테이지 수와, 런이 기록했으면 걸린 시간과 턴 수.
- **사용량** — 구독 사용량, 표시만 합니다(다음 문단).
- **남은 제안** — 고르지 않은 것. 저장소가 아니라 볼트에 남습니다. 나중에 `macp add 2`로
  고르고, 문장 없는 `macp add`를 다시 치면 저장소를 새로 읽어 목록을 바꿉니다.

GitHub 원격과 `gh`가 있으면 브랜치 대신 풀 리퀘스트 링크가 나오고, 다음 할 일은 그 PR을
검토하고 머지하는 것입니다. 워커가 실패하거나 물어볼 것이 있으면 그 이유와 런 기록 경로가
나오고, 실패한 태스크가 있으면 `macp up --once`는 1로 끝납니다. 나중에 `macp status`도 같은
블록을 보여 줍니다. `macp up --once --verbose`는 엔진의 상세 출력(틱 집계·우편함 메시지·원장
상태)도 함께 찍습니다.

`macp up`은 포그라운드에서 루프를 계속 돌리며 Claude 구독 사용량에 맞춰 페이스를 조절합니다.
`macp up --once`는 쌓인 태스크를 바로 처리합니다. 그 결과 끝에는 사용량 한 줄이 붙습니다.
루프의 사용량 가드가 읽는 것과 같은 스냅숏을 `~/.claude/.credentials.json`의 로그인으로 읽어
Claude 로그인의 5시간·주간 사용률과 `macp up`이 새 일을 멈출 페이스 선을 보여 줍니다. 표시만
하고 `--once`는 이 줄 때문에 기다리지 않으며, 로그인 파일이 없으면 줄을 뺍니다. `macp up --service`는 루프를 systemd
사용자 유닛 하나로 설치합니다.

워커는 내 사용자 권한으로 도는 헤드리스 에이전트입니다. 먼저 [SECURITY.md](SECURITY.md)를
읽으세요. [시작하기](docs/getting-started.md)가 각 단계를 설명하고, 수동 루프도 그대로
안내합니다. `bash scripts/check_engine_isolation.sh`가 이 흐름(`macp init`, `macp add`,
`macp add 1`, `macp up --once`, `macp status`)을 깨끗한 HOME에서 `claude` 대역으로 돌립니다.
위의 명령 블록이 바뀌거나, 고르기 전에 저장소가 바뀌거나, 고르기가 모델을 부르거나, 결과
블록에 브랜치·완료 조건·확인·스테이지 수·남은 제안 중 하나라도 없으면 실패합니다.

이 문서들이 말하는 `macp`는 위 설치 줄로 설치한 명령입니다. 개발 체크아웃의 `scripts/macp`
래퍼는 다른 프로그램(프로젝트/프로필 CLI)입니다.

### 이미 Claude Code를 쓰고 있다면

위 설치 줄로 macp를 설치했다면, 아무 Claude Code 세션 안에서 한 번만 추가합니다:

    /plugin marketplace add jjkim0807/macp
    /plugin install macp@macp

그다음부터는 모든 세션에서 같은 명령을 슬래시 명령으로 씁니다: `/macp init`, `/macp add`
(제안 목록을 보여 줍니다 — `/macp add 2`로 고릅니다), `/macp add "<한 문장>"`,
`/macp up --once`, `/macp status`. 플러그인에는 자체 코드가
없습니다. 슬래시 명령은 `macp` 명령을 실행하고 그 출력을 보여 주며, `/macp up`은 세션의
백그라운드에서 실행됩니다. 이 저장소처럼 다른 `/macp` 명령이 이미 있는 곳에서는
`/macp:macp`로 부르세요. 자세한 내용은 [plugins/macp](plugins/macp/README.md)에 있습니다.

## 누구에게 맞는가

여러 저장소에서 코딩 에이전트를 상시로 돌리려는 개인이나 소규모 운영자에게 맞습니다.
에이전트가 사용자 계정 권한으로 일해도 되는 자기 머신이나 VM이 있어야 합니다.

팀용 호스팅 SaaS를 원하면 맞지 않습니다. 사람 없이 실계좌로 거래하거나 프로덕션에
배포하기를 기대해도 맞지 않습니다.

## 상태

macp는 저자의 프로젝트들을 매일 운영하고 있습니다. 핵심(태스크 CLI·오케스트레이터·단계형
러너·사용량 가드·대시보드)은 테스트되어 있고 단독으로 동작합니다. 다만 개인 규모의
시스템을 그대로 공개한 것이라 남은 한계가 있습니다.

- 일부 연동(카카오톡/Slack 알림, 앱 베타 배포)은 저자 환경에 맞춰져
  있습니다. 설정 파일이 있을 때만 켜집니다.
- 워커 프롬프트(`todo_system/prompts/`), 코드 주석, 로그 메시지 일부가 한국어입니다.

## 기여하기

이슈를 먼저 열어도 되고, 바로 PR을 보내도 됩니다. PR을 열기 전에 [개발](#개발) 절의
세 명령을 로컬에서 돌리세요. 셋 다 0으로 끝나야 합니다. 이 저장소는 공개 저장소입니다.
이메일·호스트명·개인 경로 같은 개인 식별자를 커밋하지 마세요.

## 개발

```bash
MACP_VAULT_ROOT=vault-template uv run --with pytest python -m pytest -q todo_system scripts/systemd
uv run --with ruff ruff check .
bash scripts/check_engine_isolation.sh
```

GitHub Actions는 쓰지 않습니다. 검사는 로컬에서 돌립니다. 전체 테스트는 몇 분 걸립니다.
저장소 지도는 [docs/concepts.md](docs/concepts.md#repository-map)에 있습니다.

## 라이선스

MIT — [`LICENSE`](LICENSE)를 보세요.
