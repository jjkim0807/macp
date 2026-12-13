#!/bin/zsh
# Old name of scripts/notify_brief.sh — a shim kept so existing callers (installed
# units, vault scripts) keep working. Same env, same exit code. Deleted by the
# shim-removal task; new callers use notify_brief.sh.
exec bash "$(dirname "$0")/notify_brief.sh" "$@"
