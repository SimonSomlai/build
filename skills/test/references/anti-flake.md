# Playwright Anti-Flake Checklist

> Phase 1 does NOT enforce this. Existing tests are run as-is. Phase 3 will wrap test runs to inject these stabilizations automatically. Documented now so the conventions are clear when we get there.

A flaky Playwright test is worse than a missing one — it trains the team to ignore failures. These six items eliminate the most common sources of flake.

---

## 1. Pin the viewport

Different machines render at different default sizes. Pin the viewport in the test so screenshots and layout assertions are deterministic.

**Python:**

```python
context = browser.new_context(viewport={"width": 1440, "height": 900})
```

**JS/TS:**

```ts
use: {
  viewport: { width: 1440, height: 900 },
},
```

---

## 2. Pin the timezone and locale

A test that checks "today" against a UI date will fail in CI if CI is in UTC and the dev machine is in NZST.

**Python:**

```python
context = browser.new_context(
    viewport={"width": 1440, "height": 900},
    locale="en-NZ",
    timezone_id="Pacific/Auckland",
)
```

**JS/TS:**

```ts
use: {
  locale: "en-NZ",
  timezoneId: "Pacific/Auckland",
}
```

---

## 3. Disable CSS animations

Transitions cause race conditions and visual diffs.

**Inject before the first `goto`:**

```python
page.add_init_script("""
  const style = document.createElement('style');
  style.innerHTML = `*, *::before, *::after { animation: none !important; transition: none !important; caret-color: transparent !important; }`;
  document.head.appendChild(style);
""")
```

```ts
await page.addInitScript(() => {
  const style = document.createElement('style');
  style.innerHTML = `*, *::before, *::after { animation: none !important; transition: none !important; caret-color: transparent !important; }`;
  document.head.appendChild(style);
});
```

The `caret-color: transparent` line hides the text-input cursor, which causes visual diffs that have nothing to do with the change under test.

---

## 4. Wait for fonts

A page that renders before web fonts load will produce a different layout/screenshot than one that waits. This is the single most common cause of visual regression diffs.

**Python:**

```python
page.goto(BASE_URL)
page.wait_for_load_state("networkidle")
page.evaluate("document.fonts.ready")
```

**JS/TS:**

```ts
await page.goto(BASE_URL);
await page.waitForLoadState('networkidle');
await page.evaluate(() => document.fonts.ready);
```

---

## 5. Mock dynamic data

Tests that hit live APIs (clock, weather, stock prices, "now") will diverge on every run. Mock the routes that produce nondeterministic data.

**Python:**

```python
page.route(
    "**/api/dashboard/**",
    lambda route: route.fulfill(
        status=200,
        body=json.dumps(FIXTURE_DASHBOARD),
        content_type="application/json",
    ),
)
```

**JS/TS:**

```ts
await page.route('**/api/dashboard/**', route =>
  route.fulfill({ status: 200, body: JSON.stringify(FIXTURE_DASHBOARD) }),
);
```

For an app backed by a local SQLite database, the database IS the fixture. Tests that read from it are deterministic if the test data is checked into the test DB. Don't route-mock those.

---

## 6. Hide the caret in form fields

Even with animations disabled, the blinking caret causes screenshot diffs. The `caret-color: transparent` rule in step 3 handles this — make sure the init script is injected BEFORE the first focus event.

---

## Quick checklist for any new Playwright test

- [ ] viewport pinned (1440x900 is the workspace default)
- [ ] timezone + locale pinned
- [ ] animation-killer init script injected
- [ ] `document.fonts.ready` awaited before the first assertion
- [ ] dynamic data routes mocked OR backed by deterministic fixtures
- [ ] caret-color hidden (handled by the init script)

---

## Enforcement (Phase 3)

The visual gate's pre-check enforces this checklist for any spec under `tests/visual/`. Before running Playwright, `run_visual.py` scans each spec file for the fixture import:

- **JS/TS specs** must import from `playwright-visual-fixture` (e.g. `import { test, expect } from './playwright-visual-fixture'`, after copying the fixture into `tests/visual/`).
- **Python specs** must either import `playwright_visual_fixture` or contain a `stabilize(page)` call before any `goto`.

Specs without the fixture cause the gate to fail with `rule_code=missing-fixture` — the gate refuses to baseline a flake-prone spec because the resulting baseline would drift on every CI run.

The fixture (in `<skill dir>/templates/`; copy it into the project) provides:

1. Viewport pin (1440×900).
2. Locale + timezone pin (en-NZ / Pacific/Auckland).
3. Animation + transition kill via `addInitScript`.
4. Caret hide via the same init script.
5. `document.fonts.ready` wait before the first assertion.

If you genuinely need a different viewport / locale / timezone, copy the fixture into your project and modify the copy — but document the deviation in a comment so future agents understand why.

## Phase 3 plan (delivered)

- ~~Inject the init script automatically~~ → done via the bundled fixture; specs opt in by importing it.
- ~~Pin viewport, locale, timezone~~ → done.
- Block known-bad routes (fonts.googleapis.com, analytics, etc.) — **deferred to Phase 4**.
- ~~Capture console errors with `page.on('pageerror')` and fail tests that produce uncaught exceptions~~ → done via the separate console gate.

---

## Anti-patterns

- **Adding `expect(...).toPass({ timeout: 30000 })` to make a flake go away.** That's papering over the race, not fixing it. Find the missing wait condition.
- **Updating screenshot baselines whenever a diff appears.** Either the change is intentional (UI changed) or it's flake (font load, animation, etc.) — diagnose before regenerating.
- **Increasing `maxDiffPixels` to accommodate a flaky region.** Mask the dynamic region with `clip` or `mask` instead, OR replace it with a deterministic fixture.
- **`page.wait_for_timeout(5000)` to "let the page settle".** Use a proper wait condition (`wait_for_selector`, `wait_for_load_state('networkidle')`, `expect(locator).toBeVisible()`). Hard sleeps are always wrong.

---

## Why this matters

Most production e2e flakes trace back to one of these six causes. Eliminating them upfront means:

- Every failing test is a real failure.
- The team learns to trust the gate.
- The Phase 2 auto-fix loop can act on signal, not noise.

If a test fails for a reason that ISN'T on this list, document it. That's a new flake source worth knowing about.

---

## Whole-suite interference (found in practice)

The six above are per-test. These three bite only when the WHOLE suite runs in one process (which the `playwright` gate does — it runs `pytest` over all of `tests/`, e2e + unit together). Every test can pass alone and the full run still goes red. They're general, not app-specific.

### A. pytest-playwright leaves a session event loop running

The sync-playwright session parks an asyncio event loop on the main thread for the WHOLE session (not just inside a test, and regardless of pass/fail). So a bare `asyncio.run(...)` in any *unit* test that runs after the first e2e test raises `asyncio.run() cannot be called from a running event loop`. It's deterministic and order-based (pytest collects `tests/e2e/` before `tests/test_*.py`), not a failure cascade — a *passing* e2e poisons later `asyncio.run()` just as much as a failing one.

Fixes, in order of preference: keep the asyncio-unit tests out of the e2e process (the `unit` gate already excludes playwright-importing files; only the `playwright` gate co-runs them), or add a function-scoped autouse fixture that runs `asyncio.run()` in a worker thread when a loop is already live and passes through otherwise:

```python
@pytest.fixture(autouse=True)
def _asyncio_run_threadsafe(monkeypatch):
    import asyncio, threading
    real = asyncio.run
    def run(coro, **kw):
        try: asyncio.get_running_loop()
        except RuntimeError: return real(coro, **kw)   # no loop — normal path
        box = {}
        def w():
            try: box["r"] = real(coro, **kw)
            except BaseException as e: box["e"] = e
        t = threading.Thread(target=w); t.start(); t.join()
        if "e" in box: raise box["e"]
        return box["r"]
    monkeypatch.setattr(asyncio, "run", run)
```

### B. Block external resources — but SCOPE the routes, never catch-all

This is the deferred "block known-bad routes" item (step 5 / Phase 4), with the gotcha that makes it safe. An e2e page that pulls fonts/flags/analytics from external CDNs flakes over a long run: the failed loads trip the console gate with `net::ERR_NAME_NOT_RESOLVED`, AND a render-blocking external `<link>` (Google Fonts) stalls `page.goto` until its 30s ceiling, because goto waits for the `load` event that the blocking stylesheet gates. The local server is fine the whole time — this is not server saturation.

Stub them with `page.route`, scoped to SPECIFIC external host globs, never a catch-all `**/*`:

```python
@pytest.fixture(autouse=True)
def _hermetic_network(page):
    blank = lambda r: r.fulfill(status=200, body=b"", content_type="text/plain")
    for g in ("https://fonts.googleapis.com/**", "https://fonts.gstatic.com/**", "https://flagcdn.com/**"):
        page.route(g, blank)
    yield
```

Why scoped, not `**/*`: Playwright matches STRING globs driver-side, so only those few requests are paused and every local request goes straight through. A catch-all `**/*` (or any *function* matcher, which forces a catch-all internally) intercepts EVERY local JS/CSS/API request and round-trips each through the main-thread Python handler — under machine load that alone slows page loads enough to re-introduce `goto` timeouts in the tail. The catch-all trades one saturation for another.

### C. Let runs finish — a killed run can leak its server

When the suite boots a server in a session-scoped fixture (`subprocess.Popen(...)` with a `finally: proc.terminate()`), a SIGKILL'd or abruptly-killed pytest never runs the finalizer, so the server child is orphaned and keeps running. Several orphans across sessions (or a second session running its own e2e suite) starve CPU, and a CPU-starved page load blows the 30s `goto` ceiling in the tail — which reads as "non-deterministic saturation" but is just contention. Let runs complete; if you must kill one, kill the server child too, or sweep orphans (`pkill -f 'uvicorn ...'`). Confirm a tail collapse is real before chasing it: re-run on a quiet machine first.
