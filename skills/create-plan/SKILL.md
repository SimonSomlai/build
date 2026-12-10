---
name: create-plan
description: Write a detailed implementation plan for a change to this repo, saved to plans/ for /implement to execute.
argument-hint: "[what to plan]"
---

# Plan

Create a detailed implementation plan for changes to this repo. Plans are thorough documents that capture the full context, rationale, and step-by-step tasks needed to execute a change with complete alignment across the project.

## Variables

request: $ARGUMENTS (describe what you want to plan — new command, new workflow, structural change, template update, etc.) (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)

---

## Instructions

- **IMPORTANT:** You are creating a PLAN, not implementing changes. Research thoroughly, think deeply, then output a comprehensive plan document.
- Use your reasoning capabilities to think hard about the request, workspace structure, and best approach.
- Research the workspace to understand existing patterns, conventions, and how this change fits.
- Create the plan in the repo's `plans/` directory with filename: `YYYY-MM-DD-{descriptive-name}.md`
  - Use today's date
  - Replace `{descriptive-name}` with a short, kebab-case name (e.g., "add-guest-research-command", "restructure-outputs", "create-outreach-workflow")
- **Mandatory spine, optional menu.** These sections always appear: Overview, Non-Goals, Current State, Proposed Changes, Step-by-Step Tasks, Validation Checklist, Success Criteria. Every other section in the Plan Format is optional. **If an optional section doesn't apply, DELETE THE SECTION. Do not write N/A.** Replace all `<placeholders>` in the sections you keep with specific, actionable content. Header fields marked OMIT BY DEFAULT are the exception: leave them out unless their own rule says otherwise. A plan padded to fill a template costs review time and buys nothing; the dominant documented failure mode in this space is over-specification, not under-.
- **The Initiative rule.** **Never add the `**Initiative:**` header on your own inference.** It goes in only when the user explicitly says this plan belongs to an initiative, or names one. Subject-matter overlap is not a reason, and neither is a roadmap in `plans/roadmaps/` that sounds close. Those roadmaps are the live slugs, so one of them is exactly what would tempt a wrong tag. Only tag a roadmap in this repo's `plans/roadmaps/`. If you think a plan probably belongs to one, ASK; don't add it and mention it afterwards. A wrongly-tagged plan pollutes that roadmap's derived status with work that isn't part of the initiative, and someone has to notice and unpick it. A missing tag costs one line to add later.
- Be thorough — this plan will be executed by `/implement` and needs enough detail to execute without ambiguity.
- Follow existing patterns. Study similar files in the workspace before proposing new structures.

---

## Research Phase

Before writing the plan, investigate:

0. **The bounce — check whether this plan should exist at all.** After research, if the plan would name no rejected alternative, no non-goal, and no discovery worth writing down, then it's a restatement of the request and the plan is ceremony. Say so and tell the user to run `/implement` directly against the description. (Google's design-doc test: a doc that names no alternative it considered and rejected wasn't needed. Cheapest routing check found in the 2026-08-12 research.)

1. **Read core reference files:**
   - `CLAUDE.md` — repo overview
   - Any company or product context the repo keeps, and the business area's docs when the plan touches one

2. **Explore relevant areas:**
   - If creating a command: read existing commands in `.claude/commands/`
   - If modifying outputs: explore `outputs/` structure and examples
   - If updating templates: check the repo's existing templates and docs for patterns
   - If adding code: review the app it belongs to under `apps/` for conventions

2b. **Read the matching system docs:** the repo's own `docs/`, for any system this plan touches, so the plan builds on the documented architecture instead of re-deriving it.

3. **Understand connections:**
   - How does this change relate to existing workflows?
   - What files reference or depend on areas being changed?
   - Are there naming conventions to follow?

4. **Classify where it lives.** The rule: a skill goes in the repo's `.claude/skills/<name>/SKILL.md` (with any code it runs in its own `scripts/`); a step you always start by hand that needs no other files is a command in `.claude/commands/<name>.md`; app code goes under `apps/<app>/`. Skills are made and tested with the skill-creator plugin. If building a skill, follow the conventions of existing skills under `.claude/skills/`.

5. **Size the execution (stamps the `**Execution:**` header). `single-pass` is the default; `loop` has to earn it.**
   - Stamp `loop` only when one of these specifically holds, and **name which one in the header itself** (e.g. `**Execution:** loop — verification expected to generate new work`): (a) the task list runs past roughly 8-10 steps or is clearly multi-session, (b) verification is expected to generate new work (repair passes, audit findings), (c) discovery risk is high — the "medium that grows" case.
   - A `loop` stamp with no named trigger is a defect. The asymmetry is deliberate: escalating needs a reason, staying light doesn't.
   - If a path below still shows the plugin-root variable unfilled, it means this plugin's installed root: the folder two levels above the one this SKILL.md sits in.
   - Wide independent territories with no shared files → recommend `/dispatch-sprint` instead (the engine table in `${CLAUDE_PLUGIN_ROOT}/references/choosing-an-engine.md` decides).
   - Otherwise stamp `single-pass`.
   - A loop plan MUST include the Ticket Manifest section. Tickets are small and independently verifiable — a ticket needing more than one sitting is two tickets — and every ticket declares a runnable verify command through a throwaway seam. A plan that can't name one isn't ready for the loop.
   - **Territory covers acceptance:** every manifest ticket's `Territory` MUST cover every existing or new file its acceptance criteria may require the executor to change, including tests, assertions, and verify artifacts. The same MUST applies when the loop driver later derives or emits a ticket. Split the acceptance criteria or widen the territory before approval; never leave a required acceptance artifact outside the ticket's writable paths.
   - Keep territory globs as narrow as the work honestly allows, and reduce overlap between tickets where possible. Overlap reduction never overrides the territory-covers-acceptance rule.
   - A manifest may add an optional `Model` column after `Verify` for an explicit per-ticket model choice. Omit the column when the plan does not need to override the loop's default routing policy.

6. **Choose the thoroughness (stamps the `**Thoroughness:**` header).** Every plan MUST stamp one of the two values. The default is `velocity`: stamp it without asking. Its loop manifest contains P1/P2 tickets, while P3 and hygiene work is retained as residual notes. Stamp `rigorous` only when the plan changes the loop or dispatch engine, touches auth or identity, carries a migration or schema change, or the user asks for it: its loop manifest may carry P1/P2/P3 tickets. Don't ask the user to pick; when none of those triggers holds, the stamp is `velocity`.

If the plan involves code, follow `build-discipline`: surface your assumptions and any competing interpretations, and give each step a concrete verify check rather than "make it work."

---

## Plan Format

Write the plan using this exact structure:

```markdown
# Plan: <descriptive title>

**Created:** <YYYY-MM-DD>
**Status:** Draft
**Request:** <one-line summary of what was requested>
**Execution:** <single-pass | loop — set by the sizing step in Research Phase; a loop stamp names its trigger>
**Thoroughness:** <velocity | rigorous> (velocity by default; rigorous only for engine, auth or identity, or migration and schema work, or on the user's request)
**Initiative:** <OMIT BY DEFAULT. Added only on the user's explicit request — see the Initiative rule in Instructions.>

---

## Overview

### What This Plan Accomplishes

<2-3 sentences describing the end result and why it matters>

### Why This Matters

<Connect this change to the project's goals or mission. How does this add value?>

---

## Non-Goals

<What this explicitly does NOT include, and what was considered and cut. Two or three lines is enough.>

<Mandatory. It's one of the two cheapest high-value fields found in the 2026-08-12 research, named independently by two reports and present in Anthropic's own four-property spec definition (self-contained, names the files and interfaces involved, states what is out of scope, ends with an end-to-end verification step). An executor reading only this document needs the boundary as much as the target.>

---

## Current State

### Relevant Existing Structure

<List files, folders, or patterns that exist and relate to this change>

### Gaps or Problems Being Addressed

<What's missing, broken, or suboptimal that this plan fixes?>

---

## Integration Type

**Classification:** <Skill / Command / App code / N/A>
**Reasoning:** <Why this type was chosen>
**Location:** <File paths where this will live>
**Auto-discovery:** <For skills: description and trigger keywords>

---

## Proposed Changes

### Summary of Changes

<Bulleted list of all changes at a high level>

### New Files to Create

<List each new file with its full path and one-line description of purpose>

| File Path         | Purpose                            |
| ----------------- | ---------------------------------- |
| `path/to/file.md` | Description of what this file does |

### Files to Modify

<List each file being modified and summarize the changes>

| File Path         | Changes                      |
| ----------------- | ---------------------------- |
| `path/to/file.md` | Description of modifications |

### Files to Delete (if any)

<List any files being removed and why>

---

## Design Decisions

### Key Decisions Made

<List important design choices and the reasoning behind them>

1. **<Decision>**: <Rationale>
2. **<Decision>**: <Rationale>

### Alternatives Considered

<What other approaches were considered and why they were rejected?>

### Open Questions (if any)

<List any decisions that need user input before implementation>

---

## Step-by-Step Tasks

Execute these tasks in order during implementation.

### Step 1: <Task Title>

<Detailed description of what to do>

**Actions:**

- <Specific action>
- <Specific action>

**Files affected:**

- `path/to/file.md`

---

### Step 2: <Task Title>

<Detailed description of what to do>

**Actions:**

- <Specific action>
- <Specific action>

**Files affected:**

- `path/to/file.md`

---

<Continue with as many steps as needed. Be thorough. Include:>
<- Creating new files (with full content specifications)>
<- Modifying existing files (with before/after or specific edits)>
<- Updating cross-references>
<- Testing/validation steps>

---

## Ticket Manifest (loop plans only — omit this section for single-pass)

**Scope globs:** <the paths this plan owns; findings inside auto-promote to active, outside are born proposed>
**Battery:** <optional: one command that checks the tickets together (usually the app's whole suite through its throwaway seam), run once after the queue empties. Omit it when per-ticket verifies cover it>
**Emission allowance:** <optional: the share of the manifest's ticket count new additions may spend (default 0.3, minimum 2). Repairs and P0s never count>

| ID | Title | Priority | Deps | Territory | Verify | Acceptance criteria |
| --- | --- | --- | --- | --- | --- | --- |
| T-001 | <title> | P1 | — | <globs> | <runnable command> | <one checkable line> |

<Optional columns, added after `Verify` only when the plan needs them:>
<- `Receipt`: a regex the verify's own output must match for a pass to count. Never a pattern a zero-test run also prints. Blank derives it from the runner.>
<- `Model`: an explicit model for that ticket, in place of the loop's default routing.>

---

## Connections & Dependencies

### Files That Reference This Area

<List any files that link to or depend on areas being changed>

### Updates Needed for Consistency

<List any documentation, references, or related files that need updating>

### Impact on Existing Workflows

<Describe how this affects existing commands, outputs, or processes>

---

## Validation Checklist

How to verify the implementation is complete and correct:

- [ ] <Verification step — e.g., "New command runs without errors">
- [ ] <Verification step — e.g., "Output files created in correct location">
- [ ] <Verification step — e.g., "CLAUDE.md updated to reflect new structure">
- [ ] <Verification step — e.g., "Cross-references updated and valid">

---

## Success Criteria

The implementation is complete when:

1. <Specific, measurable criterion>
2. <Specific, measurable criterion>
3. <Specific, measurable criterion>

---

## Notes

<Any additional context, future considerations, or related ideas that might be useful>
```

---

## Quality Standards

- **Completeness:** Every section filled out with specific content, no generic placeholders left
- **Actionability:** Steps are detailed enough that `/implement` can execute without asking questions
- **Consistency:** Follows existing workspace patterns and naming conventions
- **Clarity:** Someone unfamiliar with the project could understand and execute the plan
- **Traceability:** Changes are connected back to goals and rationale

---

## Report

After creating the plan:

1. Provide a brief summary of what the plan covers
2. List any open questions that need user input before implementation
3. Provide the full path to the plan file: `plans/YYYY-MM-DD-{name}.md`
4. Remind the user to run the command matching the Execution stamp: `/implement plans/YYYY-MM-DD-{name}.md` for single-pass, `/implement-loop plans/YYYY-MM-DD-{name}.md` for loop
5. Commit the plan by explicit pathspec (`git add -- <plan file>`, then `git commit -m '<message>' -- <plan file>`), then push.
