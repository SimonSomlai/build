---
name: dispatch-sprint
description: Compile a plan set into a parallel-agent sprint (waves, chains, per-agent briefs, activation prompts) and stage it for the operator. Plans, stages and commits the paperwork; never runs the sprint.
argument-hint: "<plan-set folder> [scope hint]"
---

# Dispatch Sprint

> Compile a plan set into an Agent Dispatch sprint (waves, chains, per-agent briefs, activation prompts) and stage it for the operator. This is the repo's parallel-agent execution engine, the wide-fan sibling of `/implement`. It plans and stages, and commits only its own paperwork. It never cuts a branch, never touches a live surface, and never activates an agent on its own.

**Created:** 2026-07-16

## Variables

target: $ARGUMENTS (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)
- A `plans/<date>-<title>/` folder path or plan-set name (the set whose `00-overview` you compile).
- Optionally a sprint scope hint after it (which items or tiers this sprint should cover, e.g. "just the hardening items", "P1 only").

Example: `/dispatch-sprint plans/2026-07-16-billing-hardening/ P1 only`

---

## What this command is

The compile step that marries this repo's plan sets to the Agent Dispatch methodology in the build plugin's `references/dispatch/`. You read a plan set that was written for humans (or for `/implement`), decide whether it's even a dispatch job, and if it is, you emit the sprint paperwork Agent Dispatch runs on: a `DISPATCH.md`, one task doc per agent, and one activation prompt per agent. All of it lands in the plan set's own `plans/<date>-<title>/` folder, never inside the plugin.

You do stages 1 through 4. You STOP twice: once after QUALIFY (present the proposal, wait for a go), once after PREFLIGHT (present the finished dispatch plan, wait for approval to activate). You never paste an activation prompt yourself and you never cut a worktree. The operator does that.

If a path below still shows the plugin-root variable unfilled, it means this plugin's installed root: the folder two levels above the one this SKILL.md sits in.
**Required reading before you touch anything (in this order):**

1. `${CLAUDE_PLUGIN_ROOT}/references/dispatch/house-rules.md`: the law for every sprint. It supersedes any Agent Dispatch default it addresses (git model, verification seams, artifact placement, model policy, prose style, safety, agent conflict rules). Everything you generate obeys it.
2. `${CLAUDE_PLUGIN_ROOT}/references/choosing-an-engine.md`: the gate and the engine-selection rule.
3. `${CLAUDE_PLUGIN_ROOT}/references/dispatch/sprint-planner.md`: the methodology you follow (analyze, map territories, discover work, trace, propose, generate).
4. `${CLAUDE_PLUGIN_ROOT}/references/dispatch/agents/README.md`: the roster, the wave structure, and the canonical **merge order of record**.
5. `${CLAUDE_PLUGIN_ROOT}/references/dispatch/templates/` `dispatch.md`, `agent.md`, `activation.md` and `preflight-checklist.md`: the shapes you fill.
6. The target repo's own rules: its root `CLAUDE.md`, the `CLAUDE.md` inside each app the set touches when there is one, and each app's `README.md`. Together they say how to test the app safely, what never to touch, what costs money, and its conventions (routing, schema, tenancy, and the design system doc for FRONTEND and DESIGN work).

**Paths in briefs.** The plugin paths above are already absolute in this text. Copy them into every brief and activation prompt exactly as they appear here. An agent reads its brief long after this command ran, and nothing expands a variable for it then.

---

## Stage 1: QUALIFY (is this a dispatch at all?)

**Goal:** Confirm the work is a wide fan (not a deep chain), confirm the preconditions hold, and present a proposal. Half of qualifying is being willing to say "this is an `/implement` job" and stop.

**Actions:**

1. **Resolve the target.** Turn `$ARGUMENTS` into a concrete plan-set folder. If given a folder path, read its `00-overview.md`. If given a bare name, find the matching `plans/<date>-<title>/`. If the set is the older flat form (`plans/<date>-<slug>-00-overview.md` plus `-01-…`, `-02-…` siblings), treat the `-00-overview` file as the overview and its numbered siblings as the set. Read the overview completely, then skim every numbered phase file. You need the dependency graph, the file-ownership map, the locked decisions, and the per-phase verify language before you can trace anything.

2. **Apply the engine-selection rule** (`choosing-an-engine.md`, "Which engine to use"). Read how the phases relate:
   - **Deep chain** (each phase consumes the previous phase's landed code, phases must run in order, later phases import modules earlier phases create): this is a serial job. Parallel agents would block on each other. **Recommend `/implement plans/<path>` and STOP.** Do not compile. Say why in one or two sentences.
   - **Wide fan** (disjoint territories, phases touch non-overlapping files, independent chains): this is what dispatch is for. Proceed.
   - **Mixed** (a parallel core plus a serial tail): carve the wide-fan subset into this sprint, leave the deep tail for `/implement`, and say exactly which phases go where. Apply the operator's scope hint here.
   - Below roughly a day of parallelizable work, the dispatch overhead isn't worth it. Recommend `/implement` and STOP.

3. **Verify preconditions.** All read-only:
   - **Clean working tree for the affected paths.** Infer the app root(s) the set touches from the ownership map (e.g. `apps/<name>/`), then run `git status --porcelain -- <those paths>`. Not empty means uncommitted work sits in the sprint's blast radius. STOP and report it; the operator lands or stashes it before a dispatch.
   - **House rules read.** Confirm you've actually read `house-rules.md` (item #1 above). It's required reading #1 in every brief you'll write.
   - **App rules found.** Confirm the target repo's `CLAUDE.md` says how to test each touched app safely. If it doesn't, ask the operator in the proposal; never guess a seam.

4. **Draft the proposal** (sprint-planner Phase 5, "Presenting the Proposal" shape): the engine verdict, a two-or-three-sentence read of the plan set, the chains grouped by agent with priorities, the agents needed and why, the wave structure, the risk assessment (merge-conflict zones, the costly seams), and the measurable success criteria lifted from the plans' verify language. Scale the agent count to the work (Stage 2 has the sizing table).

**STOP.** Present the QUALIFY verdict and the proposal. If the verdict is deep-chain, under-a-day, or a failed precondition, this is a hard stop: recommend the alternative and go no further. Otherwise wait for the operator to approve the proposal (they may cut chains, change priorities, or shrink the agent count) before you compile a single document.

---

## Stage 2: COMPILE (plan set into dispatch artifacts)

**Goal:** Emit the sprint paperwork into `plans/<date>-<title>/`, every trace grounded in a real file, every command a real repo command. Follow the templates, but where a template default disagrees with `house-rules.md`, the house rule wins.

Write all of the following **into the plan set's own folder**, never inside the plugin.

### 2a. `DISPATCH.md` (template: `templates/dispatch.md`, with the house rules applied)

- **Header:** theme, date, the plan-set path it compiles from.
- **Sprint goals:** lifted from the `00-overview` success criteria.
- **Execution traces (chains):** one per unit of work, lifted from the phase files' steps and their verify language. Each chain carries `Vector` (entry point, then the functions on the path, then the root cause or, for a feature, the flow it creates), `Signal` (what's broken or missing, with observable evidence), `Fix` (the specific file and site, real `file:line`), `Verify` (the actual repo command that proves it, see §2d), and a P0-P3 priority. Traces name functions and lines, not directories.
- **Wave assignments:** agents per the roster's wave structure (Wave 1 DATA/QA/INFRA/DESIGN, Wave 2 BACKEND/SERVICES, Wave 3 FRONTEND, Wave 4 RED TEAM, Wave 5 LEAD), dropping any agent with no chains. Each agent's focus references the chains it owns.
- **Territory map:** derived from the `00-overview` file-ownership map, refined by the target repo's rules (§2c). Exactly one owner per path.
- **Merge order:** the canonical order in `agents/README.md`, restricted to the agents you actually dispatched. That doc is the source of truth; if the template's order and it disagree, follow the README.
- **Success criteria:** the plans' own verify checks, quoted as pass/fail (an item is done when the plan's check passes).
- **Worktree setup script:** rooted on an integration branch, using the house rules' naming and each app's own virtualenv (§2e). Include the land-on-main sequence and the teardown.

### 2b. Per-agent task docs `agent-<X>-<domain>.md` (template: `templates/agent.md`)

One per dispatched agent. Each must be executable without a follow-up question:

- **Role** with cross-agent context (what this agent builds, who depends on it, who it depends on).
- **Context reading list**, numbered and specific, that always includes: `house-rules.md` (first, by its absolute path), the `build-discipline` skill for single-agent coding rules (by its absolute path, `[BUILD_DISCIPLINE]`, filled from `${CLAUDE_PLUGIN_ROOT}/skills/build-discipline/SKILL.md`), the plan-set files this agent's chains touch, the target repo's `CLAUDE.md` and the touched app's own `CLAUDE.md` and `README.md`, and for a FRONTEND/DESIGN agent the design system doc those name.
- **Files owned:** explicit paths, from the ownership map plus §2c. New files marked `(CREATE)`.
- **Tasks** with IDs (`<X>-01`, `<X>-02`), each with current state, required changes as numbered steps, key details, and its own verify command.
- **Wave organization**, **territory** (CAN modify / DO NOT touch, with agent attribution), and a **verification checklist** of real commands (§2d) ending with the territory check `git diff --name-only <base>..HEAD` (should list only owned files).
- **Commit strategy** and the completion-report path `plans/<date>-<title>/agent-<X>-completion.md`.

### 2c. Territories honor the target repo's rules

When you split the ownership map into agent territories, honor the rules the target repo's `CLAUDE.md` sets for its apps (routing layout, schema, tenancy, shared files). Two rules hold everywhere:

- **A schema change is a new timestamped append-only migration**, never an edit to a shipped one. DATA owns the migration directory (and any parity mirror the repo's `CLAUDE.md` asks for).
- **Exactly one owner per path.** Two agents never own the same file. If a phase hands a file from one agent to another, that's a completion-report blocker, not shared ownership.

### 2d. Verify commands are the app's actual seams (no placeholders)

Every `Verify` line and every checklist command resolves to the app's own tests or a throwaway seam its `CLAUDE.md` names: a test suite against a temp database or temp folder, or a smoke boot on a random free port against a throwaway database. The generic `[build command]` / `[test command]` placeholders from the templates do not survive into your output.

A chain that "needs a live surface to verify" is verifying wrong. Point the app's database or data folder at a temp dir instead. No brief you write ever reaches a live port, a live database, a live box or a live key, including every live endpoint the repo's `CLAUDE.md` names.

### 2e. Worktree naming and each app's virtualenv

Use the house rules' git model, not the template's `sprint-XX`:

- Integration branch: `sprint/<date>-<title>`, cut off `main`, with its own worktree (`../wt-integration`). LEAD merges and rebases there, never in the operator's own checkout, which stays on `main`.
- Agent branches: `agent/<domain>`, each rooted off the integration branch (not off `main`).
- Land: rebase the integration branch onto `main` in its worktree, then `git merge --ff-only` from the operator's checkout. No merge commit ever reaches `main`.
- A Python app runs on its own `apps/<name>/.venv`, which is git-ignored, so a fresh worktree won't have it. The setup script links each touched app's `.venv` from the primary checkout into each worktree, the integration one included (`ln -s "<primary>/apps/<name>/.venv" "<worktree>/apps/<name>/.venv"`). No per-worktree install is needed. An app with no `.venv` yet gets one in the primary checkout first.
- A `.venv/` ignore rule matches only a directory, so git sees each linked `.venv` as an untracked file and `/test` stops on it. The setup script adds a plain `.venv` line to the repo's shared exclude file once, from the operator's checkout: `grep -qx '.venv' "$(git rev-parse --git-common-dir)/info/exclude" || echo '.venv' >> "$(git rev-parse --git-common-dir)/info/exclude"`.

### 2f. Activation prompts `ACTIVATIONS.md` (template: `templates/activation.md`)

One self-contained prompt per agent, each fenced and labeled by wave so the operator copies them wave by wave. Each prompt is the 7-part structure (identity, context, domain, task summary, territory, execution protocol, completion) and additionally, non-negotiably:

- **Required reading #1 is `house-rules.md`**, by its absolute path, before the roster, the templates, or any code.
- **Intensity is Professional**, verbatim:
  > This must be production-ready on first delivery. No placeholders. No TODOs. Complete, working, tested code or a clear blockers report. Execute now.
- **The prose rules in `house-rules.md` apply** to every authored line (briefs, reports, commit messages): no em dashes, no AI-slop vocabulary, contractions, varied sentence length, specific. A brief that reads like generic AI output is a defect.
- **Model policy stated:** the worker runs Opus by default (Sonnet for small, well-specified work, Codex when dispatched externally), per `house-rules.md`. The activation prompt names the model the operator chose.
- **The commit rule, verbatim:** commit only your own files by explicit pathspec (`git commit -m '<subject>' -- <files>`), never `git add -A`, never `git commit -a`; run `git add -N <file>` first for a new file so the pathspec sees it. Free text goes in single quotes, with each `'` written as `'\''`. If the repo has a pre-commit hook, it fires inside the worktree too.
- **The safety rule, verbatim:** verify only through the throwaway seams the repo's `CLAUDE.md` names (the app's own tests against a temp database, a smoke boot on a random free port); never write to a live database, a live port or the live box, and never use a live key; anything that costs money per run is never debug-looped live.

---

## Stage 3: PREFLIGHT (check the generated docs, then STOP for approval)

**Goal:** Run the pre-flight checklist against what you generated, prove every trace and command is real, then hand a finished plan to the operator. You never activate agents.

**Actions:**

1. **Run `templates/preflight-checklist.md`** against the generated docs. Every "Before Dispatching" item must be YES: DISPATCH.md complete, a task doc per agent, execution traces with vectors/signals/fixes/verification, territory boundaries defined, cross-agent context present, activation prompts self-contained with the intensity block and completion requirement.
2. **Ground-truth the traces.** For each chain, open the cited file and confirm the `file:line` is real and the function named actually lives there. A trace that points at a line that doesn't exist is a defect, fix it before you present.
3. **Ground-truth the commands.** Every `Verify` line and checklist command is one of the §2d seams, never a template placeholder, never a live-surface write. Grep your own output for every live endpoint the target repo's `CLAUDE.md` names (ports, hostnames, live database paths), for any curl-the-live-box pattern, and for the bare variable name `CLAUDE_PLUGIN_ROOT` (a brief must carry the absolute path). Zero hits.
4. **Check the scale.** Agent count matches the work (a 3-chain sprint gets 2-3 agents plus LEAD if the merge is non-trivial, not the full nine). Waves respect dependencies. Merge order matches `agents/README.md` for the agents you dispatched.

**STOP.** Present the finished dispatch plan for operator approval: the sprint theme, the agents and waves, the chains, the worktree setup script, the merge-and-land sequence, and the artifact paths. Say plainly that nothing is activated and no branch is cut yet. Wait for approval. **Never paste an activation prompt and never cut a worktree yourself.**

---

## Stage 4: RECORD (on approval, commit it and hand off the landing)

**Goal:** Once the operator approves, commit the sprint paperwork and remind the operator of the exact landing sequence. Only after approval.

**Actions:**

1. **Commit the sprint paperwork** on `main`, before any branch is cut: `DISPATCH.md`, every agent task doc and `ACTIVATIONS.md` in `plans/<date>-<title>/`, by explicit pathspec (`git add -N` first for new files, then `git commit -m '<sprint>: dispatch paperwork' -- <files>`), from the repo's root. Every worktree is cut from the integration branch, and a worktree only sees committed files, so an uncommitted brief never reaches its agent. This is the one commit the command makes.
2. **Remind the operator of the landing sequence** (the full model is `house-rules.md` "Worked landing example"):
   1. Cut the integration branch `sprint/<date>-<title>` off `main` and give it its own worktree, `../wt-integration`; one worktree per agent, each branch rooted off the integration branch (link each touched app's `.venv` into every worktree).
   2. Dispatch wave by wave; each agent commits only its own files by pathspec and writes a completion report.
   3. In `../wt-integration`, LEAD merges agent branches into the integration branch in the merge order of record, running the app's own tests through their seams between every merge. RED TEAM doesn't merge; a CRITICAL or HIGH finding blocks the land.
   4. Rebase the integration branch onto `main` in `../wt-integration`, then run `/test` against it there (the independent gate, it runs regardless of what QA or RED TEAM did). The gate runs BEFORE the push: ff-only means the rebased branch is byte-identical to what `main` becomes, so testing here is the same verification with zero risk of publishing a defect to the shared `main` other machines pull. Fix on the branch if it finds anything.
   5. From the operator's checkout, still on `main`, `git merge --ff-only sprint/<date>-<title>` and push.
   6. Clean up the worktrees.

Report the artifact paths and the paperwork commit. That paperwork commit is the only commit this command makes, and it never deploys.

---

## Critical Rules

- **Plan and stage only.** This command reads, traces, and writes documents, and its one commit is that paperwork (Stage 4). It never cuts a branch, never activates an agent, never runs a merge, never deploys. Both STOPs are real: proposal approval after QUALIFY, dispatch approval after PREFLIGHT.
- **The house rules are law.** `house-rules.md` is required reading #1 for you and for every brief you write, and the target repo's `CLAUDE.md` binds as if written there. Where they and an Agent Dispatch template disagree, they win.
- **No live surface in any brief, ever.** No generated trace, verify line, or activation prompt writes to a live database, a live port, the live box, or uses a live key. Verification is the app's own tests and the throwaway seams its `CLAUDE.md` names, nothing else. Anything that costs money per run is never debug-looped live.
- **The commit and add-N rules go into every activation prompt verbatim.** Pathspec commits only (`git commit -m '<subject>' -- <files>`), never `git add -A` or `git commit -a`, `git add -N` first for new files.
- **Sprint artifacts live in `plans/<date>-<title>/`.** DISPATCH.md, the agent task docs, ACTIVATIONS.md, completion reports, and RED TEAM findings never land inside the plugin, whose `references/dispatch/` stays methodology-only.
- **Scale agents to the work.** A 3-chain sprint gets 2-3 agents (plus LEAD when the merge is non-trivial), not nine. Drop every agent with no chains.
- **Traces are grounded.** Every chain cites a real `file:line` and names a function that exists. Every command is a real repo command. A brief that reads like generic AI output, or points at a line that isn't there, is a defect, same as a failing test.
