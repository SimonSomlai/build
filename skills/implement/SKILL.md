---
name: implement
description: Execute a plan from /create-plan step by step, committing each completed step by pathspec, then validate it and mark it Implemented.
argument-hint: "<plan path>"
---

# Implement

Execute an implementation plan created by `/create-plan`. Read the plan thoroughly, execute each step in order, and report on the completed work.

## Variables

plan_path: $ARGUMENTS (path to the plan file, e.g., `plans/2026-01-28-add-guest-research-command.md`) (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)

---

## Instructions

### Phase 1: Understand the Plan

1. **Read the plan file completely.** Do not skim — understand every section.
1b. **Read the matching system docs.** Read the repo's own `docs/` for any system the plan touches, before editing, so you build on the documented design.
2. **Verify prerequisites:**
   - Are there open questions that need answers before proceeding?
   - Are there dependencies on external resources or user decisions?
   - If blockers exist, stop and ask the user before proceeding.
3. **Confirm the plan is ready:**
   - Status should be "Draft" or "Ready"
   - All sections should be filled out (no placeholder text remaining)
   - If the header says `**Execution:** loop`, recommend `/implement-loop` before proceeding: name why the plan was stamped loop, ask whether to run it there instead, and continue linearly only if the user says so.

---

### Phase 2: Execute the Plan

0. **Record the base.** Before the first step, run `git rev-parse HEAD` and keep that sha as this work's base. Whenever you run `/test` for this plan, pass `--base <that sha>`, so it checks exactly this work and not a stale repo-wide marker.

1. **Follow the Step-by-Step Tasks in exact order.**
   - Complete each step fully before moving to the next
   - If a step involves creating a file, write the complete file — not a stub
   - If a step involves modifying a file, read the file first, then apply changes precisely

2. **For each task:**
   - If the task is code, the `build-discipline` skill applies (simple, surgical, goal-driven).
   - Read any files that will be affected
   - Make the changes specified
   - Verify the change is correct before proceeding

3. **Handle issues gracefully:**
   - If a step can't be completed as written, note the issue and adapt if the intent is clear
   - If you're unsure how to proceed, ask the user rather than guessing
   - Document any deviations from the plan

4. **Update documentation inline:**
   - After completing each step, commit that step's files by explicit pathspec: `git add -- <files>`, then `git commit -m '<msg>' -- <files>`. The message goes in single quotes, with each `'` in it written as `'\''`. Never `git add -A`, `git commit -a`, `--amend` or `--no-verify`.
   - If a new system was created, check that a doc in this repo (an app's README, `docs/`) covers it, and flag it if one doesn't
   - Do this while context is fresh — don't defer to a later phase

---

### Phase 3: Validate

1. **Run through the Validation Checklist** from the plan
   - Check off each item
   - Note any that fail

2. **Verify Success Criteria** are met
   - Confirm each criterion is satisfied
   - Note any gaps

3. **Check cross-references and consistency:**
   - Ensure new files are referenced where they should be
   - Verify CLAUDE.md is updated if workspace structure changed
   - Confirm naming conventions are followed

---

### Phase 4: Update Plan Status

After implementation, update the plan file:

1. Change `**Status:** Draft` to `**Status:** Implemented`
2. Add an Implementation Notes section at the end:

```markdown
---

## Implementation Notes

**Implemented:** <YYYY-MM-DD>

### Summary

<Brief summary of what was done>

### Deviations from Plan

<List any changes made during implementation, or "None">

### Issues Encountered

<List any problems hit and how they were resolved, or "None">
```

---

### Phase 5: Verify Documentation

Documentation updates should have been done inline during Phase 2. Before reporting completion, do a quick check:

1. Is every step's work committed? (`git status --porcelain` lists none of this plan's files. Commit any that are left, by pathspec as in Phase 2.)
2. Do technical docs exist for any new systems built?
3. Did a doc in this repo (an app's README, `docs/`) need an update that hasn't happened? Flag any obvious gap in the report.

If anything was missed, do it now. Then report implementation results.

---

## Quality Standards

- **Thoroughness:** Every step in the plan is executed, not skipped
- **Precision:** Changes match what the plan specifies
- **Completeness:** Files are fully written, not stubbed out
- **Consistency:** All cross-references and documentation updated
- **Traceability:** Deviations are documented

---

## Report

After implementation, provide:

1. **Summary:** Bulleted list of work completed
2. **Files changed:** List all files created, modified, or deleted
3. **Validation results:** Status of each checklist item
4. **Deviations:** Any changes from the original plan
5. **Next steps:** Any follow-up actions needed (if applicable)

Format:

```
## Implementation Complete

### Summary
- <What was done>
- <What was done>

### Files Changed
**Created:**
- `path/to/new-file.md`

**Modified:**
- `path/to/modified-file.md`

**Deleted:**
- (none)

### Validation
- [x] <Passed check>
- [x] <Passed check>

### Deviations from Plan
<None, or list deviations>

### Plan Status
Updated `plans/YYYY-MM-DD-{name}.md` status to "Implemented"
```

---

### Close

Commit anything this session wrote that isn't committed yet, the plan's status update and Implementation Notes included, by explicit pathspec as in Phase 2, then push.
