# The verification loop: operating notes

> 2026-10-21. Created 2026-08-10 and corrected against the controller's code. SKILL.md is the full spec; this is what you need when a gate
> result surprises you. `<skill dir>` is this skill's base directory, shown when the skill loads.

## What runs

The design has three parts, and a run uses all of them:

1. **Authoring.** A forked Test-Smith writes tests from the plan, never from
   the code under test, because same-session self-authored tests game their own oracle.
2. **The gate stack:** static, unit, security, mutation, playwright, visual, a11y, console. A
   diff classifier scopes it and a level contract, sealed to the commit before any model runs,
   decides which gates are required. Ordinary failures go to a forked fixer, and the controller
   re-runs the gate.
3. **The integrity gate.** A file diff of the tests against the authored baseline. With no
   authoring stage there is no baseline, so it has nothing to check.

On a normal Python change, three gates do the work: static (mypy or pyright, plus ruff), unit
(pytest) and security. Three more run when the project has their tooling, and skip with one
line when it doesn't:

- **mutation**, at medium and up, when the project installed its own engine (mutmut in its
  `.venv`, Stryker in `node_modules`). No level enforces it yet, so a global install never
  switches it on. An opted-in run below the level's threshold fails, and a mutation failure
  needs fresh authoring, never a fixer.
- **a11y and console**, when `tests/_test-routes.txt` lists routes, Playwright is installed
  (axe-playwright too, for a11y), and the tests start their own server (see below).

## Running it

`/test` runs in the main session only. Sub-agents can't spawn sub-agents, so the fixer forks
fail from inside one.

```bash
<app>/.venv/bin/python "<skill dir>/scripts/loop_controller.py" --project-root <app>
```

Run the controller on the app's own interpreter (`python3` only when the app has no venv). The
unit gate looks for pytest-json-report in the interpreter that runs the controller, so a venv's
tools only count when the venv's own python runs it.

When `/implement` names the work's base commit, add `--base <sha>`. Without it the run diffs
against `test/last-green`, which is one tag for the whole repo: a green run on one app moves it
past another app's committed, untested work, and that app's next run says "no diff to verify".
That means nothing was checked: report it that way, never as green, and rerun with `--base`.

Exit codes:

- `0` green. With no authoring stage, go straight to the ready-for-review report.
- `1` terminal: circuit-broken, a gate `error`, a mutation failure, or a failed promotion or
  confirmation. Never auto-fix it; read `summary.md` and surface what's stuck. If the classifier
  stopped before any gate (a `--base` that doesn't resolve, say), there's no `summary.md`: the
  reason is on stderr.
- `2` invalid invocation or an unsafe or mismatched resume. No gate ran. Fix the command.
- `3` fix needed. Read the fix-request and spawn a fixer.
- `4` human review (visual only). Show the image and ask the bound question.

## Gate preconditions, and what a red gate usually means

Most gate failures have been the harness, not the code. Check these first.

| Gate | Needs | Failure that is NOT a code bug |
|---|---|---|
| unit (Python) | pytest and pytest-json-report in the controller's interpreter, and a pytest config | `ERROR ... requires pytest-json-report but its plugin is unavailable` means the wrong interpreter ran the controller |
| unit (JS/TS) | vitest, jest, **or a `test` script running `node --test` / `tsx --test`** | none |
| playwright | tests that start their own server | a test that expects a server someone started by hand |
| visual | `tests/visual/` exists | the first run: it creates baselines and exits 4 |
| mutation | its own mutmut in `.venv` or Stryker in `node_modules`, medium level or above | none: a survivor means the tests miss a change |
| a11y / console | routes in `tests/_test-routes.txt`, Playwright (+ axe for a11y), a server the tests start | "something is already listening at ..." means a server someone started is in the way |

**The controller blanks `BASE_URL` and `TEST_SIGNIN_PATH` for every gate.** It does this so a
test can never reach a live service. Three consequences:

- A `BASE_URL` set in your shell never reaches the tests, and the playwright gate doesn't fall
  back to a `baseURL` in `playwright.config.*` or a `BASE_URL = "..."` line in a test file. With
  no address it skips its server check and just runs the tests.
- So browser tests have to start their own server: Playwright's `webServer` option for JS, or a
  pytest fixture that starts the app on a free loopback port for Python. Call it `live_server`
  (or `base_url`, as long as it yields) in `tests/conftest.py` and the a11y and console
  scanners find it too.
- The a11y and console scanners use that same server. In JS their temporary config imports
  the project's `playwright.config` and keeps its `webServer`, after a socket check shows
  nothing already listening on its address. In Python pytest runs the scanner, which takes the
  address from that fixture and skips one that isn't loopback. A `base_url` that returns a
  fixed address points at a server started by hand, so it doesn't count. With neither, both
  skip with one line saying what to add.

**A first visual run is a human review, not a pass.** It creates baselines, archives the pixels
and exits 4. Show the image and wait for a person to accept or reject it. Never accept a
baseline on their behalf.

**Suites that need seeded infrastructure must skip, not fail.** A suite whose isolated target is
absent should report an unmet precondition. A permanently red gate is one everybody learns to
scroll past, and it hides the specs beside it that are genuinely green.

**Keep test discovery away from `tests/_evidence/`.** Evidence bundles land there. Root a
Playwright config at the project with an explicit `testMatch`, and ignore `**/_evidence/**`.

## The Browser-pane trap

**The in-app Browser pane can't verify a Next.js page.** Its document reports
`visibilityState: "hidden"` permanently. Two consequences, both silent:

- **React's selective hydration is starved.** The root hydrates (nav clicks work), but every page
  subtree behind a Suspense boundary stays inert. So `loading.tsx`'s skeleton never leaves, you
  see two `<main>` elements, and every control reports "no `__reactProps`". Every click assertion
  is a **false negative**.
- **CSS animations never run.** An entrance animation using `animation-fill-mode: backwards` sits
  at its `from` state forever, so a page with a fade-in renders blank.

It reproduces on pages nobody touched, so it's the harness, not the app. For anything measured,
drive a real browser: Playwright with `channel: "chrome"` (the cached ms-playwright Chromium
builds can be version-mismatched, so a bare `chromium.launch()` may fail). The pane is still fine
for reading static markup and console output.

## The evaluate-returns-an-object trap

**`page.evaluate("someLib.play()")` hangs the driver, with no error and no timeout message.** The
cause isn't the library. Playwright serialises whatever the evaluated expression returns, and many
fluent APIs return `this` for chaining. With anime.js, every timeline method (`play`, `pause`,
`seek`, `restart`) returns the Timeline; Playwright tries to serialise an object holding DOM nodes
and internal cycles, and the call never comes back. The gate looks stuck rather than broken,
which is why it reads as an environment problem.

The fix is to make the expression return nothing:

```python
page.evaluate("() => { tl.play(); }")     # returns undefined, comes back instantly
page.evaluate("tl.play()")                # returns the Timeline, hangs
```

Same class as the trap above: the harness lies to you rather than failing. Assume it for any
chainable API driven through `evaluate` (animation libraries, chart libraries, jQuery-style
wrappers).

## Reading a gate result

- **`fail` with `0 failure(s)`** used to be possible and meant the parser couldn't see. Playwright
  nests a `test.describe` block as a child suite; the gate now walks recursively and its summary
  carries passed and skipped counts, so the contradiction can't recur silently.
- **A `pass` with an empty work-receipt is rewritten to `fail`** (`{gate}:hollow-pass`): unit
  collected 0, static ran no checker, security scanned 0 files. "Done" is a machine-checked
  receipt, never the model's word.
- **A required gate that skips** for anything other than a legitimate `change_class` narrowing is
  rewritten to `fail` (`{gate}:required-skip`).

## When a test is wrong

The fixer never touches a test. If a test looks over-specified (it asserts something the spec is
silent on), the fixer stops and reports it. Don't edit the test inside the run. Bring it to the
user with the spec and the failing assertion, and let them decide whether the test or the code
is wrong.
