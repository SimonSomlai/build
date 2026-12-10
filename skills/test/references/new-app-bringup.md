# Bringing `/test` up on a new app

The checklist for standing up the verification harness on an app that has none, so the first `/test` run is real (not a false green) and the next agent doesn't rediscover the same gotchas. Stack-agnostic; the concrete examples are FastAPI + SQLite + vanilla JS.

The Test-Smith scaffolds most of this on first run (see [test-smith.md](test-smith.md) "First-run scaffolding"). This is the orchestrator's pre-flight + the why behind each step.

## The non-negotiables

1. **Isolate tests from production data with a structural seam, not discipline.** Add a single env override at the app's one storage chokepoint (e.g. `APP_DB_PATH` in `db.py`: read the env var if set, else the live path, default unchanged). Tests point it at a throwaway store. One override redirects every write path that goes through that chokepoint. Verify it once: set the env, write, confirm the live store is byte-identical after.

2. **Never import app modules at a test file's top level.** If a store path (or any singleton) binds at import time, a top-level `import app` / `from db import ...` runs during pytest *collection*, before any fixture sets the override, and binds to the **live** store. Import app modules **inside fixtures or test functions only**. Check every new test file for this.

3. **A gate must never report `pass` when it couldn't actually run the tests.** The engine now enforces this (raw-script mode errors loudly on a pytest module instead of counting an empty import as a pass), but the upstream cause is detection failing. Avoid it by doing #4–#6.

## Make the gates detect your runners

4. **pytest config at the PROJECT ROOT.** `{project_root}/pytest.ini` (or `[tool.pytest.ini_options]` in `pyproject.toml`): the unit and playwright gates check the project root, *not* `tests/`. A config under `tests/` is silently ignored and the gate drops to raw-script mode. Include `testpaths = tests`. Don't set `norecursedirs`: the integrity baseline under `tests/_evidence/` sits in a `.baseline` folder that pytest's default `.*` rule already skips, and setting the option replaces those defaults (if an app must set it, keep `.*` in the list).

5. **Declare the test deps** (`pytest`, `pytest-playwright`, `pytest-json-report`, plus `ruff`/`pyright` if you want a real static gate) in `requirements.txt` or `pyproject.toml`. The Playwright gate uses an installed-plugin check, but declaring the deps is what makes a fresh checkout reproducible.

6. **Make the venv discoverable.** The gates find tools via `which()`. The controller now auto-prepends a project `.venv/bin` to PATH (it walks up to the repo root), so a repo-root `.venv` is found from a nested `--project-root`. If your venv lives elsewhere, run with it on PATH.

## Conventions that keep tests honest

7. **Per-test isolation for shared stores.** A session-scoped throwaway store is shared across the run, so any test that writes must wipe its tables first (a function-scoped `DELETE FROM ...` fixture) and seed its own known rows. Otherwise counts and ordering bleed between tests.

8. **Monkeypatch external + paid services. Never call them.** Patch the client at its module binding (e.g. `billing.PaymentsClient`) so no network/credit is spent. A test that hits a live or billed API is a bug.

9. **Console/a11y coverage.** The bundled console + a11y gates need a `tests/_test-routes.txt` and a server the tests start themselves: a `live_server` fixture (or a `base_url` fixture that yields) in `tests/conftest.py` for Python, a `webServer` in `playwright.config` for JS. Use a `live_server` fixture (free-port server against the throwaway store, no `BASE_URL` constant) so the playwright gate's precondition is skipped and the fixture owns the URL; the scanners ask that same fixture for the address. Install `axe-playwright-python` (or `@axe-core/playwright`) for a11y. For a SPA it can still be simpler to fold console-error checks into the Playwright e2e: attach `page.on("console")` / `page.on("pageerror")` over a route sweep and assert zero.

10. **Author from the spec.** The Test-Smith reads the plan's Success Criteria + Validation Checklist, never the implementation's output. If the spec is silent on something, the test asserts nothing about it (don't invent an oracle from current behavior).

## Verifying already-committed or legacy code

11. `/test` is diff-driven. A clean tree classifies as `no-diff` and skips every gate. To verify code that's already committed, pass `--base <ref>` to scope the diff to "everything since `<ref>`":

```bash
loop_controller.py --project-root <app> --base <commit-before-the-work> --no-tag --gates static,unit,playwright
```

Use `--no-tag` while iterating so the baseline doesn't move; let it move to HEAD once the suite is green.

## Minimal conftest shape (FastAPI + SQLite reference)

```python
@pytest.fixture(scope="session")
def _throwaway_db(tmp_path_factory):
    db = tmp_path_factory.mktemp("db") / "test.db"
    os.environ["APP_DB_PATH"] = str(db)      # the seam, set BEFORE importing the app
    import schema; schema.init_db()          # build the throwaway schema
    return str(db)

@pytest.fixture
def client(_throwaway_db):
    from fastapi.testclient import TestClient
    from api import app                       # imported AFTER the seam is set
    with TestClient(app) as c:
        yield c

@pytest.fixture(scope="session")
def live_server(_throwaway_db):
    # boot uvicorn on a free port with APP_DB_PATH in its env; yield the base URL
    ...
```

