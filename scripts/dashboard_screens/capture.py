#!/usr/bin/env python3
"""Screenshots of the dashboard on synthetic vaults (a dev tool, not engine runtime).

For every case in `cases.py`:

  1. build the synthetic vault in a temp directory,
  2. start `scripts/macp_dashboard.py` on a free loopback port,
  3. capture the page with headless Chromium,
  4. stop the server and delete the temp directory.

    uv run --with playwright python scripts/dashboard_screens/capture.py --out /tmp/dash-screens

`--with playwright` adds the Python package for this one run; it is not an engine
dependency. The browser is a Chromium that is already on the host (see
`find_chromium`); nothing is downloaded.

The server runs with HOME, MACP_HOME and MACP_VAULT_ROOT pointing into the temp
directory and with a stand-in `pgrep` first on PATH, so the page shows only the
synthetic case: no project, account or running worker of the host.

Output, under `<out>/<label>/`:

    index.json                      what was captured, with numbers per shot
    <case>/status.json              the /api/status response of the case
    <case>/<view>-closed.png        the page as it loads (default folds)
    <case>/<view>-open.png          every fold opened
    <case>/<view>-<variant>-tN.png  the same page cut into screen-high tiles
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import cases  # noqa: E402 — the sibling module, importable once HERE is on sys.path

# The lists of /api/status that place a task on the page. One task belongs in
# at most one of them (docs/dashboard-parity.md "One task, one place").
PLACEMENT_LISTS = ("human", "human_later", "attention", "running", "waiting",
                   "queue_upcoming", "queue_blocked")
OTHER_LISTS = ("active", "queue", "projects", "recent", "runs")

VIEWS = {
    "desktop-light": {"width": 1000, "height": 900, "scale": 1, "scheme": "light"},
    "desktop-dark": {"width": 1000, "height": 900, "scale": 1, "scheme": "dark"},
    "mobile-light": {"width": 390, "height": 844, "scale": 2, "scheme": "light", "mobile": True},
    "mobile-dark": {"width": 390, "height": 844, "scale": 2, "scheme": "dark", "mobile": True},
}
# Every case in light on a desktop width; the mobile case at 390 px, light and dark.
DEFAULT_VIEWS = {"mobile": ("mobile-light", "mobile-dark"),
                 "detail": ("mobile-light", "mobile-dark")}
FALLBACK_VIEWS = ("desktop-light",)

# Variables of the caller that would point the server at real host state.
_DROP_ENV_PREFIXES = ("MACP_",)
_DROP_ENV = ("RUNNER_SLOTS_STATE", "USAGE_GUARD_STATE_DIR", "CLAUDE_CONFIG_DIR")

_BROWSER_LAYOUTS = (
    ("chromium_headless_shell-*", "chrome-headless-shell-linux64/chrome-headless-shell"),
    ("chromium_headless_shell-*", "chrome-linux/headless_shell"),
    ("chromium-*", "chrome-linux64/chrome"),
    ("chromium-*", "chrome-linux/chrome"),
    ("chromium-*", "chrome-mac/Chromium.app/Contents/MacOS/Chromium"),
)

_OPEN_ALL_JS = """() => {
  document.querySelectorAll('details').forEach(d => { d.open = true; });
  document.querySelectorAll('.grpkids').forEach(k => { k.hidden = false; });
  document.querySelectorAll('.grphead .gar').forEach(a => { a.textContent = '▾'; });
}"""

# Numbers read off the rendered page: section order and size, folds, rows drawn
# for the same task in two lists, anything wider than the screen, and the text
# with the lowest contrast against its background (WCAG ratio).
_METRICS_JS = """() => {
  const de = document.documentElement, app = document.querySelector('main#app');
  const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const txt = el => (el ? el.textContent : '').replace(/\\s+/g, ' ').trim();
  const sections = [...app.querySelectorAll(':scope > section')].map(s => {
    const r = s.getBoundingClientRect();
    return {id: s.id, hidden: !vis(s), top: Math.round(r.top + window.scrollY),
            height: Math.round(r.height), title: txt(s.querySelector('h2, details > summary'))};
  });
  const folds = [...app.querySelectorAll('details')].map(d => (
    {id: d.id, hidden: d.hidden, open: d.open, title: txt(d.querySelector('summary'))}));
  const where = {};
  for (const row of app.querySelectorAll('[data-open^="task:"]')) {
    const list = row.closest('.list'), id = list ? list.id : '';
    // history and the project overview repeat a task on purpose
    if (!id || ['recent', 'runs', 'projects', 'projects-hold'].includes(id)) continue;
    const slug = row.dataset.open.slice(5);
    (where[slug] = where[slug] || []).push(id);
  }
  const twice = Object.fromEntries(Object.entries(where).filter(([, v]) => v.length > 1));
  const vw = de.clientWidth;
  const wide = [...app.querySelectorAll('*')]
    .filter(el => vis(el) && el.getBoundingClientRect().right > vw + 0.5).slice(0, 12)
    .map(el => ({tag: el.tagName.toLowerCase(), id: el.id, cls: String(el.className || ''),
                 text: txt(el).slice(0, 40)}));

  const cv = document.createElement('canvas'); cv.width = cv.height = 1;
  const cx = cv.getContext('2d', {willReadFrequently: true});
  const rgba = c => {
    let m = /^rgba?\\(([^)]+)\\)$/.exec(c);
    if (m) { const p = m[1].split(/[\\s,\\/]+/).filter(Boolean).map(parseFloat);
             return [p[0], p[1], p[2], p.length > 3 ? p[3] : 1]; }
    m = /^color\\(srgb\\s+([^)]+)\\)$/.exec(c);
    if (m) { const p = m[1].split(/[\\s\\/]+/).filter(Boolean).map(parseFloat);
             return [p[0] * 255, p[1] * 255, p[2] * 255, p.length > 3 ? p[3] : 1]; }
    cx.clearRect(0, 0, 1, 1); cx.fillStyle = '#000'; cx.fillStyle = c; cx.fillRect(0, 0, 1, 1);
    const d = cx.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2], d[3] / 255];
  };
  const over = (top, bot) => [0, 1, 2].map(i => top[i] * top[3] + bot[i] * (1 - top[3])).concat([1]);
  const lum = c => { const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
                     return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2]); };
  const bgOf = el => {
    const stack = [];
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const c = rgba(getComputedStyle(n).backgroundColor);
      if (c[3] > 0) { stack.push(c); if (c[3] >= 0.999) break; }
    }
    let out = [255, 255, 255, 1];
    for (const c of stack.reverse()) out = over(c, out);
    return out;
  };
  const seen = {}, contrast = [];
  const walker = document.createTreeWalker(app, NodeFilter.SHOW_TEXT);
  for (let t = walker.nextNode(); t; t = walker.nextNode()) {
    const el = t.parentElement;
    if (!t.nodeValue.trim() || !el || !vis(el)) continue;
    const cs = getComputedStyle(el), bg = bgOf(el), fg = over(rgba(cs.color), bg);
    const a = lum(fg), b = lum(bg), ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    const name = el.tagName.toLowerCase() + (el.className ? '.' + String(el.className).trim().replace(/\\s+/g, '.') : '');
    const key = name + '|' + cs.color + '|' + bg.map(Math.round).join(',');
    if (seen[key]) continue;
    seen[key] = 1;
    contrast.push({ratio: Math.round(ratio * 100) / 100, el: name, size: cs.fontSize,
                   text: t.nodeValue.trim().slice(0, 24)});
  }
  contrast.sort((x, y) => x.ratio - y.ratio);
  return {scroll_height: de.scrollHeight, scroll_width: de.scrollWidth, client_width: vw,
          sections, folds, drawn_twice: twice, wider_than_screen: wide,
          rows: app.querySelectorAll('.row').length,
          rows_visible: [...app.querySelectorAll('.row')].filter(vis).length,
          buttons_visible: [...app.querySelectorAll('button')].filter(vis).length,
          lowest_contrast: contrast.slice(0, 12)};
}"""


def find_chromium(explicit: str | None = None) -> str | None:
    """A Chromium that is already on this host, or None to let Playwright use the
    build it expects.

    Order: `explicit` (--chromium), $MACP_DASH_CHROMIUM, then the newest build in
    the Playwright cache ($PLAYWRIGHT_BROWSERS_PATH, else ~/.cache/ms-playwright).
    The cache is searched because the Playwright package of the day often expects
    a build one number newer than the one installed; a neighbouring build works."""
    for given in (explicit, os.environ.get("MACP_DASH_CHROMIUM")):
        if given:
            return given
    env_cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    cache = (Path(env_cache).expanduser() if env_cache and env_cache != "0"
             else Path.home() / ".cache" / "ms-playwright")
    found: list[tuple[int, int, str]] = []
    for rank, (folder, binary) in enumerate(_BROWSER_LAYOUTS):
        for d in cache.glob(folder):
            exe = d / binary
            build = d.name.rsplit("-", 1)[-1]
            if exe.is_file() and build.isdigit():
                found.append((int(build), -rank, str(exe)))
    return max(found)[2] if found else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_host_stand_ins(tmp: Path, vault: Path, stage_records: list[str]) -> tuple[Path, Path]:
    """A home directory with one synthetic profile, and a `pgrep` that prints the
    case's running stages. Returns (home, directory to put first on PATH)."""
    home = tmp / "home"
    profile = home / ".macp" / "profiles" / "default"
    profile.mkdir(parents=True)
    (home / ".macp" / "config.toml").write_text('default_profile = "default"\n', encoding="utf-8")
    (profile / "config.toml").write_text(
        f'name = "default"\nvault = "{vault}"\ndaily_run_budget = 40\n'
        'max_parallel_per_repo = 2\nmodel = "auto"\n\n[[account]]\nname = "main"\n'
        f'agent = "claude"\nclaude_config_dir = "{home / ".claude-main"}"\n', encoding="utf-8")
    records = tmp / "stage_records.txt"
    records.write_text("".join(r + "\n" for r in stage_records), encoding="utf-8")
    shim_dir = tmp / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "pgrep"
    shim.write_text(f"#!/bin/sh\n# stand-in: the synthetic case's running stages\ncat '{records}'\n",
                    encoding="utf-8")
    shim.chmod(0o755)
    return home, shim_dir


def start_server(vault: Path, home: Path, shim_dir: Path, port: int, lang: str,
                 log_path: Path) -> subprocess.Popen:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(_DROP_ENV_PREFIXES) and k not in _DROP_ENV}
    env.update(HOME=str(home), MACP_HOME=str(home / ".macp"), MACP_VAULT_ROOT=str(vault),
               MACP_LANGUAGE=lang, PATH=f"{shim_dir}{os.pathsep}{env.get('PATH', '')}")
    log = open(log_path, "w", encoding="utf-8")
    try:
        return subprocess.Popen(
            [sys.executable, str(ENGINE_ROOT / "scripts" / "macp_dashboard.py"),
             "--host", "127.0.0.1", "--port", str(port), "--no-open"],
            cwd=str(vault), env=env, stdout=log, stderr=subprocess.STDOUT)
    finally:
        log.close()


def wait_for_status(proc: subprocess.Popen, port: int, log_path: Path, timeout: float = 30.0) -> dict:
    url = f"http://127.0.0.1:{port}/api/status"
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:   # not up yet
            last = repr(e)
            time.sleep(0.2)
    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1500:]
    raise RuntimeError(f"dashboard did not answer on port {port} ({last}); server log:\n{tail}")


def stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def status_summary(status: dict) -> dict:
    """Counts per list, and every task that sits in more than one placement list."""
    lists = {key: [r.get("slug") or r.get("task") for r in (status.get(key) or [])]
             for key in PLACEMENT_LISTS + OTHER_LISTS}
    where: dict[str, list[str]] = {}
    for key in PLACEMENT_LISTS:
        for slug in lists[key]:
            where.setdefault(slug, []).append(key)
    return {"worker_state": status.get("worker_state"),
            "worker_state_detail": status.get("worker_state_detail"),
            "counts": {k: len(v) for k, v in lists.items()},
            "urgent": sum(1 for r in status.get("human") or [] if r.get("urgent")),
            "lists": {k: lists[k] for k in PLACEMENT_LISTS},
            "in_two_lists": {s: w for s, w in sorted(where.items()) if len(w) > 1}}


def _shoot(page, out_dir: Path, name: str, view: dict) -> dict:
    metrics = page.evaluate(_METRICS_JS)
    page.screenshot(path=str(out_dir / f"{name}.png"), full_page=True)
    tiles = []
    total = int(metrics["scroll_height"])
    count = math.ceil(total / view["height"])
    if count > 1:
        for i in range(count):
            top = i * view["height"]
            tile = f"{name}-t{i + 1}.png"
            page.screenshot(path=str(out_dir / tile), full_page=True,
                            clip={"x": 0, "y": top, "width": view["width"],
                                  "height": min(view["height"], total - top)})
            tiles.append(tile)
    metrics.update(file=f"{name}.png", tiles=tiles,
                   overflows_sideways=metrics["scroll_width"] > metrics["client_width"])
    return metrics


# The detail panel is a fixed layer that scrolls by itself: lay it out as the page
# so a full-page shot holds all of it.
_DETAIL_FLAT_CSS = "body{overflow:visible!important}body>:not(#dv){display:none!important}" \
                   "#dv{position:static!important;overflow:visible!important}"


def capture_details(page, out_dir: Path, view_name: str, refs: tuple[str, ...],
                    vault: Path) -> list[str]:
    """Open each detail screen the way a tap does; one PNG each, folds as loaded."""
    page.add_style_tag(content=_DETAIL_FLAT_CSS)
    files = []
    for i, ref in enumerate(refs, 1):
        kind, _, ident = ref.partition(":")
        if kind == "run":
            ident = max(p.name for p in (vault / "Worker" / "runs").glob(f"*-{ident}"))
        page.evaluate("ref => openDetail(ref)", f"{kind}:{ident}")
        page.wait_for_function(
            "() => document.querySelector('#dv .dtitle')", timeout=20000)
        page.wait_for_timeout(150)
        name = f"{view_name}-detail-{i}-{kind}.png"
        page.screenshot(path=str(out_dir / name), full_page=True)
        wide = page.evaluate("() => document.documentElement.scrollWidth > innerWidth")
        files.append(name + ("  SIDEWAYS OVERFLOW" if wide else ""))
    return files


def capture_views(browser, url: str, out_dir: Path, views: tuple[str, ...],
                  refs: tuple[str, ...] = (), vault: Path | None = None) -> list[dict]:
    shots = []
    for view_name in views:
        view = VIEWS[view_name]
        mobile = bool(view.get("mobile"))
        ctx = browser.new_context(
            viewport={"width": view["width"], "height": view["height"]},
            device_scale_factor=view["scale"], color_scheme=view["scheme"],
            is_mobile=mobile, has_touch=mobile, locale="ko-KR")
        try:
            page = ctx.new_page()
            page.goto(url, wait_until="load")
            # update() writes the "last update" line at the end of the first render
            page.wait_for_function(
                "() => (document.getElementById('upd') || {}).textContent", timeout=20000)
            page.wait_for_timeout(400)
            # No later poll may redraw the lists between the two variants.
            page.route("**/api/status*", lambda route: route.abort())
            page.wait_for_timeout(200)
            for variant in ("closed", "open"):
                if variant == "open":
                    page.evaluate(_OPEN_ALL_JS)
                    page.wait_for_timeout(200)
                shot = _shoot(page, out_dir, f"{view_name}-{variant}", view)
                shot.update(view=view_name, variant=variant)
                shots.append(shot)
            if refs and vault is not None:
                shots[-1]["details"] = capture_details(page, out_dir, view_name, refs, vault)
        finally:
            ctx.close()
    return shots


def capture_case(browser, name: str, out_root: Path, views: tuple[str, ...], lang: str,
                 keep: bool) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix=f"macp-dash-{name}-"))
    out_dir = out_root / name
    out_dir.mkdir(parents=True, exist_ok=True)
    proc = None
    try:
        info = cases.build(name, tmp / "vault")
        vault = Path(info["vault"])
        home, shim_dir = _write_host_stand_ins(tmp, vault, info["stage_records"])
        port = _free_port()
        log_path = tmp / "server.log"
        proc = start_server(vault, home, shim_dir, port, lang, log_path)
        status = wait_for_status(proc, port, log_path)
        (out_dir / "status.json").write_text(
            json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
        shots = capture_views(browser, f"http://127.0.0.1:{port}/", out_dir, views,
                              cases.DETAIL_REFS.get(name, ()), vault)
        return {"case": name, "description": info["description"],
                "status": status_summary(status), "shots": shots}
    finally:
        if proc is not None:
            stop_server(proc)
        if keep:
            print(f"  kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def _engine_head() -> str:
    try:
        head = subprocess.run(["git", "-C", str(ENGINE_ROOT), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(ENGINE_ROOT), "status", "--porcelain",
                                "--", "scripts/macp_dashboard.py", "todo_system/i18n.py"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return head + ("+local changes" if dirty else "")
    except Exception:
        return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, type=Path, help="files go to <out>/<label>/<case>/")
    ap.add_argument("--label", default="shots", help="sub-directory name, e.g. before / after")
    ap.add_argument("--cases", default="", help=f"comma list; default all: {', '.join(cases.CASES)}")
    ap.add_argument("--views", default="",
                    help=f"comma list or 'all' ({', '.join(VIEWS)}); default: desktop-light, "
                         "and the mobile case in mobile-light + mobile-dark")
    ap.add_argument("--chromium", default=None, help="path of a Chromium binary to use")
    ap.add_argument("--lang", default="ko", choices=("ko", "en"), help="page language")
    ap.add_argument("--keep-vaults", action="store_true", help="leave the temp vaults in place")
    args = ap.parse_args(argv)

    names = [c.strip() for c in args.cases.split(",") if c.strip()] or list(cases.CASES)
    unknown = [c for c in names if c not in cases.CASES]
    if unknown:
        ap.error(f"unknown case(s): {', '.join(unknown)}")
    forced: tuple[str, ...] = ()
    if args.views.strip():
        forced = tuple(VIEWS) if args.views.strip() == "all" else tuple(
            v.strip() for v in args.views.split(",") if v.strip())
        bad = [v for v in forced if v not in VIEWS]
        if bad:
            ap.error(f"unknown view(s): {', '.join(bad)}")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("capture.py needs the playwright package for this run:\n"
              "  uv run --with playwright python scripts/dashboard_screens/capture.py --out <dir>",
              file=sys.stderr)
        return 2

    out_root = args.out.expanduser().resolve() / args.label
    out_root.mkdir(parents=True, exist_ok=True)
    exe = find_chromium(args.chromium)
    captures = []
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, **({"executable_path": exe} if exe else {}))
        except Exception as e:
            print(f"could not start Chromium ({exe or 'the build Playwright expects'}): {e}\n"
                  "Point --chromium or $MACP_DASH_CHROMIUM at a Chromium binary, or set "
                  "$PLAYWRIGHT_BROWSERS_PATH to a Playwright browser cache.", file=sys.stderr)
            return 3
        try:
            for name in names:
                views = forced or DEFAULT_VIEWS.get(name, FALLBACK_VIEWS)
                print(f"{name}: {', '.join(views)}")
                got = capture_case(browser, name, out_root, views, args.lang, args.keep_vaults)
                captures.append(got)
                twice = got["status"]["in_two_lists"]
                for shot in got["shots"]:
                    print(f"  {shot['file']}  {shot['client_width']}x{shot['scroll_height']}"
                          f"  tiles={len(shot['tiles'])}"
                          f"{'  SIDEWAYS OVERFLOW' if shot['overflows_sideways'] else ''}")
                    for f in shot.get("details", ()):
                        print(f"  {f}")
                print(f"  tasks in two lists: {len(twice)}")
        finally:
            browser.close()
    index = {"label": args.label, "language": args.lang, "engine": _engine_head(),
             "generated": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
             "chromium": Path(exe).parent.parent.name if exe else "playwright default",
             "captures": captures}
    (out_root / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {out_root / 'index.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
