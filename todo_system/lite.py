"""Lite (one-person) mode: ``macp init | add | up | status | dashboard | memory``.

Design: ``docs/design/lite-mode.md``. Three commands take a newcomer from an
existing git repository to a branch a real Claude Code worker committed to::

    macp init                     # vault under ~/.macp; the repository is untouched
    macp add "<one sentence>"     # sentence -> validated task file (registers the repo)
    macp up --once                # dispatch -> worker -> collect until the queue it
                                  # started with is empty, then exit

``macp add`` with no sentence reads the repository (read-only tools, in a
throwaway checkout of the worker's clone) and proposes a few small tasks with
evidence; ``macp add <number…>`` turns the picked ones into task files without
calling the model (docs/design/lite-first-run.md §5).

Everything here is glue around the engine calls the HQ setup already runs —
``orchestrator._main`` (``auto`` / ``collect`` / ``status``), ``runner._main``
and ``Runner.poll_once``, ``task_validate.validate_file``, the ``cli`` markdown
import, ``gen_units.service``. No new pipeline, environment variable or
configuration key:

* The vault is resolved ONCE, before any engine module is imported, and put into
  ``MACP_VAULT_ROOT`` for this process and the stages it spawns: several engine
  modules freeze the vault into a constant at import time. A value already in the
  environment always wins (:func:`resolve_vault`).
* ``macp up --once`` sets ``USAGE_GUARD_DISABLE=1`` the same way, only when the
  caller has not set it: a run a person just started and watches needs no pacing.
  The loop and the service keep the guard on. ``--once`` results still end
  with one usage line that only reads the guard's snapshot (:func:`usage_line`).

``todo_system._entry`` routes the six verbs here before ``todo_system.cli`` is
imported, so every other ``macp`` subcommand behaves exactly as before.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from . import i18n, paths
from ._entry import default_vault

WORKER_AGENT = "worker-default"           # vault-template/Worker/agents/registry.yaml
ADD_TIMEOUT_S = 180                       # one `claude -p` call that writes a task
ADD_ATTEMPTS = 2                          # a broken JSON answer is asked again once
POLL_INTERVAL_S = 15.0                    # runner's default --interval
TICK_INTERVAL_S = 300.0                   # HQ orchestrator timer (gen_units)
HEARTBEAT_INTERVAL_S = 300.0              # Runner.run_forever's heartbeat_interval
UP_LEASE_TTL_S = 24 * 3600.0              # not renewed mid-run; a dead holder is
                                          # reclaimed at once on the same host
SERVICE_UNIT = "macp-up"
FALLBACK_GIT_NAME = "macp"
FALLBACK_GIT_EMAIL = "macp@localhost"
LISTING_LIMIT = 40
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
ADD_PROMPT = PROMPTS_DIR / "lite-add.md"
TASK_TEMPLATE = PROMPTS_DIR / "lite-task-template.md"
PROPOSE_PROMPT = PROMPTS_DIR / "lite-propose.md"
PROPOSE_TIMEOUT_S = 300                   # one read-only `claude -p` call that proposes
PROPOSE_MAX_TURNS = 15                    # it reads files, so more than add's one turn
PROPOSE_TOOLS = ("Read", "Grep", "Glob")  # read-only: no write or shell tool at all
PROPOSE_MAX = 5                           # proposals kept (smallest first)
PROPOSE_MAX_P90_MIN = 30                  # `quick` size only; bigger ones are dropped
PROPOSE_TEXT_MAX = 300                    # evidence / why: one short line each
PROPOSALS_DIR = Path("Worker") / "_state" / "lite-proposals"   # git-ignored in a lite vault
EVIDENCE_RE = re.compile(r"^`?(?:\./)?([^\s:`]+)(?::(\d+)(?:-(\d+))?)?")
DURATION_PARTS_RE = re.compile(r"^(\d+(?:\.\d+)?)([mhd])$")
DURATION_MIN = {"m": 1, "h": 60, "d": 24 * 60}
WATCHED_REPO_FILES = (".macp/config.toml", ".macp/memory/index.md", "CLAUDE.md", "AGENTS.md")

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TAG_RE = SLUG_RE
DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[mhd]$")
RUN_DIR_RE = r"^\d{8}T\d{6}-%s$"
PR_URL_RE = re.compile(r"https?://\S*?/pull/\d+")
PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")
PROGRESS_INTERVAL_S = 1.0                 # how often `up --once` redraws "working on …"
UP_ONCE_MAX_ROUNDS = 20                 # worker→collect→tick rounds one `up --once` may run
RESULT_ARTIFACTS = ("report.md", "quick.md", "delegate.md")   # first present wins
RESULT_TEXT_CHARS = 200
RESULT_FILES_MAX = 15                     # `git diff --stat` lines in one result block

# Host-local runtime state a one-host vault never shares. HQ vaults sync these
# between hosts through git, so this list lives here, written into a NEW lite
# vault only — never into vault-template.
VAULT_GITIGNORE = """\
# Written by `macp init`: runtime state of this one-host vault (not synced).
Todo/todo.db
Todo/todo.db-*
Todo/NOW.md
Todo/FOCUS.md
Todo/Dashboard.md
Todo/Orchestrator.md
Todo/items/*.md.part
Worker/_state/
Worker/agents/*/
Worker/assignments/
Worker/runs/
Worker/jobs/
Worker/*.lock
Worker/*.json
Memory/relations.sqlite*
logs/
"""


class LiteError(Exception):
    """A failure the user can act on. Its text is already one translated line."""


def _t(key: str, **fmt) -> str:
    return i18n.t(key, **fmt)


def _say(msg: str) -> None:
    print(msg, flush=True)


def _quiet(*_a, **_k) -> None:
    """`notify` for model_select: lite mode pages no one."""


# --- vault ----------------------------------------------------------------------


def is_vault(path: Path) -> bool:
    return (path / "Todo" / "items").is_dir()


def resolve_vault(start: Path | None = None) -> Path:
    """The vault for this command (design D4), in order:

    1. ``MACP_VAULT_ROOT`` when set — an existing vault, or the HQ.
    2. What ``paths.vault_root()``'s upward marker search finds from ``start``
       (default: the cwd), accepted only when it has ``Todo/items/``. A project
       marker without a ``vault_root`` key resolves to the project itself, and a
       global ``~/.macp/config.toml`` to ``$HOME`` — neither is a vault.
    3. :func:`todo_system._entry.default_vault` (``~/.macp/vault``).
    """
    env = os.environ.get("MACP_VAULT_ROOT")
    if env:
        return Path(env).expanduser()
    try:
        found = paths.vault_root(start=start)
    except paths.VaultRootError:
        found = None
    if found is not None and is_vault(found):
        return found
    return default_vault()


def bind_vault(vault: Path) -> Path:
    """Pin the vault for this process before any engine module is imported."""
    os.environ["MACP_VAULT_ROOT"] = str(vault)
    return vault


def _require_vault() -> Path:
    vault = resolve_vault()
    if not is_vault(vault):
        raise LiteError(_t("lite.common.no_vault", path=vault))
    return bind_vault(vault)


# --- git --------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(["git", *args], 1, "", str(e))


def repo_root(cwd: Path | None = None) -> Path | None:
    r = _git(cwd or Path.cwd(), "rev-parse", "--show-toplevel")
    top = (r.stdout or "").strip() if r.returncode == 0 else ""
    return Path(top) if top else None


def _ensure_identity(repo: Path) -> None:
    """A clean HOME has no git identity and `git commit` fails. Fill the repo's
    LOCAL config only, and only what the effective config lacks."""
    for key, value in (("user.name", FALLBACK_GIT_NAME), ("user.email", FALLBACK_GIT_EMAIL)):
        if not (_git(repo, "config", "--get", key).stdout or "").strip():
            _git(repo, "config", "--local", key, value)


def _commit(repo: Path, pathspecs: list[str], message: str) -> bool:
    """Commit only ``pathspecs`` in ``repo``. False when there was nothing to commit
    (or ``repo`` is not a git repository)."""
    if not (repo / ".git").exists():
        return False
    _ensure_identity(repo)
    _git(repo, "add", "-A", "--", *pathspecs)
    if _git(repo, "diff", "--cached", "--quiet", "--", *pathspecs).returncode == 0:
        return False
    return _git(repo, "commit", "-q", "-m", message, "--", *pathspecs).returncode == 0


def _set_top_level_key(path: Path, key: str, value: str) -> None:
    """Set ``key = "value"`` at the top level of a small TOML file: replace the
    key's line when it is there, else insert it before the first ``[table]``
    (else append). Every other line, comment and key is kept as it was."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    new = f'{key} = "{value}"'
    key_re = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    table_at = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), None)
    top = lines if table_at is None else lines[:table_at]
    for i, ln in enumerate(top):
        if key_re.match(ln):
            lines[i] = new
            break
    else:
        if table_at is None:
            lines.append(new)
        else:
            lines.insert(table_at, new)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _home_ref(path: Path) -> str:
    """``~/…`` for a path under HOME (a committed file then names no user), else
    the absolute path. ``paths`` expands ``~`` when it reads the key back."""
    try:
        rel = path.resolve().relative_to(Path.home().resolve())
    except ValueError:
        return str(path)
    return "~" if rel == Path(".") else "~/" + rel.as_posix()


# --- macp init --------------------------------------------------------------------


def template_dir() -> Path:
    """The packaged ``vault-template/`` (wheel: ``_engine/vault-template``)."""
    return paths.engine_root() / "vault-template"


def ensure_vault(vault: Path) -> bool:
    """Create the vault from the template when it is missing. True when created.

    A git repository on ``main`` with one commit, no remote; its config gets the
    existing ``worker_root`` key so clones land under ``~/.macp/work`` rather than
    ``~/Worker``, and its ``.gitignore`` keeps host-local runtime state out.
    """
    if is_vault(vault):
        return False
    if vault.exists() and any(vault.iterdir()):
        raise LiteError(_t("lite.init.not_a_vault", path=vault))
    src = template_dir()
    if not (src / "Todo").is_dir():
        raise LiteError(_t("lite.init.no_template", path=src))
    shutil.copytree(src, vault, dirs_exist_ok=True)
    home = Path(os.environ.get("MACP_HOME") or (Path.home() / ".macp"))
    _set_top_level_key(vault / ".macp" / "config.toml", "worker_root", _home_ref(home / "work"))
    (vault / ".gitignore").write_text(VAULT_GITIGNORE, encoding="utf-8")
    if _git(vault, "init", "-q", "-b", "main").returncode != 0:
        _git(vault, "init", "-q")
        _git(vault, "symbolic-ref", "HEAD", "refs/heads/main")
    _ensure_identity(vault)
    _git(vault, "add", "-A")
    if _git(vault, "commit", "-q", "-m", "macp: new vault").returncode != 0:
        raise LiteError(_t("lite.init.git_failed", path=vault))
    return True


def register_repo(repo: Path, vault: Path) -> list[str]:
    """Mark ``repo`` as managed and point it at ``vault`` — the same three calls
    the project CLI's ``init`` makes, minus its missing-profile warning (lite mode
    makes no profile on purpose). Returns the repository files that changed."""
    from .macp import config as C
    from .macp import memory as MEM

    def snapshot() -> dict[str, str | None]:
        out = {}
        for rel in WATCHED_REPO_FILES:
            p = repo / rel
            out[rel] = p.read_text(encoding="utf-8") if p.is_file() else None
        return out

    before = snapshot()
    ref = _home_ref(vault)
    marker = repo / C.PROJECT_DIR / "config.toml"
    if not marker.is_file():
        C.write_project(repo, C.ProjectConfig(vault_root=ref))
    elif (C.load_project(repo) or C.ProjectConfig()).vault_root != ref:
        # Keep every other key of a marker someone already has (write_project
        # would rewrite it to its fixed schema).
        _set_top_level_key(marker, "vault_root", ref)
    MEM.ensure_memory(repo)
    MEM.link_agent_context(repo)
    after = snapshot()
    return [rel for rel in WATCHED_REPO_FILES if after[rel] != before[rel]]


def credential_label(env: dict | None = None) -> str | None:
    """The credential label `macp status` and `macp init` show, or None when no
    login can be found.

    ``claude_auth.auth_source`` answers ``keychain-oauth`` whenever no env token is
    set — right on macOS, where Claude Code keeps its login in the Keychain, but on
    Linux it named a login that was not there (2026-12-04: a fresh HOME showed
    ``credentials: keychain-oauth``). Off macOS that label is kept only when Claude
    Code's credentials file exists (``$CLAUDE_CONFIG_DIR``, else the legacy config
    dir). Only lite's two lines use this; every other caller of ``auth_source`` is
    unchanged."""
    from . import claude_auth
    from .macp import accounts
    e = claude_auth.claude_env() if env is None else env
    source = claude_auth.auth_source(e)
    if source != "keychain-oauth" or sys.platform == "darwin":
        return source
    config_dir = Path(e.get("CLAUDE_CONFIG_DIR") or accounts.legacy_config_dir()).expanduser()
    return source if (config_dir / ".credentials.json").is_file() else None


def login_check() -> None:
    """Say whether Claude Code answers. Never blocks: without a login `macp add`
    fails a minute later with the same advice. One real 1-turn call, cached 24h by
    model_select, which `add` and `up` then reuse."""
    if shutil.which("claude") is None:
        _say(_t("lite.common.no_claude"))
        return
    from .orchestrator import model_select
    model = model_select.resolve_model(tier="light", notify=_quiet)
    ladder = model_select.LADDERS["light"]
    if os.environ.get("WORKER_MODEL") or model != ladder[-1]:
        _say(_t("lite.init.claude_ok", model=model,
                source=credential_label() or _t("lite.auth.none")))
    else:
        _say(_t("lite.init.claude_unknown"))


def _project_repo(vault: Path) -> Path | None:
    """The git repository around the cwd, unless it is the vault itself."""
    repo = repo_root()
    if repo is not None and repo.resolve() == vault.resolve():
        return None                                  # the vault is not a project
    return repo


def cmd_init(argv: list[str]) -> int:
    """Vault and login check only. Nothing is written to the repository: it is
    registered when its first task is created (:func:`ensure_registered`), so a
    person who has not handed anything over yet still has a clean checkout
    (docs/design/lite-first-run.md §5 ②)."""
    argparse.ArgumentParser(prog="macp init", description=_t("lite.help.init")).parse_args(argv)
    vault = bind_vault(resolve_vault())
    created = ensure_vault(vault)
    _say(_t("lite.init.vault_created" if created else "lite.init.vault_exists", path=vault))
    repo = _project_repo(vault)
    if repo is None:
        _say(_t("lite.init.no_repo"))
    elif _registered(repo):
        _say(_t("lite.init.already_registered", repo=repo))
    else:
        _say(_t("lite.init.repo_untouched", repo=repo))
    login_check()
    if repo is not None:
        _say(_t("lite.init.next"))
    return 0


# --- macp add ---------------------------------------------------------------------


def repo_spec(repo: Path) -> str:
    """The task's ``repo:`` value: ``origin`` when it is a URL, else the
    repository's absolute path (the runner clones either)."""
    from .orchestrator.stages import is_url_remote
    r = _git(repo, "remote", "get-url", "origin")
    url = (r.stdout or "").strip() if r.returncode == 0 else ""
    return url if is_url_remote(url) else str(repo.resolve())


def _registered(repo: Path) -> bool:
    from .macp import config as C
    cfg = C.load_project(repo)
    return bool(cfg and cfg.vault_root)


def ensure_registered(repo: Path, vault: Path) -> None:
    """Register ``repo`` the first time a task is created for it — the files
    ``macp init`` used to write (:func:`register_repo`), at the moment the person
    has actually handed something over. A repository that already names a vault
    is left as it is, so a `MACP_VAULT_ROOT` override never rewrites its marker."""
    if _registered(repo):
        return
    changed = register_repo(repo, vault)
    _say(_t("lite.add.registered", repo=repo))
    if changed:
        _say(_t("lite.add.changed", files=", ".join(changed)))
        _say(_t("lite.add.commit_hint"))


def _check_clone_slot(repo_value: str) -> None:
    """Two repositories with the same last path component share one clone
    directory, and an existing clone is reused without looking at its origin."""
    from .orchestrator import repos
    dest = repos.local_path(repo_value)
    if not (dest / ".git").exists():
        return
    other = (_git(dest, "remote", "get-url", "origin").stdout or "").strip()
    if other and other.rstrip("/") != repo_value.rstrip("/"):
        raise LiteError(_t("lite.add.clone_conflict", path=dest, other=other))


def _note_unpublished(repo: Path, repo_value: str) -> None:
    from .orchestrator.stages import is_url_remote
    if (_git(repo, "status", "--porcelain").stdout or "").strip():
        _say(_t("lite.add.dirty", repo=repo))
    if is_url_remote(repo_value):
        r = _git(repo, "rev-list", "--count", "@{u}..HEAD")
        ahead = (r.stdout or "").strip() if r.returncode == 0 else ""
        if ahead.isdigit() and int(ahead) > 0:
            _say(_t("lite.add.ahead", n=ahead))


def _top_level_entries(repo: Path) -> list[str]:
    r = _git(repo, "ls-files")
    seen: list[str] = []
    for line in (r.stdout or "").splitlines():
        head = line.split("/", 1)[0] + ("/" if "/" in line else "")
        if head and head not in seen:
            seen.append(head)
    return sorted(seen)[:LISTING_LIMIT]


def _context_files(repo: Path) -> list[str]:
    return [n for n in ("CLAUDE.md", "AGENTS.md") if (repo / n).is_file()]


def _fill(template: str, values: dict[str, str]) -> str:
    """One pass over ``{{name}}`` placeholders, so an inserted value is never
    scanned again."""
    return PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def _repo_context(repo: Path, name: str | None = None) -> list[str]:
    listing = _top_level_entries(repo)
    return [
        f"- name: {name or repo.name}",
        f"- top-level tracked entries: {', '.join(listing) or '(none yet)'}",
        f"- agent instruction files: {', '.join(_context_files(repo)) or 'none'}",
    ]


def build_add_prompt(sentence: str, repo: Path) -> str:
    from .orchestrator.stages import strip_frontmatter
    context = "\n".join(_repo_context(repo))
    body = strip_frontmatter(ADD_PROMPT.read_text(encoding="utf-8"))
    return _fill(body, {"repo_context": context, "request": sentence})


def extract_json(text: str) -> dict | None:
    """The JSON object in a model answer (a Markdown fence is tolerated)."""
    s = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    if fenced:
        s = fenced.group(1)
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(s[start:end + 1])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def ask_claude(prompt: str, *, timeout: float = ADD_TIMEOUT_S, cwd: Path | None = None,
               max_turns: int = 1, tools: tuple[str, ...] | None = None,
               not_json: str = "lite.add.not_json") -> dict:
    """One ``claude -p`` call shaped like model_select's probe (the light tier's
    model and effort, the stages' credentials). By default: an empty temp cwd and
    1 turn (``macp add "<sentence>"``). The proposal call passes ``cwd`` (a
    throwaway checkout, never the user's), more turns and ``tools`` — the
    ``--allowed-tools`` list, as the stages pass theirs."""
    if shutil.which("claude") is None:
        raise LiteError(_t("lite.common.no_claude"))
    from . import claude_auth
    from .macp.accounts import AUTH_MARKERS
    from .orchestrator import model_select, stages
    model = model_select.resolve_model(tier=stages.effective_tier("quick", "light"),
                                       notify=_quiet)
    effort = stages.stage_effort("quick", "light")
    argv = ["claude", "-p", prompt, "--model", model, "--effort", effort,
            "--max-turns", str(max_turns)]
    if tools is not None:
        argv += ["--allowed-tools", *tools]

    def call(where: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(argv, cwd=where, env=claude_auth.claude_env(),
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout)
        except FileNotFoundError:
            raise LiteError(_t("lite.common.no_claude")) from None
        except subprocess.TimeoutExpired:
            raise LiteError(_t("lite.add.timeout", seconds=int(timeout))) from None

    for _ in range(ADD_ATTEMPTS):
        if cwd is not None:
            r = call(str(cwd))
        else:
            with tempfile.TemporaryDirectory(prefix="macp-add-") as tmp:
                r = call(tmp)
        out = f"{r.stdout or ''}\n{r.stderr or ''}"
        obj = extract_json(r.stdout)
        if obj is not None and (r.returncode == 0 or "reached max turns" in out.lower()):
            return obj
        # No task came back: say why. Markers are read only now, so a request that
        # itself mentions "usage limit" is never mistaken for one.
        if any(mark in out.lower() for mark in AUTH_MARKERS):
            raise LiteError(_t("lite.add.not_logged_in"))
        if stages.is_capacity_limit(out):
            raise LiteError(_t("lite.add.limit"))
        if r.returncode != 0:
            detail = next((ln.strip() for ln in out.splitlines() if ln.strip()), "-")
            raise LiteError(_t("lite.add.failed", rc=r.returncode, detail=detail[:200]))
    raise LiteError(_t(not_json))


def check_task(obj: dict) -> dict:
    """The model's fields, typed and bounded, or a LiteError naming the field."""
    def fail(name: str, problem: str, **fmt):
        raise LiteError(_t("lite.add.schema", field=name,
                           problem=_t(f"lite.schema.{problem}", **fmt)))

    def line(name: str, max_len: int = 400) -> str:
        v = obj.get(name)
        if not isinstance(v, str) or not v.strip():
            fail(name, "missing")
        v = v.strip()
        if "\n" in v or "\r" in v:
            fail(name, "multiline")
        if len(v) > max_len:
            fail(name, "too_long", max=max_len)
        return v

    def items(name: str, lo: int, hi: int, pattern=None, optional: bool = False) -> list[str]:
        v = obj.get(name)
        if v is None and optional:
            return []
        if not isinstance(v, list):
            fail(name, "not_list")
        out: list[str] = []
        for x in v:
            if not isinstance(x, str) or not x.strip():
                fail(name, "empty_item")
            x = x.strip()
            if "\n" in x or "\r" in x:
                fail(name, "multiline")
            if pattern is not None and not pattern.match(x):
                fail(name, "bad_value", value=x[:40])
            out.append(x)
        if not lo <= len(out) <= hi:
            fail(name, "count", lo=lo, hi=hi)
        return out

    slug = line("slug", 50)
    if len(slug) < 3 or not SLUG_RE.match(slug):
        fail("slug", "bad_value", value=slug[:40])
    mode = obj.get("worker_mode")
    if mode not in ("quick", "auto"):
        fail("worker_mode", "bad_value", value=str(mode)[:40])
    estimates = {}
    for name in ("estimate_p50", "estimate_p90"):
        estimates[name] = line(name, 10)
        if not DURATION_RE.match(estimates[name]):
            fail(name, "bad_value", value=estimates[name])
    return {
        "slug": slug,
        "title": line("title", 120),
        "outcome": line("outcome"),
        "next_action": line("next_action"),
        "if_then": line("if_then"),
        "acceptance_criteria": items("acceptance_criteria", 1, 8),
        "worker_mode": mode,
        **estimates,
        "touches": items("touches", 1, 20),
        "tags": [x for x in items("tags", 0, 5, TAG_RE, optional=True) if x != "todo"],
    }


def unique_slug(slug: str, items_dir: Path) -> str:
    cand, n = slug, 2
    while (items_dir / f"{cand}.md").exists() or (items_dir / f"{cand}.md.part").exists():
        cand, n = f"{slug}-{n}", n + 1
    return cand


def _scalar(v: str) -> str:
    """A value for a double-quoted frontmatter string. The worker's line parser
    strips the quotes but never unescapes, so no escapes are written: ``"``
    becomes ``'`` and ``\\`` becomes ``/``; control characters go."""
    v = v.replace("\\", "/").replace('"', "'")
    return "".join(ch for ch in v if ch == "\t" or ch >= " ")


def render_task(fields: dict, *, slug: str, repo_value: str, request: str,
                references: list[str], today: str) -> str:
    def block(values: list[str]) -> str:
        return "\n".join(f'  - "{_scalar(x)}"' for x in values)

    refs = (f"- Read first: {', '.join(references)} (repository root).\n"
            if references else "")
    template = TASK_TEMPLATE.read_text(encoding="utf-8")
    return _fill(template, {
        "tags": "\n".join(f"  - {x}" for x in ["todo", *fields["tags"]]),
        "today": today,
        "repo": _scalar(repo_value),
        "worker_mode": fields["worker_mode"],
        "outcome": _scalar(fields["outcome"]),
        "next_action": _scalar(fields["next_action"]),
        "if_then": _scalar(fields["if_then"]),
        "estimate_p50": fields["estimate_p50"],
        "estimate_p90": fields["estimate_p90"],
        "acceptance_criteria": block(fields["acceptance_criteria"]),
        "touches": block(fields["touches"]),
        "title": " ".join(fields["title"].split()),
        "request": " ".join(request.split()),
        "references": refs,
    })


def import_tasks() -> int:
    """`cli import-md`'s three calls: md -> todo.db."""
    from . import cli
    con = cli.db_connect(cli.DB_PATH)
    try:
        cli.init_db(con)
        return cli.import_markdown_to_db(con)
    finally:
        con.close()


def create_task(vault: Path, repo: Path, repo_value: str, fields: dict,
                request: str) -> str:
    """Checked ``fields`` -> a validated task file, in todo.db and committed in
    the vault. Prints the "task added" lines and returns the slug. The one path
    both ``macp add "<sentence>"`` and ``macp add <number>`` take."""
    # A task is about to exist: register now (before rendering, so the task's
    # "Read first" line names the same files as when `init` registered).
    ensure_registered(repo, vault)
    items_dir = vault / "Todo" / "items"
    slug = unique_slug(fields["slug"], items_dir)
    text = render_task(fields, slug=slug, repo_value=repo_value, request=request,
                       references=_context_files(repo), today=dt.date.today().isoformat())
    path = items_dir / f"{slug}.md"
    part = items_dir / f"{slug}.md.part"
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)                 # never a half-written task on disk

    from . import task_validate
    issues = task_validate.validate_file(path)
    errors = [i for i in issues if i.level == task_validate.ERROR]
    if errors:
        path.unlink()
        detail = "; ".join(f"{i.field}: {i.message}" for i in errors)
        raise LiteError(_t("lite.add.invalid", detail=detail[:300]))
    import_tasks()
    _commit(vault, [f"Todo/items/{slug}.md"], f"macp add: {slug}")

    _say(_t("lite.add.created", slug=slug, mode=fields["worker_mode"],
            outcome=fields["outcome"]))
    _say(_t("lite.add.file", path=path))
    warnings = len(issues) - len(errors)
    if warnings:
        _say(_t("lite.add.warnings", n=warnings, slug=slug))
    return slug


def _add_target() -> tuple[Path, Path, str]:
    """``(vault, repo, repo_value)`` for any form of ``macp add``."""
    vault = _require_vault()
    repo = _project_repo(vault)
    if repo is None:
        raise LiteError(_t("lite.add.no_repo"))
    repo_value = repo_spec(repo)
    _check_clone_slot(repo_value)
    _note_unpublished(repo, repo_value)
    return vault, repo, repo_value


def cmd_add(argv: list[str]) -> int:
    """``macp add "<sentence>"`` (one model call writes the task),
    ``macp add`` (read-only proposals, :func:`propose`) or
    ``macp add <number…>`` (pick proposals, :func:`pick` — no model call)."""
    if argv and argv[0] in ("-h", "--help"):
        _say(_t("lite.add.usage"))
        return 0
    if not argv:
        return propose(*_add_target())
    words = " ".join(argv).split()
    if words and all(w.isdigit() for w in words):
        return pick(*_add_target(), numbers=[int(w) for w in words])
    sentence = " ".join(argv).strip()
    if not sentence:
        _say(_t("lite.add.usage"))
        return 2
    vault, repo, repo_value = _add_target()

    _say(_t("lite.add.asking"))
    started = time.monotonic()
    fields = check_task(ask_claude(build_add_prompt(sentence, repo)))
    took = time.monotonic() - started

    create_task(vault, repo, repo_value, fields, sentence)
    _say(_t("lite.add.took", seconds=f"{took:.1f}"))
    _say(_t("lite.add.next"))
    return 0


# --- macp add (no sentence): propose, then pick -------------------------------------


def _interactive() -> bool:
    """Ask for numbers below the list only when a person can type them."""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def proposals_path(vault: Path, repo_value: str) -> Path:
    """The vault-side list of proposals not picked yet, one file per repository."""
    import hashlib
    from .orchestrator import repos
    digest = hashlib.sha1(repo_value.encode("utf-8")).hexdigest()[:8]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", repos.repo_name(repo_value)) or "repo"
    return vault / PROPOSALS_DIR / f"{name}-{digest}.json"


def load_proposals(path: Path) -> tuple[list[dict], str]:
    """``(proposals not picked yet, the commit they were read at)``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""
    if not isinstance(data, dict):
        return [], ""
    items = data.get("proposals") if isinstance(data.get("proposals"), list) else []
    return ([p for p in items if isinstance(p, dict) and isinstance(p.get("n"), int)],
            str(data.get("rev") or ""))


def save_proposals(path: Path, repo_value: str, rev: str, items: list[dict]) -> None:
    if not items:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps({"version": 1, "repo": repo_value, "rev": rev,
                                "proposals": items}, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    os.replace(part, path)


@contextlib.contextmanager
def proposal_checkout(repo_value: str):
    """``(path, rev)``: a throwaway detached worktree of the worker's clone at the
    tip of its default branch — what the worker will start from, and never the
    user's checkout. The clone is created when missing (the first ``up`` would
    have made it) and fetched when present; the worktree is removed on exit."""
    from .orchestrator import repos
    log: list[str] = []
    clone = repos.ensure_local(repo_value, clone=True, log=log)
    if clone is None:
        raise LiteError(_t("lite.propose.no_clone", repo=repo_value,
                           detail=(log[-1] if log else "-")[:200]))
    _git(clone, "fetch", "-q", "origin")          # best effort: offline keeps the last fetch
    rev = ""
    for ref in ("refs/remotes/origin/HEAD", "HEAD"):
        r = _git(clone, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}")
        rev = (r.stdout or "").strip() if r.returncode == 0 else ""
        if rev:
            break
    if not rev:
        raise LiteError(_t("lite.propose.no_commit", repo=repo_value))
    with tempfile.TemporaryDirectory(prefix="macp-propose-") as tmp:
        wt = Path(tmp) / repos.repo_name(repo_value)
        r = _git(clone, "worktree", "add", "--detach", str(wt), rev)
        if r.returncode != 0:
            detail = next((ln.strip() for ln in reversed((r.stderr or "").splitlines())
                           if ln.strip()), "-")
            raise LiteError(_t("lite.propose.no_clone", repo=repo_value, detail=detail[:200]))
        try:
            yield wt, rev
        finally:
            _git(clone, "worktree", "remove", "--force", str(wt))
            _git(clone, "worktree", "prune")


def _duration_minutes(value: str) -> float | None:
    m = DURATION_PARTS_RE.match(value)
    return float(m.group(1)) * DURATION_MIN[m.group(2)] if m else None


def evidence_holds(checkout: Path, rev: str, evidence: str) -> bool:
    """The evidence starts with a repository path (``path`` or ``path:line`` or
    ``path:a-b``) that is a file at ``rev``, and its line numbers are in it."""
    m = EVIDENCE_RE.match(evidence.strip())
    if not m:
        return False
    rel = m.group(1).rstrip(".,;)")
    if not rel or rel.startswith("/") or ".." in Path(rel).parts:
        return False
    r = _git(checkout, "cat-file", "-t", f"{rev}:{rel}")
    if r.returncode != 0 or (r.stdout or "").strip() != "blob":
        return False
    lines = [int(x) for x in (m.group(2), m.group(3)) if x]
    if not lines:
        return True
    n = len((_git(checkout, "cat-file", "-p", f"{rev}:{rel}").stdout or "").splitlines())
    return all(1 <= x <= n for x in lines)


def _open_tasks(vault: Path) -> dict[str, str]:
    """``{slug: repo}`` of every task file that is not closed."""
    from .orchestrator import repos
    out: dict[str, str] = {}
    for md in sorted((vault / "Todo" / "items").glob("*.md")):
        fm = repos._frontmatter(md)
        if repos.task_closed_from_fm(fm) is None:
            out[md.stem] = repos.task_repo_from_fm(fm)[0] or ""
    return out


def check_proposal(obj, checkout: Path, rev: str, taken: set[str]) -> dict | None:
    """One proposal, checked like a ``macp add`` task plus its own rules, or None
    when it must be left out: a bad field, not ``quick`` size, evidence that
    names no file at ``rev``, or a slug an open task (or an earlier proposal)
    already has."""
    if not isinstance(obj, dict):
        return None
    try:
        fields = check_task(obj)
    except LiteError:
        return None
    p90 = _duration_minutes(fields["estimate_p90"])
    if fields["worker_mode"] != "quick" or p90 is None or p90 > PROPOSE_MAX_P90_MIN:
        return None
    extra = {}
    for name in ("evidence", "why"):
        v = obj.get(name)
        if not isinstance(v, str) or not v.strip() or "\n" in v.strip() or "\r" in v:
            return None
        extra[name] = " ".join(v.split())[:PROPOSE_TEXT_MAX]
    if fields["slug"] in taken or not evidence_holds(checkout, rev, extra["evidence"]):
        return None
    taken.add(fields["slug"])
    return {**fields, **extra}


def build_propose_prompt(checkout: Path, name: str, queued: list[str]) -> str:
    from .orchestrator.stages import strip_frontmatter
    context = _repo_context(checkout, name)
    context.append(f"- tasks already queued for it (do not propose these again): "
                   f"{', '.join(queued) or 'none'}")
    body = strip_frontmatter(PROPOSE_PROMPT.read_text(encoding="utf-8"))
    return _fill(body, {"repo_context": "\n".join(context)})


def _show_proposals(items: list[dict]) -> None:
    for p in items:
        _say(_t("lite.propose.item", n=p["n"], title=p["title"], mode=p["worker_mode"],
                p50=p["estimate_p50"], touches=", ".join(p["touches"][:3])))
        _say(_t("lite.propose.evidence", text=p["evidence"]))
        _say(_t("lite.propose.why", text=p["why"]))


def propose(vault: Path, repo: Path, repo_value: str) -> int:
    """``macp add`` with no sentence: one read-only model call proposes small
    tasks with evidence. Nothing is written to the repository and no task file is
    made — the proposals wait in the vault until ``macp add <number…>`` picks."""
    open_tasks = _open_tasks(vault)
    _say(_t("lite.propose.asking"))
    started = time.monotonic()
    with proposal_checkout(repo_value) as (checkout, rev):
        queued = sorted(s for s, r in open_tasks.items() if r == repo_value)
        answer = ask_claude(build_propose_prompt(checkout, repo.name, queued),
                            timeout=PROPOSE_TIMEOUT_S, cwd=checkout,
                            max_turns=PROPOSE_MAX_TURNS, tools=PROPOSE_TOOLS,
                            not_json="lite.propose.not_json")
        raw = answer.get("proposals")
        raw = raw if isinstance(raw, list) else []
        taken = set(open_tasks)
        kept = [p for p in (check_proposal(obj, checkout, rev, taken) for obj in raw) if p]
    took = time.monotonic() - started
    kept.sort(key=lambda p: _duration_minutes(p["estimate_p90"]) or 0.0)   # stable
    kept = kept[:PROPOSE_MAX]
    dropped = len(raw) - len(kept)
    if not kept:
        raise LiteError(_t("lite.propose.none", n=len(raw)))
    items = [{"n": i, **p} for i, p in enumerate(kept, 1)]
    path = proposals_path(vault, repo_value)
    save_proposals(path, repo_value, rev, items)

    _say(_t("lite.propose.head"))
    _show_proposals(items)
    if dropped > 0:
        _say(_t("lite.propose.dropped", n=dropped))
    _say(_t("lite.add.took", seconds=f"{took:.1f}"))
    if _interactive():
        try:
            typed = input(_t("lite.propose.ask"))
        except EOFError:
            typed = ""
        words = typed.split()
        if words:
            if not all(w.isdigit() for w in words):
                raise LiteError(_t("lite.pick.not_numbers", text=typed.strip()[:40],
                                   hint=_pick_hint(items)))
            return pick(vault, repo, repo_value, numbers=[int(w) for w in words])
    _say(_t("lite.propose.hint", numbers=_pick_hint(items)))
    return 0


def _pick_hint(items: list[dict]) -> str:
    return " ".join(str(p["n"]) for p in items)


def pick(vault: Path, repo: Path, repo_value: str, *, numbers: list[int]) -> int:
    """``macp add <number…>``: the picked proposals become task files through the
    same checks, rendering and validation as ``macp add "<sentence>"`` — with no
    model call. Any number that is not on the list is one line and nothing is
    made; the rest of the list keeps its numbers."""
    path = proposals_path(vault, repo_value)
    items, rev = load_proposals(path)
    if not items:
        raise LiteError(_t("lite.pick.no_list"))
    by_n = {p["n"]: p for p in items}
    wanted = list(dict.fromkeys(numbers))
    missing = [n for n in wanted if n not in by_n]
    if missing:
        raise LiteError(_t("lite.pick.bad_number", n=missing[0], numbers=_pick_hint(items)))
    for n in wanted:
        p = by_n[n]
        fields = check_task(p)
        request = _t("lite.pick.request", n=n, evidence=p.get("evidence", "-"),
                     why=p.get("why", "-"))
        create_task(vault, repo, repo_value, fields, request)
        items = [q for q in items if q["n"] != n]
        save_proposals(path, repo_value, rev, items)
    if items:
        _say(_t("lite.pick.left", n=len(items), numbers=_pick_hint(items)))
    _say(_t("lite.add.next"))
    return 0


# --- macp up ----------------------------------------------------------------------


class Engine:
    """The HQ processes' calls, made from one process with the HQ tick's
    arguments (scripts/orchestrator_tick.sh) and the runner unit's (gen_units)."""

    def __init__(self, vault: Path):
        self.vault = vault
        self.uri = f"file://{vault}/Worker/agents"
        self.db = vault / "Todo" / "todo.db"
        self.lock = vault / "Worker" / "orchestrator.lock"

    def tick(self) -> int:
        from .orchestrator import orchestrator
        return orchestrator._main(["--uri", self.uri, "--lease", str(self.lock),
                                   "auto", "--db", str(self.db)])

    def collect(self) -> int:
        from .orchestrator import orchestrator
        return orchestrator._main(["--uri", self.uri, "collect"])

    def run_worker_once(self) -> int:
        from .orchestrator import runner
        return runner._main(["--agent", WORKER_AGENT, "--mode", "live-staged",
                             "--uri", self.uri, "--once"])

    def make_runner(self):
        from .orchestrator import runner
        from .orchestrator.mailbox import open_mailbox
        agent = runner.resolve_agent(SimpleNamespace(agent=WORKER_AGENT, registry=None),
                                     self.vault)
        return runner.Runner(open_mailbox(self.uri, base=self.vault), agent,
                             runner.make_executor("live-staged"))

    def sync_tasks(self) -> int:
        return import_tasks()

    def ledger(self) -> list:
        from .orchestrator.assignment import Ledger
        from .orchestrator.orchestrator import DEFAULT_LEDGER
        return Ledger(self.vault / DEFAULT_LEDGER).all()

    def task_repo(self, slug: str) -> str | None:
        from .orchestrator import repos
        md = self.vault / "Todo" / "items" / f"{slug}.md"
        return repos.read_task_repo(md)[0] if md.is_file() else None

    def publish_local_branches(self) -> None:
        """A path-remote task waiting for review whose branch never reached the
        user's repository (the quick stage pushes it itself; the runner does not):
        fast-forward it there from the worker's shared clone."""
        from .orchestrator import repos, stages
        from .orchestrator.assignment import AWAITING_HUMAN
        for a in self.ledger():
            repo = self.task_repo(a.task_id) if a.state == AWAITING_HUMAN else None
            if not repo or stages.is_url_remote(repo) or not (Path(repo) / ".git").exists():
                continue
            branch = f"worker/{a.task_id}"
            if _git(Path(repo), "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode == 0:
                continue
            clone = repos.local_path(repo)
            if _git(clone, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode != 0:
                continue
            if stages.checkpoint_push(clone, branch).get("pushed"):
                _say(_t("lite.up.pushed", branch=branch, repo=repo))

    def commit_tasks(self) -> None:
        """The orchestrator closes task files; HQ's maintenance commits (and
        pushes) them. A one-host vault has no remote, so commit the task
        directory only."""
        if (_git(self.vault, "status", "--porcelain", "--", "Todo/items").stdout or "").strip():
            _commit(self.vault, ["Todo/items"], "macp up: task state")


def up_once(vault: Path, *, verbose: bool = False, stream=None,
            max_rounds: int = UP_ONCE_MAX_ROUNDS, show_usage: bool = False) -> int:
    """Dispatch, then rounds of worker -> collect -> closing tick until the queue
    it started with is empty (docs/design/lite-first-run.md §5, §6 leaf 3).

    Collect runs BEFORE the closing tick: the tick reaps in-progress rows with no
    news first, and in one thread no tick ran while the stages did, so a long
    run's row would be reaped as dead before its RESULT was read.

    The worker has one slot, so each tick assigns one task and the closing tick
    of a round assigns the next. Another round runs while that tick left a task
    assigned that (a) had a task file when this call started and (b) has not run
    in this call. A task the closing tick re-queued after a failure has run, so
    the drain stops there: one call runs a task at most once, and the failure
    reads as before ("retried on the next `macp up`"). ``max_rounds`` bounds
    the whole call.

    By default the engine's own lines (tick counters, mailbox traffic, ledger
    transitions) go to a buffer and the person reads plain sentences and one
    result block per task (:func:`print_results`). ``verbose`` prints them as
    they come, as before, followed by the same result blocks. ``show_usage``
    (set by ``macp up --once`` unless the caller turned the guard off) ends the
    results with the subscription usage line — display only (:func:`usage_line`).
    """
    from .orchestrator.assignment import DISPATCHED
    eng = Engine(vault)
    queued = {p.stem for p in (vault / "Todo" / "items").glob("*.md")}
    eng.sync_tasks()
    out = stream if stream is not None else sys.stdout
    if verbose:
        engine_out = contextlib.nullcontext()
        _say(_t("lite.up.dispatch"))
    else:
        buffer = io.StringIO()
        engine_out = contextlib.redirect_stdout(buffer)
    with engine_out:
        rc = eng.tick()
    if rc != 0:
        if not verbose:
            _say(buffer.getvalue().rstrip())         # the engine's reason, unfiltered
            _say(_t("lite.up.tick_failed", rc=rc))
        return rc
    batch = [a for a in eng.ledger() if a.state == DISPATCHED]
    sent = [a.task_id for a in batch]
    progress = Progress(eng, batch, stream=out, enabled=not verbose)
    if verbose:
        _say(_t("lite.up.worker"))
    else:
        progress.start()
    rc = 0
    after_run: dict = {}
    rounds = 0
    try:
        while True:
            rounds += 1
            with engine_out:
                worker_rc = eng.run_worker_once()
                if verbose:
                    _say(_t("lite.up.collect"))
                eng.collect()
            rc = rc or worker_rc
            # each task's outcome as collect left it, before the closing tick
            # can re-queue a failure (print_results)
            rows = {a.task_id: a for a in eng.ledger()}
            after_run.update({s: rows[s] for s in sent if s in rows and s not in after_run})
            with engine_out:
                eng.tick()
                eng.publish_local_branches()
                eng.commit_tasks()
            if rounds >= max_rounds:
                break
            batch = next_round(eng.ledger(), queued=queued, ran=set(sent))
            if not batch:
                break
            sent += [a.task_id for a in batch]
            progress.add(batch)
            if verbose:
                _say(_t("lite.up.worker"))
    finally:
        progress.stop()
    final = {a.task_id: a for a in eng.ledger()}
    if verbose:
        _say("")
        print_status(vault, raw=True)
    if rc != 0 and not verbose:
        _say(_t("lite.up.worker_rc", rc=rc))
    failed = print_results(vault, sent, after_run, final, eng=eng, usage=show_usage)
    if not sent and not verbose:
        print_status(vault)
    return rc if rc != 0 else (1 if failed else 0)


def next_round(rows: list, *, queued: set[str], ran: set[str]) -> list:
    """The tasks another ``up --once`` round runs: the ones the closing tick just
    assigned, if one of them was queued when the call started. The worker takes
    every assigned task in its mailbox, so a round is all of them or none. None
    — the drain stops — when no assigned task was queued at the start, or when a
    task that already ran is assigned again (a re-queued failure: the next round
    would run it a second time)."""
    from .orchestrator.assignment import DISPATCHED
    assigned = [a for a in rows if a.state == DISPATCHED]
    if any(a.task_id in ran for a in assigned):
        return []
    return assigned if any(a.task_id in queued for a in assigned) else []


def _elapsed(seconds: float) -> str:
    m, s = divmod(max(0, int(seconds)), 60)
    return _t("lite.up.elapsed_m", m=m, s=f"{s:02d}") if m else _t("lite.up.elapsed_s", s=s)


def task_title(a) -> str:
    title = (getattr(a, "payload", None) or {}).get("summary") or ""
    return " ".join(str(title).split()) or a.task_id


class Progress:
    """The "sent N → working on <title> (elapsed) → finished" lines of
    ``macp up --once``, written to the terminal the person is looking at.

    On a terminal one line is redrawn in place every PROGRESS_INTERVAL_S; on a
    pipe or file each state is written once, so a log never repeats a line. When
    several tasks were sent, a background thread watches the ledger and names the
    task the worker picked up next. ``enabled=False`` (``--verbose``) writes
    nothing: the engine's own lines say the same thing.
    """

    def __init__(self, eng: Engine, sent: list, *, stream, enabled: bool = True,
                 clock=time.monotonic, interval: float = PROGRESS_INTERVAL_S):
        self.eng = eng
        self.titles = {a.task_id: task_title(a) for a in sent}
        self.stream = stream
        self.enabled = enabled
        self.clock = clock
        self.interval = interval
        try:
            self.tty = bool(stream.isatty())
        except (AttributeError, ValueError, OSError):
            self.tty = False
        self.current: str | None = None
        self.started = clock()
        self._open = False                # a redrawn line is on screen, no newline yet
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            pass

    def _line(self, text: str) -> None:
        """A finished line. A redrawn line on screen is ended first and stays as
        it was last drawn (title and elapsed time)."""
        with self._lock:
            if self._open:
                self._write("\n")
                self._open = False
            self._write(text + "\n")

    def _working(self, slug: str) -> str:
        return _t("lite.up.working", title=self.titles.get(slug, slug))

    def _redraw(self) -> None:
        if not (self.tty and self.current):
            return
        text = _t("lite.up.working_for", title=self.titles.get(self.current, self.current),
                  elapsed=_elapsed(self.clock() - self.started))
        with self._lock:
            self._write("\r\x1b[K" + text)
            self._open = True

    def _show(self, slug: str) -> None:
        if slug == self.current:
            return
        self.current = slug
        if not self.tty:
            self._line(self._working(slug))
            return
        with self._lock:
            if self._open:
                self._write("\n")
                self._open = False
        self._redraw()

    def start(self) -> None:
        if not self.enabled:
            return
        if not self.titles:
            self._line(_t("lite.up.nothing_sent"))
            return
        self.started = self.clock()
        self._line(_t("lite.up.sent", n=len(self.titles)))
        if len(self.titles) == 1:
            self._show(next(iter(self.titles)))
        else:
            self._line(_t("lite.up.working_n", n=len(self.titles)))
        if self.tty or len(self.titles) > 1:
            self._thread = threading.Thread(target=self._run, name="macp-up-progress",
                                            daemon=True)
            self._thread.start()

    def add(self, rows: list) -> None:
        """Tasks a later round sent (``up --once`` drains the queue it started
        with, one slot at a time): name the one the worker takes up now."""
        new = [a for a in rows if a.task_id not in self.titles]
        if not self.enabled or not new:
            return
        first = not self.titles
        self.titles.update({a.task_id: task_title(a) for a in new})
        if first:                         # "nothing sent" was said; now there is
            self.started = self.clock()
            self._line(_t("lite.up.sent", n=len(new)))
        if self.tty and self._thread is None:
            self._thread = threading.Thread(target=self._run, name="macp-up-progress",
                                            daemon=True)
            self._thread.start()
        self._show(new[0].task_id)

    def poll(self) -> None:
        """One look at the ledger: name the task the worker has now (when more
        than one was sent) and redraw the elapsed time."""
        from .orchestrator.assignment import ACCEPTED, IN_PROGRESS
        if len(self.titles) > 1:
            try:
                rows = self.eng.ledger()
            except Exception:             # noqa: BLE001 — a half-written row: next poll
                rows = []
            active = next((a.task_id for a in rows if a.task_id in self.titles
                           and a.state in (ACCEPTED, IN_PROGRESS)), None)
            if active:
                self._show(active)
                return
        self._redraw()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.poll()

    def stop(self) -> None:
        if not self.enabled or not self.titles:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._line(_t("lite.up.finished", elapsed=_elapsed(self.clock() - self.started)))


def up_loop(vault: Path, *, sleep=time.sleep, clock=time.monotonic,
            max_cycles: int | None = None) -> int:
    """`macp up`: the runner daemon's serial loop with the tick folded in. The
    tick runs when a task file changed, after the runner handled something
    (collect first, as in :func:`up_once`), and every TICK_INTERVAL_S."""
    from . import cli
    from .orchestrator import runner as runner_mod
    eng = Engine(vault)
    runner = eng.make_runner()
    _say(_t("lite.up.loop", poll=int(POLL_INTERVAL_S), tick=int(TICK_INTERVAL_S)))
    last_snap: dict | None = None
    last_tick: float | None = None
    cycles = 0
    try:
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            try:
                snap = cli.snapshot_mtime()
                due = last_tick is None or clock() - last_tick >= TICK_INTERVAL_S
                if snap != last_snap:
                    eng.sync_tasks()
                    last_snap, due = snap, True
                if due:
                    eng.tick()
                    last_tick = clock()
                handled = runner.poll_once()
                runner._announce(1, interval=HEARTBEAT_INTERVAL_S,
                                 min_gap=runner_mod.ANNOUNCE_MIN_GAP_S)
                if handled:
                    eng.collect()
                    eng.tick()
                    last_tick = clock()
                    eng.publish_local_branches()
                    eng.commit_tasks()
            except Exception as e:          # noqa: BLE001 — one bad cycle must not end the loop
                _say(_t("lite.up.cycle_error", kind=type(e).__name__, detail=str(e)[:200]))
            sleep(POLL_INTERVAL_S)
    except KeyboardInterrupt:
        _say(_t("lite.up.stopped"))
    return 0


def _load_gen_units():
    """scripts/systemd/gen_units.py is a script beside the package, not a module;
    it reads the vault from the environment at import (already bound here)."""
    path = paths.engine_root() / "scripts" / "systemd" / "gen_units.py"
    spec = importlib.util.spec_from_file_location("macp_gen_units", path)
    if spec is None or spec.loader is None:
        raise LiteError(_t("lite.service.no_renderer", path=path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def install_service(vault: Path, *, run=subprocess.run) -> int:
    """One systemd --user unit running `macp up` (design D12). The HQ unit set
    (`gen_units.build()`) is not touched."""
    if not sys.platform.startswith("linux") or shutil.which("systemctl") is None:
        raise LiteError(_t("lite.service.unsupported"))
    gen = _load_gen_units()
    gen.write_env()
    text = gen.service(SERVICE_UNIT, "MaestroACP lite loop (macp up)",
                       f"{sys.executable} -P -m todo_system._entry up",
                       cwd=vault, kind="simple", restart="always",
                       extra_lines=[f"Environment=MACP_VAULT_ROOT={vault}"])
    (vault / "logs").mkdir(exist_ok=True)
    gen.UNIT_DIR.mkdir(parents=True, exist_ok=True)
    unit = gen.UNIT_DIR / f"{SERVICE_UNIT}.service"
    unit.write_text(text, encoding="utf-8")
    _say(_t("lite.service.wrote", path=unit))
    for cmd in (["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", unit.name]):
        r = run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip().splitlines()
            raise LiteError(_t("lite.service.systemctl_failed", cmd=" ".join(cmd),
                               detail=(detail[-1] if detail else "-")[:200]))
    _say(_t("lite.service.enabled", unit=unit.name))
    claude = shutil.which("claude")
    env_path = _env_file_path(gen.ENV_FILE)
    if claude and env_path is not None and str(Path(claude).parent) not in env_path.split(":"):
        _say(_t("lite.service.path_hint", dir=Path(claude).parent, env=gen.ENV_FILE))
    _say(_t("lite.service.linger"))
    _say(_t("lite.service.stop", unit=unit.name))
    return 0


def _env_file_path(env_file: Path) -> str | None:
    try:
        for ln in env_file.read_text(encoding="utf-8").splitlines():
            if ln.startswith("PATH="):
                return ln[len("PATH="):]
    except OSError:
        return None
    return None


def cmd_up(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="macp up", description=_t("lite.help.up"))
    g = p.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true", help=_t("lite.help.up_once"))
    g.add_argument("--service", action="store_true", help=_t("lite.help.up_service"))
    p.add_argument("-v", "--verbose", action="store_true", help=_t("lite.help.up_verbose"))
    args = p.parse_args(argv)
    vault = _require_vault()
    if args.service:
        return install_service(vault)
    # The usage line is for a subscription: a caller who turned the guard off
    # (USAGE_GUARD_DISABLE=1, e.g. API billing) gets none. `--once` itself turns
    # the guard off below either way — the line only reads, it never holds.
    show_usage = os.environ.get("USAGE_GUARD_DISABLE") != "1"
    if args.once and "USAGE_GUARD_DISABLE" not in os.environ:
        os.environ["USAGE_GUARD_DISABLE"] = "1"
    os.chdir(vault)      # a few engine paths are still cwd-relative (runner, mailbox)
    from .orchestrator.lease import Lease
    lease = Lease(vault / "Worker" / "up.lock", ttl=UP_LEASE_TTL_S)
    if not lease.acquire():
        cur = lease.current()
        _say(_t("lite.up.busy", holder=cur.holder if cur else "?"))
        return 0
    try:
        return (up_once(vault, verbose=args.verbose, show_usage=show_usage) if args.once
                else up_loop(vault))
    finally:
        lease.release()


# --- macp status / dashboard / memory --------------------------------------------


def latest_run_dir(vault: Path, slug: str) -> Path | None:
    runs = vault / "Worker" / "runs"
    if not runs.is_dir():
        return None
    pat = re.compile(RUN_DIR_RE % re.escape(slug))
    found = sorted(p for p in runs.iterdir() if p.is_dir() and pat.match(p.name))
    return found[-1] if found else None


def pr_url(run_dir: Path | None) -> str | None:
    """The PR a run recorded — report.md for the 3-stage lane, quick.md for quick
    (the runner reads report.md only, so a quick run's link lives here alone)."""
    if run_dir is None:
        return None
    for name in ("report.md", "quick.md"):
        p = run_dir / name
        if p.is_file():
            m = PR_URL_RE.search(p.read_text(encoding="utf-8", errors="replace"))
            if m:
                return m.group(0)
    return None


def review_hint(vault: Path, slug: str, repo: str | None) -> str:
    from .orchestrator.stages import is_url_remote
    url = pr_url(latest_run_dir(vault, slug))
    branch = f"worker/{slug}"
    if url:
        return _t("lite.status.review_pr", url=url)
    if repo and not is_url_remote(repo):
        return _t("lite.status.review_local", branch=branch, repo=repo, slug=slug)
    return _t("lite.status.review_branch", branch=branch, slug=slug)


def _clip(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= RESULT_TEXT_CHARS else text[:RESULT_TEXT_CHARS - 1] + "…"


def _meaningful(text: str) -> str:
    """``text`` unless it is a placeholder a stage left ("-", "none", …)."""
    t = _clip(text)
    return "" if t.strip("`").lower() in ("", "-", "none", "n/a", "없음", "해당 없음") else t


def read_run_record(run_dir: Path | None) -> dict:
    """What the run's last artifact says: ``status`` (overall_status), ``summary``
    (report.md's TL;DR line, else the ``- change:`` bullet) and ``notes`` (the
    ``- notes:`` bullet). Empty when the run left no artifact."""
    if run_dir is None:
        return {}
    for name in RESULT_ARTIFACTS:
        p = run_dir / name
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        status = re.search(r"^overall_status:\s*(\w+)", text, re.M)
        tldr = re.search(r"^##\s*TL;DR[^\n]*\n+\s*([^#\n][^\n]*)", text, re.M)
        change = re.search(r"^- change:\s*(.+)$", text, re.M)
        notes = re.search(r"^- notes:\s*(.+)$", text, re.M)
        return {
            "status": status.group(1).lower() if status else "",
            "summary": _meaningful(tldr.group(1) if tldr else change.group(1) if change else ""),
            "notes": _meaningful(notes.group(1) if notes else ""),
        }
    return {}


def task_criteria(vault: Path, slug: str) -> list[str]:
    """The task's ``acceptance_criteria`` — what was written down before the work
    (docs/design/lite-first-run.md §5, the "완료 조건" line)."""
    from .orchestrator import repos
    raw = repos._frontmatter(vault / "Todo" / "items" / f"{slug}.md").get("acceptance_criteria")
    items = raw if isinstance(raw, list) else []
    return [c for c in (_clip(x) for x in items if isinstance(x, (str, int, float))) if c]


def read_checks(run_dir: Path | None) -> str | None:
    """The ``- checks:`` line of ``quick.md`` — what the worker ran on its own
    work. None when the run was not a quick one; "" when it left no such line."""
    p = run_dir / "quick.md" if run_dir is not None else None
    if p is None or not p.is_file():
        return None
    m = re.search(r"^- checks:\s*(.+)$", p.read_text(encoding="utf-8", errors="replace"), re.M)
    return _meaningful(m.group(1)) if m else ""


def _table_cells(line: str) -> list[str]:
    cells = re.split(r"(?<!\\)\|", line.strip().strip("|"))
    return [c.strip().replace("\\|", "|") for c in cells]


def read_verify(run_dir: Path | None) -> dict | None:
    """What ``verify.md`` — the separate verify session — said: ``status``
    (overall_status) and ``rows``, one ``(criterion, verdict, evidence)`` per row
    of its "Acceptance Criteria" table (todo_system/prompts/worker-verify.md).
    None when the run had no verify stage."""
    p = run_dir / "verify.md" if run_dir is not None else None
    if p is None or not p.is_file():
        return None
    text = p.read_text(encoding="utf-8", errors="replace")
    status = re.search(r"^overall_status:\s*(\w+)", text, re.M)
    rows: list[tuple[str, str, str]] = []
    section = re.search(r"^##\s*Acceptance Criteria[^\n]*\n(.*?)(?=^#|\Z)", text, re.M | re.S)
    table = [ln for ln in (section.group(1) if section else "").splitlines()
             if ln.strip().startswith("|")]
    if table:
        head = [c.lower() for c in _table_cells(table[0])]
        col = {name: head.index(name) for name in ("criterion", "status", "evidence")
               if name in head}
        for ln in table[1:]:
            cells = _table_cells(ln)
            if not cells or all(set(c) <= set("-: ") for c in cells):
                continue                       # the |---| separator

            def cell(name: str) -> str:
                i = col.get(name)
                return cells[i] if i is not None and i < len(cells) else ""

            crit = _clip(cell("criterion").strip('"“”'))
            if crit:
                rows.append((crit, cell("status").upper(), _meaningful(cell("evidence"))))
    return {"status": status.group(1).lower() if status else "", "rows": rows}


def run_stats(run_dir: Path | None) -> dict:
    """``stages`` (how many stages finished, from ``stages.json`` ``completed``)
    and, only when every one of them has a usage record, ``seconds`` and
    ``turns``. A missing or partial record leaves them out rather than show a
    zero or an undercount (stages.record_stage_usage writes ``unavailable``
    when it could not read the CLI's transcript)."""
    if run_dir is None:
        return {}
    try:
        data = json.loads((run_dir / "stages.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    done = data.get("completed") if isinstance(data, dict) else None
    if not isinstance(done, list) or not done:
        return {}
    out: dict = {"stages": len(done)}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    recs = [usage.get(s) for s in done]

    def total(key: str) -> int | None:
        vals = [r.get(key) if isinstance(r, dict) else None for r in recs]
        ok = all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in vals)
        return sum(vals) if ok else None

    ms, turns = total("duration_ms"), total("num_turns")
    if ms is not None:
        out["seconds"] = ms / 1000.0
        if turns is not None:
            out["turns"] = turns
    return out


def _verdict_word(verdict: str) -> str:
    key = f"lite.verdict.{verdict.lower()}"
    word = _t(key)
    return verdict if word == key else word


def evidence_lines(vault: Path, slug: str, run_dir: Path | None, kind: str) -> list[str]:
    """The lines docs/design/lite-first-run.md §5 adds to a result block: the
    criteria written before the work, how the work was checked — the worker's
    own ``quick`` checks and the separate verify session's per-criterion table
    in different words — or, when verify held it back, that it did not pass and
    on which criteria; then the run's stage count and, when recorded, its time."""
    lines: list[str] = []
    verify = read_verify(run_dir)
    if kind == "failed":
        if verify is not None and verify["status"] == "fail":
            lines.append(_t("lite.result.verify_failed"))
            held = [r for r in verify["rows"] if r[1] != "PASS"]
            if held:
                lines.append(_t("lite.result.held_on"))
                lines.extend(_verdict_row(r) for r in held)
    elif kind in ("review", "done"):
        criteria = task_criteria(vault, slug)
        if criteria:
            lines.append(_t("lite.result.criteria", n=len(criteria)))
            lines.extend(f"    · {c}" for c in criteria)
        checks = read_checks(run_dir)
        if verify is not None and verify["rows"]:
            lines.append(_t("lite.result.verified"))
            lines.extend(_verdict_row(r) for r in verify["rows"])
        elif checks:
            lines.append(_t("lite.result.self_check", text=checks))
        elif checks is not None:
            lines.append(_t("lite.result.self_check_none"))
    stats = run_stats(run_dir)
    if stats:
        lines.append(_t("lite.result.stages", n=stats["stages"]))
        if "seconds" in stats:
            took = _elapsed(stats["seconds"])
            lines.append(_t("lite.result.time_turns", elapsed=took, turns=stats["turns"])
                         if "turns" in stats else _t("lite.result.time", elapsed=took))
    return lines


def _verdict_row(row: tuple[str, str, str]) -> str:
    crit, verdict, evidence = row
    line = f"    · {_verdict_word(verdict)}: {crit}"
    return f"{line} — {evidence}" if evidence else line


def proposals_left_line(vault: Path, repo_value: str | None) -> str | None:
    """"N proposal(s) not picked yet — macp add <numbers>" for the repository,
    from the vault's proposal file; None when nothing is left."""
    if not repo_value:
        return None
    items, _ = load_proposals(proposals_path(vault, repo_value))
    if not items:
        return None
    return _t("lite.pick.left", n=len(items), numbers=_pick_hint(items))


def usage_line(now: float | None = None) -> str | None:
    """The subscription usage line a ``macp up --once`` result ends with
    (docs/design/lite-first-run.md §5, §6 leaf 5): the 5-hour and weekly
    utilization and the pace line ``macp up`` would stop starting new work at.

    Display only. It reads what the loop's usage guard reads — the cached
    snapshot, refreshed through ``usage_guard.get_snapshot`` (TTL, backoff and
    fetch lock as always) — and evaluates it with ``usage_guard.evaluate``;
    ``check()`` is never called, so ``--once`` keeps its guard off and a
    "blocked" verdict changes nothing about the run that just finished.
    None, without fetching or writing anything, when there is no Claude login
    the guard can read; None too when no snapshot younger than the guard's own
    ``stale_ok_s`` comes back. Never raises."""
    try:
        from . import usage_guard as ug
        if not ug._read_token():
            return None                       # no login: no fetch, no state file
        now = time.time() if now is None else now
        state = ug.get_snapshot(now=now)
        usage = state.get("usage")
        fetched = float(state.get("fetched_at") or 0)
        if not isinstance(usage, dict) or now - fetched > ug._cfg()["stale_ok_s"]:
            return None
        try:
            from . import usage_resets
            resets = usage_resets.pacing_inputs(usage, now)
        except Exception:
            resets = None
        return usage_text(ug.evaluate(usage, now, resets=resets))
    except Exception:
        return None


def usage_text(decision: dict) -> str | None:
    """One line for a usage guard decision (``usage_guard.evaluate``): each
    window's utilization, then either the pace line per window — where
    ``macp up`` would hold new work — or, when a window is already over it,
    until when the loop would hold. None when no window has a number."""
    from . import usage_guard as ug
    windows = [w for w in decision.get("windows") or []
               if w.get("name") in ("session", "weekly") and w.get("utilization") is not None]
    if not windows:
        return None

    def pct(v: float) -> str:
        return f"{float(v):.0f}%"

    now_part = _t("lite.usage.sep").join(
        _t(f"lite.usage.{w['name']}", pct=pct(w["utilization"])) for w in windows)
    if not decision.get("allowed", True):
        until = decision.get("blocked_until")
        when = (dt.datetime.fromtimestamp(float(until)).strftime("%m-%d %H:%M")
                if until is not None else "?")
        return _t("lite.usage.blocked", now=now_part, until=when)
    lines = []
    for w in windows:
        slack = ug.window_slack(w)
        if slack is not None:
            lines.append(_t(f"lite.usage.{w['name']}", pct=pct(float(w["utilization"]) + slack)))
    if not lines:
        return _t("lite.usage.now", now=now_part)
    return _t("lite.usage.line", now=now_part, line=_t("lite.usage.sep").join(lines))


def classify(a, record: dict) -> tuple[str, str]:
    """``(kind, reason)`` for one ledger row, in the words a person reads.

    kind: ``review`` (a result waits for you), ``done``, ``question`` (the worker
    asks you something), ``blocked``, ``failed``, ``running``, ``queued``, or
    the raw state for anything else. A row the closing tick already re-queued
    after a FAIL is ``failed`` (the retry is said separately)."""
    from .orchestrator import assignment as A
    note = _meaningful(getattr(a, "last_note", ""))
    why = record.get("notes") or (record.get("summary") if record.get("status") == "fail"
                                  else "") or note
    if a.state == A.DONE:
        return "done", ""
    if a.state == A.AWAITING_HUMAN:
        question = (getattr(a, "decision", None) or {}).get("question")
        if question:
            return "question", _clip(question)
        if getattr(a, "blocked_on", ""):
            return "blocked", _clip(a.blocked_on)
        if record.get("status") == "fail":
            return "failed", why
        return "review", ""
    if a.state == A.NEEDS_INPUT:
        return "question", note
    if a.state in (A.FAILED, A.REJECTED):
        return "failed", why
    if a.state in (A.ACCEPTED, A.IN_PROGRESS):
        return "running", ""
    if a.state == A.DISPATCHED:
        last = next((h.get("type") for h in reversed(getattr(a, "history", None) or [])
                     if isinstance(h, dict) and h.get("type") in ("RESULT", "FAIL")), None)
        return ("failed", why) if last == "FAIL" else ("queued", "")
    return a.state, note


def state_label(kind: str) -> str:
    key = f"lite.state.{kind}"
    label = _t(key)
    return kind if label == key else label


def branch_changes(repo_dir: Path, branch: str) -> tuple[str, list[str]] | None:
    """``(base, git diff --stat lines)`` for the commits only ``branch`` has.

    The base is the parent of the oldest commit no other branch or remote ref
    reaches, so the repository's default branch name is never assumed. None when
    the branch is missing here or adds no commit."""
    if not (repo_dir / ".git").exists():
        return None
    if _git(repo_dir, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode != 0:
        return None
    r = _git(repo_dir, "rev-list", "--reverse", branch, "--not",
             f"--exclude={branch}", "--branches", f"--exclude=*/{branch}", "--remotes")
    commits = (r.stdout or "").split() if r.returncode == 0 else []
    if not commits:
        return None
    base = (_git(repo_dir, "rev-parse", "-q", "--verify", "--short", f"{commits[0]}^").stdout
            or "").strip()
    if not base:
        return None
    stat = _git(repo_dir, "diff", "--stat=80", base, branch)
    lines = [ln.rstrip() for ln in (stat.stdout or "").splitlines() if ln.strip()]
    return base, lines


def _branch_home(eng: Engine, repo: str | None, branch: str) -> Path | None:
    """Where ``branch`` can be read: the user's repository for a path remote
    (publish_local_branches put it there), else the worker's clone."""
    from .orchestrator import repos
    from .orchestrator.stages import is_url_remote
    if not repo:
        return None
    if not is_url_remote(repo) and _git(Path(repo), "rev-parse", "-q", "--verify",
                                        f"refs/heads/{branch}").returncode == 0:
        return Path(repo)
    clone = repos.local_path(repo)
    return clone if (clone / ".git").exists() else None


def result_block(vault: Path, eng: Engine, a, *, retry: bool = False,
                 with_changes: bool = True, head: str = "lite.result.head") -> list[str]:
    """The lines that tell a person what one task ended as and what to type
    next. Used by ``macp up --once`` (one block per task it sent) and by
    ``macp status`` (one block per task that needs the person)."""
    from .orchestrator.stages import is_url_remote
    slug = a.task_id
    run_dir = latest_run_dir(vault, slug)
    record = read_run_record(run_dir)
    kind, reason = classify(a, record)
    repo = eng.task_repo(slug)
    branch = f"worker/{slug}"
    lines = [_t(head, title=task_title(a), slug=slug),
             _t("lite.result.status", label=state_label(kind))]
    if kind in ("review", "done"):
        url = pr_url(run_dir)
        if url:
            lines.append(_t("lite.result.pr", url=url))
        elif repo and not is_url_remote(repo):
            lines.append(_t("lite.result.branch_local", branch=branch, repo=repo))
        elif repo:
            lines.append(_t("lite.result.branch_remote", branch=branch, repo=repo))
        home = _branch_home(eng, repo, branch) if with_changes else None
        changes = branch_changes(home, branch) if home is not None else None
        if changes is not None and changes[1]:
            files, total = changes[1][:-1], changes[1][-1]
            lines.append(_t("lite.result.changes", summary=total.strip()))
            lines.extend("    " + ln.strip() for ln in files[:RESULT_FILES_MAX])
            if len(files) > RESULT_FILES_MAX:
                lines.append("    " + _t("lite.result.more", n=len(files) - RESULT_FILES_MAX))
        if record.get("summary"):
            lines.append(_t("lite.result.summary", text=record["summary"]))
        lines.extend(evidence_lines(vault, slug, run_dir, kind))
        if kind == "review":
            lines.append(_t("lite.result.next"))
            if url:
                lines.append("    " + _t("lite.result.next_pr", url=url))
            elif repo and not is_url_remote(repo) and changes is not None:
                lines.append(f"    git -C {repo} diff {changes[0]} {branch}")
                lines.append(f"    git -C {repo} merge {branch}")
            elif repo and is_url_remote(repo):
                lines.append(f"    git fetch origin {branch}")
                if changes is not None:
                    lines.append(f"    git diff {changes[0]} FETCH_HEAD")
            lines.append(f"    macp complete {slug}")
        return lines
    evidence = evidence_lines(vault, slug, run_dir, kind)
    # A verify FAIL says so in its own lines (evidence_lines); the runner's note
    # ("verify FAIL — not merged") would only repeat it in the engine's words.
    held_by_verify = kind == "failed" and bool(evidence) \
        and evidence[0] == _t("lite.result.verify_failed") \
        and not (record.get("notes") or record.get("summary"))
    if kind == "question":
        lines.append(_t("lite.result.question", text=reason or "-"))
    elif reason and not held_by_verify:
        lines.append(_t("lite.result.why", text=reason))
    lines.extend(evidence)
    if run_dir is not None:
        lines.append(_t("lite.result.record", path=run_dir))
    if retry:
        lines.append(_t("lite.result.retry", path=vault / "Todo" / "items" / f"{slug}.md"))
    return lines


def print_results(vault: Path, slugs: list[str], after_run: dict, final: dict, *,
                  eng: Engine | None = None, usage: bool = False) -> bool:
    """One result block per task ``macp up --once`` sent. The outcome is read
    from the ledger right after collect (``after_run``): the closing tick
    re-queues a failed task at once, and read after it the failure would look
    like a task still waiting. With ``usage``, one subscription usage line
    (:func:`usage_line`) follows the blocks — once, it is the account's, not a
    task's. True when any of them failed."""
    from .orchestrator.assignment import DISPATCHED
    eng = eng or Engine(vault)
    failed = False
    shown = 0
    for slug in slugs:
        a = after_run.get(slug) or final.get(slug)
        if a is None:
            continue
        now = final.get(slug)
        kind, _ = classify(a, read_run_record(latest_run_dir(vault, slug)))
        failed = failed or kind == "failed"
        retry = kind == "failed" and now is not None and now.state == DISPATCHED
        _say("")
        for line in result_block(vault, eng, a, retry=retry):
            _say(line)
        shown += 1
    tail = [usage_line()] if usage and shown else []
    # proposals not picked yet, once per repository (the list is per repository)
    repos_seen = list(dict.fromkeys(eng.task_repo(s) for s in slugs if s in after_run or s in final))
    tail += [proposals_left_line(vault, r) for r in repos_seen]
    tail = [ln for ln in tail if ln]
    if tail:
        _say("")
        for ln in tail:
            _say(ln)
    return failed


def print_status(vault: Path, *, raw: bool = False) -> None:
    """The ledger in plain words: one line per task, and the full result block
    for a task that waits for the person (review, question, blocked, failed).
    ``raw`` is the engine's own ``orchestrator status`` rows (``--verbose``)."""
    from .orchestrator.assignment import AWAITING_HUMAN, DISPATCHED
    from .orchestrator.orchestrator import status_line
    eng = Engine(vault)
    rows = eng.ledger()
    if not rows:
        _say(_t("lite.status.empty"))
        return
    _say(_t("lite.status.tasks"))
    for a in rows:
        if raw:
            _say("  " + status_line(a).rstrip())
            if a.state == AWAITING_HUMAN:
                _say("    -> " + review_hint(vault, a.task_id, eng.task_repo(a.task_id)))
            continue
        kind, _ = classify(a, read_run_record(latest_run_dir(vault, a.task_id)))
        if kind in ("review", "question", "blocked", "failed"):
            block = result_block(vault, eng, a, head="lite.status.head",
                                 retry=kind == "failed" and a.state == DISPATCHED)
            _say("  " + block[0])
            for line in block[1:]:
                _say("  " + line)
        else:
            _say("  " + _t("lite.status.row", label=state_label(kind),
                           title=task_title(a), slug=a.task_id))


def cmd_status(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="macp status", description=_t("lite.help.status")).parse_args(argv)
    vault = resolve_vault()
    if not is_vault(vault):
        _say(_t("lite.common.no_vault", path=vault))
        return 1
    bind_vault(vault)
    _say(_t("lite.status.vault", path=vault))
    repo = repo_root()
    if repo is not None and _registered(repo):
        _say(_t("lite.status.repo", repo=repo))
    else:
        _say(_t("lite.status.no_repo"))
    if shutil.which("claude") is None:
        _say(_t("lite.common.no_claude"))
    else:
        source = credential_label()
        _say(_t("lite.status.auth", source=source) if source
             else _t("lite.status.auth_none"))
    print_status(vault)
    return 0


def cmd_dashboard(argv: list[str]) -> int:
    _require_vault()
    from . import engine_script
    os.environ["MACP_DASHBOARD_PROG"] = "macp dashboard"   # usage line shows `macp dashboard`
    return engine_script.main(["macp_dashboard.py", *argv])


def cmd_memory(argv: list[str]) -> int:
    from .macp.__main__ import main as project_cli
    return project_cli(["memory", *argv])


COMMANDS = {"init": cmd_init, "add": cmd_add, "up": cmd_up, "status": cmd_status,
            "dashboard": cmd_dashboard, "memory": cmd_memory}


def main(argv: list[str]) -> int:
    """``argv`` starts with one of :data:`todo_system._entry.LITE_VERBS` (``_entry`` checked)."""
    verb, rest = argv[0], argv[1:]
    try:
        return COMMANDS[verb](rest)
    except LiteError as e:
        print(f"macp {verb}: {e}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as e:      # noqa: BLE001 — one readable line, never a raw traceback
        tb = e.__traceback__
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        where = (f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}"
                 if tb is not None else "?")
        print(f"macp {verb}: " + _t("lite.common.unexpected", kind=type(e).__name__,
                                    detail=str(e)[:200], where=where),
              file=sys.stderr, flush=True)
        return 1
