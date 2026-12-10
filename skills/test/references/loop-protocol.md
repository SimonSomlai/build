# Ralph Loop Protocol

> The contract between Claude (orchestrator) and the Python `loop_controller.py` (worker). SKILL.md compresses this into prose; this file is the canonical reference.

---

## Actor model

Three actors, three responsibilities:

- **Claude (orchestrator)** — the in-session agent the user is talking to. Runs the controller via `Bash`, reads exit codes, reads `fix-request.json`, spawns sub-agents via the `Agent` tool, re-invokes the controller. Never edits code directly during a `/test` run.

- **`loop_controller.py` (worker)** — pure Python. Runs gates, captures structured JSON, writes `fix-request.json` when a fix is needed, exits with a coded status. CI-runnable. Programmatic. Never invokes sub-agents itself.

- **Fix sub-agent (fixer)** — spawned by Claude via the `Agent` tool with a per-gate prompt from `fix-prompts.md`. Edits code in the project under test. Returns a short report. Forked context — does not see the parent conversation.

The pattern: Python writes structured handoff JSON → Claude reads and spawns
the sub-agent → Claude re-invokes Python with the same `--project-root`, the
bound `--gate`/`--run-id`, and applicable initial `--base`/`--no-tag` flags →
loop. A plan-owned guarded block supersedes this generic description.

---

## Exit codes

`loop_controller.py` exits with one of:

| Code | Meaning | Claude's next action |
|---|---|---|
| `0` | All requested gates passed or legitimately skipped. The tag is eligible to move only when tagging is enabled and at least one gate passed. | Read `summary.md`; if a plan owns the run, complete its post-gate integrity/provenance/finalization blocks before declaring done. |
| `1` | Terminal failure: circuit breaker, `error` receipt, missing/tampered classification identity, mutation reauthor requirement, or promotion/confirmation failure. | Read `summary.md` to the user (if the classifier stopped before any gate, there is none and the reason is on stderr). Surface what's stuck. Do NOT spawn a fix sub-agent or run later gates. |
| `2` | Invalid invocation or unsafe/mismatched resume precondition. | Correct the invocation or explicitly recover state. Do not spawn a fixer or run later gates. |
| `3` | An ordinary auto-fix gate failed and a fix-request was written. | Read the named gate's `fix-request.json`. Spawn the authorized fix sub-agent per `fix-prompts.md`, then use the exact project root and applicable initial `--base`/`--no-tag` flags when re-invoking. |
| `4` | A gate (currently only `visual`) needs human review. `human-review.json` was written. | Read the bound receipt, render each `diff` or else its `actual`, and ask its `question` verbatim. On accept/reject execute the exact corresponding `options` command, unless a plan supplies a stricter guarded block. |

The `--no-fix` mode is non-interactive: it exits 0 on full green and 1
on any non-green gate result, including a visual result that would request
human review in default mode. It writes no fix-request and never exits 3 or 4.

---

## State machine

```
                ┌──────────────┐
                │   /test      │ ← user invokes
                └──────┬───────┘
                       │
                ┌──────▼───────┐
                │  Full-pass   │ classify → run requested gates in order
                │  (Step 0)    │ pass/skip → continue
                └──────┬───────┘
                       │
       ┌───────────────┬───────────────┬────────────────────────┐
       │               │               │                        │
   all green      auto-fix fail   visual review         error / mutation fail /
    exit 0            exit 3          exit 4             breaker / confirmation
       │               │               │                     exit 1
       ▼               ▼               ▼                        │
   summary       read request      wait for human                ▼
                 spawn fixer       accept or reject       terminal summary;
                 re-invoke              │                 no later gate/fixer
                       │                 │
                       └────────┬────────┘
                                ▼
                     retry named gate; on pass, either continue
                     unfinished gates (unchanged tree) or confirm
                     every requested gate (changed tree / acceptance)
```

---

## Detailed protocol

### Step 0 — First invocation

`{python}` is the project's own interpreter: `{project_root}/.venv/bin/python` when the project has a venv with its test tools, else `python3` (see SKILL.md).

```
$ {python} "<skill dir>/scripts/loop_controller.py" --project-root {project_root} --plan <exact-plan-path>
```

Add an explicit `--base <git-ref>` for already-committed scope and `--no-tag`
when tag movement is not authorized. Preserve either option on every resume.
Omit `--plan` only when no spec drives the run. On an initial full pass, the
controller forwards the exact plan path to classification and freezes its
identity; retries do not accept a replacement plan and remain bound to that
persisted identity.

Controller:
1. Generates `run_id`.
2. Creates `tests/_evidence/{run_id}/`.
3. Runs `classify_diff.py` → writes `plan.md`, `plan.json`.
4. By default iterates `[static, unit, security, mutation, playwright, visual, a11y, console]`.
   An explicit `--gates` value must be a nonempty, unique, known subset; its
   requested order is persisted for retries and confirmation.
5. For each gate, apply its own sealed applicability contract, then run
   `run_{gate}.py` and capture `{gate}/report.json`. Most gates consume the
   project classifier; security reconstructs repo-wide scope, and mutation
   also consumes the level contract. The canonical plan/contract hashes and
   linkage are frozen in `classification_identity` before the first gate and
   revalidated before every launch. Record only a contract-authorized skip.
6. On the first non-pass result:
   - `error` → write the terminal summary and immediately exit 1.
   - mutation `fail` → require fresh independent Phase-A authoring and
     immediately exit 1; no production fixer is authorized.
   - `awaiting-human` visual result → write the bound human-review receipt and
     exit 4.
   - ordinary auto-fix `fail` → write
     `{evidence_dir}/{gate}/fix-request.json`, aggregate partial results, and
     exit 3.
7. If all requested gates pass or legitimately skip, write the summary and
   exit 0. Move `test/last-green` only when tagging is enabled; `--no-tag`
   leaves it unchanged.

### Step 1 — Claude reads fix-request.json

```json
{
  "version": "1",
  "gate": "playwright",
  "run_id": "2026-05-15T1430-abc123",
  "attempt_n": 1,
  "project_root": "/abs/path",
  "evidence_dir": "/abs/path/tests/_evidence/2026-05-15T1430-abc123",
  "change_class": "frontend-only",
  "files_changed": ["static/js/leads.js"],
  "failures": [
    {
      "name": "tests/test_leads_postcall.py::test_reject_modal_opens",
      "detail": "Timeout 30000ms exceeded waiting for locator '#reject-modal-confirm'",
      "location": "tests/test_leads_postcall.py:148",
      "signature": "playwright:raw-script:tests/test_leads_postcall.py::test_reject_modal_opens:timeout",
      "artifact": "playwright/screenshots/test_reject-failed-1.png"
    }
  ],
  "fix_prompt_template": "references/fix-prompts.md#playwright",
  "previous_attempt_signatures": [],
  "generated_at": "2026-05-15T14:30:00+00:00"
}
```

### Step 2 — Claude builds the fix-agent prompt

1. Read `<skill dir>/references/fix-prompts.md`.
2. Find the `## {gate}` section.
3. Substitute placeholders:
   - `{project_root}` ← fix-request.project_root
   - `{run_id}` ← fix-request.run_id
   - `{attempt_n}` ← fix-request.attempt_n
   - `{change_class}` ← fix-request.change_class
   - `{files_changed}` ← bulleted list, one path per line
   - `{n_failures}` ← len(fix-request.failures)
   - `{failures_block}` ← rendered failure list (see `fix-prompts.md` Substitution Format)
   - `{previous_attempt_signatures}` ← bulleted list
   - `{base_url}` (playwright only) ← from the gate's report.json `extra.base_url`

### Step 3 — Claude spawns the fix sub-agent

```
Agent(
  description: "Fix <gate> failure (attempt <number>)",
  subagent_type: "general-purpose",
  prompt: <populated template>
)
```

The sub-agent edits files. Returns a short report.

### Step 4 — Claude saves the sub-agent report

Write the sub-agent's return message to:

```
<evidence-dir>/<gate>/agent-report-attempt-<number>.txt
```

### Step 5 — Claude re-invokes the controller

```
$ {python} "<skill dir>/scripts/loop_controller.py" \
    --project-root {project_root} \
    --gate <copy fix-request.gate exactly> \
    --run-id <copy fix-request.run_id exactly> \
    --fix-report-file <absolute saved-agent-report path>
```

Repeat the initial invocation's exact `--base` value, if one was supplied, and
repeat `--no-tag` if it was supplied. Do not pass `--plan` on a retry: the
persisted classification/plan identity is authoritative. When a plan owns the
run, its complete guarded resume block supersedes this generic command.

Controller:
1. Loads existing `{evidence_dir}/report.json` and `plan.json`; validates the
   exact persisted requested-gate scope and pending exit-3 request. Terminal,
   stale, wrong-gate, empty, duplicate, or unknown scope is refused with exit 2.
2. Appends the prior `fix_history` entry (using `--fix-report-file`). A fixer
   report or changed tree begins a fresh confirmation generation and resets
   every originally requested gate for a current-tree receipt.
3. Re-runs the named gate.
4. Stamps signatures on new failures.
5. A signature in the current failed result trips on its third distinct
   executed attempt in this gate; duplicate records inside one attempt count
   once. On that attempt, mark
   `final_status: "circuit-broken"`, write no fix-request, and immediately exit
   1. Do not run a later gate.
6. If the gate now passes, continue only the unfinished gates, in the exact
   persisted `requested_gates` order. A fresh confirmation runs every requested
   gate in that same persisted order. The sequence `[static, unit, security,
   mutation, playwright, visual, a11y, console]` is only the initial default
   when no explicit `--gates` ordering was supplied (and the legacy fallback
   when an old aggregate lacks `requested_gates`). Cascade until another result
   requests an allowed transition or all requested gates pass.
7. A new ordinary auto-fix failure writes a new `fix-request.json` and exits 3.
   A mutation failure, gate `error`, or promotion/confirmation failure is
   terminal exit 1; an approvable visual result is exit 4.

### Step 6 — Termination

Eventually one of these happens:

- All requested gates pass or legitimately skip → controller exit 0. This is
  controller-green only: when a plan owns the run, Claude must complete its
  post-gate integrity, provenance, and durable-publication blocks before any
  done claim or cleanup.
- A gate circuit-breaks → immediate exit 1; no later gate or fixer request runs.
- A gate returns `error` → immediate exit 1; Claude surfaces the infrastructure problem.
- The frozen plan/level-contract identity is missing, malformed, or changed →
  immediate exit 1 before another gate, fixer, promotion, or tag action.
- Mutation requires independent reauthoring, or visual promotion/confirmation
  fails → immediate exit 1 with the recorded recovery requirement.
- An approvable visual change needs a human decision → exit 4; the run remains
  unresolved until the guarded accept/reject transition completes.

---

## Human-review branch (visual gate)

The visual gate has fix mode `fix-once-then-confirm` instead of `auto-fix`:

1. An ordinary first visual diff writes a regular `fix-request.json` and exits
   3. A newly generated baseline already has approvable pixels, so it may enter
   the bound human-review state immediately instead.
2. Claude spawns a fix sub-agent. The sub-agent reads the archived image when
   one exists, otherwise uses the structured failure detail, then edits only
   production code and reports.
3. Claude re-invokes with the same `--project-root`, the receipt's gate/run-id,
   and applicable initial `--base`/`--no-tag` flags. A plan-owned guarded resume
   block supersedes this generic description.
4. The controller re-runs the visual gate. If an archived, approvable diff
   persists, it may represent an intentional change.
5. The controller writes `{evidence_dir}/visual/human-review.json` instead of
   another fix-request and exits 4. A repeated failure with no image artifact
   remains an ordinary failure and is never offered as a pixel approval.

### What Claude does on exit 4

1. Read `{evidence_dir}/visual/human-review.json`. It contains:
   - `question` — the prompt for the user
   - `diffs[]` — each with nullable `baseline`, `actual`, and `diff` paths plus
     the corresponding nullable SHA-256 fields; an approvable entry always has
     `actual` and `actual_sha256`
   - `options.accept` — the shell command for "yes, this is intentional"
   - `options.reject_and_fix` — the shell command for "no, this is a bug"
2. Render each `diff` inline when it exists; otherwise render its `actual`.
   Generated/missing-baseline candidates archive only the actual, with
   baseline/diff paths and hashes set to null. Never invent a missing image.
3. Ask `question` verbatim: "Intended change or regression?"
4. On **accept** (intended change), execute the exact string in
   `options.accept`, or the active plan's stricter guarded resolution block.
   Never reconstruct a shorter command. The controller atomically promotes
   only receipt-bound screenshots, then starts a fresh confirmation sweep
   across all requested gates. Any promotion or confirmation failure is
   terminal exit 1.
5. On **reject** (real bug), execute the exact string in
   `options.reject_and_fix`, or the active plan's stricter guarded resolution
   block. Never reconstruct a shorter command. The controller writes a fresh
   `fix-request.json` and exits 3, then Claude spawns a regular production
   fixer.

This design comes from the synthesis Section 6 finding that agents have a strong tendency to mask visual diffs (shrink fonts, raise thresholds, add `mask` regions) instead of fixing them. Asking the human is the only safe terminator for the loop.

---

## Circuit breaker semantics

**Trigger:** a signature present in the current failed result is now in its
third distinct executed attempt of the same gate within this `/test` run.
Duplicate failure records in one attempt contribute one strike.

- Per-gate, per-run. Crossing gates or crossing runs does NOT count toward the breaker.
- Signature comparison is exact-string equality. The signature strategy already normalizes (line-banding, path-relativization) so superficial drift doesn't reset the count.
- A generated baseline or otherwise approvable visual diff enters the bound
  human-review state before an ordinary breaker transition; a no-artifact
  visual failure remains on the ordinary failure/breaker path.

**On trip:**

- The gate's `final_status` becomes `"circuit-broken"`.
- No new fix-request is written.
- No later gate runs and no later fix-request is written.
- Top-level run `status` becomes `"fail"` and the controller exits 1 immediately.

**Tuning:** if you find the breaker tripping on legitimately hard problems, the signature is probably too coarse — split it. If it lets too many lying-agent loops run for too long, the signature is too narrow — collapse line numbers further.

---

## State persistence

Single source of truth for loop state: `{evidence_dir}/report.json`. Key fields:

```json
{
  "run_id": "...",
  "started_at": "...",
  "ended_at": null,
  "status": "in-progress",
  "requested_gates": ["static", "unit"],
  "classification_identity": {
    "plan_sha256": "...",
    "level_contract_sha256": "...",
    "level_contract_seal": "...",
    "level": "medium",
    "baseline": "...",
    "head_commit": "...",
    "project_root": "/absolute/project/root"
  },
  "plan": {},
  "confirmation_sweep": {
    "status": "not-required | in-progress | invalidated | pass | fail"
  },
  "gates": {
    "static": {
      "attempts": [
        {
          "attempt_n": 1,
          "result": {
            "status": "fail"
          }
        }
      ],
      "signatures_seen": ["static:ruff:api.py:120-124:e501"],
      "final_status": null,
      "fix_history": [
        {
          "after_attempt_n": 1,
          "agent_report": "...",
          "logged_at": "...",
          "report_file": "/absolute/evidence/path/agent-report-attempt-1.txt"
        }
      ]
    }
  }
}
```

Ordinary gate results use only canonical `status` values: `pass`, `fail`,
`skip`, or `error`; they do not carry `canonical_status`. Only the controller's
visual human-review projection changes `status` to `awaiting-human` and adds
`"canonical_status": "fail"` to preserve the underlying gate verdict.
Top-level `status` may be `in-progress`, `pass`, `fail`, `awaiting-human`, or
`failed-requires-independent-reauthoring`. Gate `final_status` is a real JSON
null while pending, then a terminal status such as `pass`, `fail`, `skip`,
`error`, `awaiting-human`, or `circuit-broken`.

Every accepted resume reads this on entry, validates the frozen plan/contract
identity and transition preconditions, then mutates and writes it. An exit-2
refusal occurs before gate/promotion work and leaves the report unchanged.
Never trust in-memory state across invocations.

When a guarded plan owns the evidence state, use its complete guarded invoke,
resume, visual-resolution, cleanup, and publication blocks. The abbreviated
commands in this generic reference do not supersede plan-owned state checks.

---

## What Claude must NOT do

- **Do NOT manually edit code in the orchestrator role.** Edits happen only inside the forked sub-agent. The orchestrator reads, runs, and reports.
- **Do NOT spawn a fix sub-agent on `error` status.** Errors are infrastructure (binary missing, JSON malformed) — escalate to the user. Auto-fix only targets `fail`.
- **Do NOT skip the controller re-invocation after a sub-agent reports success.** The agent's claim doesn't count; the gate result does. Even if the agent says "fixed it," re-run the gate and let the JSON vote.
- **Do NOT change `loop_controller.py` arguments to bypass the breaker.** If the breaker trips, surface it. The breaker exists to prevent the lying-agent pattern.

---

## What `loop_controller.py` must NOT do

- **Do NOT invoke sub-agents itself.** That's Claude's job — the controller is pure Python and must remain CI-runnable.
- **Do NOT auto-skip on persistent failures.** Ordinary no-approval failures
  use the fix-request/breaker path. Gate errors, mutation reauthoring,
  promotion/confirmation failures, and visual human review have their explicit
  terminal or paused transitions; none may be converted into a skip.
- **Do NOT mutate test files**, except for an exact human-approved visual
  baseline promotion through the guarded atomic accept path.
- **Do NOT modify the `test/last-green` tag unless all gates pass and tagging
  is enabled.** Partial green is not green, and `--no-tag` must be honored.

---

## Mode summary

| Mode | Invocation | Behavior |
|---|---|---|
| Default (Ralph) | `loop_controller.py --project-root {project_root} --plan <exact-plan-path>` | Plan-driven initial full pass; omit `--plan` only without a spec. The controller forwards and freezes the exact plan identity. Ordinary auto-fix failures exit 3; terminal/human-review transitions retain their canonical exits. |
| CI / no-fix | `loop_controller.py --project-root {project_root} --plan <exact-plan-path> --no-fix` | Plan-driven non-interactive pass; omit `--plan` only without a spec. Exit 0 if all gates pass, 1 on any non-green result. No fix-request or interactive exit 4. |
| Single-gate retry | `loop_controller.py --project-root {project_root} --gate <gate> --run-id <run-id>` | Resume only a matching pending exit-3 request. Do not pass `--plan`; persisted identity governs. Repeat the initial invocation's exact `--base` value and `--no-tag` when applicable; changed-tree retries confirm all requested gates, otherwise continue unfinished gates in persisted order. |
| Single-gate retry + fix-report | `loop_controller.py --project-root {project_root} --gate <gate> --run-id <run-id> --fix-report-file <path>` | Same as above, preserving the applicable initial `--base`/`--no-tag`, plus log the sub-agent report into `fix_history`. |
| Visual: accept baseline | exact `human-review.json.options.accept` (or plan guarded block) | Atomically promote receipt-bound screenshots, then begin a fresh confirmation sweep over all requested gates. |
| Visual: reject + fix | exact `human-review.json.options.reject_and_fix` (or plan guarded block) | Reject the diff, write a regular `fix-request.json`, and exit 3 for a production fixer. |

---

## Maintenance

If you find a gap, edit this file.

When a new gate is added, update `ALL_GATES`, the exact ordered lists, and the
state-machine diagram here. Exit codes stay the same unless the transition
contract deliberately changes.

When the fix-request schema changes, bump `version` in `common.py:FIX_REQUEST_SCHEMA_VERSION` AND update the JSON example in this file.

If a new exit code is needed (e.g. exit 4 = "need user input"), add a row to the exit-codes table here AND update SKILL.md's "Loop body" prose.
