#!/bin/zsh
# Old name of scripts/notify_send.sh — a shim kept so callers outside the engine
# (mailroom, ai-stock-trading, vault ops/) keep working. Same arguments, same env
# (KAKAO_LEVEL / KAKAO_EVENT_KEY / KAKAO_PROFILE are still read as fallbacks for
# the NOTIFY_* names), same exit code. Deleted by the shim-removal task; new
# callers use notify_send.sh.
exec bash "$(dirname "$0")/notify_send.sh" "$@"
