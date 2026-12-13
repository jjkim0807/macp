# Author-only integrations are opt-in

Two integrations ship in this tree but are meaningful only on the author's
home base. Each one is switched on **by the presence of a config file in the
vault** — never by a new config key. On a checkout without those files every
one is a *silent* no-op: no progress line, no network call, no per-tick import,
and at most one warning per process for notifications. This keeps a bare clone
quiet while leaving the author's configured behaviour unchanged.

The vault directory is resolved the same way `scripts/notify_send.sh` resolves
it: `KAKAO_VAULT_DIR` (test seam) → `MACP_VAULT_ROOT` (split install) → the
engine checkout itself (combined layout).

## 1. Slack notifications

Slack is the only channel. `todo_system.worker.kakao_notify` and every other
engine sender go through `scripts/notify_send.sh` (alerts); the morning brief
goes through `scripts/notify_brief.sh`. A channel is considered **configured**
when the vault holds:

- `<vault>/.secrets/notify-slack.json` (600, gitignored) — either shape:
  - `{"webhooks": {"default": "<url>", "kis": "<url>", "digest": "<url>"}}` (incoming webhooks), or
  - `{"bot_token": "xoxb-…", "channels": {"default": "<id>", "kis": "<id>"}}` (bot; wins when both are present).

Without that file `kakao_notify` is a silent no-op after printing exactly
**one** `notifications disabled: …` line to stderr per process, and
`notify_send.sh` / `notify_brief.sh` log one `WARN no Slack secret` line and exit
0 (`KAKAO_SEND_STRICT=1` makes `notify_send.sh` exit 1 instead). `brief.sh`
calls `notify_brief.sh` only when the secret exists. Opt-in noise tiers
(`level` / `event_key`, see `KAKAO_ALERTS.md`) still route first, so a
`digest`/`silent` entry is recorded even without a channel; only the immediate
send is suppressed.

**Channel key** — picks an entry of the secret's map, in order:
`NOTIFY_CHANNEL_KEY` → `NOTIFY_PROFILE` → `KAKAO_PROFILE` → `default`. A key
missing from the map falls back to `default`; no `default` either → WARN, no
HTTP. The daily digest sender sets `NOTIFY_CHANNEL_KEY=digest`; the brief always
uses `default`.

### Names: new names and the old-name shims

| New (the body) | Old name (shim, still works) |
|---|---|
| `scripts/notify_send.sh` | `scripts/kakao_send.sh` — `exec bash notify_send.sh "$@"` |
| `scripts/notify_brief.sh` | `scripts/notify_kakao.sh` — `exec bash notify_brief.sh "$@"` |
| `todo_system/notify_format.py` | `todo_system/kakao_format.py` — the same module object (`sys.modules` alias) |
| env `NOTIFY_LEVEL` | env `KAKAO_LEVEL` (read when `NOTIFY_LEVEL` is unset) |
| env `NOTIFY_EVENT_KEY` | env `KAKAO_EVENT_KEY` (read when `NOTIFY_EVENT_KEY` is unset) |
| env `NOTIFY_PROFILE` | env `KAKAO_PROFILE` (read when `NOTIFY_PROFILE` is unset) |
| planner policy `notifications.notify_on_tasks_created` / `notify_on_error` / `notify_on_exhausted` | `kakao_on_*` (read when the `notify_on_*` key is absent) |

The old names are shims kept for callers outside the engine (mailroom,
ai-stock-trading, vault `ops/`); **they are deleted by the next clean-up task**
once those callers have moved. New code uses the new names. Unchanged for now:
`KAKAO_VAULT_DIR` (test seam), `KAKAO_SEND_STRICT`, and the log/state file names
under `logs/` (`kakao_send.out.log`, `notify_kakao.out.log`,
`kakao_digest.jsonl`, `kakao_route.log`, `kakao_dedup.json`).

The KakaoTalk backend (memo API, token refresh, OAuth helper, refresh
LaunchAgent) and `NOTIFY_BACKENDS` are gone; nothing sends to Kakao.

## 2. App-beta publishing sweep

`todo_system.orchestrator.beta_publish.spawn_sweep_if_due` starts a detached
catch-up sweep. It is gated on:

- `<vault>/.macp/beta_publish_config.json` — the `repos` map of publishable apps.

When that file is missing or its `repos` map is empty, the sweep returns before
any progress line or state write — a checkout with no apps to publish prints
nothing each tick. With a non-empty config the sweep runs as before (min-poll,
HEAD-on-main and already-running gates follow).
