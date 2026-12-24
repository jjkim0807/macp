"""May this host start one more heavy build right now?

Two checks, asked just before a build starts, by the dispatcher
(``Orchestrator._build_gate``) and by the beta publisher
(``beta_publish._host_build_gate`` / ``publish_merge_in_worktree``):

* **memory** — less free memory than ``build_min_free_memory_mb``: hold.
* **in use** — one of ``build_in_use_paths`` changed within
  ``build_in_use_minutes``: a person is using a service on this host (the file is
  that service's database or log), so hold. Each task or beta waits for this at
  most ``build_in_use_max_wait_minutes`` in total, then starts anyway.

A hold only postpones a START: nothing here ever stops a running build. Both
checks are off until configured (``~/.macp/profiles/<name>/config.toml``), and
anything unreadable reads as "no reason to hold". On 2026-12-24 overlapping
Gradle builds filled the memory and swap of a two-core host and the kernel killed
processes while a person was using a service it runs.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

LOW_MEMORY = "low_memory"
HOST_IN_USE = "host_in_use"
GRADLE_CAP = "gradle_cap"

# SQLite in WAL mode writes here and leaves the main file alone until a
# checkpoint, so watching only the configured path would miss live use.
_SIDECARS = ("", "-wal", "-journal")
# A wait record nothing has asked about for this long is dropped.
_WAIT_KEEP_S = 24 * 3600


@dataclass(frozen=True)
class Limits:
    min_free_memory_mb: int = 0            # 0 = no memory check
    in_use_paths: tuple[str, ...] = ()     # empty = no in-use check
    in_use_minutes: int = 10
    in_use_max_wait_minutes: int = 120


class Hold(NamedTuple):
    """Why a build must wait: LOW_MEMORY, HOST_IN_USE or (SweepGate) GRADLE_CAP."""
    reason: str
    free_mb: int = 0
    min_mb: int = 0
    idle_min: int = 0                      # minutes since the last sign of use
    until: float = 0.0                     # epoch the in-use wait ends at the latest
    running: int = 0
    cap: int = 0

    def describe(self) -> str:
        """One English line for the logs."""
        if self.reason == LOW_MEMORY:
            return f"free memory {self.free_mb}MB < {self.min_mb}MB"
        if self.reason == GRADLE_CAP:
            return f"Gradle build cap {self.cap} reached ({self.running} live)"
        latest = time.strftime("%m/%d %H:%M", time.localtime(self.until))
        return (f"host is in use (last sign {self.idle_min} min ago); "
                f"starts at {latest} at the latest")


def mem_available_mb() -> float | None:
    """MemAvailable, or None where /proc/meminfo is missing (not Linux)."""
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return None
    return None


def last_use(paths: tuple[str, ...]) -> float | None:
    """Newest mtime among ``paths`` and their SQLite sidecars; None if none exist."""
    newest: float | None = None
    for raw in paths:
        base = os.path.expanduser(raw)
        for suffix in _SIDECARS:
            try:
                ts = os.stat(base + suffix).st_mtime
            except (OSError, ValueError):
                continue
            newest = ts if newest is None else max(newest, ts)
    return newest


class HostGuard:
    """The two checks plus the record of how long each build has waited.

    ``waits_path`` must have one writing process: the dispatcher and the sweep
    each pass their own file."""

    def __init__(self, limits: Limits, waits_path: Path | str, *,
                 memory: Callable[[], float | None] | None = None):
        self.limits = limits
        self.waits_path = Path(waits_path)
        self._memory = memory

    def check(self, key: str, now: float | None = None, *,
              record: bool = False) -> Hold | None:
        """Why the build ``key`` must wait, or None. ``record=True`` starts its
        wait clock; without it this is a pure read (the queue view)."""
        now = time.time() if now is None else now
        return self._in_use(key, now, record) or self._low_memory()

    def _low_memory(self) -> Hold | None:
        floor = self.limits.min_free_memory_mb
        if floor <= 0:
            return None
        free = (self._memory or mem_available_mb)()
        if free is None or free >= floor:
            return None
        return Hold(LOW_MEMORY, free_mb=int(free), min_mb=floor)

    def _in_use(self, key: str, now: float, record: bool) -> Hold | None:
        lim = self.limits
        if not lim.in_use_paths or lim.in_use_minutes <= 0:
            return None
        used = last_use(lim.in_use_paths)
        if used is None or now - used >= lim.in_use_minutes * 60:
            return None
        waits = self._load()
        since = waits.get(key, {}).get("since", now)
        if record:
            waits[key] = {"since": since, "last": now}
            if not self._save({k: v for k, v in waits.items()
                               if now - v["last"] < _WAIT_KEEP_S}):
                return None                # an unrecorded wait would never end
        until = since + lim.in_use_max_wait_minutes * 60
        if now >= until:
            return None
        return Hold(HOST_IN_USE, idle_min=max(0, int((now - used) // 60)), until=until)

    def started(self, key: str) -> None:
        """The build ``key`` started: its next one waits from zero."""
        waits = self._load()
        if waits.pop(key, None) is not None:
            self._save(waits)

    def _load(self) -> dict[str, dict]:
        try:
            data = json.loads(self.waits_path.read_text(encoding="utf-8"))
            return {str(k): {"since": float(v["since"]), "last": float(v["last"])}
                    for k, v in data.items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return {}

    def _save(self, waits: dict[str, dict]) -> bool:
        try:
            self.waits_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.waits_path.with_name(f"{self.waits_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(waits, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.waits_path)
            return True
        except OSError as e:
            print(f"build-guard: could not write {self.waits_path.name}: {e}")
            return False


class SweepGate:
    """What the beta sweep asks before a build: the host checks, then the Gradle
    cap it shares with worker runs (``running`` counts those)."""

    def __init__(self, guard: HostGuard, cap: int, running: Callable[[], int]):
        self.guard, self.cap, self._running = guard, cap, running

    def check(self, key: str, now: float) -> Hold | None:
        hold = self.guard.check(key, now, record=True)
        if hold is not None or self.cap <= 0:
            return hold
        try:
            n = self._running()
        except Exception as e:  # noqa: BLE001 — unreadable ledger: betas still go out
            print(f"build-guard: worker runs not counted ({type(e).__name__}: {e})")
            return None
        return Hold(GRADLE_CAP, running=n, cap=self.cap) if n >= self.cap else None

    def started(self, key: str) -> None:
        self.guard.started(key)


def load_limits() -> Limits:
    """This host's limits from the default macp profile; all off when unreadable."""
    try:
        from todo_system import macp
        prof = macp.load_profile(macp.default_profile())
        if prof is None:
            return Limits()
        return Limits(min_free_memory_mb=prof.build_min_free_memory_mb,
                      in_use_paths=tuple(prof.build_in_use_paths),
                      in_use_minutes=prof.build_in_use_minutes,
                      in_use_max_wait_minutes=prof.build_in_use_max_wait_minutes)
    except Exception as e:  # noqa: BLE001 — a bad profile must not stop dispatch
        print(f"build-guard: profile unreadable, host checks off ({type(e).__name__}: {e})")
        return Limits()


def for_sweep(sweep_state_path: Path | str) -> HostGuard:
    """The beta publisher's guard; its wait record sits beside the sweep state."""
    return HostGuard(load_limits(), Path(sweep_state_path).with_name("beta_build_waits.json"))


def for_dispatch(state_dir: Path | str) -> HostGuard:
    """The dispatcher's guard; the queue view builds the same one to read it."""
    return HostGuard(load_limits(), Path(state_dir) / "build_waits.json")
