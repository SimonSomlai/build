# Choosing an engine

> Created 2026-10-22, from a planning runbook and the Agent Dispatch README's "Which engine to use" rule. Which build command to reach for, at which size, and what each one costs.

---

## The decision table

| Situation | Reach for | Produces | Costs |
|---|---|---|---|
| One obvious fix, single file, you could describe the diff in one sentence | Nothing. Just say what you want | The change | ~0 |
| You know roughly what you want but not its shape | `/explore` | `plans/explore-YYYY-MM-DD-<name>.md` | 4 stages of Q&A |
| A large initiative spanning many plans and sessions | `/roadmap` | `plans/roadmaps/YYYY-MM-DD-<slug>.md` | 4 stages, once per initiative |
| A defined piece of work you're about to build | `/create-plan` | `plans/YYYY-MM-DD-<name>.md` | ~6 min |
| A plan stamped `single-pass` | `/implement` | The change, committed step by step | Linear, one session |
| A plan stamped `loop` | `/implement-loop` | A ticket queue worked to dry | 15 dispatches by default |
| Wide independent territories, roughly a day-plus of parallel work | `/dispatch-sprint` | Sprint paperwork for the operator to activate | Two approval stops |

---

## Which engine to use

The plan's dependency graph decides (for a plan set, the one in its `00-overview`):

- **Deep chains** (each phase consumes the previous phase's landed code) run `/implement` serially. Parallel agents would just block on each other.
- **Wide fans** (disjoint territories, independent chains) run `/dispatch-sprint`. That's where parallel worktrees pay off.
- **Deep chains that outgrow one context** (too many steps for a single session, or verification that keeps generating new work) run `/implement-loop`: the ticket-driven loop engine. It holds its executors to the same bar as a sprint, so the bar is identical; only the orchestration differs.

Below roughly a day of parallelizable work, the dispatch overhead (planning, worktrees, wave gating, merge) isn't worth it. Use `/implement`.
