#!/usr/bin/env python3
"""Shell entry for noise-tier routing — notify_send.sh calls this ONLY when
NOTIFY_LEVEL / NOTIFY_EVENT_KEY (or their old names) is set (the opt-in), so
unrouted callers never enter here. Routing itself is
todo_system.notify_format.route().

stdin/argv:  argv[1] = the message.
env:         NOTIFY_LEVEL (immediate|digest|silent, else immediate),
             NOTIFY_EVENT_KEY (optional merge key) — each falls back to its old
             name KAKAO_LEVEL / KAKAO_EVENT_KEY when unset; KAKAO_VAULT_DIR
             (state root).
stdout:      line 1 verdict SEND|QUEUED|SILENT|SUPPRESSED; for SEND the final
             message (possibly with an "외 N건" merge suffix) follows.
exit code:   always 0 — routing is best-effort like the send script itself; any
             failure prints SEND + the original message (an alert must never be
             lost to a routing bug).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

message = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    from todo_system.notify_format import route
    verdict, final = route(
        message,
        level=os.environ.get("NOTIFY_LEVEL") or os.environ.get("KAKAO_LEVEL"),
        event_key=os.environ.get("NOTIFY_EVENT_KEY") or os.environ.get("KAKAO_EVENT_KEY"),
    )
except Exception:
    verdict, final = "send", message

print({"send": "SEND", "digest": "QUEUED", "silent": "SILENT",
       "suppressed": "SUPPRESSED"}.get(verdict, "SEND"))
if verdict == "send":
    print(final if final is not None else message, end="")
