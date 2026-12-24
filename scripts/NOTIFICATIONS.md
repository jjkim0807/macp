# Author-only integrations are opt-in

Two integrations ship in this tree but are meaningful only on the author's
home base. Each one is switched on **by the presence of a config file in the
vault** — never by a new config key. On a checkout without those files every
one is a *silent* no-op: no progress line, no network call, no per-tick import,
and at most one warning per process for notifications. This keeps a bare clone
quiet while leaving the author's configured behaviour unchanged.

The vault directory is resolved the same way `scripts/notify_send.sh` resolves
it: `NOTIFY_VAULT_DIR` (test seam) → `MACP_VAULT_ROOT` (split install) → the
engine checkout itself (combined layout).

## 1. Slack notifications

Slack is the only channel. `todo_system.worker.notify_send` and every other
engine sender go through `scripts/notify_send.sh` (alerts); the morning brief
goes through `scripts/notify_brief.sh`. A channel is considered **configured**
when the vault holds:

- `<vault>/.secrets/notify-slack.json` (600, gitignored) — either shape:
  - `{"webhooks": {"default": "<url>", "alerts": "<url>", "digest": "<url>"}}` (incoming webhooks), or
  - `{"bot_token": "xoxb-…", "channels": {"default": "<id>", "alerts": "<id>"}}` (bot; wins when both are present).

Without that file `notify_send` is a silent no-op after printing exactly
**one** `notifications disabled: …` line to stderr per process, and
`notify_send.sh` / `notify_brief.sh` log one `WARN no Slack secret` line and exit
0 (`NOTIFY_SEND_STRICT=1` makes `notify_send.sh` exit 1 instead). `brief.sh`
calls `notify_brief.sh` only when the secret exists. Opt-in noise tiers
(`level` / `event_key`, see `NOTIFY_ALERTS.md`) still route first, so a
`digest`/`silent` entry is recorded even without a channel; only the immediate
send is suppressed.

**Channel key** — picks an entry of the secret's map, in order:
`NOTIFY_CHANNEL_KEY` → `NOTIFY_PROFILE` → `default`. A key
missing from the map falls back to `default`; no `default` either → WARN, no
HTTP. The daily digest sender sets `NOTIFY_CHANNEL_KEY=digest`; the brief always
uses `default`.

### Names

| What | Name |
|---|---|
| alert entry point | `scripts/notify_send.sh "<msg>" [link]` |
| morning brief | `scripts/notify_brief.sh` |
| compose / route module | `todo_system/notify_format.py` (shell entry `scripts/notify_route.py`) |
| daily digest sender | `scripts/notify_digest_send.py` |
| env | `NOTIFY_LEVEL`, `NOTIFY_EVENT_KEY`, `NOTIFY_PROFILE`, `NOTIFY_CHANNEL_KEY`, `NOTIFY_SEND_STRICT`, `NOTIFY_VAULT_DIR` (test seam) |
| planner policy | `notifications.notify_on_tasks_created` / `notify_on_error` / `notify_on_exhausted` |
| tier table | `scripts/NOTIFY_ALERTS.md` |
| logs | `logs/notify_send.out.log`, `logs/notify_brief.out.log` |
| routing state | `logs/notify/` — `digest.jsonl`, `digest.sent.jsonl`, `dedup.json`, `route.log`; the directory carries its own `.gitignore` (`*`) so it never shows up as untracked in a vault |

History: the KakaoTalk backend (memo API, token refresh, OAuth helper, refresh
LaunchAgent) and `NOTIFY_BACKENDS` were deleted in 2026-12. Its entry-point names
(`kakao_send.sh`, `notify_kakao.sh`, `kakao_format`, the `KAKAO_*` env and the
`kakao_on_*` policy keys) stayed one release as shims while dependent repos
moved, and were removed on 2026-12-15.
The old routing state files (`logs/kakao_digest.jsonl`, `kakao_dedup.json`,
`kakao_route.log`) are no longer read or written; they can be deleted.

## 2. App-beta publishing sweep

`todo_system.orchestrator.beta_publish.spawn_sweep_if_due` starts a detached
catch-up sweep. It is gated on:

- `<vault>/.macp/beta_publish_config.json` — the `repos` map of publishable apps.

When that file is missing or its `repos` map is empty, the sweep returns before
any progress line or state write — a checkout with no apps to publish prints
nothing each tick. With a non-empty config the sweep runs as before (min-poll,
HEAD-on-main and already-running gates follow).

Before it builds, the sweep asks the same limits the dispatcher does: the Gradle cap, free
memory, and whether a person is using the host (docs/configuration.md, "Holding heavy
builds while the host is busy"). A held build is logged in `Worker/_state/beta_sweep.log`,
sends no alert, records no failure, and is tried again on the next tick.
