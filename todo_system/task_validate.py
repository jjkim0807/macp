"""Validate the worker contract of a task file.

`cli.py audit` already checks the planning fields (outcome/next_action/...)
for open tasks. This module covers the other half: the frontmatter fields
`worker.py` reads when it actually runs a task.

That half is the dangerous one, because getting it wrong is *silent*. Writing

    allowed_tools:
      - Read
      - Bash

instead of the string form leaves `isinstance(raw, str)` false in
`WorkerTask.allowed_tools_implement`, so the worker discards the whitelist and
falls back to `DEFAULT_IMPLEMENT_TOOLS` — which has no `gh`, `gcloud` or
`./gradlew`. The task then dies partway through with a permissions error that
looks nothing like its cause. 15 task files in this vault carry that mistake.

Everything here is deliberately checked through `worker.parse_frontmatter` and
the worker's own constants, so validation cannot drift away from what the
worker really sees at runtime.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path

import re
from functools import lru_cache

from . import cases as _cases
from . import i18n as _i18n
from . import paths as _paths
from . import recur as _recur
from . import worker as _worker
from .not_before import dropped_time_tail, parse_not_before
from .orchestrator.statuses import KNOWN_STATUSES
from .ownership import HUMAN_OVERRIDE_WORKER_MODES


@lru_cache(maxsize=1)
def known_worker_modes() -> frozenset[str]:
    """Modes the codebase actually branches on.

    Derived rather than hand-listed: a hand-list drifts, and the first draft of
    this file wrongly flagged the live `blocked` and `quick` modes for exactly
    that reason.
      - task_deps.VALID_MODES: what an unblock may flip a task to
      - "blocked": task_deps gates dependency resolution on it
      - ownership.HUMAN_OVERRIDE_WORKER_MODES: the not-worker-owned values
      - the rest: literals worker.py compares against

    task_deps is imported lazily because it imports cli, which imports this
    module — a module-level import would close that cycle.
    """
    from .task_deps import VALID_MODES

    return frozenset(
        set(VALID_MODES)
        | {"blocked", "review", "review_required"}
        | set(HUMAN_OVERRIDE_WORKER_MODES)
    )

ERROR = "error"
WARN = "warn"


@dataclass(frozen=True)
class Issue:
    level: str
    field: str
    message: str

    def format(self, slug: str) -> str:
        return f"[{self.level}] {slug}: {self.field} — {self.message}"


_BASH_PATTERN_RE = re.compile(r"Bash\(([^)]*)\)")

# macp-dashboard-android-1-app (2026-09-16): spec required a committed release
# keystore, but allowed_tools had no keytool rule. Implement built the APK with
# a debug-key fallback and Verify caught it at the end of the pipeline as
# blocked_on — a wasted run. Catch the gap at authoring time instead.
_KEYSTORE_BODY_RE = re.compile(r"키스토어|keytool|\.jks|\.keystore", re.IGNORECASE)


def _check_keystore_signing(raw_tools: str, body: str) -> list[Issue]:
    if not body or not _KEYSTORE_BODY_RE.search(body):
        return []
    if "keytool" in raw_tools:
        return []
    return [
        Issue(
            WARN,
            "allowed_tools",
            _i18n.t("validate.keystore_no_keytool"),
        )
    ]


# GitHub Actions is not used in any project unless the user explicitly asks for
# it on that project (Decisions/2026-09-11-no-github-actions-local-release-lane,
# extended to every project 2026-09-16). A task whose contract still leans on it
# ("CI green", "CI에서 생성") can never be satisfied — Verify runs the project's
# checks locally — so flag it at authoring time. `ci: actions` is the opt-in.
_ACTIONS_CONTRACT_FIELDS = ("outcome", "next_action", "if_then", "acceptance_criteria")
_ACTIONS_RE = re.compile(
    r"(?i:github\s*actions|\bgh\s+run\b|\bgh\s+pr\s+checks\b)|(?<![A-Za-z])CI(?![A-Za-z])"
)
CI_OPT_IN = "actions"


def _check_actions_dependency(fm: dict) -> list[Issue]:
    issues: list[Issue] = []
    ci = fm.get("ci")
    opted_in = isinstance(ci, str) and ci.strip().lower() == CI_OPT_IN
    if ci is not None and not opted_in:
        issues.append(
            Issue(
                WARN,
                "ci",
                f"unrecognised value {ci!r}; the only value is `ci: actions` (the user "
                "explicitly asked for GitHub Actions on this project). Drop the field "
                "otherwise — local verification is the default.",
            )
        )
    if opted_in:
        return issues
    for field in _ACTIONS_CONTRACT_FIELDS:
        value = fm.get(field)
        texts = value if isinstance(value, list) else [value]
        if any(isinstance(t, str) and _ACTIONS_RE.search(t) for t in texts):
            issues.append(
                Issue(
                    WARN,
                    field,
                    _i18n.t("validate.ci_dependency"),
                )
            )
    return issues


# if-then-habits (2026-10-17): five candidates were held 201 times with
# "겹침 미판정 (touches 없음)". Two authoring mistakes produce that: a repo task
# that declares no touches at all (always serialised), and a glob that puts the
# wildcard in the filename (`dir/Foo*Test.kt`). The dispatcher compares globs by
# static prefix only, so the latter reads as all of `dir` and overlaps every
# sibling. Both run fine — they just never run in parallel — so they are WARNs.
_TOUCHES_REQUIRED_MODES = frozenset({"auto", "quick", "delegate"})


def _check_touches_filename_globs(globs: list[str]) -> list[Issue]:
    # The runtime's own prefix rule, not a copy, so this cannot drift from the
    # dispatcher. Lazy for the same cycle reason as task_deps above.
    from .orchestrator.orchestrator import _static_prefix

    issues: list[Issue] = []
    for glob in globs:
        last = glob.strip().strip("/").split("/")[-1]
        if last in ("*", "**") or not any(ch in last for ch in "*?["):
            continue
        prefix = _static_prefix(glob)
        if prefix:
            reach = _i18n.t("validate.touches_glob.reach_prefix", prefix=prefix)
        else:
            reach = _i18n.t("validate.touches_glob.reach_root")
        issues.append(
            Issue(
                WARN,
                "touches",
                _i18n.t("validate.touches_glob", glob=repr(glob), reach=reach),
            )
        )
    return issues


def _check_bash_patterns(tools: str) -> list[Issue]:
    """Check Bash(...) rules against how this vault actually delivers them.

    Claude Code documents three trailing-wildcard forms, but only two survive
    the trip through worker.py, which builds argv as `*tools.split()`:

      Bash(git:*)   word-boundary prefix match. The only boundary-enforcing
                    form usable here.
      Bash(git*)    valid, but no word boundary — per the docs `Bash(ls*)`
                    matches `lsof` as well as `ls -la`. Looser than intended.
      Bash(git *)   documented as equivalent to `git:*`, but tools.split()
                    shreds it into the argv tokens `Bash(git` and `*)`,
                    neither of which is a rule. Silently grants nothing.
    """
    issues: list[Issue] = []
    for pattern in _BASH_PATTERN_RE.findall(tools):
        if " " in pattern:
            head = pattern.split()[0]
            issues.append(
                Issue(
                    ERROR,
                    "allowed_tools",
                    f"Bash({pattern}) contains a space. worker.py passes the "
                    "whitelist as *tools.split(), so it arrives as separate argv "
                    "tokens and grants nothing. No space-containing rule works "
                    "here — neither the ` *` wildcard form nor an exact-match "
                    f"rule. Use Bash({head}:*), or narrow the command another way.",
                )
            )
        elif pattern.endswith("*") and not pattern.endswith(":*") and pattern != "*":
            stem = pattern[:-1]
            issues.append(
                Issue(
                    WARN,
                    "allowed_tools",
                    f"Bash({pattern}) has no word boundary, so it also matches "
                    f"commands merely starting with {stem!r} (the docs' example: "
                    f"Bash(ls*) matches lsof). Prefer Bash({stem}:*).",
                )
            )
    return issues


# Same shapes calendar_sync accepts as a timed block ("DATE HH:MM~HH:MM" or
# "HH:MM~HH:MM" on the due date). Kept local: calendar_sync pulls in the
# Google client libraries, which validation must not need.
_TIMED_SCHEDULED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+)?\d{1,2}:\d{2}~\d{1,2}:\d{2}")
# One human block longer than this is a sign the task should be split.
HUMAN_BLOCK_MAX_MIN = 180


def _check_location(fm: dict) -> list[Issue]:
    """`location` is a known field: calendar_sync writes it as the event
    location of the task's time block (`calendar_sync._location`). The sync
    reads one line only, so a list (block or inline) is silently dropped —
    say so. An empty value is the same as absent."""
    value = fm.get("location")
    if value is None or isinstance(value, str) or value == []:
        return []
    return [
        Issue(
            WARN,
            "location",
            _i18n.t("validate.location_not_text", kind=type(value).__name__),
        )
    ]


def _check_human_time_block(fm: dict) -> list[Issue]:
    """An open, dated, human-owned task should carry a timed work block.

    The calendar shows only timed blocks (`calendar_sync` timed-only default),
    so a human task with just a due date never reaches it. The block should
    be sized from `estimate_p50`; work too big for one block is split into
    child tasks (`parent:`), each with its own block. Parents (`is_parent`),
    decision tasks (`decision` tag / `needs_decision`) and undated tasks are
    exempt.
    """
    if str(fm.get("status", "open")).strip().lower() != "open":
        return []
    mode = str(fm.get("worker_mode") or "").split("#")[0].strip().lower()
    if mode not in HUMAN_OVERRIDE_WORKER_MODES:
        return []
    if str(fm.get("is_parent", "")).strip().lower() in ("true", "yes", "1"):
        return []
    # A decision is answered when it is asked, not worked in a block.
    raw_tags = fm.get("tags") or []
    tags = raw_tags if isinstance(raw_tags, list) else re.split(r"[,\s\[\]]+", str(raw_tags))
    if "decision" in {str(t).strip().lower() for t in tags} or str(
        fm.get("needs_decision", "")
    ).strip().lower() in ("true", "yes", "1"):
        return []
    due = str(fm.get("due") or "").strip().strip('"').strip("'")
    sched = str(fm.get("scheduled") or "").strip().strip('"').strip("'")
    if (not due or due == "-") and (not sched or sched == "-"):
        return []
    from .orchestrator.model_select import estimate_minutes

    p50 = estimate_minutes(fm.get("estimate_p50"))
    issues: list[Issue] = []
    if not _TIMED_SCHEDULED_RE.match(sched):
        size = f" of about {fm.get('estimate_p50')}" if p50 else ""
        issues.append(
            Issue(
                WARN,
                "scheduled",
                f'human task has no timed block; add `scheduled: "YYYY-MM-DD HH:MM~HH:MM"`'
                f"{size} (estimate_p50) — the calendar shows only timed blocks.",
            )
        )
    if p50 is not None and p50 > HUMAN_BLOCK_MAX_MIN:
        issues.append(
            Issue(
                WARN,
                "estimate_p50",
                f"{fm.get('estimate_p50')} is more than one {HUMAN_BLOCK_MAX_MIN // 60}h block; "
                "split it into child tasks (`parent:`), each with its own timed block.",
            )
        )
    return issues


def _check_repo_value(fm: dict) -> list[Issue]:
    """An open task's `repo:` should be a hosted remote or a real git checkout.

    The runner and `lite` split `repo:` on `stages.is_url_remote` alone: a URL
    gets a clone and a PR, and *every other string* is read as a local path —
    "local origin, no PR". A bare name (`repo: my-project`) or a typo'd path
    therefore never fails; the task just quietly runs without opening a PR.
    The runtime rule is reused as is (not narrowed) and only the authoring
    mistake is flagged, as a WARN so dispatch is never blocked.
    """
    repo = fm.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return []
    if str(fm.get("status", "open")).strip().lower() != "open":
        return []
    # The runtime's own predicate, not a copy, so this cannot drift from it.
    # Lazy for the same cycle reason as task_deps above.
    from .orchestrator.stages import is_url_remote

    value = repo.strip()
    if is_url_remote(value):
        return []
    path = Path(value).expanduser()
    if path.is_dir() and (path / ".git").exists():
        return []
    return [
        Issue(
            WARN,
            "repo",
            f"{value!r} is neither a hosted remote (`scheme://…` or `git@…`) nor an "
            "existing git checkout, so the runner treats it as a local path and "
            "opens no PR — use the clone URL (e.g. `https://github.com/<owner>/<repo>.git`) "
            "or the checkout's absolute path.",
        )
    ]


def _scalar_text(value: object) -> str:
    """A frontmatter scalar as the readers see it: stripped, quotes dropped."""
    return str(value).strip().strip("\"'").strip()


def _check_status_and_dates(fm: dict, contaminated: set[str]) -> list[Issue]:
    """`status`, `not_before` and `due` values the engine cannot read.

    Each one fails silently at runtime, so each is a WARN here:
      - a status outside `statuses.KNOWN_STATUSES` (`opne`) is neither open nor
        closed — the dispatcher and NOW/FOCUS skip the task without a word;
      - a `not_before` that `not_before.parse_not_before` returns None for
        (`tomorrow`) is read as "no gate", so a deferred task runs at once.
        That fail-open contract is documented in not_before.py and kept;
      - a `due` that `date.fromisoformat` rejects (`next friday`) is dropped by
        every reader (`cli._parse_iso_date`, calendar_sync), so the task gets
        no urgency and no calendar date.
    Fields already flagged for an inline comment are left to that ERROR.
    """
    issues: list[Issue] = []
    status = fm.get("status")
    if status is not None and "status" not in contaminated:
        value = _scalar_text(status).lower()
        if value and value not in KNOWN_STATUSES:
            issues.append(
                Issue(
                    WARN,
                    "status",
                    f"unrecognised value {status!r}; expected one of "
                    f"{', '.join(sorted(KNOWN_STATUSES))}. The engine treats any other "
                    "value as neither open nor closed, so the task silently drops out "
                    "of dispatch and NOW/FOCUS.",
                )
            )

    not_before = fm.get("not_before")
    if (
        not_before is not None
        and not isinstance(not_before, dt.date)
        and _scalar_text(not_before) not in ("", "-")
        and parse_not_before(not_before) is None
    ):
        issues.append(
            Issue(
                WARN,
                "not_before",
                f"unreadable value {not_before!r}; the engine reads it as no deferral, "
                "so the task can run right away. Use `YYYY-MM-DD`, "
                "`YYYY-MM-DD HH:MM` or an ISO 8601 timestamp, or `-` for none.",
            )
        )

    elif not_before is not None and dropped_time_tail(not_before) is not None:
        issues.append(
            Issue(
                WARN,
                "not_before",
                f"time part of {not_before!r} is not readable; the engine reads it as "
                "00:00 that day, so the task can run up to a day early. "
                "Use `YYYY-MM-DD HH:MM`.",
            )
        )

    due = fm.get("due")
    if due is not None and "due" not in contaminated and not isinstance(due, dt.date):
        value = _scalar_text(due)
        if value not in ("", "-"):
            try:
                dt.date.fromisoformat(value)
            except ValueError:
                issues.append(
                    Issue(
                        WARN,
                        "due",
                        f"unreadable value {due!r}; the engine reads `due` with "
                        "date.fromisoformat, so the task gets no due date (no urgency, "
                        "no calendar entry). Use `YYYY-MM-DD`, or `-` for none.",
                    )
                )
    return issues


def _check_stage_timeout(fm: dict) -> list[Issue]:
    """`stage_timeout_min` values the engine drops, or that outlast the heartbeat.

    Judged by the loader's own reader, so a value warned about as unusable is
    exactly one the payload does not carry. The upper bound is the invariant
    stages.STAGE_TIMEOUTS documents: a stage plus REAP_MARGIN must stay below
    worker.RUNNER_HEARTBEAT_STALE_S, or a runner still inside that stage reads
    as dead."""
    raw = fm.get("stage_timeout_min")
    if raw is None:
        return []
    # Lazy for the same cycle reason as task_deps above.
    from .orchestrator import repos, stages

    minutes = repos.task_stage_timeout_min_from_fm(fm)
    if minutes is None:
        message = (
            f"not a positive integer: {raw!r}; the engine ignores it and uses the "
            "model tier's default. Write whole minutes, e.g. `240`."
        )
    elif minutes * 60 + stages.REAP_MARGIN >= _worker.RUNNER_HEARTBEAT_STALE_S:
        longest = (_worker.RUNNER_HEARTBEAT_STALE_S - stages.REAP_MARGIN - 1) // 60
        message = (
            f"{minutes} minutes is too long: a runner still working on the stage can "
            f"be taken for dead and restarted. Use at most {longest}, or `long_job` "
            "for a command that needs more."
        )
    else:
        return []
    return [Issue(WARN, "stage_timeout_min", message)]


_TEMPLATE_FIELDS = ("outcome", "next_action", "if_then")


@lru_cache(maxsize=8)
def _template_defaults_in(dirs: tuple[Path, ...]) -> dict[str, frozenset[str]]:
    found: dict[str, set[str]] = {f: set() for f in _TEMPLATE_FIELDS}
    for d in dirs:
        for tpl in sorted(d.glob("*.md")) if d.is_dir() else []:
            try:
                fm, _ = _worker.parse_frontmatter(tpl.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            for f in _TEMPLATE_FIELDS:
                v = fm.get(f)
                if isinstance(v, str) and v.strip():
                    found[f].add(v.strip())
    return {f: frozenset(v) for f, v in found.items()}


def _template_defaults() -> dict[str, frozenset[str]]:
    """Default outcome/next_action/if_then text, read from the templates.

    Read from the packaged vault-template and the live vault's own templates, so
    the check follows whatever wording the templates carry.
    """
    dirs: list[Path] = []
    try:
        dirs.append(_paths.engine_root() / "vault-template" / "Todo" / "templates")
    except Exception:
        pass
    try:
        dirs.append(_paths.vault_root() / "Todo" / "templates")
    except Exception:
        pass
    return _template_defaults_in(tuple(dict.fromkeys(dirs)))


def _check_template_placeholders(fm: dict) -> list[Issue]:
    defaults = _template_defaults()
    issues: list[Issue] = []
    for f in _TEMPLATE_FIELDS:
        v = fm.get(f)
        if isinstance(v, str) and v.strip() in defaults[f]:
            issues.append(
                Issue(
                    WARN,
                    f,
                    "still holds the template placeholder text; fill in a real value.",
                )
            )
    return issues


def _check_plain_summary(fm: dict, body: str) -> list[Issue]:
    """An open task a person does or decides should open with a plain summary.

    The dashboard shows that section first; without it the reader gets the
    `outcome` line and has to work the rest out (2026-12-22: a card asking for a
    report to be read could not be understood from its own screen). A section that
    is there but empty — a fresh `cli new` scaffold — is named, not asked for again."""
    from .orchestrator.triage import md_decision
    from .readable import has_summary, is_summary, split_sections

    if str(fm.get("status", "open")).strip().lower() != "open":
        return []
    mode = str(fm.get("worker_mode") or "").split("#")[0].strip().lower()
    if not (mode in HUMAN_OVERRIDE_WORKER_MODES or md_decision(fm)) or has_summary(body):
        return []
    empty = next((title for title, _ in split_sections(body) if is_summary(title)), None)
    return [Issue(WARN, "body", _i18n.t("validate.plain_summary") if empty is None
                  else _i18n.t("validate.plain_summary_empty", heading=empty))]


# Work an agent does, as task files word it: the session (or worker) as the one
# who acts, or a step tagged with its doer, "(대화형 세션, 30분)" / "(agent)".
# Telling the session something ("대화형 세션에 말한다") is the person's own step,
# and so is answering what it asks or using what it already made.
_AGENT_STEP_RE = re.compile(
    r"대화(?:형)?\s*세션이\s+(?!물|묻|여쭤|만든\s|만들어\s*[둔준]|보낸\s|보내\s*준|알려\s*준|올린\s|올려\s*[둔준]|준비한\s)"
    r"|\(\s*(?:본부\s*)?(?:대화(?:형)?\s*세션|에이전트|워커|agent|worker|(?:interactive|chat)\s+session)\s*[),:·/—–-]"
    r"|\b(?:interactive|chat)\s+session\s+(?:will\s+)?(?:prepare|build|deploy|publish|make|write|run|release|ship)s?\b",
    re.IGNORECASE,
)
_OPEN_STEP_RE = re.compile(r"^\s*[-*+]\s+\[ \]\s+(.*)$", re.M)
# Progress written into a summary: "지금은 없습니다", "아직 할 일이 없습니다", "nothing for now".
_NOT_YET_RE = re.compile(
    r"(?:지금|현재|아직|당장)(?:은|는)?\s*(?:(?:내가\s*)?할\s*(?:일|것)(?:이|은)?\s*)?없(?:음|습니다|어요|다)"
    r"|\bnothing(?:\s+to\s+do)?\s+(?:for\s+now|right\s+now|yet|at\s+the\s+moment)\b",
    re.IGNORECASE,
)


def _check_person_steps(fm: dict, body: str) -> list[Issue]:
    """A person's open task holds only what a person can do, worded for their turn.

    With an agent's preparation inside, the task turns up as "your turn" while the
    preparation nobody started is still to do, and its summary then says "nothing
    for now" (2026-12-22). The preparation belongs in a worker task this one waits
    for; the screens show the progress from there. A `blocked` task that goes to a
    person when its prerequisites finish is read the same way."""
    from . import readable as rd
    from .detail_view import lands_on
    from .task_deps import HUMAN_WORK_MODES

    if _scalar_text(fm.get("status", "open")).lower() != "open" or lands_on(fm) not in HUMAN_WORK_MODES:
        return []
    issues: list[Issue] = []
    spots = [("next_action", str(fm.get("next_action") or ""))]
    spots += [("body", m.group(1)) for m in _OPEN_STEP_RE.finditer(body)]
    for field, text in spots:
        if _AGENT_STEP_RE.search(text):
            quote = text if len(text) <= 60 else text[:59] + "…"
            issues.append(Issue(WARN, field, _i18n.t("validate.agent_step", step=quote)))
    summary = [b for title, text in rd.split_sections(body) if rd.is_summary(title)
               for b in rd.parse_blocks(text)]
    line, _ = rd.split_todo(summary)
    said = "\n".join("".join(s["s"] for s in b["x"]) for b in summary if "x" in b)
    if _NOT_YET_RE.search(said) or rd.says_nothing(line):
        issues.append(Issue(WARN, "body", _i18n.t("validate.not_yet")))
    return issues


def validate_frontmatter(fm: dict, body: str = "") -> list[Issue]:
    """Check the fields worker.py reads. Order: errors first, then warnings."""
    issues: list[Issue] = []

    raw_tools = fm.get("allowed_tools")
    if raw_tools is not None:
        if not isinstance(raw_tools, str):
            issues.append(
                Issue(
                    ERROR,
                    "allowed_tools",
                    "must be a quoted comma-separated string, not a YAML list. "
                    "The worker only accepts str and would silently fall back to "
                    f'"{_worker.DEFAULT_IMPLEMENT_TOOLS}" — no gh/gcloud/gradlew.',
                )
            )
        else:
            hits = [f for f in _worker.FORBIDDEN_TOOL_SUBSTRINGS if f in raw_tools]
            if hits:
                issues.append(
                    Issue(
                        ERROR,
                        "allowed_tools",
                        f"contains forbidden pattern(s) {', '.join(hits)}; "
                        "the worker refuses to start a stage with these.",
                    )
                )
            issues.extend(_check_bash_patterns(raw_tools))
            issues.extend(_check_keystore_signing(raw_tools, body))

    # `touches` is the exact inverse of the allowed_tools trap above: there a
    # YAML list is wrong (the worker only reads a str), here a bare string is
    # wrong. It must be a NON-EMPTY YAML list of path-glob strings — the
    # serial-per-repo dispatcher reads it to decide whether two same-repo tasks
    # touch disjoint files and may run at once. A bare string, an empty list, or
    # a non-string entry all silently read as "no globs declared", which forces
    # the task to be serialised; flag it rather than let the mistake pass.
    raw_touches = fm.get("touches")
    if raw_touches is not None:
        if isinstance(raw_touches, str):
            issues.append(
                Issue(
                    ERROR,
                    "touches",
                    "must be a YAML list of path globs, not a bare string. A bare "
                    "string declares no globs, so the dispatcher reads it as 'none "
                    "declared' and always serialises the task. Use the list form "
                    "(the inverse of allowed_tools, which must be a string).",
                )
            )
        elif not isinstance(raw_touches, list):
            issues.append(
                Issue(
                    ERROR,
                    "touches",
                    "must be a YAML list of path globs, not "
                    f"{type(raw_touches).__name__}.",
                )
            )
        elif not raw_touches:
            issues.append(
                Issue(
                    ERROR,
                    "touches",
                    "is declared but empty; an empty list reads as 'no globs "
                    "declared'. Drop the field entirely if the task declares none.",
                )
            )
        elif any(not isinstance(x, str) or not x.strip() for x in raw_touches):
            issues.append(
                Issue(
                    ERROR,
                    "touches",
                    "every entry must be a non-empty glob string.",
                )
            )
        else:
            issues.extend(_check_touches_filename_globs(raw_touches))

    # This parser keeps everything after an unquoted value, inline comment and
    # all, so `worker_mode: auto  # auto | off` resolves to the whole string and
    # the task never matches "auto". Prose fields legitimately contain "#"
    # ("PR #8"), so only single-token fields are checked. Reported before the
    # enum check below, which would otherwise also fire and bury the cause.
    contaminated: set[str] = set()
    for scalar in ("worker_mode", "status", "auto_merge", "due", "review_cycle"):
        value = fm.get(scalar)
        if isinstance(value, str) and "#" in value:
            contaminated.add(scalar)
            issues.append(
                Issue(
                    ERROR,
                    scalar,
                    "value contains an inline comment; this parser does not strip "
                    f"it, so the value is literally {value!r}. Move the comment to "
                    "its own line above.",
                )
            )
    issues.extend(_check_status_and_dates(fm, contaminated))

    mode = fm.get("worker_mode")
    if (
        mode is not None
        and "worker_mode" not in contaminated
        and str(mode).strip().lower() not in known_worker_modes()
    ):
        issues.append(
            Issue(
                WARN,
                "worker_mode",
                f"unrecognised value {mode!r}; expected one of "
                f"{', '.join(sorted(m for m in known_worker_modes() if m))}.",
            )
        )

    # A runnable repo task without touches can never be proven disjoint from
    # its siblings, so the dispatcher serialises it against every other task
    # on that repo. Vault tasks (no repo) and parked modes are not dispatched
    # against siblings this way.
    repo = fm.get("repo")
    if (
        isinstance(repo, str)
        and repo.strip()
        and "worker_mode" not in contaminated
        and str(mode or "").strip().lower() in _TOUCHES_REQUIRED_MODES
        and raw_touches is None
    ):
        issues.append(
            Issue(
                WARN,
                "touches",
                _i18n.t("validate.touches_missing"),
            )
        )
    issues.extend(_check_repo_value(fm))

    tier = fm.get("model_tier")
    if tier is not None:
        from .orchestrator.model_select import TIERS

        if isinstance(tier, str) and "#" in tier:
            issues.append(
                Issue(
                    ERROR,
                    "model_tier",
                    "value contains an inline comment; this parser does not strip "
                    f"it, so the value is literally {tier!r}. Move the comment to "
                    "its own line above.",
                )
            )
        elif str(tier).strip().lower() not in TIERS:
            issues.append(
                Issue(
                    WARN,
                    "model_tier",
                    f"unrecognised value {tier!r}; the classifier ignores it and "
                    f"falls through to tags/estimate. Expected one of "
                    f"{', '.join(TIERS)}.",
                )
            )

    # `recur` is read by the orchestrator tick (recur.generate_due), which skips
    # a value it does not know without a word: the series just never gets its
    # next round. Judged by the tick's own parser, so the two cannot disagree
    # about what a value means. Absent and `off` are fine.
    recur_problem = _recur.recur_error(fm.get("recur"))
    if recur_problem is not None:
        issues.append(Issue(ERROR, "recur", recur_problem))

    criteria = fm.get("acceptance_criteria")
    if criteria is not None and not isinstance(criteria, list):
        issues.append(
            Issue(WARN, "acceptance_criteria", "should be a YAML list of strings.")
        )

    branch = fm.get("worker_branch")
    if isinstance(branch, str) and "<slug>" in branch:
        issues.append(
            Issue(
                WARN,
                "worker_branch",
                "still holds the template placeholder; the worker ignores it and "
                "uses worker/<slug>. Drop the field or fill it in.",
            )
        )

    issues.extend(_check_template_placeholders(fm))
    issues.extend(_check_actions_dependency(fm))
    issues.extend(_check_human_time_block(fm))
    issues.extend(_check_person_steps(fm, body))
    issues.extend(_check_location(fm))
    issues.extend(_check_stage_timeout(fm))

    for numeric in ("max_turns", "priority"):
        value = fm.get(numeric)
        if value is not None:
            try:
                int(str(value).strip())
            except (TypeError, ValueError):
                issues.append(Issue(WARN, numeric, f"not an integer: {value!r}"))

    return issues


def _strict_frontmatter_error(text: str) -> str | None:
    """A one-line reason iff this task's frontmatter is strict-YAML broken, else
    None. `validate_frontmatter` is reached through the worker's lenient line
    parser (`worker.parse_frontmatter`), which never raises on malformed YAML —
    so a file whose frontmatter `yaml.safe_load` rejects would pass validation
    even though `load_dispatchable` refuses to dispatch it. Delegating to the
    orchestrator's shared detector makes "validate ERRORs" and "loader skips"
    the exact same set of files. Imported lazily to stay clear of the
    task_deps/cli import cycle this module already dodges."""
    from .orchestrator import repos

    return repos.frontmatter_error_from_text(text)


# mailroom links a mail to a case only when exactly one task's `case_keys`
# match it. A key declared by two tasks (or one that is part of another task's
# key) makes every mail of that case ambiguous, and it is linked to nothing —
# 2026-12-01: one company's keys sat on two tasks and all three of its mails
# went unlinked. Checked across every task file regardless of status (a closed
# application still receives its result mail), so `validate_dir(only_open=True)`
# reports it for closed tasks too.
def case_key_issues(items_dir: Path) -> dict[str, list[Issue]]:
    """ERRORs for every case whose keys overlap another case's, keyed by slug."""
    found: dict[str, list[Issue]] = {}
    for slug, conflicts in _cases.key_conflicts(_cases.load_cases(items_dir)).items():
        found[slug] = [
            Issue(
                ERROR,
                "case_keys",
                f"key {c.key!r} overlaps key {c.other_key!r} of {c.other} — a mail "
                "is linked only when exactly one case matches, so neither task gets "
                "it. Keep the keys on one task; a task that belongs to that case uses "
                '`parent: "[[<case slug>]]"` instead of keys.',
            )
            for c in conflicts
        ]
    return found


def validate_file(path: Path) -> list[Issue]:
    text = path.read_text(encoding="utf-8")
    case_issues: list[Issue] = []
    if "case_keys:" in text:
        case_issues = case_key_issues(path.parent).get(path.stem, [])
    err = _strict_frontmatter_error(text)
    if err is not None:
        return [Issue(ERROR, "frontmatter", f"YAML parse error — {err}"), *case_issues]
    fm, body = _worker.parse_frontmatter(text)
    return case_issues + validate_frontmatter(fm, body) + _check_plain_summary(fm, body)


def validate_dir(items_dir: Path, *, only_open: bool = True) -> dict[str, list[Issue]]:
    """Validate every task file, keyed by slug. Skips clean files.

    `only_open` exists because a done task's broken whitelist can no longer
    hurt anything — surfacing it is just noise. Overlapping `case_keys` are
    the exception: a closed case still receives mail, so they are reported
    whatever the status.
    """
    case_issues = case_key_issues(items_dir)
    found: dict[str, list[Issue]] = {}
    for path in sorted(items_dir.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        own_case_issues = case_issues.get(path.stem, [])
        err = _strict_frontmatter_error(text)
        if err is not None:
            # A YAML-broken file can't be parsed for `status`, so the only_open
            # filter can't judge it — surface it unconditionally rather than let
            # a broken file hide behind an unreadable status.
            found[path.stem] = [
                Issue(ERROR, "frontmatter", f"YAML parse error — {err}"),
                *own_case_issues,
            ]
            continue
        fm, body = _worker.parse_frontmatter(text)
        # Skip the statuses the engine knows are not open (done/cancelled, and
        # the parked waiting/blocked) and an absent one, as before. A status it
        # does NOT know (`opne`) is checked: skipping it would hide exactly the
        # typo that drops the task out of every queue.
        status = _scalar_text(fm.get("status", "")).lower()
        if only_open and status != "open" and (not status or status in KNOWN_STATUSES):
            if own_case_issues:
                found[path.stem] = list(own_case_issues)
            continue
        issues = own_case_issues + validate_frontmatter(fm, body)
        if issues:
            found[path.stem] = issues
    return found
