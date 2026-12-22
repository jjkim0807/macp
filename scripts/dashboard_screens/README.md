# Dashboard screenshots on synthetic vaults

A dev tool for looking at the web dashboard (`scripts/macp_dashboard.py`) the way a
person sees it, case by case. It is not part of the engine runtime and adds no
dependency to it.

```bash
# from the engine checkout
uv run --with playwright python scripts/dashboard_screens/capture.py --out /tmp/dash-screens --label before
# … change the dashboard …
uv run --with playwright python scripts/dashboard_screens/capture.py --out /tmp/dash-screens --label after
```

For every case, `capture.py`:

1. builds a synthetic vault in a temp directory (`cases.py`: task files, ledger rows,
   run directories, registry, state files, then the engine's own `cli import-md`),
2. starts the dashboard on a free loopback port with `HOME`, `MACP_HOME` and
   `MACP_VAULT_ROOT` inside the temp directory and a stand-in `pgrep` first on
   `PATH`, so the page shows the case and nothing of the host,
3. opens the page in headless Chromium and saves full-page PNGs (folds as loaded,
   and every fold opened) plus screen-high tiles,
4. stops the server and deletes the temp directory (`--keep-vaults` keeps it).

## Cases

| case | what it shows |
|---|---|
| `empty` | a vault that was just created: no tasks, no runs |
| `usual` | an ordinary day: 1 decision, 2 urgent to-dos, 2 running, 5 in the queue |
| `decisions` | six decision cards, a parked run's question and a PR waiting for review |
| `blocked-mix` | prerequisite chains of both owners, a hand-blocked task, start dates ahead, a parked chain |
| `failed-parked` | failed runs (retrying, usage limit, taken over by hand) and tasks waiting for a person |
| `mobile` | the ordinary day plus long titles and options, at 390 px, light and dark |
| `detail` | the detail screens of `cases.DETAIL_REFS`: a card with reports to read, a report, a finished task, its run, a task without a summary and a person's task that waits for a worker's |

Every name, title and URL in `cases.py` is made up (`example.*` repositories).

## Output

Under `<out>/<label>/`:

- `index.json`: per case, the counts of every `/api/status` list, the tasks that sit
  in more than one placement list (`in_two_lists`), and per screenshot the section
  order and heights, rows drawn twice (`drawn_twice`), anything wider than the
  screen and the lowest text contrast ratios (WCAG).
- `<case>/status.json`: the `/api/status` response of the case.
- `<case>/<view>-detail-<n>-<kind>.png`: the detail screens (the `detail` case).
- `<case>/<view>-closed.png`, `<case>/<view>-open.png` and `-tN.png` tiles.

Views: `desktop-light` (1000 px) for every case, `mobile-light` and `mobile-dark`
(390 px) for the `mobile` case. `--views all` takes every view of every case,
`--cases usual,mobile` picks cases.

## Chromium

Nothing is downloaded. `find_chromium()` uses `--chromium`, then
`$MACP_DASH_CHROMIUM`, then the newest build in the Playwright cache
(`$PLAYWRIGHT_BROWSERS_PATH`, else `~/.cache/ms-playwright`). If none starts, the
script says so and exits 3.

## Tests

`todo_system/tests/test_macp_dashboard_one_place.py` builds the same cases and
checks the `/api/status` invariant "one task, one place" on each of them (see
`docs/dashboard-parity.md`, "Page layout").
