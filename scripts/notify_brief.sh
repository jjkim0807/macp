#!/bin/zsh
# Send today's brief summary to Slack (the 'default' channel).
# Reads Todo/Briefings/<today>.md, builds a compact message with
# scripts/_build_brief_message.py and posts it through scripts/slack_send.py.
#
# - No Slack secret (<vault>/.secrets/notify-slack.json) → one WARN line, exit 0.
# - A failed Slack send is a WARN, exit 0 — the brief itself already exists.
# - Today's brief missing → ERROR, exit 1 (run brief.sh first).
# - scripts/notify_kakao.sh is the old name of this script: a shim that execs
#   this file, kept until the shim-removal task.

set -euo pipefail

# Two anchors, same as notify_send.sh (never a hardcoded path: that once made
# the push a silent no-op on another host). ENGINE_DIR is this script's own
# checkout: _build_brief_message.py, slack_send.py and the todo_system package
# live there. VAULT_DIR is where the data lives (.secrets/, logs/,
# Todo/Briefings/, .macp/config.toml): KAKAO_VAULT_DIR (historical test seam)
# wins, then MACP_VAULT_ROOT (split install, engine checkout != vault), then the
# engine checkout itself (combined layout).
ENGINE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VAULT_DIR="${KAKAO_VAULT_DIR:-${MACP_VAULT_ROOT:-$ENGINE_DIR}}"
LOG_DIR="$VAULT_DIR/logs"
TODAY="$(date +%F)"
BRIEF_FILE="$VAULT_DIR/Todo/Briefings/${TODAY}.md"
NOW_TS="$(date +%FT%T)"

# Interpreter for the repo-slug resolver, which imports todo_system from the
# engine. Installed wheel (public split 13b): ENGINE_DIR is site-packages/
# todo_system/_engine, which holds no todo_system package, so engine_script
# hands the caller's interpreter down as MACP_PYTHON and that call runs under
# it with -P (its site-packages already holds the package). Only when BOTH
# hold — no pyproject.toml in ENGINE_DIR AND MACP_PYTHON set; otherwise
# /usr/bin/python3 with ENGINE_DIR on sys.path. The stdlib-only helpers
# (_build_brief_message.py, slack_send.py) stay on /usr/bin/python3.
ENGINE_PY=(/usr/bin/python3)
if [[ ! -f "$ENGINE_DIR/pyproject.toml" && -n "${MACP_PYTHON:-}" ]]; then
  ENGINE_PY=("$MACP_PYTHON" -P)
fi

mkdir -p "$LOG_DIR"

# The log file keeps its pre-rename name so the vault's log history and the
# pointer in brief.sh stay continuous.
log() {
  echo "[$NOW_TS] notify_brief: $*" | tee -a "$LOG_DIR/notify_kakao.out.log"
}

if [[ ! -f "$BRIEF_FILE" ]]; then
  log "ERROR brief file missing for today: $BRIEF_FILE — run brief.sh first"
  exit 1
fi

if [[ ! -f "$VAULT_DIR/.secrets/notify-slack.json" ]]; then
  log "WARN no Slack secret ($VAULT_DIR/.secrets/notify-slack.json) — brief not sent"
  exit 0
fi

# Compact message; logic lives in scripts/_build_brief_message.py.
export BRIEF_FILE TODAY
MESSAGE_TEXT="$(/usr/bin/python3 "$ENGINE_DIR/scripts/_build_brief_message.py")"
if [[ -z "$MESSAGE_TEXT" ]]; then
  MESSAGE_TEXT="📋 ${TODAY} Brief

오늘의 brief가 준비되었습니다."
fi

# Link = this vault's own repo (env MACP_REPO_SLUG -> .macp/config.toml
# repo_slug -> neutral placeholder). The engine is imported from ENGINE_DIR, the
# config is read from VAULT_DIR.
REPO_SLUG="$("${ENGINE_PY[@]}" -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from todo_system import paths; print(paths.repo_slug(start=Path(sys.argv[2])))' "$ENGINE_DIR" "$VAULT_DIR" 2>/dev/null || true)"
BRIEF_URL="https://github.com/${REPO_SLUG:-example-org/MaestroACP}"

# Non-fatal by construction: under `set -e` a Slack failure must never take down
# the brief, so the call runs inside an `if` and only ever produces a WARN. The
# webhook URL is secret, so only slack_send's already-masked stderr is logged.
SLACK_SEND_PY="$ENGINE_DIR/scripts/slack_send.py"
if [[ ! -f "$SLACK_SEND_PY" ]]; then
  log "WARN slack_send.py missing: $SLACK_SEND_PY"
  exit 0
fi
if SLACK_ERR="$(KAKAO_VAULT_DIR="$VAULT_DIR" NOTIFY_CHANNEL_KEY=default /usr/bin/python3 "$SLACK_SEND_PY" "$MESSAGE_TEXT" "$BRIEF_URL" 2>&1)"; then
  log "slack brief sent (default channel)"
else
  log "WARN slack brief: ${SLACK_ERR:-send failed}"
fi
exit 0
