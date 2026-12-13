#!/bin/zsh
# Send one notification to Slack (the only channel).
#
# Usage:  scripts/notify_send.sh "<message text>" [link_url]
#         NOTIFY_PROFILE=<name> scripts/notify_send.sh "<message text>" [link_url]
#
# - Delivery is scripts/slack_send.py: the vault's .secrets/notify-slack.json picks
#   the webhook / bot channel. NOTIFY_PROFILE (old name KAKAO_PROFILE) or
#   NOTIFY_CHANNEL_KEY chooses the channel key; unknown keys fall back to default.
# - No Slack secret → one WARN line, exit 0 (nothing to send to).
# - Non-fatal: a failed send prints a WARN but exits 0, so callers (worker stages,
#   daemons) never break on a notification. KAKAO_SEND_STRICT=1 makes a failed or
#   impossible send exit 1.
# - Noise tiers (OPT-IN): NOTIFY_LEVEL=digest|silent routes via scripts/kakao_route.py
#   (digest → queued for the daily summary, silent → log only). NOTIFY_EVENT_KEY=<key>
#   merges duplicate immediate alerts inside a short window. The old names
#   KAKAO_LEVEL / KAKAO_EVENT_KEY are read when the new ones are unset. All unset =
#   the routing block is never entered. Tier table: scripts/KAKAO_ALERTS.md.
# - scripts/kakao_send.sh is the old name of this script: a shim that execs this
#   file, kept until the shim-removal task.

set -uo pipefail

# Two anchors. ENGINE_DIR is this script's own checkout: sibling engine
# scripts (kakao_route.py, slack_send.py) and the todo_system package live
# there. VAULT_DIR is where the data lives (.secrets/, logs/): KAKAO_VAULT_DIR
# (historical test seam) wins, then MACP_VAULT_ROOT (split install, engine
# checkout != vault), then the engine checkout itself (combined layout).
ENGINE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VAULT_DIR="${KAKAO_VAULT_DIR:-${MACP_VAULT_ROOT:-$ENGINE_DIR}}"
SECRETS_DIR="$VAULT_DIR/.secrets"
LOG_DIR="$VAULT_DIR/logs"
NOW_TS="$(date +%FT%T)"

# Interpreter for kakao_route.py, which imports todo_system from the engine.
# Installed wheel (public split 13b): ENGINE_DIR is site-packages/todo_system/
# _engine, which holds no todo_system package, so engine_script hands the
# caller's interpreter down as MACP_PYTHON and the router runs under it with -P.
# Only when BOTH hold — no pyproject.toml in ENGINE_DIR AND MACP_PYTHON set;
# otherwise /usr/bin/python3 with ENGINE_DIR on sys.path. slack_send.py is
# stdlib-only and stays on /usr/bin/python3.
ENGINE_PY=(/usr/bin/python3)
if [[ ! -f "$ENGINE_DIR/pyproject.toml" && -n "${MACP_PYTHON:-}" ]]; then
  ENGINE_PY=("$MACP_PYTHON" -P)
fi

mkdir -p "$LOG_DIR"

# The log file keeps its pre-rename name so existing greps and the vault's log
# history stay continuous.
log() {
  echo "[$NOW_TS] notify_send: $*" | tee -a "$LOG_DIR/kakao_send.out.log" >&2
}

fail_or_skip() {
  [[ "${KAKAO_SEND_STRICT:-0}" == "1" ]] && exit 1 || exit 0
}

if [[ $# -lt 1 ]]; then
  log "ERROR usage: $0 \"<message>\" [link_url]"
  exit 1
fi

MESSAGE="$1"
LINK_URL="${2:-}"

# New env names first, old names as the fallback.
NOTIFY_LEVEL="${NOTIFY_LEVEL:-${KAKAO_LEVEL:-}}"
NOTIFY_EVENT_KEY="${NOTIFY_EVENT_KEY:-${KAKAO_EVENT_KEY:-}}"

# --- noise-tier routing (opt-in via env; see header) ------------------------
# Runs BEFORE the secret check on purpose: a digest/silent alert must be
# recorded even when no channel is configured, or an outage would drop it.
if [[ -n "${NOTIFY_LEVEL}${NOTIFY_EVENT_KEY}" ]]; then
  ROUTE_PY="$ENGINE_DIR/scripts/kakao_route.py"
  if [[ -f "$ROUTE_PY" ]]; then
    # First stdout line is the verdict; a SEND verdict is followed by the final
    # message (may carry an "외 N건" merge suffix). The router exits 0 and prints
    # SEND + the original message on any internal failure (fail-open).
    ROUTE_OUT="$(KAKAO_VAULT_DIR="$VAULT_DIR" NOTIFY_LEVEL="$NOTIFY_LEVEL" NOTIFY_EVENT_KEY="$NOTIFY_EVENT_KEY" "${ENGINE_PY[@]}" "$ROUTE_PY" "$MESSAGE" 2>/dev/null || true)"
    VERDICT="${ROUTE_OUT%%$'\n'*}"
    case "$VERDICT" in
      QUEUED | SILENT | SUPPRESSED)
        log "route: $VERDICT (level=${NOTIFY_LEVEL:-immediate}): ${MESSAGE:0:80}"
        exit 0
        ;;
      SEND)
        if [[ "$ROUTE_OUT" != "$VERDICT" ]]; then
          MESSAGE="${ROUTE_OUT#*$'\n'}"
        fi
        ;;
      *)
        # Unreadable verdict (python missing/crashed): deliver rather than lose.
        log "WARN route verdict unreadable — sending immediately"
        ;;
    esac
  fi
fi

# --- Slack send ----------------------------------------------------------------
if [[ ! -f "$SECRETS_DIR/notify-slack.json" ]]; then
  log "WARN no Slack secret ($SECRETS_DIR/notify-slack.json) — notification skipped"
  fail_or_skip
fi

SLACK_SEND_PY="$ENGINE_DIR/scripts/slack_send.py"
if [[ ! -f "$SLACK_SEND_PY" ]]; then
  log "WARN slack_send.py missing: $SLACK_SEND_PY"
  fail_or_skip
fi

# slack_send.py inherits NOTIFY_PROFILE / KAKAO_PROFILE / NOTIFY_CHANNEL_KEY /
# KAKAO_VAULT_DIR / MACP_VAULT_ROOT from the environment; only an explicit link is
# forwarded. The webhook URL is a secret, so its stderr (already URL-masked) is
# the WARN detail, never the URL.
SLACK_ERR="$(KAKAO_VAULT_DIR="$VAULT_DIR" /usr/bin/python3 "$SLACK_SEND_PY" "$MESSAGE" "$LINK_URL" 2>&1)"
SLACK_RC=$?
if [[ "$SLACK_RC" != "0" ]]; then
  log "WARN slack: ${SLACK_ERR:-send failed}"
  fail_or_skip
fi
log "sent (slack): ${MESSAGE:0:80}"
exit 0
