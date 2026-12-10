# House rules

> The rails for any dispatched agent, dispatcher or LEAD running a sprint or a loop from the build plugin. These are law, in whatever repo the work lands.

**Created:** 2026-07-16
**Revised:** 2026-11-20, as a standalone house rules page. The app-specific rules live in each target repo's own `CLAUDE.md`.

---

## Read this first

This page is required reading item #1 in every dispatcher and agent brief. Read it before the roster, before the templates, before a single line of code.

It **supersedes** any Agent Dispatch default it addresses. Where a base doc (`dispatch-styles.md`, `workflow.md`, the templates) says one thing and this page says another, this page wins. The base docs still govern everything this page is silent on.

Why a house rules page instead of editing the base docs: the base fork stays clean and upgradeable, and the house law lives in one place that a brief can point at.

### Where the app's own rules live

Each target repo's `CLAUDE.md` carries the rules for its apps: how to test them safely (the throwaway seams), what never to touch, what costs money, and its conventions (routing, schema, tenancy, design system). Those rules bind every agent exactly as if they were written on this page. Read the `CLAUDE.md` at the root of the repo the work lands in, and the one inside the app's folder when there is one. If neither says how to test an app safely, the dispatcher asks the operator at the first stop instead of guessing.

Single-agent coding discipline (match the codebase, no over-engineering, every error path handled, comments only for why) lives in the `build-discipline` skill, which `build:build-executor` preloads.

### What each rule replaces

| This rule | Supersedes |
|---------------|------------|
| Verify only through the throwaway seams the target repo's `CLAUDE.md` names | Any generic `[build command]` / `[test command]` in the templates |
| Explicit-pathspec commits, worktree-per-agent, ff-only onto main | Agent Dispatch's default branching and merge assumptions |
| Sprint artifacts in `plans/<date>-<title>/` | The `sprint-XX/` artifact locations in the templates |
| Professional intensity fixed, plain prose | The Maximum Intensity default in `dispatch-styles.md` |
| Worker agents default to Opus (or Sonnet, or Codex), with the model always passed explicitly | Any model left to the dispatcher's discretion |

---

## Git model

History on `main` is linear. No merge commits on `main`, ever. The branch topology that keeps it that way:

- Every sprint gets one **integration branch** (`sprint/<date>-<title>`), cut off `main`, checked out in its own worktree (`../wt-integration`). LEAD merges and rebases there; the operator's own checkout stays on `main` for the whole sprint.
- Each agent branch roots off that integration branch, not off `main`.
- LEAD merges agent branches into the integration branch in merge order, building and testing between each.
- The integration branch lands on `main` via `git merge --ff-only`, run from the operator's checkout, after a rebase onto `main` in its worktree. The rebase is what flattens the integration branch's internal merge commits and picks up anything that landed on `main` during the sprint, so the fast-forward stays linear.

Commits are **by explicit pathspec only**:

- `git commit -m '<subject>' -- <files>`. Never `git add -A`, never `git commit -a`.
- A new file needs `git add -N <file>` first so the pathspec sees it.
- Free text goes in single quotes, with each `'` in it written as `'\''`. Inside double quotes the shell runs backticks and eats `$`.
- If the repo has a pre-commit hook that blocks a pre-staged index, it fires inside worktrees too. Agents never bypass it.

**Merge order of record:** the annotated order in [`agents/README.md`](agents/README.md) is canonical. The sequence in the worked example below mirrors it, but if the two ever disagree, `agents/README.md` is the source of truth.

### Worked landing example

```bash
# 0. Cut the integration branch off main and give it its own worktree. Your own
#    checkout stays on main for the whole sprint.
git switch main
git pull --rebase --autostash
git branch sprint/2026-07-16-<title>
git worktree add ../wt-integration sprint/2026-07-16-<title>
#    Link each app's git-ignored .venv into it, and have git ignore the link: a
#    `.venv/` ignore rule matches only a directory, and /test stops on an untracked symlink.
ln -s "$PWD/apps/<name>/.venv" ../wt-integration/apps/<name>/.venv
grep -qx '.venv' "$(git rev-parse --git-common-dir)/info/exclude" || echo '.venv' >> "$(git rev-parse --git-common-dir)/info/exclude"

# 1. One worktree per dispatched agent, each branch rooted off the integration branch.
git worktree add ../wt-data     -b agent/data     sprint/2026-07-16-<title>
git worktree add ../wt-backend  -b agent/backend  sprint/2026-07-16-<title>
git worktree add ../wt-frontend -b agent/frontend sprint/2026-07-16-<title>
# ...one per agent in the sprint

# 2. Inside each worktree the agent commits ONLY its own files, by explicit pathspec.
#    A brand-new file needs an intent-to-add first so the pathspec picks it up.
git add -N apps/<name>/app/routers/discovery.py
git commit -m 'feat(<name>): discovery router' -- \
  apps/<name>/app/routers/discovery.py \
  apps/<name>/migrations/20260716T1200_discovery.sql
#    Never git add -A. Never git commit -a.

# 3. In the integration worktree, LEAD merges agent branches in the merge order of
#    record, running the app's tests between each merge. RED TEAM does not merge; its
#    findings gate the land (see below). The test command is the app's own, from its
#    CLAUDE.md (here a pytest suite against a temp database), written out on every line.
#    Step 4's rebase drops every merge commit. A conflicted merge is finished with
#    `git commit --no-edit`; a fix of LEAD's own goes by explicit pathspec,
#    `git commit -m '<subject>' -- <files>`, because that commit does reach main.
#    Each line runs in a subshell, so the shell itself stays in your own checkout.
(cd ../wt-integration && git merge --no-ff -m 'merge agent/data' agent/data && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/infra' agent/infra && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/qa' agent/qa && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/design' agent/design && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/services' agent/services && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/backend' agent/backend && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)
(cd ../wt-integration && git merge --no-ff -m 'merge agent/frontend' agent/frontend && apps/<name>/.venv/bin/python -m pytest apps/<name>/tests -q)

# 4. Land on main with a linear history: rebase in the integration worktree, then
#    fast-forward main from your own checkout.
(cd ../wt-integration && git rebase main)
git merge --ff-only sprint/2026-07-16-<title>
git push origin main

# 5. Clean up the worktrees.
git worktree remove ../wt-integration
git worktree remove ../wt-data
git worktree remove ../wt-backend
git worktree remove ../wt-frontend
```

Merge commits on the integration branch are fine (that's what `--no-ff` in step 3 produces). The rebase in step 4 is what guarantees they never reach `main`.

---

## Verification

Verify only through the throwaway seams. Never touch a live surface.

- The app's own tests, run the way its `CLAUDE.md` says, against a throwaway database or a temp folder.
- A smoke boot, if the app has one, on a random free port against a throwaway database.

**Never** write to a live port, a live database or a live box, and never use a live key. If you think you need a live surface to verify, you're verifying wrong: point the app's database or data folder at a temp dir instead.

This replaces the generic `[build command]` / `[test command]` placeholders in the templates. In a sprint those placeholders resolve to the app's own tests and the seams its `CLAUDE.md` names, nothing else.

### The /test handoff

`/test` is the final independent gate, and it runs regardless of what QA or RED TEAM did in their waves. Once LEAD has merged every agent branch into the integration branch and rebased it onto `main`, the operator runs `/test` against that rebased branch **before the ff-only land and push** (and therefore before any deploy). Ff-only means the rebased branch is byte-identical to what `main` becomes, so testing pre-push is the same verification with none of the risk of publishing a defect to the shared `main` other machines pull; if `/test` finds something, fix on the branch and nothing broken ever reaches remote. Passing QA's wave-1 tests and clearing RED TEAM does not skip it.

RED TEAM findings rated CRITICAL or HIGH block the land, as usual. LEAD does not fast-forward `main` while a CRITICAL or HIGH is open.

---

## Agent conflict prevention

Several agents work on the same codebase at once. These rules stop them breaking each other.

### Territory is law

- You modify ONLY files in your declared territory.
- You read anything for context. Reading doesn't violate territory.
- If you need a change in another agent's territory, document it in "Issues for Other Agents" in your completion report.
- Shared files (`package.json`, `go.mod`, `pyproject.toml`, `app.module.ts`) are LEAD's responsibility.

### Import boundaries

- Import FROM other territories: allowed (a read-only dependency).
- Modify files IN other territories: never.
- Add exports TO other territories: never. Document the need instead.

### Interface contracts

When your code depends on another agent's work:

1. **Check if the interface exists.** If the function or type is already defined, use it as-is.
2. **If it doesn't exist yet,** code against the expected interface from the task doc, and add a clear comment noting the dependency.
3. **Never stub another agent's work.** Don't write placeholder implementations in their territory.

### Build verification and the BLOCKED rule

After completing all chains, every agent runs the app's build (if it has one) and its tests, through the seams above. The build must succeed with the rest of the code, and every existing test must still pass.

If the build fails because of another agent's incomplete work (Wave 1 against Wave 2 timing), document the dependency and mark the chain BLOCKED. Don't hack around it.

### Quick checklist

Before reporting completion, every agent verifies:

- [ ] Code matches the codebase's conventions (naming, patterns, style)
- [ ] No unnecessary abstractions or utility functions
- [ ] No code outside the assigned territory
- [ ] All error paths handled
- [ ] No swallowed errors or TODO placeholders
- [ ] Architectural patterns followed (handler, service, store, or whatever the codebase uses)
- [ ] The build passes
- [ ] The tests pass
- [ ] Completion report filled out completely

---

## Artifact placement

Sprint artifacts live next to the plan set they execute, in `plans/<date>-<title>/` in the repo the sprint runs from:

- `DISPATCH.md`, agent briefs, activation prompts, completion reports, RED TEAM findings.
- Never inside the build plugin.

The plugin's `references/dispatch/` folder is methodology only: the reusable fork, its house rules, templates and guides. A running sprint's paperwork never lands there.

---

## Model policy

Worker agents default to **Opus**, the current release, never a pinned version number. Development workers (loop executors, `/implement` builds, sprint agents launched through the Agent tool) run it at high effort: dispatch `subagent_type: build:build-executor`, or `general-purpose` with `model: opus` where that type isn't listed. **Sonnet** is fine for small, well-specified work, and **Codex** when the work is dispatched externally.

**Pass the model explicitly.** A launch tool with its own default model (Orca's, for one) gets the model passed explicitly, so a worker never inherits a default by accident. Stamp whichever model actually ran on the queue row, as always.

---

## Prose style

Dispatch intensity is fixed at **Professional**. The Maximum Intensity default in `dispatch-styles.md` does not apply. Professional is:

```
This must be production-ready on first delivery. No placeholders. No TODOs.
Complete, working, tested code or a clear blockers report. Execute now.
```

These rules govern all authored prose in a sprint, including agent briefs, completion reports and commit messages:

- No em dashes. Use commas, periods, or parentheses.
- No AI-slop vocabulary: robust, seamless, leverage, delve, comprehensive, and the rest of that family.
- Use contractions.
- Vary sentence length.
- Be specific.

A brief or report that reads like generic AI output is a defect, same as a failing test.

---

## Safety

- **The target repo's `CLAUDE.md` names what never to touch and what costs money.** Those lines are law for every agent in the sprint.
- **A sprint never deploys.** Landing on `main` is the end of its job. A deploy is the owner's step, after the land.
- **Costs are real.** Agent surfaces get ceilings. Anything that costs money per run is never debug-looped against a live service. Iterate against the throwaway seams instead.

---

**Related Documents:**
- [`agents/README.md`](agents/README.md): roster and the canonical merge order of record
- [`dispatch-styles.md`](dispatch-styles.md): intensity levels (Professional is pinned)
- [`workflow.md`](workflow.md): sprint lifecycle
- The `build-discipline` skill: single-agent coding discipline
