---
name: roadmap
description: Scope a large initiative that spans many plans and sessions into one roadmap of components, seams and standing decisions, in plans/roadmaps/.
argument-hint: "[the initiative]"
---

# Roadmap

> Scope a large initiative that will span many plans and many sessions. Produces one doc holding what connects to what, and nothing else. The layer above `/create-plan`, not a replacement for it.

## Variables

initiative: $ARGUMENTS (describe the large thing you're about to build) (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)

---

## What this command is for

A roadmap captures the **seams**: which components exist and what crosses the boundary between them. Seams are the stable part of a large system and they're expensive to get wrong. Component internals are not stable, so this command never touches them.

The fact that governs the whole design: a plan names only part of the work it covers, and much of the rest turns up as findings while it runs. Writing tasks now for a component you'll reach in three weeks produces tasks that will be wrong, and worse than the ones you'd write then.

**Do NOT run this for anything smaller.** One piece of work is `/create-plan`. A fuzzy idea is `/explore`. If Stage 1 finds this isn't initiative-scale, say so and route.

---

## The contract: what goes in, what stays out

This table is the whole point of the command. Reproduce its discipline in every roadmap you write.

**IN** — hand-written, stable, expensive to get wrong:

| Item | Why it belongs |
|---|---|
| Component list, one line each | The vocabulary everything else references |
| Seam table: from, to, what crosses, the contract | The stable layer, and the reason this doc exists |
| Dependency sequence | Knowable up front, expensive to discover late |
| Standing decisions and why | The table nobody reopens; this is what survived in practice |
| Open questions, and what would settle each | Naming an unknown beats pretending it's decided |
| The retire condition | An initiative that's finished but still listed is exactly the drift this avoids |
| A one-line summary in the header | It's the first line anyone opening the roadmap reads |

**OUT** — with the reason stated, because each of these has failed here before:

| Item | Why it's excluded |
|---|---|
| Task lists | Belong in plan docs. A plan names ~54% of its own work, so tasks for an unreached component will be wrong |
| Status or progress tables | Derived at read time (Status section). A hand-written status table goes stale within days, and nobody notices until it's wrong |
| Coverage maps | Same failure, same reason |
| Anything restated from a plan doc | Near-miss duplicates are the worst distractor class. A decision restated in a second place soon reads two different ways |

---

## Stage 1: SCOPE — is this actually initiative-scale?

**Actions:**

1. Read the repo's `CLAUDE.md`, any `plans/explore-*`, `plans/sitemap-*` and `plans/design-*` docs this initiative came from (the sitemap's pages and the design doc's screen map are the surface the components must cover; link them under Prior exploration, don't restate them), and the area context this touches: any company or product docs the repo keeps, and the code under `apps/<app>/` (or wherever the repo keeps it).
2. Test it against three questions: does this need more than one plan document, will it span sessions, and do its components have contracts between them?
3. **The readiness test, and it's the one that matters:** can you say what CROSSES each boundary, or only what the components are called? Naming the parts is cheap and feels like understanding. If you can list nine components but can't say what one hands another, the seam table will be guesswork, and a guess laundered into a standing decision is the most expensive kind of wrong this command can produce. (Adapted from the readiness test in the 2026-08-12 research: whether you can state the question precisely now, not whether you can answer it. The transfer to seams is inference, not a finding.)
4. Route on the answers. These are two different failures, not one:
   - **Too small** (one plan's worth, one session) → `/create-plan`. Stop.
   - **Big enough, but the domain isn't understood yet** → `/explore` the DOMAIN, not a piece. Come back when you can name the seams. Stop.
   - **Big enough and you can name the seams** → continue to Stage 2.

   Refusing is half this stage's value.
5. Restate the initiative in two or three sentences and propose a slug (kebab-case, no date).

**STOP and wait for confirmation before proceeding.**

---

## Stage 2: COMPONENTS

**Actions:**

1. Elicit the component list. One line each, naming what the thing is, not how it's built.
2. Push back on anything that's really two components or really a task.
3. Present the list and note the count. Past roughly seven, the architecture will need several diagram views rather than one, because comprehension falls off a cliff there.

**STOP and wait.**

---

## Stage 3: SEAMS — what crosses each boundary

The stage that earns the command. Everything else is bookkeeping.

**Actions:**

1. For every boundary between two components, name what crosses it: the data, the format, the trigger, the guarantee. "Component A hands B a list of files" is not a seam. "A writes a manifest with checksums to R2 and B polls for it" is.
2. Flag the seams between components nobody here has built before. Paper reasoning is good at boundaries you've crossed and bad at ones you haven't, and those are where a thin vertical slice before committing is cheap insurance. Say which ones you'd slice first.
3. Present as a table: From, To, What crosses, Contract.

**STOP and wait.**

---

## Stage 4: SEQUENCE AND STANDING DECISIONS

**Actions:**

1. Dependency order. What must exist before what, and why.
2. The standing decisions: the choices made here that later plans must not relitigate, each with its reason. Vendor picks, storage tiers, identity model, anything already argued out.
3. The open questions, each with what would settle it.
4. **Offer the diagram, and default to no.** Ask whether to draw C4 level 1 and 2 views. Proceed without it unless the user opts in. If they do: several views, never one master diagram (the named failure mode), and artifacts land in the repo's `outputs/diagrams/YYYY-MM-DD-<slug>.d2` with the SVG beside them. The roadmap links to them and does not hold them.

**STOP and wait.**

---

## Stage 5: WRITE

**Actions:**

1. Write `plans/roadmaps/YYYY-MM-DD-<slug>.md` using the format below. Create the folder if it doesn't exist. Fill the Owner line with the name `git config user.name` prints.
2. Print the ritual for what comes next (see below).
3. Commit the roadmap by explicit pathspec (`git add -- <file>`, then `git commit -m '<message>' -- <file>`), then push.

### Generated doc format

```markdown
# Roadmap: <title>

**Created:** YYYY-MM-DD
**Status:** Active
**Initiative:** <slug>
**Owner:** <who owns the initiative, from `git config user.name`>
**Summary:** <one line, written for someone scanning a list>
**Retire when:** <the condition, e.g. "all components live and handed over">

---

## What we're building

<Three sentences. What it is and what it's for. No implementation.>

## Prior exploration

<Links to the explore docs and research that produced these seams and decisions.
Pointers only, never restate their content — near-miss duplicates are the worst
distractor class. "None" is a valid answer for a domain you already know.>

## Components

| Component | What it is |
|---|---|

## Seams

| From | To | What crosses | Contract |
|---|---|---|---|

<Note which seams are unproven and worth a thin slice first.>

## Sequence

<Dependency order, with the reason for each edge.>

## Standing decisions

| Decision | Why | Decided |
|---|---|---|

## Open questions

| Question | What would settle it |
|---|---|

<Delete a row when it's answered. If the answer changed something structural, move it up to Standing decisions. Answers do not accumulate here.>

## Architecture views

<Links to outputs/diagrams/*.d2 and their SVGs, or "None yet.">

## Status

Derived, never hand-written. List the plans, with each loop plan's tickets done out of its total, with `grep -rl --include='*.md' --exclude-dir=roadmaps '^\*\*Initiative:\*\* <slug>[[:space:]]*$' plans | while IFS= read -r p; do q="${p%/*}/tickets/queue.jsonl"; if [ -f "$q" ]; then echo "$p  $(grep -c '"status": *"done"' "$q")/$(grep -c . "$q") tickets done"; else echo "$p"; fi; done` and read each one's Status line. No output just means no plan carries the tag yet; it isn't an error.
```

### The ritual to print

```
Roadmap written: plans/roadmaps/YYYY-MM-DD-<slug>.md
The roadmap is opened when you work on it, not loaded every session.

Per component, when you're ready to build it:
  /explore <component>        (only if the shape isn't clear)
  /create-plan <component>    → tell it the plan belongs to <slug>, so the
                              header gets the Initiative line (never inferred)
  /implement | /implement-loop

Status is derived when you read it: the plans that carry the Initiative line,
with each loop plan's tickets done.
Nothing to run by hand.

When the initiative closes: delete or archive the roadmap.
```

---

## Critical Rules

- **Interactive, never autonomous.** Four stops. Present and wait at each one.
- **Never write a task list.** If you're describing steps, you've dropped an altitude. That belongs in a plan doc.
- **Never hand-write status.** The Status section derives it at read time from the plans that carry the Initiative line.
- **Anyone with access to the repo can read it.** Don't write anything into a roadmap you wouldn't put in a shared doc.
- **Record the retire condition at creation.** A roadmap for a finished initiative still sitting in `plans/roadmaps/` is exactly the drift this system exists to avoid.
- **The doc shrinks as often as it grows.** An answered open question gets deleted, not annotated with its answer. If the answer changed something structural it becomes a standing decision; if it didn't, it just goes. A standing decision that's no longer live moves into the plan that superseded it, or gets deleted. Components and seams stay, because those are the durable layer. **The paired action: whenever you open the roadmap to add something, remove something.** If it only ever grows, something at the wrong altitude is leaking in, and the usual culprit is implementation detail arriving dressed as a decision. Growth is the failure mode here, not initial size: a doc that only ever grows stays open without staying readable.
- **Refusing is a valid outcome.** Most work is not initiative-scale. Routing to `/create-plan` and stopping is a good run.
