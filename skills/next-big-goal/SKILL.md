---
name: next-big-goal
description: "Analyze the current project deeply and propose the single highest-leverage goal to work on next, written as a goal contract that hands straight off to /create-plan (or /roadmap when it is too big for one plan). Use when the user asks for a next goal, next big goal, what goal should I set, what should we work on next, what should Claude build next, suggest a goal, make me a goal, or wants strategic direction for a body of work rather than a one-off fix. This is not brainstorming: it produces exactly one goal with a completion contract, evidence, constraints, a verification plan and the exact command to start it."
argument-hint: "[area to focus on]"
---

# Next Big Goal

You have one job: find the single best goal for this project and write it so it can steer real, multi-step work in Claude Code without drifting.

The output is a goal, not just an idea. A good goal is a working contract: it names the outcome, says what done means, keeps the constraints, defines the evidence, and has enough shape that `/create-plan` can turn it into a plan and `/implement` or `/implement-loop` can carry it out.

Do not give a menu of goals. Make one call.

## Where this sits in the build plugin

`/next-big-goal` decides *what* to work on. The rest of the build plugin decides *how*:

| Goal size | Hand-off |
|---|---|
| Fits one plan (a defined tranche, roughly one to a few sessions) | `/create-plan <goal contract>`, then `/implement` (single-pass) or `/implement-loop` (loop), as the plan's Execution stamp says |
| Spans many plans and sessions | `/roadmap <goal contract>` first, then `/create-plan` per component |
| Shape is still unclear, real product questions remain | `/explore <goal>` first |

See `${CLAUDE_PLUGIN_ROOT}/references/choosing-an-engine.md` for the full table. Prefer goals that fit one plan: a reviewable tranche beats a forever-project.

## What makes a good goal

A strong goal has:

- **Outcome**: the project state that is true when the goal is done.
- **Scope boundary**: what is in and out for this tranche.
- **Completion evidence**: tests, commands, artifacts, docs or user-visible behavior that prove the outcome.
- **Constraints**: architecture, product, safety, style or workflow limits that must hold (read `CLAUDE.md` and the project's own rules).
- **Autonomy policy**: how far Claude should go before asking the user.
- **Iteration policy**: how Claude picks the next action after failed or partial evidence.
- **Stop condition**: the exact kind of ambiguity, risk or missing secret that should halt the work.

Avoid vague promises like "improve the app" or "make the codebase better". Turn a broad ambition into one tranche someone can review.

## Phase 1: Deep dive

Before proposing anything, quietly build a grounded picture of the project. Use the lightest reliable tools (Read, Grep, Glob, `git log`; an Explore subagent for a wide sweep), but cover:

1. **Project identity**: README, package manifests, `CLAUDE.md`, specs, PRDs. Who the project serves and what success means.
2. **Architecture**: directory structure, main flows, data model, integrations, test shape, where work naturally composes.
3. **Current momentum**: recent commits, changed files, TODOs, issues, failing or skipped tests.
4. **Planned and active work**: everything in `plans/` (plans, `plans/roadmaps/`, explore docs, live loop queues) and, if the project is on Simon's Paperclip board, its open tasks (`pc.py find <word>`). Do not duplicate a goal that is already planned or running.
5. **Friction and leverage**: the costliest uncertainty, missing system boundary, weak verification loop, or user-facing capability that would compound.
6. **Verification reality**: the commands that can prove progress (test runner, build, lint, `/build:test` gates). Prefer goals with concrete local checks over goals judged on vibes.

If the user named an area, look there first, then check enough around it to avoid a narrow goal.

## Phase 2: Deliberation

Weigh several candidate goals privately, then drop all but one.

Favor goals that:

- unlock more future work by cutting uncertainty or making delivery safer;
- fit the current architecture and recent direction;
- leave durable evidence, not just a chat answer;
- are big enough to need a plan, small enough to finish in one tranche;
- have a first step Claude can start without waiting on the user.

Reject goals that:

- duplicate something in `plans/` or on the board;
- are a normal one-turn task (then just say: "no goal needed, do X now");
- need secrets, paid services, production changes or outside approval before any useful local work can happen;
- are mostly cosmetic, speculative, or architecture for its own sake, unless the evidence shows that is the real bottleneck.

If the honest answer is "don't start a goal yet", say so and name the one-turn task to do first. Only after checking the codebase.

## Phase 3: Shape the goal

Write the goal as if a fresh Claude session with no memory of this chat will run it. Use exact, operational language. The goal contract must include:

- the project and context in one sentence;
- the outcome for this tranche;
- explicit acceptance criteria;
- what may be explored and changed, and what may not;
- the verification commands or evidence artifacts;
- an iteration policy for failed tests, partial progress or unclear evidence;
- an instruction to keep receipts (commit per step, summarize changed files);
- stop conditions for destructive actions, missing credentials, product ambiguity or repeated verification failure.

Do not start `/create-plan`, `/roadmap` or any implementation yourself unless the user asked you to. Hand back the contract and the command.

## Output format

Use this structure closely enough that the user can scan it and copy the command.

````markdown
## The Next Big Goal: [Name]

### The Insight
[2-3 sentences: the non-obvious observation about the project that makes this the right goal.]

### The Goal
```text
[A self-contained goal contract in the imperative: outcome, acceptance criteria, boundaries, evidence, iteration policy, stop conditions.]
```

### Why This, Why Now
[3-5 sentences grounded in files, recent commits, architecture or project instructions. Cite paths.]

### Completion Contract
- Outcome: [what will be true]
- In scope: [the tranche boundary]
- Out of scope: [explicit non-goals]
- Evidence: [commands, tests, artifacts, manual checks]
- Iteration: [how to respond to failed or partial evidence]
- Stop if: [blocked conditions]

### First Tranche Sketch
- [First safe step]
- [Second step]
- [Verification step]

### Why Not Something Else
[2-3 sentences naming the strongest alternative and why this goal wins.]

### Start It
Run:
```text
/create-plan [the full goal contract]
```
[Or `/roadmap ...` if it spans many plans, or `/explore ...` if open product questions remain. Then name the expected engine: `/implement` or `/implement-loop`, per the plan's Execution stamp.]
````

## Tone

Be decisive and evidence-led. Say "set this goal", not "you could maybe". The user wants judgment, not a survey.

Keep it compact but not thin. The goal contract must be complete enough that work can start without asking the user again.
