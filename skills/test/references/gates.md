# Gate Reference

> Per-gate decision rules for /test. Skip rules, detection logic, pass conditions, artifact formats.

---

## Common contract

Every gate script:

1. Accepts `--project-root` and `--evidence-dir`.
2. Reads `{evidence_dir}/plan.json` and any gate-specific sealed contract. Most
   gates use project classification; security reconstructs repo-wide scope.
3. Writes `{evidence_dir}/{gate}/report.json` conforming to the schema in [scripts/common.py](../scripts/common.py).
4. Captures stdout/stderr to `{gate}/stdout.log` and `{gate}/stderr.log`.
5. Exits 0 on pass/skip and 1 on fail/error.

The gate-result schema:

```json
{
  "gate": "static",
  "status": "pass | fail | skip | error",
  "start_time": "ISO 8601",
  "end_time": "ISO 8601",
  "duration_s": 12.345,
  "summary": "human-readable one-liner",
  "artifacts": ["paths..."],
  "failures": [
    {"name": "...", "detail": "...", "location": "file:line:col", "signature": "...", "artifact": "..."}
  ],
  "tools": [
    {"name": "ruff", "status": "pass", "summary": "0 issues"}
  ],
  "skip_reason": "...",
  "extra": {...}
}
```

For every auto-fix transition, the fixer edits production code inside
`project_root` only. A plan-owned run may narrow that scope with a sealed
allowlist. Tests, fixtures, mocks, snapshots, generated scanners, gate scripts,
receipts, and verification configuration are never fixer territory. No fixer
may add any suppression, including a targeted suppression, exclusion, ignore,
skip/xfail, threshold increase, or evidence filter.

---

## Static gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` | yes | no code to typecheck |
| `change_class == "no-diff"` | yes | no changes detected |
| Otherwise | no | run |

### Detection logic

**Python:**
- Prefer `pyright` if on PATH.
- Fall back to `mypy` if `pyright` missing.
- Run `ruff` if on PATH (lint, in addition to typecheck).

**JS/TS:**
- Run `npx tsc --noEmit` if `tsconfig.json` exists at project root.
- Run `npx eslint` if any of `eslint.config.{js,mjs}` or `.eslintrc*` exists.
- For changed plain JavaScript with neither configured checker, run
  exit-bound `node --check` on every changed file.

### Scoping

Scope to changed files first; fall back to the whole project when the tool can't accept file lists cleanly (e.g. `tsc` reads from `tsconfig.json`).

### Pass condition

- All tools that actually ran exited 0 AND reported no errors.
- Every changed Python/JavaScript language must have at least one successful
  current checker. A missing, crashed, timed-out, or malformed required checker
  is an infrastructure `error`; one language cannot hide behind another.
- A gate skips only when classification makes it genuinely non-applicable or
  no supported changed language exists.

### Failure format

```json
{
  "name": "pyright::type-error",
  "detail": "Argument missing for parameter 'foo'",
  "location": "api.py:1234:5",
  "rule_code": "pyright-type-error",
  "signature": "static:pyright:api.py:1230-1234:pyright-type-error"
}
```

### Auto-fix behavior

- **Signature strategy:** `f"static:{tool}:{file}:{line_bucket}:{rule_code}"`. Line numbers are bucketed into 5-line bands so a 1-2 line shift after an edit doesn't reset the breaker count.
- **Circuit breaker:** a signature in the current failed result trips on its
  third distinct executed `static` attempt in this run. Duplicate records in
  one attempt count once. The controller immediately exits 1, runs no later
  gate, and writes no new fix-request.
- **What sub-agent edits:** production code only. The fix prompt prohibits suppression comments (`# type: ignore`, `@ts-ignore`, `# noqa`) and lowering strictness configs (`tsconfig.strict`, ruff rule selection).
- **Common fix patterns:** add a missing import; narrow a too-wide type annotation; handle the `None` case the type system caught; correct a typo in a symbol name.

---

## Unit gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` | yes | no code to test |
| `change_class == "config-only"` | yes | config-only changes |
| `change_class == "no-diff"` | yes | no changes detected |
| Otherwise | no | run |

### Detection logic

**Python:**
- Identifies test files via `tests/test_*.py`, `tests/*_test.py`, `test/test_*.py`.
- **Excludes files that import `playwright`** — those go to the Playwright gate.
- If `pytest.ini`, `pyproject.toml [tool.pytest.ini_options]`, or `setup.cfg [tool:pytest]` exists → run `pytest --json-report`.
- Else fall back to raw-script: `python tests/test_X.py` per file.

**JS:**
- Reads `package.json` deps.
- If `vitest` present → `npx vitest run --reporter=json`.
- Else if `jest` present → `npx jest --json`.
- If no runnable JS unit-test files are present, the JS branch is not
  applicable. If runnable JS unit tests are present but no supported runner is
  configured, the gate returns an infrastructure `error`.

### Pass condition

Every detected language/test stack must produce a fresh, coherent current
receipt with no failed assertions. One passing stack cannot hide a detected
stack with a missing or malformed runner. A legitimate skip means no runnable
unit suite exists (or the classifier made the gate non-applicable), not that a
detected suite was silently omitted.

### Coverage

If `pytest-cov` or `@vitest/coverage-v8` is present, coverage output may be
captured to `{evidence_dir}/unit/coverage/`. The current unit gate does not
enforce a generic coverage threshold.

### Raw-script note

Some projects' existing Python tests are NOT pytest — they're plain `__main__` scripts using `playwright.sync_api`. Those are routed to the Playwright gate. Plain Python unit tests (no playwright import) run via raw-script if there's no pytest config.

### Auto-fix behavior

- **Signature strategy:** `f"unit:{framework}:{test_file}::{test_name}:{error_class}"`. Parametrize brackets (`[case-1]`) are stripped so different params of the same test collapse to one signature.
- **Circuit breaker:** a signature in the current failed result trips on its
  third distinct executed `unit` attempt in this run. Duplicate records in one
  attempt count once. The controller immediately exits 1, runs no later gate,
  and writes no new fix-request.
- **What sub-agent edits:** production code (the thing the assertion is
  testing). It never edits test files. A genuinely wrong/outdated test requires
  terminal cleanup and a fresh independent Test-Smith/review/seal run. The fix
  prompt prohibits `@pytest.mark.skip`, `pytest.skip()`, `xfail`, `test.skip`,
  `it.skip`, `xdescribe`, and assertion weakening (`assertEqual` →
  `assertTrue`).
- **Common fix patterns:** correct an off-by-one; fix a returned type that no
  longer matches the assertion; repair production-side database initialization;
  restore behavior the change accidentally regressed. Sealed fixtures and
  mocks are never fixer territory.

---

## Security gate

### Scope and skip rules

When Git is available, `run_security.py` reconstructs the complete repo-wide
baseline-to-HEAD, staged, unstaged, and exact untracked-file set. It scans added
lines from every risk path, even when `--project-root` selects one app. A Git
scope/read error is a gate `error`; it never silently narrows the scan. With no
Git repository it uses the classifier's explicit project file list. No added
text to scan is the only ordinary skip.

### Pass condition

The structured receipt must prove a complete risk-file disposition and positive
file coverage when applicable. Secret signatures and hard injection patterns
are blocking failures; lower-confidence behavioral matches remain explicit
advisories. A pass requires zero hard findings and an exact bound scope hash.

### Auto-fix behavior

- The generic security fixer may edit production code inside `project_root`.
  A plan-owned run's stricter sealed production allowlist takes precedence.
- It may not edit tests, suppressions, scanner rules, configs, thresholds, or
  evidence.
- A signature in the current failed result trips on its third distinct executed
  security attempt in this run. Duplicate records in one attempt count once.
  The controller immediately exits 1, runs no later gate, and writes no new
  fix-request.

---

## Playwright gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` | yes | no UI to verify |
| `change_class == "no-diff"` | yes | no changes detected |
| Neither frontend nor schema files changed | yes | backend-only change, no UI surface affected |
| No `tests/` directory exists | yes | no Playwright tests to run |
| Otherwise | no | run |

### Detection logic

In order:

1. **JS Playwright** — when non-visual JS specs are discovered, run them explicitly with `npx playwright test --reporter=json --trace=retain-on-failure`; screenshot/video retention remains project-config-owned because those are not valid current CLI flags.
2. **pytest-playwright** — if `conftest.py` mentions playwright OR `pytest-playwright` is in `requirements.txt`/`pyproject.toml`, run `pytest --json-report --tracing=retain-on-failure --screenshot=only-on-failure --video=retain-on-failure`.
3. **Raw-script Python** — for each `tests/test_*.py` / `tests/iterate_*.py` / `tests/snap_*.py` / `tests/*_test.py` that imports `playwright`, run `python tests/X.py`. Exit 0 = pass.

A project may have BOTH a JS Playwright suite and Python Playwright scripts — both run, both contribute to the verdict.

### Server precondition

The gate does NOT auto-start servers. It resolves `BASE_URL` from:

1. Env var `BASE_URL`.
2. `baseURL: "..."` inside `playwright.config.*`.
3. `BASE_URL = "..."` constant inside the discovered test files.

An explicitly present but empty `BASE_URL` disables fallback. Every resolved
target must be a canonical loopback HTTP(S) URL with no credentials,
backslashes, or parser-differential authority, and its redirect/final origin
must remain loopback. Invalid targets are rejected before probing. If a valid
URL is unreachable, the raw finding uses `rule_code: "server-not-running"`
and normalizes to the canonical signature
`playwright:server-check:::server-precondition:servernotrunning`. If no URL is
resolvable, the gate proceeds without a precondition probe and may fail with
the test runner's own diagnostic.

The controller blanks `BASE_URL` for every gate, so a web app's browser tests must start their own server.

### Pass condition

- All runners exited 0 with no failed specs.
- The server precondition passed (or was skipped because no URL was resolvable).

### Failure format

```json
{
  "name": "tests/iterate_refresh_button.py",
  "detail": "exit code 1 — see playwright/stdout.log",
  "location": "tests/iterate_refresh_button.py",
  "artifact": "screenshots/refresh-iter/02_with_stale_call.png",
  "rule_code": "raw-playwright-failure",
  "signature": "playwright:raw-script:tests/iterate_refresh_button.py:::other"
}
```

### Raw-script trace limitation

The raw-script pattern doesn't auto-instrument trace recording. Only the
screenshots the scripts themselves write to `tests/screenshots/` are copied
into `{evidence_dir}/playwright/screenshots/`; do not claim a trace exists for
that runner.

### Auto-fix behavior

- **Signature strategy:** `f"playwright:{runner}:{spec_file}::{test_name}:{error_kind}"` where `error_kind ∈ {timeout, expectfailed, locatorerror, networkerror, servernotrunning, assertionerror, other}`. The error kind is classified from the failure detail via regex; the runner is one of `playwright-test`, `pytest-playwright`, `raw-script`, or `server-check`.
- **Circuit breaker:** a signature in the current failed result trips on its
  third distinct executed `playwright` attempt in this run. Duplicate records
  in one attempt count once. The controller immediately exits 1, runs no later
  gate, and writes no new fix-request.
- **Server precondition is NOT auto-fixed.** If the signature ends with
  `:servernotrunning`, the fixer stops and asks for the server precondition
  instead of editing code. If that signature is still in the current failed
  result on its third distinct executed attempt, with duplicate records in one
  attempt counted once, the controller exits 1 immediately without a later
  gate or new fix-request.
- **What sub-agent edits:** production code only. The fix prompt mandates
  reading a failure screenshot when the receipt supplies one and otherwise
  using structured detail/location. It prohibits raising timeouts, adding
  `page.wait_for_timeout`, and modifying tests.
- **Common fix patterns:** repair the production DOM/accessibility contract a
  sealed locator exercises; restore a removed element; correct production
  loading/error-state behavior so the existing observable wait condition can
  complete. Never edit a sealed test-side fixture or mock.

---

## Mutation gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` | yes | no code to mutate |
| `change_class == "config-only"` | yes | no source files |
| `change_class == "no-diff"` | yes | no changes detected |
| No backend / frontend / script files changed | yes | nothing to mutate |
| Unit gate didn't pass or skip | yes | "mutation only runs after unit passes" — unit failures mean mutation results are meaningless |
| Quick level (the contract has no mutation stage) | yes | "this level doesn't require mutation" |
| Medium and up, mutation stage planned (`enforced_now: false`), and the project has no engine of its own | yes | "the project has no mutation tool of its own": only mutmut in `<project>/.venv/bin` or Stryker in `<project>/node_modules/.bin` switches it on; a global install never does |
| Required language engine missing while mutation is enforced | no | infrastructure error; one language cannot hide behind another engine |

### Detection logic

- **Python branch:** when the contract enforces mutation (or the project opted in with its own mutmut, which is then the one that runs) and changed production `.py` files exist, modern mutmut 3.x runs in a disposable project copy that leaves out `.git`, `.venv` and `node_modules`. A controlled `setup.cfg` names the changed files' top-level roots as `source_paths`, so their packages import whole, and the exact changed files as `only_mutate`, plus the non-browser unit selection; the owner project and stale mutmut state are never reused.
- **JS/TS branch:** runs when the sealed mutation stage has
  `enforced_now: true` (or the project opted in with Stryker in its
  `node_modules`), relevant `.ts/.tsx/.js/.jsx` production files changed,
  `package.json` exists, and Stryker is callable via `npx`. It uses incremental
  mode plus the exact changed-file mutate scope. The JSON report moves from
  where the project's Stryker config puts it (`jsonReporter.fileName`), or
  Stryker's default `reports/mutation/mutation.json`, into the evidence; the
  incremental file is written there too, and report folders the run created
  are removed, so the run adds nothing to the tested tree. Ambient Stryker installation never activates a planned mutation stage.
- **Opted in:** a run the project switched on with its own engine is held to the
  level's threshold and fails the same way as an enforced one. Only the engine
  for a language the project installed runs; the other is reported unavailable.

### Pass condition

The current run's `level-contract.json` supplies the exact break threshold
(medium 60, heavy 70, extreme 80; quick does not require mutation). Runner
receipts must echo that value and its contract source. Owner-shell
`MUTATION_BREAK` / `MUTATION_LOW` / `MUTATION_HIGH` values are sealed and cannot
weaken the run. A complete current engine receipt with `mutationScore >=` the
contract threshold passes; survivors remain explicit findings, while tool
errors/timeouts/incomplete engines remain blocking.

### Auto-fix behavior

- **Signature strategy:** `f"mutation:{language}:{file}:{line_bucket}:{mutator}"`. Line numbers bucketed into 5-line bands; mutator name (e.g. `ConditionalExpression`) lowercased.
- **Failure transition:** a mutation-gate failure terminates the current sealed authoring run and requires a fresh independent Test-Smith/reviewer/reseal cycle. An ordinary production fixer may not edit the sealed tests, and the controller never opens an impossible fixer loop that asks it to do so.
- **Threshold safety:** lowering thresholds or converting incomplete/error outcomes into skips is forbidden.

---

## Visual gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` | yes | no UI changed |
| `change_class == "backend-only"` | yes | no UI surface affected |
| `change_class == "no-diff"` | yes | no changes |
| `tests/visual/` doesn't exist | yes | opt-in: create a spec to enable |
| Playwright (JS or Python) not installed | yes | install hint emitted |

### Anti-flake pre-check

Before any test runs, `run_visual.py` scans `tests/visual/**/*.spec.{ts,js}` and `tests/visual/**/test_*.py` for the anti-flake fixture import. Specs without the fixture cause the gate to fail with `rule_code=missing-fixture` — pixel-stable screenshots require the fixture's viewport pin, animation kill, font wait, and caret hide.

The fixture lives at (copy it into the project's `tests/visual/`):
- `<skill dir>/templates/playwright-visual-fixture.ts` (JS/TS)
- `<skill dir>/templates/playwright-visual-fixture.py` (Python — call `stabilize(page)` before the first goto)

### Detection logic

- **JS/TS:** `npx playwright test tests/visual/ --update-snapshots=missing --reporter=json`.
  Runner-created baselines are archived as candidate actuals and removed from
  the source tree before returning an approval-required result.
- **Python:** pytest-playwright with `--update-snapshots-missing`. Falls back to `python -m pytest` if `pytest` isn't on PATH.

### Archived artifact shape

Each runner-side `extra.diffs[]` record has `baseline_path`, `actual_path`, and
`diff_path`, with a matching SHA-256 field for every present path. The baseline
and diff fields are nullable; `actual_path` and `actual_sha256` are required for
an approvable candidate. A generated/missing-baseline candidate archives only
the generated actual, so its baseline/diff paths and hashes are null. The bound
`human-review.json` projects these names to `baseline`, `actual`, and `diff`
with the same nullable/hash semantics.

### Pass condition

- All `toHaveScreenshot` / `to_have_screenshot` assertions match within the configured `maxDiffPixels` / threshold.
- A missing/generated baseline never counts as an automatic pass. It requires
  the bound human-review exit-4 flow and a successful all-requested-gate
  confirmation after approval.

### Auto-fix behavior — **fix-once-then-confirm**

This is the only gate with non-standard fix mode. Why: visual diffs are ambiguous (real regression vs intended change), and the deep research surfaced the visual gate as the #1 cheat vector (agents shrinking fonts, masking regions, raising thresholds).

Behavior:

1. **Ordinary first diff fails** → controller writes a regular
   `fix-request.json`, exits 3. A generated/missing baseline already has
   approvable pixels and enters bound human review immediately.
2. **An archived diff persists after the allowed fix** → controller writes
   `human-review.json` and exits 4. A failure without an image artifact remains
   an ordinary failure, never an approval request.
3. On exit 4, render each receipt `diff` when present, otherwise its `actual`,
   and ask `human-review.json.question` verbatim.
4. **User accepts** → execute the exact `human-review.json.options.accept`
   string (or the active plan's stricter guarded block). Receipt-bound
   screenshots are atomically promoted and every requested gate runs in a
   fresh confirmation sweep. Never reconstruct a shorter command.
5. **User rejects** → execute the exact
   `human-review.json.options.reject_and_fix` string (or the active plan's
   stricter guarded block). A fresh `fix-request.json` is written and exit 3
   routes to a regular production fixer. Never reconstruct a shorter command.

For an ordinary no-approval visual failure, a signature in the current failed
result trips on its third distinct executed visual attempt in this run.
Duplicate records in one attempt count once. The controller immediately exits
1, runs no later gate, and writes no new fix-request. An approvable candidate
enters the bound human-review transition before that ordinary breaker path.

### Signature strategy

`f"visual:{spec_file}::{test_name}:{baseline_name}"` — the baseline filename is the discriminator. Different baselines on the same test = different signatures, so a single test asserting against 4 screenshots can fix one without resetting the breaker for the others.

---

## A11y gate

### Skip rules

| Condition | Skip? | Reason |
|---|---|---|
| `change_class == "docs-only"` / `backend-only` / `no-diff` | yes | no UI surface |
| `tests/_test-routes.txt` doesn't exist | yes | opt-in: create the file to enable |
| `@axe-core/playwright` (JS) AND `axe-playwright-python` both missing | yes | install hint emitted |
| Playwright (JS or Python) not installed | yes | install hint emitted |
| No `BASE_URL` (always so under the controller) and no server the tests start themselves | yes | "no server the tests start themselves", naming what to add |
| JS: `@playwright/test` isn't in the project's `node_modules` | yes | the generated config imports the project's own |
| JS: the webServer has no loopback `baseURL` or `url`, or something already listens there | yes | the gate only scans a server its tests start |
| JS: the webServer is undefined when the tests run (`cond ? {...} : undefined`) | yes | the generated config leaves a marker and stops before scanning |
| Python: no `live_server` fixture or yielding `base_url` fixture in `tests/conftest.py` or the root conftest | yes | a deeper conftest (`tests/e2e/`) isn't visible to the scanner; a `base_url` that returns a fixed address means a server started by hand |
| Python: a fixed loopback address in the fixture's source is already listening | yes | the gate only scans a server its tests start |
| Python: the fixture's address isn't loopback | yes | the scanner reports it and never visits it |

### Where the scanner points

The controller seals `BASE_URL` empty, so the scanner uses the server the
project's own tests start, the same one the playwright gate drives:

- **JS, `webServer` mode.** `playwright.config` has a `webServer` and a loopback
  `baseURL` (or webServer `url`) with no path, read with comments stripped
  (`npm init playwright` writes both commented out). A socket check first proves
  nothing is listening there, so whatever answers is the server Playwright
  starts. The gate's temporary config imports the project's, keeps its
  `webServer` (run from the project's folder) and `use`, and points `baseURL`
  at that address. When the webServer turns out undefined at runtime, the
  config writes `a11y/no-webserver` and stops, and the gate reports a skip.
- **Python, fixture mode.** `tests/conftest.py` or the project's root conftest
  defines a `live_server` fixture (what the Test-Smith scaffolds) or a
  `base_url` fixture that yields (pytest-playwright's name). Those are the only
  conftests pytest shows `tests/_a11y-scanner.py`. A fixed loopback address in
  the fixture's source must not already be listening. pytest runs the
  scanner's `test_a11y_scan(request)`, which asks for the fixture named in
  `SCANNER_FIXTURE`, writes the address to `a11y/base-url.txt`, and scans only
  if it's loopback; otherwise the gate skips. That run uses `-o addopts=`,
  `-p no:warnings` and `-p no:cacheprovider`, so the project's coverage floor
  or warning filters can't fail a clean scan, and the scan's output file, not
  pytest's exit code, decides the result. The runner rebuilds the route
  contract on the reported address after the run.
- On a timeout the scanner's whole process tree is killed, Playwright's
  detached webServer and a fixture's app included.
- A `BASE_URL` given to a direct runner call (outside the controller) is used
  as before, and the scanner runs as a plain script.

### Detection logic

Copies the Python template to `tests/_a11y-scanner.py` or the TypeScript
template to temporary `tests/_a11y-scanner.spec.ts`, runs it, then restores or
removes the generated file. The bundled spec:

- Reads routes from `tests/_test-routes.txt` (one per line, optional `| friendly-name` suffix).
- Visits each route, calls axe, aggregates violations per route into `violations.json`.

The runner detection prefers JS Playwright if `package.json` is present, falling back to Python Playwright.

### Pass condition

- Zero violations with `impact ∈ {serious, critical}`.
- `moderate` + `minor` violations go to `extra.warnings`; they don't fail the gate.

### Auto-fix behavior

- **Signature strategy:** `f"a11y:{route}:{rule_id}:{hash(target_selector)}"`.
  The eight-character hash is a compact, deterministic encoding of the exact
  selector string. The same selector stays stable; any selector-string change,
  including a minor DOM-path change, produces a different signature hash.
- **Circuit breaker:** a signature in the current failed result trips on its
  third distinct executed a11y attempt in this run. Duplicate records in one
  attempt count once. The controller immediately exits 1, runs no later gate,
  and writes no new fix-request.
- **What sub-agent edits:** production CSS/HTML/components. Fix prompt forbids `axe-skip`, `axe.run.exclude`, or `aria-hidden="true"` cheats.
- **Common fix patterns:** bump contrast colors using design-system tokens; add `alt`, `aria-label`, `<label for>`; wrap content in landmark elements.

---

## Console gate

### Skip rules

Same as a11y, server rules included. No extra tool requirement — `page.on('console')` is built into Playwright.

### Detection logic

Copies the Python template to `tests/_console-capture.py` or the TypeScript
template to temporary `tests/_console-capture.spec.ts`, then restores or
removes it. The spec:

- Visits each route from `tests/_test-routes.txt`.
- Attaches `page.on('console')` and `page.on('pageerror')` listeners.
- Aggregates `level ∈ {error, warning}` events into `events.json`.

### Pass condition

- Zero `console.error` events across all routes.
- `console.warn` events captured for inspection (extra.warnings) but don't fail the gate.

### Auto-fix behavior

- **Signature strategy:** `f"console:{route}:{level}:{message_class}"` — `message_class` is one of `typeerror / referenceerror / syntaxerror / rangeerror / networkerror / notfound / cors / uncaught / other`, classified from the error message.
- **Circuit breaker:** a signature in the current failed result trips on its
  third distinct executed console attempt in this run. Duplicate records in
  one attempt count once. The controller immediately exits 1, runs no later
  gate, and writes no new fix-request.
- **What sub-agent edits:** the JS source emitting the error. Fix prompt forbids `console.error = () => {}`, swallowing try/catch, and modifying the capture spec.
- **Common fix patterns:** add null-check before property access; correct symbol name; handle the missing API response branch.

---

## Adding a new gate

The `mutation/`, `visual/`, `a11y/`, and `console/` runners and evidence
directories are already part of `ALL_GATES`. Mutation requires a sealed
`enforced_now: true` stage or, at medium and up, the project's own engine; the
UI runners use their classifier and opt-in inputs. A later contract revision may change enforcement, but the landed gate
implementations are not placeholders.

When adding a new gate:

1. Create `scripts/run_{gate}.py` matching the common contract above.
2. Add a `gate_applicability` entry in `classify_diff.py` so the controller knows when to run it.
3. Add the gate to `ALL_GATES` in `loop_controller.py`.
4. Add a section here documenting the skip rules, detection, and pass condition.
5. Update `GATE_ORDER` in `write_summary.py` so the new gate shows up in the summary.

---

## Maintenance

If you find a gap, edit this file.

When a tool's CLI changes (e.g. ruff's `--output-format` rename), update only the corresponding `run_{gate}.py` — the schema and controller should not need to change. If a tool's output format breaks the parser, capture the raw output to `stdout.log` so a human can still diagnose, AND add a regression note here so future agents don't re-walk the same trap.
