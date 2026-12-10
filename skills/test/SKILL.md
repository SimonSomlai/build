---
name: test
description: >-
  Verify code that was just changed. Auto-detects the diff, picks gates
  (static, unit, security, mutation, playwright, visual, a11y, console), runs
  them, fixes ordinary failures via sub-agents, and loops until green or a
  terminal state. Mutation runs when the project installed its own mutmut or
  Stryker; a11y and console run when it lists routes and its tests start their
  own server (axe too, for a11y); each otherwise skips with one line. A signature in the current failed result circuit-breaks
  on its third distinct executed attempt in that gate; duplicate records in one
  attempt count once, and the run exits 1 immediately without a later gate or
  fix-request. Generated visual baselines require immediate
  exit-4 human review; an archived visual diff can also require review after
  its permitted fix attempt. Writes an evidence bundle to
  `tests/_evidence/{run_id}/`. Use when the user says "test it", "verify",
  "run the tests", "is this working", "check mutation score", or after any
  non-trivial implementation. Auto-triggers on test, verify, gate, ralph loop,
  regression check, e2e, playwright, evidence bundle, run tests, verify
  changes, mutation testing, visual regression, accessibility, axe, a11y, and
  console errors.
---

# /test — Verification Loop

You are the verification orchestrator. Python scripts are workers. Sub-agents
are fixers. Your job is to prove the work just done is correct, not to declare
it done. Machine receipts decide gate outcomes; the human decides only the
explicitly bound visual-intent question.

## In your repo

- It runs the whole pipeline: Test-Smith authoring when there's a plan, the
  gate stack, the fixer loop and the final integrity gate. The build plugin's
  `test-readonly-guard` hook keeps test files read-only while a fix loop runs.
- The controller blanks `BASE_URL` and `TEST_SIGNIN_PATH` for every gate, so
  no gate reaches a server somebody started by hand. Browser checks (playwright,
  visual) need tests that start their own server.
- Three gates run only when the project has their tooling, and skip with one
  line otherwise, so a project without it behaves as before:
  - **mutation**, at medium and up, when the project installed its own engine:
    mutmut in `<app>/.venv`, or Stryker in `node_modules`. A global install never
    switches it on.
  - **a11y and console**, when `tests/_test-routes.txt` lists routes, Playwright
    is installed (and axe, for a11y), and the tests start their own server: a
    `webServer` in `playwright.config` that's defined when the tests run (JS),
    or, in `tests/conftest.py` or the project's root conftest, a `live_server`
    fixture or a `base_url` fixture that yields (Python). A `base_url` that
    returns a fixed address points at a server started by hand and doesn't
    count. Nothing may already be listening on the webServer's address or on a
    fixed address the fixture names, and a fixture address off this machine is
    skipped, never scanned.
- Run the controller on the app's own interpreter: `<app>/.venv/bin/python`
  when the app has one, else `python3`.
- When `/implement` names the work's base commit, pass `--base <sha>` so the run
  checks exactly that work instead of the repo-wide `test/last-green` tag.
- If the level line says "no diff to verify", nothing was checked: report that, never
  green, and rerun with `--base <the commit before the work>`.
- A `unit:required-skip` (the app has no tests yet) isn't fixer work, since the
  fixer can't write tests. The authoring stage writes the first suite when
  there's a plan. With no plan, stop and tell the person the app needs a plan
  (`--plan <path>`) or tests first.
- Before the first run in a repo, check `git check-ignore -q <app>/.venv/x` and
  `git check-ignore -q <app>/tests/_evidence/x` (a path inside each folder, so the check works
  before the folder exists). If either isn't ignored, add the lines from
  `templates/gitignore-entries` (plus `.venv/` and `node_modules/`) to the repo's
  `.gitignore` first, or the run crashes or fails on its own files.
- `<skill dir>` in the references and templates means this skill's base
  directory, shown when the skill loads. Put the absolute path into every
  command and into any prompt you hand a sub-agent.

## Operating principle

A change is not done until it survives the gate stack below. An ordinary
auto-fix gate failure writes a fix-request; only then do you spawn a fixer and
re-run that gate. A gate `error` terminates immediately. So does a circuit
break: a signature in the current failed result occurring in its third distinct
executed attempt in that gate, with duplicate records in one attempt counted
once. A breaker exits 1 without running a later gate or writing another
fix-request. A mutation failure requires a fresh
independent authoring run, and an approvable visual change pauses for human
review. You do not skip gates or turn those terminal states into fixer work.
You do not mark a task complete on intent alone. You never claim "should work"
or "appears to" — only verbatim JSON from gate runners counts. Even when a fix
sub-agent reports success, the controller re-runs the gate. The JSON is the
only vote that matters.

Before the gate loop, the **authoring stage** authors tests when there's a spec
to author from: a forked, context-isolated **Test-Smith** writes the tests from
the plan (the intent), never from the code it's testing. The gate loop then runs
them, and the fixer is structurally barred from weakening them (a deny hook in
real time, a deterministic integrity diff-gate as the guarantee). Verification
has to come from a different head than generation — same-session self-authored
tests game their own oracle 76-93% of the time, so that separation is the whole
design.

**`/test` runs in the main session only.** Never invoke it from inside a sub-agent: sub-agents can't spawn sub-agents, so the Test-Smith and fixer forks would fail.

## When to invoke

Triggered by `/test` from the user, or auto-discovered when the user mentions tests/verification/regression after non-trivial changes. The canonical first invocation is:

```bash
{python} "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/loop_controller.py" --project-root <dir>
```

…where `<dir>` is the working directory of the project being tested (e.g. `apps/hello` or any app in the repo). When the user is already inside the project directory, `--project-root .` is the default.
`{python}` is the project's own interpreter: `<dir>/.venv/bin/python` when the project has a venv with its test tools (pytest, pytest-json-report, a type checker, ruff), else `python3`. The unit gate looks for pytest-json-report in the interpreter that runs the controller, so a venv's tools only count when the venv's own python runs it.
When a plan/spec drives authoring, add `--plan <exact-plan-path>` to this
initial full pass. The controller forwards that exact plan to classification
and freezes its identity. Do not repeat or substitute a plan on retries; they
must resume against the persisted classification/plan identity.

## Gate stack

| Gate | What it runs (Python) | What it runs (JS/TS) | Auto-fix? |
|---|---|---|---|
| static | `pyright`/`mypy` + `ruff` | `npx tsc --noEmit` + `npx eslint` | yes |
| unit | `pytest` if configured, else raw-script `python tests/test_*.py` | `npx vitest run`, fallback `npx jest --json` | yes |
| security | `run_security.py` — deterministic pre-screen (secrets, string-interpolated SQL, command-injection sinks) over added diff lines | same | yes |
| mutation | modern `mutmut run` (the project's `.venv` one when it opted in) in an isolated, exactly scoped project copy | `npx stryker run --incremental --mutate` (scoped; report and incremental file land in the evidence) | restart with independent Test-Smith on mutation-gate failure |
| playwright | pytest-playwright if configured, else raw-script `python tests/{test,iterate,snap}_*.py` | `npx playwright test --trace=retain-on-failure` with a fresh structured JSON receipt (screenshot/video remain project-config options) | yes |
| visual | `pytest tests/visual/ --update-snapshots-missing` | `npx playwright test tests/visual --update-snapshots=missing` | generated baselines require immediate review; archived diffs use **fix-once-then-confirm** |
| a11y | bundled `tests/_a11y-scanner.py` (axe-playwright-python) against routes in `tests/_test-routes.txt`, run by pytest so the project's `live_server` (or yielding `base_url`) fixture starts the server | bundled temporary `tests/_a11y-scanner.spec.ts` (`@axe-core/playwright`), with the project's `webServer` | yes |
| console | bundled `tests/_console-capture.py` (page.on('console')), same server rule as a11y | bundled temporary `tests/_console-capture.spec.ts`, with the project's `webServer` | yes |

Most gates are scoped by the diff classifier — backend-only diffs skip
frontend-facing gates, and docs-only skips applicable execution. The security
gate is the deliberate exception: it reconstructs the repo-wide changed-line
scope so risk outside the selected project cannot disappear. Genuinely
non-applicable gates skip with an explicit reason; once a language or test
suite is detected and required, a missing runner is an infrastructure error
rather than a green skip. Gates that depend on opt-in files (`tests/visual/`,
`tests/_test-routes.txt`) skip until those exist, and so do a11y and console
until the tests start their own server. A planned, unenforced mutation stage
skips unless the project installed its own engine; the landed UI runners remain
executable when requested and applicable even while their level entries are
planned rather than enforced.

## Level system + enforcement

Before the gate loop, `classify_diff.py` computes an effort **level** — `quick < medium < heavy < extreme` — from the git diff and seals it to the commit in `level-contract.json`. The level is a cold, deterministic decision made before any LLM runs, and every signal can only push it **up** (a `max` over the enum); nothing lowers it. This is the anti-laziness backbone: the level and its required-stage battery are a contract signed before the tired executor gets a vote.

- **How the level is chosen** (`level.py`, the tunable risk vocabulary lives there): a repo-wide risk scan (the risk decision and security gate both scan the whole repo; other gate execution remains project-scoped) over **added diff lines** (not full content — an unchanged fixture's `DELETE FROM` doesn't count). Signals: security tokens → **heavy**; destructive/exec ops (`DROP`/`DELETE FROM`/`subprocess`/`eval`/`pickle.loads`), a change under an `app/security` or `app/auth` dir, or a security token + a schema change → **extreme**; schema/migration, substantial frontend, large diff, or importing a security module → **heavy**; docs/config/tiny → **quick**; else **medium**. Size counts CODE files only: test files (any `test` or `spec` folder, or a test-named file) don't count toward the level, neither its size nor its danger floor (a fixture's `DELETE` is scaffolding). A level may disclose planned stages without enforcing them; only `enforced_now` controls enforcement.
- **What the level requires**: `required_stages` in the contract records each
  stage and whether it is `enforced_now`. Static and unit are currently
  enforced from quick upward; security is enforced from medium upward.
  Mutation, authoring, UI, performance, red-team, and doc-coherence entries can
  be disclosed as planned without being level-enforced. The mutation runner
  executes when its sealed stage says `enforced_now: true`, or when a medium-or-up
  stage is planned and the project installed its own engine (mutmut in its
  `.venv`, Stryker in `node_modules`); a global Stryker or mutmut binary never
  activates it. An opted-in run fails below the level's threshold like an
  enforced one. The Playwright, visual, a11y, and
  console runners are landed and may run when requested and applicable, but a
  planned contract entry does not turn a legitimate skip into an enforcement
  failure. Budgets: 30 min / 12 cycles at heavy, 2 hr at extreme.
- **How the controller FORCES it** (`loop_controller.py`): for every `enforced_now` gate, a `skip` that isn't a legitimate `change_class` narrowing (i.e. a missing tool or no infra) is rewritten to **fail** (`{gate}:required-skip`), and a `pass` whose work-receipt is empty (unit collected 0, static ran no checker, security 0 files scanned) is rewritten to **fail** (`{gate}:hollow-pass`). "Done" is a machine-checked receipt, never the model's word. The run writes `level-attestation.json` proving which required stages actually executed, so "I ran heavy" is falsifiable.
- **Tag safety**: when tag movement is enabled, `test/last-green` advances to
  the commit the run *verified* (`plan.head_commit`), never to a possibly-moved
  HEAD. `--no-tag` deliberately leaves it unchanged.

The classifier emits a plan and level contract even when Git metadata is
unavailable. Their canonical bytes are frozen into the aggregate before gates
run; a missing, malformed, or changed plan/contract is terminal rather than an
empty-enforcement fallback. A future contract revision may set an appropriate
planned stage to `enforced_now` without weakening that identity check.

Exit codes, first visual runs, why browser gates need their own server, and how
to read a gate result: [references/verification-loop.md](references/verification-loop.md).

## Authoring (Test-Smith)

Runs once, before the gate loop. This is what makes `/test` on a fresh feature mean something — without it, the unit gate just skips and proves nothing. Orchestrated entirely here; the controller stays pure Python and never spawns agents.

**Read first (intent input).** Before the Test-Smith authors, scan the repo's `docs/` (its index, if it has one) and read the matching system doc for the code under test. A repo with no docs skips this step and the plan stays the only intent. Feed it to the Test-Smith as additional intent alongside the plan/spec, so expected behavior comes from the documented design. This adds an intent source; it does not relax the author-from-intent rule (never author from the code being tested). `/test` reads the doc but never edits it: it verifies code, it doesn't mutate docs. Name any drift between the doc and the code in the report.

**Trigger.** Author when BOTH hold:
- a spec is available — the plan just run by `/implement`, or `--plan <path>`; AND
- the diff touches app source under the project root, OR the unit gate would skip with `skip_reason: "no unit test infrastructure detected"`.

If there's **no spec**, do NOT author (v1). Print exactly: *"No plan/spec found; skipping authoring (ad-hoc authoring is not enabled). Run /test after /implement, or pass --plan <path>."* Then continue to the gate loop with today's behavior (no locks, no baseline).

If the diff has **no new app source** since the last authoring marker, skip authoring (idempotent re-run) and go straight to the gate loop.

**Steps.**

1. Before allocating a run-id, **refuse to start** if an authoring/fixer lock,
   plan-owned run pointer, or current durable receipt already exists (including
   a dangling symlink). Never delete or overwrite prior state implicitly. A
   human must inspect it and run an explicit stale-run recovery separately.
   Then pin the run-id, create its evidence directory, and create both locks
   exclusively with no-follow semantics (`O_CREAT|O_EXCL|O_NOFOLLOW`). When an
   active plan provides a guarded Phase-A state block, follow that exact block;
   do not replace it with `rm -f` or `touch` shortcuts. **When it doesn't** (every
   plan `/create-plan` writes), run
   `python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/authoring_window.py" open --project-root "$ROOT"`.
   It refuses on any leftover lock or link, creates the evidence directory and both
   locks exclusively, and prints the `run_id` and `evidence_dir` to use as `$RUN_ID`
   and `$EV`.
   Both flag files live at the evidence **root** (not inside the run dir) so the `test-readonly-guard` hook finds them without knowing the run-id. `.fix-loop-active` = a run is live; `.authoring-open` = the authoring window is open (test writes allowed). The hook denies a test write only when the first exists and the second does not.

2. Classify the diff so the Test-Smith gets a public surface:
   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/classify_diff.py" --project-root "$ROOT" --evidence-dir "$EV" --plan "{plan_path}"
   ```
   Read `$EV/plan.json`. Build `{public_surface}` from its changed files — scan the changed source for route decorators (`@app.get/post/...`) and changed function signatures. List the current test files under `$ROOT/tests/` (excluding `_evidence/`) for `{existing_tests}`.

3. Spawn the Test-Smith. Read [references/test-smith.md](references/test-smith.md), substitute `{project_root}`, `{plan_path}`, `{public_surface}`, and `{existing_tests}`, replace every `<skill dir>` with this skill's absolute base directory, then:
   ```
   Agent(
     description: "Author tests from spec (Test-Smith)",
     subagent_type: "general-purpose",
     prompt: <populated test-smith.md>
   )
   ```
   It is forked — it does not see this conversation. It authors from the plan + public surface, never from the implementation's reasoning.

4. When it returns, use the active plan's validated, no-follow authored-test
   audit and baseline-snapshot block, then close the authoring window through
   that block. It must reject symlinks/non-regular inputs before reading them;
   do not substitute a default-following `shutil.copytree` shortcut. With no
   guarded plan block, run
   `python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/authoring_window.py" close --project-root "$ROOT" --run-id "$RUN_ID"`,
   which seals every regular file under `tests/` into `$EV/test-smith/.baseline/`
   without following a link, refuses a link or special file, and closes the window.
   Never invent an ad-hoc copy.
   Now `.fix-loop-active` is up and `.authoring-open` is down: tests are read-only for the rest of the run. The hook denies any test write; the integrity gate will diff current tests against this baseline.

5. The Test-Smith returns its report only; it never writes evidence. The
   orchestrator publishes those exact returned bytes as
   `test-smith/report.md` through the current held
   `common.EvidenceDirHandle`, using guarded handle-relative evidence I/O. With
   no guarded plan block: save the returned report to a scratch file outside
   `tests/`, then
   `python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/authoring_window.py" report --project-root "$ROOT" --run-id "$RUN_ID" --file <scratch>`.

Then run the gate loop below with `--run-id $RUN_ID` so the controller's run lands in the same evidence bundle.

## Ralph loop (canonical)

You are the orchestrator. Follow these steps **exactly**. Do not deviate, do not edit code yourself, do not skip the re-invocation after a fix.

1. **Run the controller via Bash:**
   ```bash
   {python} "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/loop_controller.py" --project-root {project_root} --plan {plan_path}
   ```
   If the authoring stage authored tests, add `--run-id $RUN_ID` so the run
   lands in the same evidence bundle as the Test-Smith baseline. Without
   authoring, omit it and let the controller generate its own run-id. Preserve
   the initial invocation's exact `--base` value, if one was used, and preserve
   `--no-tag` when it was selected. When there is no plan/spec, omit `--plan`.
   A retry never supplies `--plan`; the persisted identity is authoritative.

2. **Read the exit code:**
   - `0` → all gates green. **Do not declare done yet** — run the [final integrity gate](#final-integrity-gate-before-declaring-green), then deliver the [ready-for-review report](#ready-for-review-report). (No authoring → the integrity gate passes trivially and you go straight to the report.)
   - `1` → terminal failure (circuit-broken, `error`, mutation reauthor, or
     promotion/confirmation failure). Read `summary.md`. Surface what's stuck.
     **Do NOT spawn a fix sub-agent or run later gates.** Execute only the
     current run's guarded terminal cleanup; never delete unknown stale state.
   - `2` → invalid invocation or unsafe/mismatched resume precondition. Correct
     the invocation or use an explicit, ownership-checked recovery. The
     controller does not run a gate, mutate the report, or authorize a fixer.
   - `3` → fix needed. Continue to step 3.
   - `4` → **human review needed** (visual gate only). Continue to "Human-review branch" below.

   Controller exit 0 means only that the controller is green. When an active
   plan owns the run, its guarded resume, required-outcome, integrity,
   provenance, and final-publication blocks supersede the generic snippets in
   this skill and must complete before the task is done or locks are cleared.

3. **Read the fix-request:**
   ```
   {evidence_dir}/{gate}/fix-request.json
   ```
   The exit-3 stdout tells you the path. The `evidence_dir` is also in the JSON.

4. **Read the matching fix-prompt template** from [references/fix-prompts.md](references/fix-prompts.md), section `## {gate}`.

5. **Substitute placeholders** from the fix-request into the template. See "Sub-agent contract" below for exact substitution rules.

6. **Spawn a fix sub-agent** via the `Agent` tool:
   ```
   Agent(
     description: "Fix {gate} failure (attempt {attempt_n})",
     subagent_type: "general-purpose",
     prompt: <populated template>
   )
   ```

7. **Capture the sub-agent report.** Write it to:
   ```
   {evidence_dir}/{gate}/agent-report-attempt-{attempt_n}.txt
   ```

8. **Re-invoke the controller:**
   ```bash
   {python} "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/loop_controller.py" \
     --project-root {project_root} \
     --gate <copy fix_request.gate exactly> \
     --run-id <copy fix_request.run_id exactly> \
     --fix-report-file <absolute path to the saved agent report>
   ```

   Also repeat the initial invocation's exact `--base` value, if present, and
   `--no-tag`, if present. A plan-owned run's guarded resume block supersedes
   this generic command and must be executed in full.

9. **Goto step 2.**

**Hard rule:** Do NOT manually edit code in the orchestrator role. Edits happen only inside the forked sub-agent. The orchestrator reads, runs, and reports.

**Hard rule:** Do NOT spawn sub-agents on `error` status (subprocess crashed, binary missing, JSON malformed). Surface those to the user immediately.

**Hard rule:** Do NOT skip the controller re-invocation after a sub-agent reports success. The agent's claim doesn't count; the gate's JSON does.

## Final integrity gate (before declaring green)

When the gate loop returns exit 0 (all green) **and the authoring stage authored
tests**, do NOT declare done. First prove the fix loop didn't weaken the
authored tests:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/check_test_integrity.py" --project-root "$ROOT" --run-id "$RUN_ID"
```

The checker validates the run ID and holds the canonical evidence directory
while descriptor-reading the baseline and descriptor-publishing its report.
Never pass a caller-resolved evidence path to this boundary.

- **exit 0** → integrity intact. Complete the active plan's remaining
  provenance/publication checks and its ownership-checked cleanup before the
  ready-for-review report.
- **exit 1** → the fix loop weakened a test (assertion removed, test deleted,
  skip/suppression added, threshold raised). **The run FAILS.** Read
  `$EV/test-integrity/report.json`, surface the findings verbatim and loudly,
  then execute only the active plan's guarded terminal cleanup. Do not report
  green; a wrong test requires a fresh independent authoring run or user input.

This gate is the guarantee. The deny hook blocks a test-weakening write in real time, but the integrity gate depends on nothing undocumented — it's a file diff against the authored baseline — so it catches weakening even if the hook ever fails to fire. Belt, then suspenders.

**Always clear both locks through the current run's prescribed terminal cleanup** — green, failed, or circuit-broken — so a dead run never leaves tests permanently read-only. With no guarded plan block, that's `python3 "${CLAUDE_PLUGIN_ROOT}/skills/test/scripts/authoring_window.py" cleanup --project-root "$ROOT" --run-id "$RUN_ID"`, which removes only locks this run owns. A later authoring stage refuses leftover state; it never deletes stale locks as a backstop.

When there was no authoring stage (no spec, nothing authored), there's no
baseline; this gate passes trivially and no locks were ever raised.

## When a test is wrong (fresh authoring run)

A gate can fail because an authored test over-specified behavior the spec never
required. The fixer remains barred from touching tests. For a guarded
plan-owned run, do **not** reopen `.authoring-open`, replace the current
baseline, or resume
the same sealed run. Record the reason, perform that run's guarded terminal
cleanup, and start a fresh Phase A with a fresh independent Test-Smith,
independent review, and new authored-byte seal. The new run must use the same
validated, no-follow snapshot procedure as the initial authoring stage.

If you cannot prove from the spec that the test is wrong rather than the code,
hand the decision to the user instead of guessing. In-place reauthoring is a
legacy/non-guarded workflow and is not authorized by an active plan-owned run.

## Ready-for-review report

After a green run **and** a passing integrity gate, deliver a deliberate handoff — not just "done." Draw from `summary.md` and the Test-Smith report (`$EV/test-smith/report.md`). With no authoring stage there's no Test-Smith report and no integrity check, so leave out "What was authored" and the trust line. Cover:

- **What was authored** — N tests across unit / e2e / visual (from the Test-Smith report).
- **What passed** — each gate that ran, with counts (e.g. "unit: 12 passed; playwright: 4 passed; visual: 3 approved baselines promoted and confirmed"). Name gates that legitimately skipped and why.
- **What the fixer changed** — the production edits made during the loop (file:line), if any.
- **The trust line** — "No tests were weakened: 0 assertions removed, 0 tests deleted, 0 skips or suppressions added, 0 thresholds raised. Integrity gate passed." This is the line that earns the trust — the tests were written by an independent agent and the fixer couldn't touch them.
- **What needs your eyes** — only if present: a visual diff awaiting accept/reject (exit-4 human-review), or behaviors the Test-Smith flagged as "not covered, no stated intent" (the spec was silent there).
- Close with: **"I've done everything I can to verify this. Ready for your final review."** plus the evidence-bundle path (`$EV`).

If a visual diff is unresolved, do NOT claim done — route to the exit-4 human-review branch and ask the question first.

## Human-review branch (visual gate, exit 4)

The controller writes a bound `human-review.json` and exits 4 for an approvable
new baseline, or when an archived visual diff persists after its permitted
fix attempt. Repeated failures with no approvable image artifact remain ordinary
failures; they are not presented as human-approvable pixels. This is the only
gate with this behavior.

On exit 4:

1. **Read** `{evidence_dir}/visual/human-review.json`. Each `diffs[]` entry has
   `baseline`, `actual`, and `diff` plus its corresponding SHA-256 field. Those
   paths and hashes are nullable except that `actual` and `actual_sha256` are
   always present for an approvable candidate. A generated baseline candidate
   has only its archived `actual` bytes; `baseline` and `diff` are null. The
   receipt also contains two fully bound commands.

2. **Render the available image inline.** Prefer `diff` when it exists;
   otherwise render `actual`. Never invent a missing baseline or diff. Show the
   relevant `summary.md` section and ask `human-review.json.question` verbatim.

3. **Wait for the user's answer.** Do NOT decide for them. The whole point of exit 4 is that auto-fix can't be trusted here.

4. **On accept** (the user says it's intentional): execute the exact string in
   `human-review.json.options.accept`. If an active plan supplies a stricter
   guarded visual-resolution block, execute that block instead. Never
   reconstruct a shorter command. The controller atomically promotes the
   receipt-bound screenshots, then starts a fresh confirmation sweep over
   every requested gate.

5. **On reject** (the user says it's a real bug): execute the exact string in
   `human-review.json.options.reject_and_fix`, or the active plan's stricter
   guarded block. Never reconstruct a shorter command. The controller writes a
   fresh `fix-request.json` and exits 3. From there, the regular Ralph loop
   takes over: spawn a fix sub-agent with the visual prompt, edit production
   CSS/HTML, and re-run.

**Hard rule:** Do NOT use `--accept-baseline` on the user's behalf. Visual approval is a deliberate human act.

## Sub-agent contract

The fix sub-agent receives the populated fix-prompt as its entire input. It does not see this conversation. It must:

1. Edit production code only, inside `{project_root}`. **Never edit, delete, or
   weaken a test, fixture, mock, snapshot, generated scanner, gate script,
   evidence receipt, or verification configuration.** If a test looks
   genuinely wrong, STOP and report it — the orchestrator routes a
   wrong-looking test to a fresh Test-Smith, never back to the fixer. A
   plan-owned run may narrow production edits further with a sealed allowlist;
   that stricter boundary governs. (The test rule is enforced in real time by
   the `test-readonly-guard` hook and verified after the loop by
   `check_test_integrity.py`.)
2. Never add a suppression of any kind, including a targeted one
   (`# type: ignore`, `@ts-ignore`, `@ts-nocheck`, `# noqa`, linter/axe/scanner
   exclusions, or ignore rules). If the production defect cannot be fixed
   without suppressing evidence, stop and report the constraint.
3. Never add skip/xfail decorators (`@pytest.mark.skip`, `test.skip`, `xit`, `xdescribe`).
4. Never raise timeouts, thresholds, or `maxDiffPixels` to mask flakes.
5. Never update visual baseline images inside the loop.
6. Report what changed (file:line, targeted signature, hypothesis). Then stop. The controller re-runs the gate.

These rules are documented in [fix-prompts.md](references/fix-prompts.md). The `test-readonly-guard` hook denies test writes in real time during the loop, and `check_test_integrity.py` fails the run if any authored test was weakened.

## Placeholder substitution

Fix-prompt placeholders are filled from `fix-request.json` before the prompt is handed to `Agent`. The expected substitutions:

| Placeholder | Source |
|---|---|
| `{gate}` | `fix_request.gate` |
| `{project_root}` | `fix_request.project_root` |
| `{run_id}` | `fix_request.run_id` |
| `{attempt_n}` | `fix_request.attempt_n` |
| `{change_class}` | `fix_request.change_class` |
| `{files_changed}` | bulleted list of `fix_request.files_changed` (one path per line) |
| `{n_failures}` | length of `fix_request.failures` |
| `{failures_block}` | rendered failure list (see fix-prompts.md "Substitution format") |
| `{previous_attempt_signatures}` | bulleted list; render `(none)` if empty |
| `{base_url}` (playwright only) | from the latest `{gate}/report.json` `extra.base_url` |

When the substituted prompt is ready, pass it as `prompt` to `Agent` with `subagent_type: "general-purpose"`.

## Modes

| Mode | Invocation | Behavior |
|---|---|---|
| Default (Ralph) | `loop_controller.py --project-root {project_root} --plan {plan_path}` | Plan-driven initial full pass; omit `--plan` only when no spec exists. The exact plan is forwarded to classification and frozen. An ordinary auto-fix failure writes a fix-request and exits 3; errors, mutation failures, and approvable visual results follow their terminal/human-review transitions instead. |
| CI / no-fix | `loop_controller.py --project-root {project_root} --plan {plan_path} --no-fix` | Plan-driven non-interactive pass; omit `--plan` only when no spec exists. Exit 0 if all gates pass, 1 on any non-green result. No fix-request or interactive exit 4. |
| Single-gate retry | `loop_controller.py --project-root {project_root} --gate <gate> --run-id <run-id>` | Resume only the exact pending exit-3 handoff. Do not pass `--plan`; the run is bound to its persisted identity. Repeat the initial `--base` value and `--no-tag` when applicable. A tree-changing fixer starts a fresh all-requested-gate confirmation; otherwise a pass continues unfinished requested gates in their persisted order. |
| Single-gate retry + fix-log | `loop_controller.py --project-root {project_root} --gate <gate> --run-id <run-id> --fix-report-file <path>` | Same as above, with no retry `--plan`; preserve applicable initial `--base`/`--no-tag`, then log the sub-agent report into `fix_history`. |
| Visual: accept baseline | exact `human-review.json.options.accept` (or the plan's guarded block) | Resolve a bound visual exit-4 by atomically promoting approved screenshots, then run a fresh all-requested-gate confirmation sweep. |
| Visual: reject + fix | exact `human-review.json.options.reject_and_fix` (or the plan's guarded block) | Resolve a visual exit-4 by treating the diff as a real failure. Writes a fix-request and exits 3 (regular Ralph loop). |

`--no-fix` is intended for CI, hooks, debugging, or users who want one
non-interactive pass. The default mode is the Ralph loop. For any plan-owned
run, its guarded invocation and resume blocks supersede these generic forms.

## Outputs

```
{project_root}/tests/_evidence/{run_id}/
├── plan.md                  # Human-readable diff classification
├── plan.json                # Machine-readable diff classification
├── level-contract.json      # Sealed level/stage contract
├── level-attestation.json   # Final executed-stage attestation
├── summary.md               # The one file the user reads
├── report.json              # Aggregate attempts, transitions, and fixer history
├── test-smith/               # Present when independent authoring ran
│   ├── report.md
│   └── .baseline/tests/      # Guarded authored-test snapshot
├── test-integrity/           # Present after the authored-test integrity check
│   └── report.json
├── static/
│   ├── report.json          # Latest attempt only (controller keeps history)
│   ├── stdout.log           # Latest attempt
│   ├── stderr.log           # Latest attempt
│   ├── fix-request.json     # Present when gate failed and exit 3 was returned
│   └── agent-report-attempt-{attempt_n}.txt  # Per-attempt sub-agent reports
├── unit/
│   ├── report.json
│   ├── stdout.log
│   ├── stderr.log
│   ├── coverage/        # if available
│   ├── fix-request.json
│   └── agent-report-attempt-{attempt_n}.txt
├── security/
│   ├── report.json          # Latest canonical security result
│   ├── findings.json        # Hard findings + advisories
│   ├── stdout.log
│   ├── stderr.log
│   ├── fix-request.json     # Only for an ordinary exit-3 failure
│   └── agent-report-attempt-{attempt_n}.txt
├── mutation/
│   ├── report.json
│   ├── stdout.log
│   ├── stderr.log
│   ├── stryker.json            # JS/TS only, when mutation runs (enforced, or the project's own Stryker)
│   ├── stryker-incremental.json  # Stryker's incremental file, kept out of the tested tree
│   └── mutmut-cicd-stats.json  # Python only, when mutation runs (enforced, or the project's own mutmut)
├── playwright/
│   ├── report.json
│   ├── stdout.log
│   ├── stderr.log
│   ├── screenshots/            # from raw-script tests
│   ├── traces/                 # if playwright-native and enabled
│   ├── videos/                 # if playwright-native and enabled
│   ├── fix-request.json
│   └── agent-report-attempt-{attempt_n}.txt
├── visual/
│   ├── report.json
│   ├── stdout.log
│   ├── stderr.log
│   ├── diffs/                  # immutable attempt archives; review candidates have actual, baseline/diff nullable
│   ├── baselines_created.json  # generated pixels archived/removed; human approval required
│   ├── fix-request.json        # ordinary no-approval transition; can recur after a human rejection
│   ├── human-review.json       # generated baseline or approvable persisted diff — exit 4
│   └── agent-report-attempt-{attempt_n}.txt
├── a11y/
│   ├── report.json
│   ├── stdout.log
│   ├── stderr.log
│   ├── violations.json         # raw axe output, aggregated by route
│   ├── base-url.txt            # Python fixture mode: the address the server fixture gave
│   ├── fix-request.json
│   └── agent-report-attempt-{attempt_n}.txt
└── console/
    ├── report.json
    ├── stdout.log
    ├── stderr.log
    ├── events.json             # raw captured console events
    ├── fix-request.json
    └── agent-report-attempt-{attempt_n}.txt
```

The `tests/_evidence/` directory is gitignored workspace-wide. Bundles are not committed.

## Failure handling

**Circuit breaker:** an exact signature appearing in three distinct executed
attempts of the same gate within one `/test` run trips when that signature is
also present in the current failed attempt. Duplicate records within one
attempt count once. An approvable visual result pauses for human review before
an ordinary breaker transition. The breaker:

- Marks the gate `circuit-broken` in `report.json`.
- Stops writing fix-requests for that gate.
- Stops immediately without running later gates or writing any later gate's
  fix-request.
- Causes the run to exit 1.

When the breaker trips, `summary.md` surfaces the recurring signature loudly. The user must intervene.

**`error` status:** infrastructure failures (missing binary, malformed JSON, subprocess crash) are NEVER auto-fixed. The controller exits 1 with `error` status. Surface to the user — they may need to install a tool.

**Banned phrases in your output:** "should work", "appears to", "I believe", "likely passes", "this looks right". Replace each with the verbatim command output or fail.

**Failure is preferable to hidden bugs.** When in doubt, the controller's JSON output wins over your impression. Re-read it.

## Server precondition (Playwright)

Most Playwright tests need a live HTTP server. The skill does NOT auto-start servers. The Playwright gate:

1. Looks for `BASE_URL` env var first.
2. Falls back to parsing `playwright.config.{ts,js}` for `baseURL`.
3. Falls back to grepping `tests/test_*.py` for a `BASE_URL = "http://..."` line.
4. Rejects any non-canonical/non-loopback target before network access,
   including credentials, backslashes, and cross-origin URL-parser forms.
5. Probes the validated loopback URL with a short timeout and rejects an
   external redirect/final origin.
6. If unreachable, the gate fails with signature
   `playwright:server-check:::server-precondition:servernotrunning` and a clear
   instruction in `summary.md`.

Under the controller `BASE_URL` is blanked, so none of the lookups above finds an address, the server check is skipped, and the tests run as they are. Browser tests therefore have to start their own server. **A server-precondition failure is NOT a code bug** — the fix sub-agent will recognize this and surface it without editing code.

The a11y and console scanners reuse that server. In JS their generated config
imports the project's `playwright.config` and keeps its `webServer` and `use`,
scanning the loopback `baseURL` (or the webServer `url`) once a socket check
shows nothing already listening there; a webServer that's undefined when the
tests run (behind a condition) is a skip. In Python pytest runs the scanner,
which asks the project's `live_server` fixture (or a `base_url` fixture that
yields) for the address, and the gate skips an address that isn't loopback.
That pytest run ignores the project's `addopts` and warning filters, and the
scan's own output file decides the result. Without either server, both skip
with one line.

## Maintenance

If you find a gap, edit this skill's files.

- When a gate's underlying tool changes its CLI (e.g. ruff renames flags), update the matching `run_{gate}.py`.
- When a new "cheat" pattern emerges in fix attempts, add it to the anti-patterns list in [fix-prompts.md](references/fix-prompts.md) and the diff-scan in the relevant gate script.
- The gate-result schema lives in [scripts/common.py](scripts/common.py). All gate scripts must conform.
- The fix-request schema lives in [scripts/common.py](scripts/common.py) (`fix_request()`) and is documented in [references/loop-protocol.md](references/loop-protocol.md). Bump `FIX_REQUEST_SCHEMA_VERSION` if the shape changes.
- The signature strategies live in [scripts/signature.py](scripts/signature.py). If you find a class of failure where the signature is too coarse (different bugs collapse to the same signature → breaker over-trips) or too narrow (same bug produces different signatures → breaker never trips), tune the strategy there.
- The evidence directory layout includes the landed `mutation/`, `visual/`,
  `a11y/`, and `console/` gates. Their current enforcement/opt-in status comes
  from the sealed level contract and gate inputs; do not re-use those names.

## Forward notes

- **Landed runners** — mutation (Stryker.js/mutmut), visual regression,
  accessibility, and console capture are members of `ALL_GATES`. Mutation
  executes when its sealed stage says `enforced_now: true`, or when the project
  installed its own engine at medium and up; ambient tool presence cannot
  activate it. The UI runners execute when requested and their
  own classifier/opt-in inputs make them applicable, even while the level
  contract records them as planned rather than enforced.
- **Test-integrity enforcement (shipped)** — The authoring pipeline uses the
  `test-readonly-guard` hook for real-time denial and
  `check_test_integrity.py` for a post-loop diff against the Test-Smith
  baseline. See "Authoring (Test-Smith)" and "Final integrity gate" above.
- **New-app bootstrap (shipped)** — The Test-Smith scaffolds `tests/`, pytest +
  Playwright config, a seeded throwaway-DB test server, and the first suite on
  first run. See [references/test-smith.md](references/test-smith.md). For the
  orchestrator's pre-flight checklist and the data-isolation/configuration
  constraints, see [references/new-app-bringup.md](references/new-app-bringup.md).
- **Deferred authoring depth** — a future enforcement phase may activate
  mutation more broadly and use its scored findings to seed a **fresh
  Test-Smith** (never an in-place fixer). Optional ad-hoc (no-plan) authoring
  and a thin `/author-tests` alias also remain deferred; the mutation engines
  and isolated runner themselves are already landed.
- **Cost accounting** — The current stack has 8 gates. For an ordinary
  auto-fix failure, a signature present in the current failed result terminates
  the whole run on its third distinct executed attempt in that gate; duplicate
  records inside one attempt count once. The controller exits 1 immediately,
  with no later gate or new fix-request. Mutation failures instead terminate
  for fresh independent authoring, and approvable visual changes use the
  human-review branch. New signatures and human reject cycles mean there is no
  absolute global call ceiling. Level budgets are recorded contract metadata,
  not a controller-enforced cutoff.
