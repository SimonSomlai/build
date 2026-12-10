---
name: blueprint
description: Run the full product pipeline from a raw idea to a running build - idea (/explore) -> sitemap (/sitemap) -> design (/design-handoff, Claude Design) -> roadmap (/roadmap) -> plans (/create-plan, loop-stamped) -> build (/implement-loop or /dispatch-sprint) - with a stop for the user's OK between every step. Resumes where it left off by reading plans/. Use when the user says blueprint, "idea to app", "full workflow", "architect + plan + build", "take this from idea to implementation", or wants the whole chain instead of one step.
argument-hint: "[the idea | resume <slug>]"
---

# Blueprint

> One driver for the whole chain. It owns no logic of its own: each step is the existing skill, run in full. Blueprint only picks the next step, carries the paths forward and gets the user's OK at each gate.

## Variables

input: $ARGUMENTS (the idea, or `resume <slug>`, or empty to resume the newest chain) (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)

## The chain

| # | Step | Skill | Produces | Gate (user OK before moving on) |
|---|---|---|---|---|
| 1 | Idea | `/explore` | `plans/explore-*.md` | Shape and scope agreed |
| 2 | Sitemap | `/sitemap` | `plans/sitemap-*.md` | Page list and flows agreed |
| 3 | Design | `/design-handoff` (prepare, then ingest) | `design/`, `plans/design-*.md` | Gaps decided |
| 4 | Roadmap | `/roadmap` | `plans/roadmaps/*-<slug>.md` | Components, seams, sequence agreed |
| 5 | Plans | `/create-plan` once per component, in roadmap order | `plans/*.md` with `**Initiative:** <slug>` | Each plan reviewed |
| 6 | Build | `/implement-loop <plan>` (loop plans), `/implement` (single-pass), `/dispatch-sprint` (several independent plans), optionally under `/orchestrate` | code, tickets, evidence | Loop report read |

Skip rules, decided with the user at the first gate and recorded in the explore doc's Discovery Notes:
- No UI (API, CLI, backend job): skip steps 2 and 3.
- One plan's worth of work: skip step 4; step 5 makes one plan without the Initiative tag.

## Where are we? (derive, never track by hand)

On start and on resume, work out the position from files only, using the chain's slug:
1. Find the explore doc (newest `plans/explore-*` matching the idea/slug).
2. Then look for its sitemap (`**Source:**` points at the explore doc), the design doc (`**Sitemap:**` points at the sitemap), the roadmap (`plans/roadmaps/*-<slug>.md`), the plans (`grep -rl '^\*\*Initiative:\*\* <slug>' plans`) and each loop plan's `tickets/queue.jsonl`.
3. The first missing artifact is the next step. Print a 6-line status (step, artifact path or "-") and the next step, then STOP for the OK.

No status file: the artifacts are the state, so the status can't go stale.

## Running a step

1. Invoke the step's skill with the previous artifact's path as its argument (sitemap gets the explore doc, design-handoff gets the sitemap, roadmap gets the initiative with a pointer to explore + sitemap + design docs, create-plan gets one roadmap component plus the roadmap path).
2. Follow that skill exactly, including its own STOP points. Blueprint adds nothing inside a step.
3. When the skill reports its output, print: artifact path, one-line summary, next step. **STOP and wait for the user's OK.**

### Step 5 notes
- **The Initiative tag.** `/create-plan` never adds `**Initiative:**` on its own. Before step 5, ask once: "Tag every plan from this roadmap with Initiative `<slug>`?" Only a yes counts as the explicit instruction create-plan needs; say so when invoking it.
- Plans for UI work name the screen files from the design doc's Screen map in their context, so executors build from the bundle, not from memory.
- Let create-plan choose `single-pass` or `loop`; don't force loop.

### Step 6 notes
- Plans that share no files: offer `/dispatch-sprint`. Otherwise run them in roadmap order: `/implement-loop` for loop plans, `/implement` for single-pass.
- After each plan, re-derive the position (the roadmap's Status command shows tickets done per plan) and STOP before the next.

## Rules

- Never run two steps without the user's OK between them.
- Never restate one artifact inside another; link the path.
- A step that finds the previous one wrong (for example design shows a missing page) goes back to that step's skill to fix the artifact, then carries on.
