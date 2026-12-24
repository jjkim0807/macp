# Dashboard parity: what the web page and the Android app render the same way

The dashboard has two clients: the web page served by `scripts/macp_dashboard.py`
and the Android app `macp-dashboard-android`. Both read the same `/api/status`.
The server makes every decision, and the clients only render what it sends.
This file is the engine-side contract for the parts a client must implement. The
operator vault keeps its own `docs/dashboard-parity.md`, and for these sections
that copy points here. The older contracts that code comments cite (the theme
tokens, the human `why` table, the queue) are still in the vault's copy.

## Page layout

The page used to open with the project overview, so the decisions sat below it.
It also drew one task in two or three places: a prerequisite chain under the
person's 「대기 중 (블록)」 and again under the queue's 「선행 대기」, a parked task
under 결정할 것 and again under 깨진 것 with the same card, and a failed retry under
깨진 것 and again under 대기 중. Now the page reads top-down in the order a person
acts, each task is in one place, and one state has one word. The screenshots
behind these rules come from `scripts/dashboard_screens/` (six synthetic cases,
before and after).

### 1. Section order

| # | section (ko title) | from `/api/status` | default |
|---|---|---|---|
| 1 | status card: the state line and three counts, 결정·급한 것 · 깨진 것 · 실행 중 | `worker_state`, the lists below | always shown |
| 2 | 결정할 것 · 🔥 급한 것, then the folds 🎓 현생 · 🛠 개발 프로젝트 · 🔗 선행 대기 · ⏳ 시작일 전 | `human`, `human_later` | urgent rows open, folds closed |
| 3 | 깨진 것 | `attention` | open; hidden when empty |
| 4 | 실행 중 | `running` | open |
| 5 | 대기 중, then the folds ⏳ 시작일 전 · 🔗 선행 대기 | `waiting`, `queue_upcoming`, `queue_blocked` | closed |
| 6 | 프로젝트, then the fold 보류 | `projects` | open, top 5 |
| 7 | 사용량 대비 결과 | `usage_value` | closed |
| 8 | 시스템 상세 (history, agents, …) | `recent`, `runs`, `agents`, … | closed |

Why this order: a person opens the page to see whether anything is theirs. The
first screen answers that with the three counts and, right under them, the list
only a person can clear. Broken runs come next, because some of them turn into a
person's job. Running and waiting say what the machines are doing. The project
overview summarizes all of the above as progress bars, so it reads after them,
not before. The three counts follow the sections they count, in the same order.

### 2. One task, one place

The seven lists that draw a task as something to do or being done hold each
task **at most once**: `human`, `human_later`, `attention`, `running`,
`waiting`, `queue_upcoming` and `queue_blocked`. The server settles this in
`collect_status`. A client draws each list where it always has and never
removes duplicates itself. Rows only leave lists. No key changes name or type.

Who keeps a task that several lists would hold:

1. **The ledger first** (it says what is happening now), then the task file.
   The order is: running (`running`) → assigned to a worker (`waiting`,
   `wait: "assigned"`) → parked for a person (`human`, `why: "parked"`) →
   broken (`attention`) → queued (`waiting`) → start date ahead
   (`queue_upcoming`) → waiting on prerequisites (`queue_blocked`) → a person's
   to-do (`human`) → a person's to-do with a start date ahead (`human_later`).
   The first list in this order keeps the task.
2. **A parked task is the person's row.** It is drawn under 결정할 것 with its
   decision and triage cards, and no longer in `attention`. The exception is a
   park the engine carries on by itself (triage rule `vault_conflict_retry` or
   `rescope_pending`): a person has nothing to do there, so it stays in
   `attention` only.
3. **A prerequisite chain** (`worker_mode: blocked` with `depends_on`) belongs
   to whoever takes it when its prerequisites are done. If the worker takes it
   (`on_unblock` is a worker mode, `auto` by default, with no `human_gate`, no
   `auto_activate: false` and no decision marker), it is in `queue_blocked`
   only. If a person takes it (`on_unblock: manual`, `human_gate: true` or a
   decision marker), it is in the person's 🔗 선행 대기 fold only (`human`,
   `why: "blocked"`). A task blocked by hand without `depends_on` is the
   person's, because no chain will release it.
4. **A failed run the orchestrator retries by itself** is in `attention` only,
   and its row gains two keys from the queue: `wait` (`cooldown` or
   `capacity`) and `wait_text`, the line the queue used to show (「실패 쿨다운 —
   06:28 재시도 예정 (↻1)」). A failed task someone took over by hand
   (`worker_mode: manual`) stays in `attention` until its ledger row closes.
5. A parked row's `title` is the task's title (it used to be the slug).
6. **No list is cut after the placement.** `attention` carries every broken
   row, however many. It used to keep its first twelve after the placement had
   already taken those tasks out of the other lists, so a retry, a hand-over
   or an engine park past row twelve was in no list at all. The web folds
   same-group rows, and its 깨진 것 count is the list's length.

Outside the rule: `projects` (one overview card per parent task), `recent` and
`runs` (history, which repeats tasks by nature), and `active` and `queue`. Those
two are the pre-split names of `running` and `waiting`: each is a subset of its
list, and a client draws one or the other.

### 3. One word per state

| word (ko / en) | where | meaning |
|---|---|---|
| 결정할 것 · 🔥 급한 것 / To decide · 🔥 urgent | person section | decisions, and a person's tasks that are due soon or parked |
| 깨진 것 / Broken | section, status count | a run failed, or the engine resumes a park by itself |
| 실행 중 / Running | section, status count, `in_progress` badge | a worker is executing it |
| 대기 중 / Waiting | section | not running yet: assigned, or queued with one line why |
| 시작일 전 / Before start date | a fold of the person's section and of 대기 중 | `not_before` is ahead; the section says whose |
| 선행 대기 / Waiting on prerequisites | a fold of both sections; the badge of a `why: "blocked"` row and of a held project with `status: blocked` | something must happen first: a `depends_on` task, or a blocker written by hand |
| 보류 / On hold | the projects' fold; the badge of a project with `status: waiting` | a parent task set aside |
| 검토대기 / review | the badge of a parked row | a run waits for a person |

Gone: 「대기 중 (블록)」 (it said 대기 중, like the queue), 「예약됨」 (it meant 시작일 전,
and 예약 is the calendar's word for a time block), the red 「블록」 badge (an error
colour for a wait; 선행 대기 is gray now), 「주의」 (the old count label), the
English 「failed·사람대기」 in a title, 「task」 inside Korean sentences, and
「유휴 (idle)」 / 「idle」 (now 유휴).

Ledger states are words, not codes: 완료 · 실패 · 연기됨 · 실행 중 · 접수됨 · 배정됨 ·
사람 대기 (done · failed · deferred · running · accepted · assigned · awaiting
human). The raw state stays in the tooltip, and an unknown state shows as it is.
The rows of 실행 중 draw no 실행 중 badge, because the title already says it.

The numbers inside 시스템 상세 are operator metrics with their own definitions.
For example, `queue` there is `todo.dispatchable` (open tasks a worker could
take, running ones included), so it can differ from the 대기 중 count.

### 4. Row rules (web and app alike)

1. A `human` row with a `decision` card or `urgent: true` has `group: ""`, so
   it is never folded under a project header (a fold hid a PR's [머지]).
2. A row whose own card already says its note carries **`note_in_card: true`**
   (additive; absent otherwise). Examples: a decision row whose note is the
   card's question, and a broken or parked row whose ledger note the triage card
   quotes (「멈춘 이유: …」, 「워커 메모: …」). Draw the card and skip the note line.
   A row with a card and an empty note draws no 「—」. `recent` rows share their
   objects with `attention` rows and can carry the key; history ignores it.
3. A broken row with `wait_text` draws it as a line under the note.
4. The decision and triage cards take the row's full width on their own line,
   under the title and badges, not the column left of the badges (at 390 px that
   column squeezed the options to half the screen).
5. A project's ⚠ N counts its tasks parked for a person or failed. Draw it in
   the attention colour (web: `b-wait`). Red stays with the 실패 badge.
6. A project chip's hue comes from its name and its lightness from the theme
   (dark 74%, light 26%), so it is readable in both. In light it used to read
   1.4:1.
7. At a 390 px width there is no horizontal scroll. A project title keeps at
   least 45% of its row, and the badges wrap. The header keeps the name, state,
   graph and theme buttons, and drops the clock and subtitle (the footer has the
   last update time).
8. Filled buttons with blue text (card buttons, 더보기, …) use the badge rule's
   text colour (`--blu` mixed 25% toward `--fg`): plain `--blu` read 4.34:1 in
   light.

### 5. App follow-up

The duplicates are gone for the app too, since rows left the lists on the
server. To match the page, `macp-dashboard-android` should:

1. Order its sections as in §1 and show the three first-screen counts in that
   order, labelled 결정·급한 것 · 깨진 것 · 실행 중.
2. Draw parked rows and their cards in the person's list only, and stop
   expecting them in `attention`. An app that merged the two lists by slug can
   drop that merge.
3. Draw `wait_text` on a broken row. There is no retry row for it in 대기 중 any
   more.
4. Skip the note line of a row with `note_in_card: true`, and draw no 「—」 under
   a card.
5. Use the words of §3: 선행 대기 as a gray badge (not red) and as both
   prerequisite folds, 시작일 전 for both start-date folds, 깨진 것 as the broken
   title, 유휴 for idle, Korean state badges instead of raw codes, and no state
   badge on running rows.
6. Never fold a row with `group: ""` (now urgent rows as well as decisions).
7. Give project chips a lightness per theme, and draw the project ⚠ in the
   attention colour.
8. Put the cards on their own full-width line. At 390 px, keep room for the
   project title and keep the name in the header.
9. Drop the 시스템 상세 count badge if the app copied it.

### 6. Where each side lives

- Placement: `scripts/macp_dashboard.py` (`PLACEMENT_KEYS`, `ENGINE_PARK_RULES`,
  `_placement_rank`, `_settle_owners`, `_one_place`, `_said_in_card`), called
  from `collect_status`.
- Words: `DASHBOARD` in `todo_system/i18n.py`. Each phrase has one key, and a
  phrase used in several places is one key used several times.
- Web client: the page template (`humanRow`, `attnRow`, `activeRow`, `projRow`,
  `noteLine`, `badge` with `ST`, `pchip`).
- Screenshots: `scripts/dashboard_screens/`; its README says how to re-run them.
- Tests: `todo_system/tests/test_macp_dashboard_one_place.py`. It serves the six
  synthetic vaults through the real `serve()` and checks the `/api/status` body:
  no task twice across the seven lists, the old names inside their lists, the
  same tasks as with placement switched off, the row rules above, and the
  section order of the page.

## Running and waiting

A task used to show as "in progress" from the moment the orchestrator pushed it
into a worker's mailbox, although nothing ran until that worker took it out —
sometimes days later. The orchestrator now assigns a task only to a worker with
a free slot, and the page shows two groups: what a worker is executing, and
what is waiting, with the one line that says why.

### 1. The `running` and `waiting` fields in `/api/status`

Both are top-level lists and **additive**. An older server sends neither; a
client then falls back to `active` (for running) and `queue` (for waiting), as
the web page does. `active` and `queue` keep their old meaning.

```json
"running": [
  {"task": "demo-3-api", "title": "API", "project": "demo", "group": "demo",
   "state": "in_progress", "agent": "worker-default", "agent_is_default": true,
   "age": "12m", "updated": "2026-11-25T17:25:51+09:00"}
],
"waiting": [
  {"slug": "demo-4-ui", "title": "UI", "project": "demo", "group": "demo",
   "wait": "assigned", "reason": "assigned to `worker-default` — starting shortly",
   "agent": "worker-default", "since": "2026-11-25T17:30:02+09:00"},
  {"slug": "demo-5-docs", "title": "Docs", "project": "demo", "group": "demo",
   "wait": "no_slot", "reason": "`worker-default` has no free slot (2/2 in use)",
   "agent": "", "since": "2026-11-24"}
]
```

`running` holds the ledger rows whose state is `accepted` or `in_progress`: a
worker took the task and its stages are executing. A row has the same keys as a
row of `active` (`task`, `title`, `project`, `group`, `state`, `agent`,
`agent_is_default`, `age`, `updated`, …). A `dispatched` row is **not** running.

`waiting` holds every task that is not executing yet, in the order it will
start: first the tasks already assigned to a worker (ledger `dispatched`: handed
to a free slot, about to start), then the queue in the orchestrator's tick
order.

| key | type | render as |
|---|---|---|
| `slug`, `title`, `project`, `group` | string | The row's label, as in `queue`. |
| `wait` | string | Do not branch the layout on it. A stable id for a badge: `assigned`, or one of the queue's verdicts (`next_tick`, `no_slot`, `checkout_busy`, `gradle_cap`, `usage_hold`, `paused`, `budget`, `cooldown`, `capacity`, `low_memory`, `host_in_use`). The list can grow, so handle an unknown value like any other. |
| `reason` | string | One line: why the task is not running yet. Always present. |
| `agent` | string | The worker an `assigned` row was given to; `""` for a queued row (it goes to whichever worker has room). |
| `since` | string | When the wait began (ISO date or date-time), or `""`. |

`no_slot` is new: the task's worker has no free slot. The reason names the
worker and its slots (`used/max`), or says its slot heartbeat stopped.

Every sentence is already in the server's UI language. A client never
translates or rewords it, and never works out a reason by itself.

### 2. Client rules (web and app alike)

1. Two groups: 「실행 중」 from `running`, 「대기 중」 from `waiting`. The first-screen
   count is `running.length`.
2. Draw `waiting` in the order received, with no sorting and no folding by
   project: the order is the information. Show `reason` under the title.
3. `queue_upcoming` (start date ahead) and `queue_blocked` (waiting on other
   tasks) stay under the waiting group, as the folds 시작일 전 and 선행 대기. They
   hold the worker's tasks only: a person's task with the same wait is in the
   person's section ([Page layout §2](#2-one-task-one-place)).
4. Both lists are read-only: no buttons, no request of their own.
5. At a 390 px width there is no horizontal scroll.

### 3. Where each side lives

- The slot gate and the wait verdicts: `todo_system/orchestrator/orchestrator.py`
  (`_slot_gate`, `queue_snapshot`).
- Server wiring: `scripts/macp_dashboard.py`, where `collect_status` builds
  `running` and calls `collect_waiting` for `waiting`.
- Web client: `update` reads `d.running` and `d.waiting`; `queueRow` draws a
  waiting row.
- Android app: `macp-dashboard-android` renders the same two fields, tracked as
  a follow-up task.

## Triage cards

The attention list used to show only a slug and a short note. To find out why a
task stopped, someone had to read the ledger, the run artifacts and the task file
by hand. Now the server attaches a **triage card** to every row a person may need
to act on. The card says why the task stopped and offers buttons that run the
fix through the engine's existing paths.

The source of truth for the rules is the module docstring of
`todo_system/orchestrator/triage.py`. This section restates what a client needs.

### 1. The `triage` field in `/api/status`

The field appears on:

- every row of `attention` (ledger state `failed` or `awaiting_human`;
  deferred rows never reach this list), and
- every row of `human` whose `why` is `"parked"`.

Rows of `recent` are the same objects as the attention rows, so they can carry
the field too. Active rows, deferred rows and other human rows never have it.
A parked task is in `human` only, so its card shows once. A park the engine
carries on by itself stays in `attention` only ([Page layout §2](#2-one-task-one-place)).
The field is **additive**. When it is absent (an older server, a closed task,
or a diagnosis that failed), render the row exactly as before.

```json
"triage": {
  "rule": "review_pr",
  "reason": "PR이 열려 있고 머지만 남았어요",
  "evidence": ["PR: https://github.com/example/app/pull/12",
               "검증: PASS (20261120T154935-demo)",
               "auto_merge: false — 사람 머지를 기다리는 설정"],
  "advice": "검토하고 [머지]하세요",
  "actions": [{"id": "merge", "label": "머지",
               "hint": "[머지] = PR을 squash 머지해요 — 다음 틱에 태스크가 닫혀요"},
              {"id": "instruct", "label": "지시 추가",
               "hint": "[지시 추가] = 적은 한 줄을 태스크 md에 남기고 그 지시대로 다시 돌려요"},
              {"id": "cancel", "label": "취소",
               "hint": "[취소] = 태스크를 cancelled로 닫아요 — PR과 브랜치는 그대로 남아요"}]
}
```

| key | type | render as |
|---|---|---|
| `rule` | string | Do not render it. It is a stable id for tests and analytics. Never branch the layout on it. |
| `reason` | string | One sentence in bold: why the task stopped. |
| `evidence` | string[] (0–6) | Muted lines, in order: what the server saw (note, PR, verdict, agent, …). |
| `advice` | string | One sentence: the recommended next step. It may name a manual step no button can do. |
| `actions` | {id, label, hint}[] (0–3) | One button per entry, in order, with `label` as its text. The list may be empty. |
| `actions[].hint` | string | One muted line per button, under the buttons, in the same order: what that button does (`[재개] = …`). An older server sends no `hint`; then show nothing. |

Every sentence is already in the server's UI language. A client never
translates, rewords or completes it. The web card and the app show the same
`reason`, `evidence`, `advice`, `label` and `hint` strings, so both say the
same thing about the same row.

`rule` is one of `merged_blocked`, `orphan_redelivery`, `workflow_scope`,
`nonff_push`, `remote_no_pr`, `human_misroute`, `reaped_off`, `ui_merge_hold`,
`device_unverified`, `vault_conflict_retry`, `review_pr`, `rescope_pending`,
`timeout_park`, `decision`, `blocked`, `result_no_pr` or `fallback`. The list
can grow, so handle an unknown value like any other. `decision` is a park that
asked a question: the row's decision card carries it (see
[A parked run's question](#6-a-parked-runs-question)), so this card offers only
[취소].

A `review_pr` card without [머지] names one cause, never "A or B": no PR, a
conflict with main (how many files and the first one), a failed verify check
(the command and its output), or a refused merge (its reason). The advice asks
the one question a person has to answer, e.g. 「충돌 파일 2개(첫 파일 …)를 어느 쪽에
맞출까요?」.

`vault_conflict_retry` is a vault task's PR that conflicts only in files the
engine writes (`Worker/**`, `Memory/index.md`, episodes, playbooks, session
journals) or in other tasks' md. Nothing there is a person's to decide: the
engine retries the rebuild and merge every 15 minutes, up to 24 times, sends no
alert meanwhile, and offers only [취소]. If the retries do not clear it, or the
conflict turns out to be in the run's own files, the row becomes a `review_pr`
card again and one alert goes out.

### 2. `POST /api/action`

A button posts the card's task and the chosen action:

```http
POST /api/action
Content-Type: application/json
Authorization: Bearer <dashboard token>        (the web page sends its cookie instead)

{"task": "<slug>", "action": "merge" | "resume" | "cancel" | "instruct" | "done", "text": "<one line>"}
```

- The request needs the same auth as `GET /api/status`. Only
  `application/json` is accepted, and the body must be at most 4096 bytes.
- `text` is required for `instruct` and ignored otherwise. It must be one line
  (no control characters or newlines) of 1–500 characters after trimming.
- The server diagnoses the task **again at click time** and runs the action only
  if that fresh card still offers it. A stale screen therefore cannot act. For
  example, a second [재개] after the first one returns `409`.
- A fifth id, `answer`, goes to the same route but is not a triage card button.
  It is the reply to a decision card, with its own body (`option` or `text`)
  and its own click-time check. See [Decision cards](#decision-cards).

- `done` is not a triage card button either. The detail screen of a person's own
  task offers it (`view.close`, see [Detail screens](#detail-screens)).

What each action runs (no new mechanism):

| action | path |
|---|---|
| `merge` | `gh pr view` on the card's PR. Only an OPEN PR whose head branch is `worker/<slug>` (or a `worker/<slug>-rN` retry branch) passes. Then `gh pr merge <n> --repo <owner/repo> --squash`, with no `--admin`, `--auto` or `--delete-branch`. The next orchestrator tick closes the task. |
| `resume` | `resume.schedule`, the body of `cli resume`. The next tick re-dispatches the task. |
| `cancel` | The task md gets `status: cancelled` and a Progress Log line, and that one file is committed in the vault on `main`. |
| `done` | The task md gets `status: done` and a Progress Log line, committed the same way. Nothing else runs. |
| `instruct` | A Progress Log line `- <date>: 사용자 지시(대시보드): <text>` is committed the same way, then a resume is scheduled after that commit. |

The response is always JSON `{"ok": bool, "message": string}`. The one
exception is the auth gate's own `401`/`429`, which are unchanged text/plain
replies.

| status | meaning | `ok` |
|---|---|---|
| 200 | The action ran. `ok` says whether it worked (a refused merge, a vault not on `main`, …). | true / false |
| 400 | Bad JSON, an unknown slug format, an action id outside the set, or bad `text`. For `answer`: a malformed or out-of-range `option`, bad `text`, or not exactly one of the two | false |
| 404 | No ledger row for the task. For `answer`: no task md | false |
| 409 | The fresh card does not offer this action. For `answer`: the task is not a decision that can be answered now | false |
| 413 / 415 | The body is too large, or the request is not JSON | false |
| 500 | The diagnosis itself crashed (see the dashboard log) | false |

`message` is always a sentence for the user. It never contains an HTTP status,
gh/git stderr or a path; those go to the server log only. Show it as it is.

### 3. Irreversible steps never get a button

The action ids form a closed set: `merge`, `resume`, `cancel`, `instruct`,
`answer` and `done`. There is no id for deploying, submitting, publishing, deleting or
acting in the user's name, and the server answers any other id with `400`
before it looks at the task. A task md with `human_gate: true` (an irreversible
step is still pending) keeps only `cancel`, and its advice tells the person to
do the step by hand.

`answer` is never one of a triage card's buttons. It is the reply to a decision
card, and it only records what was chosen
(see [An answer only records](#3-an-answer-only-records)).

### 4. Client rules (web and app alike)

1. Render only: `reason`, `evidence`, `advice`, and one button per `actions[]`
   entry with its `label`. Make no client-side judgment and add no extra buttons.
2. Show no confirm dialog. The click is the approval.
3. Disable the card's buttons while its request is in flight.
4. `instruct` opens a one-line input (max 500 characters) with a send button. An
   empty input shows a local hint and sends nothing.
5. Show the response `message` on the card in a success or error color. On a
   network failure or a reply that is not JSON, show a fixed local sentence
   (web: 「요청을 보내지 못했어요 — 연결을 확인하세요」). Never show the HTTP status.
6. A merge or cancel can remove the row on the next poll, so keep the message
   visible elsewhere for a while (web: a toast on the status card for 15 s).
7. Tapping inside the card must not open the task detail.
8. At a 390 px width there is no horizontal scroll.
9. Refresh after an action. The server invalidates its cached status, so the
   next poll already shows the new state.

### 5. Where each side lives

- Rules and the facts they read: `todo_system/orchestrator/triage.py` (`diagnose`,
  `gather`).
- Actions: `todo_system/orchestrator/triage_actions.py` (`run_action`).
- Server wiring: `scripts/macp_dashboard.py`, where `_attach_triage` (called by
  `collect_status`) adds the field and `Handler._post_action` serves the POST.
- Web client: `triBlock`, `triAct`, `triSend` and `triClick` in the page
  template, called from `attnRow` and `humanRow`.
- Android app: `macp-dashboard-android` renders the same fields, tracked as a
  follow-up task.

## Decision cards

Some tasks are finished except for one choice a person has to make. Such a task
used to get a calendar block, and the block kept moving while the answer took
ten seconds. Now the server attaches a **decision card** to the task's row: the
question, one button per option, and a one-line box for any other answer. One
click records the answer in the task file.

The source of truth is the "Decision cards" part of the module docstring of
`todo_system/orchestrator/triage.py`. This section restates what a client needs.

### 1. The `decision` field in `/api/status`

The field appears on a row of `human` when both hold:

- the row's `why` is `"owned"` or `"parked"`, and
- the task md raises a decision that can be answered now: it has
  `needs_decision: true` or the `decision` tag, its status is not closed, its
  `worker_mode` is not `blocked`, and its `not_before` is not still ahead.

A `parked` row whose task file raises no decision can instead carry the
question its run asked, with a few more keys (§6).

Rows with `why: "blocked"` and rows of `human_later` never have it (it is not
that person's turn yet), and no other list carries it. The field is
**additive**. When it is absent (an older server, an answered task, or a card
that failed to build), render the row exactly as before. A `parked` row can
carry both `decision` and `triage`; draw the decision card first.

```json
"decision": {
  "question": "Pick a budget plan",
  "options": ["(a) raise the cap to 30",
              "(b) split a separate budget: API only",
              "(c) hold"]
}
```

| key | type | render as |
|---|---|---|
| `question` | string | One sentence in bold. It is the task's `next_action` as one line (at most 300 characters). It may be empty; then draw no question line. |
| `options` | string[] (0–6) | One button per entry, in order, with the entry as its text, unchanged. Each is one line of at most 200 characters. The list may be empty; the text box is then the only way to answer. |

Both are the task author's words. A client never translates, rewords,
shortens, sorts or filters them.

The server also decides where the row goes, so a client keeps drawing rows in
the order and sections it already uses:

- the row has `urgent: true`, whatever its due date or time block, so it is
  counted in the first-screen decision number and drawn in the urgent section;
- rows with a card come first in `human`;
- the row has `group: ""`, so it is never folded under a project header.

### 2. `POST /api/action` with `action: "answer"`

The card answers through the same route as the triage buttons, with the same
auth, content type and size limit:

```http
POST /api/action
Content-Type: application/json
Authorization: Bearer <dashboard token>

{"task": "<slug>", "action": "answer", "option": 2}
```

or, for an answer that is not one of the options:

```json
{"task": "<slug>", "action": "answer", "text": "<one line>"}
```

- Send **exactly one** of `option` and `text`.
- `option` is the position of the chosen entry in the `options` the server
  sent, **counted from 1**. It must be a JSON integer.
- `text` is one line (no control characters or newlines) of 1–500 characters
  after trimming.
- The server reads the task md **again at click time**. A card that was
  answered a moment ago, or a task that was closed, returns `409`. The reply
  `message` says which choice was recorded, so a client can show it as is.

What the server writes, as one commit of the one task file in the vault on
`main`:

- a Progress Log line `- <date>: 결정(대시보드): <the option's text, or the
  answer>` (`decision (dashboard):` when the server's UI language is English),
  with the chosen words verbatim;
- `needs_decision: false`, and the `decision` tag and `decision_options` are
  removed, so the card is gone on the next poll;
- `next_action` becomes a short sentence naming the choice, and `updated` moves.

When the task is assigned to a human agent and that assignment is still
waiting (ledger `kind: human`, state `awaiting_human`), the server also sends
the orchestrator **one** reply of type `needs-input` carrying the answer. The
orchestrator stores it as the row's note and leaves the row waiting. A client
does nothing for this.

The response is JSON `{"ok": bool, "message": string}` under the rules of
[Triage cards §2](#2-post-apiaction):

| status | meaning | `ok` |
|---|---|---|
| 200 | The answer was handled. `ok` is false when nothing was recorded (a vault not on `main`, a busy vault, …), and also when the record was committed but the reply to the orchestrator could not be sent; `message` says which. | true / false |
| 400 | `option` is not an integer ≥ 1 or is past the end of the list, `text` is malformed, or the body does not carry exactly one of the two | false |
| 404 | No task md for that slug | false |
| 409 | The task is not a decision that can be answered now (already answered, closed, blocked, not yet due) | false |
| 413 / 415 | The body is too large, or the request is not JSON | false |
| 500 | The card could not be read (see the dashboard log) | false |

### 3. An answer only records

The button writes the choice down. It does nothing else, whatever the chosen
words say.

- The server does not merge, resume, cancel, dispatch or close anything on an
  answer. The task's `status` stays as it was, because the server cannot tell a
  choice that ends the task from one that leaves a step to do.
- An option may name a step that cannot be undone: a payment, a commitment, a
  deletion, a submission, a publication. Choosing it records that choice and
  runs nothing. Carrying it out belongs to a follow-up task or to the person,
  under the usual human gate.
- Handing an answered task to a worker stays a separate click: a task that is
  parked for a person offers [재개] on its triage card once the decision is
  recorded.
- An answer can be undone by editing the task md back (or reverting that one
  commit).

A client must not add behavior to an option, for example treating an option
that says "cancel" as the `cancel` action.

### 4. Client rules (web and app alike)

1. Render only: the `question`, one button per `options[]` entry with the entry
   as its text, and a one-line input (max 500 characters) with a send button.
   Make no client-side judgment, and add, drop or reorder no option.
2. Show no confirm dialog. The click is the answer.
3. Disable the card's buttons while its request is in flight.
4. An empty input shows a local hint and sends nothing.
5. Show the response `message` as it is: on the card when `ok` is false, and
   somewhere that survives the row's next redraw when `ok` is true (web: the
   status card's toast for 15 s), because an answered row loses its card on the
   next poll. On a network failure or a reply that is not JSON, show the fixed
   local sentence of Triage cards §4. Never show the HTTP status.
6. Tapping inside the card must not open the task detail.
7. At a 390 px width there is no horizontal scroll: a long option wraps inside
   its button.
8. Refresh after an answer. The server invalidates its cached status, so the
   next poll already shows the row without the card.

### 5. Writing a decision task (frontmatter)

An agent or a person raises a decision by writing the task file this way:

```yaml
needs_decision: true
next_action: "Pick a budget plan"
decision_options:
  - "(a) raise the cap to 30"
  - "(b) split a separate budget: API only"
  - "(c) hold"
```

- `needs_decision: true` (a plain `true` / `yes` / `1` / `on`) or the
  `decision` tag marks the task. Nothing else does: titles and prose are never
  read.
- `decision_options` is a list, one option per line. Quote each entry. At most
  six are sent, each cut to 200 characters. A one-line list `[a, b]` also
  works; quote an entry that contains a comma. Without the field the card has
  only the text box.
- The question is `next_action`.
- Leave `scheduled:` out. The calendar sync never puts a decision task on the
  calendar, deletes the event it already has, and never moves its block.
- The stage prompts tell agents to raise a leftover choice this way instead of
  burying the options in the Progress Log.

### 6. A parked run's question

A worker run can park a task on a choice too. It used to show the Verify
stage's own English `blocked_on`, file and class names included, above
[재개]·[지시 추가]·[취소], which said nothing about what was being asked. Now:

- **Only an irreversible step reaches a person** (decision 2026-11-20). A
  stage that meets a choice the plan did not settle writes one ```decision
  block (`worker-verify.md` Step 8d). Its `gate` names the irreversible step it
  guards: `money`, `send`, `public`, `delete` or `identity`. Any other choice
  is reversible: the worker takes the recommended option, the orchestrator
  writes it into the task's Progress Log (`- <date>: 워커 결정(되돌릴 수 있는
  선택이라 묻지 않음): …`) and the run carries on. Nobody is asked, and nothing
  appears on the dashboard.
- **An irreversible choice parks the task** and the server attaches its
  question to the `human` row (`why: "parked"`) as the same `decision` field,
  with more keys:

```json
"decision": {
  "question": "만든 페이지를 지금 공개로 바꿀까요?",
  "options": ["지금 공개", "비공개로 두기"],
  "background": ["페이지는 다 만들었고, 공개하면 검색에 잡혀요."],
  "consequences": ["바로 누구나 볼 수 있어요.", "링크를 아는 사람만 봐요."],
  "recommended": 2,
  "reason": "공개는 되돌려도 이미 퍼진 건 못 거둬요.",
  "detail": "<the stage's raw blocked_on, up to 600 characters>",
  "source": "run"
}
```

| key | type | render as |
|---|---|---|
| `question`, `options` | as in §1 | The same: the question in bold, one button per option. |
| `background` | string[] (0–3) | Muted lines under the question. |
| `consequences` | string[] | One per option, in the same order: a muted line under that option's button (`→ …`). An empty string means none. |
| `recommended` | integer | The 1-based option the worker recommends: mark its button (web: a 「권장」 badge). `0` = no recommendation. |
| `reason` | string | When `recommended` is set: one line, why (web: 「권장 이유: …」). May be empty. |
| `detail` | string | The worker's raw text. **Folded**: show it only after the person opens a 「자세히」 toggle, never unfolded. May be empty. |
| `source` | string | `"run"` for this card. A task-file card (§1) has no `source` key. |

  Every key but `detail` is plain text in the vault's language; a client never
  rewords, translates or shortens any of them. A client that does not know the
  new keys still draws a correct card from `question` and `options`.

- **When the block is missing or unusable** (an older run, a stage that wrote
  only prose) and the generic `blocked` rule explains the park, the card says
  so instead of guessing: `question` is the fixed sentence 「무엇을 정해야 하는지
  질문을 만들지 못했어요 — 워커가 남긴 원문은 '자세히'에 있어요」, `options` is
  empty, and the raw text is in `detail`. No language model rewrites it. Parks
  another rule explains (a device check, a review PR, a re-scope, time-outs, a
  merged PR) get no such card.
- **The rest of the row.** The row's `action` (its note line) is the card's
  `question`, so the row carries `note_in_card: true` and the note line is not
  drawn ([Page layout §4](#4-row-rules-web-and-app-alike)). The triage card on a
  row with a run card quotes no raw blocker. With a block the triage rule is `decision` and offers only
  [취소]; without one it stays `blocked` and its advice points at the card.
- **Answering** uses §2 unchanged (`option` or `text`). Unlike a task-file
  card, this answer carries the task on: the server commits one Progress Log
  line `- <date>: 결정(대시보드): <the choice> — 질문: <the question>`, then
  reserves a resume after that commit (the [지시 추가] path). The reserved
  resume takes the card away on the next poll, and the resumed run reads the
  choice from the task file. The choice is still only words: the resumed run
  acts on it under the same gates as any run.
- The ledger row keeps the request (`decision` in `Worker/assignments/<slug>.json`)
  so a remote runner's park, whose run directory is on another machine, is
  asked the same way.

### 7. Where each side lives

- The card and the marker: `todo_system/orchestrator/triage.py`
  (`decision_card`, `md_decision`; a parked run's card: `run_decision_card`).
- The block a stage writes: `todo_system/orchestrator/stages.py`
  (`parse_decision_request`, `normalize_decision`, `decision_record`,
  `DECISION_GATES`); the park or the recorded pick: `runner.py`
  (`StagedExecutor._execute`) and `orchestrator.py`
  (`Orchestrator._record_worker_decision`).
- The record and the reply: `todo_system/orchestrator/triage_actions.py`
  (`_answer`, reached through `run_action("answer", …)`; a parked run's
  answer: `_answer_run`, reached with `run_card=`).
- Server wiring: `scripts/macp_dashboard.py`, where `_attach_decisions` (called
  by `collect_status`) adds the field and orders the rows, and
  `Handler._post_answer` (called by `Handler._post_action`) serves the POST.
- Web client: `decBlock`, `decSend` and `decClick` in the page template, called
  from `humanRow`; they post through `triAct`.
- Calendar: `todo_system/calendar_sync.py` (`_is_decision_task`).
- Android app: `macp-dashboard-android` renders the same field, tracked as a
  follow-up task (the run card's extra keys: a follow-up of
  macp-decision-card-plain-question).

## Detail screens

Tapping a row opens a screen about one task, one run or one report. It used to
print the task file as raw text, so a card that said "read these reports" could
not be understood from its own screen (2026-12-22). Now the server reads the
markdown, puts what a person needs first and sends it as `view`; the clients
carry no markdown parser and make no judgment of their own.

### 1. What the server sends

`/api/task` and `/api/run` keep every field they had and add `view`. `view` is
`null` when it could not be built: draw the raw fields then. `/api/doc` is new.

`GET /api/task?slug=…` → `view`:

| key | type | meaning |
|---|---|---|
| `state` | `{who, label, tone}` | Whose turn it is. `who` is `you`, `worker`, `waiting` or `closed`; `label` is the sentence; `tone` is `wait`, `run`, `done`, `fail` or `gray` (the badge colours of the lists) |
| `facts` | `[{k, v}]` | Due date and planned time of an open task |
| `summary` | blocks | The task's `## 한눈에` / `## At a glance` section without its to-do line (below), `[]` without one |
| `todo` | spans | What the person does now. `[]` when it is not their turn or a card asks instead (below) |
| `decision`, `triage` | card or null | The same cards the list row carries |
| `close` | `{label, hint}` or null | The "done" button. A tap posts `{task, action: "done"}` to `/api/action` |
| `result` | `{open, plain, blocks}` or null | What the newest run says it delivered |
| `reports` | `[{open, title, plain, blocks}]` | Notes the task links to, with the summary each opens with. `plain: false` means the note has no plain summary and its TL;DR is shown |
| `deps` | `[{slug, title, done}]` | The tasks it waits for |
| `goal` | spans | The `outcome` line |
| `sections` | `[{title, blocks, open}]` | The rest of the body. `open` = unfolded at first |
| `log` | `[{date, x, auto}]` | Progress Log, newest first. `auto` = a line the engine wrote about its own bookkeeping |

**One to-do, said once, on the person's turn.** The server settles this; a client
draws `todo` and `sections` as they come.

- The summary's line `**내가 할 일**: …` (`**What I have to do**: …`, "you" works
  too), with the bullets under it, is taken out of `summary`. It is the to-do.
  `next_action` is used only when the summary has no such line.
- On the person's turn (`state.who` is `you`) the to-do is `todo`. It is `[]` when
  `decision` asks, and when `triage` asks about a worker's task, whose
  `next_action` was written for the worker.
- A task that waits (`state.who` is `waiting`: an unfinished prerequisite, or a
  start date ahead) has `todo: []`, `close: null` and `decision: null`. `deps`
  says what it waits for. What the person will do then is the first entry of
  `sections`, folded: 「준비가 끝나면 할 일」, or 「때가 되면 할 일」 for a date.
  Posting `done` for such a task answers `409`.
- A worker's task keeps the same fold when its line asks something of the person.
  A line that only says "nothing" (「없습니다」) is dropped, and so is the line of a
  closed task or of one whose decision card asks.
- On the person's turn, a "nothing to do" line quoted from `reports` or `result`
  is left out, and next to a `todo` any to-do line of `result` is. Both are whole
  on their own screens.

`GET /api/run?id=…` → `view`: `result` (as above, without `open`), `stages`
`[{label, ok}]` and `artifacts` `[{name, label, blocks, truncated}]`.

`GET /api/doc?slug=…&path=…` → `{slug, path, title, updated, summary, sections,
truncated}`. It has the auth of `/api/status`, and answers `404` for any path the
task's own file does not link to. Only `.md` files under `Notes/` and
`Decisions/` count, symlinks resolved.

**Blocks** are a flat list: `{"t": "h", "level", "x"}`, `{"t": "p", "x"}`,
`{"t": "quote", "x"}`, `{"t": "li", "depth", "x"[, "check"][, "n"]}`,
`{"t": "code", "text"}`, `{"t": "hr"}`, `{"t": "table", "head", "rows"}`. An
unknown `t` is drawn as a paragraph. **Spans** (`x`) are
`{"s"[, "b"][, "c"][, "open"][, "url"]}`: text, bold, code, a ref to open inside
the dashboard, an outside link. A **ref** is `task:<slug>`, `run:<id>` or
`doc:<slug>|<path>`. All text is plain: a client escapes it.

Task slugs in text come as the task's title. The list rows' `action` does too.

### 2. Client rules (web and app alike)

1. Order on a task screen: title with state and facts → 한눈에 → 내가 할 일
   (`todo`, cards, `close`) → 나온 결과 → 읽을 보고서 → 먼저 끝나야 하는 일 →
   완료 조건 → `sections` → 지난 기록 → 기술 정보. Leave out what is empty. When
   `state.who` is `waiting`, 먼저 끝나야 하는 일 moves up into the place of 내가 할
   일. (A client that keeps the old order still draws a correct screen.)
2. `reports` are unfolded with their summary when `state.who` is `you`, and a
   folded list of titles otherwise. A `plain: false` summary gets the note that
   the report has no plain one.
3. 완료 조건 is unfolded only when there is neither a summary nor a result.
4. 지난 기록 is folded; its `auto` lines sit in a second fold inside it.
5. 기술 정보 is folded and holds the slug, `next_action`, If-Then, `worker_mode`,
   the worker's note, the agent, the ledger state and the runs. None of these
   appear above it. Leave `next_action` out when `state.who` is `you` or
   `waiting`: the screen already says what the person does, maybe in other words.
6. A run screen shows the result, then each artifact folded by its `label`,
   the newest kind first, then 기술 정보 with the run id and `run.log`.
7. A cards' button on the detail screen behaves as on the row. After an action
   that worked, the screen reloads in place.

### 3. Writing for these screens

A report, and a task a person does or decides, opens with `## 한눈에`
(`## At a glance`): at most five plain bullets with no slugs, file names, PR
numbers or unexplained abbreviations. The stage prompts and the task templates
ask for it, and `cli validate` warns when an open human task has none.

A person's task holds only what a person alone can do. What an agent can prepare
(a deploy, a beta, a draft) is a worker task of its own, and the person's task
waits for it with `depends_on`. Its summary is written for the moment their turn
comes; "nothing for now" is never written, since the screen shows progress from
the prerequisites. `cli validate` warns about both.

### 4. Where each side lives

- Markdown: `todo_system/readable.py`. Assembly: `todo_system/detail_view.py`.
- Server: `collect_task_detail`, `collect_run_detail`, `collect_doc` and
  `_post_done` in `scripts/macp_dashboard.py`; `_done` in
  `todo_system/orchestrator/triage_actions.py`.
- Web client: `taskDetail`, `runDetail`, `docDetail`, `todoCard`, `blocks`, `sp`.
- Tests: `todo_system/tests/test_readable.py`, `test_detail_view.py`.

## Usage vs results

The usage guard says how much was spent. This card says on what, and what came
back: one table of project × kind of task, with output tokens, runs, merged
PRs, tasks done / cancelled / failed and tokens per merge, for the last 7 days
and for this month. The server aggregates and words everything. A client only
draws it. The same model is appended to one brief a week, so the brief and the
dashboard show the same numbers.

The source of truth is the module docstring of `todo_system/usage_value.py`.
This section restates what a client needs.

### 1. The `usage_value` field in `/api/status`

A top-level key, **additive**. When it is absent (an older server, or the
aggregation failed) draw no card and change nothing else.

```json
"usage_value": {
  "title": "사용량 대비 결과",
  "basis": "본부 run dir 기준 — 원격 러너 런과 정리된 run dir는 빠져 있어 출력 토큰은 하한이에요",
  "periods": [
    {"id": "week", "label": "지난 7일", "range": "11/25–12/1",
     "start": "2026-11-25", "end": "2026-12-01",
     "total": {"out_tokens": 548000, "out_tokens_text": "548k",
               "runs": 3, "runs_unmetered": 1, "merged_prs": 2,
               "done": 3, "cancelled": 0, "failed": 0,
               "tokens_per_merge": 274000, "tokens_per_merge_text": "274k",
               "text": "런 3 · 머지 PR 2 · 완료 3 · 취소 0 · 실패 0 · 머지당 274k · 미계측 런 1"},
     "rows": [
       {"project": "macp", "kind": "self", "kind_label": "macp 자기개선",
        "out_tokens": 466000, "out_tokens_text": "466k",
        "runs": 1, "runs_unmetered": 0, "merged_prs": 1,
        "done": 1, "cancelled": 0, "failed": 0,
        "tokens_per_merge": 466000, "tokens_per_merge_text": "466k",
        "text": "런 1 · 머지 PR 1 · 완료 1 · 취소 0 · 실패 0 · 머지당 466k"},
       {"project": "app", "kind": "bug", "kind_label": "버그",
        "out_tokens": 70000, "out_tokens_text": "70.0k",
        "runs": 1, "runs_unmetered": 1, "merged_prs": 0,
        "done": 1, "cancelled": 0, "failed": 0,
        "tokens_per_merge": null, "tokens_per_merge_text": "—",
        "text": "런 1 · 머지 PR 0 · 완료 1 · 취소 0 · 실패 0 · 머지당 — · 미계측 런 1"}]},
    {"id": "month", "label": "이번 달", "range": "12/1–12/1",
     "start": "2026-12-01", "end": "2026-12-01",
     "total": {"out_tokens": 0, "out_tokens_text": "0",
               "runs": 0, "runs_unmetered": 0, "merged_prs": 0,
               "done": 0, "cancelled": 0, "failed": 0,
               "tokens_per_merge": null, "tokens_per_merge_text": "—",
               "text": "런 0 · 머지 PR 0 · 완료 0 · 취소 0 · 실패 0 · 머지당 —"},
     "rows": []}
  ]
}
```

(The example is the 1st of a month: the week reaches back into the month
before, so the month can be empty while the week is not. The week's third row
is left out for length.)

| key | type | render as |
|---|---|---|
| `title` | string | The card's heading. |
| `basis` | string | One muted line under the heading: what was counted and why the tokens are a lower bound. |
| `periods` | object[] | Always two, `week` then `month`, in this order. |
| `periods[].id` | `"week"` \| `"month"` | Do not render it. A stable id. |
| `periods[].label`, `.range` | string | The period's heading, e.g. 「지난 7일 11/25–12/1」. |
| `periods[].start`, `.end` | `YYYY-MM-DD` | Do not render them. The same range as data. |
| `periods[].total` | cell | The period's summary: `out_tokens_text` and `text`. |
| `periods[].rows` | row[] | One line per row, **in the order received** (output tokens, high first). May be empty. |
| `rows[].project` | string | A project chip. A data value (a repo name, or `vault`), never translated. |
| `rows[].kind` | string | Do not render it. One of `discovery`, `self`, `feature`, `bug`, `security`, `research`, `ops`, `other`; the list can grow. |
| `rows[].kind_label` | string | The row's title, next to the chip. |
| `out_tokens_text` | string | The row's (or total's) output tokens, already shortened (`4.1M`). |
| `text` | string | The rest of the cell as one line: runs, merged PRs, done, cancelled, failed, tokens per merge, and the unmetered runs when there are any. |
| `out_tokens`, `runs`, `runs_unmetered`, `merged_prs`, `done`, `cancelled`, `failed`, `tokens_per_merge`, `tokens_per_merge_text` | number / string | The same cell as numbers, for a client that wants a table. `tokens_per_merge` is `null` (text `—`) when nothing was merged. |

Every string is already in the server's UI language, numbers included. A client
never formats a number, sorts or filters the rows, sums anything or translates
a label.

### 2. What the numbers mean

- A **run** is one run directory on the dashboard's host. A period is
  `[start, now]` in that host's local time: the last 7 calendar days, and the
  month so far.
- **Output tokens** are summed from each run's recorded stage usage. A run with
  no usable record adds 0 and is counted in `runs_unmetered`, so the sum is a
  lower bound.
- **Merged PRs** are distinct PR URLs a run reported as merged, plus the last
  PR of a task that is done now. Nothing is checked against GitHub.
- **Done / cancelled / failed** count distinct tasks that ran in the period, by
  their state now.
- **Kind** comes from the task itself, first match: born from a discovery
  report or a discovery run → `discovery`; the engine's own repo, tag or slug
  prefix → `self`; then a kind tag, a slug prefix, a hint tag; else `other`.

Not counted, and said so in `basis`: runs of a remote runner and run
directories already pruned (they stay on the machine that ran them). Also
missing: the PR of a vault delegate run (its URL is in no run directory, so
the task shows as done with no merge), and the usage of the planner, the brief
and interactive sessions.

### 3. Client rules (web and app alike)

1. Render only what the server sends. No arithmetic, no sorting, no number
   formatting, no translation.
2. The card is collapsed by default and remembers whether it is open (web:
   `localStorage` key `mdash.sec.usage-value`).
3. Hide the whole card when the key is absent or every period has no rows.
4. A period with no rows shows the client's usual empty line.
5. The card is read-only: no buttons, no request of its own.
6. At a 390 px width there is no horizontal scroll.

### 4. Where each side lives

- Aggregation, wording and the brief section: `todo_system/usage_value.py`
  (`build`, `render_brief`; CLI `python -m todo_system.usage_value report`).
- Server wiring: `scripts/macp_dashboard.py`, where `collect_usage_value`
  (called by `collect_status`) adds the field. A failure there drops the key
  and logs one line.
- Web client: `setUsageValue`, `uvPeriod` and `uvRow` in the page template,
  called at the end of `update`.
- Brief: `scripts/brief.sh` calls `python -m todo_system.usage_value
  brief-section` after the agent wrote the brief and appends the section it
  prints. The section goes into one brief a week.
- Android app: `macp-dashboard-android` renders the same field, tracked as a
  follow-up task.
