# build

One Claude Code plugin that takes an idea all the way to a running build.

```
/blueprint "<idea>"
  1. /build:explore          idea      -> plans/explore-*.md
  2. /build:sitemap          sitemap   -> plans/sitemap-*.md   (pages, nav, URLs, flows, design brief)
  3. /build:design-handoff   design    -> design/ + plans/design-*.md
                             (brief -> Claude Design -> "Handoff to Claude Code" bundle -> ingest;
                              fallback: HTML prototypes via the frontend-design skill)
  4. /build:roadmap          roadmap   -> plans/roadmaps/*.md  (components, seams, sequence)
  5. /build:create-plan      plans     -> plans/*.md           (one per component, Initiative-tagged)
  6. /build:implement-loop   build     (or /build:implement, /build:dispatch-sprint, under /build:orchestrate)
```

Every step stops for your OK. `/build:blueprint` with no argument works out where the chain is from the files in `plans/` and carries on.

## Run order

Or just run `/build:blueprint "<idea>"`, which walks steps 1-7 for you.

| # | Skill | When |
|---|---|---|
| 0 | `/build:next-big-goal` | Optional: existing project, not sure what to build next |
| 1 | `/build:explore` | Shape the idea |
| 2 | `/build:sitemap` | Only if it has a UI |
| 3 | `/build:design-handoff` -> design in Claude Design -> `/build:design-handoff ingest <bundle>` | Only if it has a UI |
| 4 | `/build:roadmap` | Only if it needs more than one plan |
| 5 | `/build:create-plan` | Once per roadmap component, in roadmap order |
| 6 | Build, one of: | |
| | `/build:implement` | Small plan that runs in one go |
| | `/build:implement-loop` | Big plan that runs as a ticket queue |
| | `/build:dispatch-sprint` | Several plans that don't touch the same files, run in parallel |
| | `/build:orchestrate` | Optional: a session that steers the build from above |
| 7 | `/build:test`, then `/build:multi-mode-review` | After each build, before you merge |

`build-discipline` runs on its own whenever code is written.

**Shortcuts:**
- Small change: explore -> create-plan -> implement.
- No UI: skip steps 2-3.

## Also in the plugin

Agent: `build-executor`. Hooks: test read-only guard, open-loop notice.

## Install

```
/plugin marketplace add SimonSomlai/build
/plugin install build@build
```
(Private repo: Claude Code needs GitHub access to it.)
